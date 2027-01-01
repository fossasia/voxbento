/**
 * AudioScheduler — Jitter-buffered playback queue for TTS audio segments.
 *
 * Instead of playing each incoming audio buffer the instant it arrives
 * (which causes silence gaps between sentences), this scheduler uses
 * the Web Audio API's sample-accurate timing to schedule each buffer to
 * start exactly when the previous one ends.
 *
 * If speech builds up, shorten incoming sentences by overlapping similar
 * waveforms. The sample clock stays unchanged so the voice keeps its pitch.
 *
 * When the queue empties (the speaker pauses), optional comfort noise
 * fades in to avoid jarring digital silence.
 *
 * Usage:
 *   const scheduler = createAudioScheduler(audioCtx, {
 *     jitterBufferSec: 0.25,
 *     comfortNoiseEnabled: true,
 *     comfortNoiseLevelDb: -40,
 *   });
 *   scheduler.scheduleBuffer(decodedAudioBuffer);
 *   scheduler.reset();
 */
'use strict';

/**
 * @param {AudioContext} audioCtx
 * @param {object} [opts]
 * @param {number} [opts.jitterBufferSec=0.25]  Safety margin (seconds) when
 *        re-anchoring after a gap.
 * @param {boolean} [opts.comfortNoiseEnabled=true]  Whether to play comfort
 *        noise when the queue is empty.
 * @param {number} [opts.comfortNoiseLevelDb=-40]  Comfort noise amplitude
 *        in dB (relative to full scale).
 * @param {number} [opts.comfortNoiseFadeSec=0.5]  Fade-in/out duration for
 *        comfort noise transitions.
 * @returns {object} AudioScheduler public API
 */
