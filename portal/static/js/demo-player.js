/**
 * VoxBento landing page demo player.
 *
 * All HTML is pre-rendered in home.html. This module only attaches behaviour:
 * fetches the manifest for audio URLs, wires up play/pause and language
 * switching, and hooks up the hero audio selector. No innerHTML is ever set.
 */

const MANIFEST_URL = "/api/demo/manifest";
const POLL_MS = 3000;

/** @type {Map<string, HTMLAudioElement>} */
const audioEls = new Map();

/** @type {Map<string, {text: string, start_ms: number, end_ms: number}[]>} */
const langSegments = new Map();

/** @type {string|null} */
let activeCode = null;

/** @type {ReturnType<typeof setInterval>|null} */
let captionTimer = null;

/** @type {ReturnType<typeof setInterval>|null} */
let pollTimer = null;

/** @type {number} Monotonically increasing session ID for playback identity */
let playbackSession = 0;

// ---------------------------------------------------------------------------
// Boot
// ---------------------------------------------------------------------------

async function init() {
    const manifest = await fetchManifest();
    if (!manifest) return;

    if (manifest.status === "ready") {
        setupDemo(manifest);
    } else {
        startPolling();
    }
}

async function fetchManifest() {
    try {
        const res = await fetch(MANIFEST_URL);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return await res.json();
    } catch (err) {
        console.error("[demo-player] Manifest fetch failed:", err);
        return null;
    }
}

function startPolling() {
    // Loading overlay is shown by default in HTML; poll until ready.
    if (pollTimer) return;
    pollTimer = setInterval(async () => {
        const manifest = await fetchManifest();
        if (manifest && manifest.status === "ready") {
            clearInterval(pollTimer);
            pollTimer = null;
            setupDemo(manifest);
        }
    }, POLL_MS);
}

// ---------------------------------------------------------------------------
// Demo player setup
// ---------------------------------------------------------------------------

function setupDemo(manifest) {
    for (const lang of manifest.languages) {
        if (!audioEls.has(lang.code)) {
            const a = new Audio(lang.audio_url);
            a.preload = "auto";
            a.addEventListener("ended", () => {
                if (activeCode !== lang.code) return;
                if (!a.ended || !a.paused) return;
                if (a.duration && a.currentTime < a.duration - 0.5) return;
                if (a._playbackSession !== playbackSession) return;

                playbackSession++;
                setPlayState(false);
                stopCaptionTimer();
            });
            audioEls.set(lang.code, a);
        }
        langSegments.set(lang.code, lang.segments || []);
    }

    // Swap loading state → player.
    document.getElementById("demo-loading")?.classList.add("hidden");
    document.getElementById("demo-player")?.classList.remove("hidden");

    // Language buttons (both desktop full labels and mobile short codes).
    document.querySelectorAll("[data-demo-lang]").forEach((btn) => {
        btn.addEventListener("click", () => switchLang(btn.dataset.demoLang));
    });

    // Desktop play/pause.
    document.getElementById("demo-play-btn")?.addEventListener("click", togglePlay);
    // Mobile play/pause.
    document.getElementById("demo-play-btn-mobile")?.addEventListener("click", togglePlay);

    // Hero audio toggle (the pill toggle button in the hero card).
    document.getElementById("hero-audio-toggle")?.addEventListener("click", (e) => {
        e.preventDefault(); // Prevent default checkbox toggle so JS controls state
        if (isPlaying()) {
            const audio = audioEls.get(activeCode);
            if (audio) pauseActiveAudio(audio);
        } else {
            const code = activeCode ?? (manifest.languages[0]?.code);
            if (!code) return;
            activeCode = code;
            activateLangButton(code);
            const audio = audioEls.get(code);
            if (!audio) return;
            playActiveAudio(audio, true);
        }
    });

    // Activate first language.
    if (manifest.languages.length > 0) {
        activeCode = manifest.languages[0].code;
        activateLangButton(activeCode);
    }

    setupHeroSelector();
}

// ---------------------------------------------------------------------------
// Language switching
// ---------------------------------------------------------------------------

