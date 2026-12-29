(() => {
  "use strict";
  const safe = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const number = value => Number.isFinite(Number(value)) ? Number(value) : 0;
  const stamp = value => {
    const d = new Date(value);
    return value && Number.isFinite(d.getTime()) ? d.toLocaleString("vi-VN", {timeZone:"Asia/Ho_Chi_Minh",hour12:false,day:"2-digit",month:"2-digit",year:"numeric",hour:"2-digit",minute:"2-digit",second:"2-digit"}) : "—";
  };
  const score = value => Number.isFinite(value) ? value.toString() : "—";
  const warning = row => row.level === "repeated" ? "Giả mạo" : "Thiếu thông tin";
  const imagePath = (row,image) => `/api/admin/spoof-alerts/${encodeURIComponent(row.session_id)}/images/${encodeURIComponent(image.image_id)}`;
  function trackDetails(row) {
    return (row.tracks || []).map(track => {
      const details=[];
      if(track.conflict)details.push("Chưa giải quyết được xung đột cùng danh tính");
      if(number(track.low_count)>0){
        details.push(track.repeated ? "Giả mạo" : "Chưa đủ bằng chứng xác định thật giả");
        details.push(`${number(track.low_count)} khung hình có điểm PAD thấp`);
        if(Number.isFinite(track.min_pad))details.push(`Thấp nhất ${score(track.min_pad)}`);
      }
      return `<li><strong>Track ${safe(track.track_id)}</strong> · ${safe(track.display_name || "Chưa rõ danh tính")}<small>${safe(details.join(" · "))}</small></li>`;
    }).join("");
  }

  function sessionRows(row,index) {
    // Each employee's time stays aligned with their name, even when names wrap.
    // Review state and evidence belong to the session as a whole.
    const events=row.committed_events?.length ? row.committed_events : [null];
    const shared=`
      <td rowspan="${events.length}"><span class="badge ${row.level==="repeated"?"sa-repeated":"warn"}">${safe(warning(row))}</span></td>
      <td rowspan="${events.length}"><span class="badge ${row.reviewed?"good":"warn"}">${row.reviewed?"Đã xem":"Chưa xem"}</span>${row.reviewed_at?`<small>${safe(row.reviewed_by_name||"Admin")} · ${safe(stamp(row.reviewed_at))}</small>`:""}${row.note?`<p class="sa-note">${safe(row.note)}</p>`:""}</td>
      <td rowspan="${events.length}"><button type="button" class="secondary small-button" data-sa-review="${index}">${row.reviewed?"Sửa ghi chú":"Xem / ghi chú"}</button></td>
      <td rowspan="${events.length}"><div class="sa-images">${(row.images||[]).map((image,i)=>image.available?`<button type="button" class="sa-image-button secondary" data-sa-image="${index}:${i}" aria-label="Xem ảnh minh chứng track ${safe(image.track_id)}"><img loading="lazy" src="${safe(imagePath(row,image))}" alt="Track ${safe(image.track_id)}"><span>Track ${safe(image.track_id)}</span></button>`:`<span class="sa-image-expired">Track ${safe(image.track_id)}<small>Ảnh hết hạn / không còn</small></span>`).join("")||'<span class="help">Không có ảnh minh chứng</span>'}</div></td>`;
    return events.map((event,i)=>{
      const action=event?.action==="IN"?"Check-IN":event?.action==="OUT"?"Check-OUT":"—";
      const employee=event ? `<div class="sa-committed"><strong>${safe(event.display_name)}</strong> <small>${action}</small></div>` : "—";
      const time=event ? event.occurred_at : row.first_seen;
      return `<tr><td class="sa-stamp">${safe(stamp(time))}</td><td>${employee}</td>${i===0?shared:""}</tr>`;
    }).join("");
  }

  function mountDashboard(container,ctx) {
    let disposed=false,busy=false,offset=0,data=null,request=null,dialog=null;
    const limit=20;
    container.classList.add("sa-panel");
    container.innerHTML=`<section class="card section-gap"><div class="card-title"><div><h2>Cảnh báo cần xem lại</h2></div><button type="button" class="secondary small-button" data-sa-refresh>Làm mới</button></div><div class="sa-pending" role="alert" data-sa-pending hidden></div><p class="help sa-sync" role="status" aria-live="polite">Đang tải cảnh báo…</p><div data-sa-body></div><div class="sa-pagination"><span data-sa-count></span><div><button type="button" class="secondary small-button" data-sa-prev disabled>← Trước</button><button type="button" class="secondary small-button" data-sa-next disabled>Sau →</button></div></div></section>`;
    const body=container.querySelector("[data-sa-body]"),sync=container.querySelector(".sa-sync"),pending=container.querySelector("[data-sa-pending]"),refresh=container.querySelector("[data-sa-refresh]"),prev=container.querySelector("[data-sa-prev]"),next=container.querySelector("[data-sa-next]"),count=container.querySelector("[data-sa-count]");
    function closeDialog() {
      if (!dialog) return;
      const current=dialog;dialog=null;current.close();current.remove();
    }
    function openDialog(title,content) {
      closeDialog();
      const prior=document.activeElement,modal=document.createElement("dialog");
      modal.className="sa-dialog";modal.setAttribute("aria-labelledby","sa-dialog-title");
      modal.innerHTML=`<div class="card-title"><h2 id="sa-dialog-title">${safe(title)}</h2><button type="button" class="secondary small-button" data-sa-close aria-label="Đóng">✕</button></div>${content}`;
      let closed=false;
      const dispose=()=>{if(closed)return;closed=true;if(dialog===modal)dialog=null;modal.remove();if(prior?.isConnected)prior.focus();if(!disposed)void load();};
      modal.querySelector("[data-sa-close]").onclick=()=>modal.close();
      modal.addEventListener("close",dispose);
      document.body.append(modal);dialog=modal;modal.showModal();
      return modal;
    }
    function openImage(row,image) {
      const pad=Number.isFinite(image.pad_score) ? ` · PAD ${score(image.pad_score)}` : "";
      const modal=openDialog("Ảnh minh chứng",`<p class="help">Track ${safe(image.track_id)} · ${safe(stamp(image.captured_at))}${pad}</p><img class="sa-full-image" src="${safe(imagePath(row,image))}" alt="Ảnh minh chứng của track ${safe(image.track_id)}"><p class="sa-image-status help" role="status">Đang tải ảnh…</p><p class="help">Cảnh báo chỉ áp dụng cho khuôn mặt được đánh dấu trong ảnh. Lượt chấm công đã ghi có thể thuộc về người khác.</p>`);
      const img=modal.querySelector("img"),status=modal.querySelector(".sa-image-status");
      img.addEventListener("load",()=>{status.textContent="";});
      img.addEventListener("error",()=>{img.hidden=true;status.textContent="Ảnh đã hết hạn, không còn khả dụng hoặc bạn không còn quyền truy cập.";});
    }
    function openReview(row) {
      const modal=openDialog("Xem cảnh báo và ghi chú",`<p><span class="badge ${row.level==="repeated"?"sa-repeated":"warn"}">${safe(warning(row))}</span></p><ul class="sa-track-list">${trackDetails(row)}</ul><form data-sa-form><label class="check"><input type="checkbox" name="reviewed" ${row.reviewed?"checked":""}>Đã xem cảnh báo</label><label>Ghi chú của admin<textarea name="note" maxlength="2000" rows="4" placeholder="Ghi nhận kết quả kiểm tra hoặc lý do cần theo dõi…">${safe(row.note || "")}</textarea></label><p class="form-error" data-sa-error role="alert" hidden></p><div class="actions"><button type="button" class="secondary" data-sa-cancel>Hủy</button><button type="submit" data-sa-save>Lưu trạng thái / ghi chú</button></div></form>`);
      const form=modal.querySelector("form"),error=modal.querySelector("[data-sa-error]");
      let saving=false;
      modal.querySelector("[data-sa-cancel]").onclick=()=>{if(!saving)modal.close();};
      modal.addEventListener("cancel",event=>{if(saving)event.preventDefault();});
      form.onsubmit=async event=>{
        event.preventDefault();if(saving||!form.reportValidity())return;
        saving=true;error.hidden=true;modal.querySelectorAll("button").forEach(button=>button.disabled=true);
        try {
          await ctx.mutate(`/api/admin/spoof-alerts/${encodeURIComponent(row.session_id)}`,"PATCH",{reviewed:form.elements.reviewed.checked,note:form.elements.note.value,revision:row.revision});
          if(disposed||!modal.isConnected)return;
          ctx.notify?.("Đã lưu trạng thái cảnh báo và ghi chú.");modal.close();
        } catch(err) {
          if(disposed||!modal.isConnected)return;
          error.textContent=err.status===409 ? "Cảnh báo đã được cập nhật ở nơi khác hoặc có bằng chứng mới. Ghi chú đang nhập vẫn được giữ tại đây; hãy sao chép nếu cần, đóng bảng rồi mở lại bản mới để lưu." : (err.message || "Chưa lưu được. Vui lòng thử lại.");
          error.hidden=false;
          if(err.status===409)form.dataset.conflict="true";
        } finally {
          saving=false;if(modal.isConnected){modal.querySelectorAll("button").forEach(button=>button.disabled=false);form.querySelector("[data-sa-save]").disabled=form.dataset.conflict==="true";}
        }
      };
    }
    function draw() {
      if(!data||disposed)return;
      const rows=data.alerts || [],total=number(data.total);
      count.textContent=total?`${offset+1}–${offset+rows.length} / ${total} phiên` : "";
      prev.disabled=offset===0;next.disabled=offset+rows.length>=total;
      pending.hidden=!data.storage_pending;
      pending.textContent=data.storage_pending?"Một số cảnh báo chưa lưu được; hệ thống đang thử lại. Công đã lưu được giữ nguyên.":"";
      body.innerHTML=`<div class="table-wrap"><table class="sa-table"><thead><tr><th>Thời điểm</th><th>Lượt đã ghi thành công</th><th>Cảnh báo</th><th>Trạng thái</th><th>Thao tác</th><th>Ảnh minh chứng</th></tr></thead><tbody>${rows.map(sessionRows).join("")}</tbody></table></div>`;
      body.querySelectorAll("[data-sa-review]").forEach(button=>button.onclick=()=>openReview(rows[Number(button.dataset.saReview)]));
      body.querySelectorAll("[data-sa-image]").forEach(button=>{
        const [r,i]=button.dataset.saImage.split(":").map(Number);button.onclick=()=>openImage(rows[r],rows[r].images[i]);
        button.querySelector("img").addEventListener("error",()=>{button.querySelector("img").hidden=true;button.querySelector("span").textContent="Ảnh không còn khả dụng";},{once:true});
      });
    }
    async function load() {
      if(disposed||busy||dialog||document.hidden)return;
      busy=true;refresh.disabled=true;request=new AbortController();
      try {
        const params=new URLSearchParams({day:ctx.day,offset:String(offset),limit:String(limit)});
        const result=await ctx.api(`/api/admin/spoof-alerts?${params}`,{signal:request.signal});
        if(disposed)return;
        data=result;offset=number(result.offset);sync.classList.remove("sa-failed");sync.textContent="";sync.hidden=true;draw();
      } catch(err) {
        if(disposed)return;
        offset=data?number(data.offset):0;sync.classList.add("sa-failed");sync.hidden=false;sync.textContent=`${err.message || "Không tải được cảnh báo."}${data?" Đang giữ dữ liệu lần tải trước.":""}`;
        if(!data)body.innerHTML='<div class="empty">Chưa tải được cảnh báo. Bấm Làm mới để thử lại.</div>';
      } finally {busy=false;if(!disposed)refresh.disabled=false;}
    }
    refresh.onclick=()=>void load();prev.onclick=()=>{if(busy)return;offset=Math.max(0,offset-limit);void load();};next.onclick=()=>{if(busy)return;offset+=limit;void load();};
    const visible=()=>{if(!document.hidden)void load();};document.addEventListener("visibilitychange",visible);
    const poll=setInterval(load,5000);void load();
    return()=>{disposed=true;clearInterval(poll);request?.abort();document.removeEventListener("visibilitychange",visible);closeDialog();};
  }
  window.PBL6AdminAlerts={mountDashboard};
})();
