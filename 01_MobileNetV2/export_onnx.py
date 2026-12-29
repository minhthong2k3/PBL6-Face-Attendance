"""Export only the encoder and verify OpenCV CPU numerically, never claim accuracy."""

import argparse
import copy
from pathlib import Path
import numpy as np
import torch
import onnx
import cv2
from model.common import require, read_json, sha256
from model.core import atomic_json, backbone
from model.pruning import replay_structure
from training.train import verified_best
from training.runtime import run_path, output_root


def export_checked(model, path, examples, label):
    path = Path(path)
    require(not path.exists(), "Export target already exists")
    cpu = copy.deepcopy(model).cpu().float().eval()
    examples = examples.cpu().float()
    with torch.no_grad():
        torch.onnx.export(
            cpu,
            examples[:1],
            str(path),
            opset_version=13,
            input_names=["images"],
            output_names=["embedding"],
            dynamo=False,
        )
    graph = onnx.load(str(path), load_external_data=False)
    onnx.checker.check_model(graph, full_check=True)
    require(all(n.domain in ("", "ai.onnx") for n in graph.graph.node), "Custom ONNX operator")
    require(
        not any(t.data_location == onnx.TensorProto.EXTERNAL for t in graph.graph.initializer),
        "External ONNX weights rejected",
    )
    cv2.setNumThreads(2)
    net = cv2.dnn.readNetFromONNX(str(path))
    net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
    net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
    max_error, min_cosine = 0.0, 1.0
    for example in examples:
        x = example[None].contiguous()
        with torch.no_grad():
            expected = cpu(x).numpy()
        net.setInput(x.numpy())
        actual = net.forward()
        require(actual.shape == (1, 512) and np.isfinite(actual).all(), "Bad ONNX embedding")
        np.testing.assert_allclose(actual, expected, rtol=0.003, atol=0.0005)
        cosine = float(np.sum(actual * expected) / (np.linalg.norm(actual) * np.linalg.norm(expected)))
        require(cosine > 0.9999, "OpenCV embedding cosine mismatch")
        max_error = max(max_error, float(np.max(np.abs(actual - expected))))
        min_cosine = min(min_cosine, cosine)
    report = {
        "status": "OPENCV_CPU_PARITY_PASS",
        "sample_kind": label,
        "model_sha256": sha256(path),
        "bytes": path.stat().st_size,
        "input": [1, 3, 112, 112],
        "output": [1, 512],
        "opset": 13,
        "precision": "FP32",
        "normalization": "(RGB/255-0.5)/0.5",
        "L2_normalization": "outside ONNX",
        "maximum_absolute_error": max_error,
        "minimum_cosine": min_cosine,
        "opencv": cv2.__version__,
        "Pi4_measured": False,
        "attendance_allowed": False,
        "warning": "Parity is numerical compatibility, not recognition quality",
    }
    atomic_json(path.with_suffix(".json"), report)
    return report


def export_models(root, name):
    cfg = read_json(root / "config.json")
    torch.set_num_threads(cfg["cpu_threads"])
    run = run_path(root, name)
    output = output_root(root) / "onnx" / name
    output.mkdir(parents=True, exist_ok=True)
    generator = torch.Generator().manual_seed(800)
    examples = torch.rand(4, 3, 112, 112, generator=generator) * 2 - 1
    results = {}
    for stage, filename in (
        ("scratch", "mobilenetv2_scratch.onnx"),
        ("recovery", "optimized_mobilenetv2_face.onnx"),
    ):
        payload, complete = verified_best(root, run, stage)
        model = backbone()
        if payload["pruning_manifest"]:
            model = replay_structure(model, payload["pruning_manifest"])
        model.load_state_dict(payload["model"], strict=True)
        model.eval()
        target = output / filename
        if target.exists():
            report = read_json(target.with_suffix(".json"))
            require(
                report.get("selected_checkpoint_sha256") == complete["best_sha256"]
                and report["model_sha256"] == sha256(target),
                "Existing export differs; never overwrite silently",
            )
        else:
            report = export_checked(
                model, target, examples, "synthetic numeric parity only; not quality evaluation"
            )
            report.update(
                selected_checkpoint_sha256=complete["best_sha256"],
                stage=stage,
                quality_gate_pass=complete.get("quality_gate_pass"),
                training_complete=True,
                test_evaluated=False,
            )
            atomic_json(target.with_suffix(".json"), report)
        results[stage] = report
    proof = output / "EXPORT_COMPLETE.json"
    summary = dict(
        status="OPENCV_CPU_PARITY_VERIFIED_TEST_PENDING",
        models=results,
        pi4_measured=False,
        attendance_allowed=False,
    )
    if proof.exists():
        require(read_json(proof) == summary, "Existing export metadata differs")
    else:
        atomic_json(proof, summary)
    print(f"ONNX models: {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", default="scratch_001")
    export_models(Path(__file__).resolve().parent, parser.parse_args().run)
