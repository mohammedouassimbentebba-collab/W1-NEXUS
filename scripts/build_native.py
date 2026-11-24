#!/usr/bin/env python3
"""W1™ NEXUS Unified Native Build Script (C Sandbox + Rust Core).

Automates cross-platform compilation of:
1. c_sandbox/w1_sandbox.c  -> src/w1cip/{w1_sandbox.dll | libw1_sandbox.so | libw1_sandbox.dylib}
2. crates/w1-cip-core      -> src/w1cip/{w1_cip_core.dll | libw1_cip_core.so | libw1_cip_core.dylib}

Key guarantees:
- Embeds deterministic 16-char SHA-256 source build stamps into both native libraries
  so `w1-nexus validate` immediately detects stale binaries.
- Automatically redirects CARGO_TARGET_DIR to a pure-ASCII temp path whenever the
  repository path contains non-ASCII characters (e.g., '™' in 'W1™ NEXUS') so
  Windows MinGW/GNU linkers never fail on Unicode paths.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "src" / "w1cip"
C_SANDBOX_DIR = REPO_ROOT / "c_sandbox"
RUST_CRATE_DIR = REPO_ROOT / "crates" / "w1-cip-core"


def _compute_stamp(files: list[Path]) -> str:
    h = hashlib.sha256()
    for f in files:
        if not f.is_file():
            raise FileNotFoundError(f"Required source file missing: {f}")
        h.update(f.name.encode("utf-8"))
        h.update(b"\0")
        h.update(f.read_bytes().replace(b"\r\n", b"\n"))
        h.update(b"\0")
    return h.hexdigest()[:16]


def compute_c_stamp() -> str:
    return _compute_stamp([
        C_SANDBOX_DIR / "w1_sandbox.h",
        C_SANDBOX_DIR / "w1_sandbox.c",
    ])


def compute_rust_stamp() -> str:
    return _compute_stamp([
        RUST_CRATE_DIR / "Cargo.toml",
        RUST_CRATE_DIR / "src" / "lib.rs",
        RUST_CRATE_DIR / "src" / "dag.rs",
        RUST_CRATE_DIR / "src" / "merkle.rs",
        RUST_CRATE_DIR / "src" / "rollback.rs",
    ])


def _is_pure_ascii(text: str) -> bool:
    try:
        text.encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def _native_lib_names() -> tuple[str, str]:
    sys_name = platform.system().lower()
    if "windows" in sys_name:
        return "w1_sandbox.dll", "w1_cip_core.dll"
    if "darwin" in sys_name:
        return "libw1_sandbox.dylib", "libw1_cip_core.dylib"
    return "libw1_sandbox.so", "libw1_cip_core.so"


def _select_c_compiler() -> str:
    for candidate in ("gcc", "clang", "cc"):
        path = shutil.which(candidate)
        if path:
            return path
    raise RuntimeError("No C compiler found on PATH (tried gcc, clang, cc).")


def build_c_sandbox() -> Path:
    c_lib_name, _ = _native_lib_names()
    stamp = compute_c_stamp()
    compiler = _select_c_compiler()
    out_path = PKG_DIR / c_lib_name

    is_windows = "windows" in platform.system().lower()
    base_flags = [
        compiler,
        "-O3",
        "-Wall",
        "-Wextra",
        "-shared",
        f'-DW1_SANDBOX_BUILD_STAMP="{stamp}"',
    ]
    link_flags: list[str] = []
    if is_windows:
        link_flags.append("-ladvapi32")
    else:
        base_flags.append("-fPIC")

    print(f"[build_native] Building C sandbox ({c_lib_name}) stamp={stamp} via {Path(compiler).name}...")
    # If compiler is MinGW and repo path has non-ASCII chars, stage in ASCII temp dir then copy
    if is_windows and not _is_pure_ascii(str(REPO_ROOT)):
        tmp_dir = Path(tempfile.gettempdir()) / f"w1_c_sandbox_build_{stamp}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(C_SANDBOX_DIR / "w1_sandbox.h", tmp_dir / "w1_sandbox.h")
        shutil.copy2(C_SANDBOX_DIR / "w1_sandbox.c", tmp_dir / "w1_sandbox.c")
        tmp_out = tmp_dir / c_lib_name
        cmd = [*base_flags, "-o", str(tmp_out), str(tmp_dir / "w1_sandbox.c"), *link_flags]
        subprocess.run(cmd, check=True)
        shutil.copy2(tmp_out, out_path)
    else:
        cmd = [*base_flags, "-o", str(out_path), str(C_SANDBOX_DIR / "w1_sandbox.c"), *link_flags]
        subprocess.run(cmd, check=True)

    print(f"[build_native] Built {out_path} ({out_path.stat().st_size:,} bytes)")
    return out_path


def build_rust_core(*, run_tests: bool = False) -> Path:
    _, rust_lib_name = _native_lib_names()
    stamp = compute_rust_stamp()
    cargo = shutil.which("cargo")
    if not cargo:
        raise RuntimeError("Rust cargo not found on PATH.")

    env = dict(os.environ)
    env["W1_CORE_BUILD_STAMP"] = stamp

    # Redirect CARGO_TARGET_DIR to a pure-ASCII temp path if repo path contains non-ASCII (e.g. '™')
    if not _is_pure_ascii(str(RUST_CRATE_DIR)) and not env.get("CARGO_TARGET_DIR"):
        path_id = hashlib.sha256(str(RUST_CRATE_DIR).encode("utf-8")).hexdigest()[:8]
        ascii_target = Path(tempfile.gettempdir()) / f"w1_cip_core_target_{path_id}"
        ascii_target.mkdir(parents=True, exist_ok=True)
        env["CARGO_TARGET_DIR"] = str(ascii_target)
        print(f"[build_native] Non-ASCII path detected; using ASCII CARGO_TARGET_DIR={ascii_target}")

    target_dir = Path(env.get("CARGO_TARGET_DIR", str(RUST_CRATE_DIR / "target")))

    if run_tests:
        print(f"[build_native] Running Rust unit tests (stamp={stamp})...")
        subprocess.run([cargo, "test"], cwd=str(RUST_CRATE_DIR), env=env, check=True)

    print(f"[build_native] Building Rust core release ({rust_lib_name}) stamp={stamp}...")
    subprocess.run([cargo, "build", "--release"], cwd=str(RUST_CRATE_DIR), env=env, check=True)

    built_artifact = target_dir / "release" / rust_lib_name
    if not built_artifact.is_file():
        raise FileNotFoundError(f"Expected compiled Rust library not found: {built_artifact}")

    # Copy to both package dir and crate target/release so no stale candidate wins resolution
    pkg_dest = PKG_DIR / rust_lib_name
    shutil.copy2(built_artifact, pkg_dest)

    crate_release_dir = RUST_CRATE_DIR / "target" / "release"
    crate_release_dir.mkdir(parents=True, exist_ok=True)
    crate_dest = crate_release_dir / rust_lib_name
    if built_artifact.resolve() != crate_dest.resolve():
        shutil.copy2(built_artifact, crate_dest)

    print(f"[build_native] Deployed {pkg_dest} ({pkg_dest.stat().st_size:,} bytes)")
    return pkg_dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build W1™ NEXUS native C & Rust libraries.")
    parser.add_argument("--c-only", action="store_true", help="Build only the C sandbox library.")
    parser.add_argument("--rust-only", action="store_true", help="Build only the Rust core library.")
    parser.add_argument("--test", action="store_true", help="Run Rust `cargo test` before release build.")
    parser.add_argument("--print-stamps", action="store_true", help="Print expected source build stamps and exit.")
    args = parser.parse_args(argv)

    if args.print_stamps:
        print(f"c_sandbox_stamp={compute_c_stamp()}")
        print(f"rust_core_stamp={compute_rust_stamp()}")
        return 0

    if not args.rust_only:
        build_c_sandbox()
    if not args.c_only:
        build_rust_core(run_tests=args.test)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
