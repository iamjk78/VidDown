"""Odběry: pravidelná kontrola kanálů a playlistů. Nová videa se řadí do běžné fronty.

Pravidla:
- kontroluje se od nejnovějších videí; u kanálu se čtení zastaví u prvního videa staršího než „od data“
  (videa na kanálu jsou řazena od nejnovějšího), u playlistu se projdou všechna;
- přeskakují se videa, která už jsou v archivu stažených (archive.txt), videa, ze kterých už pro odběr vznikla úloha,
  a živá vysílání / premiéry (zkusí se při další kontrole, až skončí);
- první kontrola (nebo prázdný odběr) s víc videi, než je práh potvrzení, nic nezařadí a počká na potvrzení.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time
from pathlib import Path

from . import netsafe, pagelist
from .probe import _flatten
from .resolvers import ResolveError, ytdlp
from .util import is_rate_limited, sanitize_filename, youtube_channel_base

log = logging.getLogger("viddown.subscriptions")

FIRST_RUN_LIMIT = 500      # nejvýše tolik nejnovějších videí se vyhodnotí při první kontrole
REGULAR_LIMIT = 60         # a při dalších kontrolách
MAX_FETCH_PER_RUN = 40     # kolik videí bez data se za jednu kontrolu dohledá (plné info je pomalé)
SEEN_OLD_CAP = 3000
PLAYLIST_MAP_TTL = 12 * 3600    # jak dlouho se drží úplná mapa „video → playlist“ kanálu (načítá se jen, když kontrola našla nová videa)
PLAYLIST_REFRESH_GAP = 30 * 60  # nejkratší odstup dvou načtení mapy jednoho odběru (nové video mimo mapu, částečná mapa po chybě)
PLAYLIST_QUERY_GAP = 1.0        # pauza mezi dotazy na jednotlivé playlisty (YouTube se nezahlcuje)
MAX_CHANNEL_PLAYLISTS = 60
_pl_cache: dict[int, tuple[float, dict[str, str], bool]] = {}     # odběr -> (čas, {id videa: název playlistu}, úplná)
LIVE = ("is_live", "is_upcoming", "post_live")


# ------------------------------------------------------------ pomocné funkce
def today() -> str:
    return dt.date.today().isoformat()


def parse_since(value) -> str | None:
    """'now' → dnes, 'month' → před měsícem, 'all'/prázdné → bez omezení, jinak datum YYYY-MM-DD."""
    if value in (None, "", "all"):
        return None
    if value == "now":
        return today()
    if value == "month":
        d = dt.date.today()
        y, m = (d.year, d.month - 1) if d.month > 1 else (d.year - 1, 12)
        for day in (d.day, 28):
            try:
                return dt.date(y, m, day).isoformat()
            except ValueError:
                continue
    try:
        return dt.date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise ValueError(f"neplatné datum: {value} (očekává se RRRR-MM-DD)")


def entry_date(e: dict) -> str | None:
    if e.get("date") and len(str(e["date"])) == 10:     # datum z textu odkazu (odběr ze stránky)
        return str(e["date"])
    ud = e.get("upload_date")
    if ud and len(str(ud)) == 8 and str(ud).isdigit():
        return f"{ud[:4]}-{ud[4:6]}-{ud[6:]}"
    ts = e.get("timestamp")
    if ts:
        try:
            return dt.datetime.fromtimestamp(float(ts), dt.timezone.utc).date().isoformat()
        except (ValueError, OSError, OverflowError):
            pass
    return None


def archive_ids(data_dir) -> set[str]:
    """ID videí z archive.txt (řádky „extractor id“)."""
    p = data_dir / "archive.txt"
    if not p.exists():
        return set()
    return {l.split(" ", 1)[-1].strip() for l in p.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()}


CHECK_CHOICES = (3, 6, 12, 24, 72, 168, 720)    # hodiny: 3 h, 6 h, 12 h, 1 den, 3 dny, 1 týden, 1 měsíc


def interval_hours(sub: dict, default: float) -> float:
    """Interval kontroly odběru: vlastní, jinak globální (0 = nekontrolovat)."""
    return float(sub["check_hours"]) if sub.get("check_hours") else float(default or 0)


def due(db, hours: float, now: float | None = None, skip=None) -> dict | None:
    """Nejdřív na řadě zapnutý odběr, který nečeká na potvrzení a naposledy se kontroloval před víc než jeho interval
    (vlastní, jinak globální `hours`; 0 = nekontrolovat). `skip(url)` vyřadí odběry pozastavených webů (ostatní se kontrolují dál)."""
    now = now or time.time()
    best = None
    for s in db.sub_list():
        if not s["enabled"] or s["pending"]:
            continue
        if skip is not None and skip(s["url"]):
            continue
        h = interval_hours(s, hours)
        if h <= 0:
            continue
        last = s["last_check"]
        if last is not None and now - last < h * 3600:
            continue
        if best is None or (last or 0) < (best["last_check"] or 0):
            best = s
    return best


async def list_sources(sub: dict, ctx, limit: int) -> list[list[dict]]:
    """Seznamy videí odběru od nejnovějších; u kanálu jeden seznam na záložku (videa / shorts / živě)."""
    url = sub["url"]
    if sub["kind"] == "page":
        pages = 60 if sub["last_check"] is None else 3
        try:
            return [await pagelist.list_items(sub, ctx, pages, sub["since"])]
        except pagelist.PageError as e:
            raise ResolveError(str(e), "other") from e
    base = youtube_channel_base(url) if sub["kind"] == "channel" else None
    if not base:
        info = await ytdlp.probe(url, ctx, playlist_end=limit)
        return [_flatten(info.get("entries"))]
    tabs = json.loads(sub["tabs"]) if sub["tabs"] else (ctx.settings.get("channel_tabs") or ["videos"])
    out, first_err = [], None
    for tab in tabs:
        try:
            info = await ytdlp.probe(f"{base}/{tab}", ctx, playlist_end=limit)
        except ResolveError as e:
            first_err = first_err or e
            continue
        out.append(_flatten(info.get("entries")))
    if not out and first_err:
        raise first_err
    return out


# ------------------------------------------------------------ podsložky podle playlistů
async def channel_playlist_map(sub: dict, ctx) -> tuple[dict[str, str], list[str]]:
    """({id videa: název playlistu}, chyby jednotlivých playlistů) z veřejných playlistů kanálu. Pořadí na záložce Playlisty je od
    nejnovějšího vytvořeného, takže se prochází od konce a první (tedy nejstarší) playlist videa vyhrává. YouTube u playlistu datum
    vytvoření nenabízí. Selhat (ResolveError) smí jen načtení seznamu playlistů; chyba jednoho playlistu se zaloguje a přeskočí
    (mapa je pak částečná). Při omezení dotazů ze strany webu se další playlisty už nezkoušejí."""
    base = youtube_channel_base(sub["url"])
    if not base:
        return {}, []
    info = await ytdlp.probe(f"{base}/playlists", ctx, playlist_end=MAX_CHANNEL_PLAYLISTS)
    lists = [e for e in (info.get("entries") or []) if e and e.get("url") and e.get("title")][:MAX_CHANNEL_PLAYLISTS]
    out: dict[str, str] = {}
    errors: list[str] = []
    for i, pl in enumerate(reversed(lists)):                         # od nejstaršího
        if i and PLAYLIST_QUERY_GAP > 0:
            await asyncio.sleep(PLAYLIST_QUERY_GAP)
        try:
            det = await ytdlp.probe(pl["url"], ctx)
        except ResolveError as e:
            log.info("odběr %s: playlist %s se nepodařilo načíst: %s", sub.get("id"), pl["url"], e)
            errors.append(str(e))
            if is_rate_limited(str(e)):                              # další dotazy by omezení jen prodlužovaly
                break
            continue
        for v in det.get("entries") or []:
            vid = str((v or {}).get("id") or "")
            if vid and vid not in out:
                out[vid] = str(pl["title"])
    return out, errors


def forget_playlist_cache(sid: int) -> None:
    """Uvolní mapu playlistů odběru (smazání odběru, vypnuté třídění podle playlistů)."""
    _pl_cache.pop(int(sid), None)


def playlist_cache_info(sid: int) -> dict | None:
    """Stav mapy playlistů odběru pro diagnostiku (jen čtení)."""
    got = _pl_cache.get(int(sid))
    if not got:
        return None
    return {"age_s": round(time.time() - got[0]), "videos": len(got[1]), "complete": bool(got[2])}


async def playlist_of(sub: dict, ctx, ids: list[str]) -> tuple[dict[str, str], list[str]]:
    """Mapa pro nová videa `ids` a chyby jednotlivých playlistů (prázdné, když se použila mapa z paměti).

    Úplná mapa se drží `PLAYLIST_MAP_TTL`; když v ní některé z nových videí chybí, načte se znovu, ale nejdřív `PLAYLIST_REFRESH_GAP`
    po předchozím načtení (jinak se použije mapa z paměti a video mimo mapu jde do hlavní složky). Částečná mapa (některý playlist
    selhal) se zkusí načíst znovu už po `PLAYLIST_REFRESH_GAP`. Chyba seznamu playlistů se předá volajícímu (videa se pak nezařadí
    do špatné složky) a mapa z paměti zůstává beze změny."""
    sid = sub["id"]
    got = _pl_cache.get(sid)
    now = time.time()
    if got is not None:
        age = now - got[0]
        missing = any(i and i not in got[1] for i in ids)
        fresh = age <= (PLAYLIST_MAP_TTL if got[2] else PLAYLIST_REFRESH_GAP)
        if fresh and not (missing and age >= PLAYLIST_REFRESH_GAP):
            return got[1], []
    pmap, errors = await channel_playlist_map(sub, ctx)
    if errors and got is not None:                                   # částečná mapa: videa selhaných playlistů z minula se neztratí
        pmap = {**got[1], **pmap}
    _pl_cache[sid] = (time.time(), pmap, not errors)
    return pmap, errors


# ------------------------------------------------------------ kontrola
async def check(runner, sid: int) -> dict:
    """Zkontroluje odběr. Vrací {"queued": n, "pending": n, "error": text}."""
    db = runner.db
    sub = db.sub_get(sid)
    if not sub:
        return {"error": "odběr neexistuje"}
    ctx = runner.ctx()
    first = sub["last_check"] is None
    threshold = int(ctx.settings.get("playlist_confirm_threshold", 50))
    now = time.time()
    try:
        sources = await list_sources(sub, ctx, FIRST_RUN_LIMIT if first else REGULAR_LIMIT)
    except ResolveError as e:
        log.info("odběr %s: kontrola selhala: %s", sid, e)
        db.sub_update(sid, last_check=now, last_error=str(e))
        if is_rate_limited(str(e)):                                  # omezení webu platí i pro frontu a ostatní odběry téhož webu
            runner.note_host_limit(sub["url"], str(e))
        if e.kind == "cookies":
            runner._pause_for_cookies(str(e))
        return {"error": str(e)}

    since = sub["since"]
    seen_old = dict.fromkeys(json.loads(sub["seen_old"] or "[]"))          # slovník kvůli pořadí: při překročení limitu se zahodí nejstarší, ne abecedně první
    known = archive_ids(runner.data) | {r["url"] for r in db.query("select url from jobs where sub_id=?", (sid,))}
    is_channel = sub["kind"] == "channel"
    new: list[dict] = []
    fetched = 0
    for entries in sources:
        for e in entries:
            vid = str(e.get("id") or e["url"])
            if vid in known or e["url"] in known or any(x["url"] == e["url"] for x in new):
                continue
            if vid in seen_old:
                if is_channel:
                    break      # od nejnovějších: dál už jsou jen starší videa
                continue
            if e.get("live_status") in LIVE:
                continue
            d = entry_date(e)
            if d is None and since and fetched < MAX_FETCH_PER_RUN:
                fetched += 1
                try:
                    info = await ytdlp.full_info(e["url"], ctx, timeout=120)
                except ResolveError as err:
                    log.info("odběr %s: %s: %s", sid, e["url"], err)
                    continue
                if info.get("is_live") or info.get("live_status") in LIVE:
                    continue
                d = entry_date(info)
                e["title"] = e.get("title") or info.get("title")
                e["thumb_url"] = e.get("thumb_url") or info.get("thumbnail")
                e["duration"] = e.get("duration") or info.get("duration")
                e["channel"] = e.get("channel") or info.get("channel") or info.get("uploader")
            if since and d is None and sub["kind"] != "page":              # datum neznámé (limit dotazů nebo chyba): nezařazovat, zkusí se příště
                continue
            if since and d and d < since:
                seen_old[vid] = None
                if is_channel:
                    break
                continue
            e["date"] = d
            new.append(e)

    by_playlist = is_channel and bool(sub.get("by_playlist"))
    if not by_playlist:
        forget_playlist_cache(sid)
    if new and by_playlist:
        try:
            pmap, pl_errors = await playlist_of(sub, ctx, [str(e.get("id") or "") for e in new])
        except ResolveError as e:                                  # bez mapy by videa skončila ve špatné složce: zkusí se příště
            log.info("odběr %s: playlisty kanálu se nepodařilo načíst: %s", sid, e)
            db.sub_update(sid, last_check=now, last_error=f"Playlisty kanálu se nepodařilo načíst: {e}")
            if is_rate_limited(str(e)):                              # omezení webu platí i pro frontu a ostatní odběry téhož webu
                runner.note_host_limit(sub["url"], str(e))
            return {"error": str(e)}
        for msg in pl_errors:
            if is_rate_limited(msg):
                runner.note_host_limit(sub["url"], msg)
                break
        for e in new:
            if pmap.get(str(e.get("id") or "")):
                e["playlist"] = pmap[str(e["id"])]

    if new:                                                       # adresy z cizího feedu: jméno se ověří DNS (jinak by mohlo mířit do místní sítě)
        ok_urls = await asyncio.to_thread(lambda: {e["url"] for e in new if netsafe.host_ok(e["url"])})
        new = [e for e in new if e["url"] in ok_urls]
    # odběr se mohl během dlouhé kontroly smazat nebo změnit (datum, složka, adresa): výsledek by pak neodpovídal nastavení
    cur = db.sub_get(sid)
    if not cur:
        return {"error": "odběr byl smazán"}
    if any(cur.get(k) != sub.get(k) for k in ("since", "folder", "url", "kind", "seen_old")):
        log.info("odběr %s: nastavení se během kontroly změnilo, výsledek se zahazuje", sid)
        return {"error": "odběr se během kontroly změnil, zkontroluje se příště"}
    if sub["kind"] == "page":      # už zařazené díly se znovu nenabídnou, ani když se záznam z historie smaže
        seen_old.update(dict.fromkeys(str(e.get("id") or e["url"]) for e in new))
    seen_json = json.dumps(list(seen_old)[-SEEN_OLD_CAP:])
    if first and len(new) > threshold:
        pending = [{k: e.get(k) for k in ("url", "id", "title", "thumb_url", "duration", "channel", "date", "playlist")} for e in new]
        db.sub_update(sid, last_check=now, last_error=None, seen_old=seen_json, pending=pending)
        log.info("odběr %s: nalezeno %d videí, čeká na potvrzení", sid, len(new))
        return {"queued": 0, "pending": len(new)}
    n = await asyncio.to_thread(queue_entries, db, sub, new)      # desítky zápisů do fronty mimo smyčku událostí
    db.sub_update(sid, last_check=now, last_error=None, seen_old=seen_json)
    if n:
        log.info("odběr %s (%s): do fronty přidáno %d videí", sid, sub["title"] or sub["url"], n)
    return {"queued": n, "pending": 0}


def queue_entries(db, sub: dict, entries: list[dict]) -> int:
    """Zařadí videa do fronty (v pořadí od nejnovějšího). Bez dalšího potvrzování."""
    n = 0
    active = db.active_urls()                                       # video, které už je ve frontě (ručně nebo z jiného odběru), se nepřidá znovu
    for e in entries:
        if e["url"] in active:
            continue
        active.add(e["url"])
        target = sub["folder"]
        if e.get("playlist") and target:                              # video z playlistu kanálu jde do podsložky s jeho názvem
            target = str(Path(target) / sanitize_filename(e["playlist"]))
        db.add(e["url"], source="subscription", status="queued", kind="video", title=e.get("title"),
               thumb_url=e.get("thumb_url"), channel=e.get("channel") or sub.get("title"), duration=e.get("duration"),
               sub_id=sub["id"], target_dir=target, auto_confirm=1,
               info={"id": e.get("id"), "title": e.get("title"), "upload_date": e.get("date")})
        n += 1
    return n


def confirm_pending(db, sid: int) -> int:
    sub = db.sub_get(sid)
    if not sub or not sub["pending"]:
        return 0
    n = queue_entries(db, sub, json.loads(sub["pending"]))
    db.sub_update(sid, pending=None)
    return n


def reject_pending(db, sid: int) -> int:
    """Čekající videa se zahodí (už se nenabídnou): přidají se mezi „starší“ videa odběru."""
    sub = db.sub_get(sid)
    if not sub or not sub["pending"]:
        return 0
    items = json.loads(sub["pending"])
    seen = dict.fromkeys(json.loads(sub["seen_old"] or "[]"))
    seen.update(dict.fromkeys(str(i.get("id") or i["url"]) for i in items))
    db.sub_update(sid, pending=None, seen_old=list(seen)[-SEEN_OLD_CAP:])
    return len(items)
