/**
 * Unit tests for AudioScheduler — the jitter-buffered playback queue.
 *
 * Run with: node tests/test_audio_scheduler.js
 *
 * Uses a minimal AudioContext mock since we're testing scheduling logic,
 * not actual Web Audio API behaviour.
 */
'use strict';

let passed = 0;
let failed = 0;

function assert(condition, message) {
  if (!condition) {
    console.error('  FAIL: ' + message);
    failed++;
  } else {
    console.log('  PASS: ' + message);
    passed++;
  }
}

function assertApprox(actual, expected, tolerance, message) {
  const diff = Math.abs(actual - expected);
  if (!Number.isFinite(diff) || diff > tolerance) {
    console.error(
      '  FAIL: ' + message + ' (expected ~' + expected + ', got ' + actual + ')'
    );
    failed++;
  } else {
    console.log('  PASS: ' + message);
    passed++;
  }
}

// ── Minimal AudioContext mock ────────────────────────────────────────────

function MockAudioContext() {
  this._currentTime = 0;
  this.sampleRate = 24000;
  this.state = 'running';
  this.destination = {};
  this.sources = [];
}

Object.defineProperty(MockAudioContext.prototype, 'currentTime', {
  get: function () {
    return this._currentTime;
  },
});

MockAudioContext.prototype.createBuffer = function (channels, length, rate) {
  const data = new Float32Array(length);
  return {
    duration: length / rate,
    numberOfChannels: channels,
    sampleRate: rate,
    length: length,
    getChannelData: () => data,
    copyToChannel: (samples) => data.set(samples),
  };
};

MockAudioContext.prototype.createBufferSource = function () {
  const sources = this.sources;
  return {
    buffer: null,
    playbackRate: { value: 1 },
    loop: false,
    connect: function () {},
    start: function (time) { this.startTime = time; sources.push(this); },
    stop: function () { this.stopped = true; },
    onended: null,
  };
};

MockAudioContext.prototype.createGain = function () {
  return {
    gain: {
      value: 1,
      setValueAtTime: function () {},
      linearRampToValueAtTime: function () {},
      cancelScheduledValues: function () {},
    },
    connect: function () {},
    disconnect: function () {},
  };
};

MockAudioContext.prototype.createDelay = function () {
  return {
    delayTime: { value: 0 },
    connect: function () {},
    disconnect: function () {},
  };
};

MockAudioContext.prototype.createMediaStreamSource = function () {
  return { connect: function () {}, disconnect: function () {} };
};

MockAudioContext.prototype.close = function () {
  this.state = 'closed';
  return Promise.resolve();
};

MockAudioContext.prototype.resume = function () {
  this.state = 'running';
  return Promise.resolve();
};

// ── Load the module ──────────────────────────────────────────────────────

// We need window.AudioScheduler so we emulate the global
global.window = global.window || {};
global.setTimeout = global.setTimeout;
global.clearTimeout = global.clearTimeout;

// Load the module (it attaches to window.AudioScheduler)
require('../portal/static/js/audio-scheduler.js');

const createAudioScheduler = window.AudioScheduler.create;

// ── Tests ────────────────────────────────────────────────────────────────

console.log('\n=== AudioScheduler Tests ===\n');

// Test 1: First buffer schedules at now + jitterBuffer
(function () {
  console.log('Test 1: First buffer schedules at now + jitterBufferSec');
  const ctx = new MockAudioContext();
  ctx._currentTime = 10.0;

  const scheduler = createAudioScheduler(ctx, {
    jitterBufferSec: 0.25,
    comfortNoiseEnabled: false,
  });

  const fakeBuffer = ctx.createBuffer(1, 24000, 24000); // 1 second
  fakeBuffer.duration = 1.0;

  const timing = scheduler.scheduleBuffer(fakeBuffer);
  assertApprox(timing.startTime, 10.25, 0.01, 'startTime = now + 0.25');
  assertApprox(timing.endTime, 11.25, 0.01, 'endTime = startTime + 1.0');
})();

