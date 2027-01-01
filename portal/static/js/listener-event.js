import { createDeliveryQueue } from './program-delivery.js';
import { createSpeechDeliveryQueue } from './streaming-delivery.js';

const captionDelivery = createDeliveryQueue();
const speechDelivery = createSpeechDeliveryQueue();

var captionsContainer = document.getElementById("captions-container");
var toggleCaptionsBtn = document.getElementById("toggle-captions-btn");
var captionsFocusBtn = document.getElementById("captions-focus-btn");
var captionsFocusReturnTarget = null;
var captionsWasMinimized = false;
var captionsFocusInertElements = [];
var captionsFocusScrollPosition = null;
var captionsFocusPointerScrollPosition = null;
toggleCaptionsBtn.addEventListener("click", function () {
  var hidden = captionsContainer.classList.toggle("minimized");
  toggleCaptionsBtn.textContent = hidden ? "Show" : "Hide";
  toggleCaptionsBtn.setAttribute("aria-expanded", String(!hidden));
  if (!hidden) scrollCaptionsToLatest();
});

function setCaptionsFocusPageInert(active) {
  if (active) {
    captionsFocusInertElements = [];
    var current = captionsContainer;
    while (current && current !== document.body) {
      var parent = current.parentElement;
      if (!parent) break;
      Array.from(parent.children).forEach(function (sibling) {
        if (sibling !== current && !sibling.contains(captionsContainer)) {
          captionsFocusInertElements.push({ element: sibling, inert: sibling.inert });
          sibling.inert = true;
        }
      });
      current = parent;
    }
    return;
  }

  captionsFocusInertElements.forEach(function (item) {
    item.element.inert = item.inert;
  });
  captionsFocusInertElements = [];
}

function syncCaptionsFocusMode(active) {
  captionsContainer.classList.toggle("focus-mode", active);
  document.body.classList.toggle("listener-captions-focus", active);
  setCaptionsFocusPageInert(active);
  captionsFocusBtn.setAttribute("aria-pressed", String(active));
  captionsFocusBtn.setAttribute(
    "aria-label",
    active ? "Exit captions-only full screen" : "Enter captions-only full screen",
  );
  captionsFocusBtn.textContent = active ? "Exit full screen" : "Full screen";
  if (!active) {
    captionsContainer.classList.toggle("minimized", captionsWasMinimized);
    toggleCaptionsBtn.textContent = captionsWasMinimized ? "Show" : "Hide";
    toggleCaptionsBtn.setAttribute("aria-expanded", String(!captionsWasMinimized));
    if (captionsFocusReturnTarget && typeof captionsFocusReturnTarget.focus === "function") {
      captionsFocusReturnTarget.focus({ preventScroll: true });
    }
    if (captionsFocusScrollPosition) {
      window.scrollTo(captionsFocusScrollPosition.x, captionsFocusScrollPosition.y);
    }
    captionsFocusReturnTarget = null;
    captionsFocusScrollPosition = null;
  }
}

async function enterCaptionsFocusMode() {
  if (captionsContainer.classList.contains("focus-mode")) return;

  captionsFocusReturnTarget = document.activeElement;
  captionsWasMinimized = captionsContainer.classList.contains("minimized");
  if (captionsWasMinimized) {
    captionsContainer.classList.remove("minimized");
    toggleCaptionsBtn.textContent = "Hide";
    toggleCaptionsBtn.setAttribute("aria-expanded", "true");
  }
  syncCaptionsFocusMode(true);
  scrollCaptionsToLatest();

  if (typeof captionsContainer.requestFullscreen === "function") {
    try {
      await captionsContainer.requestFullscreen();
      if (
        !captionsContainer.classList.contains("focus-mode") &&
        document.fullscreenElement === captionsContainer
      ) {
        await document.exitFullscreen();
      }
    } catch (error) {
      console.warn("Unable to enter browser full screen; using captions focus layout.", error);
    }
  }
}

function exitCaptionsFocusMode() {
  if (document.fullscreenElement === captionsContainer) {
    document.exitFullscreen().catch(function (error) {
      console.warn("Unable to exit browser full screen.", error);
    });
    return;
  }
  syncCaptionsFocusMode(false);
}

if (captionsFocusBtn) {
  captionsFocusBtn.addEventListener("pointerdown", function () {
    if (!captionsContainer.classList.contains("focus-mode")) {
      captionsFocusPointerScrollPosition = { x: window.scrollX, y: window.scrollY };
    }
  });

  captionsFocusBtn.addEventListener("pointercancel", function () {
    captionsFocusPointerScrollPosition = null;
  });

  captionsFocusBtn.addEventListener("click", function () {
    if (captionsContainer.classList.contains("focus-mode")) {
      captionsFocusPointerScrollPosition = null;
      exitCaptionsFocusMode();
    } else {
      captionsFocusScrollPosition = captionsFocusPointerScrollPosition || {
        x: window.scrollX,
        y: window.scrollY,
      };
      captionsFocusPointerScrollPosition = null;
      enterCaptionsFocusMode();
    }
  });

  document.addEventListener("fullscreenchange", function () {
    if (document.fullscreenElement !== captionsContainer && captionsContainer.classList.contains("focus-mode")) {
      syncCaptionsFocusMode(false);
    }
  });

  document.addEventListener("keydown", function (event) {
    if (
      event.key === "Escape" &&
      !event.defaultPrevented &&
      captionsContainer.classList.contains("focus-mode") &&
      document.fullscreenElement !== captionsContainer
    ) {
      exitCaptionsFocusMode();
    }
  });
}

// Caption text size, remembered per browser.
var CAPTION_SIZES = [0.875, 1, 1.125, 1.25, 1.5, 1.75];
var CAPTION_SIZE_KEY = "voxbento.listener.captionSize";
var captionSizeIndex = (function () {
  var saved = null;
  try {
    saved = parseInt(window.localStorage.getItem(CAPTION_SIZE_KEY), 10);
  } catch (e) {
    // Storage blocked (private mode); fall back to the default size.
  }
  return Number.isInteger(saved) && saved >= 0 && saved < CAPTION_SIZES.length
    ? saved
    : null;
})();
var captionSizeDownBtn = document.getElementById("caption-size-down");
var captionSizeUpBtn = document.getElementById("caption-size-up");

function applyCaptionSize() {
  var box = document.getElementById("live-captions");
  if (captionSizeIndex === null) {
    box.style.removeProperty("--caption-font-size");
  } else {
    box.style.setProperty(
      "--caption-font-size",
      CAPTION_SIZES[captionSizeIndex] + "rem",
    );
  }
  var index = captionSizeIndex === null ? 1 : captionSizeIndex;
  captionSizeDownBtn.disabled = index === 0;
  captionSizeUpBtn.disabled = index === CAPTION_SIZES.length - 1;
}

function changeCaptionSize(step) {
  var index = captionSizeIndex === null ? 1 : captionSizeIndex;
  captionSizeIndex = Math.max(
    0,
    Math.min(CAPTION_SIZES.length - 1, index + step),
  );
  try {
    window.localStorage.setItem(CAPTION_SIZE_KEY, String(captionSizeIndex));
  } catch (e) {
    // Not persisted; the size still applies for this visit.
  }
  var follow = followLatest;
  applyCaptionSize();
  if (follow) scrollCaptionsToLatest();
}

