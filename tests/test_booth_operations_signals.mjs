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
    showToast = (message, type) => toasts.push([message, type]);
    globalThis.mc = { boothMap, sendBoothSignal, updateRoomAlertBadge };
    `,
    Object.assign(context, { toasts }),
  )
  return { ...context.mc, Socket, toasts, badges }
}

// 1. sendBoothSignal sends when open and reports an error toast when disconnected.
{
  const { boothMap, sendBoothSignal, Socket, toasts } = makeHarness()
  const ws = new Socket()
  boothMap.set('ev-1-es', { state: { room_id: 1 }, ws })

  assert.equal(sendBoothSignal('ev-1-es', { type: 'booth:ack-alert', alert_id: 'a1' }), true)
  assert.deepEqual(ws.sent, [{ type: 'booth:ack-alert', alert_id: 'a1' }])

  ws.readyState = 3
  assert.equal(sendBoothSignal('ev-1-es', { type: 'booth:clear-alert' }), false)
  assert.equal(toasts.length, 1)
  assert.equal(toasts[0][1], 'error')
}

// 2. updateRoomAlertBadge counts only unacknowledged alerts in that room.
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
