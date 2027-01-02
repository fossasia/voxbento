/** Mission Control live operational signals: alerts and notices (#1523). */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import { createBackoff, finalCloseMessage } from '../portal/static/js/booth-reconnect.js'
import { TRANSLATION_STATES, translationSummary } from '../portal/static/js/translation-health.js'

const source = readFileSync(new URL('../portal/static/js/mission-control.js', import.meta.url), 'utf8')
  .replace(/\r\n/g, '\n')
  .replace(/^import .* from '\.\/booth-reconnect\.js';\n/m, '')
  .replace(/^import .* from '\.\/confirm-dialog\.js';\n/m, '')
  .replace(/^import .* from '\.\/translation-health\.js';\n/m, '')

function makeHarness({ fetchImpl } = {}) {
  const toasts = []
  const badges = new Map()
  const listeners = new Map()
  const fetchCalls = []
  const makeNode = (id, extra = {}) => ({
    id,
    hidden: false,
    disabled: false,
    textContent: '',
    value: '',
    open: false,
    addEventListener(type, fn) {
      listeners.set(`${id}:${type}`, fn)
    },
    querySelectorAll: () => [],
    showModal() {
      this.open = true
    },
    close() {
      this.open = false
    },
    focus() {},
    ...extra,
  })
  const nodes = {
    'mc-notice-dialog': makeNode('mc-notice-dialog'),
    'mc-notice-form': makeNode('mc-notice-form'),
    'mc-notice-title': makeNode('mc-notice-title'),
    'mc-notice-target-desc': makeNode('mc-notice-target-desc'),
    'mc-notice-input': makeNode('mc-notice-input'),
    'mc-notice-count': makeNode('mc-notice-count'),
    'mc-notice-clear-btn': makeNode('mc-notice-clear-btn', { hidden: true }),
    'mc-notice-cancel-btn': makeNode('mc-notice-cancel-btn'),
    'mc-notice-send-btn': makeNode('mc-notice-send-btn'),
  }
  class Socket {
    static OPEN = 1
    constructor() {
      this.readyState = 1
      this.sent = []
    }
    send(data) {
      this.sent.push(JSON.parse(data))
    }
  }
  const fetchMock = async (url, options = {}) => {
    fetchCalls.push({ url, options })
    if (fetchImpl) return fetchImpl(url, options)
    return { ok: true, json: async () => ({}) }
  }
  const context = vm.createContext({
    console,
    JSON,
    fetch: fetchMock,
    WebSocket: Socket,
    createBackoff: () => createBackoff({ random: () => 0.5 }),
    finalCloseMessage,
    TRANSLATION_STATES,
    translationSummary,
    confirmChange: async () => true,
    document: {
      readyState: 'loading',
      addEventListener: () => {},
      querySelector: (selector) => (selector === 'meta[name="csrf-token"]' ? { content: 'csrf-test-token' } : null),
      getElementById: (id) => {
        if (id in nodes) return nodes[id]
        if (id.startsWith('mc-room-alerts-')) {
          if (!badges.has(id)) badges.set(id, { hidden: true, textContent: '' })
          return badges.get(id)
        }
        return null
      },
    },
    window: { location: { protocol: 'https:', host: 'example.test' } },
    setTimeout,
    clearTimeout,
  })
  vm.runInContext(
    `${source}
    renderCard = () => {};
    showToast = (message, type) => toasts.push([message, type]);
    globalThis.mc = {
      boothMap,
      connectWs,
      applyBoothState,
      sendBoothSignal,
      sendRoomNotice,
      clearRoomNotices,
      updateRoomAlertBadge,
      openBoothNoticeDialog,
      openRoomNoticeDialog,
      bindNoticeDialog,
    };
    `,
    Object.assign(context, { toasts }),
  )
  return { ...context.mc, Socket, toasts, badges, nodes, listeners, fetchCalls }
}

// 1. sendBoothSignal sends when open and reports an error toast when disconnected or send throws.
{
  const { boothMap, sendBoothSignal, Socket, toasts } = makeHarness()
  const ws = new Socket()
  boothMap.set('ev-1-es', { state: { room_id: 1 }, ws })

  assert.equal(sendBoothSignal('ev-1-es', { type: 'booth:ack-alert', alert_id: 'a1' }), true)
  assert.deepEqual(ws.sent, [{ type: 'booth:ack-alert', alert_id: 'a1' }])

  ws.send = () => {
    throw new Error('closing')
  }
  assert.equal(sendBoothSignal('ev-1-es', { type: 'booth:clear-alert', alert_id: 'a1' }), false)
  assert.equal(toasts.length, 1)
  assert.equal(toasts[0][1], 'error')

  ws.readyState = 3
  assert.equal(sendBoothSignal('ev-1-es', { type: 'booth:clear-alert' }), false)
  assert.equal(toasts.length, 2)
  assert.equal(toasts[1][1], 'error')
}

