"use strict";

// Run with playwright installed: node test_admin_deletion_ui.js
// CHROME_EXECUTABLE_PATH can point to an installed Chromium browser.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { test } = require("node:test");
const { chromium } = require("playwright");

test("Admin screens and credit confirmation, including legacy records and stale previews", {timeout:60000}, async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROME_EXECUTABLE_PATH});
  try {
    const page = await browser.newPage({viewport:{width:1100,height:850}});
    const errors = [], writes = [], pending = ["legacy-paid"];
    const staff = [
      {id:"active",username:"user.new",display_name:"Nhân viên hiện tại",active:true,ready:true,email:"nhanvien@example.test",gender:"Nữ"},
      {id:"zero",username:"user.zero",display_name:"Nhân viên chưa có công",active:true,enrollment_status:"not_enrolled"},
      {id:"legacy-paid",username:"user.old",display_name:"Nhân viên cũ",active:false}
    ];
    const alerts = [];
    let working = [];
    const dayWithEvent = "2026-01-15";
    const inTime = dayWithEvent+"T08:00:00+07:00";
    let stale = true, readCount = 0, releaseDelete, deleteStarted;
    const deleting = new Promise(resolve=>{deleteStarted=resolve;});
    const staticDir = path.join(__dirname,"../../../03_RaspberryPi/attendance_app/static");
    page.on("pageerror",error=>errors.push(error.message));
    await page.route("**/*",async route=>{
      const req=route.request(), url=new URL(req.url()), endpoint=url.pathname;
      const json=(data,status=200)=>route.fulfill({status,json:data});
      if(endpoint==="/admin" || endpoint.startsWith("/static/")) {
        const file=endpoint==="/admin"?"index.html":path.basename(endpoint);
        const type={".css":"text/css",".js":"application/javascript",".html":"text/html"};
        return route.fulfill({contentType:type[path.extname(file)],body:await fs.readFile(path.join(staticDir,file))});
      }
      if(endpoint==="/api/session")return json({user:{role:"admin",username:"admin",display_name:"Admin"},csrf_token:"mock-csrf"});
      if(endpoint==="/api/departments")return json({departments:[]});
      if(endpoint==="/api/admin/employees")return json({employees:staff});
      if(endpoint==="/api/admin/pending-deletions")return json({items:pending.map(id=>({id}))});
      if(endpoint==="/api/dashboard")return json({totals:{employees:2,inside:0,outside:0,missing:0,not_started:2},employees:[]});
      if(endpoint==="/api/schedule")return json({configured:true,version:3,holiday:false,shifts:[]});
      if(endpoint==="/api/admin/schedule-month")return json({days:[]});
      if(endpoint==="/api/admin/dashboard-details")return json({working,checked_out:[],not_checked_in:[]});
      if(endpoint==="/api/admin/spoof-alerts") {
        const offset=Number(url.searchParams.get("offset")), limit=Number(url.searchParams.get("limit"));
        return json({alerts:alerts.slice(offset,offset+limit),total:alerts.length,offset});
      }
      if(endpoint==="/api/evidence/event-1") {
        return route.fulfill({contentType:"image/gif",body:Buffer.from("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==","base64")});
      }
      if(endpoint==="/api/attendance") {
        if(url.searchParams.get("day")!==dayWithEvent)return json({periods:[],events:[]});
        return json({
          periods:[{id:"period-1",display_name:staff[0].display_name,shift_name:"Buổi kiểm thử",in_at:inTime,status:"open"}],
          events:[{event_id:"event-1",display_name:staff[0].display_name,occurred_at:inTime,action:"IN"}]
        });
      }
      if(endpoint==="/api/admin/month-matrix")return json({rows:staff,days:[]});
      const match=endpoint.match(/^\/api\/admin\/employees\/([^/]+)(\/deletion-preview)?$/);
      if(match) {
        const person=staff.find(p=>p.id===match[1]);
        if(!person)return json({detail:"Không tìm thấy nhân viên."},404);
        if(match[2]) {
          readCount++;
          const total=person.id==="zero"?0:stale?1:1.5;
          return json({employee:person,total_credits:total,finalized_credit:total,provisional_credit:0,
            review_token:`snapshot-${readCount}`,months:total?[{month:"2026-10",credits:total}]:[]});
        }
        if(req.method()==="DELETE") {
          writes.push({id:person.id,token:url.searchParams.get("review_token"),csrf:req.headers()["x-csrf-token"]});
          if(person.id==="legacy-paid" && stale) {
            stale=false;
            return json({detail:"Credit changed"},409);
          }
          if(person.id==="legacy-paid")await new Promise(resolve=>{releaseDelete=resolve;deleteStarted();});
          staff.splice(staff.indexOf(person),1);
          if(pending.includes(person.id))pending.splice(pending.indexOf(person.id),1);
          return json({ok:true});
        }
      }
      errors.push(`Unhandled ${req.method()} ${endpoint}`);
      return json({},404);
    });
    await page.goto("http://attendance.test/admin");
    await page.locator(".sa-table").waitFor();
    await page.locator(".ax-count").filter({hasText:/^0$/}).first().waitFor();
    assert.doesNotMatch(await page.locator("body").innerText(),/QUẢN TRỊ HỆ THỐNG|THEO DÕI TRONG NGÀY|Theo dõi trạng thái Check-IN|Chưa có cảnh báo trong các phiên|Chưa có dữ liệu trong nhóm này/);
    assert.equal(await page.locator("[data-sa-body] .empty, [data-ax-body] .empty").count(),0);
    const dashboard=page.locator("#view");
    assert.doesNotMatch(await dashboard.innerText(),/Tài khoản đang được sử dụng|Có lượt Check-IN đang mở|Đã hoàn tất cặp Check-IN\/Check-OUT|Cập nhật tự động|0 phiên cảnh báo|Đã đồng bộ/);
    assert.equal(await dashboard.getByText("Lượt thiếu Check-OUT",{exact:true}).isVisible(),true);
    assert.equal(await dashboard.locator(".stat b").count(),4);
    working=[{display_name:"Nhân viên đang làm kiểm thử",elapsed_seconds:0,in_at:inTime}];
    await page.locator("[data-ax-refresh]").click();
    await page.getByText(working[0].display_name,{exact:true}).waitFor();
    for(let i=1;i<=21;i++)alerts.push({session_id:"s"+i,first_seen:inTime,note:"Ghi chú kiểm thử "+i});
    await page.locator("[data-sa-refresh]").click();
    await page.getByText("Ghi chú kiểm thử 20",{exact:true}).waitFor();
    await page.locator("[data-sa-next]").click();
    await page.getByText("Ghi chú kiểm thử 21",{exact:true}).waitFor();
    assert.equal(await page.locator("[data-sa-next]").isDisabled(),true);
    await page.locator("[data-sa-prev]").click();
    await page.getByText("Ghi chú kiểm thử 1",{exact:true}).waitFor();
    assert.doesNotMatch(await dashboard.innerText(),/Cập nhật tự động|Đã đồng bộ/);
    const nav=name=>page.getByRole("navigation").getByRole("button",{name});
    await nav("Lịch làm việc").click();
    await page.getByRole("checkbox",{name:"Ngày nghỉ",exact:true}).waitFor();
    assert.doesNotMatch(await page.locator("#view").innerText(),/Phiên bản|TOÀN BỘ THÁNG|Lịch chung áp dụng|Một lịch chung cho toàn công ty/);
    await nav("Quản lý phòng ban").click();
    await page.getByRole("button",{name:"Thêm phòng ban"}).waitFor();
    assert.doesNotMatch(await page.locator("#view").innerText(),/Không xóa được phòng ban|Phòng ban giúp tổ chức/);
    await nav("Bảng chấm công").click();
    await page.locator(".ax-matrix").waitFor();
    assert.doesNotMatch(await page.locator("#view").innerText(),/Nhân viên cũ|user.old|thu hồi|đã xóa/i);
    const periods=page.locator("section.card").filter({has:page.getByRole("heading",{name:"Quản lý lượt Check-IN/Check-OUT"})});
    const events=page.locator("section.card").filter({has:page.getByRole("heading",{name:"Sự kiện đã lưu và ảnh bằng chứng"})});
    for(const section of [periods,events]) {
      assert.equal(await section.isVisible(),true);
      assert.equal(await section.locator(".empty, .empty-mark").count(),0);
      assert.doesNotMatch(await section.innerText(),/Chưa có lượt Check-IN|Chưa có sự kiện Check-IN/);
    }
    await page.locator("#day-filter").fill(dayWithEvent);
    await periods.getByText("Buổi kiểm thử",{exact:true}).waitFor();
    assert.equal(await events.locator("button[data-evidence] img").getAttribute("src"),"/api/evidence/event-1");
    await nav("Quản lý nhân viên").click();
    const dialog=page.locator(".ax-delete-dialog");
    const ack=dialog.getByRole("button",{name:"Đã lưu thông tin, xóa nhân viên"});
    await ack.waitFor();
    assert.equal(await dialog.locator(".ax-delete-total strong").innerText(),"1 công");
    assert.match(await dialog.innerText(),/Nhân viên cũ/);
    assert.match(await dialog.innerText(),/Tháng 10 \/ 2026/);
    for(const width of [1100,360]) {
      await page.setViewportSize({width,height:700});
      const box=await dialog.boundingBox();
      assert.ok(box.width<=420 && box.x>=0 && box.x+box.width<=width);
      assert.ok(box.y>=0 && box.y+box.height<=700);
      assert.ok(await dialog.evaluate(el=>el.scrollWidth<=el.clientWidth && el.scrollHeight<=el.clientHeight));
    }
    await page.setViewportSize({width:1100,height:850});
    assert.doesNotMatch(await page.locator("#view").innerText(),/Nhân viên cũ|user.old|20 ảnh|Xem nhân viên đã xóa|Tài khoản riêng/);
    assert.equal(await page.locator("#view tbody .badge").count(),0);
    const staffRow=username=>page.locator("#view tbody tr").filter({has:page.getByRole("cell",{name:username,exact:true})});
    const provided=staffRow("user.new"), missing=staffRow("user.zero");
    assert.equal(await provided.getByText("Sẵn sàng",{exact:true}).isVisible(),true);
    assert.equal(await provided.getByText("nhanvien@example.test",{exact:true}).isVisible(),true);
    assert.equal(await provided.getByText("Nữ",{exact:true}).isVisible(),true);
    assert.equal(await missing.getByText("Chưa đăng ký",{exact:true}).isVisible(),true);
    assert.equal(await missing.locator("td").nth(2).innerText(),"");
    assert.equal(await missing.locator("td").nth(3).innerText(),"");
    await dialog.getByRole("button",{name:"Xem sau"}).click();
    assert.equal(writes.length,0);
    await page.locator(".pending-deletions").click();
    await ack.click();
    await dialog.getByText(/Thông tin vừa thay đổi/).waitFor();
    assert.equal(await dialog.locator(".ax-delete-total strong").innerText(),"1,5 công");
    assert.equal(writes.length,1);
    await ack.dispatchEvent("click",{detail:2});
    assert.equal(await ack.isDisabled(),false);
    await ack.evaluate(button=>{button.click();button.click();});
    await deleting;
    assert.equal(writes.length,2);
    assert.notEqual(writes[0].token,writes[1].token);
    assert.equal(writes[1].csrf,"mock-csrf");
    releaseDelete();
    await dialog.waitFor({state:"detached"});
    await page.locator('.delete-employee[data-id="zero"]').click();
    const zero=dialog.getByRole("button",{name:"Xóa nhân viên",exact:true});
    await zero.waitFor();
    assert.equal(await dialog.locator(".ax-delete-total strong").innerText(),"0 công");
    await page.keyboard.press("Escape");
    await dialog.waitFor({state:"detached"});
    assert.equal(writes.length,2);
    await page.locator('.delete-employee[data-id="zero"]').click();
    await zero.click();
    await page.locator('.delete-employee[data-id="zero"]').waitFor({state:"detached"});
    assert.equal(writes.length,3);
    assert.equal(writes[2].id,"zero");
    await page.locator('.delete-employee[data-id="active"]').click();
    await ack.waitFor();
    assert.match(await dialog.innerText(),/Nhân viên hiện tại/);
    await dialog.getByRole("button",{name:"Hủy"}).click();
    assert.equal(writes.length,3);
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
});
