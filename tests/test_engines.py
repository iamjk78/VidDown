"""Logika aktualizace s testem a návratem – na falešném enginu bez sítě."""
import json
import sys
from pathlib import Path

import pytest

from viddown.config import Settings
from viddown.db import DB
from viddown.engines import EXE, Engine, EngineManager, Release


class FakeEngine(Engine):
    name = "fake"
    binaries = ("fake",)
    latest = "2.0"
    broken: set = set()
    calls: list = []

    def latest_release(self):
        return Release(self.latest, {})

    def install_release(self, rel, target):
        (target / ("fake" + EXE)).write_text(rel.version)

    def test(self, version):
        v = version or self.current()
        FakeEngine.calls.append(v)
        return (v not in self.broken), ("rozbité" if v in self.broken else "OK")

    def system_version(self):
        return None


@pytest.fixture()
def mgr(data):
    m = EngineManager(data, Settings(), DB(data / "t.db"), notify=lambda key, **kw: notes.append(key))
    m.engines["fake"] = FakeEngine(m.root, m)
    FakeEngine.broken, FakeEngine.calls = set(), []
    notes.clear()
    return m


notes: list = []


def install(m, v):
    e = m.get("fake")
    e.latest = v
    return m.update("fake")


def test_ytdlp_selftest_accepts_youtube_bot_check(data, monkeypatch):
    from viddown import engines
    s = Settings()
    s.update({"selftest_url": "https://www.youtube.com/watch?v=jNQXAC9IVRw"})
    m = EngineManager(data, s, DB(data / "t2.db"), notify=lambda key, **kw: None)
    e = m.get("yt-dlp")
    monkeypatch.setattr(e, "bin_path", lambda version=None: "/x/yt-dlp")
    monkeypatch.setattr(m.get("deno"), "bin_path", lambda version=None: None)
    monkeypatch.setattr(m.get("ffmpeg"), "bin_path", lambda version=None: None)
    out = {"v": (0, "2026.12.12"), "j": (1, "ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies")}
    monkeypatch.setattr(engines, "_run", lambda cmd, timeout=60, env=None: out["v"] if "--version" in cmd else out["j"])
    ok, msg = e.test(None)
    assert ok and "přihlášení" in msg
    out["j"] = (1, "ERROR: [youtube] abc: Video unavailable")        # jiná chyba test dál zamítá
    ok, msg = e.test(None)
    assert not ok and "Video unavailable" in msg


def test_update_switches_when_new_passes(mgr):
    assert install(mgr, "1.0")["status"] == "updated"
    r = install(mgr, "2.0")
    assert r["status"] == "updated" and r["previous"] == "1.0"
    assert mgr.get("fake").current() == "2.0"
    assert install(mgr, "2.0")["status"] == "up-to-date"


def test_new_fails_old_passes_rolls_back(mgr):
    install(mgr, "1.0")
    FakeEngine.broken = {"2.0"}
    r = install(mgr, "2.0")
    assert r["status"] == "rolled-back" and r["version"] == "1.0"
    assert mgr.get("fake").current() == "1.0"
    assert "2.0" not in [v["version"] for v in mgr.get("fake").versions()]  # neúspěšná verze smazána
    assert notes == ["engine_fail"]


def test_both_fail_is_inconclusive(mgr):
    install(mgr, "1.0")
    FakeEngine.broken = {"1.0", "2.0"}
    r = install(mgr, "2.0")
    assert r["status"] == "inconclusive"
    assert mgr.get("fake").current() == "1.0"
    assert notes == ["engine_both_fail"]


def test_prune_and_manual_rollback(mgr):
    mgr.settings.update({"keep_engine_versions": 2})
    for v in ("1.0", "2.0", "3.0"):
        install(mgr, v)
    vs = [v["version"] for v in mgr.get("fake").versions()]
    assert vs == ["3.0", "2.0"]
    assert mgr.rollback("fake") == "2.0"
    assert mgr.get("fake").current() == "2.0"
    with pytest.raises(ValueError):
        mgr.rollback("fake", "9.9")


def test_ytdlp_selftest_uses_uploaded_cookies_like_real_downloads(data, monkeypatch):
    from viddown import engines
    s = Settings()
    s.update({"selftest_url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "cookies_mode": "file"})
    (data / "cookies.txt").write_text("# Netscape HTTP Cookie File\n")
    m = EngineManager(data, s, DB(data / "t3.db"), notify=lambda key, **kw: None)
    e = m.get("yt-dlp")
    monkeypatch.setattr(e, "bin_path", lambda version=None: "/x/yt-dlp")
    monkeypatch.setattr(m.get("deno"), "bin_path", lambda version=None: None)
    monkeypatch.setattr(m.get("ffmpeg"), "bin_path", lambda version=None: None)
    seen = {}

    def fake_run(cmd, timeout=60, env=None):
        if "--version" in cmd:
            return 0, "2026.12.12"
        i = cmd.index("--cookies")
        seen["file"] = cmd[i + 1]
        seen["content"] = open(cmd[i + 1]).read()
        return 0, json.dumps({"id": "jNQXAC9IVRw"})
    monkeypatch.setattr(engines, "_run", fake_run)
    ok, _ = e.test(None)
    assert ok and seen["content"].startswith("# Netscape") and seen["file"] != str(data / "cookies.txt")   # použila se kopie
    assert not Path(seen["file"]).exists()                                                                   # a po testu se smazala
