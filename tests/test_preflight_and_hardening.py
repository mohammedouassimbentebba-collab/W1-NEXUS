"""Regression tests for Pre-Flight Hardening Gate, `validate` CLI, Truncation Flag,
Dual-Path (Native + Forced Fallback), and MPL-2.0 License Consistency.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import w1cip.preflight_validate as pv
from w1cip.native_accelerator import EXPECTED_CORE_ABI_VERSION, diagnose_native_status
from w1cip.native_sandbox import (
    EXPECTED_SANDBOX_ABI_VERSION,
    diagnose_sandbox_status,
    execute_sandboxed,
)


class TestPreflightAndHardening(unittest.TestCase):
    def test_01_sandbox_truncation_flag_when_output_exceeds_cap(self):
        """Pre-Flight Gate #3: exceeding max_capture_bytes must set truncated=True and cap output."""
        cmd = f'"{sys.executable}" -c "import sys; sys.stdout.write(\'X\' * 8192)"'
        res = execute_sandboxed(cmd, timeout_s=8.0, max_capture_bytes=1024)
        self.assertEqual(res.exit_code, 0)
        self.assertFalse(res.timed_out)
        self.assertTrue(res.truncated, "Expected truncated=True when 8192 bytes > 1024 cap")
        self.assertEqual(len(res.stdout), 1024)

    def test_02_sandbox_not_truncated_when_within_cap(self):
        """Output smaller than max_capture_bytes must set truncated=False."""
        cmd = f'"{sys.executable}" -c "print(\'SHORT_OK\')"'
        res = execute_sandboxed(cmd, timeout_s=8.0, max_capture_bytes=1024)
        self.assertEqual(res.exit_code, 0)
        self.assertFalse(res.truncated)
        self.assertIn("SHORT_OK", res.stdout)

    def test_03_preflight_validation_matches_active_mode(self):
        """Verifies run_preflight_validation succeeds in active mode (Native or Forced Fallback)."""
        native_disabled = os.environ.get("W1_DISABLE_NATIVE", "").strip().lower() in {"1", "true", "yes"}
        if native_disabled:
            report = pv.run_preflight_validation(strict_native=False)
            self.assertEqual(report["exit_code"], pv.EXIT_OK, json.dumps(report, indent=2))
            self.assertEqual(report["status"], "READY")
            crypto_check = next(c for c in report["checks"] if c["name"] == "cryptographic_integrity")
            self.assertEqual(crypto_check["algorithm"], "sha256")

            strict_report = pv.run_preflight_validation(strict_native=True)
            self.assertEqual(strict_report["exit_code"], pv.EXIT_NATIVE_ABI_OR_STALE)
        else:
            report = pv.run_preflight_validation(strict_native=True)
            self.assertEqual(report["exit_code"], pv.EXIT_OK, json.dumps(report, indent=2))
            self.assertEqual(report["status"], "READY")
            native_check = next(c for c in report["checks"] if c["name"] == "native_binaries")
            self.assertEqual(native_check["rust_core"]["abi_version"], EXPECTED_CORE_ABI_VERSION)
            self.assertFalse(native_check["rust_core"]["stale_binary"])
            self.assertEqual(native_check["c_sandbox"]["abi_version"], EXPECTED_SANDBOX_ABI_VERSION)
            self.assertFalse(native_check["c_sandbox"]["stale_binary"])

    def test_04_preflight_detects_stale_binary_stamp(self):
        """Stale binary build stamp mismatch must fail with EXIT_NATIVE_ABI_OR_STALE (10)."""
        fake_rust = dict(diagnose_native_status())
        fake_rust.update({
            "rust_core_available": True,
            "native_disabled": False,
            "abi_version": EXPECTED_CORE_ABI_VERSION,
            "build_stamp": "0000000000000000",
            "expected_build_stamp": "ffffffffffffffff",
            "stale_binary": True,
        })
        fake_c = dict(diagnose_sandbox_status())
        fake_c["native_disabled"] = False
        with (
            patch.object(pv, "diagnose_native_status", return_value=fake_rust),
            patch.object(pv, "diagnose_sandbox_status", return_value=fake_c),
        ):
            report = pv.run_preflight_validation(strict_native=False)
            self.assertEqual(report["exit_code"], pv.EXIT_NATIVE_ABI_OR_STALE)
            self.assertEqual(report["status"], "FAILED")

    def test_05_node_cli_validate_json_and_invalid_artifact_exit_code(self):
        """Verifies `node bin/w1-nexus.js validate` emits valid JSON and distinct exit codes."""
        env = dict(os.environ)
        env["PYTHON_EXEC"] = sys.executable

        ok_proc = subprocess.run(
            ["node", str(PROJECT_ROOT / "bin" / "w1-nexus.js"), "validate", "--json"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(ok_proc.returncode, 0, f"stderr={ok_proc.stderr}\nstdout={ok_proc.stdout}")
        payload = json.loads(ok_proc.stdout)
        self.assertEqual(payload["status"], "READY")
        self.assertEqual(payload["exit_code"], 0)

        bad_proc = subprocess.run(
            ["node", str(PROJECT_ROOT / "bin" / "w1-nexus.js"), "validate", "missing_artifact_xyz.json", "--json"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(bad_proc.returncode, pv.EXIT_ARTIFACT_INVALID)
        bad_payload = json.loads(bad_proc.stdout)
        self.assertEqual(bad_payload["exit_code"], pv.EXIT_ARTIFACT_INVALID)

    def test_06_forced_fallback_end_to_end_subprocess(self):
        """Proves W1_DISABLE_NATIVE=1 activates sha256 fallback and strict fail-closed error."""
        env = dict(os.environ)
        env["W1_DISABLE_NATIVE"] = "1"
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        code = "\n".join([
            "from w1cip.native_accelerator import compute_state_hash, NativeHashUnavailableError, diagnose_native_status",
            "from w1cip.native_sandbox import execute_sandboxed, diagnose_sandbox_status",
            "assert not diagnose_native_status()['rust_core_available']",
            "assert not diagnose_sandbox_status()['native_available']",
            "h = compute_state_hash(b'abc\\x00def')",
            "assert h.startswith('sha256:'), h",
            "try:",
            "    compute_state_hash(b'abc', allow_fallback=False)",
            "    raise SystemExit(99)",
            "except NativeHashUnavailableError:",
            "    pass",
            "r = execute_sandboxed('echo FALLBACK_OK', timeout_s=5.0)",
            "assert r.exit_code == 0 and r.backend == 'python_subprocess_fallback' and 'FALLBACK_OK' in r.stdout",
            "print('FORCED_FALLBACK_VERIFIED')",
        ])
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("FORCED_FALLBACK_VERIFIED", proc.stdout)

    def test_07_mpl2_license_consistency_across_project(self):
        """Verifies unified MPL-2.0 license across LICENSE, NOTICE, THIRD_PARTY_NOTICES, and source headers."""
        self.assertTrue((PROJECT_ROOT / "LICENSE").is_file())
        self.assertTrue((PROJECT_ROOT / "NOTICE").is_file())
        self.assertTrue((PROJECT_ROOT / "THIRD_PARTY_NOTICES.md").is_file())

        for rel in [
            "studio/server.js",
            "c_sandbox/w1_sandbox.h",
            "c_sandbox/w1_sandbox.c",
            "bin/w1-nexus.js",
            "README.md",
        ]:
            text = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("MPL-2.0", text, f"{rel} missing MPL-2.0 declaration")
            self.assertNotIn("Licensed under Apache-2.0", text, f"{rel} still has Apache-2.0 header")
            self.assertNotIn("License-Apache_2.0", text, f"{rel} still has Apache-2.0 badge")


if __name__ == "__main__":
    unittest.main()
