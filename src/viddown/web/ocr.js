/* Menu OCR (sekce 32 plánu): fronta, historie, opravy, pravidla záměn, nastavení míst. Implementuje agent E.
   Vystavuje window.renderOcr(), window.ocrTick() a window.ocrAdd(items). Používá pomocné funkce z app.js ($, $$, api, act, toast, T, esc, ic). */
(function () {
  'use strict';
  /* jazyky z API: text „ces+eng“ (smlouva) nebo seznam */
  const ocrLangs = v => (Array.isArray(v) ? v : String(v || '').split('+')).filter(Boolean).join(', ') || '—';
  const TABS = ['queue', 'history', 'rules', 'settings'];
  const PLACES = [['catalog', 'Katalog', 'Catalog'], ['queue', 'Fronta', 'Queue'], ['history', 'Historie', 'History'], ['subs', 'Odběry', 'Subscriptions']];
  const O = {
    tab: 'queue', state: null, hist: { items: [], total: 0 }, rules: null,
    states: ['done', 'failed', 'cancelled'], q: '', offset: 0, limit: 50, edit: null, editText: '', editErr: '', qt: null, seq: 0, busy: false,
    sig: {}, down: false, lastTick: 0, lastHist: 0, addKey: '', addAt: 0,
  };

  /* Překreslení jen při změně dat a nikdy pod rukama uživatele (stisknuté tlačítko myši, označený text). */
  const same = (k, v) => { const j = JSON.stringify(v); if (O.sig[k] === j) return true; O.sig[k] = j; return false; };
  const held = host => {
    if (O.down) return true;
    const s = window.getSelection && window.getSelection();
    if (s && !s.isCollapsed && String(s).length && host && ((s.anchorNode && host.contains(s.anchorNode)) || (s.focusNode && host.contains(s.focusNode)))) return true;
    return false;
  };
  if (!window.__ocrMouse) {
    window.__ocrMouse = true;
    document.addEventListener('mousedown', e => { const m = $('#main'); O.down = !!(m && e.target && m.contains(e.target)); }, true);
    const up = () => { O.down = false; };
    document.addEventListener('mouseup', up, true); document.addEventListener('dragend', up, true); window.addEventListener('blur', up);
  }

  const fmtDate = t => (t ? new Date(t * 1000).toLocaleString('cs-CZ', { day: 'numeric', month: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit' }) : '—');
  const conf = c => (c == null ? '—' : Math.round(c) + ' %');
  const stBadge = j => {
    if (j.state === 'done') return `<span class="badge b-ok">${T('Hotovo', 'Done')}</span>`;
    if (j.state === 'failed') return `<span class="badge b-err" title="${esc(j.error || '')}">${T('Chyba', 'Failed')}</span>`;
    if (j.state === 'cancelled') return `<span class="badge b-warn">${T('Zrušeno', 'Cancelled')}</span>`;
    if (j.state === 'running') return `<span class="badge b-yt">${T('Čte se', 'Reading')}</span>`;
    return `<span class="badge b-yt">${T('Čeká', 'Waiting')}</span>`;
  };
  const thumb = (url, cls = '') => (url ? `<img class="ocr-th ${cls}" src="${esc(url)}" alt="" loading="lazy">` : `<div class="ocr-th ocr-th0 ${cls}">${ic('image', 18)}</div>`);
  const urlOf = j => j.picture_url || (j.picture ? `/api/ocr/picture/${j.id}` : '');

  function tabFromHash() {
    const t = (typeof App !== 'undefined' && App.args && App.args[0]) || '';
    if (TABS.includes(t)) O.tab = t;
  }
  function setTab(t) {
    O.tab = t; O.edit = null; O.sig = {};
    try { history.replaceState(null, '', '#ocr/' + t); if (typeof App !== 'undefined') App.args = [t]; } catch (e) { /* ignorovat */ }
    paint();
  }

  /* ------------------------------------------------------------ kostra */
  function paint() {
    const main = $('#main'); if (!main) return;
    const st = O.state;
    const status = !st ? `<span class="t2">${T('Načítá se…', 'Loading…')}</span>`
      : st.available ? `<span class="badge b-ok">${T('tesseract k dispozici', 'tesseract available')}</span> <span class="t2 fs12">${T('jazyky', 'languages')}: ${esc(ocrLangs(st.langs))}</span>`
        : `<span class="badge b-err">${T('tesseract není nainstalován', 'tesseract not installed')}</span> <span class="t2 fs12">${T('Bez něj se nic nečte.', 'Nothing is read without it.')}</span>`;
    const cnt = (st && st.counts) || {};
    const tabs = [['queue', T('Fronta', 'Queue'), (cnt.queued || 0) + (cnt.running || 0)], ['history', T('Historie', 'History'), 0], ['rules', T('Pravidla záměn', 'Replacement rules'), 0], ['settings', T('Nastavení OCR', 'OCR settings'), 0]];
    main.innerHTML = `
    <div class="row gap12 wrap"><div><h1>OCR</h1><div class="row gap8 wrap ocr-status" style="margin-top:4px">${status}</div></div></div>
    <div class="seg ocr-tabs" id="ocrtabs">${tabs.map(([k, l, n]) => `<button class="${O.tab === k ? 'on' : ''}" data-ocrtab="${k}">${l}${n ? ` <span class="ocr-n">${n}</span>` : ''}</button>`).join('')}</div>
    <div id="ocrbody"></div>`;
    $('#ocrtabs').onclick = e => { const b = e.target.closest('[data-ocrtab]'); if (b) setTab(b.dataset.ocrtab); };
    paintBody(true);
  }
  function paintStatus() { /* přepsat jen stavový řádek a čítač, ne tělo */
    const st = O.state; if (!st || !$('#ocrtabs')) return;
    const cnt = st.counts || {}, n = (cnt.queued || 0) + (cnt.running || 0), b = $('[data-ocrtab="queue"]', $('#ocrtabs'));
    if (same('status', [n, st.available, st.langs])) return;
    if (b) b.innerHTML = `${T('Fronta', 'Queue')}${n ? ` <span class="ocr-n">${n}</span>` : ''}`;
    const s = $('.ocr-status'); if (s) s.innerHTML = st.available ? `<span class="badge b-ok">${T('tesseract k dispozici', 'tesseract available')}</span> <span class="t2 fs12">${T('jazyky', 'languages')}: ${esc(ocrLangs(st.langs))}</span>`
      : `<span class="badge b-err">${T('tesseract není nainstalován', 'tesseract not installed')}</span> <span class="t2 fs12">${T('Bez něj se nic nečte.', 'Nothing is read without it.')}</span>`;
  }
  function paintBody(load) {
    const body = $('#ocrbody'); if (!body) return;
    O.sig = {};
    if (O.tab === 'queue') { body.innerHTML = '<div id="ocrq"><div id="ocrqp"></div><div id="ocrql"></div></div>'; paintQueue(); if (load) loadState(); }
    else if (O.tab === 'history') { histSkeleton(); if (load) loadHistory(); else paintHistList(); }
    else if (O.tab === 'rules') { body.innerHTML = '<div id="ocrr"></div>'; paintRules(); if (load) loadRules(); }
    else { body.innerHTML = '<div id="ocrs"></div>'; paintSettings(); }
  }

  /* ------------------------------------------------------------ data */
  async function loadState(soft) {
    try { O.state = await api('/api/ocr/state'); } catch (e) { if (e.message !== 'auth' && !O.state) toast(e.message, true); return; }
    if (App.view !== 'ocr') return;
    paintStatus();
    if (O.tab === 'queue') paintQueue(soft);
  }
  async function loadHistory(soft) {
    const seq = ++O.seq, p = new URLSearchParams({ state: O.states.join(','), q: O.q, limit: O.limit, offset: O.offset });
    let r; try { r = await api('/api/ocr/history?' + p); } catch (e) { if (e.message !== 'auth') toast(e.message, true); return; }
    if (seq !== O.seq || App.view !== 'ocr' || O.tab !== 'history') return;
    if (soft && (O.edit != null || held($('#ocrh')))) return;
    O.hist = { items: r.items || [], total: r.total || 0 };
    if (O.hist.total && O.offset >= O.hist.total) { O.offset = Math.max(0, Math.floor((O.hist.total - 1) / O.limit) * O.limit); return loadHistory(); }
    paintHistList(soft);
  }
  async function loadRules(soft) {
    try { const r = await api('/api/ocr/rules'); O.rules = r.items || []; } catch (e) { if (e.message !== 'auth') toast(e.message, true); return; }
    if (App.view === 'ocr' && O.tab === 'rules') paintRules(soft);
  }

  /* ------------------------------------------------------------ fronta */
  function paintQueue(soft) {
    const host = $('#ocrq'), hp = $('#ocrqp'), hl = $('#ocrql'); if (!host || !hp || !hl) return;
    const st = O.state; if (!st) { if (!same('qload', 1)) hp.innerHTML = `<div class="empty">${T('Načítá se…', 'Loading…')}</div>`; return; }
    if (soft && held(host)) return;
    const cur = st.current || {}, pic = cur.picture;
    const panels = `<div class="ocr-panels">
      <div class="card ocr-panel"><div class="ocr-lab">picture</div>
        ${pic ? `<div class="ocr-pic">${thumb(pic.url, 'big')}</div><div class="fs12 t2 ocr-ttl" title="${esc(pic.title || '')}">${esc(pic.title || '')}</div>` : `<div class="ocr-none t2">${T('Právě se nic nečte', 'Nothing is being read')}</div>`}
      </div>
      <div class="card ocr-panel"><div class="ocr-lab">text</div>
        ${cur.text ? `<div class="ocr-txt">${esc(cur.text)}</div><div class="fs12 t2" style="margin-top:6px">${T('jistota', 'confidence')} ${conf(cur.confidence)}</div>` : `<div class="ocr-none t2">${T('Zatím nic přečteno', 'Nothing read yet')}</div>`}
      </div></div>`;
    const q = st.queued || [];
    const list = q.length ? q.map(j => `<div class="ocr-row">${thumb(urlOf(j))}<div class="grow"><div class="b5 ocr-ttl" title="${esc(j.title || '')}">${esc(j.title || j.source_ref || '')}</div></div>${stBadge(j)}
      <button class="btn sm danger" data-ocrcancel="${j.id}">${T('Zrušit', 'Cancel')}</button></div>`).join('')
      : `<div class="empty" style="padding:28px 20px">${T('Ve frontě nic není. Zdroj přidáte akcí „Přidat do OCR“.', 'The queue is empty. Add a source with the "Add to OCR" action.')}</div>`;
    if (!same('qpanels', [cur, 1])) hp.innerHTML = panels;
    if (!same('qlist', q)) hl.innerHTML = `<h2 style="margin:18px 0 8px">${T('Čeká na přečtení', 'Waiting to be read')} <span class="t2 fs12">(${q.length})</span></h2><div class="card ocr-list">${list}</div>`;
    host.onclick = async e => {
      const b = e.target.closest('[data-ocrcancel]'); if (!b) return; b.disabled = true;
      await act(() => api(`/api/ocr/jobs/${b.dataset.ocrcancel}/cancel`, { method: 'POST' }));
      O.sig.qlist = ''; loadState();
    };
  }

  /* ------------------------------------------------------------ historie */
  function histSkeleton() {
    const stl = [['done', T('Hotovo', 'Done')], ['failed', T('Chyba', 'Failed')], ['cancelled', T('Zrušeno', 'Cancelled')]];
    $('#ocrbody').innerHTML = `
    <div class="row gap8 wrap ocr-bar">
      <div class="inwrap" style="width:min(320px,100%);height:34px">${ic('search', 15)}<input id="ocrsearch" placeholder="${T('Hledat v textu…', 'Search text…')}" value="${esc(O.q)}" autocomplete="off"></div>
      <span class="row gap4 wrap" id="ocrchips">${stl.map(([k, l]) => `<button class="chip ${O.states.includes(k) ? 'on' : ''}" data-ocrst="${k}">${l}</button>`).join('')}</span>
      <span class="grow"></span><span class="t2 fs12" id="ocrtot"></span>
    </div>
    <div id="ocrh"></div><div id="ocrpg" class="row gap8" style="margin-top:12px;justify-content:center"></div>`;
    $('#ocrsearch').oninput = e => { clearTimeout(O.qt); O.qt = setTimeout(() => { O.q = e.target.value.trim(); O.offset = 0; O.edit = null; loadHistory(); }, 300); };
    $('#ocrchips').onclick = e => {
      const b = e.target.closest('[data-ocrst]'); if (!b) return; const k = b.dataset.ocrst, i = O.states.indexOf(k);
      if (i >= 0) { if (O.states.length === 1) return; O.states.splice(i, 1); } else O.states.push(k);
      b.classList.toggle('on', i < 0); O.offset = 0; O.edit = null; loadHistory();
    };
    $('#ocrh').onclick = histClick;
    $('#ocrh').oninput = e => { if (e.target.matches('[data-ocredit]')) { O.editText = e.target.value; if (O.editErr) { O.editErr = ''; const er = $('.ocr-err', $('#ocrh')); if (er) er.textContent = ''; } } };
    $('#ocrpg').onclick = e => { const b = e.target.closest('[data-ocrpg]'); if (!b) return; O.offset = Math.max(0, O.offset + (+b.dataset.ocrpg) * O.limit); O.edit = null; loadHistory(); };
  }
  function histRow(j) {
    const low = j.confidence != null && j.confidence < 60;
    const corr = j.corrected_text != null && j.corrected_text !== '';
    const hasText = j.text != null && j.text !== '';
    let body = '';
    if (O.edit === j.id) {
      body = `<div class="ocr-edit">
        <div class="fs11 t2">${T('Původně přečteno', 'Originally read')}</div><div class="ocr-orig">${esc(j.text || '')}</div>
        <div class="fs11 t2" style="margin-top:8px">${T('Správný text', 'Correct text')}</div>
        <textarea class="input" data-ocredit="${j.id}" rows="4">${esc(O.editText)}</textarea>
        <div class="ocr-err err fs12">${esc(O.editErr)}</div>
        <div class="row gap6" style="margin-top:6px"><button class="btn sm primary" data-ocrsave="${j.id}">${T('Uložit opravu', 'Save correction')}</button><button class="btn sm" data-ocrnoedit="1">${T('Zrušit', 'Cancel')}</button></div></div>`;
    } else {
      body = `<div class="ocr-read ${corr ? 'old' : ''}">${hasText ? esc(j.text) : `<span class="t2">${j.state === 'done' ? T('(žádný text)', '(no text)') : ''}</span>`}</div>
        ${corr ? `<div class="ocr-corr"><span class="badge b-ok">${T('Oprava', 'Corrected')}</span> ${esc(j.corrected_text)} <span class="t2 fs11">${fmtDate(j.corrected_at)}</span></div>` : ''}
        ${j.state === 'failed' && j.error ? `<div class="err fs12">${esc(j.error)}</div>` : ''}`;
    }
    const acts = [];
    if (j.state === 'done' && O.edit !== j.id) acts.push(`<button class="btn sm" data-ocredit1="${j.id}">${T('Oprava', 'Correct')}</button>`);
    if (j.state === 'failed' || j.state === 'cancelled') acts.push(`<button class="btn sm" data-ocrretry="${j.id}">${T('Zopakovat', 'Retry')}</button>`);
    acts.push(`<button class="btn sm danger" data-ocrdel="${j.id}">${T('Smazat', 'Delete')}</button>`);
    return `<div class="ocr-row top" data-ocrid="${j.id}">${thumb(urlOf(j))}
      <div class="grow"><div class="row gap8 wrap"><span class="b5 ocr-ttl" title="${esc(j.title || '')}">${esc(j.title || j.source_ref || '')}</span>${stBadge(j)}${j.source_kind === 'telegram' ? '<span class="badge b-n">Telegram</span>' : ''}
        <span class="fs12 ${low ? 'ocr-low' : 't2'}" title="${low ? T('Nízká jistota čtení', 'Low reading confidence') : ''}">${T('jistota', 'confidence')} ${conf(j.confidence)}${low ? ' ⚠' : ''}</span></div>
        <div class="t2 fs11" style="margin:2px 0 6px">${fmtDate(j.finished_at)}${j.variant ? ` · <span class="muted">${esc(j.variant)}</span>` : ''}</div>${body}</div>
      <div class="col gap6 ocr-acts">${acts.join('')}</div></div>`;
  }
  function paintHistList(soft) {
    const host = $('#ocrh'); if (!host) return;
    const { items, total } = O.hist;
    if (soft && (O.edit != null || held(host))) return;
    if (same('hist', [items, total, O.offset, O.limit, O.edit, O.editErr, O.q, O.states])) return;
    host.innerHTML = items.length ? `<div class="card ocr-list">${items.map(histRow).join('')}</div>`
      : `<div class="empty"><h3>${T('Nic tu není', 'Nothing here')}</h3>${O.q ? T('Hledání nic nenašlo.', 'The search found nothing.') : T('Zatím nebylo nic přečteno.', 'Nothing has been read yet.')}</div>`;
    const t = $('#ocrtot'); if (t) t.textContent = total ? `${O.offset + 1}–${O.offset + items.length} ${T('z', 'of')} ${total}` : '';
    const pg = $('#ocrpg'); if (pg) pg.innerHTML = total > O.limit
      ? `<button class="btn sm" data-ocrpg="-1" ${O.offset <= 0 ? 'disabled' : ''}>${T('‹ Novější', '‹ Newer')}</button><button class="btn sm" data-ocrpg="1" ${O.offset + O.limit >= total ? 'disabled' : ''}>${T('Starší ›', 'Older ›')}</button>` : '';
    if (O.edit != null) { const ta = $('[data-ocredit]', host); if (ta && document.activeElement !== ta) { /* fokus ponechat uživateli */ } }
  }
  async function histClick(e) {
    const t = e.target;
    let b;
    if ((b = t.closest('[data-ocredit1]'))) {
      const j = O.hist.items.find(x => x.id === +b.dataset.ocredit1); if (!j) return;
      O.edit = j.id; O.editText = j.corrected_text || j.text || ''; O.editErr = ''; paintHistList();
      const ta = $('[data-ocredit]', $('#ocrh')); if (ta) { ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length); }
    } else if (t.closest('[data-ocrnoedit]')) { O.edit = null; O.editErr = ''; paintHistList(); }
    else if ((b = t.closest('[data-ocrsave]'))) {
      const id = +b.dataset.ocrsave, txt = O.editText.trim();
      if (!txt) { O.editErr = T('Zadejte opravený text. Prázdný text nelze uložit.', 'Enter the corrected text. An empty text cannot be saved.'); const er = $('.ocr-err', $('#ocrh')); if (er) er.textContent = O.editErr; return; }
      b.disabled = true;
      const r = await act(() => api(`/api/ocr/jobs/${id}/correction`, { method: 'POST', body: { text: txt } }));
      if (!r) { b.disabled = false; return; }
      O.edit = null; O.editErr = '';
      const nNew = (r.rules_new || []).length, nHit = (r.rules_hit || []).length;      // API vrací seznamy pravidel
      toast(T(`Oprava uložena. Nová pravidla: ${nNew}, potvrzená pravidla: ${nHit}.`, `Correction saved. New rules: ${nNew}, rules confirmed: ${nHit}.`));
      loadHistory();
    } else if ((b = t.closest('[data-ocrretry]'))) {
      b.disabled = true;
      if (await act(() => api(`/api/ocr/jobs/${b.dataset.ocrretry}/retry`, { method: 'POST' }), T('Zařazeno znovu do fronty', 'Queued again'))) loadHistory(); else b.disabled = false;
    } else if ((b = t.closest('[data-ocrdel]'))) {
      if (!confirm(T('Smazat tento záznam OCR včetně uloženého obrázku?', 'Delete this OCR record including the stored picture?'))) return;
      const id = +b.dataset.ocrdel; if (O.edit === id) O.edit = null;
      if (await act(() => api('/api/ocr/jobs', { method: 'DELETE', body: { ids: [id] } }), T('Smazáno', 'Deleted'))) loadHistory();
    }
  }

  /* ------------------------------------------------------------ pravidla */
  function paintRules(soft) {
    const host = $('#ocrr'); if (!host) return;
    if (soft && held(host)) return;
    if (same('rules', O.rules)) return;
    const ctx = { word: T('slovo', 'word'), number: T('číslo', 'number'), any: T('kdekoli', 'anywhere') };
    const hint = `<div class="t2 fs12" style="margin-bottom:10px">${T('Pravidla se vytvářejí z vašich oprav a platí jen pro nová čtení; staré záznamy se nemění.', 'Rules are created from your corrections and apply only to new reads; old records are not changed.')}</div>`;
    if (O.rules == null) { host.innerHTML = hint + `<div class="empty">${T('Načítá se…', 'Loading…')}</div>`; return; }
    host.innerHTML = hint + (O.rules.length ? `<div class="card ocr-list">${O.rules.map(r => `<div class="ocr-row">
      <div class="ocr-rule"><code>${esc(r.src)}</code> <span class="t2">→</span> <code>${esc(r.dst)}</code></div>
      <div class="grow fs12 t2">${T('kontext', 'context')}: ${esc(ctx[r.ctx] || r.ctx)} · ${T('počet oprav', 'corrections')}: ${+r.hits || 0} · ${T('použito', 'applied')}: ${+r.applied || 0}</div>
      ${r.active ? `<span class="badge b-ok">${T('Aktivní', 'Active')}</span>` : `<span class="badge b-warn">${r.enabled ? T('Čeká na další opravu', 'Waits for another correction') : T('Vypnuto', 'Disabled')}</span>`}
      <button class="btn sm" data-ocrtog="${r.id}" data-on="${r.enabled ? 0 : 1}">${r.enabled ? T('Vypnout', 'Disable') : T('Zapnout', 'Enable')}</button>
      <button class="btn sm danger" data-ocrrdel="${r.id}">${T('Smazat', 'Delete')}</button></div>`).join('')}</div>`
      : `<div class="empty"><h3>${T('Zatím žádná pravidla', 'No rules yet')}</h3>${T('Vzniknou, když opravíte přečtený text v historii.', 'They appear when you correct a read text in the history.')}</div>`);
    host.onclick = async e => {
      let b = e.target.closest('[data-ocrtog]');
      if (b) { b.disabled = true; await act(() => api(`/api/ocr/rules/${b.dataset.ocrtog}`, { method: 'PATCH', body: { enabled: b.dataset.on === '1' } })); O.sig.rules = ''; return loadRules(); }
      b = e.target.closest('[data-ocrrdel]');
      if (b) { if (!confirm(T('Smazat toto pravidlo záměny?', 'Delete this replacement rule?'))) return; await act(() => api(`/api/ocr/rules/${b.dataset.ocrrdel}`, { method: 'DELETE' })); O.sig.rules = ''; loadRules(); }
    };
  }

  /* ------------------------------------------------------------ nastavení */
  function paintSettings() {
    const host = $('#ocrs'); if (!host) return;
    const v = (App.settings && App.settings.values) || {}, places = v.ocr_places || ['catalog'];
    host.innerHTML = `<div class="card ocr-set">
      <div><h3>${T('Kde se ukazuje „Přidat do OCR“', 'Where "Add to OCR" appears')}</h3>
        <div class="row gap16 wrap" style="margin-top:8px">${PLACES.map(([k, cs, en]) => `<label class="row gap6" style="cursor:pointer"><input type="checkbox" data-ocrplace="${k}" ${places.includes(k) ? 'checked' : ''}>${T(cs, en)}</label>`).join('')}</div></div>
      <div class="row gap12 wrap"><div class="grow"><h3>${T('Limit historie', 'History limit')}</h3><div class="t2 fs12">${T('Nejvíc dokončených záznamů (50–5000); starší se mažou i s obrázky.', 'Most finished records kept (50–5000); older ones are deleted with their pictures.')}</div></div>
        <input class="input sm" type="number" min="50" max="5000" step="50" id="ocrmax" value="${+v.ocr_history_max || 1000}" style="width:110px"></div>
      <div class="row gap12 wrap"><div class="grow"><h3>${T('Zkoušet varianty', 'Try variants')}</h3><div class="t2 fs12">${T('Zkouší otočení a předzpracování obrázku a vybere nejlepší čtení. Zpomaluje čtení.', 'Tries rotations and image preprocessing and picks the best reading. Slows reading down.')}</div></div>
        <button class="toggle ${v.ocr_variants !== false ? 'on' : ''}" id="ocrvar" aria-label="variants"></button></div>
      <div class="row gap12 wrap"><div class="grow"><h3>${T('Počet oprav pro pravidlo', 'Corrections per rule')}</h3><div class="t2 fs12">${T('Kolik shodných oprav aktivuje pravidlo záměny (2–5).', 'How many matching corrections activate a rule (2–5).')}</div></div>
        <input class="input sm" type="number" min="2" max="5" id="ocrhits" value="${+v.ocr_rule_hits || 2}" style="width:90px"></div>
      <div class="row gap12 wrap"><div class="grow"><h3>${T('Přijímat obrázky z Telegramu', 'Accept pictures from Telegram')}</h3><div class="t2 fs12">${T('Obrázek poslaný botovi se zařadí do fronty OCR.', 'A picture sent to the bot is added to the OCR queue.')}</div></div>
        <button class="toggle ${v.ocr_telegram !== false ? 'on' : ''}" id="ocrtg" aria-label="telegram"></button></div>
      <div class="row gap12 wrap"><div class="grow"><h3>${T('Soubor přečtených textů', 'Read texts file')}</h3><div class="t2 fs12">${T('Každý přečtený text se přidá nahoru do souboru Processed_picture/text.csv (nejnovější první). Vymazání nechá soubor prázdný.', 'Each read text is added to the top of Processed_picture/text.csv (newest first). Clearing leaves the file empty.')}</div></div>
        <button class="btn sm danger" id="ocrclr">${T('Vymazat text.csv', 'Clear text.csv')}</button></div>
      <div class="row gap12 wrap"><div class="grow"><h3>${T('Poslat přečtený text do Telegramu', 'Send the read text to Telegram')}</h3><div class="t2 fs12">${T('Bot po přečtení upraví svou odpověď na přečtený text a jistotu. Vypnuto: jen oznámí, že je výsledek v historii.', 'After reading, the bot edits its reply to show the text and confidence. Off: it only says the result is in the history.')}</div></div>
        <button class="toggle ${v.ocr_telegram_reply !== false ? 'on' : ''}" id="ocrtgr" aria-label="telegram reply"></button></div>
    </div>`;
    const save = async (k, val) => {
      const r = await act(() => api('/api/settings', { method: 'PUT', body: { [k]: val } }), T('Uloženo', 'Saved'));
      if (r) App.settings = r;
      if (App.view === 'ocr' && O.tab === 'settings') paintSettings();
    };
    host.onchange = e => {
      const t = e.target;
      if (t.matches('[data-ocrplace]')) { const sel = $$('[data-ocrplace]', host).filter(x => x.checked).map(x => x.dataset.ocrplace); save('ocr_places', PLACES.map(p => p[0]).filter(k => sel.includes(k))); }
      else if (t.id === 'ocrmax') save('ocr_history_max', Math.min(5000, Math.max(50, Math.round(+t.value) || 1000)));
      else if (t.id === 'ocrhits') save('ocr_rule_hits', Math.min(5, Math.max(2, Math.round(+t.value) || 2)));
    };
    $('#ocrvar', host).onclick = () => save('ocr_variants', !(((App.settings.values || {}).ocr_variants) !== false));
    $('#ocrtg', host).onclick = () => save('ocr_telegram', !(((App.settings.values || {}).ocr_telegram) !== false));
    $('#ocrtgr', host).onclick = () => save('ocr_telegram_reply', !(((App.settings.values || {}).ocr_telegram_reply) !== false));
    $('#ocrclr', host).onclick = async () => {
      if (!confirm(T('Vymazat všechny přečtené texty v text.csv? Soubor zůstane prázdný a nedá se obnovit.', 'Clear all read texts in text.csv? The file stays empty and cannot be restored.'))) return;
      const r = await act(() => api('/api/ocr/text-csv', { method: 'DELETE' }), T('Vymazáno', 'Cleared'));
      if (r) toast(T('text.csv je prázdný.', 'text.csv is empty.'));
    };
  }

  /* ------------------------------------------------------------ vstupy pro app.js */
  window.renderOcr = function renderOcr() {
    tabFromHash();
    if (!$('#main')) return;
    paint();
  };
  window.ocrTick = async function ocrTick() {
    if (App.view !== 'ocr' || O.busy) return;
    const now = Date.now(); if (now - O.lastTick < 2000) return;
    O.lastTick = now; O.busy = true;
    try {
      await loadState(true);
      if (O.tab === 'history') {
        const typing = document.activeElement && document.activeElement.id === 'ocrsearch';
        if (O.edit == null && !typing && (!O.q || now - O.lastHist >= 10000)) { O.lastHist = now; await loadHistory(true); }
      } else if (O.tab === 'rules') await loadRules(true);
    } finally { O.busy = false; }
  };
  window.ocrAdd = async function ocrAdd(items) {
    const key = JSON.stringify(items), now = Date.now();
    if (O.addKey === key && now - O.addAt < 1500) return null;
    O.addKey = key; O.addAt = now;
    const r = await act(() => api('/api/ocr/jobs', { method: 'POST', body: { items } }));
    if (!r) return null;
    const added = r.added || 0, skipped = r.skipped || 0, errs = (r.errors || []).length;
    let msg = T(`Přidáno do OCR: ${added}`, `Added to OCR: ${added}`);
    if (skipped) msg += T(`, přeskočeno: ${skipped}`, `, skipped: ${skipped}`);
    if (errs) msg += T(`, chyb: ${errs}`, `, errors: ${errs}`);
    toast(msg, errs > 0 && !added);
    if (errs) toast(String(r.errors[0].error || ''), true);
    return r;
  };
})();
