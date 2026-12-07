"""Katalog, text v miniaturách (OCR, experimentální): čtení přes tesseract, uložení, hledání a filtr, nastavení vypnuto."""
import asyncio
import shutil
import stat

import pytest

from tests.test_catalog import e, fake  # noqa: F401  (fixtura podvržených yt-dlp)
from tests.test_catalog_details import St as DSt, make  # noqa: F401
from viddown import catalog, catalogdetails as cd, ocr

TSV_HEAD = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"


def word(block, line, conf, text):
    return f"5\t1\t{block}\t1\t{line}\t1\t0\t0\t10\t10\t{conf}\t{text}\n"


@pytest.fixture
def st(data):
    s = DSt(data)
    s.settings.update({"catalog_ocr": True})
    return s


@pytest.fixture
def items(st, fake):
    make(st, fake, [e("a"), e("b"), e("c")])
    with st.db.conn() as c:
        c.execute("update catalog_items set detail_state='done'")
    return {r["key"].rsplit(" ", 1)[-1]: r["id"] for r in st.db.query("select id, key from catalog_items")}


def set_ocr(st, iid, text):
    with st.db.conn() as c:
        c.execute("update catalog_items set ocr_text=?, ocr_norm=? where id=?", (text, catalog.norm(text), iid))


# --- čtení a skládání řádků ------------------------------------------------------------------------

def test_words_are_grouped_into_lines_and_low_confidence_is_dropped():
    tsv = (TSV_HEAD + word(1, 1, 96, "Hello") + word(1, 1, 90, "World")
           + word(1, 2, 35, "šum") + word(1, 2, 88, "Další") + word(1, 3, 95, "|") + word(2, 1, 92, "Café"))
    assert ocr.words_to_text(tsv) == "Hello World\nDalší\nCafé"


def test_empty_or_unreadable_output_gives_empty_text():
    assert ocr.words_to_text(TSV_HEAD) == ""
    assert ocr.words_to_text(TSV_HEAD + word(1, 1, -1, "x")) == ""


