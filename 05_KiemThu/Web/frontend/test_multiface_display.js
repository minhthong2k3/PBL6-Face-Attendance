"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const {harness, settle, deferred} = require("./test_kiosk_auto_auth");

async function render(t, results) {
  const h = harness({status: {results}});
  t.after(h.cleanup);
  await settle();
  return {
    cards: h.el("kiosk-results").innerHTML,
    details(index) {
      h.el("kiosk-results").onclick({
        target: {closest: () => ({dataset: {resultDetail: String(index)}})}
      });
      const text = h.el("kiosk-detail-body").innerHTML;
      h.el("kiosk-detail-close").onclick();
      return text;
    }
  };
}

test("A mixed session shows each committed action, with a fallback for older responses", async t => {
  const {cards, details} = await render(t, [
    {track_id:1, status:"COMMITTED", display_name:"An", action:"OUT", reason:"COMMITTED"},
    {track_id:2, status:"COMMITTED", display_name:"Bình", action:"IN", reason:"COMMITTED"},
    {track_id:3, status:"COMMITTED", display_name:"Chi", reason:"COMMITTED"},
  ]);
  assert.match(cards, /An.*Đã lưu Check-OUT.*Bình.*Đã lưu Check-IN.*Chi.*Đã lưu chấm công/);
  assert.match(details(0), /Check-OUT/);
  assert.match(details(1), /Check-IN/);
  assert.doesNotMatch(details(2), /Check-IN|Check-OUT/);
});

test("Same identity notice only confirms a write after COMMITTED", async t => {
  const live = {track_id:1, display_name:"An", notice:"SAME_ID_LIVE_ALLOWED", action:"IN"};
  const {cards, details} = await render(t, [
    {...live, status:"COMMITTED", reason:"COMMITTED"},
    {track_id:2, display_name:"An", status:"BLOCKED", reason:"SAME_ID_SPOOF_BLOCKED", alert_spoof:true},
    {...live, track_id:3, status:"PENDING", reason:"WAITING_IN_WINDOW"},
    {...live, track_id:4, status:"BLOCKED", reason:"OUTSIDE_IN_WINDOW"},
  ]);
  assert.match(details(0), /ghi riêng/);
  assert.match(cards, /#2.*Nghi giả mạo/);
  assert.match(details(2), /chờ đến giờ/);
  assert.match(details(3), /Ngoài cửa sổ/);
  for (const index of [1,2,3]) assert.doesNotMatch(details(index), /ghi riêng|Đã lưu Check-/);
});

test("Unknown identity, strong PAD rejection and failed quality remain separate", async t => {
  const row = {status:"BLOCKED", reason:"UNKNOWN_IDENTITY"};
  const {cards, details} = await render(t, [
    {...row, track_id:1, pad_assessment:"SPOOF", alert_spoof:true},
    {...row, track_id:2, pad_assessment:"PAD_PASS"},
    {...row, track_id:3, pad_assessment:"NOT_EVALUATED", reason:"quality_failed"},
    {...row, track_id:4, pad_assessment:"NOT_EVALUATED"},
  ]);
  assert.match(cards, /Chưa rõ danh tính.*#1.*Nghi giả mạo/);
  assert.match(details(0), /nghi giả mạo/i);
  assert.match(details(2), /kích thước/);
  for (const index of [1,2,3]) assert.doesNotMatch(details(index), /giả mạo/i);
  assert.doesNotMatch(cards, /Đã ghi/);
});

for (const lost of [false, true]) {
  test("A status poll started before a " + (lost ? "lost" : "successful") +
    " Start response cannot re-enable Start", async t => {
    const old = deferred();
    const before = {camera_enabled:true, busy:false, ready:true, phase:"READY", results:[]};
    const after = {...before, busy:true, phase:"COLLECTING"};
    const h = harness({
      api(endpoint, count) {
        if (endpoint === "/api/kiosk/status") return count === 1 ? before : count === 2 ? old.promise : after;
      },
      mutate(endpoint) {
        if (lost && endpoint === "/api/kiosk/start") throw new Error("Response lost");
      }
    });
    t.after(h.cleanup);
    await settle();
    await h.runTimer(700);
    await h.click("kiosk-start");
    old.resolve(before);
    await settle();
    assert.equal(h.count("/api/kiosk/start", "mutate"), 1);
    assert.equal(h.count("/api/kiosk/status", "api"), 3);
    assert.equal(h.el("kiosk-start").disabled, true);
    assert.equal(h.el("kiosk-cancel").disabled, false);
    assert.equal(h.el("kiosk-phase").textContent, "Đang thu mẫu");
  });
}

test("A phone lost then reacquired is not displayed as a third face; details stay available", async t => {
  const results=[
    {track_id:1,display_name:"An",status:"BLOCKED",reason:"TRACK_DISAPPEARED"},
    {track_id:2,display_name:"An",status:"COMMITTED",reason:"COMMITTED",action:"IN"},
    {track_id:3,display_name:"An",status:"BLOCKED",reason:"SAME_ID_SPOOF_BLOCKED", alert_spoof:true},
  ];
  const h=harness({status:{results}});
  t.after(h.cleanup);
  await settle();
  const cards=()=>h.el("kiosk-results").innerHTML;
  assert.match(cards(),/#2.*Đã lưu Check-IN.*#3.*Nghi giả mạo/);
  assert.doesNotMatch(cards(),/#1\D/);
  assert.match(h.el("kiosk-results-page").textContent,/Mất dấu \(1\)/);
  h.el("kiosk-results-next").onclick();
  assert.match(cards(),/#1.*Mất dấu khuôn mặt.*data-result-detail="2"/);
  assert.doesNotMatch(cards(),/#2|#3/);
  h.el("kiosk-results").onclick({target:{closest:()=>({dataset:{resultDetail:"2"}})}});
  assert.match(h.el("kiosk-detail-body").innerHTML,/Track 1.*Mất dấu/);
  h.el("kiosk-detail-close").onclick();
  h.el("kiosk-results-prev").onclick();
  assert.match(cards(),/#2.*#3/);
});

test("Five active and five lost tracks have no missing or repeated detail indices",async t=>{
  const results=Array.from({length:10},(_,i)=>({track_id:i+1,status:"BLOCKED",
    reason:i%2?"TRACK_DISAPPEARED":"UNKNOWN_IDENTITY"}));
  const h=harness({status:{results}});
  t.after(h.cleanup);
  await settle();
  const ids=[],indices=[];
  for(let i=0;i<4;i++){
    const html=h.el("kiosk-results").innerHTML;
    ids.push(...[...html.matchAll(/class="kiosk-track">#(\d+)/g)].map(m=>Number(m[1])));
    indices.push(...[...html.matchAll(/data-result-detail="(\d+)"/g)].map(m=>Number(m[1])));
    if(i!==3)h.el("kiosk-results-next").onclick();
  }
  assert.equal(h.el("kiosk-results-next").disabled,true);
  assert.deepEqual(ids,[1,3,5,7,9,2,4,6,8,10]);
  assert.deepEqual(indices,[0,1,2,3,4,5,6,7,8,9]);
});

test("A lost track is still shown if it is the only result",async t=>{
  const {cards}=await render(t,[{track_id:1,status:"BLOCKED",reason:"TRACK_DISAPPEARED"}]);
  assert.match(cards,/#1.*Mất dấu khuôn mặt/);
});
