import { createBackoff, finalCloseMessage } from './booth-reconnect.js'
import { createBoothPublisher, PublishRefusedError, WhipError } from './booth-publisher.js'
import { micIsActive, watchMicTracks } from './mic-activity.js'

const portal = document.getElementById('interpreter-portal')

if (!portal) {
  throw new Error('Interpreter portal root element is missing.')
}

const state = {
  wsConnected: false,
  ws: null,
  jwt: null,
  joined: false,
  boothId: portal.dataset.boothId,
  token: portal.dataset.boothToken || '',
  language: portal.dataset.defaultLanguage || 'English',
  channelId: portal.dataset.defaultChannel || `${portal.dataset.boothId}-audio`,
  participantId: null,
  participants: [],
  activeInterpreterId: null,
  chatMessages: [],
  relayingOut: false,   // true while outgoing interp is in silence-mode handoff
  micStream: null,
  micMuted: true,
  /** The device itself is muted (keyboard key, OS input mute, headset button), as the browser reports it. */
  micDeviceMuted: false,
  /** Audio is reaching MediaMTX: the publisher is `live`, or `unstable` and not yet given up on. */
  ingestConnected: false,
  /** Status of the WHIP publish, from booth-publisher.js. */
  publishStatus: 'idle',
  publishAttempt: 0,
  /** The server refused this grant to publish; set until the active slot or the lock changes. */
  publishRefused: false,
  ingestReachable: Boolean(portal.dataset.whipBase),
  defaultJitsiRoom: portal.dataset.defaultJitsi || '',
  jitsiDomain: portal.dataset.jitsiDomain || '',
  whipBase: portal.dataset.whipBase || '',
  whepUrl: portal.dataset.whepUrl || '',
  relayWhepUrl: portal.dataset.relayWhepUrl || '',
  micDeviceId: localStorage.getItem('mic-device-id') || '',
  /** Role granted by the server (from JWT). Empty string = unknown / legacy. */
  grantedRole: portal.dataset.grantedRole || '',
  preflight: {
    micPermission: 'pending',
    audioDevice: 'pending',
    serverReachable: 'pending',
  },
  /** Handoff protocol state from server */
  handoffState: 'idle',       // 'idle' | 'offered' | 'requested'
  handoffInitiatorId: null,
  /** Track whether booth audio WHEP has been auto-started for passive */
  boothAudioAutoStarted: false,
  /** A booth reconnect keeps the selected floor monitor playing. */
  monitoringStarted: false,
  /** Set when the page is closing or the server ended the session for good. */
  stopReconnecting: false,
  reconnectTimer: null,
  /** Set by boot() once the booth should be joined on every socket that opens. */
  joinRequested: false,
}

const reconnectBackoff = createBackoff()

// Publishes again on its own when the WHIP connection drops (#1357).
const publisher = createBoothPublisher({
  openSession: openPublishSession,
  closeSession: closePublishSession,
  // Not tied to the booth socket: while it reconnects the publisher keeps retrying
  // (tickets wait for the socket), and the rejoin's booth state stops it if the
  // booth moved on. Stopping here would restart it unmuted on rejoin.
  shouldPublish: () =>
    Boolean(state.participantId) &&
    state.activeInterpreterId === state.participantId &&
    state.broadcastUnlocked,
  onChange: handlePublishChange,
})

const elements = {
  connectionStatus: document.getElementById('connection-status'),
  activeIndicator: document.getElementById('active-indicator'),
  ingestStatus: document.getElementById('ingest-status'),
  micState: document.getElementById('mic-state'),
  errorBanner: document.getElementById('error-banner'),
  participantList: document.getElementById('participant-list'),
  participantCount: document.getElementById('participant-count'),
  chatLog: document.getElementById('chat-log'),
  jitsiFrame: document.getElementById('jitsi-frame'),
  chatForm: document.getElementById('chat-form'),
  chatInput: document.getElementById('chat-input'),
  toggleMic: document.getElementById('toggle-mic'),
  handoverBtn: document.getElementById('handover-btn'),
  handoverLabel: document.getElementById('handover-label'),
  handoverAnnouncer: document.getElementById('handover-announcer'),
  liveBadge: document.getElementById('live-badge'),
  liveBadgeText: document.getElementById('live-badge-text'),
  relayAudio: document.getElementById('relay-audio'),
  relayDeviceSelect: document.getElementById('relay-device-select'),
  showVirtualRelayDevices: document.getElementById('show-virtual-relay-devices'),
  relayVolume: document.getElementById('relay-volume'),
  relayStatus: document.getElementById('relay-status'),

  boothAudio: document.getElementById('booth-audio'),
  boothVolume: document.getElementById('booth-volume'),
  boothVolumeLabel: document.getElementById('booth-volume-label'),

  micDeviceSelect: document.getElementById('mic-device-select'),
  showVirtualDevices: document.getElementById('show-virtual-devices'),
  micMeter: document.getElementById('mic-meter'),
  meterRow: document.getElementById('meter-row'),
  micTestBtn: document.getElementById('mic-test-btn'),
  loopbackTestBtn: document.getElementById('loopback-test-btn'),
  loopbackProgressRow: document.getElementById('loopback-progress-row'),
  loopbackProgress: document.getElementById('loopback-progress'),
  loopbackStatus: document.getElementById('loopback-status'),
  listenerUrlRow: document.getElementById('listener-url-row'),
  listenerUrlDisplay: document.getElementById('listener-url-display'),
  copyListenerUrl: document.getElementById('copy-listener-url'),
  muteLabel: document.getElementById('mute-label'),
  preflightRetry: document.getElementById('preflight-retry'),
  checkMicPermission: document.getElementById('check-mic-permission'),
}

// ── Audio context state ───────────────────────────────────────────────────────
let micTestStream = null
let micAnimFrame = null
let micAudioCtx = null
let micAnalyser = null
let loopbackRecorder = null
let loopbackAudio = null


boot().catch((error) => {
  const msg = error instanceof Error ? error.message : String(error)
  showError(`Failed to boot interpreter portal: ${msg}`)
})

async function boot() {
  await fetchBoothState()
  await fetchIngestReachability()
  await populateMicDevices()
  if (state.relayWhepUrl) {
    await populateRelayDevices()
  }

  // Run preflights asynchronously before blocking on JWT/WS connection
  runPreflightChecks().catch((error) => {
    const msg = error instanceof Error ? error.message : String(error)
    showError(`Preflight checks failed: ${msg}`)
  })
  await acquireJwt()
  await connectWebSocket()
  bindEventHandlers()

  // Auto-join the booth now, or as soon as a slow or retried socket opens.
  state.joinRequested = true
  if (state.wsConnected) joinBooth()

  render()
}

// ── JWT and WebSocket lifecycle ───────────────────────────────────────────────

async function acquireJwt() {
  try {
    const response = await fetch('/api/auth/token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: state.token }),
    })
    if (!response.ok) return
    const data = await response.json()
    state.jwt = data.access_token || null
  } catch {
    // Server may not require auth; proceed without JWT
  }
}

function buildWsUrl() {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  const url = new URL(`${proto}//${window.location.host}/ws/booth/${encodeURIComponent(state.boothId)}`)
  if (state.jwt) {
    url.searchParams.set('token', state.jwt)
  }
  return url.toString()
}

function connectWebSocket() {
  return new Promise((resolve) => {
    const ws = new WebSocket(buildWsUrl())
    state.ws = ws

    const openTimer = setTimeout(() => resolve(), 4000)

    ws.addEventListener('open', () => {
      clearTimeout(openTimer)
      if (state.ws !== ws || state.stopReconnecting) return
      state.wsConnected = true
      setBadge(elements.connectionStatus, 'Connected', 'success')
      // Once boot() has asked to join, every new socket (re)joins with the same
      // participant ID so the server can give this interpreter back their place.
      if (state.joinRequested) joinBooth()
      resolve()
    })

    ws.addEventListener('close', (event) => {
      clearTimeout(openTimer)
      resolve()
      // A socket replaced by a newer one must not schedule a second reconnect.
      if (state.ws !== ws) return
      state.wsConnected = false
      state.ws = null
      state.joined = false
      // A ticket request sent on this socket can no longer be answered; fail it now
      // so the publisher can ask again as soon as the booth is rejoined.
      abandonPublishTicket(new Error('Booth connection closed before a publish ticket arrived'))
      render()
      if (state.stopReconnecting) return
      const finalMessage = finalCloseMessage(event.code)
      if (finalMessage) {
        state.stopReconnecting = true
        state.micMuted = true
        state.micStream?.getAudioTracks().forEach((track) => { track.enabled = false })
        stopLiveIngest().catch((error) => console.warn('Could not finish stopping revoked booth audio:', error))
        setBadge(elements.connectionStatus, 'Disconnected', 'danger')
        showError(finalMessage)
        return
      }
      setBadge(elements.connectionStatus, 'Reconnecting…', 'warning')
      showError('Connection lost. Reconnecting…')
      scheduleReconnect(reconnectBackoff.next())
    })

    ws.addEventListener('error', () => {
      // A close event always follows and decides whether to reconnect.
      clearTimeout(openTimer)
    })

    ws.addEventListener('message', (event) => {
      if (state.ws !== ws || state.stopReconnecting) return
      try {
        handleServerMessage(JSON.parse(event.data))
      } catch {
        // Ignore malformed server messages
      }
    })
  })
}

