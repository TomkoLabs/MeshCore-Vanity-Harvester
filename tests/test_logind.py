"""Linux locked-desktop regressions using captured logind properties."""
from types import SimpleNamespace
import unittest
from unittest import mock

from meshcore_vanity.idle import IdlePolicy
from meshcore_vanity.monitors import Resources


class LogindTests(unittest.TestCase):
    def setUp(self):
        self.sessions = {'2': dict(Type='x11', Active='yes', LockedHint='yes',
                                  IdleHint='no', IdleSinceHintMonotonic='0')}
        self.compute = b''
        self.now = 0.0
        self.policy = IdlePolicy(1800)
        for target, kwargs in (
            ('command', dict(side_effect=self.command)),
            ('psutil.process_iter', dict(return_value=[])),
            ('psutil.virtual_memory', dict(return_value=SimpleNamespace(available=32*1024**3))),
            ('time.monotonic', dict(side_effect=lambda: self.now)),
        ):
            patcher = mock.patch('meshcore_vanity.monitors.' + target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.monitor = Resources(dict(desktop='logind', gpu='cuda'), lambda: {123})

    def command(self, args):
        if args[0] == 'nvidia-smi':
            return self.compute if args[1].startswith('--query-compute-apps=') else b'8192, 0\n'
        if args[1] == 'list-sessions':
            return ''.join(sid + ' 1000 owner seat0\n' for sid in self.sessions).encode()
        self.assertEqual(args[:2], ['loginctl', 'show-session'])
        self.assertIn('LockedHint', args)
        return ''.join(k + '=' + v + '\n' for k, v in self.sessions[args[2]].items()).encode()

    def tick(self, inference_busy=False):
        self.now += .5
        sample = self.monitor()
        return self.policy.update(self.now, self.now+10000, True, {
            'resources': dict(sample, observed=self.now),
            'inference': dict(token=0, observed=self.now,
                              busy=['request'] if inference_busy else []),
        })

    def reach_search(self):
        self.assertEqual(self.tick()['idle_seconds'], 0)
        for _ in range(3599):
            result = self.tick()
        self.assertEqual(result['state'], 'waiting')
        self.assertEqual(result['idle_seconds'], 1799.5)
        self.assertEqual(self.tick()['state'], 'searching')

    def test_captured_locked_x11_requires_full_idle_window(self):
        self.assertEqual(self.monitor()['busy'], [])
        self.reach_search()

    def test_unlocked_busy_session_blocks(self):
        self.sessions['2']['LockedHint'] = 'no'
        self.assertEqual(self.monitor()['busy'], ['desktop session active'])
        for _ in range(3602):
            result = self.tick()
        self.assertEqual(result['state'], 'waiting')
        self.assertEqual(result['idle_seconds'], 0)

    def test_missing_lock_hint_preserves_idle_hint_behavior(self):
        del self.sessions['2']['LockedHint']
        self.assertEqual(self.monitor()['busy'], ['desktop session active'])
        self.sessions['2']['IdleHint'] = 'yes'
        self.assertEqual(self.monitor()['busy'], [])

    def test_locked_session_does_not_hide_other_busy_graphical_session(self):
        self.sessions['3'] = dict(Type='wayland', LockedHint='no', IdleHint='no',
                                  IdleSinceHintMonotonic='0')
        self.assertEqual(self.monitor()['busy'], ['desktop session active'])
        self.assertEqual(self.tick()['state'], 'waiting')

    def test_unlock_same_timestamp_yields_even_with_idle_hint_yes(self):
        self.sessions['2']['IdleHint'] = 'yes'
        self.reach_search()
        self.sessions['2']['LockedHint'] = 'no'
        result = self.tick()
        self.assertEqual(result['state'], 'waiting')
        self.assertEqual(result['idle_seconds'], 0)
        self.assertIn('resources: desktop session changed', result['reasons'])
        self.assertEqual(self.sessions['2']['IdleSinceHintMonotonic'], '0')
        self.assertEqual(self.tick()['idle_seconds'], 0)
        self.assertEqual(self.tick()['idle_seconds'], .5)

    def test_unlock_captured_busy_hint_yields_and_stays_blocked(self):
        self.reach_search()
        self.sessions['2']['LockedHint'] = 'no'
        result = self.tick()
        self.assertEqual(result['state'], 'waiting')
        self.assertIn('resources: desktop session active', result['reasons'])
        self.assertIn('resources: desktop session changed', result['reasons'])
        self.assertEqual(self.tick()['idle_seconds'], 0)

    def test_locked_desktop_does_not_override_cuda_blocker(self):
        self.compute = b'456, other-compute\n'
        for _ in range(3602):
            result = self.tick()
        self.assertEqual(result['state'], 'waiting')
        self.assertEqual(result['idle_seconds'], 0)
        self.assertEqual(result['reasons'], ['resources: external CUDA process 456'])

    def test_locked_desktop_does_not_override_inference_blocker(self):
        for _ in range(3602):
            result = self.tick(inference_busy=True)
        self.assertEqual(result['state'], 'waiting')
        self.assertEqual(result['idle_seconds'], 0)
        self.assertEqual(result['reasons'], ['inference: request'])


if __name__ == '__main__':
    unittest.main()