function createAudioScheduler(audioCtx, opts) {
  opts = opts || {};

  var JITTER_BUFFER_SEC = typeof opts.jitterBufferSec === 'number'
    ? opts.jitterBufferSec : 0.25;
  var COMFORT_NOISE_ENABLED = opts.comfortNoiseEnabled !== false;
  var COMFORT_NOISE_LEVEL_DB = typeof opts.comfortNoiseLevelDb === 'number'
    ? opts.comfortNoiseLevelDb : -40;
  var COMFORT_NOISE_FADE_SEC = typeof opts.comfortNoiseFadeSec === 'number'
    ? opts.comfortNoiseFadeSec : 0.5;
  var destination = opts.destination || audioCtx.destination;

  /** @type {number} audioCtx.currentTime when the last scheduled buffer ends */
  var nextScheduledTime = 0;

  /** @type {Set<AudioBufferSourceNode>} Speech scheduled and not yet finished */
  var scheduledSources = new Set();

  /** @type {AudioBufferSourceNode|null} Currently playing comfort noise source */
  var comfortNoiseSource = null;
  /** @type {GainNode|null} Gain node for comfort noise fade-in/out */
  var comfortNoiseGain = null;
  /** @type {AudioBuffer|null} Cached comfort noise buffer (2 seconds, looping) */
  var comfortNoiseBuffer = null;
  /** @type {boolean} Whether comfort noise is currently audible */
  var comfortNoiseActive = false;

  // ── Speech catch-up ────────────────────────────────────────────────────

  // The TTS feed carries 24 kHz mono PCM. Compare 20 ms windows, allowing
  // 6 ms either side of the desired join to line up the voice's pitch cycles.
  const windowSize = 480;
  const searchRadius = 144;

  function matchingShift(samples, start, target, remaining) {
    let best = 0;
    let bestError = Infinity;
    // After a deferred join, keep the whole search within one window.
    // Clamping just the upper bound can leave no candidates for the rest of the clip.
    target = Math.min(target, windowSize - searchRadius);
    const limit = Math.min(target + searchRadius, remaining);
    for (let shift = target - searchRadius; shift <= limit; shift++) {
      // Sample every fourth point and abandon poor matches early. Squared
      // differences also work on silence without normalizing by signal energy.
      let error = 0;
      for (let i = start; i < start + windowSize; i += 4) {
        const difference = samples[i] - samples[i + shift];
        error += difference * difference;
        if (error >= bestError) break;
      }
      if (error < bestError) {
        bestError = error;
        best = shift;
        if (error === 0) break;
      }
    }
    return best;
  }

  function wouldSmearAttack(samples, start, shift) {
    // A short consonant amid silence can score well over 20 ms yet fade
    // into two weak copies. Check the peaks of both windows in 5 ms slices.
    const sliceSize = 120;
    let quietest = Infinity;
    let loudest = 0;
    let mismatch = 0;
    for (let block = start; block < start + windowSize; block += sliceSize) {
      let firstPeak = 0;
      let secondPeak = 0;
      for (let i = block; i < block + sliceSize; i++) {
        const a = samples[i];
        const b = samples[i + shift];
        firstPeak = Math.max(firstPeak, Math.abs(a));
        secondPeak = Math.max(secondPeak, Math.abs(b));
        mismatch = Math.max(mismatch, Math.abs(a - b));
      }
      quietest = Math.min(quietest, firstPeak, secondPeak);
      loudest = Math.max(loudest, firstPeak, secondPeak);
    }
    // Protect a 12 dB change in level unless the waveforms line up closely.
    return loudest > 4 * quietest && mismatch > loudest / 4;
  }

  function shortenSpeech(buffer, excessSec) {
    // Bound synchronous work and leave very short utterances intact.
    if (buffer.numberOfChannels !== 1 || buffer.sampleRate !== 24000 ||
        buffer.duration < 0.2 || buffer.duration > 30 ||
        !buffer.getChannelData || !audioCtx.createBuffer) return buffer;

    // Ramp to 1.25x over one second of excess. A long sentence should
    // never reclaim more time than the backlog actually warrants.
    const speed = Math.min(1.25, 1 + excessSec / 4);
    const samples = buffer.getChannelData(0);
    const maxReduction = Math.floor(Math.min(
      excessSec * buffer.sampleRate, samples.length - samples.length / speed
    ));
    const steps = Math.floor((samples.length - maxReduction) / windowSize) - 2;
    const joins = [];
    let removed = 0;
    // Track cumulative progress, so matching one pitch cycle early or late
    // doesn't compound. Leave at least one untouched window at each end.
    for (let step = 1; step <= steps; step++) {
      const target = Math.round(maxReduction * step / steps) - removed;
      if (target <= searchRadius) continue;
      const position = step * windowSize;
      const start = position + removed;
      const shift = matchingShift(samples, start, target, maxReduction - removed);
      if (wouldSmearAttack(samples, start, shift)) continue;
      joins.push({ position, shift });
      removed += shift;
    }
    if (!removed) return buffer;

    const result = audioCtx.createBuffer(1, samples.length - removed, buffer.sampleRate);
    const output = result.getChannelData(0);
    let cursor = 0;
    let offset = 0;
    for (const { position, shift } of joins) {
      output.set(samples.subarray(cursor + offset, position + offset), cursor);
      // Crossfade at natural speed, always moving forward by at most one window.
      for (let i = 0; i < windowSize; i++) {
        const index = position + offset + i;
        output[position + i] = samples[index] +
          (samples[index + shift] - samples[index]) * (i / windowSize);
      }
      cursor = position + windowSize;
      offset += shift;
    }
    output.set(samples.subarray(cursor + offset), cursor);
    return result;
  }

  // ── Comfort noise ──────────────────────────────────────────────────────

  /**
   * Create a short noise buffer for looping.  Uses white noise shaped to
   * the target dB level — sounds like quiet "room tone".
   */
  function getComfortNoiseBuffer() {
    if (comfortNoiseBuffer) return comfortNoiseBuffer;

    var sampleRate = audioCtx.sampleRate;
    var length = Math.floor(sampleRate * 2); // 2-second loop
    var buffer = audioCtx.createBuffer(1, length, sampleRate);
    var data = buffer.getChannelData(0);

    // Convert dB to linear amplitude: 10^(dB/20)
    var amplitude = Math.pow(10, COMFORT_NOISE_LEVEL_DB / 20);

    for (var i = 0; i < length; i++) {
      // White noise: random values in [-amplitude, +amplitude]
      data[i] = (Math.random() * 2 - 1) * amplitude;
    }

    comfortNoiseBuffer = buffer;
    return buffer;
  }

  function startComfortNoise() {
    if (!COMFORT_NOISE_ENABLED || comfortNoiseActive) return;
    if (audioCtx.state === 'closed' || audioCtx.state === 'suspended') return;

    try {
      comfortNoiseGain = audioCtx.createGain();
      comfortNoiseGain.gain.setValueAtTime(0, audioCtx.currentTime);
      comfortNoiseGain.gain.linearRampToValueAtTime(
        1, audioCtx.currentTime + COMFORT_NOISE_FADE_SEC
      );
      comfortNoiseGain.connect(destination);

      comfortNoiseSource = audioCtx.createBufferSource();
      comfortNoiseSource.buffer = getComfortNoiseBuffer();
      comfortNoiseSource.loop = true;
      comfortNoiseSource.connect(comfortNoiseGain);
      comfortNoiseSource.start(0);

      comfortNoiseActive = true;
    } catch (e) {
      // AudioContext may be in a bad state; silently fail
      comfortNoiseActive = false;
    }
  }

  function stopComfortNoise() {
    if (!comfortNoiseActive) return;

    try {
      if (comfortNoiseGain) {
        var now = audioCtx.currentTime;
        comfortNoiseGain.gain.cancelScheduledValues(now);
        comfortNoiseGain.gain.setValueAtTime(comfortNoiseGain.gain.value, now);
        comfortNoiseGain.gain.linearRampToValueAtTime(
          0, now + COMFORT_NOISE_FADE_SEC
        );
      }

      // Stop the source after fade-out completes
      if (comfortNoiseSource) {
        var src = comfortNoiseSource;
        setTimeout(function () {
          try { src.stop(); } catch (_) { /* already stopped */ }
        }, (COMFORT_NOISE_FADE_SEC + 0.1) * 1000);
      }
    } catch (_) {
      // Best effort cleanup
    }

    comfortNoiseSource = null;
    comfortNoiseGain = null;
    comfortNoiseActive = false;
  }

  // ── Idle detection ─────────────────────────────────────────────────────

  /** @type {number|null} Timer ID for the idle check */
  var idleTimer = null;

  /**
   * Called after each buffer is scheduled.  Sets a timer for when the queue
   * should be empty (nextScheduledTime).  If no new buffer is scheduled
   * before then, we start comfort noise.
   */
  function scheduleIdleCheck() {
    if (idleTimer !== null) {
      clearTimeout(idleTimer);
      idleTimer = null;
    }

    var now = audioCtx.currentTime;
    var delayMs = Math.max(0, (nextScheduledTime - now) * 1000) + 100;

    idleTimer = setTimeout(function () {
      idleTimer = null;
      if (audioCtx.currentTime >= nextScheduledTime) {
        startComfortNoise();
      }
    }, delayMs);
  }

  // ── Public API ─────────────────────────────────────────────────────────

  return {
    /**
     * Schedule an AudioBuffer for gapless playback.
     *
     * @param {AudioBuffer} audioBuffer  Decoded audio data to play.
     * @returns {{ startTime: number, endTime: number }}  The scheduled times.
     */
    scheduleBuffer: function (audioBuffer) {
      if (!audioBuffer || !audioBuffer.duration) {
        return { startTime: 0, endTime: 0 };
      }

      // Fade out comfort noise when real audio arrives
      stopComfortNoise();

      var now = audioCtx.currentTime;
      var startTime;

      if (nextScheduledTime <= now) {
        // Queue is empty or has fallen behind — re-anchor with jitter buffer
        startTime = now + JITTER_BUFFER_SEC;
      } else {
        // Schedule seamlessly after the last queued buffer
        startTime = nextScheduledTime;
        // Keep two seconds of speech at normal speed, excluding the jitter
        // margin. Program presentation delays have already elapsed upstream.
        const excessSec = startTime - now - JITTER_BUFFER_SEC - 2;
        if (excessSec > 0) {
          try {
            audioBuffer = shortenSpeech(audioBuffer, excessSec);
          } catch (error) {
            console.warn('Could not shorten TTS audio, playing at natural speed', error);
          }
        }
      }

      var source = audioCtx.createBufferSource();
      source.buffer = audioBuffer;
      source.connect(destination);
      source.onended = function () {
        scheduledSources.delete(source);
      };
      source.start(startTime);
      scheduledSources.add(source);

      var endTime = startTime + audioBuffer.duration;
      nextScheduledTime = endTime;

      // Set up idle detection for comfort noise
      scheduleIdleCheck();

      return { startTime: startTime, endTime: endTime };
    },

    /**
     * @returns {boolean} True if no audio is currently scheduled for playback.
     */
    isIdle: function () {
      return audioCtx.currentTime >= nextScheduledTime;
    },

    /**
     * @returns {number} The audioCtx.currentTime when the last scheduled
     *          buffer will finish playing.
     */
    getNextScheduledTime: function () {
      return nextScheduledTime;
    },

    /**
     * Reset all scheduler state.  Stops comfort noise, clears the scheduled
     * time pointer and stops speech that is playing or still queued, so a
     * listener who switches channel or language hears none of the old one.
     */
    reset: function () {
      scheduledSources.forEach(function (source) {
        try { source.stop(); } catch (_) { /* already stopped */ }
      });
      scheduledSources.clear();
      nextScheduledTime = 0;
      stopComfortNoise();
      if (idleTimer !== null) {
        clearTimeout(idleTimer);
        idleTimer = null;
      }
      comfortNoiseBuffer = null;
    },
  };
}

// Export for use from listener-event.js
window.AudioScheduler = { create: createAudioScheduler };
