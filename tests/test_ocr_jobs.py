"""Fronta a historie menu OCR: zařazení zdrojů, worker, zrušení, historie, úklid."""
import asyncio
import stat
import threading
import time
from types import SimpleNamespace

import pytest

from viddown import ocr, ocrjobs, ocrlearn
from viddown.config import Settings
from viddown.db import DB

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 200
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 200


class St:
    def __init__(self, data):
        self.data = data
        self.db = DB(data / "viddown.db")
        self.settings = Settings()
        self.runner = SimpleNamespace(ctx=lambda: SimpleNamespace(settings=self.settings.all(), engines={}))


@pytest.fixture
def st(data):
    return St(data)


def add_item(st, thumb=JPEG, name="1.jpg", title="Slevy", source_id=7):
    folder = st.data / "catalog" / "thumbs"
    folder.mkdir(parents=True, exist_ok=True)
    if name:
        (folder / name).write_bytes(thumb)
    now = time.time()
    with st.db.conn() as c:
        return c.execute("insert into catalog_items(source_id,key,url,title,thumb_file,added_at,updated_at) values(?,?,?,?,?,?,?)",
                         (source_id, f"k{time.time_ns()}", "https://example.com/v", title, name or None, now, now)).lastrowid


def add_done(st, text="text", state="done", n=1, **kw):
    """Hotový záznam s obrázkem."""
    ids = []
    for i in range(n):
        with st.db.conn() as c:
            jid = c.execute("insert into ocr_jobs(source_kind,source_ref,source_key,title,state,text,created_at,finished_at,corrected_text) values('file',?,?,?,?,?,?,?,?)",
                            (f"/x/{time.time_ns()}.jpg", "", "t", state, text, time.time(), time.time() + i, kw.get("corrected"))).lastrowid
            c.execute("update ocr_jobs set picture=? where id=?", (f"{jid}.jpg", jid))
        d = ocrjobs.pictures_dir(st.data)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{jid}.jpg").write_bytes(JPEG)
        ids.append(jid)
    return ids


# --- zařazení ---------------------------------------------------------------------------------------------
def test_enqueue_catalog(st):
    iid = add_item(st)
    r = ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])
    assert r == {"added": 1, "skipped": 0, "errors": []}
    row = st.db.query("select * from ocr_jobs")[0]
    assert (row["state"], row["title"], row["source_key"], row["source_ref"]) == ("queued", "Slevy", "catalog:7", str(iid))
    assert row["picture"] == f"{row['id']}.jpg"
    assert (ocrjobs.pictures_dir(st.data) / row["picture"]).read_bytes() == JPEG
    out = ocrjobs.queue_list(st.db)
    assert out[0]["picture_url"] == f"/api/ocr/picture/{row['id']}?v={int(row['created_at'])}"


def test_enqueue_duplicate_skipped_then_allowed_after_finish(st):
    iid = add_item(st)
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])
    r = ocrjobs.enqueue(st, [{"kind": "catalog", "ref": str(iid)}, {"kind": "catalog", "ref": iid}])
    assert (r["added"], r["skipped"]) == (0, 2)
    st.db.query("select 1")
    with st.db.conn() as c:
        c.execute("update ocr_jobs set state='done'")
    assert ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])["added"] == 1


def test_enqueue_png_converted(st, monkeypatch):
    iid = add_item(st, thumb=PNG, name="2.png")
    seen = {}

    def to_jpg(ff, src, dest, max_width=1920):
        seen["src"] = src.name
        dest.write_bytes(JPEG)
        return True
    monkeypatch.setattr(ocrjobs, "_reencode", to_jpg)
    assert ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])["added"] == 1
    assert seen["src"] == "2.png"
    names = sorted(p.name for p in ocrjobs.pictures_dir(st.data).iterdir())
    assert len(names) == 1 and names[0].endswith(".jpg") and "tmp" not in names[0]


def test_enqueue_png_without_ffmpeg_is_error_and_inserts_nothing(st, monkeypatch):
    iid = add_item(st, thumb=PNG, name="2.png")
    monkeypatch.setattr(ocrjobs, "_reencode", lambda *a: False)
    r = ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])
    assert r["added"] == 0 and len(r["errors"]) == 1
    assert st.db.query("select * from ocr_jobs") == []
    assert list(ocrjobs.pictures_dir(st.data).iterdir()) == []


