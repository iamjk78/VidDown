"""Menu OCR, čtení: jistota, varianty předzpracování a výběr nejlepší (falešný tesseract a ffmpeg ve skriptech)."""
import json
import shutil
import stat
import subprocess
import sys

import pytest

from viddown import ocr, ocrprep

TSV_HEAD = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"


def tsv(*words, block=1):
    """words: (conf, text) po jednom na řádek."""
    return TSV_HEAD + "".join(f"5\t1\t{block}\t1\t{i}\t1\t0\t0\t10\t10\t{c}\t{t}\n" for i, (c, t) in enumerate(words, 1))


FAKE_TESS = """#!{py}
import json, os, re, sys
d = os.environ["FAKE_DIR"]
open(os.path.join(d, "tess.log"), "a").write(json.dumps(sys.argv[1:]) + "\\n")
cfg = json.load(open(os.path.join(d, "cfg.json")))
if "0" == sys.argv[sys.argv.index("--psm") + 1]:
    if cfg.get("osd_fail"):
        sys.exit(1)
    sys.stdout.write(cfg.get("osd", ""))
    sys.exit(0)
body = open(sys.argv[1], errors="replace").read()
m = re.search(r"VF=(.*)", body)
vf = m.group(1) if m else ""
rot = "r90" if "transpose=1" in vf else "r270" if "transpose=2" in vf else "r0"
mode = "bin" if "lut=" in vf else "inv" if "negate" in vf else "gray" if "format=gray" in vf else "plain"
sys.stdout.write(cfg.get("out", {{}}).get(rot + "+" + mode, cfg.get("default", "")))
"""

FAKE_FFMPEG = """#!{py}
import json, os, sys
d = os.environ["FAKE_DIR"]
a = sys.argv[1:]
open(os.path.join(d, "ffmpeg.log"), "a").write(json.dumps(a) + "\\n")
if os.path.exists(os.path.join(d, "ffmpeg_fail")):
    sys.exit(1)
src = a[a.index("-i") + 1]
vf = a[a.index("-vf") + 1] if "-vf" in a else ""
open(a[-1], "wb").write(open(src, "rb").read() + ("\\nVF=" + vf).encode())
"""


@pytest.fixture
def fake(tmp_path, monkeypatch):
    d = tmp_path / "fake"
    d.mkdir()
    monkeypatch.setenv("FAKE_DIR", str(d))
    for name, body in (("tesseract", FAKE_TESS), ("ffmpeg", FAKE_FFMPEG)):
        p = d / name
        p.write_text(body.format(py=sys.executable))
        p.chmod(p.stat().st_mode | stat.S_IXUSR)

    class F:
        tess = str(d / "tesseract")
        ffmpeg = str(d / "ffmpeg")

        def cfg(self, **kw):
            (d / "cfg.json").write_text(json.dumps(kw))

        def calls(self, name):
            f = d / name
            return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

        def fail_ffmpeg(self):
            (d / "ffmpeg_fail").write_text("1")

    f = F()
    f.cfg()
    return f


@pytest.fixture
def img(tmp_path):
    p = tmp_path / "t.png"
    p.write_bytes(b"IMG")
    return p


def vf_of(call):
    return call[call.index("-vf") + 1]


# --- jistota a vyřazená slova -----------------------------------------------------------------------------

def test_confidence_is_weighted_by_characters():
    text, conf, dropped = ocr.parse_tsv(tsv((90, "abcd"), (60, "ef")))
    assert text == "abcd\nef"
    assert conf == pytest.approx((90 * 4 + 60 * 2) / 6)
    assert dropped == 0


def test_dropped_counts_only_low_confidence_nonempty_words():
    text, conf, dropped = ocr.parse_tsv(tsv((95, "Sleva"), (30, "x"), (59, "yy"), (10, ""), (90, "---")))
    assert text == "Sleva"
    assert conf == 95
    assert dropped == 2                   # prázdné slovo se nepočítá, slovo bez písmen s vysokou jistotou taky ne


