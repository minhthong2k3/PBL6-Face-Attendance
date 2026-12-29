"""Hash-bound OpenCV CPU adapters; no camera/data/training work on import.

PAD crop adapted from Minivision generate_patches.py, Copyright 2020
Minivision, Apache-2.0. Changes: validation, functions, explicit interpolation.
See docs/MODEL_CONTRACTS.md and licenses/Silent-Face-Anti-Spoofing_LICENSE.
"""
from __future__ import annotations
import hashlib
import json
import math
from pathlib import Path
import cv2
import numpy as np

PREPROCESSING_ID = "yunet5_umeyama_112_rgb_minus1_plus1_l2_512_v1"
PAD_PREPROCESSING_ID = "minivision_intbbox_edge_shift_inclusive_v2_scale2.7_bgr_80_no_norm"
MODEL_CONTRACT_VERSION = "chosen_trio_20261017_pilot_v1"
MODEL_SHA256 = {
    "yunet": "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    "recognition": "815fcac019b90111c1cf701519d390201504bb7c50d29d71f654fc9649e282bc",
    "pad": "bb9cf5ad6c60ac160bf12a1f8f12d9a40c9acc753ccd98fbaf5f32913963a340",
}
TEMPLATE = np.array([[38.2946,51.6963],[73.5318,51.5014],[56.0252,71.7366],
                     [41.5493,92.3655],[70.7299,92.2041]], dtype=np.float64)

def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024*1024), b""):
            digest.update(block)
    return digest.hexdigest()

def resolve_path(path, base_dir):
    value = Path(path)
    return (value if value.is_absolute() else Path(base_dir)/value).resolve(strict=True)

def verify_models(manifest_dict, base_dir):
    models = manifest_dict.get("models", manifest_dict)
    result = {}
    for name, pinned in MODEL_SHA256.items():
        entry = models[name]
        if entry.get("sha256") != pinned:
            raise ValueError(f"Unsupported {name} hash; review model contract first")
        path = resolve_path(entry["path"], base_dir)
        if sha256_file(path) != pinned:
            raise ValueError(f"{name} checksum mismatch: {path}")
        result[name] = {"path":str(path), "sha256":pinned, "bytes":path.stat().st_size}
    return result

def validate_frame(frame):
    if (not isinstance(frame,np.ndarray) or frame.dtype != np.uint8 or frame.ndim != 3
            or frame.shape[2] != 3 or min(frame.shape[:2]) < 2):
        raise ValueError("Expected nonempty HxWx3 BGR uint8 frame")

def unit(vector):
    value = np.asarray(vector,dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(value))
    if value.shape != (512,) or not np.isfinite(value).all() or not math.isfinite(norm) or norm < 1e-8:
        raise ValueError("Expected nonzero finite 512-D embedding")
    return value/norm

def alignment_matrix(points):
    points = np.asarray(points,dtype=np.float64)
    if points.shape != (5,2) or not np.isfinite(points).all():
        raise ValueError("Expected five finite landmarks in YuNet order")
    source_mean,target_mean = points.mean(0),TEMPLATE.mean(0)
    a,b = points-source_mean,TEMPLATE-target_mean
    variance = float((a*a).sum()/5)
    if variance < 1e-8 or np.linalg.matrix_rank(a) < 2:
        raise ValueError("Degenerate landmarks")
    u,s,vt = np.linalg.svd(b.T@a/5)
    signs = np.ones(2)
    if np.linalg.det(u@vt) < 0:
        signs[-1] = -1
    transform = float(s@signs/variance)*((u*signs)@vt)
    return np.column_stack((transform,target_mean-transform@source_mean))

def face_row(row):
    value = np.asarray(row,dtype=np.float64).reshape(-1)
    if value.shape != (15,) or not np.isfinite(value).all():
        raise ValueError("Expected finite YuNet 15-value row")
    return value

def aligned_crop(frame,row):
    validate_frame(frame)
    value = face_row(row)
    return cv2.warpAffine(frame,alignment_matrix(value[4:14].reshape(5,2)),(112,112),
                          flags=cv2.INTER_LINEAR,borderMode=cv2.BORDER_CONSTANT,borderValue=0)

