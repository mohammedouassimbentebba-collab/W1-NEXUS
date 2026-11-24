# W1™ NEXUS

<p align="center">
  <img src="assets/nexus_hero_banner.svg" alt="W1™ NEXUS — Autonomous Intelligence Discovery &amp; Verification Protocol" width="100%"/>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MPL_2.0-blue.svg" alt="License: MPL-2.0"/></a>
  <img src="https://img.shields.io/badge/Release-v1.0.0--hardened-10B981.svg" alt="Release: v1.0.0-hardened"/>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB.svg?logo=python&logoColor=white" alt="Python 3.11+"/></a>
  <a href="crates/w1-cip-core"><img src="https://img.shields.io/badge/Rust_Core-1.85+-orange.svg?logo=rust&logoColor=white" alt="Rust Core"/></a>
  <a href="https://github.com/mohammedouassimbentebba-collab/W1-NEXUS/actions/workflows/ci.yml"><img src="https://github.com/mohammedouassimbentebba-collab/W1-NEXUS/actions/workflows/ci.yml/badge.svg" alt="CI Status"/></a>
  <a href="docs/index.html"><img src="https://img.shields.io/badge/GitHub_Student-Developer_Pack-blueviolet.svg?logo=github&logoColor=white" alt="GitHub Student Developer Pack"/></a>
  <a href="SECURITY.md"><img src="https://img.shields.io/badge/Security-Zero--Leak%20Verified-00D9FF.svg" alt="Zero-Leak Security"/></a>
  <img src="https://img.shields.io/badge/Safety_Profile-DO--178C_Level_A-blue.svg" alt="DO-178C Level A"/>
</p>

---

## ⚡ The 3-Second Hook

> **AI models shouldn't just generate text; they must contract, execute, challenge, and prove.**  
> **W1™ NEXUS** transforms chaotic multi-agent conversations into a deterministic, verifiable state machine backed by dynamic multi-credential discovery, cryptographic audit ledgers, and zero secret leakage.

---

## 🖥️ Live Terminal Preview

<p align="center">
  <img src="assets/nexus_demo.gif" alt="W1™ NEXUS Terminal Demo" width="100%"/>
</p>

---

## 📖 What is W1™ NEXUS?

**W1™ NEXUS** is a local-first, provider-neutral autonomous intelligence discovery, benchmarking, evaluation, and certification platform.

Modern AI architectures suffer from three fundamental limitations:
1. **Model–Credential Conflation**: Frameworks naively assume `1 Model = 1 API Key`. In enterprise and multi-tenant environments, a single credential frequently entitles access to 80+ diverse models across distinct rate limits, while multiple credentials grant varying quotas to the same model family.
2. **Ungoverned Multi-Agent Hallucinations**: Standard multi-agent frameworks engage in unconstrained chat loops where errors cascade and consensus is merely ungrounded groupthink without evidence.
3. **Infrastructure Failure Misattribution**: Upstream network timeouts or gateway 5xx spikes are routinely misclassified as model capability failures rather than infrastructure faults.

**NEXUS solves all three.** It decouples credentials from models via dynamic matrix discovery, implements the formal **W1-CIP (Collaborative Intelligence Protocol)** governance state machine, and isolates upstream provider faults with a rigorous **12-Class Failure Taxonomy**.

---

## 🏗️ Architecture & W1-CIP Protocol State Machine

<p align="center">
  <img src="assets/w1_cip_architecture.svg" alt="W1-CIP Architecture &amp; Lifecycle Protocol" width="100%"/>
</p>

W1™ NEXUS operates across four tightly-integrated architectural layers:

### Layer 1: Identity, Credential & Dynamic Discovery Fabric
- **The $\mathbf{Credential \neq Model}$ Paradigm**: Establishes complete architectural separation between authentication secrets, transport endpoints, and model capabilities.
- **Dynamic Matrix Discovery**: Probes credentials against catalog visibility, live non-streaming inference, streaming token delivery, and structured tool calling.
- **Zero-Leak Secret Scrubber**: Cryptographically sanitizes raw credentials, tokens, and headers across memory buffers, telemetry streams, and persistent JSONL ledgers.