def test_enqueue_missing_picture(st):
    nothumb = add_item(st, name=None)
    nofile = add_item(st, name="9.jpg")
    (st.data / "catalog" / "thumbs" / "9.jpg").unlink()
    r = ocrjobs.enqueue(st, [{"kind": "catalog", "ref": nothumb}, {"kind": "catalog", "ref": nofile}, {"kind": "catalog", "ref": 99999}])
    assert r["added"] == 0 and [x["ref"] for x in r["errors"]] == [nothumb, nofile, 99999]
    assert st.db.query("select * from ocr_jobs") == []


def test_enqueue_invalid_input(st):
    with pytest.raises(ValueError):
        ocrjobs.enqueue(st, {"kind": "catalog"})          # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ocrjobs.enqueue(st, [{"kind": "file", "ref": "/x"}] * 501)
    r = ocrjobs.enqueue(st, ["x", {"kind": "zzz", "ref": 1}, {"kind": "catalog", "ref": None}, {"kind": "catalog", "ref": True},
                             {"kind": "catalog"}, {"kind": "catalog", "ref": ""}])
    assert r["added"] == 0 and len(r["errors"]) == 6
    assert ocrjobs.enqueue(st, []) == {"added": 0, "skipped": 0, "errors": []}


def test_enqueue_queue_and_history_use_cache(st):
    jid = st.db.add("https://web.example/v/1", title="Úloha")
    (st.data / "thumbs").mkdir(exist_ok=True)
    (st.data / "thumbs" / f"{jid}.jpg").write_bytes(JPEG)
    r = ocrjobs.enqueue(st, [{"kind": "queue", "ref": jid}, {"kind": "history", "ref": 424242}])
    assert r["added"] == 1 and r["errors"][0]["ref"] == 424242
    row = st.db.query("select * from ocr_jobs")[0]
    assert (row["title"], row["source_key"], row["source_kind"]) == ("Úloha", "web.example", "queue")


def test_enqueue_subs(st, monkeypatch):
    pending = [{"url": "https://web.example/v/1", "id": "abc", "title": "Z odběru", "thumb_url": "https://img.example/a.jpg"},
               {"url": "https://web.example/v/2", "id": "def", "title": "Bez", "thumb_url": None},
               {"url": "https://web.example/v/3", "id": "ghi", "title": "Soukromá", "thumb_url": "http://127.0.0.1/a.jpg"}]
    sid = st.db.sub_add("https://web.example/c", str(st.data), pending=pending)
    got = []

    def fetch(url, dest, **kw):
        got.append(url)
        dest.write_bytes(JPEG)
        return True
    monkeypatch.setattr(ocrjobs.thumbs, "fetch", fetch)
    monkeypatch.setattr(ocrjobs.netsafe, "host_ok", lambda u: "127.0.0.1" not in u)
    r = ocrjobs.enqueue(st, [{"kind": "subs", "ref": f"{sid}:abc"}, {"kind": "subs", "ref": f"{sid}:https://web.example/v/2"},
                             {"kind": "subs", "ref": f"{sid}:ghi"}, {"kind": "subs", "ref": f"{sid}:nope"}, {"kind": "subs", "ref": "bad"}])
    assert r["added"] == 1 and len(r["errors"]) == 4
    assert got == ["https://img.example/a.jpg"]
    row = st.db.query("select * from ocr_jobs")[0]
    assert (row["title"], row["source_key"]) == ("Z odběru", "web.example")
    assert sorted(p.name for p in ocrjobs.pictures_dir(st.data).iterdir()) == [row["picture"]]       # dočasný soubor je pryč