// 2. Room notices use the server API even when observer WebSockets are reconnecting,
//    apply server-returned states with state_version checks, and report server-acknowledged counts.
{
  const serverStates = [
    {
      booth_id: 'ev-1-es',
      room_id: 1,
      language: 'Spanish',
      language_code: 'es',
      state_version: 3,
      coordinator_notice: { notice_id: 'n-es', body: 'Standby', sender_name: 'Ops' },
    },
    {
      booth_id: 'ev-1-fr',
      room_id: 1,
      language: 'French',
      language_code: 'fr',
      state_version: 2,
      coordinator_notice: { notice_id: 'n-fr', body: 'Standby', sender_name: 'Ops' },
    },
  ]
  const harness = makeHarness({
    fetchImpl: async (url, options) => {
      if (url === '/api/rooms/1/notices' && options.method === 'POST') {
        return {
          ok: true,
          json: async () => ({
            updated: 2,
            total: 2,
            notice_ids: { 'ev-1-es': 'n-es', 'ev-1-fr': 'n-fr' },
            states: serverStates,
          }),
        }
      }
      if (url === '/api/rooms/1/notices' && options.method === 'DELETE') {
        return {
          ok: true,
          json: async () => ({
            cleared: 1,
            preserved: 1,
            total: 2,
            states: [
              { ...serverStates[0], state_version: 4, coordinator_notice: null },
              {
                ...serverStates[1],
                state_version: 5,
                coordinator_notice: { notice_id: 'n-fr-new', body: 'Newer', sender_name: 'Ops' },
              },
            ],
          }),
        }
      }
      return { ok: false, json: async () => ({ detail: 'Unexpected URL' }) }
    },
  })
  const { boothMap, openRoomNoticeDialog, bindNoticeDialog, nodes, listeners, fetchCalls, toasts, Socket } = harness
  const reconnectingWs = new Socket()
  reconnectingWs.readyState = 3

  boothMap.set('ev-1-es', {
    state: { booth_id: 'ev-1-es', room_id: 1, room_name: 'Main Hall', state_version: 1, coordinator_notice: null },
    ws: reconnectingWs,
    fresh: false,
    lastStateVersion: 1,
  })
  boothMap.set('ev-1-fr', {
    state: { booth_id: 'ev-1-fr', room_id: 1, room_name: 'Main Hall', state_version: 1, coordinator_notice: null },
    ws: null,
    fresh: false,
    lastStateVersion: 1,
  })
  bindNoticeDialog()

  openRoomNoticeDialog({ id: 1, name: 'Main Hall' })
  nodes['mc-notice-input'].value = 'Standby'
  await listeners.get('mc-notice-form:submit')({ preventDefault() {} })

  assert.equal(fetchCalls.length, 1)
  assert.equal(fetchCalls[0].url, '/api/rooms/1/notices')
  assert.equal(fetchCalls[0].options.method, 'POST')
  assert.equal(fetchCalls[0].options.headers['X-CSRF-Token'], 'csrf-test-token')
  assert.deepEqual(JSON.parse(fetchCalls[0].options.body), { body: 'Standby' })
  // Neither reconnecting observer WS received client-fanned frames.
  assert.equal(reconnectingWs.sent.length, 0)
  // Both cards updated from server-acknowledged states without falsifying WS freshness.
  assert.equal(boothMap.get('ev-1-es').state.coordinator_notice.notice_id, 'n-es')
  assert.equal(boothMap.get('ev-1-es').state.room_name, 'Main Hall')
  assert.equal(boothMap.get('ev-1-es').fresh, false)
  assert.equal(boothMap.get('ev-1-fr').state.coordinator_notice.notice_id, 'n-fr')
  assert.equal(nodes['mc-notice-dialog'].open, false)
  assert.equal(toasts[0][0], 'Notice sent to 2 booths in Main Hall.')

  // Reopen room dialog and clear — server reports 1 cleared and 1 newer notice preserved.
  openRoomNoticeDialog({ id: 1, name: 'Main Hall' })
  assert.equal(nodes['mc-notice-clear-btn'].hidden, false)
  await listeners.get('mc-notice-clear-btn:click')()

  assert.equal(fetchCalls.length, 2)
  assert.equal(fetchCalls[1].options.method, 'DELETE')
  assert.deepEqual(JSON.parse(fetchCalls[1].options.body), {
    notice_ids: { 'ev-1-es': 'n-es', 'ev-1-fr': 'n-fr' },
  })
  assert.equal(boothMap.get('ev-1-es').state.coordinator_notice, null)
  assert.equal(boothMap.get('ev-1-fr').state.coordinator_notice.notice_id, 'n-fr-new')
  assert.equal(toasts[1][0], 'Cleared 1 notice in Main Hall (1 newer notice was kept).')
  assert.equal(nodes['mc-notice-dialog'].open, false)
}

