// Run with node tests/test_embed_preview.js
'use strict';

const assert = require('node:assert/strict');
const path = require('node:path');
const config = { headless: true, captions_enabled: true, caption_url: 'https://example.org/captions' };
const messages = [];
let socket;
globalThis.document = {
  addEventListener: (_, ready) => ready(),
  getElementById: () => ({ textContent: JSON.stringify(config), addEventListener() {} }),
};
globalThis.window = {
  location: new URL(config.caption_url),
  parent: { postMessage: (event) => messages.push(event.payload.text) },
  addEventListener() {},
};
globalThis.createWhepClient = () => ({ start() {} });
globalThis.WebSocket = class { constructor() { socket = this; } };
require(path.resolve(__dirname, '../portal/static/js/embed-player.js'));

const send = (status, text, preview_id) =>
  socket.onmessage({ data: JSON.stringify({ type: 'caption', status, text, preview_id }) });
send('final', 'earlier');
send('partial', 'accepted');
send('partial', 'accepted guess', 'p');
send('clear', '', 'p');
assert.equal(messages.at(-1), 'earlier accepted');
send('partial', 'newer');
send('clear', '', 'p');
assert.equal(messages.at(-1), 'earlier newer');
send('clear', '');
assert.equal(messages.at(-1), '');
console.log('Headless embed retains accepted text and honors legacy clears');
