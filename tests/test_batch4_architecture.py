"""W1™ NEXUS Batch 4 Architecture & Isolation Regression Suite.

Verifies:
1. H-02: SessionStore O(1) Incremental State Transition + Delta UPSERT + Snapshot Checkpoints:
   - 520-event Parity Test (incremental state, projections, and blake3/sha256 state_hash
     match Full Cold Replay 100%).
   - Cold recovery from periodic snapshot checkpoints + tail replay.
   - O(1) per-append latency scaling (no O(N^2) degradation from event 20 to event 520).
2. C-02: OS-Level Privilege Isolation:
   - Windows: CreateRestrictedToken + Low Mandatory Integrity (S-1-16-4096) denies write
     to Medium-Integrity host directories (Access Denied / PermissionError), while allowing
     writes inside explicitly Low-Integrity-labeled workspace directories.
   - Linux: PR_SET_NO_NEW_PRIVS + seccomp-bpf enforces NoNewPrivs=1, Seccomp=2, and EPERM
     on blocked syscalls (ptrace).
3. M-01: PEP 562 Lazy Imports in `w1cip/__init__.py`:
   - Cold `import w1cip` completes in <50ms without importing heavy submodules.
   - Backwards-compatible lazy resolution of `__all__` and extra exports.
4. M-02: Studio Live `/api/status` and `/api/dag`:
   - `/api/status` reflects live native/fallback diagnostics with zero hardcoded fake metrics.
   - `/api/dag` returns explicit IDLE empty state when no run is active, and live DAG nodes
     when `NEXUS_SESSION_DB` points to a real SessionStore.
"""

from __future__ import annotations

import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import test_protocol_event_schema as _tpes  # noqa: E402
from w1cip.native_accelerator import diagnose_native_status  # noqa: E402
from w1cip.native_sandbox import diagnose_sandbox_status, execute_sandboxed  # noqa: E402
from w1cip.session_store import SessionStore  # noqa: E402

TRUSTED_RECORDERS = {("runtime", "runtime-local-001")}


def _strip_seq(env: dict) -> dict:
    copy = deepcopy(env)
    copy.pop("sequence", None)
    return copy


