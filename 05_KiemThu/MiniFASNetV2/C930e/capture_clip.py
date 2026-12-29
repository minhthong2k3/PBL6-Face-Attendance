"""Record a private C930e clip on explicit invocation. No AI while recording."""
import argparse
from pathlib import Path
import platform
import time
import cv2
import hashlib
import json
import numpy as np


def save_new(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as stream:
        json.dump(obj, stream, ensure_ascii=False, indent=2, allow_nan=False)


def hardware():
    path = Path('/proc/device-tree/model')
    model = path.read_bytes().decode(errors='replace').strip('\x00') if path.exists() else None
    return {'model': model, 'machine': platform.machine(), 'platform': platform.platform(),
            'is_pi4_arm64': bool(model and 'Raspberry Pi 4' in model and platform.machine() == 'aarch64'),
            'python': platform.python_version(), 'opencv': cv2.__version__, 'numpy': np.__version__,
            'opencv_build_sha256': hashlib.sha256(cv2.getBuildInformation().encode()).hexdigest()}


def model_hash(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', required=True, help='NEW .avi path, MJPG encoding')
    p.add_argument('--camera', type=int, default=0)
    p.add_argument('--backend', choices=('v4l2', 'dshow'), default='v4l2')
    p.add_argument('--width', type=int, default=640)
    p.add_argument('--height', type=int, default=480)
    p.add_argument('--seconds', type=float, default=30)
    p.add_argument('--expected-faces', type=int, required=True)
    p.add_argument('--camera-label', default='Logitech C930e (operator supplied)')
    p.add_argument('--show', action='store_true')
    a = p.parse_args()
    path = Path(a.output).resolve()
    metadata = path.with_suffix('.capture.json')
    if path.suffix.lower() != '.avi' or path.exists() or metadata.exists():
        p.error('Use a NEW .avi output; existing files are never overwritten')
    if not 5 <= a.seconds <= 300 or min(a.width, a.height) < 112 or not 1 <= a.expected_faces <= 10:
        p.error('Invalid duration/dimensions/expected-faces')
    if a.backend == 'v4l2' and platform.system() != 'Linux':
        p.error('V4L2 is Linux-only; use dshow on Windows')
    path.parent.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(a.camera, cv2.CAP_V4L2 if a.backend == 'v4l2' else cv2.CAP_DSHOW)
    writer, frames, error, elapsed, actual = None, 0, None, 0.0, {}
    try:
        if not cap.isOpened():
            raise RuntimeError('Cannot open camera')
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, a.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, a.height)
        cap.set(cv2.CAP_PROP_FPS, 30)
        actual = {'width': cap.get(cv2.CAP_PROP_FRAME_WIDTH), 'height': cap.get(cv2.CAP_PROP_FRAME_HEIGHT),
                  'reported_fps': cap.get(cv2.CAP_PROP_FPS), 'backend_name': cap.getBackendName()}
        # Let exposure settle before the actual recording.
        for _ in range(30):
            if not cap.read()[0]:
                raise RuntimeError('Camera warm-up read failed')
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'MJPG'), 30, (a.width, a.height))
        if not writer.isOpened():
            raise RuntimeError('Cannot create MJPG AVI')
        start = time.perf_counter()
        print('RECORDING. Remain in view, turn slightly; keep every face >=80 pixels. q stops early.', flush=True)
        while time.perf_counter()-start < a.seconds:
            ok, frame = cap.read()
            if not ok or frame is None:
                raise RuntimeError('Camera read failed')
            if frame.shape != (a.height, a.width, 3):
                raise ValueError('Camera did not provide the requested native dimensions')
            writer.write(frame)
            frames += 1
            if a.show:
                cv2.imshow('Recording private C930e test clip', frame)
                if cv2.waitKey(1) & 255 == ord('q'):
                    raise KeyboardInterrupt('Recording stopped early')
        elapsed = time.perf_counter()-start
        if frames < 330:
            raise RuntimeError('Need at least 330 recorded frames; record longer using a NEW filename')
    except BaseException as exc:
        error = type(exc).__name__+': '+str(exc)
        print(error, flush=True)
    finally:
        cap.release()
        if writer:
            writer.release()
        if a.show:
            cv2.destroyAllWindows()
        save_new(metadata, {'status': 'CAPTURE_COMPLETE' if error is None else 'CAPTURE_FAILED',
                            'error': error, 'hardware': hardware(), 'camera_label': a.camera_label,
                            'expected_faces_operator_label': a.expected_faces, 'capture': actual,
                            'frames': frames, 'elapsed_seconds': elapsed,
                            'capture_write_fps': frames/elapsed if elapsed else None,
                            'avi_container_fps': 30, 'timing_note': 'AVI has nominal 30 fps, not per-frame hardware timestamps',
                            'video_sha256': model_hash(path) if path.exists() else None,
                            'private_data': True, 'recorded_at_unix': time.time()})
    return 1 if error else 0


if __name__ == '__main__':
    raise SystemExit(main())
