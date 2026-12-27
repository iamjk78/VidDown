"""Opravy API/serveru po hloubkové revizi (logy, odběry, historie, import a meze nastavení, hlavičky, prohlížeč složek,
ukázkové heslo, sdílený snímek stavu pro proud událostí)."""
import asyncio
import io
import json
import logging
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from viddown import config, subscriptions
from viddown.server import create_app
from tests.test_api import State

H = {"host": "127.0.0.1:8765"}


@pytest.fixture()
def rt(data, tmp_path, monkeypatch):
    monkeypatch.setenv("VIDDOWN_ALLOW_NO_PASSWORD", "1")
    st = State(data)
    st.settings.update({"download_dir": str(tmp_path / "dl"), "engine_auto_update": False})
    (tmp_path / "dl").mkdir(exist_ok=True)
    app = create_app(st)
    return TestClient(app, headers=H), st, app


# 1) logy: neplatné tělo
def test_logs_clear_invalid_body_is_400(rt):
    c, _, _ = rt
    for raw in (b"not json", b"\xff\xfe", b""):
        r = c.post("/api/logs/clear", content=raw, headers={"content-type": "application/json"})
        assert r.status_code == 400, raw


# 2a) změna složky odběru zachová podsložky playlistů
def test_sub_folder_change_keeps_playlist_subfolders(rt, tmp_path):
    c, st, _ = rt
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    sid = st.db.sub_add("https://www.youtube.com/@x", str(old), kind="channel", title="X")
    a = st.db.add("https://www.youtube.com/watch?v=aaaaaaaaaaa", status="queued", sub_id=sid, target_dir=str(old / "Playlist A"))
    b = st.db.add("https://www.youtube.com/watch?v=bbbbbbbbbbb", status="queued", sub_id=sid, target_dir=str(old))
    o = st.db.add("https://www.youtube.com/watch?v=ccccccccccc", status="queued", sub_id=sid, target_dir="/jinde/uplne")
    d = st.db.add("https://www.youtube.com/watch?v=ddddddddddd", status="done", sub_id=sid, target_dir=str(old / "Playlist A"))
    assert c.put(f"/api/subscriptions/{sid}", json={"folder": str(new)}).status_code == 200
    assert st.db.get(a)["target_dir"] == str(new / "Playlist A")
    assert st.db.get(b)["target_dir"] == str(new)
    assert st.db.get(o)["target_dir"] == str(new)                     # bez shody předpony: nová složka jako dřív
    assert st.db.get(d)["target_dir"] == str(old / "Playlist A")       # hotové se nemění


# 2b) dvojklik zapnout/vypnout: pozastavení videí neběží souběžně a odpovídá poslední hodnotě v DB
def test_sub_enable_toggle_is_serialized(rt, tmp_path, monkeypatch):
    _, st, app = rt
    sid = st.db.sub_add("https://www.youtube.com/@x", str(tmp_path / "dl"), kind="channel", title="X")
    calls, active, peak = [], [0], [0]
    lock = threading.Lock()

    def slow_pause(s, paused):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.2)
        calls.append(paused)
        with lock:
            active[0] -= 1
        return 0
    monkeypatch.setattr(st.runner, "pause_subscription_jobs", slow_pause)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as ac:
            return await asyncio.gather(ac.put(f"/api/subscriptions/{sid}", json={"enabled": False}),
                                        ac.put(f"/api/subscriptions/{sid}", json={"enabled": True}))
    rs = asyncio.run(go())
    assert all(r.status_code == 200 for r in rs)
    assert peak[0] == 1
    final_on = bool(st.db.sub_get(sid)["enabled"])
    assert calls and calls[-1] == (not final_on)


# 2c) smazání odběru a vypnutí „po playlistech“ zapomene cache playlistů
def test_forget_playlist_cache_called(rt, tmp_path, monkeypatch):
    c, st, _ = rt
    seen = []
    monkeypatch.setattr(subscriptions, "forget_playlist_cache", lambda sid: seen.append(sid), raising=False)
    sid = st.db.sub_add("https://www.youtube.com/@x", str(tmp_path / "dl"), kind="channel", title="X", by_playlist=1)
    assert c.put(f"/api/subscriptions/{sid}", json={"by_playlist": False}).status_code == 200
    assert seen == [sid]
    assert c.delete(f"/api/subscriptions/{sid}").status_code == 200
    assert seen == [sid, sid]


# 3) vyřazení z archivu jen pro zobrazený odběr
def test_history_forget_archive_with_view_only_that_sub(rt, data, tmp_path):
    c, st, _ = rt
    sid = st.db.sub_add("https://www.youtube.com/@x", str(tmp_path / "dl"), kind="channel", title="X")
    st.db.add("https://www.youtube.com/watch?v=aaaaaaaaaaa", status="done", sub_id=sid)
    other = st.db.add("https://www.youtube.com/watch?v=bbbbbbbbbbb", status="done")
    (data / "archive.txt").write_text("youtube aaaaaaaaaaa\nyoutube bbbbbbbbbbb\n", encoding="utf-8")
    r = c.request("DELETE", "/api/history", json={"forget_archive": True, "view": sid})
    assert r.status_code == 200 and r.json()["archive_removed"] == 1
    assert "bbbbbbbbbbb" in (data / "archive.txt").read_text(encoding="utf-8")
    assert st.db.get(other) is not None


