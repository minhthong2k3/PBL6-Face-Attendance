"""One explicit camera owner; single newest-frame slot, not an AI queue."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import threading
import time
import uuid
import cv2
import numpy as np

@dataclass(frozen=True)
class FramePacket:
    boot_id: str
    seq: int
    acquired_at: float
    image: np.ndarray
    pixel_sha256: str
    captured_utc: datetime
    @property
    def frame_id(self):
        return self.seq
    @property
    def captured_at(self):
        return self.acquired_at

def make_packet(boot_id,seq,acquired_at,frame,captured_utc=None):
    if not isinstance(frame,np.ndarray) or frame.dtype!=np.uint8 or frame.ndim!=3 or frame.shape[2]!=3:
        raise ValueError("Camera must produce HxWx3 BGR uint8")
    immutable_bytes = np.ascontiguousarray(frame).tobytes()
    pixels = np.frombuffer(immutable_bytes,dtype=np.uint8).reshape(frame.shape)
    fingerprint = hashlib.sha256(str(frame.shape).encode("ascii")+immutable_bytes).hexdigest()
    captured_utc = captured_utc or datetime.now(timezone.utc)
    if captured_utc.tzinfo is None or captured_utc.utcoffset() is None:
        raise ValueError("captured_utc must be timezone-aware")
    return FramePacket(boot_id,seq,acquired_at,pixels,fingerprint,captured_utc)

class LatestFrameCamera:
    """Thread owns open/read/release. start() is always explicit.

    Host read-completion timestamp is NOT sensor exposure time. Driver buffers
    may retain old images. Hashes detect exact repeats, not liveness or replay.
    Owner registry prevents duplicate opens in this process, not other apps.
    """
    _owners = set()
    _owners_lock = threading.Lock()
    def __init__(self,index=0,backend="dshow",width=640,height=480,*,capture_factory=None,clock=time.monotonic):
        if backend not in {"dshow","v4l2","msmf"}:
            raise ValueError("Use dshow/msmf on Windows or v4l2 on Pi")
        if int(index)<0 or int(width)<2 or int(height)<2:
            raise ValueError("Invalid camera index/dimensions")
        self.index,self.backend,self.width,self.height = int(index),backend,int(width),int(height)
        self._factory,self._clock = capture_factory or cv2.VideoCapture,clock
        self._condition,self._stop,self._ready = threading.Condition(),threading.Event(),threading.Event()
        self._thread,self._latest,self._error = None,None,None
        self._finished,self._started = False,False
        self.boot_id,self.properties = uuid.uuid4().hex,{}
    def start(self,timeout=5.):
        if self._started:
            raise RuntimeError("Camera instance cannot start twice")
        with self._owners_lock:
            if self.index in self._owners:
                raise RuntimeError("Camera already owned in this process")
            self._owners.add(self.index)
        self._started=True
        self._thread=threading.Thread(target=self._run,name=f"camera-{self.index}",daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self._stop.set()
            raise TimeoutError("Camera open timed out; do not start another owner until worker exits")
        if self._error:
            raise RuntimeError(self._error)
        return self
    def _run(self):
        cap=None
        try:
            code={"dshow":cv2.CAP_DSHOW,"v4l2":cv2.CAP_V4L2,"msmf":cv2.CAP_MSMF}[self.backend]
            cap=self._factory(self.index,code)
            if not cap.isOpened():
                raise RuntimeError("Camera open failed; close Camera/browser/other camera apps")
            cap.set(cv2.CAP_PROP_FRAME_WIDTH,self.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT,self.height)
            cap.set(cv2.CAP_PROP_BUFFERSIZE,1)  # Request only, backend may ignore.
            self.properties={"requested_width":self.width,"requested_height":self.height,
                "reported_width":cap.get(cv2.CAP_PROP_FRAME_WIDTH),"reported_height":cap.get(cv2.CAP_PROP_FRAME_HEIGHT),
                "reported_camera_fps_not_ai_fps":cap.get(cv2.CAP_PROP_FPS),"backend":self.backend,
                "timestamp_scope":"host_read_complete_monotonic"}
            self._ready.set()
            seq=0
            while not self._stop.is_set():
                ok,frame=cap.read()
                acquired_at=self._clock()
                captured_utc=datetime.now(timezone.utc)
                if not ok or frame is None:
                    raise RuntimeError("Camera read failed/disconnected; no stale-frame fallback")
                seq+=1
                packet=make_packet(self.boot_id,seq,acquired_at,frame,captured_utc)
                if packet.image.shape[:2]!=(self.height,self.width):
                    raise RuntimeError("Camera resolution differs from profile; refusing silent resize")
                with self._condition:
                    self._latest=packet
                    self._condition.notify_all()
        except Exception as exc:
            with self._condition:
                self._error=f"{type(exc).__name__}: {exc}"
                self._condition.notify_all()
        finally:
            if cap is not None:
                cap.release()
            with self._owners_lock:
                self._owners.discard(self.index)
            with self._condition:
                self._finished=True
                self._condition.notify_all()
            self._ready.set()
    def read_latest(self,after_frame_id=0,timeout=1.):
        if not self._started:
            raise RuntimeError("Call start before read")
        if timeout<0:
            raise ValueError("timeout must be nonnegative")
        deadline=time.monotonic()+timeout
        with self._condition:
            while True:
                if self._error:
                    raise RuntimeError(self._error)
                if self._stop.is_set() or self._finished:
                    return None
                if self._latest is not None and self._latest.seq>after_frame_id:
                    return self._latest
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    return None
                self._condition.wait(remaining)
    def stop(self,timeout=2.):
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                raise TimeoutError("Camera driver blocked; worker still owns camera")
    def __enter__(self):
        return self.start()
    def __exit__(self,*exc):
        self.stop()
