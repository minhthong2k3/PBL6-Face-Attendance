"""Đánh giá MiniFASNetV2 trên 24 video C930e của lượt B ở ngưỡng 0,7.

Chỉ số khung và hộp YuNet mục tiêu được chốt từ lần rà soát gốc.
Tách lại từng khung từ video, kiểm tra pixel và tính lại điểm bằng ONNX.
Giữ cả 45 khung không có mục tiêu trong tệp điểm, loại chúng khỏi mẫu số.
"""
import argparse
import time
from itertools import groupby
import cv2
import numpy as np
from collections import Counter
from pathlib import Path
import hashlib
import json
import sys
import csv
from datetime import datetime, timezone

def check(ok, msg):
    if not ok:
        raise RuntimeError(msg)

def read(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))

def sha(p):
    with p.open("rb") as handle:
        return hashlib.file_digest(handle,"sha256").hexdigest()


HERE = Path(__file__).resolve().parents[1]
PROJECT = HERE.parents[1]
DATA = HERE / "C930e"
VISION = PROJECT / "03_RaspberryPi/attendance_app/vendor/attendance_tracking/vision.py"
PHONE_KINDS = {"real", "phone_photo", "phone_replay"}

def write(p, value):
    with Path(p).open('x', encoding='utf-8') as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write('\n')

def metric(samples, threshold):
    valid = [r for r in samples if r['status'] == 'SCORED']
    tp = sum(r['label'] == 1 and r['score'] >= threshold for r in valid)
    tn = sum(r['label'] == 0 and r['score'] < threshold for r in valid)
    p = sum(r['label'] == 1 for r in valid)
    n = len(valid)-p
    return dict(threshold=threshold, real_count=p, spoof_count=n,
                real_accepted=tp, real_rejected=p-tp, spoof_rejected=tn, spoof_accepted=n-tn,
                real_recall=tp/p if p else None, spoof_recall=tn/n if n else None,
                balanced_accuracy=(tp/p+tn/n)/2 if p and n else None,
                accuracy=(tp+tn)/len(valid) if valid else None,
                APCER=(n-tn)/n if n else None, BPCER=(p-tp)/p if p else None,
                unscored=len(samples)-len(valid), total=len(samples))

def summaries(samples, threshold):
    def groups(field):
        keys = sorted({r[field] for r in samples})
        return {k:metric([r for r in samples if r[field]==k],threshold) for k in keys}
    phone = [r for r in samples if r['kind'] in PHONE_KINDS]
    eligible = [r for r in samples if r['status']=='SCORED' and not r['geometry64_reasons']]
    by_source = groups('source')
    rr = [v['real_recall'] for v in by_source.values() if v['real_recall'] is not None]
    sr = [v['spoof_recall'] for v in by_source.values() if v['spoof_recall'] is not None]
    return dict(all=metric(samples,threshold), phone_only=metric(phone,threshold),
                by_person=groups('person_folder'), by_kind=groups('kind'), by_source=by_source,
                geometry64_eligible=metric(eligible,threshold),
                clip_macro_BA=(sum(rr)/len(rr)+sum(sr)/len(sr))/2 if rr and sr else None)

def sample_indices(count, samples):
    if count < samples or samples < 1:
        raise ValueError('Insufficient video frames for fixed sampling.')
    values = np.rint(np.linspace(.05*(count-1), .95*(count-1), samples)).astype(int).tolist()
    if len(set(values)) != samples:
        raise ValueError('Duplicate sample index')
    return values


