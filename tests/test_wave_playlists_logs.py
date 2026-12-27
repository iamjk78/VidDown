"""Opravy po revizi: mapa playlistů odběru (nová videa, chyba jednoho playlistu, omezení webu, uvolnění, pauza mezi dotazy),
historie logu (mazání pod zámkem bez zbytečné rotace, čtení bez starých rotovaných souborů), diagnostika odběru a MCP server."""
import io
import json
import logging
import logging.handlers
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from viddown import applogs, diag, mcp_server
from viddown import subscriptions as subs
from viddown.resolvers import ResolveError
from tests.test_subscriptions import YT, entry, rt, run, yt_probe, yt_sub  # noqa: F401 - rt je fixture

# ------------------------------------------------------------ odběry: mapa playlistů


def _age(sid, seconds):
    t, m, full = subs._pl_cache[sid]
    subs._pl_cache[sid] = (t - seconds, m, full)


def test_playlist_of_reloads_for_missing_ids_only_after_min_gap(rt, tmp_path, monkeypatch):
    sid = yt_sub(rt, tmp_path)
    sub = rt.db.sub_get(sid)
    playlists = {"PL1": ("Jedna", ["a"])}
    calls: list = []
    monkeypatch.setattr(subs.ytdlp, "probe", yt_probe([], playlists, calls))
    ctx = rt.ctx()
    pmap, errs = run(subs.playlist_of(sub, ctx, ["a"]))
    assert pmap == {"a": "Jedna"} and errs == [] and subs._pl_cache[sid][2] is True
    playlists["PL1"][1].append("b")
    n = len(calls)
    assert run(subs.playlist_of(sub, ctx, ["b"]))[0].get("b") is None      # hned po načtení: mapa z paměti (odstup)
    assert len(calls) == n
    _age(sid, subs.PLAYLIST_REFRESH_GAP + 1)
    assert run(subs.playlist_of(sub, ctx, ["b"]))[0]["b"] == "Jedna"        # chybí a odstup uplynul: načte se znovu
    assert len(calls) > n
    n = len(calls)
    _age(sid, subs.PLAYLIST_REFRESH_GAP + 1)
    run(subs.playlist_of(sub, ctx, ["a", "b", ""]))                         # všechna jsou v úplné mapě: žádné načítání
    assert len(calls) == n


def test_one_failing_playlist_gives_partial_map_and_earlier_retry(rt, tmp_path, monkeypatch):
    sid = yt_sub(rt, tmp_path)
    videos = [entry("a", "2026-11-09"), entry("b", "2026-11-08")]
    playlists = {"PLok": ("Dobrý", ["a"]), "PLbad": ("Vadný", ["b"])}
    calls: list = []
    good = yt_probe(videos, playlists, calls)

    async def probe(url, ctx, timeout=300, playlist_end=None):
        if url.endswith("PLbad"):
            calls.append(url)
            raise ResolveError("Video unavailable", "other")
        return await good(url, ctx, timeout, playlist_end)
    monkeypatch.setattr(subs.ytdlp, "probe", probe)
    r = run(subs.check(rt, sid))
    assert r == {"queued": 2, "pending": 0}                                 # chyba jednoho playlistu neshodí kontrolu
    dirs = {j["url"].rsplit("/", 1)[1]: j["target_dir"] for j in rt.db.query("select * from jobs")}
    base = tmp_path / "odber"
    assert dirs == {"a": str(base / "Dobrý"), "b": str(base)}
    t, m, full = subs._pl_cache[sid]
    assert full is False and m == {"a": "Dobrý"}                           # částečná mapa se netváří jako úplná
    sub = rt.db.sub_get(sid)
    n = len(calls)
    run(subs.playlist_of(sub, rt.ctx(), ["a"]))                             # před odstupem se nenačítá ani částečná
    assert len(calls) == n
    _age(sid, subs.PLAYLIST_REFRESH_GAP + 1)                                # částečná se zkusí dřív než za 12 h, i když nic nechybí
    run(subs.playlist_of(sub, rt.ctx(), ["a"]))
    assert len(calls) > n


