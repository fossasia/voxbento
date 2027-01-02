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

function harness({ getUserMedia = async () => ({ getAudioTracks: () => [] }), boothToken = '', fetchImpl, Peer } = {}) {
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
    events, badge, RTCPeerConnection: Peer,
  })
  context.window.setTimeout = context.setTimeout
  context.window.clearTimeout = context.clearTimeout
  vm.runInContext(source + `
    elements.liveBadge = { classList: { add() {}, remove() {} } };
    elements.liveBadgeText = {};
    elements.errorBanner = { closest() {}, scrollIntoView() {} };
    render = renderLiveBadge;
    setBadge = (_, label) => { badge.label = label; events.push(label); };
    const displayError = showError;
    showError = (...args) => { displayError(...args); events.push(args[0]); };
    if (!RTCPeerConnection) {
      applyBoothState = (payload) => {
        state.activeInterpreterId = payload.active_interpreter_id;
        state.broadcastUnlocked = payload.broadcast_unlocked;
      };
      stopLiveIngest = async () => { events.push('publish-stopped'); state.ingestConnected = false; };
    }
    joinMonitoringFeed = () => events.push('monitor-started');
    startBoothAudioListening = () => {};
    startTranscription = async () => events.push('captions-started');
    renderMicControls = () => {};
    startMicMeter = () => events.push('meter-started');
    stopMicMeter = () => events.push('meter-stopped');
    globalThis.api = {
      state, elements, acquireJwt, connectWebSocket, reconnectBackoff, watchMicDevice, currentMicActive, ensureMicStream,
      toggleMicMute, coughKey, bindCoughButton, bindCoughShortcuts, bindEventHandlers,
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


for (const code of [4001, 4003, 4009]) {
  const revoked = harness()
  revoked.state.joinRequested = true
  const opening = revoked.connectWebSocket()
  revoked.sockets[0].open()
  await opening
  const track = micTrack()
  revoked.state.micStream = { getAudioTracks: () => [track] }
  revoked.state.micMuted = false
  revoked.state.ingestConnected = true
  revoked.sockets[0].close(code)
  assert.equal(revoked.state.stopReconnecting, true)
  assert.equal(revoked.timers.size, 0, `${code} must not retry`)
  assert.equal(track.enabled, false, `${code} immediately mutes the microphone`)
  assert.equal(track.readyState, 'ended')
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

function micTrack() {
  return Object.assign(new EventTarget(), { readyState: 'live', enabled: true, stop() { this.readyState = 'ended' } })
}

async function joinedBooth({ holdReplacement, getUserMedia, participants = [], whipErrors = [] } = {}) {
  class Peer {
    iceGatheringState = 'complete'
    connectionState = 'new'
    addTrack(track) { this.track = track }
    addEventListener(type, fn) { this[type] = fn }
    async createOffer() { return { type: 'offer', sdp: 'offer' } }
    async setLocalDescription(offer) { this.localDescription = offer }
    async setRemoteDescription() { this.change('connected') }
    change(value) { this.connectionState = value; this.connectionstatechange?.() }
    close() { this.closed = true; this.change('closed') }
  }
  const track = micTrack()
  const tickets = []
  const deleted = []
  let micOpens = 0
  const booth = harness({
    Peer,
    getUserMedia: getUserMedia || (async () => { micOpens++; throw new Error('Unexpected microphone request') }),
    fetchImpl: async (url, options) => {
      if (options.method === 'DELETE') deleted.push(url)
      if (!url.endsWith('/whip') || options.method !== 'POST') return { ok: true }
      tickets.push(options.headers.Authorization)
      if (whipErrors.length) return whipErrors.shift()
      const session = tickets.length
      if (session === 2) await holdReplacement
      return { ok: true, headers: { get: () => '/session/' + session }, text: async () => 'answer' }
    },
  })
  const { state, timers } = booth
  state.joinRequested = true
  state.whipBase = 'https://media.test'
  if (!getUserMedia) state.micStream = { getAudioTracks: () => [track] }
  const opening = booth.connectWebSocket()
  const ws = booth.sockets[0]
  ws.open()
  await opening
  const active = { active_interpreter_id: 'A', broadcast_unlocked: true, participants }
  ws.message({ type: 'booth:joined', participant_id: 'A', state: active })
  function fireTimer() {
    assert.equal(timers.size, 1, 'expected one pending relay timer')
    const [[id, timer]] = timers
    timers.delete(id)
    return timer.fn()
  }
  async function publish(ticket, connected = true) {
    const ws = booth.sockets.at(-1)
    const start = fireTimer()
    await new Promise(setImmediate)
    assert.equal(ws.sent.at(-1).type, 'booth:request-publish-ticket')
    ws.message({ type: 'booth:publish-ticket', ticket })
    await start
    assert.equal(state.ingestConnected, connected)
    return state.peerConnection
  }
  const update = (fields = {}) => ws.message({ type: 'booth:state', state: { ...active, ...fields } })
  return { ...booth, ws, track, tickets, deleted, publish, fireTimer, update, micOpens: () => micOpens }
}

// Mission Control can select A again while the server is still kicking A's old
// session. A only sees A → A, then the peer dies with no further booth message.
async function publishingBooth(holdReplacement) {
  const b = await joinedBooth({ holdReplacement })
  b.old = await b.publish('first')
  b.update({ handoff_state: 'requested', handoff_initiator_id: 'B' })
  b.update({ ingest_status: 'disconnected' })
  return b
}

{
  const b = await publishingBooth()
  await b.toggleMicMute()
  b.old.change('failed')
  assert.equal(b.elements.liveBadgeText.textContent, 'STANDBY')
  const current = await b.publish('fresh')
  assert.equal(b.elements.liveBadgeText.textContent, 'LIVE')
  assert.deepEqual(b.tickets, ['Bearer first', 'Bearer fresh'])
  assert.deepEqual(b.deleted, ['https://media.test/session/1'])
  assert.ok(b.old.closed)
  assert.equal(current.track, b.track)
  assert.equal(current.track.enabled, false)
  assert.equal(b.micOpens(), 0)
  assert.deepEqual(b.ws.sent.at(-1), { type: 'booth:update-state', mic_active: false, ingest_connected: true })
  b.old.change('failed')
  b.old.change('disconnected')
  assert.equal(b.timers.size, 0, 'stale events cannot replace the new peer')
  assert.equal(b.state.peerConnection, current)
  current.change('failed')
  assert.match(b.elements.errorBanner.textContent, /reload/i)
  b.update()
  assert.equal(b.timers.size, 0, 'an unsuccessful replacement cannot loop')
  assert.equal(b.state.ingestConnected, false)
  b.ws.message({ type: 'booth:error', message: 'Caption provider failed.' })
  b.update({ active_interpreter_id: 'B' })
  assert.equal(b.elements.errorBanner.textContent, 'Caption provider failed.')
}

{
  const b = await publishingBooth()
  b.old.change('disconnected')
  assert.ok([...b.timers.values()][0].delay > 0, 'give transient ICE loss time to recover')
  b.old.change('connected')
  assert.equal(b.timers.size, 0)
  assert.equal(b.old.closed, undefined)
  b.old.change('disconnected')
  b.fireTimer()
  const replacement = await b.publish('after-grace')
  assert.equal(replacement.track.enabled, true)
  assert.equal(b.ws.sent.at(-1).mic_active, true)
}

const stopPublishing = [
  (b) => b.update({ active_interpreter_id: 'B' }),
  (b) => b.update({ broadcast_unlocked: false }),
]
const endTurn = [...stopPublishing, (b) => b.ws.close(4003)]

// A browser permission prompt can outlive the turn that requested the mic.
for (const stop of endTurn) {
  let grant
  const b = await joinedBooth({ getUserMedia: () => new Promise((resolve) => { grant = resolve }) })
  const start = b.fireTimer()
  stop(b)
  grant({ getAudioTracks: () => [b.track] })
  await start
  assert.equal(b.track.enabled, false)
  assert.equal(b.track.readyState, 'ended')
  assert.equal(b.state.micStream, null)
  assert.ok(!b.events.includes('meter-started'))
  assert.ok(!b.ws.sent.some((msg) => msg.type === 'booth:request-publish-ticket'))
}

{
  // A local unmute while locked can supply the next turn's stream. The old
  // request must neither replace that stream nor take over its meter.
  const requests = []
  const b = await joinedBooth({ getUserMedia: () => new Promise((resolve) => requests.push(resolve)) })
  const previous = b.fireTimer()
  b.update({ broadcast_unlocked: false })
  await new Promise(setImmediate)
  const unmute = b.toggleMicMute()
  b.update({ broadcast_unlocked: false })
  const current = micTrack()
  requests[1]({ getAudioTracks: () => [current] })
  await unmute
  b.update()
  const pc = await b.publish('next')
  requests[0]({ getAudioTracks: () => [b.track] })
  await previous
  assert.equal(b.track.readyState, 'ended')
  assert.equal(pc.track, current)
  assert.equal(b.state.micStream.getAudioTracks()[0], current)
  assert.equal(current.enabled, true)
  assert.equal(b.events.filter((event) => event === 'meter-started').length, 1)
}

{
  const b = await publishingBooth()
  b.ws.close(4003)
  assert.equal(b.elements.liveBadgeText.textContent, 'OFF LIVE')
  assert.equal(b.track.readyState, 'ended')
  assert.equal(b.state.micStream, null)
  assert.ok(b.events.includes('meter-stopped'))
}

// The old WHIP session can be kicked before the handoff or Stop state arrives.
for (const stop of stopPublishing) {
  const b = await publishingBooth()
  b.old.change('failed')
  const replacement = b.fireTimer()
  await new Promise(setImmediate)
  assert.equal(b.ws.sent.at(-1).type, 'booth:request-publish-ticket')
  b.ws.message({ type: 'booth:publish-ticket', error: 'Publish ticket refused' })
  await replacement
  assert.match(b.elements.errorBanner.textContent, /reload/i)
  stop(b)
  assert.equal(b.elements.errorBanner.textContent, '')
  assert.equal(b.track.enabled, false)
}

// Losing the role, a Stop or a revocation must cancel even a queued recovery.
for (const stop of endTurn) {
  const b = await publishingBooth()
  b.old.change('failed')
  stop(b)
  await new Promise(setImmediate)
  assert.equal(b.timers.size, 0)
  assert.equal(b.state.peerConnection, null)
  assert.equal(b.track.enabled, false)
  assert.deepEqual(b.tickets, ['Bearer first'])
}

for (const flag of ['stopReconnecting', 'relayingOut']) {
  const b = await publishingBooth()
  b.state[flag] = true
  b.old.change('failed')
  assert.equal(b.timers.size, 0, 'no recovery while leaving or stopping')
}

// A reload has no previous participant ID, but the session can reclaim a live seat.
for (const denied of [true, false]) {
  const track = micTrack()
  let opens = 0
  const b = await joinedBooth({
    participants: [{ participant_id: 'A', mic_active: true, ingest_connected: true }],
    getUserMedia: async () => {
      opens++
      if (denied) throw new Error('Permission denied')
      return { getAudioTracks: () => [track] }
    },
  })
  assert.equal(b.ws.sent[0].participant_id, null)
  b.update()
  const start = b.fireTimer()
  await new Promise(setImmediate)
  if (!denied) b.ws.message({ type: 'booth:publish-ticket', error: 'Publish ticket refused' })
  await start
  b.update({ participants: [{ participant_id: 'A', mic_active: false, ingest_connected: false }] })
  const expected = [{ type: 'booth:update-state', mic_active: false, ingest_connected: false }]
  if (!denied) expected.push({ type: 'booth:request-publish-ticket' })
  assert.deepEqual(b.ws.sent.slice(1), expected)
  assert.equal(opens, 1)
  assert.equal(b.timers.size, 0, 'the corrective state cannot restart a failed relay')
  assert.match(b.elements.errorBanner.textContent, /reload/i)
}

// Only a real WHIP conflict retries. Neither chat nor a socket reconnect
// grants a fresh set of attempts for the same start.
for (const status of [500, 409]) {
  const attempts = status === 409 ? 8 : 1
  const whipErrors = Array(attempts).fill({ ok: false, status, text: async () => 'resource 14097' })
  const b = await joinedBooth({ whipErrors })
  let ws = b.ws
  const active = { active_interpreter_id: 'A', broadcast_unlocked: true }
  for (let i = 0; i < attempts; i++) {
    if (i === 7) {
      ws.close()
      await b.fireTimer()
      ws = b.sockets.at(-1)
      ws.open()
      ws.message({ type: 'booth:joined', participant_id: 'A', state: active })
    }
    await b.publish('ticket-' + i, false)
  }
  ws.message({ type: 'booth:state', state: active })
  assert.equal(b.timers.size, 0)
  ws.message({ type: 'booth:state', state: { ...active, broadcast_unlocked: false } })
  assert.equal(b.elements.errorBanner.textContent, '')
  ws.message({ type: 'booth:state', state: active })
  const next = await b.publish('new-turn')
  next.change('failed')
  await b.publish('recovery')
}

// The server retains live flags through socket grace. Correct them on rejoin
// even if the dead peer cannot be replaced, without echoing booth:state.
for (const outcome of ['refused', 'timeout', 'spent', 'healthy', 'reassigned']) {
  const b = await publishingBooth()
  let peer = b.old
  if (outcome === 'spent') {
    peer.change('failed')
    peer = await b.publish('replacement')
  }
  b.ws.close()
  const healthy = outcome === 'healthy'
  if (!healthy) peer.change('failed')
  await b.fireTimer()
  const ws = b.sockets.at(-1)
  ws.open()
  const active = outcome === 'reassigned' ? 'B' : 'A'
  const state = {
    active_interpreter_id: active, broadcast_unlocked: true, ingest_status: 'connected',
    participants: [{ participant_id: active, mic_active: true, ingest_connected: true }],
  }
  ws.message({ type: 'booth:joined', participant_id: 'A', state })
  const updates = () => ws.sent.filter((message) => message.type === 'booth:update-state')
  const expected = active === 'A' ? [{ type: 'booth:update-state', mic_active: healthy, ingest_connected: healthy }] : []
  assert.deepEqual(updates(), expected, outcome)
  if (outcome === 'refused' || outcome === 'timeout') {
    const replacement = b.fireTimer()
    await new Promise(setImmediate)
    assert.equal(ws.sent.at(-1).type, 'booth:request-publish-ticket')
    if (outcome === 'timeout') b.fireTimer()
    else ws.message({ type: 'booth:publish-ticket', error: 'Publish ticket refused' })
    await replacement
  }
  ws.message({ type: 'booth:state', state })
  assert.deepEqual(updates(), expected, outcome)
  assert.equal(b.timers.size, 0)
}

for (const failedBeforeSocketLoss of [false, true]) {
  const b = await publishingBooth()
  await b.toggleMicMute()
  if (failedBeforeSocketLoss) b.old.change('failed')
  b.ws.close()
  if (!failedBeforeSocketLoss) {
    assert.equal(b.elements.liveBadgeText.textContent, 'LIVE')
    b.old.change('failed')
  }
  assert.equal(b.elements.liveBadgeText.textContent, 'OFF LIVE')
  await b.fireTimer() // Only the booth socket can reconnect without authority.
  const ws = b.sockets.at(-1)
  ws.open()
  assert.equal(b.timers.size, 0)
  ws.message({ type: 'booth:joined', participant_id: 'A', state: {
    active_interpreter_id: 'A', broadcast_unlocked: true,
  } })
  await b.publish('after-rejoin')
  assert.deepEqual(b.tickets, ['Bearer first', 'Bearer after-rejoin'])
  assert.equal(b.track.enabled, false)
}

{
  const b = await publishingBooth()
  b.state.micStream = null
  b.old.change('failed')
  await b.fireTimer()
  b.update()
  assert.equal(b.micOpens(), 0, 'an absent microphone requires user action')
  assert.equal(b.timers.size, 0)
  assert.equal(b.state.peerConnection, null)
}

// A late answer from a stopped replacement must release only its own session.
{
  let finish
  const b = await publishingBooth(new Promise((resolve) => { finish = resolve }))
  await b.toggleMicMute()
  b.old.change('failed')
  const pending = b.publish('pending')
  await new Promise(setImmediate)
  const stale = b.state.peerConnection
  b.update({ broadcast_unlocked: false })
  await new Promise(setImmediate)
  b.update()
  const current = await b.publish('current')
  finish()
  await pending
  assert.ok(stale.closed)
  assert.deepEqual(b.deleted, ['https://media.test/session/1', 'https://media.test/session/2'])
  assert.equal(b.state.whipResourceUrl, 'https://media.test/session/3')
  assert.equal(b.state.peerConnection, current)
  assert.equal(current.track.enabled, false, 'a manual mute survives Stop and Go Live')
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

  async function liveBooth({ getUserMedia, connect = true } = {}) {
    const booth = await joinedBooth({ getUserMedia })
    booth.state.micStream = { getAudioTracks: () => [booth.track] }
    const pc = connect ? await booth.publish('live') : null
    // The C key: the booth's own listeners, on stand-ins for document and window.
    const doc = eventTarget({ activeElement: null, hidden: false })
    const win = eventTarget()
    booth.bindCoughShortcuts(doc, win)
    const keyC = (type, event = {}) => doc.fire(type, { code: 'KeyC', ...event })
    // The Cough button.
    const button = eventTarget()
    booth.elements.coughBtn = button
    booth.bindCoughButton()
    return { booth, track: booth.track, pc, doc, win, keyC, button }
  }

  {
    const { booth, track, keyC } = await liveBooth()
    assert.equal(track.enabled, true)
    const sent = booth.ws.sent.length
    keyC('keydown')
    assert.equal(track.enabled, false, 'holding C cuts the microphone')
    assert.equal(booth.currentMicActive(), true, 'the interpreter is still live while coughing')
    keyC('keydown', { repeat: true })
    keyC('keydown', { repeat: true })
    assert.equal(track.enabled, false, 'key repeat keeps the cough held')
    keyC('keyup')
    assert.equal(track.enabled, true, 'letting go of C brings the microphone back')
    assert.equal(booth.ws.sent.length, sent, 'a cough sends nothing to the server')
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
    const { booth, track, keyC, button } = await liveBooth()
    booth.update({ broadcast_unlocked: false })
    await new Promise(setImmediate)
    await booth.toggleMicMute() // A local test while locked.
    keyC('keydown')
    button.fire('pointerdown', { button: 0, pointerId: 1 })
    assert.equal(booth.coughKey.isHeld(), false, 'the cough key does nothing while broadcast is locked')
    assert.equal(track.enabled, true)
  }

  {
    // A handover in the middle of a cough, before the publish connected: the passive
    // interpreter's microphone must stay off once the cough is let go.
    const { booth, track, keyC } = await liveBooth({ connect: false })
    assert.equal(track.enabled, true)
    keyC('keydown')
    booth.update({ active_interpreter_id: 'B' })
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
    // The publish drops mid-cough and the booth recovers it with the same microphone: the
    // replacement must stay silent until the cough is let go.
    const { booth, track, pc, keyC } = await liveBooth()
    keyC('keydown')
    pc.change('failed')
    const replacement = await booth.publish('recovered')
    assert.notEqual(replacement, pc)
    assert.equal(replacement.track, track)
    assert.equal(track.enabled, false, 'a recovered publish keeps a held cough silent')
    keyC('keyup')
    assert.equal(track.enabled, true, 'letting go after a recovery brings the microphone back')
  }

  {
    // Mission Control locking the broadcast mid-cough ends the cough; the track stays off
    // until the publish has stopped.
    const { booth, track, keyC } = await liveBooth()
    keyC('keydown')
    booth.update({ broadcast_unlocked: false })
    assert.equal(booth.coughKey.isHeld(), false, 'locking the broadcast ends the cough')
    assert.equal(track.enabled, false, 'the microphone stays off while the publish stops')
    await new Promise(setImmediate)
    assert.equal(booth.state.relayingOut, false, 'the publish stopped')
    keyC('keyup')
    keyC('keydown')
    assert.equal(booth.coughKey.isHeld(), false, 'no cough while locked')
    booth.update()
    await booth.publish('next')
    assert.equal(track.enabled, true, 'going live again after the lock is not left muted')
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
    const sent = booth.ws.sent.length
    holdSpace()
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(booth.state.micMuted, true, 'holding Space mutes once')
    assert.equal(track.enabled, false)
    assert.equal(booth.ws.sent.length, sent + 1, 'holding Space sends one update to the booth')
    holdSpace()
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(booth.state.micMuted, false, 'holding Space again unmutes once')
    assert.equal(track.enabled, true)
  }

  {
    // A revoked session mutes for good, whatever the cough key is doing.
    const { booth, track, keyC } = await liveBooth()
    keyC('keydown')
    booth.ws.close(4003)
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
