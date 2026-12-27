"""Vlna 3B: meze velikosti těla a nahrávaných souborů, počet adres z jednoho požadavku, miniatury odběrů přes server,
omezení pokusů o přihlášení (IPv6 /64, globální strop)."""
import asyncio
import io
import json
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from viddown import server, thumbs
from viddown.server import create_app
from tests.test_api import State

H = {"host": "127.0.0.1:8765"}
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def rt(data, tmp_path, monkeypatch):
    monkeypatch.setenv("VIDDOWN_ALLOW_NO_PASSWORD", "1")
    st = State(data)
    st.settings.update({"download_dir": str(tmp_path / "dl"), "engine_auto_update": False})
    (tmp_path / "dl").mkdir(exist_ok=True)
    app = create_app(st)
    return TestClient(app, headers=H), st, app


def asgi_post(app, path: str, chunks: list[bytes], headers: list[tuple[bytes, bytes]]):
    """POST přímo přes ASGI (i bez Content-Length, tělo po kouscích); vrací (status, tělo, kolik kousků aplikace přečetla)."""
    sent: list[dict] = []
    read = {"n": 0}
    msgs = [{"type": "http.request", "body": c, "more_body": i < len(chunks) - 1} for i, c in enumerate(chunks)]

    async def receive():
        if read["n"] < len(msgs):
            read["n"] += 1
            return msgs[read["n"] - 1]
        await asyncio.sleep(0)
        return {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "headers": [(b"host", b"127.0.0.1:8765")] + headers, "client": ("127.0.0.1", 5000), "server": ("127.0.0.1", 8765)}
    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], body, read["n"]


# 1) nahrávání: odmítnutí podle Content-Length ještě před čtením těla
@pytest.mark.parametrize("path,limit", [("/api/settings/import", server.MAX_SETTINGS_BYTES),
                                        ("/api/settings/cookies", server.MAX_COOKIES_BYTES),
                                        ("/api/jobs", server.MAX_BODY_BYTES)])
def test_upload_rejected_by_content_length_before_reading(rt, path, limit):
    _, _, app = rt
    size = limit + server.MULTIPART_SLACK + 1
    status, body, nread = asgi_post(app, path, [b"x" * 10], [(b"content-length", str(size).encode()),
                                                              (b"content-type", b"multipart/form-data; boundary=b")])
    assert status == 413 and nread == 0                                 # tělo se vůbec nezačalo číst
    assert "příliš velk" in json.loads(body)["detail"]


def test_upload_without_content_length_is_counted_and_cut(rt):
    _, _, app = rt
    chunk = b"y" * (256 * 1024)
    chunks = [b"--b\r\nContent-Disposition: form-data; name=\"file\"; filename=\"s.json\"\r\n\r\n"] + [chunk] * 40
    status, body, nread = asgi_post(app, "/api/settings/import", chunks, [(b"content-type", b"multipart/form-data; boundary=b")])
    assert status == 413 and "nastavení" in json.loads(body)["detail"]
    assert nread < len(chunks)                                          # čtení se po překročení stropu přerušilo


def test_small_uploads_still_work(rt):
    c, st, _ = rt
    good = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tabc\n"
    assert c.post("/api/settings/cookies", files={"file": ("c.txt", good, "text/plain")}).status_code == 200
    r = c.post("/api/settings/import", files={"file": ("s.json", json.dumps({"concurrency": 3}).encode(), "application/json")})
    assert r.status_code == 200 and r.json()["values"]["concurrency"] == 3


def test_settings_import_over_1mb_is_413(rt):
    c, _, _ = rt
    big = b"{" + b" " * (server.MAX_SETTINGS_BYTES + server.MULTIPART_SLACK) + b"}"
    assert c.post("/api/settings/import", files={"file": ("s.json", io.BytesIO(big), "application/json")}).status_code == 413


def test_restore_checks_free_space_in_temp_dir(rt, monkeypatch):
    _, _, app = rt
    monkeypatch.setattr(server, "free_bytes", lambda p: 100 * 1024 ** 2)            # 100 MB volno
    size = 50 * 1024 ** 2                                                            # 2× 50 MB + rezerva se nevejde
    status, body, nread = asgi_post(app, "/api/restore", [b"x"], [(b"content-length", str(size).encode()),
                                                                  (b"content-type", b"multipart/form-data; boundary=b")])
    assert status == 507 and nread == 0 and "místa" in json.loads(body)["detail"]


def test_restore_over_limit_is_413_and_small_restore_still_reaches_handler(rt, monkeypatch):
    c, _, app = rt
    status, _, nread = asgi_post(app, "/api/restore", [b"x"], [(b"content-length", str(server.MAX_RESTORE_BYTES + 1).encode())])
    assert status == 413 and nread == 0
    monkeypatch.setattr(server, "free_bytes", lambda p: 10 * 1024 ** 3)
    r = c.post("/api/restore", files={"file": ("b.zip", b"neni zip", "application/zip")})
    assert r.status_code == 400                                         # dorazilo k ověření zálohy (neplatný soubor), ne 413/507


