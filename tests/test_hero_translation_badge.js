'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(
  path.join(__dirname, '../portal/static/js/demo-player.js'),
  'utf8',
);
const homeHtml = fs.readFileSync(
  path.join(__dirname, '../portal/templates/home.html'),
  'utf8',
);
const homeCss = fs.readFileSync(
  path.join(__dirname, '../portal/static/css/home.css'),
  'utf8',
);

class FakeElement {
  constructor(id = '', dataset = {}) {
    this.id = id;
    this.dataset = { ...dataset };
    this.classNames = new Set();
    this.listeners = new Map();
    this.style = {};
    this.textContent = '';
    this.checked = false;
    this.children = {};
    this.classList = {
      add: (...names) => names.forEach((name) => this.classNames.add(name)),
      remove: (...names) => names.forEach((name) => this.classNames.delete(name)),
      toggle: (name, force) => {
        if (force === undefined) {
          if (this.classNames.has(name)) {
            this.classNames.delete(name);
          } else {
            this.classNames.add(name);
          }
          return;
        }
        if (force) {
          this.classNames.add(name);
        } else {
          this.classNames.delete(name);
        }
      },
      contains: (name) => this.classNames.has(name),
    };
  }

  addEventListener(type, handler) {
    const handlers = this.listeners.get(type) || [];
    handlers.push(handler);
    this.listeners.set(type, handlers);
  }

  dispatch(type) {
    const event = {
      type,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
    };
    for (const handler of this.listeners.get(type) || []) {
      handler.call(this, event);
    }
    return event;
  }

  querySelector(selector) {
    return this.children[selector] || null;
  }
}

class FakeAudio {
  constructor(src) {
    this.src = src;
    this.preload = '';
    this.paused = true;
    this.ended = false;
    this.currentTime = 0;
    this.duration = 24;
    this.listeners = new Map();
    this.playCalls = 0;
    this.pauseCalls = 0;
  }

  addEventListener(type, handler) {
    const handlers = this.listeners.get(type) || [];
    handlers.push(handler);
    this.listeners.set(type, handlers);
  }

  play() {
    this.paused = false;
    this.ended = false;
    this.playCalls++;
    return Promise.resolve();
  }

  pause() {
    this.paused = true;
    this.pauseCalls++;
  }
}

async function createDemoPlayer(languages = [
  { code: 'en', audio_url: '/static/audio/demo/en.wav', segments: [] },
  { code: 'fr', audio_url: '/static/audio/demo/fr.wav', segments: [] },
  { code: 'es', audio_url: '/static/audio/demo/es.wav', segments: [] },
  { code: 'de', audio_url: '/static/audio/demo/de.wav', segments: [] },
]) {
  const greeting = new FakeElement('hero-translation-greeting');
  greeting.textContent = '你好';

  const heroToggle = new FakeElement('hero-audio-toggle');
  const heroToggleInput = new FakeElement('hero-audio-toggle-input');
  const demoPlayBtn = new FakeElement('demo-play-btn');

  const elements = new Map([
    ['hero-translation-greeting', greeting],
    ['hero-audio-toggle', heroToggle],
    ['hero-audio-toggle-input', heroToggleInput],
    ['demo-play-btn', demoPlayBtn],
    ['demo-loading', new FakeElement('demo-loading')],
    ['demo-player', new FakeElement('demo-player')],
  ]);

  const heroButtons = ['en', 'fr', 'es'].map((code) => {
    const btn = new FakeElement('', { heroLang: code });
    btn.children['.hero-check'] = new FakeElement();
    btn.children['span > span'] = new FakeElement();
    return btn;
  });

  const demoButtons = languages.map((lang) => new FakeElement('', { demoLang: lang.code }));
  const audioInstances = [];
  const docListeners = new Map();

  const document = {
    getElementById: (id) => elements.get(id) || null,
    querySelectorAll(selector) {
      if (selector === '[data-hero-lang]') return heroButtons;
      if (selector === '[data-demo-lang]') return demoButtons;
      return [];
    },
    addEventListener(type, handler) {
      const handlers = docListeners.get(type) || [];
      handlers.push(handler);
      docListeners.set(type, handlers);
    },
  };

  class TrackedFakeAudio extends FakeAudio {
    constructor(src) {
      super(src);
      audioInstances.push(this);
    }
  }

  const context = vm.createContext({
    Audio: TrackedFakeAudio,
    document,
    console: { error() {} },
    setInterval() {
      return 1;
    },
    clearInterval() {},
    fetch: async () => ({
      ok: true,
      json: async () => ({ status: 'ready', languages }),
    }),
  });

  vm.runInContext(source, context);
  for (const handler of docListeners.get('DOMContentLoaded') || []) {
    await handler();
  }

  return {
    greeting,
    heroToggle,
    heroToggleInput,
    demoPlayBtn,
    heroButtons: new Map(heroButtons.map((btn) => [btn.dataset.heroLang, btn])),
    demoButtons: new Map(demoButtons.map((btn) => [btn.dataset.demoLang, btn])),
    audioInstances,
  };
}

