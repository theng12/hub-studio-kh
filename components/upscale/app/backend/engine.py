"""Apple Silicon MPS tiled image & frame-streaming video upscaling engine."""
from __future__ import annotations

import fractions
import io
import json
import math
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
import torch

from .rrdb import RRDBNet

RESOLUTION_PRESETS: dict[str, tuple[int, int]] = {
    "1080p": (1920, 1080),
    "1440p": (2560, 1440),
    "4k": (3840, 2160),
    "2160p": (3840, 2160),
}

DEFAULT_TILE_SIZE = 512
DEFAULT_TILE_PAD = 32
DEFAULT_VIDEO_CRF = 18


def select_device() -> torch.device:
    """Return Apple Silicon MPS when available, else CPU."""
    if torch.backends.mps.is_available():
        return torch.device("mps")
    return torch.device("cpu")


def clear_device_cache(device: torch.device | None = None) -> None:
    """Release cached allocator memory on MPS when available."""
    if device is not None and device.type != "mps":
        return
    mps = getattr(torch, "mps", None)
    if mps is not None and hasattr(mps, "empty_cache") and torch.backends.mps.is_available():
        try:
            mps.empty_cache()
        except Exception:
            pass


def _align_dim(value: int, align_even: bool) -> int:
    value = max(2 if align_even else 1, int(round(value)))
    if align_even and (value % 2):
        value += 1
    return value


def resolve_target_size(
    src_w: int,
    src_h: int,
    *,
    preset: str | None = None,
    target_width: int | None = None,
    target_height: int | None = None,
    scale: float | None = None,
    align_even: bool = False,
) -> tuple[int, int]:
    """Resolve output pixel dimensions from preset, explicit dimensions, or scale factor."""
    if src_w <= 0 or src_h <= 0:
        raise ValueError("source dimensions must be positive")
    if target_width is not None or target_height is not None:
        w = int(target_width) if target_width is not None else 0
        h = int(target_height) if target_height is not None else 0
        if (target_width is not None and w <= 0) or (target_height is not None and h <= 0):
            raise ValueError("target_width and target_height must be positive integers")
        if w > 0 and h <= 0:
            h = round(w * (src_h / src_w))
        elif h > 0 and w <= 0:
            w = round(h * (src_w / src_h))
        return _align_dim(w, align_even), _align_dim(h, align_even)

    if preset is not None and str(preset).strip():
        key = str(preset).strip().lower()
        if key not in RESOLUTION_PRESETS:
            supported = ", ".join(sorted(RESOLUTION_PRESETS))
            raise ValueError(f"unsupported preset {preset!r}; expected one of: {supported}")
        w, h = RESOLUTION_PRESETS[key]
        return _align_dim(w, align_even), _align_dim(h, align_even)

    if scale is not None:
        factor = float(scale)
        if not math.isfinite(factor) or factor < 1.0 or factor > 4.0:
            raise ValueError("scale must be between 1.0 and 4.0")
        return _align_dim(round(src_w * factor), align_even), _align_dim(round(src_h * factor), align_even)

    return _align_dim(src_w * 4, align_even), _align_dim(src_h * 4, align_even)


def tile_upscale_4x(
    model: RRDBNet,
    img_rgb: Image.Image,
    device: torch.device,
    *,
    tile_size: int = DEFAULT_TILE_SIZE,
    tile_pad: int = DEFAULT_TILE_PAD,
    fp16: bool = True,
) -> Image.Image:
    """Run 4x tiled inference with bounded MPS memory (``tile_size=512``, ``pad=32``)."""
    scale = int(getattr(model, "scale", 4) or 4)
    tile = max(64, int(tile_size))
    pad = max(0, int(tile_pad))
    param_dtype = next(model.parameters()).dtype
    use_half = bool(fp16 and device.type in {"mps", "cuda"} and param_dtype == torch.float16)

    arr = np.asarray(img_rgb, dtype=np.float32) / 255.0
    t_in = torch.from_numpy(arr).permute(2, 0, 1).unsqueeze(0).to(device)
    if use_half:
        t_in = t_in.half()
    elif param_dtype != t_in.dtype:
        t_in = t_in.to(param_dtype)

    _, _, h, w = t_in.shape
    out = torch.zeros((1, 3, h * scale, w * scale), dtype=torch.float32, device="cpu")
    nx = math.ceil(w / tile)
    ny = math.ceil(h / tile)

    with torch.no_grad():
        for y in range(ny):
            for x in range(nx):
                x0 = x * tile
                y0 = y * tile
                x1 = min(x0 + tile, w)
                y1 = min(y0 + tile, h)

                ix0 = max(x0 - pad, 0)
                iy0 = max(y0 - pad, 0)
                ix1 = min(x1 + pad, w)
                iy1 = min(y1 + pad, h)

                patch = t_in[:, :, iy0:iy1, ix0:ix1]
                pred = model(patch).float().clamp(0.0, 1.0).cpu()

                ox0 = (x0 - ix0) * scale
                oy0 = (y0 - iy0) * scale
                ox1 = ox0 + (x1 - x0) * scale
                oy1 = oy0 + (y1 - y0) * scale

                out[:, :, y0 * scale:y1 * scale, x0 * scale:x1 * scale] = pred[:, :, oy0:oy1, ox0:ox1]

    out_np = (out.squeeze(0).permute(1, 2, 0).numpy() * 255.0).round().clip(0, 255).astype(np.uint8)
    return Image.fromarray(out_np, mode="RGB")


