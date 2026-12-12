/**
 * Unit tests for the AI voice warning on the room setup page (portal/static/js/voice-fit.js).
 *
 * Run with: node tests/test_voice_fit.mjs
 */
import assert from 'node:assert/strict';

import { lockedVoiceBrandsFor, voiceProblem, withArticle } from '../portal/static/js/voice-fit.js';

const deepgram = { provider: 'deepgram', label: 'Deepgram Aura' };
const supertonic = { provider: 'supertonic', label: 'Supertonic (built in)' };
const support = { deepgram: ['fr', 'es'], supertonic: ['fr', 'es', 'hi'] };
const lockedSupport = { ElevenLabs: ['th', 'hi', 'fr'] };
const ask = (overrides) => voiceProblem({
  engines: [deepgram], selected: 'deepgram', support, lockedSupport: {}, code: 'fr', name: 'French', ...overrides,
});

assert.equal(withArticle('ElevenLabs'), 'an ElevenLabs');
assert.equal(withArticle('Deepgram'), 'a Deepgram');
assert.deepEqual(lockedVoiceBrandsFor(lockedSupport, 'th'), ['ElevenLabs']);
assert.deepEqual(lockedVoiceBrandsFor(lockedSupport, 'zz'), []);

// The chosen service speaks it: no warning.
assert.equal(ask({}), '');

// It is the chosen service that counts, not the first one: Deepgram cannot speak Hindi, Supertonic can.
assert.equal(ask({ engines: [deepgram, supertonic], selected: 'supertonic', code: 'hi', name: 'Hindi' }), '');
assert.match(ask({ engines: [deepgram, supertonic], selected: 'deepgram', code: 'hi', name: 'Hindi' }), /Deepgram Aura can't speak Hindi/);

// A service the event has no key for speaks it: name it and point to the API keys page.
{
  const text = ask({ code: 'th', name: 'Thai', lockedSupport });
  assert.match(text, /None of this event's voice services can speak Thai/);
  assert.match(text, /Add an ElevenLabs key on the event's API keys page/);
  assert.match(text, /AI captions or Interpreter/);
}

// Two such services share the sentence, and the article follows the first name.
assert.match(ask({ code: 'th', name: 'Thai', lockedSupport: { ElevenLabs: ['th'], Acme: ['th'] } }), /Add an ElevenLabs or Acme key/);
assert.match(ask({ code: 'th', name: 'Thai', lockedSupport: { Deepgram: ['th'] } }), /Add a Deepgram key/);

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

// No voice service is set up, and one the event could add speaks the language: name that service, not a
// Deepgram key that would not help (a review comment on this change).
{
  const text = ask({ engines: [], code: 'th', name: 'Thai', lockedSupport });
  assert.match(text, /no voice service is set up/);
  assert.match(text, /add an ElevenLabs key on the event's API keys page/);
  assert.doesNotMatch(text, /Deepgram/);
}

// No voice service is set up and none that could be added speaks it: the general advice.
assert.match(ask({ engines: [], code: 'zz', name: 'Zulu', lockedSupport }), /add a Deepgram or ElevenLabs key/);

console.log('voice-fit.js: ok');