function scheduleReconnect(delayMs) {
  if (state.reconnectTimer || state.stopReconnecting) return
  state.reconnectTimer = setTimeout(async () => {
    state.reconnectTimer = null
    if (state.ws || state.stopReconnecting) return
    // The booth token may have expired while the socket was down.
    await acquireJwt()
    if (state.ws || state.stopReconnecting) return
    connectWebSocket()
  }, delayMs)
}

/**
 * The WHIP publish to MediaMTX does not depend on the booth socket, so it can
 * survive a reconnect. The server forgot this interpreter's ingest when the
 * socket dropped: report it again if they are still active, or stop publishing
 * if the booth moved on to another interpreter while they were away.
 */
function reconcileIngestAfterRejoin() {
  if (state.relayingOut) return
  const mayPublish = state.activeInterpreterId === state.participantId && state.broadcastUnlocked
  if (publisher.publishing) {
    if (mayPublish) {
      wsSend({ type: 'booth:update-state', mic_active: currentMicActive(), ingest_connected: true })
      // A restarted server has lost the caption worker too. Starting a running one changes nothing.
      startTranscription()
    } else {
      stopLiveIngest().catch((error) => console.warn('Could not finish stopping previous booth audio:', error))
    }
    return
  }
  // No audio is reaching MediaMTX (reconnecting, refused or never started). A
  // same-session rejoin keeps the on-air report the server had before the socket
  // dropped, so clear it whatever the publisher's state.
  wsSend({ type: 'booth:update-state', mic_active: false, ingest_connected: false })
  if (!publisher.running) return
  if (mayPublish) {
    // Ask for a ticket over this socket at once instead of waiting out the back-off.
    publisher.retryNow()
  } else {
    stopLiveIngest().catch((error) => console.warn('Could not finish stopping previous booth audio:', error))
  }
}

function handleServerMessage(data) {
  const type = data.type
  if (type === 'booth:joined') {
    reconnectBackoff.reset()
    const rejoined = state.monitoringStarted
    state.participantId = data.participant_id
    state.joined = true
    // Re-sync to Mission Control's current broadcast state. If a coordinator
    // already has the booth live (On), the active interpreter resumes
    // publishing; if it is Off, we stay off. Going live is driven by broadcast
    // being unlocked from Mission Control — never by the act of joining itself,
    // because a booth defaults to locked (Off) until a coordinator turns it on.
    applyBoothState(data.state)
    if (rejoined) {
      reconcileIngestAfterRejoin()
    } else {
      state.monitoringStarted = true
      joinMonitoringFeed()
    }
    render()
    // A refusal that still applies keeps its explanation next to the badge.
    if (!state.publishRefused) showError('')
  } else if (type === 'booth:publish-ticket') {
    settlePublishTicket(data)
  } else if (type === 'booth:state') {
    applyBoothState(data.state)
    render()
  } else if (type === 'booth:chat') {
    state.chatMessages.push(data.message)
    renderChat()
  } else if (type === 'booth:error') {
    showError(data.message || 'An unknown booth error occurred.')
  }
}

/**
 * Send a JSON message over the WebSocket.
 * @returns {boolean} true if the message was sent successfully
 */
function wsSend(obj) {
  if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
    showError('Not connected to server.')
    return false
  }
  state.ws.send(JSON.stringify(obj))
  return true
}

function authHeaders() {
  if (!state.jwt) return {}
  return { Authorization: `Bearer ${state.jwt}` }
}

// ── Event binding ─────────────────────────────────────────────────────────────

function bindEventHandlers() {
  // Handover button click
  elements.handoverBtn.addEventListener('click', () => {
    if (!state.joined || !state.participantId) return
    const isActive = state.activeInterpreterId === state.participantId
    const hState = state.handoffState

    if (hState === 'idle') {
      // Initiate a handoff
      wsSend({ type: 'booth:initiate-handoff' })
    } else if (hState === 'offered' && !isActive) {
      // Passive accepts the offer (TAKE OVER flashing yellow → accept)
      wsSend({ type: 'booth:accept-handoff' })
    } else if (hState === 'requested' && isActive) {
      // Active accepts the request (PASS MIC flashing yellow → yield)
      wsSend({ type: 'booth:accept-handoff' })
    } else if (hState === 'offered' && isActive && state.handoffInitiatorId === state.participantId) {
      // Active clicks their own green button → cancel
      wsSend({ type: 'booth:cancel-handoff' })
    } else if (hState === 'requested' && !isActive && state.handoffInitiatorId === state.participantId) {
      // Passive clicks their own green button → cancel
      wsSend({ type: 'booth:cancel-handoff' })
    }
  })

  elements.chatForm.addEventListener('submit', (event) => {
    event.preventDefault()
    sendChatMessage()
  })

  elements.toggleMic.addEventListener('click', async () => {
    await toggleMicMute()
  })

  if (elements.relayDeviceSelect && elements.relayAudio) {
    elements.relayDeviceSelect.addEventListener('change', async () => {
      try {
        if (typeof elements.relayAudio.setSinkId === 'function') {
          await elements.relayAudio.setSinkId(elements.relayDeviceSelect.value)
        }
      } catch (e) {
        console.warn('setSinkId failed', e)
      }
    })
  }

  // Booth Audio Volume slider
  if (elements.boothVolume && elements.boothAudio) {
    elements.boothVolume.addEventListener('input', () => {
      const val = parseInt(elements.boothVolume.value, 10)
      elements.boothAudio.volume = val / 100
      if (elements.boothVolumeLabel) elements.boothVolumeLabel.textContent = `${val}%`
      // Start WHEP on first non-zero drag; stop when back to zero.
      if (val > 0 && !boothListening) {
        startBoothAudioListening()
      } else if (val === 0 && boothListening) {
        stopBoothAudioListening()
      }
    })
  }

  if (elements.showVirtualRelayDevices) {
    elements.showVirtualRelayDevices.addEventListener('change', populateRelayDevices)
  }

  if (elements.relayVolume && elements.relayAudio) {
    elements.relayVolume.addEventListener('input', () => {
      elements.relayAudio.volume = parseFloat(elements.relayVolume.value)
    })
  }

  elements.micDeviceSelect.addEventListener('change', () => {
    state.micDeviceId = elements.micDeviceSelect.value
    localStorage.setItem('mic-device-id', state.micDeviceId)
    if (micTestStream) {
      stopMicTest()
      startMicTest()
    }
  })

  elements.showVirtualDevices.addEventListener('change', () => {
    populateMicDevices()
  })

  elements.micTestBtn.addEventListener('click', async () => {
    if (micTestStream) {
      stopMicTest()
    } else {
      await startMicTest()
    }
  })

  if (elements.loopbackTestBtn) {
    elements.loopbackTestBtn.addEventListener('click', async () => {
      if (loopbackRecorder || loopbackAudio) {
        stopLoopbackTest()
      } else {
        await startLoopbackTest()
      }
    })
  }

  if (elements.copyListenerUrl) {
    elements.copyListenerUrl.addEventListener('click', () => {
      const url = elements.listenerUrlDisplay.textContent
      if (!url) return
      navigator.clipboard.writeText(url).then(() => {
        elements.copyListenerUrl.textContent = 'Copied!'
        setTimeout(() => {
          elements.copyListenerUrl.textContent = 'Copy'
        }, 2000)
      }).catch(() => {})
    })
  }

  document.addEventListener('keydown', (event) => {
    if (event.code !== 'Space') return
    const tag = document.activeElement?.tagName?.toLowerCase()
    if (tag === 'input' || tag === 'textarea' || tag === 'select') return
    event.preventDefault()
    toggleMicMute().catch(() => {})
  })

  elements.preflightRetry.addEventListener('click', () => {
    runPreflightChecks().catch((error) => {
      showError(`Preflight checks failed: ${error.message}`)
    })
  })

  if (navigator.mediaDevices) {
    navigator.mediaDevices.addEventListener('devicechange', () => {
      populateMicDevices().catch(() => {})
    })
  }

  // Set Active button removed — active interpreter assignment is handled
  // automatically on join and via the handover protocol.

  // Retry at once when the network comes back instead of waiting out the back-off.
  window.addEventListener('online', () => {
    publisher.retryNow()
    if (state.ws || state.stopReconnecting) return
    clearTimeout(state.reconnectTimer)
    state.reconnectTimer = null
    scheduleReconnect(0)
  })

  window.addEventListener('beforeunload', () => {
    state.stopReconnecting = true
    if (state.joined && state.participantId) {
      wsSend({ type: 'booth:leave' })
    }
  })
}

