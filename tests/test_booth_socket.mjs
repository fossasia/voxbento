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

function harness({ getUserMedia = async () => ({ getAudioTracks: () => [] }), boothToken = '', fetchImpl } = {}) {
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
    applyBoothState = (payload) => {
      state.activeInterpreterId = payload.active_interpreter_id;
      state.broadcastUnlocked = payload.broadcast_unlocked;
    };
    joinMonitoringFeed = () => events.push('monitor-started');
    stopLiveIngest = async () => { events.push('publish-stopped'); state.ingestConnected = false; };
    startTranscription = async () => events.push('captions-started');
    renderMicControls = () => {};
    startMicMeter = () => {};
    globalThis.api = { state, acquireJwt, connectWebSocket, reconnectBackoff, watchMicDevice, currentMicActive, ensureMicStream };
  `, context)
  return { ...context.api, timers, sockets, events, fetchCalls, badge }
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
