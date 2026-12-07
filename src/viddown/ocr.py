"""Čtení textu v miniaturách katalogu (OCR, experimentální). Používá nainstalovaný program tesseract; bez něj funkce nic nedělá.

Výsledek je text přečtený z obrázku. Slova s nízkou jistotou (pod MIN_CONF) se zahodí, aby se do panelu nedostal šum.
"""
from __future__ import annotations

import csv
import io
import shutil
import subprocess
import tempfile
from pathlib import Path

MIN_CONF = 60          # nejnižší jistota slova (0–100), pod ní se slovo zahodí
MAX_CHARS = 2000       # horní mez délky uloženého textu
TIMEOUT = 30           # s na jednu miniaturu
PREFERRED = ("ces", "eng")
NATIVE = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff")   # formáty, které tesseract čte bez převodu

_langs: dict[str, str] = {}


class OcrError(Exception):
    """Čtení se nepovedlo (program selhal, vypršel čas, obrázek nejde převést)."""


def binary() -> str | None:
    """Cesta k tesseractu v PATH, jinak None (funkce se pak nezapíná)."""
    return shutil.which("tesseract")


def langs(exe: str) -> str | None:
    """Jazyky z PREFERRED, které tesseract má nainstalované (např. `ces+eng`); None, když žádný."""
    if exe in _langs:
        return _langs[exe]
    try:
        out = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    have = {ln.strip() for ln in out.splitlines()[1:]}          # první řádek je hlavička „List of available languages“
    use = "+".join(x for x in PREFERRED if x in have)
    if use:
        _langs[exe] = use
    return use or None


def words_to_text(tsv: str) -> str:
    """Z výstupu `tesseract … tsv` poskládá řádky textu; slova pod MIN_CONF a bez písmen či číslic se vynechají."""
    lines: dict[tuple[str, str, str], list[str]] = {}
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row.get("level") != "5":                              # 5 = slovo (ostatní úrovně jsou bloky a řádky)
            continue
        txt = (row.get("text") or "").strip()
        try:
            conf = float(row.get("conf") or -1)
        except ValueError:
            continue
        if not txt or conf < MIN_CONF or not any(ch.isalnum() for ch in txt):
            continue
        key = (row.get("block_num", ""), row.get("par_num", ""), row.get("line_num", ""))
        lines.setdefault(key, []).append(txt)
    text = "\n".join(" ".join(ws) for ws in lines.values())
    return text[:MAX_CHARS].strip()


def recognize(path: Path, exe: str, lang: str, ffmpeg: str | None = None) -> str:
    """Přečte text v obrázku. Formáty, které tesseract nečte přímo (webp, gif), se nejdřív převedou na PNG (první snímek)."""
    if not path.is_file():
        raise OcrError("miniatura chybí")
    with tempfile.TemporaryDirectory(prefix="viddown-ocr-") as tmp:
        src = path
        if path.suffix.lower() not in NATIVE:
            if not ffmpeg:
                raise OcrError("chybí ffmpeg pro převod miniatury")
            src = Path(tmp) / "thumb.png"
            try:
                subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(path), "-frames:v", "1", str(src)],
                               capture_output=True, timeout=TIMEOUT, check=True)
            except (OSError, subprocess.SubprocessError) as e:
                raise OcrError(f"převod miniatury selhal: {e}") from e
        try:
            r = subprocess.run([exe, str(src), "stdout", "-l", lang, "--psm", "11", "tsv"],
                               capture_output=True, text=True, timeout=TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            raise OcrError(f"tesseract selhal: {e}") from e
    if r.returncode != 0:
        raise OcrError((r.stderr or "tesseract skončil s chybou").strip()[:200])
    return words_to_text(r.stdout)
