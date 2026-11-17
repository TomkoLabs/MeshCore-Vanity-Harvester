"""Apple selection and failure behavior on any host; no GPU success is implied."""
import contextlib
import ctypes
import io
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import unittest
from unittest import mock

from meshcore_vanity import cli
from meshcore_vanity.config import Config, GpuConfig
from meshcore_vanity.engine_gpu import KeygenEngine, build_command, describe_backend, subprocess_environment
import test_harvest

ROOT = Path(__file__).resolve().parents[1]
CAPS = dict(metal=True, gpu=True, verify=True, harvest=True, threads=True)


@contextlib.contextmanager
def host(system="Darwin", machine="arm64"):
    with mock.patch("meshcore_vanity.platforms.platform.system", return_value=system), \
         mock.patch("meshcore_vanity.platforms.platform.machine", return_value=machine):
        yield


class PlatformTests(unittest.TestCase):
    def test_mac_defaults_to_metal_with_spawn_cpu_workers(self):
        with host():
            config = cli.config_from_arguments(cli.parse_arguments([]))
            config.validate()
        self.assertEqual(config.gpu.backend, "metal")
        self.assertTrue(config.gpu.broad_harvest)
        self.assertGreater(config.cpu.workers, 0)
        self.assertFalse(config.cpu.pin_workers)

    def test_mac_supports_cpu_options_and_rejects_rosetta(self):
        with host():
            for args in (["--cpu-workers", "1"], ["--no-gpu"]):
                config = cli.config_from_arguments(cli.parse_arguments(args))
                config.validate()
                self.assertGreater(config.cpu.workers, 0)
        with host(machine="x86_64"), self.assertRaisesRegex(ValueError, "Rosetta"):
            Config.create()

    def test_linux_architectures_retain_cpu_cuda_and_explicit_options(self):
        for arch in ("x86_64", "aarch64"):
            with host("Linux", arch):
                for args in ([], ["--no-gpu"], ["--cpu-workers", "2", "--prefix-campaigns"]):
                    config = cli.config_from_arguments(cli.parse_arguments(args))
                    config.validate()
                    self.assertEqual(config.gpu.backend, "cuda")
                    self.assertGreater(config.cpu.workers, 0)
                    self.assertEqual(config.gpu.enabled, "--no-gpu" not in args)
                    self.assertEqual(config.gpu.broad_harvest, "--prefix-campaigns" not in args)

    def test_metal_commands_exclude_cpu_affinity_and_cuda_environment(self):
        with host(), tempfile.TemporaryDirectory() as directory, \
             mock.patch("meshcore_vanity.engine_gpu.detect_capabilities", return_value=CAPS), \
             mock.patch("meshcore_vanity.engine_gpu.gpu_name", side_effect=AssertionError("NVIDIA probe on Mac")):
            engine = KeygenEngine(Path("/backend"), Config.create(data_directory=Path(directory)), queue.Queue())
            self.assertEqual(engine._mode_arguments(), ["--gpu-only"])
            self.assertEqual(engine.gpu_host_cpu_ids, ())
            self.assertTrue(engine.status.active)
            self.assertIn("Metal", engine.status.headline)
            with mock.patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "4", "CUDA_MODULE_LOADING": "LAZY", "NVIDIA_TEST": "1", "KEEP": "yes"}):
                env = subprocess_environment(engine.gpu)
                self.assertFalse(any(k.startswith(("CUDA_", "NVIDIA_")) for k in env))
                self.assertEqual(env["KEEP"], "yes")
            self.assertEqual(build_command(engine.binary, engine._mode_arguments(), ()), ["/backend", "--gpu-only"])

    def test_cuda_environment_and_affinity_unchanged(self):
        with host("Linux", "aarch64"), mock.patch("meshcore_vanity.engine_gpu.shutil.which", return_value="/usr/bin/taskset"), \
             mock.patch("meshcore_vanity.engine_gpu.sys.platform", "linux"):
            env = subprocess_environment(GpuConfig(device_index="2"))
            self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "2")
            self.assertEqual(build_command(Path("/backend"), ["--gpu-only"], (3, 4)),
                             ["/usr/bin/taskset", "-c", "3,4", "/backend", "--gpu-only"])

    def test_mac_never_accepts_a_cuda_or_cpu_binary(self):
        with host():
            for caps in ({}, dict(CAPS, metal=False), dict(CAPS, verify=False), dict(CAPS, harvest=False)):
                self.assertFalse(describe_backend(GpuConfig(), Path("/backend"), caps).active)

    def test_mac_never_auto_builds_an_unverified_backend(self):
        from meshcore_vanity.engine_gpu import find_binary
        with host(), mock.patch("meshcore_vanity.engine_gpu.candidate_binary_paths", return_value=[]), \
             mock.patch("meshcore_vanity.engine_gpu.subprocess.run") as run:
            self.assertIsNone(find_binary(GpuConfig()))
            run.assert_not_called()

    def test_supervisor_starts_hybrid_workers_and_fails_on_backend_error(self):
        # Run the actual supervisor using a backend thread that fails before
        # any work. Even a bounded run must report failure, checkpoint and exit.
        original = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        try:
            with host(), tempfile.TemporaryDirectory() as directory, \
                 mock.patch.dict(os.environ, {'MESHCORE_CONFIG': str(Path(directory)/'host.json')}), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                 mock.patch("meshcore_vanity.cli.find_binary", return_value=Path("/backend")), \
                 mock.patch("meshcore_vanity.cli.detect_capabilities", return_value=CAPS), \
                 mock.patch("meshcore_vanity.engine_gpu.detect_capabilities", return_value=CAPS), \
                 mock.patch("meshcore_vanity.cli.make_pair_verifier", return_value=None), \
                 mock.patch("meshcore_vanity.cli.start_worker") as start, \
                 mock.patch.object(KeygenEngine, "_run_harvest", autospec=True) as run:
                def failure(engine):
                    engine._record_failure("simulated Metal verification failure")
                    return "failure"
                run.side_effect = failure
                self.assertEqual(cli.main(["--search-now", "--data-dir", directory, "--max-runtime", "1", "--no-colour"]), 1)
                self.assertTrue(start.called)
        finally:
            for signum, handler in original.items():
                signal.signal(signum, handler)


