"""MiniFASNetV2 huấn luyện từ đầu. Nhánh Fourier hỗ trợ học, không xuất sang ONNX."""

from __future__ import annotations

import torch
from torch import nn
from . import backbone as _mini

MINIVISION_COMMIT = "b6d5f04ad78778917853b25c778acef6d5626d15"
ARCHITECTURE_VERSION = "plain_v2_binary_ft_v1"


class FTGenerator(nn.Module):
    """Training-only FT head, adapted from MiniVision MultiFTNet (Apache-2.0)."""

    def __init__(self):
        super().__init__()
        self.ft = nn.Sequential(
            nn.Conv2d(128, 128, kernel_size=3, padding=1),
            nn.BatchNorm2d(128),
            nn.ReLU(inplace=True),
            nn.Conv2d(128, 64, kernel_size=3, padding=1),
            nn.BatchNorm2d(64),
            nn.ReLU(inplace=True),
            nn.Conv2d(64, 1, kernel_size=3, padding=1),
            nn.BatchNorm2d(1),
            nn.ReLU(inplace=True),
        )

    def forward(self, x):
        return self.ft(x)


def _initialize_shared(module: nn.Module):
    """MiniVision MultiFTNet initialization."""
    for layer in module.modules():
        if isinstance(layer, nn.Conv2d):
            nn.init.kaiming_normal_(layer.weight, mode="fan_out", nonlinearity="relu")
            if layer.bias is not None:
                nn.init.zeros_(layer.bias)
        elif isinstance(layer, (nn.BatchNorm2d, nn.BatchNorm1d, nn.GroupNorm)):
            nn.init.ones_(layer.weight)
            nn.init.zeros_(layer.bias)
        elif isinstance(layer, nn.Linear):
            nn.init.normal_(layer.weight, std=0.001)
            if layer.bias is not None:
                nn.init.zeros_(layer.bias)


class PADModel(nn.Module):
    """Train forward -> (two logits, 1x10x10 FT); eval -> two logits."""

    def __init__(self, seed: int):
        super().__init__()
        self.variant, self.seed = "baseline", int(seed)
        self.architecture_version = ARCHITECTURE_VERSION
        self.model = _mini.MiniFASNetV2(
            embedding_size=128,
            conv6_kernel=(5, 5),
            drop_p=0.2,
            num_classes=2,
            img_channel=3,
        )
        self.ft_head = FTGenerator()
        _initialize_shared(self)

    def forward_features(self, x):
        m = self.model
        x = m.conv1(x)
        x = m.conv2_dw(x)
        x = m.conv_23(x)
        x = m.conv_3(x)
        x = m.conv_34(x)
        # Lấy đặc trưng 10×10 cho Fourier trước khi tiếp tục giảm kích thước.
        ft_features = m.conv_4(x)
        x = m.conv_45(ft_features)
        x = m.conv_5(x)
        return x, ft_features

    def _classify(self, x):
        m = self.model
        x = m.conv_6_sep(x)
        x = m.conv_6_dw(x)
        x = m.conv_6_flatten(x)
        x = m.linear(x)
        x = m.bn(x)
        return m.prob(m.drop(x))

    def forward_with_aux(self, x):
        """Also usable in eval() to measure validation FT loss without dropout."""
        features, ft_features = self.forward_features(x)
        return self._classify(features), self.ft_head(ft_features)

    def forward(self, x):
        if self.training:
            return self.forward_with_aux(x)
        features, _ = self.forward_features(x)
        return self._classify(features)


def build_model(seed: int = 42) -> PADModel:
    """Initialize entirely from scratch without modifying caller CPU RNG."""
    with torch.random.fork_rng(devices=[]):
        torch.random.default_generator.manual_seed(int(seed))
        return PADModel(seed=seed)


def model_contract(model: PADModel) -> dict:
    training_params = sum(p.numel() for p in model.parameters())
    auxiliary_params = sum(p.numel() for p in model.ft_head.parameters())
    return {
        "architecture_version": ARCHITECTURE_VERSION,
        "variant": model.variant,
        "seed": model.seed,
        "initialization": "random_scratch_no_pretrained",
        "input_name": "images",
        "input_shape": [1, 3, 80, 80],
        "input_dtype": "float32",
        "input_color": "BGR",
        "input_range": [0, 255],
        "normalization": "none",
        "swap_rb": False,
        "output_name": "logits",
        "output_shape": [1, 2],
        "labels": {"0": "SPOOF", "1": "REAL"},
        "real_score": "softmax(logits,axis=1)[:,1]",
        "threshold": None,
        "threshold_status": "REQUIRES_SEPARATE_CALIBRATION",
        "crop_scale": 2.7,
        "resize_interpolation": "INTER_LINEAR",
        "crop_recipe": "minivision_edge_shift_inclusive_v1",
        "fourier_auxiliary": {
            "feature": "after_conv_4",
            "output_shape": [1, 10, 10],
            "in_training_only": True,
            "exported": False,
        },
        "parameters_training": training_params,
        "parameters_auxiliary": auxiliary_params,
        "parameters_inference": training_params - auxiliary_params,
        "upstream_minivision_commit": MINIVISION_COMMIT,
    }