captionSizeDownBtn.addEventListener("click", function () {
  changeCaptionSize(-1);
});
captionSizeUpBtn.addEventListener("click", function () {
  changeCaptionSize(1);
});

// Follow new captions only while the reader is at the bottom. Scrolling up to
// reread pauses following and offers a button back to the newest line.
var FOLLOW_THRESHOLD_PX = 40;
var followLatest = true;
var captionsAutoScrollTop = 0;
var jumpToLatestBtn = document.getElementById("jump-to-latest");

function captionsNearBottom() {
  var box = document.getElementById("live-captions");
  return (
    box.scrollHeight - box.scrollTop - box.clientHeight <= FOLLOW_THRESHOLD_PX
  );
}

function scrollCaptionsToLatest() {
  var box = document.getElementById("live-captions");
  box.scrollTop = box.scrollHeight;
  captionsAutoScrollTop = box.scrollTop;
  followLatest = true;
  jumpToLatestBtn.hidden = true;
}

function onCaptionsChanged() {
  if (followLatest) {
    scrollCaptionsToLatest();
  } else {
    jumpToLatestBtn.hidden = false;
  }
}

document.getElementById("live-captions").addEventListener(
  "scroll",
  function () {
    followLatest =
      document.getElementById("live-captions").scrollTop === captionsAutoScrollTop ||
      captionsNearBottom();
    if (followLatest) jumpToLatestBtn.hidden = true;
  },
  { passive: true },
);

jumpToLatestBtn.addEventListener("click", scrollCaptionsToLatest);

function resetCaptions() {
  sourceCounter = null;
  hasLegacySegments = false;
  lastOriginalSeq = 0;
  captionsInterrupted = false;
  recentSegments.clear();
  document.getElementById("caption-history").innerHTML = "";
  document.getElementById("caption-current").innerHTML = "";
  var waitingText = document.getElementById("waiting-text");
  if (waitingText) waitingText.classList.remove("listener-hidden");
  scrollCaptionsToLatest();
}

// Writes "<label> text" into a caption line; text stays untrusted (textContent only).
function fillCaptionLine(div, langName, text) {
  div.innerHTML =
    '<span class="lang-label"></span><span class="untrusted-text"></span>';
  div.querySelector(".lang-label").textContent = langName;
  div.querySelector(".untrusted-text").textContent = text;
}

applyCaptionSize();

const eventDataEl = document.getElementById("listener-data");
const eventData = JSON.parse(eventDataEl.textContent);
var eventSlug = eventData.eventSlug;
var boothsData = eventData.booths;

var roomsData = eventData.rooms;

const shareEventBtn = document.getElementById("share-event-btn");
const shareEventStatus = document.getElementById("share-event-status");
var shareResetTimer = null;
var shareClickId = 0;

function announceShareStatus(message) {
  if (!shareEventStatus) return;
  // Clear first so the same message announced twice still triggers the live region.
  shareEventStatus.textContent = "";
  window.setTimeout(function () {
    shareEventStatus.textContent = message;
  }, 50);
}

shareEventBtn.addEventListener("click", async function () {
  var clickId = ++shareClickId;
  clearTimeout(shareResetTimer);
  // The canonical public listener URL for this event, without a ?code= join code so
  // sharing the link doesn't hand out access. Built server-side from the configured
  // public base URL (see portal/routers/listener.py) rather than window.location, so
  // the shared link is correct even behind a proxy or a different public hostname.
  var url = eventData.shareUrl;

  if (navigator.share) {
    try {
      await navigator.share({ title: document.title, url: url });
      // The share sheet itself confirms success to the user; nothing more to announce.
      // Still restore the label in case a previous click left "Copied!"/"Copy failed" showing.
      shareEventBtn.textContent = "Share Event";
      return;
    } catch (error) {
      if (error && error.name === "AbortError") {
        // User dismissed the share sheet; do not fall back to clipboard.
        shareEventBtn.textContent = "Share Event";
        return;
      }
      console.error("Web Share failed, falling back to clipboard", error);
    }
  }

  try {
    await navigator.clipboard.writeText(url);
    if (clickId !== shareClickId) return;
    shareEventBtn.textContent = "Copied!";
    announceShareStatus("Event link copied to clipboard.");
  } catch (error) {
    console.error("Failed to copy the event link", error);
    if (clickId !== shareClickId) return;
    shareEventBtn.textContent = "Copy failed";
    announceShareStatus("Could not copy the event link.");
  }
  shareResetTimer = setTimeout(function () {
    shareEventBtn.textContent = "Share Event";
  }, 2000);
});

var roomSelect = document.getElementById("room-select");
var languageSelect = document.getElementById("language-select");
var captionModeSelect = document.getElementById("caption-mode-select");
var translationLangSelect = document.getElementById("translation-lang-select");

var audioEl = document.getElementById("audio-player");
var statusEl = document.getElementById("status");
var tapToListenBtn = document.getElementById("tap-to-listen-btn");
var whepPlaybackBlocked = false;
var captionsWs = null;
var captionsRetryTimer = null;
var captionsRetryDelayMs = 1000;
const HISTORY_LIMIT = 50;
let sourceCounter = null;
let hasLegacySegments = false;
const recentSegments = new Map();
let retiredSegmentIds = new Set();
let captionsInterrupted = false;
let earlySpeech = null;
var lastOriginalSeq = 0;
var captionRevision = 0;
var displayedRevision = 0;

var ttsWs = null;
var ttsRetryTimer = null;
var ttsRetryDelayMs = 1000;
// The badge the AI voice shows while it is what the listener hears, so it can
// come back after a reconnect. Null when the badge belongs to WebRTC.
var ttsLiveStatus = null;
// Set while the badge says the AI voice is reconnecting or was refused, so
// WebRTC updates don't replace it with a Live the listener can't hear.
var ttsStatusHeld = false;
var audioCtx = null;
var currentAudioDelayMs = 0;
var currentRoomId = null;
var currentSourceType = null;
var whepAudioLive = false;
/** @type {ReturnType<typeof window.AudioScheduler.create>|null} */
var audioScheduler = null;

function setStatus(text, cls) {
  // #status is a live region, and rewriting it with the same badge makes some
  // screen readers announce it again. WHEP reports ICE and peer changes
  // separately, so the same status often arrives twice in a row.
  var badge = statusEl.firstElementChild;
  if (
    badge &&
    badge.textContent === text &&
    badge.className === "status-badge " + cls
  ) {
    return;
  }
  statusEl.innerHTML =
    '<span class="status-badge ' + cls + '">' + text + "</span>";
}

function showAudioPlayer(show) {
  audioEl.classList.toggle("hidden", !show);
  if (show && currentAudioDelayMs === 0) {
    audioEl.setAttribute("controls", "");
  } else {
    audioEl.removeAttribute("controls");
  }
}

function ttsPlaybackBlocked() {
  return ttsWs !== null && audioCtx !== null && audioCtx.state === "suspended";
}

function updateTapToListen() {
  if (tapToListenBtn) {
    tapToListenBtn.hidden = !(whepPlaybackBlocked || ttsPlaybackBlocked());
  }
}

if (tapToListenBtn) {
  tapToListenBtn.addEventListener("click", function () {
    WhepListener.resume();
    if (audioCtx && audioCtx.state === "suspended") {
      audioCtx.resume().then(updateTapToListen);
    }
  });
}