### Layer 2: W1-CIP Collaborative Intelligence Protocol Engine
The W1-CIP protocol governs all interactions through a deterministic, auditable state machine:
$$\mathbf{GoalContract} \longrightarrow \mathbf{TeamPlan} \longrightarrow \mathbf{Task} \longrightarrow \mathbf{Evidence} \longrightarrow \mathbf{Challenge} \longrightarrow \mathbf{FinalResult}$$

```
+-----------------------------------------------------------------------------------------+
|                                    W1-CIP LIFECYCLE                                     |
+-----------------------------------------------------------------------------------------+
|  1. GoalContract   :: Formal intent, measurable criteria, constraints & immutable hash  |
|  2. TeamPlan       :: Role allocation (Lead Planner, Specialist, Independent Auditor)   |
|  3. Task           :: Granular work units bounded by typed inputs & context isolation   |
|  4. Contribution   :: Candidate solution proposals submitted by assigned model agents   |
|  5. Evidence       :: Grounded execution traces, test outputs & cryptographic proofs    |
|  6. Challenge      :: Structured adversarial critique and counter-evidence submission   |
|  7. Review         :: Multi-agent synthesis, formal assessment & resolution             |
|  8. Verification   :: Deterministic validation against predefined ground-truth checks   |
|  9. FinalResult    :: Attested final deliverable cryptographically sealed to the ledger |
+-----------------------------------------------------------------------------------------+
```

### Layer 3: Sandboxed Execution & Governance Engine
- **Sandboxed Action Runtime**: Isolated process boundaries with strict memory caps and execution timeouts.
- **Scientific Reproducibility Loop**: Formal hypothesis formulation, empirical test execution, and variance metrics.
- **Immutable Audit Ledgers**: Every evaluation step is committed to an append-only JSONL ledger with content hashes.

### Layer 4: Observation, Benchmarking & Interfaces
- **Cross-Platform CLI (`nexus` / `w1-nexus`)**: Full command-line control for discovery, testing, and consensus.
- **Node.js & TypeScript SDK**: Full npm distribution with typed schemas and validation utilities.
- **Desktop & Web Workspace Console**: Live visual observation of multi-agent debate, evidence inspection, and model telemetry.

---

## 🦀 Native Rust Core, Dual-Platform C Sandbox & Production Hardening (`v1.0.0-hardened`)

To satisfy aerospace-grade deterministic execution (**DO-178C Level A** inspired safety), **W1™ NEXUS `v1.0.0-hardened`** combines a native 64-bit Rust acceleration core (`crates/w1-cip-core`, ABI v2), a dual-platform OS privilege-isolation C sandbox (`c_sandbox/w1_sandbox.c`, ABI v3), and an $O(1)$ incremental `SessionStore` engine:

- **Binary-Safe Cryptographic Ledger (`blake3:` / `sha256:`)**: Hardware-accelerated Rust **BLAKE3** (`w1_blake3_hash_bytes` with explicit length passing — zero NUL-truncation) and explicit algorithm-tagged digests (`blake3:` vs `sha256:`) preventing silent cross-host hash collisions.
- **Topological Acyclicity & Atomic Rollback**: Enforces strict acyclic execution DAGs via Rust **Petgraph** and single-lock atomic Copy-on-Write (CoW) `TransactionalState` rollbacks with zero race conditions.
- **Dual-Platform OS Privilege Isolation (`c_sandbox`)**:
  - **Windows (`win32_job_objects`)**: `CreateRestrictedToken(DISABLE_MAX_PRIVILEGE)` + **Low Mandatory Integrity (`S-1-16-4096`)** + `CreateProcessAsUserW(CREATE_SUSPENDED | CREATE_NO_WINDOW)` attached to a **Win32 Job Object** before `ResumeThread` (Zero-TOCTOU, Fail-Closed, `NO_WRITE_UP` enforcement against Medium/High host paths).
  - **Linux (`posix_fork_seccomp`)**: Strictly `async-signal-safe` `fork`/`execve` + `setpgid` + clamped `setrlimit` (`RLIMIT_AS`, `RLIMIT_CPU`, `RLIMIT_NPROC`, `RLIMIT_CORE=0`) + `PR_SET_NO_NEW_PRIVS` + pre-built `seccomp-bpf` syscall filter returning `EPERM` on `ptrace`, `mount`, `umount2`, `bpf`, `kexec_load`, `init_module`, `finit_module`, `reboot`, `userfaultfd`, and `keyctl`.
  - **Capture & Watchdog Safety**: $O(N)$ capacity-doubling pipe draining capped at 64 MiB with explicit `truncated` signaling and process-tree kill on timeout (`exit_code = 124`).