def _build_520_event_chain() -> list[dict]:
    """Generate 520 valid chained W1-CIP envelopes (6 base + 514 creates & next_version updates)."""
    base = deepcopy(_tpes.ProtocolEventSchemaTests.minimal_replay_log())
    role_next_template = deepcopy(base[1])  # evt-2: role_assignment.next_version
    artifact_template = deepcopy(base[2])  # evt-3: artifact.create

    envelopes = [_strip_seq(e) for e in base]
    prev_msg_id = base[-1]["message_id"]
    current_owner_version = 2

    for idx in range(7, 521):
        msg_id = f"evt-{idx}"
        ts_sec = idx % 60
        ts_min = (idx // 60) % 60
        ts_hour = 15 + (idx // 3600)
        ts = f"2026-08-05T{ts_hour:02d}:{ts_min:02d}:{ts_sec:02d}Z"

        if idx % 25 == 0:
            # Exercise versioned next_version superseding path on role_assignment/owner
            next_ver = current_owner_version + 1
            env = deepcopy(role_next_template)
            env.pop("sequence", None)
            env["message_id"] = msg_id
            env["causation_id"] = prev_msg_id
            env["occurred_at"] = ts
            env["received_at"] = ts
            env["recorded_at"] = ts
            env["authorized_by"] = {
                "entity_type": "role_assignment",
                "entity_id": "owner",
                "entity_version": current_owner_version,
            }
            env["entity"] = {
                "entity_type": "role_assignment",
                "entity_id": "owner",
                "entity_version": next_ver,
            }
            env["precondition"] = {
                "mode": "next_version",
                "expected_entity_version": current_owner_version,
                "target": {
                    "entity_type": "role_assignment",
                    "entity_id": "owner",
                    "entity_version": current_owner_version,
                },
            }
            env["payload"]["entity"] = {
                "entity_type": "role_assignment",
                "entity_id": "owner",
                "entity_version": next_ver,
            }
            env["payload"]["created_by_event_id"] = msg_id
            env["payload"]["previous_version"] = {
                "entity_type": "role_assignment",
                "entity_id": "owner",
                "entity_version": current_owner_version,
            }
            current_owner_version = next_ver
        else:
            artifact_id = f"art-{idx:04d}"
            env = deepcopy(artifact_template)
            env.pop("sequence", None)
            env["message_id"] = msg_id
            env["causation_id"] = prev_msg_id
            env["occurred_at"] = ts
            env["received_at"] = ts
            env["recorded_at"] = ts
            env["authorized_by"] = {
                "entity_type": "role_assignment",
                "entity_id": "owner",
                "entity_version": current_owner_version,
            }
            env["entity"] = {
                "entity_type": "artifact",
                "entity_id": artifact_id,
                "entity_version": 1,
            }
            env["precondition"] = {
                "mode": "create",
                "expected_absent": True,
                "target_identity": {
                    "entity_type": "artifact",
                    "entity_id": artifact_id,
                },
            }
            env["payload"] = {
                "entity": {
                    "entity_type": "artifact",
                    "entity_id": artifact_id,
                    "entity_version": 1,
                },
                "created_by_event_id": msg_id,
                "legal_payload_schema": "urn:example:artifact",
                "legal_payload": {
                    "classification": "internal",
                    "label": f"{artifact_id}-v1",
                },
            }

        envelopes.append(env)
        prev_msg_id = msg_id

    return envelopes


class Batch4SessionStoreTests(unittest.TestCase):
    """H-02: O(1) Incremental SessionStore parity, checkpoint recovery, and scaling."""

    def test_520_event_parity_checkpoints_and_o1_scaling(self) -> None:
        envelopes = _build_520_event_chain()
        self.assertEqual(len(envelopes), 520)
        session_id = envelopes[0]["session_id"]

        rust_active = bool(diagnose_native_status().get("rust_core_available"))
        expected_prefix = "blake3:" if rust_active else "sha256:"

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "parity_520.sqlite3"
            latencies_ms: list[float] = []

            with SessionStore(
                db_path,
                trusted_recorders=TRUSTED_RECORDERS,
                checkpoint_interval=50,
            ) as store:
                for env in envelopes:
                    t0 = time.perf_counter()
                    res = store.append(env)
                    latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    self.assertTrue(
                        res.state_hash.startswith(expected_prefix),
                        f"Expected {expected_prefix} state_hash, got {res.state_hash}",
                    )

                # 1. Verify checkpoints were persisted periodically
                checkpoints = store.get_checkpoints(session_id)
                self.assertGreaterEqual(len(checkpoints), 10)
                self.assertEqual(checkpoints[-1]["sequence"], 500)

                # 2. Verify 100% state hash parity between incremental engine and full cold replay
                inc_hash = store.get_state_hash(session_id)
                cold_hash = store.compute_cold_replay_state_hash(session_id)
                self.assertIsNotNone(inc_hash)
                self.assertEqual(inc_hash, cold_hash)
                self.assertTrue(inc_hash.startswith(expected_prefix))

                # 3. Verify full integrity + projection parity against cold replay
                report = store.verify_integrity(session_id)
                self.assertTrue(report.valid, f"Integrity errors: {report.errors}")
                replayed = store.replay(session_id)
                for (etype, eid), latest_ver in replayed.latest_versions.items():
                    stored = store.get_entity(session_id, etype, eid)
                    self.assertIsNotNone(stored)
                    self.assertEqual(stored["entity"]["entity_version"], latest_ver)

                # 4. Verify O(1) latency scaling on disk (median eliminates single-commit NTFS fsync spikes)
                early_med = statistics.median(latencies_ms[20:120])
                late_med = statistics.median(latencies_ms[420:520])
                disk_ratio = late_med / max(early_med, 0.05)
                print(
                    f"\n[H-02 SessionStore 520-Event Disk Parity]: 520 events | "
                    f"early_med(21..120)={early_med:.2f}ms/evt | late_med(421..520)={late_med:.2f}ms/evt | "
                    f"ratio={disk_ratio:.2f}x | checkpoints={len(checkpoints)} | hash={inc_hash[:24]}..."
                )

            # 5. Isolate algorithmic O(1) scaling in-memory (immune to host disk fsync jitter)
            mem_latencies: list[float] = []
            with SessionStore(
                ":memory:",
                trusted_recorders=TRUSTED_RECORDERS,
                checkpoint_interval=50,
            ) as mem_store:
                for env in envelopes:
                    t0 = time.perf_counter()
                    mem_store.append(env)
                    mem_latencies.append((time.perf_counter() - t0) * 1000.0)
                self.assertEqual(
                    mem_store.get_state_hash(session_id),
                    mem_store.compute_cold_replay_state_hash(session_id),
                )

            mem_early = statistics.median(mem_latencies[20:120])
            mem_late = statistics.median(mem_latencies[420:520])
            mem_ratio = mem_late / max(mem_early, 0.05)
            print(
                f"[H-02 SessionStore O(1) Algorithmic Scaling]: 520 events (:memory:) | "
                f"early_med={mem_early:.2f}ms/evt | late_med={mem_late:.2f}ms/evt | ratio={mem_ratio:.2f}x"
            )
            self.assertLess(
                mem_ratio,
                2.5,
                f"Incremental append latency degraded non-constantly: early={mem_early:.2f}ms, late={mem_late:.2f}ms",
            )

            # 6. Cold reopen from checkpoint (seq 500) + tail replay (501..520) + append 5 more events
            with SessionStore(
                db_path,
                trusted_recorders=TRUSTED_RECORDERS,
                checkpoint_interval=50,
            ) as reopened:
                last_env = envelopes[-1]
                prev_id = last_env["message_id"]
                latest_owner = reopened.get_entity(session_id, "role_assignment", "owner")
                latest_owner_ver = latest_owner["entity"]["entity_version"]
                for extra_idx in range(521, 526):
                    extra = deepcopy(envelopes[6])  # create template
                    extra["message_id"] = f"evt-{extra_idx}"
                    extra["causation_id"] = prev_id
                    extra["occurred_at"] = f"2026-08-05T16:10:{extra_idx - 520:02d}Z"
                    extra["received_at"] = extra["occurred_at"]
                    extra["recorded_at"] = extra["occurred_at"]
                    extra["authorized_by"] = {
                        "entity_type": "role_assignment",
                        "entity_id": "owner",
                        "entity_version": latest_owner_ver,
                    }
                    eid = f"post-recovery-{extra_idx}"
                    extra["entity"] = {"entity_type": "artifact", "entity_id": eid, "entity_version": 1}
                    extra["precondition"] = {
                        "mode": "create",
                        "expected_absent": True,
                        "target_identity": {"entity_type": "artifact", "entity_id": eid},
                    }
                    extra["payload"] = {
                        "entity": {"entity_type": "artifact", "entity_id": eid, "entity_version": 1},
                        "created_by_event_id": extra["message_id"],
                        "legal_payload_schema": "urn:example:artifact",
                        "legal_payload": {"classification": "internal", "label": eid},
                    }
                    reopened.append(extra)
                    prev_id = extra["message_id"]

                self.assertEqual(reopened.get_summary(session_id).last_sequence, 525)
                self.assertEqual(
                    reopened.get_state_hash(session_id),
                    reopened.compute_cold_replay_state_hash(session_id),
                )
                self.assertTrue(reopened.verify_integrity(session_id).valid)

    def test_legacy_database_automatic_backfill_and_continuation(self) -> None:
        """Verifies legacy SQLite DBs lacking session_state_heads/checkpoints backfill automatically on open."""
        import sqlite3

        base = [_strip_seq(e) for e in _tpes.ProtocolEventSchemaTests.minimal_replay_log()]
        session_id = base[0]["session_id"]

        with tempfile.TemporaryDirectory(prefix="w1_legacy_db_") as tmpdir:
            db_path = Path(tmpdir) / "legacy.sqlite3"
            with SessionStore(db_path, trusted_recorders=TRUSTED_RECORDERS) as seed:
                for env in base:
                    seed.append(env)
                expected_before = seed.compute_cold_replay_state_hash(session_id)

            # Simulate a pre-Batch-4 database by dropping the new Batch 4 tables entirely
            raw_conn = sqlite3.connect(str(db_path))
            try:
                raw_conn.execute("DROP TABLE session_state_heads")
                raw_conn.execute("DROP TABLE session_checkpoints")
                raw_conn.commit()
            finally:
                raw_conn.close()

            # Opening with SessionStore must recreate tables and backfill state head + checkpoint automatically
            with SessionStore(db_path, trusted_recorders=TRUSTED_RECORDERS) as migrated:
                self.assertEqual(migrated.get_state_hash(session_id), expected_before)
                checkpoints = migrated.get_checkpoints(session_id)
                self.assertEqual(len(checkpoints), 1)
                self.assertEqual(checkpoints[0]["sequence"], len(base))
                self.assertEqual(checkpoints[0]["state_hash"], expected_before)

                # Appending a new event post-migration must advance state_hash seamlessly
                nxt = deepcopy(base[2])
                nxt["message_id"] = "evt-post-legacy-7"
                nxt["causation_id"] = base[-1]["message_id"]
                nxt["occurred_at"] = "2026-08-05T15:05:00Z"
                nxt["received_at"] = "2026-08-05T15:05:00Z"
                nxt["recorded_at"] = "2026-08-05T15:05:00Z"
                nxt["entity"] = {"entity_type": "artifact", "entity_id": "migrated-art", "entity_version": 1}
                nxt["precondition"] = {
                    "mode": "create",
                    "expected_absent": True,
                    "target_identity": {"entity_type": "artifact", "entity_id": "migrated-art"},
                }
                nxt["payload"] = {
                    "entity": {"entity_type": "artifact", "entity_id": "migrated-art", "entity_version": 1},
                    "created_by_event_id": "evt-post-legacy-7",
                    "legal_payload_schema": "urn:example:artifact",
                    "legal_payload": {"classification": "internal", "label": "migrated-art"},
                }
                res = migrated.append(nxt)
                self.assertEqual(res.sequence, len(base) + 1)
                self.assertEqual(
                    migrated.get_state_hash(session_id),
                    migrated.compute_cold_replay_state_hash(session_id),
                )
                self.assertTrue(migrated.verify_integrity(session_id).valid)


class Batch4PrivilegeIsolationTests(unittest.TestCase):
    """C-02: OS-level privilege isolation negative security tests."""

    def test_windows_low_integrity_denies_write_to_medium_integrity_dir(self) -> None:
        if "windows" not in platform.system().lower():
            self.skipTest("Windows-specific Low Mandatory Integrity test")

        diag = diagnose_sandbox_status()
        if not diag.get("native_available"):
            self.skipTest("Native Win32 C sandbox disabled (fallback mode)")

        self.assertTrue(diag.get("privilege_drop_supported"))
        self.assertEqual(diag.get("low_integrity_sid"), "S-1-16-4096")

        with tempfile.TemporaryDirectory(prefix="w1_med_il_") as med_dir:
            target = Path(med_dir) / "unauthorized_escape.txt"
            # Attempt to write into Medium-Integrity directory from Low-Integrity sandboxed child
            probe_py = (
                "import pathlib, sys; "
                f"p = pathlib.Path({str(target)!r}); "
                "p.write_text('ESCAPED', encoding='utf-8')"
            )
            cmd = f'"{sys.executable}" -c "{probe_py}"'
            res = execute_sandboxed(cmd, timeout_s=8.0, drop_privileges=True)

            print(
                f"\n[C-02 Windows Low-IL Negative Test]: exit_code={res.exit_code} | "
                f"backend={res.backend} | file_created={target.exists()} | "
                f"stderr={res.stderr.strip().splitlines()[-1] if res.stderr.strip() else ''}"
            )
            self.assertEqual(res.backend, "native_c_win32_job")
            self.assertNotEqual(res.exit_code, 0, "Low-Integrity process MUST be denied write to Medium-IL dir!")
            self.assertFalse(target.exists(), "Unauthorized file was created in Medium-Integrity directory!")
            self.assertIn("PermissionError", res.stderr)

        # Positive companion: explicitly Low-Integrity-labeled workspace directory MUST allow writes
        with tempfile.TemporaryDirectory(prefix="w1_low_il_") as low_dir:
            icacls = subprocess.run(
                ["icacls", low_dir, "/setintegritylevel", "(OI)(CI)L"],
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(icacls.returncode, 0, f"icacls failed: {icacls.stderr!r}")
            allowed_file = Path(low_dir) / "scoped_output.txt"
            write_py = (
                "import pathlib; "
                f"pathlib.Path({str(allowed_file)!r}).write_text('LOW_IL_OK', encoding='utf-8'); "
                "print('WRITE_OK')"
            )
            cmd = f'"{sys.executable}" -c "{write_py}"'
            res_ok = execute_sandboxed(cmd, timeout_s=8.0, working_dir=low_dir, drop_privileges=True)
            self.assertEqual(res_ok.exit_code, 0, f"Low-IL write failed: {res_ok.stderr}")
            self.assertIn("WRITE_OK", res_ok.stdout)
            self.assertEqual(allowed_file.read_text(encoding="utf-8"), "LOW_IL_OK")

    def test_linux_seccomp_and_no_new_privs_enforcement(self) -> None:
        if "linux" not in platform.system().lower():
            self.skipTest("Linux-specific seccomp-bpf + PR_SET_NO_NEW_PRIVS test")

        diag = diagnose_sandbox_status()
        if not diag.get("native_available"):
            self.skipTest("Native Linux C sandbox disabled (fallback mode)")

        self.assertEqual(diag.get("backend"), "posix_fork_seccomp")
        self.assertTrue(diag.get("privilege_drop_supported"))
        self.assertTrue(diag.get("seccomp_bpf"))
        self.assertTrue(diag.get("no_new_privs"))

        probe_py = (
            "import ctypes, errno; "
            "status = open('/proc/self/status').read(); "
            "assert 'NoNewPrivs:\\t1' in status, status; "
            "assert 'Seccomp:\\t2' in status, status; "
            "libc = ctypes.CDLL('libc.so.6', use_errno=True); "
            "rc = libc.ptrace(0, 0, 0, 0); "
            "err = ctypes.get_errno(); "
            "assert rc == -1 and err == errno.EPERM, f'rc={rc} err={err}'; "
            "print('LINUX_SECCOMP_VERIFIED')"
        )
        cmd = f'"{sys.executable}" -c "{probe_py}"'
        res = execute_sandboxed(cmd, timeout_s=8.0, drop_privileges=True)
        self.assertEqual(res.backend, "native_c_posix_seccomp")
        self.assertEqual(res.exit_code, 0, f"Linux seccomp probe failed: {res.stderr}")
        self.assertIn("LINUX_SECCOMP_VERIFIED", res.stdout)


class Batch4LazyImportsTests(unittest.TestCase):
    """M-01: PEP 562 lazy import speed and submodule isolation."""

    def test_import_w1cip_is_fast_and_lazy(self) -> None:
        script = (
            "import json, sys, time; "
            f"sys.path.insert(0, {str(ROOT / 'src')!r}); "
            "t0 = time.perf_counter(); "
            "import w1cip; "
            "elapsed_ms = (time.perf_counter() - t0) * 1000.0; "
            "heavy = ['w1cip.orchestrator', 'w1cip.validation', 'w1cip.session_store', "
            "'w1cip.universal_artifacts', 'w1cip.native_accelerator', 'w1cip.native_sandbox', 'jsonschema']; "
            "loaded_heavy = [m for m in heavy if m in sys.modules]; "
            "dir_entries = dir(w1cip); "
            "sym_ok = all(hasattr(w1cip, n) for n in ['OrchestratorCore', 'SessionStore', 'compute_state_hash', 'execute_sandboxed', 'AutonomousDiscoveryEngine']); "
            "print(json.dumps({'elapsed_ms': round(elapsed_ms, 2), 'loaded_heavy': loaded_heavy, 'sym_ok': sym_ok, 'all_count': len(w1cip.__all__), 'dir_count': len(dir_entries)}))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        result = json.loads(proc.stdout.strip())
        print(
            f"\n[M-01 PEP 562 Lazy Import]: import w1cip = {result['elapsed_ms']}ms | "
            f"eagerly_loaded_heavy={result['loaded_heavy']} | __all__={result['all_count']}"
        )
        self.assertLess(result["elapsed_ms"], 50.0, f"import w1cip took {result['elapsed_ms']}ms (>50ms)")
        self.assertEqual(result["loaded_heavy"], [], f"Heavy modules loaded eagerly: {result['loaded_heavy']}")
        self.assertTrue(result["sym_ok"])
        self.assertGreaterEqual(result["all_count"], 300)

    def test_unknown_attribute_raises_attribute_error(self) -> None:
        import w1cip

        with self.assertRaises(AttributeError):
            _ = w1cip.__getattr__("DefinitelyNotARealW1Symbol")


class Batch4StudioLiveApiTests(unittest.TestCase):
    """M-02: Studio /api/status and /api/dag return live diagnostics & honest IDLE state."""

    def _start_studio(self, port: int, extra_env: dict[str, str] | None = None) -> subprocess.Popen:
        env = dict(os.environ)
        env["PORT"] = str(port)
        env["HOST"] = "127.0.0.1"
        env["NEXUS_STUDIO_TOKEN"] = "batch4-studio-live-api-token"
        env.pop("NEXUS_SESSION_DB", None)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen(
            ["node", str(ROOT / "studio" / "server.js")],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                    break
            except OSError:
                time.sleep(0.05)
        return proc

    def _stop_studio(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

    def test_status_and_dag_are_live_without_hardcoded_mocks(self) -> None:
        port = 8911
        proc = self._start_studio(port)
        try:
            # 1. /api/status reflects live native diagnostics (no hardcoded fake metrics)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status?refresh=1", timeout=8) as resp:
                self.assertEqual(resp.status, 200)
                raw = resp.read().decode("utf-8")
                self.assertNotIn("141611", raw)
                self.assertNotIn("DeepSeek V4 Flash", raw)
                self.assertNotIn("Claude Opus 5", raw)
                status = json.loads(raw)

            expected_rust = diagnose_native_status()
            expected_c = diagnose_sandbox_status()
            self.assertEqual(status["diagnostic_source"], "LIVE")
            self.assertEqual(status["rust_core"]["available"], bool(expected_rust.get("rust_core_available")))
            self.assertEqual(status["rust_core"]["hash_backend"], expected_rust.get("active_hash_backend"))
            self.assertEqual(status["c_sandbox"]["available"], bool(expected_c.get("native_available")))
            self.assertEqual(status["c_sandbox"]["backend"], expected_c.get("backend"))
            self.assertIn("configured_providers", status)

            # 2. /api/dag without active session returns honest IDLE empty state
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/dag", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                raw_dag = resp.read().decode("utf-8")
                self.assertNotIn("e38e0634e01e56", raw_dag)
                dag = json.loads(raw_dag)

            self.assertFalse(dag["active_run"])
            self.assertEqual(dag["status"], "IDLE")
            self.assertEqual(dag["nodes"], [])
            self.assertEqual(dag["edges"], [])
        finally:
            self._stop_studio(proc)

    def test_dag_reads_live_session_store_when_configured(self) -> None:
        port = 8912
        with tempfile.TemporaryDirectory(prefix="w1_studio_dag_") as tmpdir:
            db_path = Path(tmpdir) / "live_session.sqlite3"
            base = [_strip_seq(e) for e in _tpes.ProtocolEventSchemaTests.minimal_replay_log()]
            sid = base[0]["session_id"]
            with SessionStore(db_path, trusted_recorders=TRUSTED_RECORDERS) as store:
                for env in base:
                    store.append(env)
                expected_hash = store.get_state_hash(sid)

            proc = self._start_studio(port, extra_env={"NEXUS_SESSION_DB": str(db_path)})
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/dag", timeout=8) as resp:
                    self.assertEqual(resp.status, 200)
                    dag = json.loads(resp.read().decode("utf-8"))

                self.assertTrue(dag["active_run"], f"Expected active_run=True, got: {dag}")
                self.assertEqual(dag["status"], "ACTIVE")
                self.assertEqual(dag["session_id"], sid)
                self.assertEqual(len(dag["nodes"]), 6)
                self.assertEqual(len(dag["edges"]), 5)
                self.assertTrue(dag["acyclic_verified"])
                self.assertEqual(dag["state_hash"], expected_hash)
            finally:
                self._stop_studio(proc)


if __name__ == "__main__":
    unittest.main()