def frames(manifest):
    for name, entries in groupby(manifest, key=lambda r: r['source']):
        video = cv2.VideoCapture(str(DATA / name))
        try:
            check(video.isOpened(), f"Cannot open {name}")
            entries = list(entries)
            total = int(video.get(cv2.CAP_PROP_FRAME_COUNT))
            check(sample_indices(total, 20) == [r["frame_index"] for r in entries],
                  "Wrong sample indices for " + name)
            cursor = 0
            for r in entries:
                check(r['frame_index'] >= cursor, f"Unsorted frame {r['id']}")
                while cursor < r['frame_index']:
                    check(video.grab(), f"Missing video frame {r['id']}")
                    cursor += 1
                ok, frame = video.read()
                check(ok, f"Cannot decode {r['id']}")
                cursor += 1
                digest = hashlib.sha256(str(frame.shape).encode() + frame.tobytes()).hexdigest()
                check(digest == r['pixels_sha256'], f"Frame pixel mismatch {r['id']}")
                yield r, frame
        finally:
            video.release()


def infer(out, split, model, manifest, vision, detector):
    net = vision.load_net(PROJECT / model['path'])
    result = []
    crop_equal = 0
    started = time.perf_counter()
    path = out/f'{split}__{model["name"]}.jsonl'
    with path.open('x',encoding='utf-8') as f:
        for r, frame in frames(manifest):
            q = {k:r[k] for k in ('id','kind','person_folder','source','frame_index','capture_device')}
            q.update(label=r['expected_clip_pad_label'],status='UNSCORED',reason=r.get('reason'),
                     target_face_index=r['target_face_index'])
            index = r['target_face_index']
            if detector:
                faces = detector.detect(frame)
                if index is None:
                    check(not faces, f"Unexpected detection: {r['id']}")
                else:
                    check(index < len(faces), f"Missing target: {r['id']}")
            if index is not None:
                row = faces[index] if detector else np.asarray(r['yunet_face'], dtype=np.float64)
                runtime_crop = vision.pad_crop(frame, row)
                digest = hashlib.sha256(runtime_crop.tobytes()).hexdigest()
                if digest != r['crop_pixels_sha256']:
                    raise ValueError(f'Runtime crop parity failed: {r["id"]}')
                crop_equal += 1
                net.setInput(vision.pad_blob(runtime_crop))
                score = vision.softmax_real(net.forward())
                if not np.isfinite(score) or not 0<=score<=1: raise ValueError('Invalid real score')
                q.update(status='SCORED',score=score,reason=None,
                         quality_issues=r.get('quality_issues',[]),
                         geometry64_reasons=vision.geometry_reasons(frame,row,64))
            result.append(q)
            f.write(json.dumps(q,ensure_ascii=False,allow_nan=False)+'\n')
    verification = dict(split=split,model=model['name'],scored=crop_equal,total=len(result),
                 all_runtime_crops_pixel_identical_to_reviewed_crops=True,
                 elapsed_including_io_seconds=time.perf_counter()-started,
                 coverage_by_kind={k:dict(total=sum(x['kind']==k for x in result),
                     scored=sum(x['kind']==k and x['status']=='SCORED' for x in result)) for k in sorted({x['kind'] for x in result})},
                 unscored_reasons=dict(Counter(x['reason'] for x in result if x['status']!='SCORED')),
                 geometry64_exclusions=dict(Counter(reason for x in result for reason in x.get('geometry64_reasons',[]))))
    write(out/f'{split}__{model["name"]}__verification.json',verification)
    print(json.dumps(verification,ensure_ascii=False),flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=HERE / "lan_chay/pad_002/c930e_B")
    parser.add_argument("--redetect", action="store_true",
                        help="Chạy lại YuNet và kiểm tra từng vùng cắt so với dữ liệu gốc.")
    args = parser.parse_args()
    out = args.output.resolve()
    res = PROJECT / "02_MiniFASNetV2/results"
    check(sha(VISION) == "606fbdff50c0fa71fa322f943637a4f9020040d3f633331fcc217341bf33cb78", "Changed Pi4 preprocessing")
    sys.path.insert(0, str(VISION.parent))
    import vision
    cv2.setNumThreads(2)
    cv2.ocl.setUseOpenCL(False)
    detector = None
    if args.redetect:
        yunet = PROJECT / "03_RaspberryPi/models/yunet_2023mar.onnx"
        check(sha(yunet) == "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
              "Wrong detector model")
        detector = vision.Detector(yunet)
    net=res/'onnx/pad_002/minifasnetv2_baseline.onnx'
    meta=read(net.parent/'model_manifest.json')
    summary=read(res/'logs/pad_002/summary.json')
    check(meta['parity_pass'] and meta['onnx_sha256']==sha(net),'Invalid model')
    check(summary['best_checkpoint_sha256']==meta['checkpoint_sha256']==sha(res/'checkpoints/pad_002/best.pt'),'Invalid checkpoint')
    model={'name':'pad_002','path':net.relative_to(PROJECT).as_posix(),'sha256':sha(net),'adapter':'pad2'}
    split='B_test'
    threshold=0.7
    man = DATA / "B_test.jsonl"
    check(sha(man) == "e574a7a6c71fbc4ce8bf7bbcecb986bd35ab51657a1c45d95b25ecfa060811b3", "Changed frame selection")
    data = [json.loads(line) for line in man.read_text(encoding="utf-8").splitlines()]
    check(len(data)==len({r['id'] for r in data})==480,'Unexpected frames')
    clips=Counter(r['source'] for r in data)
    check(len(clips)==24 and set(clips.values())=={20} and len({r['person_folder'] for r in data})==4,'Unexpected clips')
    sources={}
    for r in data:
        check(r['capture_device'] in ('C930e','C930e_user_confirmed'),'Wrong camera or split')
        check(int(r['kind']=='real')==r['expected_clip_pad_label'],'Wrong label')
        source=(DATA/r['source']).resolve(strict=True)
        check(source.is_relative_to(DATA) and r['source_sha256']==sources.setdefault(source,r['source_sha256']),'Invalid video')
    for source,h in sources.items(): check(sha(source)==h, f'Changed source video {source}')
    print('Verified source videos:',len(sources),flush=True)
    out.mkdir(parents=True,exist_ok=False)
    write(out/'protocol.json',dict(model=model,best_epoch=summary['best_epoch'],split=split,
        fixed_real_threshold=threshold,rule="softmax(logits)[1] >= threshold",scoring_unit="reviewed detected target frame",
        source_videos=len(sources),manifest_sha256=sha(man),runtime_vision_sha256=sha(VISION),
        fixed_before_inference=True,previously_observed=True,hardware='Windows CPU',opencv=cv2.__version__,numpy=np.__version__,
        input='80x80 BGR float32 [0,255] edge-shift 2.7', frame_selection="YuNet redetection" if detector else "frozen reviewed YuNet candidates"))
    samples=infer(out,split,model,data,vision,detector)
    metrics=summaries(samples,threshold)
    g=metrics['all']
    g['ACER']=(g['APCER']+g['BPCER'])/2
    write(out/'metrics.json',metrics)
    with (out/'by_kind.csv').open('x',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f)
        w.writerow(['Tình huống','Tổng khung','Có điểm','Thiếu mục tiêu','Dự đoán REAL','Dự đoán SPOOF','Đúng','Tỷ lệ đúng'])
        for name,v in list(metrics['by_kind'].items())+[('ALL',g)]:
            w.writerow([name,v['total'],v['total']-v['unscored'],v['unscored'],v['real_accepted']+v['spoof_accepted'],
                v['real_rejected']+v['spoof_rejected'],v['real_accepted']+v['spoof_rejected'],v['accuracy']])
    scores=out/'B_test__pad_002.jsonl'
    write(out/'COMPLETE.json',dict(status='COMPLETE',scores_sha256=sha(scores),metrics_sha256=sha(out/'metrics.json'),
        protocol_sha256=sha(out/'protocol.json'),finished_utc=datetime.now(timezone.utc).isoformat()))
    print(json.dumps(g),flush=True)
    print(out)
if __name__=='__main__': main()
