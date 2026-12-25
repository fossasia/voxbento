/**
 * Unit tests for the shared header's responsive navigation disclosure
 * (portal/static/js/user-menu.js, #647).
 *
 * Run with: node --test tests/test_user_menu_nav.mjs
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const source = fs.readFileSync(path.join(here, '../portal/static/js/user-menu.js'), 'utf8');

class FakeElement {
  constructor(tagName = 'div', { attributes = {}, classes = [] } = {}) {
    this.tagName = tagName.toUpperCase();
    this.attributes = { ...attributes };
    this.classSet = new Set(classes);
    this.children = new Set();
    this.listeners = new Map();
    this.focused = false;
    this.classList = {
      add: (...names) => names.forEach((name) => this.classSet.add(name)),
      remove: (...names) => names.forEach((name) => this.classSet.delete(name)),
      contains: (name) => this.classSet.has(name),
      toggle: (name, force) => {
        if (force === undefined) {
          if (this.classSet.has(name)) {
            this.classSet.delete(name);
            return false;
          }
          this.classSet.add(name);
          return true;
        }
        if (force) this.classSet.add(name);
        else this.classSet.delete(name);
        return Boolean(force);
      },
    };
  }

  getAttribute(name) {
    return this.attributes[name] ?? null;
  }

  setAttribute(name, value) {
    this.attributes[name] = value;
  }

  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }

  dispatch(type, event = {}) {
    const payload = {
      type,
      target: this,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      ...event,
    };
    for (const handler of this.listeners.get(type) ?? []) handler(payload);
    return payload;
  }

  focus() {
    this.focused = true;
  }

  contains(node) {
    return node === this || this.children.has(node);
  }

  querySelector(selector) {
    if (selector !== '[data-app-nav-toggle]') return null;
    for (const child of this.children) {
      if ('data-app-nav-toggle' in child.attributes) return child;
    }
    return null;
  }

  closest(selector) {
    return selector === 'a' && this.tagName === 'A' ? this : null;
  }
}

function createHarness({ compact = true, includeToggle = true } = {}) {
  const header = new FakeElement('header', { classes: ['app-header'] });
  const nav = new FakeElement('nav', { attributes: { id: 'app-header-nav' } });
  const link = new FakeElement('a');
  const outside = new FakeElement('div');
  const toggle = new FakeElement('button', {
    attributes: {
      type: 'button',
      'aria-expanded': 'false',
      'aria-controls': 'app-header-nav',
      'data-app-nav-toggle': '',
    },
  });
  if (includeToggle) header.children.add(toggle);
  header.children.add(nav);
  nav.children.add(link);

  const documentListeners = new Map();
  const document = {
    addEventListener(type, handler) {
      if (!documentListeners.has(type)) documentListeners.set(type, []);
      documentListeners.get(type).push(handler);
    },
    getElementById(id) {
      return id === 'app-header-nav' ? nav : null;
    },
    querySelectorAll(selector) {
      if (selector === '.app-header') return [header];
      return [];
    },
  };

  let compactMatches = compact;
  const mediaChangeListeners = [];
  const media = {
    get matches() {
      return compactMatches;
    },
    addEventListener(type, handler) {
      if (type === 'change') mediaChangeListeners.push(handler);
    },
  };
  const window = {
    matchMedia(query) {
      assert.equal(query, '(max-width: 1400px)');
      return media;
    },
  };

  vm.runInNewContext(source, { document, window, console }, { filename: 'user-menu.js' });

  const dispatchDocument = (type, event) => {
    const payload = {
      type,
      target: outside,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      ...event,
    };
    for (const handler of documentListeners.get(type) ?? []) handler(payload);
    return payload;
  };

  return {
    header,
    nav,
    link,
    toggle,
    outside,
    clickToggle() {
      toggle.dispatch('click');
    },
    clickDocument(target) {
      return dispatchDocument('click', { target });
    },
    pressEscape() {
      return dispatchDocument('keydown', { key: 'Escape' });
    },
    focusOut(relatedTarget) {
      header.dispatch('focusout', { relatedTarget });
    },
    clickNavTarget(target) {
      nav.dispatch('click', { target });
    },
    resize(nextCompact) {
      compactMatches = nextCompact;
      for (const handler of mediaChangeListeners) handler({ matches: nextCompact });
    },
  };
}

test('starts collapsed and toggles the navigation', () => {
  const harness = createHarness();
  assert.equal(harness.header.classList.contains('is-nav-ready'), true);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(harness.nav.classList.contains('is-open'), false);

  harness.clickToggle();
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'true');
  assert.equal(harness.nav.classList.contains('is-open'), true);

  harness.clickToggle();
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(harness.nav.classList.contains('is-open'), false);
});

test('Escape closes the menu and returns focus to the toggle', () => {
  const harness = createHarness();
  harness.clickToggle();
  const event = harness.pressEscape();
  assert.equal(event.defaultPrevented, true);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(harness.nav.classList.contains('is-open'), false);
  assert.equal(harness.toggle.focused, true);

  harness.toggle.focused = false;
  const closedEvent = harness.pressEscape();
  assert.equal(closedEvent.defaultPrevented, false);
  assert.equal(harness.toggle.focused, false);
});

test('outside clicks close the menu but clicks inside the header do not', () => {
  const harness = createHarness();
  harness.clickToggle();

  harness.clickDocument(harness.nav);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'true');

  harness.clickDocument(harness.outside);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(harness.nav.classList.contains('is-open'), false);
});

test('selecting a link closes the menu', () => {
  const harness = createHarness();
  harness.clickToggle();
  harness.clickNavTarget(harness.link);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(harness.nav.classList.contains('is-open'), false);
});

test('moving focus out of the header closes the menu', () => {
  const harness = createHarness();
  harness.clickToggle();

  harness.focusOut(null);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'true', 'clicking non-focusable space keeps the menu');
  harness.focusOut(harness.toggle);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'true', 'focus inside the header keeps the menu');

  harness.focusOut(harness.outside);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'false');
});

test('widening the viewport closes the menu', () => {
  const harness = createHarness();
  harness.clickToggle();
  harness.resize(true);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'true');

  harness.resize(false);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(harness.nav.classList.contains('is-open'), false);
});

test('leaves the header alone when it has no navigation toggle', () => {
  const harness = createHarness({ includeToggle: false });
  assert.equal(harness.header.classList.contains('is-nav-ready'), false);
  assert.equal(harness.toggle.getAttribute('aria-expanded'), 'false');
});
