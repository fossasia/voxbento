/**
 * Unit test for the CSV download on the admin Transcripts page (portal/static/js/room-transcripts.js).
 *
 * Run with: node tests/test_room_transcripts.mjs
 */
import assert from 'node:assert/strict';

// The script looks its elements up on import, so the page has to exist first.
class FakeElement {
  constructor() {
    this.dataset = {};
    this.handlers = {};
  }

  addEventListener(type, handler) { this.handlers[type] = handler; }
  append() {}
  replaceChildren() {}
  removeAttribute(name) { delete this[name]; }
}

const elements = {
  'transcript-viewer-container': new FakeElement(),
  transcript_lang_select: new FakeElement(),
  'refresh-transcripts-btn': new FakeElement(),
  'download-csv-btn': new FakeElement(),
};
Object.assign(elements['transcript-viewer-container'].dataset, { eventId: '1', roomId: '2' });

globalThis.document = {
  getElementById: (id) => elements[id],
  createElement: () => new FakeElement(),
};

const rows = [{ created_at: '2026-12-22T10:00:00+00:00', text: 'नमस्ते, "दुनिया"' }];
globalThis.fetch = async () => ({ ok: true, json: async () => rows });

let resolveBlob;
const downloaded = new Promise((resolve) => { resolveBlob = resolve; });
URL.createObjectURL = (blob) => {
  resolveBlob(blob);
  return 'blob:transcripts';
};
URL.revokeObjectURL = () => {};

await import('../portal/static/js/room-transcripts.js');
elements.transcript_lang_select.handlers.change({ target: { value: 'hi' } });

const bytes = Buffer.from(await (await downloaded).arrayBuffer());

// Excel reads a CSV without a byte order mark in the system code page, which garbles non-Latin text.
assert.deepEqual([...bytes.subarray(0, 3)], [0xef, 0xbb, 0xbf], 'the CSV starts with a UTF-8 BOM');
assert.equal(
  bytes.subarray(3).toString('utf8'),
  'Time,Text\n"2026-12-22T10:00:00+00:00","नमस्ते, ""दुनिया"""',
  'the BOM appears once and the rows are unchanged',
);

console.log('Room transcript CSV checks passed');
