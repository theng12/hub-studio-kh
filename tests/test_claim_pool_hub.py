"""The Hub half of the Gateway's fleet claim pool, against the wire contract.

What is proven here, in the owner's terms:

* a controller claims one job, runs it (the runner is stubbed — the real one is the Hub's
  own broker, `claim_pool.run_job_here`), and its answer settles the Gateway's job;
* a node token may not mint another node token, and a revoked token is refused;
* a controller's lease lapsing hands the job back, and a node then claims the same job with
  no attempt spent;
* a late answer from a lapsed lease is refused, and nothing is adopted;
* with the switch off, not one request leaves the Mac and no loop starts.

The Gateway end is a faithful stand-in for Gateway 0.2.312 `gateway/claim_pool.py` — the
same codes (`CONTROLLER_LEASING`, `LEASE_LAPSED`, `NODE_TOKEN_REFUSED`, `CONTROLLER_ONLY`),
the same one-live-lease-per-job rule, and the same fencing. The Gateway's own suite proves
the Gateway; this proves the Hub speaks it.
"""
from __future__ import annotations

import email.policy
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
import unittest
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from components.hub.backend import claim_pool, fleet_nodes, peers  # noqa: E402

CONTROLLER = "ctrl-1"
CONTROLLER_TOKEN = "controller" + "-fleet" + "-token"   # a test value, never a real credential


