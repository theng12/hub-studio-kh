"""Pull work from the Gateway's fleet claim pool.

The owner's model (2026-12-01): **one job, one lease, always.** A controller claims work on
behalf of its fleet while it is alive and runs it through this Hub's own broker exactly as a
pushed job runs; a node claims directly only after its controller's lease has lapsed. A late
answer from a lapsed lease is refused by the Gateway's fence and is never adopted here.

**Off unless this Mac's `fleet-claims.local.json` says `{"enabled": true}`.** With it off, no
request leaves this Mac and dispatch is byte-for-byte what it was: the Gateway still pushes
work to a controller as today.

The wire contract is `claim-pool-contract-20261201.md` (the fleet lead's notes) and Gateway
0.2.312 `gateway/claim_pool.py`. A controller proves itself with its Fleet token — the same
value the Gateway already stores for it. A node proves itself with a `gcn_` token its
controller minted **through the Gateway**; it can only claim, beat, release and answer, and it
is revoked on its own without touching the rest of the fleet.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from . import fleet_nodes, peers
from .registry import DATA_DIR

log = logging.getLogger("studiohub.claim_pool")

#: One switch, one file, read live. Absent, malformed, or not an explicit `true` is off.
SETTINGS_PATH = Path(
    os.environ.get("STUDIOHUB_CLAIM_POOL") or (DATA_DIR / "fleet-claims.local.json")
)
#: The Gateway this Mac claims from. The controller sets it; a node receives it beside its
#: claim token, so the Gateway's address is configured once.
DEFAULT_GATEWAY_URL = "http://127.0.0.1:8787"
DEFAULT_LEASE_SECONDS = 120.0
DEFAULT_POLL_SECONDS = 5.0
#: A node's own claim token and the Gateway it belongs to, held `0600` and never published.
NODE_GRANT_FILE = DATA_DIR / "fleet_claim_token.json"

_TIMEOUT = httpx.Timeout(20.0, connect=3.0)
#: An upload carries a file, so it gets its own, longer ceiling.
_UPLOAD_TIMEOUT = httpx.Timeout(300.0, connect=3.0)
#: The Gateway's artefact door ceiling, stated here so an oversize file is refused before it
#: crosses the network rather than after. The Gateway enforces the same number.
MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
_settings_cache: dict[str, Any] = {"stamp": None, "value": {}}


class Refused(Exception):
    """The Gateway refused an authenticated call, with the stable wire code."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


# -- settings ---------------------------------------------------------------
def _settings() -> dict[str, Any]:
    try:
        stat = SETTINGS_PATH.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = None
    if stamp == _settings_cache["stamp"]:
        return dict(_settings_cache["value"])
    try:
        parsed = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        parsed = None
    value = parsed if isinstance(parsed, dict) else {}
    _settings_cache.update(stamp=stamp, value=value)
    return dict(value)


def reset_for_tests() -> None:
    _settings_cache.update(stamp=None, value={})


def enabled() -> bool:
    """True only for an explicit `true`. A typo or a missing file means off."""
    return _settings().get("enabled") is True


