import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from meshcore_vanity import source_revision
from meshcore_vanity.activity import atomic_json
from meshcore_vanity.controller import load_config, paused_samples, read_intent, write_intent
from meshcore_vanity import service
from meshcore_vanity.deployment import link_to, manifest, restore_intent, restore_policy


class ReadOnlyCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = self.root/'config.json'
        atomic_json(self.config, dict(data_dir=str(self.root/'private data'),
                                    control_dir=str(self.root/'control'), secret='NEVER-DISPLAY-THIS'))

    def call(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = service.main([*args, '--config', str(self.config)])
        return code, output.getvalue()

    def test_locate_is_exact_shell_path_and_contains_no_secrets(self):
        with mock.patch('meshcore_vanity.service.NativeService', side_effect=AssertionError('manager must not be consulted')):
            code, output = self.call('locate','data')
            self.assertEqual(code,0)
            self.assertEqual(output,str(self.root/'private data')+'\n')
            _, output = self.call('locate')
            paths=json.loads(output)
            self.assertEqual(paths['key_file'],str(self.root/'private data/private_keys_by_public_key.json'))
            self.assertNotIn('NEVER-DISPLAY-THIS',output)
            self.assertFalse((self.root/'private data').exists())

    def test_top_delegates_existing_read_only_viewer(self):
        with mock.patch('meshcore_vanity.cli.main', return_value=0) as viewer, \
             mock.patch('meshcore_vanity.service.write_intent', side_effect=AssertionError('no mutation')):
            for arguments in (('top',),('top','20'),('top','5')):
                self.assertEqual(self.call(*arguments)[0],0)
                viewer.assert_called_with(['--top',arguments[1] if len(arguments)>1 else '20',
                                           '--data-dir',str(self.root/'private data')])
            self.assertEqual(self.call('top','0')[0],1)

    def test_status_preserves_json_fields_and_distinguishes_stopped_and_paused(self):
        write_intent(self.root/'control','stop')
        with mock.patch.object(service.NativeService,'info',return_value=dict(installed=True,running=False,boot_enabled=True)), \
             mock.patch.object(service,'service_alive',return_value=True):
            _,output=self.call('status'); value=json.loads(output)
        self.assertFalse(value['enabled'])
        self.assertEqual(value['state'],'not-running')
        self.assertEqual(value['controller_state'],'stopped')
        self.assertEqual(value['search_state'],'manually-paused')
        self.assertEqual(value['boot_startup'],'enabled')
        self.assertEqual(value['worker_pids'],[])

    def test_default_state_is_independent_of_checkout(self):
        value=load_config(self.root/'missing.json')
        self.assertEqual(value['data_dir'],str(Path.home()/'.local/state/meshcore'))

    def test_revision_uses_strict_archive_metadata_not_parent_git(self):
        (self.root/'SOURCE_REVISION').write_text('a'*40+'\n')
        with mock.patch('subprocess.check_output',side_effect=AssertionError('no parent Git lookup')):
            self.assertEqual(source_revision(self.root),'a'*40)
        for value in ('bad','secret\n'+('a'*40), 'b'*39):
            (self.root/'SOURCE_REVISION').write_text(value)
            self.assertIsNone(source_revision(self.root))

    def test_paused_only_samples_admission_files(self):
        config=dict(sources=[dict(name='admission',kind='activity'),dict(name='http',kind='health')])
        with mock.patch('meshcore_vanity.controller.inference_sample',return_value=dict(token=['epoch',2],busy=[])) as sample:
            result=paused_samples(config)
            self.assertEqual(set(result),{'admission'})
            sample.assert_called_once_with(config['sources'][0])


class NativeManagerTests(unittest.TestCase):
    def native(self, mac=False, scope='system'):
        with mock.patch.object(service.platform,'system',return_value='Darwin' if mac else 'Linux'):
            return service.NativeService(dict(service_scope=scope,launchd_label='org.test.meshcore',systemd_unit='test-meshcore'))

    def test_linux_actions_preserve_intent_and_start_stop_preserve_boot(self):
        native=self.native()
        with mock.patch.object(native,'info',return_value=dict(installed=True)), \
             mock.patch.object(native,'command') as command, \
             mock.patch.object(service,'write_intent',side_effect=AssertionError('intent mutation')):
            for action,expected in [('start',('start','test-meshcore')),('stop',('stop','test-meshcore')),
                                    ('enable',('enable','--now','test-meshcore')),('disable',('disable','--now','test-meshcore'))]:
                native.operate(action)
                command.assert_called_with(*expected,change=True)

    def test_user_manager_never_elevates(self):
        native=self.native(scope='user')
        with mock.patch.object(service.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')) as run:
            native.command('stop',native.name,change=True)
        self.assertEqual(run.call_args.args[0],['systemctl','--user','stop','test-meshcore'])

    def test_missing_service_does_not_run_manager_mutation(self):
        native=self.native()
        with mock.patch.object(native,'info',return_value=dict(installed=False)), mock.patch.object(native,'command') as command:
            with self.assertRaisesRegex(ValueError,'not installed'):native.operate('start')
            command.assert_not_called()

    def test_launchd_start_preserves_disabled_override_even_on_failure(self):
        native=self.native(mac=True)
        for fail in (False,True):
            def operation(*args,**kwargs):
                if fail and args[0]=='bootstrap':raise ValueError('failure')
            with mock.patch.object(native,'info',return_value=dict(installed=True,loaded=False,boot_enabled=False)), \
                 mock.patch.object(native,'command',side_effect=operation) as command:
                if fail:
                    with self.assertRaises(ValueError):native.operate('start')
                else:native.operate('start')
                self.assertEqual([c.args[0] for c in command.call_args_list],['enable','bootstrap','disable'])

    def test_launchd_stop_does_not_change_boot_policy(self):
        native=self.native(mac=True)
        with mock.patch.object(native,'info',return_value=dict(installed=True,loaded=True,boot_enabled=True)), \
             mock.patch.object(native,'command') as command:
            native.operate('stop')
            command.assert_called_once_with('bootout',native.target,change=True)

    def test_launchd_disable_and_enable(self):
        native=self.native(mac=True)
        with mock.patch.object(native,'info',return_value=dict(installed=True,loaded=True,boot_enabled=True)), \
             mock.patch.object(native,'command') as command:
            native.operate('disable')
            self.assertEqual([c.args[0] for c in command.call_args_list],['bootout','disable'])
        with mock.patch.object(native,'info',return_value=dict(installed=True,loaded=False,boot_enabled=False)), \
             mock.patch.object(native,'command') as command:
            native.operate('enable')
            self.assertEqual([c.args[0] for c in command.call_args_list],['enable','bootstrap'])


class PromotionTests(unittest.TestCase):
    def test_promotion_keeps_internal_environment_and_refuses_real_current_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve(); old=root/'old';new=root/'new';old.mkdir();new.mkdir()
            (new/'.venv').mkdir(); (new/'.venv/marker').write_text(str(new))
            current=root/'current'; current.symlink_to(old)
            link_to(new,current)
            self.assertEqual(current.resolve(),new)
            self.assertEqual((current/'.venv/marker').read_text(),str(new))
            self.assertTrue(old.is_dir())
            directory=root/'real';directory.mkdir()
            with self.assertRaises(ValueError):link_to(new,directory)
            self.assertTrue(directory.is_dir())

    def test_backup_manifest_catches_key_mode_changes_and_all_persistent_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); control=root/'control';control.mkdir()
            key=root/'keys.private';key.write_text('private test fixture');key.chmod(0o600)
            (root/'history.private.jsonl').write_text('history')
            atomic_json(control/'intent.json',dict(enabled=False))
            expected=manifest(root,control)
            atomic_json(control/'inference.json',dict(sequence=20))
            self.assertEqual(manifest(root,control),expected)
            key.chmod(0o644)
            self.assertNotEqual(manifest(root,control),expected)

    def test_restore_intent_and_all_four_running_boot_combinations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);control=root/'control';backup=root/'backup';backup.mkdir()
            write_intent(control,'stop')
            original=(control/'intent.json').read_bytes()
            (backup/'intent.original.json').write_bytes(original)
            write_intent(control,'start');restore_intent(backup,control)
            self.assertEqual((control/'intent.json').read_bytes(),original)
        for boot,running,expected in [(True,True,['enable']),(True,False,['enable','stop']),
                                      (False,True,['disable','start']),(False,False,['disable'])]:
            native=mock.Mock();restore_policy(native,dict(boot_enabled=boot,running=running))
            self.assertEqual([c.args[0] for c in native.operate.call_args_list],expected)


