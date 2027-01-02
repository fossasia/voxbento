// Interactive website widget configurator for Room and Booth detail pages.

function escAttr(val) {
  return String(val)
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

export function initWidgetBuilder(rootId = 'widget-builder') {
  const root = document.getElementById(rootId);
  if (!root) return;

  const baseUrl = root.dataset.widgetBaseUrl || '';
  const widgetKey = root.dataset.widgetKey || '';
  const scriptSrc = root.dataset.widgetScriptUrl || `${window.location.origin}/static/js/widget.js`;
  if (!baseUrl || !widgetKey) return;

  const formatEl = root.querySelector('[data-widget-format]');
  const channelEl = root.querySelector('[data-widget-channel]');
  const targetLangEl = root.querySelector('[data-widget-target-lang]');
  const themeEl = root.querySelector('[data-widget-theme]');
  const colorEl = root.querySelector('[data-widget-color]');
  const captionsEl = root.querySelector('[data-widget-captions]');
  const compactEl = root.querySelector('[data-widget-compact]');
  const positionEl = root.querySelector('[data-widget-position]');
  const labelEl = root.querySelector('[data-widget-label]');
  const floatingOpts = root.querySelector('[data-widget-floating-opts]');
  const previewFrame = root.querySelector('[data-widget-preview]');
  const codeOutput = root.querySelector('[data-widget-code]');

  function buildWidgetUrl() {
    const channel = channelEl ? channelEl.value : '';
    const path = channel ? `${baseUrl}/${encodeURIComponent(channel)}` : baseUrl;
    const params = new URLSearchParams({ key: widgetKey });
    if (themeEl) params.set('theme', themeEl.value);
    if (colorEl && colorEl.value) params.set('primaryColor', colorEl.value.replace(/^#/, ''));
    if (captionsEl) params.set('captions', captionsEl.checked ? 'true' : 'false');
    if (compactEl && compactEl.checked) params.set('compact', 'true');
    if (targetLangEl && targetLangEl.value) params.set('targetLang', targetLangEl.value);
    return `${path}?${params.toString()}`;
  }

  function update() {
    const format = formatEl ? formatEl.value : 'iframe';
    const isFloating = format === 'floating';
    if (floatingOpts) floatingOpts.hidden = !isFloating;

    const url = buildWidgetUrl();
    if (previewFrame) {
      let previewUrl = url;
      try {
        const parsed = new URL(url, window.location.origin);
        previewUrl = parsed.pathname + parsed.search;
      } catch (_) {}
      if (previewFrame.getAttribute('src') !== previewUrl) {
        previewFrame.setAttribute('src', previewUrl);
      }
    }

    if (codeOutput) {
      if (isFloating) {
        const pos = positionEl ? positionEl.value : 'bottom-right';
        const lbl = (labelEl && labelEl.value.trim()) || 'Live Audio & Captions';
        const clr = (colorEl && colorEl.value) || '#2563eb';
        codeOutput.value =
          `<script\n` +
          `  src="${escAttr(scriptSrc)}"\n` +
          `  data-src="${escAttr(url)}"\n` +
          `  data-position="${escAttr(pos)}"\n` +
          `  data-label="${escAttr(lbl)}"\n` +
          `  data-color="${escAttr(clr)}"\n` +
          `  async\n` +
          `></script>`;
      } else {
        let forcesCaptions = false;
        if (channelEl) {
          if (channelEl.value) {
            const opt = channelEl.options && channelEl.options[channelEl.selectedIndex];
            forcesCaptions = Boolean(opt && opt.dataset && opt.dataset.audioMode === 'none');
          } else {
            forcesCaptions = root.dataset.hasCaptionsOnly === 'true';
          }
        }
        const height = (captionsEl && captionsEl.checked) || forcesCaptions ? '320' : '160';
        codeOutput.value =
          `<iframe\n` +
          `  src="${escAttr(url)}"\n` +
          `  width="100%"\n` +
          `  height="${height}"\n` +
          `  style="max-width:480px;border:0;border-radius:12px;"\n` +
          `  allow="autoplay"\n` +
          `  title="VoxBento Live Audio & Captions"\n` +
          `></iframe>`;
      }
    }
  }

  [formatEl, channelEl, targetLangEl, themeEl, colorEl, captionsEl, compactEl, positionEl, labelEl]
    .filter(Boolean)
    .forEach((el) => {
      el.addEventListener('change', update);
      if (el.tagName === 'INPUT') el.addEventListener('input', update);
    });

  update();
}
