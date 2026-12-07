"""Čtení textu v miniaturách katalogu (OCR, experimentální). Používá nainstalovaný program tesseract; bez něj funkce nic nedělá.

Výsledek je text přečtený z obrázku. Slova s nízkou jistotou (pod MIN_CONF) se zahodí, aby se do panelu nedostal šum.
"""
from __future__ import annotations

import csv
import io
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

MIN_CONF = 60          # nejnižší jistota slova (0–100), pod ní se slovo zahodí
MAX_CHARS = 2000       # horní mez délky uloženého textu
TIMEOUT = 30           # s na jednu miniaturu
PREFERRED = ("ces", "eng")
NATIVE = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff")   # formáty, které tesseract čte bez převodu

_langs: dict[str, str] = {}

# --- menu OCR (sekce 32 plánu): výsledek s jistotou a varianty předzpracování ------------------------------
# Varianty: otočení r0 | r90 | r270 (text nikdy není vzhůru nohama) × úprava plain | gray | bin | inv, zápis „r90+gray“.
VARIANTS: list[str] = [f"{r}+{m}" for r in ("r0", "r90", "r270") for m in ("plain", "gray", "bin", "inv")]
GOOD_ENOUGH = 85.0     # jistota, při které se další varianty nezkoušejí


@dataclass
class OcrResult:
    text: str                      # ponechaná slova po řádcích
    confidence: float | None       # vážený průměr jistoty ponechaných slov (0–100); None = žádné slovo
    dropped: int                   # počet slov vyřazených pod MIN_CONF
    variant: str                   # varianta, ze které výsledek pochází („r0+plain“)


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


def parse_tsv(tsv: str) -> tuple[str, float | None, int]:
    """Z výstupu `tesseract … tsv` vrátí (text po řádcích, jistota, počet vyřazených slov).

    Ponechá se slovo s jistotou aspoň MIN_CONF a s písmenem či číslicí; jistota je průměr `conf` ponechaných slov
    vážený počtem znaků (None, když žádné nezbylo). `dropped` = neprázdná slova s jistotou pod MIN_CONF."""
    lines: dict[tuple[str, str, str], list[str]] = {}
    num = den = 0.0
    dropped = 0
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row.get("level") != "5":                              # 5 = slovo (ostatní úrovně jsou bloky a řádky)
            continue
        txt = (row.get("text") or "").strip()
        try:
            conf = float(row.get("conf") or -1)
        except ValueError:
            continue
        if not txt:
            continue
        if conf < MIN_CONF:
            dropped += 1
            continue
        if not any(ch.isalnum() for ch in txt):
            continue
        key = (row.get("block_num", ""), row.get("par_num", ""), row.get("line_num", ""))
        lines.setdefault(key, []).append(txt)
        num += conf * len(txt)
        den += len(txt)
    text = "\n".join(" ".join(ws) for ws in lines.values())[:MAX_CHARS].strip()
    return text, (num / den if den else None), dropped


def words_to_text(tsv: str) -> str:
    """Z výstupu `tesseract … tsv` poskládá řádky textu; slova pod MIN_CONF a bez písmen či číslic se vynechají."""
    return parse_tsv(tsv)[0]