// 2b. Failed server room notice request shows an error toast and keeps the dialog open.
{
  const harness = makeHarness({
    fetchImpl: async () => ({
      ok: false,
      json: async () => ({ detail: 'Server rejected notice.' }),
    }),
  })
  const { boothMap, openRoomNoticeDialog, bindNoticeDialog, nodes, listeners, toasts } = harness
  boothMap.set('ev-1-es', {
    state: { booth_id: 'ev-1-es', room_id: 1, coordinator_notice: null },
    ws: null,
    fresh: false,
    lastStateVersion: 0,
  })
  bindNoticeDialog()
  openRoomNoticeDialog({ id: 1, name: 'Main Hall' })
  nodes['mc-notice-input'].value = 'Check floor audio'
  await listeners.get('mc-notice-form:submit')({ preventDefault() {} })

  assert.equal(nodes['mc-notice-dialog'].open, true)
  assert.equal(nodes['mc-notice-send-btn'].disabled, false)
  assert.equal(toasts[0][0], 'Server rejected notice.')
  assert.equal(toasts[0][1], 'error')
}

// 2c. Notice IDs for off-grid booths (added after load) are retained for guarded room clears.
{
  let deleteCount = 0
  const harness = makeHarness({
    fetchImpl: async (url, options) => {
      if (url === '/api/rooms/1/notices' && options.method === 'POST') {
        return {
          ok: true,
          json: async () => ({
            updated: 2,
            total: 2,
            notice_ids: { 'ev-1-es': 'n-es', 'ev-1-de': 'n-de' },
            states: [
              {
                booth_id: 'ev-1-es',
                room_id: 1,
                state_version: 2,
                coordinator_notice: { notice_id: 'n-es', body: 'Standby' },
              },
              {
                booth_id: 'ev-1-de',
                room_id: 1,
                state_version: 2,
                coordinator_notice: { notice_id: 'n-de', body: 'Standby' },
              },
            ],
          }),
        }
      }
      if (url === '/api/rooms/1/notices' && options.method === 'DELETE') {
        deleteCount += 1
        if (deleteCount === 1) {
          return {
            ok: true,
            json: async () => ({
              cleared: 0,
              preserved: 1,
              total: 1,
              states: [
                {
                  booth_id: 'ev-1-de',
                  room_id: 1,
                  state_version: 3,
                  coordinator_notice: { notice_id: 'n-de-2', body: 'Updated' },
                },
              ],
            }),
          }
        }
        return {
          ok: true,
          json: async () => ({
            cleared: 1,
            preserved: 0,
            total: 1,
            states: [{ booth_id: 'ev-1-de', room_id: 1, state_version: 4, coordinator_notice: null }],
          }),
        }
      }
      return { ok: false, json: async () => ({ detail: 'Unexpected URL' }) }
    },
  })
  const { boothMap, openRoomNoticeDialog, bindNoticeDialog, nodes, listeners, fetchCalls } = harness
  // Only ev-1-es is in boothMap; ev-1-de was added on the server after Mission Control loaded.
  boothMap.set('ev-1-es', {
    state: { booth_id: 'ev-1-es', room_id: 1, room_name: 'Main Hall', state_version: 1, coordinator_notice: null },
    ws: null,
    fresh: false,
    lastStateVersion: 1,
    wsGeneration: 0,
  })
  bindNoticeDialog()

  openRoomNoticeDialog({ id: 1, name: 'Main Hall' })
  nodes['mc-notice-input'].value = 'Standby'
  await listeners.get('mc-notice-form:submit')({ preventDefault() {} })

  // Even after the on-grid booth clears individually, the off-grid booth ID remains captured.
  boothMap.get('ev-1-es').state.coordinator_notice = null
  openRoomNoticeDialog({ id: 1, name: 'Main Hall' })
  assert.equal(nodes['mc-notice-clear-btn'].hidden, false)
  await listeners.get('mc-notice-clear-btn:click')()

  assert.deepEqual(JSON.parse(fetchCalls[1].options.body), { notice_ids: { 'ev-1-de': 'n-de' } })

  // Because the first clear preserved a newer replacement (n-de-2), reopening captures n-de-2.
  openRoomNoticeDialog({ id: 1, name: 'Main Hall' })
  assert.equal(nodes['mc-notice-clear-btn'].hidden, false)
  await listeners.get('mc-notice-clear-btn:click')()
  assert.deepEqual(JSON.parse(fetchCalls[2].options.body), { notice_ids: { 'ev-1-de': 'n-de-2' } })

  // Once cleared on the server, Clear is hidden again.
  openRoomNoticeDialog({ id: 1, name: 'Main Hall' })
  assert.equal(nodes['mc-notice-clear-btn'].hidden, true)
}

