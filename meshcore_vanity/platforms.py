"""Platform policy shared by entry points, backend setup and benchmarks."""
import platform


def metal_host() -> bool:
    return platform.system() == "Darwin" and platform.machine() == "arm64"


def backend_platform() -> str:
    if platform.system() == "Darwin":
        if not metal_host():
            raise ValueError("macOS requires native Apple Silicon Python (arm64); Intel/Rosetta is unsupported")
        return "metal"
    return "cuda"