def read(path: Path, exe: str, lang: str, ffmpeg: str | None = None, variant: str = "r0+plain") -> OcrResult:
    """Přečte obrázek v jedné variantě. Vyhodí OcrError, u neznámé varianty ValueError.

    Každá varianta (i `r0+plain`) jde přes ocrprep.prepare (ffmpeg, první snímek, zvětšení 2× u úzkých obrázků).
    Bez ffmpeg se čte jen `r0+plain` a jen formáty, které tesseract umí přímo (png, jpg…), bez zvětšení."""
    from . import ocrprep
    if variant not in VARIANTS:
        raise ValueError(f"neznámá varianta: {variant}")
    if not path.is_file():
        raise OcrError("miniatura chybí")
    with tempfile.TemporaryDirectory(prefix="viddown-ocr-") as tmp:
        src = path
        if ffmpeg:
            src = ocrprep.prepare(path, Path(tmp) / "prep.png", variant, ffmpeg)
        elif variant != "r0+plain" or path.suffix.lower() not in NATIVE:
            raise OcrError("chybí ffmpeg pro převod miniatury")
        try:
            r = subprocess.run([exe, str(src), "stdout", "-l", lang, "--psm", "11", "tsv"],
                               capture_output=True, text=True, timeout=TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            raise OcrError(f"tesseract selhal: {e}") from e
    if r.returncode != 0:
        raise OcrError((r.stderr or "tesseract skončil s chybou").strip()[:200])
    text, conf, dropped = parse_tsv(r.stdout)
    return OcrResult(text, conf, dropped, variant)


def _alnum(res: OcrResult) -> int:
    return sum(ch.isalnum() for ch in res.text)


def _qualifies(res: OcrResult) -> bool:
    return res.confidence is not None and _alnum(res) >= 3


def _score(res: OcrResult) -> float:
    """Součtová míra: jistota × počet písmen a číslic (krátký šum s vysokou jistotou nepřebije skutečný text)."""
    return (res.confidence or 0.0) * _alnum(res)


def _rotation_of(variant: str) -> str:
    return variant.partition("+")[0]


def _detect_rotation(path: Path, exe: str, ffmpeg: str | None) -> int | None:
    """OSD na připraveném r0+plain PNG (funguje i pro webp a gif); bez ffmpeg jen u formátů čitelných přímo."""
    from . import ocrprep
    if not path.is_file():
        return None
    if not ffmpeg:
        return ocrprep.osd_rotation(path, exe) if path.suffix.lower() in NATIVE else None
    with tempfile.TemporaryDirectory(prefix="viddown-osd-") as tmp:
        try:
            prep = ocrprep.prepare(path, Path(tmp) / "osd.png", "r0+plain", ffmpeg)
        except OcrError:
            return None
        return ocrprep.osd_rotation(prep, exe)


ROTATION_MARGIN = 1.25    # otočená varianta musí mít aspoň 1,25× skóre nejlepší r0, ledaže ji potvrdilo OSD
MIN_STOP_CHARS = 6        # tolik písmen či číslic musí mít výsledek, aby se kvůli němu přestalo zkoušet


def read_best(path: Path, exe: str, lang: str, ffmpeg: str | None = None, order: list[str] | None = None,
              all_variants: bool = True, *, stop_early: bool = True) -> tuple[OcrResult, list[OcrResult]]:
    """Zkusí varianty v pořadí `order` (jinak VARIANTS; bez `all_variants` jen r0+plain).
    Vrací (nejlepší, všechny vyzkoušené).

    Nejlepší = nejvyšší skóre (jistota × počet písmen a číslic) mezi výsledky s aspoň třemi znaky textu; otočená
    varianta (r90/r270) porazí nejlepší r0 jen se skóre ≥ ROTATION_MARGIN × skóre r0, ledaže stejné otočení nahlásilo
    OSD. Když žádný výsledek nevyhoví, první výsledek.

    `order` jsou varianty zkoušené jako první, ostatní z VARIANTS následují ve výchozím pořadí. Bez `order`
    se zkusí tesseract OSD (na připraveném r0+plain PNG) a varianty s odpovídajícím otočením jdou první.
    Varianta, která selže, se přeskočí; selžou-li všechny, vyhodí se poslední chyba.
    Předčasně se skončí (pokud `stop_early`), jen když výsledek dosáhl GOOD_ENOUGH a má aspoň MIN_STOP_CHARS znaků."""
    if order is not None:
        bad = [v for v in order if v not in VARIANTS]
        if bad:
            raise ValueError(f"neznámá varianta: {bad[0]}")
    osd: int | None = None
    if not all_variants:
        seq = ["r0+plain"]
    else:
        if order is None:
            osd = _detect_rotation(path, exe, ffmpeg)
            order = [v for v in VARIANTS if osd in (90, 270) and v.startswith(f"r{osd}+")]
        seq = list(dict.fromkeys(order)) + [v for v in VARIANTS if v not in order]
    tried: list[OcrResult] = []
    err: OcrError | None = None
    for v in seq:
        try:
            res = read(path, exe, lang, ffmpeg, v)
        except OcrError as e:
            err = e
            continue
        tried.append(res)
        if stop_early and _qualifies(res) and res.confidence >= GOOD_ENOUGH and _alnum(res) >= MIN_STOP_CHARS:
            break
    if not tried:
        raise err or OcrError("čtení se nepovedlo")
    good = [r for r in tried if _qualifies(r)]
    if not good:
        return tried[0], tried
    r0 = max((_score(r) for r in good if _rotation_of(r.variant) == "r0"), default=0.0)
    ok = [r for r in good if _rotation_of(r.variant) == "r0" or osd in (90, 270) and _rotation_of(r.variant) == f"r{osd}"
          or _score(r) >= ROTATION_MARGIN * r0]
    best = max(ok, key=_score)          # max bere při shodě první, tedy dřívější varianta
    return best, tried


def recognize(path: Path, exe: str, lang: str, ffmpeg: str | None = None) -> str:
    """Přečte text v obrázku (varianta r0+plain). Formáty, které tesseract nečte přímo (webp, gif), se nejdřív převedou na PNG."""
    return read(path, exe, lang, ffmpeg, "r0+plain").text