class CompletePromotionTests(unittest.TestCase):
    def test_move_alias_promotion_and_rollback_keep_post_upgrade_results(self):
        from argparse import Namespace
        from meshcore_vanity import deployment as d
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp).resolve();old=home/'old';old.mkdir();stage=home/'stage';stage.mkdir()
            (stage/'.venv').mkdir();(stage/'SOURCE_REVISION').write_text('a'*40)
            data=old/'data';control=data/'control';control.mkdir(parents=True)
            key=data/'private_keys_by_public_key.json';key.write_text('fixture');key.chmod(0o600)
            write_intent(control,'stop'); intent=(control/'intent.json').read_bytes()
            config_path=home/'config.json';atomic_json(config_path,dict(data_dir=str(data),control_dir=str(control),
                    idle_seconds=1800,resources=dict(gpu='cuda'),sources=[]))
            native=mock.Mock();native.mac=False;native.scope='system'
            service_path=home/'service';service_path.write_text('old unit')
            before=dict(installed=True,boot_enabled=True,running=True,path=str(service_path))
            native.info.return_value=before
            wrapper=home/'.local/bin/meshcore';wrapper.parent.mkdir(parents=True);wrapper.write_text('old wrapper')
            def fake_prepare(config,path):
                target=stage/'.service-install';target.mkdir(exist_ok=True)
                (target/'service').write_text('new unit');wrapper.write_text('new wrapper')
            def fake_install(native,source,destination):
                __import__('shutil').copy2(source,destination)
            args=Namespace(revision='a'*40,backend='cuda',config=config_path,expect_app=old,
                           expect_data=data,data_dir=home/'state',check_controls=False)
            state=dict(revision='a'*12,state='disabled',enabled=False,worker_pids=[],idle_delay_seconds=1800)
            with mock.patch.object(d,'ROOT',stage),mock.patch.object(d.sys,'prefix',str(stage/'.venv')), \
                 mock.patch.object(Path,'home',return_value=home),mock.patch.object(d,'NativeService',return_value=native), \
                 mock.patch.object(d,'check_existing'),mock.patch.object(d,'prepare',side_effect=fake_prepare), \
                 mock.patch.object(d,'native_install',side_effect=fake_install), \
                 mock.patch.object(d.subprocess,'check_output',return_value='cuda\n'), \
                 mock.patch.object(d.subprocess,'run'),mock.patch.object(d,'wait_status',return_value=state), \
                 contextlib.redirect_stdout(io.StringIO()):
                d.upgrade(args)
                backups=list((home/'.local/state/meshcore-upgrades').iterdir());self.assertEqual(len(backups),1)
                self.assertTrue(data.is_symlink());self.assertEqual(data.resolve(),home/'state')
                self.assertEqual((home/'.local/share/meshcore/current').resolve(),stage)
                self.assertEqual((home/'state/control/intent.json').read_bytes(),intent)
                self.assertEqual((home/'state/private_keys_by_public_key.json').stat().st_mode & 0o777,0o600)
                (home/'state/new-results').write_text('new result after upgrade')
                d.rollback(Namespace(backup=backups[0]))
                self.assertEqual(wrapper.read_text(),'old wrapper')
                self.assertEqual(service_path.read_text(),'old unit')
                self.assertEqual((data/'new-results').read_text(),'new result after upgrade')
                self.assertEqual((data/'control/intent.json').read_bytes(),intent)
                self.assertFalse((home/'.local/share/meshcore/current').exists())


