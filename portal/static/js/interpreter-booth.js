import { createBackoff, finalCloseMessage } from './booth-reconnect.js'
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
  peerConnection: null,
  whipResourceUrl: null,
  micMuted: true,
  micMutedByUser: false,
  /** The device itself is muted (keyboard key, OS input mute, headset button), as the browser reports it. */
  micDeviceMuted: false,
  ingestConnected: false,
  ingestStarting: false,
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
  /** Live operational signals from server (#1523) */
  activeAlert: null,
  coordinatorNotice: null,
  dismissedNoticeId: null,
  signalPanelOpen: false,
  lastStateVersion: 0,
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
  coordinatorNoticeBanner: document.getElementById('coordinator-notice-banner'),
  coordinatorNoticeMeta: document.getElementById('coordinator-notice-meta'),
  coordinatorNoticeBody: document.getElementById('coordinator-notice-body'),
  coordinatorNoticeDismiss: document.getElementById('coordinator-notice-dismiss'),
  signalCoordinatorBtn: document.getElementById('signal-coordinator-btn'),
  signalCoordinatorLabel: document.getElementById('signal-coordinator-label'),
  signalCoordinatorPanel: document.getElementById('signal-coordinator-panel'),
  signalPanelClose: document.getElementById('signal-panel-close'),
  signalNoteInput: document.getElementById('signal-note-input'),
  boothAlertBar: document.getElementById('booth-alert-bar'),
  boothAlertStatus: document.getElementById('booth-alert-status'),
  boothAlertDetail: document.getElementById('booth-alert-detail'),
  boothAlertClear: document.getElementById('booth-alert-clear'),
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
  // Session cookies already authorize booth pages; only exchange an explicitly
  // supplied legacy access token for the API/WebSocket JWT.
  if (!state.token) return
  try {
    const response = await fetch('/api/auth/token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: state.token }),
    })
    if (!response.ok) {
      state.jwt = null
      console.warn(`Legacy API JWT exchange failed with HTTP ${response.status}; continuing with session-cookie authorization.`)
      return
    }
    const data = await response.json()
    state.jwt = data.access_token || null
  } catch {
    // An old JWT would be rejected before the server can check the session cookie.
    state.jwt = null
    console.warn('Legacy API JWT exchange failed; continuing with session-cookie authorization.')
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
      state.lastStateVersion = 0
      setBadge(elements.connectionStatus, 'Joining booth', 'warning')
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
      // An established peer can survive the grace period. A pending start needs
      // a ticket from the socket that still owns this seat.
      if (state.ingestStarting) closeRelayPeer()
      render()
      if (state.stopReconnecting) return
      const finalMessage = finalCloseMessage(event.code)
      if (finalMessage) {
        state.stopReconnecting = true
        muteBoothMic()
        micWatcher?.stop()
        micWatcher = null
        state.micStream?.getAudioTracks().forEach((track) => track.stop())
        state.micStream = null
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
 * WHIP can outlive the booth socket, so the server retains live flags during
 * reconnect grace. A reload can reclaim those flags on its first join too.
 * Correct them before requesting a replacement ticket.
 */
function reconcileIngestAfterJoin() {
  if (state.relayingOut) return
  if (!state.ingestConnected) {
    const self = state.participants.find((p) => p.participant_id === state.participantId)
    if (canPublish() && (self?.ingest_connected || self?.mic_active)) {
      wsSend({ type: 'booth:update-state', mic_active: false, ingest_connected: false })
    }
    return
  }
  if (state.activeInterpreterId === state.participantId && state.broadcastUnlocked) {
    // The media connection may have failed while the booth socket was down.
    if (state.peerConnection) handleRelayConnectionChange(state.peerConnection)
    if (!state.ingestConnected) return
    wsSend({ type: 'booth:update-state', mic_active: currentMicActive(), ingest_connected: true })
    // A restarted server has lost the caption worker too. Starting a running one changes nothing.
    startTranscription()
  } else {
    stopLiveIngest().catch((error) => console.warn('Could not finish stopping previous booth audio:', error))
  }
}

function handleServerMessage(data) {
  const type = data.type
  if (type === 'booth:joined') {
    reconnectBackoff.reset()
    setBadge(elements.connectionStatus, 'Connected', 'success')
    state.participantId = data.participant_id
    state.joined = true
    // Re-sync to Mission Control's current broadcast state. If a coordinator
    // already has the booth live (On), the active interpreter resumes
    // publishing; if it is Off, we stay off. Going live is driven by broadcast
    // being unlocked from Mission Control — never by the act of joining itself,
    // because a booth defaults to locked (Off) until a coordinator turns it on.
    applyBoothState(data.state)
    reconcileIngestAfterJoin()
    if (!state.monitoringStarted) {
      state.monitoringStarted = true
      joinMonitoringFeed()
    }
    render()
    if (relayRecovery === 'spent' && !state.ingestConnected) showError(RELAY_LOST, 'relay')
    else showError('')
  } else if (type === 'booth:publish-ticket') {
    settlePublishTicket(data)
  } else if (type === 'booth:state') {
    applyBoothState(data.state)
    render()
  } else if (type === 'booth:chat') {
    state.chatMessages.push(data.message)
    renderChat()
  } else if (type === 'booth:error') {
    if (!state.joined && data.request_type === 'booth:join') setBadge(elements.connectionStatus, 'Booth join failed', 'danger')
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

  if (elements.coordinatorNoticeDismiss) {
    elements.coordinatorNoticeDismiss.addEventListener('click', () => {
      if (state.coordinatorNotice?.notice_id) {
        state.dismissedNoticeId = state.coordinatorNotice.notice_id
        renderCoordinatorNotice()
      }
    })
  }

  if (elements.signalCoordinatorBtn) {
    elements.signalCoordinatorBtn.addEventListener('click', () => {
      if (!state.joined || !state.participantId) return
      state.signalPanelOpen = !state.signalPanelOpen
      renderSignalControls()
    })
  }

  if (elements.signalPanelClose) {
    elements.signalPanelClose.addEventListener('click', () => {
      state.signalPanelOpen = false
      renderSignalControls()
    })
  }

  if (elements.signalCoordinatorPanel) {
    elements.signalCoordinatorPanel.querySelectorAll('[data-alert-reason]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (!state.joined || !state.participantId) return
        const reason = btn.getAttribute('data-alert-reason')
        if (!reason) return
        const note = elements.signalNoteInput ? elements.signalNoteInput.value.trim() : ''
        if (wsSend({ type: 'booth:raise-alert', reason, note })) {
          if (elements.signalNoteInput) elements.signalNoteInput.value = ''
          state.signalPanelOpen = false
          renderSignalControls()
        }
      })
    })
  }

  if (elements.boothAlertClear) {
    elements.boothAlertClear.addEventListener('click', () => {
      if (!state.joined || !state.participantId || !state.activeAlert) return
      wsSend({ type: 'booth:clear-alert', alert_id: state.activeAlert.alert_id })
    })
  }

  document.addEventListener('keydown', (event) => {
    if (event.code !== 'Space') return
    const activeEl = document.activeElement
    const tag = activeEl?.tagName?.toLowerCase()
    if (
      tag === 'input' ||
      tag === 'textarea' ||
      tag === 'select' ||
      tag === 'button' ||
      tag === 'a' ||
      activeEl?.isContentEditable ||
      activeEl?.closest('#signal-coordinator-panel')
    ) {
      return
    }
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
    if (state.ws || state.stopReconnecting) return
    clearTimeout(state.reconnectTimer)
    state.reconnectTimer = null
    scheduleReconnect(0)
  })

  window.addEventListener('beforeunload', () => {
    state.stopReconnecting = true
    closeRelayPeer()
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
  if (typeof payload.state_version === 'number') {
    if (payload.state_version < state.lastStateVersion) return
    state.lastStateVersion = payload.state_version
  }
  const previousActiveInterpreterId = state.activeInterpreterId
  const previousHandoff = state.handoffState
  const wasUnlocked = state.broadcastUnlocked

  state.participants = payload.participants || []
  state.activeInterpreterId = payload.active_interpreter_id || null
  state.chatMessages = payload.chat_messages || []
  state.handoffState = payload.handoff_state || 'idle'
  state.handoffInitiatorId = payload.handoff_initiator_id || null
  state.broadcastUnlocked = payload.broadcast_unlocked || false
  state.activeAlert = payload.active_alert || null
  state.coordinatorNotice = payload.coordinator_notice || null
  if (!state.coordinatorNotice) {
    state.dismissedNoticeId = null
  }

  // Allow one automatic replacement per turn or new handoff. Repeated state
  // messages after a failure must never trigger a fresh microphone request.
  const eligible = state.broadcastUnlocked && state.activeInterpreterId === state.participantId
  const hasRelay = state.ingestConnected || state.ingestStarting
  if (!eligible) {
    relayRecovery = 'available'
    whipAttempts = 0
    // A ticket refusal can precede Stop or reassignment. Leave a later local
    // test alone on repeated updates while the booth remains locked.
    if (hasRelay || wasUnlocked || state.activeInterpreterId !== state.participantId) muteBoothMic()
    if (relayErrorVisible) showError('')
  } else if (state.ingestConnected && previousHandoff === 'idle' && state.handoffState !== 'idle') {
    relayRecovery = 'available'
  }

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

  // Stop a pending handshake as well as an established peer, even if we missed
  // the transition that locked the booth or moved the mic to someone else.
  if (!eligible && hasRelay) {
    state.relayingOut = true
    stopLiveIngest().catch((error) => console.warn('Could not stop booth audio:', error)).finally(() => {
      state.relayingOut = false
      // A new Go Live may have arrived while the previous session was stopping.
      if (!skipAutoStart) startIngestIfReady()
    })
  }

  if (!skipAutoStart) startIngestIfReady()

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

function muteBoothMic() {
  micStreamRequest = null
  state.micMuted = true
  state.micStream?.getAudioTracks().forEach((track) => { track.enabled = false })
}

function ensureMicStream() {
  if (state.micStream) return Promise.resolve(state.micStream)
  if (micStreamRequest) return micStreamRequest
  if (micTestStream) stopMicTest()
  const deviceId = state.micDeviceId
  const request = navigator.mediaDevices.getUserMedia({
    audio: {
      deviceId: deviceId ? { exact: deviceId } : undefined,
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    },
  }).then((stream) => {
    // Permission prompts cannot be cancelled. Only the current request may
    // install a stream or replace the meter of a newer turn or local test.
    if (micStreamRequest !== request) {
      stream.getAudioTracks().forEach((track) => {
        track.enabled = false
        track.stop()
      })
      return null
    }
    state.micStream = stream
    watchMicDevice(stream)
    startMicMeter(stream)
    return stream
  }).finally(() => {
    if (micStreamRequest === request) micStreamRequest = null
  })
  micStreamRequest = request
  return request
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
  if (state.stopReconnecting || !state.participantId || state.activeInterpreterId !== state.participantId) return
  // Flip state and update UI immediately for instant visual feedback.
  state.micMuted = !state.micMuted
  state.micMutedByUser = state.micMuted
  renderMicControls()
  // Then acquire the mic stream if not yet open (may take a moment).
  const stream = state.micStream || await ensureMicStream()
  if (!stream || stream !== state.micStream) return
  stream.getAudioTracks().forEach((track) => {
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
let pendingPublishTicket = null

/** Ask the server for a single-use WHIP ticket; resolves with the ticket string. */
function requestPublishTicket() {
  return new Promise((resolve, reject) => {
    if (pendingPublishTicket) {
      clearTimeout(pendingPublishTicket.timer)
      pendingPublishTicket.reject(new Error('Publish ticket request superseded'))
    }
    const timer = window.setTimeout(() => {
      pendingPublishTicket = null
      reject(new Error('Timed out waiting for a publish ticket'))
    }, PUBLISH_TICKET_TIMEOUT_MS)
    pendingPublishTicket = { resolve, reject, timer }
    if (!wsSend({ type: 'booth:request-publish-ticket' })) {
      clearTimeout(timer)
      pendingPublishTicket = null
      reject(new Error('Not connected to server'))
    }
  })
}

/** Resolve or reject the pending ticket request from a `booth:publish-ticket` reply. */
function settlePublishTicket(data) {
  if (!pendingPublishTicket) return
  const { resolve, reject, timer } = pendingPublishTicket
  pendingPublishTicket = null
  clearTimeout(timer)
  if (data.ticket) resolve(data.ticket)
  else reject(new Error(data.error || 'Publish ticket refused'))
}

function canPublish() {
  return state.joined && state.wsConnected && state.ws?.readyState === WebSocket.OPEN &&
    !state.stopReconnecting && !state.relayingOut && state.broadcastUnlocked &&
    state.participantId && state.activeInterpreterId === state.participantId
}

// Stop, a new assignment or a socket replacement can invalidate a pending offer.
function isCurrentRelay(pc) {
  return state.peerConnection === pc && canPublish()
}

function releaseWhipResource(url) {
  if (url) fetch(url, { method: 'DELETE' }).catch((error) => console.warn('WHIP release failed:', error))
}

class WhipError extends Error {
  constructor(status, detail) {
    super(`WHIP error ${status}: ${detail}`)
    this.status = status
  }
}

/** POST the local SDP offer to MediaMTX with a fresh publish ticket and apply the answer.
 * @throws {Error} If the ticket, WHIP offer or answer is refused.
 */
async function doWhipIngest(peerConnection) {
  const whipUrl = `${state.whipBase}/${encodeURIComponent(state.channelId)}/whip`
  const ticket = await requestPublishTicket()
  if (!isCurrentRelay(peerConnection)) return
  whipAttempts++
  const response = await fetch(whipUrl, {
    method: 'POST',
    headers: { 'Content-Type': 'application/sdp', Authorization: `Bearer ${ticket}` },
    body: peerConnection.localDescription.sdp,
  })
  if (!response.ok) {
    const detail = await response.text().catch(() => response.statusText)
    throw new WhipError(response.status, detail)
  }
  const location = response.headers.get('Location')
  const resource = location ? new URL(location, whipUrl).href : null
  if (!isCurrentRelay(peerConnection)) {
    releaseWhipResource(resource)
    return
  }
  state.whipResourceUrl = resource
  const answerSdp = await response.text()
  if (!isCurrentRelay(peerConnection)) return
  await peerConnection.setRemoteDescription({ type: 'answer', sdp: answerSdp })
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

const DISCONNECT_GRACE_MS = 4000
let relayStartTimer = null
let disconnectTimer = null
// An interrupted replacement stays pending until an authorized socket rejoins.
let relayRecovery = 'available' // available | pending | spent
// Count POSTs across socket interruptions until this start succeeds or the turn ends.
let whipAttempts = 0
let relayErrorVisible = false
const RELAY_LOST = 'Audio connection lost. Reload the page to try again.'

function closeRelayPeer() {
  clearTimeout(relayStartTimer)
  clearTimeout(disconnectTimer)
  const pc = state.peerConnection
  micStreamRequest = null
  state.peerConnection = null
  state.ingestConnected = false
  state.ingestStarting = false
  pc?.close()
  releaseWhipResource(state.whipResourceUrl)
  state.whipResourceUrl = null
  if (pendingPublishTicket) settlePublishTicket({ error: 'Relay stopped' })
  renderLiveBadge()
}

async function stopLiveIngest() {
  closeRelayPeer()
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

function startIngestIfReady() {
  if (!canPublish() || state.ingestConnected || state.ingestStarting || relayRecovery === 'spent') return
  if (relayRecovery === 'available' && state.micMuted && !state.micMutedByUser) {
    state.micMuted = false
    state.micStream?.getAudioTracks().forEach((track) => { track.enabled = true })
    renderMicControls()
  }
  attemptRelayStart(0)
}

// A handoff kick can land after Mission Control has already selected us again.
// There may be no further booth message to tell us the old peer is gone.
function handleRelayConnectionChange(pc) {
  if (state.peerConnection !== pc || !state.ingestConnected) return
  clearTimeout(disconnectTimer)
  if (pc.connectionState === 'connected') {
    setBadge(elements.ingestStatus, 'Ingest connected', 'success')
  } else if (pc.connectionState === 'disconnected') {
    // Brief ICE interruptions can recover without replacing a live session.
    disconnectTimer = window.setTimeout(() => {
      if (pc.connectionState === 'disconnected') recoverRelay(pc)
    }, DISCONNECT_GRACE_MS)
  } else if (pc.connectionState === 'failed' || pc.connectionState === 'closed') {
    recoverRelay(pc)
  }
}

function recoverRelay(pc) {
  // A dead peer is no longer live even while the socket is reconnecting.
  // Starting its replacement still requires an authorized booth:joined.
  if (state.peerConnection !== pc) return
  closeRelayPeer()
  const authorized = canPublish()
  if (authorized) wsSend({ type: 'booth:update-state', mic_active: false, ingest_connected: false })
  if (relayRecovery === 'spent') {
    if (authorized) showError(RELAY_LOST, 'relay')
    renderMicControls()
    return
  }
  relayRecovery = 'pending'
  setBadge(elements.ingestStatus, 'Ingest reconnecting', 'warning')
  startIngestIfReady()
}

// Retry intervals for WHIP on relay handoff (ms from previous attempt).
const _RELAY_RETRY_INTERVAL_MS = 200
const _RELAY_MAX_ATTEMPTS = 8

function attemptRelayStart(delayMs) {
  if (whipAttempts >= _RELAY_MAX_ATTEMPTS) {
    relayRecovery = 'spent'
    showError(RELAY_LOST, 'relay')
    renderMicControls()
    return
  }
  state.ingestStarting = true
  relayStartTimer = window.setTimeout(async () => {
    if (!canPublish() || state.ingestConnected) { state.ingestStarting = false; return }
    let pc = null
    try {
      pc = new RTCPeerConnection({ iceServers: [] })
      state.peerConnection = pc
      if (relayRecovery === 'pending') {
        // Reuse the current track exactly as muted by the user. Never open a
        // microphone as a side effect of a network failure.
        if (!state.micStream?.getAudioTracks().some((track) => track.readyState === 'live')) {
          throw new Error('Microphone is no longer available')
        }
      } else {
        await ensureMicStream()
        if (!isCurrentRelay(pc)) return
        state.micStream.getAudioTracks().forEach((track) => { track.enabled = !state.micMuted })
      }
      state.micStream.getAudioTracks().forEach((track) => pc.addTrack(track, state.micStream))
      const offer = await pc.createOffer({ offerToReceiveAudio: false, offerToReceiveVideo: false })
      await pc.setLocalDescription(offer)
      await waitForIceGathering(pc)
      if (!isCurrentRelay(pc)) return
      if (!state.whipBase) throw new Error('MEDIAMTX_WHIP_BASE is not configured')
      await doWhipIngest(pc)
      if (!isCurrentRelay(pc)) return
      whipAttempts = 0
      if (relayRecovery === 'pending') relayRecovery = 'spent'
      state.ingestConnected = true
      state.ingestStarting = false
      pc.addEventListener('connectionstatechange', () => handleRelayConnectionChange(pc))
      handleRelayConnectionChange(pc)
      if (!isCurrentRelay(pc)) return
      wsSend({ type: 'booth:update-state', mic_active: currentMicActive(), ingest_connected: true })
      // As on rejoin, reporting live audio must not wait for the caption worker.
      if (portal.dataset.eventSlug && portal.dataset.languageCode) startTranscription()
      renderLiveBadge()
      if (relayErrorVisible) showError('')
    } catch (error) {
      if (state.peerConnection !== pc) return
      closeRelayPeer()
      if (!canPublish()) return
      if (error instanceof WhipError && error.status === 409) {
        attemptRelayStart(_RELAY_RETRY_INTERVAL_MS)
        return
      }
      const recovering = relayRecovery === 'pending'
      relayRecovery = 'spent'
      if (recovering) {
        console.warn('Booth audio recovery failed:', error.message)
        showError(RELAY_LOST, 'relay')
      } else {
        const retry = state.micStream ? 'Reload the page to try again.' : 'Allow microphone access, then reload the page.'
        showError(`Could not start relay (${error.message}). ${retry}`, 'relay')
      }
    }
    renderMicControls()
  }, delayMs)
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
  renderCoordinatorNotice()
  renderSignalControls()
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
  if (elements.signalCoordinatorBtn) elements.signalCoordinatorBtn.style.display = canGo ? '' : 'none'
}

function renderParticipants() {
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
  setBadge(
    elements.ingestStatus,
    state.ingestConnected ? 'Ingest connected' : 'Ingest disconnected',
    state.ingestConnected ? 'success' : 'warning',
  )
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
  elements.micDeviceSelect.disabled = state.ingestConnected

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

/** Show or hide the live coordinator notice banner (#1523). */
function renderCoordinatorNotice() {
  const banner = elements.coordinatorNoticeBanner
  if (!banner) return
  const notice = state.coordinatorNotice
  const visible = Boolean(notice && notice.body && notice.notice_id !== state.dismissedNoticeId)
  banner.classList.toggle('hidden', !visible)
  if (!visible) return
  const sentTime = formatTime(notice.sent_at)
  const sender = notice.sender_name || 'Coordinator'
  setTextIfChanged(elements.coordinatorNoticeMeta, sentTime ? `from ${sender} · ${sentTime}` : `from ${sender}`)
  setTextIfChanged(elements.coordinatorNoticeBody, notice.body)
}

/** Render the Signal Coordinator button, preset picker, and active alert status (#1523). */
function renderSignalControls() {
  const btn = elements.signalCoordinatorBtn
  const panel = elements.signalCoordinatorPanel
  const bar = elements.boothAlertBar
  const currentParticipant = state.participants.find((p) => p.participant_id === state.participantId)
  const canSignal = Boolean(
    state.wsConnected &&
    state.joined &&
    state.participantId &&
    (currentParticipant ? currentParticipant.can_go_live : portal.dataset.canGoLive === 'true'),
  )
  const alert = state.activeAlert

  if (btn) {
    btn.disabled = !canSignal
    btn.setAttribute('aria-expanded', String(Boolean(canSignal && state.signalPanelOpen)))
    btn.classList.toggle('is-alert-active', Boolean(alert && !alert.acknowledged_by))
    btn.classList.toggle('is-alert-acked', Boolean(alert && alert.acknowledged_by))
    const label = alert ? (alert.acknowledged_by ? 'ALERT ACKED' : 'ALERT SENT') : 'SIGNAL COORDINATOR'
    setTextIfChanged(elements.signalCoordinatorLabel, label)
  }

  if (panel) {
    panel.classList.toggle('hidden', !canSignal || !state.signalPanelOpen)
  }

  if (bar) {
    bar.classList.toggle('hidden', !alert)
    if (alert) {
      const acked = Boolean(alert.acknowledged_by)
      bar.classList.toggle('is-acknowledged', acked)
      const statusText = acked
        ? `Acknowledged by ${alert.acknowledged_by}:`
        : 'Coordinator alerted:'
      const detailParts = [alert.reason_label || alert.reason]
      if (alert.note) detailParts.push(`— ${alert.note}`)
      const raisedTime = formatTime(alert.raised_at)
      if (alert.raised_by_name) {
        detailParts.push(raisedTime ? `(${alert.raised_by_name} · ${raisedTime})` : `(${alert.raised_by_name})`)
      }
      setTextIfChanged(elements.boothAlertStatus, statusText)
      setTextIfChanged(elements.boothAlertDetail, ` ${detailParts.join(' ')}`)
      if (elements.boothAlertClear) {
        const canClearAlert = Boolean(
          canSignal && (currentParticipant?.can_set_active || alert.raised_by_id === state.participantId),
        )
        elements.boothAlertClear.hidden = !canClearAlert
        elements.boothAlertClear.disabled = !canClearAlert
      }
    }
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

function showError(message, source) {
  relayErrorVisible = source === 'relay'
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
