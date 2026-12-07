"""Processed_picture/text.csv: každý přečtený text se přidá nahoru; vymazání nechá soubor prázdný."""
import csv

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.test_ocr_jobs import St, fake_ocr, st  # noqa: F401  (fixtury)
from viddown import ocrjobs, server_ocr


def read_rows(st):
    p = ocrjobs.text_csv_path(st.data)
    with open(p, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f, delimiter=";"))


def test_newest_text_goes_to_top_under_header(data):
    st = St(data)
    ocrjobs.append_text(st.data, 1, "telegram", "první", 91.25)
    ocrjobs.append_text(st.data, 2, "telegram", "druhý\nna dvou řádcích", None)
    rows = read_rows(st)
    assert rows[0] == ocrjobs.TEXT_CSV_HEAD
    assert [r[1] for r in rows[1:]] == ["2", "1"]                      # nejnovější nahoře
    assert rows[1][4] == "druhý\nna dvou řádcích" and rows[1][3] == ""  # víceřádkový text i prázdná jistota
    assert rows[2][3] == f"{91.25:.1f}"
    assert ocrjobs.text_csv_path(st.data).parent == ocrjobs.processed_dir(st.data)


def test_clear_leaves_empty_file_and_next_text_starts_fresh(data):
    st = St(data)
    ocrjobs.append_text(st.data, 1, "telegram", "x", 90)
    assert ocrjobs.clear_text_csv(st.data) is True
    assert ocrjobs.text_csv_path(st.data).read_bytes() == b""
    ocrjobs.append_text(st.data, 5, "telegram", "nový", 88)
    rows = read_rows(st)
    assert [r[1] for r in rows[1:]] == ["5"] and len(rows) == 2


def test_clear_when_missing_is_harmless(data):
    st = St(data)
    assert ocrjobs.clear_text_csv(st.data) is False


def test_api_delete_clears_file(data):
    st = St(data)
    ocrjobs.append_text(st.data, 1, "telegram", "x", 90)
    app = FastAPI()
    server_ocr.register(app, type("S", (), {"db": st.db, "data": st.data, "settings": st.settings, "runner": None})())
    with TestClient(app) as c:
        assert c.delete("/api/ocr/text-csv").json() == {"cleared": True}
    assert ocrjobs.text_csv_path(st.data).read_bytes() == b""


def test_finished_reading_is_written_to_csv_with_worker(st, fake_ocr):
    from tests.test_ocr_jobs import add_item, run_until
    import asyncio
    iid = add_item(st)
    ocrjobs.enqueue(st, [{"kind": "catalog", "ref": iid}])
    asyncio.run(run_until(st, lambda: st.db.query("select 1 from ocr_jobs where state='done'")))
    rows = read_rows(st)
    assert rows[0] == ocrjobs.TEXT_CSV_HEAD and rows[1][4] == "Sleva 50" and rows[1][2] == "catalog"
