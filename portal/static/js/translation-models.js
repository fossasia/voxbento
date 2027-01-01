const PROGRESS_URL = '/admin/translation-models/progress';
const POLL_MS = 2000;

export function progressText({ percent = 0, rate_mb: rate = 0 } = {}) {
  return rate ? `${percent}% · ${rate} MB/s` : `${percent}%`;
}

export function showProgress(cell, state) {
  if (state?.status !== 'downloading') return false;
  const bar = cell.querySelector('progress');
  if (bar) bar.value = state.percent;
  const text = cell.querySelector('[data-progress-text]');
  if (text) text.textContent = progressText(state);
  return true;
}

export function watchDownloads(root, { fetchFn = fetch, reload = () => location.reload(), interval = POLL_MS } = {}) {
  const cells = [...root.querySelectorAll('.tm-download[data-status="downloading"]')];
  if (!cells.length) return null;
  const refreshLinks = cells.map((cell) => cell.querySelector('[data-refresh]')).filter(Boolean);
  refreshLinks.forEach((link) => { link.hidden = true; });

  const timer = setInterval(async () => {
    try {
      const res = await fetchFn(PROGRESS_URL, { headers: { Accept: 'application/json' } });
      if (!res.ok) throw new Error(`progress request answered ${res.status}`);
      const { models } = await res.json();
      if (cells.some((cell) => !showProgress(cell, models[cell.dataset.model]))) {
        clearInterval(timer);
        reload();
      }
    } catch (err) {
      console.warn('Could not read translation model download progress', err);
      clearInterval(timer);
      refreshLinks.forEach((link) => { link.hidden = false; });
    }
  }, interval);
  return timer;
}

if (typeof document !== 'undefined') {
  watchDownloads(document);
}
