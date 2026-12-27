"""Opravy jádra po hloubkové revizi: návrat aktualizace s obnovou DB, výkon a robustnost smyčky fronty, aktualizace,
test enginu yt-dlp, datum z odběrů, mazání historie a úklid kv."""
import asyncio
import json
import sqlite3
import tempfile
import time
from types import SimpleNamespace

import pytest

from viddown import appupdate as au
from viddown import engines as engines_mod
from viddown import runner as runner_mod
from viddown import updater
from viddown.config import Settings
from viddown.db import DB
from viddown.engines import EngineManager
from viddown.util import _info_date


class FakeEngines:
    class E:
        def bin_path(self, *a, **k):
            return None

    def get(self, name):
        return self.E()

    def update_all(self):
        return {}


@pytest.fixture()
def rt(data, tmp_path):
    s = Settings()
    s.update({"download_dir": str(tmp_path / "dl"), "sleep_min": 0, "sleep_max": 0, "concurrency": 1,
              "engine_auto_update": False, "min_free_gb": 0, "queue_previews": False, "subscription_check_hours": 0})
    return runner_mod.Runner(DB(data / "t.db"), s, FakeEngines(), data)


def run(coro):
    return asyncio.run(coro)


def count_writer_conns(monkeypatch, db):
    """Počítá otevřená zápisová spojení (čtecí spojení je na vlákno jedno a do počtu nejde)."""
    n = {"w": 0}
    orig = db._open

    def counting(reader=False):
        if not reader:
            n["w"] += 1
        return orig(reader)
    monkeypatch.setattr(db, "_open", counting)
    return n


