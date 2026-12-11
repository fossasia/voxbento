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

function harness({
  getUserMedia = async () => ({ getAudioTracks: () => [] }),
  languageCode = 'en',
  fetchImpl = null,
  realLifecycle = false,
  onBeforeStopLiveIngest = null,
  abortController = AbortController,
} = {}) {
  const timers = new Map()
  const sockets = []
  const events = []
  const fetches = []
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
    console, URL, Promise, AbortController: abortController, WebSocket: Socket, createBackoff, finalCloseMessage, micIsActive, watchMicTracks,
    fetch: async (url, init = {}) => {
      const entry = { url, init, aborted: Boolean(init?.signal?.aborted) }
      if (init?.signal && typeof init.signal.addEventListener === 'function') {
        init.signal.addEventListener('abort', () => { entry.aborted = true })
      }
      fetches.push(entry)
      if (fetchImpl) return fetchImpl(url, init, entry)
      return { ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'started' }) }
    },
    document: { getElementById: (id) => id === 'interpreter-portal'
      ? { dataset: { boothId: 'test-1-en', eventSlug: 'test', roomId: '1', languageCode } } : null },
    localStorage: { getItem: () => null },
    window: { location: { protocol: 'https:', host: 'example.test' } },
    setTimeout: (fn, delay) => { timers.set(++timerId, { fn, delay }); return timerId },
    clearTimeout: (id) => timers.delete(id),
    navigator: { mediaDevices: { getUserMedia } },
    events,
  })
  const lifecycleOverrides = realLifecycle
    ? `
      setBoothVolume = () => {};
      startBoothAudioListening = () => events.push('monitor-started');
      attemptRelayStart = () => {};
      stopMicMeter = () => {};
      const productionStopLiveIngest = stopLiveIngest;
      stopLiveIngest = (...args) => {
        if (typeof globalThis.__onBeforeStopLiveIngest === 'function') globalThis.__onBeforeStopLiveIngest();
        events.push('publish-stopped');
        return productionStopLiveIngest(...args);
      };
    `
    : `
      applyBoothState = (payload) => {
        const prevActive = state.activeInterpreterId;
        state.activeInterpreterId = payload.active_interpreter_id;
        state.broadcastUnlocked = payload.broadcast_unlocked;
        if (state.ingestConnected && state.participantId && (
          (prevActive === state.participantId && state.activeInterpreterId !== state.participantId)
          || (!state.broadcastUnlocked && state.activeInterpreterId === state.participantId)
        )) {
          stopLiveIngest();
        }
      };
      stopLiveIngest = async () => {
        if (typeof cancelTranscriptionStart === 'function') cancelTranscriptionStart();
        events.push('publish-stopped');
        state.ingestConnected = false;
      };
    `
  context.__onBeforeStopLiveIngest = onBeforeStopLiveIngest
  vm.runInContext(source + `
    render = () => {};
    setBadge = (_, label) => events.push(label);
    showError = (message) => events.push(message);
    acquireJwt = async () => {};
    joinMonitoringFeed = () => events.push('monitor-started');
    renderMicControls = () => {};
    startMicMeter = () => {};
    ${lifecycleOverrides}
    globalThis.api = {
      state, connectWebSocket, reconnectBackoff, watchMicDevice, currentMicActive, ensureMicStream,
      applyBoothState, stopLiveIngest,
    };
  `, context)
  return { ...context.api, timers, sockets, events, fetches }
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
assert.deepEqual(
  h.fetches.map((f) => [f.init?.method, f.url]),
  [['POST', '/api/events/test/rooms/1/booths/en/transcription/start?participant_id=original']],
  'rejoin while live asks the portal to ensure the transcription worker is running',
)

h.sockets[0].message({ type: 'booth:joined', participant_id: 'stale', state: {} })
assert.equal(h.state.participantId, 'original', 'messages from an old socket are ignored')
h.sockets[0].close()
assert.equal(h.state.ws, h.sockets[1], 'old close cannot replace the current socket')

