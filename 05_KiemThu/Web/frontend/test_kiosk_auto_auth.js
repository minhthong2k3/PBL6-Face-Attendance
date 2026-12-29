"use strict";

// Offline regression tests for the real kiosk controller. No browser, network,
// camera, database, or real timers are used. Run: node test_kiosk_auto_auth.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../../03_RaspberryPi/attendance_app/static/kiosk.js"), "utf8");
const tests = [];
const test = (name, body) => tests.push({ name, body });
const failure = (status, message = "request failed") => Object.assign(new Error(message), { status });
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
async function settle() {
  for (let i = 0; i < 30; i++) await Promise.resolve();
  await new Promise(resolve => setImmediate(resolve));
}

class Element {
  constructor(tag = "") {
    this.attributes = new Map();
    for (const match of tag.matchAll(/([\w-]+)="([^"]*)"/g)) this.attributes.set(match[1], match[2]);
    this.hidden = /\shidden(?:\s|>)/.test(tag);
    this.disabled = /\sdisabled(?:\s|>)/.test(tag);
    this.value = this.attributes.get("value") || "";
    this.textContent = "";
    this.innerHTML = "";
    this.className = this.attributes.get("class") || "";
    this.classList = { toggle() {} };
  }
  setAttribute(key, value) { this.attributes.set(key, value); }
  removeAttribute(key) { this.attributes.delete(key); }
  close() { this.open = false; }
  showModal() { this.open = true; }
}

function harness(options = {}) {
  const calls = [], timers = new Map(), events = new Map(), nodes = new Map();
  let nextTimer = 0;
  const container = {
    set innerHTML(html) {
      for (const match of html.matchAll(/<[^>]+\bid="([^"]+)"[^>]*>/g)) nodes.set(match[1], new Element(match[0]));
    },
    querySelector(selector) {
      assert.ok(selector.startsWith("#"), `Unexpected DOM selector: ${selector}`);
      assert.ok(nodes.has(selector.slice(1)), `Missing real controller DOM node: ${selector}`);
      return nodes.get(selector.slice(1));
    },
  };
  const status = Object.assign({
    camera_enabled: false, busy: false, ready: true, phase: "READY", results: [],
    gallery_version: 1, gallery_count: 4, remaining_seconds: 12,
  }, options.status);
  const health = { local_kiosk_auto_authorize: options.auto !== false };
  const api = async (endpoint, init) => {
    calls.push({ kind: "api", endpoint, init });
    const count = calls.filter(x => x.kind === "api" && x.endpoint === endpoint).length;
    if (options.api) {
      const answer = options.api(endpoint, count, init);
      if (answer !== undefined) return answer;
    }
    if (endpoint === "/api/health") return health;
    if (endpoint === "/api/kiosk/status") return { ...status };
    if (endpoint === "/api/kiosk/camera" && init?.keepalive) return {};
    throw new Error(`Unexpected API request ${endpoint}`);
  };
  const mutate = async (endpoint, method, body) => {
    calls.push({ kind: "mutate", endpoint, method, body: JSON.parse(JSON.stringify(body)) });
    const count = calls.filter(x => x.kind === "mutate" && x.endpoint === endpoint).length;
    if (options.mutate) {
      const answer = options.mutate(endpoint, count, body);
      if (answer !== undefined) return answer;
    }
    return {};
  };
  const location = { hash: options.hash || "", pathname: "/kiosk", search: options.search || "" };
  const historyCalls = [];
  const window = {
    addEventListener(name, fn) { events.set(name, fn); },
    removeEventListener(name, fn) { if (events.get(name) === fn) events.delete(name); },
  };
  vm.runInNewContext(source, {
    window, document: { hidden: true }, location,
    history: { replaceState(...args) { historyCalls.push(args); location.hash = ""; } },
    URLSearchParams,
    performance: { now() { return 0; } },
    URL: { createObjectURL() { throw new Error("Unexpected preview image"); }, revokeObjectURL() {} },
    fetch() { throw new Error("Network must never be used by these tests"); },
    setTimeout(fn, delay) { const id = ++nextTimer; timers.set(id, { fn, delay }); return id; },
    clearTimeout(id) { timers.delete(id); },
    console,
  }, { filename: "kiosk.js" });
  const cleanup = window.PBL6Kiosk.mount(container, { api, mutate, esc: String, notify() {} });
  return {
    calls, timers, events, nodes, status, location, historyCalls, cleanup,
    count(endpoint, kind) { return calls.filter(x => x.endpoint === endpoint && (!kind || x.kind === kind)).length; },
    el(id) { return nodes.get(id); },
    async click(id) { nodes.get(id).onclick(); await settle(); },
    async runTimer(delay) {
      const entry = [...timers].find(([, value]) => value.delay === delay);
      assert.ok(entry, `No timer scheduled for ${delay} ms; pending=${JSON.stringify([...timers.values()].map(x => x.delay))}`);
      timers.delete(entry[0]);
      entry[1].fn();
      await settle();
    },
  };
}

