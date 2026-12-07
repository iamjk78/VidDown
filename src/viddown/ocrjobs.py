"""Fronta a historie menu OCR (sekce 32 plánu): zařazení zdrojů, worker, stavy, mazání a limit historie.

Stavy záznamu: `preparing` (jen krátce při zařazení: řádek už existuje, ale kopie obrázku se teprve vytváří; worker ani fronta
ho nevidí a historie ho nikdy nevypíše), `queued`, `running`, `done`, `failed`, `cancelled`.
Právě zpracovávaná položka je řádek ve stavu `running`; naposledy přečtený text bere `current()` z posledního hotového řádku
(kv `ocr_text` je jen záloha, když žádný hotový řádek není).

Formáty `ref` podle druhu zdroje:
- `catalog`: id položky katalogu (`catalog_items.id`); obrázek je její miniatura ve složce miniatur katalogu.
- `queue`, `history`: id úlohy (`jobs.id`); obrázek z mezipaměti miniatur nebo stažený z `thumb_url`.
- `subs`: `<id odběru>:<id nebo adresa položky>`, položka se hledá mezi čekajícími položkami odběru (`subscriptions.pending`,
  klíče `id` a `url`); obrázek se stáhne z `thumb_url`, a to jen z veřejné adresy (`netsafe.host_ok`).
- `telegram`: `<id chatu>:<id odpovědi bota>:<file_unique_id>`; obrázek poslaný botovi (add_telegram, ne přes enqueue ani API).
  Po dokončení čtení worker zavolá `st.bot.on_ocr_finished(row)` a bot upraví svou odpověď na přečtený text.
- `file`: absolutní cesta k obrázku na serveru. Jen pro správce serveru (API ji klientovi z prohlížeče nenabízí);
  přijímá se jen existující běžný soubor s příponou obrázku.
Kopie obrázku je vždy `<data>/ocr/pictures/<id záznamu>.jpg`; cestám od klienta se nevěří (kromě druhu `file`).
"""
from __future__ import annotations

import asyncio
import json
import csv
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import catalog, netsafe, ocr, ocrlearn, thumbs
from .util import host_key

log = logging.getLogger("viddown.ocrjobs")
_RELEARN_LOCK = threading.Lock()                  # opakované čtení ve všech variantách je drahé: běží jen jedno naráz

KINDS = ("catalog", "queue", "history", "subs", "file")
STATES = ("preparing", "queued", "running", "done", "failed", "cancelled")   # preparing = řádek se teprve doplňuje o obrázek
FINISHED = ("done", "failed", "cancelled")
MAX_ITEMS = 500                                   # nejvíc položek v jednom zařazení
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff")
PICTURE_NAME = re.compile(r"^\d+\.jpg$")
HISTORY_SCAN_CAP = 20000                          # nejvíc řádků, které se při hledání textu probírají v Pythonu
PICTURE_MAX_WIDTH = 1920                          # širší obrázky se při ukládání zmenší
PICTURE_MAX_BYTES = 2 * 1024 * 1024               # větší soubory se při ukládání překódují
TELEGRAM = "telegram"                             # druh zdroje pro obrázky z Telegramu (mimo KINDS: přes API ani enqueue nejde)
PHOTO_MAX_WIDTH = 3000                            # vyfocený text potřebuje víc detailu než miniatury
PHOTO_MAX_BYTES = 4 * 1024 * 1024
PREPARING_STALE = 300.0                           # po této době (s) se zapomenutý řádek `preparing` při startu workeru smaže
IDLE = 5.0                                        # pauza (s), když není co dělat nebo chybí tesseract


def pictures_dir(data: Path) -> Path:
    """Složka kopií obrázků: <data>/ocr/pictures."""
    return Path(data) / "ocr" / "pictures"


NEW_DIR = "New_pictures"                          # obrázky poslané botem čekají tady, než je skener převezme
PROCESSED_DIR = "Processed_picture"               # převzaté obrázky z Telegramu (jejich cesta je v `picture` záznamu)
PROCESSED_NAME = re.compile(r"^(Processed_picture|New_pictures)/[A-Za-z0-9][A-Za-z0-9._-]*$")


def new_dir(data: Path) -> Path:
    return Path(data) / "ocr" / NEW_DIR


def processed_dir(data: Path) -> Path:
    return Path(data) / "ocr" / PROCESSED_DIR


TEXT_CSV = "text.csv"                             # přečtené texty: nejnovější řádek je nahoře
TEXT_CSV_HEAD = ["cas", "id", "zdroj", "jistota", "text"]
TEXT_CSV_DELIM = ";"                              # ; i pro české Excel
_TEXT_LOCK = threading.Lock()


def text_csv_path(data: Path) -> Path:
    return processed_dir(data) / TEXT_CSV


def _read_text_rows(path: Path) -> list[list[str]]:
    if not path.is_file() or path.stat().st_size == 0:
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [r for r in csv.reader(f, delimiter=TEXT_CSV_DELIM)]