function onState(s) {
  whepPlaybackBlocked = Boolean(s.playbackBlocked) && s.peerConnection === "connected";
  updateTapToListen();
  whepAudioLive = s.peerConnection === "connected" && s.audioActive && !whepPlaybackBlocked;
  if (ttsStatusHeld) {
    return;
  }
  if (whepPlaybackBlocked) {
    setStatus("Ready — tap to listen", "waiting");
  } else if (whepAudioLive) {
    setStatus("Live (WebRTC)", "live");
    showAudioPlayer(true);
  } else if (s.peerConnection === "connecting" || s.ice === "checking") {
    setStatus("Connecting...", "recovering");
  } else if (
    s.peerConnection === "failed" ||
    s.peerConnection === "disconnected" ||
    // A failed WHEP request schedules a retry before ICE ever starts.
    s.retrying
  ) {
    setStatus("Reconnecting...", "recovering");
  } else if (s.peerConnection === "connected") {
    setStatus("Connected — waiting for audio", "waiting");
  } else if (s.peerConnection === "closed") {
    setStatus("Disconnected", "error");
  }
}
var pendingBoothId = null; // booth currently being watched (pre-live)
var pendingWhepUrl = null; // WHEP URL to start once live
var pendingAudioDelayMs = 0;
var pendingTtsLang = null; // TTS language to start once live
var pendingRoomId = null;
var lastBroadcastUnlocked = null; // last broadcast_unlocked seen for the selected booth
var segmentStore = Object.create(null);
var expectedSeq = null;
var firstQueuedSeq = null;
var queueHasScheduledSpeech = false;
var isSegmentPlaying = false;
var fallbackQueueTimer = null;
var seqWaitTimer = null;

function normalizeAudioDelayMs(value) {
  var delayMs = parseInt(value || 0, 10);
  if (!Number.isFinite(delayMs) || delayMs < 0) return 0;
  return Math.min(delayMs, 10000);
}

function stopCurrentStream() {
  captionDelivery.reset();
  WhepListener.stop();
  stopTtsWs();
  pendingBoothId = null;
  pendingWhepUrl = null;
  pendingAudioDelayMs = 0;
  currentAudioDelayMs = 0;
  pendingTtsLang = null;
  pendingRoomId = null;
  lastBroadcastUnlocked = null;
  currentRoomId = null;
  currentSourceType = null;

  if (captionsRetryTimer) {
    clearTimeout(captionsRetryTimer);
    captionsRetryTimer = null;
  }
  captionsRetryDelayMs = 1000;
  if (captionsWs) {
    var closingWs = captionsWs;
    captionsWs = null;
    closingWs.close();
  }
  showAudioPlayer(false);
  audioEl.muted = false;
  whepPlaybackBlocked = false;
  updateTapToListen();
  retiredSegmentIds.clear();
  resetCaptions();

  setStatus("Waiting for selection...", "waiting");
}

function startTtsWs(roomId, langCode, boothId, audioDelayMs) {
  stopTtsWs();
  if (!audioCtx) {
    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    audioCtx.onstatechange = updateTapToListen;
  }
  if (audioCtx.state === "suspended") {
    audioCtx.resume();
  }

  // Create jitter-buffered audio scheduler for gapless playback
  audioScheduler = window.AudioScheduler.create(audioCtx, {
    jitterBufferSec: 0.25,
    comfortNoiseEnabled: false,
    comfortNoiseLevelDb: -40,
  });

  ttsRetryDelayMs = 1000;
  openTtsWs(roomId, langCode, boothId);
}

// Kept apart from startTtsWs so a reconnect leaves the audio context and the
// speech already scheduled on it alone.
function openTtsWs(roomId, langCode, boothId) {
  var wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
  var wsUrl =
    wsProto +
    "//" +
    window.location.host +
    "/ws/tts/" +
    roomId +
    "/" +
    langCode +
    "/" +
    boothId + (isTtsAudioActive() ? "?streaming=1" : "");
  var ws = new WebSocket(wsUrl);
  ttsWs = ws;
  ws.binaryType = "arraybuffer";
  updateTapToListen();

  ws.onmessage = function (event) {
    if (ttsWs !== ws || langCode !== translationLangSelect.value) return;
    // Reset on data rather than on open: a refused socket opens before it closes.
    ttsRetryDelayMs = 1000;
    if (event.data instanceof ArrayBuffer) {
      try {
        var frame = window.TTSParser.parseFrame(event.data);
        if (!event.programDelivered) {
          const schedule = () => speechDelivery.schedule(frame.header, () => {
            ws.onmessage({data: event.data, programDelivered: true});
          });
          if (noteSegment(frame.header, schedule)) schedule();
          return;
        }
        var seq = frame.header.seq;
        if (!seq) return;
        var streaming = Number.isInteger(frame.header.audio_chunk_index);

        // A delayed pending frame can arrive after synthesis has finished,
        // including a terminal failure waiting behind another sentence.
        const queued = segmentStore[seq];
        const sameUtterance = frame.header.segment_id && queued?.segmentId === frame.header.segment_id;
        if (sameUtterance && frame.header.audio_pending && (queued.audioBuffer || queued.error)) return;

        // Both stages can carry text, even when the captions socket missed the
        // original. Show it at presentation time independently of audio order.
        // Preserve an active reading pause, but allow corrections to earlier rows.
        const deferText = isSegmentPlaying && fallbackQueueTimer && seq > expectedSeq;
        if (!deferText) renderCaptionRow(frame.header);

        // A retry forgets gaps, but the scheduler still owns the previous audio.
        const counter = frame.header.counter_id ? sourceCounter : null;
        if (counter && seq <= counter.scheduledSeq &&
            !(streaming && queued?.streaming && seq === counter.scheduledSeq)) return;

        // The queue starts at the first segment this feed sends. Translations can
        // finish out of order, so an earlier one goes first until one is scheduled.
        if (
          expectedSeq === null ||
          expectedSeq === undefined ||
          (seq < expectedSeq && expectedSeq === firstQueuedSeq && !isSegmentPlaying && !queueHasScheduledSpeech)
        ) {
          expectedSeq = firstQueuedSeq = seq;
        }
        if (seq < expectedSeq) return;

        var previous = segmentStore[seq];
        if (!streaming && previous?.streaming && frame.header.audio_pending === true && !frame.audioBytes.byteLength) {
          return; // A delayed initial text frame must not reset a stream already being played.
        }
        var segment = streaming && previous ? previous : {
          seq: seq,
          counter,
          segmentId: frame.header.segment_id,
          caption: frame.header.caption || "",
          translation: frame.header.translation || "",
          error: frame.header.error || (!streaming && frame.header.audio_pending === false && !frame.audioBytes.byteLength ? 'no_audio' : null),
          // The translator ran and had nothing to say, or the segment was skipped so the language could
          // catch up with the speaker ("stale"): the segment is finished, with nothing to show.
          empty:
            !frame.header.translation &&
            (frame.header.error === 'stale' || (!frame.header.error && frame.header.audio_pending === false)),
          audioBuffer: null,
          receivedAt: sameUtterance ? queued.receivedAt : Date.now(),
        };
        if (streaming) {
          if (!segment.streaming) {
            segment.streaming = true;
            segment.audioBuffers = [];
            segment.lastChunkIndex = -1;
          }
          var hasPcm = frame.audioBytes.byteLength > 0;
          if (hasPcm && (segment.audioFinal || frame.header.audio_chunk_index <= segment.lastChunkIndex)) return;
          segment.caption = frame.header.caption || segment.caption;
          segment.translation = frame.header.translation || segment.translation;
          segment.error = segment.error || frame.header.error || null;
          segment.audioFinal = segment.audioFinal || frame.header.audio_final === true;
          if (hasPcm || frame.header.audio_final === true) {
            if (frame.header.audio_chunk_index !== segment.lastChunkIndex + 1) {
              segment.error = 'tts_error';
              segment.audioFinal = true;
              console.error('Missing streamed speech chunk for sequence', seq);
            }
            if (hasPcm) segment.lastChunkIndex = frame.header.audio_chunk_index;
          }
          segment.empty = segment.audioFinal && !segment.translation && (!segment.error || segment.error === 'stale');
        }
        segment.deferredText = Boolean(deferText);
        segmentStore[seq] = segment;

        if (
          !segment.error &&
          frame.audioBytes &&
          frame.audioBytes.byteLength > 0
        ) {
          // Slice the buffer to ensure it is byte-aligned for Int16Array
          var alignedBuffer = frame.audioBytes.buffer.slice(
            frame.audioBytes.byteOffset,
            frame.audioBytes.byteOffset + frame.audioBytes.byteLength,
          );
          var int16 = new Int16Array(alignedBuffer);
          var float32 = new Float32Array(int16.length);
          for (var i = 0; i < int16.length; i++) {
            float32[i] = int16[i] / 32768.0;
          }

          var audioBuffer = audioCtx.createBuffer(1, float32.length, 24000);
          audioBuffer.copyToChannel(float32, 0);

          segment.audioReceived = true;
          if (streaming) segment.audioBuffers.push(audioBuffer);
          else segment.audioBuffer = audioBuffer;
        }

        // Overflow protection: max depth 5
        var storedSeqs = Object.keys(segmentStore)
          .map(Number)
          .sort((a, b) => a - b);
        if (storedSeqs.length > 5) {
          console.warn(
            "Buffer overflow. Evicting pending sequences up to",
            storedSeqs[0],
          );
          expectedSeq = storedSeqs[0]; // Force flush to the oldest pending
        }

        pumpSegmentQueue();
      } catch (e) {
        console.error("TTS parsing failed", e);
      }
    }
  };

  ws.onopen = function () {
    // A refused socket opens and closes at once, so wait before calling it live.
    setTimeout(function () {
      if (ttsWs !== ws || !ttsLiveStatus) return;
      ttsStatusHeld = false;
      setStatus(ttsLiveStatus, "live");
    }, 500);
  };
  ws.onclose = function (event) {
    // stopTtsWs() clears ttsWs before the close event fires, so this only
    // reconnects sockets that dropped on their own. 4001/4003 are auth rejections,
    // which retrying won't fix, so the listener is told instead of left in silence.
    if (ttsWs !== ws) return;
    ttsWs = null;
    updateTapToListen();
    if (event.code === 4001 || event.code === 4003) {
      stopTtsWs();
      ttsStatusHeld = true;
      setStatus("Access ended. Reload the page to join again.", "error");
      return;
    }
    if (ttsLiveStatus) {
      ttsStatusHeld = true;
      setStatus("Reconnecting...", "recovering");
    }
    ttsRetryTimer = setTimeout(function () {
      ttsRetryTimer = null;
      // Skip gaps from the outage. Keep the current counter's scheduled cutoff.
      resetSegmentQueue();
      openTtsWs(roomId, langCode, boothId);
    }, ttsRetryDelayMs);
    ttsRetryDelayMs = Math.min(ttsRetryDelayMs * 2, 15000);
  };
}

