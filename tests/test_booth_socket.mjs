/** Exercise the production booth socket callbacks with controlled transport and timers. */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import { createBackoff, finalCloseMessage } from '../portal/static/js/booth-reconnect.js'
import { micIsActive, watchMicTracks } from '../portal/static/js/mic-activity.js'
import { PublishRefusedError } from '../portal/static/js/booth-publisher.js'

const source = readFileSync(new URL('../portal/static/js/interpreter-booth.js', import.meta.url), 'utf8')
  .replace(/^import .* from '\.\/booth-reconnect.js'\r?\n/, '')
  .replace(/^import .* from '\.\/booth-publisher.js'\r?\n/m, '')
  .replace(/^import .* from '\.\/mic-activity.js'\r?\n/, '')
  .replace('boot().catch((error) => {', 'Promise.resolve().catch((error) => {')

function harness({ getUserMedia = async () => ({ getAudioTracks: () => [] }), RTCPeerConnection } = {}) {
  const timers = new Map()
  const sockets = []
  const events = []
  let timerId = 0
  let fetchImpl = () => Promise.reject(new Error('fetch not stubbed in this test'))
  // Stands in for booth-publisher.js; tests set whether a publish runs and reaches MediaMTX.
  const publisher = {
    running: false,
    publishing: false,
    status: 'idle',
    start() { events.push('publish-started') },
    async stop() {},
    retryNow() { events.push('publish-retry') },
  }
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
    createBoothPublisher: () => publisher, PublishRefusedError, WhipError: Error, RTCPeerConnection,
    document: { getElementById: (id) => id === 'interpreter-portal'
      ? { dataset: { boothId: 'test-1-en', eventSlug: 'test', roomId: '1' } } : null },
    localStorage: { getItem: () => null },
    window: {
      location: { protocol: 'https:', host: 'example.test' },
      setTimeout: (fn, delay) => { timers.set(++timerId, { fn, delay }); return timerId },
    },
    setTimeout: (fn, delay) => { timers.set(++timerId, { fn, delay }); return timerId },
    clearTimeout: (id) => timers.delete(id),
    navigator: { mediaDevices: { getUserMedia } },
    AbortController,
    fetch: (...args) => fetchImpl(...args),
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
    startTranscription = async () => events.push('captions-started');
    renderMicControls = () => {};
    startMicMeter = () => {};
    globalThis.api = {
      state, connectWebSocket, reconnectBackoff, watchMicDevice, currentMicActive, ensureMicStream,
      requestPublishTicket, handleServerMessage, startPublishingIfAllowed, deleteWhipResource,
      clearEndedPublishRefusal, openPublishSession,
    };
  `, context)
  return {
    ...context.api, timers, sockets, events, publisher,
    setFetch(fn) { fetchImpl = fn },
  }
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
h.publisher.running = true
h.publisher.publishing = true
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
const retries = () => h.events.filter((e) => e === 'publish-retry').length
assert.equal(retries(), 0, 'a publish that survived the reconnect is not retried')

// The publish dropped while the socket was down: the rejoin clears the on-air
// report the server kept, and lets the publisher ask for a ticket at once.
h.publisher.publishing = false
h.sockets[1].message({ type: 'booth:joined', participant_id: 'original', state: {
  active_interpreter_id: 'original', broadcast_unlocked: true,
} })
assert.equal(retries(), 1, 'a dropped publish retries once as soon as the booth is rejoined')
assert.deepEqual(
  { mic_active: h.sockets[1].sent.at(-1).mic_active, ingest_connected: h.sockets[1].sent.at(-1).ingest_connected },
  { mic_active: false, ingest_connected: false },
  'the rejoin reports the dropped publish as off air',
)
h.publisher.publishing = true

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

// A publish ticket reply settles only the request it answers (#1357).
{
  const t = harness()
  const opening = t.connectWebSocket()
  t.sockets[0].open()
  await opening
  // Open but not yet joined (booth:joined not received): asking now would be
  // refused by the server, so it fails as retryable without sending anything.
  const sentBeforeJoin = t.sockets[0].sent.length
  await assert.rejects(
    t.requestPublishTicket(),
    (error) => /Not rejoined/.test(error.message) && !(error instanceof PublishRefusedError),
    'no ticket request before booth:joined fails as retryable, not as a refusal',
  )
  assert.equal(t.sockets[0].sent.length, sentBeforeJoin, 'nothing is sent before booth:joined')
  Object.assign(t.state, { joined: true, participantId: 'p1' })
  const first = t.requestPublishTicket()
  const firstId = t.sockets[0].sent.at(-1).request_id
  assert.equal(t.sockets[0].sent.at(-1).type, 'booth:request-publish-ticket')
  const second = t.requestPublishTicket()
  await assert.rejects(first, /superseded/, 'a newer request supersedes the pending one')
  const secondId = t.sockets[0].sent.at(-1).request_id
  assert.notEqual(firstId, secondId, 'each request carries its own id')
  // The late refusal of the superseded request must not settle the current one.
  t.handleServerMessage({ type: 'booth:publish-ticket', request_id: firstId, error: 'Broadcast is stopped by Mission Control.' })
  t.handleServerMessage({ type: 'booth:publish-ticket', request_id: secondId, ticket: 'fresh-ticket' })
  assert.equal(await second, 'fresh-ticket', 'the matching reply settles the request')

  // A reply without request_id answers no request of this page and is ignored.
  const current = t.requestPublishTicket()
  const currentId = t.sockets[0].sent.at(-1).request_id
  t.handleServerMessage({ type: 'booth:publish-ticket', error: 'Join the booth before going live.' })
  t.handleServerMessage({ type: 'booth:publish-ticket', request_id: currentId, ticket: 'current-ticket' })
  assert.equal(await current, 'current-ticket', 'a reply without request_id cannot settle the request')

  // Closing the socket fails the pending request at once instead of after the timeout.
  const orphaned = t.requestPublishTicket()
  t.sockets[0].close()
  await assert.rejects(orphaned, /closed before a publish ticket arrived/, 'a socket close fails the pending request')
  await assert.rejects(t.requestPublishTicket(), /Not connected/, 'no request is sent without a socket')
}

// A stalled WHIP DELETE is given up on, so it cannot hold up the next publish attempt.
{
  const t = harness()
  t.setFetch((url, { signal }) => new Promise((_, reject) => {
    signal.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' })))
  }))
  const deleting = t.deleteWhipResource('https://media.example/demo/1/fr/whip/abc')
  const [deadline] = [...t.timers.values()].slice(-1)
  assert.equal(deadline.delay, 5000, 'the DELETE has a 5 s deadline')
  deadline.fn()
  await assert.rejects(deleting, /timed out/, 'a stalled DELETE fails after its deadline')

  t.setFetch(async () => ({ ok: false, status: 404 }))
  await t.deleteWhipResource('https://media.example/gone')
  t.setFetch(async () => ({ ok: false, status: 500 }))
  await assert.rejects(t.deleteWhipResource('https://media.example/broken'), /answered 500/, 'a failed DELETE is reported')
}

// A rejoin after a refused publish still clears the on-air report the server kept.
{
  const t = harness()
  t.state.joinRequested = true
  const opening = t.connectWebSocket()
  t.sockets[0].open()
  await opening
  t.sockets[0].message({ type: 'booth:joined', participant_id: 'p1', state: {
    active_interpreter_id: 'p1', broadcast_unlocked: true,
  } })
  t.sockets[0].close()
  const [reconnect] = [...t.timers.values()]
  t.timers.clear()
  await reconnect.fn()
  t.sockets[1].open()
  // Refused while the socket was down: not running, not publishing.
  t.publisher.running = false
  t.publisher.publishing = false
  t.sockets[1].message({ type: 'booth:joined', participant_id: 'p1', state: {
    active_interpreter_id: 'p1', broadcast_unlocked: true,
  } })
  const last = t.sockets[1].sent.at(-1)
  assert.equal(last.type, 'booth:update-state')
  assert.equal(last.ingest_connected, false, 'the rejoin reports off air after a refusal')
  assert.ok(!t.events.includes('publish-retry'), 'a refused publish is not retried by the rejoin')
}

// A publish the server refused is not restarted by the next booth state, until the grant changes.
{
  const t = harness()
  Object.assign(t.state, { joined: true, participantId: 'p1', activeInterpreterId: 'p1', broadcastUnlocked: true })
  t.state.publishRefused = true
  t.startPublishingIfAllowed()
  assert.ok(!t.events.includes('publish-started'), 'a refused grant is not retried')
  t.state.publishRefused = false
  t.state.relayingOut = true
  t.startPublishingIfAllowed()
  assert.ok(!t.events.includes('publish-started'), 'no start while the previous publish is still being released')
  t.state.relayingOut = false
  t.startPublishingIfAllowed()
  assert.equal(t.events.filter((e) => e === 'publish-started').length, 1, 'starts once allowed again')
}

// Stopping a publish that is still opening settles it, so the next attempt can start (#1358).
{
  const settle = async () => { for (let i = 0; i < 30; i++) await Promise.resolve() }
  const opening = async ({ getUserMedia } = {}) => {
    const peers = []
    class Peer {
      constructor() { this.iceGatheringState = 'complete'; this.closed = false; this.answers = 0; peers.push(this) }
      addTrack() {}
      async createOffer() { return { type: 'offer', sdp: 'offer' } }
      async setLocalDescription(offer) { this.localDescription = offer }
      // Like a browser, a closed peer never settles this promise.
      setRemoteDescription() { this.answers += 1; return new Promise(() => {}) }
      close() { this.closed = true }
    }
    const t = harness({ RTCPeerConnection: Peer, ...(getUserMedia && { getUserMedia }) })
    const sent = []
    const requests = []
    let answer
    t.setFetch((url, init) => {
      requests.push(`${init.method} ${url}`)
      if (init.method === 'DELETE') return Promise.resolve({ ok: true, status: 200 })
      return new Promise((resolve) => {
        answer = () => resolve({
          ok: true, headers: { get: () => '/demo/1/fr/whip/first' }, text: async () => 'answer',
        })
      })
    })
    Object.assign(t.state, {
      joined: true, participantId: 'p1', whipBase: 'https://media.example', channelId: 'demo',
      ws: { readyState: 1, send: (data) => sent.push(JSON.parse(data)) },
    })
    const controller = new AbortController()
    const result = t.openPublishSession({ signal: controller.signal }).then(() => 'opened', () => 'failed')
    await settle()
    const grant = async () => {
      t.handleServerMessage({ type: 'booth:publish-ticket', request_id: sent.at(-1).request_id, ticket: 'x' })
      await settle()
    }
    return { peers, sent, requests, controller, result, grant, answer: () => answer() }
  }

  const waitingForMic = await opening({ getUserMedia: () => new Promise(() => {}) })
  waitingForMic.controller.abort()
  assert.equal(await waitingForMic.result, 'failed', 'an unanswered microphone prompt does not hold up the next attempt')

  const waitingForTicket = await opening()
  assert.equal(waitingForTicket.sent.length, 1, 'a ticket was requested')
  waitingForTicket.controller.abort()
  assert.equal(await waitingForTicket.result, 'failed', 'a stop ends the wait for a ticket')
  assert.ok(waitingForTicket.peers[0].closed, 'its peer is closed')
  await waitingForTicket.grant()
  assert.deepEqual(waitingForTicket.requests, [], 'a ticket that arrives after the stop is never published')

  const posted = await opening()
  await posted.grant()
  assert.deepEqual(posted.requests, ['POST https://media.example/demo/whip'])
  posted.controller.abort()
  assert.ok(posted.peers[0].closed, 'the peer is closed as soon as the publish stops')
  posted.answer()
  assert.equal(await posted.result, 'failed')
  assert.equal(posted.requests.at(-1), 'DELETE https://media.example/demo/1/fr/whip/first', 'the session it opened is deleted')
  assert.equal(posted.peers[0].answers, 0, 'the late answer is not applied')

  const applying = await opening()
  await applying.grant()
  applying.answer()
  await settle()
  assert.equal(applying.peers[0].answers, 1, 'the answer is being applied')
  applying.controller.abort()
  assert.equal(await applying.result, 'failed', 'a closed peer that never settles does not hold up the next attempt')
  assert.equal(applying.requests.at(-1), 'DELETE https://media.example/demo/1/fr/whip/first')
}

// A rejoin while a refusal still applies keeps the refusal's explanation on screen.
{
  const t = harness()
  t.state.joinRequested = true
  const opening = t.connectWebSocket()
  t.sockets[0].open()
  await opening
  t.state.publishRefused = true
  t.events.length = 0
  t.sockets[0].message({ type: 'booth:joined', participant_id: 'p1', state: {
    active_interpreter_id: 'p1', broadcast_unlocked: true,
  } })
  assert.ok(!t.events.includes(''), 'the refusal message is not cleared by the rejoin')
  t.state.publishRefused = false
  t.events.length = 0
  t.sockets[0].message({ type: 'booth:joined', participant_id: 'p1', state: {
    active_interpreter_id: 'p1', broadcast_unlocked: true,
  } })
  assert.ok(t.events.includes(''), 'without a refusal the rejoin clears old messages')
}

// When the refused grant ends, the badge leaves "Ingest refused" straight away.
for (const ended of [{ broadcastUnlocked: false }, { activeInterpreterId: 'p2' }]) {
  const t = harness()
  Object.assign(t.state, {
    joined: true, participantId: 'p1', activeInterpreterId: 'p1', broadcastUnlocked: true,
    publishRefused: true, publishStatus: 'refused',
  })
  let stops = 0
  t.publisher.stop = async () => { stops += 1 }
  t.clearEndedPublishRefusal()
  assert.equal(stops, 0, 'a refusal that still applies is kept')
  assert.equal(t.state.publishRefused, true)
  Object.assign(t.state, ended)
  t.clearEndedPublishRefusal()
  assert.equal(t.state.publishRefused, false, 'the ended grant drops its refusal')
  assert.equal(stops, 1, 'the publisher is reset to idle, which redraws the badge')
  assert.ok(t.events.includes(''), 'the refusal message is cleared')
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
    createBoothPublisher: () => ({ running: false, publishing: false, start() {}, async stop() {}, retryNow() {} }),
    PublishRefusedError: Error,
    WhipError: Error,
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
