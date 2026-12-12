/**
 * WHEP Listener — WebRTC playback client for MediaMTX.
 *
 * Connects to a MediaMTX WHEP endpoint and plays the received audio track
 * through an HTML <audio> element.  Displays connection state, ICE state,
 * and audio-track information for debugging.
 *
 * Usage (from the template):
 *   WhepListener.start({ whepUrl, audioEl, onState, onLog })
 */
'use strict';

function createWhepClient() {

  // Only the current attempt may attach audio, report state or schedule a retry.
  let attempt = null;
  /** @type {number|null} */
  let reconnectTimer = null;
  /** Exponential back-off delay (ms). */
  let reconnectDelay = 100;
  /** True from a failed attempt until a WHEP session is established again. */
  let retrying = false;

  // Callbacks supplied by caller.
  let _onState = () => {};
  let _onLog   = () => {};
  let _whepUrl = '';
  let _audioEl = null;
  let _audioDelayMs = 0;
  let currentStream = null;
  let playOnTrack = true;
  let playbackBlocked = false;
  let delayedAudio = {
    context: null,
    source: null,
    delay: null,
    output: null,
    receiver: null,
    resumeHandler: null,
  };

  // ── helpers ────────────────────────────────────────────────────────────

  function log(msg) {
    _onLog(msg);
  }

  function emitState() {
    const pc = attempt ? attempt.peer : null;
    _onState({
      peerConnection: pc ? pc.connectionState : 'closed',
      ice:            pc ? pc.iceConnectionState : 'closed',
      signaling:      pc ? pc.signalingState : 'closed',
      audioActive:    Boolean(_audioEl && !_audioEl.paused && _audioEl.srcObject &&
        (!delayedAudio.output || delayedAudio.context.state === 'running')),
      whepUrl:        _whepUrl,
      retrying:       retrying,
      playbackBlocked: isPlaybackBlocked(),
    });
  }

  function isPlaybackBlocked() {
    return playbackBlocked || Boolean(delayedAudio.context && delayedAudio.context.state === 'suspended');
  }

  function playAudioEl() {
    const current = attempt;
    const audio = _audioEl;
    const stream = audio.srcObject;
    audio.play().then(() => {
      if (attempt !== current || audio !== _audioEl || stream !== audio.srcObject) return;
      playbackBlocked = false;
      emitState();
    }).catch((err) => {
      if (attempt !== current || audio !== _audioEl || stream !== audio.srcObject) return;
      log('Autoplay blocked: ' + err.message);
      if (err && err.name === 'NotAllowedError') {
        playbackBlocked = true;
        emitState();
      }
    });
  }

  function removeResumeHandler() {
    if (!delayedAudio.resumeHandler) return;
    document.removeEventListener('click', delayedAudio.resumeHandler);
    document.removeEventListener('touchend', delayedAudio.resumeHandler);
    document.removeEventListener('pointerup', delayedAudio.resumeHandler);
    delayedAudio.resumeHandler = null;
  }

  function resumeDelayedContext() {
    const ctx = delayedAudio.context;
    if (!ctx || ctx.state !== 'suspended') return;
    ctx.resume().then(() => {
      if (delayedAudio.context !== ctx) return;
      if (ctx.state === 'running') removeResumeHandler();
      emitState();
    }).catch((err) => {
      log('AudioContext resume blocked: ' + err.message);
    });
  }

  function updateDelayedContextState() {
    const ctx = delayedAudio.context;
    if (ctx && ctx.state === 'suspended' && !delayedAudio.resumeHandler) {
      delayedAudio.resumeHandler = resumeDelayedContext;
      document.addEventListener('click', delayedAudio.resumeHandler);
      document.addEventListener('touchend', delayedAudio.resumeHandler);
      document.addEventListener('pointerup', delayedAudio.resumeHandler);
    } else if (!ctx || ctx.state !== 'suspended') {
      removeResumeHandler();
    }
  }

  function prepareDelayedContext() {
    const AudioCtor = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtor) {
      log('Web Audio API unavailable; falling back to direct audio playback');
      return null;
    }
    if (!delayedAudio.context || delayedAudio.context.state === 'closed') {
      const ctx = new AudioCtor();
      delayedAudio.context = ctx;
      ctx.onstatechange = () => {
        if (delayedAudio.context !== ctx) return;
        updateDelayedContextState();
        emitState();
      };
    }
    updateDelayedContextState();
    resumeDelayedContext();
    return delayedAudio.context;
  }

  function cleanupDelayedGraph(closeContext) {
    if (closeContext) {
      removeResumeHandler();
    }
    if (delayedAudio.source) {
      delayedAudio.source.disconnect();
      delayedAudio.source = null;
    }
    if (delayedAudio.delay) {
      delayedAudio.delay.disconnect();
      delayedAudio.delay = null;
    }
    if (delayedAudio.receiver) {
      delayedAudio.receiver.pause();
      delayedAudio.receiver.srcObject = null;
      delayedAudio.receiver = null;
    }
    if (delayedAudio.output) {
      delayedAudio.output.stream.getTracks().forEach((track) => track.stop());
      delayedAudio.output = null;
    }
    if (closeContext && delayedAudio.context) {
      const ctx = delayedAudio.context;
      delayedAudio.context = null;
      ctx.onstatechange = null;
      if (ctx.state !== 'closed') {
        ctx.close().catch((err) => log('AudioContext close failed: ' + err.message));
      }
    }
  }

  function playAudio(autoplay) {
    if (!autoplay) return;
    playAudioEl();
  }

  function attachDirectStream(stream, autoplay = true) {
    cleanupDelayedGraph(true);
    currentStream = stream;
    _audioEl.srcObject = stream;
    playAudio(autoplay);
  }

  function attachDelayedStream(stream, autoplay = true) {
    cleanupDelayedGraph(false);
    currentStream = stream;
    const ctx = prepareDelayedContext();
    if (!ctx) {
      attachDirectStream(stream, autoplay);
      return;
    }

    // Chromium requires a playing remote-stream sink to deliver WebRTC samples to Web Audio.
    delayedAudio.receiver = document.createElement('audio');
    delayedAudio.receiver.muted = true;
    delayedAudio.receiver.srcObject = stream;
    delayedAudio.receiver.play().catch((err) => log('Muted WebRTC sink blocked: ' + err.message));

    const delaySeconds = _audioDelayMs / 1000;
    delayedAudio.source = ctx.createMediaStreamSource(stream);
    delayedAudio.delay = ctx.createDelay(Math.max(delaySeconds, 1));
    delayedAudio.delay.delayTime.value = delaySeconds;
    delayedAudio.output = ctx.createMediaStreamDestination();
    delayedAudio.source.connect(delayedAudio.delay);
    delayedAudio.delay.connect(delayedAudio.output);
    // The element remains the only audible output, including its playback and volume controls.
    _audioEl.srcObject = delayedAudio.output.stream;
    playAudio(autoplay);
  }

  // ── WHEP negotiation ──────────────────────────────────────────────────

  /**
   * Wait for ICE gathering to complete (or timeout).
   * Returns a promise that resolves when gathering is "complete" or after
   * the given timeout (whichever comes first).
   */
  function waitForIce(current, timeoutMs) {
    const peer = current.peer;
    return new Promise((resolve) => {
      if (peer.iceGatheringState === 'complete') {
        resolve();
        return;
      }
      function finish() {
        clearTimeout(timer);
        peer.removeEventListener('icegatheringstatechange', onChange);
        current.cancelIce = null;
        resolve();
      }
      function onChange() {
        if (peer.iceGatheringState === 'complete') finish();
      }
      const timer = setTimeout(finish, timeoutMs);
      current.cancelIce = finish;
      peer.addEventListener('icegatheringstatechange', onChange);
    });
  }

  function releaseResource(current) {
    if (!current.resourceUrl) return;
    const url = current.resourceUrl;
    current.resourceUrl = null;
    // Teardown is independent of the negotiation's aborted signal.
    fetch(url, { method: 'DELETE', credentials: 'omit', redirect: 'error' })
      .catch((err) => log('WHEP session cleanup failed: ' + err.message));
  }

  function sessionResourceUrl(location, endpoint) {
    try {
      const base = new URL(endpoint);
      const resource = new URL(location, base);
      if ((resource.protocol === 'https:' || resource.protocol === 'http:') &&
          resource.origin === base.origin && !resource.username && !resource.password) {
        return resource.href;
      }
      log('Ignoring WHEP session URL outside the media origin');
    } catch (err) {
      log('Invalid WHEP session URL: ' + err.message);
    }
    return null;
  }

  async function connect() {
    cleanup(false);
    const current = {
      peer: null,
      url: _whepUrl,
      controller: new AbortController(),
      resourceUrl: null,
      cancelIce: null,
      requestTimer: null,
    };
    attempt = current;

    try {
      log('Creating RTCPeerConnection...');
      const peer = new RTCPeerConnection({ iceServers: [] });
      current.peer = peer;
      peer.addTransceiver('audio', { direction: 'recvonly' });

      peer.addEventListener('track', (event) => {
        if (attempt !== current || current.controller.signal.aborted) return;
        log('Remote track received: kind=' + event.track.kind);
        if (event.track.kind === 'audio') {
          const stream = event.streams[0] || new MediaStream([event.track]);
          if (_audioEl.srcObject) playOnTrack = !_audioEl.paused;
          if (_audioDelayMs > 0) {
            attachDelayedStream(stream, playOnTrack);
          } else {
            attachDirectStream(stream, playOnTrack);
          }
          // The listener's player has the autoplay attribute, so loading a stream starts it anyway.
          if (!playOnTrack) _audioEl.pause();
        }
        emitState();
      });
      peer.addEventListener('connectionstatechange', () => {
        if (attempt !== current || current.controller.signal.aborted) return;
        log('PeerConnection state: ' + peer.connectionState);
        emitState();
        if (peer.connectionState === 'failed' || peer.connectionState === 'disconnected') {
          scheduleReconnect(current);
        }
      });
      peer.addEventListener('iceconnectionstatechange', () => {
        if (attempt !== current || current.controller.signal.aborted) return;
        log('ICE state: ' + peer.iceConnectionState);
        emitState();
      });

      const offer = await peer.createOffer();
      if (attempt !== current || current.controller.signal.aborted) return;
      await peer.setLocalDescription(offer);
      if (attempt !== current || current.controller.signal.aborted) return;
      await waitForIce(current, 100);
      if (attempt !== current || current.controller.signal.aborted) return;

      log('Sending WHEP offer to ' + current.url);
      // Bound both response headers and body so a stalled intermediary cannot stop recovery.
      current.requestTimer = setTimeout(() => {
        if (attempt !== current) return;
        current.controller.abort();
        log('WHEP request timed out');
        scheduleReconnect(current);
      }, 15000);
      const response = await fetch(current.url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/sdp' },
        body: peer.localDescription.sdp,
        signal: current.controller.signal,
      });
      if (response.ok) {
        const location = response.headers.get('Location');
        if (location) current.resourceUrl = sessionResourceUrl(location, current.url);
      }
      if (attempt !== current || current.controller.signal.aborted) {
        releaseResource(current);
        return;
      }
      if (!response.ok) {
        const body = await response.text();
        if (attempt !== current || current.controller.signal.aborted) return;
        log('WHEP error ' + response.status + ': ' + body);
        scheduleReconnect(current);
        return;
      }

      const answerSdp = await response.text();
      if (attempt !== current || current.controller.signal.aborted) return;
      await peer.setRemoteDescription({ type: 'answer', sdp: answerSdp });
      if (attempt !== current || current.controller.signal.aborted) return;
      reconnectDelay = 100;
      retrying = false;
      log('WHEP session established');
      emitState();
    } catch (err) {
      if (attempt !== current || current.controller.signal.aborted) return;
      log('WHEP negotiation failed: ' + err.message);
      scheduleReconnect(current);
    } finally {
      clearTimeout(current.requestTimer);
      current.requestTimer = null;
    }
  }

  // ── reconnect ──────────────────────────────────────────────────────────

  function scheduleReconnect(current) {
    if (attempt !== current || reconnectTimer) return;
    retrying = true;
    const delay = reconnectDelay;
    reconnectDelay = Math.min(reconnectDelay * 1.5, 8000);
    log('Reconnecting in ' + (delay / 1000).toFixed(1) + 's...');
    emitState();
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      if (attempt === current) connect();
    }, delay);
  }

  // ── cleanup ────────────────────────────────────────────────────────────

  function cleanup(closeDelayedContext = true) {
    const previous = attempt;
    attempt = null;
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (previous) {
      clearTimeout(previous.requestTimer);
      previous.requestTimer = null;
      previous.controller.abort();
      if (previous.cancelIce) previous.cancelIce();
      releaseResource(previous);
      if (previous.peer) previous.peer.close();
    }
    // Keep the current player attached during recovery so Pause/Play still updates
    // its state while the replacement negotiates. Stop and source changes detach it.
    if (closeDelayedContext) {
      if (_audioEl) _audioEl.srcObject = null;
      currentStream = null;
      playbackBlocked = false;
      cleanupDelayedGraph(true);
    }
  }

  // ── public API ─────────────────────────────────────────────────────────

  return {
    /**
     * @param {object} opts
     * @param {string}          opts.whepUrl  – full WHEP endpoint URL
     * @param {HTMLAudioElement} opts.audioEl  – target audio element
     * @param {number}           opts.audioDelayMs – optional listener-side delay
     * @param {function}        opts.onState  – called with state object on changes
     * @param {function}        opts.onLog    – called with log string
     * @param {boolean}          [opts.autoplay] – false keeps the stream paused when it arrives
     */
    start(opts) {
      cleanup();
      reconnectDelay = 100;
      playOnTrack = opts.autoplay !== false;
      _whepUrl = opts.whepUrl;
      _audioEl = opts.audioEl;
      _audioDelayMs = Math.max(0, parseInt(opts.audioDelayMs || 0, 10) || 0);
      _onState = opts.onState || (() => {});
      _onLog   = opts.onLog   || (() => {});
      retrying = false;
      if (_audioDelayMs > 0) {
        prepareDelayedContext();
      }
      connect();
    },

    setAudioDelayMs(audioDelayMs) {
      const nextDelayMs = Math.max(0, parseInt(audioDelayMs || 0, 10) || 0);
      if (nextDelayMs === _audioDelayMs) return;
      _audioDelayMs = nextDelayMs;
      if (currentStream) {
        const autoplay = !_audioEl.paused;
        if (_audioDelayMs > 0) {
          attachDelayedStream(currentStream, autoplay);
        } else {
          attachDirectStream(currentStream, autoplay);
        }
      }
      emitState();
    },

    /**
     * Move playback to another element without renegotiating, e.g. from a muted
     * standby element to the visible player once this stream is the one to hear.
     * @param {HTMLAudioElement} audioEl
     * @param {boolean} autoplay – false keeps the new element paused
     */
    setAudioElement(audioEl, autoplay = true) {
      if (audioEl === _audioEl) return;
      const previous = _audioEl;
      _audioEl = audioEl;
      if (previous) {
        previous.pause();
        previous.srcObject = null;
      }
      if (currentStream) {
        if (delayedAudio.output) {
          // The delay line already holds the last _audioDelayMs of audio; a new one would start empty.
          audioEl.srcObject = delayedAudio.output.stream;
          playAudio(autoplay);
        } else {
          attachDirectStream(currentStream, autoplay);
        }
      } else {
        // The track arrives later and plays only if this says so.
        playOnTrack = autoplay;
      }
      // The player has the autoplay attribute, which would start it anyway.
      if (!autoplay) audioEl.pause();
      emitState();
    },

    resume() {
      resumeDelayedContext();
      if (_audioEl && _audioEl.srcObject && _audioEl.paused) {
        playAudioEl();
      }
    },

    /** Tear down the session. */
    stop() {
      cleanup();
      retrying = false;
      playbackBlocked = false;
      emitState();
    },
  };
}

const WhepListener = createWhepClient();
