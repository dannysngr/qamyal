/* Offline test of settings handlers with minimal DOM and API doubles. */
const fs = require('node:fs'), assert = require('node:assert/strict');
const code = fs.readFileSync(require.resolve('../app/web/app.js'), 'utf8');
const modes = ['claude', 'codex', 'kimi', 'deepseek', 'gemini', 'groq', 'openrouter', 'openai', 'none'];
const boxes = modes.slice(2, -2).map(provider => ({ dataset: { provider, info: provider } }));
const ui = {}, view = {}, window = {}, ST = { editor: 'claude' };
const pageGuard = () => () => false, esc = String, icon = String;
const $ = (k, b = ui) => b[k] ??= { style: {} };
const $$ = k => k === '[data-info]' || k === '[data-provider]' ? boxes : [];
const drawMcp = () => {}, drawComps = () => {}, toast = () => {}, errors = [], fail = e => errors.push(e);
const config = { editor: 'claude' }, calls = [];
async function api(url, patch) {
  if (url === '/api/projects') return { projects: [] };
  if (!patch) return { settings: { ...config }, devices: {}, paths: {}, codex: { installed: true },
    providers: Object.fromEntries(boxes.map(({dataset: {provider}}) => [provider, {
      name: provider, free_models: ['gemini', 'groq', 'openrouter'].includes(provider) ? ['demo'] : []
    }])) };
  calls.push(patch.editor);
  if (patch.editor === 'none') throw Error('failed');
  return { settings: { ...Object.assign(config, patch) } };
}
const page = code.slice(code.indexOf('async function pageSettings()'), code.indexOf('async function drawMcp'));
const render = eval(page + '\npageSettings');
(async () => {
  await render();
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
  console.log('UI switch and rollback OK');
})();
