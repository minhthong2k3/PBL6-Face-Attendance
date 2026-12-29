"""Nhận diện 1:N trên bộ hỗn hợp trong báo cáo, với ảnh C930e và điện thoại.

Sử dụng đúng khuôn mặt mục tiêu YuNet đã duyệt và mô hình tối ưu đã xuất.
Chạy lại căn chỉnh, tạo thư viện, hiệu chỉnh trên A và đánh giá trên B.
"""
from pathlib import Path
import argparse
import collections
import hashlib
import json
import sys

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]
DATA = HERE / "du_lieu_ca_nhan"
MODEL = PROJECT / "01_MobileNetV2/results/onnx/scratch_001/optimized_mobilenetv2_face.onnx"
NAME = "SO_scratch_optimized"
sys.path.insert(0, str(HERE.parent))
from metrics import calibrate, evaluate


def read(path): return json.loads(path.read_text('utf-8-sig'))
def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()
def check(b,msg):
    if not b: raise ValueError(str(msg))
def write(path, data):
    with path.open('x',encoding='utf-8') as fp:
        json.dump(data,fp,ensure_ascii=False,indent=2,allow_nan=False)


TEMPLATE = np.array([[38.2946,51.6963],[73.5318,51.5014],[56.0252,71.7366],
                     [41.5493,92.3655],[70.7299,92.2041]], dtype=np.float64)


def alignment_matrix(points):
    """Least-squares similarity (Umeyama), same 5-point target as OpenCV SFace.

    No RANSAC, no random alignment. Source: OpenCV face_recognize.cpp target.
    """
    points = np.asarray(points, dtype=np.float64)
    if points.shape != (5,2) or not np.isfinite(points).all():
        raise ValueError('Need five finite landmarks in YuNet order')
    source_mean, target_mean = points.mean(0), TEMPLATE.mean(0)
    a, b = points-source_mean, TEMPLATE-target_mean
    variance = (a*a).sum()/5
    if variance < 1e-8 or np.linalg.matrix_rank(a) < 2:
        raise ValueError('Degenerate landmarks')
    u, s, vt = np.linalg.svd(b.T @ a / 5)
    sign = np.ones(2)
    if np.linalg.det(u @ vt) < 0:
        sign[-1] = -1
    rotation = (u * sign) @ vt
    scale = float(s @ sign / variance)
    return np.column_stack((scale*rotation, target_mean-scale*rotation @ source_mean))


def align_crop(bgr, face):
    face = np.asarray(face, dtype=np.float64).reshape(-1)
    if face.shape != (15,):
        raise ValueError('Expected YuNet face row with five landmarks')
    return cv2.warpAffine(bgr, alignment_matrix(face[4:14].reshape(5,2)), (112,112),
                          flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)


class Encoder:
    def __init__(self, path):
        self.net = cv2.dnn.readNetFromONNX(str(path))
        self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
        self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)

    def __call__(self, image):
        check(image.dtype == np.uint8 and image.shape == (112, 112, 3), "Invalid BGR crop")
        blob = cv2.dnn.blobFromImage(image, 1/127.5, (112, 112), (127.5,)*3, swapRB=True)
        self.net.setInput(np.ascontiguousarray(blob))
        result = self.net.forward().reshape(-1)
        check(result.shape == (512,) and np.isfinite(result).all() and np.linalg.norm(result) >= 1e-9,
              "Invalid face embedding")
        return result / np.linalg.norm(result)


