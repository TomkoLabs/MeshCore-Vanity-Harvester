"""Locked workstation GPU diagnostics never override independent hard guards."""
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from meshcore_vanity import service
from meshcore_vanity.activity import atomic_json
from meshcore_vanity.controller import load_config
from meshcore_vanity.gpu_policy import GPUActivity, policy_info, policy_mode
from meshcore_vanity.idle import IdlePolicy
from meshcore_vanity.monitors import Resources


class LockedWorkstationTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.
        self.level = '95'
        self.compute = b'456, /opt/desktop/editor\n789, /usr/bin/virtual-machine\n'
        self.free = '8192'
        self.available = 32*1024**3
        self.owned = {100}
        self.sessions = {'2': dict(Type='x11', Remote='no', LockedHint='yes', IdleHint='no', IdleSinceHintMonotonic='0')}
        self.fail = False
        self.policy = IdlePolicy(1800, require_locked_desktop=True)
        for target, kwargs in (
            ('command', dict(side_effect=self.command)),
            ('psutil.process_iter', dict(return_value=[])),
            ('psutil.virtual_memory', dict(side_effect=lambda: SimpleNamespace(available=self.available))),
            ('time.monotonic', dict(side_effect=lambda: self.now)),
            ('time.time', dict(side_effect=lambda: 10000+self.now)),
        ):
            p = mock.patch('meshcore_vanity.monitors.'+target, **kwargs)
            p.start(); self.addCleanup(p.stop)
        p=mock.patch('meshcore_vanity.gpu_policy.platform.system',return_value='Linux')
        p.start();self.addCleanup(p.stop)
        self.resources = dict(gpu='cuda', desktop='logind', gpu_activity_policy='workstation')
        self.monitor = Resources(self.resources, lambda: self.owned)

    def command(self, args):
        if self.fail: raise TimeoutError('monitor read timed out')
        if args[0] == 'loginctl':
            if args[1] == 'list-sessions':
                return ''.join(sid+' 1000 owner seat0\n' for sid in self.sessions).encode()
            return ''.join(k+'='+v+'\n' for k,v in self.sessions[args[2]].items()).encode()
        if args[1].startswith('--query-compute-apps='): return self.compute
        return (self.free+', '+self.level+'\n').encode()

    def tick(self, inference=False, enabled=True):
        self.now += .5
        try: resources = self.monitor()
        except (ValueError, TimeoutError) as error: resources = dict(error=type(error).__name__)
        return self.policy.update(self.now, 10000+self.now, enabled, {
            'resources': dict(resources, observed=self.now),
            'inference': dict(token=0, observed=self.now, busy=['request'] if inference else []),
        })

    def advance(self, seconds, **kwargs):
        for _ in range(round(seconds*2)): result=self.tick(**kwargs)
        return result

    def reach_search(self):
        self.assertEqual(self.tick()['idle_seconds'],0)
        result=self.advance(1799.5)
        self.assertEqual(result['idle_seconds'],1799.5)
        self.assertEqual(result['state'],'waiting')
        result=self.tick()
        self.assertEqual(result['idle_seconds'],1800)
        self.assertEqual(result['state'],'searching')
        self.assertFalse(result['reasons'])
        self.assertFalse(result['startup_hold_reasons'])
        self.owned.add(101)
        return result

    def test_full_locked_window_persistent_contexts_high_utilization_and_running(self):
        self.reach_search()
        self.assertEqual(self.advance(20)['state'],'searching')
        diag=self.monitor()['gpu_activity']
        self.assertEqual(diag['utilization_role'],'diagnostic')
        self.assertEqual(diag['external_cuda_role'],'diagnostic')
        self.assertEqual(diag['utilization_percent'],95)
        self.assertEqual([p['pid'] for p in diag['external_cuda_processes']],[456,789])
        self.assertEqual(diag['external_cuda_processes'][0]['name'],'/opt/desktop/editor')
        self.assertTrue(all(not p['blocking'] for p in diag['external_cuda_processes']))
        self.assertFalse(diag['guard_applies']);self.assertFalse(diag['pending'])
        self.assertIsNone(diag['threshold_percent']);self.assertIsNone(diag['grace_seconds'])
        self.assertIsNone(diag['last_trigger'])

    def test_new_contexts_and_utilization_at_deadline_do_not_hold_or_reset(self):
        self.compute=b'';self.level='0';self.tick();self.advance(1799.5)
        self.compute=b'999, newly-started-workload\n';self.level='100'
        result=self.tick();self.assertEqual(result['state'],'searching')
        self.assertEqual(result['idle_seconds'],1800)
        self.owned.add(101);self.compute+=b'888, another-workload\n'
        self.assertEqual(self.tick()['state'],'searching')

    def test_unlock_yields_with_unchanged_idle_timestamp_and_idle_hint_yes(self):
        self.sessions['2']['IdleHint']='yes';self.reach_search()
        self.sessions['2']['LockedHint']='no';result=self.tick()
        self.assertEqual(result['state'],'waiting');self.assertEqual(result['idle_seconds'],0)
        self.assertIn('resources: desktop session changed',result['reasons'])
        self.assertEqual(self.advance(10)['idle_seconds'],0)
        self.owned={100};self.sessions['2']['LockedHint']='yes'
        self.tick();self.tick()
        self.assertEqual(self.advance(1799.5)['state'],'waiting')
        self.assertEqual(self.tick()['state'],'searching')

    def test_unlocked_blanked_or_unknown_lock_never_qualifies(self):
        for lock in ('no','', 'unknown',None):
            with self.subTest(lock=lock):
                self.sessions['2']['IdleHint']='yes'
                if lock is None:self.sessions['2'].pop('LockedHint',None)
                else:self.sessions['2']['LockedHint']=lock
                self.assertFalse(self.monitor()['desktop_lock']['confirmed'])
                self.assertEqual(self.advance(2)['idle_seconds'],0)

    def test_no_graphical_or_unverified_session_never_qualifies(self):
        for sessions in ({},{'2':dict(Type='tty',Remote='no')},
                         {'2':dict(LockedHint='yes',Remote='no')},
                         {'2':dict(Type='x11',LockedHint='yes')}):
            self.sessions=sessions
            result=self.advance(2)
            self.assertEqual(result['state'],'waiting');self.assertEqual(result['idle_seconds'],0)

    def test_multiple_local_graphical_sessions_all_require_lock(self):
        self.sessions['3']=dict(self.sessions['2'],Type='wayland',LockedHint='no',IdleHint='yes')
        self.assertEqual(self.advance(2)['idle_seconds'],0)
        self.sessions['3']['LockedHint']='yes';self.tick();self.tick()
        self.assertGreater(self.advance(2)['idle_seconds'],0)
        self.sessions['3'].pop('LockedHint')
        self.assertEqual(self.tick()['idle_seconds'],0)

    def test_explicit_remote_session_is_not_local_eligibility(self):
        self.sessions['3']=dict(Type='x11',Remote='yes',LockedHint='no',IdleHint='no')
        self.assertTrue(self.monitor()['desktop_lock']['confirmed'])
        self.sessions.pop('2')
        self.assertFalse(self.monitor()['desktop_lock']['confirmed'])

    def test_all_local_locked_sessions_can_complete_full_countdown(self):
        self.sessions['3']=dict(self.sessions['2'],Type='wayland')
        self.reach_search()

    def test_priority_request_wins_over_informational_cached_context(self):
        self.resources['cached_gpu_process_patterns']=['configured-server']
        self.compute=b'456, configured-server\n';self.monitor=Resources(self.resources,lambda:self.owned)
        self.reach_search()
        result=self.tick(inference=True)
        self.assertEqual(result['state'],'waiting');self.assertEqual(result['idle_seconds'],0)
        self.assertIn('inference: request',result['reasons'])
        self.assertFalse(self.monitor()['gpu_activity']['external_cuda_processes'][0]['blocking'])
        self.owned={100};self.assertEqual(self.tick()['idle_seconds'],0)
        self.assertEqual(self.advance(1799.5)['state'],'waiting')
        self.assertEqual(self.tick()['state'],'searching')

    def test_hard_resource_blockers_yield_while_contexts_remain_visible(self):
        self.reach_search()
        for kind in ('memory','vram','cpu'):
            with self.subTest(kind=kind):
                self.available=0 if kind=='memory' else 32*1024**3
                self.free='100' if kind=='vram' else '8192'
                self.monitor.cpu_gate.update=mock.Mock(return_value=kind=='cpu')
                result=self.tick();self.assertEqual(result['idle_seconds'],0)
                self.assertEqual(result['state'],'waiting');self.assertTrue(result['reasons'])
                self.available=32*1024**3;self.free='8192'
                self.monitor.cpu_gate.update=mock.Mock(return_value=False)
                self.assertEqual(self.tick()['idle_seconds'],0)
                self.assertEqual(self.advance(2)['state'],'waiting')

    def test_manual_stop_remains_disabled(self):
        self.reach_search();result=self.tick(enabled=False)
        self.assertEqual(result['state'],'disabled');self.assertEqual(result['idle_seconds'],0)
        self.assertEqual(self.advance(5,enabled=False)['state'],'disabled')
        self.assertEqual(self.tick()['idle_seconds'],0)

    def test_required_monitor_failure_yields_and_restarts_full_cooldown(self):
        self.reach_search();self.fail=True;result=self.tick()
        self.assertEqual(result['state'],'monitor-unavailable');self.assertEqual(result['idle_seconds'],0)
        self.fail=False;self.owned={100}
        self.assertEqual(self.tick()['idle_seconds'],0)
        self.assertEqual(self.advance(1799.5)['state'],'waiting')
        self.assertEqual(self.tick()['state'],'searching')

    def test_fresh_lock_and_all_monitor_observations_required_at_deadline(self):
        self.tick();self.advance(1799.5);sample=self.monitor()
        for kind in ('resource','lock','absent-lock','future-lock','inference','future-inference'):
            with self.subTest(kind=kind):
                now=self.now+.5
                resources=dict(sample,observed=now)
                inference=dict(token=0,observed=now,busy=[])
                if kind=='resource':resources['observed']=now-4
                if kind=='lock':resources['desktop_lock']=dict(sample['desktop_lock'],observed_monotonic=now-4)
                if kind=='absent-lock':resources.pop('desktop_lock')
                if kind=='future-lock':resources['desktop_lock']=dict(sample['desktop_lock'],observed_monotonic=now+1)
                if kind=='inference':inference['observed']=now-4
                if kind=='future-inference':inference['observed']=now+1
                result=self.policy.update(now,now+10000,True,dict(resources=resources,inference=inference))
                self.assertEqual(result['state'],'monitor-unavailable');self.assertEqual(result['idle_seconds'],0)

    def test_unavailable_utilization_is_diagnostic_but_query_failure_is_not(self):
        self.level='N/A';self.reach_search()
        self.assertIsNone(self.monitor()['gpu_activity']['utilization_percent'])
        self.fail=True;self.assertEqual(self.tick()['state'],'monitor-unavailable')

    def test_default_and_explicit_strict_keep_cuda_context_blocking(self):
        for mode in (None,'strict'):
            cfg=dict(self.resources);cfg.pop('gpu_activity_policy')
            if mode:cfg['gpu_activity_policy']=mode
            self.monitor=Resources(cfg,lambda:self.owned);self.policy=IdlePolicy(1800)
            self.level='0';result=self.advance(3)
            self.assertEqual(result['idle_seconds'],0)
            self.assertIn('resources: external CUDA process 456',result['reasons'])
            self.owned.add(101)
            self.assertIn('external CUDA process 456',self.monitor()['busy'])
            self.owned={100}

    def test_default_and_explicit_strict_keep_immediate_utilization_and_own_worker_rules(self):
        for mode in (None,'strict'):
            cfg=dict(self.resources);cfg.pop('gpu_activity_policy')
            if mode:cfg['gpu_activity_policy']=mode
            self.monitor=Resources(cfg,lambda:self.owned);self.policy=IdlePolicy(1800)
            self.compute=b'';self.level='15';self.tick();self.advance(4)
            self.level='16';result=self.tick()
            self.assertEqual(result['idle_seconds'],0)
            self.assertIn('resources: external GPU utilization',result['reasons'])
            event=dict(self.monitor.gpu_activity.last_trigger)
            self.assertEqual(event['utilization_percent'],16)
            self.level='0';self.tick();self.assertEqual(self.monitor.gpu_activity.last_trigger,event)
            self.owned.add(101);self.level='99';self.assertFalse(self.monitor()['busy'])
            self.level='N/A';self.assertFalse(self.monitor()['busy']);self.owned={100}

    def test_strict_cached_process_exemption_and_other_context_remain(self):
        cfg=dict(self.resources,gpu_activity_policy='strict',cached_gpu_process_patterns=['configured-server'])
        self.monitor=Resources(cfg,lambda:self.owned);self.level='0'
        self.compute=b'456, configured-server\n'
        self.assertFalse(self.monitor()['busy'])
        self.compute+=b'789, external-work\n'
        self.assertEqual(self.monitor()['busy'],['external CUDA process 789'])

    def test_strict_unlocked_idle_hint_still_qualifies(self):
        self.sessions['2'].update(LockedHint='no',IdleHint='yes')
        self.compute=b'';self.level='0';self.policy=IdlePolicy(1800)
        self.monitor=Resources(dict(self.resources,gpu_activity_policy='strict'),lambda:self.owned)
        self.reach_search()

    def test_slow_session_query_cannot_publish_fresh_lock(self):
        command=self.command
        def slow(args):
            result=command(args)
            if args[:2]==['loginctl','show-session']:self.now+=4
            return result
        with mock.patch('meshcore_vanity.monitors.command',side_effect=slow):
            sample=self.monitor()
        result=self.policy.update(self.now,self.now+10000,True,{'resources':dict(sample,observed=self.now)})
        self.assertEqual(result['state'],'monitor-unavailable')

    def test_metal_and_cpu_strict_policy_remain_inapplicable(self):
        for backend in ('metal','none'):
            info=policy_info(dict(gpu=backend))
            self.assertFalse(info['applicable']);self.assertIsNone(info['threshold_percent'])


