#!/usr/bin/env python3
"""Run discovered tests/test_*.py modules one subprocess at a time under a bounded timeout."""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TESTS_DIR = REPO_ROOT / "tests"
GATE_PYTHON = REPO_ROOT / ".build" / "hub-gate" / "bin" / "python"


def resolve_python(explicit: str | None = None) -> str:
    """Choose the requested Python interpreter, else the repo gate venv, else sys.executable."""
    if explicit:
        return explicit
    if GATE_PYTHON.is_file() and os.access(GATE_PYTHON, os.X_OK):
        return str(GATE_PYTHON)
    return sys.executable


def discover_modules(tests_dir: Path, pattern: str | None = None, limit: int | None = None) -> list[Path]:
    """Return sorted top-level tests/test_*.py files matching an optional name pattern."""
    modules = sorted(path for path in tests_dir.glob("test_*.py") if path.is_file())
    if pattern:
        needle = pattern.lower()
        has_glob = any(ch in pattern for ch in "*?[]")
        modules = [
            path for path in modules
            if (
                (fnmatch.fnmatch(path.name.lower(), needle) or fnmatch.fnmatch(path.stem.lower(), needle))
                if has_glob
                else (needle in path.name.lower())
            )
        ]
    if limit is not None and limit >= 0:
        modules = modules[:limit]
    return modules


def _tail(text: str, limit: int = 800) -> str:
    stripped = text.strip()
    return stripped[-limit:] if len(stripped) > limit else stripped


def run_module(module: Path, *, python_exe: str, timeout: float, repo_root: Path) -> dict:
    """Execute one test module in an isolated STUDIOHUB_DATA_DIR subprocess."""
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hub-test-") as data_dir:
        env = dict(os.environ)
        env["STUDIOHUB_DATA_DIR"] = data_dir
        cmd = [python_exe, "-m", "pytest", "-q", str(module)]
        proc = subprocess.Popen(
            cmd,
            cwd=str(repo_root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        timed_out = False
        output = ""
        try:
            output, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            partial = exc.output
            if isinstance(partial, bytes):
                partial = partial.decode("utf-8", "replace")
            output = partial or ""
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            trailing, _ = proc.communicate()
            if trailing:
                output += trailing
        duration = round(time.monotonic() - started, 3)
        status = "timeout" if timed_out else ("passed" if proc.returncode == 0 else "failed")
        return {
            "module": module.name,
            "path": str(module),
            "status": status,
            "returncode": None if timed_out else proc.returncode,
            "duration_s": duration,
            "output_tail": _tail(output),
        }


def build_summary(results: list[dict], *, timeout: float) -> dict:
    passed = [row for row in results if row["status"] == "passed"]
    failed = [row for row in results if row["status"] == "failed"]
    timed_out = [row for row in results if row["status"] == "timeout"]
    return {
        "total": len(results),
        "passed": len(passed),
        "failed": len(failed),
        "timed_out": len(timed_out),
        "timeout_seconds": timeout,
        "ok": bool(results) and not failed and not timed_out,
        "results": results,
    }


def _print_human(summary: dict) -> None:
    for row in summary["results"]:
        tag = {"passed": "PASS", "failed": "FAIL", "timeout": "TIMEOUT"}[row["status"]]
        print(f"[{tag}] {row['module']} ({row['duration_s']:.2f}s)")
        if row["status"] != "passed" and row["output_tail"]:
            for line in row["output_tail"].splitlines():
                print(f"    {line}")
    print(
        f"Summary: {summary['passed']}/{summary['total']} passed, "
        f"{summary['failed']} failed, {summary['timed_out']} timed out "
        f"(timeout={summary['timeout_seconds']}s)"
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=60.0, help="Per-module timeout in seconds (default: 60)")
    parser.add_argument("--limit", type=int, default=None, help="Maximum number of modules to run")
    parser.add_argument("-k", "--pattern", default=None, help="Filter test_*.py module names by substring or glob")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON summary")
    parser.add_argument("--tests-dir", type=Path, default=DEFAULT_TESTS_DIR, help="Directory holding test_*.py")
    parser.add_argument("--python", default=None, help="Override Python interpreter running pytest")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.timeout <= 0:
        print("--timeout must be positive", file=sys.stderr)
        return 2
    modules = discover_modules(args.tests_dir, pattern=args.pattern, limit=args.limit)
    if not modules:
        summary = build_summary([], timeout=args.timeout)
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print(f"No test_*.py modules matched in {args.tests_dir}", file=sys.stderr)
        return 1
    python_exe = resolve_python(args.python)
    results = [
        run_module(module, python_exe=python_exe, timeout=args.timeout, repo_root=REPO_ROOT)
        for module in modules
    ]
    summary = build_summary(results, timeout=args.timeout)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        _print_human(summary)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
