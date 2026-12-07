"""Archiv captch Keep2Share: uložení před odesláním, retence, mazání, path_to_picture, ZIP a API."""
import asyncio
import io
import os
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from viddown import captcha_archive, server_captcha
from viddown.config import Settings
from viddown.db import DB

PNG = b"\x89PNG\r\n\x1a\n" + b"c" * 300
JPG = b"\xff\xd8\xff" + b"c" * 300


class St:
    def __init__(self, data):
        self.data = data
        self.db = DB(data / "viddown.db")
        self.settings = Settings()
        self.settings.update({"captcha_archive": True, "captcha_archive_days": 30})


@pytest.fixture
def st(data):
    return St(data)


def rows(st):
    return st.db.query("select * from captcha_archive order by id")


def test_default_is_on_with_30_days_and_path_key_exists():
    from viddown.config import DEFAULTS
    assert DEFAULTS["captcha_archive"] is True
    assert DEFAULTS["captcha_archive_days"] == 30
    assert "path_to_picture" in DEFAULTS


def test_save_writes_file_before_send_and_sets_path_to_picture(st):
    rid = captcha_archive.save(st.db, st.settings, st.data, 7, PNG)
    r = rows(st)[0]
    assert r["id"] == rid and r["job_id"] == 7 and r["sent"] == 0 and r["size"] == len(PNG)
    assert (st.data / "captcha").resolve() in Path(r["path"]).resolve().parents
    assert open(r["path"], "rb").read() == PNG
    assert st.settings.get("path_to_picture") == r["path"]
    captcha_archive.mark_sent(st.db, rid)
    assert rows(st)[0]["sent"] == 1


def test_no_answer_text_is_stored(st):
    captcha_archive.save(st.db, st.settings, st.data, 7, PNG)
    cols = {c["name"] for c in st.db.query("pragma table_info(captcha_archive)")}
    assert cols == {"id", "job_id", "created_at", "sent", "path", "size"}      # žádný sloupec pro text odpovědi


def test_switched_off_saves_nothing(st):
    st.settings.update({"captcha_archive": False})
    assert captcha_archive.save(st.db, st.settings, st.data, 7, PNG) is None
    assert rows(st) == [] and not (st.data / "captcha").exists()


