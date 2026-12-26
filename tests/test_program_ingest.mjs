import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

// The streaming-software card's status check (portal/static/js/program-ingest.js): which modes the picker
// offers, against a small fake DOM.
const source = readFileSync(new URL('../portal/static/js/program-ingest.js', import.meta.url), 'utf8');
const flush = async () => { for (let i = 0; i < 20; i += 1) await new Promise(setImmediate); };

class El {
  constructor(name) {
    this.name = name;
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.dataset = {};
    this.handlers = {};
    const classes = new Set();
    this.classes = classes;
    this.classList = {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      toggle: (name, force) => { if (force) classes.add(name); else classes.delete(name); },
    };
  }

  addEventListener(type, handler) { (this.handlers[type] ||= []).push(handler); }
  dispatchEvent(event) {
    if (event.type === 'click' && this.disabled) return;
    (this.handlers[event.type] || []).forEach((handler) => handler(event));
  }
  querySelector() { return new El('child'); }
  querySelectorAll() { return []; }
  replaceChildren() {}
  reportValidity() { return true; }
}

function status(overrides = {}) {
  return {
    enabled: false, mode: 'whip', state: 'disabled', reason: '', codecs: [], available: true,
    relay_available: true, rtmps_available: true, relay_service_down: false, credential_present: false,
    endpoint: 'https://example.test/whip', rtmps_server: 'rtmps://example.test',
    last_connected_at: null, last_disconnected_at: null, expires_at: null, warnings: [],
    health: { ingest: { state: 'idle' }, relay: { state: 'idle' }, processing: { state: 'idle' } },
    destination: { configured: false }, ...overrides,
  };
}

function page() {
  const elements = new Map();
  const get = (id) => { if (!elements.has(id)) elements.set(id, new El(id)); return elements.get(id); };

  // Like a browser radio group: checking one unchecks the others.
  const radios = {};
  ['whip', 'rtmps', 'rtmps_relay'].forEach((value) => { radios[value] = Object.assign(new El(value), { value }); });
  const group = Object.values(radios);
  group.forEach((radio) => {
    let checked = false;
    // The label the radio sits in, which the card leaves out when the server cannot run the mode.
    const option = new El(`option-${radio.value}`);
    radio.option = option;
    radio.closest = (selector) => (selector === '.program-mode-option' ? option : null);
    Object.defineProperty(radio, 'checked', {
      get: () => checked,
      set: (value) => {
        if (value) group.forEach((other) => { if (other !== radio) other.checked = false; });
        checked = value;
      },
    });
  });
  radios.whip.checked = true;
  elements.set('program-mode-relay', radios.rtmps_relay);
  elements.set('program-mode-rtmps', radios.rtmps);

  const picker = new El('picker');
  // The note starts hidden, as in the template.
  get('program-mode-note').hidden = true;
  const card = get('program-ingest');
  card.dataset.url = '/status';
  const modeInputs = 'input[name="program-mode"]';
  const panels = ['whip', 'rtmps rtmps_relay', 'whip rtmps rtmps_relay'].map(
    (modes) => Object.assign(new El(modes), { dataset: { modePanel: modes } }),
  );
  const buttons = ['disable', 'sync', 'enable', 'rotate'].map(
    (action) => Object.assign(new El(action), { dataset: { ingestAction: action } }),
  );
  card.querySelectorAll = (selector) => {
    if (selector === '[data-ingest-action]') return buttons;
    if (selector === modeInputs) return group;
    return selector === '[data-mode-panel]' ? panels : [];
  };
  card.querySelector = (selector) => {
    if (selector === `${modeInputs}:checked`) return group.find((radio) => radio.checked) || null;
    if (selector === '.program-mode-picker') return picker;
    const byValue = selector.match(/^input\[name="program-mode"\]\[value="(.+)"\]$/);
    return byValue ? radios[byValue[1]] : new El(selector);
  };

  // Each status request waits until the test answers it, so answers can come in any order.
  const requests = [];
  const posted = [];
  let tick = null;
  const context = vm.createContext({
    document: {
      hidden: false,
      getElementById: get,
      querySelector: () => null,
      createElement: (tag) => new El(tag),
    },
    window: { addEventListener() {}, setTimeout, confirm: () => true },
    navigator: {},
    console: { error() {}, debug() {} },
    CustomEvent: class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } },
    fetch: (url, options = {}) => new Promise((resolve) => {
      if (options.method === 'POST') posted.push(JSON.parse(options.body));
      requests.push(resolve);
    }),
    setInterval: (fn) => { tick = fn; return 1; },
    clearInterval() {},
  });
  vm.runInContext(source, context);
  const answer = (index, data) => requests[index]({ ok: true, json: async () => data });
  return { radios, picker, panels, buttons, posted, note: get('program-mode-note'), answer, tick: () => tick() };
}

