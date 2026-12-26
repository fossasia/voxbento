'use strict';

(function() {
  document.addEventListener('DOMContentLoaded', function() {
    const configEl = document.getElementById('embed-config');
    if (!configEl) {
      console.error('Embed configuration not found.');
      return;
    }
    
    let config;
    try {
      config = JSON.parse(configEl.textContent);
    } catch (e) {
      console.error('Failed to parse embed configuration:', e);
      return;
    }

    const WHEP_URL    = config.whep_url;
    const CAPTION_URL = config.caption_url;
    const CAPTIONS_ON = config.captions_enabled;
    const EMBED_TOKEN = config.token;
    const TARGET_LANG = config.target_lang_code;
    const SOURCE_LANG = config.source_lang_code;

    const audioEl    = document.getElementById('embed-audio');
    const playBtn    = document.getElementById('play-btn');
    const statusDot  = document.getElementById('status-dot');
    const statusText = document.getElementById('status-text');
    const captionsEl = document.getElementById('captions-box') || null;

    let playing = false;

    function setStatus(state, text) {
      statusDot.className = 'status-dot ' + (state || '');
      statusText.textContent = text;
    }

    function setExpired() {
      setStatus('error', 'Session expired');
      playBtn.textContent = '\u26a0 Session Expired \u2014 Reload Host Page';
      playBtn.disabled = true;
    }

    const whep = createWhepClient();

    whep.start({
      whepUrl: WHEP_URL,
      audioEl: audioEl,
      audioDelayMs: config.audio_delay_ms,
      onState: function(s) {
        if (config.headless) {
          window.parent.postMessage({
            source: 'voxbento-embed',
            v: 1,
            type: 'booth_state',
            payload: { state: s.peerConnection }
          }, config.target_origin);
        }

        if (s.peerConnection === 'connected') {
          setStatus('live', 'Live');
          playBtn.disabled = false;
          playBtn.textContent = playing ? '\u23f8  Pause' : '\u25b6  Play Audio';
        } else if (s.peerConnection === 'failed' || s.peerConnection === 'closed') {
          setStatus('error', 'Stream unavailable');
          playBtn.disabled = false;
        } else {
          setStatus('connecting', 'Connecting\u2026');
        }
      },
      onLog: function() {},
    });

    playBtn.addEventListener('click', function() {
      if (!playing) {
        audioEl.play().then(function() {
          playing = true;
          playBtn.textContent = '\u23f8  Pause';
        }).catch(function() {
          setStatus('error', 'Playback blocked \u2014 check browser permissions');
        });
      } else {
        audioEl.pause();
        playing = false;
        playBtn.textContent = '\u25b6  Play Audio';
      }
    });

    if (CAPTIONS_ON && captionsEl) {
      var wsProto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      var urlPath = new URL(CAPTION_URL).pathname;
      var wsUrl = wsProto + '//' + window.location.host + urlPath + '?token=' + encodeURIComponent(EMBED_TOKEN);
      var captionWs = null;
      var captionRetryDelayMs = 1000;

      var historyEl = document.getElementById('embed-caption-history');
      var currentEl = document.getElementById('embed-caption-current');
      var maxHistoryDOM = 50;
      // How close to the bottom (in px) still counts as "following" the captions.
      var FOLLOW_THRESHOLD_PX = 40;
      
      var captionHistoryHeadless = [];
      var maxHistoryHeadless = 2;
      var seenFinalSegmentKeys = [];
      var maxSeenFinalKeys = 50;

      function rememberFinalSegment(msg) {
        var key = msg.segment_id != null ? String(msg.segment_id) : (msg.seq != null ? 'seq:' + msg.seq : null);
        if (!key) return false;
        if (seenFinalSegmentKeys.indexOf(key) !== -1) return true;
        seenFinalSegmentKeys.push(key);
        if (seenFinalSegmentKeys.length > maxSeenFinalKeys) {
          seenFinalSegmentKeys.shift();
        }
        return false;
      }

      function handleCaptionMessage(ev) {
        try {
          var msg = JSON.parse(ev.data);
          var normSource = (SOURCE_LANG || '').trim().toLowerCase();
          var normTarget = (TARGET_LANG || '').trim().toLowerCase();
          var msgLang = typeof msg.language_code === 'string' ? msg.language_code.trim().toLowerCase() : '';
          var isTranslating = Boolean(normTarget && normTarget !== normSource);
          var isTranslatedMsg =
            msg.type === 'translated_caption' ||
            (msg.type === 'translation' && (!msgLang || msgLang === normTarget));
          var isValid = false;
          if (config.headless) {
            isValid = isTranslating ? isTranslatedMsg : (msg.type === 'caption' || isTranslatedMsg);
          } else {
            // Visible UI: Only show one language track to prevent overlapping text
            isValid = isTranslating ? isTranslatedMsg : msg.type === 'caption';
          }

          if (isValid) {
            var status = msg.status || 'final';
            var text = (msg.text || '').trim();

            if (config.headless) {
              // Headless: maintain a short array buffer and send concatenated string
              if (status === 'clear') {
                captionHistoryHeadless = [];
                text = '';
              } else if (status === 'final') {
                if (rememberFinalSegment(msg)) {
                  return;
                }
                if (text) {
                  captionHistoryHeadless.push(text);
                  if (captionHistoryHeadless.length > maxHistoryHeadless) {
                    captionHistoryHeadless.shift();
                  }
                }
                text = '';
              }
              var displayText = captionHistoryHeadless.concat(text ? [text] : []).join(' ');

              window.parent.postMessage({
                source: 'voxbento-embed',
                v: 1,
                type: 'subtitle',
                payload: { 
                  text: displayText, 
                  language: msgLang || (isTranslatedMsg ? normTarget : normSource),
                  msg_type: msg.type,
                  raw_status: status,
                  raw_text: msg.text
                }
              }, config.target_origin);
            } else {
              // Visible UI: build a DOM history like Voxbento's main listener UI.
              // Follow new captions only while the viewer is already at the bottom,
              // so scrolling up to re-read a line is not undone by the next partial.
              var followLatest =
                captionsEl.scrollHeight - captionsEl.scrollTop - captionsEl.clientHeight <= FOLLOW_THRESHOLD_PX;
              if (status === 'clear') {
                currentEl.textContent = '';
              } else if (status === 'final') {
                if (text) {
                  var p = document.createElement('div');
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
                captionsEl.scrollTop = captionsEl.scrollHeight;
              }

            }
          }
        } catch (_) {}
      }

      function openCaptionWs() {
        var ws = new WebSocket(wsUrl);
        captionWs = ws;
        ws.onopen = function() {
          captionRetryDelayMs = 1000;
        };
        ws.onmessage = handleCaptionMessage;
        ws.onclose = function(ev) {
          if (ev.code === 4001) { setExpired(); return; }
          // 4003: the token is for another event, so reconnecting cannot help.
          if (ev.code === 4003 || captionWs !== ws) return;
          // Any other close (network drop, server restart, proxy timeout) would
          // otherwise stop captions until the host page is reloaded.
          captionWs = null;
          // Wait between half and all of the current delay, so embeds dropped by the same
          // restart do not all reconnect at the same moment.
          setTimeout(openCaptionWs, captionRetryDelayMs * (0.5 + Math.random() / 2));
          captionRetryDelayMs = Math.min(captionRetryDelayMs * 2, 15000);
        };
      }

      openCaptionWs();
    }

    if (config.headless) {
      window.addEventListener('message', function(event) {
        if (config.allowed_origins.length > 0 && !config.allowed_origins.includes(event.origin)) return;
        if (!event.data || event.data.source !== 'voxbento-parent') return;

        if (event.data.type === 'play') {
          audioEl.play().then(function() {
            playing = true;
          }).catch(function(err) {
            window.parent.postMessage({
              source: 'voxbento-embed',
              v: 1,
              type: 'error',
              payload: { code: 'autoplay_blocked', message: err.message }
            }, config.target_origin);
          });
        }
        if (event.data.type === 'pause') {
          audioEl.pause();
          playing = false;
        }
        if (event.data.type === 'set_volume') {
          const v = Number(event.data.volume);
          if (v >= 0 && v <= 1) audioEl.volume = v;
        }
      });
    }
  });
})();
