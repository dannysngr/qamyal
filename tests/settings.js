/* Offline test of settings handlers with minimal DOM and API doubles. */
const fs = require('node:fs'), assert = require('node:assert/strict');
const code = fs.readFileSync(require.resolve('../app/web/app.js'), 'utf8');
const modes = ['claude', 'codex', 'kimi', 'deepseek', 'gemini', 'groq', 'openrouter', 'openai', 'none'];
const boxes = modes.slice(2, -2).map(provider => ({ dataset: { provider, info: provider } }));
const ui = {}, view = {}, window = {}, ST = { editor: 'claude' };
const pageGuard = () => () => false, esc = String, icon = String;
const $ = (k, b = ui) => {
  if (k.startsWith('[data-cli=') && !view.innerHTML.includes(k.slice(1, -1))) return null;
  return b[k] ??= { style: {} };
};
const language = { dataset: { v: 'en' } };
const history = window.history = { replaceState(state) { this.state = state; } };
const location = { reload() { this.reloaded = true; } };
const store = () => {}, requestAnimationFrame = fn => fn();
const $$ = k => k === '#lg button' ? [language] : k === '[data-info]' || k === '[data-provider]' ? boxes : [];
const mcpCalls = [];
const toast = () => {}, errors = [], fail = e => errors.push(e);
const config = { editor: 'claude' }, calls = [];
ui['#settings'] = { addEventListener(type, fn) { this[type] = fn; } };
const cli = ['claude', 'codex'].map(id => ({ id, title: id, ready: false }));
const components = { items: [...cli, { id: 'speech', title: 'GigaAM', ready: true },
  { id: 'voices', title: 'Ryan', about: 'Voice description', ready: false },
  { id: 'rvc', title: 'RVC', about: 'Training description', ready: true }] };