- **$O(1)$ Incremental `SessionStore` & Fast Startup**: Incremental state transitions + Delta UPSERT + periodic Snapshot Checkpoints with automatic legacy SQLite migration backfill, paired with PEP 562 lazy imports (`import w1cip` in `<20ms`).
- **Hardened Studio Server (`studio/server.js`)**: DNS-rebinding Host validation, constant-time `X-Nexus-Auth-Token` verification, allowlisted `safeEnv` child process isolation, CSP/XSS-safe DOM rendering, live `/api/status` diagnostics, and live `SessionStore`-backed `/api/dag`.

```bash
# 1. Build & self-test both native libraries (handles non-ASCII workspace paths automatically)
python scripts/build_native.py --test

# 2. Run Pre-Flight Production Readiness Verification (strict native ABI + stamp + sandbox + crypto + DAG + MPL-2.0)
node bin/w1-nexus.js validate --strict-native

# 3. Verify Dual-Path Fallback Mode (W1_DISABLE_NATIVE=1)
W1_DISABLE_NATIVE=1 node bin/w1-nexus.js validate --json
```

---

## 📊 Live Empirical Benchmark Campaign Results

NEXUS conducts authentic, live empirical benchmarking comparing models in three modes:
1. **Mode A (Standalone Raw Model)**: Direct, unguided prompt completion.
2. **Mode B (NEXUS Single Governed Agent)**: Governed by formal `GoalContract`, invariant verification, and BLAKE3 Merkle receipts.
3. **Mode C (NEXUS Multi-Role Swarm)**: Strategic Planner $\rightarrow$ Rust Petgraph Check $\rightarrow$ Systems Executor $\rightarrow$ Adversarial Auditor $\rightarrow$ Consensus Attestor.

| Evaluation Task | Mode | Accuracy Score | Latency | Tokens | DAG Acyclicity | Cryptographic Seal |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| **Raft Consensus & Split-Brain** (`NEXUS-DIST-01`) | **Mode A (Raw)** | **100.0%** | `12,058 ms` | 2,174 | — | `02df8e50b4b6...` |
| | **Mode B (Governed)** | **100.0%** | `15,200 ms` | 2,733 | — | `dfe3caceee3a...` |
| | **Mode C (Swarm)** | **100.0%** | `69,112 ms` | 9,152 | **PASSED** | `f467c9deb771...` |
| **Lock-Free ABA & Rust EBR** (`NEXUS-CONC-02`) | **Mode A (Raw)** | **100.0%** | `13,987 ms` | 2,139 | — | `2204e3bff82b...` |
| | **Mode B (Governed)** | **100.0%** | `17,202 ms` | 2,698 | — | `4c85798d62c4...` |
| | **Mode C (Swarm)** | **66.7%** | `48,560 ms` | 9,017 | **PASSED** | `b4e268a6e738...` |
| **DAG Cycle Detection & Rollback** (`NEXUS-DAG-03`) | **Mode A (Raw)** | **100.0%** | `12,904 ms` | 2,154 | — | `6e0add43ecc6...` |
| | **Mode B (Governed)** | **100.0%** | `15,788 ms` | 2,713 | — | `e7c5a0b9002c...` |
| | **Mode C (Swarm)** | **0.0% (Timeout)** | `76,085 ms` | 6,103 | **PASSED** | `e24d6cb4c9e0...` |