def test_no_kept_word_has_no_confidence():
    assert ocr.parse_tsv(tsv((10, "abc"))) == ("", None, 1)
    assert ocr.parse_tsv("") == ("", None, 0)


def test_read_returns_result_with_confidence(fake, img):
    fake.cfg(default=tsv((80, "Slevova"), (20, "sum")))
    r = ocr.read(img, fake.tess, "ces+eng", fake.ffmpeg)
    assert (r.text, r.confidence, r.dropped, r.variant) == ("Slevova", 80, 1, "r0+plain")
    assert len(fake.calls("ffmpeg.log")) == 1                  # i r0+plain jde přes prepare (zvětšení úzkých)
    args = fake.calls("tess.log")[0]
    assert args[1:] == ["stdout", "-l", "ces+eng", "--psm", "11", "tsv"]


def test_read_unknown_variant_and_missing_file(fake, img, tmp_path):
    with pytest.raises(ValueError):
        ocr.read(img, fake.tess, "eng", fake.ffmpeg, "r180+plain")
    with pytest.raises(ocr.OcrError):
        ocr.read(tmp_path / "nic.png", fake.tess, "eng", fake.ffmpeg)


def test_read_variant_without_ffmpeg_is_an_error(fake, img):
    with pytest.raises(ocr.OcrError):
        ocr.read(img, fake.tess, "eng", None, "r90+gray")


def test_read_non_native_format_goes_through_ffmpeg(fake, tmp_path):
    p = tmp_path / "t.webp"
    p.write_bytes(b"W")
    fake.cfg(default=tsv((90, "Ahoj")))
    assert ocr.recognize(p, fake.tess, "eng", fake.ffmpeg) == "Ahoj"
    assert len(fake.calls("ffmpeg.log")) == 1


def test_tesseract_failure_is_ocr_error(tmp_path, img):
    exe = tmp_path / "bad"
    exe.write_text("#!/bin/sh\necho boom >&2\nexit 2\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    with pytest.raises(ocr.OcrError, match="boom"):
        ocr.read(img, str(exe), "eng")


# --- read_best --------------------------------------------------------------------------------------------

def test_all_variants_false_tries_only_plain(fake, img):
    fake.cfg(default=tsv((50, "abcdef")))
    best, tried = ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, all_variants=False)
    assert [t.variant for t in tried] == ["r0+plain"]
    assert best is tried[0]


def test_best_is_highest_confidence_with_three_chars(fake, img):
    fake.cfg(out={
        "r0+plain": tsv((70, "Sleva")),
        "r0+gray": tsv((99, "ab")),                     # moc krátké, nesmí vyhrát
        "r0+bin": tsv((80, "Sleva20")),
        "r0+inv": tsv((75, "Sleva")),
    })
    best, tried = ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[])
    assert len(tried) == len(ocr.VARIANTS)
    assert (best.variant, best.confidence) == ("r0+bin", 80)


def test_first_result_when_nothing_qualifies(fake, img):
    fake.cfg(default=tsv((90, "a")))
    best, tried = ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[])
    assert best is tried[0] and best.variant == "r0+plain"


def test_early_stop_at_good_enough(fake, img):
    fake.cfg(out={"r0+plain": tsv((60, "Slevaa")), "r0+gray": tsv((90, "Slevaa")), "r0+bin": tsv((99, "Slevaa"))})
    best, tried = ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[])
    assert [t.variant for t in tried] == ["r0+plain", "r0+gray"]
    assert best.variant == "r0+gray"


def test_order_comes_first_and_rest_follows_default(fake, img):
    fake.cfg(default="")
    _, tried = ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=["r90+gray", "r270+inv"])
    names = [t.variant for t in tried]
    assert names[:2] == ["r90+gray", "r270+inv"]
    assert names[2:] == [v for v in ocr.VARIANTS if v not in names[:2]]