class FakeGateway:
    """The contract, in memory: one live lease per job, a fence per grant, node tokens."""

    def __init__(self, jobs: list[dict], *, lease_seconds: float = 60.0) -> None:
        self.jobs = {job["job_id"]: {**job, "state": "pending"} for job in jobs}
        self.leases: dict[str, dict] = {}
        self.heard: dict[str, float] = {}
        self.nodes: dict[str, dict] = {}
        self.answers: list[dict] = []
        self.uploads: list[dict] = []
        self.requests: list[tuple[str, str]] = []
        self.lease_seconds = lease_seconds
        self.max_artifact_bytes = 256 * 1024 * 1024
        self.enabled = True
        self._fencing = 0
        self._lock = threading.Lock()
        self.artifact_dir = Path(tempfile.mkdtemp(prefix="fake-gateway-artifacts-"))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.artifact_dir, ignore_errors=True)

    # -- state helpers -----------------------------------------------------
    def lapse_leases(self) -> None:
        with self._lock:
            for row in self.leases.values():
                if row["state"] == "active":
                    row["expires_at"] = 0.0

    def _sweep(self, now: float) -> None:
        for row in self.leases.values():
            if row["state"] == "active" and row["expires_at"] <= now:
                row["state"] = "lapsed"
                job = self.jobs.get(row["job_id"])
                if job is not None and job["state"] == "running":
                    job["state"] = "pending"     # back in the pool, no attempt spent

    def _live(self, controller_id: str, now: float) -> bool:
        heard = self.heard.get(controller_id)
        return heard is not None and 0 <= now - heard < self.lease_seconds

    def _claimant(self, header: str) -> dict:
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if token and token == CONTROLLER_TOKEN:
            return {"kind": "controller", "controller_id": CONTROLLER, "owner": CONTROLLER}
        row = self.nodes.get(token)
        if row and not row["revoked"]:
            return {"kind": "node", "controller_id": CONTROLLER, "node_id": row["node_id"],
                    "owner": f"{CONTROLLER}/{row['node_id']}"}
        raise _Refusal(401, "BAD_CREDENTIAL" if not token.startswith("gcn_")
                       else "NODE_TOKEN_REFUSED")

    def _grant(self, job_id: str, who: dict, span: float, now: float) -> dict:
        if any(row["state"] == "active" and row["job_id"] == job_id
               for row in self.leases.values()):
            return {}
        self._fencing += 1
        claim_id = "c_" + secrets.token_urlsafe(6)
        self.leases[claim_id] = {
            "claim_id": claim_id, "job_id": job_id, "owner": who["owner"],
            "owner_kind": who["kind"], "fencing": self._fencing, "lease_seconds": span,
            "expires_at": now + span, "state": "active",
        }
        self.jobs[job_id]["state"] = "running"
        return {"claim_id": claim_id, "fencing": self._fencing, "expires_at": now + span,
                "lease_seconds": span}

    def _answer_route(self, path: str, body: dict | None, who: dict) -> tuple[int, object]:
        if path == "/v1/fleet/claim":
            stated = (body or {}).get("claimant") or {}
            if str(stated.get("kind") or "") not in ("", who["kind"]):
                raise _Refusal(403, "CLAIMANT_MISMATCH")
            if (who["kind"] == "node"
                    and str(stated.get("node_id") or "") not in ("", who["node_id"])):
                raise _Refusal(403, "CLAIMANT_MISMATCH")
            with self._lock:
                now = time.time()
                self._sweep(now)
                if who["kind"] == "node" and self._live(who["controller_id"], now):
                    raise _Refusal(409, "CONTROLLER_LEASING")
                self.heard[who["controller_id"]] = now
                eligible = sorted(
                    (job for job in self.jobs.values() if job["state"] == "pending"),
                    key=lambda job: (job.get("created_at") or 0, job["job_id"]))
                span = float((body or {}).get("lease_seconds") or self.lease_seconds)
                for job in eligible:
                    lease = self._grant(job["job_id"], who, span, now)
                    if lease:
                        return 200, {**lease, "job": job}
                return 204, None
        if path == "/v1/fleet/beat":
            with self._lock:
                now = time.time()
                self._sweep(now)
                self.heard[who["controller_id"]] = now
                claim_id = (body or {}).get("claim_id")
                if claim_id is None:
                    return 200, {"heard_at": now}
                row = self.leases.get(str(claim_id))
                if not row or row["state"] != "active" or row["fencing"] != body.get("fencing"):
                    raise _Refusal(409, "LEASE_LAPSED")
                if row["owner"] != who["owner"]:
                    raise _Refusal(403, "LEASE_NOT_YOURS")
                row["expires_at"] = now + row["lease_seconds"]
                return 200, {"claim_id": claim_id, "fencing": row["fencing"],
                             "expires_at": row["expires_at"]}
        if path == "/v1/fleet/release":
            with self._lock:
                row = self.leases.get(str((body or {}).get("claim_id")))
                if not row or row["state"] != "active" or row["fencing"] != body.get("fencing"):
                    raise _Refusal(409, "LEASE_LAPSED")
                row["state"] = "released"
                self.jobs[row["job_id"]]["state"] = "pending"
                return 200, {"released": True}
        if path == "/v1/fleet/answer":
            with self._lock:
                self._sweep(time.time())
                row = self.leases.get(str((body or {}).get("claim_id")))
                if not row or row["state"] != "active" or row["fencing"] != body.get("fencing"):
                    raise _Refusal(409, "LEASE_LAPSED")   # refused, nothing recorded
                if row["owner"] != who["owner"]:
                    raise _Refusal(403, "LEASE_NOT_YOURS")
                verdict = body.get("answer") or {}
                if verdict.get("state") not in ("succeeded", "failed"):
                    raise _Refusal(422, "ANSWER_INVALID")
                declared = verdict.get("artifacts") if isinstance(verdict.get("artifacts"),
                                                                  list) else []
                job = self.jobs[row["job_id"]]
                if verdict["state"] == "succeeded" and declared:
                    present = [a for a in (job.get("artifacts") or [])
                               if a.get("path") and os.path.isfile(str(a["path"]))]
                    if len(present) < len(declared):
                        raise _Refusal(409, "ARTIFACTS_MISSING")
                row["state"] = "answered"
                job["state"] = verdict["state"]
                self.answers.append({**body, "job_id": row["job_id"]})
                return 200, {"settled": True, "state": verdict["state"],
                             "job_id": row["job_id"]}
        if path == "/v1/fleet/nodes" and body is not None:
            if who["kind"] != "controller":
                raise _Refusal(403, "CONTROLLER_ONLY")
            node_id = str(body.get("node_id") or "")
            with self._lock:
                for token, row in self.nodes.items():
                    if row["node_id"] == node_id and not row["revoked"]:
                        row["revoked"] = True
                token = "gcn_" + secrets.token_urlsafe(32)
                self.nodes[token] = {"node_id": node_id, "revoked": False}
            return 200, {"controller_id": CONTROLLER, "node_id": node_id, "node_token": token}
        if path == "/v1/fleet/nodes":
            if who["kind"] != "controller":
                raise _Refusal(403, "CONTROLLER_ONLY")
            return 200, {"nodes": [{"node_id": row["node_id"],
                                    "revoked_at": time.time() if row["revoked"] else None}
                                   for row in self.nodes.values()]}
        raise _Refusal(404, "NOT_FOUND")

    def _upload_route(self, path: str, content_type: str, raw: bytes, who: dict) -> tuple[int, object]:
        """POST /v1/fleet/claim/<claim_id>/artifact — fence first, then keep the bytes."""
        claim_id = path.split("/")[4]
        parsed = BytesParser(policy=email.policy.default).parsebytes(
            b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw)
        fields: dict[str, str] = {}
        file_bytes = b""
        for part in parsed.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if name == "file":
                file_bytes = part.get_payload(decode=True) or b""
            elif name:
                fields[str(name)] = (part.get_payload(decode=True) or b"").decode()
        with self._lock:
            self._sweep(time.time())
            try:
                fence = int(fields.get("fencing") or "")
            except ValueError:
                raise _Refusal(422, "FENCE_INVALID") from None
            row = self.leases.get(claim_id)
            if not row or row["state"] != "active" or row["fencing"] != fence:
                raise _Refusal(409, "LEASE_LAPSED")     # nothing kept
            if row["owner"] != who["owner"]:
                raise _Refusal(403, "LEASE_NOT_YOURS")
            declared = (fields.get("mediaType") or "").split(";")[0].strip().lower()
            if not declared or "/" not in declared:
                raise _Refusal(422, "ARTIFACT_INVALID")
            if len(file_bytes) > self.max_artifact_bytes:
                raise _Refusal(413, "ARTIFACT_TOO_LARGE",
                               f"an artefact may be at most {self.max_artifact_bytes} bytes")
            if not file_bytes:
                raise _Refusal(422, "ARTIFACT_INVALID")
            job = self.jobs[row["job_id"]]
            index = len(job.get("artifacts") or [])
            stored = self.artifact_dir / f"{row['job_id']}-{index}.bin"
            stored.write_bytes(file_bytes)
            job.setdefault("artifacts", []).append(
                {"asset_id": str(index), "path": str(stored),
                 "media_type": declared, "bytes": len(file_bytes)})
            job["state"] = "succeeded"       # `settle_result` settles on the upload
            self.uploads.append({"claim_id": claim_id, "media_type": declared,
                                 "content": file_bytes, "path": str(stored)})
        return 200, {"uploaded": True, "job_id": row["job_id"], "bytes": len(file_bytes)}

    def _handler(self):
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:   # a test server says nothing
                pass

            def _body(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                return json.loads(raw) if raw else {}

            def _serve(self, method: str) -> None:
                gateway.requests.append((method, self.path))
                if not gateway.enabled:
                    return self._send(503, {"code": "CLAIM_POOL_OFF"})
                try:
                    who = gateway._claimant(self.headers.get("Authorization") or "")
                    path = self.path.split("?", 1)[0]
                    if (method == "POST" and path.startswith("/v1/fleet/claim/")
                            and path.endswith("/artifact")):
                        length = int(self.headers.get("Content-Length") or 0)
                        raw = self.rfile.read(length) if length else b""
                        status, payload = gateway._upload_route(
                            path, self.headers.get("Content-Type") or "", raw, who)
                        return self._send(status, payload)
                    body = self._body() if method in ("POST", "PUT") else None
                    if method == "DELETE" and path.startswith("/v1/fleet/nodes/"):
                        if who["kind"] != "controller":
                            raise _Refusal(403, "CONTROLLER_ONLY")
                        node_id = path.rsplit("/", 1)[-1]
                        count = 0
                        with gateway._lock:
                            for row in gateway.nodes.values():
                                if row["node_id"] == node_id and not row["revoked"]:
                                    row["revoked"] = True
                                    count += 1
                        return self._send(200, {"revoked": count})
                    status, payload = gateway._answer_route(path, body, who)
                    return self._send(status, payload)
                except _Refusal as exc:
                    return self._send(exc.status, {"code": exc.code, "detail": exc.detail})

            def _send(self, status: int, payload) -> None:
                raw = b"" if payload is None else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                self._serve("GET")

            def do_POST(self) -> None:
                self._serve("POST")

            def do_DELETE(self) -> None:
                self._serve("DELETE")

        return Handler


class _Refusal(Exception):
    def __init__(self, status: int, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.detail = detail or code


def _job(job_id: str = "job-1", model: str = "flow::image-to-image-v3") -> dict:
    return {"job_id": job_id, "modality": "image", "model_id": model,
            "params": {"prompt": "a quiet harbour", "seed": 7}, "priority": "normal",
            "caller": "story", "created_at": time.time()}


class ClaimPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

        self._old = (claim_pool.SETTINGS_PATH, claim_pool.NODE_GRANT_FILE,
                     peers.FLEET_TOKEN_FILE, peers.SHARED_STUDIO_TOKEN_FILE)
        claim_pool.SETTINGS_PATH = self.root / "fleet-claims.local.json"
        claim_pool.NODE_GRANT_FILE = self.root / "fleet_claim_token.json"
        peers.FLEET_TOKEN_FILE = self.root / ".fleet_token"
        peers.SHARED_STUDIO_TOKEN_FILE = self.root / ".kh_studio_token"
        peers.set_fleet_token(CONTROLLER_TOKEN)
        claim_pool.reset_for_tests()

        self.gateway = FakeGateway([_job()], lease_seconds=0.15)
        self.addCleanup(self.gateway.close)
        self.write_settings({"enabled": True, "gateway_url": self.gateway.url,
                             "lease_seconds": 0.15})

    def tearDown(self) -> None:
        (claim_pool.SETTINGS_PATH, claim_pool.NODE_GRANT_FILE,
         peers.FLEET_TOKEN_FILE, peers.SHARED_STUDIO_TOKEN_FILE) = self._old
        claim_pool.reset_for_tests()

    def write_settings(self, value: dict) -> None:
        claim_pool.SETTINGS_PATH.write_text(json.dumps(value), encoding="utf-8")
        claim_pool.reset_for_tests()

    def as_controller(self):
        return patch.object(fleet_nodes, "membership", return_value={"member": False})

    def as_node(self, node_id: str = "office-imac"):
        return patch.multiple(
            fleet_nodes,
            membership=lambda: {"member": True, "controller_url": "http://127.0.0.1:1"},
            this_machine=lambda: {"id": node_id, "name": node_id},
        )

    # -- one job, claimed, run and settled ---------------------------------
    def test_a_controller_claims_runs_and_settles_one_job(self) -> None:
        ran: list[str] = []

        def execute(job, lost):
            ran.append(job["job_id"])
            return {"state": "succeeded", "result": {"hub_batch_id": "b1"},
                    "media_type": "image/png"}

        loop = claim_pool.ClaimLoop(execute)
        with self.as_controller():
            result = loop.tick()

        self.assertEqual("answered", result["action"], result)
        self.assertEqual(["job-1"], ran)
        self.assertEqual("succeeded", self.gateway.jobs["job-1"]["state"])
        self.assertEqual(1, len(self.gateway.answers))
        self.assertEqual("job-1", self.gateway.answers[0]["job_id"])
        self.assertTrue(self.gateway.heard.get(CONTROLLER), "a claim is controller liveness")

    def test_an_idle_controller_stays_live(self) -> None:
        self.gateway.jobs.clear()
        with self.as_controller():
            result = claim_pool.ClaimLoop(lambda job, lost: {}).tick()
        self.assertEqual("idle", result["action"])
        self.assertIn(CONTROLLER, self.gateway.heard)

    # -- node tokens -------------------------------------------------------
    def test_a_node_token_cannot_act_as_its_controller(self) -> None:
        with self.as_controller():
            minted = claim_pool.mint_node_token("office-imac")
        self.assertTrue(minted["node_token"].startswith("gcn_"))
        node = claim_pool.Client(self.gateway.url, minted["node_token"])

        with self.assertRaises(claim_pool.Refused) as refused:
            node.mint_node_token("another-mac")
        self.assertEqual(("CONTROLLER_ONLY", 403),
                         (refused.exception.code, refused.exception.status))

        # It may claim for exactly the node it is.
        with self.as_node():
            with self.assertRaises(claim_pool.Refused):
                node.claim(kind="node", node_id="some-other-mac")
        self.assertEqual("pending", self.gateway.jobs["job-1"]["state"])

    def test_a_revoked_node_token_is_refused(self) -> None:
        with self.as_controller():
            minted = claim_pool.mint_node_token("office-imac")
            node = claim_pool.Client(self.gateway.url, minted["node_token"])
            # The node can act first.
            node.claim(kind="node", node_id="office-imac")
            self.assertEqual("running", self.gateway.jobs["job-1"]["state"])

            self.assertEqual(1, claim_pool.revoke_node_token("office-imac"))
            with self.assertRaises(claim_pool.Refused) as refused:
                node.claim(kind="node", node_id="office-imac")
        self.assertEqual("NODE_TOKEN_REFUSED", refused.exception.code)

    # -- lapse, hand-back, a node claims ----------------------------------
    def test_a_lapsed_controller_lease_hands_the_job_to_a_node(self) -> None:
        with self.as_controller():
            controller = claim_pool.controller_client()
            first = controller.claim(kind="controller")
            self.assertIsNotNone(first)
            minted = claim_pool.mint_node_token("office-imac")

        # The node is refused while the controller is live ...
        node = claim_pool.Client(self.gateway.url, minted["node_token"])
        with self.assertRaises(claim_pool.Refused) as refused:
            node.claim(kind="node", node_id="office-imac")
        self.assertEqual("CONTROLLER_LEASING", refused.exception.code)

        # ... then the controller's lease lapses (it stopped beating) and the job is back.
        self.gateway.lapse_leases()
        time.sleep(0.2)
        found = node.claim(kind="node", node_id="office-imac")
        self.assertIsNotNone(found, "the node claimed after the controller's lease lapsed")
        self.assertEqual("job-1", found["job"]["job_id"])
        self.assertGreater(found["fencing"], first["fencing"], "a new grant gets a new fence")
        self.assertEqual("running", self.gateway.jobs["job-1"]["state"])

    def test_a_late_answer_is_refused_and_nothing_is_adopted(self) -> None:
        with self.as_controller():
            controller = claim_pool.controller_client()
            old = controller.claim(kind="controller")
            minted = claim_pool.mint_node_token("office-imac")
        node = claim_pool.Client(self.gateway.url, minted["node_token"])

        self.gateway.lapse_leases()
        time.sleep(0.2)
        node.claim(kind="node", node_id="office-imac")

        with self.assertRaises(claim_pool.Refused) as refused:
            controller.answer(old["claim_id"], old["fencing"],
                              {"state": "succeeded", "result": {"late": True}})
        self.assertEqual("LEASE_LAPSED", refused.exception.code)
        self.assertEqual([], self.gateway.answers, "a refused answer recorded nothing")
        self.assertEqual("running", self.gateway.jobs["job-1"]["state"])

    def test_a_lease_lost_mid_run_is_never_answered(self) -> None:
        def execute(job, lost):
            self.gateway.lapse_leases()
            time.sleep(0.15)          # the beat that follows gets LEASE_LAPSED
            return {"state": "succeeded", "result": {"must": "not be sent"}}

        loop = claim_pool.ClaimLoop(execute)
        with self.as_controller():
            result = loop.tick()
        self.assertEqual("lost", result["action"], result)
        self.assertEqual([], self.gateway.answers)

    def test_the_switch_off_means_no_request_and_no_loop(self) -> None:
        self.write_settings({"enabled": False, "gateway_url": self.gateway.url})
        n = len(self.gateway.requests)
        with self.as_controller():
            self.assertEqual({"action": "off"}, claim_pool.ClaimLoop().tick())
        self.assertEqual(n, len(self.gateway.requests), "off must not touch the Gateway")
        self.assertIsNone(claim_pool.start(), "off starts no loop")

    def test_a_missing_settings_file_is_off(self) -> None:
        claim_pool.SETTINGS_PATH.unlink()
        claim_pool.reset_for_tests()
        self.assertFalse(claim_pool.enabled())
        self.write_settings({"enabled": "true"})       # a string is not an explicit true
        self.assertFalse(claim_pool.enabled())

    # -- the real runner: the Hub's own queue ---------------------------------
    def test_a_claimed_job_runs_through_the_hub_queue_and_settles(self) -> None:
        """`run_job_here` is the shipped runner: claimed job -> broker batch -> upload -> answer."""
        from components.hub.backend import broker

        payload = b"\x89PNG\r\n\x1a\n" + b"the harbour"
        produced = self.root / "harbour.png"
        produced.write_bytes(payload)
        envelopes: list[dict] = []
        batch_id = "batch-" + secrets.token_hex(4)

        def fake_submit(envelope):
            envelopes.append(envelope)
            broker.batches[batch_id] = {
                "id": batch_id, "modality": envelope["modality"], "model": envelope["model"],
                "created_at": time.time(),
                "items": [{"index": 0, "state": "done", "machine": "this-mac",
                           "artifact_path": str(produced), "runtime_s": 1.2}],
            }
            return {"batch_id": batch_id, "items": 1}

        self.addCleanup(lambda: broker.batches.pop(batch_id, None))
        with patch.object(broker, "submit_batch", fake_submit), self.as_controller():
            result = claim_pool.ClaimLoop().tick()      # the real executor, no stub

        self.assertEqual("answered", result["action"], result)
        self.assertEqual("flow::image-to-image-v3", envelopes[0]["model"])
        self.assertEqual("a quiet harbour", envelopes[0]["items"][0]["prompt"])
        # The bytes crossed before the answer, and the Gateway keeps them on disk.
        self.assertEqual(1, len(self.gateway.uploads))
        self.assertEqual(payload, self.gateway.uploads[0]["content"])
        self.assertEqual("image/png", self.gateway.uploads[0]["media_type"])
        answer = self.gateway.answers[0]["answer"]
        self.assertEqual("succeeded", answer["state"])
        self.assertEqual([{"asset_id": "0", "media_type": "image/png", "bytes": len(payload)}],
                         answer["artifacts"])
        self.assertEqual(batch_id, answer["result"]["hub_batch_id"])
        stored = self.gateway.jobs["job-1"]["artifacts"][0]["path"]
        self.assertEqual(payload, Path(stored).read_bytes(), "fetchable at the recorded path")

    def test_a_text_only_claimed_job_settles_with_no_upload(self) -> None:
        def execute(job, lost):
            return {"state": "succeeded", "result": {"text": "hello"}}

        with self.as_controller():
            result = claim_pool.ClaimLoop(execute).tick()
        self.assertEqual("answered", result["action"])
        self.assertEqual([], self.gateway.uploads)
        self.assertEqual("succeeded", self.gateway.jobs["job-1"]["state"])

    def test_a_lapsed_lease_at_upload_time_is_surfaced_and_never_succeeds(self) -> None:
        self.write_settings({"enabled": True, "gateway_url": self.gateway.url,
                             "lease_seconds": 60})      # the beat thread must not interfere
        produced = self.root / "late.png"
        produced.write_bytes(b"late pixels")

        def execute(job, lost):
            self.gateway.lapse_leases()                 # the lease lapses under the run
            return {"state": "succeeded", "result": {},
                    "artifacts": [{"path": str(produced), "media_type": "image/png"}]}

        with self.as_controller():
            result = claim_pool.ClaimLoop(execute).tick()

        self.assertEqual("upload-refused", result["action"], result)
        self.assertEqual("LEASE_LAPSED", result["code"])
        self.assertNotEqual("succeeded", self.gateway.jobs["job-1"]["state"],
                            "a refused upload must never read succeeded")
        self.assertEqual([], self.gateway.uploads, "nothing was kept")

    def test_an_oversize_result_is_refused_with_the_ceiling_named(self) -> None:
        self.gateway.max_artifact_bytes = 4
        produced = self.root / "too-big.png"
        produced.write_bytes(b"more than four bytes")

        def execute(job, lost):
            return {"state": "succeeded", "result": {},
                    "artifacts": [{"path": str(produced), "media_type": "image/png"}]}

        with self.as_controller():
            result = claim_pool.ClaimLoop(execute).tick()

        self.assertEqual("upload-refused", result["action"], result)
        self.assertEqual("ARTIFACT_TOO_LARGE", result["code"])
        self.assertEqual("failed", self.gateway.jobs["job-1"]["state"])
        error = self.gateway.answers[0]["answer"]["error"]
        self.assertEqual("ARTIFACT_TOO_LARGE", error["code"])
        self.assertIn("4 bytes", error["detail"])



    # -- the envelope the broker receives ---------------------------------
    def test_a_claimed_job_becomes_the_batch_a_push_would_have_sent(self) -> None:
        envelope = claim_pool._envelope({
            "job_id": "j-1", "modality": "tts", "model_id": "voice::clone",
            "params": {"text": "hello", "seed": 3, "speed": 1.1}})
        self.assertEqual("voice", envelope["modality"])
        self.assertEqual("voice::clone", envelope["model"])
        self.assertEqual("j-1", envelope["clientRequestId"])
        self.assertEqual([{"params": {"speed": 1.1}, "text": "hello", "seed": 3}],
                         envelope["items"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
