"""Idle-only supervisor. Owns the data lock and a private worker process group."""
import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import platform
import signal
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid

import psutil

from .activity import atomic_json
from .duty import read_duty, validate_duty
from . import source_revision
from .idle import IdlePolicy
from .gpu_policy import policy_info, validate_policy
from .import_handoff import ControllerHandoff
from .monitors import Resources, Sampler, inference_sample

LOG = logging.getLogger('meshcore')
ROOT = Path(__file__).resolve().parents[1]


def config_path():
    return Path(os.environ.get('MESHCORE_CONFIG', '~/.config/meshcore/config.json')).expanduser()


def load_config(path=None):
    path = Path(path or config_path()).expanduser()
    value = json.loads(path.read_text()) if path.exists() else {}
    value.setdefault('data_dir', str(Path.home()/'.local/state/meshcore'))
    value.setdefault('control_dir', str(Path(value['data_dir'])/'control'))
    for field in ('data_dir', 'control_dir'):
        resolved = Path(value[field]).expanduser()
        value[field] = str(resolved if resolved.is_absolute() else ROOT/resolved)
    value['gpu_duty_percent'] = validate_duty(value.get('gpu_duty_percent', 100))
    value.setdefault('idle_seconds', 1800)
    value.setdefault('worker_args', ['--cpu-workers', '2'])
    value.setdefault('resources', {'gpu': 'metal' if platform.system() == 'Darwin' else ('cuda' if shutil.which('nvidia-smi') else 'none'),
                                   'desktop': 'macos' if platform.system() == 'Darwin' else 'logind'})
    value.setdefault('sources', [])
    if not isinstance(value['resources'], dict):
        raise ValueError('resources must be an object')
    validate_policy(value['resources'])
    if not isinstance(value['idle_seconds'], (int, float)) or not 0 <= value['idle_seconds'] <= 86400:
        raise ValueError('idle_seconds must be between 0 and 86400')
    if not isinstance(value['worker_args'], list) or not all(isinstance(x, str) for x in value['worker_args']):
        raise ValueError('worker_args must be an argument list')
    if any(x.split('=')[0] in ('--data-dir', '--search-now', '--managed-worker', '--top', '--merge') for x in value['worker_args']):
        raise ValueError('worker_args must not override ownership, data or operation')
    if len({x['name'] for x in value['sources']}) != len(value['sources']):
        raise ValueError('monitor names must be unique')
    return value


def read_intent(directory):
    try:
        value = json.loads((directory/'intent.json').read_text())
        if type(value['enabled']) is not bool:
            raise ValueError('invalid enabled intent')
        return value
    except FileNotFoundError:
        return dict(enabled=True, generation='initial', restart='initial')


def write_intent(directory, action):
    directory = Path(directory)
    value = read_intent(directory)
    if action in ('start', 'stop'):
        value['enabled'] = action == 'start'
        value['generation'] = uuid.uuid4().hex
    elif action == 'restart':
        value['restart'] = uuid.uuid4().hex
    atomic_json(directory/'intent.json', value)


def revision():
    value = source_revision(ROOT)
    return value[:12] if value else 'unversioned'


def paused_samples(config):
    """Keep admission acknowledgements cheap without HTTP or host probing."""
    samples = {}
    for source in config['sources']:
        if source['kind'] == 'activity':
            try:
                samples[source['name']] = dict(inference_sample(source), observed=time.monotonic())
            except (OSError, ValueError, KeyError, TypeError):
                samples[source['name']] = dict(error='activity unavailable', observed=time.monotonic())
    return samples


