// Room page (owner view): tabs, the room audio chooser and the AI settings pickers.
// Values the page needs come from data attributes on #room-detail (no inline script).

import { bindModelFilter } from './model-filter.js';
import { initTabs } from './tabs.js';

const root = document.getElementById('room-detail');

// ── Tabs ────────────────────────────────────────────────────────────────────────────
// Shared with the booth page (tabs.js). The open tab is remembered per room, so saving
// a setting (which reloads the page) returns to the same tab.

function openingRoomTab(hash) {
  const params = new URLSearchParams(window.location.search);
  let initial = hash;
  // Back from a vocabulary upload: show the result where it was uploaded.
  if (!initial && [...params.keys()].some((key) => key.startsWith('vocab'))) initial = 'ai';
  // Older links used other tab names.
  initial = { source: 'audio', captions: 'ai' }[initial] || initial;
  // Back from room setup: show the saved languages and the next steps.
  if (params.has('created') || params.has('updated')) initial = 'overview';
  return initial;
}

// ── Room audio ──────────────────────────────────────────────────────────
// One way of hearing the room is shown at a time. Choosing one only changes what is
// shown; each source's own buttons connect or disconnect it.

function initAudioChooser() {
  const chooser = document.querySelector('[data-audio-chooser]');
  if (!chooser) return;
  const radios = [...chooser.querySelectorAll('input[name="audio_choice"]')];
  const panels = [...document.querySelectorAll('[data-audio-panel]')];

  function sync() {
    const choice = radios.find((r) => r.checked)?.value || '';
    panels.forEach((panel) => { panel.hidden = panel.dataset.audioPanel !== choice; });
  }

  radios.forEach((radio) => radio.addEventListener('change', sync));
  sync();
}

// ── AI settings ─────────────────────────────────────────────────────────

function initAiSettings() {
  const speechProvider = document.getElementById('floor_transcription_provider');
  const speechModel = document.getElementById('floor_transcription_model');
  const modelDetails = speechModel?.closest('details');
  bindModelFilter(speechProvider, speechModel, 'provider', (visible) => {
    if (modelDetails) modelDetails.hidden = visible.length < 2;
  });

  const transProvider = document.getElementById('floor_translation_provider');
  const transModel = document.getElementById('floor_translation_model');
  if (transProvider && transModel) {
    const savedProvider = transProvider.value;
    const savedModel = root.dataset.initialTranslationModel || '';
    const localNote = document.querySelector('[data-local-translation-note]');
    let catalog = null;
    let loads = 0;

    async function loadModels() {
      const load = ++loads;
      const provider = transProvider.value;
      if (localNote) localNote.hidden = provider !== 'local';
      transModel.replaceChildren(new Option('Recommended for this service', ''));
      if (!provider) return;
      try {
        // Only a list that loaded is kept, so a failed load tries again on the next change.
        if (!catalog) {
          const res = await fetch('/api/admin/providers/translation/models');
          if (res.ok) catalog = await res.json();
          else console.error('Could not load translation models', res.status);
        }
      } catch (err) {
        console.error('Could not load translation models', err);
      }
      // The service may have changed while the list was loading; only the latest call fills the list.
      if (load !== loads) return;
      const listed = catalog?.[provider];
      const models = [...(listed || [])];
      const keep = provider === savedProvider ? savedModel : '';
      // Cloud services accept any model name, but a self-hosted or LibreTranslate model must be on the
      // server's list. If the list didn't load, keep the saved model and let the server check it on save.
      const mustBeListed = (provider === 'self_hosted' || provider === 'libretranslate') && Boolean(listed);
      if (keep && !models.includes(keep) && !mustBeListed) models.unshift(keep);
      models.forEach((model) => transModel.append(new Option(model, model, false, model === keep)));
    }

    transProvider.addEventListener('change', loadModels);
    loadModels();
  }

  const ttsProvider = document.getElementById('floor_tts_provider');
  if (ttsProvider) {
    const voiceGroup = document.getElementById('tts_voice_group');
    const deepgramHelp = document.getElementById('tts_provider_help_deepgram');
    const elevenlabsHelp = document.getElementById('tts_provider_help_elevenlabs');
    const syncVoice = () => {
      const supertonic = ttsProvider.value === 'supertonic';
      if (voiceGroup) voiceGroup.hidden = !supertonic;
      if (deepgramHelp) deepgramHelp.hidden = ttsProvider.value !== 'deepgram';
      if (elevenlabsHelp) elevenlabsHelp.hidden = ttsProvider.value !== 'elevenlabs';
    };
    ttsProvider.addEventListener('change', syncVoice);
    syncVoice();
  }
}

if (root) {
  initTabs({
    name: 'room',
    storageKey: `voxbento:room-tab:${root.dataset.roomId}`,
    resolveInitial: openingRoomTab,
    fallback: 'overview',
  });
}
// The native file input remains the only source for the multipart upload.
function initVocabularyUpload() {
  const input = document.getElementById('vocabulary_file');
  if (!input) return;
  const form = document.getElementById('vocabulary-upload');
  const filename = document.getElementById('vocabulary-filename');
  const error = document.getElementById('vocabulary-error');
  const button = form.querySelector('button[type="submit"]');
  let dragDepth = 0;
  let submitting = false;

  function validate(files) {
    let message = '';
    if (files.length !== 1) message = 'Choose one CSV file at a time.';
    else if (!files[0].name.toLowerCase().endsWith('.csv')) message = 'Glossary uploads must be CSV files.';
    // Match the existing server limit; MIME types vary between browsers and spreadsheet apps.
    else if (files[0].size > 2_000_000) message = 'Glossary CSV files must be 2 MB or smaller.';
    error.textContent = message;
    error.hidden = !message;
    input.setCustomValidity(message);
    input.setAttribute('aria-invalid', String(Boolean(message)));
    filename.textContent = message ? '' : `Selected: ${files[0].name}`;
    if (message) input.value = '';
    return !message;
  }

  function resetDrag() {
    dragDepth = 0;
    form.classList.remove('is-dragging');
  }

  input.addEventListener('change', () => validate(input.files));
  document.getElementById('vocabulary-drop-hint').hidden = false;
  form.addEventListener('dragenter', (event) => {
    if (!event.dataTransfer?.types.includes('Files')) return;
    event.preventDefault();
    dragDepth += 1;
    form.classList.add('is-dragging');
  });
  form.addEventListener('dragover', (event) => {
    if (!event.dataTransfer?.types.includes('Files')) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
  });
  form.addEventListener('dragleave', () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) resetDrag();
  });
  form.addEventListener('drop', (event) => {
    event.preventDefault();
    resetDrag();
    if (submitting) return;
    const files = event.dataTransfer.files;
    if (validate(files)) input.files = files;
  });
  form.addEventListener('submit', (event) => {
    if (submitting || !validate(input.files)) {
      event.preventDefault();
      return;
    }
    submitting = true;
    button.disabled = true;
  });
}

initAudioChooser();
initAiSettings();
initVocabularyUpload();
