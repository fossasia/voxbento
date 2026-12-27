// Run with node tests/test_embed_preview.js
'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');

for (const headless of [false, true]) {
  test(`matching preview clear restores accepted text (headless=${headless})`, async () => {
    const { initEmbedPlayer } = await import('../portal/static/js/embed-player.js');
    const config = {
      headless, audio_mode: 'whep', captions_enabled: true, caption_url: 'https://example.org/captions',
      source_lang_code: 'en', target_lang_code: 'en', target_origin: 'https://parent.example', allowed_origins: [],
    };
    const messages = [];
    let socket;
    const history = { children: [], appendChild(child) { this.children.push(child); } };
    const current = { textContent: '' };
    const elements = {
      'embed-config': { textContent: JSON.stringify(config) },
      'captions-box': { classList: { add() {}, remove() {} } },
      'embed-caption-history': history,
      'embed-caption-current': current,
    };
    initEmbedPlayer({
      document: { getElementById: (id) => elements[id], createElement: () => ({}) },
      window: {
        location: new URL(config.caption_url), setTimeout, clearTimeout, addEventListener() {},
        parent: { postMessage(event, origin) {
          assert.equal(origin, config.target_origin);
          messages.push(event.payload);
        } },
      },
      createWhepClient: () => ({ start() {} }),
      WebSocket: class { constructor() { socket = this; } },
    });

    const send = (status, text, preview_id) =>
      socket.onmessage({ data: JSON.stringify({ type: 'caption', status, text, preview_id }) });
    const displayed = () => headless ? messages.at(-1).text :
      [...history.children, current].map((node) => node.textContent).filter(Boolean).join(' ');
    send('final', 'earlier');
    send('partial', 'accepted');
    send('partial', 'accepted guess', 'p');
    send('clear', '', 'unrelated');
    assert.equal(displayed(), 'earlier accepted guess');
    send('clear', '', 'p');
    assert.equal(displayed(), 'earlier accepted');
    if (headless) {
      assert.equal(messages.at(-1).raw_status, 'clear');
      assert.equal(messages.at(-1).raw_text, '');
      send('partial', 'accepted guess', 'p2');
      socket.onmessage({ data: JSON.stringify({ type: 'translated_caption', text: 'translated' }) });
      send('clear', '', 'p2');
      assert.equal(displayed(), 'earlier translated accepted');
    }
    send('partial', 'newer');
    send('clear', '', 'p');
    assert.equal(displayed(), headless ? 'earlier translated newer' : 'earlier newer');
    send('clear', '');
    assert.equal(displayed(), headless ? '' : 'earlier');

    if (headless) {
      const receive = (data) => socket.onmessage({ data: JSON.stringify(data) });
      const source = { type: 'caption', status: 'partial', segment_id: 's2', text: 'accepted' };
      const translation = { type: 'translated_caption', segment_id: 's1', text: 'prior' };
      receive(source);
      receive({ ...source, preview_id: 'p3', text: 'accepted guess' });
      receive(translation);
      assert.equal(displayed(), 'prior accepted guess');
      assert.equal(messages.at(-1).raw_text, 'prior');
      assert.equal(messages.at(-1).raw_status, 'final');
      send('clear', '', 'p3');
      assert.equal(displayed(), 'prior accepted');
      receive({ ...translation, segment_id: 's0', text: 'older' });
      assert.equal(displayed(), 'prior older accepted');
      receive({ ...source, preview_id: 'p4', text: 'new guess' });
      receive({ ...translation, segment_id: 's2', text: 'done' });
      send('clear', '', 'p4');
      assert.equal(displayed(), 'older done');
    }
  });
}