> [!NOTE]
> **Key Finding:** **Mode B** provides the optimal operational frontier: **100% accuracy** with minimal latency overhead (~20-25%) and full cryptographic tamper-evidence.

---

## 🎓 GitHub Student Developer Pack Integration

W1™ NEXUS is optimized to leverage the full suite of tools provided by the **GitHub Student Developer Pack**:

1. **GitHub Codespaces (180 free compute-hours/month)**:
   Launch a fully-configured Linux cloud container pre-equipped with Rust, Python 3.11, and Node.js directly from your browser in 1 click.
2. **GitHub Actions Matrix CI/CD**:
   Automated multi-platform compilation of Rust native libraries across Ubuntu and Windows runners.
3. **GitHub Copilot Free Access**:
   Accelerate multi-agent workflow design, contract drafting, and unit test generation via Copilot CLI and Copilot Chat.
4. **Cloud Compute Deployment (Azure $100 / DigitalOcean $200 credits)**:
   Deploy autonomous 24/7 NEXUS worker nodes and benchmark runners to high-performance cloud VMs at zero out-of-pocket cost.

---

## 🔍 12-Class Failure Taxonomy Architecture

<p align="center">
  <img src="assets/benchmark_matrix_chart.svg" alt="W1™ NEXUS 12-Class Failure Taxonomy" width="100%"/>
</p>

To ensure fair and rigorous evaluations, NEXUS strictly partitions execution failures into **12 mutually-exclusive failure classes** across two primary domains:

### Partition I: Extrinsic Infrastructure Faults (Not Penalized)
When an evaluation fails due to provider infrastructure, the target model's capability score is **not penalized**. Instead, NEXUS initiates automatic credential fallback and jittered backoff:
1. **`PROVIDER_TIMEOUT`**: Upstream API gateway, NIM socket, or provider inference queue deadline exceeded.
2. **`RATE_LIMIT`**: HTTP 429 quota exhaustion, RPM/TPM ceiling, or provider concurrency throttle.
3. **`PROVIDER_ERROR`**: Upstream HTTP 500, 502, 503, or 504 Bad Gateway or service outage.
4. **`CONTEXT_LIMIT`**: Input tokens exceed the maximum supported context window of the target model profile.
5. **`AUTH_ERROR`**: HTTP 401/403 invalid API key, expired token, or unauthorized model entitlement.
6. **`ENVIRONMENT_ERROR`**: Sandbox container failure, missing system tool dependency, or pre-flight host crash.

### Partition II: Intrinsic Cognitive & Execution Defects (Evaluated)
When a failure occurs within the model's output or execution path, NEXUS captures the failure type and triggers W1-CIP adversarial challenge loops:
7. **`WRONG_REASONING`**: Logical fallacy, incorrect deduction, or assertion failure against ground truth.
8. **`MODEL_ERROR`**: Contract violation, missing required JSON fields, or output schema non-conformance.
9. **`TOOL_ERROR`**: Model invokes tool with invalid arguments or triggers runtime process failure.
10. **`PARSER_ERROR`**: Malformed JSON syntax, unescaped markdown blocks, or corrupted token streams.
11. **`TIMEOUT`**: Local task loop ceiling reached within the execution sandbox without terminal convergence.
12. **`UNKNOWN`**: Unclassified anomaly routed to the human-in-the-loop review queue for audit.

---

## 🧪 9 Standardized Benchmark Evaluation Harnesses

NEXUS includes modular test harnesses designed to evaluate frontier AI models under strictly identical prompts, tools, constraints, and stopping conditions across **9 international evaluation suites**:

