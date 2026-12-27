"""Vlna 3A bezpečnostních oprav: prohlížeč (Renderer, sniffer, Facebook Stories) – kontrola požadavků, přesměrování
a WebSocketů, sandbox, cookies jen pro web stránky, TLS s cookies; SSRF z katalogu a playlistů; cesta souboru z yt-dlp;
ffmpeg na stažené miniatury. Vše offline (falešné objekty Playwright, místní sokety na 127.0.0.1)."""
import asyncio
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_catalog import e
from tests.test_catalog_details import fake, info, images, make, rows, run_until, st, states  # noqa: F401
from viddown import catalogdetails as cd, netsafe, thumbs
from viddown.config import DEFAULTS
from viddown.resolvers import Ctx, ProcHolder, ResolveError, pages, sniffer, ytdlp

COOKIES = ("# Netscape HTTP Cookie File\n"
           ".video.example\tTRUE\t/\tFALSE\t2000000000\tsess\t1\n"
           ".bank.example\tTRUE\t/\tTRUE\t2000000000\tbank\t2\n"
           ".other.example\tTRUE\t/\tTRUE\t2000000000\toth\t3\n")


# --- falešný Playwright ---------------------------------------------------------------------------------------------
class FakePage:
    def __init__(self, log, goto_error=None):
        self.log, self.goto_error = log, goto_error
        self.url = "about:blank"
        self.frames = []
        self.mouse = SimpleNamespace(click=None)

    def on(self, *a):
        pass

    async def goto(self, url, **kw):
        self.log["goto"].append(url)
        if self.goto_error:
            raise self.goto_error
        self.url = url
        return SimpleNamespace(status=200)

    async def wait_for_timeout(self, ms):
        pass

    async def evaluate(self, js):
        if "og:title" in js:
            return {"title": "T", "image": None, "poster": None, "drm": None, "srcs": []}
        return 0

    async def content(self):
        return "<html></html>"

    async def close(self):
        pass


class FakeContext:
    def __init__(self, log, goto_error=None):
        self.log, self.goto_error = log, goto_error

    async def add_cookies(self, cks):
        self.log["cookies"].extend(c["name"] for c in cks)

    async def route(self, pattern, fn):
        self.log["route"].append(fn)

    async def route_web_socket(self, pattern, fn):
        self.log["ws"].append((pattern, fn))

    async def add_init_script(self, js):
        pass

    async def new_page(self):
        return FakePage(self.log, self.goto_error)

    async def cookies(self):
        return []


class FakeBrowser:
    def __init__(self, log, goto_error=None):
        self.log, self.goto_error = log, goto_error

    async def new_context(self, **kw):
        self.log["context_kw"].append(kw)
        return FakeContext(self.log, self.goto_error)

    async def close(self):
        self.log["closed"] += 1


