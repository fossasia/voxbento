'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const css = fs.readFileSync(path.join(root, 'portal/static/css/app-header.css'), 'utf8');
const template = fs.readFileSync(path.join(root, 'portal/templates/_app_header.html'), 'utf8');
const source = fs.readFileSync(path.join(root, 'portal/static/js/user-menu.js'), 'utf8');

class FakeElement {
  constructor(tagName, { classes = [], attributes = {} } = {}) {
    this.tagName = tagName.toUpperCase();
    this.classes = new Set(classes);
    this.attributes = { ...attributes };
    this.listeners = new Map();
    this.parentElement = null;
    this.children = [];
    this.classList = {
      add: (...names) => names.forEach((name) => this.classes.add(name)),
      remove: (...names) => names.forEach((name) => this.classes.delete(name)),
      contains: (name) => this.classes.has(name),
      toggle: (name, force) => {
        const shouldAdd = force === undefined ? !this.classes.has(name) : Boolean(force);
        if (shouldAdd) this.classes.add(name);
        else this.classes.delete(name);
        return shouldAdd;
      },
    };
  }

  append(child) {
    child.parentElement = this;
    this.children.push(child);
    return child;
  }

  addEventListener(type, handler) {
    const handlers = this.listeners.get(type) || [];
    handlers.push(handler);
    this.listeners.set(type, handlers);
  }

  getAttribute(name) {
    return this.attributes[name] ?? null;
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }

  contains(candidate) {
    for (let current = candidate; current; current = current.parentElement) {
      if (current === this) return true;
    }
    return false;
  }

  closest(selector) {
    for (let current = this; current; current = current.parentElement) {
      if (selector === 'a' && current.tagName === 'A') return current;
      if (selector === '.app-header' && current.classes.has('app-header')) return current;
    }
    return null;
  }

  querySelector(selector) {
    if (selector === 'a') {
      const pending = [...this.children];
      while (pending.length) {
        const child = pending.shift();
        if (child.tagName === 'A') return child;
        pending.push(...child.children);
      }
    }
    return null;
  }

  dispatch(type, properties = {}, document) {
    const event = {
      type,
      target: properties.target || this,
      key: properties.key,
      matches: properties.matches,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
    };
    for (let current = event.target; current; current = current.parentElement) {
      for (const handler of current.listeners?.get(type) || []) handler(event);
    }
    for (const handler of document?.listeners.get(type) || []) handler(event);
    return event;
  }

  focus() {
    this.ownerDocument.activeElement = this;
  }
}

function createHarness() {
  const document = {
    activeElement: null,
    listeners: new Map(),
    addEventListener(type, handler) {
      const handlers = this.listeners.get(type) || [];
      handlers.push(handler);
      this.listeners.set(type, handlers);
    },
  };
  const header = new FakeElement('header', { classes: ['app-header'] });
  header.ownerDocument = document;
  const button = header.append(new FakeElement('button', {
    attributes: { 'aria-controls': 'app-primary-navigation', 'aria-expanded': 'false' },
  }));
  button.ownerDocument = document;
  const nav = header.append(new FakeElement('nav'));
  nav.ownerDocument = document;
  const link = nav.append(new FakeElement('a'));
  link.ownerDocument = document;
  const outside = new FakeElement('div');
  outside.ownerDocument = document;
  const mediaListeners = [];
  const mediaQuery = {
    addEventListener(type, handler) {
      if (type === 'change') mediaListeners.push(handler);
    },
  };

  document.querySelectorAll = (selector) => (
    selector === '[data-user-menu]' ? [] :
      selector === '[data-app-nav-toggle]' ? [button] : []
  );
  document.getElementById = (id) => id === 'app-primary-navigation' ? nav : null;

  vm.runInNewContext(source, {
    document,
    window: { matchMedia: () => mediaQuery },
    Element: FakeElement,
  });

  return { document, header, button, nav, link, outside, mediaListeners };
}

