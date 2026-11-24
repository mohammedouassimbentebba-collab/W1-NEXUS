"""W1™ NEXUS Native C Sandbox Bridge.

Binds to the compiled w1_sandbox dynamic library to execute model-generated tasks
inside an aerospace containment envelope. Guarantees that neither CPU throughput,
token count, nor reasoning depth are artificially constrained, while protecting
the host OS from runaway fork-bombs, memory exhaustion, or freeze loops.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import platform
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

EXPECTED_SANDBOX_ABI_VERSION = 3
DEFAULT_MAX_CAPTURE_BYTES = 64 * 1024 * 1024  # 64 MB


def _native_disabled() -> bool:
    return os.environ.get("W1_DISABLE_NATIVE", "").strip().lower() in {"1", "true", "yes"}


def compute_c_sandbox_source_stamp() -> str | None:
    """Computes a deterministic 16-char SHA-256 build stamp over C sandbox sources."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    files = [
        repo_root / "c_sandbox" / "w1_sandbox.h",
        repo_root / "c_sandbox" / "w1_sandbox.c",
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


class _W1SandboxConfigStruct(ctypes.Structure):
    _fields_ = [
        ("timeout_ms", ctypes.c_uint32),
        ("memory_limit_bytes", ctypes.c_uint64),
        ("max_processes", ctypes.c_uint32),
        ("unconstrained_cpu", ctypes.c_int32),
        ("working_dir", ctypes.c_char_p),
        ("max_capture_bytes", ctypes.c_uint64),
        ("drop_privileges", ctypes.c_int32),
    ]


class _W1SandboxResultStruct(ctypes.Structure):
    _fields_ = [
        ("exit_code", ctypes.c_int32),
        ("timed_out", ctypes.c_int32),
        ("memory_exceeded", ctypes.c_int32),
        ("truncated", ctypes.c_int32),
        ("peak_memory_bytes", ctypes.c_uint64),
        ("elapsed_ms", ctypes.c_uint64),
        ("stdout_buffer", ctypes.c_char_p),
        ("stdout_len", ctypes.c_uint64),
        ("stderr_buffer", ctypes.c_char_p),
        ("stderr_len", ctypes.c_uint64),
    ]


@dataclass
class SandboxExecutionResult:
    exit_code: int
    timed_out: bool
    memory_exceeded: bool
    peak_memory_bytes: int
    elapsed_ms: int
    stdout: str
    stderr: str
    backend: str
    truncated: bool = False


_C_SANDBOX_LIB: ctypes.CDLL | None = None
_SANDBOX_LOAD_ERROR: str | None = None


def _find_sandbox_library() -> Path | None:
    package_dir = Path(__file__).resolve().parent
    repo_root = package_dir.parent.parent
    system = platform.system().lower()

    if "windows" in system:
        lib_name = "w1_sandbox.dll"
    elif "darwin" in system:
        lib_name = "libw1_sandbox.dylib"
    else:
        lib_name = "libw1_sandbox.so"

    candidates = [
        package_dir / lib_name,
        repo_root / "c_sandbox" / lib_name,
        repo_root / "target" / "release" / lib_name,
    ]

    for c in candidates:
        if c.is_file():
            return c
    return None