class PolicyCommandTests(unittest.TestCase):
    def setUp(self):
        p=mock.patch('meshcore_vanity.gpu_policy.platform.system',return_value='Linux')
        p.start();self.addCleanup(p.stop)
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.root=Path(t.name).resolve();self.path=self.root/'config.json';self.control=self.root/'control'
        self.original=dict(resources=dict(gpu='cuda',desktop='logind',min_memory_gib=12),
                           control_dir=str(self.control),data_dir=str(self.root/'data'),
                           idle_seconds=1800,worker_args=['--cpu-workers','2'],sources=[],unrelated={'keep':'yes'})
        atomic_json(self.path,self.original);self.path.chmod(0o640)

    def call(self,*args):
        out,err=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            code=service.main([*args,'--config',str(self.path)])
        return code,out.getvalue(),err.getvalue()

    def test_defaults_and_invalid_values_are_validated(self):
        self.assertEqual(policy_mode(load_config(self.path)['resources']),'strict')
        for value in ('fast','',None,True,[],1):
            cfg=dict(self.original,resources=dict(self.original['resources'],gpu_activity_policy=value));atomic_json(self.path,cfg)
            with self.assertRaisesRegex(ValueError,'strict or workstation'):load_config(self.path)
        self.assertEqual(policy_mode(load_config(self.root/'absent')['resources']),'strict')

    def test_set_is_atomic_preserves_mode_unrelated_values_and_is_idempotent(self):
        with mock.patch.object(service,'write_intent',side_effect=AssertionError('must preserve intent')),mock.patch.object(service,'NativeService',side_effect=AssertionError('must not start service')):
            code,out,_=self.call('set','workstation')
            self.assertEqual(code,0);self.assertIn('meshcore restart',out);self.assertIn('controller stopped',out)
            actual=json.loads(self.path.read_text());expected=dict(self.original,resources=dict(self.original['resources'],gpu_activity_policy='workstation'))
            self.assertEqual(actual,expected)
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode),0o640)
            before=(self.path.read_bytes(),self.path.stat().st_mtime_ns,self.path.stat().st_ino)
            self.assertEqual(self.call('set','workstation')[0],0)
            self.assertEqual(before,(self.path.read_bytes(),self.path.stat().st_mtime_ns,self.path.stat().st_ino))
            self.assertFalse(self.control.exists())
            self.assertEqual(self.call('set','strict')[0],0)
            self.assertEqual(json.loads(self.path.read_text())['resources']['gpu_activity_policy'],'strict')

    def test_failed_atomic_replace_keeps_original_config_and_no_temporaries(self):
        original=self.path.read_bytes();replace=os.replace
        def fail_last(source,destination):
            if Path(destination)==self.path:raise OSError('injected replacement failure')
            return replace(source,destination)
        with mock.patch.object(service.os,'replace',side_effect=fail_last):
            self.assertEqual(self.call('set','workstation')[0],1)
        self.assertEqual(self.path.read_bytes(),original)
        self.assertEqual(list(self.root.iterdir()),[self.path])

    def test_paused_intent_is_unchanged_and_saved_differs_from_effective(self):
        atomic_json(self.control/'intent.json',dict(enabled=False,generation='saved'))
        atomic_json(self.control/'controller.json',dict(state='disabled',worker_pids=[],gpu_activity=policy_info(self.original['resources'])))
        intent=(self.control/'intent.json').read_bytes()
        with mock.patch.object(service,'service_alive',return_value=True):
            self.assertEqual(self.call('set','workstation')[0],0)
            with mock.patch.object(service.NativeService,'info',return_value=dict(installed=True,running=True,boot_enabled=False)):
                code,out,_=self.call('status');value=json.loads(out)
        self.assertEqual(code,0)
        self.assertEqual(value['gpu_activity']['saved_mode'],'workstation')
        self.assertEqual(value['gpu_activity']['effective_mode'],'strict')
        self.assertTrue(value['gpu_activity']['pending_apply'])
        self.assertEqual(value['gpu_activity']['threshold_percent'],15)
        self.assertEqual(value['gpu_activity']['grace_seconds'],0)
        self.assertEqual(value['search_state'],'manually-paused')
        self.assertEqual((self.control/'intent.json').read_bytes(),intent)

    def test_set_rejects_invalid_or_non_nvidia_workstation(self):
        original=self.path.read_bytes()
        for args in [('set',),('set','fast')]:
            self.assertEqual(self.call(*args)[0],1)
            self.assertEqual(self.path.read_bytes(),original)
        for backend in ('metal','none'):
            cfg=dict(self.original,resources=dict(gpu=backend));atomic_json(self.path,cfg)
            code,_,err=self.call('set','workstation')
            self.assertEqual(code,1);self.assertIn('NVIDIA',err)
            self.assertEqual(json.loads(self.path.read_text()),cfg)
            code,out,_=self.call('set','strict')
            self.assertEqual(code,0);self.assertIn('does not apply',out)

    def test_status_reports_applied_workstation_and_retained_trigger(self):
        cfg=dict(self.original,resources=dict(self.original['resources'],gpu_activity_policy='workstation'))
        atomic_json(self.path,cfg)
        event=dict(utilization_percent=16,threshold_percent=15,triggered_at=12345)
        atomic_json(self.control/'controller.json',dict(state='waiting',worker_pids=[],
                    gpu_activity=dict(policy_info(cfg['resources']),pending=False,last_trigger=event)))
        with mock.patch.object(service,'service_alive',return_value=True), \
             mock.patch.object(service.NativeService,'info',return_value=dict(installed=True,running=True,boot_enabled=True)):
            code,out,_=self.call('status');value=json.loads(out)['gpu_activity']
        self.assertEqual(code,0)
        self.assertEqual(value['effective_mode'],'workstation')
        self.assertEqual(value['saved_mode'],'workstation')
        self.assertFalse(value['pending_apply'])
        self.assertIsNone(value['grace_seconds'])
        self.assertEqual(value['utilization_role'],'diagnostic')
        self.assertEqual(value['last_trigger'],event)

    def test_unsupported_workstation_configs_reject_loading_and_setting_without_write(self):
        for system,backend,desktop in [('Darwin','cuda','logind'),('Linux','cuda','unused'),
                                       ('Linux','cuda','macos'),('Linux','metal','logind'),('Linux','none','logind')]:
            cfg=dict(self.original,resources=dict(gpu=backend,desktop=desktop))
            atomic_json(self.path,cfg);original=self.path.read_bytes()
            with mock.patch('meshcore_vanity.gpu_policy.platform.system',return_value=system):
                code,_,err=self.call('set','workstation')
                self.assertEqual(code,1);self.assertIn('requires Linux',err)
                self.assertEqual(self.path.read_bytes(),original)
                cfg['resources']['gpu_activity_policy']='workstation';atomic_json(self.path,cfg)
                with self.assertRaisesRegex(ValueError,'requires Linux'):load_config(self.path)

    def test_help_alias_is_identical_and_never_reads_configuration(self):
        with mock.patch.object(service,'load_config',side_effect=AssertionError('help must be independent')):
            code,alias,_=self.call('help')
            self.assertEqual(code,0)
            out=io.StringIO()
            with contextlib.redirect_stdout(out),self.assertRaises(SystemExit) as exit_code:
                service.main(['--help'])
            self.assertEqual(exit_code.exception.code,0)
            self.assertEqual(alias,out.getvalue())
        for command in ('set workstation','set strict','service start/stop','service disable','start / stop','prepare-service','foreground','logs [-f]'):
            self.assertIn(command,alias)


if __name__=='__main__':unittest.main()
