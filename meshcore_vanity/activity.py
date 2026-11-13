"""Optional in-process serving hook; no request data, dependencies or network proxy.

Copy this standalone module beside an existing serving entry point. One writer
per activity file. A failed hook NEVER fails inference; the consumer fails closed.
"""
import asyncio
import json
import os
from pathlib import Path
import threading
import time
import uuid
from contextlib import asynccontextmanager


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.{os.getpid()}.{threading.get_ident()}.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'w') as output:
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class Activity:
    def __init__(self, directory, name='inference', grace=2.0):
        self.directory = Path(directory)
        self.path = self.directory / (name + '.json')
        self.grace = min(2.0, max(0, grace))
        self.lock = threading.Lock()
        self.active = 0
        self.sequence = 0
        self.epoch = uuid.uuid4().hex
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self._heartbeat, daemon=True)
        self.thread.start()

    def _write(self):
        try:
            atomic_json(self.path, dict(schema=1, epoch=self.epoch, pid=os.getpid(),
                        active=self.active, sequence=self.sequence, monotonic=time.monotonic()))
        except OSError:
            # Controller sees stale/missing data; useful work remains available.
            pass

    def _heartbeat(self):
        while not self.closed.is_set():
            with self.lock:
                self._write()
            self.closed.wait(.5)

    def change(self, amount):
        with self.lock:
            self.active += amount
            self.sequence += 1
            self._write()

    async def wait_for_yield(self):
        deadline = time.monotonic() + self.grace
        while time.monotonic() < deadline:
            try:
                state = json.loads((self.directory / 'controller.json').read_text())
                # Fresh acknowledgement must have observed this request.
                if (time.monotonic()-state['monotonic'] < 2 and not state['worker_pids']
                        and state.get('activity_sequence', {}).get(str(self.path)) == [self.epoch, self.sequence]):
                    return
                # No dependency on a controller that is stopped/unavailable.
                if time.monotonic()-state['monotonic'] >= 2:
                    return
            except (OSError, ValueError, KeyError, TypeError):
                return
            await asyncio.sleep(.025)

    @asynccontextmanager
    async def request(self):
        self.change(1)
        try:
            await self.wait_for_yield()
            yield
        finally:
            self.change(-1)


class MeshCoreActivityMiddleware:
    """Pure ASGI: retains activity until the streaming application returns.

    oMLX's native scheduler status remains required after cancellation because
    server-side computation may outlive the HTTP coroutine.
    """
    def __init__(self, app, directory):
        self.app = app
        self.activity = Activity(directory)

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '')
        inference = (scope.get('type') == 'http' and scope.get('method') == 'POST'
                     and path.startswith(('/v1/', '/api/')))
        if inference:
            async with self.activity.request():
                return await self.app(scope, receive, send)
        return await self.app(scope, receive, send)