// ── Preflight checks ──────────────────────────────────────────────────────────

async function runPreflightChecks() {
  setPreflightStatus('micPermission', 'pending', 'Checking…')

  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
    stream.getTracks().forEach((t) => t.stop())
    setPreflightStatus('micPermission', 'pass', 'Permission granted')
  } catch (error) {
    const msg =
      error.name === 'NotAllowedError'
        ? 'Denied — allow microphone access in browser settings'
        : `Error: ${error.message}`
    setPreflightStatus('micPermission', 'fail', msg)
  }

  try {
    const resp = await fetch(`/api/interpreter/status/${encodeURIComponent(state.channelId)}`)
    if (resp.ok) {
      const payload = await resp.json()
      state.ingestReachable = Boolean(payload.reachable)
    } else {
      state.ingestReachable = false
    }
  } catch {
    state.ingestReachable = false
  }

  if (!state.ingestReachable) {
    console.warn('MediaMTX is unreachable — start MediaMTX: docker compose up mediamtx')
  }

  renderMicControls()
}

function setPreflightStatus(check, status, message = '') {
  state.preflight[check] = status
  const idMap = {
    micPermission: 'check-mic-permission',
  }
  const iconMap = { pass: '✅', fail: '❌', warn: '⚠️', pending: '⏳' }
  const el = document.getElementById(idMap[check])
  if (!el) return
  el.className = `preflight-item preflight--${status}`
  const iconEl = el.querySelector('.preflight-icon')
  if (iconEl) iconEl.textContent = iconMap[status] ?? '⏳'
  const msgEl = el.querySelector('.preflight-msg')
  if (msgEl) msgEl.textContent = message
}


// ── REST helpers ──────────────────────────────────────────────────────────────

async function fetchBoothState() {
  const url = new URL(`/api/events/${portal.dataset.eventSlug}/booths/${portal.dataset.languageCode}/state`, window.location.origin)
  url.searchParams.set('token', state.token)
  url.searchParams.set('language', state.language)
  url.searchParams.set('channel', state.channelId)

  const rawRoomId = portal.dataset.roomId
  const parsedRoomId =
    rawRoomId != null && rawRoomId !== ''
      ? parseInt(rawRoomId, 10)
      : undefined
  const roomId = Number.isNaN(parsedRoomId) ? undefined : parsedRoomId

  if (roomId !== undefined) {
    url.searchParams.set('room_id', String(roomId))
  }

  const response = await fetch(url, { headers: authHeaders() })
  if (!response.ok) {
    const payload = await response.json().catch(() => ({ error: response.statusText }))
    throw new Error(payload.error || 'Failed to fetch booth state.')
  }
  applyBoothState(await response.json())
}

async function fetchIngestReachability() {
  const response = await fetch(`/api/interpreter/status/${encodeURIComponent(state.channelId)}`)
  if (!response.ok) {
    state.ingestReachable = false
    return
  }
  const payload = await response.json()
  state.ingestReachable = Boolean(payload.reachable)
}

function applyBoothState(payload, { skipAutoStart = false } = {}) {
  const previousActiveInterpreterId = state.activeInterpreterId

  state.participants = payload.participants || []
  state.activeInterpreterId = payload.active_interpreter_id || null
  state.chatMessages = payload.chat_messages || []
  state.handoffState = payload.handoff_state || 'idle'
  state.handoffInitiatorId = payload.handoff_initiator_id || null
  state.broadcastUnlocked = payload.broadcast_unlocked || false

  // Ensure non-active interpreters are always muted locally
  if (state.participantId && state.activeInterpreterId !== state.participantId) {
    if (!state.micMuted) {
      state.micMuted = true
      if (state.micStream) {
        state.micStream.getAudioTracks().forEach((t) => { t.enabled = false })
      }
    }
  }

  const lostActivePublisher =
    publisher.running &&
    state.participantId &&
    previousActiveInterpreterId === state.participantId &&
    state.activeInterpreterId !== state.participantId

  const becameActive =
    state.joined &&
    state.participantId &&
    state.activeInterpreterId === state.participantId &&
    previousActiveInterpreterId !== state.participantId

  const becamePassive =
    state.joined &&
    state.participantId &&
    state.activeInterpreterId !== state.participantId &&
    previousActiveInterpreterId === state.participantId

  // Level-triggered: while broadcast is locked, an active interpreter that is
  // still publishing must stop — regardless of whether we observed the exact
  // off→on transition. This makes Mission Control's "Stop" reliable even if a
  // lock-transition state message was missed or arrived out of order.
  const lockedWhilePublishing =
    !state.broadcastUnlocked &&
    publisher.running &&
    state.activeInterpreterId === state.participantId

  const lostPublishingRights = lostActivePublisher || lockedWhilePublishing

  if (lostPublishingRights) {
    state.relayingOut = true
    if (state.micStream) {
      state.micStream.getAudioTracks().forEach((t) => { t.enabled = false })
    }
    stopLiveIngest().catch(() => {}).then(() => {
      state.relayingOut = false
      if (state.micStream) {
        state.micStream.getAudioTracks().forEach((t) => { t.enabled = !state.micMuted })
      }
      // The booth may have been handed back or unlocked again while the old
      // publish was being released; that state message could not start it.
      startPublishingIfAllowed()
    })
  }

  clearEndedPublishRefusal()

  if (!skipAutoStart) startPublishingIfAllowed()

  // Booth Audio volume defaults: Active=0%, Passive=80%
  if (becameActive) {
    setBoothVolume(0)
  } else if (becamePassive) {
    setBoothVolume(80)
    // Auto-start booth audio WHEP for passive interpreters
    if (!state.boothAudioAutoStarted) {
      state.boothAudioAutoStarted = true
      startBoothAudioListening()
    }
  }

  // If just joined as passive, also set default volume
  if (state.joined && state.participantId && state.activeInterpreterId !== state.participantId && previousActiveInterpreterId === null) {
    setBoothVolume(80)
    if (!state.boothAudioAutoStarted) {
      state.boothAudioAutoStarted = true
      startBoothAudioListening()
    }
  }
  // If just joined as active, set default volume
  if (state.joined && state.participantId && state.activeInterpreterId === state.participantId && previousActiveInterpreterId === null) {
    setBoothVolume(0)
  }
}

/**
 * Level-triggered: the active interpreter publishes whenever Mission Control
 * has broadcast unlocked (On). This keeps the booth in lock-step with the
 * Go Live / Stop toggle without a page reload, and covers every ordering —
 * already present when unlocked, joining after unlock, or becoming active
 * while unlocked. A running publisher (connecting, live or reconnecting) is
 * left alone, so several state messages during the WHIP handshake start it once,
 * and a publish the server refused is not retried until the grant changes.
 */
function startPublishingIfAllowed() {
  const allowed =
    state.joined &&
    state.participantId &&
    state.activeInterpreterId === state.participantId &&
    state.broadcastUnlocked &&
    !publisher.running &&
    !state.relayingOut &&
    !state.publishRefused
  if (!allowed) return
  if (state.micMuted) {
    state.micMuted = false
    if (state.micStream) {
      state.micStream.getAudioTracks().forEach((t) => { t.enabled = true })
    }
    renderMicControls()
  }
  publisher.start()
}

/** Set booth audio volume slider + audio element */
function setBoothVolume(pct) {
  if (elements.boothVolume) elements.boothVolume.value = pct
  if (elements.boothAudio) elements.boothAudio.volume = pct / 100
  if (elements.boothVolumeLabel) elements.boothVolumeLabel.textContent = `${pct}%`
}

// ── Booth actions ─────────────────────────────────────────────────────────────

function joinBooth() {
  const displayName = portal.dataset.displayName || 'Interpreter'
  const requestedRole = state.grantedRole

  const rawRoomId = portal.dataset.roomId
  const parsedRoomId =
    rawRoomId != null && rawRoomId !== ''
      ? parseInt(rawRoomId, 10)
      : undefined
  const roomId = Number.isNaN(parsedRoomId) ? undefined : parsedRoomId

  const payload = {
    type: 'booth:join',
    display_name: displayName,
    role: requestedRole,
    language: state.language,
    channel_id: state.channelId,
    participant_id: state.participantId,
    event_slug: portal.dataset.eventSlug || '',
  }

  if (roomId !== undefined) {
    payload.room_id = roomId
  }

  wsSend(payload)
}

