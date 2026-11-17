"""Actual controller/process/lock integration with disposable identities."""
import asyncio
import io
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

from meshcore_vanity.activity import Activity, atomic_json
from meshcore_vanity.config import Config
from meshcore_vanity.controller import write_intent
from meshcore_vanity.import_handoff import HandoffError, ImportHandoff
from meshcore_vanity import private_transfer as transfer
from meshcore_vanity.storage import acquire_single_instance_lock, checkpoint, rank_private_records, read_verified_json
from test_merge import genuine_record
from test_private_transfer import frame

ROOT = Path(__file__).resolve().parents[1]


class ImportHandoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records = [genuine_record('controller-import-'+str(i)) for i in range(6)]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.control = self.root/'control'  # Exercise a non-default control path.
        self.config = Config.create(data_directory=self.root/'data')
        checkpoint(*rank_private_records([self.records[0]], self.config.boards),
                   17, 1.5, 1, 'test', False, self.config)
        self.host = dict(data_dir=str(self.config.paths.data_directory), control_dir=str(self.control),
                         idle_seconds=30, gpu_duty_percent=45,
                         resources=dict(gpu='none', desktop='unused', cpu_busy_cores=1000, min_memory_gib=0),
                         worker_args=['--no-gpu', '--cpu-workers', '1'], sources=[],
                         service_scope='user')
        self.path = self.root/'host.json'
        self.errors = io.StringIO()
        self.process = None
        self.log = (self.root/'controller.log').open('w')
        self.addCleanup(self.log.close)
        self.addCleanup(self.stop_controller)
        write_intent(self.control, 'start')

    def stop_controller(self):
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.SIGCONT)
            self.process.terminate()
            self.process.wait(timeout=10)

    def start(self, paused=False, delay=30, isolated_cpu=False):
        self.host['idle_seconds'] = delay
        atomic_json(self.path, self.host)
        if paused:
            write_intent(self.control, 'stop')
        self.original_config = self.path.read_bytes()
        self.original_intent = (self.control/'intent.json').read_bytes()
        command = [sys.executable, '-m', 'meshcore_vanity.controller', '--config', str(self.path)]
        if isolated_cpu and hasattr(os, 'sched_getaffinity'):
            # Production CPU workers select the first available cores. Give this
            # disposable worker a different permitted core so concurrent live
            # harvesting cannot starve its progress/checkpoint assertions. Use a
            # child bootstrap rather than preexec_fn in the threaded test runner.
            cpu = max(os.sched_getaffinity(0))
            command = [sys.executable, '-c',
                       f"import os,runpy; os.sched_setaffinity(0, {{{cpu}}}); "
                       "runpy.run_module('meshcore_vanity.controller', run_name='__main__')",
                       '--config', str(self.path)]
        self.process = subprocess.Popen(command, cwd=ROOT, stdout=self.log, stderr=self.log)
        return self.wait(lambda s: s.get('controller_pid') == self.process.pid
                         and s.get('import_handoff', {}).get('writer_lock'))

    def wait(self, predicate, timeout=12):
        deadline = time.monotonic()+timeout
        state = {}
        while time.monotonic() < deadline:
            try:
                state = json.loads((self.control/'controller.json').read_text())
                if predicate(state):
                    return state
            except (OSError, ValueError):
                pass
            time.sleep(.05)
        self.fail('controller wait expired: '+str(state.get('state'))+' '+(self.root/'controller.log').read_text())

    def imported(self, records):
        return transfer.import_keys(self.config, io.StringIO(frame(records)), self.errors, control=self.control)

    def hold(self, timeout=3):
        return ImportHandoff(self.config.paths, self.control, acquire_single_instance_lock, self.errors, timeout)

    def assert_restored(self, enabled=True, intent=None):
        state = self.wait(lambda s: s['import_handoff']['writer_lock'] and s['import_handoff']['phase']=='owned')
        self.assertEqual(state['controller_pid'], self.process.pid)
        self.assertEqual(state['enabled'], enabled)
        self.assertEqual((self.control/'intent.json').read_bytes(), intent or self.original_intent)
        self.assertEqual(self.path.read_bytes(), self.original_config)
        self.assertFalse((self.control/'import-hold.json').exists())
        return state

    def test_stopped_destination_stays_stopped_without_service_calls(self):
        atomic_json(self.path, self.host)
        write_intent(self.control, 'stop')
        intent = (self.control/'intent.json').read_bytes()
        with mock.patch('meshcore_vanity.service.NativeService.operate', side_effect=AssertionError('service mutation')):
            result = self.imported([self.records[1]])
        self.assertTrue(result['changed'])
        self.assertFalse((self.control/'controller.json').exists())
        self.assertEqual((self.control/'intent.json').read_bytes(), intent)
        self.assertFalse((self.control/'import-hold.json').exists())

    def test_running_idle_and_manually_paused_preserve_intent_duty_and_service(self):
        for paused in (False, True):
            self.start(paused=paused)
            result = self.imported([self.records[1 if not paused else 2]])
            self.assertTrue(result['changed'])
            state = self.assert_restored(enabled=not paused)
            self.assertFalse(state['worker_pids'])
            if paused:
                self.assertEqual(state['state'], 'disabled')
            else:
                self.assertLess(state['idle_seconds'], 2)
            before = self.config.paths.private_state.read_bytes()
            self.assertFalse(self.imported([self.records[1 if not paused else 2]])['changed'])
            self.assertEqual(self.config.paths.private_state.read_bytes(), before)
            self.stop_controller()

    def test_active_worker_checkpoints_then_reloads_import_before_writing(self):
        self.start(delay=.5, isolated_cpu=True)
        self.wait(lambda s: s['state']=='searching' and s.get('worker', {}).get('cpu_keys_per_second', 0)>0,
                  timeout=20)
        result = self.imported([self.records[1]])
        self.assertTrue(result['changed'])
        committed = read_verified_json(self.config.paths.private_state)
        self.assertGreater(committed['cpu_attempts_total'], 17)
        self.assertIn(self.records[1]['public_key'], read_verified_json(self.config.paths.private_key_map)['keys'])
        self.assert_restored()
        self.wait(lambda s: s['state']=='searching' and s.get('worker', {}).get('cpu_keys_per_second', 0)>0,
                  timeout=20)
        write_intent(self.control, 'stop')
        self.wait(lambda s: s['state']=='disabled' and not s['worker_pids'])
        after = read_verified_json(self.config.paths.private_state)
        self.assertGreater(after['cpu_attempts_total'], committed['cpu_attempts_total'])
        self.assertIn(self.records[1]['public_key'], read_verified_json(self.config.paths.private_key_map)['keys'])

    def test_invalid_and_interrupted_input_never_requests_pause(self):
        self.start()
        before = self.config.paths.private_state.read_bytes()
        with mock.patch.object(transfer, 'ImportHandoff', side_effect=AssertionError('pause before validation')):
            for content in (frame([self.records[1]]).split('END')[0], 'bad\n'):
                with self.assertRaises(transfer.TransferError):
                    transfer.import_keys(self.config, io.StringIO(content), self.errors, control=self.control)
            class Interrupted(io.StringIO):
                def readline(self, _limit):
                    raise KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                transfer.import_keys(self.config, Interrupted(), self.errors, control=self.control)
        self.assertEqual(self.config.paths.private_state.read_bytes(), before)
        self.assert_restored()
        self.assertIsNone(self.wait(lambda s: True)['import_handoff']['completed_token'])

    def test_latest_manual_intent_during_hold_wins_both_directions(self):
        self.start()
        for action in ('stop', 'start'):
            with self.hold():
                write_intent(self.control, action)
                intent = (self.control/'intent.json').read_bytes()
                self.wait(lambda s: s['enabled']==(action=='start'))
            self.assert_restored(enabled=action=='start', intent=intent)

    def test_merge_failure_and_ordinary_interruption_release_hold(self):
        self.start()
        before = self.config.paths.private_state.read_bytes()
        for exception in (OSError('disposable disk failure'), KeyboardInterrupt()):
            with mock.patch.object(transfer, 'checkpoint', side_effect=exception):
                with self.assertRaises(type(exception)):
                    self.imported([self.records[2]])
            self.assert_restored()
            self.assertEqual(self.config.paths.private_state.read_bytes(), before)

    def test_expired_lease_cannot_resume_until_actual_writer_lock_is_free(self):
        self.start(delay=.2)
        with self.hold() as handoff:
            request = dict(handoff.request, expires=time.monotonic()+.1)
            atomic_json(self.control/'import-hold.json', request)
            self.wait(lambda s: s['import_handoff']['phase']=='waiting-for-writer')
            time.sleep(.4)
            state = self.wait(lambda s: True)
            self.assertFalse(state['worker_pids'])
            self.assertFalse(state['import_handoff']['writer_lock'])
        self.assert_restored()

    def test_importer_disappears_recovers_without_durable_pause(self):
        self.start()
        code = '''import sys,time
from pathlib import Path
from meshcore_vanity.config import Config
from meshcore_vanity.storage import acquire_single_instance_lock
from meshcore_vanity.import_handoff import ImportHandoff
config=Config.create(data_directory=Path(sys.argv[1]))
with ImportHandoff(config.paths,Path(sys.argv[2]),acquire_single_instance_lock,sys.stderr):
    print('held',flush=True)
    time.sleep(60)
'''
        child = subprocess.Popen([sys.executable, '-c', code, str(self.config.paths.data_directory), str(self.control)],
                                 cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            import select
            self.assertTrue(select.select([child.stdout], [], [], 10)[0])
            self.assertEqual(child.stdout.readline().strip(), 'held')
            child.kill();child.wait(timeout=5)
            state = self.wait(lambda s: s['import_handoff']['writer_lock'], timeout=3)
            self.assertEqual(state['controller_pid'], self.process.pid)
            self.assertEqual((self.control/'intent.json').read_bytes(), self.original_intent)
            self.assertFalse((self.control/'import-hold.json').exists())
            self.assertTrue(self.imported([self.records[3]])['changed'])
            self.assert_restored()
        finally:
            if child.poll() is None:child.kill();child.wait(timeout=5)
            child.stdout.close();child.stderr.close()

    def test_handoff_timeout_does_not_stop_or_kill_unresponsive_controller(self):
        self.start()
        self.process.send_signal(signal.SIGSTOP)
        try:
            with self.assertRaisesRegex(HandoffError, 'handoff timed out'):
                with self.hold(timeout=.2):pass
            self.assertIsNone(self.process.poll())
            self.assertFalse((self.control/'import-hold.json').exists())
        finally:
            self.process.send_signal(signal.SIGCONT)
        self.assert_restored()

    def test_real_signal_cleanup_and_deferred_signal_after_commit(self):
        self.start()
        before=self.config.paths.private_state.read_bytes()
        code='''import sys,time
from meshcore_vanity import private_transfer as transfer,service
original=transfer.read_snapshot
def delayed(*args,**kwargs):
    print('snapshot hold reached',file=sys.stderr,flush=True)
    time.sleep(20)
    return original(*args,**kwargs)
transfer.read_snapshot=delayed
raise SystemExit(service.main())
'''
        child=subprocess.Popen([sys.executable,'-c',code,'importprivate','--config',str(self.path)],
                               cwd=ROOT,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            child.stdin.write(frame([self.records[1]]));child.stdin.close();child.stdin=None
            import select
            deadline=time.monotonic()+10
            while time.monotonic()<deadline:
                if select.select([child.stderr],[],[],.2)[0] and 'snapshot hold reached' in child.stderr.readline():
                    break
            else:self.fail('import never acquired the handoff')
            child.send_signal(signal.SIGTERM)
            out,err=child.communicate(timeout=10)
            self.assertEqual(child.returncode,130,err)
            self.assertFalse(out)
            self.assertEqual(self.config.paths.private_state.read_bytes(),before)
            self.assert_restored()
        finally:
            if child.poll() is None:child.kill();child.wait(timeout=5)
        original=transfer.checkpoint
        def commit_then_signal(*args,**kwargs):
            original(*args,**kwargs)
            os.kill(os.getpid(),signal.SIGTERM)
        with transfer.interrupts(), mock.patch.object(transfer,'checkpoint',side_effect=commit_then_signal):
            with self.assertRaises(KeyboardInterrupt):self.imported([self.records[2]])
        self.assertIn('merge committed; temporary hold released',self.errors.getvalue())
        self.assertIn(self.records[2]['public_key'],read_verified_json(self.config.paths.private_key_map)['keys'])
        self.assert_restored()

    def test_interactive_paste_holds_running_controller_and_restores_echo(self):
        import pty,select,termios
        self.start()
        master,slave=pty.openpty();original=termios.tcgetattr(slave)
        child=subprocess.Popen([sys.executable,'-m','meshcore_vanity.service','importprivate','--config',str(self.path)],
                               cwd=ROOT,stdin=slave,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            self.assertTrue(select.select([child.stderr],[],[],10)[0])
            self.assertIn(b'Echo is disabled',child.stderr.readline())
            self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
            os.write(master,(self.records[1]['private_key']+'\n').encode());os.write(master,b'\x04')
            out,err=child.communicate(timeout=15)
            self.assertEqual(child.returncode,0,err.decode());self.assertFalse(out)
            self.assertEqual(termios.tcgetattr(slave),original)
            self.assertNotIn(self.records[1]['private_key'],err.decode())
            state=self.assert_restored()
            self.assertIsNotNone(state['import_handoff']['completed_token'])
        finally:
            if child.poll() is None:child.kill();child.wait(timeout=5)
            os.close(master);os.close(slave)

    def test_second_controller_cannot_take_over_during_released_data_lock(self):
        self.start()
        with self.hold() as handoff:
            handoff.lock.close();handoff.lock=None
            other=subprocess.run([sys.executable,'-m','meshcore_vanity.controller','--config',str(self.path)],
                                 cwd=ROOT,capture_output=True,text=True,timeout=5)
            self.assertNotEqual(other.returncode,0)
            self.assertIn('another controller owns this control directory',other.stderr)
            self.assertIsNone(self.process.poll())
        self.assert_restored()

    def test_concurrent_cli_imports_serialize_and_preserve_both_results(self):
        self.start()
        code = '''import time
from meshcore_vanity import private_transfer as transfer,service
original=transfer.read_snapshot
def delayed(*args,**kwargs):
    time.sleep(.4)
    return original(*args,**kwargs)
transfer.read_snapshot=delayed
raise SystemExit(service.main())
'''
        children=[]
        try:
            for record in self.records[1:3]:
                child=subprocess.Popen([sys.executable,'-c',code,'importprivate','--config',str(self.path)],
                                       cwd=ROOT,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
                children.append(child);child.stdin.write(frame([record]));child.stdin.close();child.stdin=None
            for child in children:
                out,err=child.communicate(timeout=20)
                self.assertEqual(child.returncode,0,err);self.assertEqual(out,'')
                self.assertNotIn('sudo',err)
                for record in self.records:self.assertNotIn(record['private_key'],err)
            keys=read_verified_json(self.config.paths.private_key_map)['keys']
            self.assertTrue(all(r['public_key'] in keys for r in self.records[:3]))
            self.assert_restored()
        finally:
            for child in children:
                if child.poll() is None:child.kill();child.wait(timeout=5)

    def test_inference_admission_and_resource_failure_guard_handoff_resume(self):
        activity=Activity(self.control)
        self.addCleanup(activity.closed.set)
        self.host['sources']=[dict(name='admission',kind='activity',path=str(activity.path))]
        self.start(delay=.4)
        self.wait(lambda s:s['state']=='searching' and s['worker_pids'])
        with self.hold():
            activity.change(1)
            asyncio.run(activity.wait_for_yield())
            self.assertFalse(self.wait(lambda s: True)['worker_pids'])
        state=self.wait(lambda s:s['state']=='waiting' and any('admission' in r for r in s['reasons']))
        self.assertFalse(state['worker_pids'])
        activity.change(-1)
        self.wait(lambda s:s['state']=='searching' and s['worker_pids'])
        # A missing required activity monitor is a hard failure after release.
        with self.hold():
            activity.closed.set();activity.thread.join(timeout=2);activity.path.unlink()
        state=self.wait(lambda s:s['state']=='monitor-unavailable')
        self.assertFalse(state['worker_pids'])
        self.stop_controller()
        self.host['sources']=[]
        self.host['resources']['min_memory_gib']=1_000_000
        self.start(delay=.2)
        self.assertTrue(self.imported([self.records[4]])['changed'])
        state=self.wait(lambda s:s['state']=='waiting' and any('memory' in r for r in s['reasons']))
        self.assertFalse(state['worker_pids'])

    def test_committed_merge_with_failed_restoration_reports_separate_outcomes(self):
        self.start()
        original=transfer.checkpoint
        def commit_then_stop(*args,**kwargs):
            result=original(*args,**kwargs)
            self.stop_controller()
            return result
        real=ImportHandoff
        def short(*args,**kwargs):return real(*args,**kwargs,timeout=.3)
        with mock.patch.object(transfer,'checkpoint',side_effect=commit_then_stop), \
             mock.patch.object(transfer,'ImportHandoff',side_effect=short):
            with self.assertRaisesRegex(HandoffError,'merge committed; controller restoration not confirmed.*meshcore restart'):
                self.imported([self.records[5]])
        self.assertIn(self.records[5]['public_key'],read_verified_json(self.config.paths.private_key_map)['keys'])
        self.assertFalse((self.control/'import-hold.json').exists())
        self.assertEqual((self.control/'intent.json').read_bytes(),self.original_intent)


if __name__ == '__main__':
    unittest.main()
