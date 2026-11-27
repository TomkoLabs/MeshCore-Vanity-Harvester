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
In strict mode, for Linux graphical sessions, an explicit `LockedHint=yes` permits the normal
idle countdown even if the desktop keeps reporting `IdleHint=no`. An unlocked
session, or one without a lock hint, still requires `IdleHint=yes`. Lock/unlock
transitions reset the countdown; unlocking yields even when the idle timestamp
is unchanged. Every graphical session is checked, and all other resource and
inference guards still apply throughout the full 1,800-second production delay.
An empty `sources` list deliberately disables inference integration; it is not
appropriate for a host serving inference. Status reports that distinction.
Linux CUDA additionally supports `min_vram_mib` (512 default). GB10's N/A VRAM
uses available unified RAM. Explicit `cached_gpu_process_patterns` may exempt
monitored LLM residency from the CUDA-context blocker or Metal housekeeping
counters; never exempt unmonitored inference. On macOS, `cached_gpu_activity_files` identifies the exact server PID from a fresh
hook heartbeat because IORegistry calls it generic Python. Cached oMLX performs
small GPU housekeeping jobs; its admission and scheduler sources still block
on real work and fail closed when unavailable. Never use a generic Python
process-name exemption.
In strict mode, other compute contexts block. macOS uses accumulated per-process GPU time and
excludes MeshCore descendants and configurable normal desktop clients. Memory pressure always blocks;
MeshCore never unloads a model. CPU usage is measured from external process-time
deltas, excluding owned worker processes, rather than total system load. CPU
activity must exceed `cpu_busy_cores` continuously for `cpu_busy_seconds`
(default 4 cores / 10 seconds). A dip clears the sustained timer. Inference,
strict GPU guards, memory pressure and failed-monitor responses remain immediate.
`last_idle_reset_reason/at` and `last_yield_reason/at` retain the latest cause
and Unix timestamp. Existing macOS installations can retain their service identity
with `launchd_label`; new installations default to `org.meshcore.vanity-harvester`.

## Strict and workstation GPU activity policy

The optional host field `resources.gpu_activity_policy` accepts only `strict` or
`workstation`. Missing means `strict`, including new installations. No hostname,
application name or desktop environment selects the policy automatically.

```bash
meshcore set workstation
meshcore status
meshcore restart
meshcore set strict
meshcore restart
```

The setter atomically updates only the policy in the selected host configuration,
preserving unrelated values and file permissions. Repeating the same set does not
rewrite the file. It does not change search intent or controller availability.
Configuration is loaded at controller startup: there is no live reload. Use
`meshcore restart` to apply a saved change; restarting a stopped controller starts
it, while a manually paused search stays paused. `meshcore status` reports
`gpu_activity.saved_mode`, `effective_mode` and `pending_apply`; effective mode is
null when the controller is stopped. Workstation is supported only on Linux with
`resources.gpu=cuda` and `resources.desktop=logind`; loading or saving an unsupported
workstation configuration fails with a clear explanation. Metal and CPU-only
behavior is unchanged.

Strict preserves all existing rules: external CUDA contexts block unless covered
by the existing explicit monitored-runtime exemption; aggregate NVIDIA utilization
**above 15%** blocks before owned workers start. Its graphical idle-hint eligibility,
full cooldown and running-worker GPU handling remain unchanged.

Workstation requires at least one local graphical session, and **every relevant
local X11/Wayland session must report `LockedHint=yes` and `Remote=no`**. An idle or
blanked screen with no confirmed lock does not qualify. Missing/unknown lock or
locality information prevents startup; an additional unlocked local session blocks
it. Explicit remote sessions do not qualify as local locks. Lock transitions still
reset the timer, so unlock yields even with an unchanged idle timestamp. Existing
logind sampling is reused; there is no separate mouse monitor. Fresh lock and
required-monitor observations are checked throughout waiting/searching and before
launch. No lock starts a search immediately: all other hard blockers must clear,
then the existing full 1,800-second countdown must complete.

In workstation mode, **external CUDA contexts and aggregate GPU utilization are
diagnostics only before and after startup**. They never hold startup, reset the
timer or yield a worker on their own. The previous workstation five-second
utilization grace/startup hold is removed. No hostname or application allowlist
is involved. The existing GPU queries still run: their failures fail closed, and
available RAM/VRAM guards remain enforced. An unavailable utilization counter from
a successful resource query is reported as null, not treated as GPU activity.

**While locked, unmonitored GPU workloads can share the card with MeshCore.** Use
strict mode or `meshcore stop` when another workload needs exclusive access.
Request-level inference protection is present only when activity/admission/scheduler
sources are configured; workstation mode does not create that monitoring. Configured
priority sources still win even when the same runtime's CUDA context is informational.
Unlock, configured inference, memory/VRAM shortage, the existing sustained CPU guard,
manual stop and required-monitor failures remain independent blockers. After a real
blocker clears, a fresh full cooldown is required.

Status separates actual blockers (`reasons`, existing reset/yield fields) from
GPU diagnostics. `gpu_activity.utilization_role` and `external_cuda_role` identify
the policy; `external_cuda_processes` lists external PIDs/names and whether each
context blocks. Workstation threshold/grace are null, `pending` is false and
`startup_hold_reasons` is empty. `desktop_lock` reports confirmed eligibility,
observed time and session lock/locality details. Strict still retains its last
measured utilization trip in `gpu_activity.last_trigger` for the controller lifetime,
including while paused. Inspect saved blocker and monitor evidence if a countdown
does not complete; a visible GPU context alone is not a workstation blocker.

