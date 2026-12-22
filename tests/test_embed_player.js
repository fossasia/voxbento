/**
 * Unit tests for the embed player caption handler (portal/static/js/embed-player.js).
 *
 * Run with: node tests/test_embed_player.js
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

const scriptCode = fs.readFileSync(
  path.join(__dirname, '..', 'portal', 'static', 'js', 'embed-player.js'),
  'utf8'
);

function createEmbedHarness(configOverrides = {}) {
  const config = {
    whep_url: 'http://localhost:8889/demo/1/floor/whep',
    caption_url: 'wss://voxbento.com/ws/captions/demo-1-es',
    captions_enabled: true,
    token: 'embed.jwt.token',
    source_lang_code: 'floor',
    target_lang_code: 'es',
    headless: false,
    target_origin: '*',
    allowed_origins: [],
    audio_delay_ms: 0,
    ...configOverrides,
  };

  let activeWs = null;
  const postedMessages = [];

  class FakeWebSocket {
    constructor(url) {
      this.url = url;
      activeWs = this;
    }
  }

  function makeElement(id) {
    return {
      id,
      textContent: '',
      className: '',
      disabled: false,
      children: [],
      scrollHeight: 0,
      scrollTop: 0,
      clientHeight: 100,
      style: {},
      classList: { add() {}, remove() {} },
      addEventListener() {},
      appendChild(child) {
        this.children.push(child);
      },
      removeChild(child) {
        const idx = this.children.indexOf(child);
        if (idx !== -1) this.children.splice(idx, 1);
      },
      get firstChild() {
        return this.children[0] || null;
      },
    };
  }

  const elements = {
    'embed-config': { textContent: JSON.stringify(config) },
    'embed-audio': makeElement('embed-audio'),
    'play-btn': makeElement('play-btn'),
    'status-dot': makeElement('status-dot'),
    'status-text': makeElement('status-text'),
    'captions-box': makeElement('captions-box'),
    'embed-caption-history': makeElement('embed-caption-history'),
    'embed-caption-current': makeElement('embed-caption-current'),
    'embed-caption-placeholder': makeElement('embed-caption-placeholder'),
  };

  let domReadyHandler = null;
  const windowObj = {
    location: { protocol: 'http:', host: '127.0.0.1:8000' },
    parent: {
      postMessage(msg, origin) {
        postedMessages.push({ msg, origin });
      },
    },
    WhepListener: function FakeWhepListener() {
      this.start = () => {};
    },
    addEventListener() {},
  };

  const sandbox = {
    window: windowObj,
    document: {
      getElementById(id) {
        return elements[id] || null;
      },
      createElement(tag) {
        return makeElement(tag);
      },
      addEventListener(evt, fn) {
        if (evt === 'DOMContentLoaded') domReadyHandler = fn;
      },
    },
    WebSocket: FakeWebSocket,
    createWhepClient: () => ({ start() {}, stop() {} }),
    URL,
    console,
    setTimeout,
    clearTimeout,
  };
  sandbox.self = windowObj;

  vm.runInNewContext(scriptCode, sandbox);
  if (domReadyHandler) domReadyHandler();

  return {
    ws: activeWs,
    elements,
    postedMessages,
    sendFrame(payload) {
      activeWs.onmessage({ data: JSON.stringify(payload) });
    },
  };
}

console.log('\n── Visible UI: translated_caption and normalized same-language captions ──');
{
  const h = createEmbedHarness({ source_lang_code: 'floor', target_lang_code: 'es', headless: false });
  assert(
    h.ws && h.ws.url === 'ws://127.0.0.1:8000/ws/captions/demo-1-es?token=embed.jwt.token',
    'connects to target language caption booth URL'
  );

  h.sendFrame({ type: 'caption', status: 'final', text: 'Source should be ignored' });
  assert(
    h.elements['embed-caption-history'].children.length === 0,
    'visible translating mode ignores source caption frames'
  );

  h.sendFrame({ type: 'translated_caption', status: 'final', text: 'Hola desde VoxBento', segment_id: 's1', seq: 1 });
  assert(
    h.elements['embed-caption-history'].children.length === 1 &&
      h.elements['embed-caption-history'].children[0].textContent === 'Hola desde VoxBento',
    'visible translating mode renders translated_caption frames without language_code'
  );

  h.sendFrame({ type: 'translation', language_code: 'es', text: 'Con idioma', segment_id: 's2' });
  h.sendFrame({ type: 'translation', text: 'Sin idioma', segment_id: 's3' });
  h.sendFrame({ type: 'translation', language_code: 'fr', text: 'Debe ignorarse', segment_id: 's4' });
  assert(
    h.elements['embed-caption-history'].children.length === 3 &&
      h.elements['embed-caption-history'].children[1].textContent === 'Con idioma' &&
      h.elements['embed-caption-history'].children[2].textContent === 'Sin idioma',
    'visible translating mode accepts matching/missing language_code translation frames and ignores mismatched'
  );
}

{
  const h = createEmbedHarness({
    caption_url: 'wss://voxbento.com/ws/captions/demo-1-en',
    source_lang_code: 'EN',
    target_lang_code: 'en',
    headless: false,
  });
  h.sendFrame({ type: 'caption', status: 'final', text: 'Normalized source caption' });
  assert(
    h.elements['embed-caption-history'].children.length === 1 &&
      h.elements['embed-caption-history'].children[0].textContent === 'Normalized source caption',
    'case-only source/target difference keeps normal source caption frames in visible mode'
  );
}

console.log('\n── Headless mode: translated_caption, translation, clear, and deduplication ──');
{
  const h = createEmbedHarness({ source_lang_code: 'floor', target_lang_code: 'es', headless: true });
  h.sendFrame({ type: 'translated_caption', status: 'final', text: 'Hola mundo', segment_id: 'seg-1', seq: 1 });
  assert(h.postedMessages.length === 1, 'headless translating mode emits postMessage for translated_caption');
  assert(
    h.postedMessages[0].msg.payload.text === 'Hola mundo' &&
      h.postedMessages[0].msg.payload.language === 'es' &&
      h.postedMessages[0].msg.payload.msg_type === 'translated_caption',
    'headless translating postMessage uses target language fallback and text'
  );

  h.sendFrame({ type: 'translation', language_code: 'ES', text: 'Segundo', segment_id: 'seg-2' });
  h.sendFrame({ type: 'translation', language_code: 'de', text: 'Ignored', segment_id: 'seg-3' });
  assert(
    h.postedMessages.length === 2 &&
      h.postedMessages[1].msg.payload.language === 'es' &&
      h.postedMessages[1].msg.payload.text === 'Hola mundo Segundo',
    'headless translating mode prefers normalized frame language_code and ignores mismatched translation frames'
  );

  h.sendFrame({ type: 'translated_caption', status: 'clear', text: '' });
  assert(
    h.postedMessages.length === 3 && h.postedMessages[2].msg.payload.text === '',
    'clear status resets headless displayText to empty string'
  );
}

{
  const h = createEmbedHarness({
    caption_url: 'wss://voxbento.com/ws/captions/demo-1-en',
    source_lang_code: 'EN',
    target_lang_code: ' en ',
    headless: true,
  });

  h.sendFrame({ type: 'caption', status: 'final', text: 'First', segment_id: 'seg-a', seq: 1 });
  h.sendFrame({ type: 'caption', status: 'final', text: 'Second', segment_id: 'seg-b', seq: 2 });
  // Duplicate translated_caption for seg-b must be suppressed and must not evict 'First'
  h.sendFrame({ type: 'translated_caption', status: 'final', text: 'Second', segment_id: 'seg-b', seq: 2 });

  assert(
    h.postedMessages.length === 2,
    'duplicate final segment_id across caption and translated_caption is suppressed'
  );
  assert(
    h.postedMessages[1].msg.payload.text === 'First Second',
    'distinct segments append and duplicate does not evict earlier history'
  );

  // seq-only deduplication and seq: prefix isolation from segment_id
  h.sendFrame({ type: 'caption', status: 'final', text: 'SeqOnly', seq: 42 });
  h.sendFrame({ type: 'translated_caption', status: 'final', text: 'SeqOnly', seq: 42 });
  h.sendFrame({ type: 'caption', status: 'final', text: 'Seg42', segment_id: '42' });
  assert(
    h.postedMessages.length === 4 && h.postedMessages[3].msg.payload.text === 'SeqOnly Seg42',
    'seq-only duplicates are suppressed while segment_id "42" remains distinct from seq:42'
  );

  // Messages without segment_id or seq are not deduplicated even when repeated
  h.sendFrame({ type: 'caption', status: 'final', text: 'NoId' });
  h.sendFrame({ type: 'caption', status: 'final', text: 'NoId' });
  assert(
    h.postedMessages.length === 6 && h.postedMessages[5].msg.payload.text === 'NoId NoId',
    'repeated final frames without segment_id or seq are not deduplicated'
  );

  // 50-key cap: pushing 51 keys keeps key #2 ('cap-2') but evicts key #1 ('cap-1')
  for (let i = 1; i <= 51; i++) {
    h.sendFrame({ type: 'caption', status: 'final', text: `K${i}`, segment_id: `cap-${i}` });
  }
  const countBefore = h.postedMessages.length;
  h.sendFrame({ type: 'caption', status: 'final', text: 'K2', segment_id: 'cap-2' });
  assert(h.postedMessages.length === countBefore, 'key within 50-key cap is still deduplicated');
  h.sendFrame({ type: 'caption', status: 'final', text: 'K1-again', segment_id: 'cap-1' });
  assert(h.postedMessages.length === countBefore + 1, 'key evicted past 50-key cap is accepted again');
}

console.log(`\n${passed} passed, ${failed} failed\n`);
if (failed > 0) process.exit(1);
