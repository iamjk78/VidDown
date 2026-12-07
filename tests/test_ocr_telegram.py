"""OCR přes Telegram: obrázek poslaný botovi jde do fronty OCR a bot po přečtení upraví odpověď na výsledek."""
import asyncio
import time
import time
from types import SimpleNamespace

import pytest

from tests.test_ocr_jobs import JPEG, St, fake_ocr, run_until  # noqa: F401  (fixtura fake_ocr)
from viddown import ocrjobs
from viddown.config import Secrets
from viddown.runner import Runner
from viddown.telegram import TelegramBot


class FakeEngines:
    def status(self):
        return []


def jpeg_of_width(w: int) -> bytes:
    return b"\xff\xd8\xff\xc0\x00\x11\x08\x01\x00" + w.to_bytes(2, "big") + b"\x03" + b"x" * 200


@pytest.fixture
def env(data):
    st = St(data)
    st.settings.update({"telegram_chat_id": "42"})
    b = TelegramBot(Runner(st.db, st.settings, FakeEngines(), data), st.db, st.settings, Secrets(), FakeEngines())
    b.state, b.app, b._token = "ok", st, "T"
    b.sent, b.files = [], {}

    async def call(method, http_timeout=30, **p):
        b.sent.append((method, p))
        if method == "getFile":
            return {"file_path": f"photos/{p['file_id']}.jpg", "file_size": len(b.files.get(p["file_id"], b""))}
        return {"message_id": 100 + len(b.sent)}

    async def get(url, timeout=60):
        fid = url.rsplit("/", 1)[-1][:-4]
        return SimpleNamespace(status_code=200, content=b.files.get(fid, b""))
    b.call = call
    b._client = SimpleNamespace(get=get)
    st.bot = b
    return SimpleNamespace(st=st, bot=b)


def photo_msg(*sizes, caption=None, chat=42):
    m = {"message_id": 7, "date": 1796666000, "chat": {"id": chat, "type": "private"},
         "photo": [{"file_id": f, "file_unique_id": "u" + f, "width": w, "height": w, "file_size": 1000} for f, w in sizes]}
    if caption is not None:
        m["caption"] = caption
    return {"update_id": 1, "message": m}


def edits(b):
    return [p["text"] for m, p in b.sent if m == "editMessageText"]


def test_photo_goes_to_ocr_queue_with_largest_size(env):
    env.bot.files = {"small": JPEG, "big": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("small", 90), ("big", 1280), caption="Účtenka z obchodu"))); ocrjobs.scan_new(env.st)
    rows = env.st.db.query("select * from ocr_jobs")
    assert len(rows) == 1
    r = rows[0]
    assert r["source_kind"] == "telegram" and r["state"] == "queued" and r["title"] == "Účtenka z obchodu"
    reply_id = 101                                                             # první volání API je odpověď bota
    assert r["source_ref"] == f"42:{reply_id}:ubig" and r["source_key"] == "telegram"
    assert ocrjobs.picture_path(env.st.data, r["picture"]).is_file()
    assert any(m == "getFile" and p["file_id"] == "big" for m, p in env.bot.sent)
    assert "přijat do OCR" in edits(env.bot)[-1]
    assert not list(ocrjobs.new_dir(env.st.data).glob("*"))                    # New_pictures je po převzetí prázdná
    assert env.st.db.queue() == []                                             # nic se nestahuje


def test_title_without_caption_is_date(env):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500)))); ocrjobs.scan_new(env.st)
    assert env.st.db.query("select title from ocr_jobs")[0]["title"].startswith("Telegram ")


def test_image_document_is_accepted_other_documents_are_not(env):
    env.bot.files = {"d": JPEG}
    doc = {"update_id": 1, "message": {"message_id": 8, "chat": {"id": 42, "type": "private"},
                                       "document": {"file_id": "d", "file_unique_id": "ud", "mime_type": "image/jpeg", "file_size": 300}}}
    asyncio.run(env.bot.handle(doc)); ocrjobs.scan_new(env.st)
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 1
    pdf = {"update_id": 2, "message": {"message_id": 9, "chat": {"id": 42, "type": "private"},
                                       "document": {"file_id": "p", "file_unique_id": "up", "mime_type": "application/pdf"}}}
    asyncio.run(env.bot.handle(pdf)); ocrjobs.scan_new(env.st)
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 1


def test_same_picture_twice_is_not_queued_again(env):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500)))); ocrjobs.scan_new(env.st)
    asyncio.run(env.bot.handle(photo_msg(("a", 500)))); ocrjobs.scan_new(env.st)
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 1
    assert "už v OCR čeká" in edits(env.bot)[-1]


def test_switched_off_replies_and_queues_nothing(env):
    env.st.settings.update({"ocr_telegram": False})
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500)))); ocrjobs.scan_new(env.st)
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 0
    assert "vypnuté" in env.bot.sent[-1][1]["text"]


