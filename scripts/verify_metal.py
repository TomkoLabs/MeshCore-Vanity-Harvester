#!/usr/bin/env python3
"""Verify Metal build identity, Ed25519 chains and the actual harvest pipeline.

Uses temporary public screening policy only; benchmark mode emits no identities.
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from meshcore_vanity.config import GpuConfig
from meshcore_vanity.engine_gpu import detect_capabilities, find_binary, subprocess_environment
from meshcore_vanity.harvest import build_policy
from meshcore_vanity.platforms import metal_host


def verify_events(events, duty):
    """Accept public GPU telemetry, but never identity output from a benchmark."""
    if (not events or any(not isinstance(e, dict) for e in events) or events[0] != dict(type='gpu_ready', duty_percent=duty)
            or events[-1].get('type') != 'done'
            or type(events[-1].get('attempts')) is not int or events[-1]['attempts'] <= 0
            or any(e.get('type') not in ('stats','pacing','done') for e in events[1:])
            or any('private_key' in e or 'public_key' in e for e in events)
            or any(e.get('type') == 'pacing' for e in events) != (duty != 100)):
        raise ValueError('Metal harvest verification returned invalid duty/statistics')


def main():
    if not metal_host():
        print("Metal verification requires native Apple Silicon macOS.", file=sys.stderr)
        return 1
    config = GpuConfig()
    binary = find_binary(config, allow_build=False)
    capabilities = detect_capabilities(binary) if binary else {}
    if not all(capabilities.get(key) for key in ("metal", "gpu", "verify", "harvest", "gpu_duty")):
        print("Build the Metal backend with ./install.sh first.", file=sys.stderr)
        return 1
    environment = subprocess_environment(config)
    try:
        with tempfile.TemporaryDirectory(prefix="meshcore-metal-verify-") as directory:
            policy = Path(directory) / "policy.json"
            policy.write_text(json.dumps(build_policy(28_000_000)), encoding="ascii")
            commands = [(None, ["A", "--gpu-only", "--verify"])]
            commands += [(duty, ["harvest", "--gpu-only", "--policy", str(policy),
                                  "--seconds", "0.1", "--benchmark", "--gpu-duty", str(duty)])
                         for duty in (100, 70)]
            for duty, args in commands:
                result = subprocess.run([str(binary), *args], env=environment,
                                        capture_output=True, text=True, timeout=180, check=True)
                if duty is not None:
                    verify_events([json.loads(line) for line in result.stdout.splitlines()], duty)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        # Both commands are verification/benchmark only, never private-key output.
        print(f"Metal verification failed: {error}", file=sys.stderr)
        detail = getattr(error, "stderr", None)
        if detail:
            print(detail, file=sys.stderr)
        print("Check Apple developer tools and macOS GPU diagnostics, then rerun ./install.sh.", file=sys.stderr)
        return 1
    print("Metal verification passed: build identity, Ed25519 chains, harvest filter, counters, overflow replay and 100%/70% duty.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
