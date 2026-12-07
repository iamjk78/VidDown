"""Učení z ručních oprav (menu OCR, sekce 32 plánu): pravidla záměn a profily variant podle zdroje.

Pravidla platí jen pro nová čtení; starý záznam se opravou nemění.

Bezpečnostní zásady pravidel:
- Do pravidla se nikdy nedostane mezera ani zalomení řádku (záměna „a b“ → „ab“ by pak slepovala slova).
- Vložení (prázdné src) se ignoruje, vynechání (prázdné dst) jen u znaků, které nejsou písmeno ani číslice („|“, „_“).
- Kontext „word“ platí jen mezi dvěma písmeny, „number“ jen mezi dvěma číslicemi, „any“ všude.
- Pravidlo „any“ s písmeny či číslicemi v src je nebezpečné (rozbilo by běžná slova), proto se použije až při
  hits >= min_hits + 1 (jedna oprava navíc); pravidla „any“ z nealfanumerických znaků stačí na min_hits.
"""
from __future__ import annotations

import difflib
import json
import re
import time

CONTEXTS = ("word", "number", "any")       # záměna uvnitř slova z písmen, uvnitř čísla, kdekoli
MAX_SPAN = 3                               # nejdelší src i dst jednoho pravidla (znaků)
_LETTER = r"[^\W\d_]"                      # písmeno (Unicode)


def _is_letter(ch: str) -> bool:
    return bool(ch) and ch.isalpha()


def _is_digit(ch: str) -> bool:
    return bool(ch) and ch.isdigit()


def _context(before: str, i1: int, i2: int) -> str:
    """Kontext podle sousedních znaků původního (přečteného) textu kolem úseku before[i1:i2]."""
    left = before[i1 - 1] if i1 > 0 else ""
    right = before[i2] if i2 < len(before) else ""
    if _is_letter(left) and _is_letter(right):
        return "word"
    if _is_digit(left) and _is_digit(right):
        return "number"
    return "any"


