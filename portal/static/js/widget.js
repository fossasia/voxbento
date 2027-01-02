(function () {
  var script = document.currentScript;
  if (!script) return;

  var rawSrc = script.getAttribute('data-src') || '';
  if (!rawSrc) return;

  var scriptUrl;
  var iframeUrl;
  try {
    scriptUrl = new URL(script.src, window.location.href);
    iframeUrl = new URL(rawSrc, scriptUrl.origin);
  } catch (_) {
    console.error('VoxBento widget: invalid script or data-src URL.');
    return;
  }

  // Only mount widgets served from the same VoxBento origin under /widget/
  if (iframeUrl.origin !== scriptUrl.origin || !iframeUrl.pathname.startsWith('/widget/')) {
    return;
  }

  var position = script.getAttribute('data-position') === 'bottom-left' ? 'bottom-left' : 'bottom-right';
  var label = script.getAttribute('data-label') || 'Live Audio & Captions';
  var color = script.getAttribute('data-color') || '#2563eb';
  if (!/^#([0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/.test(color)) color = '#2563eb';
  var width = parseInt(script.getAttribute('data-width') || '360', 10);
  var height = parseInt(script.getAttribute('data-height') || '320', 10);
  if (!Number.isFinite(width) || width < 260 || width > 640) width = 360;
  if (!Number.isFinite(height) || height < 200 || height > 600) height = 320;

  var sideProp = position === 'bottom-left' ? 'left' : 'right';

  var root = document.createElement('div');
  root.setAttribute('data-voxbento-widget-root', '1');
  root.style.cssText = 'position:fixed;bottom:20px;' + sideProp + ':20px;z-index:2147483000;font-family:Inter,system-ui,sans-serif;';

  var isDark = iframeUrl.searchParams.get('theme') === 'dark';
  var panelBg = isDark ? '#0d0f10' : '#ffffff';
  var panelBorder = isDark ? '1px solid #2a2d32' : '1px solid #e2e7f0';
  var panel = document.createElement('div');
  panel.style.cssText = 'display:none;margin-bottom:10px;width:' + width + 'px;max-width:calc(100vw - 32px);height:' + height + 'px;max-height:calc(100vh - 80px);border-radius:12px;overflow:hidden;border:' + panelBorder + ';box-shadow:0 12px 32px rgba(16,24,40,0.12);background:' + panelBg + ';';

  var iframe = document.createElement('iframe');
  iframe.title = label;
  iframe.allow = 'autoplay';
  iframe.style.cssText = 'width:100%;height:100%;border:0;display:block;';
  panel.appendChild(iframe);

  var btn = document.createElement('button');
  btn.type = 'button';
  btn.textContent = label;
  btn.setAttribute('aria-expanded', 'false');
  btn.style.cssText = 'display:inline-flex;align-items:center;gap:8px;padding:10px 16px;border:none;border-radius:999px;background:' + color + ';color:#fff;font-size:14px;font-weight:600;cursor:pointer;box-shadow:0 4px 14px rgba(0,0,0,0.22);';

  var open = false;
  var loaded = false;
  btn.addEventListener('click', function () {
    open = !open;
    if (open && !loaded) {
      loaded = true;
      iframe.src = iframeUrl.toString();
    }
    panel.style.display = open ? 'block' : 'none';
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  });

  root.appendChild(panel);
  root.appendChild(btn);

  function mount() {
    if (document.body && !root.parentNode) {
      document.body.appendChild(root);
    }
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mount);
  } else {
    mount();
  }
})();
