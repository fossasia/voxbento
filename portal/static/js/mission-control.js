/**
 * Mission Control — live booth matrix for one event
 *
 * Connects to each booth's WebSocket as a silent observer (no booth:join).
 * Coordinators, event owners and Admins can:
 *   - See every booth of the rooms they run, grouped by room
 *   - See who is in each booth, who is live and who is speaking
 *   - Choose who is live, without joining the booth (#1338)
 *   - Listen in through a per-booth volume slider (WHEP)
 *   - Turn a booth's broadcast on or off
 *   - Start and stop the floor captions of each room
 *   - Browse room reports and generate notes for a session
 *   - Open a booth themselves
 *
 * The page passes its data in data-config on #mission-control (no inline script).
 */

import { createBackoff, finalCloseMessage } from './booth-reconnect.js';
import { confirmChange } from './confirm-dialog.js';
import { TRANSLATION_STATES, translationSummary } from './translation-health.js';

const root = document.getElementById('mission-control');
const config = JSON.parse(root?.dataset.config || '{}');
const roomsContainer = document.getElementById('rooms-container');

// What a coordinator can do about a close that retrying won't fix.
const MC_CLOSE_MESSAGES = new Map([
  [4001, 'Your session has expired. Reload the page to sign in again.'],
  [4003, 'You no longer have access to this booth.'],
]);

const HANDOFF_LABELS = {
  offered: 'Handover offered',
  requested: 'Handover requested',
};

/**
 * @typedef {object} BoothEntry
 * @property {object} state
 * @property {WebSocket|null} ws
 * @property {object|null} whep
 * @property {HTMLAudioElement|null} audioElement
 * @property {number} currentVolume
 * @property {string} pendingFocusId
 * @property {{next: () => number, reset: () => void}} backoff
 * @property {string} closedMessage  Why the socket stopped for good; empty while it may reconnect.
 * @property {string} switchingTo  Participant ID we asked to make live; empty when no request is pending.
 */

/** @type {Map<string, BoothEntry>} */
const boothMap = new Map();

/**
 * Notice IDs returned by the server for authorized booths in a room that are not
 * in `boothMap` (e.g. added after Mission Control loaded), so guarded room clears
 * still include them without falling back to an unconditional clear.
 * @type {Map<number, Map<string, string>>}
 */
const roomOffGridNoticeIds = new Map();

/** @type {{ mode: 'room' | 'booth', roomId?: number, boothId?: string, label: string, noticeId?: string | null, noticeIds?: Map<string, string> } | null} */
let noticeTarget = null;
const NOTICE_MAX_LENGTH = 240;

const noticeDialog = document.getElementById('mc-notice-dialog');
const noticeForm = document.getElementById('mc-notice-form');
const noticeTitle = document.getElementById('mc-notice-title');
const noticeTargetDesc = document.getElementById('mc-notice-target-desc');
const noticeInput = document.getElementById('mc-notice-input');
const noticeCount = document.getElementById('mc-notice-count');
const noticeClearBtn = document.getElementById('mc-notice-clear-btn');
const noticeCancelBtn = document.getElementById('mc-notice-cancel-btn');
const noticeSendBtn = document.getElementById('mc-notice-send-btn');
let noticeRequestInFlight = false;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function init() {
  const rooms = config.rooms || [];
  const booths = config.booths || [];
  roomsContainer.innerHTML = '';

  if (rooms.length === 0 && booths.length === 0) {
    const empty = el('div', 'mc-empty-state');
    empty.append(
      el('p', 'mc-empty-title', 'No rooms or booths yet'),
      el('p', '', "Once the event's owners add rooms and booths, they appear here."),
    );
    roomsContainer.appendChild(empty);
    return;
  }

  // Rooms in the order the server sent them; a booth whose room is unknown still gets a section.
  const roomOrder = rooms.map((room) => room.id);
  booths.forEach((b) => {
    if (!roomOrder.includes(b.room_id)) {
      roomOrder.push(b.room_id);
      rooms.push({ id: b.room_id, name: b.room_name || `Room ${b.room_id}`, floor_captions: false });
    }
  });

  rooms.forEach((room) => {
    const section = el('section', 'mc-room');
    section.setAttribute('aria-labelledby', `mc-room-title-${room.id}`);

    const head = el('div', 'mc-room-head');
    const titleWrap = el('div', 'mc-room-title-wrap');
    const title = el('h2', 'mc-room-title', room.name);
    title.id = `mc-room-title-${room.id}`;
    const alertBadge = el('span', 'mc-pill is-problem mc-room-alerts', '');
    alertBadge.id = `mc-room-alerts-${room.id}`;
    alertBadge.hidden = true;
    alertBadge.setAttribute('role', 'status');
    titleWrap.append(title, alertBadge);
    head.appendChild(titleWrap);

    const roomTools = el('div', 'mc-room-tools');
    roomTools.appendChild(renderFloorCaptions(room));
    if (room.translation) roomTools.appendChild(renderTranslationHealth(room));
    if (booths.some((b) => b.room_id === room.id)) {
      const announceBtn = el('button', 'btn btn-sm btn-outline mc-room-announce-btn', 'Announce to room');
      announceBtn.type = 'button';
      announceBtn.id = `mc-room-announce-${room.id}`;
      announceBtn.addEventListener('click', () => openRoomNoticeDialog(room));
      roomTools.appendChild(announceBtn);
    }
    head.appendChild(roomTools);
    section.appendChild(head);
    if (room.reports) section.appendChild(renderReports(room.reports));

    const grid = el('div', 'mc-grid');
    grid.id = `booth-grid-${room.id}`;
    if (!booths.some((b) => b.room_id === room.id)) {
      grid.appendChild(el('p', 'mc-muted', 'No booths in this room yet.'));
    }
    section.appendChild(grid);
    roomsContainer.appendChild(section);
  });

  booths.forEach((b) => {
    boothMap.set(b.booth_id, {
      state: b,
      ws: null,
      whep: null,
      audioElement: null,
      currentVolume: 0,
      pendingFocusId: '',
      backoff: createBackoff(),
      closedMessage: '',
      switchingTo: '',
      switchTimer: null,
      confirming: false,
      // Make live waits for a state the server sent on this connection.
      fresh: false,
      lastStateVersion: Number(b.state_version) || 0,
      wsGeneration: 0,
    });
    renderCard(b.booth_id);
    connectWs(b.booth_id);
  });

  bindNoticeDialog();
}

