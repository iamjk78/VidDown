"""API archivu captch Keep2Share: seznam, náhled, stažení vybraných (ZIP) a smazání."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, Response

from . import captcha_archive

MAX_BATCH = 500
CODE_RE = re.compile(r"[A-Za-z0-9]{2,32}")      # stejné pravidlo jako pro odpověď z Telegramu


def _valid_id(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


async def _body(req: Request) -> dict:
    try:
        body = await req.json()
    except ValueError:
        raise HTTPException(400, "Neplatný požadavek.")
    if not isinstance(body, dict):
        raise HTTPException(400, "Neplatný požadavek.")
    return body


def _ids(body: dict) -> list[int]:
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > MAX_BATCH or not all(_valid_id(i) for i in ids):
        raise HTTPException(400, "Neplatný výběr.")
    return list(dict.fromkeys(ids))


def register(app, S) -> None:

    @app.get("/api/captcha/archive")
    async def captcha_list(limit: int = 50, offset: int = 0):
        """Seznam archivovaných captch: {total, items: [{id, job_id, created_at, sent, path, size, url}]}."""
        res = await asyncio.to_thread(captcha_archive.list_items, S.db, limit, offset)
        items = [{**r, "sent": bool(r["sent"]), "url": f"/api/captcha/archive/{r['id']}/image?v={int(r['created_at'])}"}
                 for r in res["items"]]
        return {"total": res["total"], "items": items, "folder": str(captcha_archive.folder(S.data))}

    @app.get("/api/captcha/archive/{rid}/image")
    async def captcha_image(rid: int):
        if not _valid_id(rid):
            raise HTTPException(404, "Obrázek neexistuje.")
        p = await asyncio.to_thread(captcha_archive.path_of, S.db, rid)
        if not p or not captcha_archive._under_folder(S.data, p) or not Path(p).is_file():
            raise HTTPException(404, "Obrázek neexistuje.")
        return FileResponse(p, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})

    @app.post("/api/captcha/archive/download")
    async def captcha_download(req: Request):
        """Stažení vybraných obrázků jako ZIP: {ids: [int]}."""
        ids = _ids(await _body(req))
        data = await asyncio.to_thread(captcha_archive.zip_bytes, S.db, S.data, ids)
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": 'attachment; filename="captcha.zip"'})

    @app.post("/api/captcha/answer")
    async def captcha_answer(req: Request):
        """Text z captchy napsaný v aplikaci: {text}. Uloží se do nastavení text_code (každý zápis přepíše předchozí)
        a přijme se jako odpověď na nejnovější čekající captchu, stejně jako odpověď z Telegramu.
        → {accepted, job_id}; accepted=False, když žádná captcha nečeká."""
        body = await _body(req)
        text = body.get("text")
        if not isinstance(text, str) or not CODE_RE.fullmatch(text.strip()):
            raise HTTPException(400, "Text captchy má mít 2 až 32 písmen nebo číslic.")
        code = text.strip()
        S.settings.update({"text_code": code})
        runner = S.runner
        pending = sorted(j for j, f in runner.k2s_waiters.items() if not f.done())
        if not pending:
            return {"accepted": False, "job_id": None}
        jid = pending[-1]
        ok = runner.answer_captcha(jid, code)                # v hlavní smyčce: nastavuje future (není bezpečné z jiného vlákna)
        return {"accepted": bool(ok), "job_id": jid}

    @app.delete("/api/captcha/archive")
    async def captcha_delete(req: Request):
        """Smazání: {ids: [int]} nebo {all: true} → {deleted}."""
        body = await _body(req)
        if body.get("all") is True:
            n = await asyncio.to_thread(captcha_archive.delete, S.db, S.data, S.settings, None, True)
        else:
            n = await asyncio.to_thread(captcha_archive.delete, S.db, S.data, S.settings, _ids(body))
        return {"deleted": n}
