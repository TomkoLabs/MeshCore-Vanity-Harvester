"""Read-only host monitors, sampled independently so a failed source cannot stall yielding."""
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import subprocess
import threading
import time
import urllib.request

import psutil

from .gpu_policy import GPUActivity, validate_policy


def command(args):
    return subprocess.check_output(args, timeout=1.5, stderr=subprocess.DEVNULL)


def number(value):
    if type(value) not in (int, float) or value < 0 or not __import__('math').isfinite(value):
        raise ValueError('invalid counter')
    return value


def http_json(source):
    headers = {'Cache-Control': 'no-cache'}
    if source.get('key_file'):
        headers['Authorization'] = 'Bearer ' + Path(source['key_file']).expanduser().read_text().strip()
    request = urllib.request.Request(source['url'], headers=headers)
    with urllib.request.urlopen(request, timeout=1) as response:
        return json.load(response)


def activity_data(path):
    data = json.loads(Path(path).expanduser().read_text())
    if data['schema'] != 1 or not isinstance(data['epoch'], str):
        raise ValueError('unsupported activity schema')
    age = time.monotonic()-number(data['monotonic'])
    if not 0 <= age < 2:
        raise ValueError('activity heartbeat stale')
    return data


def inference_sample(source):
    kind = source['kind']
    if kind == 'activity':
        data = activity_data(source['path'])
        active = number(data['active'])
        return dict(token=[data['epoch'], number(data['sequence'])],
                    busy=['queued/loading/inference request'] if active else [])
    if kind == 'omlx':
        data = http_json(source)
        if data['status'] != 'ok' or data['version'] != source.get('version', '0.7.0'):
            raise ValueError('unexpected oMLX status/version')
        busy = [field for field in ('models_loading', 'active_requests', 'waiting_requests')
                if number(data[field])]
        return dict(token=number(data['total_requests']), busy=busy,
                    uptime=number(data['uptime_seconds']))
    if kind == 'health':
        data = http_json(source)
        if data.get('status') != source.get('status', 'ready'):
            raise ValueError('inference health failed')
        return dict(token=0, busy=[])
    raise ValueError('unknown monitor kind')


def metal_clients(tree):
    result = {}
    def visit(node):
        if isinstance(node, list):
            for child in node:
                visit(child)
        elif isinstance(node, dict):
            creator = node.get('IOUserClientCreator', '')
            match = re.match(r'pid (\d+), (.*)', creator)
            if match and 'AppUsage' in node:
                pid, name = int(match[1]), match[2]
                # Accumulated GPU time survives short work between samples.
                total = sum(number(x.get('accumulatedGPUTime', 0)) for x in node['AppUsage'])
                before = result.get(pid, (name, 0))[1]
                result[pid] = (name, before+total)
            visit(node.get('IORegistryEntryChildren', []))
    visit(tree)
    return result


class SustainedCPU:
    """Ignore brief CPU bursts; inference/GPU/memory signals remain immediate."""
    def __init__(self, cores=4.0, seconds=10.0):
        self.cores, self.seconds = number(cores), number(seconds)
        self.since = None

    def update(self, now, external):
        if external <= self.cores:
            self.since = None
        elif self.since is None:
            self.since = now
        return self.since is not None and now-self.since >= self.seconds