def test_save_error_does_not_raise(st, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(captcha_archive.os, "replace", boom)
    assert captcha_archive.save(st.db, st.settings, st.data, 7, PNG) is None


def test_prune_removes_files_older_than_days_and_updates_latest(st):
    old = captcha_archive.save(st.db, st.settings, st.data, 1, PNG)
    new = captcha_archive.save(st.db, st.settings, st.data, 2, PNG)
    with st.db.conn() as c:
        c.execute("update captcha_archive set created_at=? where id=?", (time.time() - 31 * 86400, old))
    oldpath = next(r["path"] for r in rows(st) if r["id"] == old)
    assert captcha_archive.prune(st.db, st.settings, st.data) == 1
    assert not Path(oldpath).exists()
    assert [r["id"] for r in rows(st)] == [new]
    assert st.settings.get("path_to_picture") == rows(st)[0]["path"]


def test_delete_selected_and_all_keep_path_to_picture_in_sync(st):
    ids = [captcha_archive.save(st.db, st.settings, st.data, i, PNG) for i in (1, 2, 3)]
    paths = {r["id"]: r["path"] for r in rows(st)}
    assert captcha_archive.delete(st.db, st.data, st.settings, [ids[2]]) == 1
    assert st.settings.get("path_to_picture") == paths[ids[1]]              # nejnovější zbývající
    assert captcha_archive.delete(st.db, st.data, st.settings, None, True) == 2
    assert rows(st) == [] and st.settings.get("path_to_picture") == ""
    assert not any(Path(p).exists() for p in paths.values())


def test_delete_never_touches_files_outside_archive(st, tmp_path):
    outside = tmp_path / "cizi.png"
    outside.write_bytes(b"x")
    with st.db.conn() as c:
        rid = c.execute("insert into captcha_archive(job_id, created_at, sent, path, size) values(1, ?, 0, ?, 1)",
                        (time.time(), str(outside))).lastrowid
    captcha_archive.delete(st.db, st.data, st.settings, [rid])
    assert outside.exists()


def test_zip_contains_only_selected_pictures(st):
    a = captcha_archive.save(st.db, st.settings, st.data, 1, PNG)
    b = captcha_archive.save(st.db, st.settings, st.data, 2, PNG + b"2")
    z = zipfile.ZipFile(io.BytesIO(captcha_archive.zip_bytes(st.db, st.data, [b])))
    names = z.namelist()
    assert len(names) == 1 and z.read(names[0]) == PNG + b"2"


@pytest.fixture
def client(st):
    app = FastAPI()
    server_captcha.register(app, st)
    with TestClient(app) as c:
        yield c


def test_api_list_image_download_delete(st, client):
    a = captcha_archive.save(st.db, st.settings, st.data, 1, PNG)
    b = captcha_archive.save(st.db, st.settings, st.data, 2, PNG + b"2")
    body = client.get("/api/captcha/archive").json()
    assert body["total"] == 2 and {x["id"] for x in body["items"]} == {a, b}
    assert all(set(x) >= {"id", "job_id", "created_at", "sent", "path", "size", "url"} for x in body["items"])
    img = client.get(f"/api/captcha/archive/{a}/image")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png" and img.content == PNG
    z = client.post("/api/captcha/archive/download", json={"ids": [a, b]})
    assert z.status_code == 200 and len(zipfile.ZipFile(io.BytesIO(z.content)).namelist()) == 2
    assert client.request("DELETE", "/api/captcha/archive", json={"ids": [a]}).json() == {"deleted": 1}
    assert client.request("DELETE", "/api/captcha/archive", json={"all": True}).json() == {"deleted": 1}
    assert client.get("/api/captcha/archive").json()["total"] == 0


def test_api_rejects_bad_input(client):
    assert client.post("/api/captcha/archive/download", json={"ids": []}).status_code == 400
    assert client.post("/api/captcha/archive/download", json={"ids": ["x"]}).status_code == 400
    assert client.request("DELETE", "/api/captcha/archive", json={"ids": [True]}).status_code == 400
    assert client.get("/api/captcha/archive/999/image").status_code == 404
    assert client.get("/api/captcha/archive/0/image").status_code == 404


def test_api_never_serves_path_outside_archive(st, client, tmp_path):
    outside = tmp_path / "tajne.png"
    outside.write_bytes(PNG)
    with st.db.conn() as c:
        rid = c.execute("insert into captcha_archive(job_id, created_at, sent, path, size) values(1, ?, 0, ?, 1)",
                        (time.time(), str(outside))).lastrowid
    assert client.get(f"/api/captcha/archive/{rid}/image").status_code == 404


def test_runner_saves_before_sending_and_marks_sent(st, monkeypatch):
    """Captcha se uloží do archivu dřív, než ji captcha_sender dostane; po úspěšném odeslání se označí jako odeslaná."""
    from viddown.runner import Runner
    from viddown import resolvers

    seen = {}

    async def sender(jid, image):
        seen["files"] = [r["path"] for r in rows(st)]
        seen["sent_before"] = [r["sent"] for r in rows(st)]
    r = Runner.__new__(Runner)
    r.db, r.settings, r.data = st.db, st.settings, st.data
    r.captcha_sender = sender
    r.k2s_pending, r.k2s_waiters = {}, {}
    r.db.update = lambda *a, **k: None
    client = SimpleNamespace(request_captcha=lambda: "CH1", captcha_image=lambda ch: PNG)
    job = {"id": 9}

    async def go():
        # odpověď se nečeká: stačí ověřit, že se captcha uložila a odeslala
        task = asyncio.create_task(r._k2s_ask_captcha(job, client, SimpleNamespace(check=lambda: None), {"k2s_captcha_minutes": 0}))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    asyncio.run(go())
    assert seen["files"] and seen["sent_before"] == [0]               # v okamžiku odeslání už soubor existuje, ještě neoznačen
    assert rows(st)[0]["sent"] == 1                                   # po odeslání označen


class FakeFuture:
    def __init__(self):
        self.result = None

    def done(self):
        return self.result is not None

    def set_result(self, v):
        self.result = v


@pytest.fixture
def answer_client(st):
    runner = SimpleNamespace(k2s_waiters={}, answer_captcha=None)

    def answer(jid, text):
        fut = runner.k2s_waiters.get(jid)
        if fut is None or fut.done():
            return False
        fut.set_result(text)
        return True
    runner.answer_captcha = answer
    st.runner = runner
    app = FastAPI()
    server_captcha.register(app, st)
    with TestClient(app) as c:
        c.runner = runner
        yield c


def test_text_from_app_is_accepted_as_answer_to_pending_captcha(st, answer_client):
    fut = FakeFuture()
    answer_client.runner.k2s_waiters[12] = fut
    r = answer_client.post("/api/captcha/answer", json={"text": "  AbC12  "}).json()
    assert r == {"accepted": True, "job_id": 12} and fut.result == "AbC12"
    assert st.settings.get("text_code") == "AbC12"


def test_newer_text_overwrites_text_code(st, answer_client):
    answer_client.post("/api/captcha/answer", json={"text": "PRVNI"})
    answer_client.post("/api/captcha/answer", json={"text": "druha9"})
    assert st.settings.get("text_code") == "druha9"


def test_no_pending_captcha_still_saves_text_code(st, answer_client):
    r = answer_client.post("/api/captcha/answer", json={"text": "xy42"}).json()
    assert r == {"accepted": False, "job_id": None} and st.settings.get("text_code") == "xy42"


def test_newest_pending_captcha_gets_the_answer_and_answered_one_is_skipped(st, answer_client):
    old, new = FakeFuture(), FakeFuture()
    answer_client.runner.k2s_waiters.update({3: old, 9: new})
    answer_client.post("/api/captcha/answer", json={"text": "kod77"})
    assert new.result == "kod77" and old.result is None


def test_invalid_text_is_rejected_and_nothing_is_stored(st, answer_client):
    st.settings.update({"text_code": "puvodni"})
    for bad in ["x", "a" * 33, "ab cd", "ahoj!", "", 12, None]:
        assert answer_client.post("/api/captcha/answer", json={"text": bad}).status_code == 400
    assert st.settings.get("text_code") == "puvodni"


def test_jpeg_copy_goes_to_new_pictures_and_archive_stays_put(st):
    from viddown import ocrjobs
    rid = captcha_archive.save(st.db, st.settings, st.data, 8, JPG)
    assert rid is not None
    assert Path(rows(st)[0]["path"]).parent == (st.data / "captcha")          # archiv zůstává, kde byl
    copies = list(ocrjobs.new_dir(st.data).glob("captcha-*.jpg"))
    assert len(copies) == 1 and copies[0].read_bytes() == JPG


def test_png_archive_keeps_original_bytes_and_jpeg_copy_is_converted(st):
    import shutil
    import subprocess
    from viddown import ocrjobs
    exe = shutil.which("ffmpeg")
    if not exe:
        pytest.skip("ffmpeg není k dispozici")
    png = subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=16x16", "-frames:v", "1",
                          "-f", "image2", "-c:v", "png", "pipe:1"], capture_output=True).stdout
    assert png[:4] == b"\x89PNG"
    captcha_archive.save(st.db, st.settings, st.data, 9, png, exe)
    assert open(rows(st)[0]["path"], "rb").read() == png                      # archiv: původní PNG
    copy = next(ocrjobs.new_dir(st.data).glob("captcha-*.jpg"))
    assert copy.read_bytes()[:3] == b"\xff\xd8\xff"


