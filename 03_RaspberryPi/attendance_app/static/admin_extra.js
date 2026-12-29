(() => {
  "use strict";
  // Additive admin panels. The caller retains the original pages and owns navigation.
  const tz = "Asia/Ho_Chi_Minh";
  const safe = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const query = value => new URLSearchParams(Object.entries(value).filter(([,v]) => v !== "" && v != null)).toString();
  const number = value => Number.isFinite(Number(value)) ? Number(value) : 0;
  const credit = value => number(value).toLocaleString("vi-VN", {maximumFractionDigits:1});
  const dayText = value => /^\d{4}-\d{2}-\d{2}$/.test(value || "") ? value.split("-").reverse().join("/") : "—";
  function nowDay() {
    const parts = new Intl.DateTimeFormat("en-CA",{timeZone:tz,year:"numeric",month:"2-digit",day:"2-digit"}).formatToParts(new Date());
    const p = key => parts.find(part => part.type === key).value;
    return `${p("year")}-${p("month")}-${p("day")}`;
  }
  function stamp(value) {
    const d = new Date(value);
    return value && Number.isFinite(d.getTime()) ? d.toLocaleString("vi-VN",{timeZone:tz,day:"2-digit",month:"2-digit",year:"numeric",hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false}) : "—";
  }
  function duration(value) {
    const s = Math.max(0,Math.floor(number(value)));
    return `${Math.floor(s/3600)} giờ ${Math.floor(s%3600/60)} phút ${s%60} giây`;
  }
  function monthLabel(value) { const [y,m] = value.split("-"); return `Tháng ${Number(m)} / ${y}`; }
  function shiftMonth(value, delta) {
    const [y,m] = value.split("-").map(Number);
    const d = new Date(Date.UTC(y,m-1+delta,1));
    return `${d.getUTCFullYear()}-${String(d.getUTCMonth()+1).padStart(2,"0")}`;
  }
  function empty(text) { return `<div class="empty">${safe(text)}</div>`; }
  function apiError(error) { return error?.message || "Không tải được dữ liệu. Vui lòng thử lại."; }
  function photo(row, kind) {
    // Only same-origin protected API images; never treat a profile/avatar as attendance evidence.
    const path = row.evidence_url;
    if (typeof path !== "string" || !path.startsWith("/api/") || path.includes("\\")) return '<span class="ax-photo-missing">Không có ảnh<br>bằng chứng</span>';
    return `<a href="${safe(path)}" target="_blank" rel="noopener" class="ax-photo-link" aria-label="Xem ảnh ${kind} của ${safe(row.display_name)}"><img class="ax-photo" src="${safe(path)}" loading="lazy" alt="Ảnh ${kind} của ${safe(row.display_name)}"></a>`;
  }
  function bindPhotos(container) {
    container.querySelectorAll(".ax-photo").forEach(img => img.addEventListener("error", () => {
      const note = document.createElement("span");
      note.className = "ax-photo-missing"; note.textContent = "Ảnh không còn khả dụng";
      img.parentElement.replaceWith(note);
    }, {once:true}));
  }

  function mountDashboard(container, ctx) {
    let disposed = false, busy = false, current = "working", data = null, fetchedAt = 0, request = null, failed = false;
    const modes = [["working","Đang làm việc"],["checked_out","Đã Check-OUT"],["not_checked_in","Chưa Check-IN"]];
    container.classList.add("ax-panel");
    container.innerHTML = `<section class="card section-gap"><div class="card-title"><div><h2>Chi tiết nhân viên ngày ${safe(dayText(ctx.day))}</h2></div><button class="secondary small-button" data-ax-refresh>Làm mới</button></div><div class="ax-tabs" role="group" aria-label="Chọn bảng trạng thái nhân viên">${modes.map(([key,label])=>`<button type="button" data-ax-mode="${key}" aria-pressed="${key===current}" class="${key===current?"active":""}">${label}<span class="ax-count">—</span></button>`).join("")}</div><p class="help ax-sync" role="status" aria-live="polite">Đang lấy dữ liệu từ server…</p><div data-ax-body></div></section>`;
    const sync = container.querySelector(".ax-sync"), body = container.querySelector("[data-ax-body]"), refresh = container.querySelector("[data-ax-refresh]");
    function ageSeconds() { return fetchedAt ? Math.max(0,(performance.now()-fetchedAt)/1000) : 0; }
    function fresh() { return !failed && fetchedAt && ageSeconds() <= 15 && !document.hidden; }
    function updateClocks() {
      if (!data || disposed) return;
      const extrapolate = fresh() && data.day === String(data.server_now || "").slice(0,10);
      body.querySelectorAll("[data-ax-elapsed]").forEach(el => {
        el.textContent = duration(number(el.dataset.axElapsed) + (extrapolate ? ageSeconds() : 0));
      });
      if (!failed && ageSeconds() > 15) { sync.textContent = `Dữ liệu lần cuối: ${stamp(data.server_now)}. Chưa có cập nhật mới; đồng hồ tạm dừng.`; sync.classList.add("ax-stale"); sync.hidden = false; }
    }
    function draw() {
      if (!data || disposed) return;
      const rows = Array.isArray(data[current]) ? data[current] : [];
      container.querySelectorAll("[data-ax-mode]").forEach(button => {
        const selected = button.dataset.axMode === current;
        button.classList.toggle("active",selected); button.setAttribute("aria-pressed",String(selected));
        button.querySelector(".ax-count").textContent = (data[button.dataset.axMode] || []).length;
      });
      if (!rows.length) { body.replaceChildren(); return; }
      if (current === "not_checked_in") {
        body.innerHTML = `<div class="table-wrap"><table class="ax-live-table"><caption class="ax-sr-only">Nhân viên chưa Check-IN</caption><thead><tr><th>STT</th><th>Tên nhân viên</th><th>Tên đăng nhập</th><th>Email</th><th>Phòng ban</th></tr></thead><tbody>${rows.map((row,i)=>`<tr><td>${i+1}</td><td><strong>${safe(row.display_name)}</strong></td><td>${safe(row.username)}</td><td class="account-contact">${safe(row.email)}</td><td>${safe(row.department_name || "—")}</td></tr>`).join("")}</tbody></table></div>`;
      } else {
        const out = current === "checked_out";
        body.innerHTML = `<div class="table-wrap"><table class="ax-live-table"><caption class="ax-sr-only">${out?"Các lượt đã Check-OUT":"Nhân viên đang làm việc"}</caption><thead><tr><th>STT</th><th class="attendance-direction">Ảnh ${out?"Check-OUT":"Check-IN"}</th><th>Tên nhân viên</th><th>Phòng ban</th><th class="attendance-direction">Thời gian Check-IN</th>${out?'<th class="attendance-direction">Thời gian Check-OUT</th>':""}<th>Thời gian làm việc</th></tr></thead><tbody>${rows.map((row,i)=>`<tr><td>${i+1}</td><td>${photo(row,out?"Check-OUT":"Check-IN")}</td><td><strong>${safe(row.display_name)}</strong><small>${safe(row.username || "")}</small></td><td>${safe(row.department_name || "—")}</td><td class="ax-stamp">${safe(stamp(row.in_at))}</td>${out?`<td class="ax-stamp">${safe(stamp(row.out_at))}</td>`:""}<td class="ax-elapsed" ${out?"":`data-ax-elapsed="${number(row.elapsed_seconds)}"`}>${duration(row.elapsed_seconds)}</td></tr>`).join("")}</tbody></table></div>`;
        bindPhotos(body); updateClocks();
      }
    }
    async function load() {
      if (disposed || busy || document.hidden) return;
      busy = true; refresh.disabled = true; request = new AbortController();
      try {
        const next = await ctx.api(`/api/admin/dashboard-details?${query({day:ctx.day})}`,{signal:request.signal});
        if (disposed) return;
        data = next; fetchedAt = performance.now(); failed = false;
        sync.classList.remove("ax-stale"); sync.textContent = ""; sync.hidden = true;
        draw();
      } catch(error) {
        if (disposed) return;
        failed = true; sync.classList.add("ax-stale"); sync.hidden = false;
        sync.textContent = `${apiError(error)}${data?` Đang giữ dữ liệu lúc ${stamp(data.server_now)}; đồng hồ tạm dừng.`:" Chưa có dữ liệu để hiển thị."}`;
        updateClocks();
      } finally { busy = false; if (!disposed) refresh.disabled = false; }
    }
    container.querySelectorAll("[data-ax-mode]").forEach(button => button.addEventListener("click",()=>{ current=button.dataset.axMode; draw(); }));
    refresh.addEventListener("click",load);
    const onVisible = () => { if (!document.hidden) void load(); else updateClocks(); };
    document.addEventListener("visibilitychange",onVisible);
    const poll = setInterval(load,5000), ticker = setInterval(updateClocks,1000);
    void load();
    return () => { disposed=true; clearInterval(poll); clearInterval(ticker); request?.abort(); document.removeEventListener("visibilitychange",onVisible); };
  }

  function mountSchedule(container,ctx) {
    let disposed=false, serial=0, request=null, month=String(ctx.day || nowDay()).slice(0,7);
    container.classList.add("ax-panel");
    container.innerHTML = `<section class="card section-gap"><div class="card-title ax-calendar-heading"><div><h2>Lịch làm việc chi tiết</h2></div><div class="ax-month-nav"><button type="button" class="secondary small-button" data-ax-prev aria-label="Xem tháng trước">←</button><strong data-ax-month></strong><button type="button" class="secondary small-button" data-ax-next aria-label="Xem tháng sau">→</button></div></div><div data-ax-calendar aria-busy="true"></div><p class="help ax-sync" role="status"></p><div class="ax-legend"><span><i class="ax-dot work"></i>Ngày làm việc</span><span><i class="ax-dot holiday"></i>Ngày nghỉ</span><span><i class="ax-dot unknown"></i>Chưa cấu hình</span></div></section>`;
    const head=container.querySelector("[data-ax-month]"),body=container.querySelector("[data-ax-calendar]"),status=container.querySelector(".ax-sync");
    function draw(data) {
      const [year,m]=month.split("-").map(Number), offset=(new Date(Date.UTC(year,m-1,1)).getUTCDay()+6)%7;
      const count=new Date(Date.UTC(year,m,0)).getUTCDate(), byDay=new Map((data.days||[]).map(d=>[d.day,d]));
      const cells=Array.from({length:count},(_,i)=>{
        const day=`${month}-${String(i+1).padStart(2,"0")}`, item=byDay.get(day), kind=!item?.configured?"unknown":item.holiday?"holiday":"work";
        const lines=kind==="unknown"?'<span class="ax-cal-note">Chưa cấu hình</span>':kind==="holiday"?'<span class="ax-cal-note">Ngày nghỉ</span>':(item.shifts||[]).map(s=>`<span class="ax-shift-name">${safe(s.name)}</span><span class="ax-shift-time">${safe(String(s.work_start).slice(0,5))} – ${safe(String(s.work_end).slice(0,5))}</span>`).join("")||'<span class="ax-cal-note">Chưa có buổi làm</span>';
        return `<button type="button" class="ax-cal-day ${kind} ${day===ctx.day?"selected":""} ${day===nowDay()?"today":""}" data-ax-day="${day}" aria-label="${dayText(day)}: ${kind==="holiday"?"Ngày nghỉ":kind==="unknown"?"Chưa cấu hình":"Ngày làm việc"}" ${day===ctx.day?'aria-current="date"':""}><span class="ax-day-number">${i+1}</span><span class="ax-cal-content">${lines}</span></button>`;
      });
      const trailing=(7-(offset+count)%7)%7;
      body.innerHTML = `<div class="ax-calendar-scroll"><div class="ax-calendar-week">${["Thứ 2","Thứ 3","Thứ 4","Thứ 5","Thứ 6","Thứ 7","CN"].map(d=>`<span>${d}</span>`).join("")}</div><div class="ax-calendar-grid">${'<div class="ax-cal-pad" aria-hidden="true"></div>'.repeat(offset)}${cells.join("")}${'<div class="ax-cal-pad" aria-hidden="true"></div>'.repeat(trailing)}</div></div>`;
      body.querySelectorAll("[data-ax-day]").forEach(button=>button.addEventListener("click",()=>ctx.onSelectDay?.(button.dataset.axDay)));
    }
    async function load() {
      request?.abort(); request=new AbortController(); const ticket=++serial;
      head.textContent=monthLabel(month); status.textContent="Đang tải lịch tháng…"; status.classList.remove("ax-stale"); body.setAttribute("aria-busy","true");
      body.innerHTML=empty("Đang tải lịch tháng…");
      try { const data=await ctx.api(`/api/admin/schedule-month?${query({month})}`,{signal:request.signal}); if(disposed||ticket!==serial)return; draw(data); status.textContent=`Lịch ${monthLabel(month).toLowerCase()} · Múi giờ UTC+7`; }
      catch(error) { if(disposed||ticket!==serial)return; body.innerHTML=empty("Chưa tải được lịch tháng."); status.textContent=apiError(error); status.classList.add("ax-stale"); }
      finally { if(!disposed&&ticket===serial)body.setAttribute("aria-busy","false"); }
    }
    container.querySelector("[data-ax-prev]").onclick=()=>{if(month>"1900-01"){month=shiftMonth(month,-1);void load();}};
    container.querySelector("[data-ax-next]").onclick=()=>{if(month<"9999-12"){month=shiftMonth(month,1);void load();}};
    void load(); return ()=>{disposed=true;++serial;request?.abort();};
  }

  function mountMonth(container,ctx) {
    let disposed=false; const request=new AbortController();
    const month=ctx.month || String(ctx.day || nowDay()).slice(0,7);
    container.classList.add("ax-panel");
    container.innerHTML=`<section class="card section-gap"><div class="card-title"><h2>Bảng công đầy đủ · ${safe(monthLabel(month))}</h2></div><div data-ax-matrix aria-busy="true">${empty("Đang lấy bảng công tháng…")}</div><p class="help ax-sync" role="status"></p></section>`;
    const body=container.querySelector("[data-ax-matrix]"),status=container.querySelector(".ax-sync");
    void (async()=>{
      try {
        const data=await ctx.api(`/api/admin/month-matrix?${query({month,employee_id:ctx.employee})}`,{signal:request.signal});
        if(disposed)return;
        const rows=(data.rows || []).filter(row=>row.active!==false && row.active!==0);
        if(!rows.length){body.innerHTML=empty("Chưa có nhân viên phù hợp bộ lọc.");return;}
        const days=data.days || [];
        body.innerHTML=`<div class="table-wrap ax-matrix-wrap" tabindex="0" role="region" aria-label="Bảng công đầy đủ các ngày trong tháng; có thể cuộn ngang"><table class="ax-matrix"><caption class="ax-sr-only">Bảng công ${safe(monthLabel(month))}</caption><thead><tr><th class="ax-sticky-number" rowspan="2">STT</th><th class="ax-sticky-name" rowspan="2">Nhân viên</th>${days.map(day=>{const d=new Date(`${day}T00:00:00+07:00`);return `<th scope="col" title="${safe(dayText(day))}">${safe(new Intl.DateTimeFormat("vi-VN",{timeZone:tz,weekday:"short"}).format(d))}<br>${Number(day.slice(-2))}</th>`;}).join("")}<th rowspan="2">Tổng công*</th><th rowspan="2">Đi muộn</th></tr><tr>${days.map(()=>'<th class="ax-matrix-unit">Công</th>').join("")}</tr></thead><tbody>${rows.map((row,i)=>{
          const byDay=new Map((row.days||[]).map(item=>[item.day,item]));
          return `<tr><td class="ax-sticky-number">${i+1}</td><th scope="row" class="ax-sticky-name"><strong>${safe(row.display_name)}</strong><small>${safe(row.username || "")}</small></th>${days.map(day=>{
            const item=byDay.get(day);
            if(!item)return '<td class="ax-no-data" title="Không có dữ liệu">—</td>';
            if(item.future)return '<td class="ax-future" title="Ngày tương lai">--</td>';
            const provisional=!item.finalized;
            const details=`${dayText(day)} · ${credit(item.credit)} công${provisional?" (tạm tính)":""} · Thời gian hợp lệ: ${duration(item.seconds)} · Đi muộn: ${duration(item.late_seconds)}${item.holiday?" · Ngày nghỉ":""}${number(item.missing_count)?` · ${number(item.missing_count)} lượt thiếu Check-OUT`:""}`;
            return `<td class="${item.holiday?"ax-holiday-cell ":""}${provisional?"ax-provisional ":""}${number(item.missing_count)?"ax-missing-cell":""}" title="${safe(details)}">${credit(item.credit)}${provisional?"*":""}${number(item.missing_count)?'<span class="ax-cell-warning" aria-label="Có lượt thiếu Check-OUT">!</span>':""}</td>`;
          }).join("")}<td class="ax-total"><strong>${credit(number(row.total_finalized)+number(row.today_provisional))}</strong><small>Đã chốt: ${credit(row.total_finalized)}</small><small>Tạm: ${credit(row.today_provisional)}</small></td><td class="ax-late">${duration(row.total_late_seconds)}</td></tr>`;
        }).join("")}</tbody></table></div>`;
        status.textContent="";
      } catch(error){if(!disposed){body.innerHTML=empty("Chưa tải được bảng công tháng.");status.textContent=apiError(error);status.classList.add("ax-stale");}}
      finally{if(!disposed)body.setAttribute("aria-busy","false");}
    })();
    return ()=>{disposed=true;request.abort();};
  }

  function mountEmployeeDeletion(reminder,ctx) {
    let disposed=false, dialog=null, closePreview=null, pending=[];
    const request=new AbortController();
    function showReminder() {
      reminder.hidden=pending.length===0;
      reminder.textContent=`Xem công trước khi xóa (${pending.length})`;
      reminder.onclick=()=>open(pending[0]);
    }
    async function loadPending() {
      reminder.disabled=true;
      try {
        const result=await ctx.api("/api/admin/pending-deletions",{signal:request.signal,cache:"no-store"});
        if(disposed)return;
        pending=result.items.map(item=>item.id);
        showReminder();
        if(pending.length && !document.querySelector("dialog[open]"))open(pending[0]);
      } catch(error) {
        if(disposed)return;
        ctx.notify(apiError(error),true);
        reminder.textContent="Thử tải lại thông tin công chờ xóa";
        reminder.hidden=false;
        reminder.onclick=loadPending;
      } finally {if(!disposed)reminder.disabled=false;}
    }
    function open(id) {
      if(!id || disposed || dialog)return;
      const url=`/api/admin/employees/${encodeURIComponent(id)}`;
      const prior=document.activeElement, modal=document.createElement("dialog");
      const previewRequest=new AbortController();
      let preview=null, deleting=false, unavailable=false;
      modal.className="ax-delete-dialog";
      modal.setAttribute("aria-labelledby","deletion-title");
      modal.innerHTML=`<h2 id="deletion-title">Xóa nhân viên</h2>
        <section data-snapshot aria-busy="true"></section>
        <p class="help" data-status role="status"></p>
        <div class="actions"><button type="button" class="secondary" data-later autofocus>Hủy</button>
        <button type="button" class="secondary" data-retry hidden>Tải lại thông tin</button>
        <button type="button" class="danger" data-delete hidden></button></div>`;
      const snapshot=modal.querySelector("[data-snapshot]"),status=modal.querySelector("[data-status]");
      const confirm=modal.querySelector("[data-delete]"),cancel=modal.querySelector("[data-later]"),retry=modal.querySelector("[data-retry]");
      const current=()=>!disposed && dialog===modal;
      if(pending.includes(id))cancel.textContent="Xem sau";
      function finish() {
        if(dialog!==modal)return;
        dialog=null;
        closePreview=null;
        previewRequest.abort();
        modal.close();
        modal.remove();
        if(prior?.isConnected)prior.focus();
      }
      function dismiss() {
        if(deleting || !current())return;
        if(pending.includes(id)) {
          pending=pending.filter(item=>item!==id);
          if(!unavailable)pending.push(id);
          showReminder();
        }
        finish();
        if(unavailable)void ctx.refresh();
      }
      function draw(data) {
        const employee=data.employee, paid=data.total_credits>0;
        snapshot.innerHTML=`<div class="ax-delete-person"><strong>${safe(employee.display_name)}</strong>
          <span>${safe(employee.username)}${employee.department_name?` · ${safe(employee.department_name)}`:""}</span></div>
          <div class="ax-delete-total"><span>Tổng số công</span><strong>${credit(data.total_credits)} công</strong></div>
          ${paid?`<ul class="ax-delete-months">${data.months.map(row=>`<li>${safe(monthLabel(row.month))}</li>`).join("")}</ul>`:""}
          ${paid?'<p class="help">Hãy chụp lại thông tin công cần lưu.</p>':""}`;
        confirm.textContent=paid?"Đã lưu thông tin, xóa nhân viên":"Xóa nhân viên";
        confirm.hidden=false;
        confirm.disabled=false;
      }
      async function loadPreview(message="") {
        preview=null;
        snapshot.replaceChildren();
        snapshot.setAttribute("aria-busy","true");
        confirm.hidden=true;
        retry.hidden=true;
        status.textContent="Đang tải thông tin công…";
        try {
          const data=await ctx.api(`${url}/deletion-preview`,{signal:previewRequest.signal,cache:"no-store"});
          if(!current())return;
          if(data.employee?.id!==id || !data.review_token || !Number.isFinite(data.total_credits) ||
             !Array.isArray(data.months) || (data.total_credits>0 && (!data.months.length ||
             !Number.isFinite(data.finalized_credit) || !Number.isFinite(data.provisional_credit)))) {
            throw new Error("Thông tin công chưa đầy đủ. Vui lòng tải lại.");
          }
          draw(data);
          preview=data;
          status.textContent=message;
        } catch(error) {
          if(!current())return;
          unavailable=error.status===404;
          retry.hidden=unavailable;
          status.textContent=apiError(error);
        } finally {if(current())snapshot.setAttribute("aria-busy","false");}
      }
      confirm.onclick=async event=>{
        if(!preview || deleting || event.detail>1 || !current())return;
        deleting=true;
        cancel.disabled=true;
        confirm.disabled=true;
        try {
          await ctx.mutate(`${url}?${query({review_token:preview.review_token})}`,"DELETE");
          if(!current())return;
          finish();
          ctx.notify("Đã xóa nhân viên và dữ liệu chấm công.");
          await ctx.refresh();
        } catch(error) {
          if(!current())return;
          if(error.status===409) {
            await loadPreview("Thông tin vừa thay đổi. Hãy kiểm tra lại trước khi xác nhận.");
          } else {
            // A lost response can mean the deletion succeeded; fetch the current state before retrying.
            await loadPreview(`${apiError(error)} Hãy kiểm tra lại trước khi xác nhận.`);
          }
        } finally {
          deleting=false;
          if(current()){cancel.disabled=false;cancel.focus();}
        }
      };
      retry.onclick=()=>void loadPreview();
      cancel.onclick=dismiss;
      modal.addEventListener("cancel",event=>{event.preventDefault();dismiss();});
      document.body.append(modal);
      dialog=modal;
      closePreview=finish;
      modal.showModal();
      void loadPreview();
    }
    void loadPending();
    return {open,dispose(){
      disposed=true;
      request.abort();
      closePreview?.();
    }};
  }

  function editEmployee(person,ctx) {
    const previous=document.activeElement,dialog=document.createElement("dialog");
    let busy=false,closed=false;
    dialog.className="ax-edit-dialog";dialog.setAttribute("aria-labelledby","ax-edit-title");
    const departments=ctx.departments || [], genders=["","Nam","Nữ","Khác"];
    if(person.gender&&!genders.includes(person.gender))genders.push(person.gender);
    const knownDepartment=departments.some(d=>d.id===person.department_id);
    dialog.innerHTML=`<form><div class="card-title"><div><span class="eyebrow">QUẢN LÝ NHÂN VIÊN</span><h2 id="ax-edit-title">Sửa thông tin nhân viên</h2></div><button type="button" class="secondary small-button" data-ax-close aria-label="Đóng bảng sửa">✕</button></div><div class="form-grid"><label>Họ và tên<input name="display_name" required maxlength="120" value="${safe(person.display_name)}" autocomplete="off"></label><label>Tên đăng nhập<input name="username" required minlength="2" maxlength="40" pattern="[A-Za-z0-9_.\\-]+" value="${safe(person.username)}" autocomplete="off"><small class="help">2–40 ký tự: chữ không dấu, số, dấu . _ -</small></label><label>Email<input name="email" type="email" maxlength="200" value="${safe(person.email || "")}" autocomplete="off"></label><label>Giới tính<select name="gender">${genders.map(g=>`<option value="${safe(g)}" ${g===(person.gender || "")?"selected":""}>${safe(g || "Không cung cấp")}</option>`).join("")}</select></label><label class="full">Phòng ban<select name="department_id"><option value="">Chưa phân phòng ban</option>${!knownDepartment&&person.department_id?`<option value="${safe(person.department_id)}" selected>${safe(person.department_name || "Phòng ban hiện tại")}</option>`:""}${departments.map(d=>`<option value="${safe(d.id)}" ${d.id===person.department_id?"selected":""}>${safe(d.name)}</option>`).join("")}</select></label></div><fieldset class="ax-password-fields"><legend>Đặt mật khẩu mới · không bắt buộc</legend><div class="form-grid"><label>Mật khẩu mới<input name="password" type="password" minlength="10" maxlength="128" autocomplete="new-password"></label><label>Nhập lại mật khẩu mới<input name="confirm" type="password" minlength="10" maxlength="128" autocomplete="new-password"></label></div></fieldset><div class="form-error" role="alert" data-ax-error hidden></div><div class="actions"><button type="button" class="secondary" data-ax-cancel>Hủy</button><button type="submit" data-ax-save>Lưu thay đổi</button></div></form>`;
    const form=dialog.querySelector("form"),errorBox=dialog.querySelector("[data-ax-error]");
    form.elements.namedItem("display_name").minLength=2;
    form.elements.namedItem("display_name").maxLength=100;
    form.elements.namedItem("department_id").required=true;
    form.elements.namedItem("department_id").options[0].textContent="Chọn phòng ban đang hoạt động";
    const password=form.elements.namedItem("password"),confirmation=form.elements.namedItem("confirm");
    function dispose(){if(closed)return;closed=true;password.value="";confirmation.value="";dialog.remove();if(previous?.isConnected)previous.focus();}
    function close(){if(!busy){dialog.close();dispose();}}
    dialog.querySelector("[data-ax-close]").onclick=close;dialog.querySelector("[data-ax-cancel]").onclick=close;
    dialog.addEventListener("cancel",event=>{if(busy)event.preventDefault();});dialog.addEventListener("close",dispose);
    form.onsubmit=async event=>{
      event.preventDefault();if(busy)return;errorBox.hidden=true;
      if(password.value!==confirmation.value){errorBox.textContent="Hai mật khẩu mới chưa trùng nhau.";errorBox.hidden=false;confirmation.focus();return;}
      if(!form.reportValidity())return;
      const values=new FormData(form),payload={display_name:String(values.get("display_name") || "").trim(),username:String(values.get("username") || "").trim(),email:String(values.get("email") || "").trim(),gender:String(values.get("gender") || ""),department_id:values.get("department_id") || null,password:password.value || null};
      busy=true;form.querySelectorAll("button").forEach(button=>button.disabled=true);
      try {
        await ctx.mutate(`/api/admin/employees/${encodeURIComponent(person.id || person.employee_id)}`,"PATCH",payload);
        if(closed)return;
        password.value="";confirmation.value="";busy=false;dialog.close();dispose();
        ctx.notify?.("Đã lưu thông tin nhân viên và ghi nhật ký thay đổi.");
        await ctx.refresh?.();
      } catch(error){
        if(closed)return;
        // Retain profile edits for retry, but never retain a submitted new secret in the form.
        password.value="";confirmation.value="";errorBox.textContent=`${apiError(error)} Nếu muốn đổi mật khẩu, hãy nhập lại hai ô mật khẩu mới.`;errorBox.hidden=false;
      } finally{busy=false;if(!closed)form.querySelectorAll("button").forEach(button=>button.disabled=false);}
    };
    document.body.appendChild(dialog);dialog.showModal();form.elements.namedItem("display_name").focus();
    // Navigation can dispose even during an in-flight save; never refresh a newer page.
    return ()=>{if(!closed){dialog.close();dispose();}};
  }
  window.PBL6AdminExtras=Object.freeze({mountDashboard,mountSchedule,mountMonth,editEmployee,mountEmployeeDeletion});
})();
