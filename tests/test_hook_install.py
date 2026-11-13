import importlib.util
from pathlib import Path
import unittest

spec=importlib.util.spec_from_file_location('prepare_hook',Path(__file__).resolve().parents[1]/'scripts/prepare_inference_hook.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)


class HookPreparationTests(unittest.TestCase):
    def test_gx10_only_public_gateway_owns_heartbeat(self):
        source='''class Gateway:
    def __init__(self, session):
        self.waiting = 0
    async def handle(self, request):
        return 1
async def main():
    async with session:
        gateway = Gateway(session)
'''
        result=module.patch_source(source,'gx10',Path('/control'))
        self.assertNotIn('self.meshcore_activity =',result)
        self.assertIn('gateway.meshcore_activity = Activity',result)
        self.assertIn('async with self.meshcore_activity.request():',result)
        with self.assertRaises(ValueError):module.patch_source(result,'gx10',Path('/control'))

    def test_omlx_registers_after_app_and_before_routes(self):
        result=module.patch_source('app = FastAPI(\n title="test",\n)\nregister_routes()\n','omlx',Path('/control'))
        self.assertLess(result.index('app ='),result.index('app.add_middleware'))
        self.assertLess(result.index('app.add_middleware'),result.index('register_routes'))

class ServiceLocationTests(unittest.TestCase):
    def test_mac_rejects_tcc_protected_service_paths(self):
        from unittest import mock
        from meshcore_vanity import service
        with mock.patch.object(service.platform,'system',return_value='Darwin'), \
             mock.patch.object(service,'ROOT',Path.home()/'Documents/app'):
            with self.assertRaisesRegex(ValueError,'protected'):
                service.prepare(dict(data_dir='/tmp/state',control_dir='/tmp/state/control'),Path('/tmp/config'))

    def test_custom_launchd_identity_and_invalid_label(self):
        from meshcore_vanity.service import service_label
        self.assertEqual(service_label({'launchd_label':'org.example.existing'}),'org.example.existing')
        with self.assertRaises(ValueError):service_label({'launchd_label':'bad;label'})
