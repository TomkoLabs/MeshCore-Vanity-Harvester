"""Duty persistence/worker boundaries without changing idle or ownership policy."""
import contextlib
import io
import json
import os
from pathlib import Path
import queue
import stat
import tempfile
import time
import unittest
from dataclasses import replace
from unittest import mock

from meshcore_vanity import service
from meshcore_vanity.config import Config
from meshcore_vanity.controller import Workers, load_config
from meshcore_vanity.duty import duty_status, parse_duty, read_duty
from meshcore_vanity.engine_gpu import KeygenEngine, detect_capabilities


class DutyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root/'config.json'
        self.raw = dict(data_dir=str(self.root/'data'), control_dir=str(self.root/'control'),
                        resources=dict(gpu='none', desktop='unused'), unrelated={'keep': [1,2]})
        self.path.write_text(json.dumps(self.raw)); self.path.chmod(0o640)

    def command(self, value):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), mock.patch('meshcore_vanity.service.service_alive', return_value=False):
            result = service.main(['--config', str(self.path), 'setduty', value])
        return result, out.getvalue()

    def test_default_and_persistent_atomic_idempotent_setting(self):
        self.assertEqual(read_duty(self.root/'absent'), 100)
        self.assertEqual(load_config(self.path)['gpu_duty_percent'], 100)
        before = self.path.stat().st_ino
        self.assertEqual(self.command('70')[0], 0)
        self.assertNotEqual(before, self.path.stat().st_ino)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        self.assertEqual(json.loads(self.path.read_text()), dict(self.raw, gpu_duty_percent=70))
        self.assertEqual(load_config(self.path)['gpu_duty_percent'], 70)
        unchanged = self.path.stat()
        self.assertEqual(self.command('70')[0], 0)
        self.assertEqual(self.path.stat().st_ino, unchanged.st_ino)
        self.assertEqual(self.path.stat().st_mtime_ns, unchanged.st_mtime_ns)
        self.assertFalse((self.root/'control').exists())
        self.assertEqual(self.command('100')[0], 0)
        self.assertEqual(read_duty(self.path), 100)

    def test_invalid_input_never_writes_or_changes_intent(self):
        original = self.path.read_bytes(); stamp = self.path.stat().st_mtime_ns
        for invalid in ('0', '101', '70.0', '7e1', 'true', '', ' 70', '+70', '７０'):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.command(invalid)[0], 1)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(self.path.stat().st_mtime_ns, stamp)
        with self.assertRaises(ValueError): parse_duty(None)
        for invalid in (True, 70.0, '70', None):
            self.path.write_text(json.dumps(dict(self.raw, gpu_duty_percent=invalid)))
            with self.assertRaises(ValueError): load_config(self.path)

    def test_saved_actual_pending_stale_and_no_gpu_worker(self):
        status = dict(worker_pids=[5], worker=dict(pid=5, backend='cuda', gpu_duty_percent=100, monotonic=time.monotonic()))
        config = dict(gpu_duty_percent=70)
        self.assertEqual(duty_status(config,status,True)['active_percent'], 100)
        self.assertTrue(duty_status(config,status,True)['pending_apply'])
        status['worker']['gpu_duty_percent']=70
        self.assertFalse(duty_status(config,status,True)['pending_apply'])
        for change in ({'backend':'cpu'}, {'gpu_duty_percent':None}, {'monotonic':0}, {'pid':99}):
            state=dict(status,worker=dict(status['worker'],**change))
            self.assertIsNone(duty_status(config,state,True)['active_percent'])
        self.assertIsNone(duty_status(config,status,False)['active_percent'])
        self.assertIsNone(duty_status(config,{},True)['active_percent'])

    def test_next_worker_start_rereads_only_duty_without_controller_restart(self):
        original = load_config(self.path)
        lock = mock.Mock();lock.fileno.return_value=9
        worker = Workers(original, lock, self.path)
        with mock.patch.object(worker,'pids',return_value=[]), mock.patch.object(worker,'owned'), mock.patch('meshcore_vanity.controller.psutil.Process'), mock.patch('meshcore_vanity.controller.subprocess.Popen') as popen:
            popen.return_value.pid=42
            worker.start()
            self.assertEqual(popen.call_args.kwargs['env']['MESHCORE_GPU_DUTY_PERCENT'],'100')
            self.assertEqual(self.command('70')[0],0)
            raw=json.loads(self.path.read_text());raw['worker_args']=['--no-gpu'];raw['idle_seconds']=0
            self.path.write_text(json.dumps(raw))
            worker.start()
            self.assertEqual(popen.call_args.kwargs['env']['MESHCORE_GPU_DUTY_PERCENT'],'70')
            self.assertNotIn('--no-gpu', popen.call_args.args[0])
            self.assertEqual(original['idle_seconds'],1800)

    def engine(self, duty=70, gpu=True, capable=True, broad=True):
        (self.root/'engine').mkdir(exist_ok=True)
        base=Config.create(data_directory=self.root/'engine')
        config=replace(base,gpu=replace(base.gpu, backend='cuda', duty_percent=duty, broad_harvest=broad))
        with mock.patch('meshcore_vanity.engine_gpu.detect_capabilities',return_value=dict(gpu=gpu,harvest=True,gpu_duty=capable)), mock.patch('meshcore_vanity.engine_gpu.gpu_name',return_value='device' if gpu else None):
            return KeygenEngine(Path('/fake'),config,queue.Queue())

    def test_reduced_duty_refuses_unsupported_gpu_before_any_process_launch(self):
        with mock.patch('meshcore_vanity.engine_gpu.subprocess.Popen') as launch:
            for kwargs in (dict(capable=False),dict(broad=False)):
                with self.assertRaisesRegex(ValueError,'reduced GPU duty requires'): self.engine(**kwargs)
            launch.assert_not_called()
        self.assertEqual(self.engine(duty=100,capable=False).mode,'gpu')
        self.assertEqual(self.engine(gpu=False,capable=False).mode,'cpu')

    def test_native_acknowledgement_and_pacing_counts_survive_stop_resume(self):
        engine=self.engine()
        self.assertIsNone(engine.snapshot()['gpu_duty_percent'])
        with self.assertRaises(ValueError): engine._harvest_event(dict(type='gpu_ready',duty_percent=100),(0,0.,0),0)
        engine._harvest_event(dict(type='gpu_ready',duty_percent=70),(0,0.,0),0)
        engine.current_process=mock.Mock();engine.current_process.poll.return_value=None
        self.assertEqual(engine.snapshot()['gpu_duty_percent'],70)
        prior=engine._harvest_event(dict(type='pacing',attempts=123,elapsed_secs=.35,replayed_attempts=7,batch_seconds=.35,pause_seconds=.15),(0,0.,0),0)
        engine._harvest_event(dict(type='done',attempts=123,elapsed_secs=.4,replayed_attempts=7),prior,0)
        self.assertEqual(engine.snapshot()['session_attempts'],123)
        engine.save(); restored=self.engine()
        self.assertEqual(restored.snapshot()['harvest_attempts_total'],123)
        self.assertEqual(restored.snapshot()['harvest_replayed_attempts_total'],7)
        self.assertIsNone(restored.snapshot()['gpu_duty_percent'])
        restored._harvest_event(dict(type='done',attempts=77,elapsed_secs=.2,replayed_attempts=0),(0,0.,0),0)
        self.assertEqual(restored.snapshot()['harvest_attempts_total'],200)

    def test_setter_never_calls_service_or_intent_and_keeps_policy(self):
        for mode in ('strict','workstation'):
            resources=dict(gpu='cuda',desktop='logind',gpu_activity_policy=mode)
            self.path.write_text(json.dumps(dict(self.raw,resources=resources)))
            with mock.patch('meshcore_vanity.gpu_policy.platform.system',return_value='Linux'), mock.patch.object(service.NativeService,'operate') as operate, mock.patch('meshcore_vanity.service.write_intent') as intent:
                self.assertEqual(self.command('70')[0],0)
                self.assertEqual(load_config(self.path)['resources'],resources)
                operate.assert_not_called();intent.assert_not_called()

    def test_native_campaign_restart_also_reloads_only_duty(self):
        engine=self.engine(duty=100)
        engine.gpu=replace(engine.gpu,duty_config_path=self.path)
        self.assertEqual(engine._next_duty(),100)
        self.command('70')
        self.assertEqual(engine._next_duty(),70)
        self.assertIsNone(engine.snapshot()['gpu_duty_percent'])
        engine._harvest_event(dict(type='gpu_ready',duty_percent=70),(0,0.,0),0)
        self.assertEqual(engine.active_duty,70)
        engine.capabilities['gpu_duty']=False
        with self.assertRaisesRegex(ValueError,'reduced GPU duty requires'): engine._next_duty()

    def test_capability_detection(self):
        with mock.patch('meshcore_vanity.engine_gpu.subprocess.run',return_value=mock.Mock(stdout='harvest policy-v2 gpu-duty-v1 --gpu-only',returncode=0)):
            self.assertTrue(detect_capabilities(Path('/fake'))['gpu_duty'])
