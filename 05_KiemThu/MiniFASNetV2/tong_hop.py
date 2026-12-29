"""Tái tính các chỉ số trong báo cáo từ điểm xác thực, CelebA-Spoof và C930e.

Mặc định đọc kết quả gốc. Với kết quả chạy lại, dùng --input lan_chay/pad_002.
Thêm --csv <tệp mới> để xuất bảng tổng hợp.
"""
import argparse
import csv
import hashlib
import json
from pathlib import Path

import numpy as np
import metrics as m

HERE = Path(__file__).resolve().parent
TRAINING = HERE.parents[1] / "02_MiniFASNetV2"
dataset = TRAINING / "dataset"


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check(ok, message):
    if not ok:
        raise ValueError(message)


def validation():
    folder = TRAINING / "results/logs/pad_002"
    epoch = read(folder / "summary.json")["best_epoch"]
    history = read(folder / "history.json")
    chosen = next(r for r in history if r["epoch"] == epoch)["validation_operating_point"]
    with np.load(folder / "best_val_scores.npz", allow_pickle=False) as scores:
        r = metric(scores["labels"], scores["scores"].astype(np.float64), chosen["threshold"])
    check(chosen["confusion_matrix"] == r["confusion_matrix"], "Sai kết quả xác thực")
    precision = r["tp"] / (r["tp"] + r["fp"])
    recall = r["tp"] / (r["tp"] + r["fn"])
    f1 = 2 * precision * recall / (precision + recall)
    print(f'Validation, epoch {epoch} | accuracy {r["accuracy"]:.2%} | APCER {r["apcer"]:.3%} | '
          f'BPCER {r["bpcer"]:.3%} | ACER {r["acer"]:.3%} | F1 {f1:.2%} | '
          f'precision {precision:.2%} | recall {recall:.2%} | AUC {r["auc"]:.5f}')


def metric(y,s,t):
    r=m.evaluate(y,s,t)
    (tn,fp),(fn,tp)=r['confusion_matrix']
    r.update(tn=tn,fp=fp,fn=fn,tp=tp,correct=tn+tp,total=len(y),apcer=r['far'],bpcer=r['frr'])
    # Independent binary decision count before reporting ratios.
    check(int(((s>=t)==y).sum())==r['correct'],'count mismatch')
    return r

def load_public(out,split,t):
    folder=out/split
    complete=read(folder/'COMPLETE.json')
    check(complete['split']==split and complete['status']=='COMPLETE','not done')
    check(complete['threshold_lock_sha256']==sha(out/'calibration/threshold_lock.json'),'lock')
    saved=read(folder/'B0_scratch_metrics.json')
    with np.load(folder/'B0_scratch_scores.npz',allow_pickle=False) as data:
        y,s=data['labels'],data['scores']
    check(complete['images']==len(s) and np.all((s>=0)&(s<=1)),'invalid scores')
    with (dataset/'manifests'/f'{split}.csv').open(encoding='utf-8-sig',newline='') as f:
        kinds=np.array([r['spoof_type_name'] for r in csv.DictReader(f)])
    check(np.array_equal(y,kinds=='Live'),'class mapping')
    a=metric(y,s,t)
    for key in ('threshold','confusion_matrix','accuracy','apcer','bpcer','acer','auc','eer_descriptive'):
        check(a[key]==saved[key],f'{key} mismatch')
    per_kind={}
    for k in np.unique(kinds):
        if k=='Live': continue
        v=s[kinds==k]
        count=int((v>=t).sum())
        check(saved['apcer_by_attack'][k]['apcer']==count/len(v),'group error')
        per_kind[str(k)]=count
    check(sum(per_kind.values())==a['fp'],'spoof subtotal')
    return a,metric(y,s,0.7)

def aggregate(out, csv_path):
    cam = out / 'c930e_B'
    locked=read(out/'calibration/threshold_lock.json')
    check(locked['created_before_test'] and locked['split']=='calibration','threshold provenance')
    threshold=locked['thresholds']['B0_scratch']
    camera_t=read(cam/'protocol.json')['fixed_real_threshold']
    check(camera_t==0.7,'camera threshold')
    cal,cal7=load_public(out,'calibration',threshold)
    tst,tst7=load_public(out,'test',threshold)
    check(cal['fp']<=cal['negatives']//100,'calibration budget')
    frames=[json.loads(s) for s in (cam/'B_test__pad_002.jsonl').read_text(encoding='utf-8').splitlines()]
    scored=[f for f in frames if f['status']=='SCORED']
    y=np.array([f['label'] for f in scored])
    s=np.array([f['score'] for f in scored])
    c,c7=metric(y,s,threshold),metric(y,s,camera_t)
    cm=read(cam/'metrics.json')
    check(c7['accuracy']==cm['all']['accuracy'] and len(scored)+cm['all']['unscored']==len(frames),'coverage')
    expected = sha(TRAINING/"results/onnx/pad_002/minifasnetv2_baseline.onnx")
    check(expected == read(cam / "protocol.json")["model"]["sha256"] ==
          next(v for k,v in read(out / "test/models.json")["training"].items() if k.endswith(".onnx")),
          "Sai mô hình")
    row_data = {"calibration": {"locked": cal, "fixed_07": cal7},
                "test": {"locked": tst, "fixed_07": tst7},
                "c930e_B": {"locked": c, "fixed_07": c7}}
    for label, r in (("Calibration", cal), ("CelebA-Spoof", tst), ("C930e", c7)):
        print(f'{label} | threshold {r["threshold"]:.10g} | {r["correct"]}/{r["total"]} '
              f'= {r["accuracy"]:.2%} | matrix {r["confusion_matrix"]}')
    if csv_path is None:
        return
    with csv_path.open("x", encoding="utf-8-sig", newline="") as f:
        cols=['threshold','total','tn','fp','fn','tp','correct','accuracy','apcer','bpcer','acer','balanced_accuracy','auc','eer_descriptive']
        w=csv.writer(f)
        w.writerow(['split','threshold_rule',*cols])
        for split,rows in row_data.items():
            for key,v in rows.items(): w.writerow([split,key,*[v[col] for col in cols]])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=HERE / "results")
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    validation()
    aggregate(args.input.resolve(), args.csv)