const floorMonitor = typeof createWhepClient === 'function' ? createWhepClient() : null

function joinMonitoringFeed() {
  const selector = document.getElementById('monitor-source')
  if (!selector) return
  selector.disabled = false
  selector.onchange = joinMonitoringFeed
  const roomAudio = selector.value === 'floor'
  const useMeeting = selector.value === 'jitsi'
  const useRelay = selector.value === 'relay'
  if (relayListening && !useRelay) setRelayListening(false)
  document.getElementById('meeting-player').classList.toggle('hidden', !useMeeting)
  document.getElementById('floor-player').classList.toggle('hidden', !roomAudio)
  const hlsPlayer = document.getElementById('floor-hls')
  if (roomAudio) {
    elements.jitsiFrame.removeAttribute('src')
    if (hlsPlayer) {
      hlsPlayer.src = hlsPlayer.dataset.url
      return
    }
    const audio = document.getElementById('floor-audio')
    const status = document.getElementById('floor-status')
    status.textContent = 'Connecting to room audio…'
    floorMonitor.start({
      whepUrl: audio.dataset.url,
      audioEl: audio,
      onState: (st) => {
        let message = 'Connecting to room audio…'
        if (st.audioActive) message = 'Listening to room audio'
        else if (st.playbackBlocked) message = 'Press play to hear room audio'
        else if (st.retrying) message = 'Waiting for the room floor feed…'
        setTextIfChanged(status, message)
      },
    })
    return
  }
  hlsPlayer?.removeAttribute('src')
  floorMonitor?.stop()
  if (!useMeeting) {
    elements.jitsiFrame.removeAttribute('src')
    if (useRelay && !relayListening) setRelayListening(true)
    return
  }
  try {
    const rawUrl = portal.dataset.jitsiUrl
    if (!rawUrl) {
      showError('Jitsi meeting URL is required.')
      return
    }
    const meetingUrl = new URL(rawUrl)
    if (state.jitsiDomain && meetingUrl.host !== state.jitsiDomain) {
      showError(`Jitsi URL must use ${state.jitsiDomain}.`)
      return
    }
    const hashParams = new URLSearchParams({
      'config.startWithAudioMuted': 'true',
      'config.startWithVideoMuted': 'true',
      'config.prejoinPageEnabled': 'false',
      'config.disableInitialGUM': 'false',
      'config.disableDeepLinking': 'true',
      'config.toolbarButtons': '["microphone","camera","chat","participants-pane","tileview","fullscreen","settings"]',
      'interfaceConfig.TOOLBAR_BUTTONS': '["microphone","camera","chat","participants-pane","tileview","fullscreen","settings"]',
    })
    
    const dName = portal.dataset.displayName || 'Interpreter'
    if (dName) {
      hashParams.set('userInfo.displayName', `"${dName}"`)
    }
    
    const hash = hashParams.toString()
    elements.jitsiFrame.src = `${meetingUrl.origin}${meetingUrl.pathname}#${hash}`
    showError('')
  } catch (error) {
    showError(`Invalid Jitsi URL: ${error.message}`)
  }
}

async function populateMicDevices() {
  if (!navigator.mediaDevices) return
  try {
    const tempStream = await navigator.mediaDevices.getUserMedia({ audio: true })
    tempStream.getTracks().forEach((t) => t.stop())
  } catch {
    // Permission denied or no device — continue without labels
  }
  let devices = []
  try {
    devices = await navigator.mediaDevices.enumerateDevices()
  } catch {
    return
  }

  const virtualKeywords = ['zoom', 'teams', 'nomachine', 'blackhole', 'loopback', 'soundflower', 'obs', 'virtual', 'webex']
  const showVirtual = elements.showVirtualDevices.checked

  let audioInputs = devices.filter((d) => d.kind === 'audioinput')
  
  if (!showVirtual) {
    audioInputs = audioInputs.filter((d) => {
      const lower = d.label.toLowerCase()
      return !virtualKeywords.some((keyword) => lower.includes(keyword))
    })
  }

  const previous = elements.micDeviceSelect.value
  elements.micDeviceSelect.innerHTML = ''

  const defaultOpt = document.createElement('option')
  defaultOpt.value = ''
  defaultOpt.textContent = 'Default microphone'
  elements.micDeviceSelect.appendChild(defaultOpt)

  for (const device of audioInputs) {
    const opt = document.createElement('option')
    opt.value = device.deviceId
    opt.textContent = device.label || `Microphone ${elements.micDeviceSelect.options.length}`
    elements.micDeviceSelect.appendChild(opt)
  }

  const saved = state.micDeviceId
  if (saved && elements.micDeviceSelect.querySelector(`option[value="${CSS.escape(saved)}"]`)) {
    elements.micDeviceSelect.value = saved
  } else if (previous && elements.micDeviceSelect.querySelector(`option[value="${CSS.escape(previous)}"]`)) {
    elements.micDeviceSelect.value = previous
  }
}

async function populateRelayDevices() {
  if (!navigator.mediaDevices || !elements.relayDeviceSelect) return
  let devices = []
  try {
    devices = await navigator.mediaDevices.enumerateDevices()
  } catch {
    return
  }
  let audioOutputs = devices.filter((d) => d.kind === 'audiooutput')

  const includeVirtual = elements.showVirtualRelayDevices && elements.showVirtualRelayDevices.checked
  if (!includeVirtual) {
    const virtualKeywords = ['zoom', 'teams', 'nomachine', 'blackhole', 'loopback', 'soundflower', 'obs', 'virtual', 'webex', 'eqmac', 'epoccam']
    audioOutputs = audioOutputs.filter((d) => {
      const lower = d.label.toLowerCase()
      return !virtualKeywords.some((keyword) => lower.includes(keyword))
    })
  }

  const previous = elements.relayDeviceSelect.value
  elements.relayDeviceSelect.innerHTML = ''

  const defaultOpt = document.createElement('option')
  defaultOpt.value = ''
  defaultOpt.textContent = 'Default output'
  elements.relayDeviceSelect.appendChild(defaultOpt)

  for (const device of audioOutputs) {
    const opt = document.createElement('option')
    opt.value = device.deviceId
    opt.textContent = device.label || `Speaker ${elements.relayDeviceSelect.options.length}`
    elements.relayDeviceSelect.appendChild(opt)
  }

  if (previous && elements.relayDeviceSelect.querySelector(`option[value="${CSS.escape(previous)}"]`)) {
    elements.relayDeviceSelect.value = previous
  }
}

// ── WHEP Clients ──────────────────────────────────────────────────────────────
const relayWhep = typeof createWhepClient === 'function' ? createWhepClient() : (typeof WhepListener !== 'undefined' ? WhepListener : null)
const boothWhep = typeof createWhepClient === 'function' ? createWhepClient() : (typeof WhepListener !== 'undefined' ? WhepListener : null)

// ── Relay Listening ───────────────────────────────────────────────────────────

let relayListening = false

function setRelayListening(listening) {
  if (!state.relayWhepUrl) return

  relayListening = listening
  if (relayListening) {
    if (elements.relayStatus) elements.relayStatus.textContent = 'Connecting...'
    relayWhep.start({
      whepUrl: state.relayWhepUrl,
      audioEl: elements.relayAudio,
      onState: (st) => {
        if (!elements.relayStatus) return
        if (st.audioActive) {
          elements.relayStatus.textContent = 'Listening'
          elements.relayStatus.className = 'status-badge status-live'
        } else if (st.peerConnection === 'failed') {
          elements.relayStatus.textContent = 'Error'
          elements.relayStatus.className = 'status-badge status-disconnected'
        } else {
          elements.relayStatus.textContent = 'Connecting...'
          elements.relayStatus.className = 'status-badge status-warning'
        }
      }
    })
  } else {
    if (elements.relayStatus) {
      elements.relayStatus.textContent = 'Not Listening'
      elements.relayStatus.className = 'status-badge'
    }
    relayWhep.stop()
  }
}

// ── Booth Audio Listening ─────────────────────────────────────────────────────

let boothListening = false

function startBoothAudioListening() {
  const whepUrl = state.whepUrl || (state.whipBase && state.channelId ? `${state.whipBase}/${encodeURIComponent(state.channelId)}/whep` : '')
  if (!whepUrl || !boothWhep) return
  if (boothListening) return

  boothListening = true
  boothWhep.start({
    whepUrl: whepUrl,
    audioEl: elements.boothAudio,
    onState: () => {}
  })
}

