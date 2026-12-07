"""Záloha a obnova dat aplikace (export a import).

Záloha je soubor `VidDown_<datum>_<čas>.dtb` (ZIP zašifrovaný klíčem zabudovaným v aplikaci, viz `dtb.py`),
nebo na požádání obyčejný ZIP. Import přijímá oba formáty. Vnitřní ZIP obsahuje: `backup.json` (popis), `viddown.db` (konzistentní snapshot i za běhu), `settings.json`,
`secrets.json`, `cookies.txt`, `archive.txt` a volitelně `thumbs/`. Enginy, logy a dočasné soubory se nezálohují.

Obnova za běhu aplikace se jen připraví (`stage`) a provede se při dalším startu (`apply_pending`), než se
otevře databáze. Dosavadní data se předtím uloží do `<data>/restore/before-<čas>/`, takže jde vrátit.
"""
from __future__ import annotations

import collections
import contextlib
import json
import logging
import os
import shutil
import re
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path

from . import dtb

log = logging.getLogger("viddown.backup")

FORMAT = 1
FILES = ("settings.json", "secrets.json", "cookies.txt", "archive.txt")
OCR_PICS = "ocr/pictures"                    # obrázky historie OCR (sekce 32 plánu), jen se zálohou „s náhledy“
OCR_PIC_NAME = re.compile(r"^\d+\.jpg$")
MAX_DB_BYTES = 2 * 1024 ** 3
MAX_TOTAL_BYTES = 4 * 1024 ** 3
KEEP_BEFORE = 3


class BackupError(Exception):
    pass


class KeyNeededError(BackupError):
    """Záloha je zašifrovaná klíčem jiné instalace (je potřeba zadat její klíč záloh)."""


def _rdir(data: Path) -> Path:
    return Path(data) / "restore"


def _snapshot(db: Path, dst: Path) -> int:
    """Konzistentní kopie databáze (SQLite backup API funguje i za provozu). Vrací verzi schématu."""
    src, out = sqlite3.connect(db), sqlite3.connect(dst)
    try:
        schema = src.execute("pragma user_version").fetchone()[0]
        src.backup(out)
        return schema
    finally:
        out.close()
        src.close()


def _info(db: Path) -> dict:
    """Počty záznamů a tipy na cesty ze snapshotu databáze."""
    c = sqlite3.connect(db)
    try:
        def one(q):
            try:
                return c.execute(q).fetchone()[0]
            except sqlite3.Error:
                return None
        info = {"jobs": one("select count(*) from jobs"),
                "done": one("select count(*) from jobs where status='done'"),
                "subscriptions": one("select count(*) from subscriptions")}
        roots: collections.Counter = collections.Counter()
        try:
            for (fp,) in c.execute("select filepath from jobs where filepath is not null limit 5000"):
                parts = Path(fp).parent.parts[:4]       # např. ('/', 'nas', 'Videa', 'Kanal')
                if len(parts) >= 2:
                    roots[str(Path(*parts[:min(len(parts), 3)]))] += 1
        except sqlite3.Error:
            pass
        info["path_hint"] = roots.most_common(1)[0][0] if roots else None
        return info
    finally:
        c.close()


def default_name(encrypt: bool = True) -> str:
    return f"VidDown_{time.strftime('%Y-%m-%d_%H-%M')}{dtb.EXT if encrypt else '.zip'}"


