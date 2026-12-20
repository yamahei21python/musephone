/**
 * Tests for the pure blocks inside client.html.
 *
 * The client ships as ONE file (setup.sh downloads it, the relay serves
 * it), so the state machine and the audio scheduler cannot live in
 * importable modules. Instead this test reads them out of the shipped
 * file, between the BEGIN PURE / END PURE markers, and runs them in
 * Node. What is asserted is literally what ships.
 *
 *   node tests/test_client_pure.mjs
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CLIENT = path.join(HERE, "..", "client.html");

let passed = 0;
const failures = [];

function ok(cond, name) {
  if (cond) { passed++; return; }
  failures.push(name);
  console.error("  FAIL " + name);
}
function eq(actual, expected, name) {
  const same = JSON.stringify(actual) === JSON.stringify(expected);
  if (same) { passed++; return; }
  failures.push(name);
  console.error(`  FAIL ${name}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
}
function approx(actual, expected, name, tol = 1e-9) {
  if (Math.abs(actual - expected) <= tol) { passed++; return; }
  failures.push(name);
  console.error(`  FAIL ${name}: expected ~${expected}, got ${actual}`);
}

/* ---- extract the pure block ---------------------------------------- */
const html = fs.readFileSync(CLIENT, "utf8");
const begin = html.indexOf("/* ==== BEGIN PURE");
const end = html.indexOf("/* ==== END PURE ==== */");
if (begin < 0 || end < 0 || end < begin) {
  console.error("could not find the PURE markers in client.html");
  process.exit(1);
}
// The BEGIN marker is a multi-line block comment; skip past its close.
const source = html.slice(html.indexOf("*/", begin) + 2, end);

const exportsExpr =
  "return { CallStateMachine, StreamPlayer, b64ToBytes, bytesToB64, f32ToI16, " +
  "PttSession, pttAcquire, pttRelease };";
const { CallStateMachine, StreamPlayer, b64ToBytes, bytesToB64,
        PttSession, pttAcquire, pttRelease } =
  new Function(source + "\n" + exportsExpr)();

/* ---- helpers -------------------------------------------------------- */
function int16ToB64(int16) {
  const bytes = new Uint8Array(int16.buffer, int16.byteOffset, int16.byteLength);
  return bytesToB64(bytes);
}

/** Fake AudioContext with a fake BufferSource, as in kaiwa's player test. */
function fakeCtx(now = 100) {
  const created = [];
  return {
    currentTime: now,
    destination: {},
    createBuffer(channels, length, sampleRate) {
      const data = new Float32Array(length);
      return {
        numberOfChannels: channels,
        length,
        sampleRate,
        get duration() { return length / sampleRate; },
        getChannelData() { return data; },
      };
    },
    createBufferSource() {
      const src = {
        buffer: null, started: null, stopped: false,
        connected: false, disconnected: false, onended: null,
        connect() { this.connected = true; },
        disconnect() { this.disconnected = true; },
        start(t) { this.started = t; },
        stop() { this.stopped = true; },
      };
      created.push(src);
      return src;
    },
    _created: created,
  };
}

function samples(n, value = 1000) {
  const a = new Int16Array(n);
  a.fill(value);
  return a;
}

/* ---- CallStateMachine ----------------------------------------------- */
console.log("CallStateMachine");

{
  const warns = [];
  const sm = new CallStateMachine((m) => warns.push(m));
  eq(sm.state, "IDLE", "starts IDLE");
  eq(sm.blocked, false, "not blocked at start");
  eq(sm.canReconnect, false, "cannot reconnect from IDLE");

  eq(sm.manualStart(), true, "manualStart is accepted");
  eq(sm.state, "CONNECTING", "manualStart -> CONNECTING");
  eq(sm.canReconnect, true, "CONNECTING can reconnect");

  eq(sm.setupComplete(), true, "setupComplete accepted");
  eq(sm.state, "LISTENING", "setupComplete -> LISTENING");
  eq(sm.live, true, "LISTENING counts as live");

  eq(sm.responseStart(), true, "first audio -> SPEAKING");
  eq(sm.state, "SPEAKING", "state is SPEAKING");
  eq(sm.responseStart(), true, "second chunk while SPEAKING is legal");
  eq(warns.length, 0, "no warnings for the multi-chunk case");

  eq(sm.interrupted(), true, "interrupted accepted");
  eq(sm.state, "LISTENING", "interrupted -> LISTENING");

  eq(sm.responseStart(), true, "audio after interrupt");
  eq(sm.responseEnd(), true, "turnComplete accepted");
  eq(sm.state, "LISTENING", "turnComplete -> LISTENING");
  eq(sm.responseEnd(), true, "turnComplete while LISTENING is a no-op");

  eq(sm.connectionLost(), true, "connectionLost accepted");
  eq(sm.state, "RECONNECTING", "connectionLost -> RECONNECTING");
  eq(sm.connectionLost(), true, "second connectionLost is idempotent");
  eq(sm.state, "RECONNECTING", "still RECONNECTING");

  sm.hangUp();
  eq(sm.state, "IDLE", "hangUp -> IDLE");
  eq(sm.blocked, true, "hangUp blocks reconnects");
  eq(sm.canReconnect, false, "cannot reconnect after hangUp");
  eq(sm.beginConnect(), false, "beginConnect refuses after hangUp");
  eq(sm.state, "IDLE", "state unchanged by the refused connect");
  eq(sm.manualStart(), true, "manualStart clears the block");
  eq(sm.state, "CONNECTING", "manualStart connects again");
}