def test_too_big_picture_is_refused(env):
    m = photo_msg(("a", 500))
    m["message"]["photo"][0]["file_size"] = 25 * 1024 * 1024
    asyncio.run(env.bot.handle(m)); ocrjobs.scan_new(env.st)
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 0
    assert "20 MB" in env.bot.sent[-1][1]["text"]


def test_foreign_chat_picture_is_ignored(env):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500), chat=999))); ocrjobs.scan_new(env.st)
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 0


def test_caption_link_is_downloaded_too(env):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500), caption="tohle https://youtu.be/abc"))); ocrjobs.scan_new(env.st)
    assert env.st.db.query("select title from ocr_jobs")[0]["title"] == "tohle"
    assert [j["url"] for j in env.st.db.queue()] == ["https://youtu.be/abc"]


def test_short_caption_is_not_a_captcha_answer(env):
    env.bot.files = {"a": JPEG}

    async def go():
        fut = asyncio.get_running_loop().create_future()
        env.bot.runner.k2s_waiters[5] = fut
        await env.bot.handle(photo_msg(("a", 500), caption="AB12"))
        ocrjobs.scan_new(env.st)
        return fut.done()
    assert asyncio.run(go()) is False
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 1


def tg_row(env, state="done", text="Sleva 50", conf=91.6, chat="42", error=None):
    return {"id": 3, "source_kind": "telegram", "source_ref": f"{chat}:55:uX", "state": state, "text": text,
            "confidence": conf, "error": error}


def test_finished_reply_shows_text_and_confidence(env):
    asyncio.run(env.bot.on_ocr_finished(tg_row(env)))
    method, p = env.bot.sent[-1]
    assert method == "editMessageText" and p["message_id"] == 55 and p["chat_id"] == "42"
    assert "jistota 92 %" in p["text"] and p["text"].endswith("Sleva 50")


def test_finished_reply_variants(env):
    asyncio.run(env.bot.on_ocr_finished(tg_row(env, text="")))
    assert "žádný text" in edits(env.bot)[-1]
    asyncio.run(env.bot.on_ocr_finished(tg_row(env, state="failed", error="obrázek chybí")))
    assert "obrázek chybí" in edits(env.bot)[-1]
    asyncio.run(env.bot.on_ocr_finished(tg_row(env, text="x" * 5000)))
    assert len(edits(env.bot)[-1]) <= 4000 and "zkráceno" in edits(env.bot)[-1]
    env.st.settings.update({"ocr_telegram_reply": False})
    asyncio.run(env.bot.on_ocr_finished(tg_row(env)))
    assert "Sleva" not in edits(env.bot)[-1] and "historii OCR" in edits(env.bot)[-1]
    n = len(env.bot.sent)
    asyncio.run(env.bot.on_ocr_finished(tg_row(env, chat="999")))     # jiný chat než nastavený: nic
    asyncio.run(env.bot.on_ocr_finished({**tg_row(env), "source_kind": "catalog"}))
    assert len(env.bot.sent) == n


def test_worker_notifies_bot_after_reading(env, fake_ocr):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500)))); ocrjobs.scan_new(env.st)
    asyncio.run(run_until(env.st, lambda: any("Přečteno" in x for x in edits(env.bot))))
    text = edits(env.bot)[-1]
    assert "Přečteno" in text and "Sleva 50" in text
    assert fake_ocr.rec == [("telegram", "r90+gray")]                       # fotky z Telegramu sdílejí jeden profil


def test_api_enqueue_does_not_accept_telegram_kind(env):
    res = ocrjobs.enqueue(env.st, [{"kind": "telegram", "ref": "42:1:u"}])
    assert res["added"] == 0 and res["errors"]


def test_photos_keep_more_detail_than_thumbnails(tmp_path):
    f = tmp_path / "w.jpg"
    f.write_bytes(jpeg_of_width(2500))
    assert ocrjobs._needs_reencode(f) is True
    assert ocrjobs._needs_reencode(f, *ocrjobs._limits("telegram")) is False


# --- opravy z review ---------------------------------------------------------------------------------------
def test_cancel_and_delete_of_waiting_picture_are_reported(env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from viddown import server_ocr
    env.bot.files = {"a": JPEG, "b": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500)))); ocrjobs.scan_new(env.st)
    asyncio.run(env.bot.handle(photo_msg(("b", 500)))); ocrjobs.scan_new(env.st)
    ids = [r["id"] for r in env.st.db.query("select id from ocr_jobs order by id")]
    app = FastAPI()
    server_ocr.register(app, env.st)
    with TestClient(app) as c:
        assert c.post(f"/api/ocr/jobs/{ids[0]}/cancel").status_code == 200
        assert c.request("DELETE", "/api/ocr/jobs", json={"ids": [ids[1]]}).json()["deleted"] == 1
    got = [x for x in edits(env.bot) if "zrušeno" in x]
    assert got == [f"OCR zrušeno (záznam #{ids[0]}).", f"OCR zrušeno (záznam #{ids[1]})."]