def create(data: Path, out: Path | None = None, include_thumbs: bool = False, encrypt: bool = True) -> Path:
    """Vytvoří zálohu (výchozí je šifrovaný `.dtb`). Bez `out` ji uloží do dočasného souboru (volající ho smaže)."""
    import platform

    from . import __version__
    data = Path(data)
    db = data / "viddown.db"
    if not db.exists():
        raise BackupError("databáze neexistuje, není co zálohovat")
    if out is None:
        fd, name = tempfile.mkstemp(suffix=dtb.EXT if encrypt else ".zip", prefix="viddown-backup-")
        os.close(fd)
        out = Path(name)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="vdbk-"))
    # nešifrovaný ZIP se skládá lokálně; do cílové složky (často síťové) jde jen hotový šifrovaný soubor
    part = (tmp / "backup.zip") if encrypt else out.with_name(out.name + ".part")
    try:
        part.unlink(missing_ok=True)
        part.touch(mode=0o600)               # nešifrovaná záloha nese hesla a tokeny: jen pro vlastníka (jinak 644 podle umask)
        snap = tmp / "viddown.db"
        schema = _snapshot(db, snap)
        man = {"format": FORMAT, "created": int(time.time()), "app_version": __version__, "schema_version": schema,
               "platform": platform.system(), "include_thumbs": include_thumbs, **_info(snap)}
        try:   # cílová složka ze zálohovaných nastavení: přesně tu je potřeba při přesunu na jiný stroj přepsat
            man["download_dir"] = json.loads((data / "settings.json").read_text("utf-8")).get("download_dir") or None
        except (OSError, ValueError):
            man["download_dir"] = None
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("backup.json", json.dumps(man, ensure_ascii=False, indent=1))
            zf.write(snap, "viddown.db")
            for name in FILES:
                p = data / name
                if p.is_file():
                    zf.write(p, name)
            if include_thumbs and (data / "thumbs").is_dir():
                for p in sorted((data / "thumbs").iterdir()):
                    if p.is_file():
                        zf.write(p, f"thumbs/{p.name}")
            if include_thumbs and (data / OCR_PICS).is_dir():               # obrázky historie OCR (pravidla a profily jsou v databázi vždy)
                for p in sorted((data / OCR_PICS).iterdir()):
                    if p.is_file() and OCR_PIC_NAME.match(p.name):
                        zf.write(p, f"{OCR_PICS}/{p.name}")
        if encrypt:
            enc = out.with_name(out.name + ".enc")
            dtb.encrypt_file(part, enc)          # klíč zabudovaný v aplikaci
            os.replace(enc, out)
            part.unlink(missing_ok=True)
        else:
            os.replace(part, out)
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        part.unlink(missing_ok=True)
        out.with_name(out.name + ".enc").unlink(missing_ok=True)


@contextlib.contextmanager
def _plain_zip(path: Path, key: str | None = None, data: Path | None = None):
    """Obyčejný ZIP ze zálohy: `.dtb` se dešifruje do dočasného souboru (klíčem této instalace, případně zadaným klíčem
    záloh jiné instalace), ZIP se použije přímo."""
    path = Path(path)
    if not dtb.is_dtb(path):
        yield path
        return
    fd, name = tempfile.mkstemp(suffix=".zip", prefix="vdbk-")
    os.close(fd)
    tmp = Path(name)
    try:
        try:
            keys = [dtb.parse_key(key)] if key else []
            dtb.decrypt_file(path, tmp, keys)
        except dtb.KeyNeeded as e:
            raise KeyNeededError(str(e)) from e
        except dtb.DtbError as e:
            raise BackupError(str(e)) from e
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def validate(path: Path, key: str | None = None, data: Path | None = None) -> dict:
    """Ověří zálohu (`.dtb` i ZIP): struktura, bezpečné názvy, velikost, integrita databáze, verze schématu."""
    with _plain_zip(path, key, data) as zp:
        return _validate_zip(zp)


def _validate_zip(zip_path: Path) -> dict:
    from .db import MIGRATIONS
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as e:
        raise BackupError(f"soubor není platná záloha: {e}") from e
    with zf:
        total = 0
        for i in zf.infolist():
            n = i.filename
            ok = n in ("backup.json", "viddown.db") or n in FILES or (
                n.startswith("thumbs/") and "/" not in n[7:] and n[7:] and ".." not in n) or (
                n.startswith(OCR_PICS + "/") and bool(OCR_PIC_NAME.match(n[len(OCR_PICS) + 1:])))
            if not ok and not n.endswith("/"):
                raise BackupError(f"záloha obsahuje nečekaný soubor: {n}")
            if (i.external_attr >> 16) & 0o170000 == 0o120000:
                raise BackupError(f"záloha obsahuje odkaz: {n}")
            if n == "viddown.db" and i.file_size > MAX_DB_BYTES:
                raise BackupError("databáze v záloze je příliš velká")
            total += i.file_size
        if total > MAX_TOTAL_BYTES:
            raise BackupError("záloha je příliš velká")
        try:
            man = json.loads(zf.read("backup.json").decode("utf-8"))
        except (KeyError, ValueError) as e:
            raise BackupError("v záloze chybí backup.json (není to záloha VidDown)") from e
        if int(man.get("format", 0)) > FORMAT:
            raise BackupError("záloha je z novější verze VidDown, aktualizujte aplikaci")
        names = zf.namelist()
        if "viddown.db" not in names:
            raise BackupError("v záloze chybí databáze")
        tmp = Path(tempfile.mkdtemp(prefix="vdbk-"))
        try:
            zf.extract("viddown.db", tmp)
            c = sqlite3.connect(tmp / "viddown.db")
            try:
                integ = c.execute("pragma integrity_check").fetchone()[0]
                have = c.execute("pragma user_version").fetchone()[0]
            except sqlite3.Error as e:
                raise BackupError(f"databáze v záloze je poškozená: {e}") from e
            finally:
                c.close()
            if integ != "ok":
                raise BackupError(f"databáze v záloze je poškozená ({integ})")
            if have > MIGRATIONS[-1][0]:
                raise BackupError(f"záloha je z novější verze (schéma {have}, tato verze umí nejvýše {MIGRATIONS[-1][0]}); "
                                  "aktualizujte aplikaci")
            man.setdefault("schema_version", have)
            man.update({k: v for k, v in _info(tmp / "viddown.db").items() if k not in man})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        man["files"] = [n for n in FILES if n in names]
    return man


