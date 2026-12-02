/** Exercise the production booth socket callbacks with controlled transport and timers. */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import { createBackoff, finalCloseMessage } from '../portal/static/js/booth-reconnect.js'
import { micIsActive, watchMicTracks } from '../portal/static/js/mic-activity.js'

const source = readFileSync(new URL('../portal/static/js/interpreter-booth.js', import.meta.url), 'utf8')
  .replace(/^import .* from '\.\/booth-reconnect.js'\r?\n/, '')
  .replace(/^import .* from '\.\/mic-activity.js'\r?\n/, '')
  .replace('boot().catch((error) => {', 'Promise.resolve().catch((error) => {')

function harness({ getUserMedia = async () => ({ getAudioTracks: () => [] }) } = {}) {
  const timers = new Map()
  const sockets = []
  const events = []
  let timerId = 0
  class Socket {
    static OPEN = 1
    constructor() { this.handlers = {}; this.sent = []; sockets.push(this) }
    addEventListener(type, fn) { this.handlers[type] = fn }
    send(data) { this.sent.push(JSON.parse(data)) }
    open() { this.readyState = 1; this.handlers.open() }
    close(code = 1006) { this.readyState = 3; this.handlers.close({ code }) }
    message(data) { this.handlers.message({ data: JSON.stringify(data) }) }
  }
  const context = vm.createContext({
    console, URL, Promise, WebSocket: Socket, createBackoff, finalCloseMessage, micIsActive, watchMicTracks,
    document: { getElementById: (id) => id === 'interpreter-portal'
      ? { dataset: { boothId: 'test-1-en', eventSlug: 'test', roomId: '1' } } : null },
    localStorage: { getItem: () => null },
    window: { location: { protocol: 'https:', host: 'example.test' } },
    setTimeout: (fn, delay) => { timers.set(++timerId, { fn, delay }); return timerId },
    clearTimeout: (id) => timers.delete(id),
    navigator: { mediaDevices: { getUserMedia } },
    events,
  })
  vm.runInContext(source + `
    render = () => {};
    setBadge = (_, label) => events.push(label);
    showError = (message) => events.push(message);
    acquireJwt = async () => {};
    applyBoothState = (payload) => {
      state.activeInterpreterId = payload.active_interpreter_id;
      state.broadcastUnlocked = payload.broadcast_unlocked;
    };
    joinMonitoringFeed = () => events.push('monitor-started');
    stopLiveIngest = async () => { events.push('publish-stopped'); state.ingestConnected = false; };
    renderMicControls = () => {};
    startMicMeter = () => {};
    globalThis.api = { state, connectWebSocket, reconnectBackoff, watchMicDevice, currentMicActive, ensureMicStream };
  `, context)
  return { ...context.api, timers, sockets, events }
}

const h = harness()
h.state.joinRequested = true
const connected = h.connectWebSocket()
h.sockets[0].open()
await connected
assert.equal(h.sockets[0].sent.length, 1, 'opening a socket joins once')
h.sockets[0].message({ type: 'booth:joined', participant_id: 'original', state: {
  active_interpreter_id: 'original', broadcast_unlocked: true,
} })
assert.equal(h.state.participantId, 'original')
h.state.ingestConnected = true
h.sockets[0].close()
assert.equal(h.state.joined, false)
assert.equal(h.timers.size, 1, 'one retry after a disconnect')
const retry = [...h.timers.values()][0]
h.timers.clear()
await retry.fn()
h.sockets[1].open()
assert.equal(h.sockets[1].sent[0].participant_id, 'original', 'rejoin sends previous identity')
h.sockets[1].message({ type: 'booth:joined', participant_id: 'original', state: {
  active_interpreter_id: 'original', broadcast_unlocked: true,
} })
assert.equal(h.sockets[1].sent.at(-1).ingest_connected, true, 'surviving ingest is reported again')
assert.equal(h.events.filter((e) => e === 'monitor-started').length, 1, 'monitor is not reloaded')

h.sockets[0].message({ type: 'booth:joined', participant_id: 'stale', state: {} })
assert.equal(h.state.participantId, 'original', 'messages from an old socket are ignored')
h.sockets[0].close()
assert.equal(h.state.ws, h.sockets[1], 'old close cannot replace the current socket')

h.sockets[1].message({ type: 'booth:joined', participant_id: 'new-id', state: {
  active_interpreter_id: 'backup', broadcast_unlocked: true,
} })
assert.ok(h.events.includes('publish-stopped'), 'rejoin cannot keep publishing over the backup')

