"""Unit tests for startup_control stop_services and owner lifecycle routes."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

os.environ.setdefault("STUDIOHUB_DATA_DIR", tempfile.mkdtemp(prefix="hub-startup-ctrl-test-"))

from components import model_packages, model_presets
from components.hub import standalone
from components.hub.backend import auth, startup_control


class StartupControlStopTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._audit_patch = mock.patch.object(startup_control, "DATA_DIR", Path(self._tmp.name))
        self._audit_patch.start()
        with startup_control._lock:
            startup_control._app.update({"open_at_login": None, "open_at_login_saved": None,
                                         "start_services_on_launch": None, "app_version": None,
                                         "last_update_error": None})
            startup_control._reported_at = 0.0
            startup_control._pending.clear()
            startup_control._outcomes.clear()
            startup_control._events.clear()

    def tearDown(self) -> None:
        self._audit_patch.stop()
        self._tmp.cleanup()

    def test_stop_services_is_in_actions(self) -> None:
        self.assertIn("stop_services", startup_control.ACTIONS)

    def test_stop_services_refuses_when_app_not_reporting(self) -> None:
        with self.assertRaises(startup_control.StartupRefused) as caught:
            asyncio.run(startup_control.request(
                "stop_services", studios={"voice": "up"}, wait=0.05,
            ))
        self.assertEqual(caught.exception.code, "APP_NOT_REPORTING")

    def test_stop_services_already_stopped_noop(self) -> None:
        result = asyncio.run(startup_control.request(
            "stop_services", studios={"voice": "down", "image": "down"}, wait=0.05,
        ))
        self.assertEqual(result["state"], "already_stopped")
        self.assertTrue(result["ok"])

    def test_stop_services_refuses_while_work_in_progress_unless_forced(self) -> None:
        startup_control.sync({"open_at_login": True, "start_services_on_launch": True})
        with mock.patch.object(startup_control, "active_work", return_value={"running": 1, "queued": 0}):
            with self.assertRaises(startup_control.StartupRefused) as caught:
                asyncio.run(startup_control.request(
                    "stop_services", studios={"voice": "up"}, wait=0.05,
                ))
            self.assertEqual(caught.exception.code, "WORK_IN_PROGRESS")

    def test_stop_services_hands_to_app_on_sync(self) -> None:
        startup_control.sync({"open_at_login": True, "start_services_on_launch": True})

        async def run_and_sync():
            task = asyncio.create_task(startup_control.request(
                "stop_services", studios={"voice": "up"}, wait=1.0,
            ))
            await asyncio.sleep(0.05)
            synced = startup_control.sync({"open_at_login": True, "start_services_on_launch": True})
            result = await task
            return synced, result

        with mock.patch.object(startup_control, "active_work", return_value={"running": 0, "queued": 0}):
            synced, result = asyncio.run(run_and_sync())
        self.assertEqual([req["action"] for req in synced["requests"]], ["stop_services"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "handed_to_app")
        self.assertEqual(result["action"], "stop_services")


class OwnerLifecycleRoutesTests(unittest.TestCase):
    def test_stop_startup_services_route_wires_to_startup_control(self) -> None:
        with mock.patch.object(auth, "load_token", return_value="test-hub-token"):
            app = standalone.create_app()
        client = TestClient(app)
        headers = {"X-Hub-Token": "test-hub-token"}

        with mock.patch.object(auth, "load_token", return_value="test-hub-token"), \
                mock.patch.object(
            startup_control, "request",
            new=mock.AsyncMock(return_value={"ok": True, "state": "handed_to_app", "action": "stop_services"}),
        ) as req_mock:
            res = client.post("/api/hub/service/startup-services/stop", headers=headers, json={"force": True})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["action"], "stop_services")
        self.assertTrue(req_mock.call_args.kwargs["force"])
        self.assertEqual(req_mock.call_args.args[0], "stop_services")

    def test_apply_model_preset_route_saves_and_queues_missing_packages(self) -> None:
        with mock.patch.object(auth, "load_token", return_value="test-hub-token"):
            app = standalone.create_app()
        client = TestClient(app)
        headers = {"X-Hub-Token": "test-hub-token"}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            library = root / "models"
            manifests_dir = root / "model-manifests"
            library.mkdir()
            manifests_dir.mkdir()
            preset = {
                "preset_id": "essentials-8",
                "name": "Essentials 8 GB",
                "memory_tier_gb": 8,
                "packages": ["pkg-installed", "pkg-missing", "pkg-too-big"],
            }
            manifests = {
                "pkg-installed": {"package_id": "pkg-installed", "model_id": "m1", "engine": "image-mflux"},
                "pkg-missing": {"package_id": "pkg-missing", "model_id": "m2", "engine": "image-mflux"},
                "pkg-too-big": {
                    "package_id": "pkg-too-big",
                    "model_id": "m3",
                    "engine": "image-mflux",
                    "qualification": {"minimum_unified_memory_gb": 64},
                },
            }
            for pkg_id, manifest in manifests.items():
                (manifests_dir / f"{pkg_id}.json").write_text(json.dumps(manifest), encoding="utf-8")

            def fake_preflight(manifest, lib, catalog=None):
                return {"state": "verified" if manifest["package_id"] == "pkg-installed" else "not_installed"}

            with mock.patch.object(auth, "load_token", return_value="test-hub-token"), \
                    mock.patch.dict(os.environ, {
                "STUDIOHUB_MODELS_DIR": str(library),
                "STUDIOHUB_MODEL_MANIFESTS": str(manifests_dir),
            }), \
                    mock.patch.object(model_presets, "by_id", return_value=preset), \
                    mock.patch.object(model_packages, "validate_manifest", side_effect=lambda m: m), \
                    mock.patch("components.hub.standalone_config.set_preset_choice", return_value="essentials-8"), \
                    mock.patch("components.model_packages.preflight", side_effect=fake_preflight), \
                    mock.patch("components.hub.model_downloads.start", return_value={"id": "run-1", "package_id": "pkg-missing"}) as start_mock, \
                    mock.patch("psutil.virtual_memory", return_value=mock.Mock(total=16 * (1024 ** 3))):
                res = client.post(
                    "/api/hub/model-presets/apply",
                    headers=headers,
                    json={"preset_id": "essentials-8"},
                )
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["preset_id"], "essentials-8")
            self.assertEqual(body["already_installed"], ["pkg-installed"])
            self.assertEqual([item["package_id"] for item in body["started"]], ["pkg-missing"])
            self.assertEqual([item["package_id"] for item in body["refused"]], ["pkg-too-big"])
            start_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