class Workers:
    def __init__(self, config, lock, config_file=None):
        self.config, self.lock = config, lock
        self.config_file = Path(config_file or config_path())
        self.process = None
        self.group = None
        self.yield_started = None
        self.last_yield = None
        self.escalation = None
        self.known = {}
        self.access_lock = threading.Lock()

    def owned(self):
        result = {os.getpid()}
        with self.access_lock:
            candidates = dict(self.known)
            process = self.process
        if process is not None and process.poll() is None:
            try:
                root = psutil.Process(process.pid)
                for child in [root]+root.children(recursive=True):
                    candidates[child.pid] = child.create_time()
            except psutil.NoSuchProcess:
                pass
        alive = {}
        for pid, created in candidates.items():
            try:
                p = psutil.Process(pid)
                if p.create_time() == created and p.status() != psutil.STATUS_ZOMBIE:
                    alive[pid] = created
                    result.add(pid)
            except psutil.NoSuchProcess:
                pass
        with self.access_lock:
            self.known = alive
        return result

    def pids(self):
        return sorted(self.owned()-{os.getpid()})

    def start(self):
        if self.pids():
            raise RuntimeError('owned processes still present')
        duty = read_duty(self.config_file)  # Only this setting reloads; never resets policy.
        env = dict(os.environ, MESHCORE_CONFIG=str(self.config_file.resolve()), MESHCORE_GPU_DUTY_PERCENT=str(duty), MESHCORE_LOCK_FD=str(self.lock.fileno()),
                   MESHCORE_CONTROLLER_PID=str(os.getpid()), MESHCORE_CONTROL_DIR=self.config['control_dir'], PYTHONUNBUFFERED='1')
        self.process = subprocess.Popen([sys.executable, '-m', 'meshcore_vanity', '--search-now',
                    '--data-dir', self.config['data_dir'], '--no-colour', *self.config['worker_args']],
                    cwd=ROOT, env=env, pass_fds=(self.lock.fileno(),), start_new_session=True,
                    stdin=subprocess.DEVNULL)
        try:
            process = psutil.Process(self.process.pid)
            process.nice(15)
            if platform.system() == 'Linux':
                process.ionice(psutil.IOPRIO_CLASS_IDLE)
        except (psutil.Error, AttributeError):
            LOG.warning('worker priority could not be lowered')
        self.group = self.process.pid
        self.yield_started = None
        self.escalation = None
        self.owned()

    def stop(self, now):
        if self.yield_started is None:
            self.yield_started = now
            LOG.info('yielding: requesting checkpoint and GPU release')
            if self.process and self.process.poll() is None:
                self.process.send_signal(signal.SIGTERM)
        elapsed = now-self.yield_started
        if self.pids() and elapsed > 2 and self.escalation is None:
            # Private session/group was created by us; never kill by process name.
            try:
                os.killpg(self.group, signal.SIGTERM)
            except ProcessLookupError:
                pass
            self.escalation = 'term'
        if self.pids() and elapsed > 5 and self.escalation != 'kill':
            try:
                os.killpg(self.group, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.escalation = 'kill'
            LOG.error('worker exceeded checkpoint grace; killed owned process group')
        if not self.pids():
            if self.process:
                self.process.poll()
            self.last_yield = elapsed
            self.yield_started = None
            self.process = None
            LOG.info('workers released in %.3fs (escalation=%s)', elapsed, self.escalation or 'none')
            return True
        return False


def run(config, config_file=None):
    # Keep the waiting controller light: importing scoring/catalog belongs only
    # to the worker, never to this loop.
    directory = Path(config['data_dir']).expanduser().resolve()
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    config['data_dir'] = str(directory)
    control = Path(config['control_dir']).expanduser().resolve()
    control.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = (directory/'.harvester.lock').open('a+')
    os.chmod(directory/'.harvester.lock', 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise RuntimeError('another controller/harvester owns this data directory')
    lock.seek(0); lock.truncate(); lock.write(f'controller={os.getpid()}\n'); lock.flush()
    try:
        handoff = ControllerHandoff(control, directory, lock)
    except BaseException:
        lock.close()
        raise
    workers = Workers(config, lock, config_file)
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    policy = IdlePolicy(config['idle_seconds'], require_locked_desktop=validate_policy(config['resources']) == 'workstation')
    samplers = {}
    intent = read_intent(control)
    generation, restart = intent.get('generation'), intent.get('restart')
    rev = revision()
    previous_state = None
    last_yield_reason, last_yield_at = [], None
    last_gpu_trigger = None
    error = None
    try:
        while True:
            now = time.monotonic()
            try:
                intent = read_intent(control)
                if generation != intent.get('generation'):
                    policy.since = now
                    generation = intent.get('generation')
                    error = None
                if restart != intent.get('restart'):
                    stop.set()
            except (OSError, ValueError, KeyError):
                intent = dict(enabled=False)
                error = 'invalid intent file'
            request = handoff.request()
            holding = bool(request) or not handoff.owned
            # Paused controllers need only intent/heartbeat checks. Stop expensive
            # GPU/process/HTTP polling after workers drain; recreate all monitors
            # on resume so cached observations can never satisfy the idle gate.
            monitoring = intent['enabled'] and not stop.is_set()
            if monitoring and not samplers:
                samplers = {'resources': Sampler(Resources(config['resources'], workers.owned))}
                for source in config['sources']:
                    samplers[source['name']] = Sampler(lambda s=source: inference_sample(s))
            elif not monitoring and not workers.pids():
                for sampler in samplers.values():
                    sampler.closed.set()
                samplers = {}
            samples = ({name: sampler.latest for name, sampler in samplers.items()}
                       if samplers else paused_samples(config))
            now = time.monotonic()  # Captured after immutable sampler snapshots.
            if holding:
                samples['private import'] = dict(observed=now, busy=['temporary writer handoff'])
            state = policy.update(now, time.time(), intent['enabled'] and not stop.is_set(), samples)
            if holding and intent['enabled']:
                state['state'] = 'importing'
            gpu_activity = dict(policy_info(config['resources']), pending=False)
            gpu_activity.update(samples.get('resources', {}).get('gpu_activity') or {})
            last_gpu_trigger = gpu_activity.get('last_trigger') or last_gpu_trigger
            gpu_activity['last_trigger'] = last_gpu_trigger
            state['gpu_activity'] = gpu_activity
            state['desktop_lock'] = samples.get('resources', {}).get('desktop_lock')
            if workers.process is not None and workers.process.poll() is not None and workers.yield_started is None:
                error = f'worker exited with code {workers.process.returncode}'
                policy.since = now
            if error:
                state.update(state='error', reasons=[error])
            if state['state'] != 'searching' or workers.yield_started is not None:
                if workers.process is not None or workers.pids():
                    if workers.yield_started is None:
                        last_yield_reason = state["reasons"] or state["last_idle_reset_reason"]
                        last_yield_at = time.time()
                    if not workers.stop(now):
                        state['state'] = 'yielding'
                    else:
                        policy.since = now
            elif workers.process is None and handoff.owned and not request:
                try:
                    workers.start()
                except (OSError, ValueError) as exc:
                    error = str(exc)
                    state.update(state="error", reasons=[error])
            pids = workers.pids()
            if handoff.update(request, not pids and workers.process is None):
                # There are no boards in this supervisor. Every new worker
                # reloads the latest committed snapshot under the inherited
                # data lock. Discard monitors too: import never skips the fresh
                # resource/inference checks or the full production cooldown.
                for sampler in samplers.values():
                    sampler.closed.set()
                samplers = {}
                policy.since = time.monotonic()
                policy.blocked = True
            sequences = {s['path']: samples.get(s['name'], {}).get('token') for s in config['sources'] if s['kind'] == 'activity'}
            checkpoint = directory/'leaderboards_public.json'
            state.update(host=socket.gethostname(), revision=rev, enabled=intent['enabled'],
                controller_pid=os.getpid(), monotonic=time.monotonic(), updated_at=time.time(),
                import_handoff=handoff.status(request),
                worker_pids=pids, activity_sequence=sequences, monitoring=samples,
                monitoring_paused=not monitoring and not samplers,
                idle_delay_seconds=config['idle_seconds'], last_yield_seconds=workers.last_yield,
                last_yield_reason=last_yield_reason, last_yield_at=last_yield_at,
                checkpoint_time=checkpoint.stat().st_mtime if checkpoint.exists() else None,
                backend='cpu' if '--no-gpu' in config['worker_args'] else config['resources'].get('gpu', 'auto'),
                inference_integration='configured' if config['sources'] else 'intentionally unused')
            try:
                telemetry = json.loads((control/'worker.json').read_text())
                if workers.process and telemetry.get('pid') == workers.process.pid:
                    state['worker'] = telemetry
                    state['backend'] = telemetry['backend']
            except (OSError, ValueError, KeyError):
                pass
            atomic_json(control/'controller.json', state)
            if state['state'] != previous_state:
                LOG.info('%s: %s', state['state'], '; '.join(state['reasons']) or 'idle policy')
                previous_state = state['state']
            if stop.is_set() and not pids:
                break
            stop.wait(.1 if monitoring or pids else .5) if not stop.is_set() else time.sleep(.1)
    finally:
        # Even unexpected monitor/config/status failures trigger bounded cleanup.
        deadline = time.monotonic()+7
        while workers.pids() and time.monotonic() < deadline:
            workers.stop(time.monotonic())
            time.sleep(.05)
        for sampler in samplers.values():
            sampler.closed.set()
        lock.close()
        handoff.guard.close()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    try:
        return run(load_config(args.config), args.config)
    except (ValueError, OSError, RuntimeError) as error:
        LOG.error('%s', error)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