def upscale_pil_image(
    model: RRDBNet,
    img: Image.Image,
    device: torch.device,
    *,
    preset: str | None = None,
    target_width: int | None = None,
    target_height: int | None = None,
    scale: float | None = None,
    fp16: bool = True,
    tile_size: int = DEFAULT_TILE_SIZE,
    tile_pad: int = DEFAULT_TILE_PAD,
) -> Image.Image:
    """Upscale one PIL Image (RGB or RGBA) to the requested target size."""
    has_alpha = img.mode in {"RGBA", "LA"} or (img.mode == "P" and "transparency" in img.info)
    alpha = img.convert("RGBA").getchannel("A") if has_alpha else None
    rgb = img.convert("RGB")
    dst_w, dst_h = resolve_target_size(
        rgb.width,
        rgb.height,
        preset=preset,
        target_width=target_width,
        target_height=target_height,
        scale=scale,
        align_even=False,
    )
    up4x = tile_upscale_4x(model, rgb, device, tile_size=tile_size, tile_pad=tile_pad, fp16=fp16)
    if (up4x.width, up4x.height) != (dst_w, dst_h):
        up4x = up4x.resize((dst_w, dst_h), Image.Resampling.LANCZOS)
    if alpha is not None:
        up_alpha = alpha.resize((dst_w, dst_h), Image.Resampling.LANCZOS)
        rgba = up4x.convert("RGBA")
        rgba.putalpha(up_alpha)
        return rgba
    return up4x


def upscale_image_bytes(
    model: RRDBNet,
    data: bytes,
    device: torch.device,
    *,
    preset: str | None = None,
    target_width: int | None = None,
    target_height: int | None = None,
    scale: float | None = None,
    fp16: bool = True,
    tile_size: int = DEFAULT_TILE_SIZE,
    tile_pad: int = DEFAULT_TILE_PAD,
    output_format: str = "png",
) -> tuple[bytes, str, dict[str, Any]]:
    """Decode, upscale, and encode image bytes."""
    t0 = time.perf_counter()
    with Image.open(io.BytesIO(data)) as im:
        im.load()
        src_w, src_h = im.size
        out = upscale_pil_image(
            model,
            im,
            device,
            preset=preset,
            target_width=target_width,
            target_height=target_height,
            scale=scale,
            fp16=fp16,
            tile_size=tile_size,
            tile_pad=tile_pad,
        )
    fmt = str(output_format or "png").strip().lower()
    buf = io.BytesIO()
    if fmt in {"jpg", "jpeg"}:
        out.convert("RGB").save(buf, format="JPEG", quality=95)
        media_type = "image/jpeg"
    elif fmt == "webp":
        out.save(buf, format="WEBP", quality=95)
        media_type = "image/webp"
    elif fmt == "png":
        out.save(buf, format="PNG", compress_level=3)
        media_type = "image/png"
    else:
        raise ValueError(f"unsupported output_format {output_format!r}; expected png, webp, or jpeg")

    clear_device_cache(device)
    elapsed_ms = round((time.perf_counter() - t0) * 1000)
    return buf.getvalue(), media_type, {
        "kind": "image",
        "source_width": src_w,
        "source_height": src_h,
        "width": out.width,
        "height": out.height,
        "elapsed_ms": elapsed_ms,
    }