def test_partial_map_keeps_older_entries_of_failed_playlist(rt, tmp_path, monkeypatch):
    sid = yt_sub(rt, tmp_path)
    sub = rt.db.sub_get(sid)
    playlists = {"PL1": ("Jedna", ["a"]), "PL2": ("Dva", ["b"])}
    monkeypatch.setattr(subs.ytdlp, "probe", yt_probe([], playlists, []))
    run(subs.playlist_of(sub, rt.ctx(), ["a"]))
    good = yt_probe([], playlists, [])

    async def probe(url, ctx, timeout=300, playlist_end=None):
        if url.endswith("PL2"):
            raise ResolveError("chyba", "other")
        return await good(url, ctx, timeout, playlist_end)
    monkeypatch.setattr(subs.ytdlp, "probe", probe)
    _age(sid, subs.PLAYLIST_MAP_TTL + 1)
    pmap, errs = run(subs.playlist_of(sub, rt.ctx(), ["a"]))
    assert pmap == {"a": "Jedna", "b": "Dva"} and errs and subs._pl_cache[sid][2] is False


def test_rate_limit_on_single_playlist_notes_host_and_stops(rt, tmp_path, monkeypatch):
    sid = yt_sub(rt, tmp_path)
    videos = [entry("a", "2026-11-09")]
    playlists = {"PL1": ("Jedna", ["a"]), "PL2": ("Dva", []), "PL3": ("Tři", [])}
    calls: list = []
    good = yt_probe(videos, playlists, calls)

    async def probe(url, ctx, timeout=300, playlist_end=None):
        if url.endswith("PL3"):                                             # nejstarší = první dotaz
            calls.append(url)
            raise ResolveError("HTTP Error 429: Too Many Requests", "other")
        return await good(url, ctx, timeout, playlist_end)
    monkeypatch.setattr(subs.ytdlp, "probe", probe)
    noted = []
    monkeypatch.setattr(rt, "note_host_limit", lambda url, msg: noted.append((url, msg)))
    assert run(subs.check(rt, sid))["queued"] == 1
    assert noted and noted[0][0] == YT and "429" in noted[0][1]
    assert not [c for c in calls if c.endswith("PL2") or c.endswith("PL1")]  # po omezení se další playlisty nezkoušejí
    assert subs._pl_cache[sid][2] is False


def test_rate_limit_on_playlist_list_notes_host(rt, tmp_path, monkeypatch):
    sid = yt_sub(rt, tmp_path)
    good = yt_probe([entry("a", "2026-11-09")], {}, [])

    async def probe(url, ctx, timeout=300, playlist_end=None):
        if url.endswith("/playlists"):
            raise ResolveError("The current session has been rate-limited by YouTube", "other")
        return await good(url, ctx, timeout, playlist_end)
    monkeypatch.setattr(subs.ytdlp, "probe", probe)
    noted = []
    monkeypatch.setattr(rt, "note_host_limit", lambda url, msg: noted.append(url))
    assert "error" in run(subs.check(rt, sid))
    assert noted == [YT] and sid not in subs._pl_cache                      # mapa se po chybě neuloží
    assert not rt.db.query("select 1 from jobs")


def test_failed_reload_keeps_previous_cache_untouched(rt, tmp_path, monkeypatch):
    sid = yt_sub(rt, tmp_path)
    sub = rt.db.sub_get(sid)
    monkeypatch.setattr(subs.ytdlp, "probe", yt_probe([], {"PL1": ("Jedna", ["a"])}, []))
    run(subs.playlist_of(sub, rt.ctx(), ["a"]))
    _age(sid, subs.PLAYLIST_MAP_TTL + 1)
    before = subs._pl_cache[sid]

    async def boom(url, ctx, timeout=300, playlist_end=None):
        raise ResolveError("nejde", "other")
    monkeypatch.setattr(subs.ytdlp, "probe", boom)
    try:
        run(subs.playlist_of(sub, rt.ctx(), ["a"]))
        raise AssertionError("chyba seznamu playlistů se má předat")
    except ResolveError:
        pass
    assert subs._pl_cache[sid] == before


def test_forget_cache_and_by_playlist_off_releases_entry(rt, tmp_path, monkeypatch):
    sid = yt_sub(rt, tmp_path)
    monkeypatch.setattr(subs.ytdlp, "probe", yt_probe([entry("a", "2026-11-09")], {"PL1": ("X", ["a"])}, []))
    run(subs.check(rt, sid))
    assert sid in subs._pl_cache
    subs.forget_playlist_cache(sid)
    assert sid not in subs._pl_cache
    subs.forget_playlist_cache(sid)                                         # opakovaně bez chyby
    subs._pl_cache[sid] = (time.time(), {"a": "X"}, True)
    rt.db.sub_update(sid, by_playlist=0)
    run(subs.check(rt, sid))
    assert sid not in subs._pl_cache                                        # vypnuté třídění: mapa se uvolní