def append_text(data: Path, job_id: int, source: str, text: str, confidence: float | None) -> None:
    """Přidá přečtený text na začátek text.csv (pod hlavičku); starší řádky se posunou dolů."""
    path = text_csv_path(data)
    with _TEXT_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = _read_text_rows(path)
        body = rows[1:] if rows and rows[0] == TEXT_CSV_HEAD else rows
        new = [time.strftime("%Y-%m-%d %H:%M:%S"), str(job_id), source,
               "" if confidence is None else f"{float(confidence):.1f}", text]
        tmp = path.with_suffix(".csv.tmp")
        with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter=TEXT_CSV_DELIM)
            w.writerow(TEXT_CSV_HEAD)
            w.writerow(new)
            w.writerows(body)
        os.replace(tmp, path)


def first_text(data: Path, since: float | None = None) -> str | None:
    """Text z prvního datového řádku text.csv (nejnovější přečtení), nebo None. Jen tvar kódu captchy (2–32 písmen/číslic).
    `since` (epoch s): řádek musí vzniknout po tomto čase, jinak je to přečtení staré captchy a vrací se None."""
    import re
    with _TEXT_LOCK:
        rows = _read_text_rows(text_csv_path(data))
    body = rows[1:] if rows and rows[0] == TEXT_CSV_HEAD else rows
    if not body or len(body[0]) < 5:
        return None
    if since is not None:
        try:
            made = time.mktime(time.strptime(body[0][0], "%Y-%m-%d %H:%M:%S"))
        except (ValueError, OverflowError):
            return None
        if made < int(since):                          # čas v souboru je na sekundy, proto se porovnává s dolní mezí sekundy
            return None
    text = body[0][4].strip()
    return text if re.fullmatch(r"[A-Za-z0-9]{2,32}", text) else None


def clear_text_csv(data: Path) -> bool:
    """Vymaže obsah text.csv (soubor zůstane prázdný). Vrací True, když soubor existoval."""
    path = text_csv_path(data)
    with _TEXT_LOCK:
        if not path.is_file():
            return False
        path.write_bytes(b"")
        return True


def picture_ok(name: str | None) -> bool:
    """Název obrázku záznamu: `<id>.jpg` v pictures, nebo `Processed_picture/<soubor>` (případně `New_pictures/<soubor>`) u Telegramu."""
    return bool(name) and (bool(PICTURE_NAME.match(name)) or bool(PROCESSED_NAME.match(name)))


def picture_path(data: Path, name: str | None) -> Path:
    if name and PROCESSED_NAME.match(name):
        folder, fname = name.split("/", 1)
        return (processed_dir(data) if folder == PROCESSED_DIR else new_dir(data)) / fname
    return pictures_dir(data) / (name or "")


# --- pomocné -----------------------------------------------------------------------------------------------
def _ffmpeg(st) -> str | None:
    """Cesta k ffmpeg ze správce enginů (jinak ffmpeg v PATH), stejně jako v katalogu."""
    try:
        p = st.runner.ctx().engines.get("ffmpeg").bin_path()
    except Exception:  # noqa: BLE001
        p = None
    return str(p) if p else shutil.which("ffmpeg")


