import assert from 'node:assert/strict';
import { createDeliveryQueue, presentationDelay } from '../portal/static/js/program-delivery.js';
import { createSpeechDeliveryQueue } from '../portal/static/js/streaming-delivery.js';

const timers = new Map();
const realSetTimeout = globalThis.setTimeout;
const realClearTimeout = globalThis.clearTimeout;
globalThis.setTimeout = (callback, delay) => {
  const timer = Symbol();
  timers.set(timer, { callback, delay });
  return timer;
};
globalThis.clearTimeout = timer => timers.delete(timer);

try {
  assert.equal(presentationDelay({source_received_at_ms: 1000, server_sent_at_ms: 2000, sync_offset_ms: 4000}), 3000);
  const metadata = {source_received_at_ms: 1000, server_sent_at_ms: 2000, sync_offset_ms: 120000, seq: 1, audio_chunk_index: 0};
  const queue = createSpeechDeliveryQueue();
  const received = [];
  for (let i = 0; i < 1000; i++) queue.schedule(metadata, () => received.push(i));
  assert.equal(timers.size, 1, 'a delayed streamed sentence uses one presentation timer');
  assert.equal(received.length, 0, 'PCM stays delayed until presentation time');
  const [timer, pending] = timers.entries().next().value;
  timers.delete(timer);
  pending.callback();
  assert.deepEqual(received, Array.from({length: 1000}, (_, i) => i), 'no delayed PCM callback is dropped or reordered');
  queue.schedule(metadata, () => received.push(1000));
  assert.equal(received.at(-1), 1000, 'a later chunk of released speech does not incur another presentation delay');
  assert.equal(timers.size, 0);
  queue.schedule({...metadata, seq: 2}, () => received.push(2000));
  queue.reset();
  assert.equal(timers.size, 0, 'switching channels cancels the grouped presentation');
  queue.schedule(metadata, () => received.push(3000));
  assert.equal(timers.size, 1, 'reset also clears released segment identities');
  queue.reset();
  const captions = createDeliveryQueue();
  captions.schedule(metadata, () => {});
  captions.schedule(metadata, () => {});
  assert.equal(timers.size, 2, 'ordinary captions retain independent presentation timers');
  captions.reset();
  console.log('PASS: grouped delayed PCM preserves 1,000 callbacks; reset and default caption timing verified');
} finally {
  globalThis.setTimeout = realSetTimeout;
  globalThis.clearTimeout = realClearTimeout;
}