`meshcore help` and `meshcore --help` print the same complete screen without
reading the host config or requiring a running controller. `stop` pauses search;
`service stop` stops the controller while retaining search and boot settings;
`service disable` stops it and disables boot startup while retaining search intent.

## Inference hooks and monitoring

Adapters support admission activity files, HTTP health checks and the documented
oMLX status schema. Local entry-point integration covers routed and direct API
requests independently on each host. Health/status reads do not count as requests
and never load models. Exact deployed sources and acceptance belong in private
operations records.

`prepare_inference_hook.py` prepares a small checksum-guarded patch to the
existing inference gateway or oMLX ASGI app. It does not activate it. The standalone
hook records only an epoch, sequence, active count and heartbeat in a private
file. No prompt, response, credential or private key is recorded. It wraps the
whole streamed request, including failures, overlapping/queued work and
cancellation; the supported inference relay drains disconnects. oMLX POST `/v1/` and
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

## Private leaderboard transfer

`meshcore exportprivate` reads one consistent saved private checkpoint without
changing the source or stopping its search. `meshcore importprivate` validates a
complete stream before touching destination control. Use the normal pipeline:

```bash
ssh source-host 'meshcore exportprivate' | ssh destination-host 'meshcore importprivate'
```

The receiving command automatically requests an owner-level temporary hold,
without sudo or terminal authentication. The controller checkpoints/drains its
owned workers, releases the existing data lock and stays running. Import acquires
that lock before reading the latest destination state. After release, the
controller reacquires it; every new worker loads the merged checkpoint instead
of retaining pre-import boards. Fresh monitors and the full production cooldown
apply. Saved search intent, duty and boot settings are never rewritten: paused
search remains paused, stopped service remains stopped, and a concurrent manual
start/stop is honored.

`status.import_handoff` shows the controller's lock ownership and handoff phase.
Importers serialize with a separate process-lifetime lock. Requests expire after
120 seconds and are ignored immediately when their process/lease disappears;
the controller still cannot resume until the actual data lock is free. Ordinary
failure/interruption removes the hold and waits for confirmed restoration.
Malformed/truncated input requests no hold. No private data enters these control
files or diagnostics. Neither a mouse monitor nor a background sync service is
involved.

If an unrelated writer owns the lock, inspect it and retry the complete pipeline
after it finishes. Do not kill it or remove lock files. Older controllers must be
upgraded before they support the automatic handoff. `meshcore stop` still pauses
search persistently and normally retains the controller lock; it is not an import
prerequisite. If a merge commits but restoration cannot be confirmed, that result
is reported separately: inspect `meshcore status`, then run `meshcore restart` if
a restart is needed. This preserves saved search intent; starting an intentionally
stopped system service may require administrator authentication. The import itself
never calls the service manager or prompts for credentials.

See [private-key pipes](search-and-storage.md#private-key-pipes) for the versioned
format, all-board deduplication, manual paste with echo suppressed, current-rule
reranking and recovery details. If SSH cannot find the CLI, use
`$HOME/.local/bin/meshcore` inside each quoted remote command. Neither command
exposes keys in diagnostics.

## GPU duty cycle

`meshcore setduty 70` atomically saves the one per-machine `gpu_duty_percent`
setting in the active host JSON (whole numbers 1–100; missing means 100).
`meshcore setduty 100` restores full speed. Invalid values leave the file intact;
unrelated fields and file permissions are preserved. The setter does not alter
controller/search/boot intent or the idle timer. No restart is needed to queue a
change: the existing controller reads **only this setting** at its next worker
launch. A running GPU worker keeps its acknowledged percentage until it exits. The
setting is also reread when the native campaign rolls over, without reloading
other settings or restarting the Python supervisor.

`meshcore status` adds `gpu_duty.saved_percent`, `active_percent` (null without a
fresh active GPU worker), `pending_apply`, `worker_state`, and `applies`.
`worker.gpu_duty_percent` is the native worker's acknowledgement, not an assumption
based on the saved file. Pending means the saved value awaits a GPU worker start;
a paused search remains paused. CPU-only operation keeps the saved setting for
future GPU use and does not pace CPU workers.

CUDA/Metal policy-v2 harvesters measure a completed batch using a monotonic clock
and budget `batch_seconds * (100 / duty - 1)` seconds after accounting for matches
and attempts. A 350 ms batch at 70% budgets 150 ms. Actual time spent in the
interruptible wait is measured separately from progress output. Late wakeups pay
for subsequent pause budgets once, with credit capped at the smaller of 150 ms or
the pause budget for two seconds of work at the selected duty. At 90% the cap can
absorb a 100 ms late wakeup without allowing a long stall to fund a prolonged
burst. Pacing events include cumulative requested and actual time for completed
waits. The existing stdin-stop protocol and campaign deadline bound each wait.
At 100%, no pacing wait is inserted. Pacing retains GPU ownership and leaves
cooldown, checkpoint/replay behavior and batch sizes as before.
Legacy GPU prefix campaigns or an older native binary without `gpu-duty-v1`
reject reduced duty before launching GPU search. Rebuild the selected CUDA or
Metal backend as part of the upgrade; CPU-only fallback remains available.

Duty controls time spent searching, **not utilization, watts, temperature or a
guaranteed keys/sec ratio**. Batches can run at full speed. Strict/workstation,
lock freshness, the production 1,800-second delay, configured inference/admission,
resource/CPU guards and manual stop retain their behavior. While locked in
workstation mode, unmonitored GPU work may share the device; use strict or
`meshcore stop` for exclusive access. Monitoring must be configured on that host.
No power limits, clocks, fans, drivers or privileges are changed.
