"""Private standalone Neural Upscaler API: MPS-tiled still & video upscaling.

Loads official ``RealESRGAN_x4plus_anime_6B`` and ``RealESRGAN_x4plus`` checkpoints onto Apple
Silicon MPS (512x512 tiled inference, <1.5 GB RAM, optional fp16) and exposes ``POST /v1/upscale``
alongside the Hub health, catalog, activity, and memory-policy contracts.
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hmac
import json
import os
from pathlib import Path
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from components import app_version, model_packages
from components.synchronous_activity import SynchronousActivity

from .engine import (
    DEFAULT_TILE_PAD,
    DEFAULT_TILE_SIZE,
    RESOLUTION_PRESETS,
    clear_device_cache,
    select_device,
    upscale_image_bytes,
    upscale_video_bytes,
)
from .memory_policy import MemoryPolicy
from .rrdb import RRDBNet, load_rrdb_model

ENGINE = "upscale-torch"
LANE_CONTRACT_SCHEMA = "studiohub.lane-contract.v1"
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
URL_TIMEOUT_S = 60

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif"})
_VIDEO_EXTS = frozenset({".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"})


def read_manifests(catalog: Path) -> list[dict]:
    """Every bundled ``upscale-torch`` manifest, validated; defaults first."""
    found = []
    for path in sorted(Path(catalog).glob("*.json")):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and value.get("engine") == ENGINE:
            model_packages.validate_manifest(value)
            found.append(value)
    return sorted(found, key=lambda manifest: manifest.get("default") is not True)


def _detect_media_kind(data: bytes, *, declared: str | None = None,
                       content_type: str = "", filename: str = "") -> str:
    if declared:
        cleaned = str(declared).strip().lower()
        if cleaned in {"image", "video"}:
            return cleaned
        if cleaned.startswith("image/"):
            return "image"
        if cleaned.startswith("video/"):
            return "video"
        raise HTTPException(422, f"media_type must be 'image' or 'video', got {declared!r}")
    ct = str(content_type or "").lower()
    if ct.startswith("image/"):
        return "image"
    if ct.startswith("video/"):
        return "video"
    ext = Path(filename or "").suffix.lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _VIDEO_EXTS:
        return "video"
    if (
        data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"\xff\xd8\xff")
        or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        or data.startswith((b"GIF87a", b"GIF89a"))
    ):
        return "image"
    if (len(data) >= 12 and data[4:8] == b"ftyp") or data.startswith(b"\x1aE\xdf\xa3"):
        return "video"
    raise HTTPException(422, "could not tell whether input is an image or video; pass media_type")


def _parse_bool(value: Any, *, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise HTTPException(422, f"expected boolean for fp16, got {value!r}")


def _parse_optional_int(value: Any, name: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise HTTPException(422, f"{name} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, f"{name} must be an integer") from exc
    if parsed <= 0:
        raise HTTPException(422, f"{name} must be positive")
    return parsed


def _parse_optional_float(value: Any, name: str) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise HTTPException(422, f"{name} must be a number")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, f"{name} must be a number") from exc


def _fetch_input_url(url: str) -> tuple[bytes, str, str]:
    parsed = urllib.parse.urlsplit(str(url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(422, "input_url must be an http or https URL")
    req = urllib.request.Request(parsed.geturl(), headers={"User-Agent": "StudioHub-Upscale/1"})
    try:
        with urllib.request.urlopen(req, timeout=URL_TIMEOUT_S) as resp:
            ctype = str(resp.headers.get("content-type") or "")
            data = resp.read(MAX_UPLOAD_BYTES + 1)
    except Exception as exc:
        raise HTTPException(422, f"could not download input_url: {exc}") from exc
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"input exceeds maximum {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB")
    return data, ctype, parsed.path


class UpscaleService:
    """Installed Real-ESRGAN checkpoints and MPS-resident single-thread execution."""

    def __init__(self, manifests: list[dict], models_dir: Path, loader=None) -> None:
        self.manifests = {manifest["model_id"]: manifest for manifest in manifests}
        self._manifests_list = list(manifests)
        self.models_dir = Path(models_dir)
        self._loader = loader or self._load_model
        self._thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="upscale-torch")
        self._lock = threading.Lock()
        self._models: dict[tuple[str, bool], RRDBNet] = {}
        self._busy = 0
        self._last_activity: float | None = None
        self.model_id: str | None = None
        self.device = select_device()
        self.activity = SynchronousActivity("upscale")

    def files(self, manifest: dict) -> dict:
        catalog = {item["package_id"]: item for item in self._manifests_list}
        try:
            return model_packages.preflight(manifest, self.models_dir, catalog=catalog)
        except (OSError, ValueError) as exc:
            return {"state": "not_installed", "reason": str(exc)}

    def ready(self, manifest: dict) -> bool:
        return (self.files(manifest).get("state") == "files_verified"
                and model_packages.production_allowed(manifest))

    def resolve_manifest(self, requested: str | None) -> dict:
        if not requested or not str(requested).strip():
            ranked = sorted(self._manifests_list, key=lambda m: (not self.ready(m), m.get("default") is not True))
            if not ranked:
                raise HTTPException(503, {"code": "MODEL_NOT_READY", "detail": "No upscaler manifests loaded"})
            return ranked[0]
        raw = str(requested).strip()
        if "::" in raw:
            _, raw = raw.split("::", 1)
        lowered = raw.lower()
        stem = lowered.rsplit("/", 1)[-1]
        for m in self._manifests_list:
            candidates = {
                m["model_id"].lower(),
                m["package_id"].lower(),
                m["model_id"].rsplit("/", 1)[-1].lower(),
            }
            for entry in m.get("files") or []:
                sp = str(entry.get("source_path") or "").strip().lower()
                if sp:
                    candidates.add(sp)
                    candidates.add(Path(sp).stem.lower())
            if lowered in candidates or stem in candidates:
                return m
        raise HTTPException(404, {"code": "MODEL_NOT_FOUND", "detail": f"Unknown upscaler model {requested!r}"})

    def weights_path(self, manifest: dict) -> Path:
        entry = (manifest.get("files") or [])[0]
        record = model_packages._index(model_packages._library(self.models_dir)).get(manifest["package_id"])
        if isinstance(record, dict) and record.get("folder"):
            saved = (record.get("files") or {}).get(entry["path"])
            if isinstance(saved, dict) and saved.get("relative"):
                candidate = self.models_dir / record["folder"] / saved["relative"]
                if candidate.is_file():
                    return candidate
        direct = self.models_dir / manifest["package_id"] / entry["path"]
        if direct.is_file():
            return direct
        return self.models_dir / manifest["package_id"] / manifest["revision"] / entry["path"]

    def _load_model(self, manifest: dict, *, fp16: bool) -> RRDBNet:
        defaults = manifest.get("defaults") or {}
        num_block = defaults.get("num_block")
        path = self.weights_path(manifest)
        return load_rrdb_model(
            path,
            num_block=int(num_block) if num_block is not None else None,
            device=self.device,
            fp16=fp16,
        )

    def _get_model(self, manifest: dict, *, fp16: bool) -> RRDBNet:
        use_half = bool(fp16 and self.device.type == "mps")
        key = (manifest["model_id"], use_half)
        if key not in self._models:
            # Keep only one checkpoint loaded at a time so smaller Macs stay well under memory budget.
            self._models.clear()
            clear_device_cache(self.device)
            self._models[key] = self._loader(manifest, fp16=use_half)
            self.model_id = manifest["model_id"]
        return self._models[key]

    def _run_on_thread(
        self,
        manifest: dict,
        data: bytes,
        media_kind: str,
        *,
        preset: str | None,
        target_width: int | None,
        target_height: int | None,
        scale: float | None,
        fp16: bool,
        tile_size: int,
        tile_pad: int,
        output_format: str,
    ) -> tuple[bytes, str, dict[str, Any]]:
        model = self._get_model(manifest, fp16=fp16)
        if media_kind == "video":
            out_bytes, out_mime, meta = upscale_video_bytes(
                model,
                data,
                self.device,
                preset=preset,
                target_width=target_width,
                target_height=target_height,
                scale=scale,
                fp16=fp16,
                tile_size=tile_size,
                tile_pad=tile_pad,
            )
        else:
            out_bytes, out_mime, meta = upscale_image_bytes(
                model,
                data,
                self.device,
                preset=preset,
                target_width=target_width,
                target_height=target_height,
                scale=scale,
                fp16=fp16,
                tile_size=tile_size,
                tile_pad=tile_pad,
                output_format=output_format,
            )
        meta["model"] = manifest["model_id"]
        meta["device"] = str(self.device)
        meta["fp16"] = bool(fp16 and self.device.type == "mps")
        return out_bytes, out_mime, meta

    def upscale(
        self,
        manifest: dict,
        data: bytes,
        media_kind: str,
        *,
        preset: str | None = None,
        target_width: int | None = None,
        target_height: int | None = None,
        scale: float | None = None,
        fp16: bool = True,
        tile_size: int = DEFAULT_TILE_SIZE,
        tile_pad: int = DEFAULT_TILE_PAD,
        output_format: str = "png",
        activity_job=None,
    ) -> tuple[bytes, str, dict[str, Any]]:
        with self._lock:
            self._busy += 1
        job = activity_job or self.activity.queue(manifest["model_id"])
        try:
            try:
                future = self._thread.submit(
                    self.activity.run,
                    job,
                    self._run_on_thread,
                    manifest,
                    data,
                    media_kind,
                    preset=preset,
                    target_width=target_width,
                    target_height=target_height,
                    scale=scale,
                    fp16=fp16,
                    tile_size=tile_size,
                    tile_pad=tile_pad,
                    output_format=output_format,
                )
            except Exception:
                self.activity.submission_failed(job)
                raise
            return future.result()
        finally:
            with self._lock:
                self._busy -= 1
                self._last_activity = time.time()

    # ---- MemoryPolicy interface -------------------------------------------
    def loaded(self) -> bool:
        return bool(self._models)

    def last_activity_at(self) -> float | None:
        return self._last_activity

    def status(self) -> dict:
        return {
            "busy": self._busy > 0,
            "loaded_model": self.model_id,
            "loaded_models": sorted({mid for mid, _ in self._models}),
            "device": str(self.device),
        }

    def release(self, *, reason: str = "requested") -> dict:
        def drop():
            was = bool(self._models)
            self._models.clear()
            self.model_id = None
            clear_device_cache(self.device)
            return was

        with self._lock:
            if self._busy:
                raise RuntimeError("an upscale job is running; release was refused")
        return {"released": self._thread.submit(drop).result(), "reason": reason}


def _lane_contract(manifest: dict) -> dict:
    defaults = manifest.get("defaults") or {}
    return {
        "schema": LANE_CONTRACT_SCHEMA,
        "modality": "upscale",
        "operation": "image.upscale",
        "media_types": list(defaults.get("media_types") or ["image", "video"]),
        "presets": list(defaults.get("presets") or ["1080p", "1440p", "4k"]),
        "parameters": [
            {"name": "preset", "type": "string", "required": False,
             "options": sorted(RESOLUTION_PRESETS),
             "default": "1080p",
             "note": "Target resolution preset (1080p, 1440p, 4k)"},
            {"name": "scale", "type": "number", "required": False, "minimum": 1.0, "maximum": 4.0,
             "default": 4.0, "note": "Upscale multiplier (1.0–4.0x) when no preset or dimensions are given"},
            {"name": "target_width", "type": "integer", "required": False, "minimum": 2,
             "note": "Explicit output width in pixels"},
            {"name": "target_height", "type": "integer", "required": False, "minimum": 2,
             "note": "Explicit output height in pixels"},
            {"name": "fp16", "type": "boolean", "required": False, "default": True,
             "note": "Use float16 precision on Apple Silicon MPS"},
            {"name": "tile_size", "type": "integer", "required": False, "minimum": 64, "maximum": 2048,
             "default": DEFAULT_TILE_SIZE, "note": "Tile edge size for bounded-memory inference"},
            {"name": "output_format", "type": "string", "required": False,
             "options": ["png", "webp", "jpeg"], "default": "png",
             "note": "Still image output container (video always returns video/mp4)"},
        ],
    }


def _parse_json_input(body: dict[str, Any]) -> tuple[bytes, str, str]:
    for key, hint in (("image_base64", "image"), ("video_base64", "video"), ("input_base64", "")):
        raw = body.get(key)
        if raw is not None:
            if not isinstance(raw, str) or not raw.strip():
                raise HTTPException(422, f"{key} must be a non-empty base64 string")
            text = raw.split(",", 1)[-1] if raw.strip().startswith("data:") else raw
            try:
                data = base64.b64decode(text, validate=True)
            except Exception as exc:
                raise HTTPException(422, f"{key} is not valid base64") from exc
            if len(data) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "input exceeds maximum upload size")
            return data, hint, ""
    url = body.get("input_url") or body.get("url")
    if url:
        return _fetch_input_url(str(url))
    raise HTTPException(422, "Provide multipart 'file' upload, 'input_base64', or 'input_url'")


def create_app(
    service: UpscaleService,
    policy: MemoryPolicy,
    token: str,
    runtime_sha256: str,
) -> FastAPI:
    if not token:
        raise ValueError("Private Upscale worker requires its owning Hub credential")
    app = FastAPI(title="Studio Hub Upscale", version="1")
    build_identity = dict(app_version.version_fields())

    @app.middleware("http")
    async def require_owner(request: Request, call_next):
        offered = (
            request.headers.get("x-studio-token")
            or request.headers.get("x-hub-token")
            or request.headers.get("authorization", "").removeprefix("Bearer ")
        )
        if not hmac.compare_digest(offered, token):
            return JSONResponse(
                {"detail": "Owner credential required: this worker accepts only the Hub token it was launched with"},
                status_code=401,
            )
        return await call_next(request)

    @app.get("/api/health")
    async def health() -> dict:
        state = service.status()
        return {
            "ok": True,
            **build_identity,
            "upscale": {
                "available": True,
                "busy": state["busy"],
                "loaded_model": state["loaded_model"],
                "loaded_models": state["loaded_models"],
                "device": state["device"],
                "runtime_revision": runtime_sha256,
            },
        }

    @app.get("/api/fleet/activity")
    async def fleet_activity() -> dict:
        return service.activity.snapshot()

    @app.get("/api/catalog")
    def catalog() -> dict:
        rows = []
        for manifest in service._manifests_list:
            files = service.files(manifest)
            defaults = manifest.get("defaults") or {}
            allowed = model_packages.production_allowed(manifest)
            ready = allowed and files.get("state") == "files_verified"
            floor = (manifest.get("qualification") or {}).get("minimum_unified_memory_gb")
            label = manifest.get("display_name") or manifest["model_id"]
            rows.append({
                "label": label,
                "name": label,
                "repo": manifest["model_id"],
                "model_id": manifest["model_id"],
                "package_id": manifest["package_id"],
                "family": defaults.get("arch") or "realesrgan",
                "kind": "upscale",
                "modality": "upscale",
                "hub_modality": "upscale",
                "capabilities": ["image-upscale", "video-upscale"],
                "hub_operation": "image.upscale",
                "presets": list(defaults.get("presets") or ["1080p", "1440p", "4k"]),
                "media_types": list(defaults.get("media_types") or ["image", "video"]),
                "quantization": manifest.get("quantization"),
                "quantization_source": manifest.get("quantization_source"),
                "model_revision": manifest["revision"],
                "runtime_revision": runtime_sha256,
                "runtime_compatible": True,
                "runtime_ready": True,
                "memory_eligible": True,
                "min_unified_memory_gb": floor,
                "min_total_memory_gb": floor,
                "cache": {"state": "cached" if files.get("state") == "files_verified" else files.get("state")},
                "readiness": {
                    "ready": ready,
                    "files": files,
                    "production_allowed": allowed,
                    "reason": None if ready else files.get("reason"),
                },
                "execution_ready": ready,
                "available": ready,
                "lane_contract": _lane_contract(manifest),
                "default": manifest.get("default") is True,
                "production_allowed": allowed,
            })
        return {"models": rows}

    @app.get("/api/memory-policy")
    def memory_policy_status() -> dict:
        return policy.status()

    @app.put("/api/memory-policy")
    def memory_policy_save(body: dict | None = None) -> dict:
        try:
            return policy.save((body or {}).get("mode"))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/memory/release")
    def memory_release() -> dict:
        try:
            return policy.release("manual")
        except Exception as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/upscale")
    async def upscale_route(request: Request) -> Response:
        ctype = str(request.headers.get("content-type") or "").lower()
        filename = ""
        upload_ctype = ""
        declared_kind = None
        if "multipart/form-data" in ctype:
            form = await request.form()
            uploaded = form.get("file") or form.get("image") or form.get("video")
            if uploaded is None or not hasattr(uploaded, "read"):
                raise HTTPException(422, "multipart request requires a 'file' upload field")
            data = await uploaded.read()
            if len(data) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "input exceeds maximum upload size")
            filename = str(getattr(uploaded, "filename", "") or "")
            upload_ctype = str(getattr(uploaded, "content_type", "") or "")
            params = {k: v for k, v in form.items() if k not in {"file", "image", "video"}}
            if uploaded is form.get("image") and not params.get("media_type"):
                declared_kind = "image"
            elif uploaded is form.get("video") and not params.get("media_type"):
                declared_kind = "video"
        else:
            try:
                params = await request.json()
            except Exception as exc:
                raise HTTPException(422, "request body must be JSON or multipart/form-data") from exc
            if not isinstance(params, dict):
                raise HTTPException(422, "JSON body must be an object")
            data, hinted_kind, upload_ctype = await run_in_threadpool(_parse_json_input, params)
            declared_kind = params.get("media_type") or hinted_kind or None

        media_kind = _detect_media_kind(
            data,
            declared=str(params.get("media_type") or declared_kind or "") or None,
            content_type=upload_ctype,
            filename=filename,
        )
        manifest = service.resolve_manifest(params.get("model") or params.get("model_id"))
        if not service.ready(manifest):
            raise HTTPException(
                503,
                {
                    "code": "MODEL_NOT_READY",
                    "detail": service.files(manifest).get("reason")
                    or f"{manifest['package_id']} is not installed on this Mac",
                },
            )
        defaults = manifest.get("defaults") or {}
        preset = str(params.get("preset") or "").strip() or None
        target_width = _parse_optional_int(params.get("target_width"), "target_width")
        target_height = _parse_optional_int(params.get("target_height"), "target_height")
        scale = _parse_optional_float(params.get("scale"), "scale")
        fp16 = _parse_bool(params.get("fp16"), default=bool(defaults.get("fp16", True)))
        tile_size = _parse_optional_int(params.get("tile_size"), "tile_size") or int(
            defaults.get("tile_size") or DEFAULT_TILE_SIZE
        )
        tile_pad = _parse_optional_int(params.get("tile_pad"), "tile_pad") or int(
            defaults.get("tile_pad") or DEFAULT_TILE_PAD
        )
        output_format = str(params.get("output_format") or "png").strip().lower()
        response_format = str(params.get("response_format") or "binary").strip().lower()

        try:
            out_bytes, out_mime, meta = await run_in_threadpool(
                service.upscale,
                manifest,
                data,
                media_kind,
                preset=preset,
                target_width=target_width,
                target_height=target_height,
                scale=scale,
                fp16=fp16,
                tile_size=tile_size,
                tile_pad=tile_pad,
                output_format=output_format,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(500, {"code": "UPSCALE_FAILED", "detail": str(exc)}) from exc

        if response_format == "json":
            return JSONResponse({
                "ok": True,
                "media_type": out_mime,
                "data_base64": base64.b64encode(out_bytes).decode("ascii"),
                **meta,
            })
        return Response(
            content=out_bytes,
            media_type=out_mime,
            headers={"X-Upscale-Meta": json.dumps(meta)},
        )

    return app


def from_environment() -> FastAPI:
    data = Path(os.environ["STUDIOHUB_UPSCALE_DATA_DIR"])
    service = UpscaleService(
        read_manifests(Path(os.environ["STUDIOHUB_MODEL_MANIFESTS"])),
        Path(os.environ["STUDIOHUB_MODELS_DIR"]),
    )
    release = json.loads(Path(os.environ["STUDIOHUB_RELEASE_MANIFEST"]).read_text())
    identity = release["components"]["upscale"]["runtime_sha256"]
    if not isinstance(identity, str) or len(identity) != 64:
        raise ValueError("Release manifest lacks exact Upscale runtime identity")
    policy = MemoryPolicy(data, service)
    policy.start()
    return create_app(service, policy, os.environ["STUDIOHUB_FLEET_TOKEN"], identity)