// Test 2: Consecutive buffers schedule seamlessly (no gap)
(function () {
  console.log('\nTest 2: Consecutive buffers schedule seamlessly');
  const ctx = new MockAudioContext();
  ctx._currentTime = 5.0;

  const scheduler = createAudioScheduler(ctx, {
    jitterBufferSec: 0.25,
    comfortNoiseEnabled: false,
  });

  const buf1 = ctx.createBuffer(1, 24000, 24000);
  buf1.duration = 1.0;
  const buf2 = ctx.createBuffer(1, 12000, 24000);
  buf2.duration = 0.5;

  const t1 = scheduler.scheduleBuffer(buf1);
  // Simulate time NOT advancing (both arrive in same tick)
  const t2 = scheduler.scheduleBuffer(buf2);

  assertApprox(t2.startTime, t1.endTime, 0.001, 'Second buffer starts exactly when first ends');
  assertApprox(t2.endTime, t1.endTime + 0.5, 0.001, 'Second buffer endTime is correct');
})();

// Test 3: After a gap, re-anchors with jitter buffer
(function () {
  console.log('\nTest 3: After a gap, re-anchors with jitter buffer');
  const ctx = new MockAudioContext();
  ctx._currentTime = 0.0;

  const scheduler = createAudioScheduler(ctx, {
    jitterBufferSec: 0.25,
    comfortNoiseEnabled: false,
  });

  const buf1 = ctx.createBuffer(1, 24000, 24000);
  buf1.duration = 1.0;
  scheduler.scheduleBuffer(buf1);

  // Simulate time advancing past the end of buf1
  ctx._currentTime = 5.0;

  const buf2 = ctx.createBuffer(1, 24000, 24000);
  buf2.duration = 1.0;
  const t2 = scheduler.scheduleBuffer(buf2);

  assertApprox(t2.startTime, 5.25, 0.01, 'After gap, re-anchors at now + jitter');
  assertApprox(t2.endTime, 6.25, 0.01, 'End time accounts for duration');
})();

// Test 4: isIdle() returns correct state
(function () {
  console.log('\nTest 4: isIdle() returns correct state');
  const ctx = new MockAudioContext();
  ctx._currentTime = 0.0;

  const scheduler = createAudioScheduler(ctx, {
    jitterBufferSec: 0.25,
    comfortNoiseEnabled: false,
  });

  assert(scheduler.isIdle(), 'Initially idle (no buffers scheduled)');

  const buf = ctx.createBuffer(1, 24000, 24000);
  buf.duration = 1.0;
  scheduler.scheduleBuffer(buf);

  assert(!scheduler.isIdle(), 'Not idle after scheduling a buffer');

  ctx._currentTime = 2.0; // past the end
  assert(scheduler.isIdle(), 'Idle after buffer has played');
})();

// Test 5: reset() clears state
(function () {
  console.log('\nTest 5: reset() clears state');
  const ctx = new MockAudioContext();
  ctx._currentTime = 0.0;

  const scheduler = createAudioScheduler(ctx, {
    jitterBufferSec: 0.25,
    comfortNoiseEnabled: false,
  });

  const buf = ctx.createBuffer(1, 24000, 24000);
  buf.duration = 1.0;
  scheduler.scheduleBuffer(buf);

  scheduler.reset();

  assert(scheduler.isIdle(), 'Idle after reset');
  assertApprox(scheduler.getNextScheduledTime(), 0, 0.001, 'nextScheduledTime reset to 0');

  // New buffer after reset should re-anchor
  ctx._currentTime = 10.0;
  const buf2 = ctx.createBuffer(1, 24000, 24000);
  buf2.duration = 1.0;
  const t = scheduler.scheduleBuffer(buf2);
  assertApprox(t.startTime, 10.25, 0.01, 'After reset, re-anchors correctly');
})();