// 2d. A delayed pre-reconnect HTTP response cannot restore an obsolete state_version watermark.
{
  let resolveFetch
  const harness = makeHarness({
    fetchImpl: () =>
      new Promise((resolve) => {
        resolveFetch = resolve
      }),
  })
  const { boothMap, connectWs, sendRoomNotice } = harness
  const entry = {
    state: { booth_id: 'ev-1-es', room_id: 1, room_name: 'Main Hall', state_version: 49, coordinator_notice: null },
    ws: null,
    whep: null,
    audioElement: null,
    currentVolume: 0,
    pendingFocusId: '',
    backoff: { next: () => 1000, reset: () => {} },
    closedMessage: '',
    switchingTo: '',
    switchTimer: null,
    confirming: false,
    fresh: false,
    lastStateVersion: 49,
    wsGeneration: 0,
  }
  boothMap.set('ev-1-es', entry)
  connectWs('ev-1-es')
  entry.ws.onopen()
  entry.ws.onmessage({
    data: JSON.stringify({
      type: 'booth:state',
      state: { booth_id: 'ev-1-es', room_id: 1, state_version: 49, coordinator_notice: null },
    }),
  })

  const pendingRequest = sendRoomNotice(1, 'Pre-restart notice')

  // Simulate portal restart + observer WS reconnect resetting state_version to 1.
  connectWs('ev-1-es')
  entry.ws.onopen()
  entry.ws.onmessage({
    data: JSON.stringify({
      type: 'booth:state',
      state: { booth_id: 'ev-1-es', room_id: 1, state_version: 1, coordinator_notice: null },
    }),
  })
  assert.equal(entry.lastStateVersion, 1)

  // Now the delayed pre-restart HTTP response arrives carrying state_version 50.
  resolveFetch({
    ok: true,
    json: async () => ({
      updated: 1,
      total: 1,
      notice_ids: { 'ev-1-es': 'old-n' },
      states: [
        {
          booth_id: 'ev-1-es',
          room_id: 1,
          state_version: 50,
          coordinator_notice: { notice_id: 'old-n', body: 'Pre-restart notice' },
        },
      ],
    }),
  })
  await pendingRequest

  assert.equal(entry.lastStateVersion, 1)
  assert.equal(entry.state.coordinator_notice, null)

  // Post-restart state_version 2 is accepted normally instead of being rejected as < 50.
  entry.ws.onmessage({
    data: JSON.stringify({
      type: 'booth:state',
      state: {
        booth_id: 'ev-1-es',
        room_id: 1,
        state_version: 2,
        coordinator_notice: { notice_id: 'new-n', body: 'Post-restart notice' },
      },
    }),
  })
  assert.equal(entry.lastStateVersion, 2)
  assert.equal(entry.state.coordinator_notice.notice_id, 'new-n')
}

