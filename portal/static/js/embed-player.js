export function isJwtExpired(token, nowSeconds = Date.now() / 1000) {
  if (!token || typeof token !== 'string') return false;
  const parts = token.split('.');
  if (parts.length !== 3) return false;
  try {
    const base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    const padded = base64 + '='.repeat((4 - (base64.length % 4)) % 4);
    const json = typeof atob === 'function'
      ? atob(padded)
      : Buffer.from(padded, 'base64').toString('utf8');
    const payload = JSON.parse(json);
    return typeof payload.exp === 'number' && payload.exp <= nowSeconds;
  } catch (err) {
    console.error('Failed to decode embed token expiry:', err);
    return false;
  }
}

export function initEmbedPlayer(env = {}) {
  const doc = env.document || document;
  const win = env.window || window;
  const WebSocketCtor = env.WebSocket || win.WebSocket;
  const AudioContextCtor = env.AudioContext || win.AudioContext || win.webkitAudioContext;
  const whepFactory = env.createWhepClient || win.createWhepClient;
  const ttsParser = env.TTSParser || win.TTSParser;
  const audioSchedulerFactory = env.AudioScheduler || win.AudioScheduler;
  const schedule = env.setTimeout || win.setTimeout.bind(win);
  const cancel = env.clearTimeout || win.clearTimeout.bind(win);

  const configEl = doc.getElementById('embed-config');
  if (!configEl) {
    console.error('Embed configuration not found.');
    return null;
  }

  let config;
  try {
    config = JSON.parse(configEl.textContent);
  } catch (err) {
    console.error('Failed to parse embed configuration:', err);
    return null;
  }

  let AUDIO_MODE = config.audio_mode || 'whep';
  let WHEP_URL = config.whep_url || '';
  let TTS_URL = config.tts_url || '';
  let CAPTION_URL = config.caption_url || '';
  const CAPTIONS_ON = Boolean(config.captions_enabled);
  const CAPTIONS_REQUESTED = Boolean('captions_requested' in config ? config.captions_requested : config.captions_enabled);
  let captionsActive = CAPTIONS_ON;
  let EMBED_TOKEN = config.token || '';
  let TARGET_LANG = config.target_lang_code || '';
  let SOURCE_LANG = config.source_lang_code || '';
  const AUDIO_DELAY_MS = Math.min(Math.max(Number(config.audio_delay_ms) || 0, 0), 10000);
  const SESSION_URL = config.session_url || '';
  const fetchFn = env.fetch || (typeof win.fetch === 'function' ? win.fetch.bind(win) : null);
  let refreshPromise = null;
  let channelGeneration = 0;

  function refreshWidgetSession() {
    if (!SESSION_URL || !fetchFn || expired) return Promise.resolve('revoked');
    if (refreshPromise) return refreshPromise;
    const widgetKey = new URLSearchParams(win.location.search || '').get('key') || '';
    const url = SESSION_URL + '?key=' + encodeURIComponent(widgetKey);
    refreshPromise = fetchFn(url, { cache: 'no-store' })
      .then((res) => {
        if (!res) return { status: 'retry', data: null };
        if (res.status === 401 || res.status === 403) return { status: 'revoked', data: null };
        if (res.status === 429 || res.status >= 500) return { status: 'retry', data: null };
        if (!res.ok) return { status: 'revoked', data: null };
        return res.json().then((data) => ({ status: 'ok', data }));
      })
      .then(({ status, data }) => {
        if (status !== 'ok') return status;
        if (data && data.token) {
          EMBED_TOKEN = data.token;
          return 'ok';
        }
        return 'revoked';
      })
      .catch(() => 'retry')
      .finally(() => {
        refreshPromise = null;
      });
    return refreshPromise;
  }

  const audioEl = doc.getElementById('embed-audio');
  const playBtn = doc.getElementById('play-btn');
  const statusDot = doc.getElementById('status-dot');
  const statusText = doc.getElementById('status-text');
  const messageEl = doc.getElementById('embed-message');
  const captionsEl = doc.getElementById('captions-box') || null;
  const captionsScrollEl = doc.getElementById('embed-caption-scroll') || captionsEl;

  const PLAY_SVG = '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M4 2.75a.75.75 0 0 1 1.14-.64l8.5 5.25a.75.75 0 0 1 0 1.28l-8.5 5.25A.75.75 0 0 1 4 13.25V2.75Z"/></svg>';
  const PAUSE_SVG = '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M4.25 3a.75.75 0 0 0-.75.75v8.5c0 .414.336.75.75.75h1.5a.75.75 0 0 0 .75-.75v-8.5A.75.75 0 0 0 5.75 3h-1.5Zm6 0a.75.75 0 0 0-.75.75v8.5c0 .414.336.75.75.75h1.5a.75.75 0 0 0 .75-.75v-8.5a.75.75 0 0 0-.75-.75h-1.5Z"/></svg>';

  function syncPlayingDotClass() {
    if (!statusDot) return;
    const base = (statusDot.className || '').replace(/\s*\bplaying\b/g, '').trim();
    statusDot.className = playing ? base + ' playing' : base;
  }

  function setPlayBtnPlaying(isPlaying) {
    syncPlayingDotClass();
    if (!playBtn) return;
    if (typeof playBtn.setAttribute === 'function') {
      playBtn.setAttribute('aria-label', isPlaying ? 'Pause audio' : 'Play audio');
    }
    if ('innerHTML' in playBtn) {
      playBtn.innerHTML = isPlaying ? PAUSE_SVG : PLAY_SVG;
    } else {
      playBtn.textContent = isPlaying ? 'Pause' : 'Play';
    }
  }

  function setMessage(text) {
    if (!messageEl) return;
    messageEl.textContent = text || '';
    messageEl.hidden = !text;
  }

  let playing = false;
  let expired = false;
  let captionWs = null;
  let ttsWs = null;
  let captionRetryTimer = null;
  let ttsRetryTimer = null;

  function postToParent(type, payload) {
    if (!config.headless || !win.parent) return;
    win.parent.postMessage(
      { source: 'voxbento-embed', v: 1, type, payload },
      config.target_origin,
    );
  }

  let lastStatus = null;

  function setStatus(state, text, transient = false) {
    if (!transient) lastStatus = [state, text];
    statusDot.className = 'status-dot ' + (state || '') + (playing ? ' playing' : '');
    statusText.textContent = text;
  }

  function setExpired(reason) {
    if (expired) return;
    expired = true;
    playing = false;
    setStatus('error', 'Ended');
    if (playBtn) {
      playBtn.hidden = true;
      playBtn.disabled = true;
    }
    const hint = (reason && reason.hint) || 'Reload the page to keep listening.';
    const code = (reason && reason.code) || 'session_expired';
    const message = (reason && reason.message) || 'Embed token expired';
    setMessage(hint);
    if (audioController && audioController.stop) audioController.stop();
    if (captionRetryTimer) { cancel(captionRetryTimer); captionRetryTimer = null; }
    if (ttsRetryTimer) { cancel(ttsRetryTimer); ttsRetryTimer = null; }
    if (captionWs) { const ws = captionWs; captionWs = null; ws.close(); }
    if (ttsWs) { const ws = ttsWs; ttsWs = null; ws.close(); }
    postToParent('error', { code, message });
  }

  function buildWsUrl(httpOrWsUrl) {
    const wsProto = win.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const urlPath = new URL(httpOrWsUrl).pathname;
    return wsProto + '//' + win.location.host + urlPath + '?token=' + encodeURIComponent(EMBED_TOKEN);
  }

  // ── Audio Controllers ──────────────────────────────────────────────────

  function createWhepController() {
    const whep = whepFactory();
    let detached = false;
    whep.start({
      whepUrl: WHEP_URL,
      audioEl,
      audioDelayMs: config.audio_delay_ms,
      onState(s) {
        if (detached) return;
        postToParent('booth_state', { state: s.peerConnection });
        if (s.peerConnection === 'connected') {
          setStatus('live', 'Live');
          if (playBtn) playBtn.disabled = false;
          setPlayBtnPlaying(playing);
        } else if (s.peerConnection === 'failed' || s.peerConnection === 'closed') {
          setStatus('error', 'Stream unavailable');
          if (playBtn) playBtn.disabled = false;
        } else {
          setStatus('connecting', 'Connecting\u2026');
        }
      },
      onLog() {},
    });

    let whepPlayRequestId = 0;

    function onAudioPlaying() {
      if (detached || expired) return;
      playing = true;
      setMessage('');
      if (lastStatus) setStatus(lastStatus[0], lastStatus[1]);
      setPlayBtnPlaying(true);
    }

    function onAudioPaused() {
      if (detached || expired) return;
      playing = false;
      setPlayBtnPlaying(false);
    }

    if (audioEl && typeof audioEl.addEventListener === 'function') {
      audioEl.addEventListener('playing', onAudioPlaying);
      audioEl.addEventListener('pause', onAudioPaused);
      audioEl.addEventListener('ended', onAudioPaused);
    }

    return {
      play() {
        if (expired) return Promise.reject(new Error('Session expired'));
        const reqId = ++whepPlayRequestId;
        return audioEl.play().then(
          () => {
            if (reqId !== whepPlayRequestId) return;
            if (expired) {
              audioEl.pause();
              return;
            }
            playing = true;
            setMessage('');
            if (lastStatus) setStatus(lastStatus[0], lastStatus[1]);
            setPlayBtnPlaying(true);
          },
          (err) => {
            if (reqId !== whepPlayRequestId || expired) return;
            throw err;
          },
        );
      },
      pause() {
        whepPlayRequestId++;
        audioEl.pause();
        playing = false;
        setPlayBtnPlaying(false);
      },
      stop() {
        detached = true;
        whepPlayRequestId++;
        if (audioEl && typeof audioEl.removeEventListener === 'function') {
          audioEl.removeEventListener('playing', onAudioPlaying);
          audioEl.removeEventListener('pause', onAudioPaused);
          audioEl.removeEventListener('ended', onAudioPaused);
        }
        if (whep && typeof whep.stop === 'function') whep.stop();
        audioEl.pause();
        playing = false;
      },
      setVolume(v) {
        audioEl.volume = v;
      },
    };
  }

  function createTtsController() {
    let audioCtx = null;
    let gainNode = null;
    let audioScheduler = null;
    let playRequestId = 0;
    let resumeInFlight = false;
    let currentVolume = 1;
    let ttsRetryDelayMs = 1000;
    let segmentStore = Object.create(null);
    let expectedSeq = null;
    let isSegmentPlaying = false;
    let seqWaitTimer = null;
    let fallbackQueueTimer = null;
    const delayTimers = new Set();

    function ensureAudioGraph() {
      if (!audioCtx) {
        const ctx = new AudioContextCtor();
        const gain = ctx.createGain();
        gain.gain.value = currentVolume;
        gain.connect(ctx.destination);
        const sched = audioSchedulerFactory.create(ctx, {
          jitterBufferSec: 0.25,
          comfortNoiseEnabled: false,
          destination: gain,
        });
        audioCtx = ctx;
        gainNode = gain;
        audioScheduler = sched;
      }
      return audioCtx;
    }

    function clearPendingPlayback() {
      delayTimers.forEach((t) => cancel(t));
      delayTimers.clear();
      if (seqWaitTimer) { cancel(seqWaitTimer); seqWaitTimer = null; }
      if (fallbackQueueTimer) { cancel(fallbackQueueTimer); fallbackQueueTimer = null; }
      segmentStore = Object.create(null);
      expectedSeq = null;
      isSegmentPlaying = false;
      if (audioScheduler) {
        audioScheduler.reset();
      }
    }

    function advanceSeq(seqId) {
      isSegmentPlaying = false;
      delete segmentStore[seqId];
      expectedSeq++;
      fallbackQueueTimer = schedule(pumpSegmentQueue, 30);
    }

    function pumpSegmentQueue() {
      if (!playing || isSegmentPlaying) return;
      const nextSeg = segmentStore[expectedSeq];
      if (!nextSeg) {
        if (!seqWaitTimer) {
          seqWaitTimer = schedule(() => {
            seqWaitTimer = null;
            const storedSeqs = Object.keys(segmentStore).map(Number).filter((n) => !isNaN(n)).sort((a, b) => a - b);
            const nextAvailable = storedSeqs.find((s) => s > expectedSeq);
            if (nextAvailable !== undefined) {
              expectedSeq = nextAvailable;
              pumpSegmentQueue();
            }
          }, 1500);
        }
        return;
      }

      if (seqWaitTimer) { cancel(seqWaitTimer); seqWaitTimer = null; }
      isSegmentPlaying = true;

      if (nextSeg.error || nextSeg.empty) {
        advanceSeq(expectedSeq);
        return;
      }

      if (nextSeg.audioBuffer && audioScheduler) {
        const finishedSeq = expectedSeq;
        audioScheduler.scheduleBuffer(nextSeg.audioBuffer);
        advanceSeq(finishedSeq);
      } else {
        // Waiting for Stage 2 audio: arm seqWaitTimer so a dropped Stage-2 frame cannot stall forever.
        isSegmentPlaying = false;
        if (!seqWaitTimer) {
          const elapsed = Date.now() - (nextSeg.receivedAt || Date.now());
          seqWaitTimer = schedule(() => {
            seqWaitTimer = null;
            if (segmentStore[expectedSeq]) {
              segmentStore[expectedSeq].error = 'tts_timeout';
            }
            pumpSegmentQueue();
          }, Math.max(0, 65000 - elapsed));
        }
      }
    }

    function processFrame(frame) {
      if (!playing) return;
      const seq = frame.header && frame.header.seq;
      if (!seq) return;
      if (expectedSeq === null || expectedSeq === undefined) expectedSeq = seq;
      if (seq < expectedSeq) return;

      const hasAudio = Boolean(!frame.header.error && frame.audioBytes && frame.audioBytes.byteLength > 0);
      let audioBuffer = null;
      if (hasAudio && audioCtx) {
        const aligned = frame.audioBytes.buffer.slice(
          frame.audioBytes.byteOffset,
          frame.audioBytes.byteOffset + frame.audioBytes.byteLength,
        );
        const int16 = new Int16Array(aligned);
        const float32 = new Float32Array(int16.length);
        for (let i = 0; i < int16.length; i++) {
          float32[i] = int16[i] / 32768.0;
        }
        audioBuffer = audioCtx.createBuffer(1, float32.length, 24000);
        audioBuffer.copyToChannel(float32, 0);
      }

      segmentStore[seq] = {
        seq,
        error: frame.header.error || (frame.header.audio_pending === false && !hasAudio ? 'no_audio' : null),
        empty: !frame.header.translation && !frame.header.error && frame.header.audio_pending === false,
        audioBuffer,
        receivedAt: (segmentStore[seq] && segmentStore[seq].receivedAt) || Date.now(),
      };

      const storedSeqs = Object.keys(segmentStore).map(Number).sort((a, b) => a - b);
      if (storedSeqs.length > 5) {
        while (storedSeqs.length > 5) {
          const oldest = storedSeqs.shift();
          delete segmentStore[oldest];
        }
        expectedSeq = storedSeqs[0];
        if (seqWaitTimer) {
          cancel(seqWaitTimer);
          seqWaitTimer = null;
        }
      }
      pumpSegmentQueue();
    }

    function openTtsWs() {
      if (expired || !TTS_URL) return;
      let receivedFrame = false;
      const ws = new WebSocketCtor(buildWsUrl(TTS_URL));
      ws.binaryType = 'arraybuffer';
      ttsWs = ws;
      setStatus('connecting', 'Connecting\u2026');
      postToParent('booth_state', { state: 'connecting' });

      ws.onopen = function () {
        if (ttsWs !== ws) return;
        setStatus('connecting', 'Waiting for speaker');
        if (playBtn) playBtn.disabled = false;
        setPlayBtnPlaying(playing);
        postToParent('booth_state', { state: 'connected' });
      };

      ws.onmessage = function (ev) {
        if (ttsWs !== ws) return;
        ttsRetryDelayMs = 1000;
        if (!(ev.data instanceof ArrayBuffer)) return;
        if (!receivedFrame) {
          receivedFrame = true;
          setStatus('live', 'Live');
        }
        if (!playing) return;
        try {
          const frame = ttsParser.parseFrame(ev.data);
          if (AUDIO_DELAY_MS > 0) {
            const timer = schedule(() => {
              delayTimers.delete(timer);
              processFrame(frame);
            }, AUDIO_DELAY_MS);
            delayTimers.add(timer);
          } else {
            processFrame(frame);
          }
        } catch (err) {
          console.error('TTS frame parse error:', err);
        }
      };

      ws.onclose = function (ev) {
        if (ttsWs !== ws) return;
        ttsWs = null;
        clearPendingPlayback();
        if (ev.code === 4001 || (ev.code === 1006 && isJwtExpired(EMBED_TOKEN))) {
          if (SESSION_URL) {
            const gen = channelGeneration;
            refreshWidgetSession().then((result) => {
              if (expired || gen !== channelGeneration) return;
              if (result === 'ok') {
                openTtsWs();
              } else if (result === 'retry') {
                setStatus('connecting', 'Reconnecting\u2026');
                ttsRetryTimer = schedule(openTtsWs, ttsRetryDelayMs * (0.5 + Math.random() / 2));
                ttsRetryDelayMs = Math.min(ttsRetryDelayMs * 2, 15000);
              } else {
                setExpired();
              }
            });
            return;
          }
          setExpired();
          return;
        }
        if (ev.code === 4003) {
          if (SESSION_URL) {
            setExpired({
              code: 'access_denied',
              message: 'Audio access denied',
              hint: 'This widget has been disabled or its key was updated.',
            });
          } else {
            setExpired();
          }
          return;
        }
        setStatus('connecting', 'Reconnecting\u2026');
        postToParent('booth_state', { state: 'connecting' });
        ttsRetryTimer = schedule(openTtsWs, ttsRetryDelayMs * (0.5 + Math.random() / 2));
        ttsRetryDelayMs = Math.min(ttsRetryDelayMs * 2, 15000);
      };
    }

    openTtsWs();

    return {
      play() {
        if (expired) return Promise.reject(new Error('Session expired'));
        const reqId = ++playRequestId;
        return Promise.resolve()
          .then(() => {
            if (reqId !== playRequestId || expired) return null;
            return ensureAudioGraph();
          })
          .then((ctx) => {
            if (!ctx || reqId !== playRequestId || expired) return null;
            resumeInFlight = true;
            return ctx.resume().then(
              () => {
                resumeInFlight = false;
                return ctx;
              },
              (err) => {
                resumeInFlight = false;
                if (reqId !== playRequestId || expired) return null;
                throw err;
              },
            );
          })
          .then((ctx) => {
            if (!ctx || reqId !== playRequestId || expired) return;
            if (ctx.state !== 'running') {
              throw new Error('AudioContext resume blocked');
            }
            playing = true;
            setMessage('');
            if (lastStatus) setStatus(lastStatus[0], lastStatus[1]);
            setPlayBtnPlaying(true);
          });
      },
      pause() {
        const reqId = ++playRequestId;
        playing = false;
        clearPendingPlayback();
        if (audioCtx && (audioCtx.state === 'running' || resumeInFlight)) {
          Promise.resolve(audioCtx.suspend()).catch((err) => {
            if (reqId === playRequestId) console.error('AudioContext suspend failed:', err);
          });
        }
        setPlayBtnPlaying(false);
      },
      stop() {
        const reqId = ++playRequestId;
        playing = false;
        clearPendingPlayback();
        if (audioCtx) {
          const ctx = audioCtx;
          audioCtx = null;
          gainNode = null;
          audioScheduler = null;
          if (typeof ctx.close === 'function' && ctx.state !== 'closed') {
            Promise.resolve(ctx.close()).catch((err) => {
              if (reqId === playRequestId) console.error('AudioContext close failed:', err);
            });
          } else if (ctx.state === 'running' || resumeInFlight) {
            Promise.resolve(ctx.suspend()).catch((err) => {
              if (reqId === playRequestId) console.error('AudioContext suspend failed:', err);
            });
          }
        }
      },
      setVolume(v) {
        currentVolume = v;
        if (gainNode) gainNode.gain.value = v;
      },
    };
  }

  function createNoneController() {
    if (playBtn) playBtn.hidden = true;
    if (CAPTIONS_ON && (captionsEl || config.headless) && CAPTION_URL) {
      setStatus('connecting', 'Connecting captions\u2026');
    } else {
      setStatus('error', 'Captions unavailable');
    }
    return {
      play() { return Promise.resolve(); },
      pause() {},
      setVolume() {},
    };
  }

  let audioController =
    AUDIO_MODE === 'tts'
      ? createTtsController()
      : AUDIO_MODE === 'none'
        ? createNoneController()
        : createWhepController();

  if (playBtn) {
    playBtn.addEventListener('click', function () {
      if (AUDIO_MODE === 'none') return;
      if (!playing) {
        audioController.play().catch((err) => {
          console.error('Playback blocked:', err);
          setStatus('error', 'Audio blocked', true);
          setMessage('Tap play to allow sound');
        });
      } else {
        audioController.pause();
      }
    });
  }

  // ── Captions WebSocket ─────────────────────────────────────────────────

  let captionRetryDelayMs = 1000;
  const historyEl = doc.getElementById('embed-caption-history');
  const currentEl = doc.getElementById('embed-caption-current');
  const maxHistoryDOM = 50;
  const FOLLOW_THRESHOLD_PX = 40;
  let captionHistoryHeadless = [];
  const maxHistoryHeadless = 2;

  function isCaptionRelevant(msg) {
    if (config.headless) {
      if (msg.type === 'caption') return true;
      if (msg.type === 'translated_caption' && (!msg.language_code || msg.language_code === TARGET_LANG)) return true;
      if (msg.type === 'translation' && msg.language_code === TARGET_LANG) return true;
      return false;
    }
    const isTranslating = Boolean(TARGET_LANG && TARGET_LANG !== SOURCE_LANG) || AUDIO_MODE !== 'whep';
    if (isTranslating) {
      if (msg.type === 'translated_caption' && (!msg.language_code || msg.language_code === TARGET_LANG)) return true;
      if (msg.type === 'translation' && msg.language_code === TARGET_LANG) return true;
      return false;
    }
    return msg.type === 'caption';
  }

    function handleCaptionMessage(ev) {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch (err) {
        console.error('Invalid caption JSON:', err);
        return;
      }
      if (!isCaptionRelevant(msg)) return;

      const status = (msg.type === 'translation' || msg.type === 'translated_caption')
        ? 'final'
        : (msg.status || 'final');
      let text = (msg.text || '').trim();

      if (config.headless) {
        if (status === 'clear') {
          captionHistoryHeadless = [];
          text = '';
        } else if (status === 'final') {
          if (text) {
            captionHistoryHeadless.push(text);
            if (captionHistoryHeadless.length > maxHistoryHeadless) {
              captionHistoryHeadless.shift();
            }
          }
          text = '';
        }
        const displayText = captionHistoryHeadless.concat(text ? [text] : []).join(' ');
        postToParent('subtitle', {
          text: displayText,
          language: msg.language_code || TARGET_LANG || SOURCE_LANG,
          msg_type: msg.type,
          raw_status: status,
          raw_text: msg.text,
        });
        return;
      }

      const followLatest =
        captionsScrollEl.scrollHeight - captionsScrollEl.scrollTop - captionsScrollEl.clientHeight <= FOLLOW_THRESHOLD_PX;
      if (status === 'clear') {
        currentEl.textContent = '';
      } else if (status === 'final') {
        if (text) {
          const p = doc.createElement('div');
          p.textContent = text;
          historyEl.appendChild(p);
          while (historyEl.children.length > maxHistoryDOM) {
            historyEl.removeChild(historyEl.firstChild);
          }
        }
        currentEl.textContent = '';
      } else if (status === 'partial') {
        currentEl.textContent = text;
      }

      if (historyEl.children.length === 0 && !currentEl.textContent) {
        captionsEl.classList.add('empty');
      } else {
        captionsEl.classList.remove('empty');
      }
      if (followLatest) {
        captionsScrollEl.scrollTop = captionsScrollEl.scrollHeight;
      }
    }

  function openCaptionWs() {
    if (expired || !captionsActive || !(captionsEl || config.headless) || !CAPTION_URL) return;
    const ws = new WebSocketCtor(buildWsUrl(CAPTION_URL));
    captionWs = ws;
    ws.onopen = function () {
      if (captionWs !== ws) return;
      if (AUDIO_MODE === 'none') {
        setStatus('captions', 'Live');
        postToParent('booth_state', { state: 'connected' });
      }
    };
    ws.onmessage = function (ev) {
      if (captionWs !== ws) return;
      captionRetryDelayMs = 1000;
      handleCaptionMessage(ev);
    };
    ws.onclose = function (ev) {
      if (captionWs !== ws) return;
      if (ev.code === 4001) {
        if (SESSION_URL) {
          captionWs = null;
          const gen = channelGeneration;
          refreshWidgetSession().then((result) => {
            if (expired || gen !== channelGeneration) return;
            if (result === 'ok') {
              openCaptionWs();
            } else if (result === 'retry') {
              if (AUDIO_MODE === 'none') setStatus('connecting', 'Reconnecting\u2026');
              captionRetryTimer = schedule(openCaptionWs, captionRetryDelayMs * (0.5 + Math.random() / 2));
              captionRetryDelayMs = Math.min(captionRetryDelayMs * 2, 15000);
            } else {
              setExpired();
            }
          });
          return;
        }
        setExpired();
        return;
      }
      if (ev.code === 4003) {
        captionWs = null;
        if (SESSION_URL) {
          setExpired({
            code: 'access_denied',
            message: 'Captions access denied',
            hint: 'This widget has been disabled or its key was updated.',
          });
          return;
        }
        if (AUDIO_MODE === 'none') setStatus('error', 'Access denied');
        postToParent('error', { code: 'access_denied', message: 'Captions access denied' });
        return;
      }
      captionWs = null;
      if (AUDIO_MODE === 'none') {
        setStatus('connecting', 'Reconnecting\u2026');
        postToParent('booth_state', { state: 'connecting' });
      }
      captionRetryTimer = schedule(openCaptionWs, captionRetryDelayMs * (0.5 + Math.random() / 2));
      captionRetryDelayMs = Math.min(captionRetryDelayMs * 2, 15000);
    };
  }

  if (CAPTIONS_ON && (captionsEl || config.headless) && CAPTION_URL) {
    openCaptionWs();
  }

  // ── Channel Switcher (Multi-Language Room Widget) ─────────────────────

  const channelSelect = doc.getElementById('embed-channel-select');
  if (channelSelect && Array.isArray(config.channels) && config.channels.length > 1) {
    channelSelect.addEventListener('change', function () {
      if (expired) return;
      const next = config.channels.find((c) => c.key === channelSelect.value);
      if (!next) return;
      channelGeneration++;
      if (audioController && audioController.stop) audioController.stop();
      if (ttsRetryTimer) { cancel(ttsRetryTimer); ttsRetryTimer = null; }
      if (captionRetryTimer) { cancel(captionRetryTimer); captionRetryTimer = null; }
      if (ttsWs) { const ws = ttsWs; ttsWs = null; ws.close(); }
      if (captionWs) { const ws = captionWs; captionWs = null; ws.close(); }

      AUDIO_MODE = next.audio_mode || 'whep';
      WHEP_URL = next.whep_url || '';
      TTS_URL = next.tts_url || '';
      CAPTION_URL = next.caption_url || '';
      SOURCE_LANG = next.source_lang_code || '';
      TARGET_LANG = next.target_lang_code || '';
      captionsActive = CAPTIONS_REQUESTED || AUDIO_MODE === 'none';
      const codeUpper = (next.source_lang_code || next.key || '').toUpperCase();
      const modeText = AUDIO_MODE === 'tts' ? ' · AI' : AUDIO_MODE === 'none' ? ' · CC' : '';
      const modeSr = AUDIO_MODE === 'tts' ? ', AI voice' : AUDIO_MODE === 'none' ? ', captions only' : '';
      const labelEl = doc.getElementById('channel-label');
      const labelTextEl = doc.getElementById('channel-label-text');
      const labelSrEl = doc.getElementById('channel-label-sr');
      if (labelEl) labelEl.title = codeUpper + modeSr;
      if (labelTextEl) labelTextEl.textContent = codeUpper + modeText;
      if (labelSrEl) labelSrEl.textContent = codeUpper + modeSr;
      playing = false;
      setPlayBtnPlaying(false);

      if (playBtn) {
        playBtn.hidden = AUDIO_MODE === 'none';
      }
      if (captionsEl) {
        captionsEl.hidden = !captionsActive;
        if (historyEl) historyEl.textContent = '';
        if (currentEl) currentEl.textContent = '';
        captionsEl.classList.add('empty');
      }

      if (AUDIO_MODE === 'none') {
        audioController = createNoneController();
      } else if (AUDIO_MODE === 'tts') {
        audioController = createTtsController();
      } else {
        audioController = createWhepController();
      }
      if (captionsActive && (captionsEl || config.headless) && CAPTION_URL) {
        openCaptionWs();
      }
    });
  }

  // ── Headless Parent Commands ───────────────────────────────────────────

  if (config.headless) {
    win.addEventListener('message', function (event) {
      if (event.source !== win.parent) return;
      if (config.allowed_origins.length > 0 && !config.allowed_origins.includes(event.origin)) return;
      if (!event.data || event.data.source !== 'voxbento-parent') return;

      if (event.data.type === 'play') {
        audioController.play().catch((err) => {
          postToParent('error', { code: 'autoplay_blocked', message: err.message });
        });
      }
      if (event.data.type === 'pause') {
        audioController.pause();
      }
      if (event.data.type === 'set_volume') {
        const v = Number(event.data.volume);
        if (v >= 0 && v <= 1) audioController.setVolume(v);
      }
    });
  }

  return { audioController };
}

if (typeof document !== 'undefined') {
  document.addEventListener('DOMContentLoaded', function () {
    initEmbedPlayer();
  });
}