// ---------------------------------------------------------------------------
// Floor captions (one per room) — uses the coordinator floor-transcription API
// ---------------------------------------------------------------------------

const CAPTION_STATES = {
  stopped: ['Off', 'is-off'],
  starting: ['Starting…', 'is-busy'],
  joined: ['Joining audio…', 'is-busy'],
  receiving: ['On', 'is-on'],
  reconnecting: ['Reconnecting…', 'is-busy'],
  degraded: ['Needs attention', 'is-problem'],
};

function renderReports(reports) {
  const panel = document.createElement('iframe');
  panel.title = 'Meeting reports';
  panel.loading = 'lazy';
  panel.className = 'room-reports-frame';
  panel.src = reports.url + '?panel=1';
  return panel;
}

function renderFloorCaptions(room) {
  const box = el('div', 'mc-captions');
  if (!room.floor_captions) {
    box.appendChild(el('span', 'mc-muted', 'Floor captions are off for this room.'));
    return box;
  }
  const label = el('span', 'mc-captions-label', 'Floor captions');
  const status = el('span', 'mc-pill', 'Checking…');
  box.append(label, status);

  if (room.floor_source === 'program_ingest') {
    status.textContent = 'From the program feed';
    status.title = 'Captions start automatically when the program feed sends audio.';
    return box;
  }

  const start = el('button', 'btn btn-sm btn-outline', 'Start');
  start.type = 'button';
  start.id = `mc-captions-start-${room.id}`;
  const stop = el('button', 'btn btn-sm btn-outline', 'Stop');
  stop.type = 'button';
  stop.id = `mc-captions-stop-${room.id}`;
  const reason = el('span', 'mc-captions-reason');
  box.append(start, stop, reason);

  async function refresh() {
    try {
      const res = await fetch(`/api/rooms/${room.id}/floor-transcription/status`);
      if (!res.ok) throw new Error(String(res.status));
      const data = await res.json();
      const [text, tone] = CAPTION_STATES[data.state] || [String(data.state || 'Unknown').replace(/_/g, ' '), 'is-busy'];
      status.textContent = text;
      status.className = `mc-pill ${tone}`;
      reason.textContent = data.reason || '';
      start.hidden = data.enabled;
      stop.hidden = !data.enabled;
    } catch (err) {
      status.textContent = 'Unavailable';
      status.className = 'mc-pill is-problem';
      console.debug('Floor caption status failed', err);
    }
  }

  async function send(action) {
    start.disabled = true;
    stop.disabled = true;
    try {
      const res = await fetch(`/api/rooms/${room.id}/floor-transcription/${action}`, {
        method: 'POST',
        headers: { 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || '' },
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        showToast(body.detail || `Couldn't ${action} the floor captions.`, 'error');
      }
    } catch (err) {
      showToast(`Couldn't ${action} the floor captions.`, 'error');
      console.debug('Floor caption request failed', err);
    } finally {
      start.disabled = false;
      stop.disabled = false;
      refresh();
    }
  }

  start.addEventListener('click', () => send('start'));
  stop.addEventListener('click', () => send('stop'));
  refresh();
  setInterval(refresh, 15000);
  return box;
}

function renderTranslationHealth(room) {
  const box = el('div', 'mc-captions');
  const label = el('span', 'mc-captions-label', 'Translation');
  const status = el('span', 'mc-pill', 'Checking…');
  status.id = `mc-translation-${room.id}`;
  const reason = el('span', 'mc-captions-reason');
  box.append(label, status, reason);
  let checking = false;

  async function refresh() {
    if (checking) return;
    checking = true;
    try {
      const res = await fetch(`/api/rooms/${room.id}/translation-health`);
      if (!res.ok) throw new Error(String(res.status));
      const data = await res.json();
      const [text, tone] = TRANSLATION_STATES[data.state] || ['Unknown', 'is-busy'];
      status.textContent = text;
      status.className = `mc-pill ${tone}`;
      reason.textContent = translationSummary(data);
    } catch (err) {
      status.textContent = 'Unavailable';
      status.className = 'mc-pill is-problem';
      reason.textContent = '';
      console.debug('Translation health failed', err);
    } finally {
      checking = false;
    }
  }

  refresh();
  setInterval(refresh, 15000);
  return box;
}

// ---------------------------------------------------------------------------
// WebSocket — silent observer mode (no booth:join participant registration)
// ---------------------------------------------------------------------------

function applyBoothState(boothId, nextState, { fromWs = false } = {}) {
  const entry = boothMap.get(boothId);
  if (!entry || !nextState) return false;
  const incomingVersion = nextState.state_version;
  if (
    typeof incomingVersion === 'number' &&
    typeof entry.lastStateVersion === 'number' &&
    incomingVersion < entry.lastStateVersion
  ) {
    return false;
  }
  if (typeof incomingVersion === 'number') {
    entry.lastStateVersion = incomingVersion;
  }
  entry.state = { ...nextState, room_name: nextState.room_name ?? entry.state.room_name };
  if (fromWs) {
    entry.fresh = true;
    clearSwitching(entry);
  }
  renderCard(boothId);
  return true;
}

function connectWs(boothId) {
  const entry = boothMap.get(boothId);
  if (!entry) return;

  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const wsUrl = `${proto}//${window.location.host}/ws/booth/${boothId}`;
  const ws = new WebSocket(wsUrl);
  entry.ws = ws;

  ws.onopen = () => {
    entry.backoff.reset();
    entry.wsGeneration = (entry.wsGeneration || 0) + 1;
    entry.lastStateVersion = 0;
    // Who is live may have changed while this socket was down.
    ws.send(JSON.stringify({ type: 'booth:get-state' }));
    renderCard(boothId);
  };

  ws.onmessage = (e) => {
    let data;
    try { data = JSON.parse(e.data); } catch { return; }

    if (data.type === 'booth:state') {
      applyBoothState(boothId, data.state, { fromWs: true });
    } else if (data.type === 'booth:error') {
      showToast(data.message || 'The booth refused that change.', 'error');
      if (entry.switchingTo) {
        clearSwitching(entry);
        renderCard(boothId);
      }
    }
    // Silently ignore booth:joined — we do not join as a participant.
  };

  ws.onclose = (e) => {
    entry.ws = null;
    entry.fresh = false;
    clearSwitching(entry);
    if (finalCloseMessage(e.code)) {
      // Retrying a refused session would only be refused again, every few seconds.
      entry.closedMessage = MC_CLOSE_MESSAGES.get(e.code) || finalCloseMessage(e.code);
      renderCard(boothId);
      return;
    }
    renderCard(boothId);
    // Jittered back-off, so every card does not reconnect at once after a portal restart.
    setTimeout(() => connectWs(boothId), entry.backoff.next());
  };

  ws.onerror = () => ws.close();
}

// ---------------------------------------------------------------------------
// Choose who is live — booth:set-active as an observer (#1338)
// ---------------------------------------------------------------------------

// How long Make live waits for the booth to answer before freeing the buttons.
const SWITCH_TIMEOUT_MS = 10000;

function clearSwitching(entry) {
  entry.switchingTo = '';
  if (entry.switchTimer) clearTimeout(entry.switchTimer);
  entry.switchTimer = null;
}

async function makeLive(boothId, targetId) {
  const entry = boothMap.get(boothId);
  if (!entry || entry.switchingTo || entry.confirming || !entry.fresh) return;
  // What the coordinator saw when they clicked. If someone else changes who is
  // live while the dialog is open, the server refuses instead of overriding them.
  const seen = entry.state;
  const expectedActiveId = seen.active_interpreter_id || null;
  const participants = seen.participants || [];
  const target = participants.find((p) => p.participant_id === targetId);
  const current = participants.find((p) => p.participant_id === expectedActiveId);
  if (!target) return;

  if (current && (current.mic_active || current.ingest_connected || seen.ingest_status === 'connected')) {
    // One dialog at a time: a second click must not reopen the one already open.
    entry.confirming = true;
    let ok = false;
    try {
      ok = await confirmChange(
        `${current.display_name} is on air in ${seen.language}. Make ${target.display_name} live instead? `
        + `${current.display_name} goes off air straight away.`,
      );
    } finally {
      entry.confirming = false;
    }
    if (!ok) return;
  }

  if (!entry.ws || entry.ws.readyState !== WebSocket.OPEN) {
    showToast("Can't reach this booth right now. Try again in a moment.", 'error');
    return;
  }
  entry.switchingTo = targetId;
  // If no answer comes back, free the buttons and ask the booth for its state.
  entry.switchTimer = setTimeout(() => {
    entry.switchTimer = null;
    if (entry.switchingTo !== targetId) return;
    entry.switchingTo = '';
    if (entry.ws && entry.ws.readyState === WebSocket.OPEN) {
      entry.ws.send(JSON.stringify({ type: 'booth:get-state' }));
    }
    renderCard(boothId);
  }, SWITCH_TIMEOUT_MS);
  entry.ws.send(JSON.stringify({
    type: 'booth:set-active',
    target_id: targetId,
    expected_active_id: expectedActiveId,
  }));
  renderCard(boothId);
}

// ---------------------------------------------------------------------------
// Go Live / Stop — broadcast-unlock toggle without joining as participant
// ---------------------------------------------------------------------------

function setBroadcastLive(boothId, goLive) {
  const entry = boothMap.get(boothId);
  if (!entry || !entry.ws || entry.ws.readyState !== WebSocket.OPEN) {
    showToast("Can't reach this booth right now. Try again in a moment.", 'error');
    return;
  }
  entry.ws.send(JSON.stringify({
    type: 'booth:set-broadcast-unlocked',
    unlocked: goLive,
  }));
}

// ---------------------------------------------------------------------------
// Live operational signals — alerts & coordinator notices (#1523)
// ---------------------------------------------------------------------------

function sendBoothSignal(boothId, payload) {
  const entry = boothMap.get(boothId);
  if (!entry || !entry.ws || entry.ws.readyState !== WebSocket.OPEN) {
    showToast("Can't reach this booth right now. Try again in a moment.", 'error');
    return false;
  }
  try {
    entry.ws.send(JSON.stringify(payload));
  } catch (err) {
    console.warn('Could not send booth signal', boothId, err);
    showToast("Can't reach this booth right now. Try again in a moment.", 'error');
    return false;
  }
  return true;
}

function setNoticeDialogBusy(busy) {
  noticeRequestInFlight = busy;
  if (noticeSendBtn) noticeSendBtn.disabled = busy;
  if (noticeClearBtn) noticeClearBtn.disabled = busy;
}

function syncOffGridRoomNoticeIds(roomId, data, { clearedIds = null } = {}) {
  const tracked = roomOffGridNoticeIds.get(roomId) || new Map();
  if (data.notice_ids && typeof data.notice_ids === 'object') {
    Object.entries(data.notice_ids).forEach(([boothId, noticeId]) => {
      if (boothMap.has(boothId)) {
        tracked.delete(boothId);
      } else if (typeof noticeId === 'string' && noticeId) {
        tracked.set(boothId, noticeId);
      }
    });
  }
  const seenOffGridInStates = new Set();
  if (Array.isArray(data.states)) {
    data.states.forEach((state) => {
      if (!state || !state.booth_id || boothMap.has(state.booth_id)) return;
      seenOffGridInStates.add(state.booth_id);
      const activeId = state.coordinator_notice?.notice_id;
      if (typeof activeId === 'string' && activeId) {
        tracked.set(state.booth_id, activeId);
      } else {
        tracked.delete(state.booth_id);
      }
    });
  }
  if (clearedIds) {
    clearedIds.forEach((sentId, boothId) => {
      if (!boothMap.has(boothId) && !seenOffGridInStates.has(boothId) && tracked.get(boothId) === sentId) {
        tracked.delete(boothId);
      }
    });
  }
  if (tracked.size > 0) {
    roomOffGridNoticeIds.set(roomId, tracked);
  } else {
    roomOffGridNoticeIds.delete(roomId);
  }
}

async function requestRoomNotices(
  roomId,
  { method, payload, fallbackError, invalidResponseError, clearedIds = null },
) {
  const wsGenerationsBefore = new Map();
  boothMap.forEach((entry, boothId) => {
    if (entry.state.room_id === roomId) {
      wsGenerationsBefore.set(boothId, entry.wsGeneration || 0);
    }
  });
  const res = await fetch(`/api/rooms/${roomId}/notices`, {
    method,
    headers: {
      'Content-Type': 'application/json',
      'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || '',
    },
    body: JSON.stringify(payload),
  });
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    throw new Error((data && data.detail) || fallbackError);
  }
  if (!data || typeof data !== 'object') {
    throw new Error(invalidResponseError);
  }
  syncOffGridRoomNoticeIds(roomId, data, { clearedIds });
  if (Array.isArray(data.states)) {
    data.states.forEach((state) => {
      if (!state || !state.booth_id) return;
      const entry = boothMap.get(state.booth_id);
      if (!entry) return;
      const expectedGen = wsGenerationsBefore.get(state.booth_id);
      if (expectedGen !== undefined && (entry.wsGeneration || 0) !== expectedGen) {
        return;
      }
      applyBoothState(state.booth_id, state);
    });
  }
  return data;
}