// 3. Stale booth:state snapshots with an older state_version are ignored.
{
  const { boothMap, connectWs } = makeHarness()
  const entry = {
    state: { booth_id: 'ev-1-es', room_id: 1, active_alert: null, state_version: 0 },
    ws: null,
    whep: null,
    audioElement: null,
    currentVolume: 0,
    pendingFocusId: '',
    backoff: { next: () => 1000, reset: () => {} },
    closedMessage: '',
    switchingTo: '',
    switchTimer: null,
    confirming: false,
    fresh: false,
    lastStateVersion: 0,
  }
  boothMap.set('ev-1-es', entry)
  connectWs('ev-1-es')
  entry.ws.onopen()
  entry.ws.onmessage({
    data: JSON.stringify({
      type: 'booth:state',
      state: { booth_id: 'ev-1-es', room_id: 1, active_alert: null, state_version: 5 },
    }),
  })
  assert.equal(entry.state.active_alert, null)
  assert.equal(entry.lastStateVersion, 5)

  // Out-of-order older snapshot carrying an old alert must not overwrite version 5.
  entry.ws.onmessage({
    data: JSON.stringify({
      type: 'booth:state',
      state: {
        booth_id: 'ev-1-es',
        room_id: 1,
        active_alert: { alert_id: 'old', reason: 'floor_audio' },
        state_version: 4,
      },
    }),
  })
  assert.equal(entry.state.active_alert, null)
  assert.equal(entry.lastStateVersion, 5)
}

// 4. updateRoomAlertBadge counts only unacknowledged alerts in that room.
{
  const { boothMap, updateRoomAlertBadge, badges } = makeHarness()
  boothMap.set('ev-1-es', {
    state: { room_id: 1, active_alert: { alert_id: 'a1', acknowledged_by: null } },
  })
  boothMap.set('ev-1-fr', {
    state: { room_id: 1, active_alert: { alert_id: 'a2', acknowledged_by: 'Coordinator' } },
  })
  boothMap.set('ev-2-de', {
    state: { room_id: 2, active_alert: { alert_id: 'a3', acknowledged_by: null } },
  })

  updateRoomAlertBadge(1)
  const room1Badge = badges.get('mc-room-alerts-1')
  assert.equal(room1Badge.hidden, false)
  assert.equal(room1Badge.textContent, '1 booth alert')

  boothMap.get('ev-1-fr').state.active_alert.acknowledged_by = null
  updateRoomAlertBadge(1)
  assert.equal(room1Badge.hidden, false)
  assert.equal(room1Badge.textContent, '2 booth alerts')

  boothMap.get('ev-1-es').state.active_alert = null
  boothMap.get('ev-1-fr').state.active_alert = null
  updateRoomAlertBadge(1)
  assert.equal(room1Badge.hidden, true)
}

// 5. Notice dialog clear sends the notice_id captured when opened, never clearing an unseen replacement,
//    and single-booth WS actions report request-status wording rather than claiming server completion.
{
  const { boothMap, openBoothNoticeDialog, bindNoticeDialog, Socket, listeners, nodes, toasts } = makeHarness()
  const ws = new Socket()
  boothMap.set('ev-1-es', {
    state: {
      booth_id: 'ev-1-es',
      room_id: 1,
      language: 'Spanish',
      language_code: 'es',
      coordinator_notice: { notice_id: 'notice-a', body: 'Original' },
    },
    ws,
  })
  bindNoticeDialog()
  openBoothNoticeDialog('ev-1-es')

  // Another coordinator replaces notice-a with notice-b while this dialog is open.
  boothMap.get('ev-1-es').state.coordinator_notice = { notice_id: 'notice-b', body: 'Replacement' }
  await listeners.get('mc-notice-clear-btn:click')()

  assert.deepEqual(ws.sent, [{ type: 'booth:clear-notice', notice_id: 'notice-a' }])
  assert.equal(toasts[0][0], 'Requested notice clear for Spanish (es).')

  // Single-booth submit also reports request-status wording rather than asserting server acceptance.
  openBoothNoticeDialog('ev-1-es')
  nodes['mc-notice-input'].value = 'Check monitor'
  await listeners.get('mc-notice-form:submit')({ preventDefault() {} })
  assert.deepEqual(ws.sent[1], { type: 'booth:send-notice', body: 'Check monitor' })
  assert.equal(toasts[1][0], 'Sending notice to Spanish (es)…')

  // If no notice existed when the dialog opened, Clear must not send an ID-less clear.
  boothMap.get('ev-1-es').state.coordinator_notice = null
  openBoothNoticeDialog('ev-1-es')
  boothMap.get('ev-1-es').state.coordinator_notice = { notice_id: 'notice-c', body: 'New' }
  await listeners.get('mc-notice-clear-btn:click')()
  assert.equal(ws.sent.length, 2)
}

console.log('Mission Control operational signals checks passed')
