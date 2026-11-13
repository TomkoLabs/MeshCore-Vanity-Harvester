# Idle operation and native services

`meshcore top [N]` (default 20), `locate [app|config|data|control|key-file]`,
`start`, `stop`, `restart`, `status`, `service` and `logs -f` are shared Linux/macOS
commands. Top delegates the existing read-only leaderboard viewer and never
starts workers or prints private keys. Locate prints only paths/revision. Install the project, configure the host, run `.venv/bin/meshcore
prepare-service`, inspect `.service-install/`, then run its printed `sudo`
installer. The Linux systemd system unit and macOS system LaunchDaemon run as
the account that prepared them, at boot without SSH or GUI login. Never prepare
as root. Existing service names must be checked before installation.

`start` persists enabled intent and starts a fresh idle countdown. `stop`
persists disabled intent and terminates workers, leaving the controller up.
`restart` preserves intent and asks the native manager to restart the controller.
`service start/stop` changes controller availability without changing search or
boot intent. `service enable/disable` starts/enables or stops/disables boot startup,
without changing search intent. Native system-manager operations alone elevate.
Linux uses the configured `systemd_unit` (default `meshcore-vanity-harvester`) and
`service_scope` (`system` default, or existing `user` service). macOS uses the
configured `launchd_label` and system domain (or GUI domain for existing user agents).
Preparation creates system services; it does not replace an existing user service.
`status` reads observations without starting anything. Closing a log follower
or SSH connection has no effect on the service. If the service is not installed
or stopped at the manager, start/restart reports that separately from saved
intent. Starting a stopped system service may require administrator access.

Plain `./run.sh` and `meshcore foreground` also obey idle policy. For bounded
manual tests only, `./run.sh --search-now --max-runtime 10 --cpu-workers 1
--data-dir /private/temporary-directory` explicitly bypasses it. Never put
`--search-now` in a service. Native benchmark scripts are also explicit tests.

## Configuration

The installed wrapper pins the configuration selected at preparation (default
`~/.config/meshcore/config.json`); `MESHCORE_CONFIG`
or `--config` selects another file. Host configuration is not committed. Example:

```json
{
  "data_dir": "/absolute/host-local/data",
  "control_dir": "/absolute/host-local/data/control",
  "idle_seconds": 1800,
  "worker_args": ["--cpu-workers", "2"],
  "resources": {
    "gpu": "metal",
    "desktop": "macos",
    "min_memory_gib": 16,
    "cpu_busy_cores": 4.0,
    "cpu_busy_seconds": 10,
    "cached_gpu_activity_files": ["/absolute/host-local/data/control/inference.json"]
  },
  "sources": [
    {"name": "admission", "kind": "activity", "path": "/absolute/host-local/data/control/inference.json"},
    {"name": "scheduler", "kind": "omlx", "version": "0.7.0",
     "url": "http://127.0.0.1:8000/api/status", "key_file": "/Users/owner/.omlx/main-api-key"}
  ]
}
```

GPU monitors: `metal`, `cuda`, or explicitly `none`. Desktop monitors: `macos`
(IOHID idle), `logind` (Linux graphical-session idle hints), or explicitly
`unused` on headless hosts. A missing/invalid configured monitor fails closed.
An empty `sources` list deliberately disables inference integration; it is not
appropriate for a host serving inference. Status reports that distinction.
Linux CUDA additionally supports `min_vram_mib` (512 default). GB10's N/A VRAM
uses available unified RAM. Explicit `cached_gpu_process_patterns` may exempt
monitored LLM residency from the CUDA-context blocker or Metal housekeeping
counters; never exempt unmonitored inference. On M5, `cached_gpu_activity_files` identifies the exact server PID from a fresh
hook heartbeat because IORegistry calls it generic Python. Cached oMLX performs
small GPU housekeeping jobs; its admission and scheduler sources still block
on real work and fail closed when unavailable. Never use a generic Python
process-name exemption.
Other compute contexts block. macOS uses accumulated per-process GPU time and
excludes MeshCore descendants and configurable normal desktop clients. Memory pressure always blocks;
MeshCore never unloads a model. CPU usage is measured from external process-time
deltas, excluding owned worker processes, rather than total system load. CPU
activity must exceed `cpu_busy_cores` continuously for `cpu_busy_seconds`
(default 4 cores / 10 seconds). A dip clears the sustained timer. Inference,
GPU, memory pressure and failed-monitor responses remain immediate.
`last_idle_reset_reason/at` and `last_yield_reason/at` retain the latest cause
and Unix timestamp. Existing macOS installations can retain their service identity
with `launchd_label`; new installations default to `org.meshcore.vanity-harvester`.

## Inference hooks and monitoring

Adapters support admission activity files, HTTP health checks and the documented
oMLX status schema. Local entry-point integration covers routed and direct API
requests independently on each host. Health/status reads do not count as requests
and never load models. Exact deployed sources and acceptance belong in private
operations records.

