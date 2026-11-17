"""Owner-local import handoff; no service operations or key material.

The request is an expiring hint. The existing data flock remains the authority.
An independent flock serializes importers and acts as a process-lifetime lease.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import time
import uuid

import psutil

from .activity import atomic_json

INTERRUPTS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGTSTP)
WAIT_SECONDS = 15.0
LEASE_SECONDS = 120.0


class HandoffError(ValueError):
    """Fixed, secret-free operational diagnostics."""


@contextmanager
def defer_interrupts():
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, INTERRUPTS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def read_json(path):
    try:
        with Path(path).open() as source:
            value = json.loads(source.read(65537))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def same_process(pid, created):
    try:
        process = psutil.Process(pid)
        return (process.create_time() == created and process.status() != psutil.STATUS_ZOMBIE
                and process.uids().real == os.getuid())
    except (psutil.Error, TypeError, ValueError):
        return False


def controller_state(control, directory):
    state = read_json(control/'controller.json')
    handoff = state.get('import_handoff') or {}
    try:
        if (handoff['version'] == 1 and handoff['data_dir'] == str(directory.resolve())
                and 0 <= time.monotonic()-state['monotonic'] < 3
                and same_process(state['controller_pid'], handoff['process_created'])):
            return dict(handoff, observed=state['monotonic'])
    except (KeyError, TypeError, ValueError):
        pass
    return {}


def open_lock(path):
    # New coordination files are private; existing permissions are not changed.
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    return os.fdopen(fd, 'a+')


def try_lock(file):
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


class ControllerHandoff:
    def __init__(self, control, directory, lock):
        self.control, self.directory, self.lock = control, directory, lock
        self.instance = uuid.uuid4().hex
        self.created = psutil.Process().create_time()
        self.owned = True
        self.token = None
        self.completed = None
        # Releasing the data lock must not permit another controller using the
        # same control directory to start during the import.
        self.guard = open_lock(control/'.controller.lock')
        if not try_lock(self.guard):
            self.guard.close()
            raise RuntimeError('another controller owns this control directory')

    def request(self):
        value = read_json(self.control/'import-hold.json')
        try:
            if not (value['version'] == 1 and value['controller'] == self.instance
                    and isinstance(value['token'], str) and len(value['token']) == 32
                    and 0 < value['expires']-time.monotonic() <= LEASE_SECONDS
                    and same_process(value['pid'], value['process_created'])):
                self.discard_stale(value)
                return None
            # A stale file alone is never a hold, even if its PID was reused.
            with open_lock(self.control/'.import.lock') as lease:
                if try_lock(lease):
                    if read_json(self.control/'import-hold.json') == value:
                        (self.control/'import-hold.json').unlink(missing_ok=True)
                    return None
            return value['token']
        except (KeyError, TypeError, ValueError, OSError):
            return None

    def discard_stale(self, value):
        if not value:
            return
        # Serialize cleanup against a new importer replacing a dead request.
        with open_lock(self.control/'.import.lock') as lease:
            if try_lock(lease) and read_json(self.control/'import-hold.json') == value:
                (self.control/'import-hold.json').unlink(missing_ok=True)

    def update(self, request, drained):
        """Called only after worker cleanup. Return True on reacquisition."""
        if request:
            self.token = request
            if self.owned and drained:
                fcntl.flock(self.lock, fcntl.LOCK_UN)
                self.owned = False
        elif not self.owned and try_lock(self.lock):
            self.owned = True
            self.completed = self.token
            self.token = None
            self.lock.seek(0)
            self.lock.truncate()
            self.lock.write(f'controller={os.getpid()}\n')
            self.lock.flush()
            return True
        return False

    def status(self, request):
        return dict(version=1, instance=self.instance, process_created=self.created,
                    data_dir=str(self.directory), writer_lock=self.owned,
                    phase=('draining' if self.owned else 'released') if request else
                          ('owned' if self.owned else 'waiting-for-writer'),
                    token=request or self.token, completed_token=self.completed)


class ImportHandoff:
    def __init__(self, paths, control, acquire, errors, timeout=WAIT_SECONDS):
        self.paths, self.control, self.acquire, self.errors = paths, Path(control), acquire, errors
        self.timeout = timeout
        self.lock = self.serial = None
        self.request = None
        self.committed = False
        self.completed = False

    def __enter__(self):
        try:
            self.control.mkdir(parents=True, mode=0o700, exist_ok=True)
            self.serial = open_lock(self.control/'.import.lock')
            deadline = time.monotonic()+self.timeout
            while not try_lock(self.serial):
                if time.monotonic() >= deadline:
                    raise HandoffError('another private import is busy; retry the complete transfer')
                time.sleep(.05)
            try:
                self.lock = self.acquire(self.paths, allow_inherited=False)
                return self
            except RuntimeError:
                owner = controller_state(self.control, self.paths.data_directory)
                if not owner or not owner.get('writer_lock'):
                    raise HandoffError('destination writer is unrelated, unavailable, or lacks import handoff support; inspect meshcore status and upgrade an older controller before retrying; no writer was stopped') from None
            self.request = dict(version=1, token=uuid.uuid4().hex, controller=owner['instance'],
                                pid=os.getpid(), process_created=psutil.Process().create_time(),
                                expires=time.monotonic()+LEASE_SECONDS)
            atomic_json(self.control/'import-hold.json', self.request)
            print('Requesting a temporary controller hold; saved search intent is unchanged.', file=self.errors, flush=True)
            deadline = time.monotonic()+self.timeout
            while time.monotonic() < deadline:
                state = controller_state(self.control, self.paths.data_directory)
                if (state.get('instance') == owner['instance'] and state.get('phase') == 'released'
                        and state.get('token') == self.request['token']):
                    try:
                        self.lock = self.acquire(self.paths, allow_inherited=False)
                        return self
                    except RuntimeError:
                        pass  # An unrelated writer can still own the real flock.
                time.sleep(.05)
            raise HandoffError('controller import handoff timed out; no merge performed; inspect meshcore status and the current writer before retrying')
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def __exit__(self, kind, error, traceback):
        restored = True
        # Complete bounded cleanup even if a second ordinary signal arrives.
        with defer_interrupts():
            try:
                if self.lock:
                    self.lock.close()
                if self.request:
                    confirmed_after = time.monotonic()
                    path = self.control/'import-hold.json'
                    if read_json(path).get('token') == self.request['token']:
                        path.unlink(missing_ok=True)
                    deadline = time.monotonic()+self.timeout
                    restored = False
                    while time.monotonic() < deadline:
                        state = controller_state(self.control, self.paths.data_directory)
                        if (state.get('writer_lock') and state.get('phase') == 'owned'
                                and state.get('observed', 0) >= confirmed_after):
                            restored = True
                            break
                        time.sleep(.05)
            except OSError:
                restored = False
            finally:
                if self.serial:
                    self.serial.close()
            if not restored:
                outcome = ('merge committed' if self.committed else 'merge completed without changes'
                           if self.completed else 'merge not confirmed committed')
                message = (outcome+'; controller restoration not confirmed. Inspect meshcore status; '
                           'if a restart is needed, run meshcore restart (preserves saved search intent).')
                if kind is None:
                    raise HandoffError(message)
                print('meshcore: '+message, file=self.errors, flush=True)
            elif kind is not None and self.committed:
                print('meshcore: merge committed; temporary hold released and controller restored.',
                      file=self.errors, flush=True)
        return False
