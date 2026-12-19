import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const downloader = readFileSync(new URL('../portal/static/js/download-model.js', import.meta.url), 'utf8')
  .replace('export function', 'function');

// Exercise the real submit/confirmation handlers with failed saves and triggers.
for (const [saveStatus, triggerStatus] of [[400, 200], [500, 200], [200, 500], [200, 200]]) {
  const elements = new Map();
  const calls = [];
  const alerts = [];
  const intervals = [];
  for (const id of ['room_ai_form', 'floor_translation_provider', 'floor_tts_provider', 'supertonic_download_modal',
    'supertonic_proceed_btn', 'supertonic_download_progress_container']) {
    elements.set(id, { hidden: true, handlers: {}, addEventListener(type, handler) { this.handlers[type] = handler; } });
  }
  // Built-in translation is chosen too: only Admins download translation models (#1191), so saving must not.
  elements.get('floor_translation_provider').value = 'local';
  elements.get('floor_tts_provider').value = 'supertonic';
  const form = elements.get('room_ai_form');
  form.getAttribute = () => '/save';
  const context = vm.createContext({
    document: {
      body: { dataset: {} },
      getElementById: (id) => elements.get(id),
      querySelector: (selector) => (selector === 'meta[name="csrf-token"]' ? { content: 'csrf-test' } : null),
    },
    FormData: class {},
    console: { error() {}, debug() {} },
    alert: (message) => alerts.push(message),
    window: { location: { reload() { assert.fail('A failed save must preserve the form'); } } },
    setInterval: (callback) => intervals.push(callback),
    fetch: async (url, options = {}) => {
      calls.push(url);
      if (url.includes('trigger_download')) assert.equal(options.headers['X-CSRF-Token'], 'csrf-test');
      const status = url === '/save' ? saveStatus : url.includes('trigger_download') ? triggerStatus : 200;
      return { ok: status === 200, status, json: async () => ({ status: 'missing' }) };
    },
  });
  vm.runInContext(downloader + '\ninitLocalModelDownloader();', context);
  await form.handlers.submit({ preventDefault() {} });
  assert.equal(elements.get('supertonic_download_modal').hidden, false);
  elements.get('supertonic_proceed_btn').handlers.click();
  await new Promise(setImmediate);
  assert.equal(calls.some((url) => url.includes('trigger_download')), saveStatus === 200);
  const success = saveStatus === 200 && triggerStatus === 200;
  assert.equal(intervals.length, success ? 1 : 0);
  assert.equal(elements.get('supertonic_download_progress_container').hidden, !success);
  assert.ok(calls.every((url) => url === '/save' || url.includes('/models/supertonic/')), calls.join(', '));
  assert.equal(alerts.length, success ? 0 : 1);
}

// Model filtering works with and without an enclosing details element.
const roomDetailSource = readFileSync(new URL('../portal/static/js/room-detail.js', import.meta.url), 'utf8');
// The room page shares one tab implementation with the booth page instead of keeping its own.
assert.match(roomDetailSource, /import \{ initTabs \} from '\.\/tabs\.js';/);
assert.doesNotMatch(roomDetailSource, /\bfunction\s+initTabs\b/);
// vm scripts cannot import, so run the page code with model-filter.js inlined and no import lines
// (tabs.js and model-filter.js have their own tests).
const modelFilter = readFileSync(new URL('../portal/static/js/model-filter.js', import.meta.url), 'utf8')
  .replace(/^export /gm, '');
const roomDetail = modelFilter + roomDetailSource.replace(/^import .*$/gm, '');
function modelSelect(added) {
  return {
    get value() { return (added.find((option) => option.selected) || added[0])?.value || ''; },
    set value(value) { added.forEach((option) => { option.selected = option.value === value; }); },
    replaceChildren(...options) { added.length = 0; added.push(...options); },
    append(option) { added.push(option); },
  };
}

