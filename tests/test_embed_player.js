'use strict';

const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

let passed = 0;
let failed = 0;

function assert(condition, message) {
  if (!condition) {
    console.error('  FAIL: ' + message);
    failed++;
  } else {
    console.log('  PASS: ' + message);
    passed++;
  }
}

function makeFakeDoc(configObj) {
  const elements = new Map();
  function makeEl(id, extra = {}) {
    const el = {
      id,
      textContent: '',
      className: '',
      classList: {
        add() {},
        remove() {},
      },
      children: [],
      listeners: {},
      disabled: false,
      hidden: false,
      volume: 1,
      scrollHeight: 0,
      scrollTop: 0,
      clientHeight: 0,
      addEventListener(ev, fn) { this.listeners[ev] = fn; },
      appendChild(c) { this.children.push(c); },
      removeChild(c) {
        const idx = this.children.indexOf(c);
        if (idx >= 0) this.children.splice(idx, 1);
      },
      play() { return Promise.resolve(); },
      pause() {},
      ...extra,
    };
    elements.set(id, el);
    return el;
  }

  makeEl('embed-config', { textContent: JSON.stringify(configObj) });
  makeEl('embed-audio');
  makeEl('play-btn');
  makeEl('status-dot');
  makeEl('status-text');
  if (configObj.captions_enabled) {
    makeEl('captions-box');
    makeEl('embed-caption-scroll', { scrollHeight: 100, clientHeight: 72, scrollTop: 0 });
    makeEl('embed-caption-history');
    makeEl('embed-caption-current');
  }

  return {
    elements,
    getElementById(id) { return elements.get(id) || null; },
    createElement() { return { textContent: '' }; },
  };
}

function makeFakeJwt(expSeconds) {
  const header = Buffer.from(JSON.stringify({ alg: 'HS256' })).toString('base64url');
  const payload = Buffer.from(JSON.stringify({ kind: 'listener', exp: expSeconds })).toString('base64url');
  return `${header}.${payload}.sig`;
}

