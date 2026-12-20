/** The booth's Copy listener URL button must work without navigator.clipboard (plain http). */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import { createBackoff, finalCloseMessage } from '../portal/static/js/booth-reconnect.js'
import { micIsActive, watchMicTracks } from '../portal/static/js/mic-activity.js'

const source = readFileSync(new URL('../portal/static/js/interpreter-booth.js', import.meta.url), 'utf8')
  .replace(/^import .* from '\.\/booth-reconnect.js'\r?\n/, '')
  .replace(/^import .* from '\.\/mic-activity.js'\r?\n/, '')
  .replace('boot().catch((error) => {', 'Promise.resolve().catch((error) => {')

const URL_TEXT = 'http://192.168.1.20:8000/listener/pycon2026'

function makeElement() {
  return { textContent: '', dataset: {}, listeners: {}, addEventListener(type, fn) { this.listeners[type] = fn } }
}

/**
 * Loads interpreter-booth.js in a vm with a minimal DOM.
 *
 * clipboard: 'missing' (plain http), 'rejects', 'ok', or 'manual'
 *   ('manual' leaves every writeText promise pending in `pending`, resolved by the test).
 * execResult: the boolean (or function returning one) document.execCommand answers.
 */
function harness({ clipboard = 'missing', execResult = true } = {}) {
  const timers = new Map()
  let timerId = 0
  const created = []
  const commands = []
  const pending = []
  const copyBtn = makeElement()
  const urlDisplay = { ...makeElement(), textContent: URL_TEXT }
  const byId = new Map([['copy-listener-url', copyBtn], ['listener-url-display', urlDisplay]])

  const navigator = { mediaDevices: { addEventListener() {} } }
  if (clipboard === 'rejects') {
    navigator.clipboard = { writeText: () => Promise.reject(new Error('not allowed')) }
  } else if (clipboard === 'ok') {
    navigator.clipboard = { writeText: () => Promise.resolve() }
  } else if (clipboard === 'manual') {
    // The first writeText stays pending in `pending`; later ones reject so the fallback runs.
    let calls = 0
    navigator.clipboard = {
      writeText: () => (++calls === 1
        ? new Promise((resolve) => pending.push(resolve))
        : Promise.reject(new Error('not allowed'))),
    }
  } // else 'missing': plain http outside localhost has no navigator.clipboard.

  const context = vm.createContext({
    console, URL, Promise,
    document: {
      getElementById: (id) => byId.get(id) ?? makeElement(),
      createElement(tag) { const el = { tag, value: '', style: {}, focus() {}, select() {}, remove() {} }; created.push(el); return el },
      body: { appendChild() {} },
      execCommand: (command) => {
        commands.push(command)
        return typeof execResult === 'function' ? execResult() : execResult
      },
      addEventListener() {},
      activeElement: null,
    },
    window: { addEventListener() {}, location: { protocol: 'http:', host: '192.168.1.20:8000' } },
    localStorage: { getItem: () => null, setItem() {} },
    setTimeout: (fn, delay) => { timers.set(++timerId, { fn, delay }); return timerId },
    clearTimeout: (id) => timers.delete(id),
    navigator,
    WebSocket: class {},
    createBackoff, finalCloseMessage, micIsActive, watchMicTracks,
  })
  vm.runInContext(source + `
    globalThis.api = { bindEventHandlers, elements };
  `, context)
  context.api.bindEventHandlers()
  return { api: context.api, copyBtn, urlDisplay, timers, created, commands, pending }
}

const settle = () => new Promise((resolve) => setImmediate(resolve))

// Plain http outside localhost: no navigator.clipboard, so the textarea fallback copies.
{
  const h = harness()
  h.copyBtn.listeners.click()
  await settle()
  assert.equal(h.copyBtn.textContent, 'Copied!', 'the textarea fallback copies the URL')
  assert.deepEqual(h.commands, ['copy'], 'execCommand copied once')
  assert.equal(h.created.length, 1, 'one hidden textarea was created')
  assert.equal(h.created[0].value, URL_TEXT, 'the textarea held the listener URL')
  assert.equal(h.timers.size, 1, 'a reset timer was scheduled')
  const reset = [...h.timers.values()][0]
  reset.fn()
  assert.equal(h.copyBtn.textContent, 'Copy', 'the label resets after the timer')
}

// navigator.clipboard can reject even in a secure context; the fallback still copies.
{
  const h = harness({ clipboard: 'rejects' })
  h.copyBtn.listeners.click()
  await settle()
  assert.equal(h.copyBtn.textContent, 'Copied!', 'a rejected writeText falls back to the textarea')
  assert.deepEqual(h.commands, ['copy'])
}

// A working async clipboard needs no textarea at all.
{
  const h = harness({ clipboard: 'ok' })
  h.copyBtn.listeners.click()
  await settle()
  assert.equal(h.copyBtn.textContent, 'Copied!')
  assert.equal(h.created.length, 0, 'no textarea is created when navigator.clipboard works')
  assert.equal(h.commands.length, 0)
}

// Both paths fail: the button says so instead of silently doing nothing.
{
  const errors = []
  const original = console.error
  console.error = (...args) => errors.push(args)
  try {
    const h = harness({ execResult: false })
    h.copyBtn.listeners.click()
    await settle()
    assert.equal(h.copyBtn.textContent, 'Copy failed', 'a failed copy is reported on the button')
    assert.ok(errors.length >= 1, 'the failure is logged with context')
    const reset = [...h.timers.values()][0]
    reset.fn()
    assert.equal(h.copyBtn.textContent, 'Copy', 'the failure label also resets')
  } finally {
    console.error = original
  }
}

// A stale attempt that resolves late cannot clobber the newest copy feedback.
{
  let exec = false
  const h = harness({ clipboard: 'manual', execResult: () => exec })
  h.copyBtn.listeners.click() // first click stays pending in navigator.clipboard
  h.copyBtn.listeners.click() // second click rejects, execCommand also fails
  await settle()
  assert.equal(h.copyBtn.textContent, 'Copy failed', 'the newest attempt owns the label')
  h.pending[0](undefined) // the stale first copy finally succeeds
  await settle()
  assert.equal(h.copyBtn.textContent, 'Copy failed', 'the late stale success does not overwrite it')
}

// Without a URL there is nothing to copy, so the button does nothing.
{
  const h = harness()
  h.urlDisplay.textContent = ''
  h.copyBtn.listeners.click()
  await settle()
  assert.equal(h.copyBtn.textContent, '', 'no copy is attempted without a URL')
  assert.equal(h.commands.length, 0)
  assert.equal(h.timers.size, 0)
}
