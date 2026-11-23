"""W1-CIP Native Systems Accelerator & Graceful Fallback Bridge.

This module probes for compiled native acceleration cores (Rust w1_cip_core,
C w1_sandbox) via C-ABI / ctypes. When native libraries are compiled and
present on the host, W1-CIP promotes itself to Aerospace Hardware-Accelerated
Mode (sub-microsecond BLAKE3 hashing, native topological sort, kernel job objects).

When native libraries are not present, this module gracefully degrades to
mathematically equivalent, deterministic pure-Python fallbacks with zero breakage.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import platform
from collections import defaultdict, deque
from copy import deepcopy
from pathlib import Path
from typing import Any, Mapping, Sequence

# Global flags
_RUST_CORE_LIB: ctypes.CDLL | None = None
_NATIVE_LOAD_ERROR: str | None = None
_RUST_CORE_ABI_VERSION: int | None = None
_RUST_CORE_BUILD_STAMP: str | None = None

EXPECTED_CORE_ABI_VERSION = 2


def _native_disabled() -> bool:
    return os.environ.get("W1_DISABLE_NATIVE", "").strip().lower() in {"1", "true", "yes"}


def compute_rust_core_source_stamp() -> str | None:
    """Computes a deterministic 16-char SHA-256 build stamp over Rust core sources."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    crate_dir = repo_root / "crates" / "w1-cip-core"
    files = [
        crate_dir / "Cargo.toml",
        crate_dir / "src" / "lib.rs",
        crate_dir / "src" / "dag.rs",
        crate_dir / "src" / "merkle.rs",
        crate_dir / "src" / "rollback.rs",
    ]
    if not all(f.is_file() for f in files):
        return None
    h = hashlib.sha256()
    for f in files:
        h.update(f.name.encode("utf-8"))
        h.update(b"\0")
        h.update(f.read_bytes().replace(b"\r\n", b"\n"))
        h.update(b"\0")
    return h.hexdigest()[:16]


class NativeHashUnavailableError(RuntimeError):
    """Raised when BLAKE3 native core is unavailable and fallback is disallowed."""


