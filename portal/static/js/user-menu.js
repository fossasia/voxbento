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
  const header = button.closest('.app-header');
  if (!nav || !header) return;

  const isOpen = () => button.getAttribute('aria-expanded') === 'true';

  function setOpen(open) {
    button.setAttribute('aria-expanded', String(open));
    button.setAttribute('aria-label', open ? 'Close navigation' : 'Open navigation');
    nav.classList.toggle('is-open', open);
  }

  button.addEventListener('click', () => setOpen(!isOpen()));

  function closeOnEscape(event) {
    if (event.key === 'Escape' && isOpen()) {
      event.preventDefault();
      setOpen(false);
      button.focus();
    }
  }

  // Listen at document scope so Escape still works if a panel-padding click moves focus to body.
  document.addEventListener('keydown', closeOnEscape);

  // A pointer press on non-focusable panel padding can move focus to the body.
  // Track that interaction so the resulting null relatedTarget does not collapse the menu.
  let pointerDownInsideNav = false;
  nav.addEventListener('pointerdown', () => {
    pointerDownInsideNav = true;
  });
  document.addEventListener('pointerup', () => {
    pointerDownInsideNav = false;
  });
  document.addEventListener('pointercancel', () => {
    pointerDownInsideNav = false;
  });

  // Keep the disclosure open while focus moves between its toggle and links.
  header.addEventListener('focusout', (event) => {
    if (!isOpen()) return;
    const nextFocus = event.relatedTarget;
    if (pointerDownInsideNav && !nextFocus) return;
    if (nextFocus && (button.contains(nextFocus) || nav.contains(nextFocus))) return;
    setOpen(false);
  });

  document.addEventListener('click', (event) => {
    if (isOpen()
        && !button.contains(event.target)
        && !nav.contains(event.target)) {
      setOpen(false);
    }
  });

  nav.addEventListener('click', (event) => {
    if (event.target instanceof Element && event.target.closest('a')) {
      setOpen(false);
    }
  });

  const desktopQuery = window.matchMedia('(min-width: 768px)');
  desktopQuery.addEventListener('change', (event) => {
    const activeElement = document.activeElement;
    const toggleHadFocus = button.contains(activeElement);
    const navHadFocus = nav.contains(activeElement);

    setOpen(false);
    if (event.matches && toggleHadFocus) {
      nav.querySelector('a')?.focus();
    } else if (!event.matches && navHadFocus) {
      button.focus();
    }
  });

  // CSS keeps the links visible until all disclosure handlers are ready.
  header.classList.add('has-js-primary-nav');
}

document.querySelectorAll('[data-app-nav-toggle]').forEach(initPrimaryNavigation);