function resetSegmentQueue() {
  speechDelivery.reset();
  earlySpeech = null;
  if (seqWaitTimer) {
    clearTimeout(seqWaitTimer);
    seqWaitTimer = null;
  }
  if (fallbackQueueTimer) {
    clearTimeout(fallbackQueueTimer);
    fallbackQueueTimer = null;
  }
  segmentStore = Object.create(null);
  expectedSeq = null;
  queueHasScheduledSpeech = false;
  firstQueuedSeq = null;
  isSegmentPlaying = false;
}

function stopTtsWs() {
  resetSegmentQueue();
  if (sourceCounter) sourceCounter.scheduledSeq = 0;
  if (audioScheduler) {
    audioScheduler.reset();
    audioScheduler = null;
  }
  ttsLiveStatus = null;
  ttsStatusHeld = false;
  if (ttsRetryTimer) {
    clearTimeout(ttsRetryTimer);
    ttsRetryTimer = null;
  }
  if (ttsWs) {
    ttsWs.close();
    ttsWs = null;
    updateTapToListen();
  }
}

function startWhepStream(whepUrl, audioDelayMs) {
  currentAudioDelayMs = normalizeAudioDelayMs(audioDelayMs);
  WhepListener.start({
    whepUrl: whepUrl,
    audioEl: audioEl,
    audioDelayMs: currentAudioDelayMs,
    onState: onState,
  });
}

function fetchRoomAudioDelay(roomId) {
  return fetch("/listener/" + eventSlug + "/rooms/" + roomId + "/audio-delay")
    .then(function (resp) {
      if (!resp.ok)
        throw new Error("Failed to fetch room audio delay: " + resp.status);
      return resp.json();
    })
    .then(function (data) {
      var delayMs = normalizeAudioDelayMs(data.audio_delay_ms);
      
      return delayMs;
    });
}

function applyCurrentRoomAudioDelay() {
  if (!currentRoomId) return;
  fetchRoomAudioDelay(currentRoomId)
    .then(function (delayMs) {
      if (delayMs === currentAudioDelayMs) return;
      currentAudioDelayMs = delayMs;
      if (currentSourceType === "whep" && WhepListener.setAudioDelayMs) {
        WhepListener.setAudioDelayMs(delayMs);
      }
    })
    .catch(function (err) {
      console.warn("Could not refresh room audio delay", err);
    });
}

function startWhepAndCaptions(whepUrl, boothId, audioDelayMs) {
  setStatus("Connecting...", "recovering");
  startWhepStream(whepUrl, audioDelayMs);
  openCaptionsWs(boothId);
}

function openCaptionsWs(boothId) {
  if (!boothId) return;
  var wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
  var ws = new WebSocket(
    wsProto + "//" + window.location.host + "/ws/captions/" + boothId,
  );
  captionsWs = ws;
  ws.onmessage = function (event) {
    if (ws === captionsWs) handleCaptionsMessage(event);
  };
  ws.onopen = function () {
    captionsRetryDelayMs = 1000;
  };
  ws.onclose = function (event) {
    // stopCurrentStream() clears captionsWs before closing it, so this only
    // reconnects sockets that dropped on their own. The server resends the
    // booth status on connect, so a pending stream still starts. 4001/4003
    // are auth rejections, which retrying won't fix.
    if (captionsWs !== ws || event.code === 4001 || event.code === 4003) return;
    captionsWs = null;
    captionsInterrupted = true;
    captionsRetryTimer = setTimeout(function () {
      captionsRetryTimer = null;
      openCaptionsWs(boothId);
    }, captionsRetryDelayMs);
    captionsRetryDelayMs = Math.min(captionsRetryDelayMs * 2, 15000);
  };
}

function rememberSegment(seq, id, original) {
  recentSegments.set(seq, { id, original });
  if (recentSegments.size > HISTORY_LIMIT) recentSegments.delete(Math.min(...recentSegments.keys()));
}

