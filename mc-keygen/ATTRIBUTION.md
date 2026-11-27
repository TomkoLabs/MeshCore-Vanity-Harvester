# Where this came from

`mc-keygen` originated as
[samschlegel/mc-keygen](https://github.com/samschlegel/mc-keygen), upstream
commit `62ed67f`, dual-licensed MIT or Apache-2.0. `LICENSE-MIT` and
`LICENSE-APACHE` are the original files, retained unmodified, and
`cuda/THIRD-PARTY-NOTICES` records the kernel's own third-party attributions.

It was a vendored subtree of that repository. It is now maintained here, so
that it can be reduced to what this project actually needs and improved
alongside it. Upstream remains the reference for anything not kept below, and
is the reference for the restored Metal backend, interactive progress display
and original benchmarking harness.

## What was kept, unchanged in substance

- `cuda/vanity_kernel.cu` — the Ed25519 field arithmetic that makes GPU search
  worthwhile. It generates successive candidates by repeated point addition
  rather than a full scalar multiplication per key, which is where the
  hundreds-of-millions-per-second figure comes from. This file is upstream's
  work and the reason absorbing rather than rewriting was the right call.
- `src/search.rs` — CPU worker pool, prefix matching, GPU dispatch loop.
- `src/gpu.rs` — CUDA device setup and kernel driving.
- `src/keygen.rs`, `src/types.rs` — key derivation and the result types.

## What was removed, and why

| Removed | Reason |
|---|---|
| `build.rs` and the `vergen-gix` build dependency | Stamped a Git version string nothing ever read, and pulled roughly 94 crates — the entire gitoxide stack — into every build. |
| `src/bench.rs`, `benches/`, the `bench` subcommand, `criterion`, `chrono` | A benchmarking harness for tuning the kernel. Useful upstream; dead weight here. |
| The `ratatui` progress display, `crossterm`, `sysinfo` | An interactive terminal UI. This binary is driven by the harvester and never seen by a person, so progress is now a plain line on stderr. About 17 crates. |
| The Metal backend and `metal/` kernels (initially removed) | Restored for the Apple Silicon candidate below. |

Together that removed about 111 of 348 crates from the dependency graph.

## What was added

- Prefix-pattern CPU/CUDA harvesting in `src/harvest.rs`, `src/gpu_harvest.rs`,
  `cuda/harvest_filter.h` and `cuda/harvest_kernel.cu`. The new kernel reuses the
  existing field arithmetic and Montgomery inversion code; the original
  `vanity_kernel.cu` is unchanged. Independent random thread starts and one
  retained result per chain prevent related private-key outputs.
- A small replacement `build.rs` compiles the shared C screening filter for
  native CPU use with the `cc` build dependency. CUDA compiles the identical
  header with NVRTC. Runtime compilation targets the detected GPU architecture.
- A JSON Lines protocol with actual tested-key counts, bounded overflow replay,
  graceful stdin shutdown, and a statistics-only benchmark mode. Device/host
  harvesting verification runs automatically before a GPU search.

- A plain-text progress line on stderr, so the tool is still usable by hand
  without a terminal UI.
- `verify-pairs`, a batch verification mode. The harvester re-derives every
  saved key on startup to make sure nothing was tampered with, and keys found
  on the GPU carry no seed to re-derive from, so it must do the elliptic curve
  arithmetic itself — about 95 ms per key in Python. This mode does the same
  work in Rust in microseconds.
- One error path. Upstream called `std::process::exit` from several places;
  everything now returns a `Result` to a single exit point.

## Keeping in step with upstream

Upstream fixes can still be taken by hand. Compare against
`https://github.com/samschlegel/mc-keygen` and apply what is relevant to the
files listed as kept — `cuda/vanity_kernel.cu` above all.

## 2026-09-28: Apple Silicon candidate (hardware acceptance pending)

Restored `metal/vanity_kernel.metal` unchanged from upstream commit
`62ed67f94b061cf2eddca1403ef1004f3a2a148c`. Its existing third-party notices still
apply (`cuda/THIRD-PARTY-NOTICES`). Restored `src/metal_gpu.rs` from that revision,
adding command-completion checks, autorelease pools, shared harvest compilation
and removing scalar diagnostics. Added `src/metal_harvest.rs` and
`metal/harvest_kernel.metal` by adapting this project's CUDA harvesting path:
independent random starts, one result per chain, exact counts, overflow replay,
mandatory device/host checks and the same JSON Lines protocol. The shared
screening header adds Metal address spaces without changing the CUDA policy.

Optional Apple-only metal/objc dependencies are in Cargo.toml/Cargo.lock.
`backend-info` identifies the compiled backend. Native Metal search is GPU-only;
Linux defaults are unchanged. See `../docs/apple-silicon.md` for acceptance.

## 2026-11-16: GPU duty pacing

Added a shared CUDA/Metal completed-batch loop and interruptible proportional
wait in `src/duty.rs`. Batch kernels, chain generation and overflow replay are
unchanged. The supervisor protocol acknowledges GPU duty and reports completed
counters before pacing; stdin-stop wakes the worker. CPU search is unchanged.

## 2026-11-25: Bounded pacing wait credit

The shared batch loop now measures actual interruptible wait time and credits
late wakeups against subsequent pause budgets. A wall-time cap and a duty-scaled
cap bound the credit. Progress events expose completed wait durations for
diagnostics. CUDA and Metal kernels retain the existing code.