function switchLang(code) {
    if (!audioEls.has(code)) return;

    const wasPlaying = isPlaying();
    const currentTime = activeCode ? (audioEls.get(activeCode)?.currentTime ?? 0) : 0;

    const prevAudio = audioEls.get(activeCode);
    if (prevAudio) {
        playbackSession++;
        prevAudio.pause();
    }
    activeCode = code;
    activateLangButton(code);

    const audio = audioEls.get(code);
    if (!audio) return;
    audio.currentTime = currentTime;
    if (wasPlaying) {
        playActiveAudio(audio, false);
    }
}

function activateLangButton(code) {
    document.querySelectorAll("[data-demo-lang]").forEach((btn) => {
        btn.classList.toggle("is-active", btn.dataset.demoLang === code);
    });

    document.querySelectorAll("[data-hero-lang]").forEach((btn) => {
        const isActive = btn.dataset.heroLang === code;
        btn.classList.toggle("is-active", isActive);
        const check = btn.querySelector(".hero-check");
        if (check) check.style.opacity = isActive ? "1" : "0";
    });
}

// ---------------------------------------------------------------------------
// Playback
// ---------------------------------------------------------------------------

function playActiveAudio(audio, resetTime = false) {
    if (resetTime || audio.ended || (audio.duration && audio.currentTime >= audio.duration)) {
        audio.currentTime = 0;
    }
    const session = ++playbackSession;
    audio._playbackSession = session;
    const playPromise = audio.play();
    if (playPromise !== undefined) {
        playPromise.catch((err) => {
            console.error("[demo-player] play failed:", err);
            if (session === playbackSession) {
                playbackSession++;
                setPlayState(false);
                stopCaptionTimer();
            }
        });
    }
    setPlayState(true);
    startCaptionTimer(audio);
}

function pauseActiveAudio(audio) {
    playbackSession++;
    audio.pause();
    setPlayState(false);
    stopCaptionTimer();
}

function togglePlay() {
    if (!activeCode) return;
    const audio = audioEls.get(activeCode);
    if (!audio) return;

    if (isPlaying()) {
        pauseActiveAudio(audio);
    } else {
        playActiveAudio(audio);
    }
}

function isPlaying() {
    if (!activeCode) return false;
    return !(audioEls.get(activeCode)?.paused ?? true);
}

function setPlayState(playing) {
    // Desktop
    document.getElementById("demo-play-icon")?.classList.toggle("hidden", playing);
    document.getElementById("demo-pause-icon")?.classList.toggle("hidden", !playing);
    // Mobile
    document.getElementById("demo-play-icon-mobile")?.classList.toggle("hidden", playing);
    document.getElementById("demo-pause-icon-mobile")?.classList.toggle("hidden", !playing);
    // Waveforms
    const waveform = document.getElementById("demo-waveform");
    if (waveform) waveform.style.opacity = playing ? "1" : "0";
    const waveformMobile = document.getElementById("demo-waveform-mobile");
    if (waveformMobile) waveformMobile.style.opacity = playing ? "1" : "0";
    // Hero toggle pill — set checkbox state to trigger CSS animation
    const toggleInput = document.getElementById("hero-audio-toggle-input");
    if (toggleInput) {
        toggleInput.checked = playing;
    }
}

function startCaptionTimer(audio) {
    stopCaptionTimer();
    const captionEl = document.getElementById("demo-caption");
    const captionMobile = document.getElementById("demo-caption-mobile");
    if (!captionEl && !captionMobile) return;
    captionTimer = setInterval(() => {
        const tMs = audio.currentTime * 1000;
        const segs = langSegments.get(activeCode) ?? [];
        const seg = segs.find((s) => tMs >= s.start_ms && tMs < s.end_ms);
        const text = seg ? seg.text : "";
        if (captionEl) captionEl.textContent = text;
        if (captionMobile) captionMobile.textContent = text || "VoxBento translating live\u2026";
    }, 150);
}

function stopCaptionTimer() {
    if (captionTimer !== null) {
        clearInterval(captionTimer);
        captionTimer = null;
    }
}

// ---------------------------------------------------------------------------
// Hero audio selector
// ---------------------------------------------------------------------------

function setupHeroSelector() {
    document.querySelectorAll("[data-hero-lang]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const code = btn.dataset.heroLang;
            if (!audioEls.has(code)) return;

            const wasPlaying = isPlaying();
            switchLang(code);
            if (!wasPlaying) {
                const audio = audioEls.get(code);
                if (audio) playActiveAudio(audio, true);
            }
        });
    });
}

document.addEventListener("DOMContentLoaded", init);