def load(stage, protocol, prior):
    """Đọc đúng các ảnh đã chọn và kiểm tra trùng lặp giữa các tập."""
    path = DATA / (stage + ".jsonl")
    check(sha(path) == protocol["manifests"][path.name], path)
    data = []
    ids, sources, decoded, crops = set(), set(), set(), set()
    for line in path.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        rid = r["id"]
        check(rid not in ids, ("duplicate id", rid))
        ids.add(rid)
        fn = (DATA / r["image_path"]).resolve(strict=True)
        check(fn.is_relative_to(DATA / stage) and sha(fn) == r["image_sha256"], fn)
        sources.add(r["source_sha256"])
        pic = cv2.imdecode(np.frombuffer(fn.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
        check(pic is not None, fn)
        decoded.add(hashlib.sha256(pic.tobytes()).hexdigest())
        if stage == "enrollment" and not r["enrollment_candidate_valid_geometry"]:
            continue
        crop = None
        if r["target_face_index"] is not None:
            crop = align_crop(pic, r["yunet_face"])
            digest = hashlib.sha256(crop.tobytes()).hexdigest()
            check(digest == r["crop_pixels_sha256"], ("alignment mismatch", rid))
            crops.add(digest)
        row = {k: r[k] for k in ("id", "kind", "known_identity", "person_folder", "capture_device")}
        row["status"] = "SCORED" if crop is not None else "UNSCORED"
        row["in_c930e"] = r["capture_device"] != "phone"
        row["in_mixed"] = True
        data.append((row, crop))
    current = (sources, decoded, crops)
    for other, hashes in prior.items():
        for a, b in zip(current, hashes):
            check(a.isdisjoint(b), ("overlap", stage, other))
    prior[stage] = current
    return data


def labeled(rows):
    ok = [r for r in rows if r["status"] == "SCORED"]
    return ok, [int(r["known_identity"] is not None) for r in ok], [r["score"] for r in ok]


def rec_summary(rows,t):
    scope=rows; ok,y,s=labeled(rows)
    m=evaluate(y,s,t)
    known=[r for r in ok if r['kind']=='real']; unknown=[r for r in ok if r['kind']=='unknown_image']
    correct=sum(r['top1']==r['known_identity'] and r['score']>=t for r in known)
    wrong=sum(r['top1']!=r['known_identity'] and r['score']>=t for r in known)
    rejected=sum(r['score']<t for r in known)
    unknown_rejected=sum(r['score']<t for r in unknown)
    return dict(binary_knownness_not_identity=m,total=len(scope),scored=len(ok),unscored=len(scope)-len(ok),
        known_total=sum(r['kind']=='real' for r in scope),known_scored=len(known),
        known_correct_accepted=correct,known_wrong_identity_accepted=wrong,known_rejected=rejected,
        known_correct_accept_rate=correct/len(known),known_top1_no_threshold=sum(r['top1']==r['known_identity'] for r in known)/len(known),
        unknown_total=sum(r['kind']=='unknown_image' for r in scope),unknown_scored=len(unknown),
        unknown_false_accept=len(unknown)-unknown_rejected,unknown_correct_rejected=unknown_rejected,
        identity_decision_accuracy_conditional=(correct+unknown_rejected)/len(ok),
        per_person={who:dict(n=len(z),accepted_correct=sum(r['top1']==who and r['score']>=t for r in z),wrong_identity=sum(r['top1']!=who and r['score']>=t for r in z),rejected=sum(r['score']<t for r in z)) for who in ['NV001','NV002','NV003','NV004'] if (z:=[r for r in known if r['person_folder']==who])})

def summarize(rows,t):
    d=rec_summary(rows,t)
    bad=collections.Counter()
    strangers=collections.defaultdict(collections.Counter)
    for r in rows:
        if r['kind']!='unknown_image': continue
        group=r['person_folder']
        if r['status']!='SCORED': strangers[group]['unscored']+=1
        elif r['score']>=t:
            bad[r['top1']]+=1
            strangers[group]['accepted']+=1
        else: strangers[group]['rejected']+=1
    d.update(false_accept_by_top1=bad,unknown_groups=strangers)
    return d


def score(encoder,centers,data):
    labels=sorted(centers)
    matrix=np.asarray([centers[n] for n in labels],dtype=np.float32)
    rows=[]
    for row,crop in data:
        r=dict(row)
        if crop is not None:
            v=matrix@encoder(crop)
            top=int(np.argmax(v))
            r.update(top1=labels[top],score=float(v[top]))
        rows.append(r)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=HERE / "lan_moi")
    out = parser.parse_args().out.resolve()
    cv2.setNumThreads(2)
    cv2.ocl.setUseOpenCL(False)
    protocol = read(HERE / "scratch_001/protocol.json")
    check(sha(MODEL) == protocol["onnx_sha256"], "Unexpected ONNX")
    encoder = Encoder(MODEL)
    prior = {}
    en = load("enrollment", protocol, prior)
    counts = collections.Counter(row["person_folder"] for row, pic in en)
    check(counts == protocol["enrollment"] and sum(counts.values()) == 189, counts)
    centers = {}
    for who in sorted(counts):
        v = np.mean(np.stack([encoder(pic) for row, pic in en if row["person_folder"] == who]), axis=0)
        centers[who] = v / np.linalg.norm(v)
    digest = hashlib.sha256(np.stack(list(centers.values())).tobytes()).hexdigest()
    out.mkdir(parents=True, exist_ok=False)
    write(out / "protocol.json", dict(onnx_sha256=sha(MODEL), gallery_sha256=digest,
          gallery_matches_reference=digest == protocol["gallery_sha256"], enrollment=counts,
          mixed=protocol["mixed"], manifests=protocol["manifests"],
          opencv=cv2.__version__, numpy=np.__version__, script=sha(__file__)))
    summary = {}
    lock = out / "THRESHOLDS_LOCKED.json"
    for stage in ("A_calibration", "B_test"):
        if stage == "B_test":
            check(sha(lock) == signature and sha(MODEL) == protocol["onnx_sha256"], "Changed lock or model")
            threshold = read(lock)["threshold"]
        rows = score(encoder, centers, load(stage, protocol, prior))
        scores_path = out / f"{stage}__{NAME}.json"
        write(scores_path, rows)
        ok, y, scores = labeled(rows)
        check(len(rows) == (199 if stage == "A_calibration" else 200) and sum(y) == 80, stage)
        if stage == "A_calibration":
            threshold = calibrate(y, scores, .01)["threshold"]
            write(lock, dict(locked_before_B=True, threshold=threshold, A_scores_sha256=sha(scores_path),
                             protocol_sha256=sha(out / "protocol.json")))
            signature = sha(lock)
        stats = summarize(rows, threshold)
        summary[stage] = {NAME: {"mixed": stats}}
        print(stage, "threshold", threshold, "scored", len(ok), "accuracy",
              stats["identity_decision_accuracy_conditional"])
    write(out / "results.json", summary)


if __name__ == "__main__":
    main()