function resetCaptionCounter() {
  captionDelivery.reset();
  if (wantsSpokenTranslation()) audioScheduler?.reset();
  resetSegmentQueue();
  resetCaptions();
}

// Both sockets carry the original's allocation order, even for slow synthesis.
// Decide on receipt, before program delays can reorder presentation.
function noteSegment(data, schedule = null) {
  if (!data.seq) return true;
  const { counter_id: id, source_order_us: order } = data;
  if (id == null && order == null) {
    // After an upgrade, late untagged frames cannot identify the active source.
    if (sourceCounter || !noteLegacySegment(data, schedule)) return false;
    hasLegacySegments = true;
    return true;
  }
  if (typeof id !== "string" || !id || !Number.isSafeInteger(order)) return false;

  if (sourceCounter?.id === id) {
    // A booth can be renamed back to this address. Allow out-of-order text
    // from its current visit, but nothing predating the intervening counter.
    if (order <= sourceCounter.previousOrder) return false;
    sourceCounter.latestOrder = Math.max(sourceCounter.latestOrder, order);
  } else {
    const previousOrder = sourceCounter?.latestOrder ?? 0;
    if (order <= previousOrder) return false;
    if (sourceCounter || hasLegacySegments) resetCaptionCounter();
    sourceCounter = { id, previousOrder, latestOrder: order, scheduledSeq: 0 };
  }
  return true;
}

// Legacy feeds have only segment IDs. A lower speech sequence can simply be late.
function noteLegacySegment({ seq, segment_id: id }, schedule) {
  if (!id) return true;
  const original = !schedule;
  const known = recentSegments.get(seq);
  const conflict = known && known.id !== id;
  if (schedule && retiredSegmentIds.has(id)) return false;

  // A replacement's first bundle can beat its original on the other socket.
  // Hold at most one such frame until the next original settles its identity.
  const conflictsWithOriginal = conflict && known.original && !captionsInterrupted;
  const belowOriginals = !known && seq < lastOriginalSeq;
  const outsideHistory = !known && seq === 1 && recentSegments.size === HISTORY_LIMIT;
  const possibleRestart = outsideHistory || (belowOriginals && (seq === 1 || captionsInterrupted));
  // A matching draft already seen before the higher original belongs to
  // this history, even if its own final never arrived on the captions feed.
  const earlierDraft = possibleRestart && Number(document.getElementById("segment-" + id)?.dataset.afterSeq) < seq;
  if (schedule && (conflictsWithOriginal || (possibleRestart && !earlierDraft))) {
    earlySpeech = { seq, id, schedule };
    return false;
  }

  // A booth recreated at the same address reuses numbers. While captions
  // were down, even the entire visible history may have come from speech.
  const firstAfterGap = !known && seq === 1 && captionsInterrupted && recentSegments.size > 0;
  const restarted = original && (belowOriginals || outsideHistory || firstAfterGap);
  const held = original && earlySpeech;
  if (restarted || conflict) {
    // Synthesis can finish on the new socket after both feeds reconnect.
    retiredSegmentIds = new Set(Array.from(recentSegments.values(), (segment) => segment.id));
    resetCaptionCounter();
  } else if (held && seq > lastOriginalSeq && !recentSegments.has(held.seq)) {
    // The counter continued. Keep a previously unseen late sentence, subject
    // to the usual playback cutoff if a later sentence is already scheduled.
    rememberSegment(held.seq, held.id, false);
  }
  if (original) {
    lastOriginalSeq = seq;
    captionsInterrupted = false;
    earlySpeech = null;
  }
  if (original || !known || conflict) rememberSegment(seq, id, original);
  if (held && recentSegments.get(held.seq)?.id === held.id) held.schedule();
  return true;
}

function placeCaptionRow(history, block, seq, original) {
  if (!seq) {
    history.appendChild(block);
    return;
  }
  const rows = Array.from(history.children);
  const index = rows.indexOf(block);
  const earlier = rows.findLastIndex((row) => Number(row.dataset.seq) < seq);
  const later = rows.findIndex((row) => Number(row.dataset.seq) > seq);
  // A partial already anchors the utterance relative to unnumbered neighbours.
  if (index > earlier && (later === -1 || index < later)) return;
  const draft = !original && rows.slice(earlier + 1).find((row) => row.dataset.status === "partial");
  history.insertBefore(block, rows[later] || draft || null);
}

function renderCaptionRow({ seq, segment_id: segmentId, caption, translation, status }) {
  if (!caption && !translation) return;
  const historyBox = document.getElementById("caption-history");
  const key = seq ? "seq-" + seq : segmentId || (caption && "legacy-" + Date.now());
  let block = key && document.getElementById("segment-" + key);
  if (segmentId && block?.dataset.segmentId && block.dataset.segmentId !== segmentId) {
    if (!caption) return;
    historyBox.removeChild(block);
    block = null;
  }

  // Partials have only a UUID. Either feed can be first to supply the sequence.
  if (!seq && segmentId && !block) {
    block = Array.from(historyBox.children).find((row) => row.dataset.segmentId === segmentId);
  }
  const partial = seq && segmentId && document.getElementById("segment-" + segmentId);
  if (block && partial && partial !== block && caption) historyBox.removeChild(partial);
  if (!block) {
    block = partial || document.createElement("div");
    block.className = "caption-history-block";
    if (key) block.id = "segment-" + key;
    if (seq) block.dataset.seq = String(seq);
    else if (!status) block.dataset.afterSeq = String(lastOriginalSeq);
    placeCaptionRow(historyBox, block, seq, status === "final");
    while (historyBox.children.length > HISTORY_LIMIT) historyBox.removeChild(historyBox.firstChild);
    if (!block.parentNode) return; // Older than the retained history.
  }

  // A final original supersedes bundle text. A delayed partial or repeat
  // audio bundle for the same sentence must not undo that correction.
  let source = block.querySelector(".caption-src-text");
  if (caption && (status === "final" || block.dataset.status !== "final")) {
    if (!source) {
      source = document.createElement("div");
      source.className = "caption-src-text";
      block.insertBefore(source, block.firstChild);
    }
    source.id = "src-" + key;
    block.dataset.status = status || (seq ? "final" : "partial");
    const language = languageSelect.options[languageSelect.selectedIndex];
    fillCaptionLine(source, language ? language.text : "Source", caption);
  }
  if (segmentId && (caption || !block.dataset.segmentId)) block.dataset.segmentId = segmentId;

  if (translation) {
    let target = block.querySelector(".translation-text");
    if (!target) {
      target = document.createElement("div");
      target.className = "translation-text caption-tgt-text";
      block.appendChild(target);
    }
    const language = translationLangSelect.options[translationLangSelect.selectedIndex];
    fillCaptionLine(target, language ? language.text : "Translation", translation);
  }

  applyCaptionBlockMode(block, captionModeSelect.value);
  const waitingText = document.getElementById("waiting-text");
  if (waitingText) waitingText.classList.add("listener-hidden");
  onCaptionsChanged();
}

