'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(
  path.join(__dirname, '../portal/static/js/demo-modal.js'),
  'utf8',
);

class FakeElement {
  constructor(id = '', { parent = null, hidden = false, doc = null, tagName = 'div', attrs = {} } = {}) {
    this.id = id;
    this.tagName = tagName.toLowerCase();
    this.parent = parent;
    this.hidden = hidden;
    this.doc = doc;
    this.isConnected = true;
    this.attributes = { ...attrs };
    this.classNames = new Set();
    this.listeners = new Map();
    this.required = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.classList = {
      add: (...names) => names.forEach((name) => this.classNames.add(name)),
      remove: (...names) => names.forEach((name) => this.classNames.delete(name)),
      contains: (name) => this.classNames.has(name),
    };
  }

  addEventListener(type, handler) {
    const handlers = this.listeners.get(type) || [];
    handlers.push(handler);
    this.listeners.set(type, handlers);
  }

  dispatch(type, extra = {}) {
    const event = {
      type,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      ...extra,
    };
    for (const handler of this.listeners.get(type) || []) {
      handler.call(this, event);
    }
    return event;
  }

  focus() {
    if (this.doc) this.doc.activeElement = this;
  }

  closest(selector) {
    let current = this;
    while (current) {
      if (selector.startsWith('.') && current.classList.contains(selector.slice(1))) {
        return current;
      }
      current = current.parent;
    }
    return null;
  }

  querySelector(selector) {
    if (selector === 'span') return this.label;
    if (selector === 'button[data-demo-modal-close]') {
      return this.querySelectorAll?.(selector)[0] || null;
    }
    return null;
  }

  matches(selector) {
    return selector.split(',').some((rawPart) => {
      let part = rawPart.trim();
      const notMatches = [...part.matchAll(/:not\(([^)]+)\)/g)];
      part = part.replace(/:not\([^)]+\)/g, '');
      const attrMatches = [...part.matchAll(/\[([^=\]]+)(?:='([^']*)')?\]/g)];
      const tag = part.replace(/\[[^\]]+\]/g, '').trim().toLowerCase();
      if (tag && this.tagName !== tag) return false;
      for (const [, name, value] of attrMatches) {
        if (value !== undefined) {
          if (this.getAttribute(name) !== value) return false;
        } else if (this.getAttribute(name) === null) {
          return false;
        }
      }
      for (const [, inner] of notMatches) {
        if (inner === '[disabled]' && this.disabled) return false;
        const innerAttr = inner.match(/^\[([^=\]]+)='([^']*)'\]$/);
        if (innerAttr && this.getAttribute(innerAttr[1]) === innerAttr[2]) return false;
      }
      return true;
    });
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }

  getAttribute(name) {
    return this.attributes[name] ?? null;
  }
}