def test_result_waits_for_bot_to_reconnect(env, monkeypatch):
    import viddown.telegram as tg
    monkeypatch.setattr(tg.asyncio, "sleep", _fast_sleep)
    env.bot.state = "error"

    async def go():
        task = asyncio.create_task(env.bot.on_ocr_finished(tg_row(env)))
        await _real_sleep(0.01)
        assert not edits(env.bot)                                              # bez spojení se nic neposílá
        env.bot.state = "ok"
        await asyncio.wait_for(task, 2)
    asyncio.run(go())
    assert "Sleva 50" in edits(env.bot)[-1]


def test_result_is_dropped_when_bot_is_off(env):
    env.bot.state = "off"
    asyncio.run(env.bot.on_ocr_finished(tg_row(env)))
    assert not edits(env.bot)


_real_sleep = asyncio.sleep


async def _fast_sleep(sec, *a, **k):
    await _real_sleep(0.001)


def test_store_failure_edits_reply_and_caption_link_still_queued(env, monkeypatch):
    env.bot.files = {"a": JPEG}

    def boom(*a, **k):
        raise OSError("disk plný")
    monkeypatch.setattr(ocrjobs, "telegram_drop", boom)
    asyncio.run(env.bot.handle(photo_msg(("a", 500), caption="https://youtu.be/abc"))); ocrjobs.scan_new(env.st)
    assert "disk plný" in edits(env.bot)[0]
    assert [j["url"] for j in env.st.db.queue()] == ["https://youtu.be/abc"]
    assert not list(ocrjobs.new_dir(env.st.data).glob("*.part"))


def test_off_with_link_in_caption_only_downloads(env):
    env.st.settings.update({"ocr_telegram": False})
    asyncio.run(env.bot.handle(photo_msg(("a", 500), caption="https://youtu.be/abc"))); ocrjobs.scan_new(env.st)
    assert not any("vypnuté" in (p.get("text") or "") for m, p in env.bot.sent)
    assert [j["url"] for j in env.st.db.queue()] == ["https://youtu.be/abc"]


def test_duplicate_check_is_case_sensitive(env):
    env.bot.files = {"a": JPEG, "A": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500)))); ocrjobs.scan_new(env.st)
    asyncio.run(env.bot.handle(photo_msg(("A", 500)))); ocrjobs.scan_new(env.st)
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 2


def test_worker_start_removes_stale_temp_files(env, fake_ocr):
    import os
    import time
    d = ocrjobs.new_dir(env.st.data)
    d.mkdir(parents=True, exist_ok=True)
    pics = ocrjobs.pictures_dir(env.st.data)
    pics.mkdir(parents=True, exist_ok=True)
    old, new = d / "old.part", d / "new.part"
    for f in (old, new, pics / "sub-1.dl"):
        f.write_bytes(b"x")
    past = time.time() - 3600
    os.utime(old, (past, past))
    os.utime(pics / "sub-1.dl", (past, past))
    asyncio.run(run_until(env.st, lambda: not old.exists(), timeout=1))
    assert not old.exists() and not (pics / "sub-1.dl").exists() and new.exists()


def test_scanner_moves_picture_to_processed_and_worker_clears_current_picture(env, fake_ocr):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500), caption="Účet")))
    assert len(list(ocrjobs.new_dir(env.st.data).glob("tg-*.jpg"))) == 1          # hotový soubor, žádný .part
    assert list(ocrjobs.new_dir(env.st.data).glob("*.part")) == []
    assert env.st.db.query("select picture from ocr_jobs")[0]["picture"].startswith("New_pictures/")
    jid = ocrjobs.scan_new(env.st)
    row = env.st.db.query("select * from ocr_jobs where id=?", (jid,))[0]
    assert row["state"] == "queued" and row["picture"].startswith("Processed_picture/")

    assert ocrjobs.picture_path(env.st.data, row["picture"]).read_bytes() == JPEG
    assert list(ocrjobs.new_dir(env.st.data).iterdir()) == []                     # New_pictures je prázdná
    assert ocrjobs.scan_new(env.st) is None                                       # nic dalšího nečeká
    seen = []
    worker_ref = {}
    orig = ocrjobs.OcrWorker._read

    def spy(self, job, exe, lang):
        worker_ref["w"] = self
        res = orig(self, job, exe, lang)                 # _read nastaví current_picture; měří se až po něm
        seen.append(self.current_picture)
        return res
    ocrjobs.OcrWorker._read = spy
    try:
        asyncio.run(run_until(env.st, lambda: env.st.db.query("select state from ocr_jobs where id=?", (jid,))[0]["state"] == "done"))
    finally:
        ocrjobs.OcrWorker._read = orig
    assert seen and seen[0] == ocrjobs.picture_path(env.st.data, row["picture"])  # OCR dostal cestu z proměnné
    assert worker_ref["w"].current_picture is None                                 # po přečtení prázdná