# ---------------------------------------------------------------- 1) appupdate: ruční návrat s obnovou DB po zkušební době
def _db_with_schema(path, version, rows=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.execute("create table if not exists t(x)")
    for i in range(rows):
        c.execute("insert into t values(?)", (i,))
    c.execute(f"pragma user_version={version}")
    c.commit()
    c.close()


@pytest.fixture
def store(tmp_path, monkeypatch):
    for k in ("VIDDOWN_APP_ACTIVE", "VIDDOWN_BASE_VERSION", "VIDDOWN_IMAGE_API", "VIDDOWN_BASE_SCHEMA"):
        monkeypatch.delenv(k, raising=False)
    return au.AppStore(tmp_path / "data")


def _install(store, tmp_path, version="9.9.9"):
    man = au.pack(tmp_path / f"v{version}.zip", version=version)
    return store.install_zip(tmp_path / f"v{version}.zip", man["sha256"])


def test_manual_restore_db_rollback_works_after_probation(store, tmp_path):
    from viddown.db import MIGRATIONS
    latest = MIGRATIONS[-1][0]
    _db_with_schema(store.db_path, latest, rows=2)
    _install(store, tmp_path)
    store.activate("9.9.9")
    assert store.mark_healthy("9.9.9") and store.state()["probation"] is None
    assert store.state()["db_backups"]["9.9.9"].endswith("db-before-9.9.9.sqlite")
    _db_with_schema(store.db_path, latest + 1, rows=40)          # nová verze zvedla schéma
    r = store.rollback("ruční", restore_db=True)
    assert r["restored_db"] is True
    c = sqlite3.connect(store.db_path)
    assert c.execute("pragma user_version").fetchone()[0] == latest and c.execute("select count(*) from t").fetchone()[0] == 2
    c.close()
    assert "9.9.9" not in (store.state().get("db_backups") or {})


def test_manual_restore_db_rollback_finds_backup_by_name_in_old_state(store, tmp_path):
    """Starší stav (bez db_backups) – záloha se najde podle názvu souboru."""
    from viddown.db import MIGRATIONS
    latest = MIGRATIONS[-1][0]
    _db_with_schema(store.db_path, latest, rows=3)
    _install(store, tmp_path)
    store.activate("9.9.9")
    store.mark_healthy("9.9.9")
    st = store.state()
    st.pop("db_backups")
    store.save(st)
    _db_with_schema(store.db_path, latest + 1, rows=5)
    assert store.rollback("ruční", restore_db=True)["restored_db"] is True


# ---------------------------------------------------------------- 2a) výběr úloh: index a stránkování podle klíče
def test_queue_selection_uses_keyset_and_partial_index(rt, monkeypatch):
    seen = []
    orig = rt.db.query

    def spy(sql, args=()):
        seen.append(sql)
        return orig(sql, args)
    monkeypatch.setattr(rt.db, "query", spy)
    started = []

    async def fake_execute(jid, holder):
        started.append(jid)
        rt.running.pop(jid, None)
    monkeypatch.setattr(rt, "_execute", fake_execute)
    # 250 videí pozastaveného webu před jediným volným: výběr musí projít na druhou stránku
    with rt.db.conn() as c:
        c.execute("begin")
        for i in range(250):
            c.execute("insert into jobs(url,source,pos,status,kind,created_at,updated_at) values(?,?,?,?,?,?,?)",
                      (f"https://blocked.example/v{i}", "gui", float(i + 1), "queued", "video", 0, 0))
        c.execute("commit")
    free = rt.db.add("https://free.example/v", status="queued", kind="video")
    rt.host_pause["blocked.example"] = {"until": time.time() + 900, "delay": 900, "n": 1, "reason": "x"}

    async def go():
        await rt.tick()
        await asyncio.sleep(0.01)
    run(go())
    assert started == [free]
    sel = [q for q in seen if "status='queued' and paused=0" in q and "url like" not in q]
    assert sel and all("offset" not in q.lower() for q in sel)
    with rt.db.conn() as c:
        c.execute("analyze")
        plan = " | ".join(r["detail"] for r in c.execute("explain query plan " + sel[-1], (time.time(), 0.0, 0.0, 0, 200)))
    assert "jobs_queued_pos" in plan and "TEMP B-TREE" not in plan, plan


# ---------------------------------------------------------------- 2b) hromadné rušení a pozastavení odběru
def test_cancel_playlist_in_one_transaction_with_sniff_scrub(rt, monkeypatch):
    pid = rt.db.add("https://example.com/pl", status="expanded", kind="playlist")
    kids = [rt.db.add(f"https://example.com/v{i}", parent_id=pid, status="queued", kind="video") for i in range(60)]
    sn = rt.db.add("https://example.com/sn", parent_id=pid, status="queued", kind="video", method="sniffer",
                   info={"sniff": {"cookies": "tajné", "candidates": []}})
    run_ = rt.db.add("https://example.com/run", parent_id=pid, status="running", kind="video")
    n = count_writer_conns(monkeypatch, rt.db)
    rt.cancel(pid)
    assert n["w"] <= 2, n                                     # dřív jedno spojení na každé video (60+)
    assert rt.db.get(pid)["status"] == "cancelled"
    assert all(rt.db.get(k)["status"] == "cancelled" and rt.db.get(k)["finished_at"] for k in kids)
    assert rt.db.get(run_)["status"] == "cancelling"
    assert "cookies" not in json.loads(rt.db.get(sn)["info"])["sniff"]


def test_pause_subscription_jobs_bulk(rt, monkeypatch, tmp_path):
    sid = rt.db.sub_add("https://example.com/c", str(tmp_path / "o"), kind="channel", title="K")
    ids = [rt.db.add(f"https://example.com/v{i}", sub_id=sid, status="queued", kind="video") for i in range(50)]
    manual = rt.db.add("https://example.com/m", sub_id=sid, status="queued", kind="video", paused=1)
    n = count_writer_conns(monkeypatch, rt.db)
    assert rt.pause_subscription_jobs(sid, True) == 50
    assert n["w"] <= 2, n
    assert all(rt.db.get(i)["paused"] == 1 for i in ids)
    assert sorted(rt.db.kv_get(f"sub_paused_jobs:{sid}")) == sorted(ids)
    n["w"] = 0
    assert rt.pause_subscription_jobs(sid, False) == 50
    assert n["w"] <= 2, n
    assert all(rt.db.get(i)["paused"] == 0 for i in ids) and rt.db.get(manual)["paused"] == 1
    assert rt.db.kv_get(f"sub_paused_jobs:{sid}") == []


# ---------------------------------------------------------------- 3a) výjimka po kontrole URL nenechá úlohu „probing“
def test_probe_exception_after_probe_url_does_not_leave_probing(rt, monkeypatch):
    async def fake_probe(url, ctx):
        return {"type": "video", "title": "T"}
    monkeypatch.setattr(runner_mod, "probe_url", fake_probe)

    def boom(job, res):
        raise RuntimeError("rozbité info")
    monkeypatch.setattr(rt, "apply_probe", boom)
    jid = rt.db.add("https://example.com/x", status="probing")
    run(rt._probe(rt.db.get(jid)))
    j = rt.db.get(jid)
    assert j["status"] == "failed" and "rozbité info" in j["error"] and j["finished_at"]


# ---------------------------------------------------------------- 3b) náhled bez miniatury se nezkouší dokola
def test_preview_without_thumbnail_marks_tried(rt, monkeypatch):
    async def fake_full_info(url, ctx, timeout=90):
        return {"id": "x", "title": "Bez miniatury", "duration": 10}
    monkeypatch.setattr(runner_mod.ytdlp, "full_info", fake_full_info)
    jid = rt.db.add("https://example.com/x", status="queued", kind="video")
    run(rt._preview(rt.db.get(jid)))
    j = rt.db.get(jid)
    assert j["thumb_url"] is None and json.loads(j["info"]).get("preview_tried") is True
    sel = rt.db.query("select id from jobs where kind='video' and status='queued' and thumb_url is null and method is null "
                      "and coalesce(info,'') not like '%\"preview_tried\"%'")
    assert sel == []


# ---------------------------------------------------------------- 3c) pozastavení kvůli místu se po uvolnění samo obnoví
def _disk(free, reliable=True):
    return {"target_free": free, "target_reliable": reliable, "temp_free": free, "temp_dir": "/tmp", "same_disk": True,
            "low": None, "temp_used": 0}


def test_disk_pause_resumes_with_hysteresis(rt, monkeypatch):
    rt.settings.update({"min_free_gb": 2})
    rt.db.kv_set("queue_paused", True)
    rt.db.kv_set("queue_pause_reason", "disk")
    rt.db.kv_set("disk_low", "target")
    gb = 1024 ** 3
    state = {"free": 2.5 * gb}                                # nad limitem, ale pod limitem + 1 GB: zůstane pozastaveno
    monkeypatch.setattr(rt, "disk_status", lambda s=None: _disk(state["free"]))

    async def go():
        rt._disk_cache = (-1e9, None)
        await rt.tick()
    run(go())
    assert rt.queue_paused()
    state["free"] = 3.5 * gb
    run(go())
    assert not rt.queue_paused() and rt.db.kv_get("queue_pause_reason") is None and rt.db.kv_get("disk_low") is None


def test_disk_pause_not_resumed_for_other_reason_or_unreliable_target(rt, monkeypatch):
    rt.db.kv_set("queue_paused", True)
    rt.db.kv_set("queue_pause_reason", "user")
    monkeypatch.setattr(rt, "disk_status", lambda s=None: _disk(100 * 1024 ** 3))
    run(rt.tick())
    assert rt.queue_paused()
    rt.db.kv_set("queue_pause_reason", "disk")
    rt.db.kv_set("disk_low", "target")
    monkeypatch.setattr(rt, "disk_status", lambda s=None: _disk(100 * 1024 ** 3, reliable=False))
    rt._disk_cache = (-1e9, None)
    run(rt.tick())
    assert rt.queue_paused()


# ---------------------------------------------------------------- 3d) recover nuluje fázi
def test_recover_clears_stage(rt):
    a = rt.db.add("https://example.com/a", status="running", stage="captcha")
    b = rt.db.add("https://example.com/b", status="probing", stage="wait")
    rt.db.recover()
    assert rt.db.get(a)["status"] == "queued" and rt.db.get(a)["stage"] is None
    assert rt.db.get(b)["status"] == "new" and rt.db.get(b)["stage"] is None


# ---------------------------------------------------------------- 3e) smazané hotové video se vyřadí z archivu
def test_cancel_waiting_job_with_pending_forgets_archive(rt):
    (rt.data / "archive.txt").write_text("youtube aaaaaaaaaaa\nyoutube bbbbbbbbbbb\n")
    jid = rt.db.add("https://www.youtube.com/watch?v=aaaaaaaaaaa", status="queued", kind="video",
                    info={"id": "aaaaaaaaaaa", "extractor_key": "Youtube"})
    st = rt.staging(jid)
    st.mkdir(parents=True)
    (st / "v.mp4").write_bytes(b"x")
    (st / runner_mod.PENDING).write_text(json.dumps({"file": str(st / "v.mp4")}))
    rt.cancel(jid)
    assert not st.exists()
    assert (rt.data / "archive.txt").read_text() == "youtube bbbbbbbbbbb\n"


def test_cancel_waiting_job_without_pending_keeps_archive(rt):
    (rt.data / "archive.txt").write_text("youtube aaaaaaaaaaa\n")
    jid = rt.db.add("https://www.youtube.com/watch?v=aaaaaaaaaaa", status="queued", kind="video",
                    info={"id": "aaaaaaaaaaa", "extractor_key": "Youtube"})
    rt.cancel(jid)
    assert (rt.data / "archive.txt").read_text() == "youtube aaaaaaaaaaa\n"


def test_retry_cancelled_forgets_archive(rt):
    (rt.data / "archive.txt").write_text("youtube aaaaaaaaaaa\n")
    jid = rt.db.add("https://www.youtube.com/watch?v=aaaaaaaaaaa", status="cancelled", kind="video",
                    info={"id": "aaaaaaaaaaa", "extractor_key": "Youtube"})
    assert rt.retry(jid)
    assert (rt.data / "archive.txt").read_text() == ""


def test_cancel_during_move_forgets_archive(rt, monkeypatch):
    """Zrušení ve fázi přesunu: soubor se smaže a video se vyřadí z archivu (jinak by se znovu nestáhlo)."""
    (rt.data / "archive.txt").write_text("youtube aaaaaaaaaaa\n")
    jid = rt.db.add("https://www.youtube.com/watch?v=aaaaaaaaaaa", status="running", kind="video",
                    info={"id": "aaaaaaaaaaa", "extractor_key": "Youtube", "full": True, "requested_formats": [{}]})

    async def fake_dl(job, info, ctx, staging, holder, on_progress):
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "v.mp4").write_bytes(b"x")
        return {"file": staging / "v.mp4", "thumb": None, "log": ""}

    async def fake_finalize(jid_, result, used, staging):
        rt.db.update(jid_, status="cancelling")
        raise runner_mod.Cancelled()
    monkeypatch.setattr(rt, "_dl_ytdlp", fake_dl)
    monkeypatch.setattr(rt, "_finalize_async", fake_finalize)

    async def go():
        await rt._execute_inner(jid, runner_mod.ProcHolder())
        await asyncio.sleep(0.2)                                # mazání běží na pozadí
    run(go())
    assert rt.db.get(jid)["status"] == "cancelled"
    assert (rt.data / "archive.txt").read_text() == ""
    assert not rt.staging(jid).exists()


