/**
 * Unit tests for the listener URL copy helper (portal/static/js/copy-text.js).
 *
 * Run with: node tests/test_booth_copy_text.mjs
 */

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

function fakeDoc(execResult) {
  const calls = { exec: 0 }
  const doc = {
    calls,
    body: { appendChild() {} },
    createElement() {
      return { style: {}, value: '', focus() {}, select() {}, remove() {} }
    },
    execCommand() {
      calls.exec++
      return execResult
    },
  }
  return doc
}

const quietConsole = console.error
console.error = () => {}

let copyText, copyWithButtonFeedback
try {
  ;({ copyText, copyWithButtonFeedback } = await import('../portal/static/js/copy-text.js'))
} catch (error) {
  copyText = null
}
if (!copyText) {
  console.error = quietConsole
  console.error('  FAIL: copyText helper is missing from copy-text.js')
  console.log('\n0 passed, 1 failed')
  process.exit(1)
}

// navigator.clipboard undefined (insecure origin) -> execCommand fallback
{
  const doc = fakeDoc(true)
  const ok = await copyText('http://192.168.1.2/listen', { doc, nav: {} })
  assert(ok === true && doc.calls.exec === 1, 'without navigator.clipboard the execCommand fallback copies')
}

// navigator.clipboard rejects -> execCommand fallback
{
  const doc = fakeDoc(true)
  const nav = { clipboard: { writeText: () => Promise.reject(new Error('denied')) } }
  const ok = await copyText('http://x', { doc, nav })
  assert(ok === true && doc.calls.exec === 1, 'a rejected writeText falls back to execCommand')
}

// both paths fail -> reported as not copied
{
  const doc = fakeDoc(false)
  const nav = { clipboard: { writeText: () => Promise.reject(new Error('denied')) } }
  const ok = await copyText('http://x', { doc, nav })
  assert(ok === false, 'when every path fails copyText resolves to false')
}

// writeText succeeds -> no fallback needed
{
  const doc = fakeDoc(true)
  let written = null
  const nav = { clipboard: { writeText: async (t) => { written = t } } }
  const ok = await copyText('http://y', { doc, nav })
  assert(ok === true && written === 'http://y' && doc.calls.exec === 0, 'a successful writeText is used without fallback')
}

// execCommand throws -> resolves false instead of rejecting
{
  const doc = fakeDoc(true)
  doc.execCommand = () => { throw new Error('not allowed') }
  const nav = { clipboard: { writeText: () => Promise.reject(new Error('denied')) } }
  let ok
  try {
    ok = await copyText('http://z', { doc, nav })
  } catch (error) {
    ok = 'rejected'
  }
  assert(ok === false, 'when execCommand throws copyText resolves to false')
}

function fakeButton() {
  return { textContent: 'Copy' }
}

// button shows 'Copied!' then resets to 'Copy'
{
  const button = fakeButton()
  const doc = fakeDoc(true)
  const ok = await copyWithButtonFeedback(button, 'http://a', { doc, nav: {}, resetDelay: 20 })
  assert(ok === true && button.textContent === 'Copied!', 'a successful copy shows Copied! on the button')
  await new Promise((r) => setTimeout(r, 60))
  assert(button.textContent === 'Copy', 'the button label resets to Copy after the delay')
}

// failed copy shows 'Copy failed' then resets
{
  const button = fakeButton()
  const doc = fakeDoc(false)
  const ok = await copyWithButtonFeedback(button, 'http://b', { doc, nav: {}, resetDelay: 20 })
  assert(ok === false && button.textContent === 'Copy failed', 'a failed copy shows Copy failed on the button')
  await new Promise((r) => setTimeout(r, 60))
  assert(button.textContent === 'Copy', 'the Copy failed label resets to Copy')
}

// rapid second click: the first timer must not reset the label early
{
  const button = fakeButton()
  const doc = fakeDoc(true)
  await copyWithButtonFeedback(button, 'http://c', { doc, nav: {}, resetDelay: 60 })
  await new Promise((r) => setTimeout(r, 30))
  await copyWithButtonFeedback(button, 'http://c', { doc, nav: {}, resetDelay: 60 })
  await new Promise((r) => setTimeout(r, 40))
  assert(button.textContent === 'Copied!', 'a rapid second click keeps the label until its own reset')
  await new Promise((r) => setTimeout(r, 60))
  assert(button.textContent === 'Copy', 'the label resets after the second click delay')
}

console.error = quietConsole
console.log(`\n${passed} passed, ${failed} failed`)
if (failed) process.exit(1)
