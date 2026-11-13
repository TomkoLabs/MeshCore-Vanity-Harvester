# mc-keygen native backend

Ed25519 search engine for CPU, NVIDIA CUDA and Apple Metal. Includes prefix-pattern
harvesting, JSON progress, bounded shutdown and CPU verification of GPU keypairs.

Build with Rust 1.88+ from this directory:

```bash
cargo build --release --locked                  # CPU
cargo build --release --locked --features cuda  # NVIDIA
cargo build --release --locked --features metal # native Apple Silicon
cargo test --locked --features cuda             # choose your backend feature
```

Prefer the root `install.sh`, which selects and verifies the appropriate backend.
`Cargo.lock` pins native dependencies. Use the root `scripts/benchmark_harvest.py`
for measured candidate throughput; time to a first random match is not a ranking.

[CLI reference](docs/backend-reference.md) · [Provenance and patches](ATTRIBUTION.md) ·
[MIT](LICENSE-MIT) · [Apache](LICENSE-APACHE) · [Kernel notices](cuda/THIRD-PARTY-NOTICES).
