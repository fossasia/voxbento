// Shared header disclosures: the user menu (#766) and the compact page
// navigation used on smaller screens (#647). Both close on Escape, outside
// clicks, and when focus or the viewport leaves them.

function initHeaderNav(header) {
  const toggle = header.querySelector('[data-app-nav-toggle]');
  const nav = document.getElementById(toggle?.getAttribute('aria-controls') || '');
  if (!toggle || !nav) return;

  header.classList.add('is-nav-ready');
  const compact = window.matchMedia('(max-width: 1400px)');
  const isOpen = () => toggle.getAttribute('aria-expanded') === 'true';

  function setOpen(open, { focusToggle = false } = {}) {
    toggle.setAttribute('aria-expanded', String(open));
    nav.classList.toggle('is-open', open);
    if (!open && focusToggle) toggle.focus();
  }

  toggle.addEventListener('click', () => setOpen(!isOpen()));

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && isOpen() && compact.matches) {
      event.preventDefault();
      setOpen(false, { focusToggle: true });
    }
  });

  document.addEventListener('click', (event) => {
    if (isOpen() && compact.matches && !header.contains(event.target)) setOpen(false);
  });

  header.addEventListener('focusout', (event) => {
    if (isOpen() && compact.matches && event.relatedTarget && !header.contains(event.relatedTarget)) {
      setOpen(false);
    }
  });

  nav.addEventListener('click', (event) => {
    if (compact.matches && event.target.closest?.('a')) setOpen(false);
  });

  const onViewportChange = (event) => {
    if (!event.matches) setOpen(false);
  };
  if (typeof compact.addEventListener === 'function') compact.addEventListener('change', onViewportChange);
  else compact.addListener(onViewportChange);
}

function initUserMenu(root) {
  const button = root.querySelector('[data-user-menu-button]');
  const menu = document.getElementById(button?.getAttribute('aria-controls') || '');
  if (!button || !menu) return;

  const isOpen = () => button.getAttribute('aria-expanded') === 'true';

  function setOpen(open, { focusButton = false } = {}) {
    button.setAttribute('aria-expanded', String(open));
    menu.hidden = !open;
    if (!open && focusButton) button.focus();
  }

  button.addEventListener('click', () => setOpen(!isOpen()));

  root.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && isOpen()) {
      event.preventDefault();
      setOpen(false, { focusButton: true });
    }
  });

  document.addEventListener('click', (event) => {
    if (isOpen() && !root.contains(event.target)) setOpen(false);
  });

  root.addEventListener('focusout', (event) => {
    if (isOpen() && event.relatedTarget && !root.contains(event.relatedTarget)) setOpen(false);
  });
}

document.querySelectorAll('.app-header').forEach(initHeaderNav);
document.querySelectorAll('[data-user-menu]').forEach(initUserMenu);
