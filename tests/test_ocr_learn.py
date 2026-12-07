"""Testy učení z oprav OCR (ocrlearn)."""
import pytest

from viddown import ocrlearn as L
from viddown.db import DB
from viddown.ocr import OcrResult


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "viddown.db")


def job(db, text, raw=None):
    with db.conn() as c:
        return c.execute("insert into ocr_jobs(source_kind, source_ref, state, text, raw_text) values('file','x','done',?,?)",
                         (text, raw or text)).lastrowid


def rules(db):
    return db.query("select * from ocr_rules order by id")


def test_align_basics():
    assert L.align("Sl3vova akce", "Slevova akce") == [("3", "e", "word")]
    assert L.align("a 3 b", "a e b") == [("3", "e", "any")]
    assert L.align("12O4", "1204") == [("O", "0", "number")]
    assert L.align("0K", "OK") == [("0", "O", "any")]
    assert L.align("o", "0") != L.align("O", "0")        # velikost písmen rozhoduje


def test_align_multichar_noise_insert():
    assert L.align("modernu", "modemu") == [("rn", "m", "word")]
    assert L.align("rnama", "mama") == [("rn", "m", "any")]
    assert L.align("ab|cd", "abcd") == [("|", "", "word")]
    assert L.align("abcd", "abXcd") == []                 # vložení se ignoruje
    assert L.align("abXcd", "abcd") == []                 # vynechání písmene se neučí
    assert L.align("abcdefgh", "abWXYZcd") == []        # příliš dlouhá záměna se ignoruje
    assert L.align("a b", "ab") == []                     # mezera nikdy nevstoupí do pravidla


def test_two_corrections_activate_rule(db):
    j1, j2 = job(db, "Sl3vova akce"), job(db, "Sl3vova nabidka")
    r1 = L.record_correction(db, j1, "Slevova akce")
    assert [r["src"] for r in r1["rules_new"]] == ["3"] and r1["rules_hit"] == []
    assert L.active_rules(db, 2) == []
    r2 = L.record_correction(db, j2, "Slevova nabidka")
    assert r2["rules_new"] == [] and r2["rules_hit"][0]["hits"] == 2
    act = L.active_rules(db, 2)
    assert (act[0]["src"], act[0]["dst"], act[0]["ctx"]) == ("3", "e", "word")


def test_apply_only_word_not_number(db):
    for t in ("Sl3vova akce", "Sl3vova nabidka"):
        L.record_correction(db, job(db, t), t.replace("3", "e"))
    new, used = L.apply_rules(db, "Sl3va 2023 a 1 3 5", 2)
    assert new == "Sleva 2023 a 1 3 5" and len(used) == 1
    assert rules(db)[0]["applied"] == 1


def test_disabled_rule_not_applied(db):
    for t in ("Sl3vova akce", "Sl3vova nabidka"):
        L.record_correction(db, job(db, t), t.replace("3", "e"))
    with db.conn() as c:
        c.execute("update ocr_rules set enabled=0")
    assert L.apply_rules(db, "Sl3va", 2) == ("Sl3va", [])


def test_any_alnum_needs_extra_hit(db):
    with db.conn() as c:
        c.execute("insert into ocr_rules(src,dst,ctx,hits) values('0','O','any',2)")
        c.execute("insert into ocr_rules(src,dst,ctx,hits) values('|','','any',2)")
    assert L.apply_rules(db, "A0 | B", 2) == ("A0  B", [2])
    with db.conn() as c:
        c.execute("update ocr_rules set hits=3 where src='0'")
    assert L.apply_rules(db, "A0", 2)[0] == "AO"


def test_multichar_rule_applied(db):
    for t in ("Sarnek", "Pornel"):
        L.record_correction(db, job(db, t), t.replace("rn", "m"))
    r = [x for x in rules(db) if x["src"] == "rn"]
    assert r and r[0]["hits"] == 2
    assert L.apply_rules(db, "Tarnek", 2)[0] == "Tamek"


def test_noise_deletion_rule(db):
    for t in ("ab|cd", "xy|zz"):
        L.record_correction(db, job(db, t), t.replace("|", ""))
    assert L.apply_rules(db, "ab|cd | ef", 2)[0] == "abcd | ef"      # osamocené „|“ (ctx any) se nemaže


def test_identical_and_insertion_no_rules(db):
    j = job(db, "Ahoj")
    res = L.record_correction(db, j, "Ahoj")
    assert res == {"rules_new": [], "rules_hit": []} and rules(db) == []
    assert db.query("select count(*) n from ocr_corrections")[0]["n"] == 1
    res = L.record_correction(db, j, "Ahojx")
    assert res["rules_new"] == [] and rules(db) == []


def test_empty_and_unknown_rejected(db):
    j = job(db, "Ahoj")
    with pytest.raises(ValueError):
        L.record_correction(db, j, "  \n")
    with pytest.raises(ValueError):
        L.record_correction(db, 999, "x")