def test_pause_between_playlist_queries(rt, tmp_path, monkeypatch):
    sid = yt_sub(rt, tmp_path)
    monkeypatch.setattr(subs, "PLAYLIST_QUERY_GAP", 0.05)
    stamps = []
    good = yt_probe([], {"P1": ("1", []), "P2": ("2", []), "P3": ("3", [])}, [])

    async def probe(url, ctx, timeout=300, playlist_end=None):
        if "list=" in url:
            stamps.append(time.monotonic())
        return await good(url, ctx, timeout, playlist_end)
    monkeypatch.setattr(subs.ytdlp, "probe", probe)
    run(subs.channel_playlist_map(rt.db.sub_get(sid), rt.ctx()))
    assert len(stamps) == 3
    assert all(b - a >= 0.045 for a, b in zip(stamps, stamps[1:]))
    assert subs.PLAYLIST_QUERY_GAP > 0 and subs.MAX_CHANNEL_PLAYLISTS <= 60


# ------------------------------------------------------------ historie logu


def stamp(hours_ago: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - hours_ago * 3600)) + ",123"


def _root_handler(h):
    lg = logging.getLogger()
    lg.addHandler(h)
    old = lg.level
    lg.setLevel(logging.INFO)
    return lg, old


def test_clear_resets_rotating_handler_position_no_needless_rollover(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    p = d / "viddown.log"
    old = "".join(f"{stamp(50)} INFO a: {'x' * 80}\n" for _ in range(22))       # ~2,3 kB starých záznamů
    p.write_text(old + f"{stamp(1)} INFO a: nová\n", encoding="utf-8")
    h = logging.handlers.RotatingFileHandler(p, maxBytes=2600, backupCount=3, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    lg, lvl = _root_handler(h)
    try:
        applogs.clear(tmp_path, 24)
        logging.getLogger("viddown.t").info("po smazání " + "y" * 300)
        h.flush()
    finally:
        lg.removeHandler(h)
        lg.setLevel(lvl)
        h.close()
    assert not (d / "viddown.log.1").exists()                                     # žádná zbytečná rotace
    text = p.read_text(encoding="utf-8")
    assert "nová" in text and "po smazání" in text and "x" * 80 not in text


def test_clear_holds_handler_locks_while_listing_and_rewriting(tmp_path, monkeypatch):
    d = tmp_path / "logs"
    d.mkdir()
    (d / "viddown.log.1").write_text(f"{stamp(50)} INFO a: stará\n{stamp(2)} INFO a: rotovaná\n", encoding="utf-8")
    p = d / "viddown.log"
    p.write_text(f"{stamp(1)} INFO a: živá\n", encoding="utf-8")
    h = logging.FileHandler(p, encoding="utf-8")
    lg, lvl = _root_handler(h)
    seen = []
    real_files, real_entries = applogs.log_files, applogs._entries

    def files(data):
        seen.append(("files", h.lock._is_owned()))
        return real_files(data)

    def entries(fs):
        seen.append((fs[0].name, h.lock._is_owned()))
        return real_entries(fs)
    monkeypatch.setattr(applogs, "log_files", files)
    monkeypatch.setattr(applogs, "_entries", entries)
    try:
        res = applogs.clear(tmp_path, 24)
    finally:
        lg.removeHandler(h)
        lg.setLevel(lvl)
        h.close()
    assert res == {"removed": 1, "kept": 2}
    assert seen == [("files", True), ("viddown.log.1", True), ("viddown.log", True)]   # i seznam a rotovaný soubor pod zámkem
    assert not h.lock._is_owned()


def test_clear_streams_to_temp_rotated_replaced_live_in_place(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    rot = d / "viddown.log.1"
    rot.write_text(f"{stamp(50)} INFO a: stará\n{stamp(2)} INFO a: ponechaná\n", encoding="utf-8")
    p = d / "viddown.log"
    p.write_text(f"{stamp(40)} INFO a: pryč\n{stamp(1)} INFO a: živá\nTraceback\n", encoding="utf-8")
    ino = p.stat().st_ino
    assert applogs.clear(tmp_path, 24) == {"removed": 2, "kept": 2}
    assert p.stat().st_ino == ino                                                 # živý soubor přepsán na místě
    assert rot.read_text(encoding="utf-8").endswith("ponechaná\n") and "stará" not in rot.read_text(encoding="utf-8")
    assert p.read_text(encoding="utf-8").endswith("živá\nTraceback\n")
    assert not list(d.glob("*.tmp"))                                              # dočasné soubory nezůstanou


def test_read_skips_rotated_files_older_than_window(tmp_path, monkeypatch):
    d = tmp_path / "logs"
    d.mkdir()
    old = d / "viddown.log.2"
    old.write_text(f"{stamp(100)} INFO a: velmi stará\n", encoding="utf-8")
    rot = d / "viddown.log.1"
    rot.write_text(f"{stamp(30)} INFO a: stará\n{stamp(3)} INFO a: rotovaná\n", encoding="utf-8")
    (d / "viddown.log").write_text(f"{stamp(1)} INFO a: živá\n", encoding="utf-8")
    t = time.time() - 99 * 3600
    os.utime(old, (t, t))
    os.utime(d / "viddown.log", (t, t))                                           # živý se čte vždy, i se starým časem změny
    opened = []
    real_entries = applogs._entries
    monkeypatch.setattr(applogs, "_entries", lambda fs: (opened.extend(f.name for f in fs), real_entries(fs))[1])
    r = applogs.read(tmp_path, hours=24)
    assert opened == ["viddown.log.1", "viddown.log"]                             # starý rotovaný soubor se vůbec nečte
    assert [e["text"].split(": ", 1)[1].strip() for e in r["entries"]] == ["rotovaná", "živá"]
    assert r["files"] == 3 and r["oldest"] is not None and r["oldest"] < time.time() - 99 * 3600   # přehled dál ze všech souborů
    assert applogs.read(tmp_path, hours=0)["matched"] == 4


# ------------------------------------------------------------ diagnostika odběru


def test_diag_subscription_redacts_url_and_reads_cache_info(rt, tmp_path):
    sid = rt.db.sub_add("https://user:heslo@example.com/c?list=PL1&token=tajne123", str(tmp_path / "o"), kind="channel", title="K")
    S = SimpleNamespace(db=rt.db, settings=rt.settings)
    out = diag.subscription(S, sid)
    text = json.dumps(out, ensure_ascii=False)
    assert "heslo" not in text and "tajne123" not in text
    assert out["subscription"]["url"] == "https://user:***@example.com/c?list=PL1&token=***"
    assert out["playlist_map"] is None
    subs._pl_cache[sid] = (time.time() - 10, {"a": "X", "b": "Y"}, False)
    pm = diag.subscription(S, sid)["playlist_map"]
    assert pm["videos"] == 2 and pm["complete"] is False and pm["age_s"] >= 9
    assert subs._pl_cache[sid][1] == {"a": "X", "b": "Y"}                        # diagnostika mapu jen čte


# ------------------------------------------------------------ MCP server


def test_mcp_params_of_wrong_type_return_invalid_params():
    api = mcp_server.Api("http://127.0.0.1:9", "x", client=SimpleNamespace())
    for method in ("initialize", "tools/call", "tools/list", "ping"):
        for params in ([1, 2], "text", 5, True):
            r = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, api)
            assert r["error"]["code"] == -32602, (method, params)
    r = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": ["viddown_status"]}}, api)
    assert r["error"]["code"] == -32602                                             # jméno, které není text, server neshodí
    assert mcp_server.handle({"jsonrpc": "2.0", "id": 3, "method": "ping"}, api)["result"] == {}


def test_mcp_initialize_negotiates_supported_protocol():
    api = mcp_server.Api("http://127.0.0.1:9", "x", client=SimpleNamespace())

    def init(v):
        params = {} if v is None else {"protocolVersion": v}
        return mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}, api)["result"]["protocolVersion"]
    for v in mcp_server.SUPPORTED_PROTOCOLS:
        assert init(v) == v
    assert init("2099-01-01") == mcp_server.PROTOCOL and init(None) == mcp_server.PROTOCOL and init(["x"]) == mcp_server.PROTOCOL
    assert mcp_server.PROTOCOL in mcp_server.SUPPORTED_PROTOCOLS


def test_mcp_main_writes_czech_even_with_ansi_console(monkeypatch):
    monkeypatch.setenv("VIDDOWN_TOKEN", "vdr_x")
    line = json.dumps({"jsonrpc": "2.0", "id": "č", "method": "tools/list"}, ensure_ascii=False) + "\n"
    stdin = io.TextIOWrapper(io.BytesIO(line.encode("utf-8")), encoding="ascii")
    raw = io.BytesIO()
    stdout = io.TextIOWrapper(raw, encoding="ascii")
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    assert mcp_server.main() == 0
    stdout.flush()
    out = json.loads(raw.getvalue().decode("utf-8"))
    assert out["id"] == "č" and any("Úlohy" in t["description"] for t in out["result"]["tools"])
