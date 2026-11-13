"""Quiet announcements and responsive, read-only leaderboard viewing."""
from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from meshcore_vanity import cli, SCORE_VERSION
from meshcore_vanity.config import Config
from meshcore_vanity.engine_gpu import make_pair_verifier
from meshcore_vanity.leaderboards import empty_category_boards
from meshcore_vanity.report import FindAnnouncements, Style, backend_summary, summary_block
from meshcore_vanity.storage import checkpoint
from test_restore import genuine_record, SLOW_PATH

PLAIN = Style(enabled=False)
ROOT = Path(__file__).resolve().parents[1]


def entry(index, score, source="generic_cpu"):
    return dict(public_key=f"{index:064X}", score=score, rarity_bits=28,
                pattern_length=8, source=source, reasons=["memorable prefix"])


class AnnouncementTests(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        self.announcer = FindAnnouncements(PLAIN, stream=self.output)
        self.hall = {r["public_key"]: r for r in (entry(i, 100 - i) for i in range(12))}

    def test_all_engines_suppress_lower_ranked_and_non_member_keys(self):
        for source in ("generic_cpu", "mc_keygen_cpu", "mc_keygen_gpu"):
            with self.subTest(source=source):
                self.assertFalse(self.announcer.announce(entry(11, 89, source), self.hall, {}))
                # Hypothetical rank one, but rejected by the hall's diversity cap.
                self.assertFalse(self.announcer.announce(entry(99, 1000, source), self.hall, {}))
        self.assertEqual(self.output.getvalue(), "")

    def test_category_entry_has_its_actual_board_and_rank(self):
        candidate = entry(11, 89, "mc_keygen_gpu")
        better = entry(20, 90)
        category = {r["public_key"]: r for r in (candidate, better)}
        self.assertTrue(self.announcer.announce(candidate, self.hall, {"word": category}, "word"))
        line = self.output.getvalue()
        for fragment in ("FOUND GPU", "word #2", candidate["public_key"], "memorable prefix"):
            self.assertIn(fragment, line)
        self.assertNotIn("hall", line)

    def test_category_name_alone_does_not_imply_membership(self):
        self.assertFalse(self.announcer.announce(entry(99, 1000), self.hall, {"word": {}}, "word"))

    def test_one_shared_interval_even_for_successive_number_ones(self):
        with mock.patch("meshcore_vanity.report.time.monotonic", side_effect=[0, 1, 4.99, 5]):
            outcomes = []
            for i, source in enumerate(("generic_cpu", "mc_keygen_gpu", "mc_keygen_cpu", "mc_keygen_gpu")):
                candidate = entry(100 + i, 1000 + i, source)
                self.hall[candidate["public_key"]] = candidate
                outcomes.append(self.announcer.announce(candidate, self.hall, {}))
        self.assertEqual(outcomes, [True, False, False, True])
        self.assertEqual(self.output.getvalue().count("FOUND"), 2)
        self.assertEqual(self.output.getvalue().count("hall #1"), 2)
        self.assertEqual(len(self.hall), 16)  # Display throttling never mutates saved boards.

    def test_harvest_status_is_compact_and_has_no_exact_target_counter(self):
        line = backend_summary(True, "gpu", 0, 3000, 17, 462_000_000, (), 0, harvesting=True)
        self.assertEqual(line, "GPU 462M/s (17 matches)")
        config = Config.create(data_directory=Path("/tmp/console-test"))
        text = "\n".join(summary_block(PLAIN, 0, 0, 1, 1,
                        dict(harvesting=True, matches=17, keys_per_second=462_000_000),
                        [], 0, config.paths))
        self.assertIn("prefix harvesting", text)
        self.assertNotIn("targets satisfied", text)


class LeaderboardViewTests(unittest.TestCase):
    def setUp(self):
        self.signals = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Config.create(data_directory=Path(self.directory.name))
        self.record = genuine_record("console-view")
        self.record["seed"] = None
        self.record["score_version"] = SCORE_VERSION - 1
        checkpoint({self.record["repeater_id"]: self.record},
                   {self.record["public_key"]: self.record}, empty_category_boards(self.config.boards),
                   1234, 56, 1, "private_state", False, self.config)
        self.stdout, self.stderr = io.StringIO(), io.StringIO()

    def tearDown(self):
        for signum, handler in self.signals.items():
            signal.signal(signum, handler)

    def files(self):
        return {str(p.relative_to(self.directory.name)): p.read_bytes()
                for p in Path(self.directory.name).rglob("*") if p.is_file()}

    def view(self):
        with contextlib.redirect_stdout(self.stdout), contextlib.redirect_stderr(self.stderr):
            return cli.show_leaderboards(self.config, PLAIN, 10, "hall")

    def test_native_verifier_avoids_slow_python_derivation_and_does_not_write(self):
        binary = ROOT / "mc-keygen/target/release/mc-keygen"
        if not binary.is_file() or make_pair_verifier(binary) is None:
            self.skipTest("native pair verifier not built")
        before = self.files()
        with mock.patch("meshcore_vanity.cli.find_binary", return_value=binary) as find, \
             mock.patch(SLOW_PATH, side_effect=AssertionError("slow fallback used")):
            self.assertEqual(self.view(), 0)
        find.assert_called_once_with(self.config.gpu, allow_build=False)
        self.assertIn(self.record["public_key"][:20], self.stdout.getvalue())
        self.assertEqual(self.files(), before)

    def test_fallback_shows_verification_progress_without_writing(self):
        before = self.files()
        with mock.patch("meshcore_vanity.cli.find_binary", return_value=None):
            self.assertEqual(self.view(), 0)
        self.assertIn("Verifying", self.stderr.getvalue())
        self.assertIn(self.record["public_key"][:20], self.stdout.getvalue())
        self.assertEqual(self.files(), before)

    def test_real_interrupts_during_slow_verification_exit_without_traceback(self):
        code = '''
import signal, sys
from unittest import mock
from meshcore_vanity import cli

def slow(*args):
    print("VERIFY_READY", flush=True)
    signal.pause()

with mock.patch("meshcore_vanity.cli.find_binary", return_value=None), mock.patch(
        "meshcore_vanity.leaderboards.public_key_from_meshcore_private", side_effect=slow):
    sys.exit(cli.main(["--search-now", "--top", "10", "--no-colour", "--data-dir", sys.argv[1]]))
'''
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=signum):
                process = subprocess.Popen([sys.executable, "-u", "-c", code, self.directory.name],
                                           cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ)
                        self.assertTrue(selector.select(timeout=15), "verification did not start")
                        self.assertEqual(process.stdout.readline().strip(), "VERIFY_READY")
                    os.kill(process.pid, signum)
                    stdout, stderr = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, 130, stderr)
                    self.assertIn("Verifying", stderr)
                    self.assertIn("Stopped while loading leaderboards.", stderr)
                    self.assertNotIn("Traceback", stdout + stderr)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate()


if __name__ == "__main__":
    unittest.main()