def pad_crop_box(width,height,bbox,scale=2.7):
    """Minivision edge-shift inclusive recipe, adapted under Apache-2.0."""
    values = np.asarray(bbox,dtype=np.float64)
    if values.shape != (4,) or not np.isfinite(values).all():
        raise ValueError("Invalid PAD box")
    x,y,w,h = values
    if min(w,h)<=0 or min(width,height)<2 or not math.isfinite(scale) or scale<=0:
        raise ValueError("Invalid PAD image/box/scale")
    if x>=width or y>=height or x+w<=0 or y+h<=0:
        raise ValueError("PAD box outside frame")
    scale = min((height-1)/h,(width-1)/w,scale)
    nw,nh = w*scale,h*scale
    cx,cy = x+w/2,y+h/2
    left,top,right,bottom = cx-nw/2,cy-nh/2,cx+nw/2,cy+nh/2
    if left<0:
        right-=left
        left=0
    if top<0:
        bottom-=top
        top=0
    if right>width-1:
        left-=right-width+1
        right=width-1
    if bottom>height-1:
        top-=bottom-height+1
        bottom=height-1
    box = tuple(map(int,(left,top,right,bottom)))
    if not (0<=box[0]<box[2]<width and 0<=box[1]<box[3]<height):
        raise ValueError("Invalid expanded PAD crop")
    return box

def pad_crop(frame,row):
    validate_frame(frame)
    value = face_row(row)
    # Match the evaluated pilot: truncate YuNet xywh to ints BEFORE expansion.
    # Expanding float boxes first produces different pixels near crop boundaries.
    left,top,right,bottom = pad_crop_box(frame.shape[1],frame.shape[0],[int(x) for x in value[:4]])
    return cv2.resize(frame[top:bottom+1,left:right+1],(80,80),interpolation=cv2.INTER_LINEAR)

def recognition_blob(crop):
    if crop.shape!=(112,112,3) or crop.dtype!=np.uint8:
        raise ValueError("Recognition needs BGR uint8 112x112 aligned crop")
    return cv2.dnn.blobFromImage(crop,1/127.5,(112,112),(127.5,127.5,127.5),swapRB=True,crop=False)

def pad_blob(crop):
    if crop.shape!=(80,80,3) or crop.dtype!=np.uint8:
        raise ValueError("PAD needs BGR uint8 80x80 context crop")
    return np.ascontiguousarray(crop.transpose(2,0,1)[None],dtype=np.float32)

def softmax_real(logits):
    # Match comparison Encoder's float32 softmax; thresholds near 1 are sensitive.
    value = np.asarray(logits,dtype=np.float32)
    if value.shape!=(1,2) or not np.isfinite(value).all():
        raise ValueError("PAD output must be 1x2 finite logits [SPOOF,REAL]")
    exp = np.exp(value[0]-value.max())
    return float(exp[1]/exp.sum())

def load_net(path):
    net = cv2.dnn.readNetFromONNX(str(path))
    net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
    net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
    return net

class RecognitionEncoder:
    def __init__(self,path):
        self.net = load_net(path)
    def embedding(self,frame,row):
        self.net.setInput(recognition_blob(aligned_crop(frame,row)))
        output = self.net.forward()
        if output.shape!=(1,512):
            raise ValueError("Recognition output must be 1x512")
        return unit(output)

class PADEncoder:
    def __init__(self,path):
        self.net = load_net(path)
    def score(self,frame,row):
        self.net.setInput(pad_blob(pad_crop(frame,row)))
        return softmax_real(self.net.forward())

class Detector:
    def __init__(self,path,config=None):
        config = config or {}
        score,nms,top_k = float(config.get("score_threshold",0.9)),float(config.get("nms_threshold",0.3)),int(config.get("top_k",5000))
        if not (0<score<=1 and 0<nms<=1 and 1<=top_k<=10000):
            raise ValueError("Invalid detector settings")
        self.detector = cv2.FaceDetectorYN.create(str(path),"",(640,480),score,nms,top_k,
                                                 cv2.dnn.DNN_BACKEND_OPENCV,cv2.dnn.DNN_TARGET_CPU)
    def detect(self,frame):
        validate_frame(frame)
        self.detector.setInputSize((frame.shape[1],frame.shape[0]))
        _,rows = self.detector.detect(frame)
        return [] if rows is None else [face_row(row) for row in rows]

def geometry_reasons(frame,row,min_face_size):
    validate_frame(frame)
    try:
        value = face_row(row)
    except ValueError:
        return ["INVALID_DETECTION"]
    x,y,w,h = value[:4]
    reasons = []
    if min(w,h)<min_face_size:
        reasons.append("FACE_TOO_SMALL")
    if x<0 or y<0 or x+w>frame.shape[1] or y+h>frame.shape[0]:
        reasons.append("FACE_CLIPPED")
    points = value[4:14].reshape(5,2)
    if (np.any(points[:,0]<0) or np.any(points[:,0]>=frame.shape[1])
            or np.any(points[:,1]<0) or np.any(points[:,1]>=frame.shape[0])):
        reasons.append("LANDMARK_OUTSIDE_FRAME")
    try:
        alignment_matrix(points)
    except ValueError:
        reasons.append("DEGENERATE_LANDMARKS")
    return reasons

