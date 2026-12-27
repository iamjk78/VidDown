"""VidDown MCP server (stdio): čtení stavu a diagnostika běžící aplikace VidDown. JEN ČTENÍ.

CO TO JE
  Malý samostatný program (jeden soubor, potřebuje jen Python 3.10+ a balíček `httpx`). Překládá dotazy klienta MCP (např. Claude Code)
  na čtecí volání REST API aplikace VidDown a vrací výsledky jako text JSON. Stahuje se z běžící aplikace (Nastavení › Přístup a síť),
  takže odpovídá její verzi.

CO UMÍ (nástroje)
  viddown_status          souhrn: kolik úloh běží/čeká, pozastavení fronty a důvod, pauzy webů, Telegram, disk, běžící úlohy
  viddown_queue           úlohy ve frontě (volitelně jen jeden stav)
  viddown_job             detail úlohy: chyba a obsah jejího logu
  viddown_history         historie stahování (stáří, stav, hledání)
  viddown_logs            aplikační log s filtrem (stáří v hodinách, úroveň, text)
  viddown_subscriptions   odběry kanálů a playlistů
  viddown_engines         enginy (yt-dlp, ffmpeg, deno): verze, protokol aktualizací
  viddown_settings        nastavení bez tajných údajů
  viddown_stats           statistiky
  viddown_diag_job            úplný záznam úlohy, stav v procesu, archiv stažených, cílová/dočasná složka, soubor, log
  viddown_diag_archive        je video v archivu stažených (archive.txt)?
  viddown_diag_env            verze, čas, fronta, pauzy webů, čekající captchy, složky a volné místo, databáze, nastavení
  viddown_diag_subscription   odběr: počty úloh, příští kontrola, mapa playlistů, složka

CO NEUMÍ (záměr)
  Nic nezmění (žádné spuštění, pozastavení, mazání ani změna nastavení), nestahuje soubory ani zálohy a nevydává hesla, tokeny a cookies.
  Klíč API (jen pro čtení) smí jen vybraná čtecí volání; v odpovědích diagnostiky jsou tajné hodnoty nahrazeny `***`.
  Nevidí soubory ani databázi na serveru přímo, jen to, co vydává API aplikace.

JAK SE POUŽÍVÁ
  Proměnné prostředí: VIDDOWN_URL (adresa aplikace, např. http://192.168.1.10:8765) a VIDDOWN_TOKEN (klíč API jen pro čtení).
  Klíč se vytváří v Nastavení › Přístup a síť; ukáže se jen jednou a jde kdykoliv zrušit. Do chatu ho vkládat není potřeba:
  klient MCP ho pošle serveru sám z nastavení registrace.
  Registrace v Claude Code (klíč vloží uživatel):
    claude mcp add viddown --env VIDDOWN_URL=http://<IP NAS>:8765 --env VIDDOWN_TOKEN=<klíč> -- python3 /cesta/k/viddown_mcp_server.py

PRO ASISTENTA (Claude)
  Při hledání příčin začni `viddown_diag_env`, `viddown_status` a `viddown_logs` (hours, level=WARNING nebo ERROR). U konkrétní úlohy
  použij `viddown_diag_job` a `viddown_job`. Že se video nestahuje znovu, ověř `viddown_diag_archive`. Změny navrhni uživateli
  (co a kde v GUI kliknout); přes tento server nic změnit nejde.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable

import httpx

PROTOCOL = "2024-11-05"                                     # výchozí verze protokolu MCP
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")   # verze, které server umí (vrátí tu, kterou klient chce, pokud ji zná)
MAX_TEXT = 60_000                      # delší odpověď se zkrátí (aby nezahltila kontext)
DROP = {"has_thumb", "thumb_url"}


class ToolError(Exception):
    pass


class Api:
    def __init__(self, base: str, token: str, client: httpx.Client | None = None):
        self.base = base.rstrip("/")
        self.c = client or httpx.Client(timeout=30, headers={"Authorization": f"Bearer {token}", "User-Agent": "viddown-mcp"})

    def get(self, path: str, **params) -> Any:
        params = {k: v for k, v in params.items() if v not in (None, "")}
        try:
            r = self.c.get(self.base + path, params=params)
        except httpx.HTTPError as e:
            raise ToolError(f"VidDown na {self.base} neodpovídá: {e}") from e
        if r.status_code == 401:
            raise ToolError("Klíč API je neplatný nebo zrušený (VIDDOWN_TOKEN). Vytvořte nový v Nastavení › Přístup a síť.")
        if r.status_code >= 400:
            try:
                msg = r.json().get("detail") or r.json().get("error") or r.text
            except ValueError:
                msg = r.text
            raise ToolError(f"VidDown vrátil chybu {r.status_code}: {str(msg)[:300]}")
        try:
            return r.json()
        except ValueError as e:
            raise ToolError("VidDown vrátil odpověď, která není JSON.") from e


def _job(j: dict) -> dict:
    return {k: v for k, v in j.items() if k not in DROP and v is not None}


def _num(v, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------ nástroje
def t_status(api: Api, a: dict):
    st = api.get("/api/state")
    q = st.get("queue") or []
    by: dict[str, int] = {}
    for j in q:
        by[j.get("status") or "?"] = by.get(j.get("status") or "?", 0) + 1
    return {"stats": st.get("stats"), "queue_paused": st.get("queue_paused"), "pause_reason": st.get("pause_reason"),
            "host_pauses": st.get("host_pauses"), "queue_by_status": by, "app": st.get("app"), "telegram": st.get("telegram"),
            "disk": st.get("disk"), "cpu": st.get("cpu"),
            "running": [_job(j) for j in q if j.get("status") == "running"]}


def t_queue(api: Api, a: dict):
    q = api.get("/api/state").get("queue") or []
    want = str(a.get("status") or "").strip()
    items = [_job(j) for j in q if not want or j.get("status") == want]
    lim = _num(a.get("limit"), 1, 500, 100)
    return {"total": len(items), "shown": min(len(items), lim), "items": items[:lim]}


def t_job(api: Api, a: dict):
    jid = _num(a.get("id"), 1, 10**9, 0)
    if not jid:
        raise ToolError("Chybí číslo úlohy (id).")
    r = api.get(f"/api/jobs/{jid}/log")
    r["children"] = [_job(c) for c in r.get("children") or []][:100]
    return r


def t_history(api: Api, a: dict):
    return api.get("/api/history", q=a.get("q"), status=a.get("status"), days=_num(a.get("days"), 0, 3650, 1),
                   limit=_num(a.get("limit"), 1, 200, 50), offset=_num(a.get("offset"), 0, 10**6, 0))


def t_logs(api: Api, a: dict):
    r = api.get("/api/logs", hours=a.get("hours", 24), level=a.get("level"), q=a.get("q"), limit=_num(a.get("limit"), 1, 2000, 300))
    lines = [e["text"] for e in r.get("entries", [])]
    return {"matched": r.get("matched"), "shown": r.get("shown"), "size": r.get("size"), "log": "\n".join(lines)}


def t_subscriptions(api: Api, a: dict):
    return api.get("/api/subscriptions")


def t_engines(api: Api, a: dict):
    return api.get("/api/engines")


def t_settings(api: Api, a: dict):
    r = api.get("/api/settings")
    return {"values": r.get("values"), "has_password": r.get("has_password"), "telegram_token_set": r.get("telegram_token_set"),
            "k2s_login_set": r.get("k2s_login_set"), "cookies_file": r.get("cookies_file"), "docker": r.get("docker")}


def t_stats(api: Api, a: dict):
    return api.get("/api/stats")


def t_diag_job(api: Api, a: dict):
    jid = _num(a.get("id"), 1, 10**9, 0)
    if not jid:
        raise ToolError("Chybí číslo úlohy (id).")
    return api.get(f"/api/diag/job/{jid}")


def t_diag_archive(api: Api, a: dict):
    q = str(a.get("query") or "").strip()
    if not q:
        raise ToolError("Zadejte adresu videa nebo jeho ID (query).")
    return api.get("/api/diag/archive", q=q)


def t_diag_env(api: Api, a: dict):
    return api.get("/api/diag/env")


def t_diag_sub(api: Api, a: dict):
    sid = _num(a.get("id"), 1, 10**9, 0)
    if not sid:
        raise ToolError("Chybí číslo odběru (id).")
    return api.get(f"/api/diag/subscription/{sid}")


def _schema(props: dict | None = None, required: list | None = None) -> dict:
    s: dict = {"type": "object", "properties": props or {}}
    if required:
        s["required"] = required
    return s


TOOLS: dict[str, tuple[str, dict, Callable]] = {
    "viddown_status": ("Souhrn aplikace: kolik úloh běží/čeká, zda je fronta pozastavená a proč, pauzy webů, Telegram, disk, procesor, běžící úlohy.",
                       _schema(), t_status),
    "viddown_queue": ("Úlohy ve frontě (stav, fáze, chyba, rychlost, velikost…). Volitelně jen jeden stav (running, queued, paused, error…).",
                      _schema({"status": {"type": "string"}, "limit": {"type": "integer", "description": "nejvýš 500, výchozí 100"}}), t_queue),
    "viddown_job": ("Detail jedné úlohy: chyba a obsah jejího logu (logs/job-<id>.log), u playlistu i položky.",
                    _schema({"id": {"type": "integer"}}, ["id"]), t_job),
    "viddown_history": ("Historie stahování. `days` omezí stáří (0 = vše), `status` např. done/error, `q` hledá v názvu.",
                        _schema({"q": {"type": "string"}, "status": {"type": "string"}, "days": {"type": "integer"}, "limit": {"type": "integer"},
                                 "offset": {"type": "integer"}}), t_history),
    "viddown_logs": ("Aplikační log s filtrem: `hours` (stáří, výchozí 24, 0 = vše), `level` (INFO, WARNING, ERROR), `q` (hledaný text), `limit`.",
                     _schema({"hours": {"type": "number"}, "level": {"type": "string"}, "q": {"type": "string"}, "limit": {"type": "integer"}}), t_logs),
    "viddown_subscriptions": ("Odběry kanálů a playlistů: stav, poslední kontrola, chyba, počty.", _schema(), t_subscriptions),
    "viddown_engines": ("Enginy (yt-dlp, ffmpeg, deno): verze, stav, protokol aktualizací a testů.", _schema(), t_engines),
    "viddown_settings": ("Aktuální nastavení aplikace bez tajných údajů (hesla, tokeny a cookies se nevydávají).", _schema(), t_settings),
    "viddown_diag_job": ("Diagnostika úlohy: úplný záznam (bez tajných údajů), stav v běžícím procesu, zda je video v archivu stažených, cílová a dočasná složka (existuje, zápis, velikost), soubor, log.",
                         _schema({"id": {"type": "integer"}}, ["id"]), t_diag_job),
    "viddown_diag_archive": ("Je video v archivu stažených (archive.txt)? Zadejte adresu YouTube nebo ID. Archiv brání opakovanému stažení.",
                             _schema({"query": {"type": "string"}}, ["query"]), t_diag_archive),
    "viddown_diag_env": ("Diagnostika prostředí: verze, čas a pásmo, fronta a její pozastavení, pauzy webů, čekající captchy, složky a volné místo, velikost databáze a archivu, ffmpeg/deno, důležitá nastavení.",
                         _schema(), t_diag_env),
    "viddown_diag_subscription": ("Diagnostika odběru: záznam, počty úloh podle stavu, kdy se zkontroluje příště, mapa playlistů, složka.",
                                  _schema({"id": {"type": "integer"}}, ["id"]), t_diag_sub),
    "viddown_stats": ("Statistiky stahování.", _schema(), t_stats),
}


# ------------------------------------------------------------ protokol MCP
def handle(msg: dict, api: Api) -> dict | None:
    """Odpověď na jednu zprávu JSON-RPC (None u oznámení)."""
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None                                                    # oznámení (notifications/initialized …) bez odpovědi

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):                                   # parametry musí být objekt (seznam ani jiný typ server neshodí)
        return err(-32602, "Neplatné parametry: očekává se objekt.")

    if method == "initialize":
        want = params.get("protocolVersion")
        return ok({"protocolVersion": want if want in SUPPORTED_PROTOCOLS else PROTOCOL, "capabilities": {"tools": {}},
                   "serverInfo": {"name": "viddown", "version": "1"},
                   "instructions": "Jen čtení stavu běžící aplikace VidDown (fronta, úlohy, historie, logy, odběry, enginy, nastavení)."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [{"name": n, "description": d, "inputSchema": s, "annotations": {"readOnlyHint": True, "openWorldHint": False}}
                             for n, (d, s, _) in TOOLS.items()]})
    if method == "tools/call":
        p = params
        name = p.get("name")
        tool = TOOLS.get(name) if isinstance(name, str) else None
        if not tool:
            return err(-32602, f"Neznámý nástroj: {p.get('name')}")
        args = p.get("arguments") or {}
        try:
            data = tool[2](api, args if isinstance(args, dict) else {})
            text = json.dumps(data, ensure_ascii=False, indent=1, default=str)
            if len(text) > MAX_TEXT:
                text = text[:MAX_TEXT] + f"\n… (zkráceno, celkem {len(text)} znaků; zúžte filtr)"
            return ok({"content": [{"type": "text", "text": text}]})
        except ToolError as e:
            return ok({"content": [{"type": "text", "text": str(e)}], "isError": True})
        except Exception as e:  # noqa: BLE001 - chyba nástroje nesmí shodit server
            return ok({"content": [{"type": "text", "text": f"Chyba nástroje: {type(e).__name__}: {e}"}], "isError": True})
    return err(-32601, f"Metoda není podporována: {method}")


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):     # Windows s kódováním ANSI by češtinu nezapsal ani nepřečetl
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - náhradní proud (bez reconfigure) se nechá, jak je
            pass
    token = os.environ.get("VIDDOWN_TOKEN", "")
    base = os.environ.get("VIDDOWN_URL", "http://127.0.0.1:8765")
    if not token:
        print("Chybí proměnná VIDDOWN_TOKEN (klíč API jen pro čtení z Nastavení › Přístup a síť).", file=sys.stderr)
        return 2
    api = Api(base, token)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        out = handle(msg, api)
        if out is not None:
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
