import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { initVocabularyUpload } from '../portal/static/js/vocabulary-upload.js';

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
const roomDetail = modelFilter + '\nfunction initVocabularyUpload() {}\n' +
  roomDetailSource.replace(/^import .*$/gm, '');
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
  const transModel = { replaceChildren(...opts) { added.length = 0; added.push(...opts); }, append(opt) { added.push(opt); } };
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
  const transModel = { replaceChildren(...opts) { added.length = 0; added.push(...opts); }, append(opt) { added.push(opt); } };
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

// Glossary picker and drop events share validation and submit the native form only once.
function glossaryHarness() {
  function element() {
    const classes = new Set();
    return {
      handlers: {}, hidden: true, textContent: '', attributes: {},
      addEventListener(type, handler) { this.handlers[type] = handler; },
      setAttribute(name, value) { this.attributes[name] = value; },
      classList: { add: (name) => classes.add(name), remove: (name) => classes.delete(name), contains: (name) => classes.has(name) },
    };
  }
  const input = element();
  input.files = [];
  Object.defineProperty(input, 'value', { set(value) { assert.equal(value, ''); this.files = []; } });
  input.setCustomValidity = (message) => { input.validationMessage = message; };
  const form = element();
  const button = { disabled: false };
  form.querySelector = () => button;
  const elements = {
    'vocabulary_file': input, 'vocabulary-upload': form, 'vocabulary-filename': element(),
    'vocabulary-error': element(), 'vocabulary-drop-hint': element(),
  };
  const page = element();
  initVocabularyUpload({ getElementById: (id) => elements[id] }, page);
  function fire(target, type, files = [], types = ['Files']) {
    const event = { prevented: false, preventDefault() { this.prevented = true; }, dataTransfer: { files, types } };
    target.handlers[type](event);
    return event;
  }
  return { input, form, button, elements, fire, page };
}
const csv = (name = 'glossary.csv', size = 100, type = 'text/csv') => ({ name, size, type });
for (const method of ['picker', 'drop']) {
  // CSV MIME types are not reliable; match the server's case-insensitive filename check.
  for (const mime of ['text/csv', '', 'application/vnd.ms-excel', 'text/plain']) {
    const { input, form, button, elements, fire } = glossaryHarness();
    const file = csv('Glossary.CSV', 2_000_000, mime);
    if (method === 'picker') { input.files = [file]; fire(input, 'change'); }
    else { assert.equal(fire(form, 'drop', [file]).prevented, true); }
    assert.equal(input.files[0], file);
    assert.equal(elements['vocabulary-filename'].textContent, 'Selected: Glossary.CSV');
    assert.equal(elements['vocabulary-error'].hidden, true);
    assert.equal(input.validationMessage, '');
    assert.equal(button.disabled, false, 'Selection must never submit or disable Upload');
    assert.equal(fire(form, 'submit').prevented, false);
    assert.equal(button.disabled, true);
    assert.equal(fire(form, 'submit').prevented, true, 'A second submit must be blocked');
  }
  for (const [files, expected] of [
    [[csv('not-csv.txt')], 'must be CSV'],
    [[csv('too-large.csv', 2_000_001)], '2 MB or smaller'],
    [[csv(), csv('another.csv')], 'one CSV'],
    [[], 'one CSV'],
  ]) {
    const { input, form, elements, fire } = glossaryHarness();
    fire(form, 'drop', [csv('previous.csv')]);
    if (method === 'picker') { input.files = files; fire(input, 'change'); }
    else fire(form, 'drop', files);
    assert.match(elements['vocabulary-error'].textContent, new RegExp(expected));
    assert.equal(elements['vocabulary-error'].hidden, false);
    assert.equal(input.files.length, 0, 'Rejected selection must clear any previous file');
    assert.equal(elements['vocabulary-filename'].textContent, '');
    assert.equal(input.attributes['aria-invalid'], 'true');
    assert.equal(fire(form, 'submit').prevented, true);
    const recovered = csv('recovered.csv');
    input.files = [recovered];
    fire(input, 'change');
    assert.equal(input.validationMessage, '');
    assert.equal(input.attributes['aria-invalid'], 'false');
    assert.equal(elements['vocabulary-error'].hidden, true);
    assert.equal(elements['vocabulary-filename'].textContent, 'Selected: recovered.csv');
    assert.equal(fire(form, 'submit').prevented, false);
  }
}
{
  const { form, elements, fire } = glossaryHarness();
  const dragging = () => form.classList.contains('is-dragging');
  assert.equal(elements['vocabulary-drop-hint'].hidden, false);
  fire(form, 'dragenter', [], ['text/plain']);
  assert.equal(dragging(), false);
  assert.equal(fire(form, 'dragenter').prevented, true);
  assert.equal(dragging(), true);
  // Entering and leaving child controls must not flicker the highlight.
  fire(form, 'dragenter');
  fire(form, 'dragleave');
  assert.equal(dragging(), true);
  const over = fire(form, 'dragover');
  assert.equal(over.prevented, true);
  assert.equal(over.dataTransfer.dropEffect, 'copy');
  fire(form, 'dragleave');
  assert.equal(dragging(), false);
  fire(form, 'dragenter');
  fire(form, 'drop', [csv()]);
  assert.equal(dragging(), false);
  fire(form, 'dragenter');
  fire(form, 'drop', [csv('invalid.txt')]);
  assert.equal(dragging(), false);
}
{
  const { input, form, button, elements, fire, page } = glossaryHarness();
  const file = csv();
  fire(form, 'drop', [file]);
  assert.equal(fire(form, 'drop', [], ['text/plain']).prevented, false);
  assert.equal(input.files[0], file);
  assert.equal(elements['vocabulary-filename'].textContent, 'Selected: glossary.csv');
  assert.equal(elements['vocabulary-error'].hidden, true);

  assert.equal(fire(form, 'submit').prevented, false);
  page.handlers.pageshow({ persisted: false });
  assert.equal(button.disabled, true);
  assert.equal(fire(form, 'submit').prevented, true);
  page.handlers.pageshow({ persisted: true });
  assert.equal(button.disabled, false);
  assert.equal(fire(form, 'submit').prevented, false);
}
console.log('Glossary upload regression checks passed (picker, drop, validation, recovery, drag feedback, single submission)');