def fake_playwright(monkeypatch, goto_error=None):
    log = {"launch": [], "cookies": [], "route": [], "ws": [], "goto": [], "context_kw": [], "closed": 0}

    class Chromium:
        @staticmethod
        async def launch(**kw):
            log["launch"].append(kw)
            return FakeBrowser(log, goto_error)

    class PW:
        chromium = Chromium

        async def stop(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

    class Starter(PW):
        async def start(self):
            return PW()
    import playwright.async_api as pa
    monkeypatch.setattr(pa, "async_playwright", lambda: Starter())
    monkeypatch.setattr(sniffer, "_sandbox_broken", False)
    return log


def ctx_with_cookies(tmp_path, **settings) -> Ctx:
    (tmp_path / "cookies.txt").write_text(COOKIES)
    return Ctx({**DEFAULTS, "cookies_mode": "file", "sniff_timeout": 0, **settings}, None, tmp_path)


# --- 1) Renderer: kontrola požadavků a cookies jen pro web stránky ----------------------------------------------------
def test_renderer_guards_requests_and_loads_only_cookies_of_the_page(monkeypatch, tmp_path):
    log = fake_playwright(monkeypatch)
    ctx = ctx_with_cookies(tmp_path)                                    # cookies_use „always“

    async def go():
        async with sniffer.Renderer(ctx) as r:
            await r.render("https://www.video.example/list", scrolls=0)
            await r.render("https://www.video.example/list?p=2", scrolls=0)
    asyncio.run(go())
    assert log["cookies"] == ["sess"]                                   # ne přihlášení k bance ani k jiným webům, a jen jednou
    assert log["route"] and log["ws"]                                   # požadavky i WebSockety jdou přes kontrolu
    kw = log["launch"][0]
    assert kw["chromium_sandbox"] is True and kw["proxy"]["server"].startswith("http://127.0.0.1:")


def test_renderer_respects_cookie_policy_needed_mode(monkeypatch, tmp_path):
    log = fake_playwright(monkeypatch)
    ctx = ctx_with_cookies(tmp_path, cookies_use="needed")             # web není naučený ani v „vždy“: bez cookies

    async def go():
        async with sniffer.Renderer(ctx) as r:
            await r.render("https://www.video.example/list", scrolls=0)
    asyncio.run(go())
    assert log["cookies"] == []
    log2 = fake_playwright(monkeypatch)
    ctx2 = ctx_with_cookies(tmp_path, cookies_use="needed", cookies_always_hosts="video.example")

    async def go2():
        async with sniffer.Renderer(ctx2) as r:
            await r.render("https://www.video.example/list", scrolls=0)
    asyncio.run(go2())
    assert log2["cookies"] == ["sess"]


def test_renderer_trusts_only_the_first_rendered_site(monkeypatch, tmp_path):
    fake_playwright(monkeypatch)
    ctx = Ctx({**DEFAULTS, "cookies_mode": "none", "sniff_timeout": 0}, None, tmp_path)

    async def go():
        async with sniffer.Renderer(ctx) as r:
            await r.render("https://src.example/list", scrolls=0)
            await r.render("https://elsewhere.example/p2", scrolls=0)
            return r._guard.start_host
    assert asyncio.run(go()) == "src.example"


# --- 2) NetGuard: přesměrování (proxy), WebSockety, podpožadavky -----------------------------------------------------
async def _upstream():
    """Místní „server“, který zaznamená první řádek požadavku a odpoví 200."""
    got = []

    async def handle(r, w):
        data = await r.readuntil(b"\r\n\r\n")
        got.append(data)
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nKeep-Alive: timeout=5\r\nConnection: keep-alive\r\n\r\nok")
        await w.drain()
        w.close()
    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1], got


async def _ask(proxy_port: int, raw: bytes) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", proxy_port)
    w.write(raw)
    await w.drain()
    out = await asyncio.wait_for(r.read(), 5)
    w.close()
    return out