| Benchmark Suite | Domain / Target Capability | Evaluation Standard |
|---|---|---|
| **AutomationBench** | Complex multi-step tool and API workflows | End-to-end task completion |
| **OSWorld 2.0** | Operating system & environment navigation | Grounded state validation |
| **Terminal-Bench 4.0** | System administration & CLI shell automation | Deterministic terminal validation |
| **Terminal-Bench Science** | Computational pipelines & data synthesis | Reproducible output hashing |
| **FrontierMath Tier 4** | Advanced mathematical and formal reasoning | Exact theorem/proof verification |
| **ExploitBench** | Security analysis & vulnerability discovery | Controlled exploit mitigation |
| **SRE-Bench** | Cloud infrastructure diagnostics & incident remediation | Root cause & recovery validation |
| **MRCR v2** | Multi-hop reasoning & long-context retrieval | Needle-in-haystack accuracy |
| **AA Intelligence Index** | Composite cognitive capability & reliability | Multi-modal benchmark score |

### Evaluation Modes Supported:
- **Mode A (Raw Baseline)**: Direct unguided zero-shot / few-shot model completions.
- **Mode B (Governed NEXUS Agent)**: Single-model execution with structured planning, intermediate verification, and sandboxed tool calling.
- **Mode C (Multi-Model Collaborative Ensemble)**: Multi-model collaborative team coordinated under W1-CIP with assigned roles (`Lead Planner`, `Specialist Solver`, `Independent Auditor`).

---

## 🚀 Quickstart Guide

### Option 1: Python Installation (Full Engine & Benchmarks)

```bash
# 1. Clone the repository
git clone https://github.com/mohammedouassimbentebba-collab/W1-NEXUS.git
cd W1-NEXUS

# 2. Create and activate a virtual environment
python -m venv .venv
# On Linux / macOS:
source .venv/bin/activate
# On Windows PowerShell:
.\.venv\Scripts\Activate.ps1

# 3. Install NEXUS in editable development mode
pip install -e .

# 4. Build native C sandbox & Rust acceleration core and verify pre-flight readiness
python scripts/build_native.py --test
node bin/w1-nexus.js validate --strict-native

# 5. Set up environment variables
cp .env.example .env
# Edit .env with your provider credentials (e.g., NVIDIA_API_KEY)

# 6. Run model discovery
nexus discover --provider nvidia

# 7. Run the benchmark evaluation suite
nexus benchmark --models kimi,deepseek,muse --mode C
```

---

### Option 2: Node.js / NPM (CLI & W1-CIP Protocol SDK)

```bash
# Direct installation via npm from GitHub (no registry login or 2FA required):
npm install -g github:mohammedouassimbentebba-collab/W1-NEXUS

# Or run instantly via npx directly from the repository:
npx github:mohammedouassimbentebba-collab/W1-NEXUS status

# List all registered W1-CIP protocol schemas:
npx github:mohammedouassimbentebba-collab/W1-NEXUS schemas

# Launch the NEXUS Workspace Console Web UI (default: http://localhost:8080):
npx github:mohammedouassimbentebba-collab/W1-NEXUS console --port 8080
```

#### Node.js / TypeScript SDK Usage:
```typescript
import { loadSchema, getAvailableSchemas, GoalContract, FinalResult } from 'w1-nexus';

// Inspect registered protocol schemas
console.log(getAvailableSchemas());
// ['goal-contract', 'team-plan', 'task', 'evidence', 'challenge', ...]

// Load a specific schema for JSON-schema validation
const goalSchema = loadSchema('goal-contract');
```

---

## 🛡️ Zero-Leak Security & Provenance Guarantee

NEXUS enforces aerospace-grade zero-leak data protection across all operations:

- **In-Memory Scrubbing**: Credentials and tokens are resolved just-in-time and scrubbed immediately from logging layers.
- **Telemetry Redaction**: All evaluation records, HTTP wire traces, and latency charts mask credentials into normalized references (e.g. `nvidia-main`).
- **No Secret Persistence**: Evaluator output files (`reports/`, `data/archive/`) contain zero raw keys.
- **Tested & CI-Enforced**: Unit tests verify that serialized provenance dictionaries never contain key prefixes (`nvapi-`, `sk-`, etc.).