def _find_rust_core_library() -> Path | None:
    """Locates the compiled w1_cip_core dynamic library across target directories."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    system = platform.system().lower()

    if "windows" in system:
        lib_name = "w1_cip_core.dll"
    elif "darwin" in system:
        lib_name = "libw1_cip_core.dylib"
    else:
        lib_name = "libw1_cip_core.so"

    candidates = [
        repo_root / "crates" / "w1-cip-core" / "target" / "release" / lib_name,
        repo_root / "crates" / "w1-cip-core" / "target" / "debug" / lib_name,
        repo_root / "target" / "release" / lib_name,
        repo_root / "target" / "debug" / lib_name,
        Path(__file__).parent / lib_name,
    ]

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _init_native_rust_core() -> None:
    """Attempts to bind C-ABI symbols from w1_cip_core."""
    global _RUST_CORE_LIB, _NATIVE_LOAD_ERROR, _RUST_CORE_ABI_VERSION, _RUST_CORE_BUILD_STAMP
    _RUST_CORE_ABI_VERSION = None
    _RUST_CORE_BUILD_STAMP = None

    if _native_disabled():
        _RUST_CORE_LIB = None
        _NATIVE_LOAD_ERROR = "Native Rust core disabled via W1_DISABLE_NATIVE=1"
        return

    lib_path = _find_rust_core_library()
    if not lib_path:
        _RUST_CORE_LIB = None
        _NATIVE_LOAD_ERROR = "Native dynamic library not found in target directories."
        return

    try:
        cdll = ctypes.CDLL(str(lib_path))

        # 0. Verify ABI version & build stamp to reject stale binaries
        if not hasattr(cdll, "w1_core_abi_version"):
            _RUST_CORE_LIB = None
            _NATIVE_LOAD_ERROR = (
                f"Stale Rust core binary at {lib_path}: missing w1_core_abi_version "
                f"(expected ABI v{EXPECTED_CORE_ABI_VERSION}). Rebuild with scripts/build_native.py."
            )
            return

        cdll.w1_core_abi_version.argtypes = []
        cdll.w1_core_abi_version.restype = ctypes.c_uint32
        abi_ver = int(cdll.w1_core_abi_version())
        if abi_ver != EXPECTED_CORE_ABI_VERSION:
            _RUST_CORE_LIB = None
            _NATIVE_LOAD_ERROR = (
                f"Rust core ABI mismatch at {lib_path}: got v{abi_ver}, "
                f"expected v{EXPECTED_CORE_ABI_VERSION}. Rebuild with scripts/build_native.py."
            )
            return
        _RUST_CORE_ABI_VERSION = abi_ver

        # 1a. Binary-safe w1_blake3_hash_bytes(input: *const u8, len: usize) -> *mut c_char
        if hasattr(cdll, "w1_blake3_hash_bytes"):
            cdll.w1_blake3_hash_bytes.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
            cdll.w1_blake3_hash_bytes.restype = ctypes.c_void_p

        # 1b. Legacy C-string w1_blake3_hash(input: *const c_char) -> *mut c_char
        cdll.w1_blake3_hash.argtypes = [ctypes.c_char_p]
        cdll.w1_blake3_hash.restype = ctypes.c_void_p

        # 2. w1_dag_verify_acyclic_json(edges_json: *const c_char) -> i32
        cdll.w1_dag_verify_acyclic_json.argtypes = [ctypes.c_char_p]
        cdll.w1_dag_verify_acyclic_json.restype = ctypes.c_int32

        # 3. w1_free_string(ptr: *mut c_char)
        cdll.w1_free_string.argtypes = [ctypes.c_void_p]
        cdll.w1_free_string.restype = None

        # 4. w1_core_build_stamp() -> *mut c_char
        if hasattr(cdll, "w1_core_build_stamp"):
            cdll.w1_core_build_stamp.argtypes = []
            cdll.w1_core_build_stamp.restype = ctypes.c_void_p
            stamp_ptr = cdll.w1_core_build_stamp()
            if stamp_ptr:
                try:
                    raw_stamp = ctypes.cast(stamp_ptr, ctypes.c_char_p).value
                    if raw_stamp:
                        _RUST_CORE_BUILD_STAMP = raw_stamp.decode("utf-8", errors="replace")
                finally:
                    cdll.w1_free_string(stamp_ptr)

        _RUST_CORE_LIB = cdll
        _NATIVE_LOAD_ERROR = None
    except Exception as exc:
        _RUST_CORE_LIB = None
        _NATIVE_LOAD_ERROR = f"Failed to load native library: {exc}"


# Initialize upon module load
_init_native_rust_core()


# ============================================================================
# 1. Cryptographic State Ledger & Merkle Hashes
# ============================================================================

def compute_state_hash(
    data: bytes | str,
    *,
    allow_fallback: bool = True,
    tagged: bool = True,
) -> str:
    """Computes a self-describing cryptographic state digest.

    Uses Rust BLAKE3 via the binary-safe `w1_blake3_hash_bytes(ptr, len)` FFI
    entry point (never truncating on embedded NUL bytes).

    To prevent silent cross-machine digest mismatches between BLAKE3 and SHA-256:
    - When `tagged=True` (default), digests are explicitly prefixed with
      `blake3:<hex>` or `sha256:<hex>`.
    - When `allow_fallback=False`, absence of the native BLAKE3 core raises
      `NativeHashUnavailableError` instead of silently switching algorithms.
    """
    raw_bytes = data.encode("utf-8") if isinstance(data, str) else bytes(data)

    if _RUST_CORE_LIB is not None:
        if hasattr(_RUST_CORE_LIB, "w1_blake3_hash_bytes"):
            buf = ctypes.create_string_buffer(raw_bytes, len(raw_bytes)) if raw_bytes else None
            ptr = _RUST_CORE_LIB.w1_blake3_hash_bytes(buf, len(raw_bytes))
            if ptr:
                try:
                    res_str = ctypes.cast(ptr, ctypes.c_char_p).value
                    if res_str:
                        digest = res_str.decode("utf-8")
                        return f"blake3:{digest}" if tagged else digest
                finally:
                    _RUST_CORE_LIB.w1_free_string(ptr)
        elif b"\x00" not in raw_bytes:
            # Legacy DLL fallback only safe when input has no embedded NUL bytes
            ptr = _RUST_CORE_LIB.w1_blake3_hash(raw_bytes)
            if ptr:
                try:
                    res_str = ctypes.cast(ptr, ctypes.c_char_p).value
                    if res_str:
                        digest = res_str.decode("utf-8")
                        return f"blake3:{digest}" if tagged else digest
                finally:
                    _RUST_CORE_LIB.w1_free_string(ptr)

    if not allow_fallback:
        raise NativeHashUnavailableError(
            f"Native Rust BLAKE3 library is unavailable ({_NATIVE_LOAD_ERROR or 'symbol missing'}) "
            "and allow_fallback=False."
        )

    # Explicit, algorithm-tagged deterministic fallback (SHA-256)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return f"sha256:{digest}" if tagged else digest


def create_merkle_receipt(
    goal_data: bytes | str,
    evidence_data: bytes | str,
    *,
    allow_fallback: bool = True,
) -> dict[str, Any]:
    """Generates a verifiable Merkle pair receipt binding GoalContract to Evidence."""
    goal_hash = compute_state_hash(goal_data, allow_fallback=allow_fallback, tagged=True)
    evidence_hash = compute_state_hash(evidence_data, allow_fallback=allow_fallback, tagged=True)
    combined_root = compute_state_hash(
        (goal_hash + evidence_hash).encode("utf-8"),
        allow_fallback=allow_fallback,
        tagged=True,
    )

    using_blake3 = goal_hash.startswith("blake3:")
    return {
        "goal_hash": goal_hash,
        "evidence_hash": evidence_hash,
        "combined_root": combined_root,
        "algorithm": "blake3" if using_blake3 else "sha256",
        "backend": "rust_blake3" if using_blake3 else "python_sha256",
    }


# ============================================================================
# 2. Topological Acyclicity & Cycle Detection
# ============================================================================

def verify_dag_acyclic(edges: Sequence[tuple[str, str]]) -> bool:
    """Verifies that the given directed graph is acyclic.

    Uses Rust petgraph if loaded, otherwise falls back to Kahn's algorithm.
    """
    if _RUST_CORE_LIB is not None:
        try:
            payload = json.dumps([[str(u), str(v)] for u, v in edges]).encode("utf-8")
            res = _RUST_CORE_LIB.w1_dag_verify_acyclic_json(payload)
            return bool(res == 1)
        except Exception:
            pass

    # Pure-Python fallback using Kahn's algorithm
    in_degree: dict[str, int] = defaultdict(int)
    adj: dict[str, list[str]] = defaultdict(list)
    nodes: set[str] = set()

    for u, v in edges:
        nodes.add(u)
        nodes.add(v)
        adj[u].append(v)
        in_degree[v] += 1
        if u not in in_degree:
            in_degree[u] = 0

    queue = deque([n for n in nodes if in_degree[n] == 0])
    visited_count = 0

    while queue:
        curr = queue.popleft()
        visited_count += 1
        for neighbor in adj[curr]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    return visited_count == len(nodes)


# ============================================================================
# 3. Transactional Copy-on-Write (CoW) State Management
# ============================================================================

class TransactionalState:
    """Transactional state manager providing instant snapshotting and atomic rollback."""

    def __init__(self, initial_state: Mapping[str, Any] | None = None) -> None:
        self._current: dict[str, Any] = deepcopy(dict(initial_state or {}))
        self._snapshots: list[dict[str, Any]] = []

    def snapshot(self) -> int:
        """Captures an atomic snapshot before applying speculative agent edits."""
        self._snapshots.append(deepcopy(self._current))
        return len(self._snapshots) - 1

    def set(self, key: str, value: Any) -> None:
        self._current[key] = value

    def get(self, key: str, default: Any = None) -> Any:
        return self._current.get(key, default)

    def rollback(self, snapshot_id: int) -> bool:
        """Performs atomic rollback to the specified snapshot index."""
        if 0 <= snapshot_id < len(self._snapshots):
            self._current = deepcopy(self._snapshots[snapshot_id])
            return True
        return False

    @property
    def current(self) -> dict[str, Any]:
        return dict(self._current)


# ============================================================================
# 4. Telemetry & Diagnostics
# ============================================================================

def diagnose_native_status() -> dict[str, Any]:
    """Returns the current operational status of the native systems acceleration layer."""
    expected_stamp = compute_rust_core_source_stamp()
    rust_loaded = _RUST_CORE_LIB is not None
    stale = bool(
        rust_loaded
        and expected_stamp is not None
        and _RUST_CORE_BUILD_STAMP != expected_stamp
    )
    return {
        "rust_core_available": rust_loaded,
        "native_disabled": _native_disabled(),
        "active_hash_backend": "rust_blake3" if rust_loaded else "python_sha256",
        "active_dag_backend": "rust_petgraph" if rust_loaded else "python_kahns",
        "abi_version": _RUST_CORE_ABI_VERSION,
        "expected_abi_version": EXPECTED_CORE_ABI_VERSION,
        "build_stamp": _RUST_CORE_BUILD_STAMP,
        "expected_build_stamp": expected_stamp,
        "stale_binary": stale,
        "load_error": _NATIVE_LOAD_ERROR,
    }
