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
const toggleMarkup = template.match(/<button\b(?=[^>]*data-app-nav-toggle)[^>]*>/s)?.[0] || '';
const navMarkup = template.match(/<nav\b(?=[^>]*class="app-header-nav")[^>]*>/s)?.[0] || '';

function markupAttribute(markup, name) {
  return markup.match(new RegExp('\\b' + name + '="([^"]*)"'))?.[1] ?? null;
}

const toggleAttributes = {
  'aria-controls': markupAttribute(toggleMarkup, 'aria-controls'),
  'aria-expanded': markupAttribute(toggleMarkup, 'aria-expanded'),
  'aria-label': markupAttribute(toggleMarkup, 'aria-label'),
};
const primaryNavId = markupAttribute(navMarkup, 'id');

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
      relatedTarget: properties.relatedTarget || null,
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
  const button = header.append(new FakeElement('button', { attributes: toggleAttributes }));
  button.ownerDocument = document;
  const nav = header.append(new FakeElement('nav', { attributes: { id: primaryNavId } }));
  nav.ownerDocument = document;
  const link = nav.append(new FakeElement('a'));
  link.ownerDocument = document;
  const secondLink = nav.append(new FakeElement('a'));
  secondLink.ownerDocument = document;
  const userMenuControl = header.append(new FakeElement('button'));
  userMenuControl.ownerDocument = document;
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
      selector === '[data-app-nav-toggle]' && toggleMarkup ? [button] : []
  );
  document.getElementById = (id) => id && id === primaryNavId ? nav : null;

  vm.runInNewContext(source, {
    document,
    window: { matchMedia: () => mediaQuery },
    Element: FakeElement,
  });

  return { document, header, button, nav, link, secondLink, userMenuControl, outside, mediaListeners };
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

  assert.match(toggleMarkup, /aria-controls="app-primary-navigation"/);
  assert.match(toggleMarkup, /aria-expanded="false"/);
  assert.match(toggleMarkup, /aria-label="Open navigation"/);
  assert.match(navMarkup, /id="app-primary-navigation"/);
  assert.match(responsiveCss, /\.app-header-left\s*\{[^}]*min-width:\s*0[^}]*gap:\s*8px/s);
  assert.match(responsiveCss, /\.app-area\s*\{[^}]*white-space:\s*normal/s);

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

test('Escape closes the menu when focus is on another header control', () => {
  const h = createHarness();
  h.button.dispatch('click', {}, h.document);
  h.userMenuControl.focus();
  const event = h.userMenuControl.dispatch('keydown', { key: 'Escape' }, h.document);

  assert.equal(event.defaultPrevented, true);
  assert.equal(h.button.getAttribute('aria-expanded'), 'false');
  assert.equal(h.document.activeElement, h.button);
});

test('focus moving within the toggle and navigation keeps the menu open', () => {
  const h = createHarness();
  h.button.dispatch('click', {}, h.document);
  h.link.focus();
  h.link.dispatch('focusout', { target: h.link, relatedTarget: h.secondLink }, h.document);

  assert.equal(h.button.getAttribute('aria-expanded'), 'true');
});

test('focus leaving the disclosure controls closes the menu', () => {
  const h = createHarness();
  h.button.dispatch('click', {}, h.document);
  h.link.focus();
  h.link.dispatch('focusout', { target: h.link, relatedTarget: h.userMenuControl }, h.document);

  assert.equal(h.button.getAttribute('aria-expanded'), 'false');
  assert.equal(h.nav.classList.contains('is-open'), false);
});

test('clicking non-focusable navigation padding keeps the menu open', () => {
  const h = createHarness();
  h.button.dispatch('click', {}, h.document);
  h.link.focus();

  h.nav.dispatch('pointerdown', { target: h.nav }, h.document);
  h.link.dispatch('focusout', { target: h.link, relatedTarget: null }, h.document);
  assert.equal(h.button.getAttribute('aria-expanded'), 'true');
  assert.equal(h.nav.classList.contains('is-open'), true);

  h.nav.dispatch('pointerup', { target: h.nav }, h.document);
  h.nav.dispatch('click', { target: h.nav }, h.document);
  assert.equal(h.button.getAttribute('aria-expanded'), 'true');
  assert.equal(h.nav.classList.contains('is-open'), true);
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

test('breakpoint changes move focus away from controls that become hidden', () => {
  const h = createHarness();
  h.button.focus();
  h.mediaListeners[0]({ matches: true });
  assert.equal(h.document.activeElement, h.link);

  h.link.focus();
  h.mediaListeners[0]({ matches: false });
  assert.equal(h.document.activeElement, h.button);
});

test('non-Element click targets do not throw in the delegated link handler', () => {
  const h = createHarness();
  h.button.dispatch('click', {}, h.document);
  const textNode = { parentElement: h.nav };
  assert.doesNotThrow(() => h.nav.dispatch('click', { target: textNode }, h.document));
  assert.equal(h.button.getAttribute('aria-expanded'), 'true');
});

test('mobile menu scrolls on short screens and hamburger bars fit the button', () => {
  assert.match(css, /\.app-header\.has-js-primary-nav\s+\.app-header-nav\s*\{[^}]*max-height:\s*calc\(100vh\s*-\s*125px\)/s);
  assert.match(css, /\.app-header\.has-js-primary-nav\s+\.app-header-nav\s*\{[^}]*max-height:\s*calc\(100dvh\s*-\s*125px\)/s);
  assert.match(css, /\.app-header\.has-js-primary-nav\s+\.app-header-nav\s*\{[^}]*overflow-y:\s*auto/s);
  assert.match(css, /\.app-header-menu-toggle\s+span\s*\{[^}]*margin:\s*2px auto/s);
});