# ---------------------------------------------------------------- 3f) vypnutí čeká na úlohy souběžně
def test_shutdown_waits_concurrently(rt):
    async def go():
        evs = []

        class H:
            def __init__(self, ev):
                self.ev = ev

            async def stop(self):
                await asyncio.sleep(0.3)
                self.ev.set()

        for i in range(3):
            ev = asyncio.Event()
            evs.append(ev)
            jid = rt.db.add(f"https://example.com/{i}", status="running")
            rt.running[jid] = (asyncio.ensure_future(ev.wait()), H(ev))
        t0 = time.monotonic()
        await rt.shutdown()
        return time.monotonic() - t0
    took = run(go())
    assert took < 0.8, took                                    # postupně by to bylo ≥ 0,9 s
    assert not rt.db.query("select id from jobs where status='running'")


# ---------------------------------------------------------------- 3g) host_pause se nepřiřazuje znovu (souběh s vláknem)
def test_tick_keeps_host_pause_dict_identity(rt, monkeypatch):
    async def fake_execute(jid, holder):
        rt.running.pop(jid, None)
    monkeypatch.setattr(rt, "_execute", fake_execute)
    d = rt.host_pause
    d["old.example"] = {"until": time.time() - 10, "delay": 900, "n": 0}
    d["live.example"] = {"until": time.time() + 900, "delay": 900, "n": 1}
    run(rt.tick())
    assert rt.host_pause is d                                  # vlákno (_complete) může zrovna mazat ze stejného slovníku
    assert "old.example" not in d and "live.example" in d