const hiddenModes = (p) => Object.keys(p.radios).filter((mode) => p.radios[mode].option.hidden);

// Every mode is shown when the server offers every mode.
{
  const p = page();
  p.answer(0, status());
  await flush();
  assert.deepEqual(hiddenModes(p), []);
  assert.equal(p.picker.classes.has('is-empty'), false);
  assert.equal(p.note.hidden, true);
}

// A mode the server cannot run is not shown, and nothing else is affected.
{
  const p = page();
  p.answer(0, status({ relay_available: false }));
  await flush();
  assert.deepEqual(hiddenModes(p), ['rtmps_relay']);
  assert.equal(p.radios.rtmps_relay.disabled, true);
  assert.equal(p.radios.rtmps.disabled, false);
  assert.equal(p.radios.whip.checked, true);
}

// A room saved to a mode the server no longer runs does not get that mode shown or chosen.
{
  const p = page();
  p.answer(0, status({ enabled: true, mode: 'rtmps_relay', relay_available: false }));
  await flush();
  assert.deepEqual(hiddenModes(p), ['rtmps_relay']);
  assert.equal(p.radios.rtmps_relay.checked, false);
  assert.equal(p.radios.whip.checked, true);
  // The owner is told why the room's mode is not the one selected.
  assert.equal(p.note.hidden, false);
  assert.match(p.note.textContent, /VoxBento forwarding to YouTube isn't available on this server, so OBS streaming to YouTube itself is selected/);
}

// A room saved to a mode the server runs gets it chosen.
{
  const p = page();
  p.answer(0, status({ enabled: true, mode: 'rtmps' }));
  await flush();
  assert.equal(p.radios.rtmps.checked, true);
}

// A mode the owner picked goes back to the default, with a note, when the server stops offering it.
{
  const p = page();
  p.answer(0, status());
  await flush();
  p.radios.rtmps_relay.checked = true;
  p.radios.rtmps_relay.dispatchEvent({ type: 'change' });
  p.tick();
  p.answer(1, status({ relay_available: false }));
  await flush();
  assert.equal(p.radios.rtmps_relay.checked, false);
  assert.equal(p.radios.whip.checked, true);
  assert.equal(p.note.hidden, false);
  assert.match(p.note.textContent, /VoxBento forwarding to YouTube isn't available on this server/);
  assert.match(p.note.textContent, /OBS streaming to YouTube itself is selected/);
  // Choosing again clears the note.
  p.radios.rtmps.checked = true;
  p.radios.rtmps.dispatchEvent({ type: 'change' });
  assert.equal(p.note.hidden, true);
}

// With program ingest off, no mode is offered: all are hidden, nothing is chosen, and the empty picker goes.
{
  const p = page();
  p.answer(0, status({ available: false, relay_available: false, rtmps_available: false }));
  await flush();
  assert.deepEqual(hiddenModes(p), ['whip', 'rtmps', 'rtmps_relay']);
  assert.equal(p.radios.whip.checked, false);
  assert.equal(p.picker.classes.has('is-empty'), true);
  assert.equal(p.note.hidden, true);
  // It comes back when the server turns ingest on.
  p.tick();
  p.answer(1, status());
  await flush();
  assert.deepEqual(hiddenModes(p), []);
  assert.equal(p.picker.classes.has('is-empty'), false);
}

// A status check that finishes after a newer one does not undo it.
{
  const p = page();
  p.tick();
  p.answer(1, status({ relay_available: false }));
  await flush();
  assert.deepEqual(hiddenModes(p), ['rtmps_relay']);
  p.answer(0, status());
  await flush();
  assert.deepEqual(hiddenModes(p), ['rtmps_relay']);
  assert.equal(p.radios.rtmps_relay.disabled, true);
}

// Program ingest off clears every choice. When it comes back, one mode is chosen again, without a note:
// the owner had chosen nothing, so there is nothing to explain.
{
  const p = page();
  p.answer(0, status({ available: false, relay_available: false, rtmps_available: false }));
  await flush();
  assert.equal(Object.values(p.radios).filter((radio) => radio.checked).length, 0);
  p.tick();
  p.answer(1, status());
  await flush();
  assert.deepEqual(Object.keys(p.radios).filter((mode) => p.radios[mode].checked), ['whip']);
  assert.equal(p.note.hidden, true);
}

// The fallback note goes as soon as the mode it names is no longer the selected one.
{
  const p = page();
  p.answer(0, status());
  await flush();
  p.radios.rtmps_relay.checked = true;
  p.radios.rtmps_relay.dispatchEvent({ type: 'change' });
  p.tick();
  p.answer(1, status({ relay_available: false }));
  await flush();
  assert.equal(p.radios.whip.checked, true);
  assert.equal(p.note.hidden, false);
  p.tick();
  p.answer(2, status({ available: false, relay_available: false, rtmps_available: false }));
  await flush();
  assert.equal(p.radios.whip.checked, false);
  assert.equal(p.note.hidden, true);
}

// With no mode on offer, no connection instructions are shown, WHIP included (#1448 review).
{
  const p = page();
  p.answer(0, status({ available: false, relay_available: false, rtmps_available: false }));
  await flush();
  assert.deepEqual(p.panels.filter((panel) => !panel.hidden).map((panel) => panel.dataset.modePanel), []);
  p.tick();
  p.answer(1, status());
  await flush();
  assert.deepEqual(p.panels.filter((panel) => !panel.hidden).map((panel) => panel.dataset.modePanel),
    ['whip', 'whip rtmps rtmps_relay']);
}

// With no mode on offer, actions that do not need one still reach the server: an empty mode is a 422.
{
  const p = page();
  p.answer(0, status({ enabled: true, available: false, relay_available: false, rtmps_available: false }));
  await flush();
  const usable = p.buttons.filter((item) => !item.disabled && item.dataset.ingestAction !== 'enable');
  assert.deepEqual(usable.map((item) => item.dataset.ingestAction), ['disable', 'sync']);
  for (const button of usable) {
    button.dispatchEvent({ type: 'click' });
    await flush();
    assert.equal(p.posted.at(-1).action, button.dataset.ingestAction);
    assert.equal('mode' in p.posted.at(-1), false);
    p.answer(p.posted.length * 2 - 1, {});
    await flush();
    p.answer(p.posted.length * 2, status({ enabled: true, available: false, relay_available: false, rtmps_available: false }));
    await flush();
  }
}

// A status check already on its way when an action starts is dropped.
{
  const p = page();
  p.answer(0, status({ enabled: true }));
  await flush();
  p.tick();
  p.buttons[0].dispatchEvent({ type: 'click' });
  await flush();
  p.answer(1, status({ relay_available: false }));
  await flush();
  assert.deepEqual(hiddenModes(p), []);
}

// Rotate would issue a credential for the saved mode, so it is off when the server cannot run that mode.
{
  const p = page();
  p.answer(0, status({ enabled: true, mode: 'rtmps_relay', relay_available: false }));
  await flush();
  const rotate = p.buttons.find((button) => button.dataset.ingestAction === 'rotate');
  assert.equal(rotate.disabled, true);
  p.tick();
  p.answer(1, status({ enabled: true, mode: 'rtmps_relay' }));
  await flush();
  assert.equal(rotate.disabled, false);
}

// A picked mode survives a spell with nothing on offer: it is selected again, or the fallback is explained.
{
  const none = { available: false, relay_available: false, rtmps_available: false };
  for (const [back, selected, noted] of [[{}, 'rtmps', false], [{ rtmps_available: false }, 'whip', true]]) {
    const p = page();
    p.answer(0, status());
    await flush();
    p.radios.rtmps.checked = true;
    p.radios.rtmps.dispatchEvent({ type: 'change' });
    p.tick();
    p.answer(1, status(none));
    await flush();
    p.tick();
    p.answer(2, status(back));
    await flush();
    assert.equal(p.radios[selected].checked, true);
    assert.equal(p.note.hidden, !noted);
  }
}

// The whole connect step is a mode panel, so it goes with the rest of the instructions.
const template = readFileSync(new URL('../portal/templates/admin/_program_ingest.html', import.meta.url), 'utf8');
assert.match(template, /<div class='program-setup-step' [^>]*data-mode-panel='whip rtmps rtmps_relay'>(?:(?!program-setup-step')[\s\S])*?id='program-connect-title'/);

console.log('program-ingest.js: ok');