class ShutdownRaceTests(unittest.TestCase):
    def holder(self, root, delay):
        import sys
        process=subprocess.Popen([sys.executable,'-c',
            'import fcntl,sys,time; f=open(sys.argv[1],"a+"); fcntl.flock(f,fcntl.LOCK_EX); '
            'print("ready",flush=True); time.sleep(float(sys.argv[2]))',str(root/'.harvester.lock'),str(delay)],
            stdout=subprocess.PIPE,text=True)
        self.addCleanup(lambda: process.stdout.close())
        def cleanup():
            if process.poll() is None:process.terminate()
            process.wait(timeout=3)
        self.addCleanup(cleanup)
        self.assertEqual(process.stdout.readline().strip(),'ready')
        return process

    def test_existing_inode_waits_for_old_descriptor_release(self):
        import time
        from meshcore_vanity.deployment import stopped_data_lock
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/'.harvester.lock';path.write_text('controller=123\n')
            inode=path.stat().st_ino
            self.holder(root,.35)
            started=time.monotonic()
            with stopped_data_lock(root,timeout=2):
                self.assertGreater(time.monotonic()-started,.2)
                self.assertEqual(path.stat().st_ino,inode)
                self.assertEqual(path.read_text(),'controller=123\n')

    def test_lock_timeout_identifies_holder_and_preserves_state(self):
        from meshcore_vanity.deployment import stopped_data_lock
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);state=root/'private-results';state.write_text('unchanged')
            process=self.holder(root,5);inode=(root/'.harvester.lock').stat().st_ino
            with mock.patch('meshcore_vanity.deployment.subprocess.run',return_value=subprocess.CompletedProcess([],0,str(process.pid)+'\n','')):
                with self.assertRaisesRegex(ValueError,f'holder PIDs: {process.pid}'):
                    with stopped_data_lock(root,timeout=.03):self.fail('must not enter mutation section')
            self.assertEqual(state.read_text(),'unchanged')
            self.assertEqual((root/'.harvester.lock').stat().st_ino,inode)
            self.assertIsNone(process.poll())

    def test_launchd_waits_for_identified_processes_after_unload(self):
        with mock.patch.object(service.platform,'system',return_value='Darwin'):
            native=service.NativeService({})
        process=mock.Mock(pid=42);child=mock.Mock(pid=43);process.children.return_value=[child]
        for remaining in ([],[child]):
            with mock.patch.object(native,'info',return_value=dict(installed=True,loaded=True,pid=42,boot_enabled=True)), \
                 mock.patch.object(native,'command') as command, \
                 mock.patch.object(service.psutil,'Process',return_value=process), \
                 mock.patch.object(service.psutil,'wait_procs',return_value=([],remaining)) as wait:
                if remaining:
                    with self.assertRaisesRegex(ValueError,'still running PIDs 43'):native.operate('stop')
                else:native.operate('stop')
                command.assert_called_once_with('bootout',native.target,change=True)
                wait.assert_called_once_with([process,child],timeout=12)

    def test_launchd_parses_native_enabled_disabled_and_boolean_overrides(self):
        with mock.patch.object(service.platform,'system',return_value='Darwin'):
            native=service.NativeService(dict(launchd_label='org.test.meshcore'))
        for value,expected in [('disabled',False),('enabled',True),('true',False),('false',True),('unknown',None)]:
            def response(*args,**kwargs):
                text=('pid = 42\n' if args[0]=='print' else f'disabled services = {{ "org.test.meshcore" => {value} }}')
                return subprocess.CompletedProcess([],0,text,'')
            with mock.patch.object(native,'command',side_effect=response),mock.patch.object(Path,'is_file',return_value=True):
                info=native.info();self.assertEqual(info['boot_enabled'],expected);self.assertEqual(info['pid'],42)

if __name__=='__main__':unittest.main()