def test_corrected_text_stored_text_kept(db):
    j = job(db, "Sl3va", raw="Sl3va raw")
    L.record_correction(db, j, "Sleva")
    r = db.query("select * from ocr_jobs where id=?", (j,))[0]
    assert r["corrected_text"] == "Sleva" and r["corrected_at"] and r["text"] == "Sl3va" and r["raw_text"] == "Sl3va raw"


def test_resave_same_correction_counts_once(db):
    j = job(db, "Sl3vova Pr3ha")
    L.record_correction(db, j, "Slevova Preha")
    r = L.record_correction(db, j, "Slevova Preha")
    assert r == {"rules_new": [], "rules_hit": []}
    assert [x["hits"] for x in rules(db)] == [1]
    assert L.active_rules(db, 2) == []
    L.record_correction(db, j, "Slevova Preha")
    assert [x["hits"] for x in rules(db)] == [1]
    assert L.apply_rules(db, "Pr3ha", 2) == ("Pr3ha", [])
    # změněná oprava téže úlohy přidá jen skutečně nové pravidlo
    L.record_correction(db, j, "Slevova Prxha")
    assert sorted((x["dst"], x["hits"]) for x in rules(db)) == [("e", 1), ("x", 1)]


def test_two_jobs_same_fix_activate(db):
    j1, j2 = job(db, "Sl3va"), job(db, "Sl3va")
    L.record_correction(db, j1, "Sleva")
    L.record_correction(db, j1, "Sleva")
    L.record_correction(db, j2, "Sleva")
    assert rules(db)[0]["hits"] == 2 and len(L.active_rules(db, 2)) == 1


def test_case_only_no_rules(db):
    assert L.align("SLEVA AKCE", "Sleva akce") == []
    assert L.align("0K", "OK") == [("0", "O", "any")]
    assert L.align("l", "1") == [("l", "1", "any")]
    j = job(db, "SLEVA AKCE")
    assert L.record_correction(db, j, "Sleva akce") == {"rules_new": [], "rules_hit": []}
    assert rules(db) == []


def test_is_active():
    def rule(**kw):
        return {"src": "3", "dst": "e", "ctx": "word", "hits": 2, "enabled": 1, **kw}
    assert L.is_active(rule(), 2)
    assert not L.is_active(rule(hits=1), 2)
    assert not L.is_active(rule(enabled=0), 2)
    assert not L.is_active(rule(ctx="any"), 2) and L.is_active(rule(ctx="any", hits=3), 2)
    assert L.is_active(rule(src="|", ctx="any"), 2)
    assert L.is_active(rule(ctx="number"), 2)


def test_relearn_once_per_job(db):
    res = [R("a", 50, "Sl3va"), R("b", 60, "Sleva")]
    j = job(db, "Sl3va")
    L.record_correction(db, j, "Sleva")
    assert L.relearn_variant(db, "k", res, "Sleva", job_id=j) == "b"
    L.record_correction(db, j, "Sleva")
    assert L.relearn_variant(db, "k", res, "Sleva", job_id=j) is None
    p = db.query("select tries, wins from ocr_profiles where source_key='k' and variant='b'")[0]
    assert (p["tries"], p["wins"]) == (0, 1)


def R(variant, conf, text="x"):
    return OcrResult(text=text, confidence=conf, dropped=0, variant=variant)


def test_variant_order(db):
    vs = ["r0+plain", "r0+gray", "r90+plain", "r0+bin"]
    assert L.variant_order(db, "k", vs) == vs
    assert L.variant_order(db, None, vs) == vs
    res = [R("r0+plain", 40), R("r90+plain", 90), R("r0+gray", 70)]
    L.record_variants(db, "k", res, res[1])
    L.record_variants(db, "k", res, res[1])
    L.record_variants(db, "", res, res[1])
    assert L.variant_order(db, "k", vs) == ["r90+plain", "r0+gray", "r0+plain", "r0+bin"]
    assert L.variant_order(db, "k", ["r0+bin", "r0+gray", "zzz"]) == ["r0+gray", "r0+bin", "zzz"]
    assert L.variant_order(db, "other", vs) == vs
    p = db.query("select * from ocr_profiles where source_key='k' and variant='r90+plain'")[0]
    assert (p["tries"], p["wins"], p["conf_sum"]) == (2, 2, 180)
    assert db.query("select count(*) n from ocr_profiles where source_key=''")[0]["n"] == 0


def test_relearn_picks_most_similar(db):
    res = [R("r0+plain", 95, "Sl3va"), R("r90+gray", 60, "Sleva"), R("r0+inv", 80, "xxxx")]
    assert L.relearn_variant(db, "k", res, "Sleva") == "r90+gray"
    assert db.query("select wins from ocr_profiles where source_key='k' and variant='r90+gray'")[0]["wins"] == 1
    assert L.relearn_variant(db, "k", [], "Sleva") is None
