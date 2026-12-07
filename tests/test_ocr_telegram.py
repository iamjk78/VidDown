"""OCR přes Telegram: obrázek poslaný botovi jde do fronty OCR a bot po přečtení upraví odpověď na výsledek."""
import asyncio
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
    asyncio.run(env.bot.handle(photo_msg(("small", 90), ("big", 1280), caption="Účtenka z obchodu")))
    rows = env.st.db.query("select * from ocr_jobs")
    assert len(rows) == 1
    r = rows[0]
    assert r["source_kind"] == "telegram" and r["state"] == "queued" and r["title"] == "Účtenka z obchodu"
    reply_id = 101                                                             # první volání API je odpověď bota
    assert r["source_ref"] == f"42:{reply_id}:ubig" and r["source_key"] == "telegram"
    assert (ocrjobs.pictures_dir(env.st.data) / r["picture"]).is_file()
    assert any(m == "getFile" and p["file_id"] == "big" for m, p in env.bot.sent)
    assert "Přidáno do OCR" in edits(env.bot)[-1] and "pořadí ve frontě: 1" in edits(env.bot)[-1]
    assert not list(ocrjobs.pictures_dir(env.st.data).glob("tg-*"))          # dočasný soubor se uklidil
    assert env.st.db.queue() == []                                             # nic se nestahuje


def test_title_without_caption_is_date(env):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500))))
    assert env.st.db.query("select title from ocr_jobs")[0]["title"].startswith("Telegram ")


def test_image_document_is_accepted_other_documents_are_not(env):
    env.bot.files = {"d": JPEG}
    doc = {"update_id": 1, "message": {"message_id": 8, "chat": {"id": 42, "type": "private"},
                                       "document": {"file_id": "d", "file_unique_id": "ud", "mime_type": "image/jpeg", "file_size": 300}}}
    asyncio.run(env.bot.handle(doc))
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 1
    pdf = {"update_id": 2, "message": {"message_id": 9, "chat": {"id": 42, "type": "private"},
                                       "document": {"file_id": "p", "file_unique_id": "up", "mime_type": "application/pdf"}}}
    asyncio.run(env.bot.handle(pdf))
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 1


def test_same_picture_twice_is_not_queued_again(env):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500))))
    asyncio.run(env.bot.handle(photo_msg(("a", 500))))
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 1
    assert "už v OCR čeká" in edits(env.bot)[-1]


def test_switched_off_replies_and_queues_nothing(env):
    env.st.settings.update({"ocr_telegram": False})
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500))))
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 0
    assert "vypnuté" in env.bot.sent[-1][1]["text"]


def test_too_big_picture_is_refused(env):
    m = photo_msg(("a", 500))
    m["message"]["photo"][0]["file_size"] = 25 * 1024 * 1024
    asyncio.run(env.bot.handle(m))
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 0
    assert "20 MB" in env.bot.sent[-1][1]["text"]


def test_foreign_chat_picture_is_ignored(env):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500), chat=999)))
    assert env.st.db.query("select count(*) n from ocr_jobs")[0]["n"] == 0


def test_caption_link_is_downloaded_too(env):
    env.bot.files = {"a": JPEG}
    asyncio.run(env.bot.handle(photo_msg(("a", 500), caption="tohle https://youtu.be/abc")))
    assert env.st.db.query("select title from ocr_jobs")[0]["title"] == "tohle"
    assert [j["url"] for j in env.st.db.queue()] == ["https://youtu.be/abc"]


def test_short_caption_is_not_a_captcha_answer(env):
    env.bot.files = {"a": JPEG}

    async def go():
        fut = asyncio.get_running_loop().create_future()
        env.bot.runner.k2s_waiters[5] = fut
        await env.bot.handle(photo_msg(("a", 500), caption="AB12"))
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
    asyncio.run(env.bot.handle(photo_msg(("a", 500))))
    asyncio.run(run_until(env.st, lambda: env.st.db.query("select 1 from ocr_jobs where state='done'")))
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
