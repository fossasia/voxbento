/** Exercise the production booth socket callbacks with controlled transport and timers. */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import { createBackoff, finalCloseMessage } from '../portal/static/js/booth-reconnect.js'
import { micIsActive, watchMicTracks } from '../portal/static/js/mic-activity.js'
import { createCoughKey, isCoughShortcut, isTypingTarget, micTrackEnabled } from '../portal/static/js/cough-key.js'

const source = readFileSync(new URL('../portal/static/js/interpreter-booth.js', import.meta.url), 'utf8')
  .replace(/^import .* from '\.\/booth-reconnect.js'\r?\n/, '')
  .replace(/^import .* from '\.\/mic-activity.js'\r?\n/, '')
  .replace(/^import .* from '\.\/cough-key.js'\r?\n/m, '')
  .replace('boot().catch((error) => {', 'Promise.resolve().catch((error) => {')

const coughKeyModule = { createCoughKey, isCoughShortcut, isTypingTarget, micTrackEnabled }

function harness({
  getUserMedia = async () => ({ getAudioTracks: () => [] }), realBoothState = false, boothToken = '', fetchImpl,
} = {}) {
  const timers = new Map()
  const sockets = []
  const events = []
  const badge = { label: '' }
  const fetchCalls = []
  const fetchRequest = fetchImpl || (async () => { throw new Error('Unexpected fetch') })
  let timerId = 0
  class Socket {
    static OPEN = 1
    constructor(url) { this.url = url; this.handlers = {}; this.sent = []; sockets.push(this) }
    addEventListener(type, fn) { this.handlers[type] = fn }
    send(data) { this.sent.push(JSON.parse(data)) }
    open() { this.readyState = 1; this.handlers.open() }
    close(code = 1006) { this.readyState = 3; this.handlers.close({ code }) }
    message(data) { this.handlers.message({ data: JSON.stringify(data) }) }
  }
  const context = vm.createContext({
    console, URL, Promise, WebSocket: Socket, createBackoff, finalCloseMessage, micIsActive, watchMicTracks,
    ...coughKeyModule,
    document: { getElementById: (id) => id === 'interpreter-portal'
      ? { dataset: { boothId: 'test-1-en', eventSlug: 'test', roomId: '1', boothToken } } : null },
    fetch: (...args) => { fetchCalls.push(args); return fetchRequest(...args) },
    localStorage: { getItem: () => null },
    window: { location: { protocol: 'https:', host: 'example.test' } },
    setTimeout: (fn, delay) => { timers.set(++timerId, { fn, delay }); return timerId },
    clearTimeout: (id) => timers.delete(id),
    navigator: { mediaDevices: { getUserMedia } },
    events, badge,
  })
  vm.runInContext(source + `
    render = () => {};
    setBadge = (_, label) => { badge.label = label; events.push(label); };
    showError = (message) => events.push(message);
    if (!${realBoothState}) applyBoothState = (payload) => {
      state.activeInterpreterId = payload.active_interpreter_id;
      state.broadcastUnlocked = payload.broadcast_unlocked;
    };
    setBoothVolume = () => {};
    startBoothAudioListening = () => {};
    attemptRelayStart = () => events.push('publish-starting');
    joinMonitoringFeed = () => events.push('monitor-started');
    stopLiveIngest = async () => { events.push('publish-stopped'); state.ingestConnected = false; };
    startTranscription = async () => events.push('captions-started');
    renderMicControls = () => {};
    startMicMeter = () => {};
    globalThis.api = {
      state, acquireJwt, connectWebSocket, reconnectBackoff, watchMicDevice, currentMicActive, ensureMicStream,
      applyBoothState, coughKey, syncMicTracks, toggleMicMute, elements, bindCoughButton, bindCoughShortcuts,
      bindEventHandlers,
    };
  `, context)
  return { ...context.api, context, timers, sockets, events, fetchCalls, badge }
}

// Validate requests at the mock boundary and again in the test because the
// production exchange deliberately catches network errors.
function legacyExchange(expectedToken, respond) {
  return async (url, options) => {
    assert.equal(url, '/api/auth/token')
    assert.equal(options?.method, 'POST')
    assert.equal(options?.headers?.['Content-Type'], 'application/json')
    assert.deepEqual(JSON.parse(options.body), { token: expectedToken })
    assert.ok(expectedToken, 'a legacy token is required')
    return respond()
  }
}