function stopBoothAudioListening() {
  if (!boothListening) return
  boothListening = false
  if (boothWhep) boothWhep.stop()
}

// ── Microphone management ─────────────────────────────────────────────────────

// The request in flight, so overlapping callers (going live while pressing Unmute) share one
// stream: a second stream would be published while the watcher followed the other.
let micStreamRequest = null

function ensureMicStream() {
  if (state.micStream) return Promise.resolve(state.micStream)
  // Cleared when settled, so a refused request (permission, unplugged device) can be retried.
  micStreamRequest ??= openMicStream().finally(() => { micStreamRequest = null })
  return micStreamRequest
}

async function openMicStream() {
  if (micTestStream) {
    stopMicTest()
  }
  const deviceId = state.micDeviceId
  state.micStream = await navigator.mediaDevices.getUserMedia({
    audio: {
      deviceId: deviceId ? { exact: deviceId } : undefined,
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    },
  })
  watchMicDevice(state.micStream)
  startMicMeter(state.micStream)
  return state.micStream
}

// ── Real microphone state (#1214) ─────────────────────────────────────────────

let micWatcher = null

/** What everyone else should see: not muted by the Mute button and not muted by the device. */
function currentMicActive() {
  return micIsActive({ uiMuted: state.micMuted, deviceMuted: state.micDeviceMuted })
}

/** Follow the browser's report of the real microphone state for this stream. */
function watchMicDevice(stream) {
  micWatcher?.stop()
  micWatcher = watchMicTracks(stream, (deviceMuted) => {
    state.micDeviceMuted = deviceMuted
    renderMicControls()
    // Before the stream is published nobody sees a speaking state, so there is nothing to correct.
    // After a handoff the server refuses mic_active from a participant who is no longer active.
    const isActive = state.activeInterpreterId === state.participantId
    if (state.joined && state.participantId && state.ingestConnected && isActive) {
      wsSend({ type: 'booth:update-state', mic_active: currentMicActive() })
    }
  })
  state.micDeviceMuted = micWatcher.deviceMuted()
}

async function startMicTest() {
  if (micTestStream) return
  try {
    const deviceId = state.micDeviceId
    micTestStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        deviceId: deviceId ? { exact: deviceId } : undefined,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    })
    startMicMeter(micTestStream)
    elements.micTestBtn.textContent = '⏹ Stop'
    elements.micTestBtn.classList.add('btn-primary')
    showError('')
  } catch (error) {
    showError(`Cannot access microphone: ${error.message}`)
  }
}

function stopMicTest() {
  if (!micTestStream) return
  micTestStream.getTracks().forEach((t) => t.stop())
  micTestStream = null
  elements.micTestBtn.textContent = '⚙ Test'
  elements.micTestBtn.classList.remove('btn-primary')
  if (!state.ingestConnected) {
    stopMicMeter()
  }
}

function startMicMeter(stream) {
  stopMicMeter()
  try {
    micAudioCtx = new AudioContext()
    micAnalyser = micAudioCtx.createAnalyser()
    micAnalyser.fftSize = 256
    const source = micAudioCtx.createMediaStreamSource(stream)
    source.connect(micAnalyser)
  } catch {
    return
  }

  elements.meterRow.classList.remove('hidden')
  const canvas = elements.micMeter
  const ctx = canvas.getContext('2d')
  const data = new Uint8Array(micAnalyser.frequencyBinCount)

  function draw() {
    micAnimFrame = requestAnimationFrame(draw)
    micAnalyser.getByteFrequencyData(data)
    const avg = data.reduce((a, b) => a + b, 0) / data.length
    const volume = avg / 128

    ctx.clearRect(0, 0, canvas.width, canvas.height)
    ctx.fillStyle = '#e9ecef'
    ctx.fillRect(0, 0, canvas.width, canvas.height)
    if (!currentMicActive()) {
      ctx.fillStyle = '#9ca3af'
    } else if (volume > 0.95) {
      ctx.fillStyle = '#dc3545'
    } else if (volume > 0.75) {
      ctx.fillStyle = '#fd7e14'
    } else {
      ctx.fillStyle = '#22c55e'
    }
    ctx.fillRect(0, 0, volume * canvas.width, canvas.height)
  }
  draw()
}

function stopMicMeter() {
  if (micAnimFrame) {
    cancelAnimationFrame(micAnimFrame)
    micAnimFrame = null
  }
  if (micAudioCtx) {
    micAudioCtx.close().catch(() => {})
    micAudioCtx = null
    micAnalyser = null
  }
  const canvas = elements.micMeter
  if (canvas) {
    const ctx = canvas.getContext('2d')
    ctx.clearRect(0, 0, canvas.width, canvas.height)
  }
  elements.meterRow.classList.add('hidden')
}

// ── Loopback Test ─────────────────────────────────────────────────────────────

async function startLoopbackTest() {
  if (loopbackRecorder || loopbackAudio) stopLoopbackTest()
  try {
    const deviceId = state.micDeviceId
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        deviceId: deviceId ? { exact: deviceId } : undefined,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    })
    
    elements.loopbackTestBtn.textContent = '⏹ Stop Test'
    elements.loopbackTestBtn.classList.add('btn-primary')
    elements.loopbackProgressRow.classList.remove('hidden')
    elements.loopbackStatus.textContent = 'Recording...'
    elements.loopbackProgress.value = 0
    
    const chunks = []
    loopbackRecorder = new MediaRecorder(stream)
    loopbackRecorder.ondataavailable = (e) => chunks.push(e.data)
    
    const startTime = Date.now()
    const durationMs = 5000
    
    const progressInterval = setInterval(() => {
      const elapsed = Date.now() - startTime
      const pct = Math.min(100, (elapsed / durationMs) * 100)
      elements.loopbackProgress.value = pct
    }, 50)
    
    loopbackRecorder.onstop = () => {
      clearInterval(progressInterval)
      stream.getTracks().forEach(t => t.stop())
      if (!elements.loopbackTestBtn.classList.contains('btn-primary')) return // Was stopped manually
      
      const blob = new Blob(chunks, { type: 'audio/webm' })
      const url = URL.createObjectURL(blob)
      loopbackAudio = new Audio(url)
      
      elements.loopbackStatus.textContent = 'Playing...'
      elements.loopbackProgress.value = 0
      
      loopbackAudio.onended = () => {
        stopLoopbackTest()
      }
      
      loopbackAudio.ontimeupdate = () => {
        if (!loopbackAudio) return
        const pct = (loopbackAudio.currentTime / loopbackAudio.duration) * 100
        elements.loopbackProgress.value = pct
      }
      
      loopbackAudio.play().catch(e => {
        showError(`Failed to play loopback audio: ${e.message}`)
        stopLoopbackTest()
      })
    }
    
    loopbackRecorder.start()
    setTimeout(() => {
      if (loopbackRecorder && loopbackRecorder.state === 'recording') {
        loopbackRecorder.stop()
      }
    }, durationMs)
    
  } catch (error) {
    showError(`Cannot access microphone: ${error.message}`)
    stopLoopbackTest()
  }
}

function stopLoopbackTest() {
  if (loopbackRecorder && loopbackRecorder.state !== 'inactive') {
    loopbackRecorder.stop()
  }
  loopbackRecorder = null
  
  if (loopbackAudio) {
    loopbackAudio.pause()
    loopbackAudio.src = ''
    loopbackAudio = null
  }
  
  elements.loopbackTestBtn.textContent = '🎙️ Record & Play'
  elements.loopbackTestBtn.classList.remove('btn-primary')
  elements.loopbackProgressRow.classList.add('hidden')
}

async function toggleMicMute() {
  // Flip state and update UI immediately for instant visual feedback.
  state.micMuted = !state.micMuted
  renderMicControls()
  // Then acquire the mic stream if not yet open (may take a moment).
  if (!state.micStream) {
    await ensureMicStream()
  }
  state.micStream.getAudioTracks().forEach((track) => {
    track.enabled = !state.micMuted
  })
  if (state.joined && state.participantId) {
    wsSend({
      type: 'booth:update-state',
      mic_active: currentMicActive() && state.ingestConnected,
    })
  }
}

// ── Ingest helpers ────────────────────────────────────────────────────────────

// MediaMTX only accepts a booth publish carrying a single-use ticket that the
// server issues to the active interpreter over the booth WebSocket (#783).
const PUBLISH_TICKET_TIMEOUT_MS = 5000
// How long the WHIP POST and its answer may take before the attempt is retried.
const WHIP_EXCHANGE_TIMEOUT_MS = 10000
let pendingPublishTicket = null
let publishTicketRequestId = 0