def _endpoint_gateway_url() -> str:
    try:
        parsed = json.loads((Path.home() / ".kh" / "gateway-endpoint.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if isinstance(parsed, dict):
        value = parsed.get("url")
        if isinstance(value, str):
            return value.strip()
    return ""


def gateway_url() -> str:
    for candidate in (
        os.environ.get("STUDIOHUB_GATEWAY_URL"),
        _settings().get("gateway_url"),
        _endpoint_gateway_url(),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip().rstrip("/")
    return DEFAULT_GATEWAY_URL


def lease_seconds() -> float:
    # The Gateway is the authority on the floor (15 s); this Mac only refuses nonsense so a
    # slow beat interval cannot be configured here.
    try:
        value = float(_settings().get("lease_seconds"))
    except (TypeError, ValueError):
        value = DEFAULT_LEASE_SECONDS
    return min(max(value, 0.05), 3600.0)


def poll_seconds() -> float:
    try:
        value = float(_settings().get("poll_seconds"))
    except (TypeError, ValueError):
        value = DEFAULT_POLL_SECONDS
    return min(max(value, 0.5), 300.0)


def public_settings() -> dict[str, Any]:
    """What the app reads: the switch, where it points, and whether this Mac can act."""
    who = claimant(ensure=False)
    return {
        "enabled": enabled(),
        "gateway_url": gateway_url(),
        "lease_seconds": lease_seconds(),
        "poll_seconds": poll_seconds(),
        "claimant": None if who is None else who[1],
        "node_token": _read_grant() is not None,
        "path": str(SETTINGS_PATH),
    }


def write_settings(payload: dict[str, Any]) -> dict[str, Any]:
    """Write the owner's switch. Only the four knobs this file defines are kept."""
    value = _settings()
    for key in ("enabled", "gateway_url", "lease_seconds", "poll_seconds"):
        if key not in payload:
            continue
        raw = payload[key]
        if key == "gateway_url" and (raw is None or (isinstance(raw, str) and not raw.strip())):
            value.pop(key, None)
        elif raw is not None:
            value[key] = raw.strip() if isinstance(raw, str) else raw
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(SETTINGS_PATH, 0o600)
    reset_for_tests()
    return public_settings()


# -- the wire ---------------------------------------------------------------
def _answer(response: httpx.Response) -> Any:
    """The JSON body, or the Gateway's own refusal raised with its code and words."""
    if response.status_code == 204:
        return None
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if response.status_code >= 300:
        payload = payload if isinstance(payload, dict) else {}
        raise Refused(response.status_code, str(payload.get("code") or "POOL_REFUSED"),
                      str(payload.get("detail") or response.text[:200]))
    return payload


class Client:
    """One claimant's view of the Gateway's pool. Every call raises `Refused`, never guesses."""

    def __init__(self, base_url: str, token: str, *, timeout: httpx.Timeout | None = None) -> None:
        self.base_url = str(base_url or "").rstrip("/")
        self.token = str(token or "")
        self.timeout = timeout or _TIMEOUT

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        if not self.base_url or not self.token:
            raise Refused(401, "BAD_CREDENTIAL", "this Mac has no Gateway pool credential")
        try:
            response = httpx.request(method, self.base_url + path, json=body,
                                     headers={"Authorization": f"Bearer {self.token}"},
                                     timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise Refused(0, "GATEWAY_UNREACHABLE", f"could not reach the Gateway: {exc}") from exc
        return _answer(response)

    def upload_artifact(self, claim_id: str, fencing: int, media_type: str, path: str) -> Any:
        """Upload one finished file under this lease, before its answer.

        Streamed, never held whole: the door reads up to its ceiling and refuses past it. The
        same refusal the Gateway states is raised here unchanged, so the answer can say it.
        """
        if not self.base_url or not self.token:
            raise Refused(401, "BAD_CREDENTIAL", "this Mac has no Gateway pool credential")
        try:
            size = os.path.getsize(path)
        except OSError as exc:
            raise Refused(0, "ARTIFACT_UNREADABLE", f"the produced file cannot be read: {exc}") from exc
        if size > MAX_ARTIFACT_BYTES:
            raise Refused(413, "ARTIFACT_TOO_LARGE",
                          f"an artefact may be at most {MAX_ARTIFACT_BYTES} bytes")
        media = (media_type or "").split(";")[0].strip().lower() or "application/octet-stream"
        try:
            with open(path, "rb") as handle:
                response = httpx.post(
                    f"{self.base_url}/v1/fleet/claim/{claim_id}/artifact",
                    headers={"Authorization": f"Bearer {self.token}"},
                    files={"file": (os.path.basename(path), handle, media)},
                    data={"mediaType": media, "fencing": str(int(fencing))},
                    timeout=_UPLOAD_TIMEOUT)
        except httpx.HTTPError as exc:
            raise Refused(0, "GATEWAY_UNREACHABLE", f"could not reach the Gateway: {exc}") from exc
        return _answer(response)

    def claim(self, *, kind: str, node_id: str | None = None,
              resident_models: list[str] | tuple[str, ...] = (),
              lease_seconds_for: float | None = None) -> dict[str, Any] | None:
        claimant: dict[str, Any] = {"kind": kind}
        if node_id:
            claimant["node_id"] = node_id
        body: dict[str, Any] = {"claimant": claimant}
        if resident_models:
            body["resident_models"] = list(resident_models)
        if lease_seconds_for is not None:
            body["lease_seconds"] = lease_seconds_for
        return self._call("POST", "/v1/fleet/claim", body)

    def beat(self, claim_id: str | None = None, fencing: int | None = None) -> dict[str, Any]:
        return self._call("POST", "/v1/fleet/beat", {"claim_id": claim_id, "fencing": fencing})

    def release(self, claim_id: str, fencing: int) -> dict[str, Any]:
        return self._call("POST", "/v1/fleet/release", {"claim_id": claim_id, "fencing": fencing})

    def answer(self, claim_id: str, fencing: int, answer: dict[str, Any]) -> dict[str, Any]:
        return self._call("POST", "/v1/fleet/answer",
                          {"claim_id": claim_id, "fencing": fencing, "answer": answer})

    def mint_node_token(self, node_id: str) -> dict[str, Any]:
        return self._call("POST", "/v1/fleet/nodes", {"node_id": node_id})

    def list_node_tokens(self) -> list[dict[str, Any]]:
        return list((self._call("GET", "/v1/fleet/nodes") or {}).get("nodes") or [])

    def revoke_node_token(self, node_id: str) -> int:
        payload = self._call("DELETE", f"/v1/fleet/nodes/{node_id}") or {}
        return int(payload.get("revoked") or 0)


# -- who this Mac is to the pool -------------------------------------------
def _read_grant() -> dict[str, Any] | None:
    try:
        os.chmod(NODE_GRANT_FILE, 0o600)
        value = json.loads(NODE_GRANT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or not value.get("node_token"):
        return None
    return value


def _write_grant(token: str, base_url: str) -> None:
    NODE_GRANT_FILE.parent.mkdir(parents=True, exist_ok=True)
    NODE_GRANT_FILE.write_text(json.dumps({"node_token": token, "gateway_url": base_url}) + "\n",
                               encoding="utf-8")
    os.chmod(NODE_GRANT_FILE, 0o600)


def mint_node_token(node_id: str, *, client: Client | None = None) -> dict[str, Any]:
    """A controller mints one node's claim token through the Gateway; returned once."""
    return (client or controller_client()).mint_node_token(node_id)


def revoke_node_token(node_id: str, *, client: Client | None = None) -> int:
    return (client or controller_client()).revoke_node_token(node_id)


def controller_client() -> Client:
    return Client(gateway_url(), str(peers.current_fleet_token() or ""))


def clear_node_grant() -> bool:
    """Remove this Mac's locally held node claim token file, if present."""
    try:
        NODE_GRANT_FILE.unlink()
        return True
    except FileNotFoundError:
        return False


def request_local_node_token() -> dict[str, Any]:
    """Ask this node's controller for a fresh pool claim token and store it `0600`."""
    membership = fleet_nodes.membership()
    if not membership.get("member"):
        raise Refused(409, "NOT_A_NODE", "only a joined node Mac holds a node claim token")
    controller_url = str(membership.get("controller_url") or "").rstrip("/")
    credential = fleet_nodes.node_credential()
    if not controller_url or not credential:
        raise Refused(409, "CONTROLLER_UNAVAILABLE", "this node has no controller credential yet")
    try:
        response = httpx.post(controller_url + "/api/hub/fleet/claim-token",
                              headers={"X-Hub-Token": credential}, timeout=_TIMEOUT)
    except httpx.HTTPError as exc:
        raise Refused(502, "CONTROLLER_UNREACHABLE",
                      f"could not reach the controller for a claim token: {exc}") from exc
    payload = _answer(response) or {}
    token = str(payload.get("node_token") or "")
    base = str(payload.get("gateway_url") or gateway_url()).rstrip("/")
    if not token:
        raise Refused(502, "TOKEN_MISSING", "controller did not return a node claim token")
    _write_grant(token, base)
    return public_settings()


def _ensure_node_grant(membership: dict[str, Any]) -> dict[str, Any] | None:
    """Ask this Mac's controller for a claim token, once, and keep it `0600`.

    A node has no Gateway address or pool credential of its own: its controller mints the
    token through the Gateway and hands both back here. Minting again rotates the old token.
    """
    stored = _read_grant()
    if stored is not None:
        return stored
    controller_url = str(membership.get("controller_url") or "").rstrip("/")
    credential = fleet_nodes.node_credential()
    if not controller_url or not credential:
        return None
    try:
        response = httpx.post(controller_url + "/api/hub/fleet/claim-token",
                              headers={"X-Hub-Token": credential}, timeout=_TIMEOUT)
    except httpx.HTTPError as exc:
        log.warning("could not ask the controller for a claim token: %s", exc)
        return None
    if response.status_code != 200:
        log.warning("the controller refused a claim token: HTTP %s", response.status_code)
        return None
    payload = response.json()
    token = str(payload.get("node_token") or "")
    base = str(payload.get("gateway_url") or gateway_url()).rstrip("/")
    if not token:
        return None
    _write_grant(token, base)
    return {"node_token": token, "gateway_url": base}


def claimant(*, ensure: bool = True) -> tuple[Client, str, str | None] | None:
    """`(client, kind, node_id)` for this Mac, or `None` when it cannot act."""
    if not enabled():
        return None
    membership = fleet_nodes.membership()
    if membership.get("member"):
        grant = _ensure_node_grant(membership) if ensure else _read_grant()
        if grant is None:
            return None
        return (Client(grant.get("gateway_url") or gateway_url(), grant["node_token"]),
                "node", fleet_nodes.this_machine()["id"])
    token = str(peers.current_fleet_token() or "")
    if not token:
        return None
    return Client(gateway_url(), token), "controller", None


# -- running a claimed job --------------------------------------------------
#: Gateway modality -> this Hub's own. Voice work is submitted as `tts` there.
_MODALITY = {"tts": "voice"}
_REFERENCE_IMAGE_KEYS = ("reference_images", "image_assets", "input_images")


def _has_reference_images(job: dict[str, Any]) -> bool:
    params = job.get("params") if isinstance(job.get("params"), dict) else {}
    for container in (job, params):
        for key in _REFERENCE_IMAGE_KEYS:
            value = container.get(key)
            if value:
                return True
    return False


def _envelope(job: dict[str, Any]) -> dict[str, Any]:
    """The batch this Hub would have received had the Gateway pushed the same job.

    Plain JSON items only — the Gateway's reference-image upload path is not supported in
    the claim pool, so a claimed job requiring uploaded reference images is refused cleanly.
    """
    if _has_reference_images(job):
        raise Refused(
            422,
            "REFERENCE_IMAGES_UNSUPPORTED_IN_POOL",
            "Claim pool jobs currently do not support uploaded reference images.",
        )
    params = job.get("params") if isinstance(job.get("params"), dict) else {}
    item: dict[str, Any] = {"params": {k: v for k, v in params.items()
                                       if k not in ("prompt", "text", "seed")}}
    if params.get("prompt") is not None:
        item["prompt"] = params["prompt"]
    if params.get("text") is not None:
        item["text"] = params["text"]
    if params.get("seed") is not None:
        item["seed"] = params["seed"]
    return {
        "modality": _MODALITY.get(str(job.get("modality") or ""), job.get("modality")),
        "model": job.get("model_id"),
        "items": [item],
        "clientRequestId": str(job.get("job_id") or ""),
        "label": "gateway-kh",
    }


_TERMINAL = {"done", "error", "cancelled"}


def run_job_here(job: dict[str, Any], lost: threading.Event) -> dict[str, Any]:
    """Put one claimed job through this Hub's own broker and report its terminal answer.

    This is the same queue the Gateway's push path lands in (`POST /api/hub/jobs`), so a
    claimed job is placed and run by the code that already places and runs work. Output stays
    on the Mac that made it: the answer names the Hub batch; the Gateway's answer contract
    carries no artifact bytes.
    """
    from . import broker, ledger

    try:
        envelope = _envelope(job)
    except Refused as exc:
        return {"state": "failed", "error": {
            "code": exc.code, "detail": exc.detail, "retryable": False}}
    submitted = broker.submit_batch(envelope)
    if submitted.get("error"):
        return {"state": "failed", "error": {
            "code": str(submitted.get("code") or "SUBMIT_REFUSED"),
            "detail": str(submitted["error"]), "retryable": False}}
    batch_id = str(submitted["batch_id"])
    while True:
        if lost.is_set():
            raise _LeaseLost()
        batch = broker.batches.get(batch_id) or ledger.load_batch(batch_id) or {}
        items = batch.get("items") or []
        if items and all(item.get("state") in _TERMINAL for item in items):
            break
        time.sleep(0.2)
    item = items[0]
    if item.get("state") == "done":
        path = str(item.get("artifact_path") or "")
        artifacts = []
        if path and os.path.isfile(path):
            artifacts.append({"path": path,
                              "media_type": _media_type(path) or "application/octet-stream"})
        return {
            "state": "succeeded",
            "result": {
                "hub_batch_id": batch_id,
                "hub_machine": item.get("machine") or item.get("studio"),
                "hub_runtime_s": item.get("runtime_s") or item.get("duration_s"),
            },
            "artifacts": artifacts,
        }
    return {"state": "failed", "error": {
        "code": str(item.get("error_code") or "HUB_JOB_FAILED"),
        "detail": str(item.get("error") or f"the Hub's job ended {item.get('state')}"),
        "retryable": False}}


def _media_type(path: str) -> str | None:
    import mimetypes
    return mimetypes.guess_type(path)[0] if path else None


class _LeaseLost(Exception):
    """The Gateway refused a beat: this lease is not live, so its result must not be sent."""


class ClaimLoop:
    """One claimant's poll loop. `tick()` is one pass and is safe to call from a test."""

    def __init__(self, execute=None, *, stop: threading.Event | None = None) -> None:
        self.execute = execute or run_job_here
        self.stop = stop or threading.Event()
        self.last: dict[str, Any] | None = None
        self._thread: threading.Thread | None = None

    def run_forever(self) -> None:
        while not self.stop.is_set():
            try:
                self.last = self.tick()
            except Exception:  # noqa: BLE001 - a loop that dies silently stops all claims
                log.exception("claim pass failed; the next one retries")
            self.stop.wait(poll_seconds())

    def start(self) -> "ClaimLoop":
        self._thread = threading.Thread(target=self.run_forever, name="claim-pool",
                                        daemon=True)
        self._thread.start()
        return self

    def tick(self) -> dict[str, Any]:
        if not enabled():
            self.last = {"action": "off"}
            return self.last
        who = claimant()
        if who is None:
            self.last = {"action": "no-claimant"}
            return self.last
        client, kind, node_id = who
        try:
            found = client.claim(kind=kind, node_id=node_id,
                                 lease_seconds_for=lease_seconds())
        except Refused as exc:
            # CONTROLLER_LEASING is the node's normal "back off" answer, not a fault.
            self.last = {"action": "refused", "code": exc.code, "detail": exc.detail}
            return self.last
        if found is None:
            if kind == "controller":
                try:
                    client.beat()          # an idle controller stays live for its fleet
                except Refused as exc:
                    self.last = {"action": "beat-refused", "code": exc.code}
                    return self.last
            self.last = {"action": "idle"}
            return self.last
        self.last = self._run_lease(client, found)
        return self.last

    def _run_lease(self, client: Client, found: dict[str, Any]) -> dict[str, Any]:
        claim_id, fencing = str(found["claim_id"]), int(found["fencing"])
        lost = threading.Event()
        stop_beat = threading.Event()
        beat = threading.Thread(target=self._beat_loop,
                                args=(client, claim_id, fencing, lost, stop_beat), daemon=True)
        beat.start()
        try:
            verdict = self.execute(found["job"], lost)
        except _LeaseLost:
            return {"action": "lost", "claim_id": claim_id}
        finally:
            stop_beat.set()
            beat.join(timeout=2.0)
        if lost.is_set():
            # The job is back in the pool and may already be running elsewhere. Never answer.
            return {"action": "lost", "claim_id": claim_id}
        refusal = None
        if verdict.get("state") == "succeeded":
            verdict, refusal = self._upload(client, claim_id, fencing, verdict)
            if refusal is not None:
                # Never "succeeded" when the file did not arrive. `_upload` turned the verdict
                # into a failure in the Gateway's own words, which is what the answer carries.
                log.warning("claim %s: artefact upload refused (%s): %s",
                            claim_id, refusal.code, refusal.detail)
        try:
            client.answer(claim_id, fencing, verdict)
        except Refused as exc:
            if refusal is not None:
                return {"action": "upload-refused", "code": refusal.code,
                        "answer_code": exc.code, "claim_id": claim_id}
            return {"action": "answer-refused", "code": exc.code, "claim_id": claim_id}
        if refusal is not None:
            return {"action": "upload-refused", "code": refusal.code,
                    "state": verdict["state"], "claim_id": claim_id}
        return {"action": "answered", "claim_id": claim_id, "state": verdict["state"]}

    def _upload(self, client: Client, claim_id: str, fencing: int,
                verdict: dict[str, Any]) -> tuple[dict[str, Any], Refused | None]:
        """Send every produced file under the lease, then hand back the answer to settle with.

        The lease is checked inside the Gateway before a byte is kept, so a refused upload
        settles nothing. On a refusal the job is answered **failed** with the Gateway's own
        code and words; a text-only job (no paths) is answered exactly as before.
        """
        produced = [a for a in (verdict.get("artifacts") or []) if isinstance(a, dict)
                    and a.get("path")]
        if not produced:
            return verdict, None
        declared: list[dict[str, Any]] = []
        for index, artifact in enumerate(produced):
            path, media = str(artifact["path"]), str(artifact.get("media_type")
                                                   or "application/octet-stream")
            try:
                client.upload_artifact(claim_id, fencing, media, path)
            except Refused as exc:
                return ({"state": "failed", "error": {
                    "code": exc.code, "detail": exc.detail, "retryable": False}}, exc)
            declared.append({"asset_id": str(index), "media_type": media,
                             "bytes": os.path.getsize(path)})
        return {**verdict, "artifacts": declared}, None

    def _beat_loop(self, client: Client, claim_id: str, fencing: int,
                   lost: threading.Event, stop: threading.Event) -> None:
        span = max(0.05, lease_seconds() / 3.0)
        while not stop.wait(span):
            try:
                client.beat(claim_id, fencing)
            except Refused as exc:
                if exc.code == "LEASE_LAPSED":
                    lost.set()
                return
            except Exception:  # noqa: BLE001 - one bad beat is retried next tick
                log.warning("claim beat failed; trying again")


_loop: ClaimLoop | None = None
_loop_lock = threading.Lock()


def start() -> ClaimLoop | None:
    """Start the pool loop when this Mac's switch is on. Off: nothing runs."""
    global _loop
    with _loop_lock:
        if not enabled():
            return None
        if _loop is None:
            _loop = ClaimLoop().start()
        return _loop


def stop() -> None:
    global _loop
    with _loop_lock:
        if _loop is not None:
            _loop.stop.set()
            _loop = None
