/**
 * Mission Control's "Listen in" player marks itself as staff monitoring (#1166).
 *
 * Run with: node tests/test_mission_control_monitor.js
 *
 * Runs the real script against a minimal DOM, moves a booth's volume slider and
 * checks the WHEP URL the player starts with, so the event's listening time
 * (portal/usage.py) leaves Mission Control out.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

let passed = 0;
let failed = 0;

function assert(condition, message) {
  if (!condition) {
    console.error('  FAIL: ' + message);
    failed++;
  } else {
    console.log('  PASS: ' + message);
    passed++;
  }
}

const byId = new Map();

class FakeElement {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.style = {};
    this.classList = { add() {}, remove() {}, toggle() {}, contains: () => false };
    this.textContent = '';
    this.innerHTML = '';
    this._id = '';
  }
  get id() {
    return this._id;
  }
  set id(value) {
    this._id = value;
    byId.set(value, this);
  }
  append(...nodes) {
    this.children.push(...nodes);
  }
  appendChild(node) {
    this.children.push(node);
    return node;
  }
  replaceChildren(...nodes) {
    this.children = nodes;
  }
  prepend(...nodes) {
    this.children.unshift(...nodes);
  }
  remove() {}
  setAttribute() {}
  removeAttribute() {}
  focus() {}
  querySelector() {
    return null;
  }
  querySelectorAll() {
    return [];
  }
  contains(node) {
    return node === this || this.children.some((child) => child instanceof FakeElement && child.contains(node));
  }
  addEventListener(type, handler) {
    (this.listeners[type] = this.listeners[type] || []).push(handler);
  }
  fire(type, event) {
    (this.listeners[type] || []).forEach((handler) => handler(event));
  }
}

const booth = { booth_id: 'conf-4-de', room_id: 4, language_code: 'de', mediamtx_path: 'conf/4/de', participants: [] };
const root = new FakeElement('div');
root.dataset.config = JSON.stringify({ eventSlug: 'conf', whipBase: 'https://media.example', rooms: [], booths: [booth] });
root.id = 'mission-control';
new FakeElement('div').id = 'rooms-container';

const body = new FakeElement('body');
const started = [];
let stopped = 0;

class FakeWebSocket {
  constructor() {
    this.readyState = 0;
  }
  addEventListener() {}
  send() {}
  close() {}
}
FakeWebSocket.OPEN = 1;

const window = {
  location: { protocol: 'https:', host: 'portal.example' },
  createWhepClient: () => ({
    start: (options) => started.push(options),
    stop: () => stopped++,
  }),
};

const document = {
  readyState: 'complete',
  body,
  activeElement: body,
  createElement: (tag) => new FakeElement(tag),
  getElementById: (id) => byId.get(id) || null,
  querySelector: () => null,
  addEventListener() {},
};

async function main() {
  const { createBackoff, finalCloseMessage } = await import('../portal/static/js/booth-reconnect.js');
  const { TRANSLATION_STATES, translationSummary } = await import('../portal/static/js/translation-health.js');

  const context = vm.createContext({
    window,
    document,
    WebSocket: FakeWebSocket,
    createBackoff,
    finalCloseMessage,
    TRANSLATION_STATES,
    translationSummary,
    confirmChange: async () => true,
    fetch: () => new Promise(() => {}),
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    console,
  });
  const source = fs
    .readFileSync(path.join(__dirname, '../portal/static/js/mission-control.js'), 'utf8')
    .replace(/^import .* from '\.\/booth-reconnect\.js';\r?\n/m, '')
    .replace(/^import .* from '\.\/confirm-dialog\.js';\r?\n/m, '')
    .replace(/^import .* from '\.\/translation-health\.js';\r?\n/m, '');
  vm.runInContext(source, context);

  const slider = byId.get('mc-vol-conf-4-de');
  assert(slider !== undefined, 'the booth card has a Listen in slider');

  slider.fire('change', { target: { value: '60' } });
  assert(started.length === 1, 'moving the slider up starts one player');
  assert(
    started[0] && started[0].whepUrl === 'https://media.example/conf/4/de/whep?monitor=1',
    'the player is marked as staff monitoring: ' + (started[0] && started[0].whepUrl),
  );

  slider.fire('change', { target: { value: '30' } });
  assert(started.length === 1, 'changing the volume keeps the same player');

  slider.fire('change', { target: { value: '0' } });
  assert(stopped === 1, 'moving the slider to zero stops the player');

  console.log(`\nTests completed: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