class MetalKernelHostTests(test_harvest.KernelHostTests):
    """Run MSL arithmetic/filter as C++ sequentially; NOT a Metal compiler/device test."""
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("g++")
        if not compiler:
            raise unittest.SkipTest("C++ compiler required")
        cls.directory = tempfile.TemporaryDirectory()
        directory = Path(cls.directory.name)
        source = directory / "metal.cpp"
        kernel = (ROOT / "mc-keygen/metal/vanity_kernel.metal").read_text()
        kernel += (ROOT / "mc-keygen/cuda/harvest_filter.h").read_text()
        kernel += (ROOT / "mc-keygen/metal/harvest_kernel.metal").read_text()
        kernel = re.sub(r"#include <metal_[^>]+>|using namespace metal;|\[\[[^\]]+\]\]", "", kernel)
        kernel = kernel.replace("constant const", "constant")
        source.write_text('''
#include <cstdint>
#define __METAL_VERSION__ 310
#define device
#define thread
#define constant const
#define kernel
using uint = unsigned int;
using atomic_uint = unsigned int;
const int memory_order_relaxed = 0;
uint atomic_load_explicit(uint *p, int) { return *p; }
uint atomic_exchange_explicit(uint *p, uint v, int) { uint old=*p; *p=v; return old; }
uint atomic_fetch_add_explicit(uint *p, uint v, int) { uint old=*p; *p+=v; return old; }
''' + kernel + '''
extern "C" void host_harvest(unsigned char *out, const unsigned char *starts,
 unsigned int offset, unsigned int count, const unsigned int *policy,
 const unsigned int *trie, unsigned int capacity) {
    for (unsigned int tid=0; tid<count+3; ++tid)
        vanity_harvest(out, starts, offset, count, policy, trie, capacity, 256, tid);
}
''')
        library = directory / "metal.so"
        result = subprocess.run([compiler, "-shared", "-fPIC", "-O2", str(source), "-o", str(library)], capture_output=True, text=True)
        if result.returncode:
            raise AssertionError(result.stderr)
        cls.library = ctypes.CDLL(str(library))
        cls.run_kernel = cls.library.host_harvest
        u8, u32 = ctypes.c_ubyte, ctypes.c_uint32
        cls.run_kernel.argtypes = [ctypes.POINTER(u8), ctypes.POINTER(u8), u32, u32,
                                  ctypes.POINTER(u32), ctypes.POINTER(u32), u32]


