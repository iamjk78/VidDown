"""Předzpracování obrázku pro OCR (menu OCR, sekce 32 plánu): otočení, odstíny šedi, prahování, inverze, zvětšení.

Vše přes ffmpeg (Pillow v projektu není). Implementuje agent A.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROTATIONS = ("r0", "r90", "r270")          # 180° se nezkouší: text nikdy není vzhůru nohama
MODES = ("plain", "gray", "bin", "inv")
UPSCALE_BELOW = 600                         # užší obrázky se před čtením zvětší 2×


def _filters(variant: str) -> list[str]:
    rot, sep, mode = variant.partition("+")
    if not sep or rot not in ROTATIONS or mode not in MODES:
        raise ValueError(f"neznámá varianta: {variant}")
    vf = {"r0": [], "r90": ["transpose=1"], "r270": ["transpose=2"]}[rot]          # transpose=1 = 90° po směru hodin
    vf.append(f"scale='if(lt(iw,{UPSCALE_BELOW}),iw*2,iw)':-2:flags=lanczos")      # zvětšení 2× jen u úzkých obrázků
    if mode == "gray":
        vf.append("format=gray")
    elif mode == "bin":
        vf += ["format=gray", "lut=y='if(gte(val,128),255,0)'"]                    # práh na polovině rozsahu
    elif mode == "inv":
        vf += ["format=gray", "negate"]
    return vf


def prepare(src: Path, dst: Path, variant: str, ffmpeg: str) -> Path:
    """Vytvoří `dst` (PNG) z `src` podle varianty „r90+gray“. Vrací `dst`. Vyhodí ocr.OcrError (neznámá varianta: ValueError)."""
    from . import ocr                       # líně, aby nevznikl cyklus importů
    vf = _filters(variant)
    cmd = [ffmpeg, "-v", "error", "-y", "-i", str(src), "-frames:v", "1", "-vf", ",".join(vf), str(dst)]
    try:
        subprocess.run(cmd, capture_output=True, timeout=ocr.TIMEOUT, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        raise ocr.OcrError(f"převod obrázku selhal: {e}") from e
    if not dst.is_file():
        raise ocr.OcrError("převod obrázku nevytvořil soubor")
    return dst


def osd_rotation(path: Path, exe: str) -> int | None:
    """Natočení textu podle tesseractu (`--psm 0`): 0, 90 nebo 270; 180 a neúspěch = None.

    Hodnota je otočení po směru hodin, které text narovná („Rotate: N“); proto přímo odpovídá variantě rN.
    Chybí-li řádek Rotate, použije se „Orientation in degrees“ (aktuální natočení), tedy (360 − N) % 360."""
    from . import ocr
    try:
        r = subprocess.run([exe, str(path), "stdout", "--psm", "0"], capture_output=True, text=True, timeout=ocr.TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    m = re.search(r"^\s*Rotate:\s*(\d+)", r.stdout, re.M)
    if m:
        deg = int(m.group(1)) % 360
    else:
        m = re.search(r"^\s*Orientation in degrees:\s*(\d+)", r.stdout, re.M)
        if not m:
            return None
        deg = (360 - int(m.group(1))) % 360
    return deg if deg in (0, 90, 270) else None