class Gallery:
    def __init__(self,data,expected_sha256):
        if (data.get("schema_version")!=1 or data.get("model_sha256")!=expected_sha256
                or data.get("preprocessing_id")!=PREPROCESSING_ID or data.get("dimensions")!=512):
            raise ValueError("Gallery must bind model SHA/preprocessing/512 dimensions")
        identities = data.get("identities")
        if not isinstance(identities,dict) or not identities:
            raise ValueError("Gallery empty: enroll explicitly, never use test images")
        if not set(identities).issubset({"NV001","NV002","NV003","NV004"}):
            raise ValueError("Only enrolled NV001..NV004 accepted")
        self.ids = sorted(identities)
        self.templates = np.stack([unit(identities[key]) for key in self.ids])
    def match(self,embedding,threshold,margin):
        scores = np.clip(self.templates@unit(embedding),-1.,1.)
        rank = np.argsort(-scores,kind="stable")
        best = float(scores[rank[0]])
        gap = best-float(scores[rank[1]]) if len(rank)>1 else 2.0
        ok = best>=threshold and gap>=margin and (len(rank)==1 or gap>1e-6)
        return {"identity":self.ids[rank[0]] if ok else None,"recognition_score":best,
                "margin":gap,"recognition_ok":bool(ok)}

def validated_thresholds(profile):
    values,result = profile.get("thresholds",{}),{}
    for name,lo,hi in (("recognition",-1.,1.),("recognition_margin",0.,2.),("pad",0.,1.)):
        value = values.get(name)
        if isinstance(value,bool) or not isinstance(value,(float,int)) or not math.isfinite(value) or not lo<=value<=hi:
            raise ValueError(f"Missing/invalid {name} threshold; requires separate C930e calibration, no automatic default")
        result[name]=float(value)
    return result

class VisionPipeline:
    """Single-worker stateful OpenCV pipeline, not thread-safe or attendance."""
    def __init__(self,profile_dict,base_dir):
        self.thresholds = validated_thresholds(profile_dict)
        models = verify_models(profile_dict,base_dir)
        if not profile_dict.get("gallery"):
            raise ValueError("Explicit model-bound gallery path required")
        path = resolve_path(profile_dict["gallery"],base_dir)
        self.gallery = Gallery(json.loads(path.read_text(encoding="utf-8-sig")),models["recognition"]["sha256"])
        self.min_face_size = float(profile_dict.get("quality",{}).get("min_face_size",80))
        if not math.isfinite(self.min_face_size) or self.min_face_size<=0:
            raise ValueError("min_face_size must be positive")
        self.detector = Detector(models["yunet"]["path"],profile_dict.get("detector"))
        self.recognizer = RecognitionEncoder(models["recognition"]["path"])
        self.pad = PADEncoder(models["pad"]["path"])
    def detect(self,frame):
        return self.detector.detect(frame)
    def analyze(self,frame,row):
        reasons = geometry_reasons(frame,row,self.min_face_size)
        result = {"identity":None,"recognition_score":None,"margin":None,"pad_score":None,
                  "recognition_ok":False,"pad_ok":False,"quality_ok":not reasons,
                  "quality_reasons":reasons,"crop_jpeg":b""}
        if reasons:
            return result
        result.update(self.gallery.match(self.recognizer.embedding(frame,row),self.thresholds["recognition"],self.thresholds["recognition_margin"]))
        result["pad_score"] = self.pad.score(frame,row)
        result["pad_ok"] = result["pad_score"]>=self.thresholds["pad"]
        ok,jpeg = cv2.imencode(".jpg",pad_crop(frame,row),[cv2.IMWRITE_JPEG_QUALITY,90])
        if not ok:
            raise RuntimeError("Private evidence encoding failed")
        result["crop_jpeg"] = jpeg.tobytes()
        return result

def self_check_models(manifest_dict,base_dir):
    """Synthetic compatibility only, never accuracy or device acceptance."""
    models = verify_models(manifest_dict,base_dir)
    frame = np.random.default_rng(20261010).integers(0,256,(480,640,3),dtype=np.uint8)
    row = np.r_[100.,100.,112.,112.,(TEMPLATE+(100,100)).ravel(),0.99]
    rows = Detector(models["yunet"]["path"]).detect(frame)
    embedding = RecognitionEncoder(models["recognition"]["path"]).embedding(frame,row)
    score = PADEncoder(models["pad"]["path"]).score(frame,row)
    return {"status":"SYNTHETIC_COMPATIBILITY_ONLY","models":models,"runtime":"OpenCV DNN CPU",
            "opencv":cv2.__version__,"recognition_output_shape":[1,int(embedding.size)],
            "recognition_norm":float(np.linalg.norm(embedding)),"pad_output_shape":[1,2],
            "synthetic_pad_score":score,"synthetic_detection_count":len(rows),
            "camera_opened":False,"dataset_used":False,"accuracy_measured":False,
            "pi4_measured":False,"attendance_allowed":False}
