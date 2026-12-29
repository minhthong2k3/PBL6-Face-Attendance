(() => {
  "use strict";
  const padAdvice="Chưa xác minh được khuôn mặt. Vui lòng thử lại ở nơi đủ sáng.";
  const reasons={
    COMMITTED:"Đã lưu dữ liệu thành công.",
    ALREADY_OPEN:"Đã có lượt Check-IN đang mở; hãy chấm Check-OUT trước.",
    NO_OPEN_PERIOD:"Chưa có lượt Check-IN hợp lệ để chấm Check-OUT.",
    SCHEDULE_NOT_CONFIGURED:"Admin chưa đặt lịch cho hôm nay.",
    OUTSIDE_IN_WINDOW:"Ngoài cửa sổ Check-IN của lịch công ty.",
    OUTSIDE_OUT_WINDOW:"Ngoài cửa sổ Check-OUT của lịch công ty.",
    HOLIDAY:"Hôm nay là ngày nghỉ chung.",
    PERIOD_EXPIRED:"Lượt thiếu Check-OUT đã hết hạn và không được tính công.",
    OUT_WINDOW_EXPIRED:"Đã qua hạn Check-OUT; lượt thiếu Check-OUT tự đóng và không được tính công.",
    DAY_BOUNDARY:"Lượt ngày trước đã tự đóng thiếu Check-OUT; không tạo giờ Check-OUT bù.",
    GALLERY_REVOKED:"Dữ liệu khuôn mặt đã thay đổi. Hãy thử phiên mới sau khi kiosk nạp lại.",
    SAME_ID_SPOOF_BLOCKED:padAdvice,
    SAME_ID_CONFLICT:"Hai mặt cùng danh tính chưa phân biệt đủ chắc chắn hoặc có từ ba mặt cùng mã; nhóm này chưa được ghi.",
    NO_VALID_EVIDENCE:"Hết phiên nhưng chưa đủ bằng chứng hợp lệ. Hãy thử phiên mới.",
    NOT_FINALIZED:"Chưa hoàn tất xác nhận/lưu trong phiên; không coi là đã chấm.",
    WRITER_PENDING:"Đang chờ lưu dữ liệu; chưa xác nhận thành công.",
    STABILIZING:"Đang xác nhận danh tính ổn định đủ 1,5 giây.",
    WAITING_IN_WINDOW:"Đã đủ điều kiện kiểm tra; đang chờ đến giờ Check-IN.",
    WAITING_OUT_WINDOW:"Đã đủ điều kiện kiểm tra; đang chờ đến giờ Check-OUT.",
    ALREADY_COMMITTED:"Người này đã được ghi trong phiên; không tạo thêm lượt.",
    ALL_TRACKS_COMPLETED:"Tất cả khuôn mặt đã hoàn tất; phiên kết thúc sớm.",
    TRACK_DISAPPEARED:"Mất dấu khuôn mặt; cần gom lại mẫu mới, không chuyển mẫu sang track khác.",
    WAITING_FOR_NEW_FRAME:"Đang chờ khung hình mới sau khi bắt đầu phiên.",
    STALE_OR_INVALID_FRAME_TIME:"Khung hình quá cũ hoặc thời gian không hợp lệ; cần mẫu mới.",
    INVALID_FRAME_UTC:"Thời gian khung hình không khớp phiên; chưa ghi công.",
    REPEATED_OR_OUT_OF_ORDER_FRAME:"Khung hình bị lặp hoặc sai thứ tự; không tính thêm mẫu.",
    IDENTICAL_PIXELS_NOT_NEW_EVIDENCE:"Khung hình trùng hoàn toàn; không được tính là bằng chứng mới.",
    INCOMPLETE_FRAME_BATCH:"Chưa kiểm tra đủ các khuôn mặt trong khung; chưa ghi công.",
    MISMATCHED_OBSERVATION:"Bằng chứng không thuộc cùng một khung hình; chưa ghi công.",
    CLOCK_DISCONTINUITY:"Đồng hồ hệ thống bị thay đổi; dừng phiên để kiểm tra.",
    CLOCK_REGRESSED:"Đồng hồ lùi; chưa ghi dữ liệu mới.",
    CLOCK_REGRESSION:"Đồng hồ lùi so với dữ liệu đã lưu; cần kiểm tra giờ máy chủ.",
    DAY_FINALIZED:"Ngày công đã chốt nên không thể ghi thêm lượt.",
    AMBIGUOUS_SCHEDULE:"Các cửa sổ lịch bị mơ hồ; liên hệ admin kiểm tra lịch.",
    EVENT_ID_CONFLICT:"Yêu cầu trùng mã nhưng khác nội dung; không ghi thêm.",
    ADMISSION_REVOKED:"Điều kiện ghi đã thay đổi trước khi lưu; thử phiên mới.",
    STORAGE_REJECTED:"Bộ lưu dữ liệu từ chối; không báo đã chấm thành công.",
    CAMERA_OR_INFERENCE_FAILED:"Camera hoặc xử lý AI bị lỗi; các lượt đã lưu vẫn được giữ.",
    CAMERA_FRAME_TIMEOUT:"Không nhận được hình trong 5 giây. Kiểm tra dây USB, cắm lại camera rồi bấm “Mở camera”.",
    CAMERA_DRIVER_STILL_OWNED:"Camera chưa dừng hẳn. Kiểm tra dây USB và bấm lại “Tắt camera” trước khi mở lại.",
    CAMERA_OPEN_FAILED:"Không mở được camera. Kiểm tra chỉ số và tắt ứng dụng đang dùng camera.",
    CAMERA_GENERATION_CHANGED:"Camera đã đổi phiên khởi động; không dùng lại mẫu cũ.",
    INFERENCE_OR_TRACKING_ERROR:"Xử lý model hoặc ghép track bị lỗi; cần dừng và kiểm tra trước khi thử lại.",
    CANCELLED:"Phiên đã hủy; các lượt đã lưu thành công vẫn được giữ.",
    DEADLINE:"Đã hết thời gian xét phiên; xem kết quả từng khuôn mặt bên dưới.",
    NOT_STARTED:"Chưa bắt đầu phiên chấm công.",
    quality_failed:"Mặt chưa đạt điều kiện kích thước, mép hình hoặc điểm mốc; cần khung hình rõ hơn.",
    association_failed:"Ghép track chưa rõ, có thể do mặt giao nhau; bỏ bằng chứng cũ và gom lại.",
    recognition_failed:"Nhận diện chưa đạt; cần đứng rõ hơn hoặc kiểm tra bộ ảnh đăng ký.",
    invalid_evidence:"Bằng chứng chưa hợp lệ; không ghi công.",
    hard_pad_failed:padAdvice,
    soft_pad_failed:padAdvice,
    soft_pad_grace:"Tạm giữ mẫu đạt trong khoảng chờ ngắn; vẫn phải qua kiểm tra lúc ghi.",
    evidence_ready:"Đủ mẫu tạm thời; còn chờ xác nhận và lưu thành công.",
    evidence_expired:"Mẫu cuối đã cũ; cần giữ mặt trước camera để có mẫu mới.",
    identity_changed:"Danh tính trên track vừa thay đổi; đang gom lại từ đầu.",
    invalid_frame_id:"Mã khung hình không hợp lệ; không tính mẫu.",
    replayed_or_conflicting_frame:"Khung hình lặp hoặc mâu thuẫn; không tính mẫu.",
    invalid_or_out_of_order_timestamp:"Thời gian mẫu không hợp lệ hoặc sai thứ tự; cần mẫu mới.",
    stale_inference:"Xử lý mẫu quá trễ; cần khung hình mới.",
    new_observation_failed:"Quan sát mới chưa đạt; không đủ điều kiện ghi.",
    no_samples:"Chưa có mẫu hợp lệ.", collecting:"Đang gom mẫu; chưa ghi công.",
    hard_pad_fail:padAdvice,
    soft_pad_fail:padAdvice,
    insufficient_samples:"Chưa đủ mẫu đạt trong cửa sổ lấy mẫu.",
    UNKNOWN_IDENTITY:"Unknown — chưa có khuôn mặt phù hợp trong danh sách hiện tại. Cần đăng ký tài khoản/ảnh hoặc đứng rõ hơn.",
    IDENTITY_CONFLICT:"Nhiều khuôn mặt cùng danh tính chưa được phân biệt đủ chắc chắn.",
    SAME_IDENTITY_CONFLICT:"Nhiều khuôn mặt cùng danh tính chưa được phân biệt đủ chắc chắn.",
    MULTIPLE_SAME_IDENTITY:"Nhiều khuôn mặt cùng danh tính; vui lòng thử tách riêng.",
    FACE_TOO_SMALL:"Khuôn mặt quá nhỏ để kiểm tra. Tiến gần hơn một chút.",
    FACE_CLIPPED:"Khuôn mặt bị cắt ở mép hình.",LANDMARK_OUTSIDE_FRAME:"Điểm mốc khuôn mặt nằm ngoài hình.",
    DEGENERATE_LANDMARKS:"Chưa xác định được điểm mốc khuôn mặt.",
    QUALITY_FAILED:"Chất lượng khuôn mặt chưa đạt; giữ mặt rõ, đủ sáng và không bị che.",
    PAD_REJECTED:padAdvice,
    HARD_PAD_FAIL:padAdvice,
    SPOOF:padAdvice,
    INSUFFICIENT_EVIDENCE:"Chưa đủ mẫu hợp lệ trong phiên. Vui lòng thử phiên mới.",
    EVIDENCE_STALE:"Mẫu cuối đã cũ; cần giữ mặt trước camera để lấy mẫu mới.",
    TRACK_LOST:"Mất dấu khuôn mặt; không dùng lại bằng chứng của track khác.",
    TOO_MANY_FACES:"Có hơn 4 khuôn mặt. Giảm còn tối đa 4 rồi thử lại.",
    ACCOUNT_INACTIVE:"Tài khoản này không còn khả dụng để chấm công.",
    EMPLOYEE_DISABLED:"Nhân viên đã bị vô hiệu hóa; không ghi chấm công.",
    STORAGE_ERROR:"Lưu dữ liệu chưa thành công. Không coi là đã chấm công.",
    CAMERA_ERROR:"Camera gặp lỗi; các lượt đã lưu thành công trước đó vẫn được giữ.",
    CANCELED:"Phiên đã hủy. Những lượt đã lưu thành công vẫn được giữ.",
    outside_in_window:"Ngoài cửa sổ Check-IN của lịch công ty.",outside_out_window:"Ngoài cửa sổ Check-OUT của lịch công ty.",
    already_inside:"Đã có lượt Check-IN đang mở; không ghi Check-IN lần nữa.",no_open_period:"Không có lượt Check-IN hợp lệ để chấm Check-OUT.",
    out_window_expired:"Đã qua hạn Check-OUT; lượt thiếu Check-OUT tự đóng và không tính công.",
    holiday:"Hôm nay là ngày nghỉ chung.",schedule_missing:"Chưa có lịch làm việc; liên hệ admin đặt lịch.",
    no_schedule:"Chưa có lịch làm việc; liên hệ admin đặt lịch.",day_boundary:"Lượt ngày trước đã hết hạn, không tạo giờ Check-OUT bù."
  };
  const phases={READY:"Sẵn sàng",IDLE:"Chưa có phiên",SUMMARY:"Tổng kết phiên · đã kết thúc",FINALIZING:"Đang xác nhận",DRAINING:"Đang chờ lưu",FAULT:"Có lỗi",idle:"Chưa có phiên",collecting:"Đang thu mẫu",COLLECTING:"Đang thu mẫu",confirming:"Đang xác nhận",CONFIRMING:"Đang xác nhận",
    finished:"Đã kết thúc",FINISHED:"Đã kết thúc",completed:"Đã kết thúc",DONE:"Đã kết thúc",cancelled:"Đã hủy",CANCELLED:"Đã hủy",error:"Có lỗi",FAILED:"Có lỗi"};
  const icons={camera:'<path d="m8 6 2-3h4l2 3h4a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2z"/><circle cx="12" cy="13" r="5"/>',play:'<path d="M6 3v18l16-9z"/>',power:'<path d="M12 2v10M5 5a9 9 0 1 0 14 0"/>'};
  const icon=name=>`<svg class="kiosk-icon kiosk-icon-${name}" viewBox="0 0 24 24" aria-hidden="true">${icons[name]}</svg>`;
  function mount(container,{api,mutate,esc,notify}) {
    let disposed=false,timer=null,previewTimer=null,previewUrl=null,paired=false,inFlight=false;
    let last=null,stale=true,autoAuthorize=false,actionWarning=null;
    let authFlight=null,statusFlight=null,setupTimer=null,setupAttempts=0;
    const hash=location.hash;history.replaceState(null,"",location.pathname+location.search);
    let pairToken=new URLSearchParams(hash.slice(1)).get("pair");
    let resultPage=0,resultRows=[],resultKey="",resultSession=null;
    container.innerHTML=`<div id="kiosk-error" class="form-error" role="alert" hidden></div>
      <div class="kiosk-grid"><section class="card kiosk-camera-card"><div class="card-title"><h2>Vùng quan sát</h2><span id="kiosk-camera-badge" class="badge">Camera tắt</span></div><div class="kiosk-preview-wrap"><img id="kiosk-preview" alt="Hình xem trước camera kiosk" hidden><div id="kiosk-preview-empty">${icon("camera")}<span id="kiosk-preview-message">Chưa mở camera C930e.</span></div></div>
      <div class="kiosk-camera-toolbar"><label for="kiosk-camera-index">Chỉ số camera<input type="number" id="kiosk-camera-index" min="0" max="20" step="1" value="0" aria-label="Chỉ số camera"></label><button id="kiosk-camera-open" type="button" class="secondary" disabled>${icon("camera")}Mở camera</button><button id="kiosk-camera-close" type="button" class="secondary" disabled>${icon("power")}Tắt camera</button></div></section>
      <div class="kiosk-side"><section class="card kiosk-controls"><button id="kiosk-start" class="kiosk-start" type="button" disabled>${icon("play")}Bắt đầu</button>
      <div class="kiosk-progress"><div class="card-title"><strong id="kiosk-phase">Đang kết nối…</strong><span id="kiosk-remaining"></span></div><progress id="kiosk-progress" value="0" max="12" aria-label="Tiến độ phiên"></progress><button type="button" id="kiosk-session-reason" title="Xem chi tiết trạng thái phiên" hidden></button></div><button id="kiosk-cancel" type="button" class="danger-text" aria-label="Hủy phần chưa ghi của phiên" disabled>Hủy phiên</button></section>
      <section id="kiosk-summary" class="card"><div class="card-title"><h2>Kết quả phiên</h2></div><div id="kiosk-results" role="status" aria-live="polite"><p class="empty">Mở camera rồi bấm “Bắt đầu”.</p></div><nav id="kiosk-result-pages" aria-label="Trang kết quả phiên" hidden><button type="button" id="kiosk-results-prev" class="secondary small-button">← Trước</button><span id="kiosk-results-page"></span><button type="button" id="kiosk-results-next" class="secondary small-button">Sau →</button></nav></section></div></div>
      <dialog id="kiosk-result-detail" aria-labelledby="kiosk-detail-title"><div class="card-title"><h2 id="kiosk-detail-title">Chi tiết kết quả</h2><button type="button" id="kiosk-detail-close" class="secondary" aria-label="Đóng chi tiết">Đóng</button></div><div id="kiosk-detail-body"></div></dialog>`;
    const el=id=>container.querySelector(`#${id}`);
    const cameraOn=()=>Boolean(last?.camera_enabled);
    const sessionBusy=()=>Boolean(last?.busy);
    function setError(message){
      if(disposed)return;
      const box=el("kiosk-error");
      if(box.textContent!==message)box.textContent=message;
      box.hidden=!message;
    }
    function statusMessage(data){
      // A reachable server alone does not confirm a lost POST. Let the next
      // polls resolve its outcome, without replaying it or blocking controls.
      if(actionWarning){
        const {path,enabled,session}=actionWarning;
        const confirmed=path==="/api/kiosk/camera" ? data.camera_enabled===enabled&&!data.camera_error
          : path==="/api/kiosk/start" ? data.session_id&&data.session_id!==session
          : path==="/api/kiosk/cancel"&&data.session_id===session&&data.busy===false;
        const now=performance.now();
        actionWarning.until??=now+8000;
        if(confirmed||now>=actionWarning.until)actionWarning=null;
      }
      return reasons[data.camera_error]||data.camera_error||data.gallery_error||actionWarning?.message||"";
    }
    function controls(){
      if(disposed)return;
      const disabled=!paired||stale||inFlight;
      const held=last?.camera_error==="CAMERA_DRIVER_STILL_OWNED";
      el("kiosk-camera-open").disabled=disabled||cameraOn()||held;
      el("kiosk-camera-close").disabled=disabled||(!cameraOn()&&!held);
      el("kiosk-camera-index").disabled=inFlight||cameraOn()||held;
      el("kiosk-start").disabled=disabled||!cameraOn()||held||!last?.ready||sessionBusy();
      el("kiosk-cancel").disabled=disabled||!sessionBusy();
    }
    function resultDetails(item){
      const status=String(item.status||"").toLowerCase();
      if(status==="committed")return ["Đã ghi DEMO","good","success"];
      if(status==="verified")return ["Đã ghi trước đó","good","verified"];
      if(["pending","processing","eligible","collecting"].includes(status))return ["Đang chờ · chưa ghi","warn","pending"];
      if(["error","failed"].includes(status))return ["Lỗi · chưa xác nhận đã ghi","bad","blocked"];
      return ["Bị chặn / chưa ghi","bad","blocked"];
    }
    const isCommitted=item=>String(item.status||"").toLowerCase()==="committed";
    function padMessage(item){
      // Never infer a strong warning from one frame or a resolved same-ID pair.
      if(isCommitted(item)||item.status==="VERIFIED")return "";
      if(item.alert_spoof===true)return "Nghi giả mạo";
      if(item.alert_low_pad===true||reasons[item.reason]===padAdvice)return padAdvice;
      return "";
    }
    function committedLabel(item){
      return item.action==="IN"||item.action==="OUT" ? `Đã lưu Check-${item.action}` : "Đã lưu chấm công";
    }
    function resultText(item){
      if(isCommitted(item))return committedLabel(item)+".";
      return padMessage(item)||item.message||reasons[item.reason]||item.reason||"Chưa có xác nhận đã lưu.";
    }
    function shortResult(item){
      if(isCommitted(item))return committedLabel(item);
      const short={TRACK_DISAPPEARED:"Mất dấu khuôn mặt",SAME_ID_CONFLICT:"Xung đột cùng danh tính",UNKNOWN_IDENTITY:"Chưa nhận diện được",NO_VALID_EVIDENCE:"Chưa đủ bằng chứng hợp lệ",INSUFFICIENT_EVIDENCE:"Chưa đủ mẫu hợp lệ",quality_failed:"Khuôn mặt chưa đạt chất lượng",WRITER_PENDING:"Đang chờ lưu dữ liệu"};
      return padMessage(item)||short[item.reason]||resultText(item);
    }
    const isLostTrack=item=>item.status==="BLOCKED"&&item.reason==="TRACK_DISAPPEARED"&&!item.alert_spoof;
    function renderResults(){
      // A returning face can have a new track. Keep lost tracks for review,
      // without implying each old track is one more person in the result.
      const lostCount=resultRows.filter(isLostTrack).length;
      const currentCount=resultRows.length-lostCount;
      const currentPages=Math.ceil(currentCount/4);
      const pages=Math.max(1,currentPages+Math.ceil(lostCount/4));
      resultPage=Math.min(resultPage,pages-1);
      const history=resultPage>=currentPages;
      const offset=history?currentCount+(resultPage-currentPages)*4:resultPage*4;
      const end=Math.min(offset+4,history?resultRows.length:currentCount);
      const key=JSON.stringify([resultPage,resultRows]);if(key===resultKey)return;resultKey=key;
      el("kiosk-results").innerHTML=resultRows.length?`<div class="kiosk-result-grid">${resultRows.slice(offset,end).map((item,index)=>{
        const [text,tone,kind]=resultDetails(item);
        const shortStatus=kind==="success"?"Đã ghi":kind==="verified"?"Đã ghi trước đó":kind==="pending"?"Đang chờ":["error","failed"].includes(String(item.status||"").toLowerCase())?"Lỗi / chưa ghi":"Chưa ghi";
        const short=shortResult(item);
        return `<article class="kiosk-result-card ${tone}"><div class="kiosk-result-heading"><strong title="${esc(item.display_name||"Chưa rõ danh tính")}">${esc(item.display_name||"Chưa rõ danh tính")}</strong><span class="kiosk-track">#${esc(item.track_id??"—")}</span><span class="badge ${tone}" title="${esc(text)}">${shortStatus}</span></div><p class="kiosk-result-reason${short===padAdvice?" pad-advice":""}" title="${esc(resultText(item))}">${esc(short)}</p><button type="button" class="kiosk-detail-button" data-result-detail="${offset+index}" aria-label="Chi tiết kết quả track ${esc(item.track_id??"—")}"><span aria-hidden="true">›</span></button></article>`;
      }).join("")}</div>`:'<p class="empty">Chưa có khuôn mặt được xét trong phiên này.</p>';
      el("kiosk-result-pages").hidden=pages<=1;
      const note=lostCount?(history?" · Đã mất dấu":` · Mất dấu (${lostCount})`):"";
      el("kiosk-results-page").textContent=`Trang ${resultPage+1} / ${pages}${note}`;
      el("kiosk-results-prev").disabled=resultPage===0;el("kiosk-results-next").disabled=resultPage===pages-1;
    }
    el("kiosk-results-prev").onclick=()=>{resultPage=Math.max(0,resultPage-1);renderResults();};
    el("kiosk-results-next").onclick=()=>{resultPage++;renderResults();};
    el("kiosk-detail-close").onclick=()=>el("kiosk-result-detail").close();
    el("kiosk-session-reason").onclick=()=>{
      el("kiosk-detail-title").textContent="Trạng thái phiên";
      el("kiosk-detail-body").textContent=reasons[last?.blocked_reason]||last?.blocked_reason||"Chưa có thông báo.";
      el("kiosk-result-detail").showModal();
    };
    el("kiosk-results").onclick=event=>{
      const button=event.target.closest("[data-result-detail]");if(!button)return;
      const item=resultRows[Number(button.dataset.resultDetail)];if(!item)return;
      const [text,tone]=resultDetails(item);
      el("kiosk-detail-title").textContent=item.display_name||"Chưa rõ danh tính";
      const sameIdentitySaved=isCommitted(item)&&item.notice==="SAME_ID_LIVE_ALLOWED";
      el("kiosk-detail-body").innerHTML=`<p>Track ${esc(item.track_id??"—")} · <span class="badge ${tone}">${text}</span></p><p>${esc(resultText(item))}</p>${sameIdentitySaved?"<p>Đã ghi riêng lượt này. Khuôn mặt còn lại cùng danh tính không được chấm công.</p>":""}`;
      el("kiosk-result-detail").showModal();
    };
    function showStatus(data){
      if(disposed)return;last=data;stale=false;
      el("kiosk-camera-badge").textContent=cameraOn()?"Camera đang mở":"Camera tắt";
      el("kiosk-camera-badge").className=`badge ${cameraOn()?"good":""}`;
      el("kiosk-phase").textContent=data.phase==="SUMMARY"?"Phiên đã kết thúc":phases[data.phase]||data.phase||"Chưa có phiên";
      const sessionReason=reasons[data.blocked_reason]||data.blocked_reason||"";
      el("kiosk-session-reason").textContent=sessionReason;
      el("kiosk-session-reason").title=sessionReason;
      el("kiosk-session-reason").hidden=!sessionReason||["NOT_STARTED","DEADLINE","ALL_TRACKS_COMPLETED"].includes(data.blocked_reason);
      const remain=Number(data.remaining_seconds);
      el("kiosk-remaining").textContent=data.busy&&Number.isFinite(remain)?`${Math.max(0,Math.ceil(remain))}s`:"";
      el("kiosk-progress").value=data.busy&&Number.isFinite(remain)?Math.max(0,Math.min(12,12-remain)):["SUMMARY","finished","FINISHED","completed","DONE"].includes(data.phase)?12:0;
      if(data.session_id!==resultSession){resultSession=data.session_id;resultPage=0;}
      const rows=Array.isArray(data.results)?data.results:[];
      resultRows=rows.filter(row=>!isLostTrack(row)).concat(rows.filter(isLostTrack));
      renderResults();
      controls();
      if(!cameraOn())clearPreview();
    }
    function clearPreview(){if(previewUrl){URL.revokeObjectURL(previewUrl);previewUrl=null;}if(!disposed){el("kiosk-preview").hidden=true;el("kiosk-preview").removeAttribute("src");el("kiosk-preview-empty").hidden=false;if(!cameraOn())el("kiosk-preview-message").textContent="Chưa mở camera C930e.";}}
    async function authorize(){
      if(disposed||!autoAuthorize)return;
      if(!authFlight){
        authFlight=mutate("/api/kiosk/local-authorize","POST",{});
        authFlight.finally(()=>{authFlight=null;}).catch(()=>{});
      }
      await authFlight;
    }
    async function readStatus(){
      try{return await api("/api/kiosk/status");}
      catch(e){
        if(disposed||!autoAuthorize||e.status!==403)throw e;
        await authorize();
        if(disposed)return null;
        // Only a read is retried. Attendance/camera mutations are never replayed.
        return api("/api/kiosk/status");
      }
    }
    async function statusLoop(){
      clearTimeout(timer);if(disposed||!paired)return;
      if(statusFlight)return statusFlight;
      statusFlight=(async()=>{
        try{const data=await readStatus();if(!disposed){showStatus(data);setError(statusMessage(data));}}
        catch(e){if(!disposed){stale=true;controls();clearPreview();
          el("kiosk-phase").textContent="Đang kết nối lại kiosk…";
          el("kiosk-preview-message").textContent="Đang chờ máy chủ…";
          setError(`Không xác nhận được trạng thái kiosk: ${e.message} Kết quả cũ bên dưới chỉ là lần nhận gần nhất.`);}}
        finally{statusFlight=null;if(!disposed)timer=setTimeout(statusLoop,700);}
      })();
      return statusFlight;
    }
    async function previewLoop(){
      if(disposed)return;
      const requestedAt=performance.now();
      if(paired&&!stale&&cameraOn()&&!document.hidden){
        const controller=new AbortController();
        const deadline=setTimeout(()=>controller.abort(),4000);
        try{
          const response=await fetch(`/api/kiosk/preview.jpg?t=${Date.now()}`,{credentials:"same-origin",cache:"no-store",signal:controller.signal});
          if(!response.ok||response.status===204)throw new Error("preview");
          const blob=await response.blob();
          if(disposed)return;
          if(!blob.size||!blob.type.startsWith("image/"))throw new Error("preview");
          if(!stale&&cameraOn()){
            const next=URL.createObjectURL(blob),old=previewUrl;previewUrl=next;
            el("kiosk-preview").src=next;el("kiosk-preview").hidden=false;el("kiosk-preview-empty").hidden=true;
            if(old)URL.revokeObjectURL(old);
          }
        }catch{if(!disposed&&!stale&&cameraOn()){el("kiosk-preview-message").textContent="Đang chờ hình ảnh từ camera…";clearPreview();}}
        finally{clearTimeout(deadline);}
      }
      const cadence=last?.preview_mode==="decoupled_15fps"?Math.max(67,Number(last.preview_poll_ms)||67):500;
      if(!disposed)previewTimer=setTimeout(previewLoop,Math.max(10,cadence-(performance.now()-requestedAt)));
    }
    async function refreshAfterAction(){
      // A poll already in progress can still describe the previous session.
      if(statusFlight)await statusFlight;
      await statusLoop();
    }
    async function action(path,body){
      if(disposed||!paired||stale||inFlight)return;
      const session=last?.session_id;
      inFlight=true;actionWarning=null;controls();setError("");
      try{
        await authorize();if(disposed)return;
        await mutate(path,"POST",body);await refreshAfterAction();
      }
      catch(e){
        // A request may already have committed before its response was lost.
        // Recover authorization/status, but let the user decide the next action.
        actionWarning={path,session,enabled:body.enabled,message:e.message};
        await refreshAfterAction();
      }
      finally{inFlight=false;controls();}
    }
    el("kiosk-camera-open").onclick=()=>{const camera_index=Number(el("kiosk-camera-index").value);if(!Number.isInteger(camera_index)||camera_index<0||camera_index>20){setError("Chỉ số camera phải từ 0 đến 20.");return;}void action("/api/kiosk/camera",{enabled:true,camera_index});};
    el("kiosk-camera-close").onclick=()=>void action("/api/kiosk/camera",{enabled:false,camera_index:Number(el("kiosk-camera-index").value)||0});
    el("kiosk-start").onclick=()=>{resultPage=0;void action("/api/kiosk/start",{});};
    el("kiosk-cancel").onclick=()=>void action("/api/kiosk/cancel",{});
    async function setup(){
      clearTimeout(setupTimer);if(disposed)return;
      let piLan=false;
      try{
        const health=await api("/api/health");if(disposed)return;
        autoAuthorize=health.local_kiosk_auto_authorize===true;
        piLan=health.stage==="PI4_LAN_EXPERIMENTAL"&&!autoAuthorize;
        if(autoAuthorize||piLan)pairToken=null;
        if(autoAuthorize)await authorize();
        else if(pairToken){const token=pairToken;pairToken=null;await mutate("/api/kiosk/pair","POST",{token});}
        if(disposed)return;
        const data=await readStatus();if(disposed)return;
        paired=true;setupAttempts=0;showStatus(data);setError(statusMessage(data));
        timer=setTimeout(statusLoop,700);void previewLoop();
      }catch(e){if(!disposed){
        stale=true;controls();
        if(piLan&&e.status===403){
          el("kiosk-phase").textContent="Chấm công trực tiếp trên Pi";
          setError("Hãy dùng màn hình kiosk trên Raspberry Pi để chấm công. Trên laptop, mở trang chính để đăng nhập nhân viên hoặc quản trị.");
          return;
        }
        const retry=autoAuthorize||!e.status||e.status>=500;
        el("kiosk-phase").textContent=retry?"Đang kết nối lại kiosk…":"Kiosk chưa được cấp quyền thiết bị";
        setError(retry?"Đang chờ kết nối với máy chủ. Kiosk sẽ tự thử lại.":`${e.message} Hãy mở lại công cụ chạy kiosk trên máy chủ.`);
        if(retry)setupTimer=setTimeout(setup,Math.min(10000,1000*2**Math.min(setupAttempts++,4)));
      }}
    }
    function onLeave(){if(paired&&cameraOn()){void api("/api/kiosk/camera",{method:"POST",body:JSON.stringify({enabled:false,camera_index:0}),keepalive:true}).catch(()=>{});}}
    window.addEventListener("pagehide",onLeave);void setup();
    return ()=>{onLeave();disposed=true;clearTimeout(timer);clearTimeout(previewTimer);clearTimeout(setupTimer);clearPreview();window.removeEventListener("pagehide",onLeave);last=null;};
  }
  window.PBL6Kiosk={mount};
})();
