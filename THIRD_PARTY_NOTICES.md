# Third-Party Notices and License Attributions — W1™ NEXUS

W1™ NEXUS itself is licensed under the **Mozilla Public License Version 2.0 (MPL-2.0)**. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE) for full terms.

This project incorporates or dynamically links against the following open-source third-party components across its Rust, Python, C, and Node.js layers:

---

## 1. Rust Core Dependencies (`crates/w1-cip-core/Cargo.toml`)

| Crate | Version Spec | License | Purpose |
|---|---|---|---|
| [`blake3`](https://crates.io/crates/blake3) | `1.5` | CC0-1.0 OR Apache-2.0 OR Apache-2.0 WITH LLVM-exception | Hardware-accelerated SIMD cryptographic hashing for Merkle-DAG receipts |
| [`petgraph`](https://crates.io/crates/petgraph) | `0.6` | MIT OR Apache-2.0 | Directed graph data structures and topological sort acyclicity verification |
| [`serde`](https://crates.io/crates/serde) | `1.0` | MIT OR Apache-2.0 | Serialization/deserialization framework for protocol structures |
| [`serde_json`](https://crates.io/crates/serde_json) | `1.0` | MIT OR Apache-2.0 | JSON parsing for FFI DAG edge verification |

*(Transitive Rust build/runtime crates such as `syn`, `quote`, `proc-macro2`, `hashbrown`, `indexmap`, `cpufeatures`, `arrayvec`, `constant_time_eq`, `fixedbitset`, `itoa`, `memchr`, `cfg-if` are licensed under MIT / Apache-2.0 / Unlicense — see `crates/w1-cip-core/Cargo.lock` for exact resolved versions.)*

---

## 2. Python Runtime Dependencies (`pyproject.toml`)

| Package | Version Spec | License | Purpose |
|---|---|---|---|
| [`jsonschema`](https://pypi.org/project/jsonschema/) | `>=4.23,<5` | MIT | Draft 2020-12 JSON Schema validation for W1-CIP protocol envelopes |
| [`referencing`](https://pypi.org/project/referencing/) | transitive (`jsonschema`) | MIT | JSON Schema `$ref` registry resolution |
| [`python-docx`](https://pypi.org/project/python-docx/) | `>=1.2,<2` | MIT | Optional Office `.docx` artifact export |
| [`python-pptx`](https://pypi.org/project/python-pptx/) | `>=1.0,<2` | MIT | Optional Office `.pptx` artifact export |
| [`reportlab`](https://pypi.org/project/reportlab/) | `>=4.4,<6` | BSD-3-Clause | Optional PDF report generation |
| [`pywebview`](https://pypi.org/project/pywebview/) | `>=5,<6` (optional `desktop`) | BSD-3-Clause | Optional native desktop shell wrapper |

---

## 3. Native C Sandbox (`c_sandbox/`)

- Uses only standard C headers (`<stdint.h>`, `<stddef.h>`, `<stdio.h>`, `<stdlib.h>`, `<string.h>`) and operating-system APIs:
  - **Windows:** Win32 API (`windows.h`, `psapi.h` — Job Objects & anonymous pipes).
  - **POSIX (Linux/macOS):** Standard POSIX headers (`unistd.h`, `sys/wait.h`, `sys/resource.h`, `sys/time.h`).
- Zero third-party C library dependencies.

---

## 4. Node.js CLI & Studio (`bin/w1-nexus.js`, `studio/server.js`)

- Zero external npm runtime dependencies; relies exclusively on Node.js built-in core modules (`http`, `fs`, `path`, `crypto`, `child_process`).
- Studio UI fonts (`JetBrains Mono`, `Plus Jakarta Sans`) are loaded optionally from Google Fonts under the SIL Open Font License (OFL-1.1).

---

## 5. License Compatibility & Compliance Statement

- All third-party dependencies listed above use permissive licenses (MIT, Apache-2.0, BSD-3-Clause, CC0-1.0, OFL-1.1) fully compatible with W1™ NEXUS's file-level copyleft **MPL-2.0** license.
- W1™ NEXUS does not ship proprietary DRM or hardcoded license-key secrets. Provider account entitlement verification (e.g., `capacity_router.py`) operates strictly fail-closed (`entitlement_verified=False` by default).
