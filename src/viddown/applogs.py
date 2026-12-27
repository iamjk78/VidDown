"""Historie aplikačního logu (`logs/viddown.log` a jeho rotované kopie): čtení s filtrem, mazání starších záznamů, export.

Záznam začíná řádkem `RRRR-MM-DD HH:MM:SS,mmm ÚROVEŇ jméno: zpráva`; následující řádky bez času (třeba traceback) patří k němu.
Čas v logu je místní čas procesu (u kontejneru podle jeho časového pásma), stejný jako `datetime.now()`.
"""
from __future__ import annotations

import collections
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Iterator

LOG_NAME = "viddown.log"
HEAD = re.compile(r"^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2}),\d{3} (DEBUG|INFO|WARNING|ERROR|CRITICAL) ")
LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
MAX_SHOWN = 10000


def log_files(data: Path) -> list[Path]:
    """Soubory logu od nejstaršího po nejnovější (`viddown.log.3` … `viddown.log`)."""
    d = Path(data) / "logs"
    rot = sorted((p for p in d.glob(LOG_NAME + ".*") if p.suffix[1:].isdigit()), key=lambda p: -int(p.suffix[1:]))
    live = d / LOG_NAME
    return rot + ([live] if live.exists() else [])


def _stamp(m: re.Match) -> float:
    y, mo, d, h, mi, s = (int(x) for x in m.groups()[:6])
    try:
        return time.mktime((y, mo, d, h, mi, s, 0, 0, -1))
    except (OverflowError, ValueError):
        return 0.0


def _entries(files: list[Path]) -> Iterator[tuple[float | None, str, str, str]]:
    """Záznamy (čas, úroveň, text, soubor) po jednom; víceřádkové záznamy se spojí (i přes hranici rotovaných souborů)."""
    cur: list[str] = []
    ts: float | None = None
    level = ""
    src = ""
    for f in files:
        try:
            fh = open(f, encoding="utf-8", errors="replace", newline="")
        except OSError:
            continue
        with fh:
            for line in fh:
                m = HEAD.match(line)
                if m:
                    if cur:
                        yield ts, level, "".join(cur), src
                    cur, ts, level, src = [line], _stamp(m), m.group(7), f.name
                else:
                    cur.append(line)
    if cur:
        yield ts, level, "".join(cur), src


def _wanted(ts, level, text, since: float | None, min_level: int, q: str) -> bool:
    if since is not None and (ts is None or ts < since):
        return False
    if min_level and LEVELS.get(level, 0) < min_level:
        return False
    return not q or q in text.lower()


def _since(hours: float | None) -> float | None:
    return time.time() - float(hours) * 3600 if hours and float(hours) > 0 else None


def _recent_files(files: list[Path], since: float | None) -> list[Path]:
    """Při filtru stáří vynechá rotované soubory, které se naposledy měnily před začátkem okna (všechny jejich záznamy jsou starší).
    Živý soubor se čte vždy."""
    if since is None:
        return files
    out = []
    for f in files:
        if f.name != LOG_NAME:
            try:
                if f.stat().st_mtime < since:
                    continue
            except OSError:
                continue
        out.append(f)
    return out


def _first_stamp(files: list[Path]) -> float | None:
    """Čas prvního záznamu (nejstaršího v logu); čte se jen začátek souborů."""
    for f in files:
        try:
            with open(f, encoding="utf-8", errors="replace", newline="") as fh:
                for i, line in enumerate(fh):
                    m = HEAD.match(line)
                    if m:
                        return _stamp(m)
                    if i > 1000:
                        break
        except OSError:
            continue
    return None


