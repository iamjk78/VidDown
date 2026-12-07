/* Archiv captch Keep2Share: karta v Nastavení › Telegram a síť (výpis, náhled, stažení výběru jako ZIP, smazání).
   Vanilla JS, načítá se po app.js; používá jeho globální pomocné funkce ($, api, act, toast, T, esc, ic, App, fmtBytes). */
(function () {
  const PAGE = 50;
  const C = { items: [], total: 0, folder: '', offset: 0, sel: new Set(), host: null, draft: '' };

  const when = ts => new Date(ts * 1000).toLocaleString(LANG === 'cs' ? 'cs-CZ' : 'en-GB', { dateStyle: 'short', timeStyle: 'medium' });

  async function load() {
    const r = await api(`/api/captcha/archive?limit=${PAGE}&offset=${C.offset}`);
    C.items = r.items || []; C.total = r.total || 0; C.folder = r.folder || '';
  }

  function paint() {
    const host = C.host; if (!host || !host.isConnected) return;
    const n = C.sel.size, pages = Math.max(1, Math.ceil(C.total / PAGE)), page = Math.floor(C.offset / PAGE) + 1;
    const latest = (App.settings && App.settings.values && App.settings.values.path_to_picture) || '';
    const rows = C.items.map(x => `<div class="capa-row" style="display:flex;gap:10px;align-items:center;padding:6px 0;border-top:1px solid var(--line, #e5e5e5)">
      <input type="checkbox" data-cid="${x.id}" ${C.sel.has(x.id) ? 'checked' : ''} aria-label="${T('Vybrat', 'Select')}">
      <a href="${esc(x.url)}" target="_blank" rel="noopener" title="${T('Otevřít v plné velikosti', 'Open at full size')}"><img src="${esc(x.url)}" loading="lazy" alt="" style="height:44px;width:auto;border-radius:4px;background:#111"></a>
      <div class="grow" style="min-width:0">
        <div class="fs12"><b>${esc(when(x.created_at))}</b> · ${T('položka', 'item')} #${x.job_id} · ${x.sent ? T('odeslána', 'sent') : T('neodeslána', 'not sent')} · ${fmtBytes(x.size)}</div>
        <div class="mono fs12 t2" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(x.path)}">${esc(x.path)}</div>
      </div></div>`).join('');
    host.innerHTML = `<div class="row gap8 wrap" style="align-items:center">
        <h2 style="margin:0">${T('Archiv captch Keep2Share', 'Keep2Share captcha archive')}</h2>
        <span class="t2 fs12">${C.total} ${T('obrázků', 'pictures')}</span></div>
      <div class="t2 fs12" style="margin-top:6px">${T('Složka', 'Folder')}: <span class="mono">${esc(C.folder)}</span></div>
      <div class="t2 fs12">path_to_picture: <span class="mono">${esc(latest || '—')}</span></div>
      <div class="t2 fs12">text_code: <span class="mono">${esc((App.settings && App.settings.values && App.settings.values.text_code) || '—')}</span></div>
      <div class="row gap8 wrap" style="margin-top:8px;align-items:center">
        <input id="capCode" class="input sm mono" maxlength="32" autocomplete="off" value="${esc(C.draft)}" placeholder="${T('Text z captcha', 'Captcha text')}" style="width:200px">
        <button class="btn sm primary" data-cact="answer">${T('Odeslat jako z Telegramu', 'Send as from Telegram')}</button>
        <span class="t2 fs12">${T('Přijme se jako odpověď na poslední čekající captchu.', 'Accepted as the answer to the latest pending captcha.')}</span>
      </div>
      <div class="row gap8 wrap" style="margin:10px 0">
        <button class="btn sm" data-cact="all">${T('Vybrat stránku', 'Select page')}</button>
        <button class="btn sm" data-cact="none">${T('Zrušit výběr', 'Clear selection')}</button>
        <button class="btn sm" data-cact="zip" ${n ? '' : 'disabled'}>${ic('download', 13)} ${T('Stáhnout vybrané', 'Download selected')} (${n})</button>
        <button class="btn sm danger" data-cact="del" ${n ? '' : 'disabled'}>${T('Smazat vybrané', 'Delete selected')}</button>
        <button class="btn sm danger" data-cact="delall" ${C.total ? '' : 'disabled'}>${T('Smazat všechny', 'Delete all')}</button>
      </div>
      <div>${rows || `<div class="t2 fs12" style="padding:10px 0">${T('Archiv je prázdný.', 'The archive is empty.')}</div>`}</div>
      <div class="row gap8" style="margin-top:8px;align-items:center">
        <button class="btn sm" data-cact="prev" ${C.offset ? '' : 'disabled'}>‹</button>
        <span class="t2 fs12">${page} / ${pages}</span>
        <button class="btn sm" data-cact="next" ${C.offset + PAGE < C.total ? '' : 'disabled'}>›</button>
      </div>`;
  }

  async function refresh() {
    try { await load(); paint(); } catch (e) { if (e.message !== 'auth' && C.host) C.host.innerHTML = `<div class="t2">${esc(e.message)}</div>`; }
  }

  async function reloadSettings() {
    try { App.settings = await api('/api/settings'); } catch (e) { /* jen aktualizace zobrazení */ }
  }

  async function answer() {
    const code = (C.draft || '').trim();
    if (!/^[A-Za-z0-9]{2,32}$/.test(code)) { toast(T('Text captchy má mít 2 až 32 písmen nebo číslic.', 'The captcha text must be 2 to 32 letters or digits.'), true); return; }
    const r = await act(() => api('/api/captcha/answer', { method: 'POST', body: { text: code } }));
    if (!r) return;
    C.draft = '';
    toast(r.accepted ? T(`Odpověď pro položku #${r.job_id} odeslána.`, `Answer for item #${r.job_id} sent.`) : T('Žádná captcha teď nečeká. Text se uložil do text_code.', 'No captcha is waiting now. The text was saved to text_code.'));
    await reloadSettings();
    await refresh();
  }

  async function zip() {
    const ids = [...C.sel];
    const r = await fetch('/api/captcha/archive/download', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ids }) });
    if (!r.ok) { toast(T('Stažení se nepovedlo', 'Download failed'), true); return; }
    const url = URL.createObjectURL(await r.blob());
    const a = document.createElement('a'); a.href = url; a.download = 'captcha.zip'; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  }

  async function remove(all) {
    const n = all ? C.total : C.sel.size;
    if (!n) return;
    const msg = all ? T(`Smazat všech ${n} obrázků captch? Soubory se odstraní z disku a nedají se obnovit.`, `Delete all ${n} captcha pictures? The files are removed from disk and cannot be restored.`)
                    : T(`Smazat ${n} vybraných obrázků? Soubory se odstraní z disku a nedají se obnovit.`, `Delete ${n} selected pictures? The files are removed from disk and cannot be restored.`);
    if (!confirm(msg)) return;
    const body = all ? { all: true } : { ids: [...C.sel] };
    const r = await act(() => api('/api/captcha/archive', { method: 'DELETE', body }), T('Smazáno', 'Deleted'));
    if (!r) return;
    C.sel.clear();
    if (C.offset && C.offset >= C.total - r.deleted) C.offset = Math.max(0, C.offset - PAGE);
    await reloadSettings();
    await refresh();
  }

  function onClick(e) {
    const b = e.target.closest('[data-cact]'); if (!b || b.disabled) return;
    const a = b.dataset.cact;
    if (a === 'answer') return answer();
    if (a === 'all') C.items.forEach(x => C.sel.add(x.id));
    else if (a === 'none') C.sel.clear();
    else if (a === 'zip') return zip();
    else if (a === 'del') return remove(false);
    else if (a === 'delall') return remove(true);
    else if (a === 'prev') { C.offset = Math.max(0, C.offset - PAGE); return refresh(); }
    else if (a === 'next') { C.offset += PAGE; return refresh(); }
    paint();
  }

  function onInput(e) {
    if (e.target && e.target.id === 'capCode') C.draft = e.target.value;
  }

  function onKey(e) {
    if (e.key === 'Enter' && e.target && e.target.id === 'capCode') { e.preventDefault(); answer(); }
  }

  function onChange(e) {
    const c = e.target.closest('[data-cid]'); if (!c) return;
    const id = +c.dataset.cid;
    c.checked ? C.sel.add(id) : C.sel.delete(id);
    paint();
  }

  window.capArchMount = function (host) {
    if (C.host !== host) {
      C.host = host;
      host.addEventListener('click', onClick);
      host.addEventListener('change', onChange);
      host.addEventListener('input', onInput);
      host.addEventListener('keydown', onKey);
    }
    C.offset = 0;
    refresh();
  };
})();