def test_enqueue_file(st, tmp_path):
    img = tmp_path / "a.jpg"
    img.write_bytes(JPEG)
    txt = tmp_path / "a.txt"
    txt.write_text("x")
    r = ocrjobs.enqueue(st, [{"kind": "file", "ref": str(img)}, {"kind": "file", "ref": str(txt)}, {"kind": "file", "ref": "rel.jpg"},
                             {"kind": "file", "ref": str(tmp_path)}, {"kind": "file", "ref": str(tmp_path / "no.jpg")}])
    assert r["added"] == 1 and len(r["errors"]) == 4


# --- worker -----------------------------------------------------------------------------------------------
@pytest.fixture
def fake_ocr(monkeypatch):
    monkeypatch.setattr(ocrjobs, "IDLE", 0.05)
    monkeypatch.setattr(ocr, "binary", lambda: "/bin/tesseract")
    monkeypatch.setattr(ocr, "langs", lambda exe: "ces")
    calls = SimpleNamespace(read=[], rules=[], rec=[], hook=None, fail=None, relearn=[])

    def read_best(path, exe, lang, ffmpeg=None, order=None, all_variants=True, stop_early=True):
        calls.read.append({"path": path, "order": order, "all": all_variants, "stop_early": stop_early})
        if calls.hook:
            calls.hook()
        if calls.fail:
            raise calls.fail
        res = ocr.OcrResult("Sl3va 50", 77.5, 2, "r90+gray")
        return res, [res]
    monkeypatch.setattr(ocr, "read_best", read_best)
    monkeypatch.setattr(ocrlearn, "variant_order", lambda db, key, variants: ["r90+gray"] + variants)
    monkeypatch.setattr(ocrlearn, "apply_rules", lambda db, text, min_hits=2: (text.replace("3", "e"), calls.rules.append(min_hits) or [4]))
    monkeypatch.setattr(ocrlearn, "record_variants", lambda db, key, results, chosen: calls.rec.append((key, chosen.variant)))
    monkeypatch.setattr(ocrlearn, "relearn_variant", lambda db, key, results, corrected, job_id=None: calls.relearn.append((key, corrected, job_id)) or "r0+plain")
    return calls


def add_profile(st, key, variant="r0+plain"):
    with st.db.conn() as c:
        c.execute("insert into ocr_profiles(source_key, variant, tries, wins, conf_sum) values(?,?,1,1,50)", (key, variant))


async def run_until(st, cond, timeout=5):
    stop = asyncio.Event()
    task = asyncio.create_task(ocrjobs.OcrWorker(st).run(stop))
    end = time.monotonic() + timeout
    try:
        while time.monotonic() < end and not cond():
            await asyncio.sleep(0.02)
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)


def test_worker_processes_job(st, fake_ocr):
    iid = add_item(st)
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])
    st.settings.update({"ocr_rule_hits": 3})
    add_profile(st, "catalog:7")
    asyncio.run(run_until(st, lambda: st.db.query("select 1 from ocr_jobs where state='done'")))
    row = st.db.query("select * from ocr_jobs")[0]
    assert (row["state"], row["raw_text"], row["text"], row["confidence"], row["dropped"], row["variant"]) == ("done", "Sl3va 50", "Sleva 50", 77.5, 2, "r90+gray")
    assert row["rules_applied"] == "[4]" and row["finished_at"] and row["started_at"]
    assert fake_ocr.read[0]["order"][0] == "r90+gray" and fake_ocr.read[0]["all"] is True
    assert fake_ocr.rules == [3] and fake_ocr.rec == [("catalog:7", "r90+gray")]
    assert st.db.kv_get("ocr_text") == "Sleva 50"
    cur = ocrjobs.current(st)
    assert cur == {"picture": None, "text": "Sleva 50", "confidence": 77.5}


def test_worker_resets_running_on_start_and_waits_for_binary(st, fake_ocr, monkeypatch):
    iid = add_item(st)
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])
    with st.db.conn() as c:
        c.execute("update ocr_jobs set state='running'")
    monkeypatch.setattr(ocr, "binary", lambda: None)

    async def go():
        stop = asyncio.Event()
        t = asyncio.create_task(ocrjobs.OcrWorker(st).run(stop))
        await asyncio.sleep(0.3)
        assert st.db.query("select state from ocr_jobs")[0]["state"] == "queued"
        monkeypatch.setattr(ocr, "binary", lambda: "/bin/tesseract")
        end = time.monotonic() + 5
        while time.monotonic() < end and not st.db.query("select 1 from ocr_jobs where state='done'"):
            await asyncio.sleep(0.02)
        stop.set()
        await t
    asyncio.run(go())
    assert st.db.query("select state from ocr_jobs")[0]["state"] == "done"