---

## 📂 Repository Structure

```
W1-NEXUS/
├── assets/                          # High-resolution vector diagrams & demo GIF
│   ├── nexus_hero_banner.svg        # Cyberpunk hero banner
│   ├── nexus_demo.gif               # Animated terminal recording
│   ├── w1_cip_architecture.svg      # Full 4-layer protocol state machine
│   └── benchmark_matrix_chart.svg   # 12-Class Failure Taxonomy Architecture Matrix
├── bin/                             # Node.js CLI executable (`status`, `validate`, `studio`)
│   └── w1-nexus.js                  # Cross-platform CLI runner
├── c_sandbox/                       # Dual-platform native C sandbox (Win32 Low-IL / Linux seccomp-bpf)
├── crates/w1-cip-core/              # Native Rust BLAKE3, Petgraph DAG & CoW TransactionalState core
├── benchmarks/                      # 9 Standardized benchmark harnesses
│   ├── automationbench/             # Multi-step tool workflows
│   ├── exploitbench/                # Security analysis tasks
│   ├── frontiermath_tier4/          # Advanced mathematical reasoning
│   ├── mrcr_v2/                     # Long-context retrieval
│   └── osworld2/                    # OS navigation & UI automation
├── data/                            # Availability matrices and evaluation archives
├── docs/                            # Deep technical architecture specifications
├── schemas/w1-cip/0.1/              # 20 JSON Schemas for W1-CIP entities
├── scripts/                         # Unified native build automation (`build_native.py`)
├── studio/                          # Hardened Node.js Studio Server & live DAG/Sandbox UI
├── src/w1cip/                       # Core Python engine & W1-CIP runtime (PEP 562 lazy loading)
│   ├── benchmark_core/              # Model adapters, meters, failure taxonomy
│   ├── brand_assets/                # Official icons, splashes, and SVG emblems
│   ├── desktop_assets/              # Web & desktop console UI
│   ├── capacity_router.py           # Multi-credential capacity routing
│   ├── credential_broker.py         # Multi-account credential isolation
│   ├── native_accelerator.py        # Rust FFI bridge with explicit algorithm tagging
│   ├── native_sandbox.py            # C Sandbox ABI v3 bridge + safe process-tree fallback
│   ├── preflight_validate.py        # Pre-flight validation engine (`validate --strict-native`)
│   ├── session_store.py             # O(1) incremental SQLite store + snapshot checkpoints
│   ├── orchestrator.py              # W1-CIP multi-model consensus coordinator
│   └── validation.py                # Schema and contract validators
├── tests/                           # Comprehensive Dual-Path test suite (zero ResourceWarnings)
├── .env.example                     # Clean template for credentials
├── .gitignore                       # Rigorous ignore rules (zero-leak & zero binary tracking)
├── LICENSE                          # Mozilla Public License Version 2.0
├── NOTICE                           # Attribution & copyright notices
├── THIRD_PARTY_NOTICES.md           # Third-party crate & package license attributions
├── package.json                     # NPM package configuration (MPL-2.0)
├── pyproject.toml                   # Python package build definition (PEP 621, MPL-2.0)
└── uv.lock                          # Deterministic dependency lock
```

---

## ⚖️ License & Attribution

This project is licensed under the **Mozilla Public License Version 2.0 (MPL-2.0)**.

- **Open Collaboration**: Modifications to core NEXUS files must remain open source under MPL-2.0.
- **Commercial Freedom**: You may freely integrate W1™ NEXUS into larger proprietary systems, commercial applications, or enterprise cloud infrastructures without viral licensing constraints on your larger codebase.
- **Attribution**: See [NOTICE](NOTICE) for copyright details.

---

<p align="center">
  <sub>Built with precision by <b>W1™ MOHAMMED OUASSIM BENTEBBA</b>. Powered by the W1-CIP Collaborative Intelligence Protocol.</sub>
</p>
