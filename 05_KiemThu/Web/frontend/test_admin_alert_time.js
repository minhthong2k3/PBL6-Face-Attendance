"use strict";

// Run with Playwright installed: node test_admin_alert_time.js
const assert = require("node:assert/strict");
const path = require("node:path");
const {test} = require("node:test");
const {chromium} = require("playwright");

test("Alert table pairs each employee with their saved local time and shares review controls", async () => {
  const alerts = [
    {session_id:"one", first_seen:"2026-12-23T05:11:45Z", note:"Phiên đơn", committed_events:[
      {display_name:"An", action:"OUT", occurred_at:"2026-12-23T05:11:50Z"}
    ]},
    {session_id:"many", first_seen:"2026-12-22T17:04:10Z", note:"Phiên nhóm", committed_events:[
      {display_name:"Bình", action:"IN", occurred_at:"2026-12-22T17:04:08Z"},
      {display_name:"Chi", action:"OUT", occurred_at:"2026-12-23T00:04:15+07:00"},
      {display_name:"Dung", action:"IN", occurred_at:null}
    ]}
  ];
  const browser = await chromium.launch({executablePath:process.env.CHROME_EXECUTABLE_PATH});
  try {
    // The admin browser's timezone must not affect the Vietnamese business date.
    const page = await browser.newPage({timezoneId:"UTC"});
    page.setDefaultTimeout(4000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.setContent('<main id="alerts"></main>');
    const staticDir = path.join(__dirname,"../../../03_RaspberryPi/attendance_app/static");
    await page.addStyleTag({path:path.join(staticDir,"app.css")});
    await page.addStyleTag({path:path.join(staticDir,"admin_alerts.css")});
    await page.addScriptTag({path:path.join(staticDir,"admin_alerts.js")});
    await page.evaluate(items => {
      window.PBL6AdminAlerts.mountDashboard(document.querySelector("#alerts"), {
        day:"2026-12-23",
        api:async () => ({alerts:items, total:items.length, offset:0})
      });
    }, alerts);
    const rows = page.locator(".sa-table tbody tr");
    await rows.first().waitFor();
    const data = await rows.evaluateAll(entries => entries.map(row => {
      const [time, person] = row.cells;
      return [time.innerText.replace(/,?\s+/g," ").trim(), person.innerText.replace(/\s+/g," ").trim()];
    }));
    assert.deepEqual(data, [
      ["12:11:50 23/12/2026","An Check-OUT"],
      ["00:04:08 23/12/2026","Bình Check-IN"],
      ["00:04:15 23/12/2026","Chi Check-OUT"],
      ["—","Dung Check-IN"]
    ]);
    assert.deepEqual(await rows.evaluateAll(entries => entries.map(row => row.cells.length)), [6,6,2,2]);
    assert.deepEqual(await rows.nth(1).evaluate(row => Array.from(row.cells).slice(2).map(c => c.rowSpan)), [3,3,3,3]);
    assert.ok(await rows.evaluateAll(entries => entries.every(row => {
      const time = row.cells[0].getBoundingClientRect();
      const person = row.cells[1].getBoundingClientRect();
      return time.width > 0 && time.right <= person.left && Math.abs(time.top - person.top) < 1;
    })));
    const reviews = page.locator("[data-sa-review]");
    assert.equal(await reviews.count(), 2);
    for (const [index, alert] of alerts.entries()) {
      await reviews.nth(index).click();
      assert.equal(await page.locator('dialog textarea[name="note"]').inputValue(), alert.note);
      await page.locator("dialog [data-sa-cancel]").click();
      await page.locator("dialog").waitFor({state:"detached"});
    }
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});