const fetchCountBeforePassive = h.fetches.length
h.sockets[1].message({ type: 'booth:joined', participant_id: 'new-id', state: {
  active_interpreter_id: 'backup', broadcast_unlocked: true,
} })
assert.ok(h.events.includes('publish-stopped'), 'rejoin cannot keep publishing over the backup')
assert.equal(h.fetches.length, fetchCountBeforePassive, 'non-active interpreter rejoin does not start transcription')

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

// Rejoining after a portal restart (1012) while publishing must restart transcription only when
// this interpreter is active, broadcast is unlocked, and booth dataset metadata is present (#1453).
{
  async function rejoinAfterRestart({
    ingestConnected = true,
    broadcastUnlocked = true,
    activeInterpreterId = 'ana',
    jwt = null,
    languageCode = 'en',
    fetchImpl = null,
    realLifecycle = false,
    onBeforeStopLiveIngest = null,
    abortController = AbortController,
  } = {}) {
    const h = harness({ languageCode, fetchImpl, realLifecycle, onBeforeStopLiveIngest, abortController })
    h.state.joinRequested = true
    if (jwt) h.state.jwt = jwt
    const opening = h.connectWebSocket()
    h.sockets[0].open()
    await opening
    h.sockets[0].message({ type: 'booth:joined', participant_id: 'ana', state: {
      active_interpreter_id: 'ana', broadcast_unlocked: true,
    } })
    h.state.ingestConnected = ingestConnected
    h.sockets[0].close(1012)
    const retry = [...h.timers.values()][0]
    h.timers.clear()
    await retry.fn()
    h.sockets[1].open()
    h.sockets[1].message({ type: 'booth:joined', participant_id: 'ana', state: {
      active_interpreter_id: activeInterpreterId, broadcast_unlocked: broadcastUnlocked,
    } })
    return h
  }

  const restarted = await rejoinAfterRestart({ jwt: 'refreshed-jwt' })
  assert.deepEqual(
    JSON.parse(JSON.stringify(restarted.fetches.map((f) => ({ url: f.url, method: f.init?.method, headers: f.init?.headers })))),
    [{
      url: '/api/events/test/rooms/1/booths/en/transcription/start?participant_id=ana',
      method: 'POST',
      headers: { Authorization: 'Bearer refreshed-jwt' },
    }],
    'portal restart rejoin restarts transcription with current auth headers',
  )

  const locked = await rejoinAfterRestart({ broadcastUnlocked: false })
  assert.equal(locked.fetches.length, 0, 'locked booth rejoin does not start transcription')
  assert.ok(locked.events.includes('publish-stopped'), 'locked booth rejoin stops publishing')

  const idleRejoin = await rejoinAfterRestart({ ingestConnected: false })
  assert.equal(idleRejoin.fetches.length, 0, 'idle rejoin does not start transcription')

  const noLang = await rejoinAfterRestart({ languageCode: '' })
  assert.equal(noLang.fetches.length, 0, 'missing languageCode skips transcription/start')

  // Stale in-flight start when booth is locked before response resolves (production applyBoothState + stopLiveIngest):
  // aborts the in-flight request before stopLiveIngest runs and sends a compensating stop if the server already processed it.
  {
    let resolveStart
    let abortedBeforeStop = null
    const pending = await rejoinAfterRestart({
      realLifecycle: true,
      onBeforeStopLiveIngest: () => { abortedBeforeStop = pending.fetches[0]?.aborted ?? null },
      fetchImpl: (url) => {
        if (url.includes('/transcription/start')) {
          return new Promise((resolve) => { resolveStart = resolve })
        }
        return Promise.resolve({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'stopped' }) })
      },
    })
    assert.equal(pending.fetches.length, 1)
    assert.equal(pending.fetches[0].aborted, false)

    // Booth is locked while /transcription/start is still in flight.
    pending.sockets[1].message({ type: 'booth:state', state: {
      active_interpreter_id: 'ana', broadcast_unlocked: false,
    } })
    assert.equal(abortedBeforeStop, true, 'production applyBoothState aborts in-flight start before calling stopLiveIngest')
    assert.equal(pending.fetches[0].aborted, true, 'locking booth aborts in-flight transcription/start')

    // Even if the server response resolves after lock, compensating stop runs.
    const stopCountBeforeResolve = pending.fetches.filter((f) => f.url.includes('/transcription/stop')).length
    resolveStart({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'started' }) })
    await new Promise((resolve) => setImmediate(resolve))
    const stopRequestsAfterResolve = pending.fetches.filter((f) => f.url.includes('/transcription/stop'))
    assert.equal(
      stopRequestsAfterResolve.length,
      stopCountBeforeResolve + 1,
      'late 200 response on locked booth triggers an additional compensating stop',
    )
    assert.equal(
      pending.fetches.at(-1).url,
      '/api/events/test/rooms/1/booths/en/transcription/stop',
      'late 200 response on locked booth triggers compensating stop',
    )
  }

  // Transient socket disconnect while /transcription/start is in flight (e.g. without AbortController):
  // temporary loss of state.joined must NOT trigger /transcription/stop while ingest stays live for the active interpreter.
  {
    let resolveStart
    const transient = await rejoinAfterRestart({
      realLifecycle: true,
      abortController: undefined,
      fetchImpl: (url) => {
        if (url.includes('/transcription/start')) {
          return new Promise((resolve) => { resolveStart = resolve })
        }
        return Promise.resolve({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'stopped' }) })
      },
    })
    assert.equal(transient.fetches.length, 1)
    transient.sockets[1].close(1012)
    assert.equal(transient.state.joined, false)
    assert.equal(transient.state.ingestConnected, true)
    assert.equal(transient.state.broadcastUnlocked, true)
    assert.equal(transient.state.activeInterpreterId, 'ana')
    resolveStart({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'started' }) })
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(
      transient.fetches.some((f) => f.url.includes('/transcription/stop')),
      false,
      'transient socket disconnect does not stop the worker while WHIP ingest remains live',
    )
  }

  // Hanging /transcription/start request times out, aborts fetch, and schedules bounded retry.
  {
    let attemptNum = 0
    const timedOutStart = await rejoinAfterRestart({
      realLifecycle: true,
      fetchImpl: (url, init) => {
        if (!url.includes('/transcription/start')) {
          return Promise.resolve({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'stopped' }) })
        }
        attemptNum += 1
        if (attemptNum === 1) {
          return new Promise((_, reject) => {
            init.signal.addEventListener('abort', () => {
              const abortErr = new Error('The operation was aborted.')
              abortErr.name = 'AbortError'
              reject(abortErr)
            })
          })
        }
        return Promise.resolve({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'started' }) })
      },
    })
    const hangingFetch = timedOutStart.fetches[0]
    assert.equal(timedOutStart.timers.size, 1, 'hanging /transcription/start schedules a request timeout timer')
    const reqTimer = [...timedOutStart.timers.values()][0]
    assert.ok(reqTimer.delay > 0, 'request timeout uses a positive bounded delay')
    assert.equal(hangingFetch.aborted, false)
    timedOutStart.timers.clear()
    reqTimer.fn()
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(hangingFetch.aborted, true, 'request timeout aborts hanging /transcription/start')
    assert.equal(timedOutStart.timers.size, 1, 'timed-out start schedules bounded retry while still eligible')
    const retryAfterTimeout = [...timedOutStart.timers.values()][0]
    assert.equal(retryAfterTimeout.delay, 1000, 'first retry after timeout uses base 1000ms backoff')
    timedOutStart.timers.clear()
    await retryAfterTimeout.fn()
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(timedOutStart.fetches.length, 2, 'retry succeeds after hanging request times out')
    assert.equal(timedOutStart.timers.size, 0, 'no timers remain after retry succeeds')
  }

  // Stale in-flight start when ownership moves to a new active interpreter (production applyBoothState + stopLiveIngest):
  // aborts in-flight start and must NOT stop the new interpreter's worker.
  {
    let resolveStart
    let abortedBeforeStop = null
    const pending = await rejoinAfterRestart({
      realLifecycle: true,
      onBeforeStopLiveIngest: () => { abortedBeforeStop = pending.fetches[0]?.aborted ?? null },
      fetchImpl: () => new Promise((resolve) => { resolveStart = resolve }),
    })
    pending.sockets[1].message({ type: 'booth:state', state: {
      active_interpreter_id: 'backup', broadcast_unlocked: true,
    } })
    assert.equal(abortedBeforeStop, true, 'production applyBoothState aborts in-flight start before stopLiveIngest on handover')
    assert.equal(pending.fetches[0].aborted, true, 'ownership change aborts in-flight transcription/start')
    resolveStart({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'started' }) })
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(
      pending.fetches.some((f) => f.url.includes('/transcription/stop')),
      false,
      'stale interpreter never sends /transcription/stop over a new active interpreter',
    )
  }

  // Direct production stopLiveIngest() call (without applyBoothState):
  // aborts in-flight /transcription/start and clears any pending retry timer.
  {
    let resolveStart
    const stoppedDirect = await rejoinAfterRestart({
      realLifecycle: true,
      fetchImpl: (url) => {
        if (url.includes('/transcription/start')) {
          return new Promise((resolve) => { resolveStart = resolve })
        }
        return Promise.resolve({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'stopped' }) })
      },
    })
    assert.equal(stoppedDirect.fetches.length, 1)
    assert.equal(stoppedDirect.fetches[0].aborted, false)
    await stoppedDirect.stopLiveIngest()
    assert.equal(stoppedDirect.fetches[0].aborted, true, 'production stopLiveIngest aborts in-flight transcription/start')
    assert.equal(stoppedDirect.state.ingestConnected, false)
    resolveStart({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'started' }) })
    await new Promise((resolve) => setImmediate(resolve))

    const stoppedRetry = await rejoinAfterRestart({
      realLifecycle: true,
      fetchImpl: async (url) => (
        url.includes('/transcription/start')
          ? { ok: false, status: 503, headers: new Map() }
          : { ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'stopped' }) }
      ),
    })
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(stoppedRetry.timers.size, 1)
    const retryCb = [...stoppedRetry.timers.values()][0]
    await stoppedRetry.stopLiveIngest()
    assert.equal(stoppedRetry.timers.size, 0, 'production stopLiveIngest clears pending retry timer')
    await retryCb.fn()
    assert.equal(
      stoppedRetry.fetches.filter((f) => f.url.includes('/transcription/start')).length,
      1,
      'stray retry callback does not fetch after production stopLiveIngest',
    )
  }

  // Superseded in-flight start for the SAME still-eligible interpreter (e.g. a second reconnect):
  // aborts the older attempt, starts the newer one, and the late response must NOT stop the worker.
  {
    const resolvers = []
    const superseded = await rejoinAfterRestart({
      fetchImpl: (url) => {
        if (url.includes('/transcription/start')) {
          return new Promise((resolve) => { resolvers.push(resolve) })
        }
        return Promise.resolve({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'stopped' }) })
      },
    })
    assert.equal(superseded.fetches.length, 1)

    // Second reconnect while the first /transcription/start is still pending.
    superseded.sockets[1].close(1012)
    const wsRetry2 = [...superseded.timers.values()][0]
    superseded.timers.clear()
    await wsRetry2.fn()
    superseded.sockets[2].open()
    superseded.sockets[2].message({ type: 'booth:joined', participant_id: 'ana', state: {
      active_interpreter_id: 'ana', broadcast_unlocked: true,
    } })
    assert.equal(superseded.fetches.length, 2)
    assert.equal(superseded.fetches[0].aborted, true, 'newer rejoin aborts earlier start attempt')

    // Newer start succeeds, then the superseded first start also resolves ok: true.
    resolvers[1]({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'started' }) })
    resolvers[0]({ ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'started' }) })
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(
      superseded.fetches.some((f) => f.url.includes('/transcription/stop')),
      false,
      'superseded start response does not stop the newer worker while interpreter remains eligible',
    )
  }

  // Retries on 429 (respecting Retry-After), 503, and network errors; stops on permanent 401/403/409 and cap.
  {
    const responses = [
      { ok: false, status: 429, headers: new Map([['Retry-After', '3']]) },
      { ok: false, status: 503, headers: new Map() },
      new TypeError('network down'),
      { ok: true, status: 200, headers: new Map() },
    ]
    let idx = 0
    const retried = await rejoinAfterRestart({
      fetchImpl: async () => {
        const next = responses[idx++]
        if (next instanceof Error) throw next
        return next
      },
    })
    await new Promise((resolve) => setImmediate(resolve))

    assert.equal(retried.fetches.length, 1)
    assert.equal(retried.timers.size, 1)
    const t1 = [...retried.timers.values()][0]
    assert.equal(t1.delay, 3000, '429 Retry-After: 3 schedules 3000ms delay')
    retried.timers.clear()
    await t1.fn()
    await new Promise((resolve) => setImmediate(resolve))

    assert.equal(retried.fetches.length, 2)
    const t2 = [...retried.timers.values()][0]
    assert.equal(t2.delay, 2000, 'second retry backs off to 2000ms on 503')
    retried.timers.clear()
    await t2.fn()
    await new Promise((resolve) => setImmediate(resolve))

    assert.equal(retried.fetches.length, 3)
    const t3 = [...retried.timers.values()][0]
    assert.equal(t3.delay, 4000, 'third retry backs off to 4000ms on network error')
    retried.timers.clear()
    await t3.fn()
    await new Promise((resolve) => setImmediate(resolve))

    assert.equal(retried.fetches.length, 4, 'succeeds on fourth attempt')
    assert.equal(retried.timers.size, 0, 'no retry timer left after 200 OK')
  }

  // Permanent 401/403/409 must not retry, and pending retry is canceled when booth locks.
  {
    for (const status of [401, 403, 409]) {
      const perm = await rejoinAfterRestart({
        fetchImpl: async () => ({ ok: false, status, headers: new Map() }),
      })
      await new Promise((resolve) => setImmediate(resolve))
      assert.equal(perm.fetches.length, 1)
      assert.equal(perm.timers.size, 0, `HTTP ${status} must not schedule a retry`)
    }

    const canceled = await rejoinAfterRestart({
      realLifecycle: true,
      fetchImpl: async (url) => (
        url.includes('/transcription/start')
          ? { ok: false, status: 503, headers: new Map() }
          : { ok: true, status: 200, headers: new Map(), json: async () => ({ status: 'stopped' }) }
      ),
    })
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(canceled.timers.size, 1)
    const pendingRetry = [...canceled.timers.values()][0]
    canceled.sockets[1].message({ type: 'booth:state', state: {
      active_interpreter_id: 'ana', broadcast_unlocked: false,
    } })
    assert.equal(canceled.timers.size, 0, 'locking booth clears pending retry timer')
    await pendingRetry.fn()
    assert.equal(
      canceled.fetches.filter((f) => f.url.includes('/transcription/start')).length,
      1,
      'even a stray timer callback does not fetch when locked',
    )
  }

  // Bounded retries stop after the configured maximum without looping infinitely.
  {
    const capped = await rejoinAfterRestart({
      fetchImpl: async () => ({ ok: false, status: 503, headers: new Map() }),
    })
    await new Promise((resolve) => setImmediate(resolve))
    while (capped.timers.size > 0) {
      const next = [...capped.timers.values()][0]
      capped.timers.clear()
      await next.fn()
      await new Promise((resolve) => setImmediate(resolve))
    }
    assert.equal(capped.fetches.length, 5, '1 initial + 4 bounded retries = 5 total attempts')
  }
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
