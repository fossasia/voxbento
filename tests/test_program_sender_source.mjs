/**
 * Unit tests for the program sender source helpers (portal/static/js/program-sender-source.js).
 *
 * Run with: node tests/test_program_sender_source.mjs
 */
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import {
  isTabSurface,
  normalizeSource,
  pickTabAudio,
  RAW_AUDIO,
  SOURCES,
  tabCaptureOptions,
  tabCaptureSupported,
} from '../portal/static/js/program-sender-source.js'

let passed = 0
let failed = 0

function assert(condition, message) {
  if (condition) {
    console.log('  PASS: ' + message)
    passed++
  } else {
    console.error('  FAIL: ' + message)
    failed++
  }
}

function fakeTrack() {
  return { stopped: false, stop() { this.stopped = true } }
}

function fakeStream(videoTracks, audioTracks) {
  return { getVideoTracks: () => videoTracks, getAudioTracks: () => audioTracks }
}

// Source names
assert(normalizeSource('tab') === 'tab', 'tab stays tab')
assert(normalizeSource('device') === 'device', 'device stays device')
assert(normalizeSource('x') === 'device', 'an unknown source falls back to device')
assert(normalizeSource(undefined) === 'device', 'a missing source falls back to device')
assert(SOURCES.TAB === 'tab' && SOURCES.DEVICE === 'device', 'source names are stable storage values')

// Capture options
const options = tabCaptureOptions()
assert(options.video === true, 'a video request is made because Chromium needs one')
assert(options.audio.echoCancellation === false, 'tab audio bypasses echo cancellation')
assert(options.audio.noiseSuppression === false && options.audio.autoGainControl === false, 'tab audio bypasses noise suppression and gain control')
assert(options.audio.suppressLocalAudioPlayback === false, 'the tab stays audible on this computer')
assert(options.selfBrowserSurface === 'exclude', 'the sender tab is not offered')
assert(options.systemAudio === 'exclude', 'system audio is not offered')
assert(Object.isFrozen(RAW_AUDIO), 'the shared raw-audio constraints cannot be mutated')

// Support detection
assert(tabCaptureSupported(undefined) === false, 'no mediaDevices means no tab capture')
assert(tabCaptureSupported({}) === false, 'mediaDevices without getDisplayMedia means no tab capture')
assert(tabCaptureSupported({ getDisplayMedia() {} }) === false, 'getDisplayMedia without tab-audio constraints (Firefox, Safari) means no tab capture')
assert(
  tabCaptureSupported({ getDisplayMedia() {}, getSupportedConstraints: () => ({ suppressLocalAudioPlayback: true }) }) === true,
  'Chromium getDisplayMedia means tab capture works',
)

// Surface check (the picker options are only hints)
function surfaceStream(displaySurface) {
  return fakeStream([{ getSettings: () => ({ displaySurface }) }], [])
}
assert(isTabSurface(surfaceStream('browser')) === true, 'a browser tab is accepted')
assert(isTabSurface(surfaceStream('window')) === false, 'a shared window is rejected')
assert(isTabSurface(surfaceStream('monitor')) === false, 'a shared screen is rejected')
assert(isTabSurface(surfaceStream(undefined)) === true, 'a browser that does not report the surface is accepted')
assert(isTabSurface(fakeStream([], [])) === true, 'a stream without video settings is accepted')

// Picking the audio track
const video = fakeTrack()
const audio = fakeTrack()
assert(pickTabAudio(fakeStream([video], [audio])) === audio, 'the shared audio track is returned')
assert(video.stopped === true, 'the video track is stopped')
assert(audio.stopped === false, 'the audio track keeps running')

const lonelyVideo = fakeTrack()
assert(pickTabAudio(fakeStream([lonelyVideo], [])) === null, 'no shared audio returns null')
assert(lonelyVideo.stopped === true, 'the video track is stopped even without audio')

const senderCode = readFileSync(new URL('../portal/static/js/program-sender.js', import.meta.url), 'utf8')
// Starting or reconnecting must preserve the room's saved presentation delay.
const mintSessionCode = senderCode.slice(senderCode.indexOf('async function mintSession('), senderCode.indexOf('async function publish('))
const mintRequests = []
const mintContext = {
  card: { dataset: { mintUrl: '/workspace/events/1/rooms/2/program-sender' } },
  document: { querySelector: () => ({ content: 'session-csrf-token' }) },
  async fetch(url, options) {
    mintRequests.push({ url, options })
    return { ok: true, json: async () => ({ secret: 'sender-secret' }) }
  },
}
runInNewContext(mintSessionCode, mintContext)
await mintContext.mintSession()
await mintContext.mintSession('rtmps_relay')
assert(JSON.parse(mintRequests[1].options.body).switch_from === 'rtmps_relay', 'explicit start confirms the selected transport')
assert(!Object.hasOwn(JSON.parse(mintRequests[0].options.body), 'switch_from'), 'reconnect cannot switch transports')
const mintRequest = mintRequests[0]
assert(mintRequest.url === mintContext.card.dataset.mintUrl && mintRequest.options.method === 'POST', 'sender requests a session from the room endpoint')
assert(!Object.hasOwn(JSON.parse(mintRequest.options.body), 'sync_offset_ms'), 'sender leaves the saved sync delay unchanged')
assert(mintRequest.options.headers['X-CSRF-Token'] === 'session-csrf-token', 'sender session request retains CSRF protection')

