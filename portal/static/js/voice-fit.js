// Why an AI voice cannot be offered for a language with the voice services an event has, kept apart
// from the room setup page so it can be tested without a DOM.

// "A", "A and B", "A, B and C".
export function listNames(names) {
  if (names.length < 2) return names.join('');
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}

// The warning for one language, or '' when the chosen voice service can speak it.
//   engines: the voice services the event can use now, as {provider, label}
//   selected: the provider chosen on the page
//   support: the languages each of those services speaks, by provider
//   lockedSupport: the languages each service the event has no key for speaks, by name
export function voiceProblem({ engines, selected, support, lockedSupport, code, name }) {
  const speaks = (provider) => (support[provider] || []).includes(code);
  // Services the event could add a key for that do speak this language.
  const addable = Object.keys(lockedSupport).filter((brand) => (lockedSupport[brand] || []).includes(code));
  const addKey = `${listNames(addable)} can speak ${name}: add ${addable.length > 1 ? 'a key' : 'its key'} on the event's API keys page.`;
  const captions = `choose AI captions so listeners can read ${name}, or Interpreter`;

  if (!engines.length) {
    if (addable.length) {
      return `AI voice isn't available for this event yet: no voice service is set up. ${addKey} Until then, ${captions}.`;
    }
    return `AI voice isn't available for this event yet: no voice service is set up. Choose AI captions, or add a Deepgram key on the event's API keys page.`;
  }
  const chosen = engines.find((e) => e.provider === selected) || engines[0];
  if (speaks(chosen.provider)) return '';
  const others = engines.filter((e) => e !== chosen && speaks(e.provider));
  if (others.length) {
    return `${chosen.label} can't speak ${name}. Choose AI captions, or switch the voice to ${others[0].label} under AI services in the review step.`;
  }
  if (addable.length) {
    return `AI voice for ${name} isn't supported by the voice services set up for this event. ${addKey} Until then, ${captions}.`;
  }
  return `AI voice isn't supported for ${name} yet. None of the voice services this server offers can speak it. Choose AI captions so listeners can read ${name}, or Interpreter.`;
}