test('navigation remains visible without JavaScript and DOM order matches mobile focus order', () => {
  assert.match(css, /\.app-header-nav\s*\{[^}]*display:\s*flex/s);
  assert.match(css, /\.app-header\.has-js-primary-nav\s+\.app-header-nav\s*\{[^}]*display:\s*none/s);
  assert.match(css, /\.app-header\.has-js-primary-nav\s+\.app-header-menu-toggle\s*\{[^}]*display:\s*inline-flex/s);

  const responsiveCss = css.slice(css.indexOf('/* Responsive primary navigation'));
  assert.match(responsiveCss, /\.app-header-nav\s*\{[^}]*flex-wrap:\s*nowrap/s);
  assert.match(responsiveCss, /\.app-header-nav\s*\{[^}]*overflow-x:\s*auto/s);
  assert.match(responsiveCss, /\.app-header:not\(\.has-js-primary-nav\)\s+\.app-header-nav a\s*\{[^}]*flex:\s*0 0 auto/s);
  assert.match(responsiveCss, /\.app-header\.has-js-primary-nav\s+\.app-header-nav a\s*\{[^}]*white-space:\s*normal/s);

  const togglePosition = template.indexOf('data-app-nav-toggle');
  const navPosition = template.indexOf('<nav class="app-header-nav"');
  const userMenuPosition = template.indexOf('{{ user_menu_dropdown() }}');
  assert.ok(togglePosition >= 0 && togglePosition < navPosition);
  assert.ok(navPosition < userMenuPosition, 'nav links must precede the user menu in DOM/tab order');
});

test('menu opens and closes while keeping ARIA state synchronized', () => {
  const h = createHarness();
  assert.equal(h.header.classList.contains('has-js-primary-nav'), true);
  h.button.dispatch('click', {}, h.document);
  assert.equal(h.button.getAttribute('aria-expanded'), 'true');
  assert.equal(h.button.getAttribute('aria-label'), 'Close navigation');
  assert.equal(h.nav.classList.contains('is-open'), true);

  h.button.dispatch('click', {}, h.document);
  assert.equal(h.button.getAttribute('aria-expanded'), 'false');
  assert.equal(h.button.getAttribute('aria-label'), 'Open navigation');
  assert.equal(h.nav.classList.contains('is-open'), false);
});

test('Escape closes the menu and returns focus to the toggle', () => {
  const h = createHarness();
  h.button.dispatch('click', {}, h.document);
  const event = h.nav.dispatch('keydown', { key: 'Escape', target: h.link }, h.document);

  assert.equal(event.defaultPrevented, true);
  assert.equal(h.button.getAttribute('aria-expanded'), 'false');
  assert.equal(h.document.activeElement, h.button);
});

test('clicking outside the header closes the menu', () => {
  const h = createHarness();
  h.button.dispatch('click', {}, h.document);
  h.outside.dispatch('click', {}, h.document);

  assert.equal(h.button.getAttribute('aria-expanded'), 'false');
  assert.equal(h.nav.classList.contains('is-open'), false);
});

test('selecting a navigation link closes the menu', () => {
  const h = createHarness();
  h.button.dispatch('click', {}, h.document);
  h.link.dispatch('click', {}, h.document);

  assert.equal(h.button.getAttribute('aria-expanded'), 'false');
  assert.equal(h.nav.classList.contains('is-open'), false);
});

test('switching to desktop width closes an open mobile menu', () => {
  const h = createHarness();
  h.button.dispatch('click', {}, h.document);
  assert.equal(h.mediaListeners.length, 1);
  h.mediaListeners[0]({ matches: true });

  assert.equal(h.button.getAttribute('aria-expanded'), 'false');
  assert.equal(h.nav.classList.contains('is-open'), false);
});

test('non-Element click targets do not throw in the delegated link handler', () => {
  const h = createHarness();
  h.button.dispatch('click', {}, h.document);
  const textNode = { parentElement: h.nav };
  assert.doesNotThrow(() => h.nav.dispatch('click', { target: textNode }, h.document));
  assert.equal(h.button.getAttribute('aria-expanded'), 'true');
});

test('mobile menu scrolls on short screens and hamburger bars fit the button', () => {
  assert.match(css, /\.app-header\.has-js-primary-nav\s+\.app-header-nav\s*\{[^}]*max-height:\s*calc\(100vh\s*-\s*105px\)/s);
  assert.match(css, /\.app-header\.has-js-primary-nav\s+\.app-header-nav\s*\{[^}]*max-height:\s*calc\(100dvh\s*-\s*105px\)/s);
  assert.match(css, /\.app-header\.has-js-primary-nav\s+\.app-header-nav\s*\{[^}]*overflow-y:\s*auto/s);
  assert.match(css, /\.app-header-menu-toggle\s+span\s*\{[^}]*margin:\s*2px auto/s);
});