{
  const warns = [];
  const sm = new CallStateMachine((m) => warns.push(m));
  eq(sm.setupComplete(), false, "setupComplete in IDLE is rejected");
  eq(sm.state, "IDLE", "state unchanged");
  eq(sm.interrupted(), false, "interrupted in IDLE is rejected");
  eq(warns.length, 2, "both rejections were reported");
  ok(warns[0].indexOf("illegal") === 0, "warning names the illegal transition");
}

{
  const sm = new CallStateMachine();
  sm.manualStart();
  sm.setupComplete();
  // Jobs-only mode: token missing -> back to IDLE, but reconnectable.
  eq(sm.jobsOnly(), true, "jobsOnly accepted");
  eq(sm.state, "IDLE", "jobsOnly -> IDLE");
  eq(sm.connectionLost(), false, "connectionLost in jobs-only is rejected");
  eq(sm.state, "IDLE", "still IDLE");
}

/* ---- StreamPlayer --------------------------------------------------- */
console.log("StreamPlayer");

{
  const ctx = fakeCtx(100);
  const p = new StreamPlayer(ctx);
  const chunk = int16ToB64(samples(2400));   // 0.1 s at 24 kHz

  const id1 = p.push(chunk);
  eq(id1, 1, "first push returns id 1");
  eq(p.pending, 1, "one source scheduled");
  eq(p.isPlaying, true, "isPlaying while scheduled");

  const src1 = ctx._created[0];
  approx(src1.started, 100.05, "first chunk starts after the jitter margin");
  eq(src1.connected, true, "source is connected");

  const id2 = p.push(chunk);
  eq(id2, 2, "second push returns id 2");
  const src2 = ctx._created[1];
  approx(src2.started, 100.15, "second chunk starts where the first ends (gapless)");
  eq(p.pending, 2, "two sources scheduled");

  // Natural end of the first chunk.
  let ended = [];
  p.onitemended = (id) => ended.push(id);
  src1.onended();
  eq(ended, [1], "itemended fires for the finished chunk");
  eq(p.pending, 1, "one source left");
  eq(src1.disconnected, true, "finished source is disconnected");

  let allDone = 0;
  p.onallended = () => { allDone++; };
  src2.onended();
  eq(allDone, 1, "allended fires when the queue empties");
  eq(p.pending, 0, "nothing scheduled");
  eq(p.isPlaying, false, "not playing");
  eq(p.nextTime, 0, "nextTime resets so the next burst starts fresh");
}

{
  const ctx = fakeCtx(100);
  const p = new StreamPlayer(ctx);
  const chunk = int16ToB64(samples(2400));
  p.push(chunk);
  p.push(chunk);

  let ended = 0;
  p.onitemended = () => { ended++; };
  p.onallended = () => { ended++; };

  p.flush();
  eq(p.pending, 0, "flush empties the queue");
  eq(p.isPlaying, false, "flush stops playback state");
  eq(p.nextTime, 0, "flush resets nextTime");
  eq(ctx._created.every((s) => s.stopped), true, "flush stops every source");
  eq(ctx._created.every((s) => s.onended === null), true, "flush detaches onended");
  eq(ended, 0, "a flush never looks like the end of speech");
}

{
  const ctx = fakeCtx(100);
  const p = new StreamPlayer(ctx);
  eq(p.push(int16ToB64(new Int16Array(0))), -1, "empty audio is rejected");
  eq(p.pending, 0, "nothing scheduled for empty audio");

  // Odd byte count must truncate, not throw.
  const odd = int16ToB64(samples(3)).slice(0, -2);
  const id = p.push(odd);
  eq(id, 1, "odd-length payload still schedules");
  eq(ctx._created[0].buffer.length, 2, "trailing half sample is dropped");
}