class InstallerPlatformTests(unittest.TestCase):
    def run_installer(self, architecture, *args):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "uname"
            fake.write_text(f'#!/bin/sh\nif [ "$1" = "-s" ]; then echo Darwin; else echo {architecture}; fi\n')
            fake.chmod(0o755)
            return subprocess.run(["bash", str(ROOT / "install.sh"), *args], capture_output=True, text=True,
                                  env=dict(os.environ, PATH=directory + ":/usr/bin:/bin"), timeout=10)

    def test_mac_cpu_only_passes_platform_policy(self):
        result = self.run_installer("arm64", "--cpu-only")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("GPU-only", result.stderr)

    def test_intel_or_rosetta_is_rejected_before_installation(self):
        result = self.run_installer("x86_64")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Rosetta", result.stderr)

    def test_missing_apple_tools_are_actionable(self):
        if shutil.which("xcode-select"):
            self.skipTest("only tests missing developer tools")
        result = self.run_installer("arm64")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("xcode-select --install", result.stderr)


class InstallerWorkflowTests(unittest.TestCase):
    """Execute the Mac shell branch with stubbed tools; never install packages."""
    def test_build_and_verification_failures_never_report_ready(self):
        import sys
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            directory = str(root)
            shutil.copy(ROOT / "install.sh", root / "install.sh")
            (root / "run.sh").touch()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            venv = root / ".venv/bin"
            venv.mkdir(parents=True)
            tools = {
                "uname": 'if [ "$1" = -s ]; then echo Darwin; else echo arm64; fi',
                "xcode-select": 'echo /fake/developer',
                "xcrun": 'echo /fake/clang',
                "rustc": 'if [ "$1" = -vV ]; then echo "host: aarch64-apple-darwin"; else echo "rustc 1.88.0"; fi',
                "cargo": '''printf '%s\\n' "$*" >> "$TRIAL/cargo.log"
[ "$BUILD_FAIL" = 1 ] && exit 1
mkdir -p "$TRIAL/mc-keygen/target/aarch64-apple-darwin/release"
printf '#!/bin/sh\\nexit 0\\n' > "$TRIAL/mc-keygen/target/aarch64-apple-darwin/release/mc-keygen"
''',
                "python3": f'''if [ "$1" = -c ]; then echo arm64; exit 0; fi
exec '{sys.executable}' "$@"''',
            }
            for name, body in tools.items():
                path = bin_dir / name
                path.write_text("#!/bin/sh\n" + body + "\n")
                path.chmod(0o755)
            python = venv / "python"
            python.write_text('''#!/bin/sh
case "$1" in
  -) cat >/dev/null; echo "$TRIAL" ;;
  -c) case "$2" in *default_data_directory*) echo "$TRIAL/data" ;; esac ;;
  */verify_metal.py) echo verification >> "$TRIAL/verify.log"; exit "$VERIFY_FAIL" ;;
  *) exit 0 ;;
esac
''')
            python.chmod(0o755)
            for build_fail, verify_fail in (("1", "0"), ("0", "1"), ("0", "0")):
                with self.subTest(build_fail=build_fail, verify_fail=verify_fail):
                    env = dict(os.environ, PATH=str(bin_dir) + ":/usr/bin:/bin", HOME=directory, TRIAL=directory,
                               BUILD_FAIL=build_fail, VERIFY_FAIL=verify_fail)
                    result = subprocess.run(["bash", str(root / "install.sh")], env=env,
                                            capture_output=True, text=True, timeout=15)
                    success = build_fail == verify_fail == "0"
                    self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
                    self.assertEqual("==> Ready" in result.stdout, success)
            log = (root / "cargo.log").read_text()
            self.assertIn("--features metal --locked --target aarch64-apple-darwin", log)
            self.assertNotIn("cuda", log)
            self.assertEqual((root / "verify.log").read_text().count("verification"), 2)


class MetalVerifierProtocolTests(unittest.TestCase):
    def setUp(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location('verify_metal', ROOT/'scripts/verify_metal.py')
        self.verifier=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.verifier)

    def events(self, duty):
        return [dict(type='gpu_ready',duty_percent=duty)]+(
            [dict(type='pacing',attempts=100,pause_seconds=.01)] if duty!=100 else [])+[
            dict(type='done',attempts=100)]

    def test_installer_accepts_acknowledged_full_and_reduced_duty(self):
        for duty in (100,70):self.verifier.verify_events(self.events(duty),duty)

    def test_installer_rejects_wrong_duty_missing_counters_and_identity_output(self):
        done=dict(type='done',attempts=100)
        for events,duty in (([done],100),(self.events(70),100),(self.events(100),70),
                ([dict(type='gpu_ready',duty_percent=100),dict(type='done',attempts=0)],100),
                ([dict(type='gpu_ready',duty_percent=100),dict(type='match',private_key='not-a-key'),done],100),
                ([dict(type='gpu_ready',duty_percent=100),dict(done,private_key='not-a-key')],100)):
            with self.subTest(events=events,duty=duty),self.assertRaises(ValueError):self.verifier.verify_events(events,duty)
