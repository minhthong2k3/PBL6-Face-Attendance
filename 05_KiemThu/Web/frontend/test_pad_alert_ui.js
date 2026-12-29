"use strict";

// Offline browser fixture. Run with node test_pad_alert_ui.js and Playwright.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {chromium} = require("playwright");
const path = require("node:path");
const assets = path.resolve(__dirname, "../../../03_RaspberryPi/attendance_app/static");
const advice = "Chưa xác minh được khuôn mặt. Vui lòng thử lại ở nơi đủ sáng.";

async function fixture(module, fn) {
  const browser = await chromium.launch({executablePath:process.env.CHROME_EXECUTABLE_PATH});
  try {
    const page = await browser.newPage({timezoneId:"UTC",viewport:{width:1280,height:720}});
    page.setDefaultTimeout(3500);
    const errors=[];
    page.on("pageerror", e=>errors.push(e.message));
    await page.route("**/*", route=>route.fulfill({contentType:"text/html",body:'<!doctype html><meta charset="utf-8"><main id="kiosk-panel"></main>'}));
    await page.goto("http://attendance.test/"+module);
    for(const style of ["app",module])await page.addStyleTag({path:path.join(assets,style+".css")});
    await page.addScriptTag({path:path.join(assets,module+".js")});
    await fn(page);
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
}
test("Admin keeps session evidence separate from saved employee times and handles conflict-only alerts", async()=>{
  await fixture("admin_alerts",async page=>{
    const first_seen="2026-12-23T17:00:08Z";
    const alerts=[
      {session_id:"none",first_seen,level:"repeated",committed_events:[],
        tracks:[{track_id:1,low_count:7,display_name:"Ảnh",repeated:true,min_pad:0.0001}]},
      {session_id:"conflict",first_seen,level:"review",
        tracks:[{track_id:2,low_count:0,conflict:true,min_pad:null}]},
      {session_id:"mixed",first_seen,level:"repeated",committed_events:[
        {display_name:"An",action:"IN",occurred_at:"2026-12-23T17:00:11Z"},
        {display_name:"Bình",action:"OUT",occurred_at:"2026-12-23T17:00:16Z"}
      ],tracks:[{track_id:3,low_count:10,display_name:"<C>",repeated:false,min_pad:0.001}]}
    ];
    await page.evaluate(alerts=>{
      window.PBL6AdminAlerts.mountDashboard(document.querySelector("main"),{
        day:"2026-12-24",api:async()=>({alerts,total:alerts.length,offset:0})
      });
    },alerts);
    const rows=page.locator(".sa-table tbody tr");
    await rows.first().waitFor();
    const data=await rows.evaluateAll(rs=>rs.map(row=>[...row.cells].slice(0,3).map(cell=>cell.innerText.replace(/,?\s+/g," ").trim())));
    assert.deepEqual(data,[
      ["00:00:08 24/12/2026","—","Giả mạo"],
      ["00:00:08 24/12/2026","—","Thiếu thông tin"],
      ["00:00:11 24/12/2026","An Check-IN","Giả mạo"],
      ["00:00:16 24/12/2026","Bình Check-OUT"]
    ]);
    assert.equal(await rows.nth(2).locator("td").nth(2).getAttribute("rowspan"),"2");
    const review=page.locator("[data-sa-review]");
    await review.nth(1).click();
    const body=page.locator("dialog .sa-track-list");
    assert.match(await body.innerText(),/xung đột cùng danh tính/);
    assert.doesNotMatch(await body.innerText(),/PAD|thấp nhất|0 khung/i);
    await page.locator("[data-sa-cancel]").click();
    await page.locator("dialog").waitFor({state:"detached"});
    await review.nth(2).click();
    assert.match(await body.innerText(),/<C>[\s\S]+10 khung hình có điểm PAD thấp/);
    assert.match(await body.innerText(),/Chưa đủ bằng chứng xác định thật giả/);
  });
});
test("Kiosk only labels strong evidence, preserves successes, and wraps weak PAD guidance", async()=>{
  await fixture("kiosk",async page=>{
    const cases=[
      {status:"COMMITTED",action:"IN",notice:"SAME_ID_LIVE_ALLOWED",alert_spoof:true},
      {status:"BLOCKED",reason:"SAME_ID_SPOOF_BLOCKED",alert_low_pad:true},
      {status:"BLOCKED",reason:"UNKNOWN_IDENTITY",pad_assessment:"SPOOF",alert_low_pad:true},
      {status:"BLOCKED",reason:"TRACK_DISAPPEARED",alert_spoof:true}
    ];
    await page.evaluate(rows=>{
      document.body.className="kiosk-screen";
      window.mount=rows=>{
        window.dispose?.();
        window.dispose=window.PBL6Kiosk.mount(document.querySelector("#kiosk-panel"),{
          api:async path=>path==="/api/health"?{}:{phase:"SUMMARY",ready:true,camera_enabled:false,
            session_id:"one",results:rows.map((r,i)=>({track_id:i+1,...r}))},
          mutate:async()=>{throw Error("unexpected request");},esc:String
        });
      };
      window.mount(rows);
    },cases);
    const grid=page.locator(".kiosk-result-reason");
    await grid.first().waitFor();
    assert.deepEqual(await grid.allTextContents(),["Đã lưu Check-IN",advice,advice,"Nghi giả mạo"]);
    for(const [i,expected] of ["Đã lưu Check-IN.",advice,advice,"Nghi giả mạo"].entries()){
      await page.locator(".kiosk-detail-button").nth(i).click();
      assert.equal(await page.locator("#kiosk-detail-body p").nth(1).innerText(),expected);
      if(i===0)assert.doesNotMatch(await page.locator("#kiosk-detail-body").innerText(),/giả mạo/i);
      await page.locator("#kiosk-detail-close").click();
    }
    await page.evaluate(()=>window.mount(["NO_VALID_EVIDENCE","SCHEDULE_NOT_CONFIGURED","SAME_ID_CONFLICT","UNKNOWN_IDENTITY"].map(reason=>({status:"BLOCKED",reason}))));
    assert.deepEqual(await grid.allTextContents(),["Chưa đủ bằng chứng hợp lệ","Admin chưa đặt lịch cho hôm nay.","Xung đột cùng danh tính","Chưa nhận diện được"]);
    await page.evaluate(()=>window.mount(["hard_pad_failed","soft_pad_failed","PAD_REJECTED","hard_pad_fail"].map(reason=>({status:"BLOCKED",reason,alert_low_pad:true}))));
    assert.deepEqual(await grid.allTextContents(),Array(4).fill(advice));
    for(const [width,height] of [[1920,1080],[1280,720],[1024,600],[900,560],[375,760]]){
      await page.setViewportSize({width,height});
      assert.equal(await grid.evaluateAll(ps=>ps.every(p=>{
        const card=p.closest("article").getBoundingClientRect();
        const text=p.getBoundingClientRect();
        return text.width>0 && p.scrollWidth<=p.clientWidth+1 && p.scrollHeight<=p.clientHeight+1 &&
          text.top>=card.top && text.bottom<=card.bottom;
      })),true,"PAD guidance on "+width+"x"+height);
    }
  });
});