def test_worker_variants_off(st, fake_ocr):
    st.settings.update({"ocr_variants": False})
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st)}])
    asyncio.run(run_until(st, lambda: st.db.query("select 1 from ocr_jobs where state='done'")))
    assert fake_ocr.read[0]["all"] is False


def test_worker_failure(st, fake_ocr):
    fake_ocr.fail = ocr.OcrError("tesseract selhal")
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st)}])
    asyncio.run(run_until(st, lambda: st.db.query("select 1 from ocr_jobs where state='failed'")))
    row = st.db.query("select * from ocr_jobs")[0]
    assert row["error"] == "tesseract selhal" and row["finished_at"]
    fake_ocr.fail = RuntimeError("boom")
    assert ocrjobs.retry(st, row["id"]) is True
    asyncio.run(run_until(st, lambda: len(st.db.query("select 1 from ocr_jobs where state='failed'")) == 2))
    assert "boom" in st.db.query("select error from ocr_jobs order by id desc")[0]["error"]


def test_worker_missing_picture_fails(st, fake_ocr):
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st)}])
    row = st.db.query("select * from ocr_jobs")[0]
    (ocrjobs.pictures_dir(st.data) / row["picture"]).unlink()
    asyncio.run(run_until(st, lambda: st.db.query("select 1 from ocr_jobs where state='failed'")))
    assert st.db.query("select error from ocr_jobs")[0]["error"] == "obrázek chybí"


def test_cancel_during_read_discards_result(st, fake_ocr):
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st)}])
    jid = st.db.query("select id from ocr_jobs")[0]["id"]
    seen = {}

    def hook():
        seen["current"] = ocrjobs.current(st)["picture"]
        assert ocrjobs.cancel(st.db, jid) is True
    fake_ocr.hook = hook
    asyncio.run(run_until(st, lambda: fake_ocr.read, timeout=3))
    time.sleep(0.2)
    row = st.db.query("select * from ocr_jobs")[0]
    assert seen["current"] == {"id": jid, "title": "Slevy", "url": f"/api/ocr/picture/{jid}"}
    assert row["state"] == "cancelled" and row["text"] is None and row["finished_at"]
    assert st.db.kv_get("ocr_text") is None and fake_ocr.rec == []


def test_cancel_queued_and_finished(st):
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st)}])
    jid = st.db.query("select id from ocr_jobs")[0]["id"]
    assert ocrjobs.cancel(st.db, jid) is True
    assert ocrjobs.cancel(st.db, jid) is False
    assert ocrjobs.cancel(st.db, 999) is False


# --- historie, úklid -------------------------------------------------------------------------------------
def test_history_filter_and_search(st):
    add_done(st, "Sleva na čerstvé jahody")
    add_done(st, "Nic", state="failed")
    add_done(st, "Zrušeno", state="cancelled")
    (hid,) = add_done(st, "Zcela jiný text", corrected="Šťavnaté ŘEPY")
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st)}])                     # čekající do historie nepatří
    h = ocrjobs.history(st.db)
    assert h["total"] == 4 and h["items"][0]["id"] == hid and h["items"][0]["picture_url"].startswith(f"/api/ocr/picture/{hid}?v=")
    assert ocrjobs.history(st.db, ["failed", "bogus"])["total"] == 1
    assert ocrjobs.history(st.db, ["queued"])["total"] == 4                              # neplatný výběr = všechny dokončené
    assert [x["text"] for x in ocrjobs.history(st.db, q="CERSTVE jahody")["items"]] == ["Sleva na čerstvé jahody"]
    assert [x["id"] for x in ocrjobs.history(st.db, q="repy stavnate")["items"]] == [hid]
    assert ocrjobs.history(st.db, q="jahody repy")["total"] == 0
    assert ocrjobs.history(st.db, ["failed"], q="jahody")["total"] == 0
    p = ocrjobs.history(st.db, limit=2, offset=3)
    assert p["total"] == 4 and len(p["items"]) == 1
    assert len(ocrjobs.history(st.db, limit=0)["items"]) == 1 and len(ocrjobs.history(st.db, limit=9999)["items"]) == 4