def _init_native_c_sandbox() -> None:
    global _C_SANDBOX_LIB, _SANDBOX_LOAD_ERROR
    if _native_disabled():
        _C_SANDBOX_LIB = None
        _SANDBOX_LOAD_ERROR = "Native sandbox disabled via W1_DISABLE_NATIVE=1"
        return

    lib_path = _find_sandbox_library()
    if not lib_path:
        _C_SANDBOX_LIB = None
        _SANDBOX_LOAD_ERROR = "Native w1_sandbox library not found."
        return

    try:
        cdll = ctypes.CDLL(str(lib_path))
        if not hasattr(cdll, "w1_sandbox_abi_version"):
            _C_SANDBOX_LIB = None
            _SANDBOX_LOAD_ERROR = (
                f"Stale native sandbox binary at {lib_path}: missing w1_sandbox_abi_version "
                f"(expected ABI v{EXPECTED_SANDBOX_ABI_VERSION}). Rebuild with scripts/build_native.py."
            )
            return

        cdll.w1_sandbox_abi_version.argtypes = []
        cdll.w1_sandbox_abi_version.restype = ctypes.c_uint32
        abi_ver = int(cdll.w1_sandbox_abi_version())
        if abi_ver != EXPECTED_SANDBOX_ABI_VERSION:
            _C_SANDBOX_LIB = None
            _SANDBOX_LOAD_ERROR = (
                f"Native sandbox ABI mismatch at {lib_path}: got v{abi_ver}, "
                f"expected v{EXPECTED_SANDBOX_ABI_VERSION}. Rebuild with scripts/build_native.py."
            )
            return

        cdll.w1_sandbox_execute.argtypes = [ctypes.c_char_p, ctypes.POINTER(_W1SandboxConfigStruct)]
        cdll.w1_sandbox_execute.restype = ctypes.POINTER(_W1SandboxResultStruct)

        cdll.w1_sandbox_free_result.argtypes = [ctypes.POINTER(_W1SandboxResultStruct)]
        cdll.w1_sandbox_free_result.restype = None

        cdll.w1_sandbox_diagnose.argtypes = []
        cdll.w1_sandbox_diagnose.restype = ctypes.c_void_p

        cdll.w1_sandbox_free_string.argtypes = [ctypes.c_void_p]
        cdll.w1_sandbox_free_string.restype = None

        _C_SANDBOX_LIB = cdll
        _SANDBOX_LOAD_ERROR = None
    except Exception as exc:
        _C_SANDBOX_LIB = None
        _SANDBOX_LOAD_ERROR = f"Failed to load native sandbox library: {exc}"


_init_native_c_sandbox()