for (const code of [4001, 4003]) {
  const revoked = harness()
  revoked.state.joinRequested = true
  const opening = revoked.connectWebSocket()
  revoked.sockets[0].open()
  await opening
  const track = { enabled: true }
  revoked.state.micStream = { getAudioTracks: () => [track] }
  revoked.state.micMuted = false
  revoked.state.ingestConnected = true
  revoked.sockets[0].close(code)
  assert.equal(revoked.state.stopReconnecting, true)
  assert.equal(revoked.timers.size, 0, `${code} must not retry`)
  assert.equal(track.enabled, false, `${code} immediately mutes the microphone`)
  assert.ok(revoked.events.includes('publish-stopped'), `${code} stops publishing`)
}

const pending = harness()
const initial = pending.connectWebSocket()
const timeout = [...pending.timers.values()][0]
timeout.fn()
await initial
pending.state.joinRequested = true
pending.sockets[0].open()
assert.equal(pending.sockets[0].sent.length, 1, 'a slow initial connection still joins')

const denied = harness()
denied.state.joinRequested = true
for (let attempt = 0; attempt < 3; attempt++) {
  const p = denied.connectWebSocket()
  denied.sockets.at(-1).open()
  await p
  denied.sockets.at(-1).close()
  const delay = [...denied.timers.values()][0].delay
  assert.ok(delay >= 500 * (2 ** attempt), 'opening without joining must not reset backoff')
  denied.timers.clear()
  denied.state.reconnectTimer = null
}
// Muting the device itself, not the booth's Mute button, must reach the other participants (#1214).
{
  class DeviceTrack {
    constructor() { this.muted = false; this.readyState = 'live'; this.listeners = {} }
    addEventListener(type, fn) { this.listeners[type] = fn }
    removeEventListener(type) { delete this.listeners[type] }
    deviceMute() { this.muted = true; this.listeners.mute() }
    deviceUnmute() { this.muted = false; this.listeners.unmute() }
  }
  const mic = harness()
  mic.state.joinRequested = true
  const opening = mic.connectWebSocket()
  mic.sockets[0].open()
  await opening
  mic.sockets[0].message({ type: 'booth:joined', participant_id: 'me', state: {
    active_interpreter_id: 'me', broadcast_unlocked: true,
  } })
  mic.state.micMuted = false
  mic.state.ingestConnected = true
  const track = new DeviceTrack()
  mic.watchMicDevice({ getAudioTracks: () => [track] })
  const lastSent = () => mic.sockets[0].sent.at(-1)

  track.deviceMute()
  assert.equal(mic.state.micDeviceMuted, true, 'the device mute is remembered')
  assert.equal(mic.currentMicActive(), false, 'a device-muted microphone is not speaking')
  assert.deepEqual(lastSent(), { type: 'booth:update-state', mic_active: false }, 'the device mute is sent to the booth')

  track.deviceUnmute()
  assert.deepEqual(lastSent(), { type: 'booth:update-state', mic_active: true }, 'the device unmute is sent to the booth')

  mic.state.micMuted = true
  const before = mic.sockets[0].sent.length
  track.deviceMute()
  track.deviceUnmute()
  assert.deepEqual(lastSent(), { type: 'booth:update-state', mic_active: false }, 'the Mute button still wins over the device')
  assert.equal(mic.sockets[0].sent.length, before + 2, 'each change is sent')

  mic.state.micMuted = false
  mic.state.ingestConnected = false
  const idle = mic.sockets[0].sent.length
  track.deviceMute()
  assert.equal(mic.sockets[0].sent.length, idle, 'nothing is sent while the booth is not publishing')

  // Handing over: the stream is still up while it stops, but the server would refuse
  // mic_active from someone who is no longer the active interpreter.
  track.deviceUnmute()
  mic.state.ingestConnected = true
  mic.state.activeInterpreterId = 'someone-else'
  const handingOver = mic.sockets[0].sent.length
  track.deviceMute()
  track.deviceUnmute()
  assert.equal(mic.sockets[0].sent.length, handingOver, 'nothing is sent after losing the active role')
}