function sendRoomNotice(roomId, body) {
  return requestRoomNotices(roomId, {
    method: 'POST',
    payload: { body },
    fallbackError: "Couldn't send the room notice.",
    invalidResponseError: "Couldn't read the server response for the room notice.",
  });
}

function clearRoomNotices(roomId, capturedIds) {
  return requestRoomNotices(roomId, {
    method: 'DELETE',
    payload: { notice_ids: Object.fromEntries(capturedIds.entries()) },
    fallbackError: "Couldn't clear room notices.",
    invalidResponseError: "Couldn't read the server response while clearing room notices.",
    clearedIds: capturedIds,
  });
}

function formatSignalTime(timestamp) {
  if (!timestamp) return '';
  const date = new Date(timestamp);
  return Number.isNaN(date.getTime())
    ? ''
    : date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

function updateRoomAlertBadge(roomId) {
  const badge = document.getElementById(`mc-room-alerts-${roomId}`);
  if (!badge) return;
  let unacked = 0;
  boothMap.forEach((entry) => {
    if (entry.state.room_id === roomId && entry.state.active_alert && !entry.state.active_alert.acknowledged_by) {
      unacked += 1;
    }
  });
  badge.hidden = unacked === 0;
  badge.textContent = unacked === 1 ? '1 booth alert' : `${unacked} booth alerts`;
}

function updateNoticeCount() {
  if (!noticeCount || !noticeInput) return;
  noticeCount.textContent = `${noticeInput.value.length} / ${NOTICE_MAX_LENGTH}`;
}

function openRoomNoticeDialog(room) {
  if (!noticeDialog || !noticeInput) return;
  const roomEntries = [...boothMap.values()].filter((entry) => entry.state.room_id === room.id);
  const capturedNoticeIds = new Map();
  roomEntries.forEach((entry) => {
    const id = entry.state.coordinator_notice?.notice_id;
    if (id) capturedNoticeIds.set(entry.state.booth_id, id);
  });
  const offGridIds = roomOffGridNoticeIds.get(room.id);
  if (offGridIds) {
    offGridIds.forEach((noticeId, boothId) => {
      if (!boothMap.has(boothId) && noticeId) capturedNoticeIds.set(boothId, noticeId);
    });
  }
  noticeTarget = { mode: 'room', roomId: room.id, label: room.name, noticeIds: capturedNoticeIds };
  if (noticeTitle) noticeTitle.textContent = `Announce to ${room.name}`;
  if (noticeTargetDesc) {
    noticeTargetDesc.textContent = `Display a live banner at the top of every booth in ${room.name} (${roomEntries.length} ${roomEntries.length === 1 ? 'booth' : 'booths'}).`;
  }
  if (noticeClearBtn) {
    noticeClearBtn.hidden = capturedNoticeIds.size === 0;
    noticeClearBtn.textContent = 'Clear room notices';
  }
  noticeInput.value = '';
  updateNoticeCount();
  noticeDialog.showModal();
  noticeInput.focus();
}

function openBoothNoticeDialog(boothId) {
  if (!noticeDialog || !noticeInput) return;
  const entry = boothMap.get(boothId);
  if (!entry) return;
  const label = `${entry.state.language} (${entry.state.language_code})`;
  const capturedNoticeId = entry.state.coordinator_notice?.notice_id || null;
  noticeTarget = { mode: 'booth', boothId, label, noticeId: capturedNoticeId };
  if (noticeTitle) noticeTitle.textContent = `Notice for ${label}`;
  if (noticeTargetDesc) {
    noticeTargetDesc.textContent = `Display a live banner at the top of the ${entry.state.language} booth.`;
  }
  if (noticeClearBtn) {
    noticeClearBtn.hidden = !capturedNoticeId;
    noticeClearBtn.textContent = 'Clear active notice';
  }
  noticeInput.value = entry.state.coordinator_notice?.body || '';
  updateNoticeCount();
  noticeDialog.showModal();
  noticeInput.focus();
}

function bindNoticeDialog() {
  if (!noticeDialog || !noticeForm || !noticeInput) return;

  noticeInput.addEventListener('input', updateNoticeCount);

  noticeDialog.querySelectorAll('[data-notice-preset]').forEach((btn) => {
    btn.addEventListener('click', () => {
      noticeInput.value = btn.getAttribute('data-notice-preset') || '';
      updateNoticeCount();
      noticeInput.focus();
    });
  });

  noticeCancelBtn?.addEventListener('click', () => {
    noticeDialog.close();
  });

  noticeClearBtn?.addEventListener('click', async () => {
    if (!noticeTarget || noticeRequestInFlight) return;
    if (noticeTarget.mode === 'booth' && noticeTarget.boothId) {
      if (!noticeTarget.noticeId) {
        noticeDialog.close();
        return;
      }
      if (sendBoothSignal(noticeTarget.boothId, { type: 'booth:clear-notice', notice_id: noticeTarget.noticeId })) {
        showToast(`Requested notice clear for ${noticeTarget.label}.`);
        noticeDialog.close();
      }
      return;
    }
    if (noticeTarget.mode === 'room' && noticeTarget.roomId !== undefined) {
      const target = noticeTarget;
      const capturedIds = target.noticeIds || new Map();
      if (capturedIds.size === 0) {
        noticeDialog.close();
        return;
      }
      setNoticeDialogBusy(true);
      try {
        const result = await clearRoomNotices(target.roomId, capturedIds);
        const cleared = Number(result.cleared) || 0;
        const preserved = Number(result.preserved) || 0;
        if (cleared > 0 && preserved > 0) {
          showToast(
            `Cleared ${cleared} ${cleared === 1 ? 'notice' : 'notices'} in ${target.label} (${preserved} newer ${preserved === 1 ? 'notice was' : 'notices were'} kept).`,
          );
        } else if (cleared > 0) {
          showToast(`Cleared ${cleared} ${cleared === 1 ? 'notice' : 'notices'} in ${target.label}.`);
        } else if (preserved > 0) {
          showToast(`Kept ${preserved} newer ${preserved === 1 ? 'notice' : 'notices'} in ${target.label}.`);
        } else {
          showToast(`No active notices remained in ${target.label}.`);
        }
        if (noticeTarget === target) noticeDialog.close();
      } catch (err) {
        console.warn('Could not clear room notices', target.roomId, err);
        showToast(err instanceof Error && err.message ? err.message : "Couldn't clear room notices.", 'error');
      } finally {
        setNoticeDialogBusy(false);
      }
    }
  });

  noticeForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!noticeTarget || noticeRequestInFlight) return;
    const body = noticeInput.value.trim();
    if (!body) {
      showToast('Enter a notice message first.', 'error');
      noticeInput.focus();
      return;
    }
    if (noticeTarget.mode === 'booth' && noticeTarget.boothId) {
      if (sendBoothSignal(noticeTarget.boothId, { type: 'booth:send-notice', body })) {
        showToast(`Sending notice to ${noticeTarget.label}…`);
        noticeDialog.close();
      }
      return;
    }
    if (noticeTarget.mode === 'room' && noticeTarget.roomId !== undefined) {
      const target = noticeTarget;
      setNoticeDialogBusy(true);
      try {
        const result = await sendRoomNotice(target.roomId, body);
        const updated = Number(result.updated) || 0;
        const total = Number(result.total) || 0;
        if (total === 0) {
          showToast(`No booths available in ${target.label}.`, 'error');
        } else if (updated < total) {
          showToast(`Notice sent to ${updated} of ${total} booths in ${target.label}.`);
          if (noticeTarget === target) noticeDialog.close();
        } else {
          showToast(`Notice sent to ${updated} ${updated === 1 ? 'booth' : 'booths'} in ${target.label}.`);
          if (noticeTarget === target) noticeDialog.close();
        }
      } catch (err) {
        console.warn('Could not send room notice', target.roomId, err);
        showToast(err instanceof Error && err.message ? err.message : "Couldn't send the room notice.", 'error');
      } finally {
        setNoticeDialogBusy(false);
      }
    }
  });
}