def pics(st):
    d = ocrjobs.pictures_dir(st.data)
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_prune_removes_oldest_with_pictures(st):
    ids = add_done(st, n=5)
    running = add_done(st, state="running")
    orig = st.settings.get
    st.settings.get = lambda k, d=None: 2 if k == "ocr_history_max" else orig(k, d)
    assert ocrjobs.prune(st) == 3
    left = {r["id"] for r in st.db.query("select id from ocr_jobs")}
    assert left == {ids[3], ids[4], running[0]}
    assert pics(st) == sorted(f"{i}.jpg" for i in left)
    assert ocrjobs.prune(st) == 0


def test_delete_removes_files_but_not_running(st):
    a, b = add_done(st, n=2)
    (r,) = add_done(st, state="running")
    with st.db.conn() as c:
        c.execute("insert into ocr_corrections(job_id,before,after,created_at) values(?,?,?,0)", (a, "x", "y"))
    assert ocrjobs.delete(st, [a, r, 12345, "x", True]) == 1                     # type: ignore[list-item]
    assert pics(st) == sorted([f"{b}.jpg", f"{r}.jpg"])
    assert st.db.query("select * from ocr_corrections") == []
    assert ocrjobs.delete(st, []) == 0


def test_retry(st):
    iid = add_item(st)
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])
    jid = st.db.query("select id from ocr_jobs")[0]["id"]
    assert ocrjobs.retry(st, jid) is False                                       # čekající se neopakuje
    with st.db.conn() as c:
        c.execute("update ocr_jobs set state='failed', error='x'")
    assert ocrjobs.retry(st, jid) is True
    assert ocrjobs.retry(st, jid) is False                                       # stejný zdroj už čeká
    rows = st.db.query("select * from ocr_jobs order by id")
    assert len(rows) == 2 and rows[1]["state"] == "queued" and rows[1]["source_ref"] == str(iid)
    assert rows[1]["picture"] == f"{rows[1]['id']}.jpg" and rows[1]["error"] is None
    assert pics(st) == sorted(f"{r['id']}.jpg" for r in rows)
    assert ocrjobs.retry(st, 9999) is False


def test_relearn(st, fake_ocr):
    (jid,) = add_done(st, corrected="Sleva 50")
    assert ocrjobs.relearn(st, jid) == "r0+plain"
    assert fake_ocr.relearn == [("", "Sleva 50", jid)]
    assert fake_ocr.read[0]["all"] is True and fake_ocr.read[0]["order"] == list(ocr.VARIANTS)
    assert fake_ocr.read[0]["stop_early"] is False
    (nocorr,) = add_done(st)
    assert ocrjobs.relearn(st, nocorr) is None and ocrjobs.relearn(st, 9999) is None


# --- opravy z review --------------------------------------------------------------------------------------
def test_preparing_row_hidden_and_never_claimed(st, fake_ocr):
    """Řádek `preparing` (bez obrázku) worker nevezme, fronta ani historie ho nevypíše; čerstvý zůstane, starý se při startu smaže."""
    now = time.time()
    with st.db.conn() as c:
        fresh = c.execute("insert into ocr_jobs(source_kind,source_ref,source_key,state,created_at) values('file','/a.jpg','','preparing',?)", (now,)).lastrowid
        old = c.execute("insert into ocr_jobs(source_kind,source_ref,source_key,state,created_at) values('file','/b.jpg','','preparing',?)", (now - 3600,)).lastrowid
    d = ocrjobs.pictures_dir(st.data)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{old}.jpg").write_bytes(JPEG)
    assert ocrjobs.queue_list(st.db) == [] and ocrjobs.history(st.db)["total"] == 0
    assert ocrjobs.history(st.db, ["preparing"])["total"] == 0
    assert ocrjobs.delete(st, [fresh]) == 0
    asyncio.run(run_until(st, lambda: False, timeout=0.5))
    assert fake_ocr.read == []
    assert [r["id"] for r in st.db.query("select id from ocr_jobs")] == [fresh]
    assert st.db.query("select state from ocr_jobs")[0]["state"] == "preparing"
    assert not (d / f"{old}.jpg").exists()


