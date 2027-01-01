const modal = document.getElementById("demo-modal");
const form = document.getElementById("demo-request-form");
const step1 = document.getElementById("demo-step-1");
const step2 = document.getElementById("demo-step-2");
const submitButton = document.getElementById("demo-submit-btn");
const submitLabel = submitButton?.querySelector("span");
const spinner = document.getElementById("demo-spinner");
const successAlert = document.getElementById("demo-success");
const errorAlert = document.getElementById("demo-error");

let demoStep = 1;
let lastFocusedElement = null;
let modalSession = 0;
let successCloseTimer = null;
let successReloadTimer = null;

const stepTwoFields = ["demo-firstname", "demo-lastname", "demo-phone", "demo-company", "demo-country", "demo-language"];
const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not([disabled])",
  "input:not([disabled]):not([type='hidden'])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "[tabindex]:not([tabindex='-1'])",
].join(", ");

function isModalOpen() {
  return Boolean(modal?.classList.contains("is-open"));
}

function isElementVisible(element) {
  return Boolean(element) && element.isConnected !== false && !element.hidden && !element.closest?.(".hidden");
}

function clearSuccessTimers() {
  if (successCloseTimer !== null) {
    clearTimeout(successCloseTimer);
    successCloseTimer = null;
  }
  if (successReloadTimer !== null) {
    clearTimeout(successReloadTimer);
    successReloadTimer = null;
  }
}

function getFocusableElements() {
  if (!modal || typeof modal.querySelectorAll !== "function") return [];
  return [...modal.querySelectorAll(FOCUSABLE_SELECTOR)].filter(
    (element) => !element.disabled && !element.hidden && !element.closest?.(".is-hidden"),
  );
}

function fieldValue(id) {
  return document.getElementById(id)?.value ?? "";
}

function setStepTwoRequirements(required) {
  stepTwoFields.forEach((id) => {
    const element = document.getElementById(id);
    if (element) {
      element.required = required;
    }
  });
}

function openDemoModal() {
  if (!modal) return;

  clearSuccessTimers();
  modalSession += 1;
  if (!isModalOpen()) {
    lastFocusedElement = document.activeElement || null;
  }
  modal.classList.add("is-open");
  modal.setAttribute("aria-hidden", "false");
  document.body.classList.add("demo-modal-no-scroll");
  demoStep = 1;
  setStepTwoRequirements(false);
  step1?.classList.remove("is-hidden");
  step2?.classList.add("is-hidden");
  successAlert?.classList.remove("is-visible");
  errorAlert?.classList.remove("is-visible");
  submitButton?.classList.remove("is-hidden");
  if (submitButton) submitButton.disabled = false;
  spinner?.classList.remove("is-active");
  if (submitLabel) submitLabel.textContent = "Continue";
  const initialFocus = document.getElementById("demo-email") || getFocusableElements()[0];
  initialFocus?.focus?.();
}

function hideDemoModal({ invalidateSession = true } = {}) {
  if (!modal || !isModalOpen()) return;

  if (invalidateSession) {
    clearSuccessTimers();
    modalSession += 1;
  }
  modal.classList.remove("is-open");
  modal.setAttribute("aria-hidden", "true");
  document.body.classList.remove("demo-modal-no-scroll");
  const opener = lastFocusedElement;
  lastFocusedElement = null;
  if (isElementVisible(opener) && typeof opener.focus === "function") {
    opener.focus();
    return;
  }
  const mobileMenuBtn = document.getElementById("mobile-menu-btn");
  if (isElementVisible(mobileMenuBtn) && typeof mobileMenuBtn.focus === "function") {
    mobileMenuBtn.focus();
  }
}

function closeDemoModal() {
  hideDemoModal({ invalidateSession: true });
}

function showStepTwo() {
  demoStep = 2;
  step1?.classList.add("is-hidden");
  step2?.classList.remove("is-hidden");
  setStepTwoRequirements(true);
  if (submitLabel) submitLabel.textContent = "Submit Request";
  document.getElementById("demo-firstname")?.focus?.();
}

function handleModalKeydown(event) {
  if (!isModalOpen()) return;

  if (event.key === "Escape") {
    event.preventDefault();
    closeDemoModal();
    return;
  }

  if (event.key !== "Tab") return;

  const focusables = getFocusableElements();
  if (focusables.length === 0) {
    event.preventDefault();
    return;
  }
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const active = document.activeElement;
  if (event.shiftKey) {
    if (active === first || !focusables.includes(active)) {
      event.preventDefault();
      last.focus?.();
    }
  } else if (active === last || !focusables.includes(active)) {
    event.preventDefault();
    first.focus?.();
  }
}

const DEMO_REQUEST_TIMEOUT_MS = 15000;

async function submitDemoRequest() {
  if (!submitButton) return;

  const session = modalSession;
  submitButton.disabled = true;
  spinner?.classList.add("is-active");
  errorAlert?.classList.remove("is-visible");

  const data = {
    email: fieldValue("demo-email"),
    firstName: fieldValue("demo-firstname"),
    lastName: fieldValue("demo-lastname"),
    phoneNumber: `${fieldValue("demo-phonecode")} ${fieldValue("demo-phone")}`,
    companyName: fieldValue("demo-company"),
    country: fieldValue("demo-country"),
    industry: fieldValue("demo-industry"),
    companySize: fieldValue("demo-size"),
    languageSupport: fieldValue("demo-language"),
  };

  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), DEMO_REQUEST_TIMEOUT_MS);

  try {
    const response = await fetch("/api/request-demo", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
      signal: controller.signal,
    });
    const result = await response.json();
    if (session !== modalSession || !isModalOpen()) return;

    if (result.ok) {
      step2?.classList.add("is-hidden");
      submitButton.classList.add("is-hidden");
      successAlert?.classList.add("is-visible");
      const closeBtn = modal?.querySelector?.("button[data-demo-modal-close]") || getFocusableElements()[0];
      closeBtn?.focus?.();
      clearSuccessTimers();
      successCloseTimer = setTimeout(() => {
        successCloseTimer = null;
        if (session === modalSession) hideDemoModal({ invalidateSession: false });
      }, 3000);
      successReloadTimer = setTimeout(() => {
        successReloadTimer = null;
        if (session === modalSession) window.location.reload();
      }, 3200);
      return;
    }

    if (errorAlert) {
      errorAlert.textContent = result.detail || "Oops! Something went wrong. Please try again.";
      errorAlert.classList.add("is-visible");
    }
  } catch (error) {
    console.error("[demo-modal] Demo request failed:", error);
    if (session === modalSession && isModalOpen() && errorAlert) {
      const message = error instanceof DOMException && error.name === "AbortError"
        ? "The request timed out. Please try again."
        : "Oops! Something went wrong. Please try again.";
      errorAlert.textContent = message;
      errorAlert.classList.add("is-visible");
    }
  } finally {
    clearTimeout(timeoutId);
    if (session === modalSession) {
      submitButton.disabled = false;
      spinner?.classList.remove("is-active");
    }
  }
}

document.querySelectorAll("[data-demo-modal-open]").forEach((trigger) => {
  trigger.addEventListener("click", openDemoModal);
});
document.querySelectorAll("[data-demo-modal-close]").forEach((trigger) => {
  trigger.addEventListener("click", closeDemoModal);
});
document.addEventListener("keydown", handleModalKeydown);
form?.addEventListener("submit", (event) => {
  event.preventDefault();
  if (demoStep === 1) {
    showStepTwo();
    return;
  }
  void submitDemoRequest();
});