def test_proxy_blocks_private_targets_including_redirect_hops(monkeypatch):
    """Playwright volá `route` jen pro první adresu řetězce přesměrování; skok na neveřejnou adresu proto zastaví proxy,
    přes kterou jde veškerý provoz prohlížeče."""
    async def go():
        srv, port, got = await _upstream()
        g = sniffer.NetGuard("https://page.example/v")
        await g.start()
        try:
            pp = int(g.proxy["server"].rsplit(":", 1)[1])
            a = await _ask(pp, f"GET http://localhost:{port}/secret HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            b = await _ask(pp, f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
            c = await _ask(pp, b"CONNECT 192.168.1.1:443 HTTP/1.1\r\n\r\n")
        finally:
            await g.close()
            srv.close()
        return a, b, c, got
    a, b, c, got = asyncio.run(go())
    assert a.startswith(b"HTTP/1.1 403") and b.startswith(b"HTTP/1.1 403") and c.startswith(b"HTTP/1.1 403")
    assert got == []                                                     # na místní server nedorazilo nic


def test_proxy_connects_to_the_verified_address_and_forces_one_request_per_connection(monkeypatch):
    async def go():
        srv, port, got = await _upstream()
        pinned = []

        def pin(host):
            pinned.append(host)
            return "127.0.0.1"                                           # „veřejné“ jméno ověřeno, připojení na ověřenou adresu
        monkeypatch.setattr(netsafe, "_pin_address", pin)
        g = sniffer.NetGuard("https://page.example/v")
        await g.start()
        try:
            pp = int(g.proxy["server"].rsplit(":", 1)[1])
            out = await _ask(pp, f"GET http://cdn.example:{port}/a.js?x=1 HTTP/1.1\r\nHost: cdn.example\r\n"
                                 f"Proxy-Connection: keep-alive\r\n\r\n".encode())
        finally:
            await g.close()
            srv.close()
        return out, got, pinned
    out, got, pinned = asyncio.run(go())
    assert pinned == ["cdn.example"]
    assert got and got[0].startswith(b"GET /a.js?x=1 HTTP/1.1\r\n") and b"Connection: close" in got[0] and b"Proxy-" not in got[0]
    head = out.split(b"\r\n\r\n")[0].lower()
    assert b"connection: close" in head and b"keep-alive" not in head and out.endswith(b"ok")


def test_proxy_lets_the_site_the_user_entered_through(monkeypatch):
    async def go():
        srv, port, got = await _upstream()
        g = sniffer.NetGuard(f"http://127.0.0.1:{port}/page")             # uživatel zadal web v místní síti
        await g.start()
        try:
            pp = int(g.proxy["server"].rsplit(":", 1)[1])
            out = await _ask(pp, f"GET http://127.0.0.1:{port}/x HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
        finally:
            await g.close()
            srv.close()
        return out, got
    out, got = asyncio.run(go())
    assert out.startswith(b"HTTP/1.1 200") and len(got) == 1


def test_websockets_to_private_addresses_are_closed(monkeypatch):
    monkeypatch.setattr(sniffer.netsafe, "host_ok", lambda u: "192.168" not in u and "localhost" not in u)
    log = {"route": [], "ws": []}

    class Ctx_:
        async def route(self, pattern, fn):
            log["route"].append(fn)

        async def route_web_socket(self, pattern, fn):
            log["ws"].append((pattern, fn))

    class WS:
        def __init__(self, url):
            self.url, self.res = url, None

        def connect_to_server(self):
            self.res = "connected"
            return self

        async def close(self, **kw):
            self.res = "closed"

    async def go():
        await sniffer.guard_routes(Ctx_(), "https://page.example/v")
        pattern, fn = log["ws"][0]
        out = {}
        for u in ("wss://page.example/live", "wss://chat.example/s", "ws://192.168.1.1:8080/", "ws://localhost:8765/api"):
            w = WS(u)
            await fn(w)
            out[u] = w.res
        return pattern, out
    pattern, out = asyncio.run(go())
    assert pattern("ws://anything/") is True
    assert out["wss://page.example/live"] == "connected" and out["wss://chat.example/s"] == "connected"
    assert out["ws://192.168.1.1:8080/"] == "closed" and out["ws://localhost:8765/api"] == "closed"


# --- 3) sandbox --------------------------------------------------------------------------------------------------------
def test_chromium_starts_with_sandbox_and_falls_back_only_on_sandbox_errors(monkeypatch, caplog):
    monkeypatch.setattr(sniffer, "_sandbox_broken", False)
    calls = []

    class PW:
        class chromium:
            @staticmethod
            async def launch(**kw):
                calls.append(kw.get("chromium_sandbox"))
                if kw.get("chromium_sandbox"):
                    raise RuntimeError("Browser closed.\n[FATAL:zygote_host_impl_linux.cc] No usable sandbox!")
                return "browser"
    assert asyncio.run(sniffer.launch_chromium(PW(), headless=True)) == "browser"
    assert calls == [True, False] and "sandbox" in caplog.text
    calls.clear()
    assert asyncio.run(sniffer.launch_chromium(PW(), headless=True)) == "browser"
    assert calls == [False]                                              # podruhé se sandbox už nezkouší

    monkeypatch.setattr(sniffer, "_sandbox_broken", False)

    class Missing:
        class chromium:
            @staticmethod
            async def launch(**kw):
                raise RuntimeError("Executable doesn't exist at /ms-playwright/chromium")
    with pytest.raises(RuntimeError, match="Executable"):
        asyncio.run(sniffer.launch_chromium(Missing()))


# --- 4) TLS s cookies + sniff přes proxy ----------------------------------------------------------------------------
def test_sniff_verifies_tls_when_site_cookies_are_loaded(monkeypatch, tmp_path):
    log = fake_playwright(monkeypatch)
    ctx = ctx_with_cookies(tmp_path)
    asyncio.run(sniffer._sniff("https://www.video.example/v/1", ctx))
    assert log["context_kw"][0]["ignore_https_errors"] is False and log["cookies"] == ["sess"]
    assert log["launch"][0]["chromium_sandbox"] is True and log["launch"][0]["proxy"]["server"].startswith("http://127.0.0.1:")
    assert log["route"] and log["ws"]

    log2 = fake_playwright(monkeypatch)
    asyncio.run(sniffer._sniff("https://nocookies.example/v/1", ctx))    # pro tento web cookies nejsou: TLS se smí ignorovat
    assert log2["context_kw"][0]["ignore_https_errors"] is True and log2["cookies"] == []


def test_facebook_story_browser_is_guarded_and_gets_only_site_cookies(monkeypatch, tmp_path):
    log = fake_playwright(monkeypatch, goto_error=RuntimeError("net::ERR_FAILED"))
    ctx = ctx_with_cookies(tmp_path)
    (tmp_path / "cookies.txt").write_text(COOKIES + ".facebook.com\tTRUE\t/\tTRUE\t2000000000\tc_user\t9\n")
    with pytest.raises(ResolveError):
        asyncio.run(pages._open_story("https://www.facebook.com/stories/1/2/", ctx))
    assert log["cookies"] == ["c_user"] and log["route"] and log["ws"]
    assert log["launch"][0]["chromium_sandbox"] is True and log["launch"][0]["proxy"]


# --- 5) SSRF: adresy z katalogu a playlisty --------------------------------------------------------------------------
def test_catalog_details_check_dns_before_yt_dlp(st, fake, info, monkeypatch):  # noqa: F811
    st.settings.update({"catalog_slow_browser": False})
    # jméno vypadá veřejně, ale přeloží se do místní sítě (literal_ok projde, host_ok ne)
    monkeypatch.setattr(cd.netsafe, "host_ok", lambda u: netsafe.literal_ok(u) and "rebind" not in u)
    make(st, fake, [e("a", url="https://rebind.example/v/1"), e("b", url="https://ok.example/v/1")])
    asyncio.run(run_until(st, lambda: all(v[0] != "pending" for v in states(st).values())))
    r = rows(st)
    assert r["youtube a"]["detail_state"] == "failed" and "mimo veřejný internet" in r["youtube a"]["detail_error"]
    assert r["youtube b"]["detail_state"] == "done"
    assert "https://rebind.example/v/1" not in [c[0] for c in info.calls]


def test_playlist_on_the_page_host_is_checked_too(monkeypatch, tmp_path):
    """Playlist ze stejného webu jako stránka se dřív nekontroloval – jeho segmenty ale mohou mířit do místní sítě."""
    monkeypatch.setattr(sniffer.netsafe, "host_ok", lambda u: "10.0.0" not in u)
    monkeypatch.setattr(sniffer, "_fetch_playlist", lambda url, headers, trusted: (200, {}, b"#EXTM3U\n#EXTINF:4,\nhttp://10.0.0.5/secret.ts\n#EXT-X-ENDLIST\n"))
    spawned = []

    async def spawn(*a, **k):
        spawned.append(a)
        raise AssertionError("ffmpeg se nesmí spustit")
    monkeypatch.setattr(sniffer, "spawn_proc", spawn)
    engines = SimpleNamespace(get=lambda n: SimpleNamespace(bin_path=lambda *a: "/usr/bin/ffmpeg-fake" if not a else None))
    ctx = Ctx({**DEFAULTS}, engines, tmp_path)
    sn = {"referer": "https://page.example/v", "cookies": [],
          "candidates": [{"kind": "hls", "url": "https://page.example/v.m3u8", "audio": None, "height": None, "rank": 2, "live": False}]}
    with pytest.raises(ResolveError, match="mimo veřejný internet"):
        asyncio.run(sniffer.download(sn, ctx, tmp_path / "stg", "v", lambda **k: None, ProcHolder()))
    assert spawned == []


def test_variant_playlists_are_fetched_and_checked(monkeypatch):
    bodies = {"https://cdn.example/master.m3u8": b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nhttps://cdn.example/v1.m3u8\n",
              "https://cdn.example/v1.m3u8": b"#EXTM3U\n#EXTINF:4,\nhttp://10.0.0.9/seg.ts\n"}
    seen = []

    def fetch(url, headers, trusted):
        seen.append(url)
        return 200, {}, bodies[url]
    monkeypatch.setattr(sniffer, "_fetch_playlist", fetch)
    monkeypatch.setattr(sniffer.netsafe, "host_ok", lambda u: "10.0.0" not in u)
    assert asyncio.run(sniffer.hls_hosts_ok("https://cdn.example/master.m3u8", "https://page.example/")) is False
    assert seen == ["https://cdn.example/master.m3u8", "https://cdn.example/v1.m3u8"]


# --- 6) yt-dlp: cesta souboru jen ze staging složky -------------------------------------------------------------------
def test_staged_path_accepts_only_files_inside_staging(tmp_path):
    stg = tmp_path / "stg"
    stg.mkdir()
    (stg / "v.mkv").write_bytes(b"x")
    (stg / "esc").symlink_to(tmp_path)                                   # odkaz ven ze staging složky
    assert ytdlp.staged_path(str(stg / "v.mkv"), stg) == str(stg / "v.mkv")
    assert ytdlp.staged_path("/etc/passwd", stg) is None
    assert ytdlp.staged_path(str(stg / ".." / "x.mkv"), stg) is None
    assert ytdlp.staged_path(str(stg / "esc" / "x.mkv"), stg) is None


def _fake_ytdlp(tmp_path, lines: list[str]):
    exe = tmp_path / "fake-ytdlp"
    exe.write_text("#!/bin/sh\n" + "".join(f"echo '{l}'\n" for l in lines) + "exit 0\n")
    exe.chmod(stat.S_IRWXU)

    class B:
        def __init__(self, p): self.p = p
        def bin_path(self): return self.p

    class E:
        def get(self, n): return B(str(exe) if n == "yt-dlp" else None)
    return Ctx({**DEFAULTS, "cookies_mode": "none", "mkv_to_mp4": False}, E(), tmp_path)


def test_ytdlp_ignores_vdfile_outside_staging(tmp_path):
    stg = tmp_path / "stg"
    stg.mkdir()
    victim = tmp_path / "important.txt"
    victim.write_text("data")
    ctx = _fake_ytdlp(tmp_path, [f"VDFILE {victim}"])
    res = asyncio.run(ytdlp.download("https://x.example/v", None, ctx, stg, "v", None, lambda **k: None, ProcHolder()))
    assert "file" not in res or Path(res["file"]) != victim


def test_ytdlp_normal_vdfile_still_works(tmp_path):
    stg = tmp_path / "stg"
    stg.mkdir()
    video = stg / "v.mkv"
    video.write_bytes(b"x")
    ctx = _fake_ytdlp(tmp_path, [f"VDFILE {tmp_path}/elsewhere.mkv", f"VDFILE {video}"])
    res = asyncio.run(ytdlp.download("https://x.example/v", None, ctx, stg, "v", None, lambda **k: None, ProcHolder()))
    assert Path(res["file"]) == video


# --- 7) ffmpeg na miniatury -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("head,fmt", [
    (b"\xff\xd8\xff\xe0" + b"\0" * 12, "jpeg_pipe"),
    (b"\x89PNG\r\n\x1a\n" + b"\0" * 8, "png_pipe"),
    (b"RIFF\0\0\0\0WEBPVP8 ", "webp_pipe"),
    (b"GIF89a" + b"\0" * 10, "gif"),
    (b"BM" + b"\0" * 14, "bmp_pipe"),
    (b"\0\0\0\x1cftypavif\0\0\0\0", "mov"),
])
def test_to_jpg_pins_demuxer_and_file_protocol(monkeypatch, tmp_path, head, fmt):
    src = tmp_path / "t.img"
    src.write_bytes(head + b"\0" * 64)
    dest = tmp_path / "t.jpg"
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        dest.write_bytes(b"\xff\xd8\xff")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(thumbs.subprocess, "run", run)
    assert thumbs.to_jpg("ffmpeg", src, dest) is True
    cmd = calls[0]
    i = cmd.index("-i")
    assert cmd[i + 1] == "file:" + str(src)
    assert cmd[cmd.index("-protocol_whitelist") + 1] == "file" and cmd.index("-protocol_whitelist") < i
    assert cmd[cmd.index("-f") + 1] == fmt and cmd.index("-f") < i


def test_to_jpg_refuses_non_images(monkeypatch, tmp_path):
    src = tmp_path / "evil.img"
    src.write_text("#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n")
    calls = []
    monkeypatch.setattr(thumbs.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    assert thumbs.to_jpg("ffmpeg", src, tmp_path / "o.jpg") is False and calls == []
