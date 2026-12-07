"""API menu OCR (server_ocr.py): cesty /api/ocr/…, validace, 400/404, cesty k obrázkům, příznak active u pravidel."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from viddown import ocr, ocrjobs, ocrlearn, server_ocr
from viddown.config import Settings
from viddown.db import DB


def _insert_job(db: DB, **fields) -> int:
    cols = {"source_kind": "catalog", "source_ref": "1", "state": "done", "created_at": time.time()}
    cols.update(fields)
    names = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    with db.conn() as c:
        return c.execute(f"insert into ocr_jobs ({names}) values ({marks})", tuple(cols.values())).lastrowid


def _insert_rule(db: DB, src: str, dst: str, hits: int, enabled: int = 1, ctx: str = "word") -> int:
    with db.conn() as c:
        return c.execute("insert into ocr_rules (src, dst, ctx, hits, enabled, created_at, updated_at) "
                         "values (?, ?, ?, ?, ?, ?, ?)",
                         (src, dst, ctx, hits, enabled, time.time(), time.time())).lastrowid


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = DB(tmp_path / "viddown.db")
    S = SimpleNamespace(db=db, data=tmp_path, settings=Settings(tmp_path / "settings.json"))
    app = FastAPI()
    server_ocr.register(app, S)

    monkeypatch.setattr(ocr, "binary", lambda: "/usr/bin/tesseract")
    monkeypatch.setattr(ocr, "langs", lambda exe: "ces+eng")

    calls: dict = {}
    relearned = threading.Event()
    gate = threading.Event()

    def fake_enqueue(st, items):
        calls["enqueue"] = items
        return {"added": len(items), "skipped": 0, "errors": []}

    def fake_history(db_, states, q, limit, offset):
        calls["history"] = (states, q, limit, offset)
        return {"total": 1, "items": [dict(r) for r in db_.query("select * from ocr_jobs where state in (%s)"
                                                                 % ",".join("?" for _ in states), tuple(states))]}

    def fake_cancel(db_, job_id):
        calls["cancel"] = job_id
        return db_.query("select state from ocr_jobs where id=?", (job_id,))[0]["state"] == "queued"

    def fake_retry(st, job_id):
        calls["retry"] = job_id
        return db.query("select state from ocr_jobs where id=?", (job_id,))[0]["state"] == "failed"

    def fake_delete(st, ids):
        calls["delete"] = ids
        return len(ids)

    def fake_relearn(st, job_id):
        calls["relearn"] = job_id
        calls["relearn_count"] = calls.get("relearn_count", 0) + 1
        relearned.set()
        gate.wait(5)                                  # test může běh podržet, aby byl „rozběhnutý“
        return None

    def fake_record(db_, job_id, after, settings=None):
        calls["record"] = (job_id, after)
        if after == "bad":
            raise ValueError("Opravený text je prázdný.")
        return {"rules_new": 2, "rules_hit": 1}

    monkeypatch.setattr(ocrjobs, "enqueue", fake_enqueue)
    monkeypatch.setattr(ocrjobs, "current", lambda st: {"picture": None, "text": "", "confidence": None})
    monkeypatch.setattr(ocrjobs, "queue_list", lambda db_: [{"id": 9, "state": "queued"}])
    monkeypatch.setattr(ocrjobs, "history", fake_history)
    monkeypatch.setattr(ocrjobs, "cancel", fake_cancel)
    monkeypatch.setattr(ocrjobs, "retry", fake_retry)
    monkeypatch.setattr(ocrjobs, "delete", fake_delete)
    monkeypatch.setattr(ocrjobs, "relearn", fake_relearn)
    monkeypatch.setattr(ocrjobs, "job_out", lambda row: {**row, "picture_url":
                                                         f"/api/ocr/picture/{row['id']}" if row.get("picture") else None})
    monkeypatch.setattr(ocrlearn, "record_correction", fake_record)

    yield SimpleNamespace(client=TestClient(app), S=S, db=db, data=tmp_path, calls=calls,
                          relearned=relearned, gate=gate)
    gate.set()                                        # neuvolněné doučení by visělo v pozadí


# --- stav a fronta ----------------------------------------------------------------------------
def test_state_counts_and_availability(env):
    _insert_job(env.db, state="queued")
    _insert_job(env.db, state="done")
    _insert_job(env.db, state="done")
    _insert_job(env.db, state="failed")
    r = env.client.get("/api/ocr/state")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True
    assert body["available"] is True
    assert body["langs"] == "ces+eng"
    assert body["current"] == {"picture": None, "text": "", "confidence": None}
    assert body["queued"] == [{"id": 9, "state": "queued"}]
    assert body["counts"] == {"queued": 1, "running": 0, "done": 2, "failed": 1, "cancelled": 0}


def test_state_without_tesseract(env, monkeypatch):
    monkeypatch.setattr(ocr, "binary", lambda: None)
    monkeypatch.setattr(ocr, "langs", lambda exe: pytest.fail("langs se nemá volat bez tesseractu"))
    body = env.client.get("/api/ocr/state").json()
    assert body["available"] is False
    assert body["langs"] is None


# --- přidání do fronty -------------------------------------------------------------------------
def test_jobs_add_passes_items(env):
    items = [{"kind": "catalog", "ref": 5}, {"kind": "catalog", "ref": "7"}]
    r = env.client.post("/api/ocr/jobs", json={"items": items})
    assert r.status_code == 200
    assert r.json() == {"added": 2, "skipped": 0, "errors": []}
    assert env.calls["enqueue"] == items


def test_jobs_add_rejects_file_kind(env):
    items = [{"kind": "catalog", "ref": 5}, {"kind": "file", "ref": "/etc/passwd"}]
    r = env.client.post("/api/ocr/jobs", json={"items": items})
    assert r.status_code == 400
    assert r.json()["detail"] == "Zdroj typu soubor nelze přidat přes API."
    assert "enqueue" not in env.calls


def test_jobs_add_accepts_500_items(env):
    items = [{"kind": "catalog", "ref": i} for i in range(1, 501)]
    r = env.client.post("/api/ocr/jobs", json={"items": items})
    assert r.status_code == 200
    assert r.json()["added"] == 500


def test_jobs_add_value_error_is_400(env, monkeypatch):
    def bad(st, items):
        raise ValueError("Neznámý zdroj.")
    monkeypatch.setattr(ocrjobs, "enqueue", bad)
    r = env.client.post("/api/ocr/jobs", json={"items": [{"kind": "xxx", "ref": 1}]})
    assert r.status_code == 400
    assert r.json()["detail"] == "Neznámý zdroj."


@pytest.mark.parametrize("payload", [
    None, [], {}, {"items": []}, {"items": "x"}, {"items": [1]}, {"items": [{"ref": 1}]},
    {"items": [{"kind": "catalog", "ref": True}]}, {"items": [{"kind": "catalog", "ref": None}]},
    {"items": [{"kind": "catalog", "ref": 1}] * 501},
])
def test_jobs_add_rejects_bad_body(env, payload):
    r = env.client.post("/api/ocr/jobs", json=payload)
    assert r.status_code == 400
    assert "detail" in r.json()


def test_jobs_add_rejects_non_json(env):
    r = env.client.post("/api/ocr/jobs", content=b"{nope", headers={"content-type": "application/json"})
    assert r.status_code == 400


# --- historie ---------------------------------------------------------------------------------
def test_history_defaults_and_picture_url(env):
    _insert_job(env.db, state="done", picture="3.jpg", title="Ahoj")
    _insert_job(env.db, state="queued")
    r = env.client.get("/api/ocr/history")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    assert env.calls["history"] == (["done", "failed", "cancelled"], "", 50, 0)
    assert body["items"][0]["picture_url"] == "/api/ocr/picture/1"


def test_history_params_and_clamp(env):
    env.client.get("/api/ocr/history", params={"state": "done,failed", "q": " Slevova ", "limit": "9999", "offset": "7"})
    assert env.calls["history"] == (["done", "failed"], "Slevova", 500, 7)
    env.client.get("/api/ocr/history", params={"limit": "0", "offset": "-4"})
    assert env.calls["history"][2:] == (1, 0)


def test_history_unknown_state_is_400(env):
    r = env.client.get("/api/ocr/history", params={"state": "done,zrusene"})
    assert r.status_code == 400
    assert r.json()["detail"] == "Neznámý stav."


def test_history_bad_paging_is_400(env):
    assert env.client.get("/api/ocr/history", params={"limit": "abc"}).status_code == 400
    assert env.client.get("/api/ocr/history", params={"offset": "x"}).status_code == 400


# --- zrušení a opakování -----------------------------------------------------------------------
def test_cancel(env):
    queued = _insert_job(env.db, state="queued")
    done = _insert_job(env.db, state="done")
    assert env.client.post(f"/api/ocr/jobs/{queued}/cancel").json() == {"ok": True}
    assert env.calls["cancel"] == queued
    r = env.client.post(f"/api/ocr/jobs/{done}/cancel")
    assert r.status_code == 400
    assert env.client.post("/api/ocr/jobs/999/cancel").status_code == 404
    assert env.client.post(f"/api/ocr/jobs/{2 ** 62}/cancel").status_code == 404


def test_retry(env):
    failed = _insert_job(env.db, state="failed")
    done = _insert_job(env.db, state="done")
    assert env.client.post(f"/api/ocr/jobs/{failed}/retry").json() == {"ok": True}
    assert env.calls["retry"] == failed
    assert env.client.post(f"/api/ocr/jobs/{done}/retry").status_code == 400
    assert env.client.post("/api/ocr/jobs/999/retry").status_code == 404
    assert env.client.post("/api/ocr/jobs/0/retry").status_code == 404


# --- mazání ------------------------------------------------------------------------------------
def test_delete_jobs(env):
    r = env.client.request("DELETE", "/api/ocr/jobs", json={"ids": [1, 2, 2]})
    assert r.status_code == 200
    assert r.json() == {"deleted": 2}
    assert env.calls["delete"] == [1, 2]


@pytest.mark.parametrize("payload", [
    None, {}, {"ids": []}, {"ids": "1"}, {"ids": [0]}, {"ids": [-1]}, {"ids": [True]},
    {"ids": [1.5]}, {"ids": ["1"]}, {"ids": list(range(1, 1002))},
])
def test_delete_rejects_bad_ids(env, payload):
    r = env.client.request("DELETE", "/api/ocr/jobs", json=payload)
    assert r.status_code == 400
    assert "delete" not in env.calls


def test_delete_without_body_is_400(env):
    assert env.client.request("DELETE", "/api/ocr/jobs").status_code == 400


# --- opravy a učení ----------------------------------------------------------------------------
def test_correction_returns_job_and_starts_relearn(env):
    job = _insert_job(env.db, state="done", picture="4.jpg", text="Slev0va")
    r = env.client.post(f"/api/ocr/jobs/{job}/correction", json={"text": "Slevova"})
    assert r.status_code == 200
    body = r.json()
    assert body["rules_new"] == 2 and body["rules_hit"] == 1
    assert body["job"]["id"] == job
    assert body["job"]["picture_url"] == f"/api/ocr/picture/{job}"
    assert env.calls["record"] == (job, "Slevova")
    assert env.relearned.wait(5), "doučení se nespustilo na pozadí"
    assert env.calls["relearn"] == job


def test_correction_does_not_start_second_relearn_while_running(env):
    job = _insert_job(env.db, state="done", text="a")
    # `with` drží jednu event-loop pro všechna volání, jinak by TestClient běh na pozadí zrušil
    with env.client:
        assert env.client.post(f"/api/ocr/jobs/{job}/correction", json={"text": "b"}).status_code == 200
        assert env.relearned.wait(5)
        assert env.client.post(f"/api/ocr/jobs/{job}/correction", json={"text": "c"}).status_code == 200
        assert env.client.post(f"/api/ocr/jobs/{job}/correction", json={"text": "d"}).status_code == 200
        assert env.calls["relearn_count"] == 1
        env.gate.set()                                # doučení doběhne, další oprava zase spustí nové
        for _ in range(100):                          # počkat, až úloha z předchozího kola zmizí z množiny
            if env.client.post(f"/api/ocr/jobs/{job}/correction", json={"text": "e"}).status_code == 200 \
                    and env.calls.get("relearn_count", 0) == 2:
                break
            time.sleep(0.05)
    assert env.calls["relearn_count"] == 2


def test_correction_errors(env):
    job = _insert_job(env.db, state="done")
    assert env.client.post(f"/api/ocr/jobs/{job}/correction", json={"text": 5}).status_code == 400
    assert env.client.post(f"/api/ocr/jobs/{job}/correction", json={}).status_code == 400
    r = env.client.post(f"/api/ocr/jobs/{job}/correction", json={"text": "bad"})
    assert r.status_code == 400
    assert r.json()["detail"] == "Opravený text je prázdný."
    assert env.client.post("/api/ocr/jobs/999/correction", json={"text": "x"}).status_code == 404
    assert env.client.post(f"/api/ocr/jobs/{2 ** 62}/correction", json={"text": "x"}).status_code == 404


# --- pravidla ----------------------------------------------------------------------------------
def test_rules_active_flag(env):
    weak = _insert_rule(env.db, "3", "e", hits=1)
    strong = _insert_rule(env.db, "5", "s", hits=2)
    off = _insert_rule(env.db, "1", "l", hits=9, enabled=0)
    r = env.client.get("/api/ocr/rules")
    assert r.status_code == 200
    items = {it["id"]: it for it in r.json()["items"]}
    assert items[weak]["active"] is False
    assert items[strong]["active"] is True
    assert items[off]["active"] is False
    assert [it["id"] for it in r.json()["items"]][0] == off       # nejnovější první


def test_rules_any_alnum_needs_one_more_hit(env):
    alnum_2 = _insert_rule(env.db, "5", "s", hits=2, ctx="any")   # alfanumerický src: min_hits + 1
    alnum_3 = _insert_rule(env.db, "6", "s", hits=3, ctx="any")
    punct_2 = _insert_rule(env.db, "|", "l", hits=2, ctx="any")   # nealfanumerický src: min_hits stačí
    items = {it["id"]: it for it in env.client.get("/api/ocr/rules").json()["items"]}
    assert items[alnum_2]["active"] is False
    assert items[alnum_3]["active"] is True
    assert items[punct_2]["active"] is True


def test_rules_uses_ocrlearn_is_active_when_present(env, monkeypatch):
    rid = _insert_rule(env.db, "3", "e", hits=1)
    seen = []

    def fake_is_active(row, min_hits):
        seen.append((row["id"], min_hits))
        return True
    monkeypatch.setattr(ocrlearn, "is_active", fake_is_active, raising=False)
    items = {it["id"]: it for it in env.client.get("/api/ocr/rules").json()["items"]}
    assert items[rid]["active"] is True
    assert seen == [(rid, 2)]


def test_rules_min_hits_from_settings(env, monkeypatch):
    rid = _insert_rule(env.db, "3", "e", hits=2)
    monkeypatch.setattr(env.S, "settings", SimpleNamespace(get=lambda key, default=None: 3))
    items = {it["id"]: it for it in env.client.get("/api/ocr/rules").json()["items"]}
    assert items[rid]["active"] is False


def test_rule_patch(env):
    rid = _insert_rule(env.db, "3", "e", hits=2)
    assert env.client.patch(f"/api/ocr/rules/{rid}", json={"enabled": False}).json() == {"ok": True}
    assert env.db.query("select enabled from ocr_rules where id=?", (rid,))[0]["enabled"] == 0
    assert env.client.get("/api/ocr/rules").json()["items"][0]["active"] is False
    assert env.client.patch(f"/api/ocr/rules/{rid}", json={"enabled": "ano"}).status_code == 400
    assert env.client.patch(f"/api/ocr/rules/{rid}", json={}).status_code == 400
    assert env.client.patch("/api/ocr/rules/999", json={"enabled": True}).status_code == 404


def test_rule_delete(env):
    rid = _insert_rule(env.db, "3", "e", hits=2)
    assert env.client.delete(f"/api/ocr/rules/{rid}").json() == {"ok": True}
    assert env.db.query("select id from ocr_rules where id=?", (rid,)) == []
    assert env.client.delete(f"/api/ocr/rules/{rid}").status_code == 404
    assert env.client.delete("/api/ocr/rules/0").status_code == 404


# --- obrázky -----------------------------------------------------------------------------------
def _picture_file(env, name: str) -> None:
    d = ocrjobs.pictures_dir(env.data)
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")


def test_picture_served(env):
    _picture_file(env, "7.jpg")
    job = _insert_job(env.db, id=7, picture="7.jpg")
    r = env.client.get(f"/api/ocr/picture/{job}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content.startswith(b"\xff\xd8")


def test_picture_cache_header_with_version(env):
    _picture_file(env, "7.jpg")
    job = _insert_job(env.db, id=7, picture="7.jpg")
    r = env.client.get(f"/api/ocr/picture/{job}", params={"v": "1700000000"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, max-age=86400"


def test_picture_cache_header_without_version(env):
    _picture_file(env, "7.jpg")
    job = _insert_job(env.db, id=7, picture="7.jpg")
    r = env.client.get(f"/api/ocr/picture/{job}")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("picture", ["../x.jpg", "../../etc/passwd", "a.jpg", "7.png", "/etc/7.jpg", None])
def test_picture_bad_name_is_404(env, picture):
    _picture_file(env, "x.jpg")
    job = _insert_job(env.db, picture=picture)
    assert env.client.get(f"/api/ocr/picture/{job}").status_code == 404


def test_picture_missing_file_and_unknown_job(env):
    job = _insert_job(env.db, picture="8.jpg")
    assert env.client.get(f"/api/ocr/picture/{job}").status_code == 404
    assert env.client.get("/api/ocr/picture/999").status_code == 404
    assert env.client.get(f"/api/ocr/picture/{2 ** 62}").status_code == 404