function assertLegacyRequests(h, token, count) {
  assert.equal(h.fetchCalls.length, count)
  for (const [url, options] of h.fetchCalls) {
    assert.equal(url, '/api/auth/token')
    assert.equal(options.method, 'POST')
    assert.deepEqual(JSON.parse(options.body), { token })
  }
}

const issued = () => ({ ok: true, json: async () => ({ access_token: 'issued-jwt' }) })
const refused = () => ({ ok: false, status: 401 })
{
  const sessionAuth = harness()
  await sessionAuth.acquireJwt()
  assert.equal(sessionAuth.fetchCalls.length, 0, 'no token means no legacy exchange')

  const legacyAuth = harness({
    boothToken: 'configured-master-token',
    fetchImpl: legacyExchange('configured-master-token', issued),
  })
  await legacyAuth.acquireJwt()
  assertLegacyRequests(legacyAuth, 'configured-master-token', 1)
  assert.equal(legacyAuth.state.jwt, 'issued-jwt')

  const rejectedLegacyToken = harness({
    boothToken: 'invalid-secret',
    fetchImpl: legacyExchange('invalid-secret', refused),
  })
  const warnings = []
  const warn = console.warn
  console.warn = (...args) => warnings.push(args)
  try {
    await rejectedLegacyToken.acquireJwt()
  } finally {
    console.warn = warn
  }
  assertLegacyRequests(rejectedLegacyToken, 'invalid-secret', 1)
  assert.equal(rejectedLegacyToken.state.jwt, null)
  assert.match(warnings[0][0], /HTTP 401/)
  assert.equal(JSON.stringify(warnings).includes('invalid-secret'), false)
  const opening = rejectedLegacyToken.connectWebSocket()
  assert.equal(new URL(rejectedLegacyToken.sockets[0].url).searchParams.has('token'), false)
  rejectedLegacyToken.sockets[0].open()
  await opening
}

const h = harness()
h.state.joinRequested = true
const connected = h.connectWebSocket()
h.sockets[0].open()
await connected
assert.equal(h.sockets[0].sent.length, 1, 'opening a socket joins once')
assert.equal(h.badge.label, 'Joining booth', 'socket open is still joining')
assert.equal(h.events.includes('Connected'), false, 'no premature connected badge')
h.sockets[0].message({ type: 'booth:joined', participant_id: 'original', state: {
  active_interpreter_id: 'original', broadcast_unlocked: true,
} })
assert.equal(h.state.participantId, 'original')
assert.equal(h.badge.label, 'Connected', 'Connected is shown after booth:joined')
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
assert.equal(h.events.filter((event) => event === 'captions-started').length, 1, 'captions start again')
assert.equal(h.events.filter((e) => e === 'monitor-started').length, 1, 'monitor is not reloaded')

h.sockets[0].message({ type: 'booth:joined', participant_id: 'stale', state: {} })
assert.equal(h.state.participantId, 'original', 'messages from an old socket are ignored')
h.sockets[0].close()
assert.equal(h.state.ws, h.sockets[1], 'old close cannot replace the current socket')

h.sockets[1].message({ type: 'booth:joined', participant_id: 'new-id', state: {
  active_interpreter_id: 'backup', broadcast_unlocked: true,
} })
assert.ok(h.events.includes('publish-stopped'), 'rejoin cannot keep publishing over the backup')

const deniedJoin = harness()
deniedJoin.state.joinRequested = true
const deniedOpening = deniedJoin.connectWebSocket()
deniedJoin.sockets[0].open()
await deniedOpening
deniedJoin.sockets[0].message({ type: 'booth:error', message: 'Caption provider failed.' })
assert.equal(deniedJoin.badge.label, 'Joining booth', 'operational errors do not imply join failure')
assert.equal(deniedJoin.events.at(-1), 'Caption provider failed.')
deniedJoin.sockets[0].message({
  type: 'booth:error', request_type: 'booth:join', message: 'No role assigned for this session.',
})
assert.equal(deniedJoin.events.at(-1), 'No role assigned for this session.')
assert.equal(deniedJoin.badge.label, 'Booth join failed')
h.sockets[1].message({ type: 'booth:error', message: 'Transcription provider failed.' })
assert.equal(h.badge.label, 'Connected', 'operational errors after joining keep the connection badge')
assert.equal(h.events.at(-1), 'Transcription provider failed.')