// Test 5b: reset() stops speech that is playing or still queued
(function () {
  console.log('\nTest 5b: reset() stops playing and queued speech');
  const ctx = new MockAudioContext();
  ctx._currentTime = 0.0;
  const sources = ctx.sources;

  const scheduler = createAudioScheduler(ctx, {
    jitterBufferSec: 0.25,
    comfortNoiseEnabled: false,
  });
  for (let i = 0; i < 3; i++) {
    scheduler.scheduleBuffer(ctx.createBuffer(1, 24000, 24000));
  }
  // The first segment has finished playing on its own.
  sources[0].onended();

  scheduler.reset();
  assert(!sources[0].stopped, 'Finished speech is not stopped again');
  assert(sources[1].stopped && sources[2].stopped, 'Playing and queued speech is stopped');

  const after = scheduler.scheduleBuffer(ctx.createBuffer(1, 24000, 24000));
  scheduler.reset();
  assert(sources[3].stopped, 'Speech scheduled after a reset is stopped by the next one');
  assert(after.startTime > 0, 'Scheduling still works after a reset');
})();

// Test 6: Empty/null buffers are handled gracefully
(function () {
  console.log('\nTest 6: Empty/null buffers are handled gracefully');
  const ctx = new MockAudioContext();
  ctx._currentTime = 0.0;

  const scheduler = createAudioScheduler(ctx, {
    jitterBufferSec: 0.25,
    comfortNoiseEnabled: false,
  });

  const t1 = scheduler.scheduleBuffer(null);
  assert(t1.startTime === 0 && t1.endTime === 0, 'Null buffer returns zero timing');

  const zeroBuf = ctx.createBuffer(1, 1, 24000);
  zeroBuf.duration = 0;
  const t2 = scheduler.scheduleBuffer(zeroBuf);
  assert(t2.startTime === 0 && t2.endTime === 0, 'Zero-duration buffer returns zero timing');
})();

// Test 7: Multiple rapid buffers chain correctly
(function () {
  console.log('\nTest 7: Multiple rapid buffers chain correctly');
  const ctx = new MockAudioContext();
  ctx._currentTime = 0.0;

  const scheduler = createAudioScheduler(ctx, {
    jitterBufferSec: 0.1,
    comfortNoiseEnabled: false,
  });

  var timings = [];
  for (var i = 0; i < 5; i++) {
    var buf = ctx.createBuffer(1, 12000, 24000);
    buf.duration = 0.5;
    timings.push(scheduler.scheduleBuffer(buf));
  }

  // First starts at now + jitter
  assertApprox(timings[0].startTime, 0.1, 0.01, 'First buffer at now + jitter');

  // Each subsequent buffer should seamlessly follow
  for (var j = 1; j < 5; j++) {
    assertApprox(
      timings[j].startTime,
      timings[j - 1].endTime,
      0.001,
      'Buffer ' + j + ' starts exactly when buffer ' + (j - 1) + ' ends'
    );
  }

  // Total scheduled time: 0.1 + 5 * 0.5 = 2.6
  assertApprox(timings[4].endTime, 2.6, 0.01, 'Total scheduled end time is correct');
})();

// Test 8: Custom destination node receives scheduled sources
(function () {
  console.log('\nTest 8: Custom destination node receives scheduled sources');
  const ctx = new MockAudioContext();
  ctx._currentTime = 0.0;
  const customDest = { label: 'masterGain' };
  const connectedTo = [];
  ctx.createBufferSource = function () {
    return {
      buffer: null,
      loop: false,
      connect: function (dest) { connectedTo.push(dest); },
      start: function () {},
      stop: function () {},
      onended: null,
    };
  };

  const scheduler = createAudioScheduler(ctx, {
    jitterBufferSec: 0.1,
    comfortNoiseEnabled: false,
    destination: customDest,
  });

  const buf = ctx.createBuffer(1, 12000, 24000);
  buf.duration = 0.5;
  scheduler.scheduleBuffer(buf);

  assert(connectedTo.length === 1 && connectedTo[0] === customDest, 'BufferSource connects to custom destination');
})();

