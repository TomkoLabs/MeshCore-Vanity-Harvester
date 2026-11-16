# Apple Silicon Metal support

The tracked Metal backend supports native Apple Silicon builds, hybrid discovery
and idle service operation. See [service operations and limits](idle-services.md).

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

For boot services, build in a permanent release directory outside protected
Documents/Desktop/Downloads, with data in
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
`elapsed_secs` for measured candidates/second. Compare only matched workloads: exact
prefixes versus policy-v2 filtering, cutoff, batch geometry, verification cost
and duration can differ. The Metal benchmark uses
16,384 independent chains, up to 256 candidates per chain, a 28-bit default
screening floor, CPU verification of returned pairs and overflow replay.
Initialization/self-test is outside its timer; replay work is reported
separately. Do not present an unmatched workload as a hardware-only comparison.

Record device/OS/toolchain, verification results, command lines and measured
rates in private deployment records after acceptance. Retain the exact source
revision with the evidence; do not commit host records or runtime state.

## Source and maintenance

The Metal arithmetic is restored byte-for-byte from upstream mc-keygen commit
`62ed67f94b061cf2eddca1403ef1004f3a2a148c`, the same revision this repository
originally absorbed. `src/metal_gpu.rs` restores that backend with command-error
checks, autorelease pools and shared compilation of the harvest entry point.
`src/metal_harvest.rs` and `metal/harvest_kernel.metal` adapt the existing CUDA
harvesting protocol. The policy filter is shared, with MSL address-space
qualifiers; the original CUDA arithmetic is untouched. All source and locked
dependencies are tracked. There are no install-time source downloads/patches.

Hardware acceptance must be run on the destination Mac. Compilation and host
simulation alone do not establish device correctness, yielding or throughput.
