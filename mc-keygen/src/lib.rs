//! MeshCore vanity Ed25519 key generator.
//!
//! Absorbed from https://github.com/samschlegel/mc-keygen (upstream commit
//! 62ed67f), dual-licensed MIT or Apache-2.0. See ATTRIBUTION.md.

// The `gpu` feature is an umbrella implied by a backend; never enable it alone.
#[cfg(all(feature = "gpu", not(any(feature = "cuda", feature = "metal"))))]
compile_error!("feature `gpu` requires a backend; enable `cuda` or `metal`");

pub mod keygen;
pub mod harvest;
#[cfg(any(feature = "gpu", test))]
pub mod duty;
pub mod search;
pub mod types;

#[cfg(feature = "cuda")]
pub mod gpu;

#[cfg(feature = "cuda")]
pub mod gpu_harvest;

#[cfg(all(feature = "metal", not(all(target_os = "macos", target_arch = "aarch64"))))]
compile_error!("Metal requires native Apple Silicon macOS (aarch64-apple-darwin)");
#[cfg(all(feature = "cuda", feature = "metal"))]
compile_error!("select one GPU backend: cuda or metal");

#[cfg(feature = "metal")]
pub mod metal_gpu;
#[cfg(feature = "metal")]
pub mod metal_harvest;
