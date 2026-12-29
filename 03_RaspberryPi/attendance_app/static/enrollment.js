(() => {
  "use strict";
  const COUNT = 20, MAX_FILE = 2 * 1024 * 1024, MAX_TOTAL = 20 * 1024 * 1024;
  const stateLabels = {not_integrated:"Chưa đăng ký",not_enrolled:"Chưa đăng ký",none:"Chưa đăng ký",
    queued:"Đang chờ xử lý",processing:"Đang kiểm tra ảnh",pending:"Chờ kiosk nạp gallery",
    prepared:"Chờ kiosk nạp gallery",pending_activation:"Chờ kiosk nạp gallery",
    ready:"Sẵn sàng",active:"Sẵn sàng",failed:"Bộ ảnh chưa đạt",
    rejected:"Bộ ảnh chưa đạt",revoked:"Chưa sẵn sàng trên kiosk",interrupted:"Tác vụ bị gián đoạn"};
  const reasonLabels = {FACE_TOO_SMALL:"Mặt quá nhỏ; đưa máy gần hơn.",FACE_CLIPPED:"Mặt bị cắt ở mép ảnh.",
    LANDMARK_OUTSIDE_FRAME:"Điểm mốc khuôn mặt nằm ngoài ảnh.",DEGENERATE_LANDMARKS:"Chưa xác định được các điểm mốc khuôn mặt.",
    NO_FACE:"Chưa phát hiện khuôn mặt.",MULTIPLE_FACES:"Ảnh có nhiều khuôn mặt.",DUPLICATE_IMAGE:"Ảnh trùng; hãy chụp một ảnh mới.",
    INCONSISTENT_IDENTITY:"Bộ ảnh chưa nhất quán. Chỉ dùng ảnh của chính bạn.",DUPLICATE_IDENTITY:"Có dấu hiệu trùng với danh tính đã đăng ký; cần kiểm tra lại.",
    INVALID_IMAGE:"Ảnh không đọc được; chỉ dùng JPEG/PNG."};
  function label(data) {
    const status = data?.ready === true ? "ready" : (data?.enrollment_status || data?.status);
    return stateLabels[status] || "Chưa sẵn sàng trên kiosk";
  }
  function mount(container, {api,mutate,esc,notify}) {
    let disposed=false, stream=null, photos=[], source=null, busy=false, capturing=false, loading=false;
    let cameraRequest=0, timer=null, serverBusy=false, lastStatus=null;
    container.innerHTML=`<section class="card"><div class="card-title"><h2>Đăng ký khuôn mặt của bạn</h2><span class="badge info" id="enroll-count">0 / 20 ảnh</span></div>
      <p class="help">Chỉ chụp chính bạn, mỗi ảnh có đúng một mặt rõ, đủ sáng và không bị che. Nhìn thẳng, nghiêng nhẹ trái/phải.</p>
      <div class="grid two enrollment-options"><section><h3>Chụp webcam trên thiết bị này</h3><div class="enrollment-video-wrap"><video id="enroll-video" autoplay muted playsinline aria-label="Webcam đăng ký khuôn mặt" hidden></video></div>
      <label class="section-gap">Chọn webcam<select id="enroll-device"><option value="">Camera mặc định</option></select></label>
      <div class="actions section-gap"><button id="enroll-camera-start" type="button">Mở webcam</button><button id="enroll-camera-stop" type="button" class="secondary" disabled>Tắt webcam</button></div>
      <div class="actions section-gap"><button id="enroll-capture" type="button" disabled>Chụp 1 ảnh</button><button id="enroll-capture-auto" type="button" class="secondary" disabled>Chụp tự động tới 20 ảnh</button><button id="enroll-capture-stop" type="button" class="danger-text" hidden>Dừng chụp tự động</button></div>
      </section>
      <section class="upload-choice"><h3>Hoặc tải 20 ảnh có sẵn</h3><label class="file-picker">Chọn ảnh JPEG/PNG<input id="enroll-files" type="file" accept="image/jpeg,image/png,.jpg,.jpeg,.png" multiple></label></section></div>
      <div id="enroll-local-error" class="form-error section-gap" role="alert" hidden></div><div class="card-title section-gap"><h3>Kiểm tra ảnh trước khi gửi</h3><button id="enroll-clear" type="button" class="danger-text small-button" disabled>Xóa bộ ảnh</button></div><div id="enroll-thumbnails" class="enrollment-thumbnails"></div>
      <div class="actions section-gap"><button id="enroll-submit" type="button" disabled>Gửi 20 ảnh để đăng ký</button><span class="help" id="enroll-size">0 MB / 20 MB</span></div>
      </section>
      <section class="card"><div class="card-title"><h2>Trạng thái đăng ký</h2><button id="enroll-refresh" type="button" class="secondary small-button">Tải lại trạng thái</button></div><div id="enroll-status" role="status" aria-live="polite">Đang tải trạng thái…</div></section>`;
    const el=id=>container.querySelector(`#${id}`), video=el("enroll-video");
    const bytes=()=>photos.reduce((sum,p)=>sum+p.blob.size,0);
    function localError(message) {if(disposed)return;el("enroll-local-error").textContent=message;el("enroll-local-error").hidden=!message;}
    function updateControls() {
      if(disposed)return;
      el("enroll-count").textContent=`${photos.length} / ${COUNT} ảnh`;
      el("enroll-size").textContent=`${(bytes()/1024/1024).toFixed(1)} MB / 20 MB`;
      el("enroll-files").disabled=busy||capturing||loading;
      el("enroll-clear").disabled=!photos.length||busy||capturing||loading;
      el("enroll-submit").disabled=photos.length!==COUNT||busy||serverBusy||capturing||loading;
      el("enroll-submit").textContent=busy?"Đang gửi ảnh…":"Gửi 20 ảnh để đăng ký";
      el("enroll-camera-start").disabled=Boolean(stream)||busy||loading;
      el("enroll-camera-stop").disabled=!stream;
      el("enroll-device").disabled=Boolean(stream)||loading;
      el("enroll-capture").disabled=!stream||busy||capturing||loading||photos.length>=COUNT||source==="upload";
      el("enroll-capture-auto").disabled=!stream||busy||capturing||loading||photos.length>=COUNT||source==="upload";
      el("enroll-capture-stop").hidden=!capturing;
      container.querySelectorAll("[data-remove-photo]").forEach(b=>{b.disabled=busy||capturing||loading;});
    }
    function drawPhotos() {
      if(disposed)return;
      el("enroll-thumbnails").innerHTML=photos.map((p,i)=>`<figure><img src="${esc(p.url)}" alt="Ảnh đăng ký ${i+1}"><figcaption><span>Ảnh ${i+1}</span><button class="danger-text small-button" data-remove-photo="${i}" type="button" aria-label="Xóa ảnh ${i+1}">Xóa</button></figcaption></figure>`).join("");
      container.querySelectorAll("[data-remove-photo]").forEach(b=>b.onclick=()=>{
        if(busy||capturing||loading)return;
        const index=Number(b.dataset.removePhoto), removed=photos.splice(index,1)[0];
        if(removed)URL.revokeObjectURL(removed.url);if(!photos.length)source=null;drawPhotos();
      });updateControls();
    }
    function clearPhotos() {photos.forEach(p=>URL.revokeObjectURL(p.url));photos=[];source=null;if(!disposed)drawPhotos();}
    function stopCamera() {
      cameraRequest++;capturing=false;
      stream?.getTracks().forEach(t=>t.stop());stream=null;video.srcObject=null;
      if(!disposed){video.hidden=true;updateControls();}
    }
    async function refreshDevices() {
      if(!navigator.mediaDevices?.enumerateDevices)return;
      const devices=await navigator.mediaDevices.enumerateDevices();
      if(disposed)return;
      const selected=el("enroll-device").value;
      el("enroll-device").innerHTML='<option value="">Camera mặc định</option>'+devices.filter(d=>d.kind==="videoinput").map((d,i)=>`<option value="${esc(d.deviceId)}">${esc(d.label||`Webcam ${i+1}`)}</option>`).join("");
      el("enroll-device").value=selected;
    }
    el("enroll-camera-start").onclick=async()=>{
      localError("");
      if(!window.isSecureContext||!navigator.mediaDevices?.getUserMedia){localError("Webcam cần localhost hoặc HTTPS được trình duyệt tin cậy. Hãy dùng tải 20 ảnh nếu HTTPS nội bộ chưa được triển khai.");return;}
      const request=++cameraRequest;loading=true;updateControls();let opened=null;
      try {
        const device=el("enroll-device").value;
        opened=await navigator.mediaDevices.getUserMedia({audio:false,video:{width:{ideal:640},height:{ideal:480},...(device?{deviceId:{exact:device}}:{})}});
        if(disposed||request!==cameraRequest){opened.getTracks().forEach(t=>t.stop());return;}
        stream=opened;video.srcObject=stream;video.hidden=false;
        await video.play();await refreshDevices();
      }catch(error){opened?.getTracks().forEach(t=>t.stop());if(!disposed&&request===cameraRequest){stopCamera();localError(error.name==="NotAllowedError"?"Bạn chưa cấp quyền camera. Cấp quyền trong trình duyệt rồi thử lại, hoặc dùng tải ảnh.":"Không mở được webcam. Hãy tắt camera kiosk/ứng dụng khác, kiểm tra kết nối hoặc chọn webcam khác.");}}
      finally{if(!disposed){loading=false;updateControls();}}
    };
    el("enroll-camera-stop").onclick=stopCamera;
    async function capture() {
      if(disposed||!stream||photos.length>=COUNT)return;
      if(source==="upload")throw new Error("Hãy xóa bộ ảnh tải lên trước khi chụp webcam.");
      if(video.readyState<2||!video.videoWidth)throw new Error("Webcam chưa có hình. Chờ một chút rồi chụp lại.");
      const canvas=document.createElement("canvas"),scale=Math.min(1,1280/video.videoWidth);
      canvas.width=Math.round(video.videoWidth*scale);canvas.height=Math.round(video.videoHeight*scale);
      canvas.getContext("2d").drawImage(video,0,0,canvas.width,canvas.height);
      const blob=await new Promise(resolve=>canvas.toBlob(resolve,"image/jpeg",0.9));
      if(disposed||!stream)return;
      if(!blob||blob.size>MAX_FILE||bytes()+blob.size>MAX_TOTAL)throw new Error("Ảnh vượt giới hạn dung lượng. Chọn độ phân giải camera thấp hơn hoặc tải ảnh đã giảm kích thước.");
      photos.push({blob,url:URL.createObjectURL(blob)});source="webcam";drawPhotos();
    }
    el("enroll-capture").onclick=async()=>{localError("");loading=true;updateControls();try{await capture();}catch(e){localError(e.message);}finally{loading=false;updateControls();}};
    el("enroll-capture-auto").onclick=async()=>{
      capturing=true;localError("");updateControls();
      try{while(!disposed&&capturing&&stream&&photos.length<COUNT){await capture();if(photos.length<COUNT)await new Promise(resolve=>setTimeout(resolve,500));}}
      catch(e){localError(e.message);}finally{capturing=false;updateControls();}
    };
    el("enroll-capture-stop").onclick=()=>{capturing=false;updateControls();};
    el("enroll-clear").onclick=()=>{if(!busy&&!capturing&&!loading){clearPhotos();localError("");}};
    el("enroll-files").onchange=async event=>{
      const files=Array.from(event.target.files||[]);event.target.value="";localError("");
      if(!files.length)return;
      if(source==="webcam"){localError("Hãy xóa bộ ảnh webcam trước khi chọn ảnh tải lên.");return;}
      if(photos.length+files.length>COUNT){localError(`Chỉ nhận tổng cộng 20 ảnh. Bạn đang có ${photos.length} ảnh.`);return;}
      if(files.some(f=>!["image/jpeg","image/png"].includes(f.type)||f.size<=0||f.size>MAX_FILE)){localError("Mỗi ảnh phải là JPEG/PNG, dung lượng lớn hơn 0 và không quá 2 MB.");return;}
      if(bytes()+files.reduce((sum,f)=>sum+f.size,0)>MAX_TOTAL){localError("Tổng bộ ảnh vượt 20 MB. Hãy giảm kích thước ảnh.");return;}
      loading=true;updateControls();const staged=[];
      try{
        for(const blob of files){
          const url=URL.createObjectURL(blob);staged.push({blob,url});
          await new Promise((resolve,reject)=>{const image=new Image();image.onload=()=>resolve();image.onerror=()=>reject(new Error("Một ảnh không đọc được. Hãy chọn lại ảnh JPEG/PNG hợp lệ."));image.src=url;});
        }
        if(disposed){staged.forEach(p=>URL.revokeObjectURL(p.url));return;}
        photos.push(...staged);source="upload";drawPhotos();
      }catch(e){staged.forEach(p=>URL.revokeObjectURL(p.url));localError(e.message);}
      finally{loading=false;updateControls();}
    };
    function base64(blob){return new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(",",2)[1]);reader.onerror=()=>reject(new Error("Không đọc được ảnh để gửi."));reader.readAsDataURL(blob);});}
    function displayStatus(data) {
      if(disposed)return;lastStatus=data;
      const job=data.job,status=job?.status||data.enrollment_status||data.status;
      serverBusy=["queued","processing","pending","prepared","pending_activation"].includes(status);
      const reason=job?.reason||data.reason||"";
      const errors=Array.isArray(job?.issues)?job.issues:Array.isArray(job?.errors)?job.errors:[];
      const activeVersion=data.active_version||data.gallery_version;
      const hint = data.ready!==true && serverBusy
        ? "Bạn có thể rời trang; hãy giữ cửa sổ server web chạy. Gallery tự kích hoạt khi kiosk rảnh và nạp thành công, không cần mở camera để kích hoạt." : "";
      el("enroll-status").innerHTML=`<div class="card-title"><span class="badge ${data.ready===true?"good":status==="failed"||status==="rejected"?"bad":"warn"}">${esc(label(data))}</span>${activeVersion?`<small>Gallery đang nạp: ${esc(activeVersion)}</small>`:""}</div>
        ${data.pending_version?`<p class="help">Gallery chờ nạp: ${esc(data.pending_version)}. Chưa coi bản này là đang hoạt động.</p>`:""}
        ${job?`<p>${esc(stateLabels[job.status]||"Đang chờ kết quả từ server")} · ${Number(job.processed)||0} / ${Number(job.total)||COUNT} ảnh</p>`:""}
        ${reason?`<p class="help">${esc(reasonLabels[reason]||reason)}</p>`:""}
        ${data.error?`<p class="form-error">${esc(data.error)}</p>`:""}
        ${errors.length?`<ul class="enrollment-errors">${errors.map(e=>`<li>${e.index==null?"Bộ ảnh":`Ảnh ${Number(e.index)}`}: ${esc(e.message||reasonLabels[e.code]||e.code||"Không đạt kiểm tra")}</li>`).join("")}</ul>`:""}
        ${hint?`<p class="help">${hint}</p>`:""}`;
      updateControls();
    }
    async function refreshStatus(){
      clearTimeout(timer);
      try{const data=await api("/api/enrollment");if(!disposed)displayStatus(data);}
      catch(e){if(!disposed)el("enroll-status").innerHTML=`<p class="form-error">${esc(e.message)}</p><p class="help">Không thể xác nhận gallery; không coi là đã sẵn sàng.</p>`;}
      if(!disposed)timer=setTimeout(refreshStatus,serverBusy?2000:8000);
    }
    el("enroll-refresh").onclick=()=>void refreshStatus();
    el("enroll-submit").onclick=async()=>{
      if(busy||serverBusy||photos.length!==COUNT)return;
      busy=true;localError("");stopCamera();updateControls();
      try{
        const images=await Promise.all(photos.map(p=>base64(p.blob)));
        if(disposed)return;
        await mutate("/api/enrollment","POST",{source,images});
        if(disposed)return;
        notify("Đã nhận bộ ảnh để kiểm tra. Chưa có nghĩa là kiosk đã sẵn sàng.");clearPhotos();await refreshStatus();
      }catch(e){localError(e.message);}
      finally{busy=false;updateControls();}
    };
    const onLeave=()=>stopCamera();window.addEventListener("pagehide",onLeave);
    void refreshStatus();updateControls();
    return ()=>{disposed=true;clearTimeout(timer);stopCamera();clearPhotos();window.removeEventListener("pagehide",onLeave);lastStatus=null;};
  }
  window.PBL6Enrollment={mount,label};
})();
