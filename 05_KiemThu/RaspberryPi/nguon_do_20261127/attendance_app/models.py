"""Pinned local model bundle; dynamic templates never relax model verification."""
from __future__ import annotations

import io
import json
import math
import threading
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from .vendor.attendance_tracking import vision

DEFAULT_PAD = 0.9978368878364564
RECOGNITION_THRESHOLD = 0.4950935542583466
LEGACY_SHA = "5ad72617d5e8a53a1fd7c167d3df9930d0adf0315ecda395f3590c561d55da70"
MODEL_FILES = {"yunet": "yunet_2023mar.onnx", "recognition": "mobilenetv2_pruned_distilled.onnx",
               "pad": "minifasnetv2_baseline.onnx"}


def decode_image(data):
    if not isinstance(data, bytes) or not 1 <= len(data) <= 2 * 1024 * 1024:
        raise ValueError("Ảnh phải có dung lượng tối đa 2 MB.")
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in {"JPEG", "PNG"} or getattr(image, "n_frames", 1) != 1:
                raise ValueError("Chỉ nhận ảnh JPEG/PNG tĩnh.")
            w, h = image.size
            if min(w, h) < 64 or max(w, h) > 4096 or w * h > 8_000_000:
                raise ValueError("Ảnh cần từ 64 px, tối đa 4096 px mỗi chiều và 8 triệu pixel.")
            image.load()
            rgb = np.asarray(ImageOps.exif_transpose(image).convert("RGB"))
            return np.ascontiguousarray(rgb[:, :, ::-1])
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Không đọc được ảnh JPEG/PNG hợp lệ.") from exc


class DynamicGallery:
    def __init__(self, data):
        if (data.get("schema_version") != 1 or data.get("model_sha256") != vision.MODEL_SHA256["recognition"]
                or data.get("preprocessing_id") != vision.PREPROCESSING_ID or data.get("dimensions") != 512):
            raise ValueError("Gallery không khớp encoder/preprocessing.")
        identities = data.get("identities")
        if not isinstance(identities, dict) or len(identities) > 1000:
            raise ValueError("Gallery không hợp lệ.")
        if any(not isinstance(key, str) or len(key) != 32 or any(c not in "0123456789abcdef" for c in key)
               for key in identities):
            raise ValueError("Gallery phải dùng ID tài khoản nội bộ.")
        self.ids = sorted(identities)
        self.templates = (np.stack([vision.unit(identities[key]) for key in self.ids])
                          if self.ids else np.empty((0, 512), dtype=np.float32))

    def match(self, embedding, threshold, margin):
        if not self.ids:
            return {"identity": None, "recognition_score": None, "margin": None, "recognition_ok": False}
        return vision.Gallery.match(self, embedding, threshold, margin)


class DynamicPipeline(vision.VisionPipeline):
    def __init__(self, paths, gallery, pad_threshold):
        self.thresholds = vision.validated_thresholds({"thresholds": {
            "recognition": RECOGNITION_THRESHOLD, "recognition_margin": 0.0, "pad": pad_threshold}})
        self.gallery = DynamicGallery(gallery)
        self.min_face_size = 64.0  # Approved Windows experiment; not recalibrated accuracy.
        self.detector = vision.Detector(paths["yunet"]["path"])
        self.recognizer = vision.RecognitionEncoder(paths["recognition"]["path"])
        self.pad = vision.PADEncoder(paths["pad"]["path"])


class ModelBundle:
    def __init__(self, root):
        self.root = Path(root)
        self.manifest = {"models": {name: {"path": "models/" + filename,
                          "sha256": vision.MODEL_SHA256[name]} for name, filename in MODEL_FILES.items()}}
        self._extract_lock = threading.Lock()
        self._extractor = None

    def verify(self):
        return vision.verify_models(self.manifest, self.root)

    def pipeline(self, gallery, pad_threshold=DEFAULT_PAD):
        if isinstance(pad_threshold, bool) or not math.isfinite(pad_threshold) or not 0 <= pad_threshold <= 1:
            raise ValueError("Ngưỡng PAD phải hữu hạn trong [0, 1].")
        return DynamicPipeline(self.verify(), gallery, pad_threshold)

    def extract(self, image_bytes):
        from .enrollment import EnrollmentImageError
        try:
            frame = decode_image(image_bytes)
        except ValueError:
            raise EnrollmentImageError("IMAGE_INVALID") from None
        with self._extract_lock:
            if self._extractor is None:
                paths = self.verify()
                self._extractor = (vision.Detector(paths["yunet"]["path"]),
                                   vision.RecognitionEncoder(paths["recognition"]["path"]))
            detector, encoder = self._extractor
            rows = detector.detect(frame)
            if len(rows) != 1:
                raise EnrollmentImageError("NO_FACE" if not rows else "MULTIPLE_FACES")
            reasons = vision.geometry_reasons(frame, rows[0], 64)
            if reasons:
                raise EnrollmentImageError(reasons[0])
            return encoder.embedding(frame, rows[0])

    def legacy_gallery(self):
        path = self.root / "private" / "legacy_gallery.json"
        if vision.sha256_file(path) != LEGACY_SHA:
            raise ValueError("Gallery nguồn không khớp SHA256 đã kiểm.")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        vision.Gallery(data, vision.MODEL_SHA256["recognition"])
        return data

    def smoke(self):
        result = vision.self_check_models(self.manifest, self.root)
        result.pop("models", None)
        return result