// A failed renewal must drop the old query JWT so cookie auth can settle the reconnect.
for (const failure of [refused, () => { throw new Error('network unavailable') }]) {
  let renewal = false
  const retrying = harness({
    boothToken: 'configured-master-token',
    fetchImpl: legacyExchange('configured-master-token', () => renewal ? failure() : issued()),
  })
  await retrying.acquireJwt()
  const opening = retrying.connectWebSocket()
  assert.equal(new URL(retrying.sockets[0].url).searchParams.get('token'), 'issued-jwt')
  retrying.sockets[0].open()
  await opening
  retrying.sockets[0].message({ type: 'booth:joined', participant_id: 'me', state: {} })
  retrying.sockets[0].close()
  renewal = true
  const retry = [...retrying.timers.values()][0]
  retrying.timers.clear()
  const warn = console.warn
  console.warn = () => {}
  try {
    await retry.fn()
  } finally {
    console.warn = warn
  }
  assertLegacyRequests(retrying, 'configured-master-token', 2)
  assert.equal(retrying.state.jwt, null)
  assert.equal(new URL(retrying.sockets[1].url).searchParams.has('token'), false)
  retrying.sockets[1].open()
  retrying.sockets[1].message({ type: 'booth:joined', participant_id: 'me', state: {} })
  assert.equal(retrying.badge.label, 'Connected')
}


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