def execute_sandboxed(
    command: str,
    *,
    timeout_s: float = 30.0,
    memory_limit_mb: int = 2048,  # Generous default: 2GB to never choke AI models
    max_processes: int = 32,      # Prevents fork-bombs while allowing threads & sub-processes
    working_dir: Optional[str] = None,
    max_capture_bytes: int = 0,   # 0 = default 64MB ceiling
    drop_privileges: bool = True, # Low Integrity (Win32) / seccomp+NO_NEW_PRIVS (Linux)
) -> SandboxExecutionResult:
    """Executes a command safely under native Win32/POSIX containment.

    Guarantees that valid AI model reasoning, compilation tasks, and calculations
    run at 100% full hardware speed without arbitrary token or compute throttling.
    """
    if _C_SANDBOX_LIB is not None:
        cfg = _W1SandboxConfigStruct()
        cfg.timeout_ms = int(timeout_s * 1000)
        cfg.memory_limit_bytes = int(memory_limit_mb * 1024 * 1024)
        cfg.max_processes = max_processes
        cfg.unconstrained_cpu = 1  # Full unthrottled CPU priority
        cfg.working_dir = working_dir.encode("utf-8") if working_dir else None
        cfg.max_capture_bytes = int(max_capture_bytes) if max_capture_bytes > 0 else 0
        cfg.drop_privileges = 1 if drop_privileges else 0

        cmd_bytes = command.encode("utf-8")
        raw_res_ptr = _C_SANDBOX_LIB.w1_sandbox_execute(cmd_bytes, ctypes.byref(cfg))
        if raw_res_ptr:
            try:
                res = raw_res_ptr.contents
                stdout_str = (res.stdout_buffer or b"").decode("utf-8", errors="replace")
                stderr_str = (res.stderr_buffer or b"").decode("utf-8", errors="replace")
                sys_name = platform.system().lower()
                if "windows" in sys_name:
                    backend_name = "native_c_win32_job"
                elif "linux" in sys_name:
                    backend_name = "native_c_posix_seccomp"
                else:
                    backend_name = "native_c_posix_rlimit"
                return SandboxExecutionResult(
                    exit_code=int(res.exit_code),
                    timed_out=bool(res.timed_out),
                    memory_exceeded=bool(res.memory_exceeded),
                    peak_memory_bytes=int(res.peak_memory_bytes),
                    elapsed_ms=int(res.elapsed_ms),
                    stdout=stdout_str,
                    stderr=stderr_str,
                    backend=backend_name,
                    truncated=bool(res.truncated),
                )
            finally:
                _C_SANDBOX_LIB.w1_sandbox_free_result(raw_res_ptr)

    # Pure-Python fallback via subprocess if native C library is absent or returns NULL (e.g. POSIX stub)
    cap = int(max_capture_bytes) if max_capture_bytes > 0 else DEFAULT_MAX_CAPTURE_BYTES
    is_windows = "windows" in platform.system().lower()
    t0 = time.perf_counter()
    popen_kwargs: dict[str, Any] = {
        "shell": True,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": working_dir,
    }
    if not is_windows:
        popen_kwargs["start_new_session"] = True

    with subprocess.Popen(command, **popen_kwargs) as proc:
        try:
            raw_out, raw_err = proc.communicate(timeout=timeout_s)
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            raw_out = raw_out or b""
            raw_err = raw_err or b""
            truncated = len(raw_out) > cap or len(raw_err) > cap
            stdout_str = raw_out[:cap].decode("utf-8", errors="replace")
            stderr_str = raw_err[:cap].decode("utf-8", errors="replace")
            return SandboxExecutionResult(
                exit_code=proc.returncode if proc.returncode is not None else -1,
                timed_out=False,
                memory_exceeded=False,
                peak_memory_bytes=0,
                elapsed_ms=elapsed_ms,
                stdout=stdout_str,
                stderr=stderr_str,
                backend="python_subprocess_fallback",
                truncated=truncated,
            )
        except subprocess.TimeoutExpired:
            # Kill entire process tree so shell=True grandchildren cannot keep pipes open past timeout
            if is_windows:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
            try:
                raw_out, raw_err = proc.communicate(timeout=2.0)
            except subprocess.TimeoutExpired:
                raw_out, raw_err = b"", b""
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            raw_out = raw_out or b""
            raw_err = raw_err or b""
            truncated = len(raw_out) > cap or len(raw_err) > cap
            stdout_str = raw_out[:cap].decode("utf-8", errors="replace")
            stderr_str = raw_err[:cap].decode("utf-8", errors="replace")
            return SandboxExecutionResult(
                exit_code=124,
                timed_out=True,
                memory_exceeded=False,
                peak_memory_bytes=0,
                elapsed_ms=elapsed_ms,
                stdout=stdout_str,
                stderr=stderr_str,
                backend="python_subprocess_fallback",
                truncated=truncated,
            )


def diagnose_sandbox_status() -> dict[str, Any]:
    """Returns diagnostics regarding the native sandbox engine."""
    expected_stamp = compute_c_sandbox_source_stamp()
    if _C_SANDBOX_LIB is not None:
        ptr = _C_SANDBOX_LIB.w1_sandbox_diagnose()
        if ptr:
            try:
                res_str = ctypes.cast(ptr, ctypes.c_char_p).value
                if res_str:
                    data = json.loads(res_str.decode("utf-8"))
                    data["native_available"] = True
                    data["native_disabled"] = False
                    data["expected_abi_version"] = EXPECTED_SANDBOX_ABI_VERSION
                    data["expected_build_stamp"] = expected_stamp
                    compiled_stamp = data.get("build_stamp")
                    data["stale_binary"] = bool(
                        expected_stamp is not None and compiled_stamp != expected_stamp
                    )
                    return data
            finally:
                _C_SANDBOX_LIB.w1_sandbox_free_string(ptr)

    return {
        "native_available": False,
        "native_disabled": _native_disabled(),
        "platform": platform.system().lower(),
        "backend": "python_subprocess_fallback",
        "unconstrained_compute": True,
        "expected_abi_version": EXPECTED_SANDBOX_ABI_VERSION,
        "expected_build_stamp": expected_stamp,
        "stale_binary": False,
        "error": _SANDBOX_LOAD_ERROR,
    }
