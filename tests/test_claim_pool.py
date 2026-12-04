"""Unit tests for claim_pool default URL resolution, image-ref refusal, and routes."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

os.environ.setdefault("STUDIOHUB_DATA_DIR", tempfile.mkdtemp(prefix="hub-claim-pool-test-"))

from components.hub import standalone
from components.hub.backend import auth, claim_pool


class ClaimPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        claim_pool.reset_for_tests()

    def tearDown(self) -> None:
        claim_pool.reset_for_tests()

    def test_default_gateway_url_is_8787(self) -> None:
        self.assertEqual(claim_pool.DEFAULT_GATEWAY_URL, "http://127.0.0.1:8787")

    def test_gateway_url_resolution_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            settings_path = tmp_root / "fleet-claims.local.json"
            kh_dir = tmp_root / ".kh"
            kh_dir.mkdir(parents=True)
            endpoint_file = kh_dir / "gateway-endpoint.json"

            with mock.patch.object(claim_pool, "SETTINGS_PATH", settings_path), \
                    mock.patch.object(Path, "home", return_value=tmp_root), \
                    mock.patch.dict(os.environ, {"STUDIOHUB_GATEWAY_URL": ""}):
                claim_pool.reset_for_tests()
                self.assertEqual(claim_pool.gateway_url(), "http://127.0.0.1:8787")

                endpoint_file.write_text(json.dumps({"url": "http://127.0.0.1:9191/"}), encoding="utf-8")
                self.assertEqual(claim_pool.gateway_url(), "http://127.0.0.1:9191")

                settings_path.write_text(json.dumps({"enabled": True, "gateway_url": "http://127.0.0.1:9292/"}),
                                         encoding="utf-8")
                claim_pool.reset_for_tests()
                self.assertEqual(claim_pool.gateway_url(), "http://127.0.0.1:9292")

                with mock.patch.dict(os.environ, {"STUDIOHUB_GATEWAY_URL": "http://127.0.0.1:9393/"}):
                    self.assertEqual(claim_pool.gateway_url(), "http://127.0.0.1:9393")

    def test_write_settings_preserves_existing_keys_and_clears_blank_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            settings_path = tmp_root / "fleet-claims.local.json"
            with mock.patch.object(claim_pool, "SETTINGS_PATH", settings_path), \
                    mock.patch.object(claim_pool, "claimant", return_value=None), \
                    mock.patch.object(claim_pool, "_read_grant", return_value=None), \
                    mock.patch.object(Path, "home", return_value=tmp_root), \
                    mock.patch.dict(os.environ, {"STUDIOHUB_GATEWAY_URL": ""}):
                claim_pool.write_settings({"enabled": False, "gateway_url": "http://127.0.0.1:9400"})
                updated = claim_pool.write_settings({"enabled": True})
                self.assertTrue(updated["enabled"])
                self.assertEqual(updated["gateway_url"], "http://127.0.0.1:9400")

                cleared = claim_pool.write_settings({"gateway_url": ""})
                self.assertTrue(cleared["enabled"])
                self.assertEqual(cleared["gateway_url"], "http://127.0.0.1:8787")

    def test_reference_images_rejected_in_envelope_and_run_job_here(self) -> None:
        for field in ("reference_images", "image_assets", "input_images"):
            with self.subTest(field=field):
                job = {
                    "job_id": "job-1",
                    "modality": "image",
                    "model_id": "flux2-klein-4b-mlx-4bit",
                    "params": {"prompt": "test", field: [{"id": "img-1"}]},
                }
                with self.assertRaises(claim_pool.Refused) as caught:
                    claim_pool._envelope(job)
                self.assertEqual(caught.exception.code, "REFERENCE_IMAGES_UNSUPPORTED_IN_POOL")
                self.assertEqual(
                    caught.exception.detail,
                    "Claim pool jobs currently do not support uploaded reference images.",
                )

                with mock.patch("components.hub.backend.broker.submit_batch") as submit_mock:
                    result = claim_pool.run_job_here(job, threading.Event())
                submit_mock.assert_not_called()
                self.assertEqual(result, {
                    "state": "failed",
                    "error": {
                        "code": "REFERENCE_IMAGES_UNSUPPORTED_IN_POOL",
                        "detail": "Claim pool jobs currently do not support uploaded reference images.",
                        "retryable": False,
                    },
                })

    def test_claim_pool_and_claim_token_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            settings_path = tmp_root / "fleet-claims.local.json"
            grant_path = tmp_root / "fleet_claim_token.json"
            with mock.patch.object(auth, "load_token", return_value="test-hub-token"):
                app = standalone.create_app()
            client = TestClient(app)
            headers = {"X-Hub-Token": "test-hub-token"}

            with mock.patch.object(auth, "load_token", return_value="test-hub-token"), \
                    mock.patch.object(claim_pool, "SETTINGS_PATH", settings_path), \
                    mock.patch.object(claim_pool, "NODE_GRANT_FILE", grant_path), \
                    mock.patch.object(Path, "home", return_value=tmp_root), \
                    mock.patch.dict(os.environ, {"STUDIOHUB_GATEWAY_URL": ""}), \
                    mock.patch.object(claim_pool, "claimant", return_value=None):
                res = client.get("/api/hub/fleet/claim-pool", headers=headers)
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json()["gateway_url"], "http://127.0.0.1:8787")
                self.assertFalse(res.json()["enabled"])

                put_res = client.put(
                    "/api/hub/fleet/claim-pool",
                    headers=headers,
                    json={"enabled": True, "gateway_url": "http://127.0.0.1:8888"},
                )
                self.assertEqual(put_res.status_code, 200)
                self.assertTrue(put_res.json()["enabled"])
                self.assertEqual(put_res.json()["gateway_url"], "http://127.0.0.1:8888")

                with mock.patch.object(
                    claim_pool,
                    "request_local_node_token",
                    return_value={**put_res.json(), "node_token": True, "claimant": "node"},
                ):
                    post_res = client.post("/api/hub/fleet/claim-token", headers=headers)
                self.assertEqual(post_res.status_code, 200)
                self.assertTrue(post_res.json()["node_token"])

                grant_path.write_text(json.dumps({"node_token": "gcn_test"}), encoding="utf-8")
                del_res = client.delete("/api/hub/fleet/claim-token", headers=headers)
                self.assertEqual(del_res.status_code, 200)
                self.assertFalse(del_res.json()["node_token"])
                self.assertFalse(grant_path.exists())


if __name__ == "__main__":
    unittest.main()