const openInputCode = senderCode.slice(senderCode.indexOf('async function openInput()'), senderCode.indexOf('/** @throws {SourceError}'))
const recoveryCode = senderCode.slice(senderCode.indexOf('async function handleInputLost('), senderCode.indexOf('function startMeter()'))

function inputContext(getUserMedia) {
  const context = {
    inputGeneration: 1,
    inputRequestGeneration: 0,
    deviceSelect: { value: '' },
    RAW_AUDIO,
    navigator: { mediaDevices: { getUserMedia } },
    stream: null,
    meterStream: null,
    muted: false,
    sending: true,
    testing: false,
    preferredDevice: '',
    pc: null,
    MediaStream: class { constructor(tracks) { this.tracks = tracks } },
    startMeter() {},
    listDevices: async () => {},
    saveDevice() {},
    states: [],
    setState(state, message) { context.states.push(message) },
    releaseInput() { context.inputGeneration += 1; context.stream = null },
  }
  runInNewContext(`${openInputCode}\n${recoveryCode}`, context)
  return context
}

function deferred() {
  let resolve
  const promise = new Promise(complete => { resolve = complete })
  return { promise, resolve }
}

function acquiredInput() {
  const track = { ...fakeTrack(), clone() { return fakeTrack() }, addEventListener() {} }
  return { getTracks: () => [track], getAudioTracks: () => [track], track }
}

for (const released of [false, true]) {
  const capture = deferred()
  const requested = deferred()
  const acquired = acquiredInput()
  const track = acquired.track
  const context = inputContext(() => { requested.resolve(); return capture.promise })
  const recovery = context.handleInputLost(1)
  await requested.promise
  if (released) context.releaseInput()
  capture.resolve(acquired)
  await recovery
  assert(track.stopped === released, released ? 'released pending capture stops its newly acquired tracks' : 'current recovery keeps the acquired track running')
  assert(context.stream === (released ? null : acquired), released ? 'released pending capture is not adopted' : 'current recovery adopts the acquired input')
  assert(context.states.includes('Audio input restored.') === !released, released ? 'discarded recovery does not report restoration' : 'current recovery reports restoration')
}

for (const olderFirst of [true, false]) {
  const captures = [deferred(), deferred()]
  const inputs = [acquiredInput(), acquiredInput()]
  let requestIndex = 0
  const context = inputContext(() => captures[requestIndex++].promise)
  context.deviceSelect.value = 'older-device'
  const older = context.openInput()
  context.deviceSelect.value = 'newer-device'
  const newer = context.openInput()
  const first = olderFirst ? 0 : 1
  captures[first].resolve(inputs[first])
  await (olderFirst ? older : newer)
  captures[1 - first].resolve(inputs[1 - first])
  await (olderFirst ? newer : older)
  assert(inputs[0].track.stopped, `older device request is discarded (older completes ${olderFirst ? 'first' : 'last'})`)
  assert(context.stream === inputs[1], `latest device selection wins (older completes ${olderFirst ? 'first' : 'last'})`)
}

for (const pauseAt of ['enumeration', 'replacement']) {
  const requested = deferred()
  const resume = deferred()
  const acquired = acquiredInput()
  const context = inputContext(async () => acquired)
  let enumerationCalls = 0
  context.listDevices = async () => {
    enumerationCalls += 1
    if (pauseAt === 'enumeration' && enumerationCalls === 2) {
      requested.resolve()
      await resume.promise
    }
  }
  const replacements = []
  context.pc = { getSenders: () => [{ track: { kind: 'audio' }, async replaceTrack(track) {
    replacements.push(track)
    if (pauseAt === 'replacement') {
      requested.resolve()
      await resume.promise
    }
  } }] }
  const recovery = context.handleInputLost(1)
  await requested.promise
  context.releaseInput()
  const newer = acquiredInput()
  context.stream = newer
  resume.resolve()
  await recovery
  if (pauseAt === 'enumeration') assert(replacements.length === 0, 'stale recovery cannot replace the sender after device enumeration')
  assert(!context.states.includes('Audio input restored.'), `stale recovery cannot report restoration after ${pauseAt}`)
  assert(context.stream === newer, `stale recovery leaves the newer input intact after ${pauseAt}`)
}