/** Fail the pending ticket request, if any, with *error*. */
function abandonPublishTicket(error) {
  if (!pendingPublishTicket) return
  const { reject, timer } = pendingPublishTicket
  pendingPublishTicket = null
  clearTimeout(timer)
  reject(error)
}

/** Ask the server for a single-use WHIP ticket; resolves with the ticket string. */
function requestPublishTicket() {
  return new Promise((resolve, reject) => {
    abandonPublishTicket(new Error('Publish ticket request superseded'))
    // Checked here rather than through wsSend(), which would replace the
    // "Reconnecting…" message with "Not connected to server." on every retry.
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
      reject(new Error('Not connected to server'))
      return
    }
    // Between a socket opening and booth:joined the server has no participant for
    // it and would refuse; that is not a refusal of this publish, so wait and retry.
    if (!state.joined || !state.participantId) {
      reject(new Error('Not rejoined to the booth yet'))
      return
    }
    // The server echoes the id, so a late reply to an abandoned request cannot settle this one.
    publishTicketRequestId += 1
    const id = publishTicketRequestId
    const timer = window.setTimeout(() => {
      if (pendingPublishTicket?.id === id) pendingPublishTicket = null
      reject(new Error('Timed out waiting for a publish ticket'))
    }, PUBLISH_TICKET_TIMEOUT_MS)
    pendingPublishTicket = { id, resolve, reject, timer }
    state.ws.send(JSON.stringify({ type: 'booth:request-publish-ticket', request_id: id }))
  })
}

/**
 * Resolve or reject the pending ticket request from the `booth:publish-ticket`
 * reply that answers it. The server always echoes `request_id`; a reply without
 * it, or with another id, answers a request this page already gave up on.
 */
function settlePublishTicket(data) {
  if (!pendingPublishTicket) return
  if (data.request_id !== pendingPublishTicket.id) return
  const { resolve, reject, timer } = pendingPublishTicket
  pendingPublishTicket = null
  clearTimeout(timer)
  if (data.ticket) resolve(data.ticket)
  else reject(new PublishRefusedError(data.error || 'Publish ticket refused'))
}

// How long a WHIP DELETE may take; a stalled one must not hold up the next attempt.
const WHIP_DELETE_TIMEOUT_MS = 5000

/** Delete a WHIP resource on MediaMTX. Throws when MediaMTX could not be told in time. */
async function deleteWhipResource(url) {
  const controller = new AbortController()
  const deadline = window.setTimeout(() => controller.abort(), WHIP_DELETE_TIMEOUT_MS)
  try {
    const response = await fetch(url, { method: 'DELETE', signal: controller.signal })
    // 404: MediaMTX already dropped it (kicked, restarted or expired).
    if (!response.ok && response.status !== 404) {
      throw new Error(`WHIP DELETE ${url} answered ${response.status}`)
    }
  } catch (error) {
    if (error?.name === 'AbortError') throw new Error(`WHIP DELETE ${url} timed out`)
    throw error
  } finally {
    clearTimeout(deadline)
  }
}

/** Settle like *promise*, or reject as soon as *signal* aborts. */
function unlessAborted(promise, signal) {
  return new Promise((resolve, reject) => {
    const abort = () => reject(signal.reason)
    if (signal.aborted) abort()
    else signal.addEventListener('abort', abort, { once: true })
    promise.then(resolve, reject).finally(() => signal.removeEventListener('abort', abort))
  })
}

/** Ask for a publish ticket, and drop the request if *signal* aborts first. */
async function requestTicketUnlessAborted(signal) {
  signal.throwIfAborted()
  const abandon = () => abandonPublishTicket(signal.reason)
  signal.addEventListener('abort', abandon, { once: true })
  try {
    const ticket = await requestPublishTicket()
    signal.throwIfAborted()
    return ticket
  } finally {
    signal.removeEventListener('abort', abandon)
  }
}

/**
 * POST the local SDP offer to MediaMTX with a fresh publish ticket; returns the WHIP resource URL.
 *
 * When *signal* aborts, a POST already sent is still answered (within its deadline):
 * only the answer names the session MediaMTX opened, which is then deleted.
 */
async function doWhipIngest(peerConnection, signal) {
  const whipUrl = `${state.whipBase}/${encodeURIComponent(state.channelId)}/whip`
  const ticket = await requestTicketUnlessAborted(signal)
  const controller = new AbortController()
  const deadline = window.setTimeout(() => controller.abort(), WHIP_EXCHANGE_TIMEOUT_MS)
  let resourceUrl = null
  try {
    const response = await fetch(whipUrl, {
      method: 'POST',
      headers: { 'Content-Type': 'application/sdp', Authorization: `Bearer ${ticket}` },
      body: peerConnection.localDescription.sdp,
      signal: controller.signal,
    })
    if (!response.ok) {
      const detail = await response.text().catch(() => response.statusText)
      throw new WhipError(response.status, detail)
    }
    const location = response.headers.get('Location')
    resourceUrl = location ? new URL(location, whipUrl).href : null
    const answerSdp = await response.text()
    signal.throwIfAborted()
    await unlessAborted(peerConnection.setRemoteDescription({ type: 'answer', sdp: answerSdp }), signal)
    return resourceUrl
  } catch (error) {
    // MediaMTX may already hold a session for this offer; give it back before retrying.
    if (resourceUrl) {
      await deleteWhipResource(resourceUrl).catch((cleanupError) => {
        console.warn('Could not delete the WHIP session of a failed publish attempt:', cleanupError)
      })
    }
    // An abort is a timeout: a plain Error, so the publisher retries it.
    if (error?.name === 'AbortError') throw new Error('Timed out waiting for MediaMTX to answer the publish')
    throw error
  } finally {
    clearTimeout(deadline)
  }
}

/**
 * Open one WHIP publish of the microphone. Used by the publisher for every attempt.
 *
 * When *signal* aborts, the peer is closed at once so it can never send audio. The
 * steps before the POST stop waiting too: a closed peer may never settle its promises.
 */
async function openPublishSession({ signal }) {
  if (!state.whipBase) {
    throw new PublishRefusedError('MEDIAMTX_WHIP_BASE is not configured. Set it in your .env and restart the server.')
  }
  await unlessAborted(ensureMicStream(), signal)
  state.micStream.getAudioTracks().forEach((t) => { t.enabled = !state.micMuted })
  const pc = new RTCPeerConnection({ iceServers: [] })
  const closePeer = () => pc.close()
  signal.addEventListener('abort', closePeer, { once: true })
  try {
    state.micStream.getAudioTracks().forEach((t) => pc.addTrack(t, state.micStream))
    const offer = await unlessAborted(pc.createOffer({ offerToReceiveAudio: false, offerToReceiveVideo: false }), signal)
    await unlessAborted(pc.setLocalDescription(offer), signal)
    await unlessAborted(waitForIceGathering(pc), signal)
    const resourceUrl = await doWhipIngest(pc, signal)
    return { pc, resourceUrl }
  } catch (error) {
    pc.close()
    throw error
  } finally {
    signal.removeEventListener('abort', closePeer)
  }
}

/**
 * Close a publish and tell MediaMTX to drop it, so a retry or a handoff takes the
 * path cleanly. A failed DELETE is thrown to the publisher, which logs it.
 */
async function closePublishSession({ pc, resourceUrl }) {
  pc.close()
  const deleteUrl = resourceUrl
    || (state.whipBase && state.channelId
        ? `${state.whipBase}/${encodeURIComponent(state.channelId)}/whip`
        : null)
  if (deleteUrl) await deleteWhipResource(deleteUrl)
}

/** Send a booth state update only when the socket is open; a dropped socket reports again on rejoin. */
function reportIngest(fields) {
  if (!state.joined || !state.participantId) return
  if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return
  state.ws.send(JSON.stringify({ type: 'booth:update-state', ...fields }))
}

/**
 * Follow the publisher. Mission Control and listeners only know what this page
 * reports, so a dropped publish is reported as not connected until it is back.
 */
function handlePublishChange({ status, attempt, error }) {
  const wasPublishing = state.ingestConnected
  state.publishStatus = status
  state.publishAttempt = attempt
  state.ingestConnected = status === 'live' || status === 'unstable'

  if (state.ingestConnected && !wasPublishing) {
    // Idempotent on the server, so this also restarts a worker that stopped while the audio was gone.
    if (portal.dataset.eventSlug && portal.dataset.languageCode) startTranscription()
    reportIngest({ mic_active: currentMicActive(), ingest_connected: true })
    showError('')
  } else if (status === 'reconnecting' && wasPublishing) {
    reportIngest({ mic_active: false, ingest_connected: false })
    showError('Your audio stopped reaching listeners. Reconnecting…')
  } else if (status === 'refused') {
    state.publishRefused = true
    if (wasPublishing) reportIngest({ mic_active: false, ingest_connected: false })
    showError(`Could not start broadcasting: ${error?.message || 'refused by the server'}`)
  }
  renderMicControls()
  renderLiveBadge()
}