function assertNoAutomaticMutation(h) {
  assert.equal(h.count("/api/kiosk/camera", "mutate"), 0, "Startup must not open the camera");
  assert.equal(h.count("/api/kiosk/start", "mutate"), 0, "Startup must not create attendance");
  assert.equal(h.count("/api/kiosk/cancel", "mutate"), 0);
}

test("Pi plain /kiosk authorizes, reads status, and enables only explicit camera controls", async () => {
  const h = harness();
  await settle();
  assert.deepEqual(h.calls.map(c => c.endpoint), ["/api/health", "/api/kiosk/local-authorize", "/api/kiosk/status"]);
  assert.equal(h.el("kiosk-camera-open").disabled, false);
  assert.equal(h.el("kiosk-start").disabled, true);
  assert.equal(h.el("kiosk-camera-close").disabled, true);
  assert.equal(h.el("kiosk-error").hidden, true);
  assertNoAutomaticMutation(h);
  h.cleanup();
});

test("Pi ignores stale pairing fragments and removes them from browser history", async () => {
  const h = harness({ hash: "#pair=expired-secret", search: "?display=local" });
  await settle();
  assert.equal(h.count("/api/kiosk/pair"), 0);
  assert.equal(h.count("/api/kiosk/local-authorize"), 1);
  assert.equal(h.location.hash, "");
  assert.equal(h.historyCalls[0][2], "/kiosk?display=local");
  assertNoAutomaticMutation(h);
  h.cleanup();
});

test("Windows keeps one-time manual pairing and never auto-authorizes", async () => {
  const h = harness({ auto: false, hash: "#pair=windows%2Btoken" });
  await settle();
  assert.deepEqual(h.calls.map(c => c.endpoint), ["/api/health", "/api/kiosk/pair", "/api/kiosk/status"]);
  assert.deepEqual(h.calls[1].body, { token: "windows+token" });
  assert.equal(h.count("/api/kiosk/local-authorize"), 0);
  assert.equal(h.el("kiosk-camera-open").disabled, false);
  assertNoAutomaticMutation(h);
  await h.runTimer(700);
  assert.equal(h.count("/api/kiosk/pair"), 1);
  h.cleanup();
});

test("Windows without authorization remains blocked, without auth bypass or retry loop", async () => {
  const h = harness({ auto: false, api(endpoint) {
    if (endpoint === "/api/kiosk/status") throw failure(403, "Not paired");
  } });
  await settle();
  assert.equal(h.el("kiosk-camera-open").disabled, true);
  assert.equal(h.el("kiosk-phase").textContent, "Kiosk chưa được cấp quyền thiết bị");
  assert.equal(h.count("/api/kiosk/local-authorize"), 0);
  assert.equal(h.timers.size, 0);
  assertNoAutomaticMutation(h);
  h.cleanup();
});

test("Pi status 403 reauthorizes once and retries only the read", async () => {
  const h = harness({ api(endpoint, count) {
    if (endpoint === "/api/kiosk/status" && count === 2) throw failure(403, "Expired");
  } });
  await settle();
  await h.runTimer(700);
  assert.equal(h.count("/api/kiosk/status"), 3);
  assert.equal(h.count("/api/kiosk/local-authorize"), 2);
  assert.equal(h.el("kiosk-camera-open").disabled, false);
  assert.equal(h.el("kiosk-error").hidden, true);
  assertNoAutomaticMutation(h);
  h.cleanup();
});

test("Repeated status 403 disables controls after a bounded single read retry", async () => {
  const h = harness({ api(endpoint, count) {
    if (endpoint === "/api/kiosk/status" && count > 1) throw failure(403);
  } });
  await settle();
  await h.runTimer(700);
  assert.equal(h.count("/api/kiosk/status"), 3);
  assert.equal(h.count("/api/kiosk/local-authorize"), 2);
  assert.equal(h.el("kiosk-camera-open").disabled, true);
  assert.equal(h.el("kiosk-error").hidden, false);
  h.cleanup();
});

test("Non-auth status failures do not reauthorize and a later poll restores controls", async () => {
  const h = harness({ api(endpoint, count) {
    if (endpoint === "/api/kiosk/status" && count === 2) throw failure(503);
  } });
  await settle();
  await h.runTimer(700);
  assert.equal(h.count("/api/kiosk/local-authorize"), 1);
  assert.equal(h.el("kiosk-camera-open").disabled, true);
  await h.runTimer(700);
  assert.equal(h.el("kiosk-camera-open").disabled, false);
  h.cleanup();
});