def test_langs_picks_only_installed_preferred_languages(tmp_path, monkeypatch):
    exe = tmp_path / "fake-tesseract"
    exe.write_text("#!/bin/sh\necho 'List of available languages (3):'\necho eng\necho ces\necho deu\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(ocr, "_langs", {})
    assert ocr.langs(str(exe)) == "ces+eng"


def test_langs_without_any_preferred_language_is_none(tmp_path, monkeypatch):
    exe = tmp_path / "fake-tesseract"
    exe.write_text("#!/bin/sh\necho 'List of available languages (1):'\necho deu\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(ocr, "_langs", {})
    assert ocr.langs(str(exe)) is None


def test_recognize_missing_file_is_an_ocr_error(tmp_path):
    with pytest.raises(ocr.OcrError):
        ocr.recognize(tmp_path / "1.jpg", "tesseract", "eng")


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract není nainstalovaný")
def test_real_tesseract_reads_a_rendered_word(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg chybí pro vytvoření testovacího obrázku")
    import subprocess
    img = tmp_path / "1.png"
    try:
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=white:s=640x200",
                        "-vf", "drawtext=font=Helvetica:text='VIDDOWN TEST':fontsize=64:x=20:y=60:fontcolor=black",
                        "-frames:v", "1", str(img)], check=True, capture_output=True)
    except subprocess.CalledProcessError:
        pytest.skip("ffmpeg nemá drawtext (písmo), testovací obrázek nelze vytvořit")
    lang = ocr.langs(shutil.which("tesseract")) or "eng"
    text = ocr.recognize(img, shutil.which("tesseract"), lang)
    if not text:
        pytest.skip("drawtext tu není dostupný (písmo), test nelze ověřit")
    assert "VIDDOWN" in text.upper()


# --- uložení, hledání a filtr -----------------------------------------------------------------------

def test_migration_adds_ocr_columns(st):
    cols = {r["name"] for r in st.db.query("pragma table_info(catalog_items)")}
    assert {"ocr_text", "ocr_norm"} <= cols


def test_setting_is_off_by_default():
    from viddown.config import DEFAULTS
    assert DEFAULTS["catalog_ocr"] is False


def test_search_finds_text_from_thumbnail_only_when_enabled(st, items):
    set_ocr(st, items["b"], "Slevová akce ČERVEN")
    hit = lambda on: [r["id"] for r in catalog.query_items(st.db, q="cerven", ocr_on=on)["items"]]  # noqa: E731
    assert hit(True) == [items["b"]]                   # diakritika i velikost písmen se ignorují
    assert hit(False) == []                     # vypnuto: text z náhledů se nehledá


def test_ocr_filter_yes_and_no(st, items):
    set_ocr(st, items["a"], "text")
    with st.db.conn() as c:
        c.execute("update catalog_items set ocr_text='', ocr_norm='' where id=?", (items["b"],))   # přečteno, bez textu
    ids = lambda f, on=True: sorted(r["id"] for r in catalog.query_items(st.db, ocr=f, ocr_on=on)["items"])  # noqa: E731
    a, b, c = items["a"], items["b"], items["c"]
    assert ids(["yes"]) == [a]
    assert ids(["no"]) == [b]                   # nepřečtená položka „c“ se do „bez textu“ nepočítá
    assert ids(["yes", "no"]) == sorted([a, b, c])
    assert ids(["yes"], on=False) == sorted([a, b, c])   # vypnuto: filtr se nepoužije


def test_bulk_selection_by_filter_uses_the_same_text_rules(st, items):
    set_ocr(st, items["c"], "slevy")
    spec = {"filter": {"q": "slevy"}}
    assert catalog.select_ids(st.db, spec, ocr_on=True) == [items["c"]]
    assert catalog.select_ids(st.db, spec, ocr_on=False) == []


def test_item_output_carries_the_text(st, items):
    set_ocr(st, items["a"], "Nadpis")
    out = {i["id"]: i for i in catalog.query_items(st.db)["items"]}
    assert out[items["a"]]["ocr"] == "Nadpis"
    assert out[items["b"]]["ocr"] is None


# --- smyčka čtení -----------------------------------------------------------------------------------

def test_pending_ocr_skips_items_without_thumbnail_and_marks_them(st, items):
    with st.db.conn() as c:
        c.execute("update catalog_items set thumb_file='1.jpg' where id=?", (items["a"],))
        c.execute("update catalog_items set thumb_file='' where id=?", (items["b"],))
    w = cd.DetailWorker(st)
    rows = w.pending_ocr(10)
    assert [r["id"] for r in rows] == [items["a"]]
    marked = st.db.query("select ocr_text from catalog_items where id=?", (items["b"],))[0]["ocr_text"]
    assert marked == ""                         # miniatura selhala: označí se jako bez textu, nečte se znovu


def test_ocr_one_stores_text_and_failure_becomes_empty(st, items, monkeypatch):
    folder = catalog.thumbs_dir(st.data, st.settings)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "1.jpg").write_bytes(b"x")
    with st.db.conn() as c:
        c.execute("update catalog_items set thumb_file='1.jpg' where id=?", (items["a"],))
        c.execute("update catalog_items set thumb_file='2.jpg' where id=?", (items["b"],))
    (folder / "2.jpg").write_bytes(b"y")

    def fake_recognize(path, exe, lang, ffmpeg=None):
        if path.name == "2.jpg":
            raise ocr.OcrError("nečitelné")
        return "Přečtený text"
    monkeypatch.setattr(ocr, "recognize", fake_recognize)
    w = cd.DetailWorker(st)
    asyncio.run(w._ocr_one({"id": items["a"], "thumb_file": "1.jpg"}, "tesseract", "ces+eng"))
    asyncio.run(w._ocr_one({"id": items["b"], "thumb_file": "2.jpg"}, "tesseract", "ces+eng"))
    got = {r["id"]: r for r in st.db.query("select id, ocr_text, ocr_norm from catalog_items")}
    assert got[items["a"]]["ocr_text"] == "Přečtený text" and got[items["a"]]["ocr_norm"] == "precteny text"
    assert got[items["b"]]["ocr_text"] == ""
    assert w.pending_ocr(10) == []              # hotové položky se nečtou znovu