// Test 9: Comfort noise connects to custom destination and reset() stops active sources
(function () {
  console.log('\nTest 9: Comfort noise routing to custom destination and reset()');
  const ctx = new MockAudioContext();
  ctx._currentTime = 0.0;
  const customDest = { label: 'masterGain' };
  const gainConnections = [];
  const origCreateGain = ctx.createGain.bind(ctx);
  ctx.createGain = function () {
    const g = origCreateGain();
    g.connect = function (dest) { gainConnections.push(dest); };
    return g;
  };
  let stoppedCount = 0;
  const scheduledSources = [];
  ctx.createBufferSource = function () {
    const src = {
      buffer: null,
      loop: false,
      connect: function () {},
      start: function () {},
      stop: function () { stoppedCount++; },
      onended: null,
    };
    scheduledSources.push(src);
    return src;
  };

  const origSetTimeout = global.setTimeout;
  const origClearTimeout = global.clearTimeout;
  let idleCb = null;
  global.setTimeout = function (fn) { idleCb = fn; return 1; };
  global.clearTimeout = function () {};

  try {
    const scheduler = createAudioScheduler(ctx, {
      jitterBufferSec: 0.1,
      comfortNoiseEnabled: true,
      destination: customDest,
    });

    const buf = ctx.createBuffer(1, 12000, 24000);
    buf.duration = 0.5;
    scheduler.scheduleBuffer(buf);

    assert(typeof idleCb === 'function', 'Schedules idle check timer for comfort noise');
    ctx._currentTime = 1.0;
    idleCb();
    assert(gainConnections.includes(customDest), 'Comfort noise GainNode connects to custom destination');

    // Schedule another buffer and verify reset() stops it
    scheduler.scheduleBuffer(buf);
    const beforeStop = stoppedCount;
    scheduler.reset();
    assert(stoppedCount > beforeStop, 'reset() stops active scheduled sources');
  } finally {
    global.setTimeout = origSetTimeout;
    global.clearTimeout = origClearTimeout;
  }
})();

function tone(ctx, seconds) {
  const buffer = ctx.createBuffer(1, Math.round(seconds * 24000), 24000);
  const samples = buffer.getChannelData(0);
  for (let i = 0; i < samples.length; i++) {
    samples[i] = 0.5 * Math.sin(2 * Math.PI * 173 * i / 24000);
  }
  return buffer;
}

{
  console.log('\nTest 10: 80 sentences of 3.375 s arriving every 3 s (#1756)');
  const ctx = new MockAudioContext();
  ctx.sampleRate = 48000; // Device rate differs from the bundled speech rate.
  const scheduler = createAudioScheduler(ctx, { comfortNoiseEnabled: false });
  const speech = tone(ctx, 3.375);
  const waits = [];
  let continuous = true;
  let end = 0.25;
  for (let i = 0; i < 80; i++) {
    ctx._currentTime = 3 * i;
    const sentence = ctx.createBuffer(1, speech.length, 24000);
    sentence.copyToChannel(speech.getChannelData(0), 0);
    const samples = sentence.getChannelData(0);
    samples[0] = (i + 1) / 128;
    samples[samples.length - 1] = -samples[0];
    const timing = scheduler.scheduleBuffer(sentence);
    const source = ctx.sources[i];
    continuous &&= timing.startTime === end && source.startTime === end;
    end = source.startTime + source.buffer.duration;
    continuous &&= timing.endTime === end && scheduler.getNextScheduledTime() === end;
    waits.push(timing.startTime - ctx.currentTime);
  }
  assert(ctx.sources.length === 80 && ctx.sources.every((source, i) => {
    const data = source.buffer.getChannelData(0);
    return data[0] === (i + 1) / 128 && data[data.length - 1] === -(i + 1) / 128;
  }), 'Each sentence plays once, in order, with its beginning and end intact');
  assert(continuous, 'Actual source durations agree with the gapless schedule');
  assert(Math.max(...waits) < 3.25, 'Wait stays bounded, last wait = ' + waits[79].toFixed(3) + ' s');
  assertApprox(ctx.sources[79].buffer.duration, 3, 0.02, 'Speech settles to the arrival cadence');
  scheduler.reset();
}