// ---------------------------------------------------------------------------
// Audio monitor — lazy WHEP start/stop
// ---------------------------------------------------------------------------

function handleVolumeChange(boothId, volume) {
  const entry = boothMap.get(boothId);
  if (!entry) return;
  const vol = parseInt(volume, 10);

  if (vol > 0 && !entry.whep) {
    // Marked as staff monitoring so the event's listening time leaves it out (#1166).
    const whepUrl = `${config.whipBase}/${entry.state.mediamtx_path}/whep?monitor=1`;
    const whep = window.createWhepClient();
    whep.start({ whepUrl, audioEl: entry.audioElement });
    entry.whep = whep;
  } else if (vol === 0 && entry.whep) {
    entry.whep.stop();
    entry.whep = null;
  }

  if (entry.audioElement) {
    entry.audioElement.volume = vol / 100;
  }
}

// ---------------------------------------------------------------------------
// Card rendering
// ---------------------------------------------------------------------------

function renderCard(boothId) {
  const entry = boothMap.get(boothId);
  if (!entry) return;
  const s = entry.state;

  let card = document.getElementById(`mc-card-${boothId}`);
  if (!card) {
    card = el('article', 'card mc-booth');
    card.id = `mc-card-${boothId}`;

    const audio = document.createElement('audio');
    audio.autoplay = true;
    audio.hidden = true;
    entry.audioElement = audio;
    card.appendChild(audio);

    const roomGrid = document.getElementById(`booth-grid-${s.room_id}`);
    (roomGrid || roomsContainer).appendChild(card);
  }

  // Everyone who can go live, as decided by the server (portal/roles.py).
  const interpreters = (s.participants || []).filter((p) => p.can_go_live);
  const isWsOpen = entry.ws && entry.ws.readyState === WebSocket.OPEN;
  const isLive = s.broadcast_unlocked;
  const onAir = s.ingest_status === 'connected';

  // Keep keyboard focus across re-renders (#873).
  const active = document.activeElement;
  let focusedId = '';
  if (card.contains(active)) {
    focusedId = active.id;
  } else if (active === document.body) {
    focusedId = entry.pendingFocusId;
  }
  entry.pendingFocusId = '';

  card.innerHTML = '';
  const alert = s.active_alert || null;
  const notice = s.coordinator_notice || null;
  card.classList.toggle('is-on-air', onAir);
  card.classList.toggle('has-alert', Boolean(alert && !alert.acknowledged_by));
  card.classList.toggle('has-alert-acked', Boolean(alert && alert.acknowledged_by));

  // Header: language and on-air state
  const head = el('div', 'mc-booth-head');
  const title = el('h3', 'mc-booth-title', s.language);
  title.appendChild(el('span', 'mc-booth-code', s.language_code));
  head.appendChild(title);
  head.appendChild(el('span', `mc-pill ${onAir ? 'is-on' : 'is-off'}`, onAir ? '● On air' : 'Not on air'));
  card.appendChild(head);

  // Interpreter alert banner (when raised)
  if (alert) {
    const acked = Boolean(alert.acknowledged_by);
    const alertBox = el('div', `mc-alert-box${acked ? ' is-acked' : ''}`);
    alertBox.setAttribute('role', 'status');
    const alertTop = el('div', 'mc-alert-top');
    alertTop.appendChild(
      el('span', `mc-pill ${acked ? 'is-on' : 'is-problem'}`, acked ? 'Alert acknowledged' : 'Needs attention'),
    );
    const raisedTime = formatSignalTime(alert.raised_at);
    if (raisedTime) alertTop.appendChild(el('span', 'mc-muted', raisedTime));
    alertBox.appendChild(alertTop);
    alertBox.appendChild(el('p', 'mc-alert-reason', alert.reason_label || alert.reason));
    if (alert.note) {
      alertBox.appendChild(el('p', 'mc-alert-note', alert.note));
    }
    const metaParts = [];
    if (alert.raised_by_name) metaParts.push(`From ${alert.raised_by_name}`);
    if (acked) metaParts.push(`Acked by ${alert.acknowledged_by}`);
    if (metaParts.length) {
      alertBox.appendChild(el('p', 'mc-muted mc-alert-meta', metaParts.join(' · ')));
    }
    const alertActions = el('div', 'mc-alert-actions');
    if (!acked) {
      const ackBtn = el('button', 'btn btn-sm btn-primary', 'Acknowledge');
      ackBtn.type = 'button';
      ackBtn.id = `mc-ack-alert-${boothId}`;
      ackBtn.disabled = !isWsOpen;
      ackBtn.addEventListener('click', () => {
        sendBoothSignal(boothId, { type: 'booth:ack-alert', alert_id: alert.alert_id });
      });
      alertActions.appendChild(ackBtn);
    }
    const clearAlertBtn = el('button', 'btn btn-sm btn-outline', 'Clear');
    clearAlertBtn.type = 'button';
    clearAlertBtn.id = `mc-clear-alert-${boothId}`;
    clearAlertBtn.disabled = !isWsOpen;
    clearAlertBtn.addEventListener('click', () => {
      sendBoothSignal(boothId, { type: 'booth:clear-alert', alert_id: alert.alert_id });
    });
    alertActions.appendChild(clearAlertBtn);
    alertBox.appendChild(alertActions);
    card.appendChild(alertBox);
  }

  // Active coordinator notice preview (when set)
  if (notice && notice.body) {
    const noticeBox = el('div', 'mc-notice-box');
    const noticeHead = el('div', 'mc-notice-box-head');
    const sentTime = formatSignalTime(notice.sent_at);
    const senderText = notice.sender_name || 'Coordinator';
    noticeHead.appendChild(
      el('span', 'mc-notice-box-label', sentTime ? `Live notice · ${senderText} · ${sentTime}` : `Live notice · ${senderText}`),
    );
    const clearNoticeBtn = el('button', 'btn btn-sm btn-outline mc-clear-notice', 'Clear');
    clearNoticeBtn.type = 'button';
    clearNoticeBtn.id = `mc-clear-notice-${boothId}`;
    clearNoticeBtn.disabled = !isWsOpen;
    clearNoticeBtn.addEventListener('click', () => {
      sendBoothSignal(boothId, { type: 'booth:clear-notice', notice_id: notice.notice_id });
    });
    noticeHead.appendChild(clearNoticeBtn);
    noticeBox.append(noticeHead, el('p', 'mc-notice-box-body', notice.body));
    card.appendChild(noticeBox);
  }

  // Interpreters
  const people = el('div', 'mc-booth-section');
  people.appendChild(el('p', 'mc-booth-label', 'Interpreters'));
  if (interpreters.length) {
    const list = el('ul', 'mc-people');
    interpreters.forEach((p) => {
      const isActive = p.participant_id === s.active_interpreter_id;
      const row = el('li', `mc-person${isActive ? ' is-active' : ''}`);
      const name = el('span', 'mc-person-name', p.display_name);
      if (isActive) name.appendChild(el('span', 'mc-person-tag', 'live'));
      row.appendChild(name);
      const side = el('span', 'mc-person-side');
      if (p.connected === false) {
        // Their connection dropped; the server keeps their place while they reconnect.
        side.appendChild(el('span', 'mc-pill is-off', 'Reconnecting…'));
      } else {
        side.appendChild(el('span', `mc-pill ${p.mic_active ? 'is-on' : 'is-off'}`, p.mic_active ? 'Speaking' : 'Muted'));
        if (!isActive) {
          const switching = entry.switchingTo === p.participant_id;
          const make = el('button', 'btn btn-sm btn-outline mc-make-live', switching ? 'Switching…' : 'Make live');
          make.type = 'button';
          make.id = `mc-make-live-${boothId}-${p.participant_id}`;
          make.setAttribute('aria-label', `Make ${p.display_name} live in ${s.language}`);
          make.disabled = !isWsOpen || !entry.fresh || Boolean(entry.switchingTo);
          make.addEventListener('click', () => makeLive(boothId, p.participant_id));
          side.appendChild(make);
        }
      }
      row.appendChild(side);
      list.appendChild(row);
    });
    people.appendChild(list);
  } else {
    people.appendChild(el('p', 'mc-muted', 'Nobody is in this booth.'));
  }
  const handoff = HANDOFF_LABELS[s.handoff_state];
  if (handoff) {
    const initiator = (s.participants || []).find((p) => p.participant_id === s.handoff_initiator_id);
    const pill = el('span', 'mc-pill is-busy', initiator ? `${handoff} by ${initiator.display_name}` : handoff);
    pill.title = 'The interpreters are passing the microphone. Make live overrides it.';
    people.appendChild(pill);
  }
  card.appendChild(people);

  // Listen in
  const listen = el('div', 'mc-booth-section');
  const listenHead = el('div', 'mc-listen-head');
  const volLabel = el('label', 'mc-booth-label', 'Listen in');
  volLabel.htmlFor = `mc-vol-${boothId}`;
  const volValue = el('span', 'mc-muted', `${entry.currentVolume > 0 ? entry.currentVolume : 0}%`);
  volValue.id = `mc-vol-lbl-${boothId}`;
  listenHead.append(volLabel, volValue);
  const volInput = document.createElement('input');
  volInput.type = 'range';
  volInput.id = `mc-vol-${boothId}`;
  volInput.className = 'mc-volume';
  volInput.min = '0';
  volInput.max = '100';
  volInput.value = String(entry.currentVolume > 0 ? entry.currentVolume : 0);
  listen.append(listenHead, volInput);
  card.appendChild(listen);

  // Actions: broadcast toggle, notice, and open the booth
  const actions = el('div', 'mc-booth-actions');
  const btn = el('button', `btn ${!isWsOpen ? 'btn-outline' : isLive ? 'btn-danger' : 'btn-success'}`);
  btn.type = 'button';
  btn.id = `mc-live-${boothId}`;
  btn.textContent = entry.closedMessage ? 'Unavailable' : !isWsOpen ? 'Connecting…' : isLive ? 'Stop broadcast' : 'Go live';
  btn.disabled = !isWsOpen;
  const noticeBtn = el('button', 'btn btn-outline', 'Notice');
  noticeBtn.type = 'button';
  noticeBtn.id = `mc-notice-${boothId}`;
  noticeBtn.disabled = !isWsOpen;
  noticeBtn.addEventListener('click', () => openBoothNoticeDialog(boothId));
  const open = el('a', 'btn btn-outline', 'Open booth');
  open.href = `/interpreter/${encodeURIComponent(config.eventSlug)}/${s.room_id}/${encodeURIComponent(s.language_code)}`;
  open.id = `mc-open-${boothId}`;
  actions.append(btn, noticeBtn, open);
  if (entry.closedMessage) {
    const why = el('p', 'mc-booth-closed', entry.closedMessage);
    why.setAttribute('role', 'status');
    actions.appendChild(why);
  }
  card.appendChild(actions);

  card.appendChild(entry.audioElement);

  volInput.addEventListener('input', (e) => {
    const val = parseInt(e.target.value, 10);
    volValue.textContent = `${val}%`;
    entry.currentVolume = val;
  });
  volInput.addEventListener('change', (e) => handleVolumeChange(boothId, e.target.value));
  btn.addEventListener('click', () => setBroadcastLive(boothId, !isLive));

  let focusTarget = focusedId ? document.getElementById(focusedId) : null;
  if (!focusTarget && focusedId.startsWith(`mc-make-live-${boothId}-`)) {
    // That interpreter is live now, so their Make live button is gone.
    focusTarget = document.getElementById(`mc-live-${boothId}`);
  } else if (!focusTarget && focusedId === `mc-ack-alert-${boothId}`) {
    focusTarget = document.getElementById(`mc-clear-alert-${boothId}`) || document.getElementById(`mc-live-${boothId}`);
  } else if (!focusTarget && (focusedId === `mc-clear-alert-${boothId}` || focusedId === `mc-clear-notice-${boothId}`)) {
    focusTarget = document.getElementById(`mc-live-${boothId}`);
  }
  if (focusTarget && !focusTarget.disabled) {
    focusTarget.focus({ preventScroll: true });
  } else if (focusTarget) {
    entry.pendingFocusId = focusedId;
  }

  updateRoomAlertBadge(s.room_id);
}

// ---------------------------------------------------------------------------
// Utilities
// ---------------------------------------------------------------------------

function showToast(msg, type = 'info') {
  if (typeof window.showToast === 'function') {
    window.showToast(msg, type);
    return;
  }
  const t = el('div', `mc-toast${type === 'error' ? ' is-error' : ''}`, msg);
  t.setAttribute('role', 'status');
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 4000);
}

document.addEventListener('focusin', (e) => {
  boothMap.forEach((entry, boothId) => {
    const card = document.getElementById(`mc-card-${boothId}`);
    if (!card || !card.contains(e.target)) {
      entry.pendingFocusId = '';
    }
  });
});

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init);
} else {
  init();
}
