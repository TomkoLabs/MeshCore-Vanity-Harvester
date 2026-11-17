# MeshCore Vanity Harvester

Find, rank and safely store memorable MeshCore identities - keys whose public
key reads as something rather than nothing: `C0FFEEC0FFEE…`, `111111111111…`,
`514514514…`, `DEADBEEF…`.

Find memorable MeshCore identities with CPU discovery and CUDA or Apple Metal
acceleration. Accepted GPU keypairs are independently verified on the CPU.
Private keys stay in your configured data directory, separate from application upgrades.

Supports Linux CPU/NVIDIA and native Apple Silicon macOS. Requires Python 3.10+.
GPU builds need Rust 1.88+, NVIDIA drivers/toolkit for CUDA, or Apple Command Line
Tools and native arm64 Python/Rust for Metal.

## Install and run

For a **new installation**, unpack/clone reviewed source into its permanent build
folder outside protected macOS Documents/Desktop/Downloads, then:

```bash
bash install.sh --yes
.venv/bin/meshcore prepare-service
# Review the config and prepared service; run the printed sudo installer.
export PATH="$HOME/.local/bin:$PATH"
meshcore locate
meshcore status
```

Preparation creates `~/.local/share/meshcore/current` as the stable application
link. Builds stay in place; virtual environments are never moved. Default state
is `~/.local/state/meshcore`; existing configured paths take precedence.
Configure workload monitoring before enabling unattended search. For an existing
installation, use the [pinned upgrade procedure](docs/idle-services.md#pinned-upgrades),
which preserves live state and intent. Use `PYTHON=/path/to/python3 bash install.sh`
to select Python, or `bash install.sh --cpu-only` for CPU discovery.

## Everyday commands

```bash
meshcore --help
meshcore top          # best 20 saved public entries; works with controller stopped
meshcore top 5
meshcore locate       # installed revision and paths, never secret contents
cd "$(meshcore locate data)"
meshcore status       # JSON: controller, search intent, boot startup and blockers
meshcore stop         # pause searching persistently; controller stays running
meshcore start        # enable idle-only search with a fresh countdown
meshcore service stop    # stop controller; preserve search and boot intent
meshcore service start   # start controller; preserve search and boot intent
meshcore service disable # stop controller and disable boot startup
meshcore service enable  # enable boot startup and start controller
meshcore logs -f       # Ctrl+C closes only the log follower
```

**Waiting is normal:** workers start after 1,800 uninterrupted idle seconds.
The selected desktop/GPU policy, configured inference, sustained CPU load and
resource pressure determine eligibility and reset the timer. Required monitor failures block searching. A manual
pause survives service restarts; `service enable` does not undo it. While paused,
expensive host/HTTP monitoring sleeps; resume requires fresh checks and the full
delay. Service changes may request sudo; `top`, `locate`, `status` and search
intent commands run as the application owner.

## GPU activity mode

`meshcore set workstation` enables locked-desktop sharing on Linux with NVIDIA
and logind. Apply it with `meshcore restart`; `meshcore status` distinguishes saved
and effective modes. Every local graphical session must be positively locked.
After 30 uninterrupted eligible minutes, workers start even if other applications
retain CUDA contexts or GPU utilization stays high. Those readings are diagnostics
only, including while searching. Unlocking yields immediately and resets the timer.

**While locked, unmonitored GPU workloads can share the card with MeshCore.** Use
`meshcore set strict` (then restart), or `meshcore stop`, when a workload needs
exclusive access. Strict remains the default and preserves its existing GPU and
desktop rules. Metal/CPU behavior is unchanged. Unsupported workstation
configurations are rejected.

Configured inference/admission, insufficient RAM/VRAM, sustained CPU load and
required monitor failures still block/yield and require a fresh full cooldown.
Request-level inference protection exists only when the host's monitoring is
configured. Setting a mode never starts the controller or enables a paused search.
Use `meshcore help` for the complete command list.

## GPU duty cycle

```bash
meshcore setduty 70    # pace GPU search at approximately 70% of elapsed search time
meshcore setduty 100   # restore full speed (also the default when unset)
meshcore status       # gpu_duty: saved_percent, active_percent and pending_apply
```

The saved value applies automatically at the **next GPU worker start**, including
with the same controller still running. Setting it never starts/restarts a worker,
unpauses search or resets the idle countdown. Status reports no active GPU worker
when none is running; a different saved value remains pending until the next start.

CUDA and Metal finish each existing batch, account for its results, then wait in
proportion to its duration. Stops and inference handoffs interrupt the wait. CPU
search is unchanged. Duty controls **time spent searching**, not GPU utilization,
wattage, temperature or a guaranteed keys/sec ratio: each batch can still run at
full speed. Strict/workstation protection and the full idle delay still apply.
Older binaries and legacy GPU prefix campaigns reject reduced duty; rebuild the
native harvester with this release. No device-wide settings are changed.

## Maintenance

`meshcore restart` restarts the controller while preserving search intent.
`meshcore locate app`, `config`, `control`, and `key-file` print individual paths.
Linux recovery: `sudo systemctl status meshcore-vanity-harvester` and
`sudo journalctl -u meshcore-vanity-harvester -n 80`. macOS recovery:
`sudo launchctl print system/org.meshcore.vanity-harvester`; existing installations
may retain a different label, shown in `meshcore status`. See the
[service guide](docs/idle-services.md) before replacing a service or rolling back.

- [Search, scoring, results and offline merging](docs/search-and-storage.md)
- [Apple Silicon setup](docs/apple-silicon.md)
- [Native backend](mc-keygen/README.md) and [attribution](THIRD_PARTY.md)
- [Public export and clean builds](docs/public-source.md)

Tests: `.venv/bin/python -m unittest discover -s tests -v`.
Git commits or verified export `SOURCE_REVISION` identify the installed source;
data-format versions are separate. Never share private state or host config.