def _remap_all(data: Path, old: str, new: str) -> dict:
    """Přepíše začátek cest po přesunu na jiný stroj: historie, cílové složky odběrů a úloh, složky v nastavení."""
    old, new = old.rstrip("/"), new.rstrip("/")
    if not old:
        raise BackupError("stará cesta je prázdná")
    like = (old, len(old) + 1, old + "/")
    n = {"filepath": 0, "target_dir": 0, "folder": 0, "settings": 0}
    c = sqlite3.connect(Path(data) / "viddown.db")
    try:
        def cols(t):
            return {r[1] for r in c.execute(f"pragma table_info({t})")}
        for table, col, key in (("jobs", "filepath", "filepath"), ("jobs", "target_dir", "target_dir"),
                                ("subscriptions", "folder", "folder")):
            if col in cols(table):
                n[key] = c.execute(f"update {table} set {col}=? || substr({col}, ?) where {col} is not null and "
                                   f"({col}=? or substr({col},1,?)=?)", (new, len(old) + 1, old, len(old) + 1, old + "/")).rowcount
        c.commit()
    finally:
        c.close()
    sp = Path(data) / "settings.json"
    if sp.is_file():
        try:
            st = json.loads(sp.read_text("utf-8"))
        except ValueError:
            st = {}
        for k in ("download_dir", "temp_dir"):
            v = st.get(k)
            if isinstance(v, str) and (v == old or v.startswith(old + "/")):
                st[k] = new + v[len(old):]
                n["settings"] += 1
        if n["settings"]:
            sp.write_text(json.dumps(st, ensure_ascii=False, indent=2), "utf-8")
    return n


def _keep_old(src: Path, bak: Path) -> None:
    """Zachová dosavadní soubor před přepsáním (hardlink, jinak kopie)."""
    bak.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, bak)
    except OSError:
        shutil.copy2(src, bak)


def _rollback(data: Path, keep: Path, done: list[str]) -> None:
    """Vrátí dosavadní stav po nezdařené obnově (u souborů, které dřív nebyly, se nový soubor smaže)."""
    for name in reversed(done):
        bak, dst = keep / name, data / name
        try:
            if bak.exists():
                os.replace(bak, dst)
            else:
                dst.unlink(missing_ok=True)
        except OSError as e:
            log.error("návrat po neúspěšné obnově: %s: %s", name, e)