def test_row_is_preparing_while_picture_is_stored_and_failure_leaves_nothing(st, monkeypatch):
    iid = add_item(st)
    seen = []
    real = ocrjobs._store_picture

    def spy(st_, src, jid, kind=None):
        seen.append((st_.db.query("select state, picture from ocr_jobs where id=?", (jid,))[0], ocrjobs.queue_list(st_.db)))
        return real(st_, src, jid, kind)
    monkeypatch.setattr(ocrjobs, "_store_picture", spy)
    assert ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])["added"] == 1
    assert seen[0][0]["state"] == "preparing" and seen[0][0]["picture"] is None and seen[0][1] == []
    row = st.db.query("select state, picture from ocr_jobs")[0]
    assert (row["state"], row["picture"]) == ("queued", f"{st.db.query('select id from ocr_jobs')[0]['id']}.jpg")
    # selhání kopie: žádný řádek ani soubor, ani při výjimce
    iid2 = add_item(st, name="9.jpg", source_id=8)

    def boom(*a):
        raise OSError("disk")
    monkeypatch.setattr(ocrjobs, "_store_picture", boom)
    r = ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid2}])
    assert r["added"] == 0 and len(r["errors"]) == 1
    assert len(st.db.query("select * from ocr_jobs")) == 1


def test_enqueue_same_source_during_preparing_is_skipped(st, monkeypatch):
    iid = add_item(st)
    real = ocrjobs._store_picture
    inner = {}

    def slow(st_, src, jid, kind=None):
        inner["r"] = ocrjobs.enqueue(st_, [{"kind": "catalog", "ref": iid}])
        return real(st_, src, jid, kind)
    monkeypatch.setattr(ocrjobs, "_store_picture", slow)
    assert ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])["added"] == 1
    assert (inner["r"]["added"], inner["r"]["skipped"]) == (0, 1)
    assert len(st.db.query("select * from ocr_jobs")) == 1


def test_concurrent_enqueue_gives_one_row(st):
    iid = add_item(st)
    barrier = threading.Barrier(4)
    out = []

    def go():
        barrier.wait()
        out.append(ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}]))
    ts = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(r["added"] for r in out) == 1 and sum(r["skipped"] for r in out) == 3
    assert len(st.db.query("select * from ocr_jobs")) == 1


def test_worker_order_none_without_profile(st, fake_ocr):
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st)}])
    asyncio.run(run_until(st, lambda: st.db.query("select 1 from ocr_jobs where state='done'")))
    assert fake_ocr.read[0]["order"] is None and fake_ocr.read[0]["all"] is True
    # zdroj bez klíče (soubor) nemá profil nikdy
    f = st.data / "x.jpg"
    f.write_bytes(JPEG)
    ocrjobs.enqueue(st, [{"kind": "file", "ref": str(f)}])
    asyncio.run(run_until(st, lambda: len(st.db.query("select 1 from ocr_jobs where state='done'")) == 2))
    assert fake_ocr.read[1]["order"] is None


def test_relearn_only_one_at_a_time(st, fake_ocr):
    (jid,) = add_done(st, corrected="Sleva 50")
    assert ocrjobs._RELEARN_LOCK.acquire(blocking=False)
    try:
        assert ocrjobs.relearn(st, jid) is None
    finally:
        ocrjobs._RELEARN_LOCK.release()
    assert fake_ocr.read == []
    assert ocrjobs.relearn(st, jid) == "r0+plain"
    assert ocrjobs._RELEARN_LOCK.acquire(blocking=False)                       # po dokončení je zámek volný
    ocrjobs._RELEARN_LOCK.release()


