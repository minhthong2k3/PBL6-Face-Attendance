"use strict";

// Use the real attendance UI, synthetic events and in-memory image responses only.
const assert = require("node:assert/strict");
const path = require("node:path");
const {test} = require("node:test");
const {chromium} = require("playwright");

const staticDir = path.join(__dirname, "../../../03_RaspberryPi/attendance_app/static");
const person = {id:"one", display_name:"Nhân viên mẫu", username:"sample", active:true};
const events = ["arrival 1","departure","expired"].map((event_id,i)=>({
  event_id, action:i===1?"OUT":"IN", display_name:person.display_name,
  occurred_at:"2026-12-23T0"+i+":30:00Z"
}));
const source = i => "/api/evidence/"+encodeURIComponent(events[i].event_id);

async function mockAPI(page,role,errors){
  const responses = {
    "/api/session":{user:{...person,role},csrf_token:"mock"},
    "/api/dashboard":{totals:{employees:1,inside:0,outside:0,missing:0,not_started:1},
      employees:[{...person,status:"not_started",credit:0}]},
    "/api/schedule":{configured:false,shifts:[]},
    "/api/attendance":{periods:[],events},
    "/api/month":{days:[],total_finalized:0}
  };
  if(role==="admin")Object.assign(responses,{
    "/api/admin/dashboard-details":{working:[],checked_out:[],not_checked_in:[]},
    "/api/admin/spoof-alerts":{alerts:[],total:0,offset:0},
    "/api/admin/employees":{employees:[person]},
    "/api/admin/month-matrix":{days:[],rows:[person]}
  });
  await page.route("**/*",async route=>{
    const url=new URL(route.request().url()), endpoint=url.pathname;
    if(endpoint==="/"+role || endpoint.startsWith("/static/")){
      const file=endpoint==="/"+role?"index.html":path.basename(endpoint);
      return route.fulfill({path:path.join(staticDir,file)});
    }
    if(endpoint in responses)return route.fulfill({json:responses[endpoint]});
    if(endpoint===source(2))return route.fulfill({status:404,json:{detail:"Expired"}});
    if(endpoint===source(0)||endpoint===source(1)){
      const colour=endpoint===source(0)?"navy":"teal";
      return route.fulfill({contentType:"image/svg+xml",body:
        `<svg xmlns="http://www.w3.org/2000/svg" width="640" height="480"><rect width="640" height="480" fill="${colour}"/></svg>`});
    }
    errors.push("Unexpected request "+endpoint);
    return route.fulfill({status:404,json:{}});
  });
}

for(const role of ["admin","employee"]){
  test(role+" sees evidence inline, can enlarge each image and close it, and gets a fallback for expired photos",async()=>{
    const browser=await chromium.launch({executablePath:process.env.CHROME_EXECUTABLE_PATH});
    try{
      const viewport=role==="admin"?{width:1200,height:800}:{width:360,height:700};
      const page=await browser.newPage({viewport});
      page.setDefaultTimeout(5000);
      const errors=[];
      page.on("pageerror",error=>errors.push(error.message));
      page.on("popup",()=>errors.push("Unexpected new tab"));
      await mockAPI(page,role,errors);
      await page.goto("http://attendance.test/"+role);
      await page.getByRole("navigation").getByRole("button",{name:/Bảng chấm công/}).click();
      const section=page.locator("section.card").filter({has:page.getByRole("heading",{name:"Sự kiện đã lưu và ảnh bằng chứng"})});
      const cells=section.locator("tbody tr td:last-child");
      await cells.first().waitFor();
      assert.equal(await cells.count(),3);
      assert.equal(await section.getByRole("link").count(),0);
      for(const i of [0,1]){
        const button=cells.nth(i).getByRole("button"),thumb=button.locator("img");
        await thumb.scrollIntoViewIfNeeded();
        assert.equal(await thumb.getAttribute("loading"),"lazy");
        assert.equal(new URL(await thumb.evaluate(img=>img.src)).pathname,source(i));
        await thumb.evaluate(img=>img.decode());
        const small=await thumb.boundingBox();
        assert.ok(small && small.width>0 && small.height>0);
        await button.click();
        const dialog=page.locator("dialog[open]"),large=dialog.locator("img");
        await large.waitFor();
        await large.evaluate(img=>img.decode());
        assert.equal(new URL(await large.evaluate(img=>img.src)).pathname,source(i));
        const box=await dialog.boundingBox(),photo=await large.boundingBox();
        assert.ok(box.x>=0 && box.x+box.width<=viewport.width+1);
        assert.ok(box.y>=0 && box.y+box.height<=viewport.height+1);
        assert.ok(photo.width>small.width && photo.height>small.height);
        if(i===0)await page.keyboard.press("Escape");
        else await dialog.getByRole("button",{name:/Đóng/}).click();
        await dialog.waitFor({state:"hidden"});
      }
      const expired=cells.last();
      await expired.scrollIntoViewIfNeeded();
      await expired.getByText("Ảnh không khả dụng").waitFor();
      assert.equal(await expired.locator("img:visible").count(),0);
      assert.equal(page.context().pages().length,1);
      assert.deepEqual(errors,[]);
    }finally{await browser.close();}
  });
}