function pumpSegmentQueue() {
  if (isSegmentPlaying) return;

  // A new frame can advance the queue before the scheduled callback runs.
  if (fallbackQueueTimer) {
    clearTimeout(fallbackQueueTimer);
    fallbackQueueTimer = null;
  }

  var nextSeg = segmentStore[expectedSeq];
  if (!nextSeg) {
    // It hasn't arrived yet. Set the 65s last-resort timeout if not already set (to accommodate slow local translation).
    if (!seqWaitTimer) {
      seqWaitTimer = setTimeout(function () {
        console.warn(
          "Last-resort timeout hit for seq",
          expectedSeq,
          "- forcefully advancing buffer",
        );
        var storedSeqs = Object.keys(segmentStore)
          .map(Number)
          .filter(function (n) {
            return !isNaN(n);
          })
          .sort(function (a, b) {
            return a - b;
          });
        var nextAvailable = storedSeqs.find(function (s) {
          return s > expectedSeq;
        });

        if (nextAvailable) {
          expectedSeq = nextAvailable;
          seqWaitTimer = null;
          pumpSegmentQueue();
        } else {
          seqWaitTimer = null;
        }
      }, 65000);
    }
    return;
  }

  // It has arrived! Clear the wait timer.
  if (seqWaitTimer) {
    clearTimeout(seqWaitTimer);
    seqWaitTimer = null;
  }

  isSegmentPlaying = true;

  if (nextSeg.deferredText) {
    renderCaptionRow({ ...nextSeg, segment_id: nextSeg.segmentId });
    nextSeg.deferredText = false;
  }

  var isTtsActive = isTtsAudioActive();

  if (isTtsActive && !nextSeg.error && audioCtx) {
    if (nextSeg.streaming && audioScheduler) {
      try {
        while (nextSeg.audioBuffers.length) {
          audioScheduler.scheduleBuffer(nextSeg.audioBuffers.shift());
          queueHasScheduledSpeech = true;
          if (nextSeg.counter) nextSeg.counter.scheduledSeq = nextSeg.seq;
        }
      } catch (error) {
        console.error('Streamed audio playback failed for sequence', expectedSeq, error);
        nextSeg.error = 'playback_error';
        finishSegmentWithDelay(nextSeg, expectedSeq);
        return;
      }
      isSegmentPlaying = false;
      if (nextSeg.audioFinal) {
        delete segmentStore[expectedSeq];
        expectedSeq++;
        fallbackQueueTimer = setTimeout(pumpSegmentQueue, 0);
      } else if (!seqWaitTimer) {
        seqWaitTimer = setTimeout(function () {
          seqWaitTimer = null;
          if (segmentStore[expectedSeq]) segmentStore[expectedSeq].error = 'tts_timeout';
          pumpSegmentQueue();
        }, Math.max(0, 65000 - (Date.now() - nextSeg.receivedAt)));
      }
      return;
    }
    if (nextSeg.audioBuffer) {
      try {
        // Use the AudioScheduler for jitter-buffered, gapless playback.
        // The scheduler queues each buffer to start exactly when the previous
        // one ends, with a small jitter buffer when re-anchoring after a gap.
        // This eliminates the silence gaps between sentences.
        if (audioScheduler) {
          var timing = audioScheduler.scheduleBuffer(nextSeg.audioBuffer);
          // Advance sequence immediately so the next segment can be scheduled
          // in parallel — don't wait for onended.
          var finishedSeq = expectedSeq;
          isSegmentPlaying = false;
          delete segmentStore[finishedSeq];
          expectedSeq++;
          // Pump the queue again after a short delay to pick up any
          // already-buffered segments.
          fallbackQueueTimer = setTimeout(pumpSegmentQueue, 30);
        } else {
          // Fallback: instant playback if scheduler unavailable
          var source = audioCtx.createBufferSource();
          source.buffer = nextSeg.audioBuffer;
          source.connect(audioCtx.destination);
          source.onended = function () {
            isSegmentPlaying = false;
            delete segmentStore[expectedSeq];
            expectedSeq++;
            fallbackQueueTimer = setTimeout(pumpSegmentQueue, 60);
          };
          source.start(0);
        }
        if (nextSeg.counter) nextSeg.counter.scheduledSeq = nextSeg.seq;
      } catch (e) {
        console.error("Audio playback failed for sequence", expectedSeq, e);
        nextSeg.error = "playback_error";
        finishSegmentWithDelay(nextSeg, expectedSeq);
      }
    } else {
      // Waiting for Stage 2 (Audio Ready).
      // Pause the queue and wait for the audio bundle to trigger pumpSegmentQueue again.
      isSegmentPlaying = false;
      if (!seqWaitTimer) {
        seqWaitTimer = setTimeout(() => {
          seqWaitTimer = null;
          if (segmentStore[expectedSeq]) segmentStore[expectedSeq].error = 'tts_timeout';
          pumpSegmentQueue();
        }, Math.max(0, 65000 - (Date.now() - nextSeg.receivedAt)));
      }
      return;
    }
  } else {
    // No audio (or error or translation-only), use reading delay
    finishSegmentWithDelay(nextSeg, expectedSeq);
  }
}

function finishSegmentWithDelay(seg, seqId) {
  var mode = captionModeSelect ? captionModeSelect.value : "original";
  var isTranslationActive =
    Boolean(translationLangSelect.value) && mode !== "original";

  var speechFailed =
    ["tts_error", "tts_timeout", "tts_unavailable", "no_audio", "playback_error"].includes(seg.error) ||
    (Boolean(seg.error) && seg.audioReceived);
  if (!isTranslationActive || seg.empty || (isTtsAudioActive() && speechFailed)) {
    // Failed AI speech must not hold up the next sentence; its text stays in history.
    isSegmentPlaying = false;
    delete segmentStore[seqId];
    expectedSeq++;
    pumpSegmentQueue();
    return;
  }

  var text = seg.translation || seg.caption || "";
  var wordCount = text.trim().split(/\s+/).filter(Boolean).length;
  var readingDelayMs = Math.max(2500, wordCount * 350);
  if (seg.error && !seg.translation) { readingDelayMs = 2500; }
  fallbackQueueTimer = setTimeout(function () {
    isSegmentPlaying = false;
    delete segmentStore[seqId];
    expectedSeq++;
    pumpSegmentQueue();
  }, readingDelayMs);
}

