"""W1™ NEXUS Pre-Flight Readiness Diagnostic (`validate`).

Performs deterministic pre-flight verification across:
1. Native binary loading, ABI version parity, and source build stamp freshness (stale DLL/SO detection).
2. Sandbox isolation diagnostics and live probe execution.
3. Cryptographic digest integrity (binary-safe NUL handling, explicit algorithm tagging, BLAKE3/fallback).
4. DAG acyclicity invariants and TransactionalState atomic rollback.
5. License compliance (MPL-2.0 consistency, LICENSE/NOTICE/THIRD_PARTY_NOTICES.md) and W1-CIP schemas.
6. Optional JSON artifact validation when a file path is provided.

Distinct exit codes:
  0  - All checks passed (READY)
  10 - Native library missing (under --strict-native), ABI mismatch, or stale binary
  11 - Sandbox diagnostic or live probe execution failure
  12 - Cryptographic integrity check failure
  13 - DAG acyclicity or TransactionalState invariant failure
  14 - License / compliance / configuration check failure
  15 - Supplied JSON artifact invalid
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from pathlib import Path
from typing import Any

from .native_accelerator import (
    EXPECTED_CORE_ABI_VERSION,
    NativeHashUnavailableError,
    TransactionalState,
    compute_state_hash,
    create_merkle_receipt,
    diagnose_native_status,
    verify_dag_acyclic,
)
from .native_sandbox import (
    EXPECTED_SANDBOX_ABI_VERSION,
    diagnose_sandbox_status,
    execute_sandboxed,
)

EXIT_OK = 0
EXIT_NATIVE_ABI_OR_STALE = 10
EXIT_SANDBOX_FAILURE = 11
EXIT_CRYPTO_FAILURE = 12
EXIT_DAG_OR_ORCHESTRATOR_FAILURE = 13
EXIT_LICENSE_OR_CONFIG_FAILURE = 14
EXIT_ARTIFACT_INVALID = 15

CANONICAL_BLAKE3_EMPTY = "blake3:af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"
CANONICAL_SHA256_EMPTY = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _check_native_binaries(strict_native: bool) -> dict[str, Any]:
    rust_diag = diagnose_native_status()
    c_diag = diagnose_sandbox_status()
    native_disabled = bool(rust_diag.get("native_disabled") or c_diag.get("native_disabled"))

    errors: list[str] = []
    warnings: list[str] = []

    if strict_native and native_disabled:
        errors.append("W1_DISABLE_NATIVE is set while --strict-native requires native binaries.")

    if not native_disabled:
        # Rust core check
        if not rust_diag.get("rust_core_available"):
            msg = f"Rust core unavailable: {rust_diag.get('load_error')}"
            if strict_native:
                errors.append(msg)
            else:
                warnings.append(msg)
        else:
            if rust_diag.get("abi_version") != EXPECTED_CORE_ABI_VERSION:
                errors.append(
                    f"Rust core ABI mismatch: got {rust_diag.get('abi_version')}, "
                    f"expected {EXPECTED_CORE_ABI_VERSION}."
                )
            if rust_diag.get("stale_binary"):
                errors.append(
                    f"Stale Rust core binary detected: compiled stamp={rust_diag.get('build_stamp')} "
                    f"!= source stamp={rust_diag.get('expected_build_stamp')}. "
                    "Run `python scripts/build_native.py`."
                )

        # C sandbox check
        if not c_diag.get("native_available"):
            msg = f"C sandbox unavailable: {c_diag.get('error')}"
            if strict_native:
                errors.append(msg)
            else:
                warnings.append(msg)
        else:
            if c_diag.get("abi_version") != EXPECTED_SANDBOX_ABI_VERSION:
                errors.append(
                    f"C sandbox ABI mismatch: got {c_diag.get('abi_version')}, "
                    f"expected {EXPECTED_SANDBOX_ABI_VERSION}."
                )
            if c_diag.get("stale_binary"):
                errors.append(
                    f"Stale C sandbox binary detected: compiled stamp={c_diag.get('build_stamp')} "
                    f"!= source stamp={c_diag.get('expected_build_stamp')}. "
                    "Run `python scripts/build_native.py`."
                )

    return {
        "name": "native_binaries",
        "ok": len(errors) == 0,
        "exit_code": EXIT_OK if not errors else EXIT_NATIVE_ABI_OR_STALE,
        "mode": "forced_fallback" if native_disabled else ("native_strict" if strict_native else "native_auto"),
        "rust_core": rust_diag,
        "c_sandbox": c_diag,
        "warnings": warnings,
        "errors": errors,
    }


def _check_sandbox_readiness() -> dict[str, Any]:
    diag = diagnose_sandbox_status()
    errors: list[str] = []
    warnings: list[str] = []

    is_windows = "windows" in platform.system().lower()
    is_linux = "linux" in platform.system().lower()
    if is_windows and diag.get("native_available"):
        if not diag.get("toctou_suspended_attach"):
            errors.append("Win32 sandbox missing TOCTOU suspended-attach guarantee.")
        if not diag.get("privilege_drop_supported"):
            errors.append("Win32 sandbox missing Low-Integrity privilege-drop guarantee.")
    if is_linux and diag.get("native_available") and diag.get("native_execute_supported"):
        if not diag.get("privilege_drop_supported"):
            errors.append("Linux sandbox missing PR_SET_NO_NEW_PRIVS / seccomp-bpf guarantee.")

    probe_cmd = f'"{sys.executable}" -c "print(\'W1_VALIDATE_PROBE_OK\')"'
    probe = execute_sandboxed(probe_cmd, timeout_s=8.0)
    if probe.exit_code != 0 or "W1_VALIDATE_PROBE_OK" not in probe.stdout:
        errors.append(
            f"Sandbox probe failed: exit_code={probe.exit_code}, timed_out={probe.timed_out}, "
            f"stderr={probe.stderr[:200]!r}"
        )
    if probe.truncated:
        errors.append("Sandbox probe output unexpectedly flagged as truncated.")

    if not is_windows and diag.get("native_available") and diag.get("native_execute_supported") is False:
        if probe.backend != "python_subprocess_fallback":
            errors.append(
                f"Expected POSIX stub to fall back to python_subprocess_fallback, got {probe.backend}."
            )
        else:
            warnings.append("POSIX native stub detected; safely fell back to python_subprocess_fallback.")

    return {
        "name": "sandbox_readiness",
        "ok": len(errors) == 0,
        "exit_code": EXIT_OK if not errors else EXIT_SANDBOX_FAILURE,
        "backend": probe.backend,
        "privilege_drop_supported": bool(diag.get("privilege_drop_supported", False)),
        "probe_elapsed_ms": probe.elapsed_ms,
        "probe_truncated": probe.truncated,
        "warnings": warnings,
        "errors": errors,
    }


def _check_cryptographic_integrity(strict_native: bool) -> dict[str, Any]:
    rust_diag = diagnose_native_status()
    rust_active = bool(rust_diag.get("rust_core_available"))
    errors: list[str] = []

    try:
        h_empty = compute_state_hash(b"", allow_fallback=not strict_native)
        h_def = compute_state_hash(b"abc\x00def", allow_fallback=not strict_native)
        h_xyz = compute_state_hash(b"abc\x00xyz", allow_fallback=not strict_native)
        h_abc = compute_state_hash(b"abc", allow_fallback=not strict_native)
    except NativeHashUnavailableError as exc:
        return {
            "name": "cryptographic_integrity",
            "ok": False,
            "exit_code": EXIT_CRYPTO_FAILURE,
            "algorithm": "unavailable",
            "errors": [str(exc)],
            "warnings": [],
        }

    expected_prefix = "blake3:" if rust_active else "sha256:"
    expected_empty = CANONICAL_BLAKE3_EMPTY if rust_active else CANONICAL_SHA256_EMPTY

    if not h_empty.startswith(expected_prefix):
        errors.append(f"Expected digest prefix {expected_prefix!r}, got {h_empty[:16]!r}.")
    if h_empty != expected_empty:
        errors.append(f"Canonical empty vector mismatch: got {h_empty}, expected {expected_empty}.")
    if len({h_def, h_xyz, h_abc}) != 3:
        errors.append("Binary-safety violation: embedded NUL bytes collided during hashing.")

    receipt = create_merkle_receipt(b"goal-preflight", b"evidence-preflight", allow_fallback=not strict_native)
    if receipt.get("algorithm") != ("blake3" if rust_active else "sha256"):
        errors.append(f"Merkle receipt algorithm mismatch: {receipt.get('algorithm')}")

    return {
        "name": "cryptographic_integrity",
        "ok": len(errors) == 0,
        "exit_code": EXIT_OK if not errors else EXIT_CRYPTO_FAILURE,
        "algorithm": receipt.get("algorithm"),
        "backend": receipt.get("backend"),
        "binary_nul_safe": len({h_def, h_xyz, h_abc}) == 3,
        "warnings": [],
        "errors": errors,
    }


def _check_dag_and_orchestrator() -> dict[str, Any]:
    errors: list[str] = []

    acyclic_ok = verify_dag_acyclic([("GoalContract", "TeamPlan"), ("TeamPlan", "Task1"), ("Task1", "Evidence1")])
    cyclic_rejected = not verify_dag_acyclic([("A", "B"), ("B", "C"), ("C", "A")])
    if not acyclic_ok:
        errors.append("Valid acyclic DAG was erroneously rejected.")
    if not cyclic_rejected:
        errors.append("Cyclic DAG was erroneously accepted.")

    state = TransactionalState({"status": "GREEN", "step": 1})
    snap = state.snapshot()
    state.set("status", "MUTATED")
    state.set("step", 2)
    rolled_back = state.rollback(snap)
    if not rolled_back or state.get("status") != "GREEN" or state.get("step") != 1:
        errors.append("TransactionalState atomic rollback invariant failed.")

    return {
        "name": "dag_and_orchestrator",
        "ok": len(errors) == 0,
        "exit_code": EXIT_OK if not errors else EXIT_DAG_OR_ORCHESTRATOR_FAILURE,
        "acyclic_verified": acyclic_ok,
        "cycle_rejected": cyclic_rejected,
        "rollback_verified": rolled_back and state.get("status") == "GREEN",
        "warnings": [],
        "errors": errors,
    }


def _check_license_and_config() -> dict[str, Any]:
    root = _repo_root()
    errors: list[str] = []
    warnings: list[str] = []

    license_file = root / "LICENSE"
    notice_file = root / "NOTICE"
    third_party_file = root / "THIRD_PARTY_NOTICES.md"

    if not license_file.is_file():
        errors.append("Missing LICENSE file in repository root.")
    elif "Mozilla Public License Version 2.0" not in license_file.read_text(encoding="utf-8", errors="ignore")[:500]:
        errors.append("LICENSE file does not match declared MPL-2.0 license.")

    if not notice_file.is_file():
        errors.append("Missing NOTICE file in repository root.")
    if not third_party_file.is_file():
        errors.append("Missing THIRD_PARTY_NOTICES.md in repository root.")

    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            if pkg.get("license") != "MPL-2.0":
                errors.append(f"package.json license mismatch: {pkg.get('license')!r} != 'MPL-2.0'.")
        except Exception as exc:
            errors.append(f"Invalid package.json: {exc}")

    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        pyp_text = pyproject.read_text(encoding="utf-8", errors="ignore")
        if 'license = {text = "MPL-2.0"}' not in pyp_text:
            errors.append("pyproject.toml does not declare MPL-2.0.")

    schemas_dir = root / "schemas" / "w1-cip" / "0.1"
    if not schemas_dir.is_dir():
        schemas_dir = Path(__file__).resolve().parent / "schemas" / "0.1"
    schema_files = list(schemas_dir.glob("*.schema.json")) if schemas_dir.is_dir() else []
    if not schema_files:
        errors.append("No W1-CIP protocol JSON schemas found.")

    return {
        "name": "license_and_config",
        "ok": len(errors) == 0,
        "exit_code": EXIT_OK if not errors else EXIT_LICENSE_OR_CONFIG_FAILURE,
        "declared_license": "MPL-2.0",
        "schema_count": len(schema_files),
        "warnings": warnings,
        "errors": errors,
    }


def _check_artifact_file(artifact_path: Path) -> dict[str, Any]:
    errors: list[str] = []
    if not artifact_path.is_file():
        return {
            "name": "artifact_validation",
            "ok": False,
            "exit_code": EXIT_ARTIFACT_INVALID,
            "path": str(artifact_path),
            "errors": [f"Artifact file not found: {artifact_path}"],
            "warnings": [],
        }

    try:
        data = json.loads(artifact_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "name": "artifact_validation",
            "ok": False,
            "exit_code": EXIT_ARTIFACT_INVALID,
            "path": str(artifact_path),
            "errors": [f"Invalid JSON syntax: {exc}"],
            "warnings": [],
        }

    if not isinstance(data, dict):
        errors.append("W1-CIP JSON artifact root must be a JSON object.")

    return {
        "name": "artifact_validation",
        "ok": len(errors) == 0,
        "exit_code": EXIT_OK if not errors else EXIT_ARTIFACT_INVALID,
        "path": str(artifact_path),
        "top_level_keys": sorted(data.keys()) if isinstance(data, dict) else [],
        "warnings": [],
        "errors": errors,
    }


def run_preflight_validation(
    *,
    strict_native: bool = False,
    artifact_file: str | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    checks = [
        _check_native_binaries(strict_native=strict_native),
        _check_sandbox_readiness(),
        _check_cryptographic_integrity(strict_native=strict_native),
        _check_dag_and_orchestrator(),
        _check_license_and_config(),
    ]
    if artifact_file:
        checks.append(_check_artifact_file(Path(artifact_file)))

    first_fail_code = EXIT_OK
    for c in checks:
        if not c["ok"]:
            first_fail_code = int(c["exit_code"])
            break

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {
        "product": "W1™ NEXUS",
        "command": "validate",
        "status": "READY" if first_fail_code == EXIT_OK else "FAILED",
        "exit_code": first_fail_code,
        "platform": platform.system().lower(),
        "python_version": platform.python_version(),
        "strict_native": strict_native,
        "native_disabled": os.environ.get("W1_DISABLE_NATIVE", "").strip().lower() in {"1", "true", "yes"},
        "elapsed_ms": elapsed_ms,
        "checks": checks,
        "summary": {
            "total": len(checks),
            "passed": sum(1 for c in checks if c["ok"]),
            "failed": sum(1 for c in checks if not c["ok"]),
        },
    }


def _print_human_report(report: dict[str, Any]) -> None:
    print("======================================================================")
    print(f"W1™ NEXUS Pre-Flight Validation — Status: {report['status']} (exit={report['exit_code']})")
    print(
        f"Platform: {report['platform']} | Python: {report['python_version']} | "
        f"Strict Native: {report['strict_native']} | Elapsed: {report['elapsed_ms']}ms"
    )
    print("======================================================================")
    for check in report["checks"]:
        badge = "[PASS]" if check["ok"] else f"[FAIL exit={check['exit_code']}]"
        detail = ""
        if check["name"] == "native_binaries":
            rc = check["rust_core"]
            cs = check["c_sandbox"]
            detail = (
                f"rust={rc['active_hash_backend']} (abi={rc['abi_version']}, stamp={rc['build_stamp']}, stale={rc['stale_binary']}) | "
                f"c_sandbox={cs.get('backend')} (abi={cs.get('abi_version')}, stamp={cs.get('build_stamp')}, stale={cs.get('stale_binary')})"
            )
        elif check["name"] == "sandbox_readiness":
            detail = (
                f"backend={check['backend']} priv_drop={check.get('privilege_drop_supported')} "
                f"probe={check['probe_elapsed_ms']}ms truncated={check['probe_truncated']}"
            )
        elif check["name"] == "cryptographic_integrity":
            detail = f"algorithm={check.get('algorithm')} backend={check.get('backend')} nul_safe={check.get('binary_nul_safe')}"
        elif check["name"] == "dag_and_orchestrator":
            detail = f"acyclic={check['acyclic_verified']} cycle_rejected={check['cycle_rejected']} rollback={check['rollback_verified']}"
        elif check["name"] == "license_and_config":
            detail = f"license={check['declared_license']} schemas={check['schema_count']}"
        elif check["name"] == "artifact_validation":
            detail = f"path={check['path']}"
        print(f"  {badge:<18} {check['name']:<24} {detail}")
        for w in check.get("warnings", []):
            print(f"      WARN:  {w}")
        for e in check.get("errors", []):
            print(f"      ERROR: {e}")
    s = report["summary"]
    print("----------------------------------------------------------------------")
    print(f"Summary: {s['passed']}/{s['total']} checks passed.")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="W1™ NEXUS Pre-Flight Readiness Check")
    parser.add_argument("artifact", nargs="?", default=None, help="Optional JSON artifact file to validate")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON report")
    parser.add_argument(
        "--strict-native",
        action="store_true",
        help="Fail if native Rust or C binaries are missing or fallback is active",
    )
    args = parser.parse_args(argv)

    report = run_preflight_validation(strict_native=args.strict_native, artifact_file=args.artifact)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        _print_human_report(report)
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