/**
 * A refusal stands for this grant to publish. Losing the active slot or a
 * Mission Control lock ends the grant, and the next one may publish again.
 */
function clearEndedPublishRefusal() {
  if (!state.publishRefused) return
  if (state.activeInterpreterId === state.participantId && state.broadcastUnlocked) return
  state.publishRefused = false
  // The refused publisher is already stopped; stopping it again only returns its
  // status to idle, so the badge stops saying "Ingest refused".
  publisher.stop().catch(() => {})
  // The refusal message belonged to the grant that just ended.
  showError('')
}

async function startTranscription() {
  try {
    const response = await fetch(`/api/events/${portal.dataset.eventSlug}/rooms/${portal.dataset.roomId}/booths/${portal.dataset.languageCode}/transcription/start`, { method: 'POST', headers: authHeaders() })
    if (!response.ok) {
      console.warn('Failed to start transcription worker:', response.status)
    }
  } catch (err) {
    console.warn('Failed to start transcription worker:', err)
  }
}

async function stopLiveIngest() {
  await publisher.stop()
  if (!micTestStream && !state.micStream) {
    stopMicMeter()
  }
  if (state.joined && state.participantId) {
    wsSend({
      type: 'booth:update-state',
      mic_active: false,
      ingest_connected: false,
    })

    // Stop backend transcription ONLY IF we are still the active interpreter (meaning we clicked OFF LIVE)
    // or if the booth has no active interpreter.
    // If someone else is active, it means they took over, so let THEM manage the transcription!
    if (state.activeInterpreterId === null || state.activeInterpreterId === state.participantId) {
      try {
        await fetch(`/api/events/${portal.dataset.eventSlug}/rooms/${portal.dataset.roomId}/booths/${portal.dataset.languageCode}/transcription/stop`, { method: 'POST', headers: authHeaders() })
      } catch (err) {
        console.warn('Failed to stop transcription worker:', err)
      }
    }
  }
  renderMicControls()
}

// Matches CHAT_MESSAGE_MAX_LENGTH in portal/booth_state.py. The server counts
// code points (Python len), so count with Array.from rather than maxlength,
// which counts an emoji as two.
const CHAT_MESSAGE_MAX_LENGTH = 1000

// The characters Python's str.strip() removes. String.prototype.trim() differs:
// it keeps U+001C–U+001F and U+0085 and removes U+FEFF.
const _PY_WHITESPACE = '[\\t-\\r\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000]'
const _PY_STRIP_RE = new RegExp(`^${_PY_WHITESPACE}+|${_PY_WHITESPACE}+$`, 'g')

// Trim like the server so the length check sees the same text it will store.
function stripLikeServer(text) {
  return text.replace(_PY_STRIP_RE, '')
}

function sendChatMessage() {
  const body = stripLikeServer(elements.chatInput.value)
  if (!body) return
  if (Array.from(body).length > CHAT_MESSAGE_MAX_LENGTH) {
    showError(`Message must not exceed ${CHAT_MESSAGE_MAX_LENGTH} characters.`)
    return
  }
  if (!state.participantId) {
    showError('Join the booth before sending messages.')
    return
  }
  wsSend({ type: 'booth:chat', body })
  elements.chatInput.value = ''
}

// ── Rendering ─────────────────────────────────────────────────────────────────

function render() {
  renderRoleControls()
  renderParticipants()
  renderChat()
  renderMicControls()
  renderHandoverButton()
  renderLiveBadge()
}

/**
 * Show/hide controls that are not available to the current role.
 */
function renderRoleControls() {
  if (!state.grantedRole) return

  // What the role allows comes from the server (portal/roles.py), not from role names here.
  const canGo = portal.dataset.canGoLive === 'true'

  if (elements.handoverBtn) elements.handoverBtn.style.display = canGo ? '' : 'none'
  if (elements.toggleMic) elements.toggleMic.style.display = canGo ? '' : 'none'
}

function renderParticipants() {
  const currentParticipant = state.participants.find((p) => p.participant_id === state.participantId)
  const isActiveInterpreter = state.activeInterpreterId === state.participantId
  const canReassign = Boolean(currentParticipant?.can_set_active) || isActiveInterpreter
  const activeParticipant = state.participants.find((p) => p.participant_id === state.activeInterpreterId)
  setBadge(
    elements.activeIndicator,
    activeParticipant ? `${activeParticipant.display_name} is active` : 'No active interpreter',
    activeParticipant ? 'success' : 'warning',
  )
  if (elements.participantCount) elements.participantCount.textContent = state.participants.length
  elements.participantList.innerHTML = ''
  for (const participant of state.participants) {
    const tile = document.createElement('article')
    tile.className = 'participant-tile'
    if (participant.participant_id === state.activeInterpreterId) {
      tile.classList.add('active')
    }
    const canActivateSelf = participant.participant_id === state.participantId
    const canActivate = participant.can_go_live && (canReassign || canActivateSelf)
    const isThisActive = participant.participant_id === state.activeInterpreterId

    const top = document.createElement('div')
    top.className = 'participant-top'
    const nameEl = document.createElement('strong')
    nameEl.textContent = participant.display_name
    if (participant.participant_id === state.participantId) {
      nameEl.textContent += ' (You)'
    }
    const rolePill = document.createElement('span')
    rolePill.className = `participant-pill${isThisActive ? ' live' : ''}`
    
    if (participant.can_go_live && !participant.can_set_active) {
      rolePill.textContent = isThisActive ? 'Active' : 'Passive'
    } else {
      rolePill.textContent = participant.role_label || participant.role
    }
    
    top.append(nameEl, rolePill)

    const meta = document.createElement('div')
    meta.className = 'participant-meta'
    // The role in words; the pill already says Active/Passive or names the role.
    meta.textContent = participant.can_go_live && !participant.can_set_active ? participant.role_label || '' : ''
    meta.hidden = !meta.textContent

    const bottom = document.createElement('div')
    bottom.className = 'participant-bottom'
    const pillGroup = document.createElement('div')
    const micPill = document.createElement('span')
    micPill.className = 'participant-pill'
    micPill.textContent = participant.mic_active ? 'mic active' : 'mic muted'
    const ingestPill = document.createElement('span')
    ingestPill.className = 'participant-pill'
    ingestPill.textContent = participant.ingest_connected ? 'ingest connected' : 'ingest idle'
    pillGroup.append(micPill, ingestPill)
    // The server keeps a dropped participant's place while they reconnect.
    if (participant.connected === false) {
      const reconnectingPill = document.createElement('span')
      reconnectingPill.className = 'participant-pill'
      reconnectingPill.textContent = 'reconnecting…'
      pillGroup.append(reconnectingPill)
    }
    bottom.append(pillGroup)

    // Active/Passive status is shown via the role pill above.
    // Set Active button removed — use the handover protocol instead.

    tile.append(top, meta, bottom)
    elements.participantList.append(tile)
  }
}

function renderChat() {
  elements.chatLog.innerHTML = ''
  if (!state.chatMessages.length) {
    elements.chatLog.textContent = 'No booth messages yet.'
    return
  }
  for (const message of state.chatMessages.slice(-100)) {
    const entry = document.createElement('article')
    entry.className = 'chat-entry'
    const header = document.createElement('header')
    const senderEl = document.createElement('strong')
    senderEl.textContent = message.sender_name
    const timeEl = document.createElement('span')
    timeEl.textContent = formatTime(message.sent_at)
    header.append(senderEl, timeEl)
    const bodyEl = document.createElement('p')
    bodyEl.textContent = message.body
    entry.append(header, bodyEl)
    elements.chatLog.append(entry)
  }
  elements.chatLog.scrollTop = elements.chatLog.scrollHeight
}