def test_failed_jpeg_copy_does_not_stop_archive(st):
    rid = captcha_archive.save(st.db, st.settings, st.data, 10, b"neni obrazek", "/nonexistent/ffmpeg")
    assert rid is not None and rows(st)[0]["id"] == rid                       # archiv se uložil
    from viddown import ocrjobs
    assert not list(ocrjobs.new_dir(st.data).glob("captcha-*.jpg") if ocrjobs.new_dir(st.data).exists() else [])


def test_prune_removes_old_jpeg_copies(st):
    from viddown import ocrjobs
    captcha_archive.save(st.db, st.settings, st.data, 11, JPG)
    copy = next(ocrjobs.new_dir(st.data).glob("captcha-*.jpg"))
    old = time.time() - 31 * 86400
    os.utime(copy, (old, old))
    captcha_archive.prune(st.db, st.settings, st.data)
    assert not copy.exists()


def test_prune_removes_old_copies_in_processed_picture_and_clears_ocr_picture(st):
    from viddown import ocrjobs
    captcha_archive.save(st.db, st.settings, st.data, 12, JPG)
    copy = next(ocrjobs.new_dir(st.data).glob("captcha-*.jpg"))
    pdir = ocrjobs.processed_dir(st.data)
    pdir.mkdir(parents=True, exist_ok=True)
    moved = pdir / copy.name
    os.replace(copy, moved)
    with st.db.conn() as c:
        jid = c.execute("insert into ocr_jobs(source_kind, source_ref, source_key, title, state, picture, created_at) "
                        "values('file', ?, '', ?, 'done', ?, ?)", (copy.name, copy.name, f"Processed_picture/{copy.name}", time.time())).lastrowid
    old = time.time() - 31 * 86400
    os.utime(moved, (old, old))
    captcha_archive.prune(st.db, st.settings, st.data)
    assert not moved.exists()
    assert st.db.query("select picture from ocr_jobs where id=?", (jid,))[0]["picture"] is None


def test_first_text_is_newest_valid_row_only(st):
    from viddown import ocrjobs
    assert ocrjobs.first_text(st.data) is None
    ocrjobs.append_text(st.data, 1, "file", "Ab12", 90)
    ocrjobs.append_text(st.data, 2, "file", "not valid!", 80)
    assert ocrjobs.first_text(st.data) is None                       # nejnovější není platný kód
    ocrjobs.append_text(st.data, 3, "file", "Xy9z", 80)
    assert ocrjobs.first_text(st.data) == "Xy9z"