def test_unknown_variant_in_order_raises(fake, img):
    with pytest.raises(ValueError):
        ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=["r0+nic"])


def test_osd_rotation_puts_matching_rotation_first_when_no_order(fake, img):
    fake.cfg(osd="Page number: 0\nOrientation in degrees: 90\nRotate: 270\n", default="")
    _, tried = ocr.read_best(img, fake.tess, "eng", fake.ffmpeg)
    assert [t.variant for t in tried[:4]] == [f"r270+{m}" for m in ("plain", "gray", "bin", "inv")]
    assert len(tried) == len(ocr.VARIANTS)


def test_explicit_order_skips_osd(fake, img):
    fake.cfg(osd="Rotate: 90\n", default="")
    ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[])
    assert all("0" != c[c.index("--psm") + 1] for c in fake.calls("tess.log"))


def test_failing_variants_are_skipped_but_all_failing_raises(fake, img):
    fake.cfg(default=tsv((70, "Sleva")))
    best, tried = ocr.read_best(img, fake.tess, "eng", None, order=[])        # bez ffmpeg jen r0+plain přímo
    assert [t.variant for t in tried] == ["r0+plain"]
    fake.fail_ffmpeg()
    with pytest.raises(ocr.OcrError):
        ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[])
    with pytest.raises(ocr.OcrError):
        ocr.read_best(img.parent / "chybi.png", fake.tess, "eng", fake.ffmpeg, order=[])


def test_short_good_result_does_not_stop_early(fake, img):
    fake.cfg(out={"r0+plain": tsv((95, "Sleva")), "r0+gray": tsv((90, "Slevaa"))})      # 5 znaků nestačí, 6 ano
    _, tried = ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[])
    assert [t.variant for t in tried] == ["r0+plain", "r0+gray"]


def test_stop_early_false_reads_everything(fake, img):
    fake.cfg(default=tsv((99, "Slevaaaa")))
    _, tried = ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[], stop_early=False)
    assert len(tried) == len(ocr.VARIANTS)


def test_score_is_confidence_times_alnum_chars(fake, img):
    fake.cfg(out={"r0+plain": tsv((92, "abc")), "r0+gray": tsv((70, "Sleva 2026"))})   # 276 proti 70*9=630
    best, _ = ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[])
    assert best.variant == "r0+gray"


def test_rotated_needs_margin_unless_osd_agrees(fake, img):
    out = {"r0+plain": tsv((70, "Sleva 2026")), "r90+plain": tsv((75, "Sleva 2026"))}   # 1,07× < 1,25×
    fake.cfg(out=out)
    best, _ = ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[])
    assert best.variant == "r0+plain"
    fake.cfg(out={"r0+plain": tsv((70, "Sleva 2026")), "r90+plain": tsv((75, "Sleva 20266"))})   # 1,19×
    assert ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[])[0].variant == "r0+plain"
    fake.cfg(out={"r0+plain": tsv((70, "Sleva")), "r90+plain": tsv((75, "Sleva 2026"))})         # velká převaha
    assert ocr.read_best(img, fake.tess, "eng", fake.ffmpeg, order=[])[0].variant == "r90+plain"
    # OSD stejné otočení potvrdí, i bez převahy
    fake.cfg(osd="Rotate: 90\n", out=out)
    assert ocr.read_best(img, fake.tess, "eng", fake.ffmpeg)[0].variant == "r90+plain"
    # OSD jiné otočení rotaci r90 nepotvrdí
    fake.cfg(osd="Rotate: 270\n", out=out)
    assert ocr.read_best(img, fake.tess, "eng", fake.ffmpeg)[0].variant == "r0+plain"