# ---------------------------------------------------------------- 3h) archive_forget_many: slovník podle ID
def test_archive_forget_many_fast_and_correct(rt):
    lines = [f"youtube v{i:010d}" for i in range(40000)] + ["generic shared", "vimeo shared"]
    (rt.data / "archive.txt").write_text("\n".join(lines) + "\n")
    jobs = [{"url": f"https://x/{i}", "info": json.dumps({"id": f"v{i:010d}", "extractor_key": "Youtube"})} for i in range(0, 40000, 10)]
    jobs.append({"url": "https://x/s", "info": json.dumps({"id": "shared", "extractor_key": "Generic"})})
    t0 = time.monotonic()
    n = rt.archive_forget_many(jobs)
    took = time.monotonic() - t0
    assert n == 4001
    rest = (rt.data / "archive.txt").read_text()
    assert "vimeo shared" in rest and "generic shared" not in rest and "youtube v0000000001" in rest
    assert took < 1.5, took                                     # dřív O(řádky × klíče) ≈ 1,6·10⁸ porovnání (několik sekund)


# ---------------------------------------------------------------- 4) aktualizace: čekající K2S úloha restart neblokuje
def test_updater_ignores_waiting_k2s_jobs(rt):
    k = rt.db.add("https://k2s.cc/file/abc123def/x.mp4", status="running", stage="wait")
    st = SimpleNamespace(runner=rt, db=rt.db)
    rt.running = {k: None}
    assert updater._busy(st) == []
    rt.db.update(k, stage="captcha")
    assert updater._busy(st) == []
    rt.db.update(k, stage="download")
    assert updater._busy(st) == [k]
    n = rt.db.add("https://example.com/v", status="running", stage="wait")
    rt.running = {n: None}
    assert updater._busy(st) == [n]                             # jiné než K2S se počítá vždy
    assert updater._busy(SimpleNamespace(runner=SimpleNamespace(running={1: 1}), db=rt.db)) == [1]


