"""Fronta: kontrola nových URL, spouštění stahování v pořadí přidání, pauzy, plánování, opakování.

Ovládání probíhá přes databázi (GUI/CLI/Telegram zapisují stav, runner na něj reaguje každou sekundu),
takže funguje i když úlohu přidá jiný proces.
"""
from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import random
import re
import shutil
import threading
import time
from pathlib import Path

from . import cpu, schedule, subscriptions, thumbs
from .config import Settings
from .db import ACTIVE, DB
from .i18n import t
from .probe import _k2s_file_info, _k2s_flags, probe_url, trim_info
from .resolvers import Cancelled, Ctx, ProcHolder, ResolveError
from .resolvers import k2s, pages, sniffer, ytdlp
from .resolvers.ytdlp import COOKIES_STALE
from .util import spawn
from .util import (classify_error, fallback_allowed, free_space, host_key, in_schedule, is_rate_limited, render_template,
                   retry_allowed, sanitize_filename, unique_target)

_PLACE_LOCK = threading.Lock()
TARGET_TIMEOUT = 10.0                  # nejdéle tak dlouho čeká kontrola cílové složky
TARGET_FAILS_BEFORE_PAUSE = 3          # frontu pozastaví až tolik neúspěšných kontrol v řadě (jedna pomalá odpověď NASu ji nezastaví)
PENDING = ytdlp.PENDING  # hotové stažení čekající na přesun do cílové složky


