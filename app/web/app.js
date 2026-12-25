/* PCS Scanner interface. Talks only to the app's own local server (token in the address). */
'use strict';

const TOKEN = (() => {
  const t = new URLSearchParams(location.search).get('t');
  try { if (t) sessionStorage.setItem('pcs-t', t); return t || sessionStorage.getItem('pcs-t') || ''; }
  catch (e) { return t || ''; }
})();
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const MAPS = {WE: "World's Edge", SP: 'Storm Point', ED: 'E-District', OL: 'Olympus', BM: 'Broken Moon', KC: 'Kings Canyon'};
const mapName = m => MAPS[m] || m || '?';
/* POI ids (kept in scans) -> the game's names, in the player's language when the team hub has it (/api/pois) */
let POI_NAMES = (() => { try { return JSON.parse(localStorage.getItem('pcs-poi-names') || '{}') || {}; } catch (e) { return {}; } })();
const poiName = p => POI_NAMES[p] || (p || '').replace(/^[a-z]{2}-/, '').split('-').map(w => w ? w[0].toUpperCase() + w.slice(1) : w).join(' ');
/* the team's callout for a POI (team hub, decision 76): never the main name, only on hover: "Name (callout)" */
let POI_CALLOUTS = {};
const poiTitle = p => { const n = poiName(p), c = p && POI_CALLOUTS[p]; return c && c !== n ? `${n} (${c})` : n; };