# ---------------------------------------------------------------- 5) test yt-dlp: po selhané kopii cookies nezůstane dočasný soubor
def test_ytdlp_test_cleans_temp_cookies_when_copy_fails(data, tmp_path, monkeypatch):
    s = Settings()
    s.update({"selftest_url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "cookies_mode": "file"})
    (data / "cookies.txt").write_text("# Netscape HTTP Cookie File\n")
    m = EngineManager(data, s, DB(data / "t4.db"), notify=lambda key, **kw: None)
    e = m.get("yt-dlp")
    monkeypatch.setattr(e, "bin_path", lambda version=None: "/x/yt-dlp")
    monkeypatch.setattr(m.get("deno"), "bin_path", lambda version=None: None)
    monkeypatch.setattr(m.get("ffmpeg"), "bin_path", lambda version=None: None)
    tmpd = tmp_path / "tmpd"
    tmpd.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmpd))

    def bad_copy(a, b):
        raise OSError("disk plný")
    monkeypatch.setattr(engines_mod.shutil, "copyfile", bad_copy)
    monkeypatch.setattr(engines_mod, "_run", lambda cmd, timeout=60, env=None:
                        (0, "2026.12.12") if "--version" in cmd else (0, json.dumps({"id": "jNQXAC9IVRw"})))
    ok, _ = e.test(None)
    assert ok and list(tmpd.iterdir()) == []