// The WHIP offer must carry the gathered ICE candidates: the sender does not trickle them.
const publishCode = senderCode.slice(senderCode.indexOf('async function publish('), senderCode.indexOf('function liveState()'))

const OFFER_SDP = 'v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=rtpmap:111 opus/48000/2\r\n'
const CANDIDATE = 'a=candidate:1 1 udp 2122260223 192.168.1.20 54321 typ host\r\n'

// A peer whose gathering finishes only when the test calls completeGathering().
function fakePeer() {
  const listeners = new Set()
  return {
    iceGatheringState: 'new',
    localDescription: null,
    addTrack() {},
    async createOffer() { return { type: 'offer', sdp: OFFER_SDP } },
    async setLocalDescription(description) {
      this.localDescription = { ...description }
      this.iceGatheringState = 'gathering'
    },
    completeGathering() {
      this.localDescription.sdp += CANDIDATE
      this.iceGatheringState = 'complete'
      listeners.forEach(listener => listener())
    },
    async setRemoteDescription() {},
    addEventListener(type, listener) { if (type === 'icegatheringstatechange') listeners.add(listener) },
    removeEventListener(type, listener) { if (type === 'icegatheringstatechange') listeners.delete(listener) },
    close() {},
    listenerCount: () => listeners.size,
  }
}

// A clock that fires a timer only when the test calls fire(), so no assertion depends on real time.
function fakeClock() {
  const timers = new Map()
  let next = 1
  return {
    setTimeout(callback, ms) { timers.set(next, { callback, ms }); return next++ },
    clearTimeout(id) { timers.delete(id) },
    pending: () => [...timers.values()],
    fire() { const [id, timer] = [...timers.entries()][0]; timers.delete(id); timer.callback() },
  }
}

const settle = () => new Promise(resolve => setImmediate(resolve))

function startPublish(peer, clock) {
  const posted = []
  const context = {
    RTCPeerConnection: function RTCPeerConnection() { return peer },
    stream: { getAudioTracks: () => [fakeTrack()] },
    generation: 1,
    ICE_GATHERING_TIMEOUT_MS: 2000,
    StaleConnect: class StaleConnect extends Error {},
    SenderError: class SenderError extends Error {},
    handleConnectionChange() {},
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    console,
    async fetch(url, options) {
      posted.push({ body: options.body, gatheringState: peer.iceGatheringState, pendingTimers: clock.pending().length })
      return { ok: true, headers: { get: () => '/floor/whip/session' }, text: async () => 'v=0\r\n' }
    },
  }
  runInNewContext(publishCode, context)
  const done = context.publish('/floor/whip', 'sender-secret', 1)
  return { posted, context, done }
}

{
  const peer = fakePeer()
  const clock = fakeClock()
  const { posted, context, done } = startPublish(peer, clock)
  await settle()
  assert(posted.length === 0, 'the sender does not post its offer while ICE gathering is in progress')
  assert(clock.pending().length === 1 && clock.pending()[0].ms === 2000, 'the sender arms the gathering timeout')
  peer.completeGathering()
  await done
  assert(posted.length === 1, 'the sender posts its offer once ICE gathering completes')
  assert(posted[0].gatheringState === 'complete', 'the sender posts only after ICE gathering completes')
  assert(posted[0].pendingTimers === 0, 'the sender posts on completion without waiting for the timeout')
  assert(posted[0].body === OFFER_SDP + CANDIDATE, 'the WHIP offer is the whole local description with the gathered ICE candidates')
  assert(peer.listenerCount() === 0, 'the ICE gathering listener is removed after gathering completes')
  assert(context.pc === peer, 'the negotiated peer becomes the active sender connection')
}

{
  const peer = fakePeer()
  const clock = fakeClock()
  const { posted, done } = startPublish(peer, clock)
  await settle()
  assert(posted.length === 0, 'the sender does not post its offer before the gathering timeout')
  clock.fire()
  await done
  assert(posted.length === 1, 'the sender still posts its offer when ICE gathering does not finish')
  assert(posted[0].gatheringState === 'gathering', 'the sender posts on timeout while gathering is still in progress')
  assert(posted[0].body === OFFER_SDP, 'the offer posted on timeout is the whole local description gathered so far')
  assert(peer.listenerCount() === 0, 'the ICE gathering listener is removed after the timeout')
}

console.log(`\n${passed} passed, ${failed} failed`)
process.exit(failed > 0 ? 1 : 0)