async function runTests() {
  const mod = await import(
    pathToFileURL(path.join(__dirname, '..', 'portal', 'static', 'js', 'embed-player.js')).href
  );

  // Test 1: isJwtExpired helper
  console.log('\nTest 1: isJwtExpired');
  assert(mod.isJwtExpired(makeFakeJwt(1000), 2000) === true, 'Expired JWT returns true');
  assert(mod.isJwtExpired(makeFakeJwt(3000), 2000) === false, 'Valid JWT returns false');

  // Test 2: TTS mode connects /ws/tts, decodes PCM, supports play/pause/set_volume/delay/expiry
  console.log('\nTest 2: TTS mode playback, volume, pause, delay, and auth expiry');
  {
    const sockets = [];
    const posted = [];
    const scheduledBuffers = [];
    const timers = [];
    let schedulerStopAllCount = 0;
    let resumeCalls = 0;
    let suspendCalls = 0;
    let masterGain = null;
    const messageListeners = [];
    const embedToken = makeFakeJwt(Math.floor(Date.now() / 1000) + 600);

    class FakeWS {
      constructor(url) {
        this.url = url;
        this.binaryType = '';
        sockets.push(this);
      }
      close() {}
    }

    class FakeAudioContext {
      constructor() {
        this.state = 'suspended';
        this.destination = { label: 'dest' };
      }
      createGain() {
        masterGain = { gain: { value: 1 }, connect() {} };
        return masterGain;
      }
      createBuffer(ch, len, rate) {
        return { ch, len, rate, copyToChannel() {} };
      }
      resume() {
        resumeCalls++;
        this.state = 'running';
        return Promise.resolve();
      }
      suspend() {
        suspendCalls++;
        this.state = 'suspended';
        return Promise.resolve();
      }
    }

    const doc = makeFakeDoc({
      audio_mode: 'tts',
      whep_url: '',
      tts_url: 'wss://example.com/ws/tts/5/es/ev-5-floor',
      caption_url: 'wss://example.com/ws/captions/ev-5-es',
      captions_enabled: false,
      token: embedToken,
      audio_delay_ms: 150,
      source_lang_code: 'es',
      target_lang_code: 'es',
      headless: true,
      target_origin: '*',
      allowed_origins: [],
    });

    const fakeWin = {
      location: { protocol: 'https:', host: 'example.com' },
      parent: { postMessage(msg) { posted.push(msg); } },
      addEventListener(ev, fn) { if (ev === 'message') messageListeners.push(fn); },
      setTimeout,
      clearTimeout,
    };

    mod.initEmbedPlayer({
      document: doc,
      window: fakeWin,
      WebSocket: FakeWS,
      AudioContext: FakeAudioContext,
      TTSParser: {
        parseFrame() {
          return {
            header: { seq: 1, translation: 'Hola', error: null, audio_pending: false },
            audioBytes: new Uint8Array([0, 0, 100, 0]),
          };
        },
      },
      AudioScheduler: {
        create(_ctx, opts) {
          assert(opts.destination === masterGain, 'AudioScheduler receives master GainNode');
          return {
            scheduleBuffer(buf) { scheduledBuffers.push(buf); },
            reset() { schedulerStopAllCount++; },
          };
        },
      },
      setTimeout(fn, delay) {
        const entry = { fn, delay, cancelled: false };
        timers.push(entry);
        return entry;
      },
      clearTimeout(entry) {
        if (entry) entry.cancelled = true;
      },
    });

    assert(
      sockets.length === 1 && new URL(sockets[0].url).searchParams.get('token') === embedToken,
      'Opens /ws/tts with exact token query param'
    );
    sockets[0].onopen();
    assert(posted.some((m) => m.type === 'booth_state' && m.payload.state === 'connected'), 'Emits connected booth_state');
    assert(doc.getElementById('status-text').textContent === 'Waiting for speaker', 'Shows Waiting for speaker on TTS open before first frame');

    // Frame arriving before play is ignored for audio, but transitions status to Live
    sockets[0].onmessage({ data: new ArrayBuffer(8) });
    assert(doc.getElementById('status-text').textContent === 'Live', 'Switches status to Live on first TTS frame');
    assert(scheduledBuffers.length === 0, 'Does not schedule audio before play');

    // Start playback so masterGain is initialized (gain === 1)
    messageListeners[0]({ source: fakeWin.parent, origin: 'https://parent', data: { source: 'voxbento-parent', type: 'play' } });
    for (let i = 0; i < 5; i++) await Promise.resolve();
    assert(resumeCalls === 1, 'Resumes AudioContext on play');
    assert(masterGain && masterGain.gain.value === 1, 'Initializes masterGain to 1');

    // Message from non-parent source is ignored
    messageListeners[0]({ source: {}, origin: 'https://parent', data: { source: 'voxbento-parent', type: 'set_volume', volume: 0.1 } });
    assert(masterGain.gain.value === 1, 'Ignores postMessage when event.source !== window.parent');

    // Parent set_volume + delayed frame
    messageListeners[0]({ source: fakeWin.parent, origin: 'https://parent', data: { source: 'voxbento-parent', type: 'set_volume', volume: 0.4 } });
    assert(masterGain.gain.value === 0.4, 'Applies set_volume to master GainNode');

    sockets[0].onmessage({ data: new ArrayBuffer(8) });
    assert(scheduledBuffers.length === 0, 'Does not schedule buffer before nonzero audio_delay_ms expires');
    const delayTimer = timers.find((t) => !t.cancelled && t.delay === 150);
    assert(Boolean(delayTimer), 'Schedules 150ms delay timer for audio_delay_ms');
    delayTimer.fn();
    assert(scheduledBuffers.length === 1, 'Schedules decoded PCM buffer after audio_delay_ms timer fires');

    // Pause suspends AudioContext and resets scheduler
    messageListeners[0]({ source: fakeWin.parent, origin: 'https://parent', data: { source: 'voxbento-parent', type: 'pause' } });
    assert(suspendCalls === 1 && schedulerStopAllCount === 1, 'Pause suspends AudioContext and calls scheduler.reset()');

    // 4003 close stops reconnects and marks expired; subsequent play is rejected
    sockets[0].onclose({ code: 4003 });
    assert(doc.getElementById('status-text').textContent === 'Ended', 'Marks Ended on 4003');
    assert(posted.some((m) => m.type === 'error' && m.payload.code === 'session_expired'), 'Emits session_expired error');
    messageListeners[0]({ source: fakeWin.parent, origin: 'https://parent', data: { source: 'voxbento-parent', type: 'play' } });
    for (let i = 0; i < 5; i++) await Promise.resolve();
    assert(resumeCalls === 1, 'Does not resume AudioContext on play after session expiry');
  }

  // Test 3: Captions-only ("none") mode + translated_caption without language_code
  console.log('\nTest 3: Captions-only mode and translated_caption handling');
  {
    const sockets = [];
    class FakeWS {
      constructor(url) { this.url = url; sockets.push(this); }
      close() {}
    }
    const doc = makeFakeDoc({
      audio_mode: 'none',
      whep_url: '',
      tts_url: '',
      caption_url: 'wss://example.com/ws/captions/ev-5-de',
      captions_enabled: true,
      token: makeFakeJwt(Math.floor(Date.now() / 1000) + 600),
      audio_delay_ms: 0,
      source_lang_code: 'de',
      target_lang_code: 'de',
      headless: false,
      target_origin: '*',
      allowed_origins: [],
    });

    mod.initEmbedPlayer({
      document: doc,
      window: {
        location: { protocol: 'https:', host: 'example.com' },
        setTimeout,
        clearTimeout,
      },
      WebSocket: FakeWS,
    });

    assert(doc.getElementById('play-btn').hidden === true, 'Hides play button in captions-only mode');
    assert(sockets.length === 1 && sockets[0].url.includes('/ws/captions/ev-5-de?token='), 'Connects only captionWs');
    sockets[0].onopen();
    assert(doc.getElementById('status-text').textContent === 'Live', 'Shows Live status in captions-only mode');
    sockets[0].onmessage({ data: JSON.stringify({ type: 'translated_caption', status: 'final', text: 'Hallo Welt' }) });
    assert(doc.getElementById('embed-caption-history').children.length === 1, 'Renders translated_caption without language_code');
    assert(doc.getElementById('embed-caption-history').children[0].textContent === 'Hallo Welt', 'Rendered text matches');
    assert(
      doc.getElementById('embed-caption-scroll').scrollTop === 100,
      'Scrolls inner embed-caption-scroll container to bottom on final caption'
    );

    sockets[0].onclose({ code: 4003 });
    assert(doc.getElementById('status-text').textContent === 'Access denied', 'Shows Access denied on caption 4003 close');
  }

  // Test 4: Reconnect clears pending Stage-1 segmentStore so playback does not stall
  console.log('\nTest 4: TTS reconnect clears pending Stage-1 segment and resumes playback');
  {
    const sockets = [];
    const scheduledSeqs = [];
    const timers = [];
    let currentFrame = null;

    class FakeWS {
      constructor(url) { this.url = url; this.binaryType = ''; sockets.push(this); }
      close() {}
    }
    class FakeAudioContext {
      constructor() { this.state = 'suspended'; this.destination = {}; }
      createGain() { return { gain: { value: 1 }, connect() {} }; }
      createBuffer(_ch, len) { return { len, copyToChannel() {} }; }
      resume() { this.state = 'running'; return Promise.resolve(); }
      suspend() { this.state = 'suspended'; return Promise.resolve(); }
    }

    const doc = makeFakeDoc({
      audio_mode: 'tts',
      whep_url: '',
      tts_url: 'wss://example.com/ws/tts/5/es/ev-5-floor',
      caption_url: '',
      captions_enabled: false,
      token: makeFakeJwt(Math.floor(Date.now() / 1000) + 600),
      audio_delay_ms: 0,
      source_lang_code: 'es',
      target_lang_code: 'es',
      headless: false,
      target_origin: '*',
      allowed_origins: [],
    });

    mod.initEmbedPlayer({
      document: doc,
      window: { location: { protocol: 'https:', host: 'example.com' }, setTimeout, clearTimeout },
      WebSocket: FakeWS,
      AudioContext: FakeAudioContext,
      TTSParser: { parseFrame: () => currentFrame },
      AudioScheduler: {
        create() {
          return {
            scheduleBuffer(buf) { scheduledSeqs.push(buf.len); },
            reset() {},
          };
        },
      },
      setTimeout(fn, delay) {
        const entry = { fn, delay, cancelled: false };
        timers.push(entry);
        return entry;
      },
      clearTimeout(entry) {
        if (entry) entry.cancelled = true;
      },
    });

    sockets[0].onopen();
    doc.getElementById('play-btn').listeners.click();
    for (let i = 0; i < 5; i++) await Promise.resolve();

    // Stage 1 (audio_pending: true, no audioBytes) arrives for seq 1 right before disconnect
    currentFrame = {
      header: { seq: 1, translation: 'Hola', error: null, audio_pending: true },
      audioBytes: new Uint8Array(0),
    };
    sockets[0].onmessage({ data: new ArrayBuffer(8) });
    assert(scheduledSeqs.length === 0, 'Stage 1 without audio does not schedule playback');

    // Socket drops unexpectedly and reconnects
    sockets[0].onclose({ code: 1006 });
    const reconnectTimer = timers.find((t) => !t.cancelled && t.delay >= 500 && t.delay <= 1000);
    assert(Boolean(reconnectTimer), 'Schedules reconnect timer after 1006');
    reconnectTimer.fn();
    assert(sockets.length === 2, 'Opens replacement TTS WebSocket');
    sockets[1].onopen();

    // New seq 2 with audio arrives after reconnect: must NOT be blocked by stale seq 1
    currentFrame = {
      header: { seq: 2, translation: 'Mundo', error: null, audio_pending: false },
      audioBytes: new Uint8Array([0, 0, 100, 0]),
    };
    sockets[1].onmessage({ data: new ArrayBuffer(8) });
    assert(scheduledSeqs.length === 1, 'Plays seq 2 after reconnect without stalling on pre-disconnect seq 1');
  }

  // Test 5: Dropped Stage-2 audio evicts oldest segment on overflow (>5) and also times out via seqWaitTimer
  console.log('\nTest 5: Dropped Stage-2 audio is evicted on overflow and timed out via seqWaitTimer');
  {
    const sockets = [];
    const scheduled = [];
    const timers = [];
    let currentFrame = null;

    class FakeWS {
      constructor(url) { this.url = url; this.binaryType = ''; sockets.push(this); }
      close() {}
    }
    class FakeAudioContext {
      constructor() { this.state = 'suspended'; this.destination = {}; }
      createGain() { return { gain: { value: 1 }, connect() {} }; }
      createBuffer(_ch, len) { return { len, copyToChannel() {} }; }
      resume() { this.state = 'running'; return Promise.resolve(); }
      suspend() { this.state = 'suspended'; return Promise.resolve(); }
    }

    const doc = makeFakeDoc({
      audio_mode: 'tts',
      whep_url: '',
      tts_url: 'wss://example.com/ws/tts/5/es/ev-5-floor',
      caption_url: '',
      captions_enabled: false,
      token: makeFakeJwt(Math.floor(Date.now() / 1000) + 600),
      audio_delay_ms: 0,
      source_lang_code: 'es',
      target_lang_code: 'es',
      headless: false,
      target_origin: '*',
      allowed_origins: [],
    });

    mod.initEmbedPlayer({
      document: doc,
      window: { location: { protocol: 'https:', host: 'example.com' }, setTimeout, clearTimeout },
      WebSocket: FakeWS,
      AudioContext: FakeAudioContext,
      TTSParser: { parseFrame: () => currentFrame },
      AudioScheduler: {
        create() {
          return {
            scheduleBuffer(buf) { scheduled.push(buf.len); },
            reset() {},
          };
        },
      },
      setTimeout(fn, delay) {
        const entry = { fn, delay, cancelled: false };
        timers.push(entry);
        return entry;
      },
      clearTimeout(entry) {
        if (entry) entry.cancelled = true;
      },
    });

    sockets[0].onopen();
    doc.getElementById('play-btn').listeners.click();
    for (let i = 0; i < 5; i++) await Promise.resolve();

    // Stage 1 for seq 1 arrives without Stage 2; seqWaitTimer (65000ms) must be armed
    currentFrame = {
      header: { seq: 1, translation: 'One', error: null, audio_pending: true },
      audioBytes: new Uint8Array(0),
    };
    sockets[0].onmessage({ data: new ArrayBuffer(8) });
    const waitTimer = timers.find((t) => !t.cancelled && t.delay >= 60000);
    assert(Boolean(waitTimer), 'Arms 65s wait timer when Stage-1 segment has audioBuffer === null');

    // Send seq 2 with audio (queue < 5 items) and fire 65s wait timer -> seq 2 plays
    currentFrame = {
      header: { seq: 2, translation: 'Two', error: null, audio_pending: false },
      audioBytes: new Uint8Array([0, 0, 100, 0]),
    };
    sockets[0].onmessage({ data: new ArrayBuffer(8) });
    assert(scheduled.length === 0, 'Seq 2 waits while seq 1 is pending below eviction limit');
    const activeWaitTimer = timers.find((t) => !t.cancelled && t.delay >= 60000);
    assert(Boolean(activeWaitTimer), 'Wait timer remains uncancelled after seq 2 arrives');
    activeWaitTimer.cancelled = true;
    activeWaitTimer.fn();
    const advanceTimer = timers.find((t) => !t.cancelled && t.delay === 30);
    assert(Boolean(advanceTimer), 'Schedules 30ms advance timer after 65s timeout marks seq 1 errored');
    advanceTimer.cancelled = true;
    advanceTimer.fn();
    assert(scheduled.length === 1, 'Firing 65s wait timer skips stuck seq 1 and plays seq 2');

    // Also send seq 3..8 with audio after another Stage-1 gap (seq 3 pending, 4..9 audio) to test >5 overflow eviction
    currentFrame = {
      header: { seq: 3, translation: 'Three', error: null, audio_pending: true },
      audioBytes: new Uint8Array(0),
    };
    sockets[0].onmessage({ data: new ArrayBuffer(8) });
    for (let s = 4; s <= 9; s++) {
      currentFrame = {
        header: { seq: s, translation: 'Seg ' + s, error: null, audio_pending: false },
        audioBytes: new Uint8Array([0, 0, 100, 0]),
      };
      sockets[0].onmessage({ data: new ArrayBuffer(8) });
    }
    assert(scheduled.length >= 2, 'Evicts stuck seq 3 on overflow (>5) and schedules seq 4');

    // Pump remaining via fallbackQueueTimer (30ms)
    let safety = 0;
    while (safety++ < 10) {
      const pumpTimer = timers.find((t) => !t.cancelled && t.delay === 30);
      if (!pumpTimer) break;
      pumpTimer.cancelled = true;
      pumpTimer.fn();
    }
    assert(scheduled.length === 7, 'Drains all remaining buffered segments (seq 2 + seq 4..9)');
  }

  // Test 6: WHEP mode (default when audio_mode is omitted)
  console.log('\nTest 6: WHEP mode uses createWhepClient and forwards play/pause');
  {
    let whepOpts = null;
    let clientPlayCalls = 0;
    let clientPauseCalls = 0;

    const doc = makeFakeDoc({
      whep_url: 'https://example.com/whep/ev-5/1/en',
      tts_url: '',
      caption_url: '',
      captions_enabled: false,
      token: makeFakeJwt(Math.floor(Date.now() / 1000) + 600),
      audio_delay_ms: 200,
      source_lang_code: 'en',
      target_lang_code: 'en',
      headless: false,
      target_origin: '*',
      allowed_origins: [],
    });

    const audioEl = doc.getElementById('embed-audio');
    audioEl.play = function () { clientPlayCalls++; return Promise.resolve(); };
    audioEl.pause = function () { clientPauseCalls++; };

    mod.initEmbedPlayer({
      document: doc,
      window: { location: { protocol: 'https:', host: 'example.com' }, setTimeout, clearTimeout },
      createWhepClient() {
        return {
          start(opts) {
            whepOpts = opts;
            opts.onState({ peerConnection: 'connected' });
          },
        };
      },
    });

    assert(
      whepOpts && whepOpts.whepUrl === 'https://example.com/whep/ev-5/1/en' && whepOpts.audioDelayMs === 200,
      'Passes whep_url and audio_delay_ms to createWhepClient().start()'
    );
    await doc.getElementById('play-btn').listeners.click();
    await Promise.resolve();
    assert(clientPlayCalls === 1, 'Play button triggers WHEP audioEl.play()');
    await doc.getElementById('play-btn').listeners.click();
    assert(clientPauseCalls === 1, 'Second click pauses WHEP audioEl.pause()');
  }

  // Test 7: Headless captions-only ("none") mode connects captionWs and emits subtitle postMessage
  console.log('\nTest 7: Headless captions-only mode');
  {
    const sockets = [];
    class FakeWS {
      constructor(url) { this.url = url; sockets.push(this); }
      close() {}
    }
    const posted = [];
    const doc = makeFakeDoc({
      audio_mode: 'none',
      whep_url: '',
      tts_url: '',
      caption_url: 'wss://example.com/ws/captions/ev-5-de',
      captions_enabled: true,
      token: makeFakeJwt(Math.floor(Date.now() / 1000) + 600),
      audio_delay_ms: 0,
      source_lang_code: 'de',
      target_lang_code: 'de',
      headless: true,
      target_origin: '*',
      allowed_origins: [],
    });
    mod.initEmbedPlayer({
      document: doc,
      window: {
        location: { protocol: 'https:', host: 'example.com' },
        parent: { postMessage(msg) { posted.push(msg); } },
        addEventListener() {},
        setTimeout,
        clearTimeout,
      },
      WebSocket: FakeWS,
    });
    assert(sockets.length === 1, 'Headless captions-only connects captionWs');
    sockets[0].onopen();
    assert(doc.getElementById('status-text').textContent === 'Live', 'Updates status from Connecting captions to Live');
    sockets[0].onmessage({
      data: JSON.stringify({ type: 'translated_caption', language_code: 'de', text: 'Hallo Welt' }),
    });
    assert(
      posted.some((m) => m.type === 'subtitle' && m.payload.text === 'Hallo Welt'),
      'Posts subtitle message to parent in headless captions-only mode'
    );
  }

  // Test 8: Audio blocked transient status clears on successful retry and playing class toggles
  console.log('\nTest 8: Audio blocked clears on retry and playing class toggles');
  {
    const sockets = [];
    class FakeWS {
      constructor(url) { this.url = url; this.binaryType = ''; sockets.push(this); }
      close() {}
    }
    let attempt = 0;
    class FakeAudioCtx {
      constructor() { this.state = 'suspended'; this.destination = {}; }
      createGain() { return { gain: { value: 1 }, connect() {} }; }
      resume() {
        attempt++;
        if (attempt === 1) return Promise.reject(new Error('NotAllowedError'));
        this.state = 'running';
        return Promise.resolve();
      }
      suspend() { this.state = 'suspended'; return Promise.resolve(); }
    }
    const doc = makeFakeDoc({
      audio_mode: 'tts',
      whep_url: '',
      tts_url: 'wss://example.com/ws/tts/5/es/ev-5-floor',
      caption_url: '',
      captions_enabled: false,
      token: makeFakeJwt(Math.floor(Date.now() / 1000) + 600),
      audio_delay_ms: 0,
      source_lang_code: 'es',
      target_lang_code: 'es',
      headless: false,
      target_origin: '*',
      allowed_origins: [],
    });
    mod.initEmbedPlayer({
      document: doc,
      window: { location: { protocol: 'https:', host: 'example.com' }, setTimeout, clearTimeout },
      WebSocket: FakeWS,
      AudioContext: FakeAudioCtx,
      AudioScheduler: { create() { return { scheduleBuffer() {}, reset() {} }; } },
      TTSParser: { parseFrame() { return { header: { seq: 1 }, audioBytes: new Uint8Array(0) }; } },
    });
    sockets[0].onopen();
    assert(doc.getElementById('status-text').textContent === 'Waiting for speaker', 'Starts at Waiting for speaker');
    doc.getElementById('play-btn').listeners.click();
    for (let i = 0; i < 6; i++) await Promise.resolve();
    assert(doc.getElementById('status-text').textContent === 'Audio blocked', 'Shows Audio blocked on failed play');
    assert(!doc.getElementById('status-dot').className.includes('playing'), 'Dot does not have playing class when blocked');

    doc.getElementById('play-btn').listeners.click();
    for (let i = 0; i < 6; i++) await Promise.resolve();
    assert(doc.getElementById('status-text').textContent === 'Waiting for speaker', 'Restores Waiting for speaker after retry succeeds');
    assert(doc.getElementById('status-dot').className.includes('playing'), 'Dot has playing class while playing');

    doc.getElementById('play-btn').listeners.click();
    assert(!doc.getElementById('status-dot').className.includes('playing'), 'Dot removes playing class on pause');
  }

  // Test 9: targetLang caption handling, normalization, and headless deduplication
  console.log('\nTest 9: targetLang caption handling, normalization, and headless deduplication');
  {
    const sockets = [];
    class FakeWS {
      constructor(url) { this.url = url; sockets.push(this); }
      close() {}
    }

    // Visible UI translating mode (floor -> es)
    const visDoc = makeFakeDoc({
      audio_mode: 'whep',
      whep_url: 'http://localhost:8889/demo/1/floor/whep',
      caption_url: 'wss://example.com/ws/captions/demo-1-es',
      captions_enabled: true,
      token: 'tok',
      source_lang_code: 'floor',
      target_lang_code: 'es',
      headless: false,
      target_origin: '*',
      allowed_origins: [],
    });
    mod.initEmbedPlayer({
      document: visDoc,
      window: { location: { protocol: 'https:', host: 'example.com' }, setTimeout, clearTimeout },
      WebSocket: FakeWS,
      createWhepClient: () => ({ start() {}, stop() {} }),
    });
    sockets[0].onmessage({ data: JSON.stringify({ type: 'caption', status: 'final', text: 'Nativo', segment_id: 's0' }) });
    assert(
      visDoc.getElementById('embed-caption-history').children.length === 1 &&
        visDoc.getElementById('embed-caption-history').children[0].textContent === 'Nativo',
      'Visible translating mode renders native target-booth caption'
    );
    sockets[0].onmessage({ data: JSON.stringify({ type: 'translated_caption', status: 'final', text: 'Nativo', segment_id: 's0' }) });
    assert(
      visDoc.getElementById('embed-caption-history').children.length === 1,
      'Visible translating mode deduplicates matching translated_caption segment_id'
    );
    sockets[0].onmessage({ data: JSON.stringify({ type: 'translated_caption', status: 'final', text: 'Hola', segment_id: 's1' }) });
    sockets[0].onmessage({ data: JSON.stringify({ type: 'translation', language_code: 'ES', text: 'Mundo', segment_id: 's2' }) });
    sockets[0].onmessage({ data: JSON.stringify({ type: 'translation', text: 'Sin idioma', segment_id: 's3' }) });
    sockets[0].onmessage({ data: JSON.stringify({ type: 'translation', language_code: 'fr', text: 'Ignored', segment_id: 's4' }) });
    assert(visDoc.getElementById('embed-caption-history').children.length === 4, 'Visible translating mode renders native, translated_caption, and valid translation frames');

    // Normalized same-language visible mode (EN vs en)
    const normDoc = makeFakeDoc({
      audio_mode: 'whep',
      whep_url: 'http://localhost:8889/demo/1/en/whep',
      caption_url: 'wss://example.com/ws/captions/demo-1-en',
      captions_enabled: true,
      token: 'tok',
      source_lang_code: 'EN',
      target_lang_code: 'en',
      headless: false,
      target_origin: '*',
      allowed_origins: [],
    });
    mod.initEmbedPlayer({
      document: normDoc,
      window: { location: { protocol: 'https:', host: 'example.com' }, setTimeout, clearTimeout },
      WebSocket: FakeWS,
      createWhepClient: () => ({ start() {}, stop() {} }),
    });
    sockets[1].onmessage({ data: JSON.stringify({ type: 'caption', status: 'final', text: 'Normal EN' }) });
    assert(normDoc.getElementById('embed-caption-history').children.length === 1, 'Case-only source/target preserves source captions');

    // Headless deduplication, seq isolation, clear, and 50-key cap
    const posted = [];
    const hlDoc = makeFakeDoc({
      audio_mode: 'whep',
      whep_url: 'http://localhost:8889/demo/1/en/whep',
      caption_url: 'wss://example.com/ws/captions/demo-1-en',
      captions_enabled: true,
      token: 'tok',
      source_lang_code: 'EN',
      target_lang_code: ' en ',
      headless: true,
      target_origin: '*',
      allowed_origins: [],
    });
    mod.initEmbedPlayer({
      document: hlDoc,
      window: {
        location: { protocol: 'https:', host: 'example.com' },
        parent: { postMessage(msg) { posted.push(msg); } },
        addEventListener() {},
        setTimeout,
        clearTimeout,
      },
      WebSocket: FakeWS,
      createWhepClient: () => ({ start() {}, stop() {} }),
    });
    sockets[2].onmessage({ data: JSON.stringify({ type: 'caption', status: 'final', text: 'First', segment_id: 'a', seq: 1 }) });
    sockets[2].onmessage({ data: JSON.stringify({ type: 'caption', status: 'final', text: 'Second', segment_id: 'b', seq: 2 }) });
    sockets[2].onmessage({ data: JSON.stringify({ type: 'translated_caption', status: 'final', text: 'Second', segment_id: 'b', seq: 2 }) });
    assert(posted.length === 2 && posted[1].payload.text === 'First Second', 'Headless suppresses duplicate final segment_id');

    sockets[2].onmessage({ data: JSON.stringify({ type: 'caption', status: 'final', text: 'SeqOnly', seq: 42 }) });
    sockets[2].onmessage({ data: JSON.stringify({ type: 'translated_caption', status: 'final', text: 'SeqOnly', seq: 42 }) });
    sockets[2].onmessage({ data: JSON.stringify({ type: 'caption', status: 'final', text: 'Seg42', segment_id: '42' }) });
    assert(posted.length === 4 && posted[3].payload.text === 'SeqOnly Seg42', 'Headless isolates seq:42 from segment_id "42"');

    sockets[2].onmessage({ data: JSON.stringify({ type: 'translated_caption', status: 'clear', text: '' }) });
    assert(posted.length === 5 && posted[4].payload.text === '', 'Headless clear resets displayText');

    for (let i = 1; i <= 51; i++) {
      sockets[2].onmessage({ data: JSON.stringify({ type: 'caption', status: 'final', text: `K${i}`, segment_id: `cap-${i}` }) });
    }
    const beforeCap = posted.length;
    sockets[2].onmessage({ data: JSON.stringify({ type: 'caption', status: 'final', text: 'K2', segment_id: 'cap-2' }) });
    assert(posted.length === beforeCap, 'Key within 50-key cap remains deduplicated');
    sockets[2].onmessage({ data: JSON.stringify({ type: 'caption', status: 'final', text: 'K1', segment_id: 'cap-1' }) });
    assert(posted.length === beforeCap + 1, 'Key evicted past 50-key cap is accepted again');
  }

  console.log(`\n=== Results: ${passed} passed, ${failed} failed ===\n`);
  process.exit(failed > 0 ? 1 : 0);
}

runTests().catch((err) => {
  console.error(err);
  process.exit(1);
});
