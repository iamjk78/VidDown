"""Klíč API jen pro čtení a MCP server (stdio protokol, nástroje) – bez sítě, přes testovací klient aplikace."""
import json

import pytest
from fastapi.testclient import TestClient

from viddown import mcp_server
from viddown.server import create_app
from tests.test_api import State


@pytest.fixture()
def app_rt(data, tmp_path, monkeypatch):
    monkeypatch.setenv("VIDDOWN_PASSWORD", "tajne-heslo")
    st = State(data)
    st.settings.update({"download_dir": str(tmp_path / "dl"), "engine_auto_update": False})
    (data / "logs").mkdir(exist_ok=True)
    (data / "logs" / "viddown.log").write_text("2026-12-27 10:00:00,123 ERROR viddown.runner: úloha 1: chyba\n", encoding="utf-8")
    return create_app(st), st


def login(app):
    c = TestClient(app)
    assert c.post("/api/login", json={"password": "tajne-heslo"}).status_code == 200
    return c


def test_token_is_created_once_stored_hashed_and_revocable(app_rt, data):
    app, _ = app_rt
    c = login(app)
    r = c.post("/api/settings/api-token").json()
    token = r["token"]
    assert token.startswith("vdr_") and r["api_token_set"] is True
    assert token not in (data / "secrets.json").read_text(encoding="utf-8")                      # uložený je jen otisk
    assert "token" not in c.get("/api/settings").json()                                           # nikde se znovu nevydá
    new = c.post("/api/settings/api-token").json()["token"]
    h = {"Authorization": f"Bearer {token}"}
    assert TestClient(app).get("/api/state", headers=h).status_code == 401                        # starý klíč po vytvoření nového neplatí
    assert TestClient(app).get("/api/state", headers={"Authorization": f"Bearer {new}"}).status_code == 200
    assert c.delete("/api/settings/api-token").json()["api_token_set"] is False
    assert TestClient(app).get("/api/state", headers={"Authorization": f"Bearer {new}"}).status_code == 401


def test_read_key_allows_only_whitelisted_gets(app_rt):
    app, st = app_rt
    token = login(app).post("/api/settings/api-token").json()["token"]
    h = {"Authorization": f"Bearer {token}"}
    anon = TestClient(app)
    assert anon.get("/api/state").status_code == 401                                              # bez klíče a bez cookie
    for path in ("/api/state", "/api/logs", "/api/history", "/api/subscriptions", "/api/engines", "/api/settings", "/api/stats"):
        assert anon.get(path, headers=h).status_code == 200, path
    jid = st.db.add("https://example.com/v", status="queued")
    assert anon.get(f"/api/jobs/{jid}/log", headers=h).status_code == 200
    # mimo seznam: soubory, zálohy, export nastavení, tokeny, proud událostí
    for path in (f"/api/file/{jid}", f"/api/stream/{jid}", "/api/backup", "/api/settings/export", "/api/events", "/api/logs/export", "/api/fs"):
        assert anon.get(path, headers=h).status_code == 401, path
    # žádná změna
    assert anon.post("/api/settings/api-token", headers=h).status_code == 401
    assert anon.put("/api/settings", headers=h, json={"concurrency": 9}).status_code == 401
    assert anon.request("DELETE", "/api/history", headers=h, json={"ids": [jid]}).status_code == 401
    assert st.db.get(jid) is not None
    assert anon.get("/api/state", headers={"Authorization": "Bearer vdr_nesmysl"}).status_code == 401
    assert anon.get("/api/state", headers={"Authorization": f"bearer {token}"}).status_code == 200      # schéma bez ohledu na velikost
    assert anon.head("/api/state", headers=h).status_code == 401                                         # klíč smí jen GET
    sid = st.db.sub_add("https://example.com/c", "/tmp/x", kind="channel", title="K")
    for path in (f"/api/jobs/{jid}/log/x", f"/api/subscriptions/{sid}/x", f"/api/jobs/{jid}/logx"):   # hranice povolených cest
        assert anon.get(path, headers=h).status_code == 401, path
    assert "password" not in json.dumps(anon.get("/api/settings", headers=h).json()["values"]).lower()


def make_api(app, token):
    c = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    return mcp_server.Api("http://testserver", token, client=c)


def rpc(api, method, params=None, mid=1):
    return mcp_server.handle({"jsonrpc": "2.0", "id": mid, "method": method, **({"params": params} if params is not None else {})}, api)


def test_mcp_protocol_and_tools(app_rt):
    app, st = app_rt
    api = make_api(app, login(app).post("/api/settings/api-token").json()["token"])
    init = rpc(api, "initialize", {"protocolVersion": "2025-03-26"})
    assert init["result"]["protocolVersion"] == "2025-03-26" and "tools" in init["result"]["capabilities"]
    assert mcp_server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, api) is None   # oznámení bez odpovědi
    tools = rpc(api, "tools/list")["result"]["tools"]
    names = {t["name"] for t in tools}
    assert {"viddown_status", "viddown_queue", "viddown_job", "viddown_history", "viddown_logs", "viddown_settings"} <= names
    assert all(t["annotations"]["readOnlyHint"] for t in tools)                                  # žádný nástroj nic nemění
    jid = st.db.add("https://example.com/v", status="queued", title="Ukázka")
    out = rpc(api, "tools/call", {"name": "viddown_queue", "arguments": {}})["result"]
    assert not out.get("isError") and "Ukázka" in out["content"][0]["text"]
    out = rpc(api, "tools/call", {"name": "viddown_logs", "arguments": {"hours": 0, "level": "ERROR"}})["result"]
    assert "úloha 1: chyba" in out["content"][0]["text"]
    out = rpc(api, "tools/call", {"name": "viddown_job", "arguments": {"id": jid}})["result"]
    assert not out.get("isError")
    assert rpc(api, "tools/call", {"name": "viddown_job", "arguments": {}})["result"]["isError"] is True     # chybí id
    assert rpc(api, "tools/call", {"name": "viddown_status"})["result"]["content"][0]["text"]
    assert rpc(api, "tools/call", {"name": "neexistuje"})["error"]["code"] == -32602
    assert rpc(api, "nesmysl")["error"]["code"] == -32601


