"""Neural Upscaler (`upscale-torch`) tests: RRDBNet weights, MPS tiling, image/video/FFmpeg, FastAPI."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from fastapi.testclient import TestClient
from PIL import Image
import torch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from components import model_packages  # noqa: E402
from components.upscale.app.backend.engine import (  # noqa: E402
    resolve_target_size,
    select_device,
    upscale_video_bytes,
)
from components.upscale.app.backend.main import (  # noqa: E402
    UpscaleService,
    create_app,
    read_manifests,
)
from components.upscale.app.backend.memory_policy import MemoryPolicy  # noqa: E402
from components.upscale.app.backend.rrdb import RRDBNet, load_rrdb_model  # noqa: E402

CACHED_ANIME_6B = Path.home() / ".cache" / "howtheylivedhistory" / "models" / "RealESRGAN_x4plus_anime_6B.pth"


def _png_bytes(width: int = 48, height: int = 32, *, mode: str = "RGB") -> bytes:
    color = (40, 120, 210, 180) if mode == "RGBA" else (40, 120, 210)
    im = Image.new(mode, (width, height), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _synthetic_mp4(ffmpeg: str, *, width: int = 64, height: int = 36, fps: int = 12) -> bytes:
    with tempfile.TemporaryDirectory(prefix="upscale-vid-src-") as tmp:
        out = Path(tmp) / "clip.mp4"
        cmd = [
            ffmpeg, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}:duration=0.25",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=0.25",
            "-c:v", "mpeg4", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out),
        ]
        subprocess.run(cmd, check=True)
        return out.read_bytes()


class UpscaleEngineTests(unittest.TestCase):
    def test_resolve_target_size_presets_dimensions_and_scale(self) -> None:
        self.assertEqual(resolve_target_size(1376, 768, preset="1080p"), (1920, 1080))
        self.assertEqual(resolve_target_size(1376, 768, preset="1440p"), (2560, 1440))
        self.assertEqual(resolve_target_size(1376, 768, preset="4k"), (3840, 2160))
        self.assertEqual(resolve_target_size(100, 50, target_width=300), (300, 150))
        self.assertEqual(resolve_target_size(101, 51, scale=2.0, align_even=True), (202, 102))
        self.assertEqual(resolve_target_size(100, 50), (400, 200))
        with self.assertRaises(ValueError):
            resolve_target_size(100, 50, preset="8k")
        with self.assertRaises(ValueError):
            resolve_target_size(100, 50, scale=6.0)

    def test_manifests_valid_and_real_anime_6b_image_upscale(self) -> None:
        manifests = read_manifests(ROOT / "model-manifests")
        ids = {m["package_id"]: m for m in manifests}
        self.assertIn("realesrgan-x4plus-anime-6b", ids)
        self.assertIn("realesrgan-x4plus", ids)

        with tempfile.TemporaryDirectory(prefix="hub-upscale-test-") as tmp:
            tmp_path = Path(tmp).resolve()
            models_dir = tmp_path / "models"
            data_dir = tmp_path / "data"
            data_dir.mkdir(parents=True)

            anime_manifest = ids["realesrgan-x4plus-anime-6b"]
            pkg_dir = models_dir / anime_manifest["package_id"]
            dest = pkg_dir / "model" / "RealESRGAN_x4plus_anime_6B.pth"
            dest.parent.mkdir(parents=True, exist_ok=True)
            if CACHED_ANIME_6B.is_file():
                shutil.copyfile(CACHED_ANIME_6B, dest)
                used_real = True
            else:
                # Hermetic synthetic fallback if external weights cache is absent on CI.
                tiny = RRDBNet(num_block=6)
                torch.save({"params_ema": tiny.state_dict()}, dest)
                raw = dest.read_bytes()
                anime_manifest = dict(anime_manifest, files=[{
                    **anime_manifest["files"][0],
                    "size": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }])
                used_real = False
            (models_dir / ".studiohub").mkdir(mode=0o700, parents=True, exist_ok=True)
            (models_dir / ".studiohub").chmod(0o700)
            model_packages._register(anime_manifest, pkg_dir, models_dir)

            service = UpscaleService([anime_manifest, ids["realesrgan-x4plus"]], models_dir)
            policy = MemoryPolicy(data_dir, service)
            app = create_app(service, policy, "tok-upscale-test", "a" * 64)
            client = TestClient(app)

            self.assertEqual(client.get("/api/health").status_code, 401)
            headers = {"x-studio-token": "tok-upscale-test"}
            health = client.get("/api/health", headers=headers)
            self.assertEqual(health.status_code, 200)
            self.assertTrue(health.json()["upscale"]["available"])

            catalog = client.get("/api/catalog", headers=headers).json()["models"]
            anime_row = next(r for r in catalog if r["package_id"] == "realesrgan-x4plus-anime-6b")
            self.assertTrue(anime_row["available"])
            self.assertEqual(anime_row["hub_operation"], "image.upscale")
            self.assertEqual(anime_row["hub_modality"], "upscale")

            # Upscale RGBA PNG via JSON + fp16
            png_in = _png_bytes(64, 48, mode="RGBA")
            resp = client.post(
                "/v1/upscale",
                headers=headers,
                json={
                    "model": "xinntao/RealESRGAN_x4plus_anime_6B",
                    "image_base64": base64.b64encode(png_in).decode("ascii"),
                    "preset": "1080p",
                    "fp16": True,
                    "response_format": "json",
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertEqual((body["width"], body["height"]), (1920, 1080))
            self.assertEqual(body["media_type"], "image/png")
            with Image.open(io.BytesIO(base64.b64decode(body["data_base64"]))) as im:
                self.assertEqual(im.size, (1920, 1080))
                self.assertEqual(im.mode, "RGBA")

            # Binary response with scale=2 via multipart
            resp_bin = client.post(
                "/v1/upscale",
                headers=headers,
                data={"model": "realesrgan-x4plus-anime-6b", "scale": "2", "output_format": "jpeg"},
                files={"file": ("still.png", _png_bytes(40, 30), "image/png")},
            )
            self.assertEqual(resp_bin.status_code, 200, resp_bin.text)
            self.assertEqual(resp_bin.headers["content-type"], "image/jpeg")
            with Image.open(io.BytesIO(resp_bin.content)) as im:
                self.assertEqual(im.size, (80, 60))

            if used_real:
                loaded = load_rrdb_model(dest, num_block=6, device=select_device(), fp16=True)
                self.assertIsNotNone(loaded)

            # Real ffmpeg video clip upscale (12fps + audio)
            ffmpeg = shutil.which("ffmpeg") or str(ROOT / ".build" / "voice-runtime" / "bin" / "ffmpeg")
            ffprobe = shutil.which("ffprobe") or str(ROOT / ".build" / "voice-runtime" / "bin" / "ffprobe")
            if os.path.isfile(ffmpeg) and os.path.isfile(ffprobe):
                os.environ["PATH"] = f"{Path(ffmpeg).parent}:{os.environ.get('PATH', '')}"
                clip = _synthetic_mp4(ffmpeg, width=64, height=36, fps=12)
                tiny_model = RRDBNet(num_block=1).to("cpu").eval()
                out_mp4, mime, meta = upscale_video_bytes(
                    tiny_model, clip, torch.device("cpu"), scale=2.0, fp16=False, tile_size=64, tile_pad=8
                )
                self.assertEqual(mime, "video/mp4")
                self.assertEqual((meta["width"], meta["height"]), (128, 72))
                self.assertGreaterEqual(meta["frames"], 2)
                self.assertAlmostEqual(meta["fps"], 12.0, delta=0.5)
                self.assertTrue(meta["has_audio"])
                self.assertIn(b"ftyp", out_mp4[:32])


if __name__ == "__main__":
    unittest.main()
