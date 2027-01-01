import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import { TRANSLATION_STATES, translationSummary } from '../portal/static/js/translation-health.js'

const source = readFileSync(new URL('../portal/static/js/mission-control.js', import.meta.url), 'utf8')
  .replace(/^import .* from '\.\/booth-reconnect\.js';\n/m, '')
  .replace(/^import .* from '\.\/confirm-dialog\.js';\n/m, '')
  .replace(/^import .* from '\.\/translation-health\.js';\n/m, '')

function element(tag) {
  return {
    tag,
    children: [],
    hidden: false,
    className: '',
    textContent: '',
    append(...nodes) { this.children.push(...nodes) },
    appendChild(node) { this.children.push(node); return node },
    setAttribute() {},
    addEventListener() {},
  }
}

const answers = []
const requests = []
const intervals = []
const context = vm.createContext({
  console,
  JSON,
  TRANSLATION_STATES,
  translationSummary,
  createBackoff: () => ({}),
  finalCloseMessage: () => '',
  confirmChange: async () => true,
  WebSocket: class {},
  document: {
    readyState: 'loading',
    addEventListener: () => {},
    getElementById: () => null,
    createElement: element,
    querySelector: () => null,
  },
  window: { location: { protocol: 'https:', host: 'example.test' } },
  fetch: async (url, options) => {
    requests.push([url, options])
    const translates = answers.shift()
    return { ok: true, json: async () => ({ translates, state: 'healthy', translated: 3, failed: 0, stale: 0, window_seconds: 300, complete: true }) }
  },
  setTimeout: () => 0,
  clearTimeout: () => {},
  setInterval: (fn, delay) => { intervals.push([fn, delay]); return intervals.length },
})
vm.runInContext(`${source}
  globalThis.mc = { renderTranslationHealth };
`, context)

const settle = () => new Promise((resolve) => setImmediate(resolve))

answers.push(false, true, false)
const box = context.mc.renderTranslationHealth({ id: 2, translation: false })
assert.equal(box.hidden, true, 'a room that did not translate when the page opened starts hidden')
await settle()
assert.equal(box.hidden, true, 'it stays hidden while the room does not translate')
assert.equal(intervals.length, 1, 'it keeps polling while hidden')
assert.equal(intervals[0][1], 15000)

await intervals[0][0]()
await settle()
assert.equal(box.hidden, false, 'it appears once the room starts translating, without a reload')
const status = box.children[1]
assert.equal(status.textContent, 'Healthy')

await intervals[0][0]()
await settle()
assert.equal(box.hidden, true, 'it goes away once the room stops translating')

assert.equal(requests.length, 3)
assert.ok(requests.every(([url, options]) => url === '/api/rooms/2/translation-health' && options.cache === 'no-store'))

answers.push(true)
const shown = context.mc.renderTranslationHealth({ id: 5, translation: true })
assert.equal(shown.hidden, false, 'a room that translated when the page opened starts visible')

console.log('mission control translation status tests passed')
