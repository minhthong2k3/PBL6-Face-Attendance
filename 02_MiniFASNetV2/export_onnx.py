"""Xuất mô hình hai lớp, kiểm tra sai lệch giữa PyTorch, OpenCV và ONNX Runtime."""

from pathlib import Path
import json

import cv2
import numpy as np
import onnx
import onnxruntime as ort
import torch
from torch import nn

from model.model import model_contract
from training.train import sha256


def _softmax(logits):
    logits = np.asarray(logits, dtype=np.float64)
    exp = np.exp(logits - logits.max(axis=-1, keepdims=True))
    return exp / exp.sum(axis=-1, keepdims=True)


def inference_macs(model):
    """Conv/linear MACs at batch 1; excludes BN/PReLU/FFT etc."""
    total = [0]
    hooks = []

    def counter(layer, inputs, output):
        if isinstance(layer, (nn.Conv2d, nn.Conv1d)):
            kernel = int(np.prod(layer.kernel_size))
            total[0] += output.numel() * layer.in_channels // layer.groups * kernel
        elif isinstance(layer, nn.Linear):
            total[0] += output.numel() * layer.in_features

    for layer in model.modules():
        if isinstance(layer, (nn.Conv2d, nn.Conv1d, nn.Linear)):
            hooks.append(layer.register_forward_hook(counter))
    try:
        with torch.no_grad():
            model.eval()(torch.zeros(1, 3, 80, 80))
    finally:
        for hook in hooks:
            hook.remove()
    return {
        "conv_linear_macs_batch1": total[0],
        "conv_linear_flops_2_per_mac": 2 * total[0],
        "scope": "classifier executed Conv2d/Conv1d/Linear only; excludes FT, BN, PReLU, pooling, sigmoid, multiply, reshape",
    }


def _parity_samples(images=None, seed=42):
    # Nontrivial synthetic extrema and random inputs detect operator/color/scale
    # mistakes; real crop samples can be supplied independently (train/val only).
    rng = np.random.default_rng(seed)
    samples = [np.zeros((1, 3, 80, 80), np.float32), np.full((1, 3, 80, 80), 255, np.float32)]
    samples += [
        rng.integers(0, 256, (1, 3, 80, 80), dtype=np.uint8).astype(np.float32) for _ in range(14)
    ]
    real_paths = []
    for path in images or []:
        path = Path(path)
        image = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if image is None or image.shape != (80, 80, 3):
            raise ValueError(f"Parity crop must be readable 80x80 BGR: {path}")
        samples.append(np.ascontiguousarray(image.transpose(2, 0, 1)[None], dtype=np.float32))
        real_paths.append({"path": str(path), "sha256": sha256(path)})
    return samples, real_paths


def export_and_verify(
    model, output_dir, status="TRAINED_EXPORT_PARITY_ONLY", images=None, checkpoint=None
):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=False)
    model = model.cpu().eval()
    torch.set_num_threads(2)
    cv2.setNumThreads(2)
    out = output_dir / f"minifasnetv2_{model.variant}.onnx"
    contract = model_contract(model)
    samples, real_paths = _parity_samples(images, model.seed)
    torch.onnx.export(
        model,
        torch.from_numpy(samples[2]),
        str(out),
        export_params=True,
        opset_version=13,
        do_constant_folding=True,
        input_names=["images"],
        output_names=["logits"],
        dynamic_axes=None,
        dynamo=False,
    )
    graph = onnx.load(str(out))
    onnx.checker.check_model(graph)
    assert len(graph.graph.output) == 1, "Export contains extra auxiliary output"
    assert not any("ft_head" in node.name for node in graph.graph.node), (
        "FT branch leaked into inference"
    )
    net = cv2.dnn.readNetFromONNX(str(out))
    net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
    net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    session = ort.InferenceSession(str(out), sess_options=options, providers=["CPUExecutionProvider"])
    rows = []
    with torch.no_grad():
        for index, sample in enumerate(samples):
            expected = model(torch.from_numpy(sample)).numpy()
            net.setInput(sample)
            actual = net.forward()
            ort_out = session.run(None, {"images": sample})[0]
            if actual.shape != (1, 2) or not all(
                np.isfinite(value).all() for value in (expected, actual, ort_out)
            ):
                raise AssertionError(f"Nonfinite or invalid parity output at sample {index}")
            rows.append(
                {
                    "sample": index,
                    "opencv_logits_max_abs": float(np.max(np.abs(actual - expected))),
                    "opencv_probability_max_abs": float(
                        np.max(np.abs(_softmax(actual) - _softmax(expected)))
                    ),
                    "ort_logits_max_abs": float(np.max(np.abs(ort_out - expected))),
                    "ort_probability_max_abs": float(
                        np.max(np.abs(_softmax(ort_out) - _softmax(expected)))
                    ),
                }
            )
    parity = {key: max(row[key] for row in rows) for key in rows[0] if key != "sample"}
    passed = (
        parity["opencv_logits_max_abs"] <= 1e-3
        and parity["ort_logits_max_abs"] <= 1e-3
        and parity["opencv_probability_max_abs"] <= 1e-4
        and parity["ort_probability_max_abs"] <= 1e-4
    )
    report = {
        "status": status if passed else "NUMERICAL_PARITY_FAILED",
        "parity_pass": passed,
        "model_contract": contract,
        "onnx_path": out.name,
        "onnx_sha256": sha256(out),
        "onnx_bytes": out.stat().st_size,
        "opset": 13,
        "batch_fixed": 1,
        "training_auxiliary_exported": False,
        "parity_samples": len(samples),
        "real_crop_inputs": real_paths,
        "parity_maxima": parity,
        "parity_rows": rows,
        "checkpoint_path": str(checkpoint) if checkpoint else None,
        "checkpoint_sha256": sha256(checkpoint) if checkpoint else None,
        "versions": {
            "torch": torch.__version__,
            "opencv": cv2.__version__,
            "onnx": onnx.__version__,
            "onnxruntime": ort.__version__,
        },
        "complexity": inference_macs(model),
        "deployment_allowed": False,
        "limitations": [
            "Parity is numerical compatibility, not PAD accuracy.",
            "Threshold requires independent calibration; C930e and Pi4 not validated here.",
            "Synthetic-input parity alone is a preflight, not final trained-model validation.",
        ],
    }
    (output_dir / "model_manifest.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    if not passed:
        raise AssertionError(f"ONNX parity failed; see {output_dir / 'model_manifest.json'}")
    return report
