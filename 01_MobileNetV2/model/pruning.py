"""Dependency-aware pruning only inside expansion blocks; replayable structure."""

from __future__ import annotations

import copy
import math
import importlib.metadata
import torch
import torch_pruning as tp

from .common import require
from .vendor.yakhyo.mobilenetv2 import InvertedResidual


def expansion_blocks(model):
    return [
        (name, block)
        for name, block in model.named_modules()
        if isinstance(block, InvertedResidual) and len(block.conv) == 4
    ]


def block_contract(block):
    return (
        block.conv[0][0].in_channels,
        block.conv[2].out_channels,
        block.stride,
        block.use_res_connect,
    )


def validate_group(group, block):
    allowed = {
        block.conv[0][0],
        block.conv[0][1],
        block.conv[0][2],
        block.conv[1][0],
        block.conv[1][1],
        block.conv[1][2],
        block.conv[2],
    }
    for dep, _ in group:
        module = dep.target.module
        # PyTorch 2.13 exposes a channel-weight reshape behind each PReLU.
        # Permit ONLY these parameterless nodes directly reached from our PReLUs.
        if isinstance(module, tp.ops._ReshapeOp) and dep.source.module in (
            block.conv[0][2],
            block.conv[1][2],
        ):
            continue
        require(module in allowed, f"Pruning dependency escaped expansion block: {module}")
        if module is block.conv[2]:
            require(
                dep.handler == tp.prune_conv_in_channels, "Must preserve block projection output width"
            )


def apply_indices(model, name, indices):
    blocks = dict(expansion_blocks(model))
    require(name in blocks, "Unknown/disallowed prune root")
    block = blocks[name]
    root = block.conv[0][0]
    require(
        isinstance(indices, list)
        and indices
        and all(type(i) is int and 0 <= i < root.out_channels for i in indices)
        and len(set(indices)) == len(indices)
        and len(indices) < root.out_channels,
        "Invalid removed channel indices",
    )
    external = block_contract(block)
    model.eval().requires_grad_(True)
    with torch.enable_grad():
        graph = tp.DependencyGraph().build_dependency(model, example_inputs=torch.zeros(1, 3, 112, 112))
    group = graph.get_pruning_group(root, tp.prune_conv_out_channels, idxs=indices)
    validate_group(group, block)
    require(graph.check_pruning_group(group), "Invalid dependency group")
    group.prune()
    require(block_contract(block) == external, "Changed block external contract")
    width = block.conv[0][0].out_channels
    depthwise = block.conv[1][0]
    require(
        depthwise.in_channels == depthwise.out_channels == depthwise.groups == width
        and block.conv[2].in_channels == width,
        "Broken depthwise/projection shape",
    )


def prune_student(teacher, fraction=0.1, round_to=8):
    require(0 < fraction <= 0.3, "Initial supported pruning range is (0,0.3]")
    require(type(round_to) is int and round_to >= 1, "Invalid channel rounding")
    require(importlib.metadata.version("torch-pruning") == "1.6.1", "Use locked Torch-Pruning 1.6.1")
    student = copy.deepcopy(teacher).cpu().eval().requires_grad_(True)
    protected_before = {
        k: v.clone()
        for k, v in student.state_dict().items()
        if k.startswith(("features.0.", "features.1.", "features.18.", "output_layer."))
    }
    manifest = {
        "format_version": 1,
        "architecture": "yakhyo_mobilenetv2_512",
        "torch_pruning_version": "1.6.1",
        "fraction_requested": fraction,
        "round_to": round_to,
        "importance": "group_magnitude_L2",
        "steps": [],
    }
    importance = tp.importance.GroupMagnitudeImportance(p=2)
    for name, block in expansion_blocks(student):
        root = block.conv[0][0]
        original = root.out_channels
        keep = min(original, max(round_to, math.ceil(original * (1 - fraction) / round_to) * round_to))
        remove = original - keep
        if remove == 0:
            continue
        with torch.enable_grad():
            graph = tp.DependencyGraph().build_dependency(
                student, example_inputs=torch.zeros(1, 3, 112, 112)
            )
        all_group = graph.get_pruning_group(root, tp.prune_conv_out_channels, idxs=list(range(original)))
        validate_group(all_group, block)
        scores = importance(all_group)
        require(
            scores is not None and scores.numel() == original and torch.isfinite(scores).all(),
            "Missing or invalid pruning importance",
        )
        indices = sorted(torch.argsort(scores, stable=True)[:remove].tolist())
        apply_indices(student, name, indices)
        manifest["steps"].append(
            {
                "block": name,
                "original_width": original,
                "kept_width": keep,
                "removed_indices": indices,
                "importance_scores_before_pruning": scores.detach().cpu().tolist(),
            }
        )
    require(manifest["steps"], "No channels were removed")
    for name, before in protected_before.items():
        require(torch.equal(before, student.state_dict()[name]), f"Protected weight changed: {name}")
    return student, manifest


def replay_structure(model, manifest):
    require(
        manifest.get("format_version") == 1
        and manifest.get("architecture") == "yakhyo_mobilenetv2_512"
        and manifest.get("torch_pruning_version") == "1.6.1",
        "Unsupported pruning manifest",
    )
    require(importlib.metadata.version("torch-pruning") == "1.6.1", "Pruner version mismatch")
    seen = set()
    for step in manifest["steps"]:
        require(step["block"] not in seen, "Duplicate pruning step")
        seen.add(step["block"])
        block = dict(expansion_blocks(model)).get(step["block"])
        require(
            block is not None and block.conv[0][0].out_channels == step["original_width"],
            "Pruning manifest width mismatch",
        )
        apply_indices(model, step["block"], step["removed_indices"])
        require(block.conv[0][0].out_channels == step["kept_width"], "Replayed width mismatch")
    require(seen, "Empty pruning manifest")
    return model


def model_cost(model):
    model.eval()
    macs, parameters = tp.utils.count_ops_and_params(model, torch.zeros(1, 3, 112, 112))
    return {
        "parameters": int(parameters),
        "macs_per_face_112": int(macs),
        "counter": "torch-pruning 1.6.1 count_ops_and_params; not measured latency",
    }
