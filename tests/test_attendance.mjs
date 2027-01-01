/**
 * Unit tests for the attendance page helpers (portal/static/js/attendance.js, #1215).
 *
 * Run with: node tests/test_attendance.mjs
 */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import { compareValues, formatLocalTime, matchesSearch } from '../portal/static/js/attendance.js'

// Sorting: durations and timestamps compare as numbers, names as text.
assert.ok(compareValues('900', '10000', 'number') < 0, '900 seconds sorts before 10000')
assert.ok(compareValues('lena', 'Arnav', 'text') > 0, 'names sort alphabetically, ignoring case')

// Search: every word must appear, in any order.
assert.equal(matchesSearch('mei lin invite link · day 1', 'mei'), true)
assert.equal(matchesSearch('mei lin invite link · day 1', 'lin mei'), true)
assert.equal(matchesSearch('arnav arnav@example.com', 'example.com'), true)
assert.equal(matchesSearch('arnav arnav@example.com', 'lena'), false)
assert.equal(matchesSearch('anyone', '   '), true, 'an empty search shows everyone')

// Times include the year only when it is not the current one.
const thisYear = new Date(new Date().getFullYear(), 2, 4, 9, 5)
assert.ok(!formatLocalTime(thisYear, 'en-GB').includes(String(thisYear.getFullYear())))
assert.ok(formatLocalTime(new Date(2001, 2, 4, 9, 5), 'en-GB').includes('2001'))

const source = readFileSync(new URL('../portal/static/js/attendance.js', import.meta.url), 'utf8')
  .replace(/^export /gm, '')
const zone = Intl.DateTimeFormat().resolvedOptions().timeZone
const validCookie = `vb_tz=${encodeURIComponent(zone)}`

for (const [initial, write, expectedReloads, localized] of [
  ['', 'accept', 1, 0],
  [validCookie, 'accept', 0, 1],
  ['vb_tz=%ZZ', 'accept', 1, 0],
  ['', 'ignore', 0, 0],
  ['vb_tz=%ZZ', 'ignore', 0, 0],
  ['', 'throw', 0, 0],
]) {
  let cookie = initial
  let reloads = 0
  let filtered = 0
  let localizedTimes = 0
  vm.runInNewContext(source, {
    document: {
      get cookie() { return cookie },
      set cookie(value) {
        if (write === 'accept') cookie = value.split(';')[0]
        if (write === 'throw') throw new Error('Cookies are blocked')
      },
      querySelector(selector) {
        if (selector === '[data-attendance-filters]') filtered++
        return null
      },
      querySelectorAll() { localizedTimes++; return [] },
      getElementById() { return null },
    },
    location: { reload() { reloads++ } },
  })
  assert.equal(reloads, expectedReloads, `${initial}/${write}: reload count`)
  assert.equal(filtered, expectedReloads ? 0 : 1, `${initial}/${write}: filter setup`)
  assert.equal(localizedTimes, localized, `${initial}/${write}: time localization`)
}

console.log('Attendance page checks passed')