def _find_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for candidate in (f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError(f"{name} binary not found on PATH")


def _probe_video(ffprobe: str, src: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            str(src),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {proc.stderr.strip() or proc.returncode}")
    info = json.loads(proc.stdout or "{}")
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not isinstance(video, dict):
        raise ValueError("input video has no video stream")
    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    if width <= 0 or height <= 0:
        raise ValueError("input video stream lacks valid dimensions")
    rate_raw = str(video.get("r_frame_rate") or video.get("avg_frame_rate") or "24/1")
    try:
        fps = float(fractions.Fraction(rate_raw))
    except (ValueError, ZeroDivisionError):
        fps = 24.0
    if not math.isfinite(fps) or fps <= 0:
        fps = 24.0
        rate_raw = "24/1"
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    return {
        "width": width,
        "height": height,
        "fps": round(fps, 4),
        "rate_str": rate_raw,
        "has_audio": has_audio,
    }


def _select_video_encoder_args(ffmpeg: str) -> list[str]:
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        check=False,
    )
    listing = proc.stdout or ""
    if "libx264" in listing:
        return ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", str(DEFAULT_VIDEO_CRF), "-preset", "medium"]
    if "h264_videotoolbox" in listing:
        return ["-c:v", "h264_videotoolbox", "-pix_fmt", "yuv420p", "-b:v", "14M"]
    return ["-c:v", "mpeg4", "-pix_fmt", "yuv420p", "-q:v", "2"]


def upscale_video_bytes(
    model: RRDBNet,
    data: bytes,
    device: torch.device,
    *,
    preset: str | None = None,
    target_width: int | None = None,
    target_height: int | None = None,
    scale: float | None = None,
    fp16: bool = True,
    tile_size: int = DEFAULT_TILE_SIZE,
    tile_pad: int = DEFAULT_TILE_PAD,
) -> tuple[bytes, str, dict[str, Any]]:
    """Frame-by-frame MPS tiled upscale of a video clip via ffmpeg/ffprobe, preserving audio."""
    t0 = time.perf_counter()
    ffmpeg = _find_tool("ffmpeg")
    ffprobe = _find_tool("ffprobe")
    encoder_args = _select_video_encoder_args(ffmpeg)

    with tempfile.TemporaryDirectory(prefix="hub-upscale-") as tmpdir:
        work = Path(tmpdir)
        src_path = work / "input.mp4"
        dst_path = work / "output.mp4"
        src_path.write_bytes(data)

        meta = _probe_video(ffprobe, src_path)
        src_w, src_h = meta["width"], meta["height"]
        dst_w, dst_h = resolve_target_size(
            src_w,
            src_h,
            preset=preset,
            target_width=target_width,
            target_height=target_height,
            scale=scale,
            align_even=True,
        )

        dec_cmd = [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(src_path),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
        enc_cmd = [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{dst_w}x{dst_h}",
            "-r",
            meta["rate_str"],
            "-i",
            "pipe:0",
            "-i",
            str(src_path),
            "-map",
            "0:v:0",
        ]
        if meta["has_audio"]:
            enc_cmd += ["-map", "1:a:0", "-c:a", "copy"]
        enc_cmd += [*encoder_args, "-movflags", "+faststart", str(dst_path)]

        frame_bytes = src_w * src_h * 3
        frames = 0
        dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            assert dec.stdout is not None and enc.stdin is not None
            while True:
                raw = dec.stdout.read(frame_bytes)
                if not raw:
                    break
                if len(raw) != frame_bytes:
                    raise RuntimeError(f"truncated video frame ({len(raw)} of {frame_bytes} bytes)")
                frame_img = Image.frombytes("RGB", (src_w, src_h), raw)
                up4x = tile_upscale_4x(
                    model, frame_img, device, tile_size=tile_size, tile_pad=tile_pad, fp16=fp16
                )
                if (up4x.width, up4x.height) != (dst_w, dst_h):
                    up4x = up4x.resize((dst_w, dst_h), Image.Resampling.LANCZOS)
                enc.stdin.write(up4x.tobytes())
                frames += 1
            enc.stdin.close()
            dec.stdout.close()
        except Exception:
            for p in (dec, enc):
                try:
                    p.kill()
                except OSError:
                    pass
            dec.wait()
            enc.wait()
            raise

        dec_rc = dec.wait()
        enc_rc = enc.wait()
        dec_err = dec.stderr.read().decode(errors="replace") if dec.stderr else ""
        enc_err = enc.stderr.read().decode(errors="replace") if enc.stderr else ""
        if dec_rc != 0:
            raise RuntimeError(f"ffmpeg decode failed ({dec_rc}): {dec_err.strip()}")
        if enc_rc != 0:
            raise RuntimeError(f"ffmpeg encode failed ({enc_rc}): {enc_err.strip()}")
        if frames == 0 or not dst_path.is_file():
            raise RuntimeError("video upscale produced no output frames")

        out_bytes = dst_path.read_bytes()

    clear_device_cache(device)
    elapsed_ms = round((time.perf_counter() - t0) * 1000)
    return out_bytes, "video/mp4", {
        "kind": "video",
        "source_width": src_w,
        "source_height": src_h,
        "width": dst_w,
        "height": dst_h,
        "frames": frames,
        "fps": meta["fps"],
        "has_audio": meta["has_audio"],
        "elapsed_ms": elapsed_ms,
    }
