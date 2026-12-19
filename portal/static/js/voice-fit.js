// Why an AI voice cannot be offered for a language with the voice services an event has. The logic lives here,
// apart from the room setup page, so it can be tested without a DOM.

// "an ElevenLabs", "a Deepgram": the article that goes with a service name.
export const withArticle = (phrase) => (/^[aeiou]/i.test(phrase) ? `an ${phrase}` : `a ${phrase}`);

// The services the event has no key for yet that can speak this language, by name.
export const lockedVoiceBrandsFor = (lockedSupport, code) => Object.entries(lockedSupport)
  .filter(([, codes]) => codes.includes(code))
  .map(([brand]) => brand);

// The warning for one language, or '' when the chosen voice service can speak it.
//   engines: the voice services the event can use now, as {provider, label}
//   selected: the provider chosen on the page
//   support: the languages each of those services speaks, by provider
//   lockedSupport: the languages each service the event has no key for speaks, by name
export function voiceProblem({ engines, selected, support, lockedSupport, code, name }) {
  const speaks = (provider) => (support[provider] || []).includes(code);
  const unlockable = lockedVoiceBrandsFor(lockedSupport, code);
  const keyHint = unlockable.length
    ? `add ${withArticle(unlockable.join(' or '))} key on the event's API keys page`
    : '';
  if (!engines.length) {
    if (keyHint) {
      return `AI voice isn't available for ${name} yet: no voice service is set up. Choose AI captions, or ${keyHint}.`;
    }
    return `AI voice isn't available for this event yet: no voice service is set up. Choose AI captions, or add a Deepgram or ElevenLabs key on the event's API keys page.`;
  }
  const chosen = engines.find((e) => e.provider === selected) || engines[0];
  if (speaks(chosen.provider)) return '';
  const others = engines.filter((e) => e !== chosen && speaks(e.provider));
  if (others.length) {
    return `${chosen.label} can't speak ${name}. Choose AI captions, or switch the voice to ${others[0].label} under AI services in the review step.`;
  }
  if (keyHint) {
    return `None of this event's voice services can speak ${name}. Add ${withArticle(unlockable.join(' or '))} key on the event's API keys page, or choose AI captions or Interpreter.`;
  }
  return `AI voice isn't supported for ${name} yet. None of this event's voice services can speak it. Choose AI captions so listeners can read ${name}, or Interpreter.`;
}
