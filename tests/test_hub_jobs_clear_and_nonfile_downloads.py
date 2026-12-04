"""Unit tests for Wave 2 non-file download/import settlement and job-history clear routes."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

os.environ.setdefault("STUDIOHUB_DATA_DIR", tempfile.mkdtemp(prefix="hub-wave2-test-"))

from components import model_packages
from components.hub import model_downloads, standalone
from components.hub.backend import auth, broker, transcription_jobs


class NonFileDownloadSettlementTests(unittest.TestCase):
    def tearDown(self) -> None:
        model_downloads._import_threads.clear()

    def test_reconcile_preserves_active_import_thread(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            store = {
                "runs": {
                    "imp-live": {
                        "id": "imp-live",
                        "kind": "import",
                        "package_id": "pkg-a",
                        "state": "running",
                        "started_at": 100.0,
                        "request": {"kind": "import", "root": str(data_dir / "model-download-runs" / "imp-live")},
                    },
                    "imp-stale": {
                        "id": "imp-stale",
                        "kind": "import",
                        "package_id": "pkg-b",
                        "state": "running",
                        "started_at": 100.0,
                        "request": {"kind": "import", "root": str(data_dir / "model-download-runs" / "imp-stale")},
                    },
                }
            }
            model_downloads._import_threads.add("imp-live")
            with mock.patch.object(model_downloads, "data_dir", return_value=data_dir):
                model_downloads._write(store)
                after = model_downloads.reconcile()

            self.assertEqual(after["runs"]["imp-live"]["state"], "running")
            self.assertEqual(after["runs"]["imp-stale"]["state"], "recovery_pending")

    def test_run_import_unexpected_exception_settles_to_error_with_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            run_root = data_dir / "model-download-runs" / "imp-boom"
            run_root.mkdir(parents=True)
            store = {
                "runs": {
                    "imp-boom": {
                        "id": "imp-boom",
                        "kind": "import",
                        "package_id": "pkg-boom",
                        "state": "running",
                        "started_at": 100.0,
                        "request": {
                            "kind": "import",
                            "root": str(run_root),
                            "library": str(data_dir / "lib"),
                            "source": str(data_dir / "src"),
                            "manifest": {"id": "pkg-boom"},
                            "catalog": {},
                        },
                    }
                }
            }
            model_downloads._import_threads.add("imp-boom")
            with mock.patch.object(model_downloads, "data_dir", return_value=data_dir), \
                    mock.patch.object(model_packages, "import_folder", side_effect=RuntimeError("boom on disk")):
                model_downloads._write(store)
                model_downloads._run_import("imp-boom")
                public = model_downloads.status("imp-boom")

            self.assertNotIn("imp-boom", model_downloads._import_threads)
            self.assertIsNotNone(public)
            assert public is not None
            self.assertEqual(public["state"], "error")
            self.assertEqual(public["error_tail"], "RuntimeError: boom on disk")

    def test_clear_finished_runs_removes_only_terminal_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            done_root = data_dir / "model-download-runs" / "run-done"
            err_root = data_dir / "model-download-runs" / "run-err"
            paused_root = data_dir / "model-download-runs" / "run-paused"
            for folder in (done_root, err_root, paused_root):
                folder.mkdir(parents=True)
            store = {
                "runs": {
                    "run-done": {"id": "run-done", "state": "done", "request": {"root": str(done_root)}},
                    "run-err": {"id": "run-err", "state": "error", "reason": "bad checksum", "request": {"root": str(err_root)}},
                    "run-paused": {"id": "run-paused", "state": "paused", "request": {"root": str(paused_root)}},
                }
            }
            with mock.patch.object(model_downloads, "data_dir", return_value=data_dir):
                model_downloads._write(store)
                single = model_downloads.clear_finished_runs(run_id="run-err")
                self.assertEqual(single, {"cleared": 1, "run_ids": ["run-err"]})
                self.assertFalse(err_root.exists())
                self.assertTrue(done_root.exists())

                rest = model_downloads.clear_finished_runs()
                self.assertEqual(rest, {"cleared": 1, "run_ids": ["run-done"]})
                self.assertFalse(done_root.exists())
                self.assertTrue(paused_root.exists())


class JobClearRoutesTests(unittest.TestCase):
    def test_transcription_clear_finished_batches_scopes_and_skips_active(self) -> None:
        rows = [
            {"id": "sub-done", "items": [{"index": 0, "state": "done"}]},
            {"id": "sub-err", "items": [{"index": 0, "state": "error"}]},
            {"id": "sub-live", "items": [{"index": 0, "state": "running"}]},
        ]
        with mock.patch.object(transcription_jobs, "_load_rows", return_value=rows), \
                mock.patch.object(transcription_jobs, "_remove_terminal_batch", return_value=42) as remove_mock:
            res = transcription_jobs.clear_finished_batches(batch_id="sub-err")

        self.assertEqual(res, {"cleared": 1, "reclaimed_bytes": 42, "batch_ids": ["sub-err"]})
        remove_mock.assert_called_once_with(rows[1])

    def test_clear_routes_dispatch_to_broker_transcription_and_downloads(self) -> None:
        with mock.patch.object(auth, "load_token", return_value="test-hub-token"):
            app = standalone.create_app()
        client = TestClient(app)
        headers = {"X-Hub-Token": "test-hub-token"}

        with mock.patch.object(auth, "load_token", return_value="test-hub-token"), \
                mock.patch.object(broker, "clear_finished_batches", return_value={"cleared": 2, "batch_ids": ["b1", "b2"]}) as clear_broker, \
                mock.patch.object(transcription_jobs, "clear_finished_batches", return_value={"cleared": 1, "reclaimed_bytes": 100, "batch_ids": ["t1"]}) as clear_sub:
            res = client.post("/api/hub/jobs/clear", headers=headers, json={})

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True, "cleared": 3, "batch_ids": ["b1", "b2", "t1"], "reclaimed_bytes": 100})
        clear_broker.assert_called_once_with(modality=None, batch_id=None)
        clear_sub.assert_called_once_with(batch_id=None)

        with mock.patch.object(auth, "load_token", return_value="test-hub-token"), \
                mock.patch.object(broker, "clear_finished_batches", return_value={"cleared": 1, "batch_ids": ["c1"]}) as clear_broker, \
                mock.patch.object(transcription_jobs, "clear_finished_batches") as clear_sub:
            chat_res = client.post("/api/hub/jobs/clear", headers=headers, json={"modality": "chat", "batch_id": "c1"})

        self.assertEqual(chat_res.status_code, 200)
        self.assertEqual(chat_res.json(), {"ok": True, "cleared": 1, "batch_ids": ["c1"], "reclaimed_bytes": 0})
        clear_broker.assert_called_once_with(modality="chat", batch_id="c1")
        clear_sub.assert_not_called()

        with mock.patch.object(auth, "load_token", return_value="test-hub-token"), \
                mock.patch.object(model_downloads, "clear_finished_runs", return_value={"cleared": 1, "run_ids": ["r1"]}) as clear_dl:
            dl_res = client.post("/api/hub/model-downloads/clear", headers=headers, json={"run_id": "r1"})

        self.assertEqual(dl_res.status_code, 200)
        self.assertEqual(dl_res.json(), {"ok": True, "cleared": 1, "run_ids": ["r1"]})
        clear_dl.assert_called_once_with(run_id="r1")


if __name__ == "__main__":
    unittest.main()
