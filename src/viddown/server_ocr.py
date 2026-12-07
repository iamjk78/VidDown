"""API menu OCR (sekce 32 plánu): cesty /api/ocr/…  Implementuje agent D; do serveru se registruje přes register(app, S)."""
from __future__ import annotations

import asyncio
import logging
import re
import time

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

from . import ocr, ocrjobs, ocrlearn

log = logging.getLogger("viddown.ocr")

MAX_ID = 2 ** 62                       # větší id nemůže existovat v databázi (stejně jako u katalogu)
MAX_BATCH = 500                        # shodně s ocrjobs.MAX_ITEMS
HISTORY_DEFAULT = ["done", "failed", "cancelled"]
PICTURE_NAME = re.compile(r"[0-9]+\.jpg")


def _valid_id(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 < v < MAX_ID


def _rule_active(r: dict, min_hits: int) -> bool:
    """Lokální záloha k ocrlearn.is_active: zapnuto, hits >= min_hits; pravidlo „any“ s písmeny/číslicemi v src potřebuje o jednu opravu navíc."""
    hits = int(r["hits"])
    if not r["enabled"] or hits < min_hits:
        return False
    if r["ctx"] == "any" and any(ch.isalnum() for ch in r["src"] or "") and hits < min_hits + 1:
        return False
    return True


async def _body(req: Request) -> dict:
    try:
        body = await req.json()
    except ValueError:
        raise HTTPException(400, "Neplatný požadavek.")
    if not isinstance(body, dict):
        raise HTTPException(400, "Neplatný požadavek.")
    return body


def register(app, S) -> None:
    """Přidá cesty /api/ocr/… do aplikace FastAPI. `S` je stav aplikace (db, data, settings)."""
    tasks: set = set()                 # držíme odkazy na běžící doučení, aby je GC nezrušil

    def _row(job_id: int) -> dict | None:
        rows = S.db.query("select * from ocr_jobs where id=?", (job_id,))
        return rows[0] if rows else None

    def _background(coro, job_id: int) -> None:
        t = asyncio.create_task(coro)
        tasks.add(t)

        def done(task: asyncio.Task) -> None:
            tasks.discard(task)
            if not task.cancelled() and task.exception() is not None:
                log.error("Doučení OCR záznamu %s selhalo", job_id, exc_info=task.exception())

        t.add_done_callback(done)

    def _counts() -> dict:
        out = {s: 0 for s in ("queued", "running", "done", "failed", "cancelled")}
        for r in S.db.query("select state, count(*) as n from ocr_jobs group by state"):
            if r["state"] in out:
                out[r["state"]] = r["n"]
        return out

    # --- fronta a stav -------------------------------------------------------------------------
    @app.post("/api/ocr/jobs")
    async def ocr_jobs_add(req: Request):
        """Zařadí zdroje do OCR: {items: [{kind, ref}]} → {added, skipped, errors}."""
        body = await _body(req)
        items = body.get("items")
        if not isinstance(items, list) or not items or len(items) > MAX_BATCH:
            raise HTTPException(400, "Chybí seznam položek.")
        for it in items:
            ref = it.get("ref") if isinstance(it, dict) else None
            if not isinstance(it, dict) or not isinstance(it.get("kind"), str) \
                    or not isinstance(ref, (str, int)) or isinstance(ref, bool):
                raise HTTPException(400, "Neplatná položka.")
            if it["kind"] == "file":                  # libovolný soubor na serveru nesmí jít přes API
                raise HTTPException(400, "Zdroj typu soubor nelze přidat přes API.")
        try:
            return await asyncio.to_thread(ocrjobs.enqueue, S, items)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/ocr/state")
    async def ocr_state():
        """Stav menu OCR: dostupnost tesseractu, právě zpracovávaný zdroj, fronta a počty podle stavu."""
        def build() -> dict:
            exe = ocr.binary()
            return {
                "enabled": True,
                "available": exe is not None,
                "langs": ocr.langs(exe) if exe else None,
                "current": ocrjobs.current(S),
                "queued": ocrjobs.queue_list(S.db),
                "counts": _counts(),
            }
        return await asyncio.to_thread(build)

    @app.get("/api/ocr/history")
    async def ocr_history(state: str = "", q: str = "", limit: str = "50", offset: str = "0"):
        """Historie: state=done,failed,cancelled&q=&limit=&offset= → {total, items}."""
        states = [s.strip() for s in state.split(",") if s.strip()] or list(HISTORY_DEFAULT)
        if any(s not in ocrjobs.STATES for s in states):
            raise HTTPException(400, "Neznámý stav.")
        try:
            lim, off = int(limit), int(offset)
        except ValueError:
            raise HTTPException(400, "Neplatné stránkování.")
        lim = min(max(lim, 1), 500)
        off = max(off, 0)
        res = await asyncio.to_thread(ocrjobs.history, S.db, states, q.strip(), lim, off)
        return {**res, "items": [ocrjobs.job_out(r) for r in res.get("items", [])]}

    @app.post("/api/ocr/jobs/{job_id}/cancel")
    async def ocr_cancel(job_id: int):
        """Zruší čekající nebo běžící úlohu."""
        if not _valid_id(job_id):
            raise HTTPException(404, "Záznam OCR neexistuje.")
        if await asyncio.to_thread(_row, job_id) is None:
            raise HTTPException(404, "Záznam OCR neexistuje.")
        if not await asyncio.to_thread(ocrjobs.cancel, S.db, job_id):
            raise HTTPException(400, "Tuto úlohu už nelze zrušit.")
        row = await asyncio.to_thread(_row, job_id)
        if row and row.get("started_at") is None:          # běžící položku ohlásí worker, až čtení skončí
            ocrjobs.notify(S, row)
        return {"ok": True}

    @app.post("/api/ocr/jobs/{job_id}/retry")
    async def ocr_retry(job_id: int):
        """Zařadí záznam znovu do fronty."""
        if not _valid_id(job_id):
            raise HTTPException(404, "Záznam OCR neexistuje.")
        if await asyncio.to_thread(_row, job_id) is None:
            raise HTTPException(404, "Záznam OCR neexistuje.")
        if not await asyncio.to_thread(ocrjobs.retry, S, job_id):
            raise HTTPException(400, "Tuto úlohu nelze zopakovat.")
        return {"ok": True}

    @app.delete("/api/ocr/jobs")
    async def ocr_delete(req: Request):
        """Smaže záznamy i jejich obrázky: {ids: [int]} → {deleted}."""
        body = await _body(req)
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids or len(ids) > MAX_BATCH or not all(_valid_id(i) for i in ids):
            raise HTTPException(400, "Neplatný výběr.")
        ids = list(dict.fromkeys(ids))
        marks = ",".join("?" * len(ids))
        waiting = await asyncio.to_thread(S.db.query, f"select * from ocr_jobs where id in ({marks}) and state='queued' "
                                          f"and source_kind=?", (*ids, ocrjobs.TELEGRAM))
        n = await asyncio.to_thread(ocrjobs.delete, S, ids)
        for row in waiting:                                # smazané před přečtením: bot ohlásí zrušení
            if not await asyncio.to_thread(_row, row["id"]):
                ocrjobs.notify(S, row, "cancelled")
        return {"deleted": n}

    @app.delete("/api/ocr/text-csv")
    async def ocr_text_csv_clear():
        """Vymaže obsah Processed_picture/text.csv (soubor zůstane prázdný) → {cleared}."""
        return {"cleared": await asyncio.to_thread(ocrjobs.clear_text_csv, S.data)}

    # --- opravy a učení -------------------------------------------------------------------------
    @app.post("/api/ocr/jobs/{job_id}/correction")
    async def ocr_correction(job_id: int, req: Request):
        """Ruční oprava přečteného textu: {text} → {job, rules_new, rules_hit}. Doučení běží na pozadí."""
        body = await _body(req)
        if not _valid_id(job_id) or await asyncio.to_thread(_row, job_id) is None:
            raise HTTPException(404, "Záznam OCR neexistuje.")
        text = body.get("text")
        if not isinstance(text, str):
            raise HTTPException(400, "Chybí opravený text.")
        try:
            res = await asyncio.to_thread(ocrlearn.record_correction, S.db, job_id, text, S.settings)
        except ValueError as e:
            raise HTTPException(400, str(e))
        if not tasks:                                 # jedno doučení najednou; ocrjobs.relearn má navíc vlastní zámek
            _background(asyncio.to_thread(ocrjobs.relearn, S, job_id), job_id)
        row = await asyncio.to_thread(_row, job_id)
        return {
            "job": ocrjobs.job_out(row),
            "rules_new": res.get("rules_new", 0),
            "rules_hit": res.get("rules_hit", 0),
        }

    @app.get("/api/ocr/rules")
    async def ocr_rules():
        """Pravidla záměn, nejnovější první; active = zapnuto a hits >= ocr_rule_hits."""
        def build() -> dict:
            min_hits = int(S.settings.get("ocr_rule_hits", 2))
            rows = S.db.query("select * from ocr_rules order by coalesce(created_at, 0) desc, id desc")
            check = getattr(ocrlearn, "is_active", None)
            for r in rows:
                r["active"] = bool(check(r, min_hits)) if check else _rule_active(r, min_hits)
            return {"items": rows}
        return await asyncio.to_thread(build)

    @app.patch("/api/ocr/rules/{rule_id}")
    async def ocr_rule_patch(rule_id: int, req: Request):
        """Zapne nebo vypne pravidlo: {enabled: bool}."""
        body = await _body(req)
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(400, "Neplatná hodnota.")
        if not _valid_id(rule_id):
            raise HTTPException(404, "Pravidlo neexistuje.")

        def upd() -> int:
            with S.db.conn() as c:
                cur = c.execute("update ocr_rules set enabled=?, updated_at=? where id=?",
                                (int(enabled), time.time(), rule_id))
                return cur.rowcount
        if not await asyncio.to_thread(upd):
            raise HTTPException(404, "Pravidlo neexistuje.")
        return {"ok": True}

    @app.delete("/api/ocr/rules/{rule_id}")
    async def ocr_rule_delete(rule_id: int):
        """Smaže pravidlo záměny."""
        if not _valid_id(rule_id):
            raise HTTPException(404, "Pravidlo neexistuje.")

        def rm() -> int:
            with S.db.conn() as c:
                return c.execute("delete from ocr_rules where id=?", (rule_id,)).rowcount
        if not await asyncio.to_thread(rm):
            raise HTTPException(404, "Pravidlo neexistuje.")
        return {"ok": True}

    # --- obrázky -------------------------------------------------------------------------------
    @app.get("/api/ocr/picture/{job_id}")
    async def ocr_picture(job_id: int, v: str | None = None):
        """Kopie obrázku úlohy. Cesta jen z názvu uloženého v databázi (<id>.jpg), nikdy od klienta.
        S parametrem v (verze v picture_url) se smí cachovat jeden den, jinak se má vždy ověřit."""
        if not _valid_id(job_id):
            raise HTTPException(404, "Obrázek není.")
        row = await asyncio.to_thread(_row, job_id)
        name = row["picture"] if row else None
        if not ocrjobs.picture_ok(name):
            raise HTTPException(404, "Obrázek není.")
        p = ocrjobs.picture_path(S.data, name)
        if not await asyncio.to_thread(p.is_file):
            raise HTTPException(404, "Obrázek není.")
        cache = "private, max-age=86400" if v is not None else "no-cache"
        media = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
        return FileResponse(p, media_type=media, headers={"Cache-Control": cache})
