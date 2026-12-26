// "From a YouTube stream" on the room page (#1087, plan 007).
//
// A guide over controls that already exist, never a second copy of them: while this choice is open it
// moves the Sign in with YouTube block (#youtube-connect) and the streaming-software card
// (#program-ingest) into its own slots, and puts both back where they were when another way of hearing
// the room is chosen. Every request is still made by those controls' own scripts (CSRF token, one-time
// stream key, relay outage confirmation, write-only destination); this file makes none.

const guide = document.getElementById('youtube-source');
const ingest = document.getElementById('program-ingest');
const connect = document.getElementById('youtube-connect');
const ingestSlot = guide?.querySelector('[data-youtube-ingest-slot]');
const connectSlot = guide?.querySelector('[data-youtube-account-slot]');
const routes = guide ? [...guide.querySelectorAll('input[name="youtube-route"]')] : [];
const audioChoices = [...document.querySelectorAll('input[name="audio_choice"]')];
// The fieldset holding the route options, and the message shown when the server offers none of them.
const routePicker = guide?.querySelector('.youtube-routes') || null;
const noRoutesNote = guide?.querySelector('[data-routes-none]') || null;

// The program-ingest mode each route stands for.
const routeModes = {multi: 'rtmps', forward: 'rtmps_relay'};
const modeRoutes = {rtmps: 'multi', rtmps_relay: 'forward'};
// The route the owner picked on this page; until then the route follows the room's saved source.
let chosenRoute = '';
// The room takes an RTMPS stream (either mode), as of the card's last status check.
let rtmpsActive = false;
// Program ingest is on for this server, as of the card's last status check (the browser-tab route needs it).
let ingestAvailable = true;
// The server offers no route at all, as of the last availability check.
let noRoutes = false;

// Comment markers remember where each moved block lives when this guide is closed.
function placeholder(node, name) {
  if (!node) return null;
  const marker = document.createComment(`${name} home`);
  node.parentNode.insertBefore(marker, node);
  return marker;
}

const ingestHome = placeholder(ingest, 'program-ingest');
const connectHome = placeholder(connect, 'youtube-connect');
const modePicker = ingest?.querySelector('.program-mode-picker');

function guideOpen() {
  return audioChoices.find(choice => choice.checked)?.value === 'youtube';
}

function selectedRoute() {
  return routes.find(route => route.checked)?.value || '';
}

function modeRadio(mode) {
  return ingest?.querySelector(`input[name="program-mode"][value="${mode}"]`) || null;
}

// The browser sender is refused while the room takes an RTMPS stream, so the tab route then also shows
// the streaming-software card, whose "Switch to the online meeting" stops that stream first.
function showRoutePanels(route) {
  const blocked = route === 'tab' && rtmpsActive;
  guide.querySelectorAll('[data-route-panel]').forEach(panel => {
    const routes = panel.dataset.routePanel.split(' ');
    // The "choose how" prompt means nothing when the server offers no route to choose.
    panel.hidden = !(routes.includes(route) || (blocked && routes.includes('multi'))) ||
      (noRoutes && panel.dataset.routePanel === '');
  });
  guide.querySelectorAll('[data-tab-blocked]').forEach(note => { note.hidden = !blocked; });
}

// Picks the card's mode for a route, the same as clicking it there; the tab route stands for no mode.
function selectMode(route) {
  const radio = modeRadio(routeModes[route]);
  if (radio && !radio.disabled && !radio.checked) {
    radio.checked = true;
    radio.dispatchEvent(new Event('change'));
  }
}

// Whether the guide was open at the last placement, so only a reopening reconciles the card's mode.
let wasOpen = guideOpen();

