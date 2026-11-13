# Apple Silicon Metal support

Native build, shader execution, CPU key verification, hybrid discovery and
service yielding were validated on the M5 Ultra on October 19, 2026. See the
[service operations and limits](idle-services.md). The historical
September 28 record below describes the earlier Linux-only candidate checks.

## Install and run

Use a native arm64 terminal, Python and Rust, not Rosetta. One-time prerequisites:

- Python 3.10+ with venv/pip (for example `brew install python`, or the native
  installer from python.org). The installer creates the repository's `.venv`.
- Stable native Rust 1.88+ from https://rustup.rs. If already installed, use
  `rustup update stable`. `rustc -vV` must show `aarch64-apple-darwin`.
- Apple Command Line Tools: `xcode-select --install`; complete the dialog before
  continuing. A configured Xcode installation also works. Accept any required
  Xcode license and ensure `xcrun --find clang` succeeds. MSL is compiled by
  Metal at runtime; no prebuilt metallib or CUDA toolkit is needed.
- Network access for the first Python and Cargo dependency installation.

For boot services, clone outside protected Documents/Desktop/Downloads. The
validated layout is `~/.local/share/meshcore/app`, with data in
`~/.local/state/meshcore`. Then use the same workflow as Linux:

```bash
git clone <repository-url> MeshCore-Vanity-Harvester
cd MeshCore-Vanity-Harvester
./install.sh
./run.sh
```

`./install.sh` builds the tracked sources with `--features metal --locked` for
`aarch64-apple-darwin`. It runs `scripts/verify_metal.py`: build-identity checking,
the upstream Ed25519 chain cross-check, then a bounded run through the actual
harvesting pipeline, including filter/counter/overflow verification. Failure
stops installation with an error. `--run` starts only after these checks pass.

macOS now supports hybrid Metal and generic CPU discovery, using Python's
`spawn` multiprocessing context and a deterministic imported catalog. CPU
settings are passed explicitly to each child, and CPU affinity is disabled on
macOS. `--cpu-workers N` bounds discovery; `--no-gpu` selects explicit CPU-only
operation. A missing/incompatible Metal backend is still an error when GPU
search is enabled. No cryptographic or scoring policy changed.

The normal options remain available: `--max-runtime`, `--data-dir`, `--node-id`,
`--top`, `--merge`, `--harvest-min-bits`, and `--prefix-campaigns`. The last option
uses the existing exact-prefix scheduler on Metal; default harvesting checks
patterns from character zero through the entire public key. Rankings and
private state formats are unchanged. CUDA device/environment settings are not
passed to Metal. Keep every host's state separate; no synchronization is added,
and existing offline import behavior is unchanged.

## Bounded hardware acceptance (separate checkout and state)

Do not update a checkout used by a running harvester. Clone a separate checkout,
check out the reviewed revision, and use only temporary state:

```bash
./install.sh
.venv/bin/python scripts/verify_metal.py
.venv/bin/python scripts/benchmark_harvest.py --seconds 30 --bits 28
trial="$(mktemp -d -t meshcore-metal-acceptance)"
chmod 700 "$trial"
./run.sh --search-now --data-dir "$trial" --node-id metal-acceptance --max-runtime 10
./run.sh --search-now --data-dir "$trial" --node-id metal-acceptance --max-runtime 10
./run.sh --data-dir "$trial" --top 10
```

Also test SIGINT and SIGTERM against **only the newly started test process**,
then resume its temporary state. Verify saved pairs independently using
`public_key_from_meshcore_private` in `meshcore_vanity.keys` (do not print private
material). If a short production-threshold run finds no keys, use another
short run with `--harvest-min-bits 20` to exercise result verification and
persistence; do not use that run for the production throughput comparison.
Inspect the board/history and native attempt totals before and after restart.
Do not modify a running harvester, existing private state or another host.

The benchmark emits JSON statistics only. Divide the final `attempts` by
`elapsed_secs` for measured candidates/second. Compare with Kraken's observed
approximately **377 million GPU candidates/second**, but record its workload
if known: exact prefixes vs policy-v2 filtering, cutoff, batch geometry,
verification cost and benchmark duration can differ. The Metal benchmark uses
16,384 independent chains, up to 256 candidates per chain, a 28-bit default
screening floor, CPU verification of returned pairs and overflow replay.
Initialization/self-test is outside its timer; replay work is reported
separately. Do not present an unmatched workload as a hardware-only comparison.

Record device/OS/toolchain, verification results, command lines and measured
rates here after acceptance. Fix any Mac defects, rerun the checks, then commit
and push to the feature branch; retain the exact revision with the evidence.

## Source and maintenance

The Metal arithmetic is restored byte-for-byte from upstream mc-keygen commit
`62ed67f94b061cf2eddca1403ef1004f3a2a148c`, the same revision this repository
originally absorbed. `src/metal_gpu.rs` restores that backend with command-error
checks, autorelease pools and shared compilation of the harvest entry point.
`src/metal_harvest.rs` and `metal/harvest_kernel.metal` adapt the existing CUDA
harvesting protocol. The policy filter is shared, with MSL address-space
qualifiers; the original CUDA arithmetic is untouched. All source and locked
dependencies are tracked. There are no install-time source downloads/patches.

## Local validation record (ai-vm, 2026-09-28)

- Python unit/integration suite, including platform modes, zero Mac CPU worker
  startup, fatal backend errors, installer success/failure paths with stubbed
  Mac tools, and sequential execution of the Metal kernel as C++.
- Rust 1.88: CPU and CUDA test suites, and a locked CUDA release build.
- `cargo check --target aarch64-apple-darwin --features metal --locked` using
  isolated Clang/Rust cross tools: Rust types and target C filter compiled;
  **no macOS executable linked, no Apple MSL compilation, no GPU run**.
- Python self-test, calibration guard, Python syntax compilation, `bash -n`,
  ShellCheck, diff whitespace checks, and upstream Metal source comparison.

The original CUDA arithmetic remained unchanged. Calibration's unmeasured
pattern families remain unvalidated as before. M5 installation, shader
compilation, hardware correctness, shutdown/resume and throughput acceptance
were still pending at that historical checkpoint. Kraken/GX10 workloads
were not contacted during that September validation. October acceptance is
recorded separately above.
