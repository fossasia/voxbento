/**
 * Unit tests for the AI voice warning on the room setup page (portal/static/js/voice-fit.js).
 *
 * Run with: node tests/test_voice_fit.mjs
 */
import assert from 'node:assert/strict';

import { listNames, voiceProblem } from '../portal/static/js/voice-fit.js';

const deepgram = { provider: 'deepgram', label: 'Deepgram Aura' };
const supertonic = { provider: 'supertonic', label: 'Supertonic (built in)' };
const support = { deepgram: ['fr', 'es'], supertonic: ['fr', 'es', 'hi'] };
const lockedSupport = { ElevenLabs: ['th', 'hi', 'fr'] };
const ask = (overrides) => voiceProblem({
  engines: [deepgram], selected: 'deepgram', support, lockedSupport: {}, code: 'fr', name: 'French', ...overrides,
});

assert.equal(listNames([]), '');
assert.equal(listNames(['A']), 'A');
assert.equal(listNames(['A', 'B']), 'A and B');
assert.equal(listNames(['A', 'B', 'C']), 'A, B and C');

// The chosen service speaks it: no warning.
assert.equal(ask({}), '');

// A service the event has no key for speaks it: name it and point to the API keys page.
{
  const text = ask({ code: 'th', name: 'Thai', lockedSupport });
  assert.match(text, /isn't supported by the voice services set up for this event/);
  assert.match(text, /ElevenLabs can speak Thai: add its key on the event's API keys page/);
  assert.match(text, /AI captions/);
  assert.doesNotMatch(text, /None of/);
}

// Two such services share the sentence.
{
  const text = ask({ code: 'th', name: 'Thai', lockedSupport: { ElevenLabs: ['th'], Acme: ['th'] } });
  assert.match(text, /ElevenLabs and Acme can speak Thai: add a key/);
}

// Only services that speak this language are named.
assert.doesNotMatch(ask({ code: 'th', name: 'Thai', lockedSupport: { ElevenLabs: ['th'], Acme: ['fr'] } }), /Acme/);

// Nothing speaks it, set up or not: a plain message, no service named.
{
  const text = ask({ code: 'zz', name: 'Zulu', lockedSupport });
  assert.match(text, /isn't supported for Zulu yet/);
  assert.doesNotMatch(text, /ElevenLabs/);
}

// Another service already set up speaks it: switch to it.
{
  const text = ask({ engines: [deepgram, supertonic], code: 'hi', name: 'Hindi', lockedSupport });
  assert.match(text, /Deepgram Aura can't speak Hindi/);
  assert.match(text, /switch the voice to Supertonic/);
}

// No voice service is set up, and one the event could add speaks the language (the review comment on #1447):
// the advice names that service instead of a Deepgram key that would not help.
{
  const text = ask({ engines: [], code: 'th', name: 'Thai', lockedSupport });
  assert.match(text, /no voice service is set up/);
  assert.match(text, /ElevenLabs can speak Thai: add its key on the event's API keys page/);
  assert.doesNotMatch(text, /Deepgram key/);
}

// No voice service is set up and none that could be added speaks it: the general advice.
assert.match(ask({ engines: [], code: 'zz', name: 'Zulu', lockedSupport }), /add a Deepgram key/);

console.log('voice-fit.js: ok');