def _is_jpeg(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(3) == b"\xff\xd8\xff"
    except OSError:
        return False


def _jpeg_width(path: Path) -> int | None:
    """Šířka JPEG z hlavičky (první SOF segment); None, když ji nejde levně zjistit."""
    try:
        with open(path, "rb") as f:
            head = f.read(262144)
    except OSError:
        return None
    i, n = 2, len(head)
    while i + 9 < n:
        if head[i] != 0xFF:
            i += 1
            continue
        m = head[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(head[i + 7:i + 9], "big")
        i += 2 + int.from_bytes(head[i + 2:i + 4], "big")
    return None


def _limits(kind: str | None) -> tuple[int, int]:
    """(nejvyšší šířka, nejvyšší velikost) uloženého obrázku podle druhu zdroje."""
    return (PHOTO_MAX_WIDTH, PHOTO_MAX_BYTES) if kind == TELEGRAM else (PICTURE_MAX_WIDTH, PICTURE_MAX_BYTES)


def _needs_reencode(src: Path, max_width: int = PICTURE_MAX_WIDTH, max_bytes: int = PICTURE_MAX_BYTES) -> bool:
    """Ne-JPEG, soubor nad max_bytes nebo JPEG širší než max_width."""
    if not _is_jpeg(src):
        return True
    try:
        if src.stat().st_size > max_bytes:
            return True
    except OSError:
        return True
    w = _jpeg_width(src)
    return w is not None and w > max_width


def _reencode(ffmpeg: str | None, src: Path, dest: Path, max_width: int = PICTURE_MAX_WIDTH) -> bool:
    """ffmpeg: JPEG nejvýš max_width px široký (menší se nezvětšují), kvalita -q:v 3."""
    if not ffmpeg:
        return False
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        r = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(src), "-frames:v", "1",
                            "-vf", f"scale='min(iw,{max_width})':-2", "-q:v", "3", str(dest)],
                           capture_output=True, timeout=60, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as e:
        log.debug("ffmpeg %s: %s", src, e)
        return False
    return r.returncode == 0 and dest.is_file() and dest.stat().st_size > 0


def _store_picture(st, src: Path, job_id: int, kind: str | None = None) -> str | None:
    """Uloží obrázek do pictures_dir jako `<id>.jpg`: malý JPEG se zkopíruje, ostatní formáty, soubory nad 2 MB a šířky nad
    1920 px (u fotek z Telegramu 4 MB a 3000 px) se přes ffmpeg překódují (zmenší). Bez ffmpeg se JPEG zkopíruje, jiné formáty
    selžou. Vrací název, nebo None."""
    max_w, max_b = _limits(kind)
    folder = pictures_dir(st.data)
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / f"{job_id}.jpg"
    tmp = folder / f"{job_id}.tmp.jpg"
    try:
        jpeg = _is_jpeg(src)
        done = False
        if _needs_reencode(src, max_w, max_b):
            done = _reencode(_ffmpeg(st), src, tmp, max_w)
            if not done and not jpeg:
                return None
            if not done:
                tmp.unlink(missing_ok=True)
        if not done:
            shutil.copyfile(src, tmp)
        if not tmp.is_file() or tmp.stat().st_size == 0:
            return None
        tmp.replace(final)
        return final.name
    except Exception as e:  # noqa: BLE001
        log.debug("obrázek %s: %s", src, e)
        return None
    finally:
        tmp.unlink(missing_ok=True)


def _unlink_picture(data: Path, name: str | None) -> None:
    if picture_ok(name):
        try:
            picture_path(data, name).unlink(missing_ok=True)
        except OSError:
            pass


def _src_catalog(st, ref) -> tuple[Path | None, str, str, str]:
    try:
        rid = int(ref)
    except (TypeError, ValueError):
        return None, "", "", "neplatné id položky katalogu"
    rows = st.db.query("select title, source_id, thumb_file from catalog_items where id=?", (rid,))
    if not rows:
        return None, "", "", "položka katalogu neexistuje"
    r = rows[0]
    name = r["thumb_file"] or ""
    if not catalog.THUMB_NAME.match(name):
        return None, "", "", "položka nemá miniaturu"
    p = catalog.thumbs_dir(st.data, st.settings) / name
    if not p.is_file():
        return None, "", "", "soubor miniatury chybí"
    return p, r["title"] or "", f"catalog:{r['source_id']}", ""


def _src_job(st, ref) -> tuple[Path | None, str, str, str]:
    try:
        jid = int(ref)
    except (TypeError, ValueError):
        return None, "", "", "neplatné id úlohy"
    rows = st.db.query("select id, title, url, thumb_url, filepath from jobs where id=?", (jid,))
    if not rows:
        return None, "", "", "úloha neexistuje"
    job = rows[0]
    p = thumbs.cached(st.data, jid) or thumbs.ensure_cached(st.data, job)
    if not p or not p.is_file():
        return None, "", "", "úloha nemá miniaturu"
    return p, job["title"] or "", host_key(job["url"] or ""), ""


def _src_subs(st, ref, tmp: Path) -> tuple[Path | None, str, str, str]:
    """Odběr: ref `<id odběru>:<id nebo adresa položky>`; miniatura se stáhne do `tmp` (jen z veřejné adresy)."""
    if not isinstance(ref, str) or ":" not in ref:
        return None, "", "", "odkaz na odběr má mít tvar <id odběru>:<položka>"
    sid_s, _, key = ref.partition(":")
    try:
        sid = int(sid_s)
    except ValueError:
        return None, "", "", "neplatné id odběru"
    rows = st.db.query("select pending from subscriptions where id=?", (sid,))
    if not rows:
        return None, "", "", "odběr neexistuje"
    try:
        items = json.loads(rows[0]["pending"] or "[]")
    except json.JSONDecodeError:
        items = []
    item = next((x for x in items if isinstance(x, dict) and key in (str(x.get("id") or ""), str(x.get("url") or ""))), None)
    if not item:
        return None, "", "", "položka odběru nenalezena"
    url = item.get("thumb_url") or ""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None, "", "", "položka odběru nemá miniaturu"
    if not netsafe.host_ok(url):
        return None, "", "", "adresa miniatury není povolená"
    if not thumbs.fetch(url, tmp, referer=thumbs.referer_of(item.get("url"))) or not tmp.is_file():
        return None, "", "", "miniaturu se nepodařilo stáhnout"
    return tmp, item.get("title") or "", host_key(item.get("url") or ""), ""


def _src_file(ref) -> tuple[Path | None, str, str, str]:
    """Soubor na serveru: jen absolutní cesta k existujícímu běžnému souboru s příponou obrázku (správce serveru)."""
    if not isinstance(ref, str) or not ref:
        return None, "", "", "chybí cesta k souboru"
    p = Path(ref)
    if not p.is_absolute():
        return None, "", "", "cesta musí být absolutní"
    if p.suffix.lower() not in IMAGE_SUFFIXES:
        return None, "", "", "soubor není obrázek"
    if not p.is_file():
        return None, "", "", "soubor neexistuje"
    return p, p.name, "", ""


def _insert_preparing(st, kind: str, ref: str, title: str, key: str) -> int | None:
    """Atomicky (jedna transakce `begin immediate`) ověří, že stejný zdroj nečeká, a vloží řádek ve stavu `preparing`.
    None = duplicita."""
    with st.db.conn() as c:
        c.execute("begin immediate")
        try:
            if c.execute("select 1 from ocr_jobs where source_kind=? and source_ref=? and state in ('preparing','queued','running') limit 1",
                         (kind, ref)).fetchone():
                c.execute("rollback")
                return None
            cur = c.execute("insert into ocr_jobs(source_kind, source_ref, source_key, title, state, created_at) values(?,?,?,?,'preparing',?)",
                            (kind, ref, key, title, time.time()))
            c.execute("commit")
            return cur.lastrowid
        except BaseException:
            try:
                c.execute("rollback")
            except Exception:  # noqa: BLE001
                pass
            raise


def _drop_row(st, job_id: int) -> None:
    with st.db.conn() as c:
        c.execute("delete from ocr_jobs where id=?", (job_id,))
    _unlink_picture(st.data, f"{job_id}.jpg")


def _add_with_picture(st, kind: str, ref: str, title: str, key: str, src: Path) -> str:
    """Vloží řádek jako `preparing`, uloží obrázek a jedním UPDATE ho nastaví i stav `queued` (worker tak nikdy nevidí řádek bez
    obrázku). Vrací "ok" | "dup" | "fail"; při selhání se řádek i soubor smažou."""
    job_id = _insert_preparing(st, kind, ref, title, key)
    if job_id is None:
        return "dup"
    try:
        name = _store_picture(st, src, job_id, kind)
        if name:
            with st.db.conn() as c:
                if c.execute("update ocr_jobs set picture=?, state='queued' where id=? and state='preparing'", (name, job_id)).rowcount:
                    return "ok"
    except Exception:  # noqa: BLE001
        log.exception("OCR: uložení obrázku záznamu %s", job_id)
    _drop_row(st, job_id)
    return "fail"


def _active_dup(db, kind: str, ref: str) -> bool:
    return bool(db.query("select 1 from ocr_jobs where source_kind=? and source_ref=? and state in ('preparing','queued','running') limit 1", (kind, ref)))


# --- veřejné rozhraní --------------------------------------------------------------------------------------
def enqueue(st, items: list[dict]) -> dict:
    """Zařadí zdroje [{kind, ref}] do fronty: najde obrázek, zkopíruje ho do pictures_dir, čekající duplicitu nepřidá.
    Vrací {added, skipped, errors: [{ref, error}]}. Špatný tvar celého vstupu (ne seznam, víc než 500 položek) vyhodí ValueError;
    chybné jednotlivé položky skončí v `errors` a nic se pro ně nevloží."""
    if not isinstance(items, list):
        raise ValueError("položky musí být seznam")
    if len(items) > MAX_ITEMS:
        raise ValueError(f"najednou lze zařadit nejvýš {MAX_ITEMS} položek")
    added = skipped = 0
    errors: list[dict] = []
    tmpdir = pictures_dir(st.data)
    for it in items:
        ref = it.get("ref") if isinstance(it, dict) else None
        kind = it.get("kind") if isinstance(it, dict) else None
        if not isinstance(it, dict):
            errors.append({"ref": None, "error": "položka musí být objekt {kind, ref}"})
            continue
        if kind not in KINDS:
            errors.append({"ref": ref, "error": "neznámý druh zdroje"})
            continue
        if isinstance(ref, bool) or not isinstance(ref, (str, int)) or ref == "":
            errors.append({"ref": ref if isinstance(ref, (str, int)) else None, "error": "neplatný odkaz na zdroj"})
            continue
        ref_s = str(ref)
        if _active_dup(st.db, kind, ref_s):
            skipped += 1
            continue
        tmp: Path | None = None
        try:
            if kind == "catalog":
                src, title, key, err = _src_catalog(st, ref)
            elif kind in ("queue", "history"):
                src, title, key, err = _src_job(st, ref)
            elif kind == "subs":
                tmpdir.mkdir(parents=True, exist_ok=True)
                tmp = tmpdir / f"sub-{time.time_ns()}.dl"
                src, title, key, err = _src_subs(st, ref, tmp)
            else:
                src, title, key, err = _src_file(ref)
            if err or src is None:
                errors.append({"ref": ref, "error": err or "obrázek nenalezen"})
                continue
            res = _add_with_picture(st, kind, ref_s, title, key, src)
            if res == "dup":                                   # mezitím ji zařadil někdo jiný
                skipped += 1
            elif res == "fail":
                errors.append({"ref": ref, "error": "obrázek se nepodařilo zkopírovat nebo převést na JPG"})
            else:
                added += 1
        except Exception as e:  # noqa: BLE001 - jedna špatná položka nesmí zrušit zbytek
            log.exception("OCR: zařazení %s %s", kind, ref)
            errors.append({"ref": ref, "error": f"zařazení selhalo: {e}"})
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    return {"added": added, "skipped": skipped, "errors": errors}


def telegram_drop(st, data: bytes, chat: str, msg_id: int, file_uid: str, title: str) -> str:
    """Uloží obrázek poslaný botem do New_pictures jako `tg-<náhodný>.jpg`. Nejdřív se v jedné transakci ověří duplicita
    a vloží frontový záznam (aby skener nikdy neviděl soubor bez záznamu); soubor se zapisuje jako `.part` a přejmenuje se až
    po úplném zápisu. Jiné formáty než JPEG se převedou přes ffmpeg. `msg_id` je odpověď bota, kterou po přečtení upraví
    na výsledek. Vrací "ok" | "dup" | "fail"; „dup“ = stejný obrázek (file_unique_id) už čeká nebo se čte."""
    from . import captcha_archive
    uid = str(file_uid or "").strip()
    if not uid or ":" in uid or not data:
        return "fail"
    tail = ":" + uid                                   # přesná shoda konce (LIKE by nerozlišil velikost písmen)
    jpg = captcha_archive.to_jpeg(data, _ffmpeg(st))  # pomalé: mimo transakci
    if jpg is None:
        return "fail"
    name = f"tg-{secrets.token_hex(8)}.jpg"
    ref = f"{chat}:{int(msg_id)}:{uid}"
    with st.db.conn() as c:
        c.execute("begin immediate")
        try:
            if c.execute("select 1 from ocr_jobs where source_kind=? and substr(source_ref, -?)=? "
                         "and state in ('queued','running') limit 1", (TELEGRAM, len(tail), tail)).fetchone():
                c.execute("rollback")
                return "dup"
            jid = c.execute("insert into ocr_jobs(source_kind, source_ref, source_key, title, state, picture, created_at) "
                            "values(?,?,?,?, 'queued', ?, ?)",
                            (TELEGRAM, ref, TELEGRAM, (title or "").strip()[:200], f"{NEW_DIR}/{name}", time.time())).lastrowid
            c.execute("commit")
        except BaseException:
            try:
                c.execute("rollback")
            except Exception:  # noqa: BLE001
                pass
            raise
    folder = new_dir(st.data)
    part = folder / f"{name}.part"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        part.write_bytes(jpg)
        os.replace(part, folder / name)
    except OSError:
        log.exception("OCR: uložení obrázku z Telegramu do New_pictures selhalo")
        part.unlink(missing_ok=True)
        with st.db.conn() as c:
            c.execute("delete from ocr_jobs where id=?", (jid,))
        return "fail"
    return "ok"


def scan_new(st) -> int | None:
    """Skener New_pictures: každý hotový .jpg přesune do Processed_picture. Obrázku z Telegramu přiřadí jeho záznam
    (cesta v `picture` se změní na Processed_picture); obrázek bez záznamu (kopie captchy) dostane nový záznam druhu `file`.
    Vrací id prvního zařazeného záznamu, nebo None (nic nového)."""
    folder = new_dir(st.data)
    if not folder.is_dir():
        return None
    first = None
    for src in sorted(folder.glob("*.jpg")):
        rel = f"{NEW_DIR}/{src.name}"
        try:
            rows = st.db.query("select id, state from ocr_jobs where picture=? order by id desc limit 1", (rel,))
            if rows and rows[0]["state"] != "queued":          # zrušený nebo hotový záznam: obrázek už nikdo nečeká
                src.unlink(missing_ok=True)
                with st.db.conn() as c:
                    c.execute("update ocr_jobs set picture=null where id=?", (rows[0]["id"],))
                continue
            pdir = processed_dir(st.data)
            pdir.mkdir(parents=True, exist_ok=True)
            dest = pdir / src.name
            os.replace(src, dest)
            new_pic = f"{PROCESSED_DIR}/{dest.name}"
            moved = time.time()
            with st.db.conn() as c:
                if rows:
                    c.execute("update ocr_jobs set picture=?, moved_at=? where id=?", (new_pic, moved, rows[0]["id"]))
                    jid = rows[0]["id"]
                else:
                    cur = c.execute("insert into ocr_jobs(source_kind, source_ref, source_key, title, state, picture, created_at, moved_at) "
                                    "values(?,?,?,?, 'queued', ?, ?, ?)", ("file", src.name, "", src.name, new_pic, moved, moved))
                    jid = cur.lastrowid
            first = first or jid
        except OSError:
            log.exception("OCR: převzetí obrázku %s selhalo", src.name)
    return first


def telegram_target(row: dict) -> tuple[str, int] | None:
    """(chat, id odpovědi bota) ze záznamu druhu telegram, jinak None."""
    if (row or {}).get("source_kind") != TELEGRAM:
        return None
    chat, _, rest = str(row.get("source_ref") or "").partition(":")
    mid, _, _uid = rest.partition(":")
    try:
        return (chat, int(mid)) if chat else None
    except ValueError:
        return None


_NOTIFY_TASKS: set = set()                        # běžící oznámení (drží odkaz, aby je nesebral garbage collector)


def notify(st, row: dict, state: str | None = None) -> None:
    """Oznámí botovi konec záznamu z Telegramu (hotovo, chyba, zrušeno, smazáno před přečtením). Volá se ze smyčky událostí;
    oznámení běží na pozadí, takže bot může počkat na obnovení spojení a fronta OCR přitom nestojí."""
    hook = getattr(getattr(st, "bot", None), "on_ocr_finished", None)
    if hook is None or (row or {}).get("source_kind") != TELEGRAM:
        return
    row = {**row, "state": state or row.get("state")}

    async def go():
        try:
            await hook(row)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("OCR: oznámení záznamu %s", row.get("id"))
    task = asyncio.get_running_loop().create_task(go())
    _NOTIFY_TASKS.add(task)
    task.add_done_callback(_NOTIFY_TASKS.discard)


def current(st) -> dict:
    """{picture: {id, title, url} | None, text: str, confidence: float | None}
    picture = právě zpracovávaná položka; text i confidence pocházejí z téhož, posledního hotového řádku
    (bez něj je text z kv `ocr_text` a confidence None)."""
    db = st.db
    run = db.query("select id, title from ocr_jobs where state='running' order by id limit 1")
    pic = {"id": run[0]["id"], "title": run[0]["title"] or "", "url": f"/api/ocr/picture/{run[0]['id']}"} if run else None
    last = db.query("select text, confidence from ocr_jobs where state='done' order by finished_at desc, id desc limit 1")
    if last:
        return {"picture": pic, "text": last[0]["text"] or "", "confidence": last[0]["confidence"]}
    text = db.kv_get("ocr_text", "")
    return {"picture": pic, "text": text if isinstance(text, str) else "", "confidence": None}


def job_out(row: dict) -> dict:
    """Řádek ocr_jobs pro API: všechny sloupce + picture_url (/api/ocr/picture/<id>?v=<created_at>) nebo None.
    Verze v adrese brání tomu, aby po obnovení zálohy prohlížeč ukázal z mezipaměti obrázek jiného záznamu se stejným id."""
    out = dict(row)
    out["picture_url"] = f"/api/ocr/picture/{row['id']}?v={int(row.get('created_at') or 0)}" if row.get("picture") else None
    return out


def queue_list(db) -> list[dict]:
    return [job_out(r) for r in db.query("select * from ocr_jobs where state in ('queued','running') order by id")]


def history(db, states: list[str] | None = None, q: str = "", limit: int = 50, offset: int = 0) -> dict:
    """{total, items}; hledání bez diakritiky přes text i corrected_text.
    Schéma nelze měnit, proto se při zadaném `q` filtruje v Pythonu (norm každého textu) nad nejnovějšími HISTORY_SCAN_CAP
    záznamy vybraných stavů; bez `q` stránkuje přímo SQL."""
    use = [s for s in (states or FINISHED) if s in FINISHED] or list(FINISHED)
    try:
        limit = max(1, min(500, int(limit)))
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        limit, offset = 50, 0
    marks = ",".join("?" * len(use))
    tokens = catalog.norm(q).split()
    if not tokens:
        total = db.query(f"select count(*) n from ocr_jobs where state in ({marks})", use)[0]["n"]
        rows = db.query(f"select * from ocr_jobs where state in ({marks}) order by id desc limit ? offset ?", (*use, limit, offset))
        return {"total": total, "items": [job_out(r) for r in rows]}
    rows = db.query(f"select * from ocr_jobs where state in ({marks}) order by id desc limit ?", (*use, HISTORY_SCAN_CAP))
    hit = []
    for r in rows:
        hay = catalog.norm(f"{r.get('text') or ''} {r.get('corrected_text') or ''}")
        if all(t in hay for t in tokens):
            hit.append(r)
    return {"total": len(hit), "items": [job_out(r) for r in hit[offset:offset + limit]]}


def cancel(db, job_id: int) -> bool:
    """Čekající nebo běžící položku zruší. U běžící se čtení nepřeruší, jeho výsledek se zahodí."""
    with db.conn() as c:
        cur = c.execute("update ocr_jobs set state='cancelled', finished_at=? where id=? and state in ('queued','running')",
                        (time.time(), job_id))
        return cur.rowcount > 0


def retry(st, job_id: int) -> bool:
    """Ze selhané nebo zrušené položky udělá novou čekající: původní záznam zůstane v historii a obrázek se zkopíruje
    (zdroj se nehledá znovu, takže funguje i po smazání původní miniatury). False, když záznam není ve stavu failed/cancelled,
    chybí obrázek nebo stejný zdroj už čeká."""
    rows = st.db.query("select * from ocr_jobs where id=? and state in ('failed','cancelled')", (job_id,))
    if not rows:
        return False
    old = rows[0]
    if not picture_ok(old["picture"]):
        return False
    src = picture_path(st.data, old["picture"])
    if not src.is_file():
        return False
    if _active_dup(st.db, old["source_kind"], old["source_ref"]):
        return False
    return _add_with_picture(st, old["source_kind"], old["source_ref"], old["title"], old["source_key"] or "", src) == "ok"


def _delete_rows(st, ids: list[int]) -> int:
    """Smaže záznamy (kromě běžících a právě zařazovaných) s obrázky a opravami."""
    clean = sorted({int(i) for i in ids if isinstance(i, int) and not isinstance(i, bool)})
    n = 0
    for k in range(0, len(clean), 500):
        part = clean[k:k + 500]
        marks = ",".join("?" * len(part))
        rows = st.db.query(f"select id, picture from ocr_jobs where id in ({marks}) and state not in ('running','preparing')", part)
        if not rows:
            continue
        got = [r["id"] for r in rows]
        gm = ",".join("?" * len(got))
        with st.db.conn() as c:
            c.execute(f"delete from ocr_corrections where job_id in ({gm})", got)
            n += c.execute(f"delete from ocr_jobs where id in ({gm}) and state not in ('running','preparing')", got).rowcount
        for r in rows:
            _unlink_picture(st.data, r["picture"])
    return n


def delete(st, ids: list[int]) -> int:
    """Smaže záznamy i s obrázky; běžící položku nikdy (nejdřív ji zrušte). Vrací počet smazaných."""
    return _delete_rows(st, list(ids or []))


def prune(st) -> int:
    """Smaže nejstarší dokončené záznamy nad limit ocr_history_max i s obrázky. Vrací počet."""
    try:
        keep = max(1, int(st.settings.get("ocr_history_max") or 1000))
    except (TypeError, ValueError):
        keep = 1000
    rows = st.db.query("select id from ocr_jobs where state in ('done','failed','cancelled') order by coalesce(finished_at, 0) desc, id desc limit -1 offset ?", (keep,))
    return _delete_rows(st, [r["id"] for r in rows])


def relearn(st, job_id: int) -> str | None:
    """Po ruční opravě: znovu přečte obrázek záznamu ve všech variantách a předá výsledky ocrlearn.relearn_variant
    (učení, která varianta čte daný zdroj nejlépe). Volá se mimo smyčku událostí. Vrací vítěznou variantu nebo None."""
    rows = st.db.query("select * from ocr_jobs where id=?", (job_id,))
    if not rows or not rows[0].get("corrected_text"):
        return None
    if not _RELEARN_LOCK.acquire(blocking=False):
        log.info("OCR: opakované čtení záznamu %s přeskočeno, jiné právě běží", job_id)
        return None
    try:
        return _relearn_locked(st, rows[0])
    finally:
        _RELEARN_LOCK.release()


def _relearn_locked(st, row: dict) -> str | None:
    job_id = row["id"]
    path = picture_path(st.data, row["picture"])
    exe = ocr.binary()
    lang = ocr.langs(exe) if exe else None
    if not picture_ok(row["picture"]) or not path.is_file() or not exe or not lang:
        return None
    try:
        _best, results = ocr.read_best(path, exe, lang, _ffmpeg(st), order=list(ocr.VARIANTS), all_variants=True, stop_early=False)
    except Exception as e:  # noqa: BLE001
        log.warning("OCR: opakované čtení záznamu %s selhalo: %s", job_id, e)
        return None
    return ocrlearn.relearn_variant(st.db, row["source_key"] or "", results, row["corrected_text"], job_id=job_id)  # až po record_correction


# --- worker ------------------------------------------------------------------------------------------------
class OcrWorker:
    """Zpracovává frontu po jedné položce (čtení v asyncio.to_thread)."""

    def __init__(self, st):
        self.st = st
        self.current_picture: Path | None = None            # cesta k obrázku, který se právě čte (jinak None)

    def _claim(self) -> dict | None:
        db = self.st.db
        rows = db.query("select * from ocr_jobs where state='queued' and (picture is null or picture not like ?) "
                        "order by id limit 1", (f"{NEW_DIR}/%",))
        if not rows:
            return None
        job = rows[0]
        with db.conn() as c:
            cur = c.execute("update ocr_jobs set state='running', started_at=? where id=? and state='queued'", (time.time(), job["id"]))
        if cur.rowcount == 0:
            return None
        return job

    def _fail(self, job_id: int, msg: str) -> None:
        with self.st.db.conn() as c:
            c.execute("update ocr_jobs set state='failed', error=?, finished_at=? where id=? and state='running'", (msg, time.time(), job_id))

    def _read(self, job: dict, exe: str, lang: str):
        st = self.st
        if not picture_ok(job["picture"]):
            raise ocr.OcrError("obrázek chybí")
        path = picture_path(st.data, job["picture"])
        if not path.is_file():
            raise ocr.OcrError("obrázek chybí")
        self.current_picture = path                          # vstup OCR je cesta k souboru; po přečtení se vyprázdní (_one)
        allv = bool(st.settings.get("ocr_variants", True))
        key = job["source_key"] or ""
        order = None                                         # bez profilu zdroje zůstává order=None, aby ocr.read_best vyzkoušel OSD otočení
        if allv and key and st.db.query("select 1 from ocr_profiles where source_key=? limit 1", (key,)):
            order = ocrlearn.variant_order(st.db, key, list(ocr.VARIANTS))
        return ocr.read_best(path, exe, lang, _ffmpeg(st), order=order, all_variants=allv)

    def _finish(self, job: dict, best, results) -> bool:
        """Uloží výsledek; False, když byla položka mezitím zrušena (výsledek se zahodí)."""
        st = self.st
        cur = st.db.query("select state from ocr_jobs where id=?", (job["id"],))
        if not cur or cur[0]["state"] != "running":
            return False
        try:
            hits = max(2, min(5, int(st.settings.get("ocr_rule_hits") or 2)))
        except (TypeError, ValueError):
            hits = 2
        # Nejdřív se řádek potvrdí jako hotový (jen z `running`), teprve potom se pravidla použijí a započítá se jejich `applied`:
        # zrušená položka tak počítadla nezvýší. Krátce je v řádku neopravený text (raw), pak se doplní text po pravidlech.
        with st.db.conn() as c:
            cur2 = c.execute(
                "update ocr_jobs set state='done', raw_text=?, text=?, confidence=?, dropped=?, variant=?, rules_applied='[]', error=null, finished_at=? "
                "where id=? and state='running'",
                (best.text, best.text, best.confidence, best.dropped, best.variant, time.time(), job["id"]))
        if cur2.rowcount == 0:
            return False
        text = best.text
        try:
            text, rule_ids = ocrlearn.apply_rules(st.db, best.text, min_hits=hits)
            with st.db.conn() as c:
                c.execute("update ocr_jobs set text=?, rules_applied=? where id=?", (text, json.dumps(list(rule_ids)), job["id"]))
        except Exception:  # noqa: BLE001 - chyba pravidel nesmí zahodit přečtený text
            log.exception("OCR: použití pravidel")
        try:
            ocrlearn.record_variants(st.db, job["source_key"] or "", results, best)
        except Exception:  # noqa: BLE001 - učení nesmí shodit hotové čtení
            log.exception("OCR: zápis profilu variant")
        st.db.kv_set("ocr_text", text)
        try:
            append_text(st.data, job["id"], job["source_kind"] or "", text, best.confidence)
        except Exception:  # noqa: BLE001 - zápis do CSV nesmí zahodit hotové čtení
            log.exception("OCR: zápis do text.csv")
        return True

    async def _one(self, job: dict, exe: str, lang: str) -> None:
        try:
            best, results = await asyncio.to_thread(self._read, job, exe, lang)
            await asyncio.to_thread(self._finish, job, best, results)
        except asyncio.CancelledError:
            raise
        except ocr.OcrError as e:
            await asyncio.to_thread(self._fail, job["id"], str(e) or "čtení se nepodařilo")
        except Exception as e:  # noqa: BLE001
            log.exception("OCR: položka %s", job["id"])
            await asyncio.to_thread(self._fail, job["id"], f"čtení selhalo: {e}")
        finally:
            self.current_picture = None                      # vstup se vyprázdní; soubor zůstává kvůli Znovu a Přečíst znovu
            await self._notify(job["id"])
            try:
                await asyncio.to_thread(prune, self.st)
            except Exception:  # noqa: BLE001
                log.exception("OCR: úklid historie")

    async def _notify(self, job_id: int) -> None:
        """Dokončený záznam ohlásí botovi (Telegram upraví svou odpověď na výsledek). Chyba oznámení čtení neovlivní."""
        if getattr(getattr(self.st, "bot", None), "on_ocr_finished", None) is None:
            return
        try:
            rows = await asyncio.to_thread(self.st.db.query, "select * from ocr_jobs where id=?", (job_id,))
            if rows and rows[0]["state"] in FINISHED:
                notify(self.st, rows[0])
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("OCR: oznámení záznamu %s", job_id)

    async def run(self, stop: asyncio.Event) -> None:
        db = self.st.db
        with db.conn() as c:                                   # po restartu se rozpracované položky vrátí do fronty
            c.execute("update ocr_jobs set state='queued', started_at=null where state='running'")
            old = c.execute("select id from ocr_jobs where state='preparing' and coalesce(created_at, 0) < ?", (time.time() - PREPARING_STALE,)).fetchall()
            for r in old:                                      # zapomenuté zařazování (pád uprostřed kopie) se uklidí i s obrázkem
                c.execute("delete from ocr_jobs where id=? and state='preparing'", (r["id"],))
        for r in old:
            _unlink_picture(self.st.data, f"{r['id']}.jpg")
            (pictures_dir(self.st.data) / f"{r['id']}.tmp.jpg").unlink(missing_ok=True)
        await asyncio.to_thread(_clean_temp, self.st.data)
        for r in await asyncio.to_thread(db.query, "select id, picture from ocr_jobs where state='queued' and picture like ?",
                                         (f"{NEW_DIR}/%",)):
            if not picture_path(self.st.data, r["picture"]).is_file():      # pád uprostřed příjmu: obrázek nikdy nevznikl
                with db.conn() as c:
                    c.execute("update ocr_jobs set state='failed', error=?, finished_at=? where id=? and state='queued'",
                              ("obrázek chybí", time.time(), r["id"]))
        while not stop.is_set():
            try:
                exe = await asyncio.to_thread(ocr.binary)
                lang = await asyncio.to_thread(ocr.langs, exe) if exe else None
                if not exe or not lang:
                    await _sleep(stop, IDLE)
                    continue
                while await asyncio.to_thread(scan_new, self.st) is not None:   # nové obrázky z New_pictures → Processed_picture
                    pass
                job = await asyncio.to_thread(self._claim)
                if job is None:
                    await _sleep(stop, IDLE)
                    continue
                await self._one(job, exe, lang)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("OCR: smyčka fronty")
                await _sleep(stop, IDLE)


def _clean_temp(data: Path) -> None:
    """Dočasné soubory po pádu uprostřed zařazování (rozepsaný obrázek z Telegramu, miniatura odběru) starší než PREPARING_STALE."""
    limit = time.time() - PREPARING_STALE
    for folder, pat in ((new_dir(data), "*.part"), (pictures_dir(data), "sub-*.dl")):
        for f in folder.glob(pat) if folder.is_dir() else []:
            try:
                if f.is_file() and f.stat().st_mtime < limit:
                    f.unlink()
            except OSError:
                pass


async def _sleep(stop: asyncio.Event, sec: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), sec)
    except asyncio.TimeoutError:
        pass