def _pending_info(pend: Path) -> dict | None:
    """Stav čekajícího přesunu (čte se ve vlákně: složka může být na zaseknutém NAS). None = nic nečeká."""
    if not pend.exists():
        return None
    try:
        d = json.loads(pend.read_text())
        f = Path(d["file"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {"file": str(f), "exists": f.is_file(), "unreachable": not f.parent.exists(),
            "thumb": d.get("thumb"), "method": d.get("method"), "log": d.get("log", "")}
PART_SUFFIX = ".viddown-part"  # rozdělané přejmenování v cíli (viz _place)
MEDIA_EXT = {".mp4", ".mkv", ".webm", ".m4v", ".mov", ".mp3", ".m4a", ".opus", ".ogg", ".flac", ".wav", ".aac", ".ts", ".avi", ".flv", ".gif"}


def target_available(path: str) -> tuple[bool, str]:
    """Lehká průběžná kontrola cílové složky (bez zkušebního zápisu)."""
    p = Path(path)
    try:
        p.mkdir(exist_ok=True)                    # jen poslední složka: chybějící rodič je většinou odpojený NAS, jeho cesta se zakládat nemá
    except OSError as e:
        return False, f"{p}: {e.strerror or e}"
    if not p.is_dir():
        return False, f"{p} není složka"
    if not os.access(p, os.W_OK):
        return False, f"{p}: bez oprávnění k zápisu"
    return True, ""

log = logging.getLogger("viddown.runner")
RETRY_DELAYS = [60, 300, 900]
DISK_TIMEOUT = 8.0          # nejdéle tak dlouho čeká tick na zjištění volného místa (zaseknutý síťový disk)
DISK_RESUME_MARGIN = 1024 ** 3   # fronta pozastavená kvůli místu se sama obnoví až při limitu + 1 GB (hystereze)
SHUTDOWN_WAIT = 20.0        # celkový strop čekání na doběhnutí přerušených úloh při vypnutí (docker stop_grace_period je 60 s)
QUEUE_PAGE = 200            # výběr úloh ke spuštění po stránkách (podle pos), nejvýše QUEUE_PAGES stránek za tick
QUEUE_PAGES = 20


class Runner:
    def __init__(self, db: DB, settings: Settings, engines, data: Path):
        self.db = db
        self.settings = settings
        self.engines = engines
        self.data = data
        self.cpu = cpu.Monitor()
        self.phases: dict[int, dict] = {}
        self._prev_task: asyncio.Task | None = None
        self._prev_next = 0.0
        self._temp_cache: tuple[float, int] = (-1e9, 0)
        self._disk_cache: tuple[float, dict | None] = (-1e9, None)
        self._disk_task: asyncio.Future | None = None
        self.running: dict[int, tuple[asyncio.Task, ProcHolder]] = {}
        self.probing: dict[int, asyncio.Task] = {}
        self.stop_reason: dict[int, str] = {}
        self.host_gates: dict[str, list[float]] = {}        # web -> časy, do kdy jednotlivé sloty čekají před dalším videem
        self.host_pause: dict[str, dict] = {}               # web -> {until, delay, n, reason}: pozastavení po omezení ze strany webu
        self.listeners: list = []
        self._engine_task: asyncio.Task | None = None
        self._sub_task: asyncio.Task | None = None
        self._disk_warned = False
        self._target_checked = -1e9
        self.captcha_sender = None                          # async (jid, obrázek) -> None; posílá captchu uživateli (Telegram)
        self.k2s_ask_why: dict[int, str] = {}                 # jid -> proč se captcha nezískala/neodeslala/nedočkala odpovědi (pro kartu a Telegram)
        self.k2s_notes: dict[int, tuple[str, float]] = {}     # jid -> (poslaný důvod čekání, kdy): ať se v Telegramu neopakuje
        self.k2s_waiters: dict[int, asyncio.Future] = {}    # jid -> čekání na odpověď na captchu
        self.k2s_pending: dict[int, dict] = {}              # jid -> nevyřešená captcha {ch, img, fut, sent}: posílá se jen jednou
        self.secrets = None                                 # Secrets (přihlášení Keep2Share); bez nich běží anonymně

    # ------------------------------------------------------------ pomocné
    def ctx(self) -> Ctx:
        return Ctx(self.settings.all(), self.engines, self.data)

    def staging(self, jid: int) -> Path:
        s = self.settings.all()
        base = Path(s["temp_dir"]) if s.get("temp_dir") else self.data / "tmp"
        return base / f"job-{jid}"

    def emit(self, event: str, *args, **kw) -> None:
        for l in self.listeners:
            fn = getattr(l, event, None)
            if fn:
                try:
                    res = fn(*args, **kw)
                    if asyncio.iscoroutine(res):
                        spawn(res)
                except Exception:  # noqa: BLE001
                    log.exception("listener %s", event)

    def pause_is_hard(self) -> bool:
        """Pozastavená fronta přeruší i běžící úlohy, pokud jde o „Pozastavit vše“ nebo o jiný důvod než ruční pozastavení
        (cookies, nedostupná cílová složka, málo místa). Ruční „Pozastavit frontu“ nechá rozpracované doběhnout."""
        if not self.queue_paused():
            return False
        return bool(self.db.kv_get("queue_pause_hard", False)) or self.db.kv_get("queue_pause_reason") != "user"

    def queue_paused(self) -> bool:
        return bool(self.db.kv_get("queue_paused", False))

    def lang(self) -> str:
        return self.settings.get("language", "cs")

    # ------------------------------------------------------------ hlavní smyčka
    def eff_concurrency(self, s: dict) -> int:
        """Souběžná stahování po zohlednění režimu výkonu (Šetrný = nejvýše 1)."""
        n = int(s["concurrency"])
        cap = cpu.MODES.get(s.get("perf_mode", "full"), cpu.MODES["full"])[2]
        return min(n, cap) if cap else n

    async def run(self, stop: asyncio.Event) -> None:
        self.db.recover()
        await self._finish_cancelling_async()
        last_purge = 0.0
        while not stop.is_set():
            try:
                self.cpu.sample(str(self.settings.get("perf_mode", "full")))
                await self.tick()
                if time.time() - last_purge > 3600:
                    last_purge = time.time()
                    self.db.purge_older(self.settings.get("history_days", 0))      # neplatnou/zápornou hodnotu ošetří purge_older
            except Exception:  # noqa: BLE001
                log.exception("tick")
            try:
                await asyncio.wait_for(stop.wait(), 1.0)
            except asyncio.TimeoutError:
                pass
        await self.shutdown()

    async def shutdown(self) -> None:
        items = list(self.running.items())
        for jid, _ in items:
            self.stop_reason[jid] = "shutdown"
        # zastavit všechny procesy najednou a čekat souběžně s jedním stropem (postupné čekání by trvalo n × limit
        # a Docker by kontejner po stop_grace_period zabil dřív, než se úlohy vrátí do fronty)
        await asyncio.gather(*(holder.stop() for _, (_, holder) in items), return_exceptions=True)
        tasks = [task for _, (task, _) in items]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=SHUTDOWN_WAIT)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=2)
        # úlohy přerušené ve fázi metadat se vrátí do fronty (jinak to udělá recover při startu)
        self.db.update_where("status='running'", (), status="queued", speed=None, eta=None)
        await self._finish_cancelling_async()

    async def _finish_cancelling_async(self) -> None:
        """Totéž co `_finish_cancelling`, ale souborové operace běží ve vlákně s limitem: dočasná složka může ležet na zaseknutém NAS a
        smyčka událostí (a tím i GUI) při startu a vypnutí nesmí viset."""
        try:
            await asyncio.wait_for(asyncio.to_thread(self._cleanup_staging), 30)
        except asyncio.TimeoutError:
            log.warning("úklid dočasných složek trvá příliš dlouho (zaseknutý disk?), pokračuji bez něj")
        for task in list(self.probing.values()):
            task.cancel()

    def _finish_cancelling(self) -> None:
        self._cleanup_staging()
        for task in list(self.probing.values()):
            task.cancel()

    def _cleanup_staging(self) -> None:
        """Dokončí zrušení úloh, které zůstaly ve stavu 'cancelling', a uklidí osiřelé dočasné složky."""
        rows = self.db.query("select id, url, info, stage from jobs where status='cancelling'")
        if rows:
            self._drop_stagings_now(rows)                                  # běží ve vlákně (viz _finish_cancelling_async)
            self.db.update_where("status='cancelling'", (), status="cancelled", finished_at=time.time(), speed=None, eta=None)
        base = self.staging(0).parent
        if base.exists():
            active = {j["id"] for j in self.db.query("select id from jobs where status in ('queued','running','new','probing','confirm')")}
            failed = {j["id"] for j in self.db.query("select id from jobs where status='failed'")}
            for d in base.glob("job-*"):
                try:
                    jid = int(d.name[4:])
                    if jid in active:
                        continue
                    if jid in failed and (d / PENDING).exists():          # selhaný přesun: hotové video čeká v dočasné složce na opakování
                        continue
                    shutil.rmtree(d, ignore_errors=True)
                except ValueError:
                    pass

    async def tick(self) -> None:
        s = self.settings.all()
        now = time.time()

        # 1) kontrola nových URL (vlastní limit, nezabírá sloty stahování)
        free = int(s.get("probe_concurrency", 2)) - len(self.probing)
        if free > 0 and self.db.kv_get("queue_pause_reason") != "cookies":
            for job in self.db.query("select * from jobs where status='new' and (not_before is null or not_before<=?) order by pos limit ?",
                                     (now, free * 10)):
                if free <= 0:
                    break
                if self.host_paused_until(job["url"]):                     # web nás omezil: kontrola počká (jinak by omezení jen prodlužovala)
                    continue
                self.db.update(job["id"], status="probing")
                self.probing[job["id"]] = asyncio.create_task(self._probe(job))
                free -= 1

        # 2) dostupnost cílové složky (např. odpojený NAS) – pozastaví a po obnovení zase pustí frontu
        await self._check_target(s)

        # 3) dohled nad běžícími stahováními
        disk = await self.disk_status_async(s)
        disk_low = disk["low"] is not None
        qpaused = self.queue_paused()
        hard = self.pause_is_hard()
        window = schedule.allowed(s, "queue", now, self.db)
        for jid, (task, holder) in list(self.running.items()):
            j = self.db.get(jid)
            reason = None
            if j is None or j["status"] == "cancelling":
                reason = "cancel"
            elif j["paused"] or self._sub_off(j):
                reason = "pause"
            elif qpaused and hard:
                reason = "queue"
            elif not window and not s.get("schedule_finish_running"):      # okno skončilo: rozpracované se přeruší (nebo doběhnou)
                reason = "schedule"
            elif disk_low:
                reason = "disk"
            if reason and jid not in self.stop_reason:
                self.stop_reason[jid] = reason
                spawn(holder.stop())

        if disk_low:
            if not self._disk_warned:
                self._disk_warned = True
                self.db.kv_set("queue_paused", True)
                self.db.kv_set("queue_pause_reason", "disk")
                self.db.kv_set("disk_low", disk["low"])
                self.emit("on_notice", "disk", free=disk["temp_free"] if disk["low"] == "temp" else disk["target_free"])
            return
        self._disk_warned = False
        if qpaused and self._disk_resume(s, disk):
            qpaused = self.queue_paused()
            hard = self.pause_is_hard()

        # 3) automatické aktualizace enginů
        if s.get("engine_auto_update") and (self._engine_task is None or self._engine_task.done()):
            last = float(self.db.kv_get("engine_last_auto", 0) or 0)
            if now - last > float(s.get("engine_update_hours", 24)) * 3600:
                self.db.kv_set("engine_last_auto", now)
                self._engine_task = asyncio.create_task(asyncio.to_thread(self.engines.update_all))

        # 3b) odběry: kontrola nových videí (po jednom odběru, jen když fronta není pozastavená)
        hours = float(s.get("subscription_check_hours") or 0)
        if not qpaused and (self._sub_task is None or self._sub_task.done()) and schedule.allowed(s, "subscriptions", now, self.db):
            sub = subscriptions.due(self.db, hours, now, skip=self.host_paused_until)     # pozastavený web se zkontroluje později
            if sub:
                self._sub_task = asyncio.create_task(self._check_sub(sub["id"]))

        # 3c) náhledy a názvy čekajících položek (po jedné s odstupem, ať to nezatěžuje web ani procesor)
        if s.get("queue_previews", True) and (self._prev_task is None or self._prev_task.done()) and time.monotonic() >= self._prev_next \
                and self.cpu.mode != "eco" and window:
            job = self.db.query(
                "select * from jobs where kind='video' and status='queued' and thumb_url is null and method is null "
                "and coalesce(info,'') not like '%\"preview_tried\"%' order by pos limit 20")
            job = [j for j in job if not self.host_paused_until(j["url"])][:1]       # pozastavený web náhledy nezatěžují
            if job:
                self._prev_task = asyncio.create_task(self._preview(job[0]))
            else:                                       # Keep2Share položky bez velikosti (zařazené před jejím zjišťováním)
                k2 = self.db.query(
                    "select * from jobs where kind='video' and status='queued' and method='k2s' "
                    "and coalesce(info,'') not like '%\"k2s_date\"%' and coalesce(info,'') not like '%\"size_tried\"%' order by pos limit 1")
                if k2:
                    self._prev_task = asyncio.create_task(self._k2s_size(k2[0]))

        if qpaused or not window:
            return

        # 4a) pomalý pruh Keep2Share: jedna položka najednou, nezabírá sloty běžného stahování (viz `_dl_k2s`)
        if s.get("k2s_enabled", True) and not self._k2s_busy():
            for cand in self.db.query(
                    "select * from jobs where status='queued' and paused=0 and (not_before is null or not_before<=?)"
                    " and (sub_id is null or sub_id not in (select id from subscriptions where enabled=0)) "
                    "and (url like '%k2s.cc/%' or url like '%keep2share.cc/%') order by pos limit 50", (now,)):
                if not self.is_k2s(cand["url"]):
                    continue
                holder = ProcHolder()
                self.db.update(cand["id"], status="running", started_at=now, error=None, speed=None, eta=None)
                self.running[cand["id"]] = (asyncio.create_task(self._execute(cand["id"], holder)), holder)
                break

        # 4) spuštění dalších úloh v pořadí fronty
        slots = self.eff_concurrency(s) - self._normal_running()
        if slots <= 0:
            return
        # `_complete` (ve vlákně) z host_pause odebírá: iterace přes kopii a mazání po klíči (ne přiřazení nového slovníku)
        for k, v in list(self.host_pause.items()):
            if not (v["until"] > now or v.get("n")):
                self.host_pause.pop(k, None)
        last = (float("-inf"), 0)
        for _page in range(QUEUE_PAGES):                                      # po stránkách: pozastavený web nesmí zablokovat frontu ostatním
            if slots <= 0:
                break
            # stránkování podle klíče (pos, id) místo OFFSET: index jobs_queued_pos, bez přečtení a seřazení předchozích stránek
            rows = self.db.query(
                "select * from jobs where status='queued' and paused=0 and (not_before is null or not_before<=?) "
                "and (sub_id is null or sub_id not in (select id from subscriptions where enabled=0)) "
                "and pos>=? and (pos>? or id>?) order by pos, id limit ?", (now, last[0], last[0], last[1], QUEUE_PAGE))
            if not rows:
                break
            last = (rows[-1]["pos"], rows[-1]["id"])
            for job in rows:
                if slots <= 0:
                    break
                if job["id"] in self.running:
                    continue
                if self.is_k2s(job["url"]) and s.get("k2s_enabled", True):    # Keep2Share má vlastní pruh (4a)
                    continue
                key = host_key(job["url"])
                pause = self.host_pause.get(key)
                if pause and pause["until"] > now:                            # web nás omezil: počká se (viz `_rate_limited`)
                    continue
                # Pauza mezi videi ze stejného webu (ochrana proti zablokování) platí pro každý souběžný slot zvlášť:
                # najednou se rozjede až `concurrency` videí a každý slot pak před dalším videem počká (u YouTube déle).
                gates = [g for g in self.host_gates.get(key, []) if g > now]
                if len(gates) >= self.eff_concurrency(s):
                    self.host_gates[key] = gates
                    continue
                gates.append(now + self._sleep_for(key, s))
                self.host_gates[key] = gates
                holder = ProcHolder()
                self.db.update(job["id"], status="running", started_at=now, error=None, speed=None, eta=None)
                self.running[job["id"]] = (asyncio.create_task(self._execute(job["id"], holder)), holder)
                slots -= 1

    @staticmethod
    def _sleep_for(key: str, s: dict) -> float:
        """Pauza před dalším videem z webu: vlastní rozsah z `sleep_by_host`, jinak u YouTube `sleep_youtube_min–max`, jinak `sleep_min–max`."""
        for e in s.get("sleep_by_host") or []:
            if e.get("host") == key:
                return random.uniform(float(e["min"]), max(float(e["min"]), float(e["max"])))
        lo, hi = ((s.get("sleep_youtube_min", 30), s.get("sleep_youtube_max", 60)) if key == "youtube.com" else (s.get("sleep_min", 5), s.get("sleep_max", 15)))
        lo, hi = float(lo or 0), float(hi or 0)
        return random.uniform(lo, max(lo, hi))

    def host_pauses(self) -> list[dict]:
        """Pozastavené weby (omezení ze strany webu) pro GUI."""
        now = time.time()
        return [{"host": h, "until": v["until"], "reason": v.get("reason")} for h, v in list(self.host_pause.items()) if v["until"] > now]

    def _disk_resume(self, s: dict, disk: dict) -> bool:
        """Fronta pozastavená kvůli místu (důvod „disk“) se po uvolnění místa sama obnoví – s hysterezí limit + 1 GB, ať se
        při hodnotě kolem limitu nepřepíná pořád dokola. Cíl s nespolehlivým údajem o místě (viz util.free_space) se
        neobnovuje sám (přesun by znovu narazil na plný disk); to zůstává na uživateli. Vrací True, když frontu obnovil."""
        if self.db.kv_get("queue_pause_reason") != "disk":
            return False
        need = float(s.get("min_free_gb", 2)) * 1024 ** 3 + DISK_RESUME_MARGIN
        temp_free, target_free = disk.get("temp_free"), disk.get("target_free")
        temp_ok = temp_free is None or temp_free >= need
        target_ok = bool(disk.get("target_reliable")) and target_free is not None and target_free >= need
        if self.db.kv_get("disk_low") == "temp" and not disk.get("target_reliable"):
            target_ok = True                                                  # plná byla dočasná složka; cíl se změřit nedá
        if not (temp_ok and target_ok):
            return False
        self.db.kv_set("queue_paused", False)
        self.db.kv_set("queue_pause_reason", None)
        self.db.kv_set("disk_low", None)
        log.info("volné místo se uvolnilo (dočasná složka %s B, cíl %s B), fronta pokračuje", temp_free, target_free)
        return True

    def host_paused_until(self, url_or_key: str) -> float:
        """Do kdy je web pozastavený po omezení dotazů (0 = není). Platí pro stahování, kontrolu URL, náhledy, odběry i katalog."""
        key = url_or_key if "/" not in url_or_key else host_key(url_or_key)
        cur = self.host_pause.get(key)
        return cur["until"] if cur and cur["until"] > time.time() else 0.0

    def note_host_limit(self, url_or_key: str, msg: str) -> float:
        """Web omezil počet dotazů: pozastaví se na 15, 30, nakonec 60 minut (YouTube hlásí omezení až na hodinu; zkoušet znovu za minutu
        by jen prodlužovalo omezení). Souběžná hlášení téhož webu odklad nezvyšují. Vrací konec pauzy."""
        key = url_or_key if "/" not in url_or_key else host_key(url_or_key)
        now = time.time()
        cur = self.host_pause.get(key)
        if cur and cur["until"] > now:
            return cur["until"]
        n = int(cur["n"]) if cur else 0
        delay = (900, 1800, 3600)[min(n, 2)]
        self.host_pause[key] = {"until": now + delay, "delay": delay, "n": n + 1, "reason": msg[:160]}
        log.warning("%s: web omezil dotazy, pozastaveno o %d min (%s)", key, delay // 60, msg[:120])
        return now + delay

    def _rate_limited(self, job: dict, msg: str) -> None:
        """Web omezil počet dotazů: úloha se vrací do fronty bez započtení pokusu a celý web se pozastaví (viz `note_host_limit`)."""
        until = self.note_host_limit(job["url"], msg)
        self.db.update(job["id"], status="queued", not_before=until, error=msg, error_kind="ratelimit", speed=None, eta=None)

    def temp_usage(self) -> int:
        """Velikost rozpracovaných stahování v dočasné složce (počítá se nejvýše jednou za 30 s – na síťovém disku je to pomalé)."""
        now = time.monotonic()
        if now - self._temp_cache[0] < 30:
            return self._temp_cache[1]
        total = 0
        base = self.staging(0).parent
        try:
            for d in base.glob("job-*"):
                for root, _dirs, files in os.walk(d):
                    for f in files:
                        try:
                            total += os.path.getsize(os.path.join(root, f))
                        except OSError:
                            pass
        except OSError:
            pass
        self._temp_cache = (now, total)
        return total

    def disk_cached(self, s: dict | None = None) -> dict:
        """Naposledy zjištěný stav disků (obnovuje ho `tick`); pro GUI, aby dotaz na stav nezávisel na zaseknutém síťovém disku."""
        return self._disk_cache[1] if self._disk_cache[1] is not None else self.disk_status(s)

    async def disk_status_async(self, s: dict | None = None) -> dict:
        """`disk_status` ve vlákně s časovým limitem: zaseknutý NFS/SMB disk nezastaví celou aplikaci (použije se poslední známý stav).
        Dokud předchozí dotaz neskončí, nový se nespouští."""
        now = time.monotonic()
        task = self._disk_task
        if task is None or task.done():
            if now - self._disk_cache[0] >= 1.0 or self._disk_cache[1] is None:
                self._disk_task = task = asyncio.ensure_future(asyncio.to_thread(self.disk_status, s))
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), DISK_TIMEOUT)
            except asyncio.TimeoutError:
                log.warning("zjištění volného místa trvá příliš dlouho (zaseknutý disk?)")
        if task is not None and task.done() and not task.cancelled() and task.exception() is None:
            self._disk_cache = (time.monotonic(), task.result())
        if self._disk_cache[1] is None:
            return {"target_free": None, "target_reliable": False, "temp_free": None, "temp_dir": str(self.staging(0).parent),
                    "same_disk": False, "low": None, "temp_used": 0}
        return self._disk_cache[1]

    def disk_status(self, s: dict | None = None) -> dict:
        """Volné místo v dočasné složce (tam vznikají rozpracovaná stahování) a v cílové složce.

        Cílová složka se do kontroly minima počítá jen když je údaj spolehlivý (viz util.free_space)."""
        s = s or self.settings.all()
        temp_dir = self.staging(0).parent
        temp_free, _ = free_space(temp_dir)
        target_free, target_ok = free_space(s["download_dir"])
        same = False
        try:
            same = target_ok and os.stat(temp_dir if temp_dir.exists() else temp_dir.parent).st_dev == os.stat(s["download_dir"]).st_dev
        except OSError:
            pass
        limit = float(s.get("min_free_gb", 2)) * 1024 ** 3
        low = None
        if target_ok and target_free is not None and target_free < limit:
            low = "target"
        elif temp_free is not None and temp_free < limit:
            low = "temp"
        return {"target_free": target_free, "target_reliable": target_ok, "temp_free": temp_free, "temp_dir": str(temp_dir),
                "same_disk": same, "low": low, "temp_used": self.temp_usage()}

    YT_COOKIES_NOTICE_GAP = 24 * 3600

    def _yt_cookies_bad(self, msg: str) -> None:
        """YouTube s nahranými cookies pořád chce přihlášení: poznačit (banner v GUI) a nejvýš jednou za 24 h upozornit."""
        now = time.time()
        self.db.kv_set("yt_cookies_bad", now)
        last = float(self.db.kv_get("yt_cookies_notice_at") or 0)
        if now - last >= self.YT_COOKIES_NOTICE_GAP:
            self.db.kv_set("yt_cookies_notice_at", now)
            log.warning("YouTube neuznává nahrané cookies: %s", msg)
            self.emit("on_notice", "yt_cookies", error=msg)

    def _pause_for_cookies(self, msg: str) -> None:
        if self.db.kv_get("queue_pause_reason") == "cookies":
            return
        self.db.kv_set("queue_paused", True)
        self.db.kv_set("queue_pause_reason", "cookies")
        self.db.kv_set("cookies_error", msg)
        log.warning("fronta pozastavena – chyba cookies: %s", msg)
        self.emit("on_notice", "cookies", error=msg)

    async def _check_target(self, s: dict) -> None:
        now = time.monotonic()
        if now - self._target_checked < 20:
            return
        self._target_checked = now
        # zaseknutý NAS (visící stat) nesmí zastavit smyčku fronty: po limitu je cíl nedostupný; dokud předchozí kontrola visí, nová se nespouští
        task = getattr(self, "_target_task", None)
        if task is None or task.done():
            self._target_task = task = asyncio.ensure_future(asyncio.to_thread(target_available, s["download_dir"]))
        try:
            ok, msg = await asyncio.wait_for(asyncio.shield(task), TARGET_TIMEOUT)
        except asyncio.TimeoutError:
            ok, msg = False, "cílová složka neodpovídá (zaseknutý síťový disk?)"
        self._target_fails = 0 if ok else getattr(self, "_target_fails", 0) + 1
        reason = self.db.kv_get("queue_pause_reason")
        if not ok:
            if self._target_fails < TARGET_FAILS_BEFORE_PAUSE:               # zaseknutý nebo zpomalený NAS: počká se na další kontrolu
                log.info("cílová složka neodpověděla (%d/%d): %s", self._target_fails, TARGET_FAILS_BEFORE_PAUSE, msg)
                return
            if not self.queue_paused():
                self.db.kv_set("queue_paused", True)
                self.db.kv_set("queue_pause_reason", "target")
                self.db.kv_set("target_error", msg)
                log.warning("cílová složka není dostupná: %s", msg)
                self.emit("on_notice", "target", error=msg)
        elif self.queue_paused() and reason == "target":
            self.db.kv_set("queue_paused", False)
            self.db.kv_set("queue_pause_reason", None)
            self.db.kv_set("target_error", None)
            log.info("cílová složka je znovu dostupná, fronta pokračuje")

    # ------------------------------------------------------------ kontrola URL
    async def _probe(self, job: dict) -> None:
        jid = job["id"]
        try:
            res = await probe_url(job["url"], self.ctx())
        except Exception as e:  # noqa: BLE001
            log.exception("probe")
            res = {"type": "none", "error": str(e), "error_kind": classify_error(str(e))}
        finally:
            self.probing.pop(jid, None)
        try:
            self._after_probe(jid, res)
        except Exception as e:  # noqa: BLE001 - úloha nesmí zůstat trvale ve stavu „probing“
            log.exception("zpracování výsledku kontroly úlohy %s", jid)
            cur = self.db.get(jid)
            if cur and cur["status"] == "probing":
                self.db.update(jid, status="failed", error=f"Zpracování výsledku kontroly selhalo: {e}", error_kind="other",
                               finished_at=time.time())

    def _after_probe(self, jid: int, res: dict) -> None:
        cur = self.db.get(jid)
        if not cur or cur["status"] != "probing":
            return  # mezitím zrušeno
        if res.get("type") == "none" and (is_rate_limited(res.get("error") or "") or res.get("error_kind") == "network"):
            limited = is_rate_limited(res.get("error") or "")
            tries = int(cur["attempts"] or 0) + (0 if limited else 1)
            if limited or tries <= int(self.settings.get("auto_retry_attempts", 2)):
                until = self.note_host_limit(cur["url"], res["error"]) if limited else time.time() + RETRY_DELAYS[min(tries - 1, len(RETRY_DELAYS) - 1)]
                self.db.update(jid, status="new", attempts=tries, not_before=until, error=res.get("error"),
                               error_kind="ratelimit" if limited else res.get("error_kind"))
                return
        if res.get("resolved_url") and res["resolved_url"] != cur["url"]:
            # story odkazovala na jiné video: stahuje se jeho adresa, původní URL zůstává v info (origin_url)
            self.db.update(jid, url=res["resolved_url"])
            cur = self.db.get(jid)
        self.apply_probe(cur, res)

    async def _k2s_size(self, job: dict) -> None:
        """Doplní čekající položce Keep2Share velikost z API. Neúspěch se označí, ať se nezkouší pořád dokola."""
        jid = job["id"]
        try:
            info = await asyncio.to_thread(_k2s_file_info, k2s.file_id_of(job["url"]))
            cur = self.db.get(jid)
            if cur and cur["status"] == "queued":
                old = json.loads(cur["info"]) if cur["info"] else {}
                old.update(_k2s_flags(info))
                if not old.get("k2s_date"):
                    old["size_tried"] = True                       # nic nového se nezjistilo (nebo chybí datum): příště znovu ne
                fields = {"info": old}
                if info["size"]:
                    fields["size_est"] = info["size"]
                if info.get("duration") and not cur["duration"]:
                    fields["duration"] = info["duration"]
                if info.get("height") and not cur["height"]:
                    fields["height"] = info["height"]
                if info.get("thumb") and not cur["thumb_url"]:
                    fields["thumb_url"] = info["thumb"]
                self.db.update(jid, **fields)
        except Exception as e:  # noqa: BLE001
            log.debug("velikost Keep2Share %s: %s", jid, e)
            cur = self.db.get(jid)
            if cur and cur["status"] == "queued":
                old = json.loads(cur["info"]) if cur["info"] else {}
                old["size_tried"] = True
                self.db.update(jid, info=old)
        finally:
            self._prev_next = time.monotonic() + random.uniform(2.0, 4.0)

    async def _preview(self, job: dict) -> None:
        """Doplní čekající položce název, náhled, délku a odhad velikosti (a uloží plné info, takže ho stažení nemusí
        zjišťovat znovu). Při chybě se položka označí, aby se nezkoušela pořád dokola."""
        jid = job["id"]
        try:
            fi = await ytdlp.full_info(job["url"], self.ctx(), timeout=90)
            cur = self.db.get(jid)
            if not cur or cur["status"] != "queued":
                return
            old = json.loads(cur["info"]) if cur["info"] else {}
            info = trim_info(fi)
            if old.get("playlist_index"):
                info["playlist_index"] = old["playlist_index"]
            # i úspěšný pokus bez miniatury se označí: jinak by výběr náhledů (thumb_url is null) vracel stejnou položku každé 2–4 s
            info["preview_tried"] = True
            self.db.update(jid, info=info, title=cur["title"] if cur["title"] and not str(cur["title"]).startswith("http") else fi.get("title"),
                           height=ytdlp.best_height(fi), size_est=ytdlp.size_estimate(fi),
                           channel=cur["channel"] or fi.get("channel") or fi.get("uploader"),
                           thumb_url=cur["thumb_url"] or fi.get("thumbnail"), duration=cur["duration"] or fi.get("duration"))
        except Exception as e:  # noqa: BLE001
            log.debug("náhled položky %s: %s", jid, e)
            cur = self.db.get(jid)
            if cur and cur["status"] == "queued":
                old = json.loads(cur["info"]) if cur["info"] else {}
                old["preview_tried"] = True
                self.db.update(jid, info=old)
        finally:
            self._prev_next = time.monotonic() + random.uniform(2.0, 4.0)

    # ------------------------------------------------------------ odběry
    async def _check_sub(self, sid: int) -> dict:
        try:
            return await subscriptions.check(self, sid)
        except Exception as e:  # noqa: BLE001
            log.exception("odběr %s", sid)
            self.db.sub_update(sid, last_check=time.time(), last_error=str(e))
            return {"error": str(e)}

    def check_subscription_now(self, sid: int) -> bool:
        """Spustí kontrolu odběru hned. False, když se právě kontroluje (jiný) odběr."""
        if self._sub_task is not None and not self._sub_task.done():
            return False
        if not self.db.sub_get(sid):
            return False
        self._sub_task = asyncio.create_task(self._check_sub(sid))
        return True

    def needs_confirm(self, job: dict, count: int) -> bool:
        s = self.settings.all()
        if job["auto_confirm"]:
            return False
        if count > int(s.get("playlist_confirm_threshold", 50)):
            return True
        return job["source"] == "telegram" and s.get("telegram_after_probe") == "ask"

    def apply_probe(self, job: dict, res: dict) -> None:
        jid = job["id"]
        s = self.settings.all()
        if res["type"] == "none" and res.get("error_kind") == "cookies":
            self.db.update(jid, status="new", error=res["error"], error_kind="cookies")
            self._pause_for_cookies(res["error"])
            return
        if res["type"] == "none":
            self.db.update(jid, status="failed", error=res["error"], error_kind=res.get("error_kind"),
                           finished_at=time.time(), method=None)
            job = self.db.get(jid)
            self.emit("on_probe", job, res)
            self.emit("on_error", job, res["error"])
            return
        common = dict(title=res.get("title"), thumb_url=res.get("thumb_url"), height=res.get("height"),
                      channel=res.get("channel"), approx=1 if res.get("approx") else 0, method=res.get("method"))
        if res["type"] == "video":
            if res.get("live") and not s.get("live_from_start"):
                self.db.update(jid, status="skipped", error=t(self.lang(), "live_skip"), error_kind="live",
                               finished_at=time.time(), **common)
                self.emit("on_probe", self.db.get(jid), res)
                return
            st = "confirm" if self.needs_confirm(job, 1) else "queued"
            self.db.update(jid, status=st, kind="video", info=res.get("info"), duration=res.get("duration"),
                           size_est=res.get("size_est"), **common)
        else:
            entries = res["entries"]
            confirm = self.needs_confirm(job, len(entries))
            # „rozbalený“ se z playlistu stane až v `_expand`, po vložení videí (výjimka nebo pád mezi tím by nechal rodiče bez dětí)
            self.db.update(jid, status="confirm" if confirm else "probing", kind=res["type"], info={"entries": entries, "count": len(entries)}, **common)
            if not confirm:
                try:
                    self._expand(self.db.get(jid), entries)
                except Exception as e:  # noqa: BLE001
                    log.exception("rozbalení playlistu %s", jid)
                    self.db.update(jid, status="failed", error=f"Playlist se nepodařilo rozbalit: {e}", error_kind="other", finished_at=time.time())
                    self.emit("on_error", self.db.get(jid), str(e))
                    return
        self.emit("on_probe", self.db.get(jid), res)

    def _expand(self, job: dict, entries: list[dict] | None = None) -> None:
        s = self.settings.all()
        if entries is None:
            entries = (json.loads(job["info"] or "{}")).get("entries") or []
        folder = (job["kind"] == "playlist" and s.get("playlist_folder")) or (job["kind"] == "channel" and s.get("channel_folder"))
        subdir = sanitize_filename(job["title"] or "playlist") if folder else None
        # videa, která už jsou ve frontě (z jiného playlistu nebo zadaná zvlášť), se nepřidávají podruhé
        seen: set[str] = set()
        kept = []
        active = self.db.active_urls()                              # jeden dotaz místo dvou na každé video (velký kanál by zdržel smyčku)
        for e in entries:
            u = e.get("url")
            if u and (u in seen or u in active):
                continue
            seen.add(u)
            kept.append(e)
        if len(kept) != len(entries):
            log.info("playlist %s: %d videí už je ve frontě, přeskočeno", job["id"], len(entries) - len(kept))
        total = len(entries)
        entries = kept
        for e in entries:                                           # seznam playlistů: každý playlist do podsložky podle svého názvu
            if e.get("group"):
                e["subdir"] = "/".join(p for p in (subdir, sanitize_filename(e["group"])) if p)
        for i, e in enumerate(entries, 1):
            e.setdefault("info", {})
            if e["info"] is not None:
                e["info"]["playlist_index"] = i
        if not entries:                                              # všechna videa už jsou ve frontě: není co čekat ani shrnovat
            self.db.update(job["id"], status="skipped", error="Všechna videa playlistu už jsou ve frontě", error_kind="duplicate",
                           finished_at=time.time(), info={"count": 0, "duplicates": total})
            return
        self.db.add_children(job["id"], entries, subdir, job["source"])
        self.db.update(job["id"], status="expanded", info={"count": len(entries), "duplicates": total - len(entries)})

    def confirm(self, jid: int) -> bool:
        job = self.db.get(jid)
        if not job or job["status"] != "confirm":
            return False
        if job["kind"] == "video":
            self.db.update(jid, status="queued")
        else:
            self._expand(job)
        return True

    # ------------------------------------------------------------ stahování
    def _rate(self, s: dict) -> int | None:
        if not s.get("rate_limit_enabled"):
            return None
        total = float(s.get("rate_limit_mbps", 10)) * 1024 * 1024
        stahuje_k2s = any(self.db.get(j) and self.is_k2s(self.db.get(j)['url']) and (self.db.get(j) or {}).get('stage') == 'download' for j in self.running)
        return int(total / max(1, self._normal_running() + (1 if stahuje_k2s else 0)))   # K2S se počítá jen když skutečně stahuje

    def _name(self, job: dict, info: dict) -> str:
        s = self.settings.all()
        parent = self.db.get(job["parent_id"]) if job["parent_id"] else None
        sub = self.db.sub_get(job["sub_id"]) if job.get("sub_id") else None
        is_channel = (parent and parent["kind"] == "channel") or (sub and sub["kind"] == "channel")
        tpl = s["channel_name_template"] if is_channel else s["name_template"]
        merged = dict(info)
        merged.setdefault("title", job["title"])
        merged.setdefault("channel", job["channel"])
        if parent:
            merged.setdefault("playlist_title", parent["title"])
        return render_template(tpl, merged)

    async def _execute(self, jid: int, holder: ProcHolder) -> None:
        try:
            await self._execute_inner(jid, holder)
        except Exception as e:  # noqa: BLE001 - výjimka mimo vnitřní ošetření nesmí nechat slot obsazený
            log.exception("úloha %s", jid)
            self.running.pop(jid, None)
            self.phases.pop(jid, None)
            self.stop_reason.pop(jid, None)
            cur = self.db.get(jid)
            if cur and cur["status"] == "running":
                self.db.update(jid, status="failed", error=str(e), error_kind="other", finished_at=time.time(), speed=None, eta=None)

    async def _execute_inner(self, jid: int, holder: ProcHolder) -> None:
        job = self.db.get(jid)
        s = self.settings.all()
        ctx = Ctx(s, self.engines, self.data)
        staging = self.staging(jid)
        info = json.loads(job["info"]) if job["info"] else {}
        methods = list(s.get("methods") or ["ytdlp", "sniffer"])
        if self.is_k2s(job["url"]) and s.get("k2s_enabled", True):
            methods = ["k2s"]
        if job["method"] == "sniffer" and "sniffer" in methods:
            methods = ["sniffer"]
        errors: list[tuple[str, ResolveError]] = []
        progress_state = {"t": 0.0}
        ph = self.phases[jid] = {"t0": time.monotonic()}
        self.db.update(jid, stage="download")

        def on_progress(**kw):
            if kw.pop("phase", None) == "post" and "post" not in ph:
                ph["post"] = time.monotonic()
                self.db.update(jid, stage="post")
            now = time.monotonic()
            if now - progress_state["t"] < 0.4 and kw.get("progress") != 1.0:
                return
            progress_state["t"] = now
            self.db.update(jid, **kw)

        try:
            result = None
            used = None
            pend = staging / PENDING
            pinfo = await asyncio.to_thread(_pending_info, pend)     # dříve stažené video čeká jen na přesun do cílové složky
            if pinfo is not None:
                if pinfo["exists"]:
                    result = {"file": Path(pinfo["file"]), "thumb": Path(pinfo["thumb"]) if pinfo["thumb"] else None,
                              "log": pinfo["log"]}
                    used = pinfo["method"]
                    methods = []
                elif pinfo["unreachable"]:                            # cílová složka není připojená: video nezmizelo, jen čeká
                    raise ResolveError(f"Cílová složka není dostupná, hotové video čeká na přesun ({pinfo['file']})", "target")
            for m in methods:
                holder.check()
                try:
                    if m == "ytdlp":
                        result = await self._dl_ytdlp(job, info, ctx, staging, holder, on_progress)
                    elif m == "sniffer":
                        result = await self._dl_sniffer(job, info, ctx, staging, holder, on_progress)
                    elif m == "k2s":
                        result = await self._dl_k2s(job, info, ctx, staging, holder, on_progress)
                    used = m
                    break
                except ResolveError as e:
                    errors.append((m, e))
                    log.info("úloha %s metoda %s: %s (%s)", jid, m, e, e.kind)
                    if not fallback_allowed(e.kind) or is_rate_limited(str(e)):         # při omezení webu další metoda (prohlížeč) jen zatěžuje web
                        break
                    await asyncio.to_thread(shutil.rmtree, staging, True)  # pravidlo: smazat polotovary předchozí metody (dřív než začne další)
            if result is None:
                if not errors:
                    raise ResolveError("žádná metoda neuspěla", "other")
                # rozhoduje chyba hlavní (první) metody, ostatní se jen připíšou
                first_m, first = errors[0]
                msg = str(first) if len(errors) == 1 else " · ".join(
                    f"{'yt-dlp' if m == 'ytdlp' else m}: {e}" for m, e in errors)
                raise ResolveError(msg, first.kind)
            ph["end"] = time.monotonic()
            self.db.update(jid, stage="move")
            await self._finalize_async(jid, result, used, staging)
        except Cancelled:
            reason = self.stop_reason.pop(jid, "cancel")
            cur = self.db.get(jid)
            if reason == "cancel" or (cur and cur["status"] == "cancelling"):
                self._scrub_sniff(jid)
                # zrušení v přebalení/přesunu: yt-dlp už video zapsal do archive.txt, ale hotový soubor se smaže → vyřadit z archivu
                self._drop_stagings([cur or job], forget=bool(cur and cur.get("stage") in ("post", "move")))
                thumbs.drop(self.data, jid)
                self.db.update(jid, status="cancelled", finished_at=time.time(), speed=None, eta=None)
            else:
                self.db.update(jid, status="queued", speed=None, eta=None)
        except ResolveError as e:
            self.stop_reason.pop(jid, None)
            self._failed(jid, str(e), e.kind, staging)
        except Exception as e:  # noqa: BLE001
            self.stop_reason.pop(jid, None)
            log.exception("úloha %s", jid)
            self._failed(jid, str(e), "other", staging)
        finally:
            self.running.pop(jid, None)
            self.phases.pop(jid, None)
            self.db.update(jid, stage=None)
            key = host_key(job["url"])                                          # pauza se počítá i od konce videa, ne jen od jeho začátku
            self.host_gates.setdefault(key, []).append(time.time() + self._sleep_for(key, s))
            self._check_parent(jid)

    # ------------------------------------------------------------ Keep2Share (oficiální API, viz resolvers/k2s.py)
    K2S_MIN_RETRY_MIN = 15

    @staticmethod
    def is_k2s(url: str) -> bool:
        return k2s.file_id_of(url or "") is not None

    def _k2s_busy(self) -> bool:
        """Pruh Keep2Share je obsazený, pokud v něm něco běží (stahuje se, čeká na odpočet nebo na captchu).
        Účet zdarma smí stahovat jen jeden soubor, proto se další nezačne, dokud předchozí neskončí."""
        for jid in self.running:
            j = self.db.get(jid)
            if j and self.is_k2s(j["url"]):
                return True
        return False

    def _normal_running(self) -> int:
        """Počet běžících úloh mimo pruh Keep2Share (jen ty se počítají do souběžnosti fronty)."""
        n = 0
        for jid in self.running:
            j = self.db.get(jid)
            if not (j and self.is_k2s(j["url"])):
                n += 1
        return n

    def _k2s_retry_s(self, s: dict) -> float:
        minutes = max(self.K2S_MIN_RETRY_MIN, min(1440, float(s.get("k2s_retry_minutes", 60) or 60)))
        return minutes * 60

    async def _k2s_sleep(self, job: dict, holder: ProcHolder, seconds: float, stage: str, why: str | None = None) -> None:
        """Čeká (zobrazí zbývající čas v `eta` a důvod `why` v `error`, ten ukazuje karta); pauza nebo zrušení se pozná nejdéle za 10 s."""
        end = time.monotonic() + seconds
        log.info("úloha %s: čekání %s s (%s)", job["id"], round(seconds), why or stage)
        if why:                                                           # do Telegramu jednou na každé nové čekání (ne při opakování téhož do 10 min)
            last = self.k2s_notes.get(job["id"])
            if not last or last[0] != why or time.monotonic() - last[1] > 600:
                self.k2s_notes[job["id"]] = (why, time.monotonic())
                self.emit("on_notice", "k2s_wait", job=job, text=why, seconds=round(seconds))
        while True:
            holder.check()
            left = end - time.monotonic()
            if left <= 0:
                self.db.update(job["id"], error=None)
                return
            self.db.update(job["id"], stage=stage, eta=round(left), error=why)
            await asyncio.sleep(min(10.0, left))

    async def _k2s_ask_captcha(self, job: dict, client, holder: ProcHolder, s: dict):
        """Vrací (výzva, odpověď) nebo (None, None) (zatím nejde vyřešit: volající počká a zkusí to znovu).
        Captcha se pošle uživateli jen jednou a čeká se na její odpověď; nová se nevyžádá, dokud na tu první někdo neodpoví
        nebo dokud se úloha nezruší. Odpověď přijatá až po čase limitu se použije při dalším pokusu (opakované zprávy v Telegramu se tak nedějí)."""
        jid = job["id"]
        pend = self.k2s_pending.get(jid)
        if pend is None:
            if self.captcha_sender is None:                                   # bez Telegramu nejde captchu vyřešit: úloha počká
                self.k2s_ask_why[jid] = "Telegram není připojen, captchu není kam poslat"
                return None, None
            try:
                ch = await asyncio.to_thread(client.request_captcha)
                img = await asyncio.to_thread(client.captcha_image, ch)
            except k2s.K2SError as e:
                log.info("úloha %s: captchu nejde získat: kód %s, druh %s: %s", jid, e.code, e.kind, e)
                self.k2s_ask_why[jid] = f"Keep2Share nevydal novou captchu (kód {e.code}, druh {e.kind}): {e}"[:200]
                return None, None
            pend = {"ch": ch, "img": img, "fut": asyncio.get_running_loop().create_future(), "sent": False}
            self.k2s_pending[jid] = pend
            self.k2s_waiters[jid] = pend["fut"]
        if not pend["sent"]:                                                  # odeslání selhalo: zkusí se znovu jen tato captcha
            self.db.update(jid, stage="captcha", eta=None)
            try:
                await self.captcha_sender(jid, pend["img"])
                pend["sent"] = True
            except Exception as e:  # noqa: BLE001 – Telegram není připojen nebo odeslání selhalo: počká se
                log.warning("úloha %s: captchu nejde poslat do Telegramu: %s", jid, e)
                self.k2s_ask_why[jid] = f"Captchu se nepodařilo poslat do Telegramu: {e}"[:200]
                return None, None
        fut = pend["fut"]
        if not fut.done():
            self.db.update(jid, stage="captcha", eta=None)
            limit = time.monotonic() + float(s.get("k2s_captcha_minutes", 30) or 30) * 60
            while not fut.done():
                holder.check()
                left = limit - time.monotonic()
                if left <= 0:
                    self.k2s_ask_why[jid] = f"Na captchu nepřišla odpověď do {s.get('k2s_captcha_minutes', 30) or 30} min"
                    return None, None                                         # odpověď se čeká dál, ale captcha se znovu neposílá
                await asyncio.wait({fut}, timeout=min(1.0, left))             # probudí se hned po odpovědi nebo po nové captchě
        self.k2s_pending.pop(jid, None)
        self.k2s_waiters.pop(jid, None)
        if pend.get("renew"):                                                 # uživatel chce novou captchu: pošle se jedna nová
            return await self._k2s_ask_captcha(job, client, holder, s)
        return pend["ch"], fut.result()

    def renew_captcha(self, jid: int) -> bool:
        """Tlačítko „Nová captcha“: zruší čekající captchu, další pokus pošle jednu novou. False, pokud žádná nečeká."""
        pend = self.k2s_pending.get(jid)
        if pend is None or pend["fut"].done():
            return False
        pend["renew"] = True
        pend["fut"].set_result(None)
        return True

    def answer_captcha(self, jid: int, answer: str) -> bool:
        """Odpověď uživatele na captchu (volá Telegram). Vrací False, pokud na ni úloha nečeká."""
        fut = self.k2s_waiters.get(jid)
        if fut is None or fut.done():
            return False
        fut.set_result(answer)
        return True

    async def _dl_k2s(self, job, info, ctx, staging, holder, on_progress):
        """Stažení z Keep2Share přes oficiální API. Odpočet a limit se jen čekají, captchu vyřeší uživatel.
        Přihlášení (jen když ho uživatel vyplnil) se provede jednou a token se ukládá; při chybě tokenu se přihlásí znovu jednou."""
        from datetime import datetime, timedelta
        from pathlib import PurePosixPath
        from urllib.parse import unquote, urlparse
        s = ctx.settings
        fid = k2s.file_id_of(job["url"])
        self.db.update(job["id"], method="k2s")
        retry = self._k2s_retry_s(s)
        client = k2s.Client()
        try:
            login = self.secrets.k2s_login() if self.secrets is not None and s.get("k2s_use_account", False) else None
            token = (self.secrets.k2s_token() or None) if login else None
            relogged = False
            ch = answer = None
            while True:
                holder.check()
                if login and token is None:                                  # chyba přihlášení zde vyhodí a úloha skončí (bez opakování)
                    token = await asyncio.to_thread(client.login, *login)
                    if self.secrets.k2s_login() == login:               # účet se mezitím nezměnil: token patří k němu
                        self.secrets.set_k2s_token(token)
                try:
                    link = await asyncio.to_thread(client.get_url, fid, token, None, ch, answer)
                    break
                except k2s.K2SError as e:
                    ch = answer = None
                    log.info("úloha %s: Keep2Share vrátil chybu: kód %s, druh %s, čekání ze serveru %s s: %s",
                             job["id"], e.code, e.kind, e.wait_seconds, e)
                    if token and e.kind == "other" and not relogged:          # token mohl vypršet: jednou se přihlásit znovu
                        relogged, token = True, None
                        self.secrets.set_k2s_token("")
                        continue
                    if e.kind == "captcha":
                        ch, answer = await self._k2s_ask_captcha(job, client, holder, s)
                        if answer is None:
                            why = self.k2s_ask_why.pop(job["id"], None) or "Captchu se nepodařilo získat, odeslat nebo se nedočkala odpovědi"
                            log.info("úloha %s: bez captchy, čeká se %d s: %s", job["id"], retry, why)
                            await self._k2s_sleep(job, holder, retry, "wait", why)
                        continue
                    if e.kind == "wait" and e.wait_seconds:                 # server řekl, jak dlouho čekat (time_wait)
                        sec = min(3600.0, max(5.0, float(e.wait_seconds)) + 5.0)
                        await self._k2s_sleep(job, holder, sec, "wait", f"Odpočet z Keep2Share: {round(float(e.wait_seconds))} s (kód {e.code})")
                        continue
                    if e.kind in ("wait", "network", "rate"):
                        why = {"wait": "Keep2Share chce čekat, ale neřekl jak dlouho", "network": "Keep2Share je nedostupný",
                               "rate": "Keep2Share omezil počet dotazů"}[e.kind]
                        await self._k2s_sleep(job, holder, retry, "wait", f"{why} (kód {e.code})")
                        continue
                    if e.kind == "limit_daily":                                # denní limit: čeká se do půlnoci
                        now = datetime.now()
                        midnight = datetime(now.year, now.month, now.day) + timedelta(days=1)
                        await self._k2s_sleep(job, holder, max(60.0, (midnight - now).total_seconds()), "wait",
                                              f"Denní limit Keep2Share (kód {e.code}), čeká se do půlnoci")
                        continue
                    raise
        finally:
            self.k2s_pending.pop(job["id"], None)
            self.k2s_waiters.pop(job["id"], None)
            self.k2s_notes.pop(job["id"], None)
            self.k2s_ask_why.pop(job["id"], None)
            client.close()
        name = self._name(job, info)
        url_ext = PurePosixPath(unquote(urlparse(link).path)).suffix
        sfx = PurePosixPath(name).suffix                                 # „Film 1.5“ nemá příponu: za příponu se bere jen písmeno + alfanumerika
        has_ext = len(sfx) in range(2, 6) and sfx[1].isalpha() and sfx[1:].isalnum()
        fname = name if has_ext else name + (url_ext or ".bin")
        staging.mkdir(parents=True, exist_ok=True)
        dest = staging / fname
        self.db.update(job["id"], stage="download", eta=None)
        size = await k2s.fetch_file(link, dest, on_progress, holder.check)
        return {"file": dest, "thumb": None, "log": f"Keep2Share: staženo {size} B"}

    async def _dl_ytdlp(self, job, info, ctx, staging, holder, on_progress):
        if not info.get("full") or not info.get("requested_formats"):
            fi = await ytdlp.full_info(job["url"], ctx)
            idx = info.get("playlist_index")
            info = trim_info(fi)
            if idx:
                info["playlist_index"] = idx
            self.db.update(job["id"], info=info, title=job["title"] or fi.get("title"), height=ytdlp.best_height(fi),
                           size_est=ytdlp.size_estimate(fi), channel=job["channel"] or fi.get("channel") or fi.get("uploader"),
                           thumb_url=job["thumb_url"] or fi.get("thumbnail"), duration=fi.get("duration"))
            job = self.db.get(job["id"])
        if info.get("is_live") and not ctx.settings.get("live_from_start"):
            return {"skipped": "live"}
        self.db.update(job["id"], method="ytdlp")
        name = self._name(job, info)
        return await ytdlp.download(job["url"], info, ctx, staging, name, self._rate(ctx.settings), on_progress, holder)

    async def _dl_sniffer(self, job, info, ctx, staging, holder, on_progress):
        sn = info.get("sniff")
        if not sn or time.time() - float(info.get("sniffed_at", 0)) > 600:
            if pages.is_story_url(job["url"]):
                st = await pages.open_story(job["url"], ctx)
                if "sniff" not in st:
                    raise ResolveError("story už neobsahuje vlastní video", "unsupported")
                sn = st["sniff"]
            else:
                sn = await sniffer.sniff(job["url"], ctx)
            if not sn["candidates"]:
                raise ResolveError("video je chráněné DRM" if sn["drm"] else "na stránce nebylo nalezeno žádné video",
                                   "drm" if sn["drm"] else "unsupported")
            self.db.update(job["id"], info={"sniff": sn, "sniffed_at": time.time(), "title": sn["title"]},
                           title=job["title"] or sn["title"], thumb_url=job["thumb_url"] or sn["thumbnail"])
            job = self.db.get(job["id"])
        self.db.update(job["id"], method="sniffer")
        name = self._name(job, {"title": job["title"] or sn.get("title") or "video"})
        try:
            return await sniffer.download(sn, ctx, staging, name, on_progress, holder)
        except ResolveError:                                                   # adresy ze sniffu mohly vypršet: příště se stránka načte znovu
            cur = self.db.get(job["id"])
            try:
                ci = json.loads(cur["info"]) if cur and cur["info"] else {}
            except ValueError:
                ci = {}
            if isinstance(ci, dict) and ci.get("sniff"):
                ci["sniffed_at"] = 0
                self.db.update(job["id"], info=ci)
            raise

    def _skip_result(self, jid: int, result: dict, method: str, staging: Path) -> bool:
        if not result.get("skipped"):
            return False
        msg = {"archive": "Již staženo dříve (archiv)", "live": t(self.lang(), "live_skip")}.get(result["skipped"], result["skipped"])
        self.db.update(jid, status="skipped", error=msg, error_kind=result["skipped"], finished_at=time.time(),
                       speed=None, eta=None, method=method)
        # hotový soubor z dřívějšího běhu (archiv ho už zná) se nesmí smazat: nechá se na místě a upozorní se v protokolu
        if staging.is_dir() and any(p.is_file() and p.suffix.lower() in MEDIA_EXT for p in staging.iterdir()):
            log.warning("úloha %s: archiv hlásí dříve staženo, ale v dočasné složce zůstal soubor – nemaže se", jid)
            return True
        self._rm(staging)
        return True

    def _place(self, jid: int, result: dict, method: str, staging: Path) -> Path:
        """Vstupně-výstupní část dokončení (běží ve vlákně, ať velký přesun na NAS nezastaví aplikaci): přesune soubor do cíle pod
        dočasným názvem a teprve hotový ho přejmenuje, takže po výpadku uprostřed kopie nezůstane v cíli poloviční video."""
        job = self.db.get(jid)
        s = self.settings.all()
        src: Path = result["file"]
        # úloha z odběru má vlastní cílovou složku, ostatní ukládá do download_dir (případně do podsložky playlistu)
        target_dir = Path(job["target_dir"]) if job.get("target_dir") else Path(s["download_dir"]) / (job["subdir"] or "")
        part = None
        moved = False                                                     # zdroj už byl přesunut do `part` (a je tedy jediná kopie)
        try:
            root = Path(job["target_dir"]) if job.get("target_dir") else Path(s["download_dir"])
            if not root.is_dir():                                           # odpojený NAS: kořen cíle se nezakládá (video by skončilo v kontejneru)
                root.mkdir(exist_ok=True)
            target_dir.mkdir(parents=True, exist_ok=True)
            # zdroj `.viddown-part` zůstal po nezdařeném přejmenování v cíli: nepřesouvá se znovu, jen se dokončí jeho přejmenování
            resumed = src.name.endswith(PART_SUFFIX) and src.is_file()
            with _PLACE_LOCK:                                              # volba názvu a jeho rezervace jsou jeden krok (souběžné přesuny)
                if resumed:
                    base = src.name[: -len(PART_SUFFIX)]
                    stem, sfx = Path(base).stem, Path(base).suffix
                    # původní název patří právě tomuto souboru (jeho rozdělaná rezervace), proto se zkusí nejdřív on
                    if not (target_dir / base).exists() and not (target_dir / f"{stem}.jpg").exists():
                        dest = target_dir / base
                    else:
                        dest = unique_target(target_dir, stem, sfx)
                    part = src
                    moved = True                                           # jediná kopie už je v `part`: při další chybě se nesmí smazat
                else:
                    dest = unique_target(target_dir, src.stem, src.suffix)
                    part = dest.with_name(dest.name + PART_SUFFIX)
                    with open(part, "xb"):
                        pass
            if not resumed:
                shutil.move(str(src), part)
                moved = True
            os.replace(part, dest)
            part = None
        except OSError as e:
            if part is not None and not moved:                             # kopie se nepovedla, zdroj je nedotčený: rozdělaný cíl se smaže
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
                part = None
            # po přesunu je jediná kopie v `part`, proto se nesmí smazat; jinak zůstává zdroj v dočasné složce
            kept = part if part is not None else src
            # cíl nedostupný (např. odpojený NAS) – hotový soubor zůstane a přesune se později
            ytdlp.save_pending(staging, kept, result.get("thumb"), result.get("log") or "", method)
            self._target_checked = -1e9
            if e.errno in (errno.ENOSPC, errno.EDQUOT):
                self.db.kv_set("queue_paused", True)
                self.db.kv_set("queue_pause_reason", "disk")
                self.db.kv_set("disk_low", "target")                        # automatické obnovení (_disk_resume) hlídá místo v cíli
                self.emit("on_notice", "disk", free=free_space(str(target_dir))[0] or 0)     # upozornění (Telegram, GUI), ne tiché pozastavení
                raise ResolveError(f"V cílové složce není místo ({target_dir}): {e.strerror or e}", "disk")
            raise ResolveError(f"Cílová složka není dostupná ({target_dir}): {e.strerror or e}", "target")
        try:
            thumbs.final_jpg(self.data, job, dest, result.get("thumb"), dest.with_suffix(".jpg"), self.engines.get("ffmpeg").bin_path())
        except Exception as e:  # noqa: BLE001 - chybějící miniatura nesmí shodit úlohu, když je video už v cíli
            log.warning("miniaturu k %s se nepodařilo vytvořit: %s", dest.name, e)
        return dest

    def _scrub_sniff(self, jid: int) -> None:
        """Cookies ze sniffu (všechny domény z cookies.txt) se po skončení úlohy z databáze mažou: platí jen pro stahování."""
        job = self.db.get(jid)
        try:
            info = json.loads(job["info"]) if job and job["info"] else {}
        except ValueError:
            return
        sn = info.get("sniff")
        if isinstance(sn, dict) and sn.pop("cookies", None) is not None:
            self.db.update(jid, info=info)

    def _yt_cookies_ok(self, job: dict) -> None:
        """Úspěšné stažení věkově omezeného videa z YouTube dokazuje, že cookies zase platí (běžné video nic nedokazuje)."""
        if not self.db.kv_get("yt_cookies_bad") or host_key(job.get("url") or "") != "youtube.com":
            return
        try:
            info = json.loads(job.get("info") or "{}")
        except ValueError:
            return
        if isinstance(info, dict) and int(info.get("age_limit") or 0) >= 18:
            self.db.kv_set("yt_cookies_bad", None)

    def _drop_stagings_now(self, jobs: list[dict], forget: bool = False) -> None:
        """Smaže dočasné složky úloh jedním průchodem. Složka s hotovým videem čekajícím na přesun (PENDING) znamená, že
        yt-dlp video už zapsal do archive.txt – po smazání by se znovu nestáhlo, proto se z archivu vyřadí (`forget`
        vyřadí i bez PENDING, např. při zrušení ve fázi přebalení či přesunu)."""
        drop = []
        for j in jobs:
            d = self.staging(j["id"])
            try:
                if forget or (d / PENDING).exists():
                    drop.append(j)
            except OSError:
                pass
            shutil.rmtree(d, ignore_errors=True)
        if drop:
            try:
                self.archive_forget_many(drop)
            except OSError as e:
                log.warning("archiv stažených nelze upravit: %s", e)

    def _drop_stagings(self, jobs: list[dict], forget: bool = False) -> None:
        """`_drop_stagings_now` ve smyčce událostí na pozadí (zaseknutý disk nesmí zmrazit GUI), jinak přímo."""
        jobs = [j for j in jobs if j]
        if not jobs:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._drop_stagings_now(jobs, forget)
            return
        spawn(asyncio.to_thread(self._drop_stagings_now, jobs, forget))

    def _complete(self, jid: int, dest: Path, result: dict, method: str, staging: Path) -> None:
        self._scrub_sniff(jid)
        self.host_pause.pop(host_key((self.db.get(jid) or {}).get("url") or ""), None)           # úspěch: web nás už neomezuje
        self._yt_cookies_ok(self.db.get(jid) or {})
        try:
            size = dest.stat().st_size
        except OSError:
            size = 0
        logf = self.data / "logs"
        try:
            logf.mkdir(exist_ok=True)
            (logf / f"job-{jid}.log").write_text(result.get("log") or "", encoding="utf-8")
        except OSError as e:
            log.warning("log úlohy %s nelze zapsat: %s", jid, e)
        self.db.update(jid, status="done", filepath=str(dest), filesize=size, finished_at=time.time(), progress=1.0,
                       downloaded=size, total=size, speed=None, eta=None, method=method, error=None, error_kind=None)
        self._rm(staging)
        done = self.db.get(jid)
        ph = self.phases.get(jid) or {}
        if ph.get("end"):
            now = time.monotonic()
            dl_end = ph.get("post") or ph["end"]
            self.db.record_download(done, True, {"dl": dl_end - ph["t0"], "post": ph["end"] - dl_end, "move": now - ph["end"]})
        else:
            self.db.record_download(done, True)
        self.emit("on_done", done)

    def _finalize(self, jid: int, result: dict, method: str, staging: Path) -> None:
        if self._skip_result(jid, result, method, staging):
            return
        self._complete(jid, self._place(jid, result, method, staging), result, method, staging)

    async def _finalize_async(self, jid: int, result: dict, method: str, staging: Path) -> None:
        if await asyncio.to_thread(self._skip_result, jid, result, method, staging):
            return
        dest = await asyncio.to_thread(self._place, jid, result, method, staging)
        await asyncio.to_thread(self._complete, jid, dest, result, method, staging)

    def _rm(self, path: Path) -> None:
        """Smaže dočasnou složku. Ve smyčce událostí na pozadí (zaseknutý NAS nesmí zmrazit GUI), jinak přímo."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            shutil.rmtree(path, ignore_errors=True)
            return
        spawn(asyncio.to_thread(shutil.rmtree, path, True))

    def _failed(self, jid: int, msg: str, kind: str, staging: Path) -> None:
        job = self.db.get(jid)
        if not job or job["status"] in ("cancelling", "cancelled"):      # uživatel úlohu mezitím zrušil: chyba ji nesmí oživit
            if job:
                self._drop_stagings([job])                              # hotové video (PENDING) se maže → vyřadit i z archivu
            else:
                self._rm(staging)
            if job:
                self.db.update(jid, status="cancelled", finished_at=time.time(), speed=None, eta=None)
            return
        s = self.settings.all()
        if kind == "cookies":  # chyba nastavení cookies by shodila celou frontu – pozastavit, úloha zůstane
            self.db.update(jid, status="queued", error=msg, error_kind=kind, speed=None, eta=None)
            self._pause_for_cookies(msg)
            return
        if kind == "disk":  # cíl je plný: fronta je pozastavená (důvod „disk“), hotový soubor zůstává v dočasné složce
            self.db.update(jid, status="queued", not_before=time.time() + 30, error=msg, error_kind=kind, speed=None, eta=None)
            return
        if kind == "target":
            # nedostupný cíl (odpojený NAS) hlídá `_check_target`: fronta se pozastaví a po návratu cíle pustí, pokusy se nepočítají.
            # Když je fronta v chodu a přesun přesto selhává (trvale chybná složka odběru, oprávnění…), po pěti pokusech úloha selže,
            # ale hotové video zůstane v dočasné složce (nemaže se).
            info = json.loads(job["info"]) if job["info"] else {}
            tries = int(info.get("target_tries", 0))
            if self.queue_paused() or tries + 1 < 5:                 # při pozastavené frontě (cíl nedostupný) se pokusy nepočítají
                if not self.queue_paused():
                    info["target_tries"] = tries + 1
                self.db.update(jid, status="queued", not_before=time.time() + 30, error=msg, error_kind=kind, speed=None, eta=None, info=info)
                return
            self.db.update(jid, status="failed", error=f"{msg}. Hotové video zůstalo v dočasné složce: {staging}", error_kind=kind,
                           finished_at=time.time(), speed=None, eta=None)
            failed_job = self.db.get(jid)
            self.db.record_download(failed_job, False)
            if not failed_job["parent_id"]:
                self.emit("on_error", failed_job, msg)
            return
        if is_rate_limited(msg):
            self._rate_limited(job, msg)
            return
        if kind == "login" and COOKIES_STALE in msg:
            self._yt_cookies_bad(msg)
        attempts = (job["attempts"] or 0) + 1
        if retry_allowed(kind) and attempts <= int(s.get("auto_retry_attempts", 2)):
            delay = RETRY_DELAYS[min(attempts - 1, len(RETRY_DELAYS) - 1)]
            self.db.update(jid, status="queued", attempts=attempts, not_before=time.time() + delay,
                           error=msg, error_kind=kind, speed=None, eta=None)
            return
        self._rm(staging)
        self.db.update(jid, status="failed", attempts=attempts, error=msg, error_kind=kind,
                       finished_at=time.time(), speed=None, eta=None)
        self._scrub_sniff(jid)
        job = self.db.get(jid)
        self.db.record_download(job, False)
        if not job["parent_id"]:
            self.emit("on_error", job, msg)

    def _check_parent(self, jid: int) -> None:
        job = self.db.get(jid)
        if not job or not job["parent_id"]:
            return
        pid = job["parent_id"]
        kids = self.db.children(pid)
        if any(k["status"] in ACTIVE or k["status"] == "cancelling" for k in kids):
            return
        if self.db.kv_get(f"summary_{pid}"):
            return
        self.db.kv_set(f"summary_{pid}", True)
        failed = [k for k in kids if k["status"] == "failed"]
        parent = self.db.get(pid)
        if failed:
            self.emit("on_summary", parent, failed, len(kids))
        self.emit("on_playlist_done", parent, kids)

    # ------------------------------------------------------------ akce z GUI/CLI/Telegramu
    def add(self, url: str, source: str = "gui", auto_confirm: bool = False, **kw) -> tuple[int, bool]:
        """Přidá URL do fronty. Vrací (id, nová?). Stejná URL ve frontě se nepřidá dvakrát."""
        existing = self.db.find_active_url(url)
        if existing:
            return existing["id"], False
        jid = self.db.add(url, source=source, auto_confirm=1 if auto_confirm else 0, status="new", **kw)
        return jid, True

    def cancel(self, jid: int) -> None:
        """Zruší úlohu (u playlistu i jeho videa). Hromadně v jedné transakci: velký playlist nesmí otevírat spojení na každé video."""
        now = time.time()
        with self.db.conn() as c:
            c.execute("begin immediate")
            job = c.execute("select id, kind from jobs where id=?", (jid,)).fetchone()
            if not job:
                c.execute("rollback")
                return
            where = "id=?" if job["kind"] == "video" else "(id=? or parent_id=?)"
            args = (jid,) if job["kind"] == "video" else (jid, jid)
            rows = [dict(r) for r in c.execute(f"select id, url, status, method, info, stage from jobs where {where}", args)]
            c.execute(f"update jobs set status='cancelling', updated_at=? where {where} and status='running'", (now, *args))
            waiting = [r for r in rows if r["status"] in ("new", "probing", "confirm", "queued", "expanded")]
            if waiting:
                c.execute(f"update jobs set status='cancelled', finished_at=?, updated_at=? where {where} "
                          "and status in ('new','probing','confirm','queued','expanded')", (now, now, *args))
            for r in waiting:                                    # cookies ze sniffu se nesmí nechat v databázi ani u zrušené úlohy
                if r["method"] == "sniffer" or "sniff" in (r["info"] or ""):
                    info = self._without_sniff_cookies(r["info"])
                    if info is not None:
                        c.execute("update jobs set info=? where id=?", (info, r["id"]))
            c.execute("commit")
        self._drop_stagings(waiting)                             # dočasné složky jedním průchodem (s PENDING i vyřazení z archivu)
        for r in waiting:
            if r["status"] == "probing" and r["id"] in self.probing:
                self.probing[r["id"]].cancel()

    @staticmethod
    def _without_sniff_cookies(raw: str | None) -> str | None:
        """Info bez cookies ze sniffu (JSON), nebo None, když v něm žádné nejsou."""
        try:
            info = json.loads(raw) if raw else {}
        except ValueError:
            return None
        sn = info.get("sniff") if isinstance(info, dict) else None
        if isinstance(sn, dict) and sn.pop("cookies", None) is not None:
            return json.dumps(info, ensure_ascii=False)
        return None

    def set_paused(self, jid: int, paused: bool) -> None:
        job = self.db.get(jid)
        if not job:
            return
        self.db.update(jid, paused=1 if paused else 0)
        if job["kind"] != "video":
            self.db.update_where("parent_id=? and status in ('queued','running')", (jid,), paused=1 if paused else 0)

    def _sub_off(self, job: dict) -> bool:
        """Úloha patří k pozastavenému odběru: nespustí se a rozpracovaná se přeruší (i když nebyla označená jako pozastavená)."""
        sid = job.get("sub_id")
        if not sid:
            return False
        sub = self.db.sub_get(sid)
        return bool(sub) and not sub["enabled"]

    def pause_subscription_jobs(self, sid: int, paused: bool) -> int:
        """Pozastavení odběru zastaví i jeho videa ve frontě: čekající se nespustí a rozpracovaná se přeruší (pokračují po zapnutí).
        Pozastaví se jen to, co ještě nebylo pozastavené ručně; po zapnutí odběru se obnoví právě to, co pozastavil odběr."""
        key = f"sub_paused_jobs:{sid}"
        live = "('new','probing','queued','running')"
        now = time.time()
        with self.db.conn() as c:                                # hromadně v jedné transakci (odběr může mít tisíce videí)
            c.execute("begin immediate")
            r = c.execute("select value from kv where key=?", (key,)).fetchone()
            try:
                stored = [int(x) for x in (json.loads(r["value"]) if r else None) or []]
            except (ValueError, TypeError):
                stored = []
            if paused:
                ids = [x["id"] for x in c.execute(
                    f"select id from jobs where sub_id=? and kind='video' and paused=0 and status in {live}", (sid,))]
                if ids:
                    c.execute("update jobs set paused=1, updated_at=? where id in (select value from json_each(?))",
                              (now, json.dumps(ids)))
                out, keep = len(ids), sorted(set(stored) | set(ids))
            else:
                out = c.execute(f"update jobs set paused=0, updated_at=? where id in (select value from json_each(?)) "
                                f"and paused<>0 and status in {live}", (now, json.dumps(stored))).rowcount if stored else 0
                keep = []
            c.execute("insert into kv(key,value) values(?,?) on conflict(key) do update set value=excluded.value",
                      (key, json.dumps(keep)))
            c.execute("commit")
        return out

    def retry(self, jid: int) -> int | None:
        """Znovu zařadí URL do fronty. U staženého (např. ručně smazaného) nebo přeskočeného videa
        ho nejdřív vyřadí z archivu yt-dlp, jinak by se nové stažení přeskočilo jako „již staženo“."""
        job = self.db.get(jid)
        if not job:
            return None
        if job["status"] in ("done", "skipped", "cancelled"):     # zrušená mohla projít archivem (zrušení v přebalení či přesunu)
            self.archive_forget(job)
        keep = {k: job[k] for k in ("sub_id", "target_dir", "subdir", "catalog_item_id") if job.get(k)}  # složka odběru a vazba na katalog zůstanou
        new_id, fresh = self.add(job["url"], source=job["source"], auto_confirm=True, **keep)
        if fresh:
            self._adopt_staging(jid, new_id)
        if job.get("catalog_item_id"):                         # položka katalogu znovu čeká na novou úlohu
            with self.db.conn() as c:
                c.execute("update catalog_items set state='queued', job_id=?, detail_error=null, updated_at=? "
                          "where id=? and state in ('new','queued')", (new_id, time.time(), job["catalog_item_id"]))
        return new_id

    def _adopt_staging(self, old: int, new: int) -> None:
        """Hotové video selhaného přesunu (PENDING) přejde do dočasné složky nové úlohy, ať se po opakování jen přesune."""
        src, dst = self.staging(old), self.staging(new)
        pend = src / PENDING
        if not pend.exists() or dst.exists():
            return
        try:
            d = json.loads(pend.read_text())
            for k in ("file", "thumb"):
                if d.get(k):
                    d[k] = d[k].replace(str(src), str(dst), 1)
            os.replace(src, dst)
            (dst / PENDING).write_text(json.dumps(d))
        except (OSError, ValueError):
            log.warning("hotové video úlohy %s se nepodařilo předat opakování", old)

    @staticmethod
    def _archive_key(job: dict) -> tuple[str | None, str]:
        try:
            info = json.loads(job["info"] or "{}")
        except ValueError:
            info = {}
        vid, ext = info.get("id"), (info.get("extractor_key") or "").lower()
        if not vid:
            m = re.search(r"(?:v=|youtu\.be/|/shorts/)([\w-]{11})", job["url"] or "")
            vid, ext = (m.group(1), "youtube") if m else (None, ext)
        return vid, ext

    def archive_forget_many(self, jobs: list[dict]) -> int:
        """Odebere videa z archivu stažených (archive.txt, řádky „extractor id“) jedním přepsáním souboru.
        Vrací počet odebraných řádků."""
        keys: dict[str, set[str]] = {}                         # id videa -> extractory (O(řádky), ne O(řádky × klíče))
        for v, e in (self._archive_key(j) for j in jobs):
            if v:
                keys.setdefault(v, set()).add(e)
        arch = self.data / "archive.txt"
        if not keys or not arch.exists():
            return 0
        lines = arch.read_text(encoding="utf-8").splitlines()

        def hit(line: str) -> bool:
            exts = keys.get(line.split(" ", 1)[-1].strip())
            if not exts:
                return False
            low = line.lower()
            return any(not e or low.startswith(e + " ") for e in exts)
        keep = [l for l in lines if not hit(l)]
        if len(keep) == len(lines):
            return 0
        tmp = arch.with_suffix(".tmp")
        tmp.write_text("".join(l + "\n" for l in keep), encoding="utf-8")
        os.replace(tmp, arch)
        log.info("z archivu vyřazeno %d videí (stáhnou se znovu)", len(lines) - len(keep))
        return len(lines) - len(keep)

    def archive_forget(self, job: dict) -> bool:
        """Odebere jedno video z archivu stažených."""
        return self.archive_forget_many([job]) > 0
