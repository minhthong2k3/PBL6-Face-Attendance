(() => {
  "use strict";
  const app = document.getElementById("app");
  let pageCleanup = null;
  const state = { user: null, csrf: "", page: "dashboard", auth: "login",
    day: today(), month: today().slice(0, 7), employee: "", people: [], departments: [], serial: 0, monthSerial: 0 };
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
  const credit = value => Number(value || 0).toLocaleString("vi-VN", { maximumFractionDigits: 1 });
  const query = values => new URLSearchParams(Object.entries(values).filter(([,v]) => v)).toString();
  const statusMap = {
    inside: ["Đã Check-IN", "good"], outside: ["Đã Check-OUT", "info"],
    missing: ["Thiếu Check-OUT", "warn"], not_started: ["Chưa Check-IN", ""],
    open: ["Đang mở", "good"], completed: ["Đủ cặp Check-IN/Check-OUT", "info"],
    expired: ["Tự đóng · thiếu Check-OUT", "warn"], closed_uncounted: ["Đóng · không tính công", "warn"]
  };
  const reasonMap = {
    period_not_open: "Lượt này không còn mở; không thể đóng hoặc phục hồi công.",
    period_not_found: "Không tìm thấy lượt Check-IN/Check-OUT.",
    out_window_expired: "Đã hết cửa sổ Check-OUT; lượt thiếu Check-OUT không được tính công.",
    day_boundary: "Đã hết ngày; lượt thiếu Check-OUT không được tính công."
  };
  function today() {
    const p = new Intl.DateTimeFormat("en-CA", {timeZone:"Asia/Ho_Chi_Minh",
      year:"numeric",month:"2-digit",day:"2-digit"}).formatToParts(new Date());
    const v = name => p.find(x => x.type === name).value;
    return `${v("year")}-${v("month")}-${v("day")}`;
  }
  function timeText(value) {
    return value ? new Date(value).toLocaleTimeString("vi-VN",
      {timeZone:"Asia/Ho_Chi_Minh",hour12:false}) : "—";
  }
  function dateText(value) { return value ? value.split("-").reverse().join("/") : "—"; }
  function auditTime(value) {
    const stamp = new Date(value);
    if (!value || !Number.isFinite(stamp.getTime())) return "Chưa rõ thời điểm";
    return stamp.toLocaleString("vi-VN", {timeZone:"Asia/Ho_Chi_Minh",hour12:false,
      day:"2-digit",month:"2-digit",year:"numeric",hour:"2-digit",minute:"2-digit",second:"2-digit"});
  }
  function accountContact(person) {
    return `<small class="account-contact">Tên đăng nhập: ${esc(person.username)}</small><small class="account-contact">Email: ${esc(person.email || "Chưa cung cấp")}</small>`;
  }
  function duration(value) {
    const seconds = Math.floor(Number(value || 0));
    return `${Math.floor(seconds / 3600)} giờ ${Math.floor(seconds % 3600 / 60)} phút ${seconds % 60} giây`;
  }
  function badge(status) {
    const [text, type] = statusMap[status] || [status, ""];
    return `<span class="badge ${type}">${esc(text)}</span>`;
  }
  function notify(message, error = false) {
    const box = document.getElementById("notice");
    box.textContent = message; box.className = `notice${error ? " error" : ""}`; box.hidden = false;
    clearTimeout(notify.timer); notify.timer = setTimeout(() => {box.hidden = true;}, error ? 12000 : 6000);
  }
  async function api(path, options = {}) {
    const headers = {Accept:"application/json", ...options.headers};
    if (options.method && options.method !== "GET") {
      headers["Content-Type"] = "application/json"; headers["X-CSRF-Token"] = state.csrf;
    }
    const kiosk = location.pathname === "/kiosk" && !options.keepalive;
    const write = options.method && options.method !== "GET";
    const scheduling = path === "/api/admin/schedule" || path.startsWith("/api/schedule?");
    const controller = (kiosk || scheduling) && typeof AbortController !== "undefined" ? new AbortController() : null;
    const timeout = controller && setTimeout(() => controller.abort(), write ? 12000 : 5000);
    let response, data;
    try {
      const init = {...options,headers,credentials:"same-origin"};
      if (controller) init.signal = controller.signal;
      response = await fetch(path, init);
      // Keep the deadline active until the body has been read, including partial HTTP 200s.
      data = await response.json().catch(error => {
        if ((kiosk || scheduling) && response.ok) throw error;
        return {};
      });
      if ((kiosk || scheduling) && response.ok && (!data || typeof data !== "object" ||
          (path === "/api/health" && typeof data.local_kiosk_auto_authorize !== "boolean") ||
          (path === "/api/kiosk/status" && (typeof data.camera_enabled !== "boolean" || typeof data.ready !== "boolean")))) {
        throw new Error("Incomplete kiosk response");
      }
    } catch {
      if (scheduling) throw new Error("Chưa nhận đủ phản hồi lịch từ máy chủ.");
      if (kiosk) throw new Error(write ?
        "Chưa nhận được xác nhận. Hãy xem trạng thái và kết quả trước khi thao tác lại." :
        "Máy chủ chưa trả đủ dữ liệu. Kiosk đang kết nối lại.");
      throw new Error("Không kết nối được server. Kiểm tra cửa sổ chạy web rồi thử lại.");
    } finally {
      if (controller) clearTimeout(timeout);
    }
    if (!response.ok) { const error=new Error(typeof data.detail === "string" ? data.detail : `Yêu cầu thất bại (${response.status}).`);error.status=response.status;throw error; }
    if (data.status === "rejected") throw new Error(reasonMap[data.reason] || data.reason);
    return data;
  }
  const mutate = (url, method, body) => api(url, {method,body: body === undefined ? undefined : JSON.stringify(body)});
  function extraContext() {
    return {api,mutate,esc,notify,day:state.day,month:state.month,employee:state.employee,
      departments:state.departments,refresh:()=>render(),
      onSelectDay:day=>{state.day=day;void render();}};
  }
  function createdText(value) {
    // SQLite CURRENT_TIMESTAMP is UTC; do not interpret its naive form as laptop time.
    return value ? auditTime(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : value.replace(" ","T")+"Z") : "Chưa rõ";
  }
  function header(auth = false) {
    return `<header class="topbar${auth ? " auth-topbar" : ""}"><a class="brand" href="/"><span class="brand-mark">PBL6</span><span>PBL6 Attendance</span></a>
      <div class="top-actions">${state.user ? `<span class="user-name">${esc(state.user.display_name)}</span><button class="secondary small-button" id="logout">Đăng xuất</button>` : ""}</div></header>`;
  }
  function shell() {
    const admin = state.user.role === "admin";
    const nav = admin
      ? [["dashboard","⌂","Trang chủ"],["schedule","▦","Lịch làm việc"],["attendance","≡","Bảng chấm công"],["employees","♙","Quản lý nhân viên"],["departments","▤","Quản lý phòng ban"]]
      : [["dashboard","⌂","Trang cá nhân"],["enrollment","◎","Đăng ký ảnh"],["attendance","≡","Bảng chấm công"]];
    app.innerHTML = `${header()}<div class="layout"><nav class="sidebar" aria-label="Điều hướng chính">
      ${nav.map(([page,symbol,label]) => `<button class="nav-item ${state.page === page ? "active" : ""}" data-page="${page}"><span class="symbol">${symbol}</span>${label}</button>`).join("")}
      </nav>
      <main class="content"><div id="view"></div></main></div>`;
    document.querySelectorAll("[data-page]").forEach(el => el.addEventListener("click", () => {
      state.page = el.dataset.page; void render();
    }));
    document.getElementById("logout").addEventListener("click", async () => {
      try { const session = await mutate("/api/logout","POST",{}); state.user=null;state.csrf=session.csrf_token;state.employee="";state.page="dashboard";history.replaceState(null,"","/login");await render(); }
      catch (error) {notify(error.message,true);}
    });
  }
  function heading(title, subtitle, withDate = true) {
    return `<div class="page-heading"><div><h1>${esc(title)}</h1>${subtitle ? `<p>${esc(subtitle)}</p>` : ""}</div>
      ${withDate ? `<label class="date-pill">Ngày <input id="day-filter" type="date" value="${esc(state.day)}" aria-label="Ngày xem dữ liệu"></label>` : ""}</div>`;
  }
  function bindDay() {
    document.getElementById("day-filter")?.addEventListener("change", e => {
      if (e.target.value) {state.day=e.target.value; void render();}
    });
  }
  function empty(text) { return `<div class="empty"><span class="empty-mark">◇</span>${esc(text)}</div>`; }
  function scheduleDetail(schedule) {
    if (!schedule.configured) return `<div class="schedule-lines">Chưa cấu hình lịch ngày ${dateText(state.day)}. Admin cần đặt lịch trước khi chấm công.</div>`;
    if (schedule.holiday) return `<div class="schedule-lines"><span class="badge warn">Ngày nghỉ</span><p>Lịch nghỉ áp dụng chung cho tất cả nhân viên.</p></div>`;
    return `<div class="schedule-lines">${schedule.shifts.map(s => `<div><strong>${esc(s.name)}</strong> · ${esc(s.work_start)} — ${esc(s.work_end)}</div>`).join("") || "Ngày này chưa có buổi làm."}</div>`;
  }
  function calendarMarkup() {
    const [y,m] = state.day.slice(0,7).split("-").map(Number);
    const first = (new Date(y,m-1,1).getDay()+6)%7;
    const last = new Date(y,m,0).getDate();
    return `<div class="calendar-head"><span>Tháng ${m} / ${y}</span><small>Chọn ngày để xem lịch</small></div><div class="calendar-grid">
      ${["T2","T3","T4","T5","T6","T7","CN"].map(d=>`<span>${d}</span>`).join("")}
      ${"<span></span>".repeat(first)}${Array.from({length:last},(_,i)=>{
        const d=`${y}-${String(m).padStart(2,"0")}-${String(i+1).padStart(2,"0")}`;
        return `<button data-calendar="${d}" class="${d===state.day ? "chosen" : ""} ${d===today() ? "today" : ""}" aria-label="Xem ngày ${dateText(d)}">${i+1}</button>`;
      }).join("")}</div>`;
  }
  function bindCalendar() {
    document.querySelectorAll("[data-calendar]").forEach(el=>el.addEventListener("click",()=>{
      state.day=el.dataset.calendar;void render();
    }));
  }
  async function dashboard(view, serial) {
    const [data,schedule] = await Promise.all([api(`/api/dashboard?${query({day:state.day})}`),api(`/api/schedule?${query({day:state.day})}`)]);
    if (serial !== state.serial) return;
    const admin = state.user.role === "admin";
    view.innerHTML = heading(admin ? "Tổng quan chấm công" : `Xin chào, ${state.user.display_name}.`,
      admin ? "" : "Lịch, trạng thái và bảng công của bạn.");
    if (admin) {
      view.insertAdjacentHTML("beforeend",`<div class="grid four">${[
        ["Nhân viên hoạt động",data.totals.employees],
        ["Đã Check-IN",data.totals.inside],
        ["Đã Check-OUT",data.totals.outside],
        ["Cần chú ý",data.totals.missing,"Lượt thiếu Check-OUT"]
      ].map(([t,n,s])=>`<section class="card stat"><p>${t}</p><b>${n}</b>${s?`<small>${s}</small>`:""}</section>`).join("")}</div>
        <section class="card section-gap"><div class="card-title"><h2>Trạng thái nhân viên</h2><button class="secondary small-button" id="open-periods">Quản lý lượt Check-IN/Check-OUT →</button></div>
          ${data.employees.length ? `<div class="table-wrap"><table><thead><tr><th>Nhân viên</th><th>Phòng ban</th><th>Trạng thái</th><th>Công ngày</th></tr></thead><tbody>${data.employees.map(p=>`<tr><td><strong>${esc(p.display_name)}</strong></td><td>${esc(p.department_name || "—")}</td><td>${badge(p.status)}</td><td>${credit(p.credit)}</td></tr>`).join("")}</tbody></table></div><p class="help">Chưa Check-IN: ${data.totals.not_started} người.</p>` : empty("Chưa có nhân viên. Tạo tài khoản khởi đầu hoặc đăng ký nhân viên mới.")}
        </section><section class="card"><div class="card-title"><h2>Lịch chung ngày ${dateText(state.day)}</h2><button class="text-button" id="open-schedule">Xem / đặt lịch →</button></div>${scheduleDetail(schedule)}</section>`);
      document.getElementById("open-periods").onclick=()=>{state.page="attendance";void render();};
      document.getElementById("open-schedule").onclick=()=>{state.page="schedule";void render();};
      const extra=document.createElement("div");extra.id="admin-live-details";
      view.querySelector(".grid.four").after(extra);
      const alerts=document.createElement("div");alerts.id="admin-spoof-alerts";
      extra.before(alerts);
      const stopDetails=window.PBL6AdminExtras.mountDashboard(extra,extraContext());
      const stopAlerts=window.PBL6AdminAlerts.mountDashboard(alerts,extraContext());
      pageCleanup=()=>{stopDetails?.();stopAlerts?.();};
    } else {
      const person=data.employees[0];
      view.insertAdjacentHTML("beforeend",`<div class="grid three"><section class="card"><div class="profile-head"><div class="profile-avatar">${esc(state.user.display_name.split(" ").slice(-1)[0].slice(0,2).toUpperCase())}</div><div><h2>${esc(state.user.display_name)}</h2><span class="muted account-contact">Tên đăng nhập: ${esc(state.user.username)}</span></div></div>
        <div class="detail-row"><span>Email</span><strong class="account-contact">${esc(state.user.email || "Chưa cung cấp")}</strong></div><div class="detail-row"><span>Phòng ban</span><strong>${esc(state.user.department_name || "—")}</strong></div><div class="detail-row"><span>Tài khoản</span><strong>Nhân viên</strong></div><div class="detail-row"><span>Đăng ký mặt</span><strong>Xem tại Đăng ký ảnh</strong></div></section>
        <section class="card"><h3>Lịch công ty</h3>${calendarMarkup()}${scheduleDetail(schedule)}</section>
        <section class="card"><span class="eyebrow">TRẠNG THÁI NGÀY ${dateText(state.day)}</span><div class="status-big">${badge(person.status)}</div><div class="detail-row"><span>Công ngày</span><strong>${credit(person.credit)}</strong></div></section></div>`);
      const attendance = await api(`/api/attendance?${query({day:state.day})}`);
      if(serial!==state.serial)return;
      view.insertAdjacentHTML("beforeend",`<section class="card section-gap"><h2>Lịch sử Check-IN/Check-OUT ngày ${dateText(state.day)}</h2>${periodTable(attendance.periods,false)}</section>`);
      bindCalendar();
    }
    bindDay();
  }
  async function schedulePage(view,serial) {
    const day=state.day;
    const schedule=await api(`/api/schedule?${query({day})}`);
    if(serial!==state.serial)return;
    view.innerHTML=heading("Lịch làm việc")
      +`<section class="card"><div class="card-title"><h2>Lịch ngày ${dateText(day)}</h2>${schedule.configured?"":'<span class="badge info">Chưa cấu hình</span>'}</div>
      <form id="schedule-form"><label class="check"><input type="checkbox" name="holiday" ${schedule.holiday?"checked":""}>Ngày nghỉ</label>
      <div id="shifts"></div><div class="actions section-gap"><button type="button" class="secondary" id="add-shift">+ Thêm buổi làm</button><button type="button" class="secondary" id="add-demo-shift">Demo cho 1 ngày</button><button type="submit">Lưu lịch ngày này</button></div>
      </form>
      <div class="rules"><span>Dưới 50%: 0 công</span><span>50% đến dưới 100%: 0,5 công</span><span>Đủ 100%: 1 công/buổi</span></div></section>`;
    const form=document.getElementById("schedule-form");
    const holiday=form.elements.namedItem("holiday");
    const shifts=document.getElementById("shifts");
    const fields=[["in_open","Mở Check-IN"],["in_close","Đóng Check-IN"],["work_start","Bắt đầu làm"],["work_end","Kết thúc làm"],["out_open","Mở Check-OUT"],["out_close","Đóng Check-OUT"]];
    function addShift(value={}, originalName=null) {
      const names=new Set(Array.from(shifts.querySelectorAll('[name="name"]'), i=>i.value.trim().toLocaleLowerCase("vi")));
      let number=1;while(names.has(`buổi ${number}`))number++;
      const box=document.createElement("section");box.className="shift";
      if (originalName !== null) box.dataset.originalName=originalName;
      box.innerHTML=`<div class="card-title"><label>Tên buổi <input name="name" maxlength="60" required value="${esc(value.name || `Buổi ${number}`)}"></label><button type="button" class="danger-text small-button remove-shift">Bỏ buổi</button></div>
      <div class="form-grid three">${fields.map(([key,label])=>`<label>${label}<input type="time" step="1" name="${key}" required value="${esc(value[key] || "")}"></label>`).join("")}</div>`;
      box.querySelector(".remove-shift").onclick=()=>box.remove();
      shifts.append(box);
    }
    function showWorkingShifts() {
      shifts.hidden=holiday.checked;
      shifts.querySelectorAll("input").forEach(input=>{input.disabled=holiday.checked;});
    }
    schedule.shifts.forEach(value=>addShift(value,value.name));
    showWorkingShifts();
    holiday.onchange=showWorkingShifts;
    function addWorkingShift(value) {
      holiday.checked=false;
      showWorkingShifts();
      addShift(value);
    }
    document.getElementById("add-shift").onclick=()=>addWorkingShift();
    document.getElementById("add-demo-shift").onclick=()=>{
      const clock = new Intl.DateTimeFormat("en-GB", {
        timeZone: "Asia/Ho_Chi_Minh", hourCycle: "h23", hour: "2-digit", minute: "2-digit"
      }).format(new Date());
      const [hour, minute] = clock.split(":").map(Number);
      const nowMinutes = hour * 60 + minute;
      if (nowMinutes + 5 >= 24 * 60) {
        notify("Buổi demo cần 5 phút trong cùng ngày. Bạn có thể đặt giờ thủ công hoặc thử lại sau 0 giờ.", true);
        return;
      }
      function timeAfter(minutes) {
        const total = nowMinutes + minutes;
        const hh = String(Math.floor(total / 60)).padStart(2, "0");
        const mm = String(total % 60).padStart(2, "0");
        return `${hh}:${mm}:00`;
      }
      const start = timeAfter(3), end = timeAfter(4);
      addWorkingShift({
        in_open: timeAfter(2), in_close: start, work_start: start,
        work_end: end, out_open: end, out_close: timeAfter(5)
      });
    };
    const save=form.querySelector('[type="submit"]');
    form.onsubmit=async e=>{
      e.preventDefault();
      if(save.disabled)return;
      const rows=holiday.checked ? [] : Array.from(shifts.children);
      const values=rows.map(box=>Object.fromEntries(Array.from(box.querySelectorAll("input")).map(i=>[i.name,i.value])));
      const origins=rows.map(box=>box.dataset.originalName ?? null);
      save.disabled=true;
      form.inert=true;
      const payload={day,holiday:holiday.checked,shifts:values,shift_origins:origins,expected_version:schedule.version ?? 0};
      // SQLite normalizes HH:MM to HH:MM:SS and orders by work_start.
      function signature(list) {
        return JSON.stringify(list.map(shift=>[shift.name.trim(),...fields.map(([key])=>{
          const value=shift[key];
          return value.length===5 ? value+":00" : value;
        })]).sort((a,b)=>a[3].localeCompare(b[3])));
      }
      function confirmed(result) {
        return result?.day===day && result.configured===true && result.holiday===payload.holiday &&
          Number.isInteger(result.version) && result.version>=payload.expected_version &&
          Array.isArray(result.shifts) && signature(result.shifts)===signature(values);
      }
      try {
        const result=await mutate("/api/admin/schedule","PUT",payload);
        if(serial!==state.serial)return;
        if(result?.status!=="accepted" || !confirmed(result))throw new Error("Chưa nhận được lịch đã lưu.");
        notify("Đã lưu lịch chung.");await render();
      } catch(error) {
        if(serial!==state.serial)return;
        if(error.status===409){
          await render();
          notify("Lịch vừa được cập nhật. Hãy kiểm tra lịch mới rồi lưu lại thay đổi.",true);
        } else if (!error.status || error.status>=500) {
          let verified=false;
          try {
            const stored=await api("/api/schedule?"+query({day}));
            verified=confirmed(stored) && stored.version>payload.expected_version;
          } catch { /* Keep every field on screen when confirmation is unavailable. */ }
          if(serial!==state.serial)return;
          if (verified) {
            notify("Đã kiểm tra lại lịch đã lưu trên máy chủ.");await render();
          } else {
            notify("Chưa xác nhận lịch đã lưu. Nội dung bạn nhập vẫn còn. Kiểm tra lịch trên máy chủ trước khi lưu lại.",true);
          }
        } else {
          notify(error.message,true);
        }
      } finally {
        save.disabled=false;
        form.inert=false;
      }
    };
    bindDay();
    view.insertAdjacentHTML("beforeend",'<div id="admin-month-calendar"></div>');
    pageCleanup=window.PBL6AdminExtras.mountSchedule(document.getElementById("admin-month-calendar"),
      {...extraContext(),month:state.day.slice(0,7)});
  }
  function periodTable(periods,admin) {
    if(!periods.length)return "";
    return `<div class="table-wrap"><table><thead><tr>${admin?"<th>Nhân viên</th>":""}<th>Buổi</th><th class="attendance-direction">Check-IN</th><th class="attendance-direction">Check-OUT</th><th>Trạng thái</th><th>Lý do / thao tác</th></tr></thead><tbody>${periods.map(p=>`<tr>${admin?`<td><strong>${esc(p.display_name)}</strong></td>`:""}<td>${esc(p.shift_name)}</td><td>${timeText(p.in_at)}</td><td>${timeText(p.out_at)}</td><td>${badge(p.status)}</td><td>${p.close_reason?esc(reasonMap[p.close_reason]||p.close_reason):"—"}${admin&&p.status==="open"?`<br><button class="danger-text small-button close-period" data-id="${esc(p.id)}">Đóng không tính công</button>`:""}</td></tr>`).join("")}</tbody></table></div>`;
  }
  function eventTable(events,admin) {
    if(!events.length)return "";
    const rows=events.map(event=>{
      const action=event.action==="IN"?"Check-IN":event.action==="OUT"?"Check-OUT":event.action;
      const name=admin?event.display_name:state.user.display_name;
      const caption=[name,action,auditTime(event.occurred_at)].filter(Boolean).join(" · ");
      return `<tr>${admin?`<td>${esc(event.display_name)}</td>`:""}
        <td>${timeText(event.occurred_at)}</td><td>${esc(action)}</td><td><span class="badge good">Đã lưu</span></td>
        <td><button type="button" class="sa-image-button secondary" data-evidence aria-haspopup="dialog" aria-label="Xem ảnh ${esc(caption)}">
          <img loading="lazy" decoding="async" alt="${esc(caption)}" src="/api/evidence/${encodeURIComponent(event.event_id)}">
        </button></td></tr>`;
    });
    return `<div class="table-wrap"><table><thead><tr>${admin?"<th>Nhân viên</th>":""}<th>Giờ lưu</th><th>Loại lượt</th><th>Kết quả</th><th>Ảnh bằng chứng</th></tr></thead><tbody>${rows.join("")}</tbody></table></div>`;
  }
  function showEvidence(view,thumb) {
    const dialog=document.createElement("dialog");
    dialog.className="sa-dialog";
    dialog.setAttribute("aria-labelledby","evidence-title");
    dialog.innerHTML=`<div class="card-title"><h2 id="evidence-title">Ảnh bằng chứng</h2>
      <button type="button" class="secondary small-button" aria-label="Đóng">✕</button></div>
      <p class="help">${esc(thumb.alt)}</p><img class="sa-full-image" alt="Ảnh chấm công" hidden>
      <p class="help" role="status">Đang tải ảnh…</p>`;
    const image=dialog.querySelector("img"), status=dialog.querySelector('[role="status"]');
    image.onload=()=>{status.hidden=true;image.hidden=false;};
    image.onerror=()=>{status.textContent="Ảnh không khả dụng";};
    dialog.querySelector("button").onclick=()=>dialog.close();
    dialog.onclose=()=>dialog.remove();
    view.append(dialog);
    dialog.showModal();
    image.src=thumb.src;
  }
  function bindEvidence(view) {
    view.querySelectorAll("button[data-evidence]").forEach(button=>{
      const thumb=button.querySelector("img");
      const unavailable=()=>{
        const note=document.createElement("span");
        note.className="muted";
        note.textContent="Ảnh không khả dụng";
        button.replaceWith(note);
      };
      thumb.addEventListener("error",unavailable,{once:true});
      if(thumb.complete&&!thumb.naturalWidth)unavailable();
      button.onclick=()=>showEvidence(view,thumb);
    });
  }
  async function attendancePage(view,serial) {
    const admin=state.user.role==="admin";
    if(admin) {
      const roster=await api("/api/admin/employees");
      if(serial!==state.serial)return;
      state.people=roster.employees.filter(person=>person.active);
      if(!state.people.some(person=>person.id===state.employee))state.employee="";
    }
    const data=await api(`/api/attendance?${query({day:state.day,employee_id:state.employee})}`);
    if(serial!==state.serial)return;
    view.innerHTML=heading("Bảng chấm công")
      +`<section class="card"><div class="card-title"><h2>Quản lý lượt Check-IN/Check-OUT</h2></div>
      ${admin?`<div class="filters"><label>Nhân viên<select id="employee-filter"><option value="">Tất cả nhân viên</option>${state.people.map(p=>`<option value="${esc(p.id)}" ${state.employee===p.id?"selected":""}>${esc(p.display_name)}</option>`).join("")}</select></label></div>`:""}
      ${periodTable(data.periods,admin)}${data.summary?`<div class="rules"><span>Thời gian hợp lệ: <strong>${duration(data.summary.seconds)}</strong></span><span>Công ngày: <strong>${credit(data.summary.credit)}</strong></span></div>`:""}
      </section>
      <section class="card"><div class="card-title"><h2>Sự kiện đã lưu và ảnh bằng chứng</h2></div>${eventTable(data.events,admin)}</section>
      <section class="card"><div class="card-title"><h2>Bảng công tháng</h2></div><div class="filters"><label>Tháng<input type="month" id="month-filter" value="${esc(state.month)}"></label></div><div id="month-content"></div></section>
      ${admin?'<div id="admin-month-matrix"></div>':""}
      `;
    bindDay();
    bindEvidence(view);
    document.getElementById("employee-filter")?.addEventListener("change",e=>{state.employee=e.target.value;void render();});
    document.querySelectorAll(".close-period").forEach(button=>button.onclick=async()=>{
      const reason=await reasonDialog("Đóng lượt không tính công","Lượt Check-IN này sẽ đóng mà không tạo giờ Check-OUT. Phần thời gian của lượt này không được tính và không phục hồi.");
      if(reason===null)return;
      try{await mutate(`/api/admin/periods/${encodeURIComponent(button.dataset.id)}/close`,"POST",{reason});notify("Đã đóng lượt không tính công.");await render();}
      catch(error){notify(error.message,true);}
    });
    let matrixCleanup=null;
    function mountMatrix(){
      if(!admin)return;
      if(matrixCleanup)matrixCleanup();
      matrixCleanup=window.PBL6AdminExtras.mountMonth(document.getElementById("admin-month-matrix"),extraContext());
    }
    pageCleanup=()=>{if(matrixCleanup)matrixCleanup();};
    mountMatrix();
    document.getElementById("month-filter").onchange=e=>{if(e.target.value){state.month=e.target.value;void loadMonth(serial);mountMatrix();}};
    await loadMonth(serial);
  }
  async function loadMonth(serial) {
    const monthSerial=++state.monthSerial;
    const box=document.getElementById("month-content");
    if(state.user.role==="admin"&&!state.employee){box.replaceChildren();return;}
    box.innerHTML='<p class="muted">Đang tải bảng công…</p>';
    try{
      const data=await api(`/api/month?${query({month:state.month,employee_id:state.employee})}`);
      if(serial!==state.serial || monthSerial!==state.monthSerial)return;
      box.innerHTML=`<div class="card-title"><span class="badge good">Tổng đã chốt: ${credit(data.total_finalized)} công</span></div><div class="table-wrap"><table><thead><tr><th>Ngày</th><th>Thời gian hợp lệ</th><th>Công</th><th>Trạng thái</th></tr></thead><tbody>${data.days.map(d=>`<tr><td>${dateText(d.day)}</td><td>${d.future?"—":duration(d.seconds)}</td><td>${d.future?"—":credit(d.credit)}</td><td><span class="badge ${d.finalized?"good":d.future?"":"warn"}">${d.future?"Chưa đến ngày":d.finalized?"Đã chốt":"Tạm tính · chưa chốt"}</span>${d.holiday?" <span class='badge'>Ngày nghỉ</span>":""}</td></tr>`).join("")}</tbody></table></div>`;
    }catch(error){if(serial===state.serial && monthSerial===state.monthSerial)box.innerHTML=`<p class="form-error">${esc(error.message)}</p>`;}
  }
  async function employeesPage(view,serial) {
    const [data,departmentData]=await Promise.all([api("/api/admin/employees"),api("/api/departments")]);
    if(serial!==state.serial)return;
    state.people=data.employees.filter(person=>person.active);
    state.departments=departmentData.departments;
    view.innerHTML=heading("Quản lý nhân viên","",false)
      +`<section class="card"><div class="card-title"><h2>Danh sách nhân viên</h2><span class="badge info">${state.people.length} đang hoạt động</span></div>
      <button type="button" class="secondary small-button pending-deletions" hidden></button>
      ${state.people.length?`<div class="table-wrap"><table><thead><tr><th>Nhân viên</th><th>Tên đăng nhập</th><th>Email</th><th>Giới tính</th><th>Ngày đăng ký (UTC+7)</th><th>Phòng ban</th><th>Khuôn mặt</th><th>Thao tác</th></tr></thead>
        <tbody>${state.people.map(p=>`<tr><td><strong>${esc(p.display_name)}</strong></td><td class="account-contact">${esc(p.username)}</td><td class="account-contact">${esc(p.email)}</td><td>${esc(p.gender)}</td><td>${esc(createdText(p.created_at))}</td><td>${esc(p.department_name||"—")}</td><td>${esc(window.PBL6Enrollment.label(p))}</td>
        <td><div class="row-actions"><button class="secondary small-button employee-history" data-id="${esc(p.id)}">Xem chấm công</button><button class="danger-text small-button delete-employee" data-id="${esc(p.id)}">Xóa</button><button class="secondary small-button edit-employee" data-id="${esc(p.id)}">Sửa</button></div></td></tr>`).join("")}</tbody></table></div>`:empty("Chưa có nhân viên đang hoạt động.")}</section>`;
    const deletions=window.PBL6AdminExtras.mountEmployeeDeletion(view.querySelector(".pending-deletions"),extraContext());
    let editCleanup=null;
    pageCleanup=()=>{deletions.dispose();editCleanup?.();};
    view.querySelectorAll(".edit-employee").forEach(button=>button.onclick=()=>{
      editCleanup?.();
      editCleanup=window.PBL6AdminExtras.editEmployee(state.people.find(p=>p.id===button.dataset.id),extraContext());
    });
    view.querySelectorAll(".employee-history").forEach(button=>button.onclick=()=>{state.employee=button.dataset.id;state.page="attendance";void render();});
    view.querySelectorAll(".delete-employee").forEach(button=>button.onclick=()=>deletions.open(button.dataset.id));
  }
  async function departmentsPage(view,serial) {
    const {departments}=await api("/api/departments");
    if(serial!==state.serial)return;
    view.innerHTML=heading("Quản lý phòng ban","",false)
      +`<div class="grid two"><section class="card"><h2>Thêm phòng ban</h2><form id="department-form"><label>Tên phòng ban<input name="name" required maxlength="80" placeholder="Ví dụ: Kế toán"></label><div class="actions section-gap"><button type="submit">Thêm phòng ban</button></div></form></section>
      <section class="card"><h2>Phòng ban đang hoạt động</h2>${departments.length?`<table><thead><tr><th>Tên</th><th>Thao tác</th></tr></thead><tbody>${departments.map(d=>`<tr><td>${esc(d.name)}</td><td><button class="danger-text small-button delete-department" data-id="${esc(d.id)}" data-name="${esc(d.name)}">Xóa</button></td></tr>`).join("")}</tbody></table>`:empty("Chưa có phòng ban.")}</section></div>`;
    document.getElementById("department-form").onsubmit=async e=>{e.preventDefault();try{await mutate("/api/admin/departments","POST",{name:new FormData(e.target).get("name")});notify("Đã thêm phòng ban.");await render();}catch(error){notify(error.message,true);}};
    document.querySelectorAll(".delete-department").forEach(button=>button.onclick=async()=>{
      if(!window.confirm(`Xóa phòng ban "${button.dataset.name}"? Nhân viên và lịch sử công không bị xóa.`))return;
      try{await mutate(`/api/admin/departments/${encodeURIComponent(button.dataset.id)}`,"DELETE");notify("Đã xóa phòng ban.");await render();}catch(error){notify(error.message,true);}
    });
  }
  function enrollmentPage(view) {
    view.innerHTML=heading("Đăng ký khuôn mặt","",false)
      +`<div id="enrollment-panel"></div>`;
    pageCleanup=window.PBL6Enrollment.mount(document.getElementById("enrollment-panel"),{api,mutate,esc,notify});
  }
  function reasonDialog(title,description) {
    return new Promise(resolve=>{
      const dialog=document.getElementById("reason-dialog"), form=document.getElementById("reason-form");
      document.getElementById("reason-title").textContent=title;document.getElementById("reason-description").textContent=description;form.reset();
      let settled=false;
      const finish=value=>{if(settled)return;settled=true;dialog.close();resolve(value);};
      form.onsubmit=e=>{e.preventDefault();finish(new FormData(form).get("reason").trim());};
      document.getElementById("reason-cancel").onclick=()=>finish(null);
      dialog.oncancel=e=>{e.preventDefault();finish(null);};dialog.showModal();
    });
  }
  async function authPage(serial) {
    const {departments}=await api("/api/departments");state.departments=departments;
    if(serial!==state.serial)return;
    const register=state.auth==="register";
    app.innerHTML=`${header(true)}<main class="auth-shell">
      <section class="auth-intro"><h1>PBL6</h1><p>Không gian theo dõi lịch làm việc và bảng công. Riêng tư cho nhân viên, rõ ràng cho người quản trị.</p></section>
      <section class="card auth-card"><div class="auth-tabs"><button id="login-tab" class="${!register?"active":""}">Đăng nhập</button><button id="register-tab" class="${register?"active":""}">Đăng ký nhân viên</button></div>
      <h2>${register?"Tạo tài khoản của bạn":"Chào mừng trở lại"}</h2>
      <form id="auth-form" data-testid="auth-form">
      ${register?`<label>Họ và tên<input name="display_name" autocomplete="name" required minlength="2" maxlength="100"></label>`:""}
      <label>Tên đăng nhập<input name="username" autocomplete="username" required minlength="${register?3:2}" maxlength="40" pattern="[A-Za-z0-9_.-]+" autofocus></label>
      <label>Mật khẩu<input name="password" type="password" autocomplete="${register?"new-password":"current-password"}" required minlength="${register?10:1}" maxlength="128"></label>
      ${register?`<label>Xác nhận mật khẩu<input name="confirm" type="password" autocomplete="new-password" required minlength="10" maxlength="128"></label><label>Phòng ban<select name="department_id" required><option value="">Chọn phòng ban</option>${departments.map(d=>`<option value="${esc(d.id)}">${esc(d.name)}</option>`).join("")}</select></label><details><summary class="help">Thông tin bổ sung (không bắt buộc)</summary><div class="form-grid section-gap"><label>Email<input type="email" name="email" maxlength="200"></label><label>Ngày sinh<input type="date" name="birth_date"></label><label>Giới tính<select name="gender"><option value="">Không cung cấp</option><option>Nam</option><option>Nữ</option><option>Khác</option></select></label></div></details>`:""}
      <div id="auth-error" class="form-error" role="alert" hidden></div><button type="submit" data-testid="login-submit">${register?"Tạo tài khoản nhân viên":"Đăng nhập"}</button></form>
      ${register?'<p class="auth-note">Mật khẩu tối thiểu 10 ký tự.</p>':""}</section></main>`;
    document.getElementById("login-tab").onclick=()=>{state.auth="login";void render();};
    document.getElementById("register-tab").onclick=()=>{state.auth="register";void render();};
    document.getElementById("auth-form").onsubmit=async e=>{
      e.preventDefault();const form=e.target,body=Object.fromEntries(new FormData(form));
      const errorBox=document.getElementById("auth-error"),submit=form.querySelector('[type="submit"]');errorBox.hidden=true;
      if(register&&body.password!==body.confirm){errorBox.textContent="Hai mật khẩu chưa trùng nhau.";errorBox.hidden=false;return;}
      delete body.confirm;submit.disabled=true;
      try{
        // A login/registration form may remain open past the anonymous session's lifetime.
        // Refresh before the single submit and never replace a login opened in another tab.
        const fresh=await api("/api/session");
        if(serial!==state.serial)return;
        if(fresh.user)throw new Error("Đã đăng nhập ở thẻ khác. Tải lại trang để tiếp tục.");
        if(typeof fresh.csrf_token!=="string"||!fresh.csrf_token)throw new Error("Chưa lấy được phiên đăng nhập. Vui lòng thử lại.");
        state.csrf=fresh.csrf_token;
        const session=await mutate(register?"/api/register":"/api/login","POST",body);
        state.user=session.user;state.csrf=session.csrf_token;state.page="dashboard";state.employee="";
        history.replaceState(null,"",state.user.role==="admin"?"/admin":"/employee");await render();
      }
      catch(error){errorBox.textContent=error.message;errorBox.hidden=false;submit.disabled=false;}
    };
  }
  function kioskPage() {
    app.innerHTML=`<main class="content" id="kiosk-panel"></main>`;
    // The unattended kiosk can outlive its anonymous web/CSRF session.
    // Refresh before an explicit action; never replay a POST after an error.
    const kioskMutate = async (url, method, body) => {
      const session = await api("/api/session");
      if (typeof session.csrf_token !== "string" || !session.csrf_token) {
        throw new Error("Chưa làm mới được phiên kiosk. Vui lòng thử lại.");
      }
      state.csrf = session.csrf_token;
      return mutate(url, method, body);
    };
    pageCleanup=window.PBL6Kiosk.mount(document.getElementById("kiosk-panel"),{api,mutate:kioskMutate,esc,notify});
  }
  async function render() {
    document.body.classList.toggle("kiosk-screen",location.pathname === "/kiosk");
    if(pageCleanup){pageCleanup();pageCleanup=null;}
    const serial=++state.serial;
    try{
      if(location.pathname==="/kiosk"){kioskPage();return;}
      if(!state.user){await authPage(serial);return;}
      shell();const view=document.getElementById("view");view.innerHTML='<div class="loading">Đang tải dữ liệu…</div>';
      const pages={dashboard,schedule:schedulePage,attendance:attendancePage,employees:employeesPage,departments:departmentsPage,enrollment:enrollmentPage};
      await (pages[state.page]||dashboard)(view,serial);
    }catch(error){if(serial!==state.serial)return;const view=document.getElementById("view")||app;view.innerHTML=`<section class="card"><h2>Chưa tải được dữ liệu</h2><p class="form-error">${esc(error.message)}</p><button id="retry">Thử lại</button></section>`;document.getElementById("retry").onclick=()=>void render();}
  }
  async function boot() {
    // Kiosk setup retries transient failures and obtains its own CSRF token before each action.
    if(location.pathname==="/kiosk"){await render();return;}
    document.body.classList.toggle("kiosk-screen",location.pathname === "/kiosk");
    try{const session=await api("/api/session");state.user=session.user;state.csrf=session.csrf_token;await render();}
    catch(error){app.innerHTML=`${location.pathname==="/kiosk"?"":header()}<main class="content"><section class="card"><h1>Chưa kết nối được hệ thống</h1><p class="form-error">${esc(error.message)}</p><button id="reload">Tải lại</button></section></main>`;document.getElementById("reload").onclick=()=>location.reload();}
  }
  void boot();
})();