def apply(data: Path, zip_path: Path, remap: tuple[str, str] | None = None, key: str | None = None) -> dict:
    """Obnoví data ze zálohy. Dosavadní stav uloží do `<data>/restore/before-<čas>/`. Aplikace nesmí běžet."""
    data = Path(data)
    man = validate(zip_path, key, data)
    before = _rdir(data) / f"before-{time.strftime('%Y%m%d-%H%M%S')}"
    before.mkdir(parents=True, exist_ok=True)
    db = data / "viddown.db"
    if db.exists():
        _snapshot(db, before / "viddown.db")
    for name in FILES:
        if (data / name).is_file():
            shutil.copy2(data / name, before / name)
    with _plain_zip(zip_path, key, data) as zp, zipfile.ZipFile(zp) as zf:
        names = [n for n in zf.namelist() if n != "backup.json" and not n.endswith("/")]
        incoming = before / ".incoming"                              # celá záloha se nejdřív rozbalí stranou
        for name in names:
            dest = incoming / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(name) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
        keep = before / ".replaced"                                  # dosavadní soubory (hardlink, jinak kopie) pro případ návratu
        done: list[str] = []
        old_pics = data / OCR_PICS                                   # obrázky historie OCR patří k obnovované databázi: dosavadní odsunout
        moved_pics = before / "ocr-pictures"
        try:
            if old_pics.is_dir():
                os.replace(old_pics, moved_pics)
            for name in ("viddown.db-wal", "viddown.db-shm"):        # zbytky staré databáze se nesmí přimíchat k nové
                if (data / name).exists():
                    _keep_old(data / name, keep / name)
                    done.append(name)
                    (data / name).unlink()
            for name in names:
                dst = data / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    _keep_old(dst, keep / name)
                done.append(name)
                os.replace(incoming / name, dst)
                if name in ("secrets.json", "cookies.txt"):
                    os.chmod(dst, 0o600)
        except BaseException:
            _rollback(data, keep, done)
            if moved_pics.is_dir():                                  # obrázky OCR zpět na původní místo
                shutil.rmtree(old_pics, ignore_errors=True)
                try:
                    os.replace(moved_pics, old_pics)
                except OSError as e:
                    log.error("návrat obrázků OCR po neúspěšné obnově: %s", e)
            raise
        shutil.rmtree(incoming, ignore_errors=True)
        shutil.rmtree(keep, ignore_errors=True)
    res = {"ok": True, "at": time.time(), "manifest": man, "before": str(before), "remap": None}
    if remap and remap[0]:
        res["remap"] = _remap_all(data, *remap)
    olds = sorted(p for p in _rdir(data).glob("before-*") if p.is_dir())
    for p in olds[:-KEEP_BEFORE]:
        shutil.rmtree(p, ignore_errors=True)
    return res


# --- obnova za běhu: příprava a provedení při startu -------------------------------------------
def stage(data: Path, zip_path: Path, key: str | None = None) -> dict:
    """Ověří zálohu a připraví ji k obnově při dalším startu. Nic zatím nemění. Šifrovaná záloha se uloží znovu zašifrovaná
    (klíčem aplikace), takže obnova při startu nepotřebuje případný klíč zálohy z verze 0.2.0."""
    data = Path(data)
    with _plain_zip(zip_path, key, data) as zp:
        man = _validate_zip(zp)
        d = _rdir(data)
        d.mkdir(parents=True, exist_ok=True)
        dst = d / "pending.zip"
        if dtb.is_dtb(zip_path):                                     # i připravená obnova zůstane šifrovaná (klíčem této instalace)
            dtb.encrypt_file(zp, dst)
        else:
            shutil.copyfile(zp, dst)
    (d / "pending.json").write_text(json.dumps({"manifest": man, "remap": None, "staged": time.time()},
                                               ensure_ascii=False), "utf-8")
    return man


def pending(data: Path) -> dict | None:
    d = _rdir(data)
    if not (d / "pending.zip").is_file():
        return None
    try:
        return json.loads((d / "pending.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {"manifest": None, "remap": None}


def set_remap(data: Path, old: str, new: str) -> None:
    d = _rdir(data)
    p = pending(data)
    if p is None:
        raise BackupError("není připravená žádná záloha k obnově")
    p["remap"] = [old.strip(), new.strip()] if old.strip() and new.strip() else None
    (d / "pending.json").write_text(json.dumps(p, ensure_ascii=False), "utf-8")


def clear_pending(data: Path) -> None:
    for n in ("pending.zip", "pending.json"):
        (_rdir(data) / n).unlink(missing_ok=True)


def last_result(data: Path) -> dict | None:
    try:
        return json.loads((_rdir(data) / "last.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None


def apply_pending(data: Path) -> dict | None:
    """Volá se při startu před otevřením databáze. Provede připravenou obnovu a zapíše výsledek."""
    data = Path(data)
    p = pending(data)
    if p is None:
        return None
    zp = _rdir(data) / "pending.zip"
    try:
        remap = tuple(p["remap"]) if p.get("remap") else None
        res = apply(data, zp, remap)
    except Exception as e:  # noqa: BLE001 – chybná záloha nesmí zabránit startu; zůstanou stará data
        res = {"ok": False, "at": time.time(), "error": str(e), "manifest": p.get("manifest")}
    clear_pending(data)
    (_rdir(data)).mkdir(parents=True, exist_ok=True)
    (_rdir(data) / "last.json").write_text(json.dumps(res, ensure_ascii=False), "utf-8")
    return res