function handleCaptionsMessage(event) {
  try {
    var data = JSON.parse(event.data);
    if (!event.programDelivered && ['caption', 'translation', 'translated_caption'].includes(data.type)) {
      const revision = data.type === "caption" ? ++captionRevision : 0;
      if (revision && data.status === "final" && !noteSegment(data)) return;
      captionDelivery.schedule(data, () => {
        // A delayed draft can outlive even the history row that superseded it.
        if (revision && data.status === "partial" && revision < displayedRevision) return;
        displayedRevision = Math.max(displayedRevision, revision);
        handleCaptionsMessage({ data: event.data, programDelivered: true });
      });
      return;
    }
    if (data.type === "booth:state") {
      var bstate = data.state || {};
      // If we were waiting for the broadcast to go live, start WHEP or TTS now.
      // A locked booth stays silent for listeners even if ingest reports connected.
      if (
        bstate.ingest_status === "connected" &&
        bstate.broadcast_unlocked === true
      ) {
        if (pendingWhepUrl) {
          var url = pendingWhepUrl;
          var delayMs = pendingAudioDelayMs;
          pendingWhepUrl = null;
          pendingAudioDelayMs = 0;
          pendingBoothId = null;
          startWhepStream(url, delayMs);
        } else if (pendingTtsLang) {
          var plang = pendingTtsLang;
          var prid = pendingRoomId;
          var ttsDelayMs = pendingAudioDelayMs;
          var pBoothId = pendingBoothId;
          pendingTtsLang = null;
          pendingAudioDelayMs = 0;
          pendingRoomId = null;
          pendingBoothId = null;
          startTtsWs(prid, plang, pBoothId, ttsDelayMs);
          setStatus("Live (TTS Audio)", "live");
        }
      }
      // Booths start locked, so only tear down when the organizers lock a
      // booth that was unlocked (floor booths are never locked this way).
      var wasUnlocked = lastBroadcastUnlocked === true;
      lastBroadcastUnlocked = bstate.broadcast_unlocked;
      if (wasUnlocked && bstate.broadcast_unlocked === false) {
        stopCurrentStream();
        setStatus("Broadcast is currently locked by the organizers.", "error");
        roomSelect.value = "";
        languageSelect.innerHTML =
          '<option value="">-- Select Language --</option>';
        languageSelect.disabled = true;
        captionModeSelect.disabled = true;
        captionModeSelect.value = "original";
        translationLangSelect.innerHTML = "";
        var transGroup = document.getElementById("translation-lang-group");
        if (transGroup) transGroup.hidden = true;
        applyCaptionMode();
      }
      return;
    }

    if (data.type === "caption") {
      if (data.status === "partial" && data.segment_id) {
        renderCaptionRow({ segment_id: data.segment_id, caption: data.text });
      } else if (data.status === "final") {
        renderCaptionRow({
          seq: data.seq,
          segment_id: data.segment_id,
          caption: data.text,
          status: data.status,
        });
      }
      if (data.status === "final" || data.status === "clear") {
        var currentBox = document.getElementById("caption-current");
        if (currentBox) currentBox.textContent = "";
      }
    } else if (data.type === "translation" || data.type === "translated_caption") {
      if (data.language_code === translationLangSelect.value) {
        renderCaptionRow({ seq: data.seq, segment_id: data.segment_id, translation: data.text });
      }
    } else if (data.type === "ping") {
      if (captionsWs && captionsWs.readyState === WebSocket.OPEN) {
        captionsWs.send("pong");
      }
    }
  } catch (e) {
    console.error(e);
  }
}

// Function to apply visibility of text blocks based on caption mode
function applyCaptionMode() {
  var mode = captionModeSelect.value;
  var historyBox = document.getElementById("caption-history");
  var currentBox = document.getElementById("caption-current");

  // Process current box
  if (mode === "translated") {
    currentBox.classList.add("listener-hidden");
  } else {
    currentBox.classList.remove("listener-hidden");
  }

  // Process history blocks
  var blocks = historyBox.children;
  for (var i = 0; i < blocks.length; i++) {
    applyCaptionBlockMode(blocks[i], mode);
  }
}

function applyCaptionBlockMode(block, mode) {
  const source = block.querySelector(".caption-src-text") || block.querySelector(".text-\\[\\#0d0f10\\]");
  const target = block.querySelector(".caption-tgt-text") || block.querySelector(".translation-text");
  const showSource = source && mode !== "translated";
  const showTarget = target && mode !== "original";
  if (source) source.classList.toggle("listener-hidden", !showSource);
  if (target) target.classList.toggle("listener-hidden", !showTarget);
  block.classList.toggle("listener-hidden", !showSource && !showTarget);
}

captionModeSelect.addEventListener("change", function () {
  applyCaptionMode();
  // Turning off voice while showing originals closes the unused translation
  // feed. Reopen it when needed, leaving active speech and retries alone.
  if (
    this.value !== "original" && translationLangSelect.value && languageSelect.value &&
    !ttsWs && !ttsRetryTimer && !ttsStatusHeld
  ) {
    applyTtsOverlay();
  }
  if (followLatest) scrollCaptionsToLatest();
});

roomSelect.addEventListener("change", function () {
  var roomId = parseInt(this.value, 10);
  languageSelect.innerHTML =
    '<option value="">-- Select Source Audio --</option>';

  stopCurrentStream();

  if (!roomId) {
    languageSelect.disabled = true;
    captionModeSelect.disabled = true;
    captionModeSelect.value = "original";
    applyCaptionMode();
    var transGroup = document.getElementById("translation-lang-group");
    if (transGroup) transGroup.hidden = true;
    return;
  }

  languageSelect.disabled = false;
  var roomBooths = boothsData.filter(function (b) {
    return b.room_id === roomId;
  });

  roomBooths.forEach(function (b) {
    var opt = document.createElement("option");
    opt.value = b.whep_url;
    opt.textContent = b.language_name;
    opt.dataset.type = "whep";
    if (b.language_code === "floor") {
      opt.dataset.boothId = eventSlug + "-" + roomId + "-floor";
      opt.dataset.languageCode = "floor";
    } else {
      opt.dataset.boothId = eventSlug + "-" + roomId + "-" + b.language_code;
      opt.dataset.languageCode = b.language_code;
    }
    opt.dataset.boothObjId = b.id;
    languageSelect.appendChild(opt);
  });

  // Reset translation dropdown until language is selected
  captionModeSelect.disabled = true;
  captionModeSelect.value = "original";
  translationLangSelect.innerHTML = "";
  applyCaptionMode();
  var transGroup = document.getElementById("translation-lang-group");
  if (transGroup) transGroup.hidden = true;
});

var ttsSyncEnabled = false;
var ttsSyncToggle = document.getElementById("tts-sync-toggle");
if (ttsSyncToggle) {
  ttsSyncToggle.addEventListener("change", function () {
    ttsSyncEnabled = this.checked;
    if (languageSelect.value) {
      applyTtsOverlay();
    }
  });
}

translationLangSelect.addEventListener("change", function () {
  if (this.value) {
    if (captionModeSelect.value === "original") {
      captionModeSelect.value = "stacked";
    }
  } else {
    captionModeSelect.value = "original";
  }
  applyCaptionMode();

  // A language change invalidates queued speech and any program-sync hold.
  resetSegmentQueue();
  console.log(
    "Language switched to:",
    this.value,
    "Selected index:",
    this.selectedIndex,
  );

  if (languageSelect.value) {
    applyTtsOverlay();
  }
});

