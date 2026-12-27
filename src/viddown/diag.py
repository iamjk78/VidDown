"""Diagnostika jen pro čtení (pro MCP a hledání příčin): úplný záznam úlohy, archiv stažených, prostředí a odběr.

Pevně dané dotazy, žádný obecný přístup do databáze ani do souborů. Tajné údaje (cookies, hlavičky, tokeny, hesla, adresy s údaji)
se před vydáním nahradí `***`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

from . import __version__
from .util import free_space, mask_proxy

SECRET_KEY = re.compile(r"cookie|authorization|token|passw|secret|session|headers|credential|api[_-]?key", re.I)
LONG = 4000


def redact(v, depth: int = 0):
    """Kopie struktury bez tajných hodnot; dlouhé texty se zkrátí."""
    if depth > 8:
        return "…"
    if isinstance(v, dict):
        return {k: ("***" if SECRET_KEY.search(str(k)) and val not in (None, "", [], {}) else redact(val, depth + 1)) for k, val in v.items()}
    if isinstance(v, (list, tuple)):
        out = [redact(x, depth + 1) for x in v[:200]]
        if len(v) > 200:
            out.append(f"… (+{len(v) - 200})")
        return out
    if isinstance(v, str):
        if "://" in v and "@" in v:
            v = mask_proxy(v)
        return v if len(v) <= LONG else v[:LONG] + f"… (+{len(v) - LONG} znaků)"
    return v


SECRET_PARAM = re.compile(r"([?&;](?:[^=&;#]*(?:cookie|authorization|token|passw|secret|session|credential|api[_-]?key|key|sig|auth)[^=&;#]*)=)[^&;#]*", re.I)


def redact_url(url) -> str | None:
    """Adresa bez přihlašovacích údajů (`u:heslo@host` → `u:***@host`) a bez hodnot tajných parametrů (`?token=…` → `?token=***`)."""
    if not url:
        return url
    return SECRET_PARAM.sub(r"\1***", redact(mask_proxy(str(url))))


def _loads(text):
    if isinstance(text, (dict, list)) or text is None:
        return text
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def _dir_state(p: str | Path | None) -> dict:
    if not p:
        return {"path": None}
    q = Path(p)
    d = {"path": str(q), "exists": q.exists(), "is_dir": q.is_dir()}
    if q.exists():
        d["readable"] = os.access(q, os.R_OK)
        d["writable"] = os.access(q, os.W_OK)
    return d


def _archive_lines(data: Path) -> list[str]:
    p = Path(data) / "archive.txt"
    if not p.exists():
        return []
    return [l.strip() for l in p.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]


def archive_check(data: Path, query: str) -> dict:
    """Je video (adresa YouTube nebo samotné ID) v archivu stažených? Archiv zabraňuje opakovanému stažení."""
    q = (query or "").strip()
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/live/)([\w-]{11})", q)
    vid = m.group(1) if m else q
    lines = _archive_lines(data)
    hits = [l for l in lines if vid and l.split(" ", 1)[-1] == vid]
    return {"query": q, "id": vid, "in_archive": bool(hits), "lines": hits, "archive_size": len(lines)}


def job_detail(S, jid: int) -> dict | None:
    j = S.db.get(jid)
    if not j:
        return None
    out = {k: _loads(v) if k in ("info",) else v for k, v in j.items()}
    out = redact(out)
    stage = S.runner.staging(jid)
    log = Path(S.data) / "logs" / f"job-{jid}.log"
    td = j.get("target_dir") or (str(Path(S.settings.get("download_dir")) / (j.get("subdir") or "")) if S.settings.get("download_dir") else None)
    fp = j.get("filepath")
    arch = None
    try:
        from .runner import Runner
        vid, ext = Runner._archive_key(j)
        arch = archive_check(S.data, vid)["in_archive"] if vid else None
    except Exception:  # noqa: BLE001 - diagnostika nesmí selhat kvůli nepovinnému údaji
        arch = None
    children = S.db.children(jid) if j.get("kind") != "video" else []
    return {"job": out,
            "runtime": {"running_in_process": jid in S.runner.running, "probing": jid in getattr(S.runner, "probing", {}),
                        "stop_reason": S.runner.stop_reason.get(jid), "captcha_pending": jid in getattr(S.runner, "k2s_pending", {})},
            "in_download_archive": arch,
            "target_dir": _dir_state(td),
            "staging": {**_dir_state(stage), "bytes": sum(f.stat().st_size for f in stage.rglob("*") if f.is_file()) if stage.exists() else 0},
            "file": ({"path": fp, "exists": Path(fp).exists(), "size": Path(fp).stat().st_size if Path(fp).exists() else None} if fp else None),
            "job_log": {"exists": log.exists(), "size": log.stat().st_size if log.exists() else 0},
            "children": {"count": len(children)} if children else None}


def environment(S) -> dict:
    s = S.settings.all()
    data = Path(S.data)
    db_path = Path(getattr(S.db, "path", data / "viddown.db"))
    counts = {r["status"]: r["n"] for r in S.db.query("select status, count(*) n from jobs group by status")}
    dirs = {}
    for k in ("download_dir", "temp_dir", "auto_backup_dir"):
        v = s.get(k) or (str(data / "tmp") if k == "temp_dir" else "")
        d = _dir_state(v)
        if v:
            free, reliable = free_space(v)
            d.update(free_bytes=free, free_reliable=reliable)
        dirs[k] = d
    r = S.runner
    now = time.time()
    return {"app": {"version": __version__, "python": sys.version.split()[0], "platform": sys.platform, "now": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "tz": time.tzname, "in_docker": Path("/.dockerenv").exists()},
            "queue": {"paused": bool(S.db.kv_get("queue_paused", False)), "pause_reason": S.db.kv_get("queue_pause_reason"),
                      "pause_hard": r.pause_is_hard(), "jobs_by_status": counts, "running_ids": sorted(r.running),
                      "host_pauses": [{"host": p["host"], "until_in_s": round(p["until"] - now), "reason": p.get("reason")} for p in r.host_pauses()],
                      "captchas_waiting": sorted(getattr(r, "k2s_pending", {}))},
            "dirs": dirs,
            "storage": {"db_bytes": db_path.stat().st_size if db_path.exists() else None, "schema_version": S.db.schema_version,
                        "archive_lines": len(_archive_lines(data)),
                        "logs_bytes": sum(f.stat().st_size for f in (data / "logs").glob("*") if f.is_file()) if (data / "logs").exists() else 0},
            "tools": {n: (shutil.which(n) or None) for n in ("ffmpeg", "deno")},
            "settings_effective": {k: s.get(k) for k in ("concurrency", "perf_mode", "cookies_mode", "cookies_use", "k2s_enabled", "k2s_use_account",
                                                          "k2s_retry_minutes", "k2s_captcha_minutes", "name_template", "channel_name_template",
                                                          "subscription_check_hours", "network_access", "min_free_gb", "schedule_enabled")}}


def subscription(S, sid: int) -> dict | None:
    sub = S.db.sub_get(sid)
    if not sub:
        return None
    from . import subscriptions as subs
    by = {r["status"]: r["n"] for r in S.db.query("select status, count(*) n from jobs where sub_id=? group by status", (sid,))}
    seen = _loads(sub.get("seen_old")) or []
    pend = _loads(sub.get("pending")) or []
    hours = subs.interval_hours(sub, float(S.settings.get("subscription_check_hours") or 0))
    last = sub.get("last_check")
    out = {k: v for k, v in sub.items() if k not in ("seen_old", "pending")}
    out["url"] = redact_url(out.get("url"))
    out["tabs"] = _loads(out.get("tabs"))
    out["config"] = redact(_loads(out.get("config")))
    return {"subscription": out, "jobs_by_status": by, "seen_old_count": len(seen), "pending_count": len(pend),
            "check_every_hours": hours,
            "next_check_in_s": (max(0, round(last + hours * 3600 - time.time())) if last and hours > 0 else (0 if hours > 0 else None)),
            "playlist_map": subs.playlist_cache_info(sid),
            "folder": _dir_state(sub.get("folder"))}