def test_restore_without_length_stops_when_disk_fills(rt, monkeypatch):
    _, _, app = rt
    monkeypatch.setattr(server, "RESTORE_DISK_STEP", 1024)
    monkeypatch.setattr(server, "RESTORE_DISK_MARGIN", 0)
    monkeypatch.setattr(server, "free_bytes", lambda p: 2048)
    chunks = [b"--b\r\nContent-Disposition: form-data; name=\"file\"; filename=\"b.zip\"\r\n\r\n"] + [b"z" * 1024] * 20
    status, _, nread = asgi_post(app, "/api/restore", chunks, [(b"content-type", b"multipart/form-data; boundary=b")])
    assert status == 507 and nread < len(chunks)


# 2) /api/jobs: velké tělo a počet adres
def test_jobs_body_over_2mb_is_413(rt):
    c, st, _ = rt
    r = c.post("/api/jobs", json={"urls": "https://a.cz/v " * (server.MAX_BODY_BYTES // 14)})
    assert r.status_code == 413 and not st.db.queue()


def test_jobs_url_count_capped_and_reported(rt, monkeypatch):
    c, st, _ = rt
    out, extra = server.urls_limited(" ".join(f"https://a.cz/v{i}" for i in range(5)) + " https://a.cz/v0", 3)
    assert out == ["https://a.cz/v0", "https://a.cz/v1", "https://a.cz/v2"] and extra == 2
    added = []
    monkeypatch.setattr(st.runner, "add", lambda u, **k: (added.append(u) or len(added), True))
    big = " ".join(f"https://a.cz/x{i}" for i in range(server.MAX_URLS_PER_REQUEST + 7))
    r = c.post("/api/jobs", json={"urls": big})
    assert r.status_code == 200
    j = r.json()
    assert len(j["jobs"]) == len(added) == server.MAX_URLS_PER_REQUEST and j["ignored"] == 7 and "ignorovalo" in j["message"]


def test_urls_limited_matches_extract_urls_and_is_fast():
    from viddown.util import extract_urls
    text = "viz https://a.cz/v1, a <https://a.cz/v2> \"https://a.cz/v1\"\nHTTP://B.cz/x?y=1). konec `https://c.cz/z`"
    assert server.urls_limited(text)[0] == extract_urls(text)
    t0 = time.monotonic()
    out, extra = server.urls_limited("<".join(f"http://a{i}" for i in range(150_000)))
    assert len(out) == server.MAX_URLS_PER_REQUEST and extra == 150_000 - server.MAX_URLS_PER_REQUEST
    assert time.monotonic() - t0 < 5                                   # lineárně (kvadraticky by to trvalo minuty)


def test_jobs_list_form_still_works(rt):
    c, _, _ = rt
    r = c.post("/api/jobs", json={"urls": ["https://a.cz/v1", "https://a.cz/v2"]})
    assert r.status_code == 200 and [j["url"] for j in r.json()["jobs"]] == ["https://a.cz/v1", "https://a.cz/v2"]
    assert "ignored" not in r.json()


# 3) miniatury odběrů přes server
def test_sub_thumb_fetched_via_server_cached_and_cleaned(rt, tmp_path, monkeypatch):
    c, st, _ = rt
    sid = st.db.sub_add("https://www.youtube.com/@x", str(tmp_path / "dl"), kind="channel", title="X",
                        thumb_url="https://img.example/t.jpg")
    calls = []

    def fake_fetch(url, dest, timeout=20, referer=None):
        calls.append(url)
        Path(dest).write_bytes(JPG)
        return True
    monkeypatch.setattr(thumbs, "fetch", fake_fetch)
    r = c.get(f"/api/sub-thumb/{sid}")
    assert r.status_code == 200 and r.content == JPG and r.headers["content-type"] == "image/jpeg"
    assert "max-age" in r.headers["cache-control"]
    p = st.data / "thumbs" / f"sub-{sid}.jpg"
    assert p.is_file() and not list((st.data / "thumbs").glob("*.part"))
    assert c.get(f"/api/sub-thumb/{sid}").status_code == 200 and calls == ["https://img.example/t.jpg"]   # z mezipaměti
    assert c.delete(f"/api/subscriptions/{sid}").status_code == 200
    assert not p.exists()
    assert c.get(f"/api/sub-thumb/{sid}").status_code == 404


def test_sub_thumb_rejects_non_image_and_missing(rt, tmp_path, monkeypatch):
    c, st, _ = rt
    sid = st.db.sub_add("https://www.youtube.com/@y", str(tmp_path / "dl"), kind="channel", title="Y",
                        thumb_url="https://img.example/t.jpg")
    monkeypatch.setattr(thumbs, "fetch", lambda url, dest, **k: Path(dest).write_bytes(b"<html>nope</html>") > 0)
    r = c.get(f"/api/sub-thumb/{sid}")
    assert r.status_code == 404 and not (st.data / "thumbs" / f"sub-{sid}.jpg").exists()
    assert not list((st.data / "thumbs").glob("*.part"))
    none = st.db.sub_add("https://www.youtube.com/@z", str(tmp_path / "dl"), kind="channel", title="Z")
    assert c.get(f"/api/sub-thumb/{none}").status_code == 404
    assert c.get("/api/sub-thumb/99999").status_code == 404


def test_sub_thumb_uses_netsafe_fetch(rt, tmp_path, monkeypatch):
    """Stahuje se přes thumbs.fetch → netsafe.fetch_limited (adresa do LAN se odmítne bez síťového přístupu)."""
    c, st, _ = rt
    sid = st.db.sub_add("https://www.youtube.com/@w", str(tmp_path / "dl"), kind="channel", title="W",
                        thumb_url="http://192.168.1.1/admin.jpg")
    seen = []
    from viddown import netsafe
    monkeypatch.setattr(netsafe, "fetch_limited", lambda url, headers, max_bytes, **k: seen.append((url, max_bytes)) or None)
    assert c.get(f"/api/sub-thumb/{sid}").status_code == 404
    assert seen == [("http://192.168.1.1/admin.jpg", thumbs.MAX_THUMB_BYTES)]


def test_sub_thumb_not_readable_with_api_key(rt, tmp_path, monkeypatch):
    c, st, app = rt
    sid = st.db.sub_add("https://www.youtube.com/@k", str(tmp_path / "dl"), kind="channel", title="K", thumb_url="https://i/t.jpg")
    monkeypatch.setattr(st.secrets, "has_password", lambda: True)
    monkeypatch.setattr(st.secrets, "check_api_token", lambda t: True)
    fresh = TestClient(app, headers=H)
    assert fresh.get(f"/api/sub-thumb/{sid}", headers={"authorization": "Bearer x"}).status_code == 401
    assert fresh.get("/api/state", headers={"authorization": "Bearer x"}).status_code == 200


def test_gui_sub_thumb_goes_through_server():
    js = (ROOT / "src" / "viddown" / "web" / "app.js").read_text(encoding="utf-8")
    assert "/api/sub-thumb/" in js
    assert "src=\"${esc(s.thumb_url)}" not in js
    for m in re.finditer(r"<img[^>]*src=\"\$\{([^}]*)\}", js):          # žádný <img> nenačítá adresu přímo z dat
        assert "thumb_url" not in m.group(1), m.group(0)


# 4) přihlášení: IPv6 /64 a globální strop
def test_login_key_ipv4_ipv6_64():
    assert server.login_key("203.0.113.5") == "203.0.113.5"
    assert server.login_key("2001:db8:1:2::1") == server.login_key("2001:db8:1:2:ffff:eeee:dddd:cccc") == "2001:db8:1:2::/64"
    assert server.login_key("2001:db8:1:3::1") != server.login_key("2001:db8:1:2::1")
    assert server.login_key("::ffff:203.0.113.5") == "203.0.113.5"
    assert server.login_key("testclient") == "testclient"


@pytest.fixture()
def pw(rt, monkeypatch):
    c, st, app = rt
    monkeypatch.setattr(server, "LOGIN_FAIL_DELAY", 0)
    monkeypatch.setattr(st.secrets, "has_password", lambda: True)
    monkeypatch.setattr(st.secrets, "check_password", lambda p: p == "spravne")
    return app


def test_login_ipv6_rotation_within_64_is_limited(pw):
    for i in range(5):
        cl = TestClient(pw, headers=H, client=(f"2001:db8:1:2::{i + 1:x}", 5000))
        assert cl.post("/api/login", json={"password": "spatne"}).status_code == 401
    cl = TestClient(pw, headers=H, client=("2001:db8:1:2::abcd", 5000))
    r = cl.post("/api/login", json={"password": "spravne"})
    assert r.status_code == 429 and r.json()["detail"] == "too many attempts, wait 5 minutes"
    other = TestClient(pw, headers=H, client=("2001:db8:9:9::1", 5000))     # jiná síť /64 přihlásit jde
    assert other.post("/api/login", json={"password": "spravne"}).status_code == 200


def test_login_global_cap_locks_everyone_for_a_minute(pw, monkeypatch):
    for i in range(server.LOGIN_GLOBAL_MAX):
        cl = TestClient(pw, headers=H, client=(f"198.51.{i // 200}.{i % 200 + 1}", 5000))
        assert cl.post("/api/login", json={"password": "spatne"}).status_code == 401
    legit = TestClient(pw, headers=H, client=("203.0.113.77", 5000))
    r = legit.post("/api/login", json={"password": "spravne"})
    assert r.status_code == 429 and "1 minute" in r.json()["detail"] and r.headers.get("retry-after")
    assert legit.post("/api/login", json={"password": "spravne"}).status_code == 429
    real = time.time
    monkeypatch.setattr(server.time, "time", lambda: real() + server.LOGIN_GLOBAL_LOCK + 1)
    assert legit.post("/api/login", json={"password": "spravne"}).status_code == 200


def test_login_success_not_counted_globally(pw):
    for i in range(server.LOGIN_GLOBAL_MAX + 5):
        cl = TestClient(pw, headers=H, client=(f"198.51.{i // 200}.{i % 200 + 1}", 5000))
        assert cl.post("/api/login", json={"password": "spravne"}).status_code == 200