for (const details of [null, { hidden: false }]) {
  const provider = { value: 'local', addEventListener() {} };
  const options = [{ dataset: { provider: 'local' } }, { dataset: { provider: 'openai' } }];
  vm.runInNewContext(roomDetail, {
    document: {
      querySelector: () => null,
      getElementById: (id) => ({
        floor_transcription_provider: provider,
        floor_transcription_model: { options, closest: () => details },
      })[id],
    },
  });
  assert.equal(options[0].selected, true);
  assert.equal(options[1].disabled, true);
  if (details) assert.equal(details.hidden, true);
}
// A saved self-hosted model the server no longer lists isn't offered; an allowed one and a custom
// cloud model stay selected. If the model list fails to load, the saved model is kept for the server to check.
for (const [provider, saved, listLoads, expected, selected] of [
  ['self_hosted', 'removed-model', true, ['', 'llama3.2', 'qwen2.5:7b'], []],
  ['self_hosted', 'qwen2.5:7b', true, ['', 'llama3.2', 'qwen2.5:7b'], ['qwen2.5:7b']],
  ['self_hosted', 'qwen2.5:7b', false, ['', 'qwen2.5:7b'], ['qwen2.5:7b']],
  ['openai', 'my-custom-model', true, ['', 'my-custom-model', 'gpt-4o-mini'], ['my-custom-model']],
]) {
  const added = [];
  const transProvider = { value: provider, addEventListener() {} };
  const transModel = modelSelect(added);
  const elements = {
    'room-detail': { dataset: { initialTranslationModel: saved } },
    floor_translation_provider: transProvider,
    floor_translation_model: transModel,
  };
  const catalog = { self_hosted: ['llama3.2', 'qwen2.5:7b'], openai: ['gpt-4o-mini'] };
  vm.runInNewContext(roomDetail, {
    console: { error() {} },
    initTabs() {},
    Option: class { constructor(text, value, defaultSelected, isSelected) { this.value = value; this.selected = Boolean(isSelected); } },
    fetch: async () => ({ ok: listLoads, json: async () => catalog }),
    document: { querySelector: () => null, querySelectorAll: () => [], getElementById: (id) => elements[id] },
  });
  await new Promise(setImmediate);
  assert.deepEqual(added.map((opt) => opt.value), expected);
  assert.deepEqual(added.filter((opt) => opt.selected).map((opt) => opt.value), selected);
}
// Switching service while the model list loads must not leave the old service's models in the list,
// whichever load finishes first. A newer load that fails must not throw away a list that loaded.
for (const [reverse, newerFails] of [[false, false], [true, false], [false, true]]) {
  const added = [];
  let onChange;
  const transProvider = { value: 'self_hosted', addEventListener(type, handler) { onChange = handler; } };
  const transModel = modelSelect(added);
  const elements = {
    'room-detail': { dataset: { initialTranslationModel: 'qwen2.5:7b' } },
    floor_translation_provider: transProvider,
    floor_translation_model: transModel,
  };
  const pending = [];
  vm.runInNewContext(roomDetail, {
    console: { error() {} },
    initTabs() {},
    Option: class { constructor(text, value, defaultSelected, isSelected) { this.value = value; this.selected = Boolean(isSelected); } },
    fetch: () => new Promise((resolve) => pending.push(resolve)),
    document: { querySelector: () => null, querySelectorAll: () => [], getElementById: (id) => elements[id] },
  });
  transProvider.value = 'openai';
  onChange();
  const catalog = { self_hosted: ['llama3.2', 'qwen2.5:7b'], openai: ['gpt-4o-mini'] };
  for (const [i, resolve] of (reverse ? [...pending.entries()].reverse() : [...pending.entries()])) {
    resolve(newerFails && i === 1 ? { ok: false } : { ok: true, json: async () => catalog });
    await new Promise(setImmediate);
  }
  assert.deepEqual(added.map((opt) => opt.value), ['', 'gpt-4o-mini']);
  assert.deepEqual(added.filter((opt) => opt.selected).map((opt) => opt.value), []);
}
console.log('Room AI regression checks passed');

// A saved custom fallback remains selected while the catalog request is still pending.
{
  const added = [];
  let finish;
  const elements = {
    'room-detail': { dataset: { initialFallbackModel: 'my-custom-backup' } },
    translation_fallback_provider: { value: 'openai', addEventListener() {} },
    translation_fallback_model: modelSelect(added),
  };
  vm.runInNewContext(roomDetail, {
    console: { error() {} },
    initTabs() {},
    Option: class {
      constructor(text, value, defaultSelected, selected) { this.value = value; this.selected = Boolean(selected); }
    },
    fetch: () => new Promise((resolve) => { finish = resolve; }),
    document: { querySelector: () => null, querySelectorAll: () => [], getElementById: (id) => elements[id] },
  });
  assert.deepEqual(added.filter((option) => option.selected).map((option) => option.value), ['my-custom-backup']);
  finish({ ok: true, json: async () => ({ openai: ['gpt-4o-mini'] }) });
  await new Promise(setImmediate);
  assert.deepEqual(added.filter((option) => option.selected).map((option) => option.value), ['my-custom-backup']);
}


for (const edit of [false, true]) {
  const added = [];
  let finish;
  const model = modelSelect(added);
  const elements = {
    'room-detail': { dataset: { initialFallbackModel: 'my-custom-backup' } },
    translation_fallback_provider: { value: 'openai', addEventListener() {} },
    translation_fallback_model: model,
  };
  vm.runInNewContext(roomDetail, {
    console: { error() {} }, initTabs() {},
    Option: class { constructor(text, value, defaultSelected, selected) { this.value = value; this.selected = Boolean(selected); } },
    fetch: () => new Promise((resolve) => { finish = resolve; }),
    document: { querySelector: () => null, querySelectorAll: () => [], getElementById: (id) => elements[id] },
  });
  assert.equal(model.value, 'my-custom-backup');
  if (edit) model.value = '';
  finish({ ok: true, json: async () => ({ openai: ['gpt-4o-mini'] }) });
  await new Promise(setImmediate);
  assert.equal(model.value, edit ? '' : 'my-custom-backup');
}
