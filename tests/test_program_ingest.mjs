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
    this.classList = { add() {}, remove() {}, toggle() {} };
  }

  addEventListener(type, handler) { (this.handlers[type] ||= []).push(handler); }
  dispatchEvent(event) { (this.handlers[event.type] || []).forEach((handler) => handler(event)); }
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
    radio.closest = () => option;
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

  const card = get('program-ingest');
  card.dataset.url = '/status';
  const modeInputs = 'input[name="program-mode"]';
  card.querySelectorAll = (selector) => (selector === modeInputs ? group : []);
  card.querySelector = (selector) => {
    if (selector === `${modeInputs}:checked`) return group.find((radio) => radio.checked) || null;
    const byValue = selector.match(/^input\[name="program-mode"\]\[value="(.+)"\]$/);
    return byValue ? radios[byValue[1]] : new El(selector);
  };

  // Each status request waits until the test answers it, so answers can come in any order.
  const requests = [];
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
    fetch: () => new Promise((resolve) => requests.push(resolve)),
    setInterval: (fn) => { tick = fn; return 1; },
    clearInterval() {},
  });
  vm.runInContext(source, context);
  const answer = (index, data) => requests[index]({ ok: true, json: async () => data });
  return { radios, relayNote: get('program-relay-unavailable'), answer, tick: () => tick() };
}

// A mode the server cannot run is left out of the picker, and its note is ready.
{
  const p = page();
  p.answer(0, status({ relay_available: false }));
  await flush();
  assert.equal(p.radios.rtmps_relay.option.hidden, true);
  assert.equal(p.radios.rtmps_relay.disabled, true);
  assert.equal(p.relayNote.hidden, false);
  assert.equal(p.radios.rtmps.option.hidden, false);
  assert.equal(p.radios.rtmps.disabled, false);
  assert.equal(p.radios.whip.option.hidden, false);
}

// A room already saved to a mode the server no longer runs keeps it, chosen and disabled, with its note.
{
  const p = page();
  p.answer(0, status({ enabled: true, mode: 'rtmps_relay', relay_available: false }));
  await flush();
  assert.equal(p.radios.rtmps_relay.option.hidden, false);
  assert.equal(p.radios.rtmps_relay.disabled, true);
  assert.equal(p.radios.rtmps_relay.checked, true);
  assert.equal(p.relayNote.hidden, false);
}

// A mode the owner picked but did not save goes back to the default when the server stops offering it.
{
  const p = page();
  p.answer(0, status());
  await flush();
  p.radios.rtmps_relay.checked = true;
  p.radios.rtmps_relay.dispatchEvent({ type: 'change' });
  p.tick();
  p.answer(1, status({ relay_available: false }));
  await flush();
  assert.equal(p.radios.rtmps_relay.option.hidden, true);
  assert.equal(p.radios.rtmps_relay.checked, false);
  assert.equal(p.radios.whip.checked, true);
}

// A status check that finishes after a newer one does not undo it.
{
  const p = page();
  p.tick();
  p.answer(1, status({ relay_available: false }));
  await flush();
  assert.equal(p.radios.rtmps_relay.option.hidden, true);
  p.answer(0, status());
  await flush();
  assert.equal(p.radios.rtmps_relay.option.hidden, true);
  assert.equal(p.radios.rtmps_relay.disabled, true);
}

console.log('program-ingest.js: ok');
