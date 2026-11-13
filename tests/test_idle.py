import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from meshcore_vanity.activity import Activity, MeshCoreActivityMiddleware, atomic_json
from meshcore_vanity.controller import load_config, read_intent, write_intent
from meshcore_vanity.idle import IdlePolicy
from meshcore_vanity.monitors import Resources, inference_sample, metal_clients


class ClockTests(unittest.TestCase):
    def setUp(self):
        self.policy = IdlePolicy(1800)
        self.now = 0
        self.wall = 10000
        self.token = 0

    def sample(self, busy=False, error=None, enabled=True, stale=False):
        return self.policy.update(self.now, self.wall, enabled,
            {'inference': dict(observed=self.now-5 if stale else self.now,
                               token=self.token, busy=['busy'] if busy else [], error=error)})

    def advance(self, seconds, **kwargs):
        result = None
        # Controller clock must tick normally throughout the idle period.
        for _ in range(round(seconds*2)):
            self.now += .5; self.wall += .5
            result = self.sample(**kwargs)
        return result

    def test_exact_boundary_and_busy_completion(self):
        self.sample(busy=True)
        self.advance(40, busy=True)
        self.sample()
        self.assertEqual(self.advance(1799.5)['state'], 'waiting')
        self.assertEqual(self.advance(.5)['state'], 'searching')
        self.assertEqual(self.sample(busy=True)['state'], 'waiting')
        self.advance(30, busy=True)
        self.sample()
        self.assertEqual(self.advance(1800)['state'], 'searching')

    def test_short_completed_request_between_polls(self):
        self.sample(); self.advance(1799)
        self.token += 2
        self.assertEqual(self.sample()['idle_seconds'], 0)
        self.assertEqual(self.advance(1799)['state'], 'waiting')

    def test_failure_staleness_recovery_fresh_delay(self):
        self.sample(); self.advance(1800)
        for kwargs in ({'error':'unreachable'}, {'stale':True}):
            self.assertEqual(self.sample(**kwargs)['state'], 'monitor-unavailable')
            self.assertEqual(self.sample()['idle_seconds'], 0)
            self.assertEqual(self.advance(1800)['state'], 'searching')

    def test_disabled_then_enabled_starts_fresh(self):
        self.sample(); self.advance(1800)
        self.assertEqual(self.sample(enabled=False)['state'], 'disabled')
        self.advance(40, enabled=False)
        self.assertEqual(self.sample()['idle_seconds'], 0)
        self.assertEqual(self.advance(1800)['state'], 'searching')

    def test_wake_wall_jump_and_controller_stall(self):
        for mono, wall in ((0, 3600), (3600, 3600), (.5, -20)):
            self.sample(); self.advance(1800)
            self.now += mono; self.wall += wall
            self.assertEqual(self.sample()['state'], 'waiting')
            self.assertEqual(self.sample()['idle_seconds'], 0)


class ActivityTests(unittest.IsolatedAsyncioTestCase):
    async def test_overlapping_short_failed_and_cancelled_requests(self):
        with tempfile.TemporaryDirectory() as root:
            activity = Activity(root, grace=0)
            try:
                source = dict(kind='activity', path=str(activity.path))
                async with activity.request():
                    self.assertTrue(inference_sample(source)['busy'])
                    async with activity.request():
                        self.assertEqual(json.loads(activity.path.read_text())['active'], 2)
                    self.assertTrue(inference_sample(source)['busy'])
                self.assertEqual(inference_sample(source)['token'][1], 4)
                with self.assertRaises(ValueError):
                    async with activity.request():
                        raise ValueError('test')
                async def request():
                    async with activity.request():
                        await asyncio.sleep(30)
                task = asyncio.create_task(request())
                await asyncio.sleep(.02)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(inference_sample(source)['busy'])
                self.assertEqual(inference_sample(source)['token'][1], 8)
            finally:
                activity.closed.set(); activity.thread.join()

    async def test_predispatch_wait_bounded_and_acknowledged(self):
        with tempfile.TemporaryDirectory() as root:
            activity = Activity(root, grace=.15)
            try:
                atomic_json(Path(root)/'controller.json', dict(monotonic=time.monotonic(), worker_pids=[123], activity_sequence={}))
                start = time.monotonic()
                async with activity.request():
                    self.assertGreaterEqual(time.monotonic()-start, .15)
                    self.assertLess(time.monotonic()-start, .4)
                activity.change(1)
                atomic_json(Path(root)/'controller.json', dict(monotonic=time.monotonic(), worker_pids=[], activity_sequence={str(activity.path):[activity.epoch,activity.sequence]}))
                start = time.monotonic()
                await activity.wait_for_yield()
                self.assertLess(time.monotonic()-start, .1)
                activity.change(-1)
            finally:
                activity.closed.set(); activity.thread.join()

    async def test_asgi_stream_lifetime_and_health_exclusion(self):
        with tempfile.TemporaryDirectory() as root:
            finished = asyncio.Event()
            async def app(scope, receive, send):
                await finished.wait()
            wrapper = MeshCoreActivityMiddleware(app, root)
            wrapper.activity.grace = 0
            try:
                task = asyncio.create_task(wrapper(dict(type='http',method='POST',path='/v1/chat/completions'),None,None))
                await asyncio.sleep(.02)
                self.assertEqual(wrapper.activity.active,1)
                finished.set(); await task
                await wrapper(dict(type='http',method='GET',path='/api/status'),None,None)
                self.assertEqual(wrapper.activity.sequence,2)
                for path in ('/v1/messages/count_tokens', '/v1/models/model/load', '/api/models/load'):
                    await wrapper(dict(type='http',method='POST',path=path),None,None)
                self.assertEqual(wrapper.activity.sequence,8)
            finally:
                wrapper.activity.closed.set(); wrapper.activity.thread.join()


