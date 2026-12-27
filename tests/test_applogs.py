"""Menu Logy: čtení s filtrem stáří a úrovně, víceřádkové záznamy, mazání starších, export (API i modul)."""
import logging
import time

import pytest
from fastapi.testclient import TestClient

from viddown import applogs
from viddown.server import create_app


def stamp(hours_ago: float) -> str:
    t = time.time() - hours_ago * 3600
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + ",123"


@pytest.fixture()
def logdir(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    (d / "viddown.log.1").write_text(f"{stamp(100)} INFO viddown.x: velmi stará\n{stamp(30)} WARNING viddown.x: stará\n", encoding="utf-8")
    (d / "viddown.log").write_text(
        f"{stamp(5)} INFO viddown.x: před pěti hodinami\n"
        f"{stamp(2)} ERROR viddown.runner: chyba K2S\nTraceback (most recent call last):\n  File \"x\", line 1\nValueError: boom\n"
        f"{stamp(0.1)} INFO viddown.x: nedávno\n", encoding="utf-8")
    return tmp_path


def test_read_filters_by_age_level_and_text(logdir):
    r = applogs.read(logdir, hours=24)
    assert [e["text"].split(": ", 1)[1].split("\n")[0] for e in r["entries"]] == ["před pěti hodinami", "chyba K2S", "nedávno"]
    assert "Traceback" in r["entries"][1]["text"] and r["entries"][1]["level"] == "ERROR"      # traceback patří k záznamu
    assert applogs.read(logdir, hours=1)["matched"] == 1
    assert applogs.read(logdir, hours=0)["matched"] == 5                                           # 0 = vše, i z rotovaného souboru
    assert applogs.read(logdir, hours=0, level="WARNING")["matched"] == 2
    assert applogs.read(logdir, hours=0, q="BOOM")["matched"] == 1                                 # hledání bez ohledu na velikost písmen
    assert applogs.read(logdir, hours=0, limit=2)["shown"] == 2 and applogs.read(logdir, hours=0, limit=2)["matched"] == 5


def test_clear_removes_old_entries_and_keeps_multiline_together(logdir):
    res = applogs.clear(logdir, 24)
    assert res == {"removed": 2, "kept": 3}
    assert applogs.read(logdir, hours=0)["matched"] == 3
    assert not (logdir / "logs" / "viddown.log.1").exists()                                        # rotovaný soubor bez záznamů se smaže
    res = applogs.clear(logdir, 3)
    assert res["removed"] == 1 and "chyba K2S" in (logdir / "logs" / "viddown.log").read_text(encoding="utf-8")
    assert "ValueError: boom" in (logdir / "logs" / "viddown.log").read_text(encoding="utf-8")
    assert applogs.clear(logdir, 0)["kept"] == 0
    assert (logdir / "logs" / "viddown.log").read_text(encoding="utf-8") == ""


def test_clear_keeps_writes_of_running_logger(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    p = d / "viddown.log"
    p.write_text(f"{stamp(50)} INFO a: stará\n{stamp(1)} INFO a: nová\n", encoding="utf-8")
    h = logging.FileHandler(p, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    lg = logging.getLogger()
    lg.addHandler(h)
    old = lg.level
    lg.setLevel(logging.INFO)
    try:
        applogs.clear(tmp_path, 24)
        logging.getLogger("viddown.t").info("po smazání")
        h.flush()
    finally:
        lg.removeHandler(h)
        lg.setLevel(old)
        h.close()
    text = p.read_text(encoding="utf-8")
    assert "stará" not in text and "nová" in text and "po smazání" in text
    assert text.count("\n") == 2 and "\x00" not in text                                           # žádné díry po zkrácení


def test_api_get_export_clear(logdir, monkeypatch):
    monkeypatch.setenv("VIDDOWN_ALLOW_NO_PASSWORD", "1")
    from tests.test_subscriptions import FakeEngines, State
    from viddown import runner as runner_mod
    from viddown.config import Settings
    from viddown.db import DB
    s = Settings()
    s.update({"download_dir": str(logdir / "dl"), "engine_auto_update": False})
    rt = runner_mod.Runner(DB(logdir / "t.db"), s, FakeEngines(), logdir)
    c = TestClient(create_app(State(rt, logdir)))
    r = c.get("/api/logs").json()                                                                  # výchozí: 24 hodin
    assert r["matched"] == 3 and r["files"] == 2
    assert c.get("/api/logs?hours=abc").status_code == 400 and c.get("/api/logs?level=NOPE").status_code == 400
    ex = c.get("/api/logs/export?hours=0")
    assert ex.status_code == 200 and "attachment" in ex.headers["content-disposition"] and ex.headers["content-disposition"].endswith('.txt"')
    assert "velmi stará" in ex.text and "ValueError: boom" in ex.text
    assert "velmi stará" not in c.get("/api/logs/export?hours=24").text
    assert c.post("/api/logs/clear", json={"older_than_hours": "x"}).status_code == 400
    assert c.post("/api/logs/clear", json={"older_than_hours": -1}).status_code == 400
    assert c.post("/api/logs/clear", json={"older_than_hours": 24}).json()["removed"] == 2