{
  // A source that refuses to connect must not leak into the queue.
  const ctx = fakeCtx(100);
  ctx.createBufferSource = () => ({
    buffer: null, onended: null,
    connect() { throw new Error("nope"); },
    disconnect() {},
    start() {},
    stop() {},
  });
  const p = new StreamPlayer(ctx);
  eq(p.push(int16ToB64(samples(240))), -1, "connect failure is reported");
  eq(p.pending, 0, "failed source is not queued");
}

/* ---- base64 helpers ------------------------------------------------- */
console.log("base64");

{
  const original = samples(8, 12345);
  const round = b64ToBytes(int16ToB64(original));
  eq(round.length, 16, "byte length doubles the sample count");
  const view = new DataView(round.buffer, round.byteOffset, round.byteLength);
  eq(view.getInt16(0, true), 12345, "sample survives the round trip");
}

/* ---- PttSession (pointerdown/up race with fake getUserMedia) -------- */
console.log("PttSession");

{
  // Fake getUserMedia whose promise the test resolves later.
  function deferredGum() {
    let resolve, reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    const tracks = [{ stopped: 0, stop() { this.stopped++; } }];
    const stream = { getTracks() { return tracks; } };
    return { gum: () => promise, resolve: () => resolve(stream), reject: (e) => reject(e),
             stream, tracks };
  }
  function fakeAudio(closed) {
    const node = { onaudioprocess: null, connect() {}, disconnect() {} };
    const ctx = {
      state: "running", destination: {},
      createMediaStreamSource() { return { connect() {}, disconnect() {} }; },
      createScriptProcessor() { return node; },
      close() { this.state = "closed"; closed.push(this); },
    };
    return function () { return ctx; };
  }
  function makeSession(gumEntry, closed) {
    return new PttSession((isLive) => pttAcquire(
      gumEntry.gum, fakeAudio(closed), isLive, () => {}), pttRelease);
  }

  // Release while getUserMedia is still pending: the late stream is stopped.
  {
    const g = deferredGum();
    const closed = [];
    const s = makeSession(g, closed);
    const p = s.press();
    eq(s.active, true, "press marks the session active");
    const res = s.finish();
    eq(res, null, "finish while pending returns no resource");
    eq(s.active, false, "finish clears active");
    g.resolve();
    const out = await p;
    eq(out.ok, false, "stale press is not ok");
    eq(out.stale, true, "stale press is reported stale");
    eq(g.tracks[0].stopped, 1, "late mic track is stopped");
    eq(closed.length, 0, "no AudioContext was created for the stale press");
    eq(s.active, false, "session remains inactive");
  }

  // Normal press then finish: caller gets resource; release stops track+ctx.
  {
    const g = deferredGum();
    const closed = [];
    const s = makeSession(g, closed);
    const p = s.press();
    g.resolve();
    const out = await p;
    eq(out.ok, true, "press resolves ok");
    eq(s.active, true, "active until finish");
    const res = s.finish();
    ok(res && res.stream === g.stream, "finish returns the acquired resource");
    eq(s.active, false, "finish clears active");
    pttRelease(res);
    eq(g.tracks[0].stopped, 1, "release stops the mic track");
    eq(closed.length, 1, "release closes the AudioContext");
  }

  // Denied getUserMedia: not stale, session inactive (no leak).
  {
    const g = deferredGum();
    const closed = [];
    const s = makeSession(g, closed);
    const p = s.press();
    g.reject(new Error("denied"));
    const out = await p;
    eq(out.ok, false, "denied press is not ok");
    eq(out.stale, false, "denied press is not stale");
    eq(s.active, false, "denied press clears active");
  }

  // A second press while recording is ignored.
  {
    const g = deferredGum();
    const closed = [];
    const s = makeSession(g, closed);
    const p = s.press();
    const again = await s.press();
    eq(again.ok, false, "second press while active is rejected");
    eq(again.stale, false, "rejected second press is not stale");
    g.resolve();
    await p;
    const res = s.finish();
    eq(res.stream, g.stream, "original press still owns the resource");
    pttRelease(res);
  }
}

/* ---- summary -------------------------------------------------------- */
if (failures.length) {
  console.error(`\n${failures.length} failed, ${passed} passed`);
  process.exit(1);
}
console.log(`\nALL PASS (${passed} checks)`);