@pytest.fixture
def fake_ffmpeg(tmp_path, monkeypatch):
    log_file = tmp_path / "argv.txt"
    exe = tmp_path / "ffmpeg"
    exe.write_text(f'#!/bin/sh\necho "$@" >> "{log_file}"\nfor a; do last="$a"; done\nprintf \'\\377\\330\\377small\' > "$last"\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(ocrjobs, "_ffmpeg", lambda st_: str(exe))
    return log_file


def test_big_picture_is_reencoded_with_ffmpeg(st, fake_ffmpeg):
    iid = add_item(st, thumb=JPEG + b"x" * (3 * 1024 * 1024))
    assert ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])["added"] == 1
    argv = fake_ffmpeg.read_text()
    assert "scale='min(iw,1920)':-2" in argv and "-q:v 3" in argv
    row = st.db.query("select * from ocr_jobs")[0]
    assert (ocrjobs.pictures_dir(st.data) / row["picture"]).read_bytes() == b"\xff\xd8\xffsmall"
    assert pics(st) == [row["picture"]]


def test_wide_jpeg_is_reencoded_small_jpeg_is_copied(st, fake_ffmpeg):
    def jpeg_w(w):
        sof = b"\xff\xc0\x00\x11\x08\x04\x00" + w.to_bytes(2, "big") + b"\x03" + b"\x00" * 9
        return b"\xff\xd8\xff\xe0\x00\x04ab" + sof + b"x" * 100
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st, thumb=jpeg_w(4000), name="5.jpg", source_id=1)}])
    assert fake_ffmpeg.exists()
    fake_ffmpeg.unlink()
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st, thumb=jpeg_w(800), name="6.jpg", source_id=2)}])
    assert not fake_ffmpeg.exists()


def test_big_jpeg_without_ffmpeg_is_copied_png_fails(st, monkeypatch):
    monkeypatch.setattr(ocrjobs, "_ffmpeg", lambda st_: None)
    big = JPEG + b"x" * (3 * 1024 * 1024)
    assert ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st, thumb=big)}])["added"] == 1
    r = ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st, thumb=PNG, name="2.png", source_id=3)}])
    assert r["added"] == 0 and len(r["errors"]) == 1


def test_job_out_picture_url_has_version(st):
    out = ocrjobs.job_out({"id": 5, "picture": "5.jpg", "created_at": 1234.9})
    assert out["picture_url"] == "/api/ocr/picture/5?v=1234"
    assert ocrjobs.job_out({"id": 5, "picture": "5.jpg", "created_at": None})["picture_url"] == "/api/ocr/picture/5?v=0"
    assert ocrjobs.job_out({"id": 5, "picture": None, "created_at": 1})["picture_url"] is None


def test_cancelled_job_does_not_count_rule_usage(st, fake_ocr):
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": add_item(st)}])
    jid = st.db.query("select id from ocr_jobs")[0]["id"]
    fake_ocr.hook = lambda: ocrjobs.cancel(st.db, jid)
    asyncio.run(run_until(st, lambda: fake_ocr.read, timeout=3))
    time.sleep(0.2)
    assert fake_ocr.rules == [] and st.db.query("select state from ocr_jobs")[0]["state"] == "cancelled"
    # i přímé volání _finish na zrušené položce pravidla nepoužije
    w = ocrjobs.OcrWorker(st)
    res = ocr.OcrResult("a", 50.0, 0, "r0+plain")
    assert w._finish(st.db.query("select * from ocr_jobs")[0], res, [res]) is False and fake_ocr.rules == []


def test_current_text_and_confidence_from_same_row(st):
    assert ocrjobs.current(st) == {"picture": None, "text": "", "confidence": None}
    st.db.kv_set("ocr_text", "záloha")
    assert ocrjobs.current(st)["text"] == "záloha"
    with st.db.conn() as c:
        c.execute("insert into ocr_jobs(source_kind,source_ref,state,text,confidence,finished_at,created_at) values('file','/a','done','první',80,1,1)")
        c.execute("insert into ocr_jobs(source_kind,source_ref,state,text,confidence,finished_at,created_at) values('file','/b','done','druhý',60,2,2)")
    assert ocrjobs.current(st) == {"picture": None, "text": "druhý", "confidence": 60}
