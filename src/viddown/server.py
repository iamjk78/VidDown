"""HTTP API a webové GUI (FastAPI)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import math
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from starlette.background import BackgroundTask
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, appupdate, applogs, autobackup, diag, backup, catalog, catalogdetails, pagelist, schedule, subscriptions, thumbs, updater
from .resolvers import cookiepolicy, k2s
from .config import DEFAULTS, CHOICES, cookies_path, placeholder_password, warn_placeholder_password
from .probe import probe_url
from .util import check_dir_writable, env_flag, extract_urls, host_key, in_docker, in_schedule, sanitize_filename

WEB = Path(__file__).parent / "web"


def _norm_path(p) -> Path:
    """Textová normalizace cesty (bez čtení z disku): `..` a `~`."""
    return Path(os.path.normpath(os.path.expanduser(str(p or ""))))

log = logging.getLogger("viddown.server")
FS_TIMEOUT = 8.0                                  # nejdéle čeká souborový dotaz (NAS může viset)
MAX_RESTORE_BYTES = 8 * 1024 ** 3                  # největší povolená nahraná záloha
MAX_BODY_BYTES = 2 * 1024 ** 2                     # tělo ostatních měnících požadavků API (JSON)
MULTIPART_SLACK = 64 * 1024                        # rezerva na hlavičky multipartu u nahrávaných souborů
MAX_SETTINGS_BYTES = 1024 ** 2                     # soubor nastavení (import)
MAX_COOKIES_BYTES = 5 * 1024 ** 2                  # cookies.txt
MAX_URLS_PER_REQUEST = 5000                        # nejvíc adres z jednoho požadavku na přidání do fronty
RESTORE_DISK_MARGIN = 256 * 1024 ** 2              # volné místo navíc, které musí po nahrání zálohy zůstat
RESTORE_DISK_STEP = 64 * 1024 ** 2                 # u nahrávání bez Content-Length se volné místo ověřuje po každých 64 MB
LOGIN_FAIL_DELAY = 1.0                             # zpoždění odpovědi na špatné heslo (s)
LOGIN_WINDOW = 300                                 # okno pro počítání pokusů (s)
LOGIN_MAX_PER_KEY = 5                              # pokusů za okno z jedné IPv4 / jedné sítě IPv6 /64
LOGIN_GLOBAL_MAX = 100                             # neúspěšných pokusů za okno ze všech adres dohromady
LOGIN_GLOBAL_LOCK = 60                             # po překročení globálního stropu se přihlášení na minutu odmítá všem


def free_bytes(path) -> int | None:
    """Volné místo ve složce (None, když ho nejde zjistit)."""
    try:
        return shutil.disk_usage(str(path)).free
    except OSError:
        return None


def login_key(ip: str) -> str:
    """Klíč pro omezení pokusů o přihlášení: IPv4 podle adresy, IPv6 podle sítě /64 (střídání adres v jedné síti nepomůže)."""
    try:
        a = ipaddress.ip_address((ip or "").split("%", 1)[0])
    except ValueError:
        return ip or "?"
    if a.version == 6:
        if a.ipv4_mapped:
            return str(a.ipv4_mapped)
        return str(ipaddress.ip_network(f"{a}/64", strict=False))
    return str(a)


def urls_limited(text: str, cap: int = MAX_URLS_PER_REQUEST) -> tuple[list[str], int]:
    """Adresy z textu (stejné jako `extract_urls`, bez duplicit) nejvýš `cap`; vrací i počet přebytečných (ignorovaných).
    Text se nejdřív rozdělí na kousky podle znaků, které adresa obsahovat nemůže: v každém kousku je nejvýš jedna adresa,
    takže zpracování je lineární (samotné `extract_urls` je na velkém vstupu kvadratické)."""
    seen: set[str] = set()
    out: list[str] = []
    extra = 0
    for piece in re.split(r"[\s<>\"'`]+", text or ""):
        if "://" not in piece:
            continue
        for u in extract_urls(piece):
            if u in seen:
                continue
            seen.add(u)
            if len(out) < cap:
                out.append(u)
            else:
                extra += 1
    return out, extra


async def _reply(send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}, ensure_ascii=False).encode()
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
        (b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"), (b"connection", b"close")]})
    await send({"type": "http.response.body", "body": body})


class BodyLimit:
    """Omezí velikost těla měnících požadavků API dřív, než ho Starlette načte nebo uloží (multipart do dočasného souboru).
    Podle `Content-Length` odmítne hned (413); bez hlavičky (chunked) počítá přijaté bajty a po překročení čtení přeruší.
    U obnovy zálohy navíc ověří volné místo v dočasné složce (nahraný soubor se tam uloží dvakrát)."""

    def __init__(self, app, rule):
        self.app = app
        self.rule = rule                         # (method, path) -> (limit, msg, disk_dir | None) | None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        rule = self.rule(scope["method"], scope["path"])
        if rule is None:
            return await self.app(scope, receive, send)
        limit, msg, disk_dir = rule
        length = None
        for k, v in scope.get("headers") or ():
            if k == b"content-length":
                try:
                    length = int(v)
                except ValueError:
                    return await _reply(send, 400, "Neplatná hlavička Content-Length.")
                if length < 0:
                    return await _reply(send, 400, "Neplatná hlavička Content-Length.")
        if length is not None and length > limit:
            return await _reply(send, 413, msg)
        if disk_dir is not None and length:
            free = free_bytes(disk_dir)
            need = 2 * length + RESTORE_DISK_MARGIN
            if free is not None and free < need:
                return await _reply(send, 507, f"Nedostatek místa v dočasné složce pro nahrání zálohy "
                                                f"(potřeba {need // 1024 ** 2} MB, volno {free // 1024 ** 2} MB).")
        st = {"n": 0, "err": None, "started": False, "disk_at": RESTORE_DISK_STEP}

        async def recv():
            if st["err"]:
                return {"type": "http.disconnect"}
            m = await receive()
            if m["type"] == "http.request":
                st["n"] += len(m.get("body") or b"")
                if st["n"] > limit:
                    st["err"] = (413, msg)
                    return {"type": "http.disconnect"}
                if disk_dir is not None and length is None and st["n"] >= st["disk_at"]:
                    st["disk_at"] = st["n"] + RESTORE_DISK_STEP
                    free = free_bytes(disk_dir)
                    if free is not None and free < st["n"] + RESTORE_DISK_MARGIN:
                        st["err"] = (507, "Nedostatek místa v dočasné složce pro nahrání zálohy.")
                        return {"type": "http.disconnect"}
            return m

        async def snd(m):
            if st["err"]:                        # odpověď aplikace (např. 400 z přerušeného čtení) se nahradí chybou limitu
                if m["type"] == "http.response.start" and not st["started"]:
                    st["started"] = True
                    await _reply(send, *st["err"])
                return
            if m["type"] == "http.response.start":
                st["started"] = True
            await send(m)

        try:
            await self.app(scope, recv, snd)
        except Exception:
            if st["err"] and not st["started"]:
                st["started"] = True
                await _reply(send, *st["err"])
                return
            raise
        if st["err"] and not st["started"]:
            await _reply(send, *st["err"])
JOB_FIELDS = ("id", "url", "title", "status", "kind", "method", "parent_id", "pos", "paused", "source", "channel",
              "duration", "height", "size_est", "approx", "progress", "downloaded", "total", "speed", "eta", "filepath",
              "filesize", "error", "error_kind", "attempts", "not_before", "created_at", "finished_at", "thumb_url", "subdir",
              "sub_id", "stage")


def job_out(j: dict) -> dict:
    o = {k: j.get(k) for k in JOB_FIELDS}
    o["has_thumb"] = bool(j.get("thumb_url") or j.get("filepath"))
    if j.get("kind") in ("playlist", "channel") and j.get("info"):
        try:
            o["count"] = json.loads(j["info"]).get("count")
        except (json.JSONDecodeError, AttributeError):
            pass
    if j.get("method") == "k2s" and j.get("info") and '"k2s_' in str(j["info"]):
        try:
            inf = json.loads(j["info"]) if isinstance(j["info"], str) else j["info"]
            o.update({k: v for k, v in inf.items() if k.startswith("k2s_")})
        except (json.JSONDecodeError, AttributeError):
            pass
    return o


def create_app(app_state) -> FastAPI:
    """app_state: objekt s atributy db, settings, secrets, engines, runner, bot, data."""
    S = app_state
    app = FastAPI(title="VidDown", version=__version__, docs_url=None, redoc_url=None)
    fails: dict[str, list[float]] = {}                                    # pokusy o přihlášení podle klíče (IPv4 / IPv6 /64)
    gfails: list[float] = []                                              # neúspěšné pokusy ze všech adres (globální strop)
    glock = {"until": 0.0}                                                # do kdy se přihlášení odmítá všem
    bg_tasks: set = set()                                                 # odkazy na úlohy na pozadí (jinak je může uklidit GC)
    if placeholder_password(os.environ.get("VIDDOWN_PASSWORD")):          # ukázkové heslo z README/compose: přihlášení se odmítne
        warn_placeholder_password()

    # ------------------------------------------------------------ přihlášení
    def token() -> str:
        # součástí je i heslo z prostředí: jeho změna zneplatní už vydaná sezení
        pw = (os.environ.get("VIDDOWN_PASSWORD") or "").encode()
        return hmac.new(S.secrets.session_key().encode(), b"viddown-session" + pw, hashlib.sha256).hexdigest()

    def authed(req: Request) -> bool:
        if not S.secrets.has_password():
            return True
        return hmac.compare_digest(req.cookies.get("vd_session", ""), token())

    READ_EXACT = {"/api/state", "/api/history", "/api/stats", "/api/subscriptions", "/api/engines", "/api/logs", "/api/settings",
                  "/api/schedule", "/api/app", "/api/autobackup", "/api/cpu", "/api/catalog", "/api/diag/env", "/api/diag/archive"}
    READ_PATTERN = re.compile(r"/api/(jobs/\d+/(log|children)|subscriptions/\d+|diag/(job|subscription)/\d+)")

    def bearer_read(req: Request) -> bool:
        """Klíč API jen pro čtení: smí jen GET na vybrané přehledy (stav, fronta, historie, logy, nastavení…), nikdy ne soubory,
        zálohy, export nastavení ani žádnou změnu."""
        if req.method != "GET":
            return False
        h = req.headers.get("authorization", "")
        if h[:7].lower() != "bearer ":
            return False
        p = req.url.path
        if p not in READ_EXACT and not READ_PATTERN.fullmatch(p):
            return False
        return S.secrets.check_api_token(h[7:].strip())

    extra_hosts = {h.strip().lower() for h in os.environ.get("VIDDOWN_ALLOWED_HOSTS", "").split(",") if h.strip()}

    def host_ok(host_header: str) -> bool:
        """Ochrana proti DNS rebindingu: GUI odpovídá jen na adresu IP, `localhost`, jména bez tečky a místní/VPN domény
        (`.local`, `.lan`, `.ts.net`, `.internal`…); jiná doména (např. cizí web, který přesměroval svůj DNS sem) se odmítne.
        Další jména povolí proměnná VIDDOWN_ALLOWED_HOSTS (čárkami oddělená)."""
        h = (host_header or "").strip().lower()
        if h.startswith("["):
            h = h[1:].split("]", 1)[0]
        else:
            h = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
        if not h:
            return False
        try:
            ipaddress.ip_address(h)
            return True
        except ValueError:
            pass
        return (h in extra_hosts or "." not in h or h.endswith((".local", ".lan", ".localhost", ".internal", ".ts.net", ".home.arpa")))

    def same_origin(req: Request) -> bool:
        """Měnící požadavek z cizího webu (CSRF) má `Origin` jiného hostitele nebo `Sec-Fetch-Site: cross-site`."""
        if req.headers.get("sec-fetch-site", "").lower() == "cross-site":
            return False
        origin = req.headers.get("origin")
        if not origin or origin == "null":
            return origin is None
        try:
            netloc = urlsplit(origin).netloc.lower()
        except ValueError:
            return False
        return netloc == (req.headers.get("host") or "").lower()

    SECURITY_HEADERS = {                     # GUI nejde vložit do cizího rámu (clickjacking); bez celé CSP: GUI má inline skripty a cizí obrázky
        "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "frame-ancestors 'none'",
    }

    @app.middleware("http")
    async def guard(req: Request, call_next):
        resp = await _guard(req, call_next)
        for k, v in SECURITY_HEADERS.items():
            if k not in resp.headers:
                resp.headers[k] = v
        return resp

    async def _guard(req: Request, call_next):
        p = req.url.path
        if not host_ok(req.headers.get("host", "")):
            return JSONResponse({"error": "host"}, status_code=400)
        if req.method not in ("GET", "HEAD", "OPTIONS") and not same_origin(req):
            return JSONResponse({"error": "cross-origin"}, status_code=403)
        if p.startswith("/api/") and req.headers.get("sec-fetch-site", "").lower() == "cross-site":     # ani čtení z cizího webu (obrázek, odkaz, fetch)
            return JSONResponse({"error": "cross-origin"}, status_code=403)
        open_paths = ("/api/session", "/api/login")
        if p.startswith("/api/") and p not in open_paths and not authed(req) and not bearer_read(req):
            return JSONResponse({"error": "auth"}, status_code=401)
        resp = await call_next(req)
        if p.startswith("/api/"):
            if "cache-control" not in resp.headers:       # miniatury si nastavují vlastní (max-age); ostatní API se nikdy neukládá
                resp.headers["Cache-Control"] = "no-store"
        elif p.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"   # vždy ověřit (ETag), ať se po aktualizaci nenačte stará verze GUI
        return resp

    async def bad_request(req: Request, exc: Exception):
        """Chybné tělo požadavku (špatný typ, chybějící klíč, neplatné číslo) je chyba klienta (400), ne serveru (500)."""
        log.warning("neplatný požadavek %s %s: %s: %s", req.method, req.url.path, type(exc).__name__, exc, exc_info=exc)
        return JSONResponse({"error": "Neplatný požadavek."}, status_code=400)
    for exc_type in (json.JSONDecodeError, KeyError, TypeError, AttributeError, ValueError):
        app.add_exception_handler(exc_type, bad_request)

    @app.get("/api/session")
    async def session(req: Request):
        return {"auth_required": S.secrets.has_password(), "authed": authed(req), "version": __version__,
                "language": S.settings.get("language"), "theme": S.settings.get("theme")}

    @app.post("/api/login")
    async def login(req: Request):
        ip = login_key(req.client.host if req.client else "?")           # IPv4 podle adresy, IPv6 podle sítě /64
        now = time.time()
        if now < glock["until"]:                                        # globální strop překročen: chvíli se nepřihlásí nikdo
            raise HTTPException(429, "too many attempts, wait 1 minute", headers={"Retry-After": str(int(glock["until"] - now) + 1)})
        if len(fails) > 1000:                                           # slovník neomezeně neroste
            for k in [k for k, v in fails.items() if not v or now - max(v) >= LOGIN_WINDOW]:
                fails.pop(k, None)
        recent = [t for t in fails.get(ip, []) if now - t < LOGIN_WINDOW]
        if len(recent) >= LOGIN_MAX_PER_KEY:
            raise HTTPException(429, "too many attempts, wait 5 minutes")
        gfails[:] = [t for t in gfails if now - t < LOGIN_WINDOW]
        if len(gfails) >= LOGIN_GLOBAL_MAX:
            glock["until"] = now + LOGIN_GLOBAL_LOCK
            gfails.clear()
            log.warning("přihlášení: přes %d neúspěšných pokusů za %d s, na %d s se odmítá všem",
                        LOGIN_GLOBAL_MAX, LOGIN_WINDOW, LOGIN_GLOBAL_LOCK)
            raise HTTPException(429, "too many attempts, wait 1 minute", headers={"Retry-After": str(LOGIN_GLOBAL_LOCK)})
        fails[ip] = recent + [now]                                      # pokus se zapíše hned (před čekáním), souběžné požadavky ho nepřepíšou
        gfails.append(now)
        body = await req.json()
        # PBKDF2 je pomalé: počítá se mimo smyčku událostí, ať záplava pokusů nezamrzne GUI ani Telegram
        if not await asyncio.to_thread(S.secrets.check_password, str(body.get("password", ""))):
            await asyncio.sleep(LOGIN_FAIL_DELAY)
            raise HTTPException(401, "wrong password")
        fails.pop(ip, None)
        try:
            gfails.remove(now)                                          # úspěšný pokus se do globálního stropu nepočítá
        except ValueError:
            pass
        r = JSONResponse({"ok": True})
        r.set_cookie("vd_session", token(), httponly=True, samesite="strict", max_age=60 * 60 * 24 * 30)
        return r

    @app.post("/api/logout")
    async def logout():
        S.secrets.rotate_session()                      # odhlášení zneplatní cookie i na ostatních zařízeních
        r = JSONResponse({"ok": True})
        r.delete_cookie("vd_session")
        return r

    # ------------------------------------------------------------ stav
    def state() -> dict:
        s = S.settings.all()
        q = [job_out(j) for j in S.db.queue()]
        running = [j for j in q if j["status"] == "running" and not k2s.file_id_of(j["url"] or "")]   # pruh Keep2Share má vlastní limit
        waiting = [j for j in q if j["status"] in ("queued", "new", "probing") and j["kind"] == "video"]
        playlists_pending = sum((j.get("count") or 0) for j in q if j["status"] == "confirm" and j["kind"] != "video")
        counts = S.db.sub_counts()
        return {
            "queue": q,
            "stats": {
                "running": len(running), "concurrency": S.runner.eff_concurrency(s),
                "waiting": len(waiting) + playlists_pending,
                "paused": sum(1 for j in q if j["paused"] and j["kind"] == "video"),
                "size_est": sum((j["size_est"] or 0) for j in waiting),
                "speed": sum((j["speed"] or 0) for j in running),
                # kolik místa ještě budou potřebovat videa ve frontě (odhad velikosti čekajících + zbytek rozpracovaných)
                "need": sum((j["size_est"] or 0) for j in waiting) + sum(max(0, (j["total"] or 0) - (j["downloaded"] or 0)) for j in running),
                "rate_limit": s["rate_limit_mbps"] if s["rate_limit_enabled"] else None,
                "today": S.db.stats_today(),
            },
            "cpu": S.runner.cpu.out(),
            "app": updater.banner_cached(S),
            "queue_paused": bool(S.db.kv_get("queue_paused", False)),
            "host_pauses": S.runner.host_pauses(),
            "sleep_hosts": sorted({host_key(j["url"]) for j in waiting + running if j.get("url")}),   # weby, na které se čeká ve frontě
            "pause_reason": S.db.kv_get("queue_pause_reason"),
            "pause_hard": S.runner.pause_is_hard(),
            "target_error": S.db.kv_get("target_error"),
            "cookies_error": S.db.kv_get("cookies_error"),
            "yt_cookies_bad": bool(S.db.kv_get("yt_cookies_bad")) and S.settings.get("cookies_mode") != "none",
            "schedule": {"start": s["schedule_start"], "end": s["schedule_end"], **schedule.describe(s, S.db)},
            "in_window": schedule.allowed(s, "queue", db=S.db),
            "disk": dict(S.runner.disk_cached(s), dir=s["download_dir"], min_gb=s["min_free_gb"],
                         low_kind=S.db.kv_get("disk_low")),
            "telegram": S.bot.status() if S.bot else {"state": "off"},
            "engines": {e["name"]: (e["current"] or (f"{e['system']} (systém)" if e["system"] else None))
                        for e in S.engines_cache()},
            "subs": [sub_out(x, counts) for x in S.db.sub_list()],
            "onboarded": bool(S.db.kv_get("onboarded", False)),
            "docker": in_docker(),
            "version": __version__,
        }

    @app.get("/api/state")
    async def get_state():
        return await asyncio.to_thread(state)

    snap: dict = {"t": 0.0, "v": None, "payload": "", "hash": ""}   # stav počítá jednou za ~1 s pro všechny otevřené proudy (ne pro každého klienta zvlášť)
    snap_lock = asyncio.Lock()                       # souběžní klienti čekají na jeden výpočet, nepočítají stav každý zvlášť

    def _snapshot() -> tuple[dict, str, str]:
        """Stav + jeho JSON a otisk – jednou za snímek a mimo smyčku událostí (fronta s tisíci položkami má přes 1 MB)."""
        st = state()
        payload = json.dumps(st, ensure_ascii=False, default=str)
        return st, payload, hashlib.md5(payload.encode()).hexdigest()

    async def shared_snapshot() -> tuple[str, str]:
        async with snap_lock:
            if snap["v"] is None or time.monotonic() - snap["t"] >= 0.9:
                st, payload, h = await asyncio.to_thread(_snapshot)
                snap.update(t=time.monotonic(), v=st, payload=payload, hash=h)
            return snap["payload"], snap["hash"]

    async def shared_state() -> dict:
        await shared_snapshot()
        return snap["v"]

    @app.get("/api/events")
    async def events(req: Request):
        async def gen():
            last = None
            while not getattr(S, "stopping", False) and not await req.is_disconnected():
                if not authed(req):                                      # odhlášení nebo změna hesla ukončí i už otevřený proud
                    return
                payload, h = await shared_snapshot()
                if h != last:
                    last = h
                    yield f"data: {payload}\n\n"
                else:
                    yield ": ping\n\n"
                await asyncio.sleep(1)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    # ------------------------------------------------------------ úlohy
    @app.post("/api/jobs")
    async def add_jobs(req: Request):
        body = await req.json()
        raw = body.get("urls") or body.get("url") or ""
        if not isinstance(raw, str):
            if not isinstance(raw, list) or len(raw) > 4 * MAX_URLS_PER_REQUEST:
                raise HTTPException(400, f"Najednou lze přidat nejvýš {MAX_URLS_PER_REQUEST} adres.")
            raw = "\n".join(str(x) for x in raw)
        urls, ignored = urls_limited(raw)                                   # lineárně a nejvýš MAX_URLS_PER_REQUEST adres
        if not urls:
            raise HTTPException(400, "no url")
        out = []
        for u in urls:
            jid, new = S.runner.add(u, source="gui", auto_confirm=bool(body.get("confirm")))
            out.append({"id": jid, "url": u, "new": new})
        res: dict = {"jobs": out}
        if ignored:
            res["ignored"] = ignored
            res["message"] = (f"Přidáno prvních {MAX_URLS_PER_REQUEST} adres, zbylých {ignored} se ignorovalo "
                              f"(najednou lze přidat nejvýš {MAX_URLS_PER_REQUEST}).")
        return res

    def _job(jid: int) -> dict:
        j = S.db.get(jid)
        if not j:
            raise HTTPException(404, "job not found")
        return j

    @app.post("/api/jobs/bulk-cancel")
    async def bulk_cancel(req: Request):
        """Hromadně odebere položky z fronty. U playlistu se odeberou i jeho položky; položky už zrušeného playlistu se přeskočí."""
        body = await req.json()
        ids = [int(i) for i in (body.get("ids") or [])][:5000]
        n = 0
        for jid in ids:
            j = S.db.get(jid)
            if j and j["status"] in ("new", "probing", "confirm", "queued", "running", "expanded"):
                S.runner.cancel(jid)
                n += 1
        return {"cancelled": n}

    @app.post("/api/jobs/{jid}/{action}")
    async def job_action(jid: int, action: str, req: Request):
        _job(jid)
        if action == "pause":
            S.runner.set_paused(jid, True)
        elif action == "resume":
            S.runner.set_paused(jid, False)
        elif action == "cancel":
            S.runner.cancel(jid)
        elif action == "retry":
            return {"id": await asyncio.to_thread(S.runner.retry, jid)}
        elif action == "confirm":
            if not S.runner.confirm(jid):
                raise HTTPException(409, "not awaiting confirmation")
        elif action == "reject":
            S.runner.cancel(jid)
        elif action == "move":
            body = await req.json()
            S.db.move(jid, body.get("before_id"))
        elif action == "open":
            return _open(jid, req)
        else:
            raise HTTPException(404, "unknown action")
        return {"ok": True}

    def _open(jid: int, req: Request):
        j = _job(jid)
        host = req.client.host if req.client else ""
        if in_docker() or host not in ("127.0.0.1", "::1", "localhost"):
            raise HTTPException(403, "only on the local computer")
        p = Path(j["filepath"] or "")
        if not p.exists():                                              # jen místní počítač (v Dockeru je akce zakázaná), NAS tu nehrozí
            raise HTTPException(404, "file not found")
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(p)])
        elif sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p.parent)])
        return {"ok": True}

    @app.get("/api/jobs/{jid}/log")
    async def job_log(jid: int):
        j = _job(jid)
        f = S.data / "logs" / f"job-{jid}.log"
        return {"log": f.read_text(encoding="utf-8", errors="replace") if f.exists() else "", "error": j.get("error"),
                "children": [job_out(c) for c in S.db.children(jid)] if j["kind"] != "video" else []}

    @app.get("/api/jobs/{jid}/children")
    async def job_children(jid: int):
        return {"children": [job_out(c) for c in S.db.children(jid)]}

    thumb_miss: dict[int, float] = {}                                  # miniatura, která se nepodařila: znovu se zkusí až za 10 minut (ne při každém překreslení)

    async def fs_call(fn, *args, timeout: float | None = None):
        """Souborový dotaz (cesta může být na zaseknutém NAS) ve vlákně s limitem: smyčka událostí s GUI se nezastaví."""
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout or FS_TIMEOUT)
        except asyncio.TimeoutError:
            raise HTTPException(504, "Úložiště neodpovídá (zaseknutý síťový disk?).")

    @app.get("/api/thumb/{jid}")
    async def thumb(jid: int):
        j = S.db.get(jid)
        if not j:
            raise HTTPException(404)
        now = time.time()
        if now - thumb_miss.get(jid, 0) < 600:
            raise HTTPException(404, headers={"Cache-Control": "max-age=600"})
        p = await asyncio.to_thread(thumbs.ensure_cached, S.data, j)
        if not p:
            if len(thumb_miss) > 5000:
                thumb_miss.clear()
            thumb_miss[jid] = now
            raise HTTPException(404, headers={"Cache-Control": "max-age=600"})
        thumb_miss.pop(jid, None)

        def sniff() -> bytes:
            with open(p, "rb") as f:
                return f.read(16)
        head = await asyncio.to_thread(sniff)
        mt = "image/jpeg"
        if head[:4] == b"\x89PNG":
            mt = "image/png"
        elif head[8:12] == b"WEBP":
            mt = "image/webp"
        return FileResponse(p, media_type=mt, headers={"Cache-Control": "max-age=86400"})

    @app.get("/api/file/{jid}")
    async def file(jid: int):
        j = _job(jid)
        p = Path(j["filepath"] or "")
        if not await fs_call(p.exists):
            raise HTTPException(404, "file not found")
        return FileResponse(p, filename=p.name)

    @app.get("/api/stream/{jid}")
    async def stream(jid: int):
        """Video pro přehrávač v GUI (podporuje HTTP Range, takže jde přetáčet). Soubor se posílá beze změny: aplikace nic nekóduje
        ani nepřebaluje."""
        j = _job(jid)
        p = Path(j["filepath"] or "")
        if not await fs_call(p.exists):
            raise HTTPException(404, "file not found")
        mt = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/webm", ".webm": "video/webm", ".mov": "video/quicktime",
              ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".opus": "audio/ogg", ".ogg": "audio/ogg"}.get(p.suffix.lower(), "application/octet-stream")
        return FileResponse(p, media_type=mt, content_disposition_type="inline", filename=p.name)

    @app.post("/api/queue/{action}")
    async def queue_action(action: str):
        if action in ("pause", "pause_all"):
            # pause = nezačínat další, rozpracované doběhnou; pause_all = přerušit i rozpracované
            S.db.kv_set("queue_paused", True)
            S.db.kv_set("queue_pause_reason", "user")
            S.db.kv_set("queue_pause_hard", action == "pause_all")
        elif action == "resume":
            S.db.kv_set("queue_paused", False)
            S.db.kv_set("queue_pause_reason", None)
            S.db.kv_set("queue_pause_hard", False)
            S.db.kv_set("cookies_error", None)
        else:
            raise HTTPException(404)
        return {"ok": True}

    # ------------------------------------------------------------ historie
    # ------------------------------------------------------------ odběry
    def sub_out(s: dict, counts: dict) -> dict:
        d = {k: s[k] for k in ("id", "url", "kind", "title", "thumb_url", "folder", "since", "enabled", "last_check",
                               "last_error", "created_at", "check_hours", "by_playlist")}
        d["tabs"] = json.loads(s["tabs"]) if s["tabs"] else None
        d["config"] = json.loads(s["config"]) if s.get("config") else None
        d["pending"] = len(json.loads(s["pending"])) if s["pending"] else 0
        d.update({"queued": 0, "running": 0, "done": 0, "failed": 0, "bytes": 0}, **counts.get(s["id"], {}))
        return d

    def parse_hours(v):
        """Vlastní interval kontroly v hodinách; prázdné/„default“ = globální nastavení."""
        if v in (None, "", "default", 0, "0"):
            return None
        try:
            h = float(v)
        except (TypeError, ValueError):
            raise HTTPException(400, "Neplatný interval kontroly.")
        if h not in subscriptions.CHECK_CHOICES:
            raise HTTPException(400, "Interval kontroly: 3 h, 6 h, 12 h, 1 den, 3 dny, 1 týden nebo 1 měsíc.")
        return h

    def parse_tabs(v):
        if v in (None, "", []):
            return None
        if not isinstance(v, list) or any(x not in ("videos", "shorts", "streams") for x in v):
            raise HTTPException(400, "záložky kanálu: videos, shorts, streams")
        return v

    async def check_folder(folder: str) -> str:
        folder = str(folder or "").strip()
        ok, msg = await asyncio.to_thread(check_dir_writable, folder)
        if not ok:
            raise HTTPException(400, msg)
        return str(Path(folder).expanduser())

    @app.get("/api/subscriptions")
    async def subs_list():
        counts, subs = await asyncio.to_thread(lambda: (S.db.sub_counts(), S.db.sub_list()))
        return {"items": [sub_out(s, counts) for s in subs],
                "check_hours": S.settings.get("subscription_check_hours")}

    @app.post("/api/subscriptions/preview-page")
    async def subs_preview_page(req: Request):
        """Náhled odběru ze stránky: co by se našlo (díly s daty, vzor odkazů, stránkování)."""
        body = await req.json()
        urls, _ = urls_limited(str(body.get("url") or ""), 1)
        if not urls:
            raise HTTPException(400, "Zadejte platnou URL stránky se seznamem videí.")
        try:
            det = await pagelist.analyze(urls[0], S.settings.all())
        except pagelist.PageError as e:
            raise HTTPException(400, str(e))
        det["items"] = det["items"][:12]
        return det

    @app.post("/api/subscriptions")
    async def subs_add(req: Request):
        body = await req.json()
        urls, _ = urls_limited(str(body.get("url") or ""), 1)
        if not urls:
            raise HTTPException(400, "Zadejte platnou URL kanálu nebo playlistu.")
        url = urls[0]
        if S.db.query("select 1 from subscriptions where url=?", (url,)):
            raise HTTPException(409, "Tento odběr už existuje.")
        try:
            since = subscriptions.parse_since(body.get("since", "now"))
        except ValueError as e:
            raise HTTPException(400, str(e))
        tabs = parse_tabs(body.get("tabs"))
        name = str(body.get("title") or "").strip() or None
        if body.get("kind") == "page":
            # odběr ze stránky s videi: bez kontroly přes yt-dlp, vzor odkazů najde a ověří pagelist
            try:
                det = await pagelist.analyze(url, S.settings.all())
            except pagelist.PageError as e:
                raise HTTPException(400, str(e))
            cfg = {k: det.get(k) for k in ("item_regex", "page_param", "page_start", "page_template")}
            for k in ("item_regex", "page_param", "page_template"):
                if body.get(k) is not None and str(body[k]).strip():
                    cfg[k] = str(body[k]).strip()
            try:
                re.compile(cfg["item_regex"])
            except re.error as e:
                raise HTTPException(400, f"Neplatný vzor odkazů: {e}")
            title = name or det.get("title") or urlparse(url).netloc
            folder = str(body.get("folder") or "").strip() or str(Path(S.settings.get("download_dir")) / sanitize_filename(title))
            folder = await check_folder(folder)
            sid = S.db.sub_add(url, folder, kind="page", title=title, since=since, config=cfg, check_hours=parse_hours(body.get("check_hours")))
            return sub_out(S.db.sub_get(sid), S.db.sub_counts())
        res = await probe_url(url, S.runner.ctx())
        if name:
            res["title"] = name
        if res["type"] == "none":
            # není to kanál ani video? Možná je to stránka se seznamem videí (odběr typu „Stránka“)
            try:
                det = await pagelist.analyze(url, S.settings.all())
            except pagelist.PageError:
                det = None
            if det and len(det["items"]) >= 2:
                raise HTTPException(400, f"Tato adresa není kanál ani playlist, ale vypadá jako stránka se seznamem videí "
                                         f"(nalezeno {len(det['items'])}). Přepněte zdroj na „Stránka s videi“.")
            raise HTTPException(400, f"URL se nepodařilo zkontrolovat: {res['error']}")
        if res["type"] not in ("channel", "playlist"):
            raise HTTPException(400, "Tato URL je jedno video, ne kanál ani playlist. Odběr jde zřídit jen na seznam videí.")
        folder = str(body.get("folder") or "").strip() or str(Path(S.settings.get("download_dir")) / sanitize_filename(res["title"] or "odběr"))
        folder = await check_folder(folder)
        sid = S.db.sub_add(url, folder, kind=res["type"], title=res.get("title"), thumb_url=res.get("thumb_url"),
                           since=since, tabs=tabs, check_hours=parse_hours(body.get("check_hours")),
                           by_playlist=1 if body.get("by_playlist") and res["type"] == "channel" else 0)
        return sub_out(S.db.sub_get(sid), S.db.sub_counts())

    def need_sub(sid: int) -> dict:
        s = S.db.sub_get(sid)
        if not s:
            raise HTTPException(404, "Odběr neexistuje.")
        return s

    sub_thumb_miss: dict[int, float] = {}                              # nepodařená miniatura odběru: znovu až za 10 minut

    def sub_thumb_path(sid: int) -> Path:
        return thumbs.cache_dir(S.data) / f"sub-{int(sid)}.jpg"        # cache_dir složku vytvoří

    def _sub_thumb_fetch(sid: int, url: str) -> Path | None:
        """Stáhne miniaturu odběru serverem (netsafe: jen veřejné adresy, limit velikosti a času) a ověří, že je to obrázek."""
        dest = sub_thumb_path(sid)
        if dest.is_file() and dest.stat().st_size > 0:
            return dest
        tmp = dest.with_name(f"{dest.name}.{uuid.uuid4().hex[:8]}.part")
        try:
            if thumbs.fetch(url, tmp) and catalogdetails.looks_like_image(tmp):
                os.replace(tmp, dest)
                return dest
            return None
        finally:
            tmp.unlink(missing_ok=True)

    @app.get("/api/sub-thumb/{sid}")
    async def sub_thumb(sid: int):
        """Miniatura odběru přes server: prohlížeč nenačítá obrázky z cizích serverů (neprozradí IP ani nic v LAN)."""
        s = need_sub(sid)
        now = time.time()
        p = sub_thumb_path(sid)
        if not (p.is_file() and p.stat().st_size > 0):
            url = str(s.get("thumb_url") or "")
            if not url.lower().startswith(("http://", "https://")) or now - sub_thumb_miss.get(sid, 0) < 600:
                raise HTTPException(404, headers={"Cache-Control": "max-age=600"})
            got = await asyncio.to_thread(_sub_thumb_fetch, sid, url)
            if not got:
                if len(sub_thumb_miss) > 5000:
                    sub_thumb_miss.clear()
                sub_thumb_miss[sid] = now
                raise HTTPException(404, headers={"Cache-Control": "max-age=600"})
            p = got
        sub_thumb_miss.pop(sid, None)

        def sniff() -> bytes:
            with open(p, "rb") as f:
                return f.read(16)
        head = await asyncio.to_thread(sniff)
        mt = "image/jpeg"
        if head[:4] == b"\x89PNG":
            mt = "image/png"
        elif head[8:12] == b"WEBP":
            mt = "image/webp"
        elif head[:3] == b"GIF":
            mt = "image/gif"
        return FileResponse(p, media_type=mt, headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/subscriptions/{sid}")
    async def subs_get(sid: int):
        return sub_out(need_sub(sid), S.db.sub_counts())

    @app.put("/api/subscriptions/{sid}")
    async def subs_put(sid: int, req: Request):
        need_sub(sid)
        body = await req.json()
        ch: dict = {}
        if "folder" in body:
            ch["folder"] = await check_folder(body["folder"])
        if "since" in body:
            try:
                ch["since"] = subscriptions.parse_since(body["since"])
            except ValueError as e:
                raise HTTPException(400, str(e))
            if ch["since"] != (S.db.sub_get(sid) or {}).get("since"):
                ch["seen_old"] = None   # závěry „starší než datum“ platí jen pro původní datum (jinak by se zahozená videa vrátila)
        if "enabled" in body:
            ch["enabled"] = 1 if body["enabled"] else 0
        if "check_hours" in body:
            ch["check_hours"] = parse_hours(body["check_hours"])
        if "tabs" in body:
            ch["tabs"] = parse_tabs(body["tabs"])
        if "by_playlist" in body:
            ch["by_playlist"] = 1 if body["by_playlist"] and need_sub(sid)["kind"] == "channel" else 0
        if "title" in body and str(body["title"]).strip():
            ch["title"] = str(body["title"]).strip()
        async with sub_lock(sid):                  # dvojklik zapnout/vypnout: změny a pozastavení videí jedna po druhé
            before = need_sub(sid)
            was = bool(before["enabled"])
            S.db.sub_update(sid, **ch)
            if "enabled" in ch:                    # pozastavení odběru zastaví i jeho videa ve frontě, zapnutí je obnoví
                now_on = bool((S.db.sub_get(sid) or {}).get("enabled"))      # vždy podle poslední hodnoty v databázi
                if now_on != was:
                    await asyncio.to_thread(S.runner.pause_subscription_jobs, sid, not now_on)
            if "folder" in ch and ch["folder"] != before.get("folder"):
                await asyncio.to_thread(_move_sub_jobs, sid, before.get("folder") or "", ch["folder"])
        if ch.get("by_playlist") == 0:
            _forget_playlist_cache(sid)
        return sub_out(S.db.sub_get(sid), S.db.sub_counts())

    sub_locks: dict[int, asyncio.Lock] = {}

    def sub_lock(sid: int) -> asyncio.Lock:
        return sub_locks.setdefault(int(sid), asyncio.Lock())

    def _forget_playlist_cache(sid: int) -> None:
        fn = getattr(subscriptions, "forget_playlist_cache", None)
        if callable(fn):
            try:
                fn(sid)
            except Exception:  # noqa: BLE001
                log.warning("odběr %s: nepodařilo se zapomenout cache playlistů", sid, exc_info=True)

    def _move_sub_jobs(sid: int, old: str, new: str) -> None:
        """Už zařazená videa odběru se uloží do nové složky; podsložky (playlisty) se zachovají: <stará>/<playlist> → <nová>/<playlist>."""
        oldp = _norm_path(old) if old else None
        for j in S.db.query("select id, target_dir from jobs where sub_id=? and status in ('new','probing','confirm','queued')", (sid,)):
            td, dest = j.get("target_dir"), new
            if oldp is not None and td:
                try:
                    rel = _norm_path(td).relative_to(oldp)
                    dest = str(Path(new) / rel) if str(rel) != "." else new
                except ValueError:
                    pass
            if td != dest:
                S.db.update(j["id"], target_dir=dest)

    @app.delete("/api/subscriptions/{sid}")
    async def subs_delete(sid: int, keep_history: bool = True):
        need_sub(sid)
        for j in S.db.query("select id from jobs where sub_id=? and status='running'", (sid,)):
            S.runner.cancel(j["id"])
        await asyncio.to_thread(S.db.sub_delete, sid, keep_history=keep_history)
        _forget_playlist_cache(sid)
        sub_locks.pop(int(sid), None)
        sub_thumb_miss.pop(int(sid), None)
        try:
            sub_thumb_path(sid).unlink(missing_ok=True)                 # miniatura smazaného odběru (stejné ID může dostat nový)
        except OSError:
            log.warning("odběr %s: miniaturu se nepodařilo smazat", sid, exc_info=True)
        return {"ok": True}

    @app.post("/api/subscriptions/{sid}/check")
    async def subs_check(sid: int):
        need_sub(sid)
        if not S.runner.check_subscription_now(sid):
            raise HTTPException(409, "Právě se kontroluje jiný odběr, zkuste to za chvíli.")
        return {"ok": True}

    @app.post("/api/subscriptions/{sid}/confirm")
    async def subs_confirm(sid: int):
        need_sub(sid)
        return {"queued": await asyncio.to_thread(subscriptions.confirm_pending, S.db, sid)}

    @app.post("/api/subscriptions/{sid}/reject")
    async def subs_reject(sid: int):
        need_sub(sid)
        return {"rejected": subscriptions.reject_pending(S.db, sid)}

    @app.get("/api/history")
    async def history(q: str = "", status: str = "", days: int = 0, offset: int = 0, limit: int = 50, sub: int = 0):
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        def read():                                                  # dotazy do databáze mimo smyčku událostí
            rows = S.db.history(q=q, status=status, days=days, offset=offset, limit=limit, sub=sub)
            matched = S.db.history_count(q=q, status=status, days=days, sub=sub)
            total = S.db.query("select count(*) n, coalesce(sum(filesize),0) b from jobs where status='done'" + (" and sub_id=? and hide_sub=0" if sub else " and hide_global=0"),
                               (sub,) if sub else ())[0]
            return rows, matched, total
        rows, matched, total = await asyncio.to_thread(read)

        def out():
            items = []
            for r in rows:
                o = job_out(r)
                if r["status"] == "done":
                    o["file_exists"] = bool(r.get("filepath")) and Path(r["filepath"]).exists()
                items.append(o)
            return items
        return {"items": await asyncio.to_thread(out), "total_done": total["n"], "total_bytes": total["b"],
                "matched": matched, "offset": offset, "limit": limit}

    @app.delete("/api/history")
    async def clear_history(req: Request):
        try:
            body = await req.json()
        except Exception:  # noqa: BLE001
            body = {}
        f = body.get("filter")
        forgot = 0
        if body.get("forget_archive"):
            # vyřadit z archivu stažených jen hotová a přeskočená videa (jen u nich archiv záznam má);
            # musí proběhnout dřív, než záznamy zmizí z databáze
            if isinstance(f, dict):
                jobs = S.db.history(q=str(f.get("q") or ""), status=str(f.get("status") or ""), days=int(f.get("days") or 0), limit=10 ** 9, sub=int(f.get("sub") or 0))
            elif body.get("ids"):
                jobs = [j for j in (S.db.get(int(i)) for i in body["ids"]) if j]
            else:                                                    # jen historie zobrazeného odběru (ta se pak i smaže), jinak celá
                jobs = S.db.history(limit=10 ** 9, sub=int(body.get("view") or 0))
            forgot = await asyncio.to_thread(S.runner.archive_forget_many, [j for j in jobs if j["status"] in ("done", "skipped")])
        scope = "both" if body.get("scope") == "both" or body.get("forget_archive") else "here"    # vyřazená z archivu se mažou úplně: skrytý záznam by odběr
        if isinstance(f, dict):                                                                       # (podle záznamů úloh odběru) dál bral jako už zařazené video  # hromadně podle aktuálního filtru (hledání, stav, období)
            n = await asyncio.to_thread(S.db.delete_history_matching, str(f.get("q") or ""), str(f.get("status") or ""), int(f.get("days") or 0), int(f.get("sub") or 0), scope)
        else:
            n = await asyncio.to_thread(S.db.delete_history, body.get("ids"), int(body.get("view") or 0), scope)
        return {"deleted": n, "archive_removed": forgot}

    def _schedule_restart():
        stop = getattr(S, "stop", None)
        if stop is None:
            raise HTTPException(501, "Restart není v tomto režimu k dispozici")
        S.restart = True
        asyncio.get_running_loop().call_later(0.5, stop.set)

    @app.post("/api/restart")
    async def restart_app():
        """Řádně ukončí aplikaci a spustí ji znovu (rozpracovaná stahování se vrátí do fronty)."""
        _schedule_restart()
        return {"ok": True, "docker": in_docker()}

    # --- záloha a obnova (export a import) ------------------------------------------------------
    @app.get("/api/backup")
    async def backup_download(thumbs: int = 0, plain: int = 0):
        try:
            p = await asyncio.to_thread(backup.create, S.data, None, bool(thumbs), not plain)
        except backup.BackupError as e:
            raise HTTPException(400, str(e))
        return FileResponse(p, media_type="application/zip" if plain else "application/octet-stream",
                            filename=backup.default_name(not plain), background=BackgroundTask(p.unlink, missing_ok=True))

    def _restore_status():
        pend = backup.pending(S.data)
        return {"pending": pend, "last": backup.last_result(S.data)}

    @app.middleware("http")
    async def _restore_size_guard(request: Request, call_next):
        """Velikost nahrané zálohy se pozná z hlavičky ještě před uložením celého těla do dočasného souboru."""
        if request.method == "POST" and request.url.path == "/api/restore":
            try:
                size = int(request.headers.get("content-length") or 0)
            except ValueError:
                size = 0
            if size > MAX_RESTORE_BYTES:
                return JSONResponse({"detail": "záloha je příliš velká"}, status_code=413)
            # (podrobnou kontrolu – i bez Content-Length a volné místo v dočasné složce – dělá vnější vrstva BodyLimit)
        return await call_next(request)

    @app.get("/api/restore")
    async def restore_status():
        return _restore_status()

    @app.post("/api/restore")
    async def restore_stage(file: UploadFile = File(...), key: str = Form("")):
        """Nahraje zálohu a ověří ji. Samotná obnova se provede až po potvrzení a restartu."""
        import shutil
        import tempfile
        fd, name = tempfile.mkstemp(suffix=".zip", prefix="vd-restore-")
        tmp = Path(name)
        try:
            def save_upload() -> None:
                with os.fdopen(fd, "wb") as out:                               # fdopen převezme (a zavře) deskriptor z mkstemp
                    total = 0
                    while chunk := file.file.read(1 << 20):
                        total += len(chunk)
                        if total > MAX_RESTORE_BYTES:
                            raise HTTPException(413, "Záloha je příliš velká.")
                        out.write(chunk)
            await asyncio.to_thread(save_upload)                              # velký soubor nezastaví smyčku událostí
            man = await asyncio.to_thread(backup.stage, S.data, tmp, key.strip() or None)
        except backup.KeyNeededError as e:
            raise HTTPException(400, "KEY_NEEDED: " + str(e))                 # GUI se zeptá na klíč záloh a nahraje znovu
        except backup.BackupError as e:
            raise HTTPException(400, str(e))
        finally:
            tmp.unlink(missing_ok=True)
        return {"manifest": man}

    @app.post("/api/restore/apply")
    async def restore_apply(req: Request):
        """Potvrdí obnovu: uloží případný přepis cest a restartuje aplikaci (obnova proběhne při startu)."""
        body = await req.json() if (await req.body()) else {}
        if backup.pending(S.data) is None:
            raise HTTPException(409, "Není připravená žádná záloha k obnově.")
        try:
            backup.set_remap(S.data, str(body.get("remap_old") or ""), str(body.get("remap_new") or ""))
        except backup.BackupError as e:
            raise HTTPException(400, str(e))
        _schedule_restart()
        return {"ok": True, "docker": in_docker()}

    # --- časový rozvrh -------------------------------------------------------------------------
    @app.get("/api/schedule")
    async def schedule_status():
        return await asyncio.to_thread(lambda: schedule.describe(S.settings.all(), S.db))

    @app.post("/api/schedule/override")
    async def schedule_override(req: Request):
        """Dočasně obejde rozvrh: {hours: 1|3|6}."""
        body = await req.json()
        hours = body.get("hours") if isinstance(body, dict) else None
        if isinstance(hours, bool) or hours not in schedule.OVERRIDE_CHOICES:
            raise HTTPException(400, "Povolené hodnoty: 1, 3 nebo 6 hodin.")
        schedule.set_override(S.db, hours)
        return await asyncio.to_thread(lambda: schedule.describe(S.settings.all(), S.db))

    @app.delete("/api/schedule/override")
    async def schedule_override_clear():
        schedule.clear_override(S.db)
        return await asyncio.to_thread(lambda: schedule.describe(S.settings.all(), S.db))

    # --- katalog -------------------------------------------------------------------------------
    def _details():
        return (getattr(S, "catalog_details", None) or catalogdetails.DetailWorker(S)).status()

    def _overview():
        return {**catalog.sources_out(S.db), "details": _details()}

    # GET se mezi obnoveními v okně 2 s nepočítá znovu (na NAS jsou dotazy drahé); „gen“ se zvýší při každém zápisu
    ov_cache: dict = {"t": 0.0, "v": None, "gen": 0}

    ov_lock = asyncio.Lock()                # jeden výpočet přehledu naráz; ostatní GET počkají a dostanou výsledek z cache

    def _drop_overview(request: Request) -> None:
        if request.method != "GET" and request.url.path.startswith("/api/catalog"):
            ov_cache["v"] = None
            ov_cache["gen"] += 1

    @app.middleware("http")
    async def catalog_cache_invalidate(request: Request, call_next):
        """Po úspěšném zápisu do katalogu se přehled znovu nepoužije z cache. Odmítnutý požadavek (401, 403, 4xx) cache nemaže;
        výjimka (částečně provedený zápis) ji maže taky."""
        try:
            resp = await call_next(request)
        except Exception:
            _drop_overview(request)
            raise
        if resp.status_code < 400:
            _drop_overview(request)
        return resp

    @app.get("/api/catalog")
    async def catalog_overview():
        async with ov_lock:
            now = time.monotonic()
            if ov_cache["v"] is not None and now - ov_cache["t"] < 2.0:
                return ov_cache["v"]
            gen = ov_cache["gen"]
            v = await asyncio.to_thread(_overview)
            if ov_cache["gen"] == gen:      # zápis proběhl během výpočtu: výsledek je starý, do cache se neukládá
                ov_cache.update(t=time.monotonic(), v=v)
            return v

    @app.post("/api/catalog/pause")
    async def catalog_pause(req: Request):
        """Pozastaví nebo obnoví zjišťování podrobností a stahování miniatur: {paused: true|false}."""
        body = await req.json()
        if not isinstance(body, dict) or not isinstance(body.get("paused"), bool):
            raise HTTPException(400, "Očekává se {paused: true|false}.")
        S.db.kv_set("catalog_paused", body["paused"])
        return await asyncio.to_thread(_overview)

    @app.post("/api/catalog/retry")
    async def catalog_retry(req: Request):
        """Zařadí znovu videa, kterým se podrobnosti nebo miniatura nepodařily zjistit: {source?: id}."""
        body = await req.json() if (await req.body()) else {}
        src = body.get("source") if isinstance(body, dict) else None
        if src is not None and (not isinstance(src, int) or isinstance(src, bool) or not 0 < src < 2 ** 62):
            raise HTTPException(400, "Neplatný zdroj.")
        res = await asyncio.to_thread(catalogdetails.retry_failed, S.db, src)
        return {**res, "overview": await asyncio.to_thread(_overview)}

    @app.get("/api/catalog/disk")
    async def catalog_disk():
        """Místo na disku: miniatury a animace katalogu (počet souborů a bajty)."""
        return await asyncio.to_thread(catalog.disk_usage, catalog.thumbs_dir(S.data, S.settings))

    @app.post("/api/catalog/anim/delete")
    async def catalog_anim_delete():
        """Smaže všechny animace katalogu (statické miniatury zůstanou). Při zapnutém stahování animací se stáhnou znovu."""
        res = await asyncio.to_thread(catalog.delete_anims, S.db, catalog.thumbs_dir(S.data, S.settings))
        return {**res, "disk": await asyncio.to_thread(catalog.disk_usage, catalog.thumbs_dir(S.data, S.settings)),
                "overview": await asyncio.to_thread(_overview)}

    @app.post("/api/catalog/dates/refill")
    async def catalog_dates_refill(req: Request):
        """Doplní datum zveřejnění u už načtených videí: {source?: id}. Znovu zjistí podrobnosti videí, u kterých datum chybí."""
        body = await req.json() if (await req.body()) else {}
        src = body.get("source") if isinstance(body, dict) else None
        if src is not None and (not isinstance(src, int) or isinstance(src, bool) or not 0 < src < 2 ** 62):
            raise HTTPException(400, "Neplatný zdroj.")
        res = await asyncio.to_thread(catalogdetails.refill_dates, S.db, src)
        w = getattr(S, "catalog_details", None)
        if w is not None and any(res.values()):
            w.request_manual()                          # ruční akce spustí doplnění hned, i mimo okno rozvrhu
        return {**res, "overview": await asyncio.to_thread(_overview)}

    @app.post("/api/catalog/sources/{sid}/expand")
    async def catalog_expand(sid: int, req: Request):
        """Zdroj se seznamem playlistů: {urls: [...]} přidá vybrané playlisty jako samostatné zdroje a původní zdroj odebere."""
        body = await req.json()
        urls = body.get("urls") if isinstance(body, dict) else None
        if not isinstance(urls, list) or not all(isinstance(u, str) for u in urls):
            raise HTTPException(400, "Chybí seznam adres playlistů.")
        res = await asyncio.to_thread(catalog.expand_source, S.db, sid, urls, catalog.thumbs_dir(S.data, S.settings))
        if res is None:
            raise HTTPException(404, "Zdroj nenalezen nebo už není ve stavu výběru playlistů.")
        return {**res, "overview": await asyncio.to_thread(_overview)}

    @app.post("/api/catalog/sources/{sid}/keep")
    async def catalog_keep(sid: int):
        """Vyřízený zdroj (už v něm nic nezbývá) zůstane a dál se zjišťuje; na dotaz se znovu zeptá až po nových videích."""
        if not await asyncio.to_thread(catalog.keep_source, S.db, sid):
            raise HTTPException(404, "Zdroj nenalezen.")
        return await asyncio.to_thread(_overview)

    @app.post("/api/catalog/anim/refill")
    async def catalog_anim_refill(req: Request):
        """Doplní animace u už načtených videí: {source?: id}. Znovu zjistí podrobnosti videí bez adresy animace a dá další pokus
        těm, kterým se stažení nepodařilo."""
        body = await req.json() if (await req.body()) else {}
        src = body.get("source") if isinstance(body, dict) else None
        if src is not None and (not isinstance(src, int) or isinstance(src, bool) or not 0 < src < 2 ** 62):
            raise HTTPException(400, "Neplatný zdroj.")
        res = await asyncio.to_thread(catalogdetails.refill_anims, S.db, src)
        w = getattr(S, "catalog_details", None)
        if w is not None:
            w.src_scanned.clear()                       # Doplnit animace: stránky zdrojů se prohledají znovu
            if any(res.values()):
                w.request_manual()                      # ruční akce spustí doplnění hned, i mimo okno rozvrhu
        return {**res, "overview": await asyncio.to_thread(_overview)}

    @app.post("/api/catalog/items/action")
    async def catalog_items_action(req: Request):
        """Hromadná akce nad položkami: {action: "remove" | "download", ids: [...]} nebo {action, filter: {...}, exclude: [...]};
        u „download“ navíc {force: true} (stáhnout znovu i dříve stažená)."""
        try:
            body = await req.json()
        except ValueError:
            raise HTTPException(400, "Neplatný požadavek.")
        if not isinstance(body, dict) or body.get("action") not in ("remove", "download"):
            raise HTTPException(400, "Neznámá akce.")
        try:
            ids = await asyncio.to_thread(catalog.select_ids, S.db, body)
        except ValueError as e:
            raise HTTPException(400, f"Neplatný výběr: {e}")
        expect = body.get("expect")
        if isinstance(expect, int) and not isinstance(expect, bool) and len(ids) > expect:       # výběr podle filtru se od potvrzení rozrostl
            raise HTTPException(409, f"Počet videí se mezitím změnil ({len(ids)} místo {expect}). Zopakujte výběr.")
        if body["action"] == "download":
            res = await asyncio.to_thread(catalog.queue_items, S.db, S.runner, ids, body.get("force") is True)
        else:
            res = await asyncio.to_thread(catalog.remove_items, S.db, ids, catalog.thumbs_dir(S.data, S.settings))
        return {**res, "overview": await asyncio.to_thread(_overview)}

    @app.get("/api/catalog/thumb/{item_id}")
    async def catalog_thumb(item_id: int):
        rows = await asyncio.to_thread(S.db.query, "select thumb_file from catalog_items where id=?", (item_id,)) if item_id < 2 ** 62 else []
        name = rows[0]["thumb_file"] if rows else None
        if not name or not catalog.THUMB_NAME.match(name):
            raise HTTPException(404, "Miniatura není.")
        p = catalog.thumbs_dir(S.data, S.settings) / name
        if not await fs_call(p.is_file):
            raise HTTPException(404, "Miniatura není.")
        mt = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}.get(p.suffix.lower(), "application/octet-stream")
        return FileResponse(p, media_type=mt, headers={"Cache-Control": "max-age=86400"})

    @app.get("/api/catalog/anim/{item_id}")
    async def catalog_anim(item_id: int):
        rows = await asyncio.to_thread(S.db.query, "select anim_file from catalog_items where id=?", (item_id,)) if item_id < 2 ** 62 else []
        name = rows[0]["anim_file"] if rows else None
        if not name or not catalog.ANIM_NAME.match(name):
            raise HTTPException(404, "Animace není.")
        p = catalog.thumbs_dir(S.data, S.settings) / name
        if not await fs_call(p.is_file):
            raise HTTPException(404, "Animace není.")
        mt = {".mp4": "video/mp4", ".webm": "video/webm", ".gif": "image/gif", ".webp": "image/webp"}.get(p.suffix.lower(), "application/octet-stream")
        return FileResponse(p, media_type=mt, headers={"Cache-Control": "max-age=86400"})

    @app.post("/api/catalog/sources")
    async def catalog_add(req: Request):
        """Přidá zdroje do fronty zjišťování: {text: "adresy po řádcích"} a/nebo {urls: [...]}. Adresa, která už v katalogu
        je, se načte znovu celá (jako „načíst znovu vše“)."""
        try:
            body = await req.json()
        except ValueError:
            raise HTTPException(400, "Neplatný požadavek.")
        text, urls_in = (body.get("text") or "", body.get("urls") or []) if isinstance(body, dict) else (None, None)
        if not isinstance(text, str) or not isinstance(urls_in, list) or not all(isinstance(u, str) for u in urls_in):
            raise HTTPException(400, "Neplatný požadavek: čeká se text nebo seznam adres.")
        if len(text) > 1_000_000 or len(urls_in) > 100_000:
            raise HTTPException(413, "Příliš mnoho adres najednou.")
        urls, invalid = catalog.parse_urls(text + "\n" + "\n".join(urls_in))
        if not urls and not invalid:
            raise HTTPException(400, "Zadejte aspoň jednu adresu.")
        res = await asyncio.to_thread(catalog.add_sources, S.db, urls)
        return {**res, "invalid": invalid[:50], "invalid_count": len(invalid), "overview": await asyncio.to_thread(_overview)}

    @app.post("/api/catalog/sources/refresh")
    async def catalog_refresh_all():
        """Obnoví všechny zdroje (najde jen nová videa)."""
        n = await asyncio.to_thread(catalog.rescan_all, S.db)
        return {"queued": n, "overview": await asyncio.to_thread(_overview)}

    @app.delete("/api/catalog/sources/{sid}")
    async def catalog_delete(sid: int, keep_items: int = 0):
        """Odebere zdroj; `keep_items=1`: videa zdroje zůstanou v katalogu (zdroj se jen odpojí)."""
        if not await asyncio.to_thread(catalog.delete_source, S.db, sid, catalog.thumbs_dir(S.data, S.settings), bool(keep_items)):
            raise HTTPException(404, "Zdroj nenalezen.")
        return await asyncio.to_thread(_overview)

    async def _rescan(sid: int, mode: str):
        r = await asyncio.to_thread(catalog.rescan_source, S.db, sid, mode)
        if r is None:
            raise HTTPException(404, "Zdroj nenalezen.")
        if r is False:
            raise HTTPException(409, "Zdroj se právě zjišťuje.")
        return await asyncio.to_thread(_overview)

    @app.post("/api/catalog/sources/{sid}/refresh")
    async def catalog_refresh(sid: int):
        """Hledá nová videa: přidá jen ta, která zdroj dosud nenabídl."""
        return await _rescan(sid, "new")

    @app.post("/api/catalog/sources/{sid}/reload")
    async def catalog_reload(sid: int):
        """Načte znovu vše: nabídne znovu i odmítnutá a stažená videa (s odznaky)."""
        return await _rescan(sid, "all")

    @app.get("/api/catalog/items")
    async def catalog_items(source: int = 0, q: str = "", res: str = "", state: str = "", sort: str = "pos", dir: str = "asc",
                            limit: int = 100, offset: int = 0, anim: str = "", age: str = "", dur: str = ""):
        split = lambda v: [x for x in v.split(",") if x]  # noqa: E731
        source = source if source < 2 ** 62 else -1          # mimo rozsah databáze: nic nevyhovuje
        return await asyncio.to_thread(catalog.query_items, S.db, source or None, q, split(res), split(state), sort, dir, limit, offset, split(anim), age, split(dur))

    # --- aktualizace aplikace zevnitř -----------------------------------------------------------
    async def _app_call(fn, *a, **kw):
        try:
            return await asyncio.to_thread(fn, *a, **kw)
        except appupdate.UpdateError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/app")
    async def app_status():
        return await asyncio.to_thread(updater.status, S)

    @app.post("/api/app/check")
    async def app_check():
        return await _app_call(updater.do_check, S)

    @app.post("/api/app/update")
    async def app_update(req: Request):
        body = await req.json() if (await req.body()) else {}
        return await _app_call(updater.do_update, S, bool(body.get("force")))

    @app.post("/api/app/apply")
    async def app_apply():
        """Restart po doběhnutí běžících stahování (fronta se měkce pozastaví a po restartu obnoví)."""
        st = await asyncio.to_thread(updater.status, S)
        if not st["prepared"]:
            raise HTTPException(409, "Žádná nová verze není připravená k restartu.")
        if st["applying"]:
            return st
        updater.spawn_apply(S)
        await asyncio.sleep(0.05)
        return await asyncio.to_thread(updater.status, S)

    @app.post("/api/app/rollback")
    async def app_rollback(req: Request):
        body = await req.json() if (await req.body()) else {}
        if body.get("restore_db"):   # databáze se za běhu přepsat nesmí (katalog, odběry i bot ji dál používají)
            raise HTTPException(409, "Obnovu databáze lze provést jen z příkazové řádky při zastaveném programu: viddown app rollback --restore-db.")
        return await _app_call(updater.do_rollback, S, bool(body.get("restore_db")))

    @app.post("/api/app/unskip")
    async def app_unskip(req: Request):
        ver = str((await req.json()).get("version") or "")
        await asyncio.to_thread(updater.store(S).unskip, ver)
        return await asyncio.to_thread(updater.status, S)

    @app.post("/api/app/dismiss")
    async def app_dismiss(req: Request):
        t = float((await req.json()).get("t") or 0)
        await asyncio.to_thread(updater.store(S).update_state, dismissed=t)
        updater._BANNER_CACHE["t"] = 0.0
        return await asyncio.to_thread(updater.status, S)

    @app.post("/api/app/token")
    async def app_token(req: Request):
        """Uloží (nebo smaže, když je prázdný) token pro čtení vydání z GitHubu. Zpět se nikdy nevrací."""
        S.secrets.set_app_update_token(str((await req.json()).get("token") or ""))
        return await asyncio.to_thread(updater.status, S)

    # --- automatické zálohy ---------------------------------------------------------------------
    async def _ab_status():
        fold = autobackup.folder(S.data, S.settings)
        items = await asyncio.to_thread(autobackup.list_backups, fold)
        return {"enabled": bool(S.settings.get("auto_backup")), "dir": str(fold), "hours": S.settings.get("auto_backup_hours"),
                "keep": S.settings.get("auto_backup_keep"), "state": autobackup.state(S.db),
                "next": autobackup.next_due(S.settings, S.db), "backups": items[:20]}

    @app.get("/api/autobackup")
    async def autobackup_status():
        return await _ab_status()

    @app.post("/api/autobackup/run")
    async def autobackup_run():
        try:
            await asyncio.to_thread(autobackup.run, S)
        except backup.BackupError as e:
            raise HTTPException(400, str(e))
        return await _ab_status()

    @app.post("/api/autobackup/restore")
    async def autobackup_restore(req: Request):
        """Připraví obnovu ze zálohy ve složce automatických záloh (bez stahování do prohlížeče)."""
        name = str((await req.json()).get("name") or "")
        p = autobackup.folder(S.data, S.settings) / name
        if not autobackup.NAME_RE.match(name) or not p.is_file():
            raise HTTPException(404, "Taková záloha ve složce není.")
        try:
            man = await asyncio.to_thread(backup.stage, S.data, p)
        except backup.BackupError as e:
            raise HTTPException(400, str(e))
        return {"manifest": man}

    @app.delete("/api/restore")
    async def restore_cancel():
        backup.clear_pending(S.data)
        return _restore_status()

    @app.get("/api/cpu")
    async def cpu_info():
        return dict(S.runner.cpu.out(), history=list(S.runner.cpu.history), mem_history=list(S.runner.cpu.mem_history),
                    rate_history={k: list(v) for k, v in S.runner.cpu.rate_history.items()}, step=2)

    # ------------------------------------------------------------ statistiky
    @app.get("/api/stats")
    async def stats(t0: float = 0, t1: float = 0, tz: int = 0, sub: int = 0):
        now = time.time()
        if not all(math.isfinite(x) for x in (t0, t1)):
            raise HTTPException(400, "Neplatné období.")
        t1 = min(t1 or now + 1, now + 86400 * 366)                       # obří čísla by vytvořila miliony prázdných intervalů
        tz = max(-14 * 60, min(14 * 60, int(tz)))
        if not t0:   # celé období: od prvního záznamu
            r = (await asyncio.to_thread(S.db.query, "select min(ts) m from downloads"))[0]["m"]
            t0 = min(r or now, t1 - 86400)
        t0 = max(0.0, min(t0, t1 - 1))
        r = await asyncio.to_thread(S.db.stats, t0, t1, tz, sub)
        # doplnit prázdné intervaly, ať graf nemá mezery
        step = {"%Y-%m-%d %H:00": 3600, "%Y-%m-%d": 86400}.get(r["fmt"])
        have = {x["b"]: x for x in r["series"]}
        out, off = [], tz * 60
        if step:
            cur = (int(t0 + off) // step) * step
            while cur < t1 + off:
                b = time.strftime(r["fmt"], time.gmtime(cur))
                out.append(have.get(b) or {"b": b, "n": 0, "bytes": 0, "failed": 0})
                cur += step
        else:
            y, m = time.gmtime(t0 + off)[:2]
            ey, em = time.gmtime(t1 + off)[:2]
            while (y, m) <= (ey, em):
                b = f"{y:04d}-{m:02d}"
                out.append(have.get(b) or {"b": b, "n": 0, "bytes": 0, "failed": 0})
                y, m = (y, m + 1) if m < 12 else (y + 1, 1)
        r["series"] = out[-5000:]
        r["t0"], r["t1"] = t0, t1
        return r

    @app.delete("/api/stats")
    async def stats_reset():
        return {"deleted": S.db.stats_reset()}

    # ------------------------------------------------------------ nastavení
    def settings_out():
        cp = cookies_path()
        return {"values": S.settings.all(), "defaults": DEFAULTS, "choices": CHOICES,
                "locked": S.settings.locked_keys(), "has_password": S.secrets.has_password(),
                "telegram_token_set": bool(S.secrets.telegram_token),
                "api_token_set": S.secrets.api_token_set(), "api_token_created": S.secrets.api_token_created(),
                "k2s_login_set": S.secrets.k2s_login() is not None,
                "cookies_file": {"exists": cp.exists(), "mtime": cp.stat().st_mtime if cp.exists() else None},
                "cookie_hosts": [{"host": h, "until": u} for h, u in sorted(cookiepolicy.learned(S.data).items())],
                "docker": in_docker()}

    @app.post("/api/settings/api-token")
    async def api_token_create():
        """Nový klíč API jen pro čtení (pro MCP a skripty). Ukáže se jen v odpovědi; starý klíč přestane platit."""
        token = await asyncio.to_thread(S.secrets.create_api_token)
        log.info("vytvořen klíč API jen pro čtení")
        return {"token": token, **settings_out()}

    @app.delete("/api/settings/api-token")
    async def api_token_revoke():
        await asyncio.to_thread(S.secrets.revoke_api_token)
        log.info("klíč API jen pro čtení zrušen")
        return settings_out()

    @app.get("/api/settings")
    async def get_settings():
        return settings_out()

    async def validate_dirs(changes: dict) -> None:
        """Cílová a dočasná složka: musí jít zapisovat, jinak se uložení odmítne."""
        for key in ("download_dir", "temp_dir", "auto_backup_dir", "catalog_thumbs_dir"):
            if key not in changes:
                continue
            val = str(changes[key] or "").strip()
            if key in ("temp_dir", "auto_backup_dir", "catalog_thumbs_dir") and not val:
                changes[key] = ""
                continue
            ok, msg = await asyncio.to_thread(check_dir_writable, val)
            if not ok:
                raise HTTPException(400, msg)
            changes[key] = str(Path(val).expanduser())

    @app.put("/api/settings")
    async def put_settings(req: Request):
        body = await req.json()
        locked = S.settings.locked_keys()
        changes = {k: v for k, v in body.items() if k not in locked}
        if "app_update_repo" in changes:                                # zdroj aktualizací se přes API měnit nedá (podvržený repozitář)
            if str(changes["app_update_repo"]).strip() != str(S.settings.get("app_update_repo")):
                raise HTTPException(400, "Repozitář aktualizací se nastavuje na serveru (VIDDOWN_APP_UPDATE_REPO), ne přes API.")
            changes.pop("app_update_repo")
        if changes.get("cookies_mode") == "browser" and in_docker():
            raise HTTPException(400, "V Dockeru nelze číst cookies z prohlížeče – aplikace neběží na stejném počítači "
                                     "jako prohlížeč. Exportujte cookies do souboru cookies.txt a nahrajte ho.")
        await validate_dirs(changes)
        if changes.get("selftest_url") and not str(changes["selftest_url"]).lower().startswith(("http://", "https://")):
            raise HTTPException(400, "Adresa kontrolního videa musí začínat http:// nebo https://.")
        if changes.get("network_access") and not S.secrets.has_password():
            raise HTTPException(400, "Nastavte nejdřív heslo do GUI.")
        old_thumbs = catalog.thumbs_dir(S.data, S.settings)
        try:
            S.settings.update(changes)
        except ValueError as e:
            raise HTTPException(400, str(e))
        new_thumbs = catalog.thumbs_dir(S.data, S.settings)
        if "catalog_thumbs_dir" in changes and new_thumbs != old_thumbs:      # stávající miniatury jdou s sebou (jinak by v katalogu chyběly)
            t = asyncio.get_running_loop().create_task(asyncio.to_thread(catalog.move_thumbs, old_thumbs, new_thumbs))
            bg_tasks.add(t)
            t.add_done_callback(bg_tasks.discard)
        if "telegram_chat_id" in changes and S.bot:
            S.bot.reload()
        return settings_out()

    @app.post("/api/settings/password")
    async def set_password(req: Request):
        body = await req.json()
        pw = str(body.get("password") or "")
        if pw and len(pw) < 6:
            raise HTTPException(400, "Heslo musí mít alespoň 6 znaků.")
        host_env = os.environ.get("VIDDOWN_HOST", "")
        listen = str(getattr(S, "listen_host", "") or "")                 # adresa, na které server skutečně poslouchá (nastaví daemon)
        wide = listen not in ("", "127.0.0.1", "localhost", "::1")
        allow_open = env_flag("VIDDOWN_ALLOW_NO_PASSWORD")
        exposed = (wide and not allow_open) or S.settings.get("network_access") or (host_env not in ("", "127.0.0.1", "localhost", "::1") and not allow_open)
        if not pw and exposed:
            raise HTTPException(400, "Při přístupu ze sítě je heslo povinné.")
        await asyncio.to_thread(S.secrets.set_password, pw)
        r = JSONResponse(settings_out())
        if pw:
            r.set_cookie("vd_session", token(), httponly=True, samesite="strict", max_age=60 * 60 * 24 * 30)
        return r

    @app.post("/api/settings/k2s_login")
    async def set_k2s_login(req: Request):
        """Přihlášení k Keep2Share (volitelné). Prázdné jméno i heslo = zrušit přihlášení a uložený token."""
        body = await req.json()
        user, pw = str(body.get("username") or "").strip(), str(body.get("password") or "")
        if bool(user) != bool(pw):
            raise HTTPException(400, "Zadejte jméno i heslo, nebo obojí nechte prázdné pro zrušení.")
        S.secrets.set_k2s_login(user, pw)
        return JSONResponse(settings_out())

    @app.post("/api/settings/telegram_token")
    async def set_tg(req: Request):
        body = await req.json()
        S.secrets.set_telegram_token(str(body.get("token") or ""))
        if S.bot:
            S.bot.reload()
        return settings_out()

    @app.post("/api/settings/cookies")
    async def upload_cookies(file: UploadFile = File(...)):
        data = await file.read(5 * 1024 * 1024 + 1)
        if len(data) > 5 * 1024 * 1024:
            raise HTTPException(413, "Soubor s cookies je příliš velký.")
        text = data.decode("utf-8", "replace")
        if "\t" not in text:
            raise HTTPException(400, "Soubor nevypadá jako cookies.txt (formát Netscape).")
        cp = cookies_path()
        tmpc = cp.with_suffix(".tmp")
        fd = os.open(tmpc, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)        # práva 600 od vzniku, zápis atomicky
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmpc, cp)
        S.settings.update({"cookies_mode": "file"})
        S.db.kv_set("yt_cookies_bad", None)
        S.db.kv_set("yt_cookies_notice_at", None)       # nové cookies: příští neplatnost se oznámí hned
        return settings_out()

    @app.delete("/api/settings/cookie-hosts")
    async def forget_cookie_host(host: str = ""):
        """Zapomenout naučený web (příště se na něj zase půjde nejdřív bez cookies)."""
        if host:
            cookiepolicy.forget(S.data, host)
        else:
            for h in list(cookiepolicy.learned(S.data)):
                cookiepolicy.forget(S.data, h)
        return settings_out()

    @app.delete("/api/settings/cookies")
    async def delete_cookies():
        cookies_path().unlink(missing_ok=True)
        if S.settings.get("cookies_mode") == "file":
            S.settings.update({"cookies_mode": "none"})
        return settings_out()

    @app.get("/api/settings/export")
    async def export_settings():
        out = S.settings.export()
        return Response(json.dumps(out, indent=2, ensure_ascii=False), media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="viddown-settings.json"'})

    @app.post("/api/settings/import")
    async def import_settings(file: UploadFile = File(...)):
        try:
            raw = await file.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise HTTPException(413, "Soubor nastavení je příliš velký.")
            d = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(400, "Neplatný soubor nastavení.")
        locked = S.settings.locked_keys()
        if not isinstance(d, dict):
            raise HTTPException(400, "Neplatný soubor nastavení.")
        # cizí soubor nesmí změnit zdroj aktualizací, dostupnost ze sítě, Telegram ani adresu kontrolního videa
        # ani povolené uživatele bota, weby, kam jdou cookies, a cesty (kam se ukládá) – ty patří k tomuto počítači
        skip = {"network_access", "app_update_repo", "app_update_mode", "telegram_chat_id", "telegram_user_ids", "selftest_url", "cookies_mode",
                "cookies_always_hosts", "download_dir", "temp_dir", "auto_backup_dir", "catalog_thumbs_dir"}
        if in_docker():
            skip |= {"port", "host"}                                           # mapování portů a healthcheck kontejneru mají pevný port
        changes = {k: v for k, v in d.items() if k in DEFAULTS and k not in locked and k not in skip}
        await validate_dirs(changes)
        try:
            S.settings.update(changes)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return settings_out()

    @app.post("/api/onboarded")
    async def onboarded():
        S.db.kv_set("onboarded", True)
        return {"ok": True}

    @app.get("/api/fs")
    async def fs(path: str = ""):
        """Jednoduchý prohlížeč složek pro výběr cílové složky."""
        def scan() -> tuple[Path, list[str]]:
            p = Path(path).expanduser() if path else Path.home()
            if not p.exists() or not p.is_dir():
                p = Path.home()
            try:
                return p, sorted([d.name for d in p.iterdir() if d.is_dir() and not d.name.startswith(".")], key=str.lower)[:300]
            except PermissionError:
                return p, []
        p, dirs = await fs_call(scan, timeout=15.0)
        return {"path": str(p), "parent": str(p.parent) if p.parent != p else None, "dirs": dirs}

    def _fs_name(name: str) -> str:
        n = (name or "").strip()
        if (not n or n in (".", "..") or n.startswith(".") or len(n) > 200 or any(c in n for c in '/\\:*?"<>|')
                or any(ord(c) < 32 for c in n)):
            raise HTTPException(400, "Název složky je neplatný: nesmí být prázdný, začínat tečkou ani obsahovat / \\ : * ? \" < > |.")
        return n

    def _fs_on_volume(p: Path) -> None:
        """V Dockeru jen složky na připojených svazcích (jinak by soubory skončily uvnitř kontejneru)."""
        if in_docker():
            anc = p
            while not anc.exists() and anc != anc.parent:
                anc = anc.parent
            if os.stat(anc).st_dev == os.stat("/").st_dev:
                raise HTTPException(400, "Tahle složka neleží na svazku připojeném do kontejneru.")

    def _fs_not_in_data(p: Path) -> None:
        """Datová složka aplikace (enginy, nastavení, logy, obnova…) se přes prohlížeč složek nemění."""
        try:
            data = Path(S.data).resolve()
            rp = p.resolve()
        except (OSError, RuntimeError):
            raise HTTPException(400, "Cestu nelze ověřit.")
        if rp == data or data in rp.parents:
            raise HTTPException(400, "Uvnitř datové složky aplikace nelze vytvářet ani přejmenovávat složky.")

    @app.post("/api/fs/mkdir")
    async def fs_mkdir(req: Request):
        """Vytvoří novou složku uvnitř zadané složky (jen jedna úroveň, existující složku nepřepíše)."""
        body = await req.json()
        parent = Path(str(body.get("path") or "")).expanduser()
        name = _fs_name(str(body.get("name") or ""))

        def make() -> str:
            if not parent.is_absolute() or not parent.is_dir():
                raise HTTPException(400, "Nadřazená složka neexistuje.")
            _fs_on_volume(parent)
            _fs_not_in_data(parent)
            target = parent / name
            if target.exists():
                raise HTTPException(409, "Složka s tímto názvem už existuje.")
            try:
                os.mkdir(target)
            except OSError as e:
                raise HTTPException(400, f"Složku nelze vytvořit: {e.strerror or e}")
            return str(target)
        return {"path": await fs_call(make, timeout=15.0)}

    @app.post("/api/fs/rename")
    async def fs_rename(req: Request):
        """Přejmenuje složku na disku a přepíše cesty v historii, frontě a odběrech. Nejde o kořen nastavení, o složku
        s probíhajícím stahováním ani o složku obsahující nastavené složky aplikace."""
        body = await req.json()
        src = _norm_path(body.get("path"))                          # jen textová normalizace ('..'); bez čtení z disku v smyčce
        name = _fs_name(str(body.get("name") or ""))
        protected = [str(_norm_path(S.settings.get(k))) for k in ("download_dir", "temp_dir", "auto_backup_dir", "catalog_thumbs_dir") if S.settings.get(k)]
        protected = protected + [str(_norm_path(S.data)), str(_norm_path(Path.home()))]
        busy = S.db.query("select filepath, target_dir from jobs where status in ('running', 'cancelling')")

        def ren() -> dict:
            if src.is_symlink():
                raise HTTPException(400, "Symbolický odkaz nelze přejmenovat jako složku.")
            if not src.is_absolute() or not src.is_dir() or src == Path(src.anchor):
                raise HTTPException(400, "Tuhle složku nelze přejmenovat.")
            _fs_on_volume(src)
            _fs_not_in_data(src)
            old = str(src)
            for root in protected:
                if root == old or root.startswith(old.rstrip("/") + "/"):
                    raise HTTPException(400, "Složku nelze přejmenovat: je to (nebo obsahuje) složku nastavenou v aplikaci. "
                                             "Nejdřív změňte nastavení.")
            for j in busy:
                for p in (j["filepath"], j["target_dir"]):
                    if p and (p == old or p.startswith(old.rstrip("/") + "/")):
                        raise HTTPException(409, "V této složce právě probíhá stahování. Počkejte, až skončí, nebo ho zastavte.")
            target = src.parent / name
            if target.exists():
                raise HTTPException(409, "Složka s tímto názvem už existuje.")
            try:
                os.rename(src, target)
            except OSError as e:
                raise HTTPException(400, f"Složku nelze přejmenovat: {e.strerror or e}")
            return {"path": str(target), "old": old}
        res = await fs_call(ren, timeout=30.0)
        res["updated"] = await asyncio.to_thread(S.db.rename_refs, res.pop("old"), res["path"])
        return res

    # ------------------------------------------------------------ diagnostika (jen čtení; pro MCP a hledání příčin)
    @app.get("/api/diag/env")
    async def diag_env():
        return await asyncio.to_thread(diag.environment, S)

    @app.get("/api/diag/archive")
    async def diag_archive(q: str = ""):
        if not q.strip():
            raise HTTPException(400, "Zadejte adresu nebo ID videa.")
        return await asyncio.to_thread(diag.archive_check, S.data, q[:500])

    @app.get("/api/diag/job/{jid}")
    async def diag_job(jid: int):
        r = await asyncio.to_thread(diag.job_detail, S, jid)
        if r is None:
            raise HTTPException(404, "Úloha neexistuje.")
        return r

    @app.get("/api/diag/subscription/{sid}")
    async def diag_sub(sid: int):
        r = await asyncio.to_thread(diag.subscription, S, sid)
        if r is None:
            raise HTTPException(404, "Odběr neexistuje.")
        return r

    # ------------------------------------------------------------ MCP server ke stažení (jen přihlášená relace, ne klíč API)
    @app.get("/api/mcp/server")
    async def mcp_server_file(download: int = 0):
        """Samostatný soubor MCP serveru přesně pro tuto verzi aplikace (popis, nástroje a použití jsou v jeho úvodu)."""
        from . import mcp_server
        p = Path(mcp_server.__file__)
        text = await asyncio.to_thread(p.read_text, "utf-8")
        headers = {"Content-Disposition": 'attachment; filename="viddown_mcp_server.py"'} if download else {}
        return Response(text, media_type="text/plain; charset=utf-8", headers=headers)

    # ------------------------------------------------------------ logy aplikace
    def log_args(hours, level, q):
        try:
            h = float(hours)
        except (TypeError, ValueError):
            raise HTTPException(400, "Neplatné stáří logu.")
        if not (0 <= h <= 24 * 3650):
            raise HTTPException(400, "Neplatné stáří logu.")
        lv = (level or "").upper()
        if lv and lv not in applogs.LEVELS:
            raise HTTPException(400, "Neplatná úroveň logu.")
        return h, lv, (q or "")[:200]

    @app.get("/api/logs")
    async def logs_get(hours: str = "24", level: str = "", q: str = "", limit: int = 2000):
        h, lv, qq = log_args(hours, level, q)
        return await asyncio.to_thread(applogs.read, S.data, h, lv, qq, limit)

    @app.get("/api/logs/export")
    async def logs_export(hours: str = "24", level: str = "", q: str = ""):
        h, lv, qq = log_args(hours, level, q)
        name = f"viddown-logy-{time.strftime('%Y-%m-%d_%H%M')}.txt"
        return StreamingResponse(applogs.export(S.data, h, lv, qq), media_type="text/plain; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.post("/api/logs/clear")
    async def logs_clear(req: Request):
        try:
            body = await req.json()
            h = float(body.get("older_than_hours", 0))
        except (TypeError, ValueError, AttributeError):
            raise HTTPException(400, "Neplatné stáří logu.")
        if not (0 <= h <= 24 * 3650):
            raise HTTPException(400, "Neplatné stáří logu.")
        res = await asyncio.to_thread(applogs.clear, S.data, h)
        log.info("logy: smazáno %d záznamů starších než %s, ponecháno %d", res["removed"], f"{h:g} h" if h else "—(vše)", res["kept"])
        return res

    # ------------------------------------------------------------ enginy
    @app.get("/api/engines")
    async def engines():
        st = await asyncio.to_thread(S.engines.status)
        S._engines_snapshot = st
        return {"engines": st, "log": (S.db.kv_get("engine_log", []) or [])[-80:], "busy": S.engines.busy,
                "chromium": S.engines.chromium_status(), "chromium_busy": getattr(S, "chromium_busy", False),
                "auto": S.settings.get("engine_auto_update"), "hours": S.settings.get("engine_update_hours"),
                "last_auto": S.db.kv_get("engine_last_auto")}

    engine_op = {"on": False}                                             # běží aktualizace/test/návrat enginu (jedna operace najednou)

    def _engine_busy() -> bool:
        return bool(S.engines.busy or engine_op["on"] or getattr(S, "chromium_busy", False))

    async def _bg(fn, *a):
        engine_op["on"] = True

        async def run():
            try:
                await asyncio.to_thread(fn, *a)
            except Exception as e:  # noqa: BLE001
                S.engines.log(a[0] if a else "engine", f"chyba: {e}")
            finally:
                engine_op["on"] = False
        t = asyncio.create_task(run())
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)

    @app.post("/api/engines/check")
    async def engines_check():
        if _engine_busy():
            raise HTTPException(409, "busy")
        await _bg(lambda: S.engines.update_all())
        return {"started": True}

    @app.post("/api/engines/{name}/{action}")
    async def engine_action(name: str, action: str, req: Request):
        if name == "chromium":
            if action != "install":
                raise HTTPException(404)
            if _engine_busy():
                raise HTTPException(409, "busy")
            S.chromium_busy = True

            async def inst():
                try:
                    ok, msg = await asyncio.to_thread(S.engines.chromium_install)
                    S.engines.log("chromium", "instalace OK" if ok else f"instalace selhala: {msg}")
                finally:
                    S.chromium_busy = False
            t = asyncio.create_task(inst())
            bg_tasks.add(t)
            t.add_done_callback(bg_tasks.discard)
            return {"started": True}
        if name not in S.engines.engines:
            raise HTTPException(404)
        if action in ("update", "test", "rollback", "remove") and _engine_busy():
            raise HTTPException(409, "busy")
        if action == "update":
            await _bg(S.engines.update, name)
            return {"started": True}
        if action == "test":
            await _bg(S.engines.test, name)
            return {"started": True}
        if action == "rollback":
            body = await req.json()
            try:
                v = S.engines.rollback(name, body.get("version"))
            except ValueError as e:
                raise HTTPException(400, str(e))
            return {"version": v}
        if action == "remove":
            body = await req.json()
            try:
                S.engines.get(name).remove(body.get("version") if isinstance(body, dict) else None)
            except ValueError as e:
                raise HTTPException(400, str(e))
            return {"ok": True}
        raise HTTPException(404)

    @app.post("/api/telegram/test")
    async def tg_test():
        if not S.bot:
            raise HTTPException(400, "bot off")
        ok, msg = await S.bot.send_test()
        if not ok:
            raise HTTPException(400, msg)
        return {"ok": True}

    # ------------------------------------------------------------ statické soubory
    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.get("/")
    async def index():
        # odkazy na JS a CSS dostanou číslo verze podle obsahu, takže prohlížeč nikdy nepoužije starou kopii
        html = (WEB / "index.html").read_text(encoding="utf-8")
        for name in ("app.js", "app.css"):
            v = hashlib.md5((WEB / name).read_bytes()).hexdigest()[:10]
            html = html.replace(f"/static/{name}", f"/static/{name}?v={v}")
        return Response(html, media_type="text/html", headers={"Cache-Control": "no-cache"})

    @app.get("/favicon.ico")
    async def favicon():
        return FileResponse(WEB / "icon.svg", media_type="image/svg+xml")

    def body_rule(method: str, path: str):
        if method in ("GET", "HEAD", "OPTIONS") or not path.startswith("/api/"):
            return None
        if method == "POST" and path == "/api/restore":
            return MAX_RESTORE_BYTES, "Záloha je příliš velká.", tempfile.gettempdir()
        if method == "POST" and path == "/api/settings/import":
            return MAX_SETTINGS_BYTES + MULTIPART_SLACK, "Soubor nastavení je příliš velký.", None
        if method == "POST" and path == "/api/settings/cookies":
            return MAX_COOKIES_BYTES + MULTIPART_SLACK, "Soubor s cookies je příliš velký.", None
        return MAX_BODY_BYTES, "Požadavek je příliš velký.", None

    # přidáno jako poslední = nejvnější vrstva: velikost těla se ověří dřív, než ho kterákoli jiná vrstva začne číst
    app.add_middleware(BodyLimit, rule=body_rule)
    return app
