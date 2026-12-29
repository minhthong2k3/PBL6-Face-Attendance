"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const {harness, settle} = require("./test_kiosk_auto_auth");

const lost = "Chưa nhận được xác nhận.";
for (const [button, target, initial, recovered] of [
  ["kiosk-start", "start", {camera_enabled:true,session_id:"old"}, {session_id:"new"}],
  ["kiosk-camera-open", "camera", {camera_enabled:false}, {camera_enabled:true}],
  ["kiosk-camera-close", "camera", {camera_enabled:true}, {camera_enabled:false}],
  ["kiosk-cancel", "cancel", {camera_enabled:true,busy:true,session_id:"s1"}, {busy:false}]
]) {
  test(button + " keeps the warning across unchanged polls until recovery, with one POST", async t => {
    const path = "/api/kiosk/" + target;
    const h = harness({status:initial, mutate(endpoint) {
      if (endpoint === path) throw new Error(lost);
    }});
    t.after(h.cleanup);
    await settle();
    assert.equal(h.el(button).disabled, false);
    await h.click(button);
    for (let i=0;i<4;i++) {
      await h.runTimer(700);
      assert.equal(h.el("kiosk-error").textContent, lost);
      assert.equal(h.el(button).disabled, false);
    }
    Object.assign(h.status,recovered);
    await h.runTimer(700);
    assert.equal(h.el("kiosk-error").hidden, true);
    assert.equal(h.count(path,"mutate"), 1);
  });
}

test("A lost response followed by a missing status disables actions until a good read", async t => {
  const h = harness({
    status:{camera_enabled:true, session_id:"old"},
    mutate(endpoint) { if (endpoint === "/api/kiosk/start") throw new Error(lost); },
    api(endpoint,count) { if (endpoint === "/api/kiosk/status" && count === 2) throw new Error("offline"); }
  });
  t.after(h.cleanup);
  await settle();
  await h.click("kiosk-start");
  assert.equal(h.el("kiosk-start").disabled, true);
  assert.match(h.el("kiosk-error").textContent, /offline/);
  await h.runTimer(700);
  assert.equal(h.el("kiosk-start").disabled, false);
  assert.equal(h.el("kiosk-error").textContent, lost);
  h.status.session_id="new";
  await h.runTimer(700);
  assert.equal(h.el("kiosk-error").hidden, true);
  assert.equal(h.count("/api/kiosk/start","mutate"), 1);
});

test("Driver ownership blocks reopen and Start but a manual stop can release the camera", async t => {
  const h = harness({
    status:{camera_enabled:false,camera_error:"CAMERA_DRIVER_STILL_OWNED"},
    mutate(endpoint,count,body) {
      if (endpoint === "/api/kiosk/camera") {
        assert.equal(body.enabled,false);
        h.status.camera_error=null;
      }
    }
  });
  t.after(h.cleanup);
  await settle();
  assert.match(h.el("kiosk-error").textContent,/Tắt camera/);
  assert.equal(h.el("kiosk-camera-open").disabled,true);
  assert.equal(h.el("kiosk-start").disabled,true);
  assert.equal(h.el("kiosk-camera-close").disabled,false);
  assert.equal(h.count("/api/kiosk/camera","mutate"),0);
  await h.click("kiosk-camera-close");
  assert.equal(h.el("kiosk-camera-close").disabled,true);
  assert.equal(h.el("kiosk-camera-open").disabled,false);
  assert.equal(h.el("kiosk-error").hidden,true);
  assert.equal(h.count("/api/kiosk/camera","mutate"),1);
});

test("Missing frames give a manual recovery hint, no automatic reopen", async t => {
  const h=harness({status:{camera_enabled:false,camera_error:"CAMERA_FRAME_TIMEOUT"}});
  t.after(h.cleanup);
  await settle();
  await h.runTimer(700);
  assert.match(h.el("kiosk-error").textContent,/5 giây.*Mở camera/);
  assert.equal(h.el("kiosk-camera-open").disabled,false);
  assert.equal(h.el("kiosk-start").disabled,true);
  assert.equal(h.count("/api/kiosk/camera","mutate"),0);
});