{
  console.log('\nTest 11: Bursts, pitch, and recovery after a pause or channel switch');
  const ctx = new MockAudioContext();
  const scheduler = createAudioScheduler(ctx, { jitterBufferSec: 5, comfortNoiseEnabled: false });
  const short = tone(ctx, 1);
  const speech = tone(ctx, 3.375);
  scheduler.scheduleBuffer(short);
  scheduler.scheduleBuffer(speech);
  assert(ctx.sources[0].buffer === short && ctx.sources[1].buffer === speech,
    'The initial delay and a short speech queue leave samples unchanged');
  const burst = scheduler.scheduleBuffer(speech);
  const source = ctx.sources[2];
  const speed = speech.duration / source.buffer.duration;
  assert(speed > 1.2 && speed <= 1.25, 'Large backlog speeds up speech within the cap');
  assert(source.playbackRate.value === 1 && source.buffer.sampleRate === 24000,
    'The sample clock stays at natural speed');
  const samples = source.buffer.getChannelData(0);
  let cycles = 0;
  for (let i = 1; i < samples.length; i++) {
    if (samples[i - 1] <= 0 && samples[i] > 0) cycles++;
  }
  assertApprox(cycles / source.buffer.duration, 173, 1, 'The shortened signal keeps its 173 Hz pitch');
  ctx._currentTime = burst.endTime + 1;
  const after = scheduler.scheduleBuffer(speech);
  assert(after.startTime === ctx.currentTime + 5 && ctx.sources[3].buffer === speech,
    'Speech returns to normal after the queue drains');
  scheduler.scheduleBuffer(speech);
  scheduler.reset();
  assert(ctx.sources[4].stopped, 'Switching channel stops queued accelerated speech');
  scheduler.scheduleBuffer(speech);
  assert(ctx.sources[5].buffer === speech, 'A new channel starts at natural speed');
  scheduler.reset();
}