// Going live and pressing Unmute at the same moment must open the microphone once, so the
// published stream is the one being watched for device mutes.
{
  const requests = []
  const mic = harness({
    getUserMedia: () => new Promise((resolve, reject) => requests.push({ resolve, reject })),
  })
  const first = mic.ensureMicStream()
  const second = mic.ensureMicStream()
  assert.equal(requests.length, 1, 'overlapping callers share one microphone request')
  const stream = { getAudioTracks: () => [] }
  requests[0].resolve(stream)
  assert.equal(await first, stream)
  assert.equal(await second, stream, 'both callers get the same stream')
  assert.equal(await mic.ensureMicStream(), stream, 'later calls reuse it')
  assert.equal(requests.length, 1)

  const denied = harness({
    getUserMedia: () => new Promise((resolve, reject) => requests.push({ resolve, reject })),
  })
  const refused = denied.ensureMicStream()
  requests.at(-1).reject(new Error('Permission denied'))
  await assert.rejects(refused, /Permission denied/)
  const retry = denied.ensureMicStream()
  assert.equal(requests.length, 3, 'a refused request can be tried again')
  requests.at(-1).resolve(stream)
  assert.equal(await retry, stream)
}

console.log('Booth socket lifecycle checks passed')

// Switching floor sources must release the old player so both feeds never play together.
{
  const switches = []
  const selector = { value: 'floor' }
  const frame = { removeAttribute: () => switches.push('leave-jitsi') }
  const elements = {
    'interpreter-portal': { dataset: { jitsiUrl: 'https://meet.example/room' } },
    'monitor-source': selector,
    'meeting-player': { classList: { toggle() {} } },
    'floor-player': { classList: { toggle() {} } },
    'floor-audio': { dataset: { url: '/event/1/floor/whep' } },
    'floor-status': {},
    'jitsi-frame': frame,
  }
  const context = vm.createContext({
    URL, URLSearchParams, createBackoff, localStorage: { getItem: () => null },
    document: { getElementById: (id) => elements[id] },
    createWhepClient: () => ({
      start: ({ whepUrl }) => switches.push(whepUrl),
      stop: () => switches.push('stop-floor'),
    }),
  })
  vm.runInContext(source + '\nshowError = () => {}; joinMonitoringFeed()', context)
  assert.deepEqual(switches, ['leave-jitsi', '/event/1/floor/whep'])
  selector.value = 'jitsi'
  selector.onchange()
  assert.equal(switches.at(-1), 'stop-floor')
  assert.match(frame.src, /^https:\/\/meet\.example\/room#/)

  const hls = {
    dataset: { url: '/hls/event/1/floor/?muted=false' },
    removeAttribute(name) { delete this[name] },
  }
  elements['floor-hls'] = hls
  selector.value = 'floor'
  selector.onchange()
  assert.equal(hls.src, hls.dataset.url)
  assert.equal(switches.at(-1), 'leave-jitsi')
  selector.value = 'jitsi'
  selector.onchange()
  assert.equal(hls.src, undefined)
}

// Copying the listener URL must work without navigator.clipboard and report failures.
{
  const flushMicrotasks = async () => {
    for (let i = 0; i < 6; i += 1) await Promise.resolve()
  }

  function createClipboardHarness({ clipboard, execCommandResult = true, createElementError = null } = {}) {
    const timers = new Map()
    let timerId = 0
    const createdTextareas = []
    const attached = new Set()
    const loggedErrors = []
    const handlers = {}
    const noopTarget = { addEventListener() {} }
    const copyBtn = {
      textContent: 'Copy',
      focused: 0,
      focus() { this.focused += 1 },
      addEventListener(type, fn) { handlers[type] = fn },
    }
    const elements = {
      'interpreter-portal': { dataset: {} },
      'handover-btn': noopTarget,
      'chat-form': noopTarget,
      'toggle-mic': noopTarget,
      'mic-device-select': noopTarget,
      'show-virtual-devices': noopTarget,
      'mic-test-btn': noopTarget,
      'preflight-retry': noopTarget,
      'listener-url-display': { textContent: 'https://example.test/listener/pycon' },
      'copy-listener-url': copyBtn,
    }
    const execCalls = []
    const context = vm.createContext({
      URL, URLSearchParams, createBackoff, localStorage: { getItem: () => null },
      console: { ...console, error: (...args) => loggedErrors.push(args) },
      setTimeout: (fn, delay) => { timers.set(++timerId, { fn, delay }); return timerId },
      clearTimeout: (id) => timers.delete(id),
      navigator: clipboard === undefined ? {} : { clipboard },
      document: {
        getElementById: (id) => elements[id] || null,
        addEventListener() {},
        createElement: (tag) => {
          assert.equal(tag, 'textarea')
          if (createElementError) throw createElementError
          const ta = {
            value: '',
            style: {},
            focused: false,
            selected: false,
            removed: false,
            focus() { this.focused = true },
            select() { this.selected = true },
            remove() {
              this.removed = true
              attached.delete(this)
            },
          }
          createdTextareas.push(ta)
          return ta
        },
        body: {
          appendChild: (el) => {
            attached.add(el)
            return el
          },
        },
        execCommand: (cmd) => {
          execCalls.push(cmd)
          if (execCommandResult instanceof Error) throw execCommandResult
          const activeTa = [...attached].find((el) => el.selected && el.value)
          if (!activeTa) return false
          return execCommandResult
        },
      },
      window: {
        location: { protocol: 'https:', host: 'example.test' },
        addEventListener() {},
      },
    })
    vm.runInContext(source + '\nbindEventHandlers();', context)
    assert.equal(typeof handlers.click, 'function', 'bindEventHandlers must register click handler on #copy-listener-url')
    async function clickCopy() {
      handlers.click()
      await flushMicrotasks()
    }
    return { clickCopy, copyBtn, timers, createdTextareas, execCalls, loggedErrors }
  }

  // 1. navigator.clipboard succeeds via click handler
  const copiedTexts = []
  const h1 = createClipboardHarness({
    clipboard: { writeText: async (text) => { copiedTexts.push(text) } },
  })
  await h1.clickCopy()
  assert.deepEqual(copiedTexts, ['https://example.test/listener/pycon'])
  assert.equal(h1.copyBtn.textContent, 'Copied!')
  assert.equal(h1.timers.size, 1)
  for (const { fn, delay } of h1.timers.values()) {
    assert.equal(delay, 2000, 'Copied! feedback resets after 2000ms')
    fn()
  }
  assert.equal(h1.copyBtn.textContent, 'Copy')

  // 2. navigator.clipboard missing (non-HTTPS LAN context) falls back to attached/selected textarea + execCommand
  const h2 = createClipboardHarness({ clipboard: undefined, execCommandResult: true })
  await h2.clickCopy()
  assert.deepEqual(h2.execCalls, ['copy'])
  assert.equal(h2.createdTextareas.length, 1)
  assert.equal(h2.createdTextareas[0].value, 'https://example.test/listener/pycon')
  assert.equal(h2.createdTextareas[0].focused, true)
  assert.equal(h2.createdTextareas[0].selected, true)
  assert.equal(h2.createdTextareas[0].removed, true)
  assert.equal(h2.copyBtn.focused, 1)
  assert.equal(h2.copyBtn.textContent, 'Copied!')

  // 3. navigator.clipboard rejects, fallback succeeds
  const h3 = createClipboardHarness({
    clipboard: { writeText: async () => { throw new Error('NotAllowedError') } },
    execCommandResult: true,
  })
  await h3.clickCopy()
  assert.deepEqual(h3.execCalls, ['copy'])
  assert.equal(h3.copyBtn.textContent, 'Copied!')
  assert.equal(h3.loggedErrors.length, 1)

  // 4. Both clipboard and fallback fail -> user sees 'Copy failed' then resets to 'Copy' after 2000ms
  const h4 = createClipboardHarness({
    clipboard: { writeText: async () => { throw new Error('NotAllowedError') } },
    execCommandResult: false,
  })
  await h4.clickCopy()
  assert.equal(h4.copyBtn.textContent, 'Copy failed')
  assert.equal(h4.timers.size, 1)
  for (const { fn, delay } of h4.timers.values()) {
    assert.equal(delay, 2000, 'Copy failed feedback resets after 2000ms')
    fn()
  }
  assert.equal(h4.copyBtn.textContent, 'Copy')

  // 5. Fallback DOM setup failure logs contextual error and shows 'Copy failed'
  const h5 = createClipboardHarness({
    clipboard: undefined,
    createElementError: new Error('DOM unavailable'),
  })
  await h5.clickCopy()
  assert.equal(h5.copyBtn.textContent, 'Copy failed')
  assert.equal(h5.loggedErrors.length, 1)
  assert.match(String(h5.loggedErrors[0][0]), /execCommand fallback/)
  for (const { fn, delay } of h5.timers.values()) {
    assert.equal(delay, 2000)
    fn()
  }
  assert.equal(h5.copyBtn.textContent, 'Copy')

  // 6. Repeated clicks clear the earlier reset timer
  const h6 = createClipboardHarness({
    clipboard: { writeText: async () => {} },
  })
  await h6.clickCopy()
  assert.equal(h6.timers.size, 1)
  await h6.clickCopy()
  assert.equal(h6.timers.size, 1, 'earlier timer is cleared before scheduling a new reset')
}

