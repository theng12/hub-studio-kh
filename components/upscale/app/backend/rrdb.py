"""Pure PyTorch RRDBNet implementation compatible with official Real-ESRGAN checkpoints.

Supports loading ``RealESRGAN_x4plus_anime_6B.pth`` (``num_block=6``) and
``RealESRGAN_x4plus.pth`` (``num_block=23``) without external ``basicsr`` or
``spandrel`` dependencies.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import torch
import torch.nn as nn
import torch.nn.functional as F


def _make_layer(block: type[nn.Module], num_layers: int, **kwargs: Any) -> nn.Sequential:
    return nn.Sequential(*(block(**kwargs) for _ in range(num_layers)))


class ResidualDenseBlock(nn.Module):
    """5-layer dense block with scaled residual connection (ESRGAN / Real-ESRGAN)."""

    def __init__(self, num_feat: int = 64, num_grow_ch: int = 32) -> None:
        super().__init__()
        self.conv1 = nn.Conv2d(num_feat, num_grow_ch, 3, 1, 1)
        self.conv2 = nn.Conv2d(num_feat + num_grow_ch, num_grow_ch, 3, 1, 1)
        self.conv3 = nn.Conv2d(num_feat + 2 * num_grow_ch, num_grow_ch, 3, 1, 1)
        self.conv4 = nn.Conv2d(num_feat + 3 * num_grow_ch, num_grow_ch, 3, 1, 1)
        self.conv5 = nn.Conv2d(num_feat + 4 * num_grow_ch, num_feat, 3, 1, 1)
        self.lrelu = nn.LeakyReLU(negative_slope=0.2, inplace=True)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x1 = self.lrelu(self.conv1(x))
        x2 = self.lrelu(self.conv2(torch.cat((x, x1), 1)))
        x3 = self.lrelu(self.conv3(torch.cat((x, x1, x2), 1)))
        x4 = self.lrelu(self.conv4(torch.cat((x, x1, x2, x3), 1)))
        x5 = self.conv5(torch.cat((x, x1, x2, x3, x4), 1))
        return x5 * 0.2 + x


class RRDB(nn.Module):
    """Residual in Residual Dense Block."""

    def __init__(self, num_feat: int, num_grow_ch: int = 32) -> None:
        super().__init__()
        self.rdb1 = ResidualDenseBlock(num_feat, num_grow_ch)
        self.rdb2 = ResidualDenseBlock(num_feat, num_grow_ch)
        self.rdb3 = ResidualDenseBlock(num_feat, num_grow_ch)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = self.rdb1(x)
        out = self.rdb2(out)
        out = self.rdb3(out)
        return out * 0.2 + x


class RRDBNet(nn.Module):
    """Real-ESRGAN 4x RRDBNet generator matching official checkpoint tensor keys."""

    def __init__(
        self,
        num_in_ch: int = 3,
        num_out_ch: int = 3,
        scale: int = 4,
        num_feat: int = 64,
        num_block: int = 6,
        num_grow_ch: int = 32,
    ) -> None:
        super().__init__()
        self.scale = scale
        self.conv_first = nn.Conv2d(num_in_ch, num_feat, 3, 1, 1)
        self.body = _make_layer(RRDB, num_block, num_feat=num_feat, num_grow_ch=num_grow_ch)
        self.conv_body = nn.Conv2d(num_feat, num_feat, 3, 1, 1)
        self.conv_up1 = nn.Conv2d(num_feat, num_feat, 3, 1, 1)
        self.conv_up2 = nn.Conv2d(num_feat, num_feat, 3, 1, 1)
        self.conv_hr = nn.Conv2d(num_feat, num_feat, 3, 1, 1)
        self.conv_last = nn.Conv2d(num_feat, num_out_ch, 3, 1, 1)
        self.lrelu = nn.LeakyReLU(negative_slope=0.2, inplace=True)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        feat = self.conv_first(x)
        body_feat = self.conv_body(self.body(feat))
        feat = feat + body_feat
        feat = self.lrelu(self.conv_up1(F.interpolate(feat, scale_factor=2, mode="nearest")))
        feat = self.lrelu(self.conv_up2(F.interpolate(feat, scale_factor=2, mode="nearest")))
        return self.conv_last(self.lrelu(self.conv_hr(feat)))


def _infer_num_blocks(state_dict: dict[str, torch.Tensor]) -> int:
    indices: set[int] = set()
    for key in state_dict:
        if key.startswith("body."):
            parts = key.split(".", 2)
            if len(parts) > 1 and parts[1].isdigit():
                indices.add(int(parts[1]))
    return max(indices) + 1 if indices else 23


def load_rrdb_model(
    weights_path: Path,
    *,
    num_block: int | None = None,
    device: torch.device | str = "cpu",
    fp16: bool = False,
) -> RRDBNet:
    """Load Real-ESRGAN weights from ``weights_path`` onto ``device``."""
    raw = torch.load(str(weights_path), map_location="cpu", weights_only=True)
    if isinstance(raw, dict) and isinstance(raw.get("params_ema"), dict):
        state_dict = raw["params_ema"]
    elif isinstance(raw, dict) and isinstance(raw.get("params"), dict):
        state_dict = raw["params"]
    elif isinstance(raw, dict):
        state_dict = raw
    else:
        raise ValueError(f"Unsupported checkpoint structure in {weights_path}")

    blocks = num_block or _infer_num_blocks(state_dict)
    num_feat = int(state_dict["conv_first.weight"].shape[0])
    num_grow_ch = int(state_dict["body.0.rdb1.conv1.weight"].shape[0])
    model = RRDBNet(num_feat=num_feat, num_block=blocks, num_grow_ch=num_grow_ch, scale=4)
    model.load_state_dict(state_dict, strict=True)
    model.eval()
    target = torch.device(device)
    if fp16 and target.type in {"mps", "cuda"}:
        model = model.half()
    return model.to(target)