// The cough key (#1395) only cuts the microphone track; Mute and a handover always win over it.
{
  /** Something that takes event listeners, like `document`, `window` or the Cough button. */
  function eventTarget(props = {}) {
    const handlers = {}
    return {
      ...props,
      addEventListener(type, fn) { (handlers[type] ??= []).push(fn) },
      fire(type, event = {}) {
        const full = { preventDefault() {}, stopPropagation() {}, ...event }
        for (const fn of handlers[type] || []) fn(full)
        return full
      },
    }
  }

  async function liveBooth({ broadcastUnlocked = true, getUserMedia } = {}) {
    const booth = harness({ realBoothState: true, ...(getUserMedia ? { getUserMedia } : {}) })
    booth.state.joinRequested = true
    const opening = booth.connectWebSocket()
    booth.sockets[0].open()
    await opening
    booth.sockets[0].message({ type: 'booth:joined', participant_id: 'me', state: {
      active_interpreter_id: 'me', broadcast_unlocked: broadcastUnlocked, participants: [],
    } })
    booth.state.micMuted = false
    const track = { enabled: true }
    booth.state.micStream = { getAudioTracks: () => [track] }
    booth.syncMicTracks()
    booth.state.ingestConnected = true
    // The C key: the booth's own listeners, on stand-ins for document and window.
    const doc = eventTarget({ activeElement: null, hidden: false })
    const win = eventTarget()
    booth.bindCoughShortcuts(doc, win)
    const keyC = (type, event = {}) => doc.fire(type, { code: 'KeyC', ...event })
    // The Cough button.
    const button = eventTarget()
    booth.elements.coughBtn = button
    booth.bindCoughButton()
    return { booth, track, doc, win, keyC, button }
  }

  {
    const { booth, track, keyC } = await liveBooth()
    assert.equal(track.enabled, true)
    const sent = booth.sockets[0].sent.length
    keyC('keydown')
    assert.equal(track.enabled, false, 'holding C cuts the microphone')
    assert.equal(booth.currentMicActive(), true, 'the interpreter is still live while coughing')
    keyC('keydown', { repeat: true })
    keyC('keydown', { repeat: true })
    assert.equal(track.enabled, false, 'key repeat keeps the cough held')
    keyC('keyup')
    assert.equal(track.enabled, true, 'letting go of C brings the microphone back')
    assert.equal(booth.sockets[0].sent.length, sent, 'a cough sends nothing to the server')
  }

  {
    const { track, doc, keyC } = await liveBooth()
    keyC('keydown', { ctrlKey: true })
    assert.equal(track.enabled, true, 'Ctrl+C still copies and does not cough')
    doc.activeElement = { tagName: 'TEXTAREA' }
    keyC('keydown')
    assert.equal(track.enabled, true, 'typing a C in the chat box does not cough')
  }

  {
    const { track, win, keyC } = await liveBooth()
    keyC('keydown')
    win.fire('blur')
    assert.equal(track.enabled, true, 'switching to another window ends the cough')
  }

  {
    const { track, doc, keyC } = await liveBooth()
    keyC('keydown')
    doc.hidden = true
    doc.fire('visibilitychange')
    assert.equal(track.enabled, true, 'hiding the tab ends the cough')
  }

  {
    // Clicking into the floor monitor while holding C: its keyup stays inside the iframe.
    const { booth, track, doc, keyC } = await liveBooth()
    keyC('keydown')
    doc.activeElement = { tagName: 'IFRAME' }
    doc.fire('focusout')
    assert.equal(track.enabled, false, 'the focus check waits for focus to settle')
    for (const timer of booth.timers.values()) if (timer.delay === 0) timer.fn()
    assert.equal(track.enabled, true, 'focusing the floor monitor ends the cough')
  }

  {
    const { track, button } = await liveBooth()
    button.fire('pointerdown', { button: 2, pointerId: 1 })
    assert.equal(track.enabled, true, 'a right click does not cough')
    button.fire('pointerdown', { button: 0, pointerId: 1 })
    assert.equal(track.enabled, false, 'holding the button cuts the microphone')
    button.fire('pointerup', { pointerId: 1 })
    assert.equal(track.enabled, true)

    button.fire('pointerdown', { button: 0, pointerId: 2 })
    button.fire('pointercancel', { pointerId: 2 })
    assert.equal(track.enabled, true, 'a cancelled touch ends the cough')

    button.fire('pointerdown', { button: 0, pointerId: 3 })
    button.fire('pointerleave', { pointerId: 3 })
    assert.equal(track.enabled, true, 'sliding off the button ends the cough')
  }

  {
    // A touch is captured to the button; the capture is let go so sliding off still ends the cough.
    const { track, button } = await liveBooth()
    const captured = new Set([7])
    button.hasPointerCapture = (id) => captured.has(id)
    button.releasePointerCapture = (id) => captured.delete(id)
    button.fire('pointerdown', { button: 0, pointerId: 7 })
    assert.equal(captured.has(7), false, 'the touch is no longer captured to the button')
    button.fire('pointerleave', { pointerId: 7 })
    assert.equal(track.enabled, true)
  }

  {
    // Space and Enter on the focused button are held separately.
    const { track, button } = await liveBooth()
    button.fire('keydown', { code: 'Space' })
    button.fire('keydown', { code: 'Enter' })
    button.fire('keyup', { code: 'Space' })
    assert.equal(track.enabled, false, 'Enter still holds the cough after Space is let go')
    button.fire('keyup', { code: 'Enter' })
    assert.equal(track.enabled, true)
    button.fire('keydown', { code: 'Space' })
    button.fire('keydown', { code: 'Enter' })
    button.fire('blur')
    assert.equal(track.enabled, true, 'leaving the button lets go of both keys')
  }

  {
    // A microphone muted on the device has nothing to cough over, and muting it mid-cough ends it.
    const { booth, keyC } = await liveBooth()
    const listeners = []
    const device = {
      enabled: true, muted: false, readyState: 'live',
      addEventListener: (_, fn) => listeners.push(fn), removeEventListener() {},
    }
    booth.state.micStream = { getAudioTracks: () => [device] }
    booth.watchMicDevice(booth.state.micStream)
    keyC('keydown')
    assert.equal(device.enabled, false)
    device.muted = true
    listeners.forEach((fn) => fn())
    assert.equal(booth.coughKey.isHeld(), false, 'a device mute ends the cough')
    keyC('keyup')
    keyC('keydown')
    assert.equal(booth.coughKey.isHeld(), false, 'the cough key does nothing while the device is muted')
  }

  {
    // A new stream that opens already muted on the device ends a cough held from before it.
    const silent = { enabled: true, muted: true, readyState: 'live', addEventListener() {}, removeEventListener() {} }
    const { booth, keyC } = await liveBooth({ getUserMedia: async () => ({ getAudioTracks: () => [silent] }) })
    keyC('keydown')
    booth.state.micStream = null
    await booth.ensureMicStream()
    assert.equal(booth.coughKey.isHeld(), false, 'a device-muted new stream ends the cough')
  }

  {
    const { track, keyC, button } = await liveBooth()
    keyC('keydown')
    button.fire('pointerdown', { button: 0, pointerId: 1 })
    keyC('keyup')
    assert.equal(track.enabled, false, 'the cough lasts while any source is held')
    button.fire('pointerup', { pointerId: 1 })
    assert.equal(track.enabled, true)
  }

  {
    const { booth, track, keyC, button } = await liveBooth({ broadcastUnlocked: false })
    keyC('keydown')
    button.fire('pointerdown', { button: 0, pointerId: 1 })
    assert.equal(booth.coughKey.isHeld(), false, 'the cough key does nothing while broadcast is locked')
    assert.equal(track.enabled, true)
  }

  {
    // A handover in the middle of a cough, before the publish connected: the passive
    // interpreter's microphone must stay off once the cough is let go.
    const { booth, track, keyC } = await liveBooth()
    booth.state.ingestConnected = false
    keyC('keydown')
    booth.applyBoothState({ active_interpreter_id: 'backup', broadcast_unlocked: true, participants: [] })
    assert.equal(booth.state.micMuted, true)
    assert.equal(booth.coughKey.isHeld(), false, 'a handover ends the cough')
    keyC('keyup')
    assert.equal(track.enabled, false, 'letting go after a handover leaves the microphone off')
    keyC('keydown')
    assert.equal(booth.coughKey.isHeld(), false, 'a passive interpreter cannot cough')
  }

  {
    // Publishing again opens a new microphone stream, whose tracks start on: a held cough
    // must silence it from the start.
    const fresh = { enabled: true, addEventListener() {}, removeEventListener() {} }
    const { booth, keyC } = await liveBooth({
      getUserMedia: async () => ({ getAudioTracks: () => [fresh] }),
    })
    keyC('keydown')
    booth.state.micStream = null
    await booth.ensureMicStream()
    assert.equal(fresh.enabled, false, 'a new stream keeps a held cough silent')
    keyC('keyup')
    assert.equal(fresh.enabled, true)
  }

  {
    // Mission Control locking the broadcast mid-cough ends the cough; the track stays off
    // until the publish has stopped.
    const { booth, track, keyC } = await liveBooth()
    keyC('keydown')
    booth.applyBoothState({ active_interpreter_id: 'me', broadcast_unlocked: false, participants: [] })
    assert.equal(booth.coughKey.isHeld(), false, 'locking the broadcast ends the cough')
    assert.equal(track.enabled, false, 'the microphone stays off while the publish stops')
    await Promise.resolve()
    await Promise.resolve()
    assert.equal(booth.state.relayingOut, false, 'the publish stopped')
    keyC('keyup')
    keyC('keydown')
    assert.equal(booth.coughKey.isHeld(), false, 'no cough while locked')
  }

  {
    const { booth, track, keyC } = await liveBooth()
    keyC('keydown')
    await booth.toggleMicMute()
    assert.equal(booth.state.micMuted, true)
    assert.equal(booth.coughKey.isHeld(), false, 'pressing Mute ends the cough')
    keyC('keyup')
    assert.equal(track.enabled, false, 'letting go after Mute leaves the microphone muted')
    keyC('keydown')
    assert.equal(booth.coughKey.isHeld(), false, 'the cough key does nothing while muted')
    assert.equal(track.enabled, false)
  }

  {
    // The page's own Space shortcut: holding it must flip Mute once, not on every key repeat.
    const { booth, track } = await liveBooth()
    const { document, window, navigator } = booth.context
    const page = eventTarget()
    document.activeElement = null
    document.addEventListener = page.addEventListener
    window.addEventListener = () => {}
    navigator.mediaDevices.addEventListener = () => {}
    for (const name of [
      'handoverBtn', 'chatForm', 'toggleMic', 'micDeviceSelect', 'showVirtualDevices', 'micTestBtn', 'preflightRetry',
    ]) booth.elements[name] = eventTarget()
    booth.bindEventHandlers()

    const holdSpace = () => {
      page.fire('keydown', { code: 'Space' })
      // An odd number of repeats, so toggling on each one would end on the wrong state.
      for (let i = 0; i < 5; i++) page.fire('keydown', { code: 'Space', repeat: true })
    }
    const sent = booth.sockets[0].sent.length
    holdSpace()
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(booth.state.micMuted, true, 'holding Space mutes once')
    assert.equal(track.enabled, false)
    assert.equal(booth.sockets[0].sent.length, sent + 1, 'holding Space sends one update to the booth')
    holdSpace()
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(booth.state.micMuted, false, 'holding Space again unmutes once')
    assert.equal(track.enabled, true)
  }

  {
    // A revoked session mutes for good, whatever the cough key is doing.
    const { booth, track, keyC } = await liveBooth()
    keyC('keydown')
    booth.sockets[0].close(4003)
    assert.equal(booth.coughKey.isHeld(), false)
    keyC('keyup')
    assert.equal(track.enabled, false)
  }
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
    URL, URLSearchParams, createBackoff, ...coughKeyModule, localStorage: { getItem: () => null },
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