def write_text_row(data, ts, text):
    import csv
    from viddown import ocrjobs
    p = ocrjobs.text_csv_path(data)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(ocrjobs.TEXT_CSV_HEAD)
        w.writerow([ts, "7", "file", "88.0", text])


def test_stale_text_row_is_not_sent_as_captcha_answer(st, monkeypatch):
    """Řádek z přečtení starší captchy (před jejím odesláním) se neodešle; čeká se na další přečtení nebo na člověka."""
    from types import SimpleNamespace
    import asyncio as _asyncio
    from viddown import runner as runner_mod
    from viddown.runner import Runner
    monkeypatch.setattr(runner_mod, "AUTO_ANSWER_SECONDS", 0.01)
    write_text_row(st.data, "2001-01-01 00:00:00", "Stare1")

    async def sender(jid, image):
        return None
    r = Runner.__new__(Runner)
    r.db, r.settings, r.data = st.db, st.settings, st.data
    r.captcha_sender = sender
    r.k2s_pending, r.k2s_waiters, r.k2s_auto_tries = {}, {}, {}
    r.db.update = lambda *a, **k: None
    client = SimpleNamespace(request_captcha=lambda: "CH9", captcha_image=lambda ch: JPG)
    holder = SimpleNamespace(check=lambda: None)

    async def go():
        task = _asyncio.create_task(r._k2s_ask_captcha({"id": 8}, client, holder, {"k2s_captcha_minutes": 1}))
        await _asyncio.sleep(0.2)
        waiting = not task.done()
        task.cancel()
        try:
            await task
        except (_asyncio.CancelledError, Exception):
            pass
        return waiting, r.k2s_pending[8]["fut"].done(), r.k2s_auto_tries.get(8, 0)
    assert asyncio.run(go()) == (True, False, 0)


def test_captcha_without_answer_uses_first_text_csv_row_after_limit(st, monkeypatch):
    """Bez odpovědi do limitu se pošle text z prvního řádku text.csv a captcha se vrátí jako odpověď."""
    from types import SimpleNamespace
    from viddown import ocrjobs, runner as runner_mod
    from viddown.runner import Runner
    monkeypatch.setattr(runner_mod, "AUTO_ANSWER_SECONDS", 0.05)
    write_text_row(st.data, "2099-01-01 00:00:00", "Kod42")          # přečtení po odeslání captchy

    async def sender(jid, image):
        return None
    r = Runner.__new__(Runner)
    r.db, r.settings, r.data = st.db, st.settings, st.data
    r.captcha_sender = sender
    r.k2s_pending, r.k2s_waiters, r.k2s_auto_tries = {}, {}, {}
    r.db.update = lambda *a, **k: None
    client = SimpleNamespace(request_captcha=lambda: "CH9", captcha_image=lambda ch: JPG)
    holder = SimpleNamespace(check=lambda: None)

    async def go():
        return await asyncio.wait_for(r._k2s_ask_captcha({"id": 3}, client, holder, {"k2s_captcha_minutes": 1}), 5)
    assert asyncio.run(go()) == ("CH9", "Kod42")


def test_auto_answer_stops_after_five_tries_and_waits_for_manual(st, monkeypatch):
    """Po 5 automatických pokusech u jednoho souboru se už nic neposílá a čeká se na ruční odpověď."""
    import asyncio as _asyncio
    from types import SimpleNamespace
    from viddown import ocrjobs, runner as runner_mod
    from viddown.runner import Runner
    monkeypatch.setattr(runner_mod, "AUTO_ANSWER_SECONDS", 0.01)
    ocrjobs.append_text(st.data, 7, "file", "Kod42", 88)

    async def sender(jid, image):
        return None
    r = Runner.__new__(Runner)
    r.db, r.settings, r.data = st.db, st.settings, st.data
    r.captcha_sender = sender
    r.k2s_pending, r.k2s_waiters, r.k2s_auto_tries = {}, {}, {5: runner_mod.AUTO_ANSWER_MAX}
    r.db.update = lambda *a, **k: None
    client = SimpleNamespace(request_captcha=lambda: "CH9", captcha_image=lambda ch: JPG)
    holder = SimpleNamespace(check=lambda: None)

    async def go():
        task = _asyncio.create_task(r._k2s_ask_captcha({"id": 5}, client, holder, {"k2s_captcha_minutes": 1}))
        await _asyncio.sleep(0.2)
        waiting = not task.done()
        task.cancel()
        try:
            await task
        except (_asyncio.CancelledError, Exception):
            pass
        return waiting, r.k2s_pending[5]["fut"].done()
    assert asyncio.run(go()) == (True, False)                         # nic se neodeslalo, čeká se na člověka
