"""Archiv captch Keep2Share: každý obrázek captchy se uloží do <data>/captcha/ dřív, než se pošle do Telegramu.

V databázi je jen číslo položky, čas, stav odeslání a cesta. Text odpovědi se nikde neukládá.
Nejnovější cesta se zapisuje do nastavení `path_to_picture`.
"""
from __future__ import annotations

import logging
import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path

log = logging.getLogger("viddown.captcha")

FOLDER = "captcha"
JPEG_MAGIC = b"\xff\xd8\xff"
JPEG_PREFIX = "captcha-"                          # JPEG kopie v New_pictures (nepatří do záznamů OCR)


def folder(data: Path) -> Path:
    return Path(data) / FOLDER


def _under_folder(data: Path, path: str) -> bool:
    """Jen soubory uvnitř složky archivu (ochrana před smazáním nebo čtením cizího souboru)."""
    try:
        Path(path).resolve().relative_to(folder(data).resolve())
        return True
    except (ValueError, OSError):
        return False


def to_jpeg(image: bytes, ffmpeg: str | None = None) -> bytes | None:
    """JPEG z obrázku: JPEG se vrátí beze změny, jiné formáty převede ffmpeg. None = nejde převést."""
    if image[:3] == JPEG_MAGIC:
        return image
    exe = ffmpeg or shutil.which("ffmpeg")
    if not exe or not image:
        return None
    try:
        r = subprocess.run([exe, "-v", "error", "-i", "pipe:0", "-f", "image2", "-c:v", "mjpeg", "-q:v", "2", "pipe:1"],
                           input=image, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 and r.stdout[:3] == JPEG_MAGIC else None


def save_jpeg_copy(data: Path, job_id: int, image: bytes, ffmpeg: str | None = None) -> str | None:
    """Uloží JPEG kopii captchy do <data>/ocr/New_pictures. Archiv (původní soubor) tím není dotčen."""
    from . import ocrjobs
    jpg = to_jpeg(image, ffmpeg)
    if jpg is None:
        log.warning("captcha: JPEG kopii nelze vytvořit (chybí ffmpeg nebo nepodporovaný formát)")
        return None
    d = ocrjobs.new_dir(data)
    d.mkdir(parents=True, exist_ok=True)
    name = f"{JPEG_PREFIX}{time.strftime('%Y%m%d-%H%M%S')}-{int(job_id or 0)}-{secrets.token_hex(3)}.jpg"
    path = d / name
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_bytes(jpg)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return str(path)


def save(db, settings, data: Path, job_id: int, image: bytes, ffmpeg: str | None = None) -> int | None:
    """Uloží obrázek a vrátí číslo záznamu (None = archiv je vypnutý nebo se zápis nepovedl; chyba nesmí zastavit captchu).
    Původní obrázek zůstává v archivu; navíc se uloží JPEG kopie do New_pictures (její selhání archiv neruší)."""
    if not settings.get("captcha_archive", True):
        return None
    try:
        d = folder(data)
        d.mkdir(parents=True, exist_ok=True)
        now = time.time()
        name = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-{int(job_id or 0)}-{secrets.token_hex(3)}.png"
        path = d / name
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(image)
        os.replace(tmp, path)
        with db.conn() as c:
            rid = c.execute("insert into captcha_archive(job_id, created_at, sent, path, size) values(?,?,0,?,?)",
                            (int(job_id or 0), now, str(path), len(image))).lastrowid
        settings.update({"path_to_picture": str(path)})
        try:
            save_jpeg_copy(data, job_id, image, ffmpeg)
        except Exception:  # noqa: BLE001 - kopie v New_pictures nesmí shodit archiv
            log.exception("captcha: JPEG kopie selhala")
        prune(db, settings, data)
        return rid
    except Exception:  # noqa: BLE001 - archiv nesmí shodit Keep2Share
        log.exception("captcha: uložení do archivu selhalo")
        return None


def mark_sent(db, rid: int | None) -> None:
    if rid:
        with db.conn() as c:
            c.execute("update captcha_archive set sent=1 where id=?", (rid,))


def prune(db, settings, data: Path) -> int:
    """Smaže obrázky starší než captcha_archive_days (nastavení i jeden soubor v archivu na zápis)."""
    try:
        days = max(1, int(settings.get("captcha_archive_days", 30) or 30))
    except (TypeError, ValueError):
        days = 30
    limit = time.time() - days * 86400
    _prune_jpeg_copies(db, data, limit)
    rows = db.query("select id, path from captcha_archive where created_at < ?", (limit,))
    n = _delete(db, data, rows)
    if n:
        _sync_latest(db, settings)
    return n


def _prune_jpeg_copies(db, data: Path, limit: float) -> None:
    """Smaže JPEG kopie captch starší než captcha_archive_days: v New_pictures i v Processed_picture (tam je přesune skener OCR).
    U záznamu OCR se pak vynuluje cesta k obrázku; přečtený text v historii zůstane."""
    from . import ocrjobs
    for d in (ocrjobs.new_dir(data), ocrjobs.processed_dir(data)):
        if not d.is_dir():
            continue
        for f in d.glob(f"{JPEG_PREFIX}*.jpg"):
            try:
                if f.stat().st_mtime >= limit:
                    continue
                f.unlink()
            except OSError:
                log.warning("captcha: kopii %s nejde smazat", f.name)
                continue
            with db.conn() as c:
                c.execute("update ocr_jobs set picture=null where picture=?", (f"{ocrjobs.PROCESSED_DIR}/{f.name}",))


def list_items(db, limit: int = 50, offset: int = 0) -> dict:
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    total = db.query("select count(*) n from captcha_archive")[0]["n"]
    rows = db.query("select id, job_id, created_at, sent, path, size from captcha_archive order by created_at desc, id desc limit ? offset ?",
                    (limit, offset))
    return {"total": total, "items": rows}


def path_of(db, rid: int) -> str | None:
    rows = db.query("select path from captcha_archive where id=?", (rid,))
    return rows[0]["path"] if rows else None


def _delete(db, data: Path, rows: list[dict]) -> int:
    n = 0
    for r in rows:
        if _under_folder(data, r["path"]):
            try:
                Path(r["path"]).unlink(missing_ok=True)
            except OSError:
                log.warning("captcha: soubor %s nejde smazat", r["path"])
        with db.conn() as c:
            n += c.execute("delete from captcha_archive where id=?", (r["id"],)).rowcount
    return n


def delete(db, data: Path, settings, ids: list[int] | None = None, everything: bool = False) -> int:
    """Smaže vybrané záznamy s obrázky, nebo všechny. Vrací počet smazaných."""
    if everything:
        rows = db.query("select id, path from captcha_archive")
    else:
        clean = sorted({int(i) for i in ids or [] if isinstance(i, int) and not isinstance(i, bool)})
        if not clean:
            return 0
        marks = ",".join("?" * len(clean))
        rows = db.query(f"select id, path from captcha_archive where id in ({marks})", clean)
    n = _delete(db, data, rows)
    if n:
        _sync_latest(db, settings)
    return n


def _sync_latest(db, settings) -> None:
    """path_to_picture ukazuje na nejnovější zbývající obrázek (prázdné, když žádný není)."""
    settings.update({"path_to_picture": latest(db) or ""})


def latest(db) -> str | None:
    rows = db.query("select path from captcha_archive order by created_at desc, id desc limit 1")
    return rows[0]["path"] if rows else None


def zip_bytes(db, data: Path, ids: list[int]) -> bytes:
    """Vybrané obrázky jako ZIP (pro stažení v prohlížeči)."""
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rid in ids:
            p = path_of(db, rid)
            if p and _under_folder(data, p) and Path(p).is_file():
                z.write(p, arcname=Path(p).name)
    return buf.getvalue()