{
  console.log('\nTest 12: Partial windows, quiet and unsupported audio under backlog');
  const ctx = new MockAudioContext();
  const scheduler = createAudioScheduler(ctx, { comfortNoiseEnabled: false });
  scheduler.scheduleBuffer(tone(ctx, 4));
  const quiet = ctx.createBuffer(1, 24001, 24000);
  scheduler.scheduleBuffer(quiet);
  const played = ctx.sources[1].buffer;
  assert(played.duration < quiet.duration && played.getChannelData(0).every(s => s === 0),
    'Silence stays silent through partial windows');

  // Encode time in the sample value to catch a jump or replay inside a sentence.
  const ramp = ctx.createBuffer(1, 24001, 24000);
  const input = ramp.getChannelData(0);
  for (let i = 0; i < input.length; i++) input[i] = i / 32768;
  scheduler.scheduleBuffer(ramp);
  const output = ctx.sources[2].buffer.getChannelData(0);
  assert(output.length < input.length && output[0] === 0 && output.at(-1) === input.at(-1) &&
    output.every((s, i) => i === 0 || (s > output[i - 1] && s - output[i - 1] <= 2 / 32768)),
    'The shortened sentence advances continuously through the final sample');

  ctx._currentTime = scheduler.getNextScheduledTime() - 0.25 - 2.125;
  const long = tone(ctx, 8);
  scheduler.scheduleBuffer(long);
  const saved = long.duration - ctx.sources.at(-1).buffer.duration;
  assert(saved > 0.1 && saved <= 0.125, 'A long sentence only recovers the remaining excess');

  for (const [reason, buffer] of [
    ['short clip', tone(ctx, 0.04)],
    ['oversized clip', ctx.createBuffer(1, 720001, 24000)],
    ['stereo', ctx.createBuffer(2, 24000, 24000)],
    ['other rate', ctx.createBuffer(1, 44100, 44100)],
    ['unavailable samples', { duration: 1, sampleRate: 24000, numberOfChannels: 1 }],
  ]) {
    const timing = scheduler.scheduleBuffer(buffer);
    assert(ctx.sources.at(-1).buffer === buffer && timing.endTime === timing.startTime + buffer.duration,
      'Speech plays unmodified for ' + reason);
  }

  const warn = console.warn;
  const failure = new RangeError('AudioBuffer allocation failed');
  let logged;
  try {
    console.warn = (message, error) => { logged = error; };
    ctx.createBuffer = () => { throw failure; };
    const timing = scheduler.scheduleBuffer(long);
    assert(logged === failure && ctx.sources.at(-1).buffer === long &&
      timing.endTime === timing.startTime + long.duration, 'Allocation failure keeps the original speech and timing');
  } finally {
    console.warn = warn;
  }
  scheduler.reset();
}

{
  console.log('\nTest 13: Short attacks survive catch-up without fading or echoing (#1756)');
  const ctx = new MockAudioContext();
  const scheduler = createAudioScheduler(ctx, { comfortNoiseEnabled: false });
  scheduler.scheduleBuffer(tone(ctx, 5));
  for (const ms of [1, 5, 10]) {
    const speech = ctx.createBuffer(1, 28800, 24000);
    const input = speech.getChannelData(0);
    const width = ms * 24;
    // Six isolated attacks, 200 ms apart. The original splice split the
    // 484–489 ms attack in two and reduced its peak by nearly 15 dB.
    let seed = 11;
    const onset = n => (84 + n * 200) * 24;
    for (let n = 0; n < 6; n++) {
      for (let i = 0; i < width; i++) {
        seed = (seed * 16807) % 2147483647;
        input[onset(n) + i] = seed / 2147483647 - 0.5;
      }
    }
    scheduler.scheduleBuffer(speech);
    const output = ctx.sources.at(-1).buffer.getChannelData(0);
    const starts = [];
    for (let i = 0; i < output.length; i++) {
      if (output[i] && !output[i - 1]) starts.push(i);
    }
    assert(starts.length === 6 && starts.every((start, n) => output[start + width] === 0 &&
      input.subarray(onset(n), onset(n) + width).every((value, i) => value === output[start + i])),
      ms + ' ms attacks each play once, intact and in order');
    assert(input.length / output.length > 1.2 && input.length / output.length <= 1.25,
      'Safe joins still recover time between ' + ms + ' ms attacks');
  }

  const pulses = ctx.createBuffer(1, 24000, 24000);
  const samples = pulses.getChannelData(0);
  // Alternating clicks defer several joins in a row, then a regular pulse
  // train offers close matches despite the quiet intervals.
  for (let n = 0; n < 6; n++) samples[n * 480 + 240] = n % 2 ? -0.5 : 0.5;
  for (let i = 6 * 480; i < samples.length; i += 240) samples.fill(0.5, i, i + 48);
  scheduler.scheduleBuffer(pulses);
  assert(ctx.sources.at(-1).buffer.duration < 0.85, 'Catch-up resumes at matching pulses after deferred joins');
  scheduler.reset();
}

// ── Summary ──────────────────────────────────────────────────────────────

console.log('\n=== Results: ' + passed + ' passed, ' + failed + ' failed ===\n');
process.exit(failed > 0 ? 1 : 0);