def test_captcha_copy_in_new_pictures_becomes_file_job(env):
    d = ocrjobs.new_dir(env.st.data)
    d.mkdir(parents=True, exist_ok=True)
    (d / "captcha-20261207-010101-1-abc123.jpg").write_bytes(JPEG)
    assert ocrjobs.scan_new(env.st) is not None
    row = env.st.db.query("select source_kind, state, picture from ocr_jobs")[0]
    assert row["source_kind"] == "file" and row["state"] == "queued"
    assert row["picture"] == "Processed_picture/captcha-20261207-010101-1-abc123.jpg"


def test_finished_telegram_reading_sends_source_picture_with_text(env, monkeypatch):
    """Po přečtení se pošle fotka, ze které se četlo, jako odpověď; přečtený text je v popisku a zpráva se zkrátí."""
    d = ocrjobs.processed_dir(env.st.data)
    d.mkdir(parents=True, exist_ok=True)
    (d / "tg-abc.jpg").write_bytes(JPEG)
    posts = []

    class Resp:
        def json(self):
            return {"ok": True, "result": {"message_id": 1}}

    async def post(url, data=None, files=None, timeout=None):
        posts.append((url, data, files))
        return Resp()
    env.bot._client.post = post
    row = tg_row(env)
    row["picture"] = "Processed_picture/tg-abc.jpg"
    row["moved_at"] = time.time() - 4.2
    asyncio.run(env.bot.on_ocr_finished(row))
    assert len(posts) == 1 and posts[0][0].endswith("/sendPhoto")
    data, files = posts[0][1], posts[0][2]
    assert data["reply_to_message_id"] == 55 and "Sleva 50" in data["caption"]
    assert "Čtení trvalo 4." in data["caption"]                      # délka od přesunu do odeslání
    assert files["photo"][1] == JPEG
    assert "Sleva 50" not in edits(env.bot)[-1]                     # text už je v popisku fotky


def test_scanner_during_intake_never_leaves_telegram_row_without_file(env):
    """Skener spuštěný uprostřed příjmu nesmí převzít soubor bez záznamu; záznam Telegramu tak zůstane čekající a přečte se."""
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500))))
    rows = env.st.db.query("select id, picture from ocr_jobs")
    assert len(rows) == 1 and rows[0]["picture"].startswith("New_pictures/")
    assert ocrjobs.scan_new(env.st) == rows[0]["id"]                     # záznam a soubor se najdou spolu
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 1  # žádný záznam druhu file navíc
    assert env.st.db.query("select picture from ocr_jobs")[0]["picture"].startswith("Processed_picture/")


def test_failed_rename_removes_row_and_second_send_is_not_dup(env, monkeypatch):
    env.bot.files = {"a": JPEG}

    def boom(src, dst):
        raise OSError("disk")
    monkeypatch.setattr(ocrjobs.os, "replace", boom)
    asyncio.run(env.bot.handle(photo_msg(("a", 500))))
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 0         # řádek se po chybě smaže
    monkeypatch.undo()
    asyncio.run(env.bot.handle(photo_msg(("a", 500))))
    assert "už v OCR čeká" not in edits(env.bot)[-1]


def test_startup_marks_queued_row_with_missing_new_picture_failed(env, fake_ocr):
    with env.st.db.conn() as c:
        jid = c.execute("insert into ocr_jobs(source_kind, source_ref, source_key, title, state, picture, created_at) "
                        "values('telegram', '42:9:uZ', 'telegram', 'x', 'queued', 'New_pictures/tg-gone.jpg', ?)", (time.time(),)).lastrowid
    asyncio.run(run_until(env.st, lambda: env.st.db.query("select state from ocr_jobs where id=?", (jid,))[0]["state"] == "failed"))
    assert env.st.db.query("select error from ocr_jobs where id=?", (jid,))[0]["error"] == "obrázek chybí"


def test_cancelled_waiting_picture_loses_path_so_retry_is_refused(env):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500))))                   # záznam i soubor v New_pictures
    jid = env.st.db.query("select id from ocr_jobs")[0]["id"]
    with env.st.db.conn() as c:
        c.execute("update ocr_jobs set state='cancelled' where id=?", (jid,))
    ocrjobs.scan_new(env.st)                                              # skener zrušený soubor smaže a cestu vynuluje
    assert env.st.db.query("select picture from ocr_jobs where id=?", (jid,))[0]["picture"] is None
    assert ocrjobs.retry(env.st, jid) is False
