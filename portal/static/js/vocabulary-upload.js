// The native file input remains the only source for the multipart upload.
export function initVocabularyUpload(document = globalThis.document, window = globalThis.window) {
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
    if (!event.dataTransfer?.types.includes('Files')) return;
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
  window.addEventListener('pageshow', (event) => {
    if (!event.persisted) return;
    submitting = false;
    button.disabled = false;
  });
}
