"""Vlna 3C: ověření kontrolních součtů stažených enginů (yt-dlp, deno) a zpřísnění Docker compose – offline."""
import hashlib
import io
import re
import zipfile
from pathlib import Path

import pytest

from viddown import engines as eng
from viddown.config import Settings
from viddown.db import DB
from viddown.engines import EXE, EngineManager, Release

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def mgr(data):
    return EngineManager(data, Settings(), DB(data / "t.db"))


def fake_net(monkeypatch, files: dict):
    """Falešné `_download`: URL -> obsah (bytes); chybějící URL = chyba sítě."""
    fetched = []

    def dl(url, dest, timeout=600):
        fetched.append(url)
        if url not in files:
            raise OSError(f"HTTP 404 {url}")
        Path(dest).write_bytes(files[url])
    monkeypatch.setattr(eng, "_download", dl)
    return fetched


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def engine_log(m) -> str:
    return "\n".join(x["msg"] for x in m.db.kv_get("engine_log", []))


# ------------------------------------------------------------------ yt-dlp

def ytdlp_release(m, payload: bytes, sums: bytes | None, version="2027.01.01"):
    y = m.get("yt-dlp")
    a = y._asset()
    assets = {a: "https://x/yt"}
    files = {"https://x/yt": payload}
    if sums is not None:
        assets["SHA2-256SUMS"] = "https://x/sums"
        files["https://x/sums"] = sums
    return y, a, Release(version, assets), files


def test_ytdlp_checksum_match_installs(mgr, monkeypatch):
    payload = b"#!/bin/sh\necho yt\n"
    a = mgr.get("yt-dlp")._asset()
    sums = f"{'0' * 64}  yt-dlp.tar.gz\n{sha(payload)}  {a}\n".encode()
    y, a, rel, files = ytdlp_release(mgr, payload, sums)
    fake_net(monkeypatch, files)
    v = y.install(rel)
    assert (y.root / v / ("yt-dlp" + EXE)).read_bytes() == payload
    assert "ověřen" in engine_log(mgr)
    assert not list(y.root.glob(".stage-*"))


def test_ytdlp_checksum_mismatch_rejects_update_and_keeps_old(mgr, monkeypatch):
    y = mgr.get("yt-dlp")
    (y.root / "2026.01.01").mkdir()
    (y.root / "2026.01.01" / ("yt-dlp" + EXE)).write_text("old")
    y.set_current("2026.01.01")
    payload = b"podvrzeny program"
    a = y._asset()
    _, a, rel, files = ytdlp_release(mgr, payload, f"{sha(b'pravy program')}  {a}\n".encode())
    fake_net(monkeypatch, files)
    monkeypatch.setattr(y, "latest_release", lambda: rel)
    monkeypatch.setattr(y, "system_version", lambda: None)
    tested = []
    monkeypatch.setattr(y, "test", lambda v: (tested.append(v), (True, "OK"))[1])
    r = mgr.update("yt-dlp")
    assert r["status"] == "error"
    assert "kontrolní součet" in r["message"] and "nesouhlasí" in r["message"]
    assert y.current() == "2026.01.01"
    assert not (y.root / rel.version).exists()
    assert not list(y.root.glob(".stage-*"))
    assert tested == []                                   # nic se nespouštělo
    assert "nesouhlasí" in engine_log(mgr)


def test_ytdlp_missing_sums_warns_and_installs(mgr, monkeypatch):
    payload = b"yt bez souctu"
    y, a, rel, files = ytdlp_release(mgr, payload, None)
    fake_net(monkeypatch, files)
    v = y.install(rel)
    assert (y.root / v / ("yt-dlp" + EXE)).read_bytes() == payload
    log = engine_log(mgr)
    assert "VAROVÁNÍ" in log and "SHA2-256SUMS" in log and "bez ověření" in log


def test_ytdlp_sums_download_failure_warns_and_installs(mgr, monkeypatch):
    payload = b"yt"
    y, a, rel, files = ytdlp_release(mgr, payload, b"x")
    del files["https://x/sums"]                            # soubor je ve vydání, ale stažení selže
    fake_net(monkeypatch, files)
    v = y.install(rel)
    assert (y.root / v / ("yt-dlp" + EXE)).exists()
    assert "nejde stáhnout" in engine_log(mgr)


