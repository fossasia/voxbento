// User menu in the shared header (#766): a disclosure button that shows the
// person's links. Closes on Escape, on a click outside and when focus leaves it.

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

document.querySelectorAll('[data-user-menu]').forEach(initUserMenu);


// Responsive primary navigation (#647).
function initPrimaryNavigation(button) {
  const nav = document.getElementById(button.getAttribute('aria-controls') || '');
  if (!nav) return;

  function setOpen(open, { focusFirstLink = false } = {}) {
    button.setAttribute('aria-expanded', String(open));
    button.setAttribute('aria-label', open ? 'Close navigation' : 'Open navigation');
    nav.classList.toggle('is-open', open);
    if (!open) {
      nav.querySelectorAll('a').forEach((link) => link.removeAttribute('tabindex'));
    }
    if (focusFirstLink && open) nav.querySelector('a')?.focus();
  }

  button.addEventListener('click', () => {
    setOpen(button.getAttribute('aria-expanded') !== 'true');
  });

  button.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && button.getAttribute('aria-expanded') === 'true') {
      event.preventDefault();
      setOpen(false);
      button.focus();
    }
  });

  nav.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && button.getAttribute('aria-expanded') === 'true') {
      event.preventDefault();
      setOpen(false);
      button.focus();
    }
  });

  document.addEventListener('click', (event) => {
    if (button.getAttribute('aria-expanded') === 'true'
        && !button.contains(event.target)
        && !nav.contains(event.target)) {
      setOpen(false);
    }
  });

  nav.addEventListener('click', (event) => {
    if (event.target.closest('a')) setOpen(false);
  });

  const desktopQuery = window.matchMedia('(min-width: 768px)');
  desktopQuery.addEventListener('change', (event) => {
    setOpen(false);
    nav.classList.remove('is-open');
  });
}

document.querySelectorAll('[data-app-nav-toggle]').forEach(initPrimaryNavigation);