// Moves the shared blocks in or out. Inside the guide the route question replaces the card's own mode
// picker; outside it the card is exactly as before.
function place() {
  const open = guideOpen();
  // The owner may have changed the mode in the card while the guide was closed: the hidden picker must
  // follow the route the guide shows, or Enable would create a credential for another route.
  if (open && !wasOpen) selectMode(selectedRoute());
  wasOpen = open;
  if (connect && connectSlot && connectHome) {
    if (open && connect.parentNode !== connectSlot) connectSlot.appendChild(connect);
    if (!open && connect.parentNode === connectSlot) connectHome.parentNode.insertBefore(connect, connectHome.nextSibling);
  }
  if (ingest && ingestSlot && ingestHome) {
    if (open && ingest.parentNode !== ingestSlot) ingestSlot.appendChild(ingest);
    if (!open && ingest.parentNode === ingestSlot) ingestHome.parentNode.insertBefore(ingest, ingestHome.nextSibling);
  }
  if (modePicker) modePicker.hidden = open;
}

// Picking a route selects the matching mode in the streaming-software card, the same as clicking it
// there: nothing changes on the server until the owner creates a stream key in that card.
function applyRoute(route) {
  chosenRoute = route;
  showRoutePanels(route);
  selectMode(route);
}

// Follows each status check of the streaming-software card: until the owner picks a route here, the route
// is the one the room's saved source uses, the same rule the card applies to its own mode.
function followStatus(event) {
  const {enabled, mode, available} = event.detail || {};
  ingestAvailable = available !== false;
  rtmpsActive = Boolean(enabled && modeRoutes[mode]);
  if (!chosenRoute && enabled && modeRoutes[mode]) {
    const match = routes.find(route => route.value === modeRoutes[mode]);
    if (match) match.checked = true;
  }
  syncAvailability();
}

// A route the server cannot offer is not shown: the two RTMPS routes mirror the card's own radios, which its
// status poll keeps up to date, and the browser-tab route needs program ingest. A route that was chosen
// and then goes is unchosen, so the guide never shows setup steps for something it does not offer.
function syncAvailability() {
  routes.forEach(route => {
    const mode = routeModes[route.value];
    const unavailable = mode ? Boolean(modeRadio(mode)?.disabled) : !ingestAvailable;
    route.disabled = unavailable;
    const option = route.closest('.program-mode-option');
    if (option) option.hidden = unavailable;
    if (unavailable && route.checked) route.checked = false;
  });
  // A picked route is selected again once it comes back. So is a saved tab route, which no status mode names.
  const wanted = chosenRoute || (guide.dataset.initialRoute === 'tab' ? 'tab' : '');
  const back = routes.find(route => route.value === wanted);
  if (back && !back.disabled && !selectedRoute()) back.checked = true;
  // With no route on offer the picker would be an empty block, so it goes and a message says why.
  noRoutes = routes.length > 0 && routes.every(route => route.disabled);
  routePicker?.classList.toggle('is-empty', noRoutes);
  if (noRoutesNote) noRoutesNote.hidden = !noRoutes;
  showRoutePanels(selectedRoute());
}

if (guide) {
  const initial = guide.dataset.initialRoute;
  const start = routes.find(route => route.value === initial);
  if (start) {
    start.checked = true;
    // Until the card's first status check, show it in the mode the page was rendered for. Setting the
    // radio without a change event leaves the card free to follow the server's mode.
    const radio = modeRadio(routeModes[start.value]);
    if (radio && !radio.disabled) radio.checked = true;
  }
  ingestAvailable = !modeRadio('whip')?.disabled;
  showRoutePanels(selectedRoute());
  ingest?.addEventListener('program-ingest:status', followStatus);

  routes.forEach(route => route.addEventListener('change', () => {
    applyRoute(route.value);
    syncAvailability();
  }));
  audioChoices.forEach(choice => choice.addEventListener('change', place));
  place();
  syncAvailability();
  if (typeof MutationObserver === 'function') {
    const observer = new MutationObserver(syncAvailability);
    Object.values(routeModes).forEach(mode => {
      const radio = modeRadio(mode);
      if (radio) observer.observe(radio, {attributes: true, attributeFilter: ['disabled']});
    });
  }
}