class Resources:
    def __init__(self, config, owned):
        self.config, self.owned = config, owned
        self.workstation = validate_policy(config) == 'workstation'
        self.previous_cpu, self.previous_gpu = {}, {}
        self.previous_time = time.monotonic()
        self.sequence = 0
        self.last_input = None
        self.gpu_activity = GPUActivity(config)
        self.cpu_gate = SustainedCPU(config.get("cpu_busy_cores", 4.0), config.get("cpu_busy_seconds", 10.0))

    def __call__(self):
        previous_trigger = self.gpu_activity.last_trigger
        try:
            return self.sample()
        except Exception:
            # Failed observations cannot publish a new GPU trigger.
            self.gpu_activity.invalidate()
            self.gpu_activity.last_trigger = previous_trigger
            raise

    def sample(self):
        now = time.monotonic()
        elapsed = max(.01, now-self.previous_time)
        self.previous_time = now
        owned = self.owned()
        busy = []
        gpu_activity = desktop_lock = None
        cpus, external = {}, 0.
        for process in psutil.process_iter(['pid', 'create_time', 'cpu_times', 'name']):
            try:
                info = process.info
                key = (info['pid'], info['create_time'])
                ticks = info['cpu_times'].user + info['cpu_times'].system
                cpus[key] = ticks
                if info['pid'] not in owned and key in self.previous_cpu:
                    external += max(0, ticks-self.previous_cpu[key])/elapsed
            except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError):
                continue
        self.previous_cpu = cpus
        if self.cpu_gate.update(now, external):
            busy.append(f'external CPU {external:.1f} cores sustained {self.cpu_gate.seconds:g}s')
        available = psutil.virtual_memory().available
        if available < self.config.get('min_memory_gib', 8)*1024**3:
            busy.append('insufficient available memory')
        gpu = self.config.get('gpu', 'none')
        if gpu == 'metal':
            tree = plistlib.loads(command(['/usr/sbin/ioreg', '-a', '-r', '-c', 'IOAccelerator', '-l']))
            clients = metal_clients(tree)
            if not tree:
                raise ValueError('Metal device counters unavailable')
            cached = {number(activity_data(path)['pid'])
                      for path in self.config.get('cached_gpu_activity_files', [])}
            for pid, (name, ticks) in clients.items():
                if pid in cached:
                    continue
                if pid in owned or pid in self.owned() or name in self.config.get('desktop_gpu_names', ['WindowServer', 'Dock', 'MenuBarAgent', 'SecurityAgent']):
                    continue
                # Monitored serving runtimes can perform housekeeping while
                # cached. Their admission/scheduler sources remain mandatory.
                if any(re.search(pattern, name) for pattern in self.config.get('cached_gpu_process_patterns', [])):
                    continue
                old = self.previous_gpu.get(pid, (name, ticks))[1]
                if ticks-old > 1_000_000:  # >1ms accumulated work, not cached allocations
                    busy.append(f'external Metal work pid {pid}')
            self.previous_gpu = clients
        elif gpu == 'cuda':
            raw = command(['nvidia-smi', '--query-compute-apps=pid,process_name', '--format=csv,noheader']).decode()
            external_cuda = []
            for line in raw.splitlines():
                if not line.strip():
                    continue
                pid_text, name = line.split(',', 1)
                pid = int(pid_text)
                if pid in owned or pid in self.owned():
                    continue
                cached = any(re.search(pattern, name.strip()) for pattern in self.config.get('cached_gpu_process_patterns', []))
                external_cuda.append(dict(pid=pid, name=name.strip(), configured_cached=cached,
                                          blocking=not self.workstation and not cached))
                # Workstation shares the card; configured priority sources are
                # still independently enforced by their required samplers.
                if not self.workstation and not cached:
                    busy.append(f'external CUDA process {pid}')
            # Dedicated VRAM, where available. GB10 unified memory reports N/A.
            raw = command(['nvidia-smi', '--query-gpu=memory.free,utilization.gpu', '--format=csv,noheader,nounits']).decode()
            utilizations = []
            guard_applies = len(owned) <= 1
            for line in raw.splitlines():
                free, utilization = [x.strip() for x in line.split(',')]
                if free.isdigit() and int(free) < self.config.get('min_vram_mib', 512):
                    busy.append('insufficient free VRAM')
                if utilization.isdigit():
                    utilizations.append(int(utilization))
            gpu_activity, trip = self.gpu_activity.update(
                max(utilizations) if utilizations else None, time.monotonic(), time.time(), guard_applies)
            gpu_activity['external_cuda_processes'] = external_cuda
            if trip:
                busy.append('external GPU utilization')
        elif gpu != 'none':
            raise ValueError('unknown GPU monitor')
        desktop = self.config.get('desktop', 'unused')
        if desktop == 'macos':
            raw = command(['/usr/sbin/ioreg', '-r', '-c', 'IOHIDSystem', '-d', '1', '-l']).decode()
            match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', raw)
            if not match:
                raise ValueError('desktop idle counter unavailable')
            idle = int(match[1])/1e9
            if idle < elapsed+1 or (self.last_input is not None and idle < self.last_input):
                busy.append('desktop input')
            self.last_input = idle
        elif desktop == 'logind':
            # Locked graphical sessions can retain IdleHint=no. Only an explicit
            # lock overrides that hint; lock transitions also reset the timer.
            lock_observed = time.monotonic()
            raw = command(['loginctl', 'list-sessions', '--no-legend', '--no-pager']).decode()
            sessions, lock_sessions = [], []
            unverified_session = False
            for line in raw.splitlines():
                sid = line.split()[0]
                props = command(['loginctl', 'show-session', sid, '-p', 'Type', '-p', 'IdleHint', '-p', 'IdleSinceHintMonotonic', '-p', 'LockedHint', *(['-p', 'Remote'] if self.workstation else [])]).decode()
                values = dict(x.split('=', 1) for x in props.splitlines() if '=' in x)
                if self.workstation and values.get('Remote') == 'yes':
                    continue
                if self.workstation and not values.get('Type'):
                    unverified_session = True
                if values.get('Type') in ('x11', 'wayland'):
                    lock_sessions.append(dict(id=sid, type=values['Type'], locked=values.get('LockedHint'), remote=values.get('Remote')))
                    if not self.workstation and values.get('LockedHint') != 'yes' and values.get('IdleHint') != 'yes':
                        busy.append('desktop session active')
                    sessions.append((sid, values.get('IdleSinceHintMonotonic'), values.get('LockedHint'), *([values.get('Remote')] if self.workstation else [])))
            if self.workstation:
                confirmed = bool(lock_sessions) and not unverified_session and all(
                    s['locked'] == 'yes' and s['remote'] == 'no' for s in lock_sessions)
                desktop_lock = dict(required=True, confirmed=confirmed, observed_monotonic=lock_observed,
                                    sessions=lock_sessions, unverified_session=unverified_session)
                if not confirmed:
                    busy.append('all local graphical sessions must be confirmed locked')
            if self.last_input is not None and sessions != self.last_input:
                busy.append('desktop session changed')
            self.last_input = sessions
        elif desktop != 'unused':
            raise ValueError('unknown desktop monitor')
        if busy:
            self.sequence += 1
        return dict(token=self.sequence, busy=busy, startup_hold=[], gpu_activity=gpu_activity, desktop_lock=desktop_lock, available_memory_gib=round(available/1024**3, 1),
                    external_cpu_cores=round(external, 2))


class Sampler:
    def __init__(self, sample, interval=.5):
        self.sample, self.interval = sample, interval
        self.latest = dict(error='initializing', observed=time.monotonic())
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        previous_uptime = None
        epoch = 0
        while not self.closed.is_set():
            try:
                value = self.sample()
                if 'uptime' in value:
                    if previous_uptime is not None and value['uptime'] < previous_uptime:
                        epoch += 1
                    previous_uptime = value['uptime']
                    value['token'] = [epoch, value['token']]
            except Exception as error:
                # Exception text may contain credential-bearing URLs: keep type only.
                value = dict(error=type(error).__name__ + ' (check source configuration/health)')
            self.latest = dict(value, observed=time.monotonic())
            self.closed.wait(self.interval)