# 4) import nastavení nepřebírá uživatele bota, weby pro cookies ani cesty
def test_import_skips_bot_users_cookie_hosts_and_paths(rt, tmp_path):
    c, st, _ = rt
    before = st.settings.all()
    evil = tmp_path / "evil"
    evil.mkdir()
    body = {"telegram_user_ids": "666", "cookies_always_hosts": "evil.example", "download_dir": str(evil),
            "temp_dir": str(evil), "auto_backup_dir": str(evil), "catalog_thumbs_dir": str(evil), "language": "en"}
    r = c.post("/api/settings/import", files={"file": ("s.json", io.BytesIO(json.dumps(body).encode()), "application/json")})
    assert r.status_code == 200
    after = st.settings.all()
    assert after["language"] == "en"
    for k in ("telegram_user_ids", "cookies_always_hosts", "download_dir", "temp_dir", "auto_backup_dir", "catalog_thumbs_dir"):
        assert after[k] == before[k], k


# 5) meze nastavení
def test_settings_ranges(rt):
    c, st, _ = rt
    for k, v in (("history_days", -1), ("history_days", 4000), ("min_free_gb", -0.5), ("auto_retry_attempts", 21),
                 ("auto_retry_attempts", -1), ("sleep_min", -1), ("sleep_max", 3601)):
        assert c.put("/api/settings", json={k: v}).status_code == 400, (k, v)
    assert c.put("/api/settings", json={"sleep_min": 20, "sleep_max": 10}).status_code == 400
    v = c.put("/api/settings", json={"sleep_max": 2}).json()["values"]               # GUI ukládá po jednom poli: min se dorovná
    assert (v["sleep_min"], v["sleep_max"]) == (2, 2)
    v = c.put("/api/settings", json={"sleep_min": 30}).json()["values"]
    assert (v["sleep_min"], v["sleep_max"]) == (30, 30)
    assert c.put("/api/settings", json={"sleep_min": 0, "sleep_max": 0, "history_days": 30, "min_free_gb": 0}).status_code == 200
    s = config.Settings()
    with pytest.raises(ValueError):
        s.update({"history_days": -5})
    s.path.write_text(json.dumps({"history_days": -5}), encoding="utf-8")              # ruční úprava souboru: při čtení oříznuto
    assert s.get("history_days") == 0


# 6) bezpečnostní hlavičky
def test_security_headers(rt, data, tmp_path):
    c, st, _ = rt
    for path in ("/", "/static/app.js", "/api/state", "/api/session"):
        r = c.get(path)
        assert r.status_code == 200, path
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert "default-src" not in c.get("/").headers["content-security-policy"]
    bad = TestClient(c.app).get("/api/state", headers={"host": "evil.example.com"})
    assert bad.status_code == 400 and bad.headers["x-frame-options"] == "DENY"
    f = tmp_path / "dl" / "v.mp4"
    f.write_bytes(b"\0" * 100)
    jid = st.db.add("https://a/v", status="done", filepath=str(f), filesize=100)
    r = c.get(f"/api/stream/{jid}", headers={"range": "bytes=0-9"})
    assert r.status_code in (200, 206) and r.headers["x-frame-options"] == "DENY"


# 7) prohlížeč složek nesahá do datové složky aplikace
def test_fs_ops_refuse_data_dir(rt, data):
    c, st, _ = rt
    (data / "engines").mkdir(exist_ok=True)
    assert c.post("/api/fs/mkdir", json={"path": str(data), "name": "x"}).status_code == 400
    assert c.post("/api/fs/mkdir", json={"path": str(data / "engines"), "name": "x"}).status_code == 400
    assert not (data / "x").exists() and not (data / "engines" / "x").exists()
    assert c.post("/api/fs/rename", json={"path": str(data / "engines"), "name": "jinak"}).status_code == 400
    assert (data / "engines").is_dir()
    ok = c.post("/api/fs/mkdir", json={"path": st.settings.get("download_dir"), "name": "nova"})
    assert ok.status_code == 200


# 8) ukázkové heslo z README/compose
def test_placeholder_password_rejected(data, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("VIDDOWN_PASSWORD", "ZMENTE-TOTO-HESLO")
    monkeypatch.setattr(config, "_placeholder_warned", False)
    st = State(data)
    with caplog.at_level(logging.WARNING):
        c = TestClient(create_app(st), headers=H)
    assert any("ukázkové heslo" in r.getMessage() for r in caplog.records)
    assert st.secrets.has_password() is True                                   # GUI zůstane zamčené
    assert c.post("/api/login", json={"password": "ZMENTE-TOTO-HESLO"}).status_code == 401
    assert c.get("/api/state").status_code == 401
    monkeypatch.setenv("VIDDOWN_PASSWORD", "vlastni-heslo")
    assert c.post("/api/login", json={"password": "vlastni-heslo"}).status_code == 200


# 9) proud událostí: JSON a otisk jednou za snímek pro všechny klienty
def test_events_payload_computed_once_per_snapshot(rt, monkeypatch):
    c, st, app = rt
    import viddown.server as srv
    n = [0]
    real = srv.hashlib.md5

    def counting(*a, **kw):
        n[0] += 1
        return real(*a, **kw)
    monkeypatch.setattr(srv.hashlib, "md5", counting)

    route = next(r for r in app.routes if getattr(r, "path", "") == "/api/events")

    class Req:                                                                # klient, který se neodpojí
        cookies: dict = {}

        async def is_disconnected(self):
            return False

    async def go():
        outs = []
        for _ in range(3):
            resp = await route.endpoint(Req())
            chunk = await anext(resp.body_iterator)
            await resp.body_iterator.aclose()
            assert chunk.startswith("data: ")
            outs.append(json.loads(chunk[6:]))
        return outs
    outs = asyncio.run(go())
    st.stopping = True
    assert all("queue" in o and "stats" in o for o in outs)                    # tvar zprávy beze změny
    assert n[0] == 1
