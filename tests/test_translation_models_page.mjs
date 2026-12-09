import assert from 'node:assert/strict';

import { progressText, showProgress, watchDownloads } from '../portal/static/js/translation-models.js';

class FakeCell {
  constructor(model, status) {
    this.dataset = { model, status };
    this.bar = { value: 0 };
    this.text = { textContent: '' };
    this.refresh = { hidden: false };
  }

  querySelector(selector) {
    return { progress: this.bar, '[data-progress-text]': this.text, '[data-refresh]': this.refresh }[selector] ?? null;
  }
}

function page(cells) {
  return { querySelectorAll: () => cells.filter((cell) => cell.dataset.status === 'downloading') };
}

function answers(...bodies) {
  const queue = [...bodies];
  return async () => {
    const body = queue.length > 1 ? queue.shift() : queue[0];
    return body instanceof Error ? { ok: false, status: 500 } : { ok: true, json: async () => body };
  };
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 30));
const quiet = console.warn;

assert.equal(progressText({ percent: 42, rate_mb: 3.5 }), '42% · 3.5 MB/s');
assert.equal(progressText({ percent: 7, rate_mb: 0 }), '7%');
assert.equal(progressText(), '0%');

{
  const cell = new FakeCell('m2m100_418M', 'downloading');
  assert.equal(showProgress(cell, { status: 'downloading', percent: 64, rate_mb: 12.1 }), true);
  assert.equal(cell.bar.value, 64);
  assert.equal(cell.text.textContent, '64% · 12.1 MB/s');
  assert.equal(showProgress(cell, { status: 'completed' }), false);
  assert.equal(showProgress(cell, undefined), false);
}

{
  const cells = [new FakeCell('nllb-200-distilled-600M', 'completed')];
  assert.equal(watchDownloads(page(cells), { fetchFn: () => assert.fail('nothing is downloading') }), null);
}

{
  const cell = new FakeCell('m2m100_418M', 'downloading');
  let reloads = 0;
  const timer = watchDownloads(page([cell]), {
    fetchFn: answers(
      { models: { m2m100_418M: { status: 'downloading', percent: 30, rate_mb: 8 } } },
      { models: { m2m100_418M: { status: 'completed', percent: 0, rate_mb: 0 } } },
    ),
    reload: () => { reloads += 1; },
    interval: 5,
  });
  assert.ok(timer);
  assert.equal(cell.refresh.hidden, true);
  await tick();
  assert.equal(cell.bar.value, 30);
  assert.equal(reloads, 1, 'the page reloads once a download finishes');
}

{
  const cell = new FakeCell('madlad400-3b-mt', 'downloading');
  let reloads = 0;
  console.warn = () => {};
  watchDownloads(page([cell]), { fetchFn: answers(new Error('down')), reload: () => { reloads += 1; }, interval: 5 });
  await tick();
  console.warn = quiet;
  assert.equal(reloads, 0);
  assert.equal(cell.refresh.hidden, false, 'the Refresh link comes back when progress cannot be read');
}

console.log('translation models page: all tests passed');