function renderMicControls() {
  const isActive = state.joined && state.participantId === state.activeInterpreterId
  setBadge(elements.ingestStatus, ...ingestBadge())
  elements.micState.textContent = state.micMuted
    ? 'Muted'
    : state.micDeviceMuted
      ? 'Muted by your device'
      : state.micStream
        ? 'Ready'
        : 'Inactive'

  const micOnIcon = elements.toggleMic.querySelector('.ctrl-icon--mic-on')
  const micOffIcon = elements.toggleMic.querySelector('.ctrl-icon--mic-off')
  if (micOnIcon) micOnIcon.classList.toggle('hidden', state.micMuted)
  if (micOffIcon) micOffIcon.classList.toggle('hidden', !state.micMuted)
  elements.toggleMic.classList.toggle('muted', state.micMuted)
  elements.toggleMic.classList.toggle('unmuted', !state.micMuted)
  if (elements.muteLabel) elements.muteLabel.textContent = state.micMuted ? 'UNMUTE' : 'MUTE'
  elements.toggleMic.setAttribute('aria-label', state.micMuted ? 'Unmute microphone' : 'Mute microphone')
  elements.toggleMic.setAttribute('title', state.micMuted ? 'Unmute (Space)' : 'Mute (Space)')

  elements.toggleMic.disabled = !isActive
  if (!state.broadcastUnlocked) {
    elements.toggleMic.setAttribute('title', 'Broadcast locked by Coordinator (Local test only)')
  }
  // The publisher reuses the open microphone stream on every attempt, so the device stays fixed while it runs.
  elements.micDeviceSelect.disabled = publisher.running

  if (state.ingestConnected && portal.dataset.eventSlug) {
    const proto = window.location.protocol
    const host = window.location.host
    const slug = portal.dataset.eventSlug
    const url = `${proto}//${host}/listener/${slug}`
    if (elements.listenerUrlDisplay) elements.listenerUrlDisplay.textContent = url
    if (elements.listenerUrlRow) elements.listenerUrlRow.classList.remove('hidden')
  } else {
    if (elements.listenerUrlRow) elements.listenerUrlRow.classList.add('hidden')
  }
}

/** Text and tone of the ingest badge for the publisher's status. */
function ingestBadge() {
  switch (state.publishStatus) {
    case 'live':
      return ['Ingest connected', 'success']
    case 'unstable':
      return ['Ingest unstable', 'warning']
    case 'connecting':
      return ['Ingest connecting…', 'warning']
    case 'reconnecting':
      return [
        state.publishAttempt > 1 ? `Ingest reconnecting (attempt ${state.publishAttempt})…` : 'Ingest reconnecting…',
        'warning',
      ]
    case 'refused':
      return ['Ingest refused', 'danger']
    default:
      return ['Ingest disconnected', 'warning']
  }
}

/**
 * Render the handover button based on the current handoff state machine.
 *
 * State matrix:
 * ┌─────────────┬───────────────────────────────────┬──────────────────────────────────────┐
 * │ State       │ Active Interpreter                │ Passive Interpreter                  │
 * ├─────────────┼───────────────────────────────────┼──────────────────────────────────────┤
 * │ idle        │ "PASS MIC" (grey, clickable)      │ "TAKE OVER" (grey, clickable)        │
 * │ offered     │ "PASS MIC" (green, frozen/cancel) │ "TAKE OVER" (flash yellow, clickable)│
 * │ requested   │ "PASS MIC" (flash yellow, click)  │ "TAKE OVER" (green, frozen/cancel)   │
 * └─────────────┴───────────────────────────────────┴──────────────────────────────────────┘
 */
function renderHandoverButton() {
  if (!elements.handoverBtn) return
  if (!state.joined || !state.participantId) {
    elements.handoverBtn.disabled = true
    elements.handoverBtn.className = 'header-btn header-btn--handover state-grey'
    elements.handoverLabel.textContent = 'PASS MIC'
    setTextIfChanged(elements.handoverAnnouncer, '')
    return
  }

  const isActive = state.activeInterpreterId === state.participantId
  const hState = state.handoffState
  const iAmInitiator = state.handoffInitiatorId === state.participantId
  const hasPartner = state.participants.filter((p) => p.can_go_live).length > 1

  // Remove all state classes
  elements.handoverBtn.classList.remove('state-grey', 'state-green', 'state-flash-yellow')

  if (isActive) {
    elements.handoverLabel.textContent = 'PASS MIC'

    if (hState === 'idle') {
      elements.handoverBtn.classList.add('state-grey')
      elements.handoverBtn.disabled = !hasPartner
    } else if (hState === 'offered' && iAmInitiator) {
      // I (active) offered → green, frozen (can cancel)
      elements.handoverBtn.classList.add('state-green')
      elements.handoverBtn.disabled = false
    } else if (hState === 'requested' && !iAmInitiator) {
      // Partner (passive) requested → flash yellow, clickable to yield
      elements.handoverBtn.classList.add('state-flash-yellow')
      elements.handoverBtn.disabled = false
    } else {
      elements.handoverBtn.classList.add('state-grey')
      elements.handoverBtn.disabled = true
    }
  } else {
    elements.handoverLabel.textContent = 'TAKE OVER'

    if (hState === 'idle') {
      elements.handoverBtn.classList.add('state-grey')
      elements.handoverBtn.disabled = !hasPartner
    } else if (hState === 'requested' && iAmInitiator) {
      // I (passive) requested → green, frozen (can cancel)
      elements.handoverBtn.classList.add('state-green')
      elements.handoverBtn.disabled = false
    } else if (hState === 'offered' && !iAmInitiator) {
      // Partner (active) offered → flash yellow, clickable to accept
      elements.handoverBtn.classList.add('state-flash-yellow')
      elements.handoverBtn.disabled = false
    } else {
      elements.handoverBtn.classList.add('state-grey')
      elements.handoverBtn.disabled = true
    }
  }

  // The flashing button is the only cue that the boothmate wants a handover,
  // so put it into words for screen reader users as well.
  let handoverMessage = ''
  if (elements.handoverBtn.classList.contains('state-flash-yellow')) {
    handoverMessage = isActive
      ? 'Your boothmate is asking for the mic. Press Pass mic to hand it over.'
      : 'Your boothmate is offering you the mic. Press Take over to accept.'
  }
  setTextIfChanged(elements.handoverAnnouncer, handoverMessage)
}

/** Update the LIVE / OFF LIVE / STANDBY badge in the header */
function renderLiveBadge() {
  if (!elements.liveBadge) return
  if (state.ingestConnected) {
    elements.liveBadge.classList.remove('off', 'standby')
    elements.liveBadge.classList.add('on')
    setTextIfChanged(elements.liveBadgeText, 'LIVE')
  } else if (state.publishStatus === 'reconnecting') {
    // The booth is still meant to be live, but listeners hear nothing until the publish is back.
    elements.liveBadge.classList.remove('off', 'on')
    elements.liveBadge.classList.add('standby')
    setTextIfChanged(elements.liveBadgeText, 'RECONNECTING')
  } else if (state.broadcastUnlocked && state.joined && state.activeInterpreterId === state.participantId) {
    // Coordinator has unlocked this booth and we are the active interpreter —
    // show STANDBY so the interpreter knows they are cleared to go live.
    elements.liveBadge.classList.remove('off', 'on')
    elements.liveBadge.classList.add('standby')
    setTextIfChanged(elements.liveBadgeText, 'STANDBY')
  } else {
    elements.liveBadge.classList.remove('on', 'standby')
    elements.liveBadge.classList.add('off')
    setTextIfChanged(elements.liveBadgeText, 'OFF LIVE')
  }
}

// ── Utilities ─────────────────────────────────────────────────────────────────

function setBadge(element, text, tone = '') {
  if (!element) return
  setTextIfChanged(element, text)
  element.classList.remove('success', 'warning', 'danger')
  if (tone) element.classList.add(tone)
}

/** Write text only when it changes, so live regions don't announce it twice. */
function setTextIfChanged(element, text) {
  if (element && element.textContent !== text) element.textContent = text
}

function showError(message) {
  const isNew = message && elements.errorBanner.textContent !== message
  // The banner lives in the Audio Setup panel, which starts collapsed. Open it
  // before writing the text, so the alert is in the accessibility tree when it
  // changes and screen readers announce it.
  const panel = elements.errorBanner.closest('details')
  if (message && panel) panel.open = true
  elements.errorBanner.textContent = message
  // The panel sits at the bottom of the sidebar, so bring a new error into
  // view, but don't keep pulling the page there when the same error repeats.
  if (isNew) elements.errorBanner.scrollIntoView({ block: 'nearest' })
}

function waitForIceGathering(peerConnection) {
  if (peerConnection.iceGatheringState === 'complete') {
    return Promise.resolve()
  }
  return new Promise((resolve) => {
    const timeout = window.setTimeout(() => {
      peerConnection.removeEventListener('icegatheringstatechange', onStateChange)
      resolve()
    }, 100)
    function onStateChange() {
      if (peerConnection.iceGatheringState !== 'complete') return
      window.clearTimeout(timeout)
      peerConnection.removeEventListener('icegatheringstatechange', onStateChange)
      resolve()
    }
    peerConnection.addEventListener('icegatheringstatechange', onStateChange)
  })
}

function formatTime(timestamp) {
  if (!timestamp) return ''
  const date = new Date(timestamp)
  return Number.isNaN(date.getTime())
    ? ''
    : date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}