def test_ytdlp_sums_without_our_asset_warns(mgr, monkeypatch):
    payload = b"yt"
    y, a, rel, files = ytdlp_release(mgr, payload, f"{sha(payload)}  jiny-soubor\n".encode())
    fake_net(monkeypatch, files)
    y.install(rel)
    assert "chybí součet" in engine_log(mgr)


# ------------------------------------------------------------------ deno

def deno_zip(content=b"deno-bin") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("deno" + EXE, content)
    return buf.getvalue()


def deno_release(m, z: bytes, sumtext: bytes | None):
    d = m.get("deno")
    a = d._asset()
    assets = {a: "https://x/deno.zip"}
    files = {"https://x/deno.zip": z}
    if sumtext is not None:
        assets[a + ".sha256sum"] = "https://x/deno.sum"
        files["https://x/deno.sum"] = sumtext
    return d, a, Release("2.9.0", assets), files


def test_deno_checksum_match_installs(mgr, monkeypatch):
    z = deno_zip()
    a = mgr.get("deno")._asset()
    d, a, rel, files = deno_release(mgr, z, f"{sha(z)}  {a}\n".encode())
    fake_net(monkeypatch, files)
    v = d.install(rel)
    assert (d.root / v / ("deno" + EXE)).read_bytes() == b"deno-bin"


def test_deno_checksum_powershell_format(mgr, monkeypatch):
    z = deno_zip()
    a = mgr.get("deno")._asset()
    text = (f"\nAlgorithm       Hash                                                                   Path\n"
            f"---------       ----                                                                   ----\n"
            f"SHA256          {sha(z).upper()}       D:\\a\\deno\\deno\\target\\release\\\n"
            f"                                                                                       {a}\n").encode()
    d, a, rel, files = deno_release(mgr, z, text)
    fake_net(monkeypatch, files)
    d.install(rel)
    assert "ověřen" in engine_log(mgr)


def test_deno_checksum_mismatch_nothing_installed(mgr, monkeypatch):
    z = deno_zip()
    a = mgr.get("deno")._asset()
    d, a, rel, files = deno_release(mgr, z, f"{'a' * 64}  {a}\n".encode())
    fake_net(monkeypatch, files)
    with pytest.raises(RuntimeError, match="nesouhlasí"):
        d.install(rel)
    assert not (d.root / rel.version).exists()
    assert not list(d.root.glob(".stage-*"))


def test_deno_missing_sum_warns_and_installs(mgr, monkeypatch):
    z = deno_zip()
    d, a, rel, files = deno_release(mgr, z, None)
    fake_net(monkeypatch, files)
    v = d.install(rel)
    assert (d.root / v / ("deno" + EXE)).exists()
    assert "VAROVÁNÍ" in engine_log(mgr)


def test_parse_checksum_requires_name_in_shared_file():
    h = "b" * 64
    assert eng._parse_checksum(f"{h}  yt-dlp_linux\n", "yt-dlp_macos") is None
    assert eng._parse_checksum(f"{h} *yt-dlp_macos\n", "yt-dlp_macos") == h
    assert eng._parse_checksum(f"{h}\n", "deno.zip", single=True) == h
    assert eng._parse_checksum(f"{h}\n{'c' * 64}\n", "deno.zip", single=True) is None


# ------------------------------------------------------------------ Docker

COMPOSE = ["docker-compose.yml", "docker-compose.synology.yml", "docker-compose.desktop.yml"]


@pytest.mark.parametrize("name", COMPOSE)
def test_compose_no_new_privileges(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    assert re.search(r"^\s+security_opt:\s*\n\s+- no-new-privileges:true", text, re.M)


def test_entrypoint_drops_privileges_without_setuid_tools():
    """no-new-privileges je bezpečné jen proto, že entrypoint přepíná uživatele přes setpriv (jen odebírá práva)."""
    ep = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "setpriv --reuid" in ep
    code = "\n".join(l for l in ep.splitlines() if not l.lstrip().startswith("#"))
    assert not re.search(r"\b(sudo|su|gosu|su-exec)\b", code)


def test_synology_compose_warns_about_placeholder_password():
    text = (ROOT / "docker-compose.synology.yml").read_text(encoding="utf-8")
    assert "ZMENTE-TOTO-HESLO" in text and "odmítne" in text
    from viddown.config import placeholder_password
    for name in COMPOSE:                                      # žádný compose nemá funkční výchozí heslo
        for m in re.finditer(r"^\s+VIDDOWN_PASSWORD:\s*\"([^\"]*)\"", (ROOT / name).read_text(encoding="utf-8"), re.M):
            assert placeholder_password(m.group(1))
