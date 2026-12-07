"""Menu OCR, fáze 0: migrace 13 (tabulky fronty, oprav, pravidel a profilů) a nastavení."""
import sqlite3

import pytest

from viddown.config import DEFAULTS, OCR_PLACES, Settings
from viddown.db import DB


def test_migration_13_creates_ocr_tables(tmp_path):
    db = DB(tmp_path / "viddown.db")
    assert db.query("pragma user_version")[0]["user_version"] >= 13
    cols = lambda t: {r["name"] for r in db.query(f"pragma table_info({t})")}  # noqa: E731
    assert {"source_kind", "source_ref", "source_key", "picture", "state", "raw_text", "text", "confidence", "dropped",
            "variant", "rules_applied", "corrected_text", "corrected_at", "error", "created_at", "started_at", "finished_at"} <= cols("ocr_jobs")
    assert {"job_id", "before", "after", "created_at"} <= cols("ocr_corrections")
    assert {"src", "dst", "ctx", "hits", "applied", "enabled"} <= cols("ocr_rules")
    assert {"source_key", "variant", "tries", "wins", "conf_sum"} <= cols("ocr_profiles")


def test_rule_is_unique_per_src_dst_ctx(tmp_path):
    db = DB(tmp_path / "viddown.db")
    with db.conn() as c:
        c.execute("insert into ocr_rules(src, dst, ctx) values('3','e','word')")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("insert into ocr_rules(src, dst, ctx) values('3','e','word')")
        c.execute("insert into ocr_rules(src, dst, ctx) values('3','e','number')")      # jiný kontext je jiné pravidlo


def test_ocr_settings_defaults_and_validation(tmp_path):
    assert DEFAULTS["ocr_places"] == ["catalog"] and DEFAULTS["ocr_variants"] is True
    s = Settings(tmp_path / "settings.json")
    assert s.update({"ocr_places": ["queue", "catalog", "queue"]})["ocr_places"] == ["queue", "catalog"]
    assert set(OCR_PLACES) == {"catalog", "queue", "history", "subs"}
    for bad in ({"ocr_places": ["nekde"]}, {"ocr_history_max": 10}, {"ocr_history_max": 9000}, {"ocr_rule_hits": 1}, {"ocr_rule_hits": 6}):
        with pytest.raises(ValueError):
            s.update(bad)
    assert s.update({"ocr_history_max": 200, "ocr_rule_hits": 3})["ocr_rule_hits"] == 3


def test_restore_moves_existing_ocr_pictures_aside(tmp_path):
    """Obnova ze zálohy: dosavadní obrázky OCR patří ke staré databázi, odsunou se do before-*/ (jinak by obnovené záznamy
    se stejným id ukazovaly cizí obrázek); obrázky ze zálohy se obnoví."""
    from viddown import backup
    src = tmp_path / "src"
    (src / "ocr" / "pictures").mkdir(parents=True)
    DB(src / "viddown.db")
    (src / "ocr" / "pictures" / "1.jpg").write_bytes(b"ZALOHA")
    zip_path = backup.create(src, tmp_path / "z.zip", include_thumbs=True, encrypt=False)
    dst = tmp_path / "dst"
    (dst / "ocr" / "pictures").mkdir(parents=True)
    DB(dst / "viddown.db")
    (dst / "ocr" / "pictures" / "1.jpg").write_bytes(b"CIZI")
    (dst / "ocr" / "pictures" / "2.jpg").write_bytes(b"CIZI2")
    res = backup.apply(dst, zip_path)
    assert (dst / "ocr" / "pictures" / "1.jpg").read_bytes() == b"ZALOHA"
    assert not (dst / "ocr" / "pictures" / "2.jpg").exists()
    from pathlib import Path
    assert (Path(res["before"]) / "ocr-pictures" / "2.jpg").read_bytes() == b"CIZI2"


def test_restore_without_pictures_leaves_no_foreign_pictures(tmp_path):
    from viddown import backup
    src = tmp_path / "src"
    src.mkdir()
    DB(src / "viddown.db")
    zip_path = backup.create(src, tmp_path / "z.zip", include_thumbs=False, encrypt=False)
    dst = tmp_path / "dst"
    (dst / "ocr" / "pictures").mkdir(parents=True)
    DB(dst / "viddown.db")
    (dst / "ocr" / "pictures" / "5.jpg").write_bytes(b"CIZI")
    backup.apply(dst, zip_path)
    assert not (dst / "ocr" / "pictures" / "5.jpg").exists()