def test_mcp_reports_bad_key_and_hides_secrets(app_rt):
    app, _ = app_rt
    bad = make_api(app, "vdr_spatny")
    out = rpc(bad, "tools/call", {"name": "viddown_status"})["result"]
    assert out["isError"] is True and "Klíč API" in out["content"][0]["text"]
    good = make_api(app, login(app).post("/api/settings/api-token").json()["token"])
    text = rpc(good, "tools/call", {"name": "viddown_settings"})["result"]["content"][0]["text"]
    assert "tajne-heslo" not in text


def test_mcp_main_requires_token(monkeypatch, capsys):
    monkeypatch.delenv("VIDDOWN_TOKEN", raising=False)
    assert mcp_server.main() == 2
    assert "VIDDOWN_TOKEN" in capsys.readouterr().err


def test_diagnostics_job_env_archive_subscription_and_redaction(app_rt, data, tmp_path):
    app, st = app_rt
    api = make_api(app, login(app).post("/api/settings/api-token").json()["token"])
    dl = tmp_path / "dl"
    dl.mkdir()
    sid = st.db.sub_add("https://example.com/c", str(dl / "odber"), kind="channel", title="K")
    jid = st.db.add("https://www.youtube.com/watch?v=abcdefghijk", status="failed", sub_id=sid, kind="video", target_dir=str(dl),
                    info={"id": "abcdefghijk", "extractor_key": "Youtube", "cookies": "SID=tajne", "headers": {"Authorization": "Bearer x"},
                          "title": "Ukázka", "url_x": "https://u:heslo@host.example/v"})
    (data / "archive.txt").write_text("youtube abcdefghijk\nyoutube zzzzzzzzzzz\n")
    out = rpc(api, "tools/call", {"name": "viddown_diag_job", "arguments": {"id": jid}})["result"]
    text = out["content"][0]["text"]
    assert not out.get("isError") and "Ukázka" in text
    assert "tajne" not in text and "Bearer x" not in text and "heslo" not in text.replace("***", "")      # tajné hodnoty se nevydávají
    d = json.loads(text)
    assert d["in_download_archive"] is True and d["target_dir"]["exists"] and d["target_dir"]["writable"]
    assert d["runtime"]["running_in_process"] is False and d["job"]["id"] == jid
    arc = json.loads(rpc(api, "tools/call", {"name": "viddown_diag_archive", "arguments": {"query": "https://youtu.be/zzzzzzzzzzz"}})["result"]["content"][0]["text"])
    assert arc["in_archive"] is True and arc["archive_size"] == 2
    assert json.loads(rpc(api, "tools/call", {"name": "viddown_diag_archive", "arguments": {"query": "neexistuje123"}})["result"]["content"][0]["text"])["in_archive"] is False
    env = json.loads(rpc(api, "tools/call", {"name": "viddown_diag_env"})["result"]["content"][0]["text"])
    assert env["queue"]["jobs_by_status"]["failed"] == 1 and env["storage"]["archive_lines"] == 2 and env["dirs"]["download_dir"]["exists"] is True
    assert "tajne-heslo" not in json.dumps(env)
    sub = json.loads(rpc(api, "tools/call", {"name": "viddown_diag_subscription", "arguments": {"id": sid}})["result"]["content"][0]["text"])
    assert sub["subscription"]["id"] == sid and sub["jobs_by_status"] == {"failed": 1} and "seen_old" not in sub["subscription"]
    assert rpc(api, "tools/call", {"name": "viddown_diag_job", "arguments": {"id": 99999}})["result"]["isError"] is True
    assert rpc(api, "tools/call", {"name": "viddown_diag_archive", "arguments": {}})["result"]["isError"] is True
    # klíč jen pro čtení smí i na diagnostiku, ale bez klíče ani cookie ne
    assert TestClient(app).get("/api/diag/env").status_code == 401


def test_mcp_server_file_is_downloadable_selfcontained_and_session_only(app_rt):
    app, _ = app_rt
    c = login(app)
    r = c.get("/api/mcp/server")
    assert r.status_code == 200 and "viddown_diag_env" in r.text and "JEN ČTENÍ" in r.text and "attachment" not in r.headers.get("content-disposition", "")
    d = c.get("/api/mcp/server?download=1")
    assert 'filename="viddown_mcp_server.py"' in d.headers["content-disposition"]
    import ast
    mods = {n.module if isinstance(n, ast.ImportFrom) else a.name for n in ast.walk(ast.parse(d.text)) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in (getattr(n, "names", None) or [None])}
    assert not [m for m in mods if m and m.startswith("viddown")]                                  # samostatný soubor: žádné importy z aplikace
    token = c.post("/api/settings/api-token").json()["token"]
    assert TestClient(app).get("/api/mcp/server").status_code == 401                              # bez přihlášení ne
    assert TestClient(app).get("/api/mcp/server", headers={"Authorization": f"Bearer {token}"}).status_code == 401   # ani klíčem API