function createModal(fetchImpl = () => Promise.resolve({ json: async () => ({ ok: false }) })) {
  const docListeners = new Map();
  const document = {
    activeElement: null,
    body: new FakeElement('body'),
    addEventListener(type, handler) {
      const handlers = docListeners.get(type) || [];
      handlers.push(handler);
      docListeners.set(type, handlers);
    },
    dispatch(type, extra = {}) {
      const event = {
        type,
        defaultPrevented: false,
        preventDefault() {
          this.defaultPrevented = true;
        },
        ...extra,
      };
      for (const handler of docListeners.get(type) || []) {
        handler.call(this, event);
      }
      return event;
    },
    getElementById: (id) => elements.get(id) || null,
    querySelectorAll(selector) {
      if (selector === '[data-demo-modal-open]') return [openButton];
      if (selector === '[data-demo-modal-close]') return [closeButton];
      return [];
    },
  };

  const make = (id, opts = {}) => new FakeElement(id, { doc: document, ...opts });
  const modalRoot = make('demo-modal');
  const form = make('demo-request-form', { parent: modalRoot, tagName: 'form' });
  const step1 = make('demo-step-1', { parent: form });
  const step2 = make('demo-step-2', { parent: form });
  const closeButton = make('close-demo', {
    parent: modalRoot,
    tagName: 'button',
    attrs: { 'data-demo-modal-close': '' },
  });
  const openButton = make('open-demo', { tagName: 'button' });
  const mobileMenu = make('mobile-menu');
  mobileMenu.classList.add('hidden');
  const mobileMenuButton = make('mobile-menu-btn', { tagName: 'button' });
  const mobileOpenButton = make('mobile-request-demo-btn', { parent: mobileMenu, tagName: 'button' });
  const submitButton = make('demo-submit-btn', { parent: form, tagName: 'button' });
  submitButton.label = make('submit-label', { parent: submitButton, tagName: 'span' });
  const privacyLink = make('demo-privacy-link', {
    parent: step1,
    tagName: 'a',
    attrs: { href: 'https://voxbento.com/privacy' },
  });
  const hiddenInput = make('demo-hidden', { parent: form, tagName: 'input', attrs: { type: 'hidden' } });
  const skipTab = make('demo-skip-tab', { parent: form, tagName: 'div', attrs: { tabindex: '-1' } });

  const elements = new Map([
    ['demo-modal', modalRoot],
    ['demo-request-form', form],
    ['demo-step-1', step1],
    ['demo-step-2', step2],
    ['demo-submit-btn', submitButton],
    ['demo-spinner', make('demo-spinner', { parent: submitButton, tagName: 'svg' })],
    ['demo-success', make('demo-success', { parent: form })],
    ['demo-error', make('demo-error', { parent: form })],
    ['demo-email', make('demo-email', { parent: step1, tagName: 'input', attrs: { type: 'email' } })],
    ['demo-privacy', make('demo-privacy', { parent: step1, tagName: 'input', attrs: { type: 'checkbox' } })],
    ['demo-privacy-link', privacyLink],
    ['demo-firstname', make('demo-firstname', { parent: step2, tagName: 'input', attrs: { type: 'text' } })],
    ['demo-lastname', make('demo-lastname', { parent: step2, tagName: 'input', attrs: { type: 'text' } })],
    ['demo-phonecode', make('demo-phonecode', { parent: step2, tagName: 'select' })],
    ['demo-phone', make('demo-phone', { parent: step2, tagName: 'input', attrs: { type: 'tel' } })],
    ['demo-company', make('demo-company', { parent: step2, tagName: 'input', attrs: { type: 'text' } })],
    ['demo-country', make('demo-country', { parent: step2, tagName: 'select' })],
    ['demo-industry', make('demo-industry', { parent: step2, tagName: 'select' })],
    ['demo-size', make('demo-size', { parent: step2, tagName: 'select' })],
    ['demo-language', make('demo-language', { parent: step2, tagName: 'select' })],
    ['mobile-menu', mobileMenu],
    ['mobile-menu-btn', mobileMenuButton],
  ]);

  const descendants = [
    closeButton,
    elements.get('demo-email'),
    elements.get('demo-privacy'),
    privacyLink,
    elements.get('demo-firstname'),
    elements.get('demo-lastname'),
    elements.get('demo-phonecode'),
    elements.get('demo-phone'),
    elements.get('demo-company'),
    elements.get('demo-country'),
    elements.get('demo-industry'),
    elements.get('demo-size'),
    elements.get('demo-language'),
    hiddenInput,
    skipTab,
    submitButton,
  ];
  modalRoot.querySelectorAll = (selector) => descendants.filter((el) => el.matches(selector));
  let reloadCount = 0;

  const timers = new Map();
  let nextTimerId = 0;

  const context = vm.createContext({
    AbortController,
    DOMException,
    document,
    fetch: fetchImpl,
    console: { error() {} },
    setTimeout(callback, delay) {
      const id = ++nextTimerId;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    window: { location: { reload() { reloadCount += 1; } } },
  });
  vm.runInContext(source, context);

  return {
    elements,
    openButton,
    mobileOpenButton,
    mobileMenuButton,
    closeButton,
    document,
    timers,
    get reloadCount() { return reloadCount; },
    submit() {
      return elements.get('demo-request-form').dispatch('submit');
    },
  };
}

test('step-two fields validate while visible and reset after closing and reopening', () => {
  const modal = createModal();
  const stepTwoFields = [
    'demo-firstname',
    'demo-lastname',
    'demo-phone',
    'demo-company',
    'demo-country',
    'demo-language',
  ];

  modal.openButton.dispatch('click');
  assert.equal(modal.elements.get('demo-modal').getAttribute('aria-hidden'), 'false');
  assert.equal(modal.elements.get('demo-step-1').classList.contains('is-hidden'), false);

  modal.submit();
  assert.equal(modal.elements.get('demo-step-2').classList.contains('is-hidden'), false);
  for (const id of stepTwoFields) {
    assert.equal(modal.elements.get(id).required, true, `${id} should be required in step two`);
  }

  modal.closeButton.dispatch('click');
  assert.equal(modal.elements.get('demo-modal').getAttribute('aria-hidden'), 'true');
  modal.openButton.dispatch('click');
  assert.equal(modal.elements.get('demo-step-1').classList.contains('is-hidden'), false);
  assert.equal(modal.elements.get('demo-step-2').classList.contains('is-hidden'), true);
  for (const id of stepTwoFields) {
    assert.equal(modal.elements.get(id).required, false, `${id} should not block step one`);
  }
});

test('a timed-out demo request shows an error and restores the retry controls', async () => {
  const modal = createModal((_url, options) => new Promise((_resolve, reject) => {
    options.signal.addEventListener(
      'abort',
      () => reject(new DOMException('The operation was aborted.', 'AbortError')),
      { once: true },
    );
  }));
  modal.openButton.dispatch('click');
  modal.submit();
  modal.submit();

  assert.equal(modal.elements.get('demo-submit-btn').disabled, true);
  assert.equal(modal.elements.get('demo-spinner').classList.contains('is-active'), true);
  const [timeoutId, timeout] = [...modal.timers.entries()][0];
  assert.equal(timeout.delay, 15000);
  modal.timers.delete(timeoutId);
  timeout.callback();
  await new Promise((resolve) => setImmediate(resolve));

  const error = modal.elements.get('demo-error');
  assert.equal(error.classList.contains('is-visible'), true);
  assert.match(error.textContent, /timed out/i);
  assert.equal(modal.elements.get('demo-submit-btn').disabled, false);
  assert.equal(modal.elements.get('demo-spinner').classList.contains('is-active'), false);
});

test('opening moves focus into the modal, step two focuses first name, and Escape closes and restores focus', () => {
  const modal = createModal();
  modal.openButton.focus();

  modal.openButton.dispatch('click');
  assert.equal(modal.document.activeElement, modal.elements.get('demo-email'));

  modal.submit();
  assert.equal(modal.document.activeElement, modal.elements.get('demo-firstname'));

  const esc = modal.document.dispatch('keydown', { key: 'Escape' });
  assert.equal(esc.defaultPrevented, true);
  assert.equal(modal.elements.get('demo-modal').getAttribute('aria-hidden'), 'true');
  assert.equal(modal.elements.get('demo-modal').classList.contains('is-open'), false);
  assert.equal(modal.document.activeElement, modal.openButton);
});

test('Escape is ignored when the modal is already closed', () => {
  const modal = createModal();
  modal.openButton.focus();

  const esc = modal.document.dispatch('keydown', { key: 'Escape' });
  assert.equal(esc.defaultPrevented, false);
  assert.equal(modal.document.activeElement, modal.openButton);
});

test('Tab and Shift+Tab trap focus inside the visible controls of the modal', () => {
  const modal = createModal();
  modal.openButton.focus();
  modal.openButton.dispatch('click');

  const submitButton = modal.elements.get('demo-submit-btn');
  submitButton.focus();
  const wrapForward = modal.document.dispatch('keydown', { key: 'Tab', shiftKey: false });
  assert.equal(wrapForward.defaultPrevented, true);
  assert.equal(modal.document.activeElement, modal.closeButton);

  const wrapBackward = modal.document.dispatch('keydown', { key: 'Tab', shiftKey: true });
  assert.equal(wrapBackward.defaultPrevented, true);
  assert.equal(modal.document.activeElement, submitButton);

  // Hidden step-one fields must not catch focus after advancing to step two
  modal.submit();
  modal.closeButton.focus();
  const backFromClose = modal.document.dispatch('keydown', { key: 'Tab', shiftKey: true });
  assert.equal(backFromClose.defaultPrevented, true);
  assert.equal(modal.document.activeElement, submitButton);

  modal.elements.get('demo-email').focus();
  const fromOutsideVisible = modal.document.dispatch('keydown', { key: 'Tab', shiftKey: false });
  assert.equal(fromOutsideVisible.defaultPrevented, true);
  assert.equal(modal.document.activeElement, modal.closeButton);

  // Confirm selector excludes hidden inputs and tabindex="-1" elements.
  const matched = modal.elements.get('demo-modal').querySelectorAll(
    "a[href], button:not([disabled]), input:not([disabled]):not([type='hidden']), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])",
  );
  assert.equal(matched.includes(modal.elements.get('demo-privacy-link')), true);
  assert.equal(matched.some((el) => el.id === 'demo-hidden' || el.id === 'demo-skip-tab'), false);
});

test('closing after opening from a hidden mobile menu restores focus to the menu button', () => {
  const modal = createModal();
  modal.mobileOpenButton.focus();
  modal.elements.get('mobile-menu').classList.add('hidden');
  modal.openButton.dispatch('click');
  modal.closeButton.dispatch('click');
  assert.equal(modal.document.activeElement, modal.mobileMenuButton);
});

test('successful submit focuses close button and closing cancels stale auto-close timers', async () => {
  const modal = createModal(() => Promise.resolve({ json: async () => ({ ok: true }) }));
  modal.openButton.focus();
  modal.openButton.dispatch('click');
  modal.submit();
  modal.submit();
  await new Promise((resolve) => setImmediate(resolve));

  assert.equal(modal.document.activeElement, modal.closeButton);
  const scheduled = [...modal.timers.values()];
  assert.equal(scheduled.length, 2);

  // Close and reopen before the old timers fire: reopened modal must stay open and not reload.
  modal.closeButton.dispatch('click');
  modal.openButton.dispatch('click');
  for (const timer of scheduled) {
    timer.callback();
  }
  assert.equal(modal.elements.get('demo-modal').classList.contains('is-open'), true);
  assert.equal(modal.reloadCount, 0);
});

test('automatic close after success still reloads the page once', async () => {
  const modal = createModal(() => Promise.resolve({ json: async () => ({ ok: true }) }));
  modal.openButton.focus();
  modal.openButton.dispatch('click');
  modal.submit();
  modal.submit();
  await new Promise((resolve) => setImmediate(resolve));

  const scheduled = [...modal.timers.values()].sort((a, b) => a.delay - b.delay);
  assert.deepEqual(scheduled.map((t) => t.delay), [3000, 3200]);

  scheduled[0].callback();
  assert.equal(modal.elements.get('demo-modal').classList.contains('is-open'), false);
  assert.equal(modal.document.activeElement, modal.openButton);

  scheduled[1].callback();
  assert.equal(modal.reloadCount, 1);
});

test('closing and reopening while a request is in flight ignores the stale response', async () => {
  let resolveFetch;
  const modal = createModal(() => new Promise((resolve) => {
    resolveFetch = resolve;
  }));
  modal.openButton.focus();
  modal.openButton.dispatch('click');
  modal.submit();
  modal.submit();

  // Close and reopen before fetch resolves.
  modal.closeButton.dispatch('click');
  modal.openButton.dispatch('click');
  assert.equal(modal.document.activeElement, modal.elements.get('demo-email'));

  resolveFetch({ json: async () => ({ ok: true }) });
  await new Promise((resolve) => setImmediate(resolve));
  await new Promise((resolve) => setImmediate(resolve));

  // Stale response must not steal focus, hide step 1, or schedule reload timers.
  assert.equal(modal.document.activeElement, modal.elements.get('demo-email'));
  assert.equal(modal.elements.get('demo-success').classList.contains('is-visible'), false);
  assert.equal(modal.elements.get('demo-submit-btn').classList.contains('is-hidden'), false);
  assert.equal(modal.elements.get('demo-submit-btn').disabled, false);
  assert.equal(modal.timers.size, 0);
});