let refresh;
const every = (ms, fn) => { refresh = fn; };
async function api(url, patch) {
  if (url === '/api/claude-link') {
    if (patch) mcpCalls.push(patch);
    return { kimi_installed: true, gemini_installed: true, codex_installed: true, code_installed: true,
      errors: [], ...(patch ? { [patch.which[0]]: patch.on } : {}) };
  }
  if (url === '/api/components') return components;
  if (url === '/api/projects') return { projects: [] };
  if (!patch) return { settings: { ...config }, devices: {}, paths: {}, codex: { installed: true },
    providers: Object.fromEntries(boxes.map(({dataset: {provider}}) => [provider, {
      name: provider, free_models: ['gemini', 'groq', 'openrouter'].includes(provider) ? ['demo'] : []
    }])) };
  calls.push(patch.editor);
  if (patch.editor === 'none') throw Error('failed');
  return { settings: { ...Object.assign(config, patch) } };
}
const page = code.slice(code.indexOf('const helpButton ='), code.indexOf('async function drawUpdate'));
const comps = code.slice(code.indexOf('function drawComps('), code.indexOf('/* ---------- старт'));
const render = eval(page + comps + '\npageSettings');
(async () => {
  await render();
  assert.match(view.innerHTML, /<option value="codex"[^>]*>ChatGPT/);
  assert.doesNotMatch(view.innerHTML, /<option value="codex"[^>]*disabled/);
  assert.match($('#comps').innerHTML, /GigaAM/);
  assert.doesNotMatch($('#comps').innerHTML, /Ryan|RVC/);
  assert.doesNotMatch(view.innerHTML, /voice-settings|voice-models/);
  assert.match(view.innerHTML, /id="editor-choice".*id="comps".*id="wh"/s);
  assert.match(view.innerHTML, /<select [^>]*id="mcp-choice"/);
  const mcp = $('#mcp-choice');
  for (const id of modes.slice(0, -1)) {
    mcp.value = id;
    mcp.selectedOptions = [{ textContent: id }];
    mcp.onchange();
    assert.match($('#mcp').innerHTML, ['claude', 'codex', 'kimi', 'gemini'].includes(id) ? /mcp-toggle/ : /mcp-copy/);
  }
  assert.equal(mcpCalls.length, 0);
  mcp.value = 'kimi';
  mcp.onchange();
  await $('#mcp-toggle').onclick();
  await $('#mcp-toggle').onclick();
  assert.deepEqual(mcpCalls, [{ on: true, which: ['kimi'] }, { on: false, which: ['kimi'] }]);
  assert.equal($('#editor-choice').value, 'claude');
  assert.match(view.innerHTML, /id="hint-pf" hidden>При живой расшифровке/);
  const hint = $('#hint-pf'), btn = { getAttribute: () => 'hint-pf', setAttribute(k,v) { this[k] = v; } };
  hint.hidden = true;
  for (const expanded of [true, false]) {
    $('#settings').click({ target: { closest: () => btn } });
    assert.equal(hint.hidden, !expanded);
    assert.equal(btn['aria-expanded'], String(expanded));
  }
  assert.doesNotMatch($('#comps').innerHTML, /claude|codex/i);
  for (const x of cli) {
    const slot = $(`[data-cli="${x.id}"]`);
    assert.ok(slot.innerHTML.includes(`data-get="${x.id}"`));
    x.ready = true;
    x.login = { logged_in: false };
    await refresh();
    assert.ok(slot.innerHTML.includes(`data-login="${x.id}"`));
    x.login.logged_in = true;
    await refresh();
    assert.match(slot.innerHTML, /Подключено/);
    assert.doesNotMatch(slot.innerHTML, /data-get|data-login/);
  }
  const select = $('#editor-choice');
  const choose = value => { select.value = value; select.onchange(); };
  assert.equal(select.value, 'claude');
  for (const id of ['gemini', 'groq', 'openrouter']) {
    assert.ok(view.innerHTML.includes('value="' + id + '"'));
    assert.ok(view.innerHTML.includes('data-provider="' + id + '"'));
  }
  assert.ok(view.innerHTML.includes('ChatGPT Free'));
  for (const mode of modes.slice(1)) {
    choose(mode);
    assert.equal($('#pf').disabled, mode === 'none');
    assert.equal($('#pf').checked, mode !== 'none');
  }
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, ['codex', 'kimi_code', 'deepseek', 'gemini', 'groq', 'openrouter', 'openai', 'none']);
  assert.equal(errors.length, 1);
  assert.equal($('#pf').disabled, false);
  assert.equal($('#localcfg').style.display, 'grid');
  assert.equal(select.value, 'openai');
  choose('kimi');
  assert.equal($('#kimi-options').hidden, false);
  assert.equal(boxes[0].hidden, true);
  $('#kimi-method').value = 'kimi';
  $('#kimi-method').onchange();
  assert.equal(boxes[0].hidden, false);
  assert.equal($('#pf').disabled, false);
  assert.equal(boxes[1].hidden, true);
  choose('claude');
  assert.equal($('#pf').disabled, false);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(ST.editor, 'claude');
  assert.match(view.innerHTML, /aria-controls="hint-mcp"/);
  assert.match(view.innerHTML, /id="hint-mcp" hidden>MCP/);
  const whisper = { id: 'whisper', ready: false, variants: [
    { key: 'base', active: true, downloaded: false }, { key: 'small', downloaded: false }] };
  components.items.push(whisper);
  await refresh();
  assert.match($('#comps').innerHTML, /data-get="whisper"/);
  assert.doesNotMatch($('#comps').innerHTML, /id="whisper-options"/);
  whisper.variants[1].downloaded = true;
  await refresh();
  assert.match($('#comps').innerHTML, /<details [^>]*id="whisper-options" *>/);
  $('#whisper-options').open = true;
  whisper.variants[1].downloaded = false;
  await refresh();
  assert.doesNotMatch($('#comps').innerHTML, /id="whisper-options"/);
  view.scrollTop = 500;
  $('#lg').getBoundingClientRect = () => ({ top: 200 });
  language.onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(location.reloaded, true);
  view.scrollTop = 0;
  $('#lg').getBoundingClientRect = () => ({ top: 248 });
  await render();
  assert.equal(view.scrollTop, 548);
  assert.equal(history.state.settingsPosition, null);
  const recorder = code.slice(code.indexOf('function pageRec()'), code.indexOf('async function miniAction('));
  assert.doesNotMatch(recorder, /interpretBox|id="ipb"|\/api\/interpret/);
  assert.match(recorder, /\/api\/rec\/translate/);
  const translate = code.slice(code.indexOf('function pageTranslate()'), code.indexOf('function pageRec()'));
  assert.match(translate, /interpretBox/);
  assert.doesNotMatch(translate, /на Диктофоне/);
  let updated = 0;
  const interpretBox = () => () => updated++;
  eval(page + comps + translate + '\npageTranslate()');
  await new Promise(resolve => setImmediate(resolve));
  assert.match(view.innerHTML, /id="ipb".*id="voice-settings".*id="voice-models"/s);
  assert.doesNotMatch(view.innerHTML, /<details|<summary/);
  assert.match(view.innerHTML, /<h2>Голоса для перевода и обучение RVC<\/h2>/);
  const voices = $('#voice-models');
  assert.match(voices.innerHTML, /Ryan.*data-get="voices".*RVC/s);
  assert.match(voices.innerHTML, /Voice description.*Training description/s);
  assert.doesNotMatch(voices.innerHTML, /GigaAM|whisper|codex|claude|setting-question|hidden|class="help"/i);
  assert.equal($('#voice-settings').hidden, false);
  assert.equal(updated, 0);
  components.jobs = { voices: { state: 'running', done: 10, total: 20 } };
  await refresh();
  assert.match(voices.innerHTML, /data-stop="voices"/);
  components.jobs = {};
  components.items.find(x => x.id === 'voices').ready = true;
  await refresh();
  assert.equal(updated, 1);
  assert.doesNotMatch(voices.innerHTML, /data-get|data-stop/);
  console.log('Settings, translation voices, MCP, language position and Whisper OK');
})();