class AdapterTests(unittest.TestCase):
    def test_omlx_loading_queue_and_cached_models(self):
        payload = dict(status='ok',version='0.7.0',models_loading=0,active_requests=0,waiting_requests=0,
                       total_requests=5,uptime_seconds=100,models_loaded=2)
        with mock.patch('meshcore_vanity.monitors.http_json', return_value=payload):
            self.assertFalse(inference_sample(dict(kind='omlx'))['busy'])
            for field in ('models_loading','active_requests','waiting_requests'):
                payload[field]=1
                self.assertTrue(inference_sample(dict(kind='omlx'))['busy'])
                payload[field]=0
            del payload['waiting_requests']
            with self.assertRaises(KeyError):
                inference_sample(dict(kind='omlx'))

    def test_metal_accumulated_time_multiple_clients(self):
        tree = [{'IORegistryEntryChildren':[
            {'IOUserClientCreator':'pid 42, omlx', 'AppUsage':[{'accumulatedGPUTime':8}]},
            {'IOUserClientCreator':'pid 42, omlx', 'AppUsage':[{'accumulatedGPUTime':9}]}]}]
        self.assertEqual(metal_clients(tree),{42:('omlx',17)})

    def test_metal_ownership_cached_housekeeping_and_other_work(self):
        monitor = Resources(dict(gpu='metal', min_memory_gib=0,
                                 cached_gpu_activity_files=['monitored-inference.json']), lambda: {42})
        clients = {42: ('mc-keygen', 0), 43: ('Python', 0), 44: ('other', 0)}
        with mock.patch('meshcore_vanity.monitors.command', return_value=b'ignored'), \
             mock.patch('meshcore_vanity.monitors.plistlib.loads', return_value=[{}]), \
             mock.patch('meshcore_vanity.monitors.psutil.process_iter', return_value=[]), \
             mock.patch('meshcore_vanity.monitors.activity_data', return_value={'pid':43}), \
             mock.patch('meshcore_vanity.monitors.metal_clients', side_effect=lambda _: dict(clients)):
            self.assertFalse(monitor()['busy'])
            clients[42] = ('mc-keygen', 100_000_000)
            clients[43] = ('Python', 100_000_000)
            self.assertFalse(monitor()['busy'])
            clients[44] = ('other', 100_000_000)
            self.assertEqual(monitor()['busy'], ['external Metal work pid 44'])

    def test_manual_intent_survives_restart(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            write_intent(root,'stop'); write_intent(root,'restart')
            self.assertFalse(read_intent(root)['enabled'])
            write_intent(root,'start')
            self.assertTrue(read_intent(root)['enabled'])

    def test_activity_stale_and_bad_schema_fail_closed(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'source.json'
            atomic_json(path,dict(schema=1,epoch='x',active=0,sequence=1,monotonic=time.monotonic()-10))
            with self.assertRaises(ValueError):
                inference_sample(dict(kind='activity',path=str(path)))


class ControllerIntegrationTests(unittest.TestCase):
    def test_real_worker_yields_checkpoints_and_excludes_itself(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            config=dict(data_dir=str(root/'data'),control_dir=str(root/'control'),idle_seconds=.3,
                        resources=dict(gpu='none',desktop='unused',cpu_busy_cores=1000,min_memory_gib=0),
                        worker_args=['--no-gpu','--cpu-workers','1'], sources=[])
            path=root/'config.json';atomic_json(path,config)
            with (root/'log').open('w') as log:
                process=subprocess.Popen([sys.executable,'-m','meshcore_vanity.controller','--config',str(path)],stdout=log,stderr=log)
                def wait(predicate, timeout=12):
                    deadline=time.monotonic()+timeout
                    while time.monotonic()<deadline:
                        try:
                            state=json.loads((root/'control/controller.json').read_text())
                            if predicate(state):return state
                        except (FileNotFoundError,ValueError):pass
                        time.sleep(.05)
                    self.fail((root/'log').read_text())
                try:
                    state=wait(lambda s:s['state']=='searching' and s['worker_pids'])
                    duplicate=subprocess.run([sys.executable,'-m','meshcore_vanity.controller','--config',str(path)],capture_output=True,timeout=5)
                    self.assertNotEqual(duplicate.returncode,0)
                    time.sleep(.5)
                    write_intent(root/'control','stop')
                    state=wait(lambda s:s['state']=='disabled' and not s['worker_pids'])
                    self.assertLess(state['last_yield_seconds'], 3)
                    state=wait(lambda s:s.get('monitoring_paused') and not s['worker_pids'])
                    self.assertEqual(state['monitoring'], {})
                    time.sleep(.6)
                    self.assertTrue(json.loads((root/'control/controller.json').read_text())['monitoring_paused'])
                    self.assertTrue((root/'data/leaderboards_private.json').exists())
                    write_intent(root/'control','start')
                    resumed=wait(lambda s:s['enabled'] and not s.get('monitoring_paused'))
                    self.assertFalse(resumed['worker_pids'])
                    self.assertLess(resumed['idle_seconds'], .3)
                    wait(lambda s:s['state']=='searching' and s['worker_pids'])
                    write_intent(root/'control','stop')
                    wait(lambda s:s['state']=='disabled' and not s['worker_pids'])
                    process.terminate();process.wait(timeout=10)
                    process=subprocess.Popen([sys.executable,'-m','meshcore_vanity.controller','--config',str(path)],stdout=log,stderr=log)
                    wait(lambda s:s['controller_pid']==process.pid and s['state']=='disabled')
                finally:
                    process.terminate(); process.wait(timeout=10)

class SustainedCPUTests(unittest.TestCase):
    def test_short_and_light_work_does_not_block(self):
        from meshcore_vanity.monitors import SustainedCPU
        gate = SustainedCPU(4, 10)
        for t in range(20):
            self.assertFalse(gate.update(t, 1.1))
        self.assertFalse(gate.update(20, 8))
        self.assertFalse(gate.update(29.9, 8))
        self.assertFalse(gate.update(30, .2))
        self.assertFalse(gate.update(31, 8))
        self.assertFalse(gate.update(40.9, 8))
        self.assertTrue(gate.update(41, 8))
        self.assertFalse(gate.update(42, 0))

    def test_gpu_activity_still_immediate_and_reset_cause_retained(self):
        p = IdlePolicy(0)
        p.update(0, 100, True, {'resources':dict(observed=0,token=0,busy=[])})
        s = p.update(.5, 100.5, True, {'resources':dict(observed=.5,token=1,busy=['external CUDA process 42'])})
        self.assertIn('external CUDA process 42',s['last_idle_reset_reason'][0])
        s = p.update(1, 101, True, {'resources':dict(observed=1,token=1,busy=[])})
        self.assertIn('external CUDA process 42',s['last_idle_reset_reason'][0])
        self.assertEqual(s['last_idle_reset_at'],101)
        s = p.update(1.5,101.5,True,{'resources':dict(observed=1.5,token=1,busy=[])})
        self.assertEqual(s['last_idle_reset_at'],101)

class PausedMonitoringTests(unittest.TestCase):
    def test_pause_avoids_http_but_acknowledges_admission_and_resume_refreshes(self):
        import http.server
        import threading
        calls=[]
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(time.monotonic());self.send_response(200);self.end_headers()
                self.wfile.write(b'{"status":"ready"}')
            def log_message(self,*args):pass
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);control=root/'control';write_intent(control,'stop')
            activity=Activity(control,grace=1.5)
            self.addCleanup(activity.closed.set)
            config=dict(data_dir=str(root/'data'),control_dir=str(control),idle_seconds=10,
                        resources=dict(gpu='none',desktop='unused',cpu_busy_cores=1000,min_memory_gib=0),
                        worker_args=['--no-gpu','--cpu-workers','1'],
                        sources=[dict(name='admission',kind='activity',path=str(activity.path)),
                                 dict(name='health',kind='health',url=f'http://127.0.0.1:{server.server_port}/health')])
            atomic_json(root/'config.json',config)
            with (root/'log').open('w') as log:
                process=subprocess.Popen([sys.executable,'-m','meshcore_vanity.controller','--config',str(root/'config.json')],stdout=log,stderr=log)
                def wait(predicate):
                    end=time.monotonic()+5
                    while time.monotonic()<end:
                        try:
                            state=json.loads((control/'controller.json').read_text())
                            if predicate(state):return state
                        except (OSError,ValueError):pass
                        time.sleep(.05)
                    self.fail((root/'log').read_text())
                try:
                    wait(lambda s:s.get('monitoring_paused'))
                    time.sleep(.7);self.assertEqual(calls,[])
                    activity.change(1);started=time.monotonic()
                    asyncio.run(activity.wait_for_yield())
                    self.assertLess(time.monotonic()-started,1)
                    activity.change(-1)
                    write_intent(control,'start')
                    state=wait(lambda s:s['state']=='waiting' and 'health' in s['monitoring'] and not s['monitoring']['health'].get('error'))
                    self.assertTrue(calls);self.assertFalse(state['worker_pids']);self.assertLess(state['idle_seconds'],2)
                    write_intent(control,'stop');wait(lambda s:s.get('monitoring_paused'))
                    time.sleep(.7);count=len(calls);time.sleep(.7);self.assertEqual(len(calls),count)
                finally:
                    process.terminate();process.wait(timeout=10)