def test_ytdlp_bot_check_says_not_verified(data, monkeypatch):
    s = Settings()
    s.update({"selftest_url": "https://www.youtube.com/watch?v=jNQXAC9IVRw"})
    m = EngineManager(data, s, DB(data / "t5.db"), notify=lambda key, **kw: None)
    e = m.get("yt-dlp")
    monkeypatch.setattr(e, "bin_path", lambda version=None: "/x/yt-dlp")
    monkeypatch.setattr(m.get("deno"), "bin_path", lambda version=None: None)
    monkeypatch.setattr(m.get("ffmpeg"), "bin_path", lambda version=None: None)
    monkeypatch.setattr(engines_mod, "_run", lambda cmd, timeout=60, env=None:
                        (0, "2026.12.12") if "--version" in cmd else (1, "ERROR: Sign in to confirm you're not a bot"))
    ok, msg = e.test(None)
    assert ok and "test videa není možný" in msg and "nebylo funkčně ověřeno" in msg


# ---------------------------------------------------------------- 6) datum vydání ve tvaru z odběrů
def test_info_date_accepts_both_forms():
    assert _info_date({"upload_date": "20261109"}) == "2026-11-09"
    assert _info_date({"upload_date": "2026-11-09"}) == "2026-11-09"
    assert _info_date({"release_date": "2026-01-02"}) == "2026-01-02"
    assert _info_date({"upload_date": "2026-1-2"}) == ""


# ---------------------------------------------------------------- 7) mazání historie a úklid kv
def test_purge_older_ignores_negative_and_invalid_days(rt):
    old = rt.db.add("https://example.com/o", status="done", finished_at=time.time() - 5 * 86400)
    new = rt.db.add("https://example.com/n", status="done", finished_at=time.time())
    assert rt.db.purge_older(-1) == 0 and rt.db.purge_older("abc") == 0 and rt.db.purge_older(None) == 0
    assert rt.db.get(new) and rt.db.get(old)
    assert rt.db.purge_older(2) == 1
    assert rt.db.get(old) is None and rt.db.get(new)


def test_purge_older_drops_summary_flags_of_deleted_playlists(rt):
    gone = rt.db.add("https://example.com/pl1", status="done", kind="playlist", finished_at=time.time() - 10 * 86400)
    kept = rt.db.add("https://example.com/pl2", status="expanded", kind="playlist")
    rt.db.kv_set(f"summary_{gone}", True)
    rt.db.kv_set(f"summary_{kept}", True)
    rt.db.kv_set("summary_other", 1)
    rt.db.purge_older(1)
    assert rt.db.kv_get(f"summary_{gone}") is None and rt.db.kv_get(f"summary_{kept}") is True
    assert rt.db.kv_get("summary_other") == 1


def test_sub_delete_removes_paused_jobs_key(rt, tmp_path):
    sid = rt.db.sub_add("https://example.com/c", str(tmp_path / "o"), kind="channel", title="K")
    rt.db.kv_set(f"sub_paused_jobs:{sid}", [1, 2])
    rt.db.sub_delete(sid)
    assert rt.db.kv_get(f"sub_paused_jobs:{sid}") is None