`prepare_inference_hook.py` prepares a small checksum-guarded patch to the
existing GX10 gateway or oMLX ASGI app. It does not activate it. The standalone
hook records only an epoch, sequence, active count and heartbeat in a private
file. No prompt, response, credential or private key is recorded. It wraps the
whole streamed request, including failures, overlapping/queued work and
cancellation; GX10's existing relay drains disconnects. oMLX POST `/v1/` and
`/api/` operations include token counting and model preparation, which can load
a model. GET status/health calls remain excluded. oMLX's read-only
`/api/status` additionally tracks loading and scheduler collectors/waiting work
that may outlive the client. Counter changes capture short completions between
polls. Read-only heartbeat/status failures keep MeshCore paused.

Before dispatch the hook waits up to two seconds for a fresh acknowledgement
that owned workers have released resources. If the controller is missing/stale,
inference proceeds immediately; it never has an unbounded MeshCore dependency.
While searching/waiting the controller samples independent sources on daemon
threads, so a slow HTTP call cannot block its yield loop. After a manual pause
and worker release it stops host/HTTP samplers, retaining only local activity-file
acknowledgements and a twice-per-second heartbeat. Resume recreates the monitors
and requires fresh samples plus the normal idle delay. Intent, idle transitions and worker ownership
are handled separately. Clock discontinuities, suspension, controller stalls,
startup and restart all require a fresh uninterrupted delay. Timer regressions
use controlled clocks; those are not real-time 30-minute observations.

## Checkpoints, ownership and troubleshooting

The controller holds the existing exclusive data-directory lock, including while
waiting/disabled, and lends the same descriptor to its worker supervisor.
Foreground search or import cannot compete for that data. Stop the native
controller before offline merging. Preserve independent data per host.

Workers run in a private session/group at low CPU/I/O priority. Yield first asks
the existing supervisor to drain native results and checkpoint. After two
seconds, SIGTERM escalates only to that owned group; after five, SIGKILL bounds
failure. A forced kill can lose uncheckpointed work; status/logs report escalation.
GPU pauses terminate native processes, never SIGSTOP. Native stdin EOF and
parent-liveness checks stop orphan work when the controller/supervisor dies.

`status` remains JSON with its existing fields. Additional `controller_state`,
`search_state`, `boot_startup`, `service` and `installation` fields distinguish
controller availability, persistent pause and boot policy. `installation.revision`
is the exact source commit; archive builds read strict `SOURCE_REVISION` metadata
whose provenance must be checked against the supplied archive checksum. It also
reports revision, intent, state, blockers, monitor health, idle time,
selected backend, worker PIDs, checkpoint time and last yield latency. Search
logs report actual backend/device and measured throughput. `monitor-unavailable`
means check the named endpoint/file, auth path and installed source version;
never disable a failed required monitor to resume. `error` after worker failure
requires diagnosis, then explicit `start` to retry with a fresh delay.

Before updating, stop search, verify checkpoint and copy the private data with
mode 0700 directories/0600 files; inspect process ownership. Keep the old
checkout, backend, service definition and hook originals. Restore those paths
and service files for rollback during an idle window, retaining the latest
compatible data. Do not overwrite the only current checkpoint with a backup.
Deployment-specific results and exact paths belong in the dated validation
record; preparation alone does not establish successful boot installation.

## Pinned upgrades

Keep `~/.local/share/meshcore/current` as a symlink to a built, pinned internal
release directory. Never move a built venv or unpack over a running release.
The owner-run `python -m meshcore_vanity.deployment upgrade --help` helper promotes
an already built release. Invoke it with that release's `.venv/bin/python`; supply
`--revision`, `--backend`, `--config`, `--expect-app`, `--expect-data` and `--data-dir`.
`--check-controls` exercises actual pause/service/boot controls and restores intent.
It refuses unexpected service paths, populated migration destinations, drop-ins
requiring review and cross-filesystem moves. It does not fetch a moving branch.

Stage with `bash install.sh --yes`, require native `backend-info` to match, and
run the tests before promotion. The helper validates the old system service,
stops it, verifies a full state/config/launcher/service backup, moves live data
once if necessary, atomically promotes the link, and restores saved search,
running and boot policy. A compatibility data symlink retains existing admission
hook paths. No private keys are imported from an older backup. Service files and
launcher use the stable link, while the editable install and interpreter retain
their real build paths. Saved data and control state stay outside releases.

Recovery records live under `~/.local/state/meshcore-upgrades/`. The helper prints
an exact `deployment rollback --backup ...` command. Rollback stops the new
controller, snapshots post-upgrade results, restores the old code/link/config/
launcher/service and intent, and keeps compatible live results. It does not
overwrite current boards with the pre-upgrade snapshot. Keep both builds and the
recovery folder. Interrupted upgrades stop with recovery instructions; never start
a second writer. Host-specific batches and measured results belong in private
deployment documentation.
