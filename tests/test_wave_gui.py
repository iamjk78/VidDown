"""Vlna oprav GUI po hloubkové revizi: logy a enginy (časovač, 401, obnovování), klíč API, historie, odběry, přístupnost."""
import re
from pathlib import Path

APP_JS = (Path(__file__).resolve().parent.parent / "src" / "viddown" / "web" / "app.js").read_text(encoding="utf-8")


def _fn(name, end_marker):
    start = APP_JS.index(name)
    return APP_JS[start:APP_JS.index(end_marker, start + len(name))]


def test_logs_timer_is_set_before_the_first_request_and_refresh_is_gentle():
    body = _fn("async function renderLogs", "async function loadLogs")
    assert body.index("App.timer = setInterval") < body.index("await loadLogs(true)")
    assert "10000" in body and "document.hidden" in body and "$('#lgbox')" in body
    assert "live: true" in body                                                 # výchozí zůstává zapnuté
    load = _fn("async function loadLogs", "function openClearLogs")
    assert "f.busy" in load and "seq !== f.seq" in load                         # nový dotaz jen po doběhnutí předchozího, starší odpověď nepřepíše novější
    assert "box._html !== html" in load                                         # beze změny se nepřekresluje (výběr textu zůstane)


def test_engines_timer_is_set_before_the_first_request():
    body = _fn("async function renderEngines", "async function loadEngines")
    assert body.index("App.timer = setInterval") < body.index("await loadEngines()")
    assert "2500" in body


def test_api_key_is_created_only_by_a_button_in_the_dialog():
    body = _fn("function openApiToken", "function openToken")
    assert "id=\"atmake\"" in body and "confirm(" in body
    assert body.index("api('/api/settings/api-token'") > body.index(".onclick = async")   # POST až po stisku tlačítka
    assert "nodismiss" in body and "document.contains(box)" in body
    assert "python3" in body and "viddown_mcp_server.py" in body and "-m viddown.mcp_server" not in body
    assert "'<key>'" in body and "'<klíč>'" in body
    # okno se nezavře, ani když se třída nodismiss přidá až po otevření
    assert "classList.contains('nodismiss')" in _fn("function modal(", "async function openDirPicker")


def test_api_key_card_is_found_by_settings_search():
    m = re.search(r"\{ type: 'apitoken'[^}]*\}", APP_JS)
    assert m and "label:" in m.group(0) and "hint:" in m.group(0)
    text = m.group(0).lower()
    for word in ("mcp", "klíč", "key", "api"):
        assert word in text


def test_history_forget_resets_and_single_delete_asks():
    body = _fn("async function renderHistory", "function pagerHtml")
    assert "H.forget = false" in body
    assert "histSyncQ()" in body                                                # rozepsané hledání se před mazáním podle filtru použije
    assert "Smazat celou historii" in body and "zobrazených záznamů (podle hledání, stavu a období)" in body
    assert "shown records (by search, status and period)" in body
    load = _fn("async function loadHistory", "function openPlayer")
    assert "if (H.forget && !confirm(" in load
    assert "!$('#hlist') || !$('#htot')" in load
    assert "function syncClearLabel()" in APP_JS
    bulk = _fn("function bulkBar", "async function loadHistory")
    assert "syncClearLabel()" in bulk


def test_subscription_playlist_option_toggle_and_paused_state():
    new = _fn("function renderSubNew", "function renderSub()")
    assert 'id="saplrow"' in new and "isYtChannel" in new and "mode !== 'page'" in new
    act = _fn("async function subAction", "/* ------------------------------------------------------------ vytížení procesoru")
    assert "App.subBusy" in act and "cur.enabled = r ? want : prev" in act
    head = _fn("function updateSubHead", "function renderSubSettings")
    assert "App.subBusy.has(s.id) ? 'disabled'" in head
    assert "Odběr je pozastaven" in head and "aria-label=\"enabled\"" not in APP_JS
    assert "'Subscription is paused'" in _fn("function statusLine", "function k2sDetails")


def test_accessibility_and_k2s_wait_is_not_red():
    aria = _fn("function ariaSync", "new MutationObserver")
    assert "button.toggle" in aria and "'switch'" in aria and "aria-checked" in aria
    assert 'id="eat" aria-label=' in APP_JS
    assert 'aria-label="dark mode"' not in APP_JS
    assert "j.stage === 'wait' ? 't2' : 'err'" in _fn("function statusLine", "function k2sDetails")
    assert "capArch" not in APP_JS