def align(before: str, after: str) -> list[tuple[str, str, str]]:
    """Záměny mezi přečteným a opraveným textem: [(src, dst, ctx)]. Zvládne i různou délku (vložení, vynechání)."""
    out: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(src: str, dst: str, i1: int, i2: int) -> None:
        if not src or src == dst or any(c.isspace() for c in src + dst):
            return
        if src.lower() == dst.lower():          # čistě změna velikosti písmen se nikdy neučí (rozbila by VELKÁ písmena)
            return
        rule = (src, dst, _context(before, i1, i2))
        if rule not in seen:
            seen.add(rule)
            out.append(rule)

    sm = difflib.SequenceMatcher(None, before, after, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        src, dst = before[i1:i2], after[j1:j2]
        if tag == "replace":
            if len(src) == len(dst):
                for k in range(len(src)):
                    add(src[k], dst[k], i1 + k, i1 + k + 1)
            elif len(src) <= MAX_SPAN and len(dst) <= MAX_SPAN:
                add(src, dst, i1, i2)
        elif tag == "delete":
            if len(src) <= MAX_SPAN and not any(c.isalnum() for c in src):
                add(src, "", i1, i2)
        # insert (prázdné src) se ignoruje
    return out


def _rule_row(r) -> dict:
    return {k: r[k] for k in ("id", "src", "dst", "ctx", "hits", "applied", "enabled")}


def record_correction(db, job_id: int, after: str, settings=None) -> dict:
    """Uloží ruční opravu (ocr_jobs.corrected_text/at, ocr_corrections) a započítá pravidla. Vrací {rules_new, rules_hit}.

    „Před“ je text, který uživatel viděl (`text`); `text` ani `raw_text` se nemění. Stejný text jako před opravou se
    uloží, ale pravidla nevzniknou. Opakovaná oprava téže úlohy se počítá znovu (každá oprava je další potvrzení);
    dvojice (pravidlo, úloha) se započítá nejvýš jednou: pravidla, která už vyšla z dřívějších oprav téže úlohy
    (align(before, after) uložených řádků ocr_corrections), se znovu nepočítají (uložení téhož textu podruhé nic
    nepřidá; jedna úloha tak nikdy sama neaktivuje pravidlo). `settings` se zatím nepoužívá (práh řeší až apply_rules)."""
    if after is None or not str(after).strip():
        raise ValueError("Opravený text nesmí být prázdný.")
    after = str(after)
    now = time.time()
    new: list[dict] = []
    hit: list[dict] = []
    with db.conn() as c:
        job = c.execute("select id, text from ocr_jobs where id=?", (job_id,)).fetchone()
        if job is None:
            raise ValueError(f"OCR úloha {job_id} neexistuje.")
        before = job["text"] or ""
        rules = [] if before == after else align(before, after)
        c.execute("begin immediate")
        try:
            if rules:
                # pravidla, která už tato úloha dříve potvrdila (řádky zapsané před touto opravou)
                done: set[tuple[str, str, str]] = set()
                for old in c.execute("select before, after from ocr_corrections where job_id=?", (job_id,)).fetchall():
                    ob, oa = old["before"] or "", old["after"] or ""
                    if ob != oa:
                        done.update(align(ob, oa))
                rules = [r for r in rules if r not in done]
            c.execute("update ocr_jobs set corrected_text=?, corrected_at=? where id=?", (after, now, job_id))
            c.execute("insert into ocr_corrections(job_id, before, after, created_at) values(?,?,?,?)",
                      (job_id, before, after, now))
            for src, dst, ctx in rules:
                row = c.execute("select id from ocr_rules where src=? and dst=? and ctx=?", (src, dst, ctx)).fetchone()
                if row is None:
                    c.execute("insert into ocr_rules(src, dst, ctx, hits, applied, enabled, created_at, updated_at) "
                              "values(?,?,?,1,0,1,?,?)", (src, dst, ctx, now, now))
                    bucket = new
                else:
                    c.execute("update ocr_rules set hits=hits+1, updated_at=? where id=?", (now, row["id"]))
                    bucket = hit
                r = c.execute("select * from ocr_rules where src=? and dst=? and ctx=?", (src, dst, ctx)).fetchone()
                bucket.append(_rule_row(r))
            c.execute("commit")
        except Exception:
            if c.in_transaction:
                c.execute("rollback")
            raise
    return {"rules_new": new, "rules_hit": hit}


def is_active(rule: dict, min_hits: int) -> bool:
    """Jediné místo s podmínkou aktivity pravidla: zapnuté, hits >= min_hits a u „any“ s písmenem/číslicí v src
    ještě o jednu opravu víc (viz hlavička modulu)."""
    if not rule.get("enabled") or not rule.get("src"):
        return False
    need = int(min_hits)
    if rule.get("ctx") == "any" and any(ch.isalnum() for ch in rule["src"]):
        need += 1
    return int(rule.get("hits") or 0) >= need


def active_rules(db, min_hits: int = 2) -> list[dict]:
    """Aktivní pravidla podle is_active (zapnutá, dost potvrzení)."""
    with db.conn() as c:
        rows = c.execute("select * from ocr_rules where enabled=1 and hits>=? order by id", (int(min_hits),)).fetchall()
    return [r for r in map(_rule_row, rows) if is_active(r, min_hits)]


def _pattern(rule: dict) -> re.Pattern:
    src = re.escape(rule["src"])
    if rule["ctx"] == "word":
        return re.compile(rf"(?<={_LETTER}){src}(?={_LETTER})")
    if rule["ctx"] == "number":
        return re.compile(rf"(?<=\d){src}(?=\d)")
    return re.compile(src)


def apply_rules(db, text: str, min_hits: int = 2) -> tuple[str, list[int]]:
    """Použije aktivní pravidla na nově přečtený text. Vrací (text, id použitých pravidel) a zvýší jejich `applied`.

    Nejdřív nejdelší src. Pravidlo „any“ s písmeny/číslicemi v src potřebuje hits >= min_hits + 1 (viz hlavička)."""
    if not text:
        return text, []
    rules = []
    for r in active_rules(db, min_hits):
        if r["ctx"] not in CONTEXTS or not r["src"]:
            continue
        rules.append(r)
    rules.sort(key=lambda r: (-len(r["src"]), r["id"]))
    used: list[int] = []
    counts: dict[int, int] = {}
    for r in rules:
        text, n = _pattern(r).subn(lambda _m, d=r["dst"]: d, text)
        if n:
            used.append(r["id"])
            counts[r["id"]] = n
    if counts:
        with db.conn() as c:
            for rid, n in counts.items():
                c.execute("update ocr_rules set applied=applied+? where id=?", (n, rid))
    return text, used


def variant_order(db, source_key: str | None, variants: list[str]) -> list[str]:
    """Pořadí variant pro zdroj: nejdřív ty, které u něj nejčastěji vyhrály, ostatní v původním pořadí."""
    if not source_key:
        return list(variants)
    with db.conn() as c:
        rows = c.execute("select variant, tries, wins, conf_sum from ocr_profiles where source_key=? and tries>0",
                         (source_key,)).fetchall()
    stats = {r["variant"]: (r["wins"], r["conf_sum"] / r["tries"]) for r in rows}
    known = [v for v in variants if v in stats]
    known.sort(key=lambda v: (-stats[v][0], -stats[v][1]))      # stabilní řazení: shoda = původní pořadí
    return known + [v for v in variants if v not in stats]


def record_variants(db, source_key: str | None, results: list, chosen) -> None:
    """Zapíše do ocr_profiles pokusy (tries, conf_sum) a výhru vybrané varianty."""
    if not source_key:
        return
    with db.conn() as c:
        c.execute("begin immediate")
        try:
            for r in results or []:
                c.execute("insert into ocr_profiles(source_key, variant, tries, wins, conf_sum) values(?,?,1,0,?) "
                          "on conflict(source_key, variant) do update set tries=tries+1, conf_sum=conf_sum+excluded.conf_sum",
                          (source_key, r.variant, float(r.confidence or 0)))
            if chosen is not None:
                c.execute("insert into ocr_profiles(source_key, variant, tries, wins, conf_sum) values(?,?,0,1,0) "
                          "on conflict(source_key, variant) do update set wins=wins+1", (source_key, chosen.variant))
            c.execute("commit")
        except Exception:
            if c.in_transaction:
                c.execute("rollback")
            raise


def relearn_variant(db, source_key: str | None, results: list, corrected: str, job_id: int | None = None) -> str | None:
    """Po opravě: varianta, jejíž text je nejpodobnější opravě, dostane výhru. Vrací ji (nebo None).

    Počítá se jen `wins`, `tries` se NEzvyšuje: tries a conf_sum patří původnímu čtení (record_variants) a
    variant_order z nich počítá průměrnou jistotu; přičtení tries by ji zředilo.
    Je-li zadáno `job_id` (volat až po record_correction), výhra se přičte jen u první opravy dané úlohy
    (v ocr_corrections je právě jeden řádek) - opakované opravy téže úlohy výhry nenafukují.
    Bez `job_id` se výhra přičte vždy (původní chování; bez změny schématu nelze jinak poznat opakování)."""
    if job_id is not None:
        with db.conn() as c:
            n = c.execute("select count(*) n from ocr_corrections where job_id=?", (job_id,)).fetchone()["n"]
        if n > 1:
            return None
    if not results or not (corrected or "").strip():
        return None

    def score(r):
        ratio = difflib.SequenceMatcher(None, r.text or "", corrected, autojunk=False).ratio()
        return (ratio, r.confidence or 0)

    best = max(results, key=score)
    if source_key:
        with db.conn() as c:
            c.execute("insert into ocr_profiles(source_key, variant, tries, wins, conf_sum) values(?,?,0,1,0) "
                      "on conflict(source_key, variant) do update set wins=wins+1", (source_key, best.variant))
    return best.variant