test('hero translation badge reflects initial language and hero channel clicks', async () => {
  const player = await createDemoPlayer();

  assert.equal(player.greeting.textContent, 'Hello');
  assert.equal(player.heroButtons.get('en').classList.contains('bg-[#2563eb]'), true);
  assert.equal(player.demoButtons.get('en').classList.contains('bg-brand-600'), true);

  player.heroButtons.get('fr').dispatch('click');
  assert.equal(player.greeting.textContent, 'Bonjour');
  assert.equal(player.heroButtons.get('fr').classList.contains('bg-[#2563eb]'), true);
  assert.equal(player.heroButtons.get('en').classList.contains('bg-[#2563eb]'), false);
  assert.equal(player.audioInstances[1].paused, false);
  assert.equal(player.heroToggleInput.checked, true);

  player.audioInstances[1].currentTime = 4.2;
  player.heroButtons.get('es').dispatch('click');
  assert.equal(player.greeting.textContent, 'Hola');
  assert.equal(player.heroButtons.get('es').classList.contains('bg-[#2563eb]'), true);
  assert.equal(player.audioInstances[1].paused, true);
  assert.equal(player.audioInstances[2].paused, false);
  assert.equal(player.audioInstances[2].currentTime, 4.2);

  player.heroButtons.get('en').dispatch('click');
  assert.equal(player.greeting.textContent, 'Hello');
  assert.equal(player.heroButtons.get('en').classList.contains('bg-[#2563eb]'), true);
});

test('hero translation badge updates to Hallo when German is selected in the interactive demo', async () => {
  const player = await createDemoPlayer();

  player.demoButtons.get('de').dispatch('click');
  assert.equal(player.greeting.textContent, 'Hallo');
  assert.equal(player.demoButtons.get('de').classList.contains('bg-brand-600'), true);
  for (const btn of player.heroButtons.values()) {
    assert.equal(btn.classList.contains('bg-[#2563eb]'), false);
  }

  // Toggling playback via hero control keeps the active German greeting intact.
  player.heroToggle.dispatch('click');
  assert.equal(player.greeting.textContent, 'Hallo');
  assert.equal(player.audioInstances[3].paused, false);
});

test('hero translation badge falls back sensibly for unknown or Chinese language codes', async () => {
  const player = await createDemoPlayer([
    { code: 'zh', audio_url: '/static/audio/demo/zh.wav', segments: [] },
    { code: 'fr-FR', audio_url: '/static/audio/demo/fr.wav', segments: [] },
  ]);

  assert.equal(player.greeting.textContent, 'Hello');

  player.demoButtons.get('fr-FR').dispatch('click');
  assert.equal(player.greeting.textContent, 'Bonjour');
});

test('home template and CSS keep neobrutalist greeting markup and reduced-motion-safe float animation', () => {
  assert.match(homeHtml, /id="hero-translation-badge"[^>]*class="[^"]*animate-float[^"]*"/);
  assert.match(homeHtml, /id="hero-translation-greeting">Hello<\/span>/);
  assert.doesNotMatch(homeHtml, /你好/);

  assert.match(homeCss, /\.animate-float\s*\{[^}]*animation:/);
  assert.match(
    homeCss,
    /@media\s*\(\s*prefers-reduced-motion:\s*reduce\s*\)\s*\{[\s\S]*\.animate-float\s*\{[^}]*animation:\s*none\s*!important/,
  );
});