def test_r0_plain_is_upscaled_and_osd_runs_on_prepared_png(fake, tmp_path):
    p = tmp_path / "t.webp"
    p.write_bytes(b"W")
    fake.cfg(osd="Rotate: 0\n", default=tsv((90, "Slevaa")))
    best, _ = ocr.read_best(p, fake.tess, "eng", fake.ffmpeg)
    assert best.variant == "r0+plain"
    ff = fake.calls("ffmpeg.log")
    assert all("lt(iw," in vf_of(c) for c in ff) and len(ff) >= 2          # OSD + čtení
    osd_calls = [c for c in fake.calls("tess.log") if c[c.index("--psm") + 1] == "0"]
    assert len(osd_calls) == 1 and osd_calls[0][0].endswith(".png")


# --- prepare ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("variant, present, absent", [
    ("r0+plain", [], ["transpose", "format=gray", "lut=", "negate"]),
    ("r90+plain", ["transpose=1"], ["transpose=2"]),
    ("r270+gray", ["transpose=2", "format=gray"], ["transpose=1", "lut=", "negate"]),
    ("r0+bin", ["format=gray", "lut="], ["negate"]),
    ("r0+inv", ["format=gray", "negate"], ["lut="]),
])
def test_prepare_builds_filter_per_variant(fake, img, tmp_path, variant, present, absent):
    dst = tmp_path / "o.png"
    assert ocrprep.prepare(img, dst, variant, fake.ffmpeg) == dst
    assert dst.is_file()
    call = fake.calls("ffmpeg.log")[0]
    vf = vf_of(call)
    assert "-frames:v" in call and call[-1] == str(dst)
    assert "lanczos" in vf and f"lt(iw,{ocrprep.UPSCALE_BELOW})" in vf
    assert all(x in vf for x in present)
    assert not any(x in vf for x in absent)


def test_prepare_errors(fake, img, tmp_path):
    with pytest.raises(ValueError):
        ocrprep.prepare(img, tmp_path / "o.png", "r180+plain", fake.ffmpeg)
    with pytest.raises(ocr.OcrError):
        ocrprep.prepare(img, tmp_path / "o.png", "r0+bin", str(tmp_path / "neexistuje"))
    fake.fail_ffmpeg()
    with pytest.raises(ocr.OcrError):
        ocrprep.prepare(img, tmp_path / "o.png", "r0+bin", fake.ffmpeg)


# --- osd_rotation -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("out, expected", [
    ("Page number: 0\nOrientation in degrees: 0\nRotate: 0\nOrientation confidence: 9.1\n", 0),
    ("Orientation in degrees: 270\nRotate: 90\n", 90),
    ("Orientation in degrees: 90\nRotate: 270\n", 270),
    ("Orientation in degrees: 180\nRotate: 180\n", None),
    ("Orientation in degrees: 90\n", 270),                      # bez řádku Rotate
    ("nesmysl\n", None),
    ("", None),
])
def test_osd_rotation_parsing(fake, img, out, expected):
    fake.cfg(osd=out)
    assert ocrprep.osd_rotation(img, fake.tess) == expected


def test_osd_rotation_failure_is_none(fake, img, tmp_path):
    fake.cfg(osd_fail=True)
    assert ocrprep.osd_rotation(img, fake.tess) is None
    assert ocrprep.osd_rotation(img, str(tmp_path / "neexistuje")) is None


# --- skutečné nástroje (přeskočitelné) --------------------------------------------------------------------

def test_real_tools_prepare_variants_and_read_blank_image(tmp_path):
    ffmpeg, tess = shutil.which("ffmpeg"), ocr.binary()
    if not ffmpeg or not tess:
        pytest.skip("chybí ffmpeg nebo tesseract")
    lang = ocr.langs(tess)
    if not lang:
        pytest.skip("tesseract nemá jazyky")
    src = tmp_path / "w.png"
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=white:s=300x120",
                    "-frames:v", "1", str(src)], check=True, timeout=30)
    for v in ocr.VARIANTS:
        dst = ocrprep.prepare(src, tmp_path / f"{v}.png", v, ffmpeg)
        assert dst.stat().st_size > 0
    r = ocr.read(src, tess, lang, ffmpeg, "r90+bin")
    assert r.confidence is None and r.text == ""
