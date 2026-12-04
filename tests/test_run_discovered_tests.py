"""Unit tests for scripts/run_discovered_tests.py."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import run_discovered_tests as runner


class RunDiscoveredTestsUnitTests(unittest.TestCase):
    def test_discover_modules_filters_and_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("test_alpha.py", "test_beta.py", "test_gamma.py", "helper.py"):
                (root / name).write_text("def test_ok(): assert True\n", encoding="utf-8")

            self.assertEqual([p.name for p in runner.discover_modules(root)], ["test_alpha.py", "test_beta.py", "test_gamma.py"])
            self.assertEqual([p.name for p in runner.discover_modules(root, pattern="beta")], ["test_beta.py"])
            self.assertEqual([p.name for p in runner.discover_modules(root, limit=2)], ["test_alpha.py", "test_beta.py"])

    def test_runner_isolates_data_dir_and_reports_pass_fail_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pass_mod = root / "test_a_pass.py"
            fail_mod = root / "test_b_fail.py"
            slow_mod = root / "test_c_slow.py"
            seen_file = root / "seen_dirs.txt"

            pass_mod.write_text(
                f"import os\nfrom pathlib import Path\n"
                f"def test_ok():\n"
                f"    Path({str(seen_file)!r}).write_text(os.environ['STUDIOHUB_DATA_DIR'])\n"
                f"    assert Path(os.environ['STUDIOHUB_DATA_DIR']).is_dir()\n",
                encoding="utf-8",
            )
            fail_mod.write_text("def test_fail():\n    assert False, 'deliberate failure'\n", encoding="utf-8")
            slow_mod.write_text("import time\ndef test_slow():\n    time.sleep(5)\n", encoding="utf-8")

            ok_res = runner.run_module(pass_mod, python_exe=sys.executable, timeout=15.0, repo_root=runner.REPO_ROOT)
            self.assertEqual(ok_res["status"], "passed")
            recorded = seen_file.read_text(encoding="utf-8").strip()
            self.assertTrue(recorded)
            self.assertFalse(Path(recorded).exists(), "per-module STUDIOHUB_DATA_DIR temp dir should be cleaned up")

            fail_res = runner.run_module(fail_mod, python_exe=sys.executable, timeout=15.0, repo_root=runner.REPO_ROOT)
            self.assertEqual(fail_res["status"], "failed")
            self.assertIn("deliberate failure", fail_res["output_tail"])

            slow_res = runner.run_module(slow_mod, python_exe=sys.executable, timeout=0.4, repo_root=runner.REPO_ROOT)
            self.assertEqual(slow_res["status"], "timeout")

            summary = runner.build_summary([ok_res, fail_res, slow_res], timeout=0.4)
            self.assertEqual(summary["total"], 3)
            self.assertEqual(summary["passed"], 1)
            self.assertEqual(summary["failed"], 1)
            self.assertEqual(summary["timed_out"], 1)
            self.assertFalse(summary["ok"])
            self.assertEqual(json.loads(json.dumps(summary))["timed_out"], 1)


if __name__ == "__main__":
    unittest.main()
