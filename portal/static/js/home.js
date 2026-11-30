document.addEventListener("DOMContentLoaded", () => {
  const capabilities = [
    "Interpretation",
    "Live Translation",
    "AI Captions",
    "Speech-to-Text",
    "Text-to-Speech",
    "Voice Translation",
    "Real-Time Transcription",
    "Multilingual Subtitles",
    "AI Dubbing",
    "Meeting Translation",
    "Conference Interpretation",
    "Voice Cloning",
    "Accessibility Services",
    "Audio Translation",
  ];

  const audiences = [
    "Enterprise",
    "Global Teams",
    "Meetings",
    "Webinars",
    "Conferences",
    "Events",
    "Town Halls",
    "Training Programs",
    "Customer Support",
    "Sales Teams",
    "Healthcare Organizations",
    "Educational Institutions",
    "Government Agencies",
    "International Summits",
    "Hybrid Events",
  ];

  const prefersReducedMotion = window.matchMedia(
    "(prefers-reduced-motion: reduce)"
  ).matches;

  function setupRotator(containerId, words, interval) {
    const container = document.getElementById(containerId);
    if (!container) return;

    let currentIndex = 0;

    setInterval(() => {
      container.classList.add(prefersReducedMotion ? "is-hidden" : "is-exiting");

      setTimeout(() => {
        currentIndex = (currentIndex + 1) % words.length;
        container.innerText = words[currentIndex];

        if (!prefersReducedMotion) {
          container.classList.remove("is-exiting");
          container.classList.add("is-entering");
        }

        void container.offsetWidth;

        container.classList.remove("is-hidden", "is-entering");
      }, 700);
    }, interval);
  }

  function setupNavbarShadow() {
    const navbar = document.getElementById("navbar");
    if (!navbar) return;

    const updateNavbar = () => {
      navbar.classList.toggle("is-scrolled", window.scrollY > 20);
    };

    updateNavbar();
    window.addEventListener("scroll", updateNavbar);
  }

  if (document.getElementById("rotator-capability")) {
    setupRotator("rotator-capability", capabilities, 3500);
  }

  if (document.getElementById("rotator-audience")) {
    setTimeout(() => {
      setupRotator("rotator-audience", audiences, 3500);
    }, 1750);
  }

  setupNavbarShadow();

  // Mobile navigation menu
  const menuBtn = document.getElementById("mobile-menu-btn");
  const mobileMenu = document.getElementById("mobile-menu");
  const iconOpen = document.getElementById("menu-icon-open");
  const iconClose = document.getElementById("menu-icon-close");

  function closeMobileMenu() {
    if (!menuBtn || !mobileMenu) return;

    menuBtn.setAttribute("aria-expanded", "false");
    mobileMenu.classList.add("hidden");
    iconOpen?.classList.remove("hidden");
    iconClose?.classList.add("hidden");
  }

  function toggleMobileMenu() {
    if (!menuBtn || !mobileMenu) return;

    const isExpanded = menuBtn.getAttribute("aria-expanded") === "true";
    menuBtn.setAttribute("aria-expanded", String(!isExpanded));
    mobileMenu.classList.toggle("hidden");
    iconOpen?.classList.toggle("hidden");
    iconClose?.classList.toggle("hidden");
  }

  menuBtn?.addEventListener("click", toggleMobileMenu);
  document.querySelectorAll(".mobile-nav-link").forEach((link) => {
    link.addEventListener("click", closeMobileMenu);
  });

  document.getElementById("mobile-request-demo-btn")?.addEventListener("click", () => {
    closeMobileMenu();
  });

  document.querySelectorAll(".home-solution-slot").forEach((slot) => {
    slot.addEventListener("click", () => {
      if (window.innerWidth < 1024) {
        slot.querySelector(".solution-card")?.classList.toggle("rotate-active");
      }
    });
  });

});
