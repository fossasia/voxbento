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

function makeHarness() {
  const toasts = []
  const badges = new Map()
  const listeners = new Map()
  const makeNode = (id, extra = {}) => ({
    id,
    hidden: false,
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
  const context = vm.createContext({
    console,
    JSON,
    WebSocket: Socket,
    createBackoff: () => createBackoff({ random: () => 0.5 }),
    finalCloseMessage,
    TRANSLATION_STATES,
    translationSummary,
    confirmChange: async () => true,
    document: {
      readyState: 'loading',
      addEventListener: () => {},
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
      sendBoothSignal,
      broadcastRoomSignal,
      updateRoomAlertBadge,
      openBoothNoticeDialog,
      openRoomNoticeDialog,
      bindNoticeDialog,
    };
    `,
    Object.assign(context, { toasts }),
  )
  return { ...context.mc, Socket, toasts, badges, nodes, listeners }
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

// 2. broadcastRoomSignal continues delivering to other booths if one socket throws.
{
  const { boothMap, broadcastRoomSignal, Socket } = makeHarness()
  const throwingWs = new Socket()
  throwingWs.send = () => {
    throw new Error('socket closing')
  }
  const healthyWs = new Socket()
  const offlineWs = new Socket()
  offlineWs.readyState = 3

  boothMap.set('ev-1-es', { state: { room_id: 1 }, ws: throwingWs })
  boothMap.set('ev-1-fr', { state: { room_id: 1 }, ws: healthyWs })
  boothMap.set('ev-1-de', { state: { room_id: 1 }, ws: offlineWs })
  boothMap.set('ev-2-ja', { state: { room_id: 2 }, ws: new Socket() })

  const result = broadcastRoomSignal(1, () => ({ type: 'booth:send-notice', body: 'Standby' }))
  assert.deepEqual({ ...result }, { sent: 1, failed: 2, total: 3 })
  assert.deepEqual(healthyWs.sent, [{ type: 'booth:send-notice', body: 'Standby' }])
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

// 5. Notice dialog clear sends the notice_id captured when opened, never clearing an unseen replacement.
{
  const { boothMap, openBoothNoticeDialog, bindNoticeDialog, Socket, listeners } = makeHarness()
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
  listeners.get('mc-notice-clear-btn:click')()

  assert.deepEqual(ws.sent, [{ type: 'booth:clear-notice', notice_id: 'notice-a' }])

  // If no notice existed when the dialog opened, Clear must not send an ID-less clear.
  boothMap.get('ev-1-es').state.coordinator_notice = null
  openBoothNoticeDialog('ev-1-es')
  boothMap.get('ev-1-es').state.coordinator_notice = { notice_id: 'notice-c', body: 'New' }
  listeners.get('mc-notice-clear-btn:click')()
  assert.equal(ws.sent.length, 1)
}

console.log('Mission Control operational signals checks passed')