async function api(path, body) {
  const r = await fetch(path, {method: body === undefined ? 'GET' : 'POST', headers: {'X-PCS-Token': TOKEN, 'Content-Type': 'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body)});
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || r.statusText);
  return d;
}

function fmtT(s) {
  if (s == null || isNaN(s)) return '–';
  s = Math.max(0, s); const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, x = Math.floor(s % 60);
  return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(x).padStart(2, '0');
}
const fmtGB = b => b >= 1e9 ? t('{n} GB', {n: (b / 1e9).toFixed(1)}) : t('{n} MB', {n: Math.max(1, Math.round(b / 1e6))});
/* GB per hour of recording at a video rate: the one place Home and Settings take it from (audio share from the app) */
// the recommended bitrate depends on the encoder the test picked: AV1 10 Mb/s, HEVC / H.264 12 (coach, 18 Nov 2026)
function bitrateTip(r) {
  const d = r && r.bitrateDefault ? r.bitrateDefault : 12, av1 = !!(r && r.encoder && /av1/i.test(r.encoder));
  const enc = r && r.encoder ? (av1 ? 'AV1' : 'HEVC / H.264') : '';
  return (enc ? t('{d} is recommended for your encoder ({enc}): AV1 10, HEVC / H.264 12.', {d, enc}) : t('{d} is recommended: AV1 10, HEVC / H.264 12.', {d})) +
    (r && r.bitrateAuto === false ? ' ' + t('You picked your own value; drag to {d} to follow the recommendation again.', {d}) : '') +
    (r && r.cqMbps ? ' ' + t('On {d}, your NVIDIA card records in constant quality (up to 24 Mb/s): busy fights get more, menus less.', {d}) : '');
}
// NVIDIA HEVC / H.264 on the automatic setting record in capped constant quality (coach, 16 Dec 2026).
// Home shows what records now (constantQuality); the slider shows what its value would record (cqMbps + default).
const qualityShown = (r, mbps, now) => r && (now ? r.constantQuality : r.cqMbps && +mbps === +r.bitrateDefault) ?
  {label: t('Constant quality'), gb: gbHour(r.cqMbps)} : {label: mbps + ' Mb/s', gb: gbHour(mbps)};
function gbHour(mbps) {
  const r = S && S.recorder, audio = r && r.audioKbps != null ? r.audioKbps : 160;
  return ((+mbps * 1000 + audio) * 3600 / 8 / 1e6).toFixed(1);
}
const recTime = it => it.recorded ?? it.mtime;   // when the recording started (file name), else the file's time
function fmtDate(sec) {
  const d = new Date(sec * 1000), now = new Date();
  const day = d.toDateString() === now.toDateString() ? t('Today') :
    (new Date(now - 864e5).toDateString() === d.toDateString() ? t('Yesterday') : d.toLocaleDateString(undefined, {day: 'numeric', month: 'short'}));
  return day + ' ' + d.toLocaleTimeString(undefined, {hour: '2-digit', minute: '2-digit'});
}
function toast(text, bad) {
  const el = $('#toast'); el.textContent = tx(text); el.className = 'toast' + (bad ? ' bad' : ''); el.hidden = false;   // tx: reasons from the app
  clearTimeout(toast.h); toast.h = setTimeout(() => el.hidden = true, 3500);
}
const STATUS = {
  'scanned': [t('Scanned'), 'good'], 'uploaded': [t('Sent'), 'good'], 'not scanned': [t('Not scanned'), ''], 'recorded': [t('Not scanned'), ''],
  'skipped': [t('Skipped'), ''], 'waiting': [t('Waiting'), 'info'], 'scanning': [t('Scanning'), 'info'], 'failed': [t('Failed'), 'bad'], 'recording': [t('Recording'), 'bad'],
};
const statusPill = s => { const [w, c] = STATUS[s] || [s, '']; return `<span class="pill ${c}">${esc(w)}</span>`; };
// on the team hub or not (results that reached only Drive in older versions are sent to the hub by themselves)
const hubNote = it => {
  const h = it.hub || {}, faint = w => w ? `<span class="faint" style="font-size:12px">${esc(tx(w))}</span>` : '';
  if (h.hub === 'pending') return `<span class="pill warn" title="${t('Sent again by itself as soon as the hub takes it')}">${t('Not on hub yet')}</span>${faint(h.why)}`;
  if (h.hub === 'refused') return `<span class="pill bad" title="${t('The team hub refused these results. Tried again later, or at once with another hub address')}">${t('Refused by hub')}</span>${faint(h.why)}`;
  if (h.hub === 'sent') return `<span class="pill good">${t('On hub')}</span>${faint((it.note || '').replace(/^Sent to hub[:,]?\s*/, ''))}`;
  return it.note ? faint('· ' + tx(it.note)) : '';
};

let S = null, LIB = [], page = '', pageArg = '';

/* ------------------------------------------------------------------ top bar + polling */
function renderTop() {
  const pill = $('#pill'), r = S && S.recorder;
  let cls = 'live', text = t('Auto-record off');
  if (!S) text = t('Connecting…');
  else if (!r) text = 'Scanner';
  else if (r.recording) { cls += ' rec'; text = t('Recording'); }
  else if (r.scanning) { cls += ' on'; text = t('Scanning'); }
  else if (r.enabled) { cls += ' on'; text = t('Ready · waiting for Apex'); }
  if (S && S.scans.now) { cls = 'live on'; text = t('Scanning'); }
  pill.className = cls; pill.querySelector('span').textContent = text;
  document.body.classList.toggle('quiet', gaming());                 // a game runs: no animation at all (app.css)
  const cb = $('#coachBadge'); if (cb) cb.hidden = !(S && S.coach);
  const u = $('#updateBtn'); u.hidden = !(S && S.update); if (S && S.update) u.textContent = t('Update to {tag}', {tag: S.update.tag});
  u.disabled = !!(S && S.updateState);
  renderUpdating();
  $$('#nav a').forEach(a => a.classList.toggle('on', a.dataset.page === (page === 'review' ? 'recordings' : page)));
  const yn = $('#nav a[data-page="youtube"]'); if (yn) yn.hidden = !(S && S.youtube && S.youtube.available);
  const tn = $('#nav a[data-page="team"]'); if (tn) tn.hidden = !(S && S.hub && S.hub.url);   // only with a hub address
}
// the window was opened again (from the tray): check for an update if the last check is old
document.addEventListener('visibilitychange', () => { if (!document.hidden) api('/api/update/check', {}).catch(() => {}); });
setInterval(() => { if (!document.hidden) api('/api/update/check', {}).catch(() => {}); }, 10 * 60 * 1000);   // window open: every 10 min
$('#updateBtn').onclick = async () => {
  if (S && S.updateState) return renderUpdating();                    // already updating: the screen shows it
  if (!confirmBox(t('Download the new version now? The app restarts by itself.'))) return;
  try {
    const r = await api('/api/update', {});
    if (S && r.updateState) { S.updateState = r.updateState; renderUpdating(); }
    schedulePoll(0);
  } catch (e) { toast(e.message, true); }
};

/* "Updating PCS Scanner": a full-window screen that locks the whole UI while an update runs (S.updateState, kept by
   the app, so a window opened from the tray or reloaded shows it too). Steps: download (% and MB), check, restart.
   Failed: the reason and Back, which unlocks the window. */
const UPD_STEPS = ['download', 'check', 'restart'];
const mb = n => (n / 1048576).toFixed(n >= 104857600 ? 0 : 1);
function renderUpdating() {
  const st = S && S.updateState, box = $('#updating');
  box.hidden = !st;
  [...document.body.children].forEach(el => { if (el !== box && el.tagName !== 'SCRIPT') el.inert = !!st; });
  if (!st) return;
  const failed = st.step === 'failed', at = failed ? (st.at || 'download') : st.step, cur = UPD_STEPS.indexOf(at);
  $('#upd-tag').textContent = st.tag ? t('Version {tag}', {tag: st.tag}) : '';
  $$('.upd-steps li', box).forEach((li, i) => {
    li.className = i < cur ? 'done' : i === cur ? (failed ? 'bad' : 'now') : '';
  });
  const done = st.done || 0, total = st.total || 0, pct = total ? Math.min(100, Math.floor(done * 100 / total)) : null;
  $('#upd-dl').textContent = at === 'download' && !failed ? (pct != null ? t('{pct}% · {done} of {total} MB', {pct, done: mb(done), total: mb(total)}) : `${mb(done)} MB`)
    : cur > 0 && total ? `${mb(total)} MB` : '';
  $('#upd-bar').style.width = (pct != null ? pct : 0) + '%';
  $('#upd-fail').hidden = !failed;
  $('#upd-why').textContent = failed ? (tx(st.error) || t('Try Update again.')) : '';
  if (failed && !box.contains(document.activeElement)) $('#upd-back').focus();
}
$('#upd-back').onclick = async () => {
  await api('/api/update/back', {}).catch(() => {});
  if (S) S.updateState = null;
  renderUpdating(); schedulePoll(0);
};
// while updating, keys reach nothing behind the screen (the review player's shortcuts, Enter on a page button...)
window.addEventListener('keydown', e => {
  if (S && S.updateState && !$('#updating').contains(e.target)) { e.preventDefault(); e.stopImmediatePropagation(); }
}, true);
function confirmBox(msg) { return window.confirm(msg); }

/* The window stays quiet while it isn't seen and while a game runs (Apex or another one: it shares the graphics
   card with the game): no polling at all when hidden (tray) or minimized, every 10 s during a game unless the player
   is using the window, every 2 s otherwise. Shown again = refreshed at once. */
function gaming() { return !!(S && (S.apex || S.game)); }
const POLL_MS = 2000, POLL_APEX_MS = 10000, ACTIVE_MS = 30000;
let pollTimer = null, polling = false, lastInput = 0;
['pointerdown', 'keydown', 'wheel'].forEach(ev => document.addEventListener(ev, () => {
  const idle = Date.now() - lastInput > ACTIVE_MS; lastInput = Date.now();
  if (idle && gaming() && !document.hidden) schedulePoll(0);       // back in the window during a game: fresh at once
}, {capture: true, passive: true}));
function pollDelay() { if (S && S.updateState && S.updateState.step !== 'failed') return 1000;   // the Updating screen moves
  return gaming() && Date.now() - lastInput > ACTIVE_MS ? POLL_APEX_MS : POLL_MS; }
function schedulePoll(ms) {
  clearTimeout(pollTimer); pollTimer = null;
  if (document.hidden || polling) return;                             // hidden: nothing runs until it's shown
  pollTimer = setTimeout(poll, ms ?? pollDelay());
}
async function poll() {
  pollTimer = null;
  if (document.hidden) return;
  polling = true;
  try {
    const prev = S; S = await api('/api/state');
    renderTop();
    if (page === 'home') renderHome(prev);
    if (page === 'settings') { syncHubBackup(); syncTranscript(); }    // those lines only: the form stays as typed
    if (page === 'recordings' && (!prev || JSON.stringify(prev.scans) !== JSON.stringify(S.scans) ||
        (prev.recorder && S.recorder && prev.recorder.status !== S.recorder.status))) loadLibrary();
  } catch (e) { S = null; renderTop(); }
  polling = false;
  schedulePoll();
}
document.addEventListener('visibilitychange', () => schedulePoll(0));   // shown: refresh now; hidden: stop
window.PCS_POLL = {delay: pollDelay, active: () => pollTimer !== null || polling};   // read by the tests

/* ------------------------------------------------------------------ router */
function route() {
  const [p, arg] = (location.hash.slice(1) || 'home').split('/');
  if (page === 'settings' && p !== 'settings' && settingsDirty()) {      // leaving with unsaved changes: ask first
    const target = location.hash || '#home';
    history.replaceState(null, '', '#settings');
    askUnsaved(target);
    return;
  }
  if (p !== 'settings') settingsBase = null;
  const changed = p !== page || arg !== pageArg;
  page = p; pageArg = arg || '';
  if (!changed) return;
  renderTop();
  const main = $('#main'); main.innerHTML = ''; window.scrollTo(0, 0);
  if (page === 'home') renderHome(null, true);
  else if (page === 'recordings') renderRecordings();
  else if (page === 'review') renderReview(pageArg);
  else if (page === 'settings') renderSettings();
  else if (page === 'youtube') renderYouTube();
  else if (page === 'team') renderTeam();
  else if (page === 'watch') { if (window.renderWatch) renderWatch(); }   // Watch together (session.js, loaded next)
  else location.hash = '#home';
}
window.addEventListener('hashchange', route);

/* ------------------------------------------------------------------ home */
function homeKey(s) { return JSON.stringify([s.recorder, s.player, s.messages.length, s.scans, s.update, s.hub, s.game]); }

/* First-run setup: the steps a new player needs, in order, each one click (or one paste). Shown on Home until the
   needed ones are done (name, auto-record, team hub or Google), or until hidden. Auto-record comes second: its
   download and graphics card test run in the background while the player does the rest. */
let setupMsg = '';
function setupHidden() { try { return localStorage.getItem('pcs-setup-hidden') === '1'; } catch (e) { return false; } }
function setupSteps() {
  const r = S.recorder, h = S.hub || {}, last = h.last || {}, s = (r && r.settings) || {};
  const hubOk = !!(h.url && h.key && !h.refused && last.ok !== false);
  return {
    name: !!S.player,
    rec: !!(r && r.enabled), recBusy: !!(r && r.settingUp),
    hub: hubOk, hubName: last.ok && last.name ? last.name : '',
    // the choices: auto-record has a default (on for new installs); the two consent questions need an answer
    share: s.share_asked ? !!(s.share_tracks && s.comms_consent && s.send_mic && s.mic_audio) : null,
    call: s.record_call_asked ? !!(s.record_call && s.comms_consent) : null,
    transcripts: s.transcript_asked ? !!s.transcript_consent : null,
  };
}
function choicesDone(st) { return st.share !== null && st.call !== null && st.transcripts !== null; }
function setupDone(st) { return st.name && st.hub && choicesDone(st); }
/* a hub address is set: results go to the hub. Without one they stay on this PC (no Google Drive any more) */
function hubSet() { const r = S && S.recorder; return !!(r && r.settings && r.settings.hub_url); }
/* one choice of the setup step: two buttons, the current answer highlighted (none before the first answer) */
function choiceHTML(key, title, hint, value, yes, no, extra) {
  const b = (on, label) => `<button class="btn small ${value === on ? 'brand' : ''}" data-choice="${key}" data-on="${on ? 1 : 0}" aria-pressed="${value === on}">${label}</button>`;
  return `<div class="choice"><div><b>${title}</b>${extra || ''}<small>${hint}</small></div><div class="act">${b(true, yes)}${b(false, no)}</div></div>`;
}
/* the app's language (Settings → You, and the first-run setup). The page reloads in the new language: the app
   itself keeps running. No choice saved yet = the Windows display language when the app has it, else English. */
function langOptions() {
  return I18N.languages.map(l => `<option value="${esc(l.code)}" ${l.code === I18N.lang ? 'selected' : ''}>${esc(l.name)}</option>`).join('');
}
function langChoiceHTML() {
  if (I18N.languages.length < 2) return '';
  return `<div class="choice"><div><b>${t('Language')}</b><small>${t('Game words stay in English.')}</small></div><div class="act">${I18N.languages.map(l =>
    `<button class="btn small ${l.code === I18N.lang ? 'brand' : ''}" data-lang="${esc(l.code)}" aria-pressed="${l.code === I18N.lang}">${esc(l.name)}</button>`).join('')}</div></div>`;
}
async function setLanguage(code) {
  if (!code || code === I18N.lang) return;
  try { await api('/api/settings', {language: code}); } catch (e) { return toast(e.message, true); }
  settingsBase = null;
  location.reload();
}
function wireLanguage(sel) {
  if (!sel) return;
  sel.onchange = () => {
    if (settingsDirty() && !confirmBox(t('Change the language now? Changes not saved yet on this page are lost.'))) { sel.value = I18N.lang; return; }
    setLanguage(sel.value);
  };
}
function tailscaleHelp(ts) {
  if (ts === 'missing') return t('The hub is reached through Tailscale. {link}, sign in with the invite from your coach, then press Join again.',
    {link: '<a href="https://tailscale.com/download/windows" target="_blank" rel="noopener">' + t('Install Tailscale') + '</a>'});
  if (ts === 'off') return t('Tailscale is installed but not connected. Open Tailscale, sign in, then press Join again.');
  if (ts === 'on') return t('Tailscale is on, but the hub doesn\'t answer. Ask your coach to share the hub with you in Tailscale.');
  return '';
}
const SHARE_HINT = t('Only if your team agreed that comms are recorded. Records your mic, sends it to your teammates, and gets theirs by itself while Apex is closed.');
const CALL_HINT = t('Records everyone in the call. Yes only if everyone in your calls agreed, guests too: the team hub can\'t know about them.');
function callChoiceHTML(st) {
  return choiceHTML('call', t('Record the voice call (Discord / TeamSpeak)'), CALL_HINT, st.call, t('Yes'), t('No'));
}
function setupHTML() {
  const st = setupSteps(), r = S.recorder;
  if (!r) return '';
  // the voice call question is new (coach's decision 2, 15 Dec 2026: "split"): asked once, also when the setup was
  // done or hidden before; until then the voice app is recorded as before
  const rest = st.name && st.hub && st.share !== null && st.transcripts !== null;
  if ((setupHidden() || rest) && st.call === null) {
    return `<section class="card setup" id="setup"><div class="row between"><h2>${t('One new question')}</h2></div>
      <ol class="steps"><li class="choices-step"><span class="num">1</span>
        <div><b>${t('Your choices')}</b><small>${t('Recording the voice call is now its own choice, apart from sharing your mic. Until you answer, nothing changes.')}</small></div>
        <div class="choices">${callChoiceHTML(st)}</div></li></ol></section>`;
  }
  if (setupHidden() || setupDone(st)) return '';
  const total = 3;
  const n = [st.name, st.hub, choicesDone(st)].filter(Boolean).length;
  const li = (done, busy, i, title, hint, act, msg) => `<li class="${done ? 'done' : busy ? 'busy' : ''}"><span class="num">${done ? '✓' : i}</span>
    <div><b>${title}</b><small>${hint}</small></div><div class="act">${act}</div>${msg ? `<div class="msg">${msg}</div>` : ''}</li>`;
  const recPill = st.recBusy ? ' <span class="pill info">' + t('Setting up…') + '</span>' : '';
  return `<section class="card setup" id="setup"><div class="row between"><h2>${t('Get set up')}</h2>
      <span class="row"><span class="faint" style="font-size:13px">${t('{n} of {total} done', {n, total})}</span><button class="btn small ghost" id="su-hide">${t('Hide')}</button></span></div>
    <ol class="steps">
      ${li(st.name, false, 1, t('Your EEC name'), t('Labels your scans for the coach.'),
        st.name ? `<span class="pill good">${esc(S.player)}</span>` : `<input id="su-name" type="text" placeholder="${t('EEC name')}" maxlength="40" value="${esc(st.hubName)}"><button class="btn small brand" id="su-name-save">${t('Save')}</button>`)}
      <li class="${choicesDone(st) ? 'done' : ''} choices-step"><span class="num">${choicesDone(st) ? '✓' : 2}</span>
        <div><b>${t('Your choices')}</b><small>${t('Change them any time in Settings.')}</small></div>
        <div class="choices">
          ${langChoiceHTML()}
          ${choiceHTML('autorecord', t('Record Apex by itself'), t('On: every Apex session is recorded and scanned. Off: nothing is recorded.'), st.rec, t('On'), t('Off'), recPill)}
          ${choiceHTML('share', t('Share my mic with my team'), SHARE_HINT, st.share, t('Yes'), t('No'))}
          ${callChoiceHTML(st)}
          ${choiceHTML('transcripts', t('Comms transcripts'), TRANSCRIPT_HINT, st.transcripts, t('Yes'), t('No'))}
        </div></li>
      ${li(st.hub, false, 3, t('Join the team hub'), st.hub && S.iconsFromHub ? t('Weapon icons come from the hub: no team link needed.') : st.hub ? t('Your results go to the team hub.') : t('Paste the link your coach sent you. Until you join, your results stay on this PC.'),
        st.hub ? `<span class="pill good">${st.hubName ? t('Connected as {name}', {name: esc(st.hubName)}) : t('Connected')}</span>`
          : '<input id="su-link" type="password" autocomplete="off" spellcheck="false" placeholder="' + t('Paste the link from your coach') + '"><button class="btn small brand" id="su-join">' + t('Join') + '</button>',
        st.hub ? '' : setupMsg || (S.hub && S.hub.refused ? '<span class="hubmsg bad">' + t('Key refused. Ask your coach for a new link.') + '</span>' : ''))}
      ${r.enabled && r.check ? li(!!(!r.check.running && r.check.items && r.check.items.length && !r.check.red), !!r.check.running, total + 1,
        t('Recording check'), t('Recorder, encoder, sound, disk space, other capture apps. Details below.'),
        `${checkSummary(r.check)}<button class="btn small" id="su-check" ${r.check.running ? 'disabled' : ''}>${t('Check again')}</button>`) : ''}
    </ol></section>`;
}
function wireSetup() {
  const hide = $('#su-hide'); if (hide) hide.onclick = () => { try { localStorage.setItem('pcs-setup-hidden', '1'); } catch (e) {} renderHome(null, true); };
  const ns = $('#su-name-save'); if (ns) ns.onclick = async () => {
    const v = $('#su-name').value.trim(); if (!v) return $('#su-name').focus();
    try { S = await api('/api/settings', {player: v}); } catch (e) { return toast(e.message, true); }
    renderHome(null, true);
  };
  const nm = $('#su-name'); if (nm) nm.onkeydown = e => { if (e.key === 'Enter') ns.click(); };
  $$('#setup [data-lang]').forEach(btn => btn.onclick = () => setLanguage(btn.dataset.lang));
  $$('#setup [data-choice]').forEach(btn => btn.onclick = async () => {
    $$('#setup [data-choice]').forEach(x => x.disabled = true);
    try { S = await api('/api/setup/choice', {choice: btn.dataset.choice, on: btn.dataset.on === '1'}); }
    catch (e) { toast(e.message, true); }
    renderTop(); renderHome(null, true);
  });
  const join = $('#su-join'), link = $('#su-link');
  if (link) link.onkeydown = e => { if (e.key === 'Enter') join.click(); };
  if (join) join.onclick = async () => {
    const v = link.value.trim(); if (!v) return link.focus();
    join.disabled = true; setupMsg = '<span class="hubmsg">' + t('Connecting…') + '</span>';
    const m = $('#setup .steps li:nth-child(3)'); if (m) { let d = m.querySelector('.msg'); if (!d) { d = document.createElement('div'); d.className = 'msg'; m.appendChild(d); } d.innerHTML = setupMsg; }
    try {
      const r = await api('/api/hub/join', {link: v});
      S.hub = r.hub; link.value = '';
      setupMsg = r.ok ? '' : `<span class="hubmsg bad">${esc(tx(r.text))}</span>${tailscaleHelp(r.tailscale) ? '<br><span class="muted">' + tailscaleHelp(r.tailscale) + '</span>' : ''}`;
      if (r.ok) toast(r.text);
    } catch (e) { setupMsg = `<span class="hubmsg bad">${esc(tx(e.message))}</span>`; }
    join.disabled = false; link.blur(); renderTop(); renderHome(null, true);
  };
}
/* Recording check: one line per item (green / red / amber / grey), a "how to fix" line under each red or amber one */
const CHECK_STATE = {ok: [t('OK'), 'good'], bad: [t('Fix'), 'bad'], warn: [t('Check'), 'warn'], wait: [t('Later'), ''], off: [t('Off'), '']};
function checkSummary(c) {
  if (c && c.running) return '<span class="pill info">' + t('Checking…') + '</span>';
  if (!c || !c.items || !c.items.length) return '<span class="pill">' + t('Not checked yet') + '</span>';
  return c.red ? `<span class="pill bad">${t('{red} to fix', {red: c.red})}</span>` : '<span class="pill good">' + t('Ready to record') + '</span>';
}
function checkHTML(c) {
  const items = (c && c.items) || [];
  const when = c && c.at && !c.running ? t('Checked {time}', {time: new Date(c.at * 1000).toLocaleTimeString(undefined, {hour: '2-digit', minute: '2-digit'})}) : '';
  return `<section class="card reccheck" id="reccheck"><div class="row between"><h2>${t('Recording check')}</h2>
      <span class="row">${checkSummary(c)}<span class="faint" style="font-size:12.5px">${esc(when)}</span>
        <button class="btn small" id="rc-again" ${c && c.running ? 'disabled' : ''}>${c && c.running ? t('Checking…') : t('Check again')}</button></span></div>
    ${c && c.running ? '<p class="muted rc-hint">' + t('Listening for a few seconds: say something into your mic.') + '</p>' : ''}
    <ul class="checks">${items.map(i => { const [word, cls] = CHECK_STATE[i.state] || ['?', ''];
      return `<li class="ck ${esc(i.state)}"><i class="ckdot" aria-hidden="true"></i><div><b>${esc(tx(i.label))}</b> <span class="pill ${cls}">${word}</span>
        <span class="cktext">${esc(tx(i.text))}</span>${i.fix && (i.state === 'bad' || i.state === 'warn') ? `<small class="fix">${t('How to fix: {fix}', {fix: esc(tx(i.fix))})}</small>` : ''}</div></li>`; }).join('') ||
      '<li class="muted">' + t('Runs by itself once Auto-record is set up.') + '</li>'}</ul></section>`;
}
function wireCheck() {
  $$('#rc-again, #su-check').forEach(b => b.onclick = async () => {
    b.disabled = true;
    try { const r = await api('/api/reccheck', {}); if (S && S.recorder) S.recorder.check = r.check; toast(t('Checking: say something into your mic.')); }
    catch (e) { toast(e.message, true); }
    renderHome(null, true); schedulePoll(1500);
  });
}
function renderHome(prev, force) {
  if (!S) { $('#main').innerHTML = '<div class="empty"><strong>' + t('Starting…') + '</strong></div>'; return; }
  if (!force && prev && homeKey(prev) === homeKey(S)) return;
  if (document.activeElement && $('#main').contains(document.activeElement) && document.activeElement.tagName === 'INPUT') return;
  const r = S.recorder;
  let state = 'off', title = t('Auto-record is off'), sub = t('Turn it on and every Apex session is recorded and scanned by itself.');
  if (!r) { title = 'Scanner'; sub = t('Auto-record isn\'t available in this build. You can still add and scan recordings.'); }
  else if (r.recording) { state = 'rec'; title = t('Recording Apex'); sub = t('Recording stops when you close Apex. Then the scan starts (you can skip it).'); }
  else if (r.scanning || S.scans.now) { state = 'busy'; title = t('Scanning'); sub = t('{what} · it pauses by itself if you start Apex.', {what: S.scans.now ? S.scans.now : t('Your last session')}); }
  else if (r.enabled) { state = 'on'; title = t('Ready'); sub = S.game ? gamePausedLine() : r.status === 'Waiting for Apex' ? t('Waiting for Apex. Recording starts by itself when the game opens.') : tx(r.status); }
  const used = r ? r.used : 0, max = r ? r.settings.max_gb * 1e9 : 1, pct = Math.min(100, used / max * 100);
  const recent = LIB.slice(0, 4);
  const setup = setupHTML();
  $('#main').innerHTML = `${setup}
    ${!S.player && !setup ? `<div class="notice row between"><span><b>${t('Type your EEC name')}</b> ${t('so your scans are labelled for the coach.')}</span>
      <span class="row"><input id="pname" type="text" placeholder="${t('EEC name')}" style="width:200px"><button class="btn brand small" id="psave">${t('Save')}</button></span></div>` : ''}
    <section class="card hero ${state}">
      <div class="dot"><i></i></div>
      <div><h1>${esc(title)}</h1><p>${esc(sub)}</p></div>
      <div class="toggles">
        ${r ? switchHTML('t-auto', r.enabled, t('Auto-record'), t('Records Apex when it opens')) : ''}
        ${r ? switchHTML('t-boot', r.settings.start_with_windows, t('Start with Windows'), t('Waits in the tray, nothing to remember')) : ''}
      </div>
    </section>
    ${r && r.enabled && r.check ? checkHTML(r.check) : ''}
    <div class="kpis">
      <div class="kpi"><span>${t('Recordings')}</span><b>${r ? r.count : LIB.length}</b><small>${r ? t('kept {n} days', {n: r.settings.keep_days}) : '—'}</small></div>
      <div class="kpi"><span>${t('Storage used')}</span><b>${r ? fmtGB(used) : '—'}</b><small>${r ? t('of {n} GB', {n: r.settings.max_gb}) : '—'}</small>
        <div class="meter ${pct > 90 ? 'full' : pct > 70 ? 'warn' : ''}"><i style="width:${pct.toFixed(1)}%"></i></div></div>
      <div class="kpi"><span>${t('Quality')}</span><b>${r ? qualityShown(r, r.settings.bitrate_mbps, true).label : '—'}</b><small>${r ? t('≈ {n} GB per hour', {n: qualityShown(r, r.settings.bitrate_mbps, true).gb}) : ''}</small></div>
      ${hubSet() ? `<div class="kpi"><span>${t('Results')}</span><b style="font-size:22px;line-height:1.6"><span class="pill ${S.hub && S.hub.refused ? 'bad' : 'good'}" style="font-size:13px">${S.hub && S.hub.refused ? t('Key refused') : t('Team hub')}</span></b>
        <small>${t('Sent to the team hub')}</small></div>` : `<div class="kpi"><span>${t('Results')}</span><b style="font-size:22px;line-height:1.6"><span class="pill warn" style="font-size:13px">${t('No team hub yet')}</span></b>
        <small>${t('Kept on this PC until you join the hub')}</small></div>`}
    </div>
    <div class="grid g2">
      <section class="card"><div class="row between"><h2>${t('Latest recordings')}</h2><a class="btn small ghost" href="#recordings">${t('All recordings')}</a></div>
        <div class="list" style="margin-top:8px">${recent.length ? recent.map(it => `
          <div class="row between" style="padding:9px 2px;border-bottom:1px solid var(--line)">
            <div style="min-width:0"><div class="name" style="font-weight:600">${esc(fmtDate(recTime(it)))}${it.auto ? '' : ` <span class="faint" style="font-weight:400">· ${esc(it.name)}</span>`}</div>
              <div class="row" style="gap:6px;margin-top:2px">${gameChips(it)} ${statusPill(it.status)}</div></div>
            <a class="btn small" href="#review/${it.id}">${t('Review')}</a></div>`).join('') :
          '<div class="empty"><strong>' + t('No recordings yet') + '</strong>' + t('Play Apex with auto-record on, or add recordings by hand.') + '</div>'}</div></section>
      <section class="card"><h2>${t('Activity')}</h2><div class="log">${S.messages.slice().reverse().map(m =>
        `<div><time>${new Date(m.t * 1000).toLocaleTimeString(undefined, {hour: '2-digit', minute: '2-digit'})}</time><span>${esc(tx(m.text))}</span></div>`).join('') ||
        '<div class="muted">' + t('Nothing yet.') + '</div>'}</div></section>
    </div>`;
  const ta = $('#t-auto'); if (ta) ta.onchange = async () => {
    ta.disabled = true;
    try { S = await api('/api/autorecord', {enabled: ta.checked}); toast(ta.checked ? t('Auto-record on. First time: a private recorder is set up (a minute).') : t('Auto-record off.')); }
    catch (e) { toast(e.message, true); ta.checked = !ta.checked; }
    ta.disabled = false; renderTop(); renderHome(null, true);
  };
  const tb = $('#t-boot'); if (tb) tb.onchange = async () => {
    try { S = await api('/api/settings', {start_with_windows: tb.checked}); toast(tb.checked ? t('PCS Scanner starts with Windows.') : t('PCS Scanner no longer starts with Windows.')); }
    catch (e) { toast(e.message, true); tb.checked = !tb.checked; }
  };
  wireSetup();
  wireCheck();
  const ps = $('#psave'); if (ps) ps.onclick = async () => {
    const v = $('#pname').value.trim(); if (!v) return;
    S = await api('/api/settings', {player: v}); toast(t('Saved.')); renderHome(null, true);
  };
  if (!LIB.length && !renderHome.loaded) { renderHome.loaded = true; loadLibrary(); }
}
// comms transcripts (pcs_recorder/comms.py): what the yes means, and where it stands on this PC
const TRANSCRIPT_HINT = t('After a session, what you say on your own mic is turned into text on this PC and sent to the team hub. The coach sees it; teammates too if you share your mic track. Only your mic, never anyone else\'s voice.');
function transcriptState() {
  const tr = S && S.transcripts;
  if (!tr || !tr.on) return '';
  if (tr.where === 'server') return ' ' + t('Made on the team server: nothing runs on this PC.');
  const dl = tr.running && !tr.current && tr.download && tr.download.total ? tr.download : null;   // first time: component + model
  if (dl) return ' ' + t('Downloading for transcripts (first time only): {pct} % of {gb} GB.', {pct: Math.floor(100 * dl.done / dl.total), gb: (dl.total / 1e9).toFixed(1)});
  if (tr.running) return ' ' + (tr.current ? (tr.percent != null ? t('Now: {pct} % of the last session.', {pct: tr.percent}) : t('Now: the last session.')) : t('Getting ready (first time: a 1.6 GB download).'));
  if (tr.note) return ' ' + t('Not running: {note}.', {note: tx(tr.note)});
  if (!tr.available) return ' ' + t('Not available yet in this version.');
  return tr.done ? ' ' + (tr.done === 1 ? t('1 recording turned into text.') : t('{n} recordings turned into text.', {n: tr.done})) : '';
}
function syncTranscript() {                                           // Settings: the transcripts line follows the download
  const el = $('#f-transcript_consent'), small = el && el.closest('label') && el.closest('label').querySelector('small');
  if (small) small.textContent = TRANSCRIPT_HINT + transcriptState();
}
function switchHTML(id, on, label, hint) {
  return `<label class="switch"><input type="checkbox" id="${id}" ${on ? 'checked' : ''}><span class="track"></span><span><b>${esc(label)}</b><small>${esc(hint)}</small></span></label>`;
}
function gameChips(it) {
  const games = (it.scan && it.scan.games) || [];
  if (!it.scan) return '';
  const odd = it.scan.unsupported;      // a screen shape the scanner doesn't read (16:10, 21:9…): nothing was read
  if (odd) return `<span class="pill warn" title="${esc(t('Recorded at {size} ({shape}): the scanner reads 16:9 and 4:3 stretched only. The recording is kept.',
    {size: (odd.size || []).join('x') || '?', shape: odd.shape || '?'}))}">${t('Screen shape not supported')}</span>`;
  if (!games.length) return (it.scan.firingRange || []).length ? '<span class="chip" title="' + t('Training ground: left out of the scan') + '">' + t('Firing Range') + '</span>'
    : '<span class="faint" style="font-size:12px">' + t('no game found') + '</span>';
  const n = {}; games.forEach(g => { n[g.map] = (n[g.map] || 0) + 1; });
  return Object.entries(n).map(([m, c]) => `<span class="chip">${esc(mapName(m))}${c > 1 ? ' ×' + c : ''}</span>`).join('');
}

/* ------------------------------------------------------------------ recordings */
let filter = 'all', kindFilter = '', selected = new Set();
const KINDS = {scrims: 'Scrims', ranked: 'Ranked', pubs: 'Pubs', wildcard: 'Wildcard'};
function labelSelect(label, byHand, attrs, why, source) {
  const auto = !byHand;
  const tip = t('Session type. Auto = from the scan (scrim drop screen → Scrims, ranked badge → Ranked) or from EEC (drops agree). Pubs and Wildcard are set by hand.') + (why ? ' ' + t('Now: {why}.', {why: tx(why)}) : '');
  return `<select class="label k-${label || 'none'} ${auto ? 'auto' : ''}" ${attrs} title="${esc(tip)}">
    <option value="" ${auto ? 'selected' : ''}>${label ? KINDS[label] + (source === 'eec' ? ' · EEC' : ' · ' + t('auto')) : t('Type?')}</option>
    ${Object.entries(KINDS).map(([k, v]) => `<option value="${k}" ${byHand && k === label ? 'selected' : ''}>${v}</option>`).join('')}</select>`;
}
async function loadLibrary() {
  try { LIB = await api('/api/library'); } catch (e) { return; }
  if (page === 'recordings') drawList();
  if (page === 'home') renderHome(null, true);
}
function renderRecordings() {
  $('#main').innerHTML = `
    <div class="pagehead"><div><h1>${t('Recordings')}</h1><p>${t('Your recordings and their scans. Review a recording to see drops, rings and fights on the timeline.')}</p></div>
      <div class="toolbar">
        <div class="seg" id="filt">${Object.entries({all: t('all'), scanned: t('scanned'), 'not scanned': t('not scanned')}).map(([f, w]) => `<button data-f="${f}" class="${f === filter ? 'on' : ''}">${w}</button>`).join('')}</div>
        <select id="kindFilt" class="btn" aria-label="${t('Session type')}"><option value="">${t('All types')}</option>${Object.entries(KINDS).map(([k, v]) => `<option value="${k}" ${k === kindFilter ? 'selected' : ''}>${v}</option>`).join('')}<option value="none" ${kindFilter === 'none' ? 'selected' : ''}>${t('No type')}</option></select>
        ${S && S.coach ? '<button class="btn" id="add" title="' + t('Coach: import any recording or VOD (other teams, older games) to review and scan it') + '">' + t('Import recordings…') + '</button>' : ''}
        ${S && S.youtube && S.youtube.available ? '<button class="btn" id="eecRes" title="' + t('The lobby export from EEC (Download button on the lobby page): standing, points and kills go in the YouTube description') + '">' + t('EEC results…') + '</button>' : ''}
        <button class="btn" id="delSel" disabled>${t('Delete selected')}</button>
        <button class="btn brand" id="scanSel" disabled>${t('Scan selected')}</button>
      </div></div>
    <div class="drop" id="dropzone">${S && S.coach ? t('Drop recordings or folders here to import them') : t('Your games are added by auto-record')}${S && S.youtube && S.youtube.available ? ' · ' + t('drop an EEC lobby export (.json) here for the YouTube description') : ''}</div>
    <section class="card" style="padding:6px 12px"><div class="list" id="list"><div class="empty">${t('Loading…')}</div></div></section>
    <div class="row muted" style="font-size:13px"><button class="btn small ghost" id="openRes">${t('Open results folder')}</button>
      ${S && S.recorder ? '<button class="btn small ghost" id="openRec">' + t('Open recordings folder') + '</button>' : ''}</div>`;
  $$('#filt button').forEach(b => b.onclick = () => { filter = b.dataset.f; $$('#filt button').forEach(x => x.classList.toggle('on', x === b)); drawList(); });
  if ($('#add')) $('#add').onclick = async () => { const r = await api('/api/library/pick', {}).catch(e => toast(e.message, true)); if (r) { toast(r.added ? t('Added {added} recording(s).', {added: r.added}) : t('Nothing added.')); loadLibrary(); } };
  $('#kindFilt').onchange = e => { kindFilter = e.target.value; drawList(); };
  $('#scanSel').onclick = () => scan([...selected]);
  $('#delSel').onclick = () => deleteItems([...selected]);
  const er = $('#eecRes'); if (er) er.onclick = async () => {
    try { const r = await api('/api/youtube/results', {}); if (r.added.length) toast(t('EEC results added: {list}', {list: r.added.join(' · ')})); loadLibrary(); }
    catch (e) { toast(e.message, true); }
  };
  $('#openRes').onclick = () => api('/api/open', {what: 'results'});
  const orc = $('#openRec'); if (orc) orc.onclick = () => api('/api/open', {what: 'recordings'});
  const dz = $('#dropzone');
  ['dragenter', 'dragover'].forEach(ev => document.addEventListener(ev, e => { if (page === 'recordings') { e.preventDefault(); dz.classList.add('over'); } }));
  ['dragleave', 'drop'].forEach(ev => document.addEventListener(ev, e => { dz.classList.remove('over'); if (ev === 'drop') { e.preventDefault(); setTimeout(loadLibrary, 800); setTimeout(loadLibrary, 2500); } }));
  loadLibrary();
}
function drawList() {
  const el = $('#list'); if (!el) return;
  const items = LIB.filter(it => (filter === 'all' || (filter === 'scanned' ? !!it.scan : !it.scan)) &&
    (!kindFilter || (kindFilter === 'none' ? !it.label : it.label === kindFilter)));
  selected = new Set([...selected].filter(id => LIB.some(it => it.id === id)));
  if (!items.length) {
    el.innerHTML = `<div class="empty"><strong>${LIB.length ? t('Nothing here') : t('No recordings yet')}</strong>${LIB.length ? t('Try another filter.') : t('Turn on auto-record, or add recordings with the button or by dropping them here.')}</div>`;
  } else {
    el.innerHTML = `<div class="recrow head"><span></span><span>${t('Recording')}</span><span class="c3">${t('Recorded')}</span><span class="c4">${t('Size')}</span><span class="c5">${t('Status')}</span><span></span></div>` +
      items.map(it => `<div class="recrow" data-id="${it.id}">
        <input type="checkbox" ${selected.has(it.id) ? 'checked' : ''} aria-label="${t('Select {name}', {name: esc(it.name)})}">
        <div style="min-width:0"><div class="name" title="${esc(it.path)}">${esc(it.name)}</div><div class="sub">${labelSelect(it.label, it.label_by_hand, 'data-label', it.label_why, it.label_source)}${gameChips(it)}${it.auto ? '<span class="faint" style="font-size:12px">' + t('auto-recorded') + '</span>' : ''}${hubNote(it)}</div></div>
        <span class="c3 muted">${fmtDate(recTime(it))}</span><span class="c4 mono muted">${fmtGB(it.size)}</span><span class="c5">${it.nogame ? '<span class="pill warn" title="' + t('The scan found no game in it (menus, lobby, Firing Range): deleted first, and after the time set in Settings') + '">' + t('No game') + '</span>' : statusPill(it.status)}${ytPill(it)}</span>
        <div class="acts">${['scanning', 'waiting', 'recording'].includes(it.status) ? '' : !it.scan ? '<button class="btn small" data-a="scan">' + t('Scan') + '</button>' :
          `<button class="btn small ${it.status === 'failed' ? '' : 'ghost'}" data-a="rescan" title="${t('Scan this recording again')}">${t('Scan again')}</button>`}
          <a class="btn small ${it.scan ? 'brand' : ''}" href="#review/${it.id}">${t('Review')}</a>
          ${it.auto && it.yt && !['done', 'uploading'].includes(it.yt.status) ? `<button class="btn small ghost" data-a="eec" title="${t('EEC lobby link of this scrim block (goes in the YouTube description)')}">${it.yt.res ? `EEC ✓ ${ordinal(it.yt.res.standing)}/${it.yt.res.teams}` : it.yt.eec && it.yt.eec.length ? 'EEC ✓' : t('EEC link')}</button>` : ''}
          ${it.auto && S && S.youtube && S.youtube.available && !(it.yt && ['done', 'waiting', 'uploading'].includes(it.yt.status)) ? '<button class="btn small ghost" data-a="yt" title="' + t('Upload this recording\'s scrim block to the team YouTube channel') + '">YouTube</button>' : ''}
          <button class="btn small ghost" data-a="show" title="${t('Open the file')}">${t('Open')}</button>
          <button class="btn small ghost danger" data-a="del" title="${t('Delete this recording')}">${t('Delete')}</button>
          ${!it.auto ? '<button class="btn small ghost" data-a="forget" title="' + t('Remove from this list (the file stays)') + '">✕</button>' : ''}</div></div>`).join('');
  }
  $$('.recrow[data-id]', el).forEach(row => {
    const id = row.dataset.id;
    $('input', row).onchange = e => { e.target.checked ? selected.add(id) : selected.delete(id); syncSel(); };
    const ls = $('select[data-label]', row); if (ls) ls.onchange = async () => {
      try { await api('/api/label', {id, label: ls.value}); toast(ls.value ? t('Labelled {kind}.', {kind: KINDS[ls.value]}) : t('Type back to automatic.')); loadLibrary(); }
      catch (e) { toast(e.message, true); }
    };
    $$('[data-a]', row).forEach(b => b.onclick = async () => {
      if (b.dataset.a === 'scan') scan([id]);
      if (b.dataset.a === 'rescan') { try { const r = await api('/api/rescan', {ids: [id]}); toast(r.queued ? t('It will be scanned again (pauses by itself while Apex runs).') : t('Already being scanned.')); loadLibrary(); } catch (e) { toast(e.message, true); } }
      if (b.dataset.a === 'show') api('/api/open', {what: 'file', id});
      if (b.dataset.a === 'eec') {
        const it = LIB.find(x => x.id === id), cur = (it && it.yt && it.yt.eec || []).join(' ');
        const v = window.prompt(t('EEC lobby link of this scrim block (e.g. https://eternalesports.club/lobbies/4/e9483b).\nSeveral lobbies: separate with spaces. Empty = remove.'), cur);
        if (v === null) return;
        try { const r = await api('/api/youtube/eec', {id, links: v.split(/\s+/).filter(Boolean)}); toast(r.eec.length ? t('EEC link saved: it goes in the YouTube description.') : t('EEC link removed.')); loadLibrary(); }
        catch (e) { toast(e.message, true); }
      }
      if (b.dataset.a === 'yt') { try { const r = await api('/api/youtube/upload', {id}); toast(t('Block of {queued} recording(s) queued for YouTube.', {queued: r.queued})); loadLibrary(); } catch (e) { toast(e.message, true); } }
      if (b.dataset.a === 'forget') { await api('/api/library/forget', {id}); loadLibrary(); }
      if (b.dataset.a === 'del') deleteItems([id]);
    });
  });
  syncSel();
}
function ordinal(n) {
  if (n === 1) return t('1st');
  const k = n % 100 >= 11 && n % 100 <= 13 ? 0 : n % 10;
  return k === 1 ? t('{n}st', {n}) : k === 2 ? t('{n}nd', {n}) : k === 3 ? t('{n}rd', {n}) : t('{n}th', {n});
}
function ytPill(it) {
  const y = it.yt; if (!y || !y.status) return '';
  if (y.status === 'done') return ` <a class="pill good" href="${esc(y.url)}" target="_blank" rel="noopener" title="${esc(y.title || '')}">YouTube ↗</a>`;
  if (y.status === 'uploading' || y.status === 'waiting') return ' <span class="pill info">' + t('YouTube…') + '</span>';
  if (y.status === 'requested' || y.status === 'waiting-retry') return ' <span class="pill info">' + t('YouTube soon') + '</span>';
  if (y.status === 'failed') return ` <span class="pill bad" title="${esc(tx(y.error || ''))}">${t('YouTube failed')}</span>`;
  return '';
}
function syncSel() {
  const b = $('#scanSel'); if (b) { b.disabled = !selected.size; b.textContent = selected.size ? t('Scan selected ({size})', {size: selected.size}) : t('Scan selected'); }
  const d = $('#delSel'); if (d) { d.disabled = !selected.size; d.textContent = selected.size ? t('Delete selected ({size})', {size: selected.size}) : t('Delete selected'); }
}
async function deleteItems(ids) {
  const items = LIB.filter(x => ids.includes(x.id)); if (!items.length) return;
  const own = items.filter(x => x.auto), added = items.filter(x => !x.auto);
  const size = items.reduce((a, x) => a + x.size, 0);
  let msg = (items.length > 1 ? t('Delete {n} recordings ({size})?', {n: items.length, size: fmtGB(size)}) : t('Delete 1 recording ({size})?', {size: fmtGB(size)})) + '\n\n';
  if (own.length) msg += t('• {own} made by auto-record: deleted for good, with their scan files and sound tracks. Results already sent to the team stay with the team.', {own: own.length}) + '\n';
  if (added.length) msg += t('• {added} added by hand: moved to the Recycle Bin (you can restore them).', {added: added.length}) + '\n';
  if (!confirmBox(msg)) return;
  try {
    const r = await api('/api/library/delete', {ids});
    toast(r.deleted.length ? t('Deleted {deleted}, {size} freed.', {deleted: r.deleted.length, size: fmtGB(r.freed)}) + (r.skipped.length ? ' ' + t('Not deleted (busy): {skipped}.', {skipped: r.skipped.length}) : '') :
      t('Nothing deleted: {list}', {list: r.skipped.map(tx).join(', ')}), !r.deleted.length);
    ids.forEach(i => selected.delete(i)); loadLibrary();
  } catch (e) { toast(e.message, true); }
}
async function scan(ids) {
  try { const r = await api('/api/scan', {ids}); toast(r.queued ? t('{n} recording(s) queued for scanning.', {n: r.queued}) : t('Already scanning or queued.')); selected.clear(); loadLibrary(); }
  catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------------ review */
const HEALN = {cell: 'Shield cell', battery: 'Shield battery', syringe: 'Syringe', medkit: 'Med kit', phoenix: 'Phoenix kit'};   // game items: English in every language
const KIND = {select: ['S', t('Legend select')], drop: ['D', t('Drop map')], start: ['G', t('Game start')], jump: ['J', t('Jumped')], land: ['L', t('Landed')], ring: ['R', t('Ring')], ringclose: ['R', t('Ring')], feed: ['', t('Kill feed')], respawn: ['', t('Respawn')], knock: ['', t('Knocked')], mark: ['★', t('Your mark')], mute: ['', t('Mute')], fight: ['', t('Fight')], call: ['!', t('Loud call')], scanfight: ['', t('Fight')], ringout: ['', t('Outside the ring')], heal: ['', t('Heal')], ult: ['', t('Ultimate')], tac: ['', t('Tactical')], lowammo: ['', t('Low on ammo')], noheals: ['', t('Out of heals')], ringscan: ['', t('Ring scanned')], ringmiss: ['', t('Ring scanned')]};
const TRACKN = {game: t('Game sound'), discord: t('Voice app'), mic: t('Microphone')};
const VOICE_NAMES = {discord: 'Discord', teamspeak: 'TeamSpeak'};
/* Settings → the voice call switch's hint: everyone in the call must agree, guests the hub can't know about too */
function callHint(app) { return t('{app}\'s sound: everyone in the call. Everyone must agree, guests too: the team hub can\'t know about them.', {app}); }
function voiceName(s) {          /* the voice app recorded on track 2, as the player calls it */
  if (s.voice_app === 'other') return (s.voice_exe || '').trim().replace(/\.exe$/i, '') || t('Voice app');
  return VOICE_NAMES[s.voice_app] || 'Discord';
}
/* ---- one game's header: mode, map, squad, the player's own numbers, squads left (scanner 1.10.8+; older scans show less) */
const MODES = {ranked: 'Ranked', pubs: 'Pubs', wildcard: 'Wildcard', scrim: 'Scrim'};
// scanner keys are the game's internal names: shown by their public names (others: key capitalised). Keys stay in data.
const LEGENDS = {nova: 'Horizon', madmaggie: 'Mad Maggie', overdrive: 'Axle', dummie: 'Dummy (Firing Range)'};
const legendName = l => l ? (LEGENDS[l] || l[0].toUpperCase() + l.slice(1)) : '?';
function squadText(g) {
  const sq = ((g.select && g.select.squad) || []).slice().sort((a, b) => a.slot - b.slot);
  return sq.map(q => q.self ? t('{legend} (you)', {legend: legendName(q.legend)}) : legendName(q.legend)).join(', ');
}
function gameStart(g) { return Math.min(g.tStart ?? Infinity, (g.select && g.select.tFirst) ?? Infinity); }
function gameAt(t) {               /* the game on screen at t: the last one started by then (the first before any) */
  const games = (RV && RV.d.games) || [];
  let gi = games.length ? 0 : -1;
  games.forEach((g, i) => { if (gameStart(g) <= t + 1) gi = i; });
  return gi;
}
function squadsAt(g, t) {          /* the "squads left" count read by time t, or null */
  let n = null;
  for (const [tt, c] of g.squadsLeft || []) { if (tt <= t) n = c; else break; }
  return n;
}
function gameHeadHTML(g, i, total) {
  const mode = MODES[g.mode] || '', map = g.map && g.map !== '?' ? mapName(g.map) : '';
  const title = [t('Game {n} of {total}', {n: i + 1, total}), mode, map].filter(Boolean).join(' · ');
  const parts = [`<b class="gtitle">${esc(title)}</b>`];
  if (g.skipped) return parts.concat(`<span class="gsquad">${t('Left out: Wildcard games are not scanned')}</span>`).join('');
  const sq = ((g.select && g.select.squad) || []).slice().sort((a, b) => a.slot - b.slot);
  if (sq.length) parts.push(`<span class="gsquad">${sq.map(q => q.self ? `<b title="${t('You recorded this')}">${t('{legend} (you)', {legend: esc(legendName(q.legend))})}</b>` : esc(legendName(q.legend))).join(' · ')}</span>`);
  const own = g.own, sl = g.squadsLeft || [], stats = [];
  // end-of-game summary (scanner pcs_recap, `recap.fields`): the game's own totals, read after the game. Its knocks are
  // the player's real knocks; nothing else is ever shown as knocks. No summary read = no Knocks column (never "0").
  const rc = (g.recap && g.recap.fields) || {};
  if (own || ['kills', 'assists', 'knocks', 'damage'].some(k => rc[k] != null)) {
    const o = own || {};
    const cell = (val, label, tip) => `<span class="gstat"${tip ? ` title="${esc(tip)}"` : ''}><small>${label}</small><b>${val != null ? esc(String(val)) : '–'}</b></span>`;
    // kills / assists / damage: the summary's number when read (the HUD strip may miss the last second), else the strip's
    const v = (k, tip) => rc[k] != null
      ? cell(rc[k], k[0].toUpperCase() + k.slice(1), o[k] != null && o[k] !== rc[k]
          ? t('From the end-of-game summary (read during the game: {n})', {n: o[k]}) : t('From the end-of-game summary'))
      : cell(o[k], k[0].toUpperCase() + k.slice(1), tip);
    stats.push(v('kills'), v('assists'));
    if (rc.knocks != null) stats.push(cell(rc.knocks, t('Knocks'), t('Your knocks, from the end-of-game summary')));
    // the strip's third number is "team assists" (squad kills the player did not take part in); older scans have it as
    // 'participation' or only as 'knocks' (legacy name: this is team assists, not knocks), same number.
    // Ranked only: pubs and scrims show no such plate, so no column there
    const ta = ['teamAssists', 'participation', 'knocks'].find(k => o[k] != null);
    if (ta) stats.push(cell(o[ta], t('Team assists'), t("Ranked only: kills your squad made without you (no kill, no assist from you)")));
    stats.push(v('damage', o.damageSingleRead ? t('Read once, at the very end of the game') : ''));
  }
  const lv = livesOf(g);
  if (lv) stats.push(`<span class="gstat" title="${t('Lives in this game: 1 + your respawns')}${lv.lives > 1 ? ' (' + t('{list} each', {list: lv.each.map(fmtT).join(', ')}) + ')' : ''}"><small>${t('Lives')}</small><b>${lv.lives}</b></span>`,
    `<span class="gstat" title="${t('Time dead: from each death to the respawn, and after the last death until the game ended for you (spectating)')}"><small>${t('Dead')}</small><b>${fmtT(lv.dead)}</b></span>`);
  const am = g.ammoSummary;
  if (am && am.reads > 0) {
    if (am.fightsChecked) stats.push(`<span class="gstat" title="${t('Fights that started with less than one magazine left in reserve (weapon in hand), of the fights whose ammo was read')}"><small>${t('Low-ammo fights')}</small><b>${t('{a} of {b}', {a: am.lowAmmoFights, b: am.fightsChecked})}</b></span>`);
    stats.push(`<span class="gstat" title="${am.outOfHeals ? t('Times your heal slot was empty after you had heals, and for how long in all') : t('Times your heal slot was empty after you had heals')}"><small>${t('Out of heals')}</small><b>${am.outOfHeals ? am.outOfHeals + '× · ' + fmtT(am.outOfHealsSeconds || 0) : t('never')}</b></span>`);
  }
  if (sl.length) stats.push(`<span class="gstat" title="${t('The last count read in this game. Not always your placement: it keeps going down while you spectate.')}"><small>${t('Squads left (last read)')}</small><b>${sl[sl.length - 1][1]}</b></span>`);
  if (stats.length) parts.push(`<span class="gstats">${stats.join('')}</span>`);
  return parts.join('');
}
/* lives and dead time of the recording player in one game (scans with respawn reads: `respawns` + `ownDeaths`); null
   for older scans (never shown as 0). Same rule as the hub's replay page: a life ends at a death, a respawn starts the
   next one; dead = death to respawn, and after the last death the rest of the game (spectating the squad). */
function livesOf(g) {
  if (!Array.isArray(g.respawns) || g.tEndGame == null) return null;
  const L = g.landing || {}, jump = L.exitAtExact ?? L.exitAt ?? g.tStart, end = g.tEndGame;
  const backs = g.respawns.filter(r => r && r.who === 'self' && typeof r.t === 'number').sort((a, b) => a.t - b.t);
  const each = []; let dead = 0, start = jump;
  for (const d of (g.ownDeaths || []).filter(x => typeof x === 'number').sort((a, b) => a - b)) {
    if (start == null || d < start) continue;
    const b = backs.find(r => r.deadSince != null && Math.abs(r.deadSince - d) <= 1.5) || backs.find(r => r.t > d);
    each.push(d - start);
    if (b) { dead += b.t - d; start = b.t; } else { dead += Math.max(0, end - d); start = null; }
  }
  if (start != null) each.push(Math.max(0, end - start));
  return {lives: each.length, dead, each};
}
function drawGameBar(t) {
  const el = $('#gameBar'), games = (RV && RV.d.games) || [];
  if (!el) return;
  const gi = games.length ? gameAt(t) : -1;
  if (gi === RV.gi && !el.hidden === (gi >= 0)) return;
  RV.gi = gi; el.hidden = gi < 0;
  if (gi >= 0) el.innerHTML = gameHeadHTML(games[gi], gi, games.length);
}
function buildEvents(d) {
  const ev = [];
  (d.games || []).forEach((g, gi) => {
    const map = mapName(g.map), spots = (g.drop && g.drop.spots) || [];
    const ours = spots.find(s => s.kind === 'ours');
    // how the game started: the legend select screen, the scrim drop screen (both in scrims), else just its start
    const sel = g.select && g.select.tFirst != null ? g.select : null;
    if (sel) ev.push({t: sel.tFirst, k: 'select', g: gi, title: t('Legend select'), sub: squadText(g)});
    if (spots.length) ev.push({t: g.tStart, k: 'drop', g: gi, title: t('Drop map'), sub: t('{map} · {spots} squads seen', {map, spots: spots.length})});
    else if (!sel && g.tStart != null) ev.push({t: g.tStart, k: 'start', g: gi, title: t('Game start'), sub: map !== '?' ? map : ''});
    const L = g.landing || {};
    if (L.exitAtExact != null) ev.push({t: L.exitAtExact, k: 'jump', g: gi, title: t('Jumped from the ship')});
    const ee = eecOf(d, gi), here = (ours && ours.poi) || L.poi;
    const landSub = ee ? t('EEC drop {poi}', {poi: ee.eecDrop}) + (ee.check === 'different' ? ' · ' + t('scan says {poi}', {poi: ee.ourDrop}) : '') : (here ? t('at {poi}', {poi: poiName(here)}) : '');
    const landTip = !ee && here && poiTitle(here) !== poiName(here) ? t('at {poi}', {poi: poiTitle(here)}) : '';   // hover: + callout
    if (L.landedAtExact != null) ev.push({t: L.landedAtExact, k: 'land', g: gi, title: t('Landed'), sub: landSub, tip: landTip});
    (g.ring || []).forEach(r => {
      const n = r.round ? ' ' + r.round : '', after = r.endsAfterGame ? ' · ' + t('after your game ended') : '';
      if (r.kind === 'wait') {
        ev.push({t: r.appearedAt ?? r.firstSeen, k: 'ring', g: gi, title: t('Ring{n} announced', {n}), sub: r.endsAt ? t('closes at {time}', {time: fmtT(r.endsAt)}) + after : ''});
        if (r.endsAt) ev.push({t: r.endsAt, k: 'ringclose', g: gi, title: t('Ring{n} starts closing', {n}), sub: after.slice(3), after: !!r.endsAfterGame});
      } else {
        ev.push({t: r.firstSeen, k: 'ringclose', g: gi, title: t('Ring{n} closing', {n}), sub: r.endsAt ? t('until {time}', {time: fmtT(r.endsAt)}) + after : ''});
      }
    });
  });
  // kill feed: only the lines with our squad on one side (each line once; older scans without sides: none)
  const games = d.games || [];
  const gameOf = t => { let gi = games.length ? 0 : -1; games.forEach((g, i) => { if (gameStart(g) <= t + 1) gi = i; }); return gi; };
  if (d.feedSides) (d.feed || []).forEach(l => {
    if (l.dup) return;
    const gi = gameOf(l.t), e = feedEvent(l, games[gi]);
    if (e) ev.push(Object.assign(e, {t: l.t, k: 'feed'}, gi >= 0 ? {g: gi} : {}));
  });
  // respawns (scanner PR #52): like kills, on the kill feed lane and in the events, in their own colour
  games.forEach((g, gi) => (g.respawns || []).forEach(r => { if (r && typeof r.t === 'number') ev.push(respawnEvent(r, g, gi)); }));
  // the player's own knocks, read from his health bar (bleed-out bar): on the kill feed lane like respawns
  games.forEach((g, gi) => (g.ownKnocks || []).forEach(k => { if (k && typeof k.t === 'number') ev.push(knockEvent(k, gi)); }));
  // fights read from the kill feed, the player's bars and the game sound (pcs_fights): bands on the kill feed lane
  games.forEach((g, gi) => (g.fights || []).forEach(f => { if (f && typeof f.t0 === 'number') ev.push(scanFightEvent(f, gi)); }));
  // time outside the ring (red screen edges, health lost in ticks): bands on the rings lane
  games.forEach((g, gi) => ((g.ringDamage && g.ringDamage.segments) || []).forEach(s => { if (s && typeof s.t0 === 'number') ev.push(ringOutEvent(s, gi)); }));
  // heals and ability uses of the recording player (scanner pcs_usage): small marks on the events lane; tacticals only
  // there (many per game), heals and ultimates also in the Events list
  games.forEach((g, gi) => {
    (g.heals || []).forEach(h => { if (h && typeof h.t === 'number') ev.push({t: h.t, k: 'heal', g: gi, title: HEALN[h.item] || t('Heal'), sub: h.done === false ? t('not finished') : ''}); });
    (g.abilities || []).forEach(a => {
      if (!a || typeof a.t !== 'number') return;
      const who = a.legend ? legendName(a.legend) : '';
      if (a.kind === 'ult') ev.push({t: a.t, k: 'ult', g: gi, title: t('Ultimate used'), sub: who});
      else if (a.kind === 'tactical') ev.push({t: a.t, k: 'tac', g: gi, title: t('Tactical used'), sub: who, laneOnly: true});
    });
    (g.ammoEvents || []).forEach(e => { const x = ammoEvent(e, gi); if (x) ev.push(x); });
    // ring console scans (feed line "... revealed the next ring on map"): did the player open the map? (scanner)
    (g.ringIntel || []).forEach(x => { if (x && typeof x.t === 'number') ev.push(...ringScanEvents(x, gi)); });
  });
  (d.marks || []).forEach(m => {
    if (m.kind === 'mark') ev.push({t: m.t, k: 'mark', title: t('Marked moment'), sub: t('hotkey pressed in game')});
    else if (m.kind === 'mute') ev.push({t: m.t, k: 'mute', title: m.muted ? t('{track} muted', {track: TRACKN[m.track] || m.track}) : t('{track} back on', {track: TRACKN[m.track] || m.track})});
  });
  ev.sort((a, b) => a.t - b.t);
  return ev;
}
/* a kill-feed line and our squad: 'us' (one of us knocked or killed), 'them' (one of us went down), or null
   (not our squad on either side, both sides ours = firing range / friendly, or a line the scan couldn't read) */
function feedSide(l) {
  const k = l.killer && l.killer.side === 'squad', v = l.victim && l.victim.side === 'squad';
  if (!l.event || k === v) return null;
  return k ? 'us' : 'them';
}
function squadWho(side, g) {       /* 'You' or the legend of the squad slot drawn in that colour, else null */
  const sq = (g && g.select && g.select.squad) || [];
  if (!side || side.hue == null) return null;
  let best = null, bd = 21;
  sq.forEach(q => { if (q.hue == null) return; const dh = Math.abs(side.hue - q.hue), dd = Math.min(dh, 360 - dh); if (dd < bd) { bd = dd; best = q; } });
  if (!best) return null;
  return best.self ? 'You' : best.legend ? legendName(best.legend) : null;
}
// a kill feed line in Events: who ('You', a legend, or null = one of us) and what happened
const FEED_KNOCKED = who => who === 'You' ? t('You knocked') : who ? t('{who} knocked', {who}) : t('We knocked');
const FEED_KILLED = who => who === 'You' ? t('You killed') : who ? t('{who} killed', {who}) : t('We killed');
const FEED_GOT_KNOCKED = who => who === 'You' ? t('You got knocked') : who ? t('{who} got knocked', {who}) : t('We got knocked');
const FEED_DIED = who => who === 'You' ? t('You died') : who ? t('{who} died', {who}) : t('We died');
function feedEvent(l, g) {
  const side = feedSide(l); if (!side) return null;
  const knock = l.event === 'knock';
  const who = squadWho(side === 'us' ? l.killer : l.victim, g);   // 'You', a legend or null (= we)
  const what = (side === 'us' ? (knock ? FEED_KNOCKED : FEED_KILLED) : (knock ? FEED_GOT_KNOCKED : FEED_DIED))(who);
  return {title: [what, l.weaponName, l.headshot ? 'headshot' : ''].filter(Boolean).join(' · '), lost: side === 'them'};
}
/* one respawn of the scan: the player himself ('You respawned') or a teammate, named by the card colour when it
   matches a squad slot of the legend select screen ('Wraith respawned'), else 'Teammate respawned' */
function respawnEvent(r, g, gi) {
  let who = 'You';
  if (r.who !== 'self') { who = squadWho({hue: r.hue}, g); if (!who || who === 'You') who = ''; }
  const away = typeof r.deadSince === 'number' && r.t > r.deadSince ? t('back after {time}', {time: fmtT(r.t - r.deadSince)}) : '';
  return {t: r.t, k: 'respawn', g: gi, title: who === 'You' ? t('You respawned') : who ? t('{who} respawned', {who}) : t('Teammate respawned'),
          sub: [away, r.how === 'dropship' ? t('dropship') : '', bannerText(r)].filter(Boolean).join(' · ')};
}
/* the banner's way back, read on the card's status line (scanner: bannerAt, banner, beaconAt, modeRespawn) */
function bannerText(r) {
  const at = x => typeof x === 'number' && typeof r.deadSince === 'number' && x >= r.deadSince ? ' ' + t('at +{time}', {time: fmtT(x - r.deadSince)}) : '';
  const parts = [];
  if (typeof r.bannerAt === 'number') parts.push((r.banner === 'crafted' ? t('banner crafted') : t('banner picked up')) + at(r.bannerAt));
  if (typeof r.beaconAt === 'number') parts.push(t('beacon') + at(r.beaconAt));
  else if (r.modeRespawn) parts.push(t('mode respawn'));
  return parts.join(' · ');
}
/* ammo and heals read from the HUD (scanner pcs_ammo): a fight that started with less than one magazine left in
   reserve, and the heal slot running empty after the player had heals */
function ammoEvent(e, gi) {
  if (!e || typeof e.t !== 'number') return null;
  if (e.kind === 'lowAmmoFight') return {t: e.t, k: 'lowammo', g: gi, title: t('Fight started low on ammo'),
    sub: [e.mag != null ? t('{mag} in the magazine', {mag: e.mag}) : '', e.reserve != null ? t('{reserve} in reserve', {reserve: e.reserve}) : ''].filter(Boolean).join(' · ')};
  if (e.kind === 'outOfHeals') return {t: e.t, k: 'noheals', g: gi, title: t('Out of heals'),
    sub: typeof e.end === 'number' && e.end > e.t ? t('for {time}', {time: fmtT(e.end - e.t)}) : t('none picked up after')};
  return null;
}
/* one fight of the scan (pcs_fights): won / lost / even by knocks and kills on each side, third party */
const FIGHT_WORD = {won: t('Fight won'), lost: t('Fight lost'), even: t('Fight even')};
const knocksText = n => n === 1 ? t('1 knock') : t('{n} knocks', {n}), killsText = n => n === 1 ? t('1 kill') : t('{n} kills', {n});
function scanFightEvent(f, gi) {
  const side = o => o ? [o.knocks ? knocksText(o.knocks) : '', o.kills ? killsText(o.kills) : ''].filter(Boolean).join(', ') || t('nothing') : '?';
  const sub = [t('us: {what}', {what: side(f.ours)}), t('them: {what}', {what: side(f.theirs)}), f.thirdParty ? (typeof f.thirdPartyAt === 'number' ? t('third party at {time}', {time: fmtT(f.thirdPartyAt)}) : t('third party')) : '',
               f.wiped ? t('squad wiped') : '', `${fmtT(f.t0)}–${fmtT(f.t1)}`].filter(Boolean).join(' · ');
  return {t: f.t0, t1: f.t1, k: 'scanfight', g: gi, lost: f.result === 'lost', result: f.result, third: !!f.thirdParty,
          title: FIGHT_WORD[f.result] || t('Fight'), sub};
}
function ringOutEvent(s, gi) {
  return {t: s.t0, t1: s.t1, k: 'ringout', g: gi, title: t('Outside the ring'),
          sub: [fmtT(Math.max(0, s.t1 - s.t0)), typeof s.damage === 'number' ? t('about {n} damage', {n: s.damage}) : ''].filter(Boolean).join(' · ')};
}
/* a ring console scan of the squad (scan games[].ringIntel: t, by self | mate, mapOpenAt, mapCheck): one 'Ring scanned'
   event, and a miss for the coach when the recording player did not open the full map within RING_MAP_OPEN_S of it
   (mapCheck 'notOpened'; dead or dying players are left alone). The window is 15 s since 5 Dec 2026 (coach, question
   96; scanner pcs_ring.MAP_OPEN_S, to be refined from pro VOD timings); scans made with the earlier 20 s say 'opened'
   for 15-20 s: judged again here from mapOpenAt. */
const RING_MAP_OPEN_S = 15;
function ringScanEvents(x, gi) {
  const self = x.by === 'self' && !x.spectatedYou;
  const by = self ? t('by you') : x.by ? t('by a teammate') : '';
  const opened = typeof x.mapOpenAt === 'number' ? Math.max(0, x.mapOpenAt - x.t) : null;
  const check = x.mapCheck === 'opened' && opened != null && opened > RING_MAP_OPEN_S ? 'notOpened' : x.mapCheck;
  const map = check === 'opened' ? t('map opened after {time}', {time: fmtT(opened || 0)}) :
    x.mapCheck === 'dead' ? t('you were dead') : x.mapCheck === 'died' ? t('you died just after') : '';
  const out = [{t: x.t, k: 'ringscan', g: gi, title: t('Ring scanned'), sub: [by, map].filter(Boolean).join(' · '), scan: x}];
  if (check === 'notOpened')
    out.push({t: x.t, k: 'ringmiss', g: gi, title: t('Ring scanned · map not opened'),
              sub: opened != null ? t('opened {time} later', {time: fmtT(opened)}) : t('not opened again in this game')});
  return out;
}
/* the callout check (pcs_recorder.ringcalls, /api/ringcalls): a ring / zone word said by the one who scanned, from
   the comms transcripts we may read (own; teammates' through the hub). Only a known "no" adds a miss. */
async function ringCalls(d) {
  if (!(d.games || []).some(g => (g.ringIntel || []).length)) return;
  let r; try { r = await api('/api/ringcalls?id=' + encodeURIComponent(d.id)); } catch (e) { return; }
  if (!RV || RV.d !== d || !r || !Array.isArray(r.games)) return;
  r.games.forEach(gg => (gg.calls || []).forEach(c => {
    const scan = RV.ev.find(e => e.k === 'ringscan' && e.g === gg.g && Math.abs(e.t - c.t) < 0.5);
    if (c.called === true && scan) scan.sub = [scan.sub, t('called out: “{text}”', {text: c.text || ''})].filter(Boolean).join(' · ');
    if (c.called === false)
      RV.ev.push({t: c.t, k: 'ringmiss', g: gg.g, title: t('Ring scanned · not called out'),
                  sub: c.by === 'self' ? t('no ring or zone word in your comms') : c.by === 'mate' ? t('no ring or zone word from your teammates') : t('no ring or zone word from the squad')});
  }));
  RV.ev.sort((a, b) => a.t - b.t);
  drawTimeline(); drawSide();
}
/* one knock of the recording player (scan field ownKnocks): 'You were knocked', and whether he got up */
function knockEvent(k, gi) {
  const long = typeof k.end === 'number' && k.end > k.t ? fmtT(k.end - k.t) : '';
  return {t: k.t, k: 'knock', g: gi, lost: true, title: t('You were knocked'),
          sub: k.outcome === 'revived' ? t('back up after {time}', {time: long || '0:00'}) : t('did not get up')};
}
function gameSpans(d) {
  return (d.games || []).map(g => {
    const tr = g.track || [];
    // tEndGame (scanner 1.10.9+): the last in-game HUD read = the game's end for this recording; older scans: guessed
    const end = g.tEndGame != null ? g.tEndGame :
      Math.max(g.tEnd || 0, tr.length ? tr[tr.length - 1][0] : 0, ...(g.ring || []).map(r => r.lastSeen || 0));
    return {from: g.tStart, to: end, map: g.map, mode: g.mode};
  });
}

let RV = null;   // review state
async function renderReview(id) {
  $('#main').innerHTML = '<div class="empty"><strong>' + t('Loading…') + '</strong></div>';
  let d;
  try { d = await api('/api/library/' + id); } catch (e) { $('#main').innerHTML = `<div class="empty"><strong>${t('Not found')}</strong>${esc(tx(e.message))}<br><br><a class="btn" href="#recordings">${t('Back')}</a></div>`; return; }
  if (page !== 'review' || pageArg !== id) return;
  const ev = buildEvents(d), spans = gameSpans(d);
  if (RV && RV.ro) RV.ro.disconnect();
  RV = {d, ev, spans, tab: d.games ? 'events' : 'events', dur: 0};
  $('#main').innerHTML = `
    <div class="pagehead"><div><h1>${esc(fmtDate(recTime(d)))}</h1><p class="row" style="gap:8px">${gameChips(d)} ${statusPill(d.status)} <span class="faint mono" title="${esc(d.path)}">${esc(d.name)}</span></p></div>
      <div class="toolbar"><a class="btn ghost" href="#recordings">${t('← Recordings')}</a>
        ${!d.scan ? '<button class="btn brand" id="rvScan">' + t('Scan this recording') + '</button>' : ''}
        <button class="btn" id="rvOpen">${t('Open file')}</button></div></div>
    <div class="review${theatreOn() ? ' theatre' : ''}">
      <div>
        <div class="player" id="player"><video id="vid" controls controlslist="nofullscreen" preload="metadata" src="/video/${d.id}?t=${encodeURIComponent(TOKEN)}"></video>
          <canvas class="ink" id="ink" hidden></canvas><div class="cnote" id="cnote" hidden></div>
          <div class="seen" id="seen" ${d.scan ? '' : 'hidden'}></div>
          <div class="err" id="vidErr" hidden><div><h2 id="vidErrT">${t('This recording can\'t play here')}</h2><p class="muted" id="vidErrP"></p><button class="btn brand" id="vidOpen">${t('Open file')}</button></div></div>
          <div class="pctl" id="pctl"><button type="button" class="pbtn" id="pTheatre"></button><button type="button" class="pbtn" id="pFull"></button></div></div>
        <div class="card gamebar" id="gameBar" hidden></div>
        <div class="card coachbar" id="coachBar" hidden></div>
        <div class="card" style="margin-top:12px;padding:12px 16px 14px">
          <div class="tl" id="tl"><div class="lanes">
            <div class="lane games" id="laneG"><span class="lane-label">${t('Games')}</span></div>
            <div class="lane" id="laneE"><span class="lane-label">${t('Start · jump · landing · rings')}</span></div>
            <div class="lane" id="laneF"><span class="lane-label">${t('Kill feed')}</span></div>
            ${opensOn(d) ? '<div class="lane opens" id="laneO"><span class="lane-label">' + t('Map · inventory open') + '</span></div>' : ''}
            ${shieldRuns(d).length ? '<div class="lane shield" id="laneH"><span class="lane-label">' + t('Your shield · health') + '</span></div>' : ''}
            <div class="lane sound" id="laneS"><span class="lane-label">${t('Sound')} · <span id="soundState">${t('analysing…')}</span></span></div>
            ${(d.marks || []).length ? '<div class="lane" id="laneM"><span class="lane-label">' + t('Your marks · muted sound') + '</span></div>' : ''}
            <div class="lane" id="laneN" hidden><span class="lane-label">${t('Coach notes')}</span></div>
            ${commsOf(d).length ? '<div class="lane" id="laneC"><span class="lane-label">' + t('Your comms (text)') + '</span></div>' : ''}
          </div><div class="head-line" id="playhead" style="left:0"></div><div class="hover-time" id="hoverT" hidden></div></div>
          <div class="row between" style="margin-top:8px">
            <div class="legend"><span><i style="background:#e6ad45"></i>${t('Game start')}</span><span><i style="background:#6aa0ff"></i>${t('Jump')}</span><span><i style="background:#5fd08f"></i>${t('Landing')}</span><span><i style="background:#c48bff"></i>${t('Ring')}</span><span><i style="background:var(--accent);border-radius:2px;width:4px"></i>${t('We knocked / killed')}</span><span><i style="background:#8a877f;border-radius:2px;width:4px"></i>${t('We went down')}</span><span><i class="respawn"></i>${t('Respawned')}</span><span><i style="background:#ffd60a"></i>${t('Highlight')}</span><span><i style="background:rgba(95,208,143,.45)"></i>${t('Fight won')}</span><span><i style="background:rgba(138,135,127,.5)"></i>${t('Fight lost')}</span><span><i style="background:rgba(224,98,58,.45)"></i>${t('Outside the ring')}</span><span><i style="background:#e6ad45;border-radius:2px"></i>${t('Loud game sound (likely fight)')}</span><span><i style="background:#6aa0ff"></i>${t('Loud call')}</span>${(d.games || []).some(g => (g.ringIntel || []).length) ? `<span><i class="ringscan"></i>${t('Ring scanned')}</span><span><i class="ringmiss"></i>${t('Ring scan missed')}</span>` : ''}</div>
            <div class="row"><select id="speed" style="width:auto;padding:4px 8px">${[0.25, 0.5, 1, 1.5, 2, 4].map(s => `<option value="${s}" ${s === 1 ? 'selected' : ''}>${s}×</option>`).join('')}</select>
              <button class="btn small" id="rvTheatre" title="${t('Video across the whole window (T)')}">${t('Theatre')}</button><button class="btn small" id="rvFull" title="${t('Full screen (F)')}">${t('Full screen')}</button></div>
          </div>
          <div id="mixer"></div>
          <div class="keys" style="margin-top:8px"><kbd>${t('Space')}</kbd> ${t('play/pause')} · <kbd>←</kbd><kbd>→</kbd> 5 s · <kbd>J</kbd><kbd>L</kbd> 10 s · <kbd>,</kbd><kbd>.</kbd> ${t('one frame')} · <kbd>[</kbd><kbd>]</kbd> ${t('previous/next event')} · <kbd>T</kbd> ${t('theatre')} · <kbd>F</kbd> ${t('full screen')} · <kbd>M</kbd> ${t('map')} · <kbd>U</kbd> ${t('mute')} · <kbd>V</kbd> ${t('scanner view on/off')} · <kbd>C</kbd> ${t('clip')} (<kbd>I</kbd> <kbd>O</kbd> ${t('start / end')})</div>
        </div>
      </div>
      <aside class="card side">
        <div class="tabs" id="rvTabs"><button data-t="events" class="on">${t('Events')}</button><button data-t="feed">${t('Kill feed ({n})', {n: (d.feed || []).length})}</button><button data-t="drop">${t('Drop')}</button>${d.scan ? `<button data-t="opens">${t('Map · ring')}</button>` : ''}<button data-t="notes" id="tabNotes" hidden>${t('Coach notes')}</button>${commsOf(d).length ? `<button data-t="comms">${t('Comms ({n})', {n: commsOf(d).length})}</button>` : ''}</div>
        <div class="scroll" id="rvBody"></div>
      </aside>
    </div>`;
  const v = $('#vid');
  $('#rvOpen').onclick = $('#vidOpen').onclick = () => api('/api/open', {what: 'file', id: d.id});
  const rs = $('#rvScan'); if (rs) rs.onclick = () => scan([d.id]);
  v.addEventListener('error', () => showVideoError(v, d.id));
  setupAudio(d, v);
  v.addEventListener('loadedmetadata', () => { RV.dur = v.duration; drawTimeline(); drawSound(); });
  try { if (localStorage.getItem('pcs-seen') === '0') $('#seen').hidden = true; } catch (x) {}
  v.addEventListener('timeupdate', onTime);
  $('#speed').onchange = e => v.playbackRate = +e.target.value;
  $$('#rvTabs button').forEach(b => b.onclick = () => { RV.tab = b.dataset.t; $$('#rvTabs button').forEach(x => x.classList.toggle('on', x === b)); drawSide(); });
  const tl = $('#tl');
  const tAt = e => { const r = $('#laneG').getBoundingClientRect(); return Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * dur(); };
  tl.addEventListener('mousemove', e => { const h = $('#hoverT'); h.hidden = false; h.textContent = fmtT(tAt(e)); h.style.left = (tAt(e) / dur() * 100) + '%'; });
  tl.addEventListener('mouseleave', () => $('#hoverT').hidden = true);
  tl.addEventListener('click', e => { const ds = e.target.dataset || {}, t = ds.seek ?? ds.t; seek(t != null ? +t : tAt(e)); });   // seek: a highlight's lead-in
  followList($('#rvBody'));
  drawTimeline(); drawSide();
  loadLevels(d.id);
  $('#rvFull').onclick = fullScreen;
  $('#rvTheatre').onclick = () => theatre(); theatre(theatreOn(), true);
  // the same two on the picture itself, bottom right (a mouse click lets go of the focus: Space plays again)
  $('#pTheatre').onclick = e => { theatre(); if (e.detail) e.currentTarget.blur(); };
  $('#pFull').onclick = e => { fullScreen(); if (e.detail) e.currentTarget.blur(); };
  playerButtons();
  setupInk(v);
  loadNotes(d.id);
  if (window.reviewExtras) reviewExtras(d, v);
  ringCalls(d);                                                         // ring scans: called out? (comms transcripts)                          // session bookmarks, review talk (review-extras.js)
  if (window.minimapSetup) minimapSetup(d, v);                          // Map panel: your path on the game's minimap (minimap.js)
  if (window.clipSetup) clipSetup(d, v);                                // Clip for Discord (clip.js)
}
async function showVideoError(v, id) {   /* say which: file missing, can't be read, damaged, or a format not supported */
  const code = v.error ? v.error.code : 0;
  let st = 0;
  try { st = (await fetch(`/video/${id}?t=${encodeURIComponent(TOKEN)}`, {method: 'HEAD'})).status; } catch (e) { st = -1; }
  let h = t('This recording can\'t play here'), p;
  if (st === 404) { h = t('File missing'); p = t('The recording isn\'t in its folder any more (moved, renamed or deleted).'); }
  else if (st !== 200 && st !== 206) { h = t('Can\'t read the file'); p = t('The file is there but couldn\'t be opened. It may still be in use: try again in a minute.'); }
  else if (code === 3) { h = t('File damaged'); p = t('The video stops playing partway: the file is damaged or cut short. Your usual video player may still play it.'); }
  else if (code === 4) { h = t('Video format not supported'); p = t('The built-in player can\'t play this format (often HEVC/H.265). Open it in your usual video player.'); }
  else if (code === 2) { h = t('Can\'t read the file'); p = t('Reading the file stopped. Try again, or open it in your usual video player.'); }
  else p = t('Open it in your usual video player instead.');
  if (!$('#vidErr')) return;
  $('#vidErrT').textContent = h; $('#vidErrP').textContent = p; $('#vidOpen').hidden = st === 404; $('#vidErr').hidden = false;
}
function fullScreen() {           /* the player box, not the bare video: the coach's drawings stay on top */
  const p = $('#player'); if (!p) return;
  document.fullscreenElement ? document.exitFullscreen() : p.requestFullscreen().catch(() => {});
}
/* the Theatre and Full screen buttons on the player (icons): their tooltip, label and icon follow the state */
const PICON = {
  theatre: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="2" y="6" width="20" height="12" rx="1.5"/></svg>',
  normal: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="7" width="14" height="10" rx="1.5"/></svg>',
  full: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5"/></svg>',
  exit: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 4v5H4M20 9h-5V4M15 20v-5h5M4 15h5v5"/></svg>'};
function playerButtons() {
  const set = (b, icon, label, pressed) => { if (!b) return; b.innerHTML = icon; b.title = label; b.setAttribute('aria-label', label); if (pressed != null) b.setAttribute('aria-pressed', pressed ? 'true' : 'false'); };
  const r = $('.review'), on = !!(r && r.classList.contains('theatre')), fs = !!document.fullscreenElement;
  set($('#pTheatre'), on ? PICON.normal : PICON.theatre, on ? t('Normal view (T)') : t('Theatre (T)'), on);
  set($('#pFull'), fs ? PICON.exit : PICON.full, fs ? t('Exit full screen (F)') : t('Full screen (F)'));
}
document.addEventListener('fullscreenchange', playerButtons);
/* theatre: the video across the whole window, the events / kill feed / drop panel below it (remembered) */
function theatreOn() { try { return localStorage.getItem('pcs-theatre') === '1'; } catch (x) { return false; } }
function theatre(on, quiet) {
  const r = $('.review'); if (!r) return;
  if (on == null) on = !r.classList.contains('theatre');
  r.classList.toggle('theatre', on);
  const b = $('#rvTheatre'); if (b) { b.classList.toggle('brand', on); b.textContent = on ? t('Normal view') : t('Theatre'); }
  playerButtons();
  if (quiet) return;
  try { localStorage.setItem('pcs-theatre', on ? '1' : '0'); } catch (x) {}
  fitInk(); drawSound();                    // the drawings follow the picture's new size at once
  requestAnimationFrame(() => { fitInk(); drawSound(); });
}
function dur() {
  if (RV.dur) return RV.dur;
  const last = Math.max(0, ...RV.ev.map(e => e.t), ...RV.spans.map(s => s.to || 0), ...(RV.d.firingRange || []).map(r => r[1] || 0));
  return last ? last * 1.05 : 600;
}
function seek(t) {
  const v = $('#vid'); if (!v || RV.ed) return;          // drawing a note: stay on its frame
  v.currentTime = Math.max(0, t - (seek.lead || 0)); onTime();
}
const USEK = ['heal', 'ult', 'tac'], AMMOK = ['lowammo', 'noheals'];
function drawTimeline() {
  if (!RV || !$('#laneG')) return;
  const D = dur(), pct = t => (t / D * 100).toFixed(3) + '%';
  const fr = RV.d.firingRange || [];
  $('#laneG').innerHTML = '<span class="lane-label">' + t('Games') + '</span>' +
    // Firing Range stretches (coach, 26 Nov 2026): a training ground, left out of the scan, never a game
    fr.map(([a, b]) => `<div class="segm range" data-t="${a}" style="left:${pct(a)};width:calc(${pct(Math.max(1, b - a))})" title="${esc(t('Firing Range'))} · ${fmtT(a)}–${fmtT(b)} · ${esc(t('Training ground: left out of the scan'))}">${esc(t('Firing Range'))}</div>`).join('') +
    (RV.spans.length || fr.length ? RV.spans.map(s =>
    `<div class="segm" data-t="${s.from}" style="left:${pct(s.from)};width:calc(${pct(Math.max(1, s.to - s.from))})" title="${esc(mapName(s.map))} · ${fmtT(s.from)}–${fmtT(s.to)}">${esc(mapName(s.map))}${s.mode ? ' · ' + esc(s.mode) : ''}</div>`).join('') :
    `<span class="faint" style="position:absolute;left:8px;top:4px;font-size:12px">${RV.d.scan ? t('No game found in this recording') : t('Not scanned yet: scan it to see games and events here')}</span>`) +
    // small ticks under the games where the "squads left" count went down (tooltip: the count)
    (RV.d.games || []).map(g => (g.squadsLeft || []).map(([at, n]) =>
      `<i class="sqt" data-t="${at}" style="left:${pct(at)}" title="${fmtT(at)} · ${n === 1 ? t('1 squad left') : t('{n} squads left', {n})}"></i>`).join('')).join('');
  $('#laneE').innerHTML = `<span class="lane-label">${[t('Start · jump · landing · rings'), RV.ev.some(e => USEK.includes(e.k)) ? t('heals · abilities') : '', RV.ev.some(e => AMMOK.includes(e.k)) ? t('ammo') : ''].filter(Boolean).join(' · ')}</span>` + RV.ev.filter(e => e.k === 'ringout').map(e =>
    `<div class="ringout" data-t="${e.t}" style="left:${pct(e.t)};width:${pct(Math.max(1, e.t1 - e.t))}" title="${fmtT(e.t)} · ${esc(e.title)} · ${esc(e.sub)}"></div>`).join('') +
    RV.ev.filter(e => !['feed', 'respawn', 'knock', 'mark', 'mute', 'fight', 'call', 'scanfight', 'ringout', 'ringscan', 'ringmiss'].includes(e.k)).map(e =>
    `<button class="mk ${e.k}${e.after ? ' after' : ''}" data-t="${e.t}" style="left:${pct(e.t)}" title="${fmtT(e.t)} · ${esc(e.title)}${e.sub ? ' · ' + esc(e.tip || e.sub) : ''}">${KIND[e.k][0]}</button>`).join('') +
    // ring console scans: a green tick with a round head; a miss (map not opened / not called out): orange, square head
    RV.ev.filter(e => e.k === 'ringscan' || e.k === 'ringmiss').map(e =>
    `<div class="tick ${e.k}" data-t="${e.t}" style="left:${pct(e.t)}" title="${fmtT(e.t)} · ${esc(e.title)}${e.sub ? ' · ' + esc(e.sub) : ''}"></div>`).join('');
  const lm = $('#laneM');
  if (lm) {
    const marks = RV.d.marks || [], spans = [], open = {};
    marks.filter(m => m.kind === 'mute').forEach(m => { if (m.muted) open[m.track] = m.t; else if (open[m.track] != null) { spans.push([m.track, open[m.track], m.t]); delete open[m.track]; } });
    Object.entries(open).forEach(([tr, t]) => spans.push([tr, t, D]));
    lm.innerHTML = '<span class="lane-label">' + t('Your marks · muted sound') + '</span>' +
      spans.map(([tr, a, b]) => `<div class="muted-span ${tr}" data-t="${a}" style="left:${pct(a)};width:${pct(b - a)}" title="${esc(t('{track} muted', {track: TRACKN[tr] || tr}))} ${fmtT(a)}–${fmtT(b)}"></div>`).join('') +
      marks.filter(m => m.kind === 'mark').map(m => `<button class="mk mark" data-t="${m.t}" style="left:${pct(m.t)}" title="${fmtT(m.t)} · ${t('marked moment')}">★</button>`).join('');
  }
  const resp = RV.ev.some(e => e.k === 'respawn'), kn = RV.ev.some(e => e.k === 'knock');
  const fts = RV.ev.filter(e => e.k === 'scanfight');
  $('#laneF').innerHTML = `<span class="lane-label">${[t('Kill feed · our squad'), fts.length ? t('fights') : '', kn ? t('your knocks') : '', resp ? t('respawns') : '', hlList(RV.d).length ? t('highlights') : ''].filter(Boolean).join(' · ')}</span>` +
    // fights under the ticks: a band per fight, coloured by its result, dashed edge when a third party came in
    fts.map(e => `<div class="sfight ${esc(e.result || 'even')}${e.third ? ' third' : ''}" data-t="${e.t}" style="left:${pct(e.t)};width:${pct(Math.max(1, e.t1 - e.t))}" title="${fmtT(e.t)} · ${esc(e.title)} · ${esc(e.sub)}"></div>`).join('') +
    RV.ev.filter(e => e.k === 'feed').map(e =>
    `<div class="tick${e.lost ? ' lost' : ''}" data-t="${e.t}" style="left:${pct(e.t)}" title="${fmtT(e.t)} · ${esc(e.title)}"></div>`).join('') +
    // respawns on top of the kill ticks: a lime tick with a round head, clickable like them
    RV.ev.filter(e => e.k === 'respawn').map(e =>
    `<div class="tick respawn" data-t="${e.t}" style="left:${pct(e.t)}" title="${fmtT(e.t)} · ${esc(e.title)}${e.sub ? ' · ' + esc(e.sub) : ''}"></div>`).join('') +
    // own knocks: a grey tick with a square head (grey = we went down, as on the feed ticks)
    RV.ev.filter(e => e.k === 'knock').map(e =>
    `<div class="tick knock" data-t="${e.t}" style="left:${pct(e.t)}" title="${fmtT(e.t)} · ${esc(e.title)} · ${esc(e.sub)}"></div>`).join('') +
    // highlights (pcs_highlights): a gold star at the start of each key play
    hlList(RV.d).map(h =>
    `<button class="mk hl" data-t="${h.t0}" data-seek="${hlSeekT(h)}" style="left:${pct(h.t0)}" title="${fmtT(h.t0)} · ${esc(hlTitle(h))} · ${esc(hlSub(h))} · ${esc(t('Click: watch from {n} s before', {n: HL_LEAD}))}">★</button>`).join('');
  const lo = $('#laneO');
  if (lo) lo.innerHTML = '<span class="lane-label">' + t('Map · inventory open') + '</span>' + (RV.d.games || []).map(g =>
    (g.mapOpens || []).map(([a, b, , src]) => `<div class="open map" data-t="${a}" style="left:${pct(a)};width:${pct(openDur(a, b))}" title="${fmtT(a)} · ${esc(t('Map opened'))} · ${esc(openFor(a, b, src))}"></div>`).join('') +
    (g.inventoryOpens || []).map(([a, b, , src]) => `<div class="open inv" data-t="${a}" style="left:${pct(a)};width:${pct(openDur(a, b))}" title="${fmtT(a)} · ${esc(t('Inventory opened'))} · ${esc(openFor(a, b, src))}"></div>`).join('')).join('');
  const lc = $('#laneC');
  if (lc) lc.innerHTML = '<span class="lane-label">' + t('Your comms (text)') + '</span>' + commsOf(RV.d).map(c =>
    `<div class="tick comms" data-t="${c.start}" style="left:${pct(c.start)};width:${pct(Math.max(0.6, c.end - c.start))}" title="${fmtT(c.start)} · ${esc(c.text)}"></div>`).join('');
  const ln = $('#laneN'), notes = (RV.notes && RV.notes.notes) || [];
  if (ln) {
    ln.hidden = !notes.length;
    ln.innerHTML = '<span class="lane-label">' + t('Coach notes') + '</span>' + notes.map(n =>
      `<button class="mk note" data-t="${n.t}" style="left:${pct(n.t)}" title="${fmtT(n.t)} · ${esc(noteTitle(n))}">C</button>`).join('');
  }
}
/* Map · ring (coach, 19 Dec 2026): a list of its own, apart from Events, the kill feed and the fights. Map and
   inventory opens (scan games[].mapOpens [[t0, t1]], inventoryOpens [[t0, t1, kind]], from every keyframe: one a second,
   so t0 = t1 is a flash seen on one keyframe), ring phases (games[].ring: countdown, closing start, closing end), the
   rings read on the map (ringCircles, tied to the map open they were read in), ring ends (ringEnds) and time outside
   the ring (ringDamage). Click = seek. Drawn once per change of tab or scan, never in a loop. */
function opensOn(d) { return (d.games || []).some(g => (g.mapOpens || []).length || (g.inventoryOpens || []).length); }
function readsText(n) { return !n ? '' : n === 1 ? t('1 read') : t('{n} reads', {n}); }
/* an open's length as the lane draws it and its title says it: first to last keyframe (0 = seen on one keyframe) */
function openDur(a, b) { return Math.max(0, b - a); }
/* src 'flash' = added by the map flash pass (tools/map_flash_pass.py, every frame): first to last frame seen */
function openFor(a, b, src) {
  if (src === 'flash') return t('a flash, {ms} ms', {ms: Math.max(17, Math.round(openDur(a, b) * 1000))});
  return openDur(a, b) < 0.5 ? t('a moment (one keyframe)') : t('for {time}', {time: fmtT(openDur(a, b))});
}
function opensList(g) {
  const L = [], opens = g.mapOpens || [];
  const inOpen = t0 => opens.find(([a, b]) => t0 >= a - 1 && t0 <= b + 1);
  opens.forEach(([a, b, , src]) => L.push({t: a, k: 'map', title: t('Map opened'), sub: openFor(a, b, src)}));
  (g.inventoryOpens || []).forEach(([a, b, , src]) => L.push({t: a, k: 'inv', title: t('Inventory opened'), sub: openFor(a, b, src)}));
  (g.ring || []).forEach(r => {
    const n = r.round ? ' ' + r.round : '';
    if (r.kind === 'wait') {
      const a = r.appearedAt ?? r.firstSeen;
      if (a != null) L.push({t: a, k: 'ring', title: t('Ring{n} countdown', {n}), sub: r.endsAt ? t('closes at {time}', {time: fmtT(r.endsAt)}) : ''});
      if (r.endsAt) L.push({t: r.endsAt, k: 'ringclose', title: t('Ring{n} starts closing', {n}), sub: r.endsAfterGame ? t('after your game ended') : ''});
    } else if (r.kind === 'closing') {
      if (r.endsAt) L.push({t: r.endsAt, k: 'ringclose', title: t('Ring{n} closed', {n}), sub: r.endsAfterGame ? t('after your game ended') : ''});
    }
  });
  const circ = (g.ringCircles || []).filter(c => c && typeof c.t === 'number');
  circ.forEach(c => {
    const what = [c.r != null ? t('current ring') : '', c.next ? t('next ring') : ''].filter(Boolean).join(' + ');
    const o = inOpen(c.t);
    L.push({t: c.t, k: 'ringread', title: t('Ring {n} read on the map', {n: c.stage ?? '?'}),
            sub: [what, readsText(c.reads), o ? t('map open at {time}', {time: fmtT(o[0])}) : ''].filter(Boolean).join(' · ')});
  });
  (g.ringEnds || []).forEach(e => {     // no time of its own: the first map read that showed it (as pcs_ring.ring_ends
    const k = e.renumberedFrom ?? e.ring;  // picks them: the next ring in round k, or the current circle in round k + 1's wait)
    const c = circ.filter(c => (c.stage === k && c.next) || (c.stage === k + 1 && c.r != null && c.phase === 'wait'))
                  .sort((x, y) => x.t - y.t)[0];
    if (!c) return;
    L.push({t: c.t, k: 'ringend', title: t('Ring {n} end found', {n: e.ring}), sub: [(e.from || []).map(f => f === 'next' ? t('next ring') : t('current ring')).join(' + '), readsText(e.reads)].filter(Boolean).join(' · ')});
  });
  ((g.ringDamage && g.ringDamage.segments) || []).forEach(s => { if (s && typeof s.t0 === 'number') L.push(Object.assign(ringOutEvent(s), {k: 'ringout'})); });
  return L.sort((x, y) => x.t - y.t);
}
const OPENCOL = {map: '#4aa3ff', inv: '#5fd0c8', ring: '#c48bff', ringclose: '#8f5ee0', ringread: '#b79cff', ringend: '#7ed957', ringout: '#e0623a'};
function opensHTML(d) {
  let html = '';
  (d.games || []).forEach((g, gi) => {
    const L = opensList(g); if (!L.length) return;
    const sp = RV.spans[gi];
    html += `<div class="gamehead">${t('Game {n} · {map}', {n: gi + 1, map: esc(mapName(sp ? sp.map : g.map))})}</div>` + L.map(e =>
      `<div class="ev" data-t="${e.t}"><time>${fmtT(e.t)}</time><i style="background:${OPENCOL[e.k]}"></i><span><b>${esc(e.title)}</b>${e.sub ? `<small>${esc(e.sub)}</small>` : ''}</span></div>`).join('');
  });
  if (html && !opensOn(d)) html = '<div class="feedopt faint">' + t('Map and inventory opens: scan again with this version') + '</div>' + html;
  return html || '<div class="empty">' + t('No map, inventory or ring data in this scan.') + '</div>';
}
/* The player's own comms transcript (made on this PC after the session, only with their yes; pcs_recorder/comms.py):
   one line per thing said on the mic, in recording time. Click a line = seek; the box filters the lines. */
function commsOf(d) { return (d && d.comms && d.comms.segments) || []; }
function drawComms(body) {
  const all = commsOf(RV.d), words = (RV.commsQ || '').toLowerCase().split(/\s+/).filter(Boolean);
  const rows = words.length ? all.filter(c => words.every(w => c.text.toLowerCase().includes(w))) : all;
  body.innerHTML = `<div class="commsbar"><input id="commsQ" type="search" placeholder="${t('Find in your comms')}" value="${esc(RV.commsQ || '')}"></div>` +
    (rows.length ? '<div class="comms">' + rows.map(c => `<div class="ev cline" data-t="${c.start}"><time>${fmtT(c.start)}</time><i style="background:#6aa0ff"></i><span>${esc(c.text)}</span></div>`).join('') + '</div>'
      : `<div class="empty">${all.length ? t('No line has these words.') : t('No comms text for this recording.')}</div>`) +
    '<div class="faint commsnote">' + t('Made on this PC from your own mic track. Words can be wrong.') + '</div>';
  const inp = $('#commsQ', body);
  inp.oninput = () => { RV.commsQ = inp.value; const at = inp.selectionStart; drawComms(body); const n = $('#commsQ', body); n.focus(); n.setSelectionRange(at, at); };
  $$('[data-t]', body).forEach(el => el.onclick = () => seek(+el.dataset.t));
  onTime(true);
}
function drawSide() {
  const body = $('#rvBody'); if (!body) return;
  const d = RV.d;
  if (RV.tab === 'notes') { drawNotes(body); onTime(true); return; }
  if (RV.tab === 'comms') { drawComms(body); return; }
  if (!d.scan) { body.innerHTML = '<div class="empty"><strong>' + t('Not scanned yet') + '</strong>' + t('Scan this recording to see its drop, landing, rings and kill feed.') + '</div>'; return; }
  if (RV.tab === 'events') {
    let html = hlHTML(d), g = -1;
    RV.ev.forEach((e, i) => {
      if (e.g != null && e.g !== g) { g = e.g; const sp = RV.spans[g]; html += `<div class="gamehead">${t('Game {n} · {map}', {n: g + 1, map: esc(mapName(sp.map))})}</div>`; }
      if (e.laneOnly) return;
      const col = e.lost ? '#8a877f' : {select: '#e6ad45', start: '#e6ad45', drop: '#e6ad45', jump: '#6aa0ff', land: '#5fd08f', ring: '#c48bff', ringclose: '#8f5ee0', feed: 'var(--accent)', respawn: 'var(--respawn)', mark: '#f1efea', mute: '#6d6a63', fight: '#e6ad45', call: '#6aa0ff', scanfight: e.result === 'won' ? '#5fd08f' : '#e6ad45', ringout: '#e0623a', heal: '#5fd0c8', ult: '#4aa3ff', tac: '#9db8d9', lowammo: '#e6ad45', noheals: '#e0623a', ringscan: '#7ed957', ringmiss: '#f08a3c'}[e.k];
      html += `<div class="ev${e.k === 'respawn' ? ' respawn' : ''}" data-i="${i}" data-t="${e.t}"><time>${fmtT(e.t)}</time><i style="background:${col}"></i><span><b>${esc(e.title)}</b>${e.sub ? `<small${e.tip ? ` title="${esc(e.tip)}"` : ''}>${esc(e.sub)}</small>` : ''}</span></div>`;
    });
    body.innerHTML = html || '<div class="empty">' + t('No events found.') + '</div>';
  } else if (RV.tab === 'feed') {
    const all = d.feed || [], only = RV.feedOnly !== false && !!d.feedSides;
    const f = only ? all.filter(l => feedSide(l)) : all;
    const head = !all.length ? '' : d.feedSides ? `<label class="feedopt"><input type="checkbox" id="feedOnly" ${only ? 'checked' : ''}> ${t('Only our squad')}</label>` :
      '<div class="feedopt faint">' + t('Kill feed sides not read in this scan') + '</div>';
    body.innerHTML = head + (f.length ? '<div class="feed">' + f.map(l => `<div class="ln" data-t="${l.t}"><time class="mono muted">${fmtT(l.t)}</time><img alt="${t('Kill feed line at {time}', {time: fmtT(l.t)})}" src="data:image/jpeg;base64,${l.jpg}"></div>`).join('') + '</div>' :
      `<div class="empty">${all.length ? t('No kill feed lines with your squad.') : t('No kill feed lines in this recording.')}</div>`);
    const fo = $('#feedOnly', body); if (fo) fo.onchange = () => { RV.feedOnly = fo.checked; drawSide(); };
  } else if (RV.tab === 'opens') {
    body.innerHTML = opensHTML(d);
  } else {
    body.innerHTML = (d.games || []).map((g, i) => dropHTML(g, i)).join('') || '<div class="empty">' + t('No drop map found.') + '</div>';
  }
  $$('[data-t]', body).forEach(el => el.onclick = () => seek(+(el.dataset.seek ?? el.dataset.t)));   // seek: a highlight's lead-in
  $$('[data-hlclip]', body).forEach(el => el.onclick = e => { e.stopPropagation(); hlClip(+el.dataset.hlclip); });
  onTime(true);
}
/* Highlights (scanner pcs_highlights, regrouped with this player's Settings): key plays of the recording player,
   best first. Each: kind, enemies taken down, the gaps between them, the score; "Clip it" opens the clip bar from
   HL_BEFORE s before the first takedown to HL_AFTER s after the last. */
const HL_BEFORE = 5, HL_AFTER = 3;
/* A click on a highlight (Events row or gold star) goes HL_LEAD s before it, so the play is seen building up
   (coach, 16 Dec 2026: the highlight's time is its first takedown, so the click landed after the action began).
   Never before the recording or the game's start (legend select / drop). Other events keep their own time. */
const HL_LEAD = 30;
function hlSeekT(h) {
  const g = ((RV && RV.d.games) || [])[h.g], start = g ? gameStart(g) : 0;
  const floor = Math.min(h.t0, Math.max(0, isFinite(start) ? start : 0));
  return Math.max(floor, h.t0 - HL_LEAD);
}
const HL_KIND = {multi: () => t('Multi-kill'), double: () => t('Quick double'), wipe: () => t('Squad wipe'), clutch: () => t('Clutch')};
function hlList(d) {
  const out = [];
  ((d && d.games) || []).forEach((g, gi) => (g.highlights || []).forEach(h => {
    if (h && typeof h.t0 === 'number' && typeof h.t1 === 'number') out.push(Object.assign({g: gi}, h));
  }));
  return out.sort((a, b) => (b.score || 0) - (a.score || 0) || a.t0 - b.t0);
}
function hlTitle(h) {
  const n = h.count || 0;
  return `${HL_KIND[h.kind] ? HL_KIND[h.kind]() : t('Highlight')} · ${n === 1 ? t('1 enemy') : t('{n} enemies', {n})}`;
}
function hlSub(h) {
  const tags = (h.tags || []).filter(k => k !== h.kind && HL_KIND[k]).map(k => HL_KIND[k]().toLowerCase());
  const list = (h.gaps || []).map(x => (+x).toFixed(1) + ' s').join(', ');
  const gaps = !list ? '' : h.gaps.length === 1 ? t('gap {list}', {list}) : t('gaps {list}', {list});
  return [gaps, ...tags, t('score {n}', {n: h.score})].filter(Boolean).join(' · ');
}
function hlHTML(d) {
  const L = hlList(d);
  if (!L.length) return '';
  const many = (d.games || []).length > 1;
  return `<div class="gamehead hlhead">${t('Highlights ({n})', {n: L.length})}</div>` + L.map((h, i) =>
    `<div class="ev hl" data-t="${h.t0}" data-seek="${hlSeekT(h)}" title="${esc(t('Click: watch from {n} s before', {n: HL_LEAD}))}"><time>${fmtT(h.t0)}</time><i class="hlstar">★</i><span><b>${esc(hlTitle(h))}</b><small>${many ? t('Game {n}', {n: h.g + 1}) + ' · ' : ''}${esc(hlSub(h))}</small></span>` +
    (window.clipOpenRange ? `<button class="btn small" data-hlclip="${i}" title="${t('Clip from {a} s before to {b} s after', {a: HL_BEFORE, b: HL_AFTER})}">${t('Clip it')}</button>` : '') + '</div>').join('');
}
function hlClip(i) {
  const h = hlList(RV && RV.d)[i];
  if (h && window.clipOpenRange) clipOpenRange(h.t0 - HL_BEFORE, h.t1 + HL_AFTER);
}
// EEC's drop for a game of this recording, when EEC's results were compared with it (EEC wins for display; ours stays)
function eecOf(d, gi) { return ((d && d.eecGames) || []).find(x => x.i === gi && x.eecDrop) || null; }
function eecDropHTML(g, i) {
  const e = eecOf(RV && RV.d, i);
  if (!e) return '';
  const diff = e.check === 'different';
  return `<div class="eecdrop" title="${esc(tx(e.why || ''))}">${t('EEC drop:')} <b>${esc(e.eecDrop)}</b>${diff ? ` <span class="pill warn" title="${t('Our scan says {poi} ({from}). EEC is shown; check it in the review.', {poi: esc(e.ourDrop), from: esc(e.ourFrom || 'scan')})}">${t('scan: {poi}', {poi: esc(e.ourDrop)})}</span>` : ''}</div>`;
}
function dropHTML(g, i) {
  const spots = (g.drop && g.drop.spots) || [];
  if (!spots.length) return `<div class="gamehead">${t('Game {n} · {map}', {n: i + 1, map: esc(mapName(g.map))})}</div>${eecDropHTML(g, i)}<div class="muted" style="padding:6px">${t('The drop map wasn\'t seen in this game.')}</div>`;
  const byPoi = {};
  spots.forEach(s => { const k = poiName(s.poi) || t('Open ground'); (byPoi[k] = byPoi[k] || {n: 0, ours: false, tip: s.poi ? poiTitle(s.poi) : k}).n++; if (s.kind === 'ours') byPoi[k].ours = true; });
  const rows = Object.entries(byPoi).sort((a, b) => b[1].ours - a[1].ours || b[1].n - a[1].n);
  const grid = [20, 40, 60, 80].map(p => `<line x1="${p}" y1="0" x2="${p}" y2="100"/><line x1="0" y1="${p}" x2="100" y2="${p}"/>`).join('');
  const dots = spots.slice().sort((a, b) => (a.kind === 'ours') - (b.kind === 'ours')).map(s =>
    `<circle cx="${s.x}" cy="${s.y}" r="${s.kind === 'ours' ? 2.6 : 1.7}" fill="${s.kind === 'ours' ? '#e5392d' : '#d9d6cf'}" stroke="#121211" stroke-width=".6"><title>${esc((s.poi && poiTitle(s.poi)) || t('Open ground'))}${s.kind === 'ours' ? ' (' + t('us') + ')' : ''}</title></circle>`).join('');
  return `<div class="gamehead">${t('Game {n} · {map} · {spots} squads', {n: i + 1, map: esc(mapName(g.map)), spots: spots.length})}</div>${eecDropHTML(g, i)}
    <svg class="dropmap" viewBox="0 0 100 100" role="img" aria-label="${t('Drop spots')}"><g stroke="#24231f" stroke-width=".3">${grid}</g>${dots}</svg>
    <div class="faint" style="font-size:12px;margin-top:4px">${t('Positions on the map as shown on the drop screen. Red = your squad.')}</div>
    <div class="pois">${rows.map(([k, v]) => `<div class="${v.ours ? 'ours' : ''}"><span${v.tip !== k ? ` title="${esc(v.tip)}"` : ''}>${esc(k)}${v.ours ? ' · ' + t('you') : ''}</span><span class="mono">${v.n > 1 ? t('{n} squads', {n: v.n}) : t('1 squad')}</span></div>`).join('')}</div>`;
}
/* scroll a list box so a row in it shows, never the page around it (the page moves only when the player scrolls).
   Only a real scroll box: one that shows something and holds more than it shows. */
function keepInBox(box, el) {
  if (box.clientHeight < 40 || box.scrollHeight <= box.clientHeight + 1) return;
  const b = box.getBoundingClientRect(), r = el.getBoundingClientRect();
  if (r.top < b.top) box.scrollTop -= b.top - r.top;
  else if (r.bottom > b.bottom) box.scrollTop += Math.min(r.bottom - b.bottom, r.top - b.top);
}
/* The Events list follows the video only while the player leaves it alone: scrolling it by hand (wheel, touch, the
   scrollbar, keys in the list) pauses the following for FOLLOW_PAUSE_MS (coach, 16 Dec 2026). */
const FOLLOW_PAUSE_MS = 10000;
function followList(box) {
  if (!box) return;
  const mine = () => { if (RV) RV.listScrolledAt = Date.now(); };
  box.addEventListener('wheel', mine, {passive: true});
  box.addEventListener('touchmove', mine, {passive: true});
  box.addEventListener('keydown', mine);
  box.addEventListener('pointerdown', e => { if (e.offsetX > box.clientWidth) mine(); });   // on the scrollbar
}
function listFollows() { return !RV || !RV.listScrolledAt || Date.now() - RV.listScrolledAt > FOLLOW_PAUSE_MS; }
function onTime(force) {
  const v = $('#vid'); if (!v || !RV) return;
  const t = v.currentTime;
  $('#playhead').style.left = (t / dur() * 100) + '%';
  drawGameBar(t);
  drawSeen(t);
  showNotesAt(t);
  const body = $('#rvBody'); if (!body) return;
  let best = null;
  $$('[data-t]', body).forEach(el => { if (+el.dataset.t <= t + 0.25) best = el; });
  if (best !== onTime.last || force === true) {
    $$('.now', body).forEach(el => el.classList.remove('now'));
    // follow the list inside its own box only: moving the row into view the usual way moved the whole page too
    // (coach, 15 Dec 2026: the page kept scrolling down by itself while a recording played, outside full screen)
    if (best) { best.classList.add('now'); if (!v.paused && listFollows()) keepInBox(body, best); }
    onTime.last = best;
  }
}
document.addEventListener('keydown', e => {
  if (page !== 'review') return;
  if (['INPUT', 'SELECT', 'TEXTAREA'].includes(document.activeElement.tagName)) return;
  const v = $('#vid'); if (!v) return;
  if (RV.ed) { if ((e.ctrlKey || e.metaKey) && (e.key === 'z' || e.key === 'Z')) { inkUndo(); e.preventDefault(); } return; }   // drawing a note: the video stays paused
  const k = e.key, step = d => { v.currentTime = Math.max(0, Math.min(v.duration || 1e9, v.currentTime + d)); };
  const times = RV.ev.filter(x => x.k !== 'feed').map(x => x.t);
  if (k === ' ' || k === 'k' || k === 'K') { v.paused ? v.play() : v.pause(); }
  else if (k === 'ArrowLeft') step(-5); else if (k === 'ArrowRight') step(5);
  else if (k === 'j' || k === 'J') step(-10); else if (k === 'l' || k === 'L') step(10);
  else if (k === ',') { v.pause(); step(-1 / 60); } else if (k === '.') { v.pause(); step(1 / 60); }
  else if (k === ']') { const n = times.find(t => t > v.currentTime + 0.3); if (n != null) seek(n); }
  else if (k === '[') { const p = times.filter(t => t < v.currentTime - 1).pop(); seek(p != null ? p : 0); }
  else if (k === 'f' || k === 'F') fullScreen();
  else if (k === 't' || k === 'T') theatre();
  else if (k === 'v' || k === 'V') { const o = $('#seen'); if (o && RV.d.scan) { o.hidden = !o.hidden; try { localStorage.setItem('pcs-seen', o.hidden ? '0' : '1'); } catch (x) {} } }
  else if ((k === 'm' || k === 'M') && window.minimapToggle) minimapToggle();
  else if (k === 'u' || k === 'U') { if (RV.aud) { const all = RV.aud.every(x => x.mute); RV.aud.forEach(x => x.mute = !all); applyMix(); drawMixer(); } else v.muted = !v.muted; }
  else return;
  e.preventDefault();
});

/* ------------------------------------------------------------------ what the scanner sees (overlay on the video) */
function drawSeen(at) {
  const o = $('#seen'); if (!o || o.hidden || !RV.d.games) return;
  const games = RV.d.games, spans = RV.spans;
  let gi = -1;
  spans.forEach((sp, i) => { if (at >= sp.from - 5 && at <= sp.to + 5) gi = i; });
  if (gi < 0) {
    const inRange = (RV.d.firingRange || []).some(([a, b]) => at >= a - 5 && at <= b + 5);
    o.innerHTML = inRange ? '<b>' + t('Firing Range') + '</b><span>' + t('Training ground: left out of the scan') + '</span>'
      : '<b>' + t('Lobby / menus') + '</b><span>' + t('No game on screen') + '</span>';
    return;
  }
  const g = games[gi], L = g.landing || {};
  // the scanner's reading for this second (at most 3 s old)
  let s = null;
  for (const row of g.seen || []) { if (row[0] <= at + 0.5) s = row; else break; }
  if (s && at - s[0] > 3) s = null;
  let phase = t('In game');
  if (L.exitAtExact != null && at < L.exitAtExact) phase = at < g.tStart ? t('Loading') : t('On the dropship');
  else if (L.landedAtExact != null && at < L.landedAtExact) phase = t('Dropping');
  if (s && s[2]) phase = t('Spectating (eliminated)');
  const rows = [`<b>${t('Game {n} · {map}', {n: gi + 1, map: esc(mapName(g.map))})}</b>`, `<span>${phase}</span>`];
  for (const r of g.ring || []) {
    const from = r.appearedAt ?? r.firstSeen;
    if (r.kind === 'wait' && at >= from && at <= r.endsAt) rows.push(`<span class="ring">${t('Ring{n} starts closing in {time}', {n: r.round ? ' ' + r.round : '', time: fmtT(r.endsAt - at)})}</span>`);
    if (r.kind === 'closing' && at >= r.firstSeen && at <= r.endsAt) rows.push(`<span class="ring">${t('Ring closing · ends in {time}', {time: fmtT(r.endsAt - at)})}</span>`);
  }
  const sq = squadsAt(g, at);
  if (sq != null) rows.push(`<span>${sq === 1 ? t('1 squad left') : t('{n} squads left', {n: sq})}</span>`);
  if (s && s[3] != null) {
    const kmh = s[6] != null ? Math.round(s[6] * 0.0254 * 3.6) : null;
    rows.push(`<span class="mono">x ${Math.round(s[3])} · y ${Math.round(s[4])} · z ${Math.round(s[5])}${kmh != null ? ` · ${kmh} km/h` : ''}</span>`);
  }
  const lv = RV.levels;
  if (lv) {
    if ((lv.fights || []).some(([a, b]) => at >= a && at <= b)) rows.push('<span class="hot">' + t('Loud game sound: likely a fight') + '</span>');
    if ((lv.calls || []).some(c => at >= c && at < c + 3)) rows.push('<span class="hot blue">' + t('Loud call on the mic') + '</span>');
  }
  const f = (RV.d.feed || []).filter(l => l.t <= at && at - l.t < 4).slice(-3);
  if (f.length) rows.push('<span class="feedimgs">' + f.map(l => `<img alt="${t('Kill feed line')}" src="data:image/jpeg;base64,${l.jpg}">`).join('') + '</span>');
  o.innerHTML = rows.join('');
}

/* ------------------------------------------------------------------ coach notes and drawings (team hub) */
const INK = ['#ff3b30', '#ffd60a', '#30d158', '#0a84ff', '#ffffff'];
const TOOLS = [['pen', t('Pen')], ['arrow', t('Arrow')], ['circle', t('Circle')], ['rect', t('Box')]];
const isCoachKey = () => !!(RV && RV.notes && RV.notes.me && RV.notes.me.role === 'coach');
const noteTitle = n => n.text ? n.text.split('\n')[0].slice(0, 80) : t('Drawing');

/* 2D replay range of a note (hub 0.6 replayFrom / replayTo, the hub's /replay/?note=<id>): game time = seconds after
   the jump of the game the note is in (the hub's rule: the last game started by then, 30 s of slack; jump as the hub
   imports it: landing exitAtExact, else exitAt). The coach sets it as seconds before / after the note's moment. */
function noteJump(at) {
  let g = null;
  ((RV && RV.d.games) || []).forEach(x => { if (typeof x.tStart === 'number' && x.tStart - 30 <= at) g = x; });
  const L = (g && g.landing) || {}, j = L.exitAtExact || L.exitAt;
  return typeof j === 'number' ? j : null;
}
function noteReplay(e) {      // fields to send: a range, null / null to clear one, or nothing
  const r = e.replay;
  if (r && r.on && e.jump != null) {
    const a = Math.max(-60, Math.round((e.t - r.before - e.jump) * 10) / 10), b = Math.round((e.t + r.after - e.jump) * 10) / 10;
    if (b > a) return {replayFrom: a, replayTo: Math.min(b, a + 1800)};
  }
  return r && r.had && e.jump != null ? {replayFrom: null, replayTo: null} : {};   // no jump here: the hub's range stays
}
async function loadNotes(id, player) {
  clearTimeout(loadNotes.h);
  let r;
  try { r = await api(`/api/library/${id}/notes` + (player ? '?player=' + encodeURIComponent(player) : '')); }
  catch (e) { r = {available: false, notes: []}; }
  if (!RV || RV.d.id !== id || page !== 'review') return;
  setNotes(r);
  if (r.offline) loadNotes.h = setTimeout(() => { if (!RV.ed) loadNotes(id, player); }, 60000);   // hub back: refresh
}
function setNotes(r) {
  const first = !RV.notes;
  RV.notes = r; RV.inkKey = null;
  const tab = $('#tabNotes'), n = (r.notes || []).length;
  if (tab) { tab.hidden = !(r.available && (n || isCoachKey())); tab.textContent = t('Coach notes ({n})', {n}); }
  if (first && n && tab && !tab.hidden) { RV.tab = 'notes'; $$('#rvTabs button').forEach(x => x.classList.toggle('on', x === tab)); }
  if (RV.tab === 'notes' && tab && tab.hidden) { RV.tab = 'events'; $$('#rvTabs button').forEach(x => x.classList.toggle('on', x.dataset.t === 'events')); }
  drawTimeline(); drawSide(); fitInk();
}
function drawNotes(body) {
  const r = RV.notes || {notes: []}, coach = isCoachKey(), notes = r.notes || [];
  let html = '';
  if (r.offline) html += `<div class="notice" style="margin:4px 0 10px">${t('Hub not reachable: notes saved earlier.')}</div>`;
  if (coach) {
    const pl = r.players || [];
    html += '<div class="nhead">' + (pl.length > 1 ? `<label class="row" style="gap:6px">${t('Player')} <select id="nPlayer" style="width:auto;padding:4px 8px">${pl.map(p => `<option ${p === r.player ? 'selected' : ''}>${esc(p)}</option>`).join('')}</select></label>` :
      (r.known ? `<span class="muted">${t('{player}\'s recording', {player: esc(r.player)})}</span>` : '')) +
      (r.known && !r.offline ? `<button class="btn small brand" id="nNew" ${RV.ed ? 'disabled' : ''}>${t('New note')}</button>` : '') + '</div>';
    if (!r.known && !r.offline) html += `<div class="notice" style="margin:4px 0 10px">${t('This recording isn\'t on the hub yet. Its scan must be sent to the hub first, from the app of the player who recorded it (same file name).')}</div>`;
  }
  html += notes.map(n => {
    const mine = !n.from, seen = n.seenBy ? Object.keys(n.seenBy) : null;
    const sub = [n.from ? t('From {player}\'s recording', {player: esc(n.from.player)}) : (n.scope === 'squad' ? t('Squad') : (coach ? t('This recording') : '')),
      n.drawings && n.drawings.length ? t('drawing') : '', `${Math.round(n.dur)} s`,
      n.replayFrom != null ? t('2D replay {from}–{to} after the jump', {from: fmtT(Math.max(0, n.replayFrom)), to: fmtT(Math.max(0, n.replayTo))}) : '',
      coach && seen ? (seen.length ? t('Seen by {names}', {names: esc(seen.join(', '))}) : t('Not seen yet')) : ''].filter(Boolean).join(' · ');
    return `<div class="ev note ${RV.ed && RV.ed.id === n.id ? 'editing' : ''}" data-t="${n.t}" data-id="${esc(n.id)}"><time>${fmtT(n.t)}</time><i style="background:${(n.drawings && n.drawings[0] && n.drawings[0].color) || '#ffd60a'}"></i>
      <span><b>${esc(n.text || t('Drawing'))}</b><small>${sub}</small>${coach && mine && !r.offline ? `<span class="row nacts"><button class="btn small" data-a="edit">${t('Edit')}</button><button class="btn small danger" data-a="del">${t('Delete')}</button></span>` : ''}${repliesHTML(n, r, coach)}</span></div>`;
  }).join('') || `<div class="empty">${coach ? t('No notes yet. Pause where you want one and press New note.') : t('No coach notes on this recording.')}</div>`;
  const focus = document.activeElement && document.activeElement.dataset && document.activeElement.dataset.reply;
  body.innerHTML = html;
  $$('.ev.note', body).forEach(el => el.onclick = e => {
    const n = notes.find(x => x.id === el.dataset.id), a = e.target.dataset && e.target.dataset.a;
    if (a === 'edit') return openEditor(n);
    if (a === 'del') return deleteNote(n);
    if (a === 'ack') return sendReply(n, {ack: true}, e.target);
    if (a === 'send') return sendReply(n, {text: $(`input[data-reply="${CSS.escape(n.id)}"]`, el).value}, e.target);
    if (a === 'unreply') return removeReply(n, e.target.dataset.rid, e.target);
    if (e.target.closest('.nreply')) return;            // typing a reply: the video stays where it is
    if (!RV.ed) seek(n.t);
    markSeen([n]);
  });
  $$('input[data-reply]', body).forEach(inp => {          // a draft survives redraws (hub refresh, new notes)
    inp.value = replyDrafts[inp.dataset.reply] || '';
    inp.oninput = () => { replyDrafts[inp.dataset.reply] = inp.value; };
    inp.onkeydown = e => { if (e.key === 'Enter') { e.preventDefault(); const b = inp.parentNode.querySelector('[data-a="send"]'); if (b) b.click(); } };
    if (focus && inp.dataset.reply === focus) inp.focus();
  });
  const nn = $('#nNew', body); if (nn) nn.onclick = () => openEditor(null);
  const np = $('#nPlayer', body); if (np) np.onchange = () => { closeEditor(); loadNotes(RV.d.id, np.value); };
}

/* replies under a note (hub with replies): "Got it" in one click, or a short text; the coach answers back.
   The list comes with the notes (cached for offline); sending needs the hub. */
const replyDrafts = {};
function repliesHTML(n, r, coach) {
  if (!Array.isArray(n.replies)) return '';                 // a hub from before replies
  const me = ((r.me && r.me.name) || '').toLowerCase();
  const mine = x => x.by.toLowerCase() === me;
  const list = n.replies.map(x => `<div class="nrep${x.role === 'coach' ? ' coach' : ''}"><b>${esc(mine(x) ? t('You') : x.by)}</b> ${x.kind === 'ack' ? '<span class="nack">' + t('Got it') + '</span>' : `<span class="ntext">${esc(x.text)}</span>`}
    <small>${esc(fmtWhen(x.at))}</small>${mine(x) && !r.offline ? ` <button class="nlink" data-a="unreply" data-rid="${esc(x.id)}" title="${t('Remove your reply')}">${t('Remove')}</button>` : ''}</div>`).join('');
  if (r.offline) return list ? `<div class="nreplies">${list}</div><small class="faint">${t('Replies need the team hub.')}</small>` : '';
  const acked = n.replies.some(x => x.kind === 'ack' && mine(x));
  return `${list ? `<div class="nreplies">${list}</div>` : ''}<div class="nreply">${coach || acked ? '' : '<button class="btn small brand" data-a="ack" title="' + t('Tell the coach you read it') + '">' + t('Got it') + '</button>'}<span class="nrow"><input type="text" data-reply="${esc(n.id)}" maxlength="500" placeholder="${coach ? t('Reply') : t('Reply to the coach')}" autocomplete="off"><button class="btn small" data-a="send">${t('Send')}</button></span></div>`;
}
function fmtWhen(iso) {
  const d = new Date(iso); if (isNaN(d)) return '';
  return d.toLocaleString(undefined, {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'});
}
async function sendReply(n, body, btn) {
  if (!body.ack && !(body.text || '').trim()) return toast(t('Write a reply first.'), true);
  if (btn) btn.disabled = true;
  try {
    if (!body.ack) replyDrafts[n.id] = '';
    setNotes(await api('/api/notes/reply', {id: RV.d.id, player: RV.notes.player, note_id: n.id, ...body}));
    toast(body.ack ? t('Sent: Got it.') : t('Reply sent.'));
  } catch (e) {
    if (!body.ack) replyDrafts[n.id] = body.text;
    toast(t('Reply not sent: {why}', {why: tx(e.message)}), true); if (btn) btn.disabled = false;
  }
}
async function removeReply(n, rid, btn) {
  if (btn) btn.disabled = true;
  try { setNotes(await api('/api/notes/unreply', {id: RV.d.id, player: RV.notes.player, note_id: n.id, reply_id: rid})); }
  catch (e) { toast(e.message, true); if (btn) btn.disabled = false; }
}

/* the drawing layer: a canvas exactly over the picture (the video keeps its shape inside its box) */
function setupInk(v) {
  const c = $('#ink');
  if (window.ResizeObserver) { RV.ro = new ResizeObserver(() => fitInk()); RV.ro.observe(v); }
  v.addEventListener('loadedmetadata', fitInk);
  c.addEventListener('pointerdown', e => {
    if (!RV.ed) return;
    c.setPointerCapture(e.pointerId);
    const p = inkPoint(e); RV.ed.cur = {kind: RV.ed.tool, color: RV.ed.color, pts: [p, p]};
    if (RV.ed.tool === 'pen') RV.ed.cur.pts = [p];
    paintInk();
  });
  c.addEventListener('pointermove', e => {
    const s = RV.ed && RV.ed.cur; if (!s) return;
    const p = inkPoint(e);
    if (s.kind === 'pen') { const q = s.pts[s.pts.length - 1]; if (Math.hypot(p[0] - q[0], p[1] - q[1]) > 0.002 && s.pts.length < 2000) s.pts.push(p); }
    else s.pts[1] = p;
    paintInk();
  });
  const end = () => {
    const s = RV.ed && RV.ed.cur; if (!s) return;
    RV.ed.cur = null;
    const [a, b] = [s.pts[0], s.pts[s.pts.length - 1]];
    if (s.pts.length > 1 && (s.kind === 'pen' || Math.hypot(b[0] - a[0], b[1] - a[1]) > 0.01) && RV.ed.drawings.length < 40) RV.ed.drawings.push(s);
    paintInk();
  };
  c.addEventListener('pointerup', end); c.addEventListener('pointercancel', end);
}
function inkPoint(e) {
  const r = $('#ink').getBoundingClientRect();
  const f = x => Math.round(Math.max(0, Math.min(1, x)) * 10000) / 10000;
  return [f((e.clientX - r.left) / r.width), f((e.clientY - r.top) / r.height)];
}
function fitInk() {
  const v = $('#vid'), c = $('#ink'); if (!v || !c || !RV) return;
  const vw = v.videoWidth, vh = v.videoHeight, bw = v.clientWidth, bh = v.clientHeight;
  const any = RV.ed || ((RV.notes && RV.notes.notes) || []).some(n => n.drawings && n.drawings.length);
  if (!vw || !vh || !bw || !bh || !any) { c.hidden = true; return; }
  const k = Math.min(bw / vw, bh / vh), w = vw * k, h = vh * k, dpr = window.devicePixelRatio || 1;
  Object.assign(c.style, {left: (v.offsetLeft + (bw - w) / 2) + 'px', top: (v.offsetTop + (bh - h) / 2) + 'px', width: w + 'px', height: h + 'px'});
  c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
  c.hidden = false; RV.inkKey = null;
  paintInk();
}
function activeNotes(t) {
  return ((RV.notes && RV.notes.notes) || []).filter(n => t >= n.t - 0.05 && t < n.t + n.dur);
}
function showNotesAt(at) {          /* on each timeupdate: repaints only when the set of notes on screen changes */
  if (!RV || RV.ed) return;
  const act = activeNotes(at), key = act.map(n => n.id + ':' + n.version).join(',');
  if (key === RV.inkKey) return;
  RV.inkKey = key;
  paintInk(act);
  const box = $('#cnote'), txt = act.filter(n => n.text);
  if (box) { box.hidden = !txt.length; box.innerHTML = txt.map(n => `<span><b>${t('Coach')}</b>${esc(n.text)}</span>`).join(''); }
  if (act.length && !$('#vid').paused) markSeen(act);
}
function paintInk(act) {
  const c = $('#ink'); if (!c || c.hidden) return;
  const g = c.getContext('2d'), W = c.width, H = c.height;
  g.clearRect(0, 0, W, H);
  const shapes = RV.ed ? RV.ed.drawings.concat(RV.ed.cur ? [RV.ed.cur] : []) :
    (act || activeNotes($('#vid').currentTime)).flatMap(n => n.drawings || []);
  drawShapes(g, W, H, shapes);
}
/* shapes in 0..1 frame coordinates on a canvas of W x H (coach notes, and Watch together in session.js) */
function drawShapes(g, W, H, shapes) {
  const lw = Math.max(2, W * 0.0035);
  g.lineWidth = lw; g.lineCap = g.lineJoin = 'round'; g.shadowColor = 'rgba(0,0,0,.7)'; g.shadowBlur = lw;
  shapes.forEach(s => {
    const P = s.pts.map(([x, y]) => [x * W, y * H]);
    g.strokeStyle = s.color; g.beginPath();
    if (s.kind === 'pen') { P.forEach(([x, y], i) => i ? g.lineTo(x, y) : g.moveTo(x, y)); if (P.length === 1) g.lineTo(P[0][0] + .1, P[0][1]); }
    else {
      const [[x1, y1], [x2, y2]] = [P[0], P[P.length - 1]];
      if (s.kind === 'rect') g.rect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
      else if (s.kind === 'circle') g.ellipse((x1 + x2) / 2, (y1 + y2) / 2, Math.abs(x2 - x1) / 2, Math.abs(y2 - y1) / 2, 0, 0, Math.PI * 2);
      else {
        const a = Math.atan2(y2 - y1, x2 - x1), hl = Math.max(lw * 4, Math.min(W * 0.03, Math.hypot(x2 - x1, y2 - y1) / 2));
        g.moveTo(x1, y1); g.lineTo(x2, y2);
        g.moveTo(x2 - hl * Math.cos(a - 0.45), y2 - hl * Math.sin(a - 0.45)); g.lineTo(x2, y2); g.lineTo(x2 - hl * Math.cos(a + 0.45), y2 - hl * Math.sin(a + 0.45));
      }
    }
    g.stroke();
  });
}
function markSeen(list) {
  if (isCoachKey() || !RV.notes || RV.notes.offline) return;
  RV.seenSent = RV.seenSent || new Set();
  const ids = list.filter(n => !n.seen && !RV.seenSent.has(n.id)).map(n => n.id);
  if (!ids.length) return;
  ids.forEach(i => RV.seenSent.add(i));
  api('/api/notes/seen', {id: RV.d.id, note_ids: ids}).catch(() => ids.forEach(i => RV.seenSent.delete(i)));
}

/* the coach's editor: pause, draw, write, save */
function openEditor(n) {
  const v = $('#vid'); if (!v) return;
  v.pause();
  if (n) v.currentTime = n.t;
  let last = {tool: 'pen', color: INK[0]};
  try { last = JSON.parse(localStorage.getItem('pcs-ink') || 'null') || last; } catch (x) {}
  RV.ed = {id: n ? n.id : null, version: n ? n.version : null, t: n ? n.t : Math.round(v.currentTime * 100) / 100,
           dur: n ? n.dur : 5, text: n ? n.text : '', scope: n ? n.scope : 'recording',
           drawings: n ? JSON.parse(JSON.stringify(n.drawings || [])) : [], tool: last.tool, color: last.color, cur: null};
  RV.ed.jump = noteJump(RV.ed.t);
  const had = n && n.replayFrom != null && RV.ed.jump != null;
  RV.ed.replay = {on: had, had: !!(n && n.replayFrom != null),
                  before: had ? Math.max(0, Math.round(RV.ed.t - RV.ed.jump - n.replayFrom)) : 10,
                  after: had ? Math.max(1, Math.round(n.replayTo + RV.ed.jump - RV.ed.t)) : 20};
  $('#player').classList.add('drawing');
  $('#cnote').hidden = true;
  drawEditor(); fitInk(); drawSide();
}
function closeEditor() {
  if (!RV || !RV.ed) return;
  RV.ed = null; RV.inkKey = null;
  const p = $('#player'); if (p) p.classList.remove('drawing');
  const bar = $('#coachBar'); if (bar) { bar.hidden = true; bar.innerHTML = ''; }
  fitInk(); drawSide(); onTime(true);
}
function inkUndo() { if (RV.ed) { RV.ed.drawings.pop(); paintInk(); } }
function drawEditor() {
  const bar = $('#coachBar'), e = RV.ed; if (!bar || !e) return;
  bar.hidden = false;
  bar.innerHTML = `<div class="row" style="gap:10px">
      <b class="edtitle">${e.id ? t('Edit note at {time}', {time: fmtT(e.t)}) : t('New note at {time}', {time: fmtT(e.t)})}</b>
      <div class="seg" id="edTool">${TOOLS.map(([k, l]) => `<button data-k="${k}" class="${e.tool === k ? 'on' : ''}">${l}</button>`).join('')}</div>
      <div class="swatches" id="edColor">${INK.map(c => `<button data-c="${c}" class="${e.color === c ? 'on' : ''}" style="background:${c}" aria-label="${t('Colour {c}', {c})}"></button>`).join('')}</div>
      <button class="btn small" id="edUndo">${t('Undo')}</button><button class="btn small" id="edClear">${t('Clear')}</button></div>
    <textarea id="edText" rows="2" maxlength="2000" placeholder="${t('Note for the player (optional with a drawing)')}">${esc(e.text)}</textarea>
    <div class="row" style="gap:10px">
      <div class="seg" id="edScope"><button data-s="recording" class="${e.scope === 'recording' ? 'on' : ''}">${t('This recording')}</button><button data-s="squad" class="${e.scope === 'squad' ? 'on' : ''}">${t('Squad')}</button></div>
      ${e.jump != null ? `<label class="row" style="gap:6px"><input type="checkbox" id="edRp" ${e.replay.on ? 'checked' : ''}> ${t('2D replay on the hub')}</label>
      <label class="row" style="gap:6px">${t('from')} <input type="number" id="edRpB" min="0" max="900" step="1" value="${e.replay.before}" ${e.replay.on ? '' : 'disabled'} style="width:64px;padding:5px 8px"> ${t('s before to')} <input type="number" id="edRpA" min="1" max="900" step="1" value="${e.replay.after}" ${e.replay.on ? '' : 'disabled'} style="width:64px;padding:5px 8px"> ${t('s after')}</label>` : ''}
      <label class="row" style="gap:6px">${t('Shows for')} <input type="number" id="edDur" min="1" max="120" step="1" value="${Math.round(e.dur)}" style="width:70px;padding:5px 8px"> s</label>
      <span style="flex:1"></span>
      <button class="btn small ghost" id="edCancel">${t('Cancel')}</button><button class="btn small brand" id="edSave">${t('Save')}</button></div>
    <small class="faint">${t('Draw on the picture.')} ${e.scope === 'squad' ? t('Squad: the text also shows on your players\' recordings of this game, at the same moment. Drawings stay on this recording.') : t('Only on this recording.')}</small>`;
  const remember = () => { try { localStorage.setItem('pcs-ink', JSON.stringify({tool: e.tool, color: e.color})); } catch (x) {} };
  $$('#edTool button', bar).forEach(b => b.onclick = () => { e.tool = b.dataset.k; remember(); drawEditor(); });
  $$('#edColor button', bar).forEach(b => b.onclick = () => { e.color = b.dataset.c; remember(); drawEditor(); });
  $$('#edScope button', bar).forEach(b => b.onclick = () => { e.scope = b.dataset.s; drawEditor(); });
  $('#edText', bar).oninput = x => e.text = x.target.value;
  $('#edDur', bar).oninput = x => e.dur = Math.max(1, Math.min(120, +x.target.value || 5));
  if ($('#edRp', bar)) {
    $('#edRp', bar).onchange = x => { e.replay.on = x.target.checked; drawEditor(); };
    $('#edRpB', bar).oninput = x => e.replay.before = Math.max(0, Math.min(900, Math.round(+x.target.value || 0)));
    $('#edRpA', bar).oninput = x => e.replay.after = Math.max(1, Math.min(900, Math.round(+x.target.value || 1)));
  }
  $('#edUndo', bar).onclick = inkUndo;
  $('#edClear', bar).onclick = () => { e.drawings = []; paintInk(); };
  $('#edCancel', bar).onclick = closeEditor;
  $('#edSave', bar).onclick = saveNote;
}
async function saveNote() {
  const e = RV.ed; if (!e) return;
  if (!e.text.trim() && !e.drawings.length) return toast(t('Write a note or draw something first.'), true);
  const btn = $('#edSave'); btn.disabled = true;
  try {
    const r = await api('/api/notes/save', {id: RV.d.id, player: RV.notes.player,
      note: {id: e.id, version: e.version, t: e.t, dur: e.dur, text: e.text.trim(), scope: e.scope, drawings: e.drawings.map(({kind, color, pts}) => ({kind, color, pts})), ...noteReplay(e)}});
    closeEditor(); setNotes(r); toast(t('Note saved. Your players see it in their review.'));
  } catch (x) { btn.disabled = false; toast(x.message, true); }
}
async function deleteNote(n) {
  if (!confirmBox(t('Delete this note? Players stop seeing it.'))) return;
  try { setNotes(await api('/api/notes/delete', {id: RV.d.id, player: RV.notes.player, note_id: n.id})); toast(t('Note deleted.')); }
  catch (x) { toast(x.message, true); }
}

/* ------------------------------------------------------------------ sound analysis (loudness per track) */
async function loadLevels(id) {
  const st = () => $('#soundState');
  let lv;
  try { lv = await api(`/api/library/${id}/levels`); } catch (e) { if (st()) st().textContent = t('not available'); return; }
  if (!RV || RV.d.id !== id) return;
  RV.levels = lv;
  if (st()) st().textContent = lv.tracks.map(x => tx(x.label)).join(' · ') + (lv.talk != null ? ' · ' + t('mic active {pct}% of the time', {pct: Math.round(lv.talk * 100)}) : '');
  (lv.fights || []).forEach(([a, b]) => RV.ev.push({t: a, k: 'fight', title: t('Loud game sound (likely a fight)'), sub: `${fmtT(a)}–${fmtT(b)}`}));
  (lv.calls || []).forEach(c => RV.ev.push({t: c, k: 'call', title: t('Loud call on the mic')}));
  RV.ev.sort((a, b) => a.t - b.t);
  drawSound(); drawSide();
}
/* The player's own shield and health over each game (scanner pcs_bars `shieldTimeline.self`: [t, tier, shield,
   health] kept when it changed, [t, 'knocked']): a thin strip, shield on top in the armour's colour (out of 125, the
   most a shield holds), health below (out of 100), dark red while knocked. A value holds until the next row, the
   player's death or the game's end. Drawn with the sound lane (same redraws: resize, theatre, video length known). */
const TIERC = {white: '#c6c4c8', blue: '#288cf0', purple: '#af2deb', red: '#e8343a', gold: '#e8c040'};
function shieldRuns(d) {
  const out = [];
  ((d && d.games) || []).forEach(g => {
    const rows = ((g.shieldTimeline || {}).self || []).filter(r => Array.isArray(r) && typeof r[0] === 'number');
    const end = typeof g.tEndGame === 'number' ? g.tEndGame : null, deaths = (g.ownDeaths || []).filter(x => typeof x === 'number');
    rows.forEach((r, i) => {
      let t1 = i + 1 < rows.length ? rows[i + 1][0] : (end != null ? end : r[0]);
      const dead = deaths.find(x => x > r[0] && x < t1); if (dead != null) t1 = dead;
      if (t1 > r[0]) out.push(r[1] === 'knocked' ? {t0: r[0], t1, knocked: true} : {t0: r[0], t1, tier: r[1], shield: +r[2] || 0, health: +r[3] || 0});
    });
  });
  return out;
}
function drawShield() {
  const lane = $('#laneH'); if (!lane || !RV) return;
  const runs = shieldRuns(RV.d), D = dur(), w = lane.clientWidth, h = lane.clientHeight;
  $$('canvas', lane).forEach(x => x.remove());
  if (!w || !h || !D) return;
  const cv = document.createElement('canvas'); cv.width = w * 2; cv.height = h * 2; cv.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;pointer-events:none';
  const c = cv.getContext('2d'), H = cv.height, half = H / 2, X = s => s / D * cv.width;
  runs.forEach(r => {
    const x0 = X(r.t0), wd = Math.max(1, X(r.t1) - x0);
    if (r.knocked) { c.fillStyle = 'rgba(170,40,40,.75)'; c.fillRect(x0, 0, wd, H); return; }
    const s = Math.min(1, r.shield / 125) * (half - 1), hp = Math.min(1, r.health / 100) * (half - 1);
    c.fillStyle = TIERC[r.tier] || '#8a877f'; c.fillRect(x0, half - 1 - s, wd, s);
    c.fillStyle = 'rgba(232,227,218,.85)'; c.fillRect(x0, H - hp, wd, hp);
  });
  lane.appendChild(cv);
  lane.onmousemove = e => {            // tooltip: the value at the pointer
    const b = lane.getBoundingClientRect(), at = Math.max(0, Math.min(1, (e.clientX - b.left) / b.width)) * D;
    const r = runs.find(x => x.t0 <= at && at < x.t1);
    lane.title = !r ? '' : r.knocked ? `${fmtT(at)} · ${t('knocked')}` :
      `${fmtT(at)} · ${t('shield {shield} ({tier}) · health {health}', {shield: r.shield, tier: ({white: t('white'), blue: t('blue'), purple: t('purple'), red: t('red'), gold: t('gold')})[r.tier] || '?', health: r.health})}`;
  };
}
function drawSound() {
  drawShield();
  const lane = $('#laneS'), lv = RV && RV.levels; if (!lane || !lv) return;
  const D = dur(), w = lane.clientWidth, h = lane.clientHeight;
  $$('canvas, .fight, .mk.call', lane).forEach(x => x.remove());
  const cv = document.createElement('canvas'); cv.width = w * 2; cv.height = h * 2; cv.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;pointer-events:none';
  const c = cv.getContext('2d'), colors = {game: 'rgba(230,173,69,.55)', discord: 'rgba(196,139,255,.5)', mic: 'rgba(106,160,255,.6)'};
  lv.tracks.forEach((tr, i) => {
    c.fillStyle = colors[tr.key] || 'rgba(200,200,200,.4)'; c.beginPath(); c.moveTo(0, cv.height);
    const n = tr.level.length;
    for (let x = 0; x < cv.width; x++) {
      const t = x / cv.width * D, j = Math.min(n - 1, Math.floor(t / lv.step));
      const v = j >= 0 ? tr.level[j] / 255 : 0;
      c.lineTo(x, cv.height - v * cv.height * 0.95);
    }
    c.lineTo(cv.width, cv.height); c.closePath(); c.fill();
  });
  lane.appendChild(cv);
  const pct = t => (t / D * 100).toFixed(3) + '%';
  lane.insertAdjacentHTML('beforeend', (lv.fights || []).map(([a, b]) => `<div class="fight" data-t="${a}" style="left:${pct(a)};width:${pct(b - a)}" title="${fmtT(a)}–${fmtT(b)} · ${t('loud game sound, likely a fight')}"></div>`).join('') +
    (lv.calls || []).map(c2 => `<button class="mk call" data-t="${c2}" style="left:${pct(c2)}" title="${fmtT(c2)} · ${t('loud call')}">!</button>`).join(''));
}
window.addEventListener('resize', () => { if (page === 'review') drawSound(); });

/* ------------------------------------------------------------------ separate sound tracks in review */
function setupAudio(d, v) {
  clearInterval(setupAudio.h); RV.aud = null;
  const tracks = d.audio || [], team = d.teamAudio || [];
  const own = tracks.length >= 2;                      // one track: the video plays it itself
  if (!own && !team.length) return;
  if (own) v.muted = true;
  // teammates' mic tracks (downloaded from the hub when the player agreed): their time = this video's time + off,
  // played only inside the part of the recording that game covers (start..end)
  const url = x => x.team ? `/teamtrack/${d.id}/${x.t.id}?t=${encodeURIComponent(TOKEN)}` : `/audio/${d.id}/${x.t.n}?t=${encodeURIComponent(TOKEN)}`;
  // each track is its own file, cut from the recording in the background: until it is ready the server answers
  // 503 and the mixer says "Preparing…"; the track joins at the video's position as soon as it is there
  const aud = RV.aud = (own ? tracks.map(t => ({t, team: false})) : []).concat(team.map(x => ({t: {...x, label: t('{player} mic', {player: x.player}), key: 'team'}, team: true})))
    .map(x => ({...x, a: null, vol: 1, mute: false, prep: false, err: false}));
  const live = () => page === 'review' && RV && RV.aud === aud;
  const at = x => {                 // where a track should be for the video's moment, or null (outside its games)
    if (!x.team) return v.currentTime;
    const t = v.currentTime;
    const p = (x.t.parts || []).find(p => (p.start == null || t >= p.start) && (p.end == null || t < p.end));
    return p && t + p.off >= 0 ? t + p.off : null;
  };
  const all = f => aud.forEach(x => { if (x.a) try { f(x.a, x); } catch (e) {} });
  const sync = (a, x) => {          // to the video's time, speed and play state (a no-op until the track has data)
    if (!live() || a.readyState < 1) return;
    try {
      const p = at(x);
      if (p === null) { if (!a.paused) a.pause(); return; }
      if (Math.abs(a.currentTime - p) > 0.2) a.currentTime = p;
      a.playbackRate = v.playbackRate;
      if (v.paused) a.pause(); else if (a.paused) a.play().catch(() => {});
    } catch (e) {}
  };
  const attach = x => {
    const a = new Audio(); x.a = a; x.prep = false;
    a.preload = 'auto'; a.volume = x.vol; a.muted = x.mute;
    a.addEventListener('error', () => { x.err = true; drawMixer(); });
    // a time set before the track's data arrived is ignored: set it again once it can be used
    ['loadedmetadata', 'canplay'].forEach(n => a.addEventListener(n, () => sync(a, x)));
    a.src = url(x);
    drawMixer();
  };
  const check = async x => {
    if (!live()) return;
    let st = 0;
    try { st = (await fetch(url(x), {method: 'HEAD'})).status; } catch (e) { st = -1; }
    if (!live()) return;
    if (st === 200 || st === 206) return attach(x);
    if (st === 503 || st === -1) { if (!x.prep) { x.prep = true; drawMixer(); } setTimeout(() => check(x), 3000); return; }
    x.err = true; x.prep = false; drawMixer();
  };
  aud.forEach(check);
  v.addEventListener('play', () => all((a, x) => { const p = at(x); if (p === null) return; a.currentTime = p; a.playbackRate = v.playbackRate; a.play().catch(() => {}); }));
  v.addEventListener('pause', () => all(a => a.pause()));
  v.addEventListener('seeking', () => all((a, x) => { const p = at(x); if (p !== null) a.currentTime = p; }));
  v.addEventListener('ratechange', () => all(a => a.playbackRate = v.playbackRate));
  if (own) v.addEventListener('volumechange', () => { if (!v.muted) v.muted = true; });   // sound comes from the tracks
  setupAudio.h = setInterval(() => {
    if (!live()) { clearInterval(setupAudio.h); all(a => { a.pause(); a.removeAttribute('src'); a.load(); }); return; }
    all((a, x) => { if (!v.paused || !a.paused) sync(a, x); });
  }, 500);
  applyMix(); drawMixer();
}
function applyMix() { (RV.aud || []).forEach(x => { if (x.a) { x.a.volume = x.vol; x.a.muted = x.mute; } }); }
function drawMixer() {
  const m = $('#mixer'); if (!m || !RV.aud) return;
  m.innerHTML = '<div class="mixer">' + RV.aud.map((x, i) => `<div class="trk ${x.mute ? 'off' : ''}">
      <button class="btn small ${x.mute ? '' : 'brand'}" data-i="${i}" data-a="mute" title="${t('Mute / unmute')}">${esc(tx(x.t.label))}</button>
      <input type="range" min="0" max="1" step="0.05" value="${x.vol}" data-i="${i}" aria-label="${t('{track} volume', {track: esc(tx(x.t.label))})}">
      ${x.err ? '<span class="pill bad">' + t('not available') + '</span>' : x.prep ? `<span class="pill warn" title="${t('Being copied out of the recording. It starts by itself when ready.')}">${x.t.key === 'game' ? t('Preparing game sound…') : t('Preparing {track}…', {track: esc(tx(x.t.label))})}</span>` : ''}</div>`).join('') + '</div>';
  $$('[data-a=mute]', m).forEach(b => b.onclick = () => { const x = RV.aud[+b.dataset.i]; x.mute = !x.mute; applyMix(); drawMixer(); });
  $$('input[type=range]', m).forEach(r => r.oninput = () => { RV.aud[+r.dataset.i].vol = +r.value; applyMix(); });
}

/* ------------------------------------------------------------------ hotkey fields */
function hotkeyText(v) { return v ? v.split('+').map(p => p.length <= 2 || /^f\d/.test(p) ? p.toUpperCase() : p[0].toUpperCase() + p.slice(1)).join(' + ') : t('none'); }
function hotkeyField(id, value, label) {
  return `<label class="field"><span>${esc(label)}</span><input class="hk" id="${id}" type="text" readonly data-v="${esc(value)}" value="${esc(hotkeyText(value))}">
    <small>${t('Click, then press the key(s): e.g. F5, Shift+F8, Ctrl+Alt+M. Backspace = none.')}</small></label>`;
}
function wireHotkeys() {
  $$('input.hk').forEach(inp => {
    inp.onfocus = () => { inp.value = t('Press keys…'); };
    inp.onblur = () => { inp.value = hotkeyText(inp.dataset.v); };
    inp.onkeydown = e => {
      e.preventDefault();
      if (e.key === 'Backspace' || e.key === 'Delete') { inp.dataset.v = ''; inp.blur(); return; }
      const SPECIAL = {Pause: 'pause', ScrollLock: 'scrolllock', Insert: 'insert', Home: 'home', End: 'end', PageUp: 'pageup',
        PageDown: 'pagedown', NumpadAdd: 'numadd', NumpadSubtract: 'numsub', NumpadMultiply: 'nummul', NumpadDivide: 'numdiv', NumpadDecimal: 'numdot'};
      let key = '', alone = false;
      if (/^Digit\d$/.test(e.code)) key = e.code.slice(5);
      else if (/^Key[A-Z]$/.test(e.code)) key = e.code.slice(3).toLowerCase();
      else if (/^F\d{1,2}$/.test(e.code)) { key = e.code.toLowerCase(); alone = true; }
      else if (/^Numpad\d$/.test(e.code)) { key = 'num' + e.code.slice(6); alone = true; }
      else if (SPECIAL[e.code]) { key = SPECIAL[e.code]; alone = true; }
      if (!key) return;                                  // a modifier on its own: wait for the key
      if (!alone && !(e.ctrlKey || e.altKey || e.metaKey)) {
        toast(t('Letters and numbers need Ctrl, Alt or Win. F-keys, numpad, Pause, Insert, Home, End, Page Up/Down work alone.'), true); return;
      }
      inp.dataset.v = [e.ctrlKey && 'ctrl', e.altKey && 'alt', e.shiftKey && 'shift', e.metaKey && 'win', key].filter(Boolean).join('+');
      inp.blur();
    };
  });
}

/* ------------------------------------------------------------------ settings */
function renderSettings() {
  if (!S) { $('#main').innerHTML = '<div class="empty"><strong>' + t('Starting…') + '</strong></div>'; setTimeout(() => page === 'settings' && renderSettings(), 500); return; }
  const r = S.recorder, s = r ? r.settings : {};
  $('#main').innerHTML = `
    <div class="pagehead"><div><h1>${t('Settings')}</h1><p>${t('Saved on this PC when you press Save changes. The Auto-record switch applies right away.')}</p></div>
      <div class="row"><span class="dirty" id="dirty" hidden>${t('Unsaved changes')}</span><button class="btn brand" id="save">${t('Save changes')}</button></div></div>
    <section class="card section"><h2>${t('You')}</h2>
      <div class="form">
        <label class="field"><span>${t('EEC name')}</span><input id="f-player" type="text" value="${esc(S.player)}" placeholder="${t('Your in-game name')}"><small>${t('Labels your scans for the coach.')}</small></label>
        <label class="field"><span>${t('Language')}</span><select id="lang-select">${langOptions()}</select><small>${t('Game words (legends, weapons, maps, ring, knock...) stay in English.')}</small></label>
        <label class="field"><span>${t('Role')}</span><select id="f-role">${['', 'IGL', 'Fragger', 'Anchor', 'Support', 'Sub', 'Coach'].map(x => `<option ${x === S.role ? 'selected' : ''}>${x}</option>`).join('')}</select>
          <small>${S.coach ? t('Coach tools are on: import any recording or VOD, and more to come.') : t('Coach needs the coach\'s hub key.')}</small></label>
        ${hubSet() ? `<label class="field"><span>${t('Results')}</span><div class="row"><span class="pill good">${t('Team hub')}</span></div><small>${t('Your results go to the team hub.')}</small></label>` : `<label class="field"><span>${t('Results')}</span><div class="row"><span class="pill warn">${t('No team hub yet')}</span></div><small>${t('Your results stay on this PC until you join your team\'s hub (Team hub below).')}</small></label>`}
        ${S.iconsFromHub ? `<label class="field"><span>${t('Weapon icons')}</span><div class="row"><span class="pill ${S.icons ? 'good' : ''}">${S.icons ? t('Loaded') : t('Not loaded yet')}</span></div><small>${S.icons ? t('From the team hub, {date}. No team link needed.', {date: new Date(S.icons * 1000).toLocaleDateString()}) : t('From the team hub. No team link needed.')}</small></label>` : `<label class="field wide"><span>${t('Team link')}</span><input id="f-team_link" type="text" value="${esc(S.teamLink || '')}" placeholder="${t('Paste the Google Drive link from your coach')}">
          <small>${t('Lets the scan name the weapons in the kill feed. Not needed once the team hub has the weapon icons.')} ${S.icons ? t('Weapon icons: loaded {date}.', {date: new Date(S.icons * 1000).toLocaleDateString()}) : t('Weapon icons: not loaded yet.')} ${t('Keep this link inside the team.')}</small></label>`}
      </div></section>
    ${r ? `
    <section class="card section"><h2>${t('Team hub')}</h2>
      <div class="form">
        <label class="field wide"><span>${t('Hub address')}</span><input id="f-hub_url" type="url" value="${esc(s.hub_url)}" placeholder="http://pcs-hub:8420"><small>${t('From your coach. Your results go here. Empty = results stay on this PC.')}</small></label>
          ${S.hub && S.hub.movedFrom ? `<div class="field wide hubfield" id="hub-moved"><small>${t('The app changed this address by itself. Before: {url}', {url: esc(S.hub.movedFrom)})} <button type="button" class="btn small ghost" id="hub-back">${t('Use the old address again')}</button></small></div>` : ''}
          ${S.hub && S.hub.heldFor ? `<div class="field wide hubfield" id="hub-held"><small>${t("The hub's new address is {url}. This PC keeps the old one, because the hub backup copy works only there. When the old address is switched off, the copy stops too. If you change over now, this PC makes no new copies, unless the hub runs on it. Copies already made stay.", {url: esc(S.hub.heldFor)})} <button type="button" class="btn small ghost" id="hub-change">${t('Change over anyway')}</button></small></div>` : ''}
        <div class="field wide hubfield"><span>${t('Key')}</span><div id="hubKey"></div><small>${t('Your own key, or the sign-in or invite link your coach sent. Don\'t share it.')}</small></div>
      </div>
      ${switchHTML('f-server_scan', !!s.server_scan, t('Scan on the team server'), t('After a session your PC first checks which modes you played (about a minute per 40 minutes of recording). Only recordings of scrim and ranked games go to the team server (Firing Range time in them is fine), as a light copy it scans: about 0.7 GB an hour (one picture a second and the game sound, no voice). Anything else (pubs, Wildcard, a game it can\'t name) is scanned on your PC, as is everything when the server is off or busy.'))}
      ${switchHTML('f-crash_reports', s.crash_reports !== false, t('Send crash reports to the team hub'), t('When recording, OBS or a scan fails: the error, app and Windows version, graphics card and the end of the app log, for your coach only. Keys, passwords, e-mails and your Windows name are removed. Only when you are on the hub.'))}
      ${S.hubBackup ? hubBackupHTML(S.hubBackup) : ''}
    </section>
    <section class="card section"><h2>${t('Start-up')}</h2>
      ${switchHTML('f-start_with_windows', s.start_with_windows, t('Start with Windows'), t('PCS Scanner waits in the tray (bottom right) from the moment you log in. Recommended: you never have to think about it.'))}
      ${switchHTML('f-enabled', r.enabled, t('Auto-record'), t('Records the Apex window while the game runs, then offers to scan the session. Your mic and voice app are recorded only if you switch them on below, after your team agreed.'))}
    </section>
    <section class="card section"><h2>${t('Recordings')}</h2>
      <div class="form">
        <label class="field wide"><span>${t('Folder')}</span><input id="f-folder" type="text" value="${esc(s.folder)}"><small>${t('Only recordings made by PCS Scanner in this folder are ever deleted.')}</small></label>
        <label class="field"><span>${t('Keep recordings for (days)')}</span><input id="f-keep_days" type="number" min="1" max="90" value="${s.keep_days}"><small>${t('1 to 90 days.')}</small></label>
        <label class="field"><span>${t('Recordings with no game: delete after (hours)')}</span><input id="f-nogame_keep_h" type="number" min="0" max="720" value="${s.nogame_keep_h ?? 24}">
          <small>${t('Only when the scan is sure nothing was played (no game, not one kill-feed line). 0 = right after the scan. They also go first when space is needed.')}</small></label>
        <label class="field"><span>${t('Don\'t keep sessions shorter than (minutes)')}</span><input id="f-min_record_min" type="number" min="0" max="30" value="${s.min_record_min ?? 5}"><small>${t('0 = keep all. After an Apex crash and restart, both parts are joined.')}</small></label>
        <label class="field"><span>${t('Maximum folder size (GB)')}</span><input id="f-max_gb" type="number" min="20" value="${s.max_gb}"><small>${t('Oldest recordings go first. At least 20 GB.')}</small></label>
        <label class="field wide"><span>${t('Quality:')} <b id="q-val" class="unit">${s.bitrate_mbps} Mb/s</b> · <span id="q-hint" class="unit"></span></span><input id="f-bitrate_mbps" type="range" min="8" max="60" step="1" value="${s.bitrate_mbps}">
          <small>${t('8 Mb/s is the lowest that keeps the HUD readable for the scanner (Twitch streams are 8–10).')} ${bitrateTip(r)}</small></label>
        <label class="field"><span>${t('Capture')}</span><select id="f-capture">${[['window', t('Apex window (recommended)')], ['game', t('Game capture')], ['display', t('Whole screen')]].map(([v, l]) => `<option value="${v}" ${v === s.capture ? 'selected' : ''}>${l}</option>`).join('')}</select></label>
      </div></section>
    <section class="card section"><h2>${t('Sound and comms')}</h2>
      <p class="muted" style="margin:0">${t('Each sound is recorded on its own track, so the review can play the game, the voice app and your voice separately.')}</p>
      ${switchHTML('f-game_audio', s.game_audio, t('Game sound'), t('Apex only, never other programs'))}
      <div class="notice ${s.comms_consent ? 'info' : ''}">
        ${switchHTML('f-comms_consent', s.comms_consent, t('My team agreed that our voice comms are recorded'),
          t('Recording the voice app records your teammates too. Turn this on only once everyone in your calls agreed (in Switzerland and many other countries, recording a private conversation needs everyone\'s consent).') + ' ' + t('Turning this off deletes your mic tracks from the team hub.'))}
      </div>
      <div class="form" id="commsBox">
        <div class="field">${switchHTML('f-record_call', !!s.record_call, t('Record the voice call'), callHint(voiceName(s)))}</div>
        <label class="field"><span>${t('Voice app')}</span><select id="f-voice_app">${[['discord', 'Discord'], ['teamspeak', 'TeamSpeak'], ['other', t('Other program')]].map(([v, l]) => `<option value="${v}" ${v === (s.voice_app || 'discord') ? 'selected' : ''}>${l}</option>`).join('')}</select>
          <small>${t('Takes effect the next time Apex starts.')}</small></label>
        <label class="field" id="voiceExeBox"><span>${t('Program')}</span><input id="f-voice_exe" type="text" list="voiceApps" value="${esc(s.voice_exe || '')}" placeholder="Mumble.exe" maxlength="64" spellcheck="false" autocomplete="off"><datalist id="voiceApps"></datalist>
          <small>${t('Open the voice app first, then pick it from the list (or type its name).')}</small></label>
        <div class="field">${switchHTML('f-mic_audio', s.mic_audio, t('My microphone'), t('Your voice, on its own track'))}</div>
        <label class="field"><span>${t('Microphone')}</span><select id="f-mic_device"><option value="${esc(s.mic_device || 'default')}">${t('Loading…')}</option></select>
          <small>${t('Takes effect the next time Apex starts.')}</small></label>
        <div class="field">${switchHTML('f-send_mic', s.send_mic, t('Send my mic track to the team'), t('With the scan results, for the comms review') + '. ' + t('Turning this off deletes your mic tracks from the team hub.'))}</div>
        <div class="field">${switchHTML('f-share_tracks', s.share_tracks, t('Share mic tracks with my team'), t('Your mic track goes to your teammates, theirs come to you by themselves while Apex is closed') + (S.teamTracks && S.teamTracks.tracks ? ' ' + t('({tracks} here)', {tracks: S.teamTracks.tracks}) : ''))}</div>
        <div class="field">${switchHTML('f-share_clips', s.share_clips, t('Allow my voice in teammates\' clips'), t('Off: your teammates\' clips (for Discord) leave your voice out. Sharing your mic with the team doesn\'t change this.'))}</div>
      </div>
      ${switchHTML('f-transcript_consent', s.transcript_consent, t('Comms transcripts'), TRANSCRIPT_HINT + transcriptState())}
      <h3>${t('Hotkeys while recording')}</h3>
      <p class="muted" style="margin:-6px 0 0">${t('Active only while Apex is being recorded. A soft sound confirms (falling tones = muted).')}
        ${t('Controller players can use a single key like F5 or a numpad key. While recording, a key used for a hotkey doesn\'t reach the game, so keyboard players should pick keys they don\'t play with.')}</p>
      <div class="form">
        ${hotkeyField('f-hk_mark', s.hk_mark, t('Mark this moment'))}
        ${hotkeyField('f-hk_mute_game', s.hk_mute_game, t('Mute / unmute game sound'))}
        ${hotkeyField('f-hk_mute_discord', s.hk_mute_discord, t('Mute / unmute {app}', {app: voiceName(s)}))}
        ${hotkeyField('f-hk_mute_mic', s.hk_mute_mic, t('Mute / unmute microphone'))}
        <label class="field"><span>${t('Hotkey sound')}</span><select id="f-hk_sound">${[['off', t('Off')], ['quiet', t('Quiet')], ['normal', t('Normal')]].map(([v, l]) => `<option value="${v}" ${v === (s.hk_sounds ? (s.hk_sound_volume || 'quiet') : 'off') ? 'selected' : ''}>${l}</option>`).join('')}</select>
          <small>${t('Only you hear it; it isn\'t recorded')}</small></label>
      </div></section>
    ${S.youtube && S.youtube.available ? `<section class="card section"><h2>YouTube</h2>
      <p class="muted" style="margin:0">${t('One video per scrim block: your recordings of the block joined together, with a chapter for each game and your marked moments in the description. Uploads only while Apex is closed. Old recordings are not uploaded unless you press “YouTube” on them.')}</p>
      <div class="row">${{ok: '<span class="pill good">' + t('Signed in') + '</span>', expired: '<span class="pill bad">' + t('Sign-in expired') + '</span>'}[S.youtube.signin] || '<span class="pill warn">' + t('Not signed in') + '</span>'}
        <button class="btn small" id="f-ytsignin">${S.youtube.signin === 'ok' ? t('Sign in again') : t('Sign in to the team channel')}</button>
        <span class="faint" style="font-size:12px">${t('At sign-in, pick the team channel (you need to be a manager of it).')}</span>
        ${S.youtube.status ? `<span class="pill info">${esc(tx(S.youtube.status))}</span>` : ''}</div>
      ${switchHTML('f-yt_enabled', s.yt_enabled, t('Upload my scrim blocks'), t('After the block, once every recording in it is scanned'))}
      <div class="form">
        <label class="field"><span>${t('Who can watch')}</span><select id="f-yt_privacy">${[['unlisted', t('Unlisted (anyone with the link)')], ['private', t('Private (accounts you share it with)')]].map(([v, l]) => `<option value="${v}" ${v === s.yt_privacy ? 'selected' : ''}>${l}</option>`).join('')}</select></label>
        <label class="field"><span>${t('Sound on YouTube')}</span><select id="f-yt_audio">${[['game', t('Game only')], ['mix', t('Game + comms ({app} and mic)', {app: voiceName(s)})]].map(([v, l]) => `<option value="${v}" ${v === s.yt_audio ? 'selected' : ''} ${v === 'mix' && !s.comms_consent ? 'disabled' : ''}>${l}</option>`).join('')}</select>
          <small>${s.comms_consent ? t('The call goes on YouTube only when the team hub says every player of the games agreed to it being recorded, and you too. Guests in the call the hub can\'t know about must agree too. Otherwise: game + your mic.') : t('Comms need the team agreement above.')}</small></label>
        <label class="field"><span>${t('Same block if less than (minutes) apart')}</span><input id="f-yt_gap_min" type="number" min="10" max="240" value="${s.yt_gap_min}"><small>${t('Restarting Apex mid-block stays one video.')}</small></label>
        <div class="field">${switchHTML('f-yt_scrims_only', s.yt_scrims_only, t('Scrims only'), t('Skip blocks labelled ranked, pubs or wildcard (see the YouTube page)'))}</div>
        <div class="field">${switchHTML('f-yt_eec_verified', s.yt_eec_verified, t('Only scrims confirmed by EEC'), t('Uploads by itself only if the scan saw a scrim and the EEC lobby matches. Upload now always works.'))}</div>
        <label class="field"><span>${t('Team name (titles)')}</span><input id="f-yt_team" type="text" value="${esc(s.yt_team)}" maxlength="30"></label>
        <div class="field">${switchHTML('f-yt_wait_eec', s.yt_wait_eec, t('Wait for the EEC lobby link'), t('You get a message after the block; paste the link in Recordings'))}</div>
        <label class="field"><span>${t('…but at most (hours)')}</span><input id="f-yt_wait_eec_h" type="number" min="1" max="72" value="${s.yt_wait_eec_h}"><small>${s.yt_eec_verified ? t('Then the block is not uploaded (Upload now still works).') : t('Then it uploads without the link.')}</small></label>
      </div>
      <h3>${t('Night uploads')}</h3>
      <div class="form">
        <label class="field"><span>${t('When to upload')}</span><select id="f-yt_when">${[['after_block', t('Right after the block')], ['night', t('At night, when nobody uses the PC')]].map(([v, l]) => `<option value="${v}" ${v === s.yt_when ? 'selected' : ''}>${l}</option>`).join('')}</select>
          <small>${t('At night your connection is free and the PC is kept awake until it\'s done.')}</small></label>
        <label class="field"><span>${t('Night from / to (hour)')}</span><span class="row" style="flex-wrap:nowrap"><input id="f-night_from" type="number" min="0" max="23" value="${s.night_from}"><span class="muted">→</span><input id="f-night_to" type="number" min="0" max="23" value="${s.night_to}"></span></label>
        <label class="field"><span>${t('Start after no mouse/keyboard for (min)')}</span><input id="f-night_idle_min" type="number" min="5" max="180" value="${s.night_idle_min}"></label>
      </div>
      <div class="notice info">${switchHTML('f-night_shutdown', s.night_shutdown, t('Turn the PC off when the night uploads are done'),
        t('Only after a night upload, once nothing is left to send and the PC is still unused. Windows warns 1 minute before; moving the mouse cancels it.'))}</div>
      </section>` : ''}
    <section class="card section"><h2>${t('After a session')}</h2>
      <div class="form">
        <div class="field">${switchHTML('f-auto_scan', s.auto_scan, t('Scan automatically'), t('Starts after a countdown unless you press Skip'))}</div>
        <label class="field"><span>${t('Countdown (seconds)')}</span><input id="f-scan_delay_s" type="number" min="5" max="600" value="${s.scan_delay_s}"></label>
      </div></section>
    <section class="card section"><h2>${t('Games')}</h2>
      ${switchHTML('f-game_pause', s.game_pause !== false, t('Pause heavy work while any game runs'), t('Scans, audio tracks, transcripts, clips, downloads and uploads wait while you play, as they do for Apex. Only Apex is recorded.'))}
      <p class="muted" id="gamesNow" style="margin:4px 0 0">${S.game ? esc(gamePausedLine()) : ''}</p>
      <h3>${t('Games found on this PC')}</h3>
      <div id="gamesList" class="gamelist"><span class="muted">${t('Looking…')}</span></div>
      <div class="row" style="margin-top:8px"><input id="g-add" type="text" placeholder="${t('Program name, like Game.exe')}" spellcheck="false" style="width:240px"><button class="btn small" id="g-add-btn">${t('Add')}</button></div>
      <small class="muted">${t('Add a game that isn\'t listed by its program name (Task Manager → Details). Remove = never counted as a game.')}</small>
      ${switchHTML('f-game_fullscreen', !!s.game_fullscreen, t('Also count any full-screen program'), t('Off by default: a full-screen video would count too. Browsers and video players are never counted.'))}
    </section>
    <section class="card section"><h2>${t('Highlights')}</h2>
      <p class="muted" style="margin:0 0 10px">${t('Key plays the scan finds for clips: your own knocks and kills close together. Shown in the review player with a star.')}</p>
      <div class="form">
        <label class="field"><span>${t('Chain: next takedown within (seconds)')}</span><input id="f-hl_chain_s" type="number" min="2" max="30" value="${s.hl_chain_s}"></label>
        <label class="field"><span>${t('Multi-kill: enemies in one chain')}</span><input id="f-hl_multi_min" type="number" min="2" max="6" value="${s.hl_multi_min}"></label>
        <label class="field"><span>${t('Quick double: 2 enemies within (seconds)')}</span><input id="f-hl_double_s" type="number" min="1" max="30" value="${s.hl_double_s}"><small>${t('Also: squad wipe (you finish a whole squad) and clutch (you win a fight as the last one of your squad alive).')}</small></label>
      </div></section>` : '<div class="notice">' + t('Auto-record isn\'t available in this build.') + '</div>'}
    <section class="card section"><h2>${t('About')}</h2>
      <div class="row between"><span class="muted">PCS Scanner ${esc(S.version)}${r && r.encoder ? ' · ' + t('encoder {name}', {name: esc(r.encoder)}) : ''}</span>
        <span class="row">${r ? '<button class="btn small ghost" id="f-retest" title="' + t('Test the graphics card\'s encoders again, e.g. after a driver or graphics card change') + '">' + t('Test encoder again') + '</button><button class="btn small ghost" id="f-obslogs" title="' + t('The recorder\'s log files, to send to your coach if recording fails') + '">' + t('Recorder logs') + '</button>' : ''}<button class="btn small ghost" id="f-results">${t('Open results folder')}</button><button class="btn small ghost" id="f-quit">${t('Quit PCS Scanner')}</button></span></div></section>
    ${hubSet() ? myDataHTML() : ''}
    <section class="card section"><h2>${t('Updates')}</h2>
      ${switchHTML('f-experimental_updates', !!S.experimentalUpdates, t('Experimental updates'), t('Get test versions early. They can be unstable.'))}</section>`;
  const q = $('#f-bitrate_mbps');
  const qh = () => { if (!q) return; const v = qualityShown(r, q.value); $('#q-val').textContent = v.label; $('#q-hint').textContent = t('≈ {n} GB per hour', {n: v.gb}); };
  if (q) { q.oninput = qh; qh(); }
  $('#f-results').onclick = () => api('/api/open', {what: 'results'});
  const fl = $('#f-obslogs'); if (fl) fl.onclick = () => api('/api/open', {what: 'obslogs'});
  const ft = $('#f-retest'); if (ft) ft.onclick = async () => {
    try { await api('/api/encoder/retest', {}); toast(t('Testing the encoders again: watch Home → Activity.')); } catch (e) { toast(e.message, true); }
  };
  $('#f-quit').onclick = () => { if (confirmBox(t('Quit PCS Scanner? Auto-record stops until you open it again.'))) api('/api/quit', {}); };
  $('#save').onclick = saveSettings;
  wireLanguage($('#lang-select'));
  wireHotkeys();
  wireHubKey();
  wireHubBackup();
  wireMyData();
  wireGames(s);
  const ys = $('#f-ytsignin'); if (ys) ys.onclick = () => { api('/api/youtube/signin', {}); toast(t('Your browser opens: sign in and pick the team channel.')); };
  settingsBase = settingsSnap();
  // the microphone list arrives later: it joins the starting point unless something was changed meanwhile
  const fill = html => { const clean = !settingsDirty(); md.innerHTML = html; if (clean && page === 'settings') settingsBase = settingsSnap(); syncDirty(); };
  const md = $('#f-mic_device'); if (md) api('/api/mics').then(m => {
    fill(m.devices.map(d => `<option value="${esc(d.id)}" ${d.id === m.current ? 'selected' : ''}>${esc(tx(d.name))}</option>`).join(''));
  }).catch(() => fill('<option value="default">' + t('Windows default microphone') + '</option>'));
  const va = $('#f-voice_app'), vx = $('#f-voice_exe');
  const syncVoice = () => {
    if (!va) return;
    const n = voiceName({voice_app: va.value, voice_exe: vx.value});
    $('#voiceExeBox').hidden = va.value !== 'other';
    const hint = $('#f-record_call').closest('label').querySelector('small'); if (hint) hint.textContent = callHint(n);
    const hk = $('#f-hk_mute_discord'); if (hk) hk.closest('label').querySelector('span').textContent = t('Mute / unmute {app}', {app: n});
    const mix = $('#f-yt_audio option[value="mix"]'); if (mix) mix.textContent = t('Game + comms ({app} and mic)', {app: n});
  };
  if (va) {
    va.onchange = syncVoice; vx.oninput = syncVoice; syncVoice();
    api('/api/voiceapps').then(v => { $('#voiceApps').innerHTML = (v.running || []).map(a => `<option value="${esc(a.exe)}">${esc(a.title)}</option>`).join(''); }).catch(() => {});
  }
  const cc = $('#f-comms_consent'), box = $('#commsBox');
  const syncComms = () => { if (box) { box.style.opacity = cc.checked ? 1 : .4; $$('input, select', box).forEach(i => i.disabled = !cc.checked); } };
  if (cc) { cc.onchange = syncComms; syncComms(); }
  // sharing needs the mic recorded and sent: switching one off switches sharing off, sharing on switches them on
  const sh = $('#f-share_tracks'), sm = $('#f-send_mic'), ma = $('#f-mic_audio'), sc = $('#f-share_clips');
  if (sh && sm && ma) {
    sh.onchange = () => { if (sh.checked) { sm.checked = true; ma.checked = true; } else if (sc) sc.checked = false; };
    [sm, ma].forEach(x => x.addEventListener('change', () => { if (!x.checked) { sh.checked = false; if (sc) sc.checked = false; } }));
    // clips are a separate yes (coach, 20 Nov 2026), but only make sense while the mic is shared: on = sharing on too
    if (sc) sc.onchange = () => { if (sc.checked) { sh.checked = sm.checked = ma.checked = true; } };
  }
  const en = $('#f-enabled'); if (en) en.onchange = async () => {
    try { S = await api('/api/autorecord', {enabled: en.checked}); toast(en.checked ? t('Auto-record on.') : t('Auto-record off.')); renderTop(); }
    catch (e) { toast(e.message, true); en.checked = !en.checked; }
  };
}
/* Unsaved changes: the form as it was drawn vs. now. Leaving the page with changes asks Save / Discard. */
let settingsBase = null;
function settingsSnap() { try { return $('#f-player') ? JSON.stringify(settingsBody()) : null; } catch (e) { return null; } }
function settingsDirty() { const now = settingsSnap(); return settingsBase != null && now != null && now !== settingsBase; }
function syncDirty() { const d = $('#dirty'); if (d) d.hidden = !settingsDirty(); }
['input', 'change', 'keyup', 'click'].forEach(ev => document.addEventListener(ev, () => { if (page === 'settings') setTimeout(syncDirty); }, true));
function askUnsaved(target) {
  const box = document.createElement('div');
  box.className = 'dialog';
  box.innerHTML = `<div role="dialog" aria-modal="true" aria-labelledby="dlgT"><h2 id="dlgT">${t('Unsaved changes')}</h2><p class="muted" style="margin:0">${t('Save your changes before leaving Settings?')}</p>
    <div class="row" style="justify-content:flex-end"><button class="btn ghost" data-a="stay">${t('Stay')}</button><button class="btn" data-a="discard">${t('Discard')}</button><button class="btn brand" data-a="save">${t('Save')}</button></div></div>`;
  document.body.appendChild(box);
  const close = () => box.remove();
  box.onclick = async e => {
    const a = e.target.dataset && e.target.dataset.a;
    if (e.target === box || a === 'stay') return close();
    if (a === 'discard') { close(); settingsBase = null; location.hash = target; }
    if (a === 'save') { close(); if (await saveSettings()) location.hash = target; }
  };
  $('[data-a="save"]', box).focus();
}
function settingsBody() {
  const body = {player: $('#f-player').value.trim(), role: $('#f-role').value};
  const xu = $('#f-experimental_updates'); if (xu) body.experimental_updates = xu.checked;   // off = normal releases only
  for (const k of ['team_link']) { const el = $('#f-' + k); if (el) body[k] = el.value.trim(); }   // hidden when icons come from the hub
  if (S.recorder) {
    for (const k of ['folder', 'hub_url', 'capture', 'yt_privacy', 'yt_audio', 'yt_when', 'yt_team', 'mic_device', 'voice_app', 'voice_exe']) { const el = $('#f-' + k); if (el) body[k] = el.value.trim(); }
    const hu = $('#f-hub_url'); if (hu) body.hub_url_was = hu.defaultValue;      // as drawn: the app can tell a touched field from an old page
    for (const k of ['keep_days', 'max_gb', 'bitrate_mbps', 'scan_delay_s', 'yt_gap_min', 'night_from', 'night_to', 'night_idle_min', 'yt_wait_eec_h', 'nogame_keep_h', 'min_record_min', 'hl_chain_s', 'hl_multi_min', 'hl_double_s']) { const el = $('#f-' + k); const n = el ? parseInt(el.value, 10) : NaN; if (Number.isFinite(n)) body[k] = n; }   // empty box: not sent, the setting stays
    for (const k of ['game_pause', 'game_fullscreen', 'start_with_windows', 'game_audio', 'auto_scan', 'comms_consent', 'record_call', 'mic_audio', 'send_mic', 'share_tracks', 'share_clips', 'transcript_consent', 'crash_reports', 'server_scan', 'yt_enabled', 'yt_scrims_only', 'yt_eec_verified', 'night_shutdown', 'yt_wait_eec']) { const el = $('#f-' + k); if (el) body[k] = el.checked; }
    for (const k of ['hk_mark', 'hk_mute_game', 'hk_mute_discord', 'hk_mute_mic']) body[k] = $('#f-' + k).dataset.v || '';
    const hks = $('#f-hk_sound');                     // Off / Quiet / Normal: off keeps the volume chosen before
    if (hks) { body.hk_sounds = hks.value !== 'off'; if (hks.value !== 'off') body.hk_sound_volume = hks.value; }
    const hk = $('#f-hub_key'); if (hk && hk.value.trim()) body.hub_key = hk.value.trim();   // empty = key unchanged
    if (gamesEdit) { body.game_exes = gamesEdit.exes.slice(); body.game_ignore = gamesEdit.ignore.slice(); }
    const bd = $('#f-hub_backup_dir'); if (bd) { body.hub_backup_dir = bd.value.trim(); const n = parseInt($('#f-hub_backup_keep').value, 10); if (Number.isFinite(n)) body.hub_backup_keep = n; }
  }
  return body;
}
async function saveSettings() {
  const body = settingsBody();
  try { S = await api('/api/settings', body); if (body.hub_key) hubKeyEdit = false; toast(t('Settings saved.')); if (page === 'settings') renderSettings(); renderTop(); return true; }
  catch (e) { toast(t('Not saved: {why}', {why: tx(e.message)}), true); return false; }
}

/* ------------------------------------------------------------------ Settings → Games (heavy work waits during any game) */
let gamesEdit = null;                    // {exes, ignore, info}: the lists as edited, saved with Save changes
function gamePausedLine() { return t('Paused while a game runs ({game})', {game: S.game}); }
function gamesListHTML() {
  const g = gamesEdit, info = g.info || {games: [], builtIn: []};
  const rows = info.games.filter(x => x.source !== 'yours' && !g.ignore.includes(x.exe))
    .concat(g.exes.map(e => { const k = info.games.find(x => x.exe === e); return {exe: e, name: k ? k.name : e.replace(/\.exe$/i, ''), running: !!(k && k.running), source: 'yours'}; }))
    .sort((a, b) => (a.source !== 'yours') - (b.source !== 'yours') || a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
  const src = {yours: t('Added by you'), 'built-in': t('Built in'), windows: t('Found by Windows')};
  const list = rows.length ? rows.map(x => `<div class="gamerow"><span><b>${esc(x.name)}</b> <span class="faint mono">${esc(x.exe)}</span></span>
      <span class="row">${x.running ? '<span class="pill info">' + t('Running') + '</span>' : ''}<span class="pill">${src[x.source] || ''}</span><button class="btn small ghost" data-g-remove="${esc(x.exe)}">${t('Remove')}</button></span></div>`).join('')
    : `<span class="muted">${t('None found yet.')}</span>`;
  const ign = g.ignore.length ? `<p class="muted" style="margin:8px 0 0">${t('Never counted:')} ${g.ignore.map(e => `<span class="chip">${esc(e)}</span> <button class="btn small ghost" data-g-back="${esc(e)}">${t('Add back')}</button>`).join(' ')}</p>` : '';
  const built = info.builtIn && info.builtIn.length ? `<p class="faint" style="margin:8px 0 0">${t('Always counted when they run:')} ${esc(info.builtIn.join(', '))}</p>` : '';
  return list + ign + built;
}
function drawGames() {
  const box = $('#gamesList'); if (!box || !gamesEdit) return;
  box.innerHTML = gamesListHTML();
  $$('[data-g-remove]', box).forEach(b => b.onclick = () => {
    const e = b.dataset.gRemove;
    if (gamesEdit.exes.includes(e)) gamesEdit.exes = gamesEdit.exes.filter(x => x !== e);
    else if (!gamesEdit.ignore.includes(e)) gamesEdit.ignore.push(e);
    drawGames(); syncDirty();
  });
  $$('[data-g-back]', box).forEach(b => b.onclick = () => { gamesEdit.ignore = gamesEdit.ignore.filter(x => x !== b.dataset.gBack); drawGames(); syncDirty(); });
}
function wireGames(s) {
  if (!$('#gamesList')) { gamesEdit = null; return; }
  gamesEdit = {exes: (s.game_exes || []).slice(), ignore: (s.game_ignore || []).slice(), info: null};
  const add = () => {
    const el = $('#g-add'), v = el.value.trim().replace(/^.*[\\/]/, '').toLowerCase();
    if (!/^[a-z0-9][a-z0-9 ._()+\-!]{0,79}\.exe$/.test(v) || /^r5apex/.test(v)) { toast(t('Type the game\'s program name, like Game.exe'), true); return; }
    gamesEdit.ignore = gamesEdit.ignore.filter(x => x !== v);
    if (!gamesEdit.exes.includes(v)) gamesEdit.exes.push(v);
    el.value = ''; drawGames(); syncDirty();
  };
  $('#g-add-btn').onclick = add;
  $('#g-add').onkeydown = e => { if (e.key === 'Enter') { e.preventDefault(); add(); } };
  api('/api/games').then(info => { if (gamesEdit) { gamesEdit.info = info; drawGames(); } })
    .catch(() => { const box = $('#gamesList'); if (box) box.innerHTML = '<span class="muted">' + t('Couldn\'t read the list of games.') + '</span>'; });
}

/* ------------------------------------------------------------------ hub backup copy (Settings, coach's hub key only) */
function hubBackupLast(b) {
  if (b.running) return '<span class="hubmsg">' + t('Copying…') + '</span>';
  const l = b.last || {}, when = l.at ? new Date(l.at).toLocaleString([], {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'}) : '';
  if (!l.at) return `<span class="hubmsg">${b.folder ? t('No copy yet') : t('Off')}</span>`;
  if (l.ok) return `<span class="hubmsg good">${esc(tx(l.result))} ${esc(when)} · ${esc(l.file)} · ${fmtGB(l.bytes)}</span>`;
  const g = b.lastGood || {};
  return `<span class="hubmsg bad">${t('Failed {when}: {error}', {when: esc(when), error: esc(tx(l.error))})}</span>` +
    (g.at ? `<small class="faint">${t('Last good copy: {file}', {file: esc(g.file)})}</small>` : '');
}
function hubBackupHTML(b) {
  return `<h3>${t('Hub backup copy')}</h3>
    <p class="muted" style="margin:-6px 0 0">${t('Once a day (after 4:00, only while Apex is closed), the hub\'s nightly backup is copied to this PC.')}</p>
    <div class="form">
      <label class="field wide"><span>${t('Folder')}</span><input id="f-hub_backup_dir" type="text" value="${esc(b.folder)}" placeholder="E:\\PCS Hub backups" spellcheck="false">
        <small>${t('Empty = off. Not on C:. Only files named pcs-hub-&lt;date&gt;.zip are ever deleted here.')}</small></label>
      <label class="field"><span>${t('Keep (copies)')}</span><input id="f-hub_backup_keep" type="number" min="1" max="14" value="${b.keep}"></label>
      <div class="field wide hubfield"><span>${t('Last copy')}</span><div class="row"><span id="hb-last">${hubBackupLast(b)}</span>
        <button class="btn small" id="hb-copy" ${b.running || !b.folder ? 'disabled' : ''}>${t('Copy now')}</button></div></div>
    </div>`;
}
function syncHubBackup() {
  const el = $('#hb-last'), b = S && S.hubBackup; if (!el || !b) return;
  const html = hubBackupLast(b); if (el.innerHTML !== html) el.innerHTML = html;
  const c = $('#hb-copy'); if (c) c.disabled = b.running || !b.folder;
}
function wireHubBackup() {
  const c = $('#hb-copy'); if (!c) return;
  c.onclick = async () => {
    if (settingsDirty()) { toast(t('Save your changes first.'), true); return; }
    c.disabled = true;
    try { const r = await api('/api/hubbackup/copy', {}); S.hubBackup = r.hubBackup; syncHubBackup(); toast(t('Copying the hub backup…')); }
    catch (e) { toast(e.message, true); c.disabled = false; }
  };
}

/* ------------------------------------------------------------------ my data (Settings, at the very bottom; coach 15 Dec 2026)
   The app downloads the hub's zip with the hub key (the page never sees it) into the Downloads folder. */
let myData = {state: 'idle'};
function myDataLine(d) {
  if (d.state === 'running') return '<span class="hubmsg">' + (d.got ? t('Downloading… {done}', {done: fmtGB(d.got) + (d.total ? ' / ' + fmtGB(d.total) : '')}) : t('The hub is preparing your file…')) + '</span>';
  if (d.state === 'done') return `<span class="hubmsg good">${t('Saved to {path}', {path: esc(d.shown || d.file || '')})}</span>`;
  if (d.state !== 'failed') return '';
  const why = {refused: t('the team hub refused your key'), network: t('the team hub can\'t be reached'),
    wait: t('the team hub asks to wait'), too_soon: t('one download every 10 minutes: try again in {n} min', {n: d.wait_min || 10}),
    old_hub: t('your team hub doesn\'t have this yet (it needs an update)'), hub_error: t('hub error {code}', {code: d.status || ''}),
    broke: t('the download broke off'), disk: t('can\'t save in your Downloads folder')}[d.why] || t('something went wrong');
  return `<span class="hubmsg bad">${t('Failed: {why}', {why: why})}</span>`;
}
function myDataHTML() {
  return `<section class="card section"><h2>${t('Your data')}</h2>
      <p class="muted" style="margin:0">${t('Everything the team hub keeps about you (your files, mic tracks, answers, sign-ins, coach notes) in one zip file, saved in your Downloads folder.')}</p>
      <div class="row" style="margin-top:8px"><button class="btn small" id="md-go" ${myData.state === 'running' ? 'disabled' : ''}>${t('Download my data')}</button>
        <span id="md-line">${myDataLine(myData)}</span>
        <button class="btn small ghost" id="md-show" ${myData.state === 'done' ? '' : 'hidden'}>${t('Show in folder')}</button></div></section>`;
}
function syncMyData() {
  const el = $('#md-line'); if (!el) return;
  const html = myDataLine(myData); if (el.innerHTML !== html) el.innerHTML = html;
  const g = $('#md-go'); if (g) g.disabled = myData.state === 'running';
  const s = $('#md-show'); if (s) s.hidden = myData.state !== 'done';
}
async function pollMyData() {
  if (pollMyData.on) return;
  pollMyData.on = true;
  try { await pollMyDataLoop(); } finally { pollMyData.on = false; }
}
async function pollMyDataLoop() {
  while (myData.state === 'running') {
    await new Promise(r => setTimeout(r, 700));
    try { myData = await api('/api/mydata'); } catch (e) { break; }
    syncMyData();
  }
}
function wireMyData() {
  const g = $('#md-go'); if (!g) return;
  g.onclick = async () => {
    g.disabled = true;
    try { myData = await api('/api/mydata/download', {}); syncMyData(); pollMyData(); }
    catch (e) { toast(e.message, true); g.disabled = false; }
  };
  const s = $('#md-show'); if (s) s.onclick = () => api('/api/mydata/show', {}).catch(e => toast(e.message, true));
  if (myData.state === 'idle' || myData.state === 'running') api('/api/mydata').then(d => { myData = d; syncMyData(); if (d.state === 'running') pollMyData(); }).catch(() => {});
}

/* ------------------------------------------------------------------ team hub: key (Settings) and Team page */
// The page never gets the key back from the app: only "pcs_…abcd". A new key is typed, sent once, and forgotten here.
let hubKeyEdit = false;
function hubStatusHTML(h) {
  if (!h) return '';
  if (h.wait) return `<span class="hubmsg warn">${t('Too many wrong keys: wait {n} min', {n: Math.ceil(h.wait / 60)})}</span>`;
  if (h.refused) return '<span class="hubmsg bad">' + t('Key refused. Ask your coach for a new key.') + '</span>';
  const re = h.reach || {};          // the latest request: no internet / address wrong / hub down (newer than a Test)
  if (re.state && re.state !== 'ok' && re.text) return `<span class="hubmsg bad">${esc(tx(re.text))}</span>`;
  const l = h.last || {};
  return l.text ? `<span class="hubmsg ${l.ok ? 'good' : 'bad'}">${esc(tx(l.text))}</span>${l.ok ? rosterHTML(l) : ''}` : '';
}
/* the key's roster on the hub (/api/me, hub with rosters): shown only when the team has more than one */
function rosterHTML(l) {
  if (!l || l.roster == null || !(l.rosters > 1)) return '';
  const name = l.roster ? l.roster_name : t('All rosters');
  return name ? ` <span class="pill info" id="hub-roster">${esc(t('Roster: {name}', {name}))}</span>` : '';
}
function wireHubKey() {
  const box = $('#hubKey'); if (!box || !S) return;
  const h = S.hub || {}, edit = hubKeyEdit || !h.key;
  box.innerHTML = `<div class="row">${edit
      ? `<input id="f-hub_key" type="password" autocomplete="off" spellcheck="false" placeholder="${t('Paste your key, sign-in link or invite link')}">${h.key ? '<button class="btn small ghost" id="hk-cancel">' + t('Cancel') + '</button>' : ''}`
      : `<span class="keybox">${esc(h.key)}</span><button class="btn small ghost" id="hk-change">${t('Change')}</button><button class="btn small ghost danger" id="hk-remove">${t('Remove')}</button>`}
    <button class="btn small" id="hk-test">${t('Test')}</button></div>
    <div id="hk-result" class="hubres">${hubStatusHTML(h)}</div>`;
  const c = $('#hk-change'); if (c) c.onclick = () => { hubKeyEdit = true; wireHubKey(); $('#f-hub_key').focus(); };
  const x = $('#hk-cancel'); if (x) x.onclick = () => { hubKeyEdit = false; wireHubKey(); };
  const rm = $('#hk-remove'); if (rm) rm.onclick = async () => {
    if (!confirmBox(t('Remove your hub key from this PC?'))) return;
    try { S = await api('/api/settings', {hub_key: null}); toast(t('Key removed.')); wireHubKey(); renderTop(); } catch (e) { toast(e.message, true); }
  };
  const lost = () => settingsDirty() ? ' ' + t('Changes not saved yet on this page are lost.') : '';
  const change = $('#hub-change'); if (change) change.onclick = async () => {
    if (!confirmBox(t('Change over to the new hub address? This PC then makes no new hub backup copies, unless the hub runs on it.') + lost())) return;
    try { S = await api('/api/hub/change', {}); toast(t('Settings saved.')); renderSettings(); renderTop(); } catch (err) { toast(tx(err.message), true); }
  };
  const back = $('#hub-back'); if (back) back.onclick = async () => {
    if (!confirmBox(t('Use the old address again? The app then keeps it, also after the hub has moved.') + lost())) return;
    try { S = await api('/api/hub/back', {}); toast(t('Settings saved.')); renderSettings(); renderTop(); } catch (err) { toast(tx(err.message), true); }
  };
  $('#hk-test').onclick = async () => {
    const body = {hub_url: $('#f-hub_url').value.trim(), hub_url_was: $('#f-hub_url').defaultValue}, k = $('#f-hub_key');
    if (k && k.value.trim()) body.hub_key = k.value.trim();
    $('#hk-test').disabled = true; $('#hk-result').innerHTML = '<span class="hubmsg">' + t('Testing…') + '</span>';
    try {
      S = await api('/api/settings', body);                  // the address and a new key are saved first
      if (body.hub_key) hubKeyEdit = false;
      $('#f-hub_url').value = $('#f-hub_url').defaultValue = S.recorder.settings.hub_url;    // a sign-in link fills an empty address
      const r = await api('/api/hub/test', {}); S.hub = r.hub;
      wireHubKey(); renderTop();
    } catch (e) { const o = $('#hk-result'); if (o) o.innerHTML = `<span class="hubmsg bad">${esc(tx(e.message))}</span>`; const tb = $('#hk-test'); if (tb) tb.disabled = false; }
  };
}

function renderTeam() {
  if (!S) { $('#main').innerHTML = '<div class="empty"><strong>' + t('Starting…') + '</strong></div>'; setTimeout(() => page === 'team' && renderTeam(), 500); return; }
  const h = S.hub || {};
  if (!h.url) { $('#main').innerHTML = '<div class="empty"><strong>' + t('No team hub set') + '</strong>' + t('Add the address from your coach in {settings}.', {settings: '<a href="#settings">' + t('Settings') + '</a>'}) + '</div>'; return; }
  const l = h.last || {};
  $('#main').innerHTML = `
    <div class="pagehead"><div><h1>${t('Team hub')}</h1><p>${t('The team\'s pages: Loot Book, scans, games. They open in their own window, signed in with your key.')}</p></div>
      <div class="toolbar"><a class="btn ghost" href="#settings">${t('Hub settings')}</a><button class="btn" id="tm-test">${t('Test')}</button></div></div>
    <section class="card section">
      <div class="muted mono" style="font-size:13px">${esc(h.url)}</div>
      <div id="tm-status">${hubStatusHTML(h) || (h.key ? '<span class="hubmsg">' + t('Not tested yet') + '</span>' : '<span class="hubmsg warn">' + t('No key yet: add it in {settings}.', {settings: '<a href="#settings">' + t('Settings') + '</a>'}) + '</span>')}</div>
      <div class="row">
        <button class="btn brand" data-p="/">${t('Open team hub')}</button>
        <button class="btn" data-p="/lootbook/">${t('Loot Book')}</button>
        <button class="btn" data-p="/#/scanner">${t('Scans')}</button>
        ${l.role === 'coach' ? '<button class="btn ghost" data-p="/keys">' + t('Keys') + '</button>' : ''}
        ${h.oldPages ? '<button class="btn ghost" id="tm-old" title="' + t('The old hub after the move to Godspot: to read only.') + '">' + t('Old pages') + '</button>' : ''}
      </div></section><div id="watchCard"></div>`;
  if (window.watchCard) watchCard($('#watchCard'));                    // Watch together (session.js)
  $$('[data-p]').forEach(b => b.onclick = async () => {
    b.disabled = true;
    try { const r = await api('/api/hub/open', {path: b.dataset.p}); toast(r.window ? t('Opened in a new window.') : t('Opened in your browser. If it asks for a key, open the sign-in link from your coach.')); }
    catch (e) { toast(e.message, true); }
    b.disabled = false;
  });
  const old = $('#tm-old'); if (old) old.onclick = async () => {
    old.disabled = true;
    try { const r = await api('/api/hub/oldpages', {}); toast(r.window ? t('Opened in a new window.') : t('Opened in your browser. If it asks for a key, open the sign-in link from your coach.')); }
    catch (e) { toast(tx(e.message), true); }
    old.disabled = false;
  };
  const test = async () => {
    $('#tm-status').innerHTML = '<span class="hubmsg">' + t('Testing…') + '</span>';
    try { const r = await api('/api/hub/test', {}); S.hub = r.hub; if (page === 'team') renderTeam(); }
    catch (e) { $('#tm-status').innerHTML = `<span class="hubmsg bad">${esc(tx(e.message))}</span>`; }
  };
  $('#tm-test').onclick = test;
  if (!l.text && !h.refused && !h.wait && !renderTeam.tested) { renderTeam.tested = true; test(); }   // once per app start
}

/* ------------------------------------------------------------------ youtube queue */
const YT_STATUS = {
  done: ['good', t('On YouTube')], uploading: ['info', t('Uploading')], waiting: ['info', t('Preparing')],
  requested: ['info', t('Next in line')], pending: ['', t('Waiting')], skipped: ['', t('Skipped')],
  failed: ['bad', t('Failed')], 'waiting-retry': ['warn', t('Retrying soon')],
};
const PRIVACY = {unlisted: t('Unlisted'), private: t('Private'), public: t('Public')};
let ytEdit = null, ytTimer = null;
function renderYouTube() {
  $('#main').innerHTML = `
    <div class="pagehead"><div><h1>${t('YouTube queue')}</h1><p>${t('One video per block of games, to the team channel. Change a block\'s type, upload it now, skip it, or set its title and privacy before it goes up.')}</p></div>
      <div class="toolbar"><a class="btn ghost" href="#settings">${t('YouTube settings')}</a><button class="btn" id="ytRefresh">${t('Refresh')}</button></div></div>
    <div id="ytNote"></div>
    <section class="card" style="padding:6px 12px"><div class="list" id="ytList"><div class="empty">${t('Loading…')}</div></div></section>`;
  $('#ytRefresh').onclick = loadQueue;
  clearInterval(ytTimer);
  ytTimer = setInterval(() => { if (page !== 'youtube') return clearInterval(ytTimer); if (!ytEdit && !document.hidden) loadQueue(); }, 5000);
  loadQueue();
}
/* "Game + comms": which sound the block got (coach's decision 1, 15 Dec 2026): the voice call only with everyone's yes */
const SOUND_WHY = {own: t('you said no to recording the call'), hub: t('the team hub couldn\'t tell'), nokey: t('games not on the team hub yet'), nogames: t('a recording without a known game')};
function soundNote(sd) {
  if (!sd || !sd.mode) return '';
  const txt = sd.mode === 'mix' ? t('comms: everyone agreed')
    : t('your mic only: {why}', {why: esc((sd.missing || []).length ? sd.missing.join(', ') : SOUND_WHY[sd.why] || '?')});
  return ` · <span class="faint" style="font-size:12px">${txt}</span>`;
}
async function loadQueue() {
  let q; try { q = await api('/api/youtube/queue'); } catch (e) { return; }
  if (page !== 'youtube') return;
  const note = $('#ytNote'), el = $('#ytList');
  note.innerHTML = !q.available ? '<div class="notice">' + t('YouTube upload isn\'t available in this build.') + '</div>'
    : !q.enabled ? '<div class="notice">' + t('YouTube upload is off: blocks only go up when you press Upload now. Turn it on in {settings}.', {settings: '<a href="#settings">' + t('Settings → YouTube') + '</a>'}) + '</div>'
    : !q.signed_in ? '<div class="notice warn">' + t('Not signed in to the team channel yet: {settings}.', {settings: '<a href="#settings">' + t('Settings → YouTube') + '</a>'}) + '</div>'
    : q.now ? `<div class="notice info">${esc(tx(q.now))}</div>` : '';
  if (!q.blocks.length) { el.innerHTML = '<div class="empty"><strong>' + t('No blocks yet') + '</strong>' + t('Auto-recorded games appear here, grouped in blocks.') + '</div>'; return; }
  el.innerHTML = q.blocks.map(b => {
    const [cls, word] = YT_STATUS[b.status] || ['', b.status];
    const busy = ['uploading', 'waiting'].includes(b.status), done = b.status === 'done';
    const acts = done ? `<a class="btn small brand" href="${esc(b.url)}" target="_blank" rel="noopener">${t('Watch')} ↗</a>`
      : busy ? '' : [
        b.status !== 'requested' ? `<button class="btn small ${b.status === 'skipped' ? '' : 'brand'}" data-a="upload">${b.status === 'skipped' ? t('Upload anyway') : b.status === 'failed' ? t('Try again') : t('Upload now')}</button>` : '',
        b.status === 'skipped' ? (b.why === 'skipped by you' ? '<button class="btn small ghost" data-a="unskip" title="' + t('Back to the automatic rules') + '">' + t('Put back') + '</button>' : '')
          : '<button class="btn small ghost" data-a="skip" title="' + t('This block won\'t go to YouTube') + '">' + t('Skip') + '</button>',
        '<button class="btn small ghost" data-a="edit">' + t('Title & privacy') + '</button>'].join('');
    const res = b.res ? ` · ${ordinal(b.res.standing)}/${b.res.teams}, ${t('{n} pts', {n: b.res.pts})}` : '';
    const custom = b.custom_title || b.privacy ? `<div class="sub faint" style="font-size:12px">${b.custom_title ? t('Title: {title}', {title: esc(b.custom_title)}) : ''}${b.custom_title && b.privacy ? ' · ' : ''}${b.privacy ? esc(PRIVACY[b.privacy] || b.privacy) : ''}</div>` : '';
    const form = ytEdit === b.id ? `<div class="ytform form">
        <label class="field wide"><span>${t('Title (empty = automatic)')}</span><input id="ye-title" maxlength="100" value="${esc(b.custom_title)}" placeholder="${esc(b.title || t('Scrims dd.mm.yyyy hh:mm · team · player POV · …'))}"></label>
        <label class="field"><span>${t('Privacy')}</span><select id="ye-privacy">${[['', t('As in Settings ({privacy})', {privacy: PRIVACY[q.privacy] || q.privacy})], ['unlisted', t('Unlisted')], ['private', t('Private')], ['public', t('Public')]].map(([v, l]) => `<option value="${v}" ${v === b.privacy ? 'selected' : ''}>${l}</option>`).join('')}</select></label>
        <div class="row"><button class="btn small brand" data-a="save">${t('Save')}</button><button class="btn small ghost" data-a="cancel">${t('Cancel')}</button></div></div>` : '';
    return `<div class="ytrow" data-id="${esc(b.id)}">
      <div style="min-width:0"><div class="name">${fmtDate(b.start)} <span class="faint">→ ${new Date(b.end * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'})}</span></div>
        <div class="sub">${done || busy ? (b.label ? `<span class="chip">${KINDS[b.label]}</span>` : '') : labelSelect(b.label, b.label_by_hand, 'data-label', b.label_why, b.label_source)}
          <span class="faint" style="font-size:12px">${b.games === 1 ? t('1 game') : t('{n} games', {n: b.games})}${b.maps.length ? ' · ' + esc(b.maps.join(', ')) : ''} · ${b.recordings === 1 ? t('1 recording') : t('{n} recordings', {n: b.recordings})}${res}${b.eec && !b.res ? ' · ' + t('EEC link') : ''}</span>${soundNote(b.sound)}</div>${custom}</div>
      <div class="ytstate"><span class="pill ${cls}">${word}</span><small class="muted">${esc(tx(busy ? b.progress : b.why))}</small></div>
      <div class="acts">${acts}</div>${form}</div>`;
  }).join('');
  $$('.ytrow', el).forEach(row => {
    const id = row.dataset.id;
    const act = async (action, extra) => {
      try { await api('/api/youtube/block', {id, action, ...(extra || {})}); ytEdit = null; loadQueue(); }
      catch (e) { toast(e.message, true); }
    };
    $$('[data-a]', row).forEach(b => b.onclick = () => {
      const a = b.dataset.a;
      if (a === 'edit') { ytEdit = ytEdit === id ? null : id; loadQueue(); }
      else if (a === 'cancel') { ytEdit = null; loadQueue(); }
      else if (a === 'save') act('edit', {title: $('#ye-title').value, privacy: $('#ye-privacy').value});
      else act(a);
    });
    const ls = $('select[data-label]', row); if (ls) ls.onchange = () => act('label', {title: ls.value});
  });
}

/* POI names: before the first page is drawn (a local answer, at most 0.8 s), again once the app had time to ask the
   team hub for the player's language, then every 30 min. Pages drawn later use the newest names. */
function loadPoiNames() {
  return api('/api/pois').then(d => {
    if (!d || !d.names) return;
    POI_NAMES = d.names;
    POI_CALLOUTS = d.callouts || {};                    // in memory only: the team's callouts are not kept on disk
    try { localStorage.setItem('pcs-poi-names', JSON.stringify(d.names)); } catch (e) {}   // shown at once next time
  }).catch(() => {});
}
Promise.race([loadPoiNames(), new Promise(r => setTimeout(r, 800))]).then(() => { poll(); route(); });
setTimeout(loadPoiNames, 15000);
setInterval(() => { if (!document.hidden) loadPoiNames(); }, 30 * 60 * 1000);