languageSelect.addEventListener("change", function () {
  var selectedOpt = this.options[this.selectedIndex];
  var boothObjId = selectedOpt ? selectedOpt.dataset.boothObjId : null;
  var sourceData = boothObjId
    ? boothsData.find((b) => b.id.toString() === boothObjId.toString())
    : null;
  var languageCode = selectedOpt ? selectedOpt.dataset.languageCode : null;
  var roomId = parseInt(roomSelect.value, 10);
  var rData = roomsData.find((r) => r.id.toString() === roomId.toString());

  // Setup translation options based on the selected audio source
  var transGroup = document.getElementById("translation-lang-group");
  if (sourceData) {
    var bData = sourceData;
    if (
      bData &&
      bData.translation_enabled &&
      bData.translation_languages &&
      bData.translation_languages.length > 0
    ) {
      if (transGroup) transGroup.hidden = false;
      captionModeSelect.disabled = false;

      // Preserve current selection if possible
      var currentSelection = translationLangSelect.value;
      translationLangSelect.innerHTML = "";

      // Add "Original" as the first default option
      var origOpt = document.createElement("option");
      origOpt.value = "";
      origOpt.textContent = "Original";
      translationLangSelect.appendChild(origOpt);

      var optionExists = false;
      bData.translation_languages.forEach((lang) => {
        var opt = document.createElement("option");
        opt.value = lang.code;
        opt.textContent = lang.name;
        // AI text languages are read only; only AI voice languages can be heard.
        opt.dataset.voice = lang.tts_enabled === false ? "0" : "1";
        translationLangSelect.appendChild(opt);
        if (lang.code === currentSelection) optionExists = true;
      });
      if (optionExists && currentSelection !== "") {
        translationLangSelect.value = currentSelection;
        if (captionModeSelect.value === "original") {
          captionModeSelect.value = "stacked";
        }
      } else {
        // Default to Original
        translationLangSelect.value = "";
        captionModeSelect.value = "original";
      }
    } else {
      if (transGroup) transGroup.hidden = true;
      captionModeSelect.disabled = true;
      captionModeSelect.value = "original";
      translationLangSelect.innerHTML = "";
    }
  } else {
    if (transGroup) transGroup.hidden = true;
    captionModeSelect.disabled = true;
    captionModeSelect.value = "original";
    translationLangSelect.innerHTML = "";
  }

  var canSyncTts = languageCode === "floor" && rData && rData.floor_tts_enabled;
  var ttsSyncGroup = document.getElementById("tts-sync-group");
  if (
    canSyncTts &&
    sourceData &&
    sourceData.translation_enabled &&
    sourceData.translation_languages &&
    sourceData.translation_languages.some((lang) => lang.tts_enabled !== false)
  ) {
    ttsSyncGroup.hidden = false;
  } else {
    ttsSyncGroup.hidden = true;
    ttsSyncEnabled = false;
    if (ttsSyncToggle) ttsSyncToggle.checked = false;
  }

  applyCaptionMode();

  // Always start WHEP as the base stream
  stopCurrentStream();
  var whepUrl = this.value;
  var boothId = selectedOpt ? selectedOpt.dataset.boothId : null;
  var selectedAudioDelayMs = normalizeAudioDelayMs(
    sourceData ? sourceData.audio_delay_ms : 0,
  );
  currentRoomId = roomId || null;
  currentSourceType = "whep";

  if (whepUrl) {
    if (boothId && languageCode) {
      openCaptionsWs(boothId);
      if (languageCode === "floor") {
        // Floor audio has no WHIP ingest — start WHEP immediately.
        startWhepAndCaptions(whepUrl, null, selectedAudioDelayMs);
      } else {
        // Wait for the booth to be live before starting WHEP. The captions
        // socket sends the booth's current status when it connects and again
        // whenever it changes, and handleCaptionsMessage starts playback.
        pendingWhepUrl = whepUrl;
        pendingAudioDelayMs = selectedAudioDelayMs;
        pendingBoothId = boothId;
        setStatus("Broadcast not live yet — waiting...", "waiting");
        showAudioPlayer(false);
      }
    } else {
      startWhepAndCaptions(whepUrl, null, selectedAudioDelayMs);
    }
  }

  // Apply TTS overlay if it was already enabled
  applyTtsOverlay();
});

// A saved preference is not proof that the selected source/language supplies AI voice.
function isTtsAudioActive() {
  var selectedOpt = languageSelect.options[languageSelect.selectedIndex];
  var roomId = roomSelect.value;
  var room = roomsData.find((entry) => entry.id.toString() === roomId.toString());
  return Boolean(
    wantsSpokenTranslation() && selectedOpt && selectedOpt.dataset.languageCode === "floor" &&
    room && room.floor_tts_enabled
  );
}

function wantsSpokenTranslation() {
  const target = translationLangSelect.options[translationLangSelect.selectedIndex];
  return ttsSyncEnabled && Boolean(target?.value) && target.dataset.voice !== "0";
}

function applyTtsOverlay() {
  var selectedOpt = languageSelect.options[languageSelect.selectedIndex];
  var roomId = parseInt(roomSelect.value, 10);
  var targetLangValue = translationLangSelect.value;
  var boothObjId = selectedOpt ? selectedOpt.dataset.boothObjId : null;
  var boothId = selectedOpt ? selectedOpt.dataset.boothId : null;
  var sourceData = boothObjId
    ? boothsData.find((b) => b.id.toString() === boothObjId.toString())
    : null;
  var selectedAudioDelayMs = normalizeAudioDelayMs(
    sourceData ? sourceData.audio_delay_ms : 0,
  );

  // We need the TTS stream if we want synchronized TTS audio OR if we want translation text
  var mode = captionModeSelect ? captionModeSelect.value : "original";
  var wantsTranslationText = Boolean(targetLangValue) && mode !== "original";
  var wantsTtsAudio = isTtsAudioActive();

  if (wantsTranslationText || wantsTtsAudio) {
    startTtsWs(roomId, targetLangValue, boothId, selectedAudioDelayMs);

    if (wantsTtsAudio) {
      audioEl.muted = true;
      var selOpt =
        translationLangSelect.options[translationLangSelect.selectedIndex];
      var langName = selOpt ? selOpt.text : "Translation";
      ttsLiveStatus = "Live (" + langName + " TTS)";
      setStatus(ttsLiveStatus, "live");
    } else {
      audioEl.muted = false;
      if (whepAudioLive) {
        setStatus("Live (WebRTC + Translation)", "live");
      }
    }
  } else {
    stopTtsWs();
    audioEl.muted = false;
    // If WHEP audio is already playing, refresh the badge to WebRTC
    if (whepAudioLive) {
      setStatus("Live (WebRTC)", "live");
    }
  }
}

// Clean up on page unload.
window.addEventListener("beforeunload", function () {
  WhepListener.stop();
  stopTtsWs();
});

window.setInterval(applyCurrentRoomAudioDelay, 3000);

function selectOption(select, matches) {
  var index = Array.from(select.options).findIndex(matches);
  if (index < 1) return false;
  select.selectedIndex = index;
  select.dispatchEvent(new Event("change"));
  return true;
}

function syncListenerLink() {
  var url = new URL(window.location.href);
  url.searchParams.delete("code");
  url.searchParams.delete("room");
  url.searchParams.delete("lang");
  if (roomSelect.value) {
    url.searchParams.set("room", roomSelect.value);
    var selectedOpt = languageSelect.options[languageSelect.selectedIndex];
    if (selectedOpt && selectedOpt.dataset.languageCode) {
      url.searchParams.set("lang", selectedOpt.dataset.languageCode);
    }
  }
  window.history.replaceState(null, "", url);
}

function applyListenerLink() {
  var params = new URLSearchParams(window.location.search);
  var requestedRoom = params.get("room");
  var requestedLang = (params.get("lang") || "").toLowerCase();
  var rooms = Array.from(roomSelect.options).filter(function (opt) {
    return opt.value;
  });

  var roomSelected =
    Boolean(requestedRoom) &&
    selectOption(roomSelect, function (opt) {
      return opt.value === requestedRoom;
    });
  if (!roomSelected && rooms.length === 1) {
    roomSelected = selectOption(roomSelect, function (opt) {
      return opt.value === rooms[0].value;
    });
  }
  if (roomSelected && requestedLang) {
    selectOption(languageSelect, function (opt) {
      return opt.dataset.languageCode === requestedLang;
    });
  }
}

applyListenerLink();
syncListenerLink();
roomSelect.addEventListener("change", syncListenerLink);
languageSelect.addEventListener("change", syncListenerLink);