for (const endpoint of ["/api/kiosk/camera", "/api/kiosk/start"]) {
  test(`Lost response for ${endpoint} never replays the mutation`, async () => {
    const h = harness({ status: { camera_enabled: endpoint.endsWith("start") },
      mutate(target) { if (target === endpoint) throw failure(undefined, "Response lost after possible commit"); },
      api(target, count) { if (target === "/api/kiosk/status" && count === 2) throw failure(403); },
    });
    await settle();
    await h.click(endpoint.endsWith("start") ? "kiosk-start" : "kiosk-camera-open");
    assert.equal(h.count(endpoint, "mutate"), 1);
    assert.equal(h.count("/api/kiosk/local-authorize"), 3, "Initial auth, pre-action auth, read recovery auth");
    assert.equal(h.count("/api/kiosk/status"), 3);
    assert.match(h.el("kiosk-error").textContent, /Response lost/);
    await h.runTimer(700);
    assert.equal(h.count(endpoint, "mutate"), 1);
    h.cleanup();
  });
}

test("Failed pre-action authorization sends no camera mutation", async () => {
  const h = harness({ mutate(endpoint, count) {
    if (endpoint === "/api/kiosk/local-authorize" && count === 2) throw failure(503);
  } });
  await settle();
  await h.click("kiosk-camera-open");
  assert.equal(h.count("/api/kiosk/camera", "mutate"), 0);
  assert.equal(h.count("/api/kiosk/status"), 2);
  h.cleanup();
});

test("Double click while authorization is pending does not duplicate a mutation", async () => {
  const wait = deferred();
  const h = harness({ mutate(endpoint, count) {
    if (endpoint === "/api/kiosk/local-authorize" && count === 2) return wait.promise;
  } });
  await settle();
  h.el("kiosk-camera-open").onclick();
  h.el("kiosk-camera-open").onclick();
  await settle();
  assert.equal(h.count("/api/kiosk/local-authorize"), 2);
  assert.equal(h.count("/api/kiosk/camera", "mutate"), 0);
  wait.resolve({});
  await settle();
  assert.equal(h.count("/api/kiosk/camera", "mutate"), 1);
  h.cleanup();
});

test("Transient health failure retries and completes Pi authorization", async () => {
  const h = harness({ api(endpoint, count) {
    if (endpoint === "/api/health" && count === 1) throw failure(undefined, "Offline");
  } });
  await settle();
  assert.equal(h.el("kiosk-camera-open").disabled, true);
  assert.equal(h.el("kiosk-phase").textContent, "Đang kết nối lại kiosk…");
  await h.runTimer(1000);
  assert.equal(h.count("/api/health"), 2);
  assert.equal(h.count("/api/kiosk/local-authorize"), 1);
  assert.equal(h.el("kiosk-camera-open").disabled, false);
  assertNoAutomaticMutation(h);
  h.cleanup();
});

test("Transient Pi authorization failure retries with bounded backoff", async () => {
  const h = harness({ mutate(endpoint, count) {
    if (endpoint === "/api/kiosk/local-authorize" && count <= 2) throw failure(503);
  } });
  await settle();
  await h.runTimer(1000);
  await h.runTimer(2000);
  assert.equal(h.count("/api/kiosk/local-authorize"), 3);
  assert.equal(h.count("/api/kiosk/status"), 1);
  assert.equal(h.el("kiosk-camera-open").disabled, false);
  assertNoAutomaticMutation(h);
  h.cleanup();
});

test("Cleanup cancels setup retry and removes pagehide listener", async () => {
  const h = harness({ api(endpoint) { if (endpoint === "/api/health") throw failure(503); } });
  await settle();
  const staleCallback = [...h.timers.values()][0].fn;
  const previousCalls = h.calls.length;
  h.cleanup();
  assert.equal(h.timers.size, 0);
  assert.equal(h.events.size, 0);
  staleCallback(); // Even a callback already queued before cleanup must be harmless.
  await settle();
  assert.equal(h.calls.length, previousCalls);
});

test("Cleanup during in-flight setup prevents authorization, status and retry scheduling", async () => {
  const wait = deferred();
  const h = harness({ api(endpoint) { if (endpoint === "/api/health") return wait.promise; } });
  h.cleanup();
  wait.resolve({ local_kiosk_auto_authorize: true });
  await settle();
  assert.deepEqual(h.calls.map(x => x.endpoint), ["/api/health"]);
  assert.equal(h.timers.size, 0);
});

test("Cleanup cancels status/preview polls after a successful setup", async () => {
  const h = harness();
  await settle();
  assert.equal(h.timers.size, 2);
  const callbacks = [...h.timers.values()].map(timer => timer.fn);
  const previousCalls = h.calls.length;
  h.cleanup();
  callbacks.forEach(fn => fn());
  await settle();
  assert.equal(h.timers.size, 0);
  assert.equal(h.calls.length, previousCalls);
});

module.exports = {harness, settle, deferred};
if (require.main === module) (async () => {
  let failed = 0;
  for (const { name, body } of tests) {
    try { await body(); console.log(`PASS ${name}`); }
    catch (error) { failed++; console.error(`FAIL ${name}\n${error.stack}`); }
  }
  console.log(`\n${tests.length - failed}/${tests.length} kiosk auto-auth tests passed`);
  if (failed) process.exitCode = 1;
})();
