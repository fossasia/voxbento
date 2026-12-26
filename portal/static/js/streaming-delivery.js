import { createDeliveryQueue, presentationDelay } from './program-delivery.js';

// Keep the established caption/atomic-frame queue unchanged. Chunked speech
// groups presentation timers by segment, including when the shared helper is cached.
export function createSpeechDeliveryQueue() {
  const legacy = createDeliveryQueue();
  const pending = new Map();
  const groups = new Map();
  const delivered = new Set();
  function remember(key) {
    delivered.add(key);
    if (delivered.size > 256) delivered.delete(delivered.values().next().value);
  }
  return {
    schedule(metadata, deliver) {
      if (!Number.isInteger(metadata.audio_chunk_index)) {
        legacy.schedule(metadata, deliver);
        return;
      }
      const key = metadata.seq;
      if (delivered.has(key)) { deliver(); return; }
      if (groups.has(key)) {
        groups.get(key).callbacks.push(deliver);
        return;
      }
      const delay = presentationDelay(metadata);
      if (!delay) { remember(key); deliver(); return; }
      if (pending.size >= 512) {
        const [oldest, group] = pending.entries().next().value;
        clearTimeout(oldest);
        pending.delete(oldest);
        groups.delete(group.key);
        console.warn('Program speech buffer full; dropped oldest pending segment');
      }
      const group = { key, callbacks: [deliver] };
      const timer = setTimeout(() => {
        pending.delete(timer);
        groups.delete(key);
        remember(key);
        group.callbacks.forEach(callback => callback());
      }, delay);
      pending.set(timer, group);
      groups.set(key, group);
    },
    reset() {
      legacy.reset();
      pending.forEach((_group, timer) => clearTimeout(timer));
      pending.clear();
      groups.clear();
      delivered.clear();
    },
  };
}