def read(data: Path, hours: float | None = 24, level: str = "", q: str = "", limit: int = 2000) -> dict:
    """Posledních `limit` záznamů, které vyhovují filtru (stáří v hodinách, nejnižší úroveň, hledaný text)."""
    limit = max(1, min(int(limit or 2000), MAX_SHOWN))
    since, min_level, ql = _since(hours), LEVELS.get((level or "").upper(), 0), (q or "").strip().lower()
    files = log_files(data)
    keep: collections.deque = collections.deque(maxlen=limit)
    matched = 0
    for ts, lv, text, _ in _entries(_recent_files(files, since)):
        if _wanted(ts, lv, text, since, min_level, ql):
            matched += 1
            keep.append({"t": ts, "level": lv, "text": text.rstrip("\n")})
    size = sum(f.stat().st_size for f in files if f.exists())
    return {"entries": list(keep), "matched": matched, "shown": len(keep), "size": size, "files": len(files), "oldest": _first_stamp(files)}


def export(data: Path, hours: float | None = 24, level: str = "", q: str = "") -> Iterator[bytes]:
    """Text pro stažení: všechny vyhovující záznamy, ve stejném tvaru jako v souboru."""
    since, min_level, ql = _since(hours), LEVELS.get((level or "").upper(), 0), (q or "").strip().lower()
    for ts, lv, text, _ in _entries(_recent_files(log_files(data), since)):
        if _wanted(ts, lv, text, since, min_level, ql):
            yield (text if text.endswith("\n") else text + "\n").encode("utf-8")


def _live_handlers(path: Path) -> list[logging.Handler]:
    out = []
    for h in logging.getLogger().handlers:
        base = getattr(h, "baseFilename", None)
        if base and os.path.abspath(base) == os.path.abspath(path):
            out.append(h)
    return out


def clear(data: Path, older_than_hours: float) -> dict:
    """Smaže záznamy starší než zadaná doba (0 = všechny). Vrací {removed, kept}.

    Po celou dobu se drží zámky handlerů živého souboru, takže během mazání nikdo nezapisuje ani nerotuje (seznam souborů se čte až
    pod zámkem). Ponechané záznamy se zapisují po jednom do dočasného souboru (žádný celý log v paměti); rotovaný soubor se pak
    atomicky nahradí, živý se přepíše na místě (handler ho má otevřený) a handlerům se pozice srovná na nový konec souboru."""
    cutoff = time.time() - float(older_than_hours) * 3600 if older_than_hours and float(older_than_hours) > 0 else float("inf")
    removed = kept = 0
    keep_state = True                                         # záznam bez času (začátek souboru) sleduje rozhodnutí předchozího
    handlers = _live_handlers(Path(data) / "logs" / LOG_NAME)
    for h in handlers:
        h.acquire()
    try:
        for h in handlers:
            try:
                h.flush()                                     # rozepsané záznamy z vyrovnávací paměti patří do souboru před přepisem
            except (OSError, ValueError):
                pass
        for f in log_files(data):
            live = f.name == LOG_NAME
            tmp = f.with_name(f.name + ".tmp")
            n_kept = 0
            try:
                with open(tmp, "w", encoding="utf-8", newline="") as out:
                    for ts, lv, text, _ in _entries([f]):
                        keep = keep_state if ts is None else ts >= cutoff
                        if ts is not None:
                            keep_state = keep
                        if keep:
                            out.write(text)
                            n_kept += 1
                        else:
                            removed += 1
                kept += n_kept
                if live:
                    with open(tmp, "rb") as src, open(f, "r+b") as dst:
                        shutil.copyfileobj(src, dst, 1 << 20)
                        dst.truncate()
                    tmp.unlink(missing_ok=True)
                elif n_kept:
                    os.replace(tmp, f)
                else:
                    tmp.unlink(missing_ok=True)
                    f.unlink(missing_ok=True)
            finally:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
        for h in handlers:                                    # RotatingFileHandler počítá velikost z pozice proudu: po zkrácení na nový konec
            stream = getattr(h, "stream", None)
            if stream is not None:
                try:
                    stream.seek(0, 2)
                except (OSError, ValueError):
                    pass
    finally:
        for h in reversed(handlers):
            h.release()
    return {"removed": removed, "kept": kept}
