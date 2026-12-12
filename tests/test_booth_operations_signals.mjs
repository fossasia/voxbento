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
    globalThis.mc = { boothMap, connectWs, sendBoothSignal, broadcastRoomSignal, updateRoomAlertBadge };
    `,
    Object.assign(context, { toasts }),
  )
  return { ...context.mc, Socket, toasts, badges }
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

console.log('Mission Control operational signals checks passed')
