"""Real disposable identities only; never log transferred material."""
import contextlib
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import pty
import select
import signal
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest import mock

from meshcore_vanity import SCORE_VERSION, service
from meshcore_vanity.config import Config
from meshcore_vanity import private_transfer as transfer
from meshcore_vanity.storage import (
    acquire_single_instance_lock, add_integrity_hash, checkpoint, rank_private_records,
    read_verified_json, retained_records, verify_integrity_hash,
)
from test_merge import genuine_record

ROOT = Path(__file__).resolve().parents[1]


class TerminalText(io.StringIO):
    def isatty(self):
        return True


def frame(records):
    keys = [record['private_key'] for record in records]
    return '\n'.join([f'{transfer.HEADER} {len(keys)}', *keys,
                      f'END {transfer.HEADER} {len(keys)}', ''])


def files(directory):
    return {str(p.relative_to(directory)): (p.read_bytes(), p.stat().st_mode & 0o777)
            for p in directory.rglob('*') if p.is_file() and p.name not in ('.harvester.lock', '.import.lock')}


class PrivateTransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records = [genuine_record('transfer-'+str(i)) for i in range(20)]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = Config.create(data_directory=self.root/'data', node_id='disposable')
        self.config = replace(self.config, boards=replace(self.config.boards,
            top_repeater_ids=1, top_vanity_keys=1, top_category_keys=1))
        self.errors = io.StringIO()

    def save(self, records, config=None):
        config = config or self.config
        boards = rank_private_records(records, config.boards)
        checkpoint(*boards, 1234, 12.5, 9, 'test', False, config)
        return boards

    def exported(self, config=None):
        out = io.StringIO()
        transfer.export_keys(config or self.config, out, self.errors)
        return out.getvalue()

    def imported(self, records, config=None):
        return transfer.import_keys(config or self.config, io.StringIO(frame(records)), self.errors)

    def assert_safe(self, text):
        for record in self.records:
            self.assertNotIn(record['private_key'], text)
            self.assertNotIn(record['seed'], text)

    def test_union_of_all_boards_not_entire_key_map_and_read_only(self):
        boards = self.save(self.records[:19])
        union = retained_records(*boards)
        self.assertGreater(len(union), len(boards[0]))
        lookup = read_verified_json(self.config.paths.private_key_map)
        self.assertEqual(set(lookup['keys']), set(union))
        unused = next(r for r in self.records if r['public_key'] not in union)
        lookup['keys'][unused['public_key']] = unused
        self.config.paths.private_key_map.write_text(json.dumps(add_integrity_hash(lookup)))
        before = files(self.config.paths.data_directory)
        text = self.exported()
        keys = transfer.read_keys(io.StringIO(text), transfer.key_limit(self.config.boards))
        self.assertEqual(len(keys), len(union))
        self.assertTrue(set(keys) == {r['private_key'] for r in union.values()})
        self.assertTrue(before == files(self.config.paths.data_directory))
        self.assert_safe(self.errors.getvalue())

    def test_stronger_weaker_duplicates_reimport_reranking_and_campaign_preservation(self):
        low, high = sorted(self.records, key=lambda r:r['score'])[0::19]
        self.save([low])
        paths = self.config.paths
        for name, content in [('gpu_campaign_state.json', b'{"progress":123}'),
                              ('control/intent.json', b'{"enabled":false}'), ('unrelated.txt', b'keep')]:
            p=paths.data_directory/name;p.parent.mkdir(exist_ok=True);p.write_bytes(content)
        original = read_verified_json(paths.private_state)
        result = self.imported([high, high, low])
        self.assertEqual(result['received'], 3)
        self.assertEqual(result['distinct'], 2)
        self.assertEqual(result['already_present'], 1)
        self.assertEqual(result['newly_retained'], 1)
        state = read_verified_json(paths.private_state)
        self.assertEqual(state['vanity_hall_of_fame'][0]['public_key'], high['public_key'])
        self.assertEqual(state['vanity_hall_of_fame'][0]['score'], high['score'])
        for field in ('cpu_attempts_total','elapsed_seconds_total','leaderboard_events','compute_sources'):
            self.assertEqual(state[field], original[field])
        self.assertEqual(paths.gpu_progress.read_bytes(), b'{"progress":123}')
        self.assertEqual((paths.data_directory/'control/intent.json').read_bytes(), b'{"enabled":false}')
        self.assertEqual((paths.data_directory/'unrelated.txt').read_bytes(), b'keep')
        before = files(paths.data_directory)
        repeated = self.imported([high, low])
        self.assertFalse(repeated['changed'])
        self.assertEqual(repeated['newly_retained'], 0)
        self.assertTrue(files(paths.data_directory) == before)
        self.assert_safe(self.errors.getvalue())

    def test_destination_scores_are_recomputed_and_lookup_covers_retained_boards(self):
        boards = self.save(self.records)
        paths = self.config.paths
        payload = read_verified_json(paths.private_state)
        for row in payload['vanity_hall_of_fame']:
            row['score'] = 2_000_000_000
            row['score_version'] = SCORE_VERSION - 1
        paths.private_state.write_text(json.dumps(add_integrity_hash(payload)))
        result = self.imported(list(retained_records(*boards).values()))
        self.assertTrue(result['changed'])
        updated, records, _ = transfer.read_snapshot(self.config)
        self.assertLess(updated['vanity_hall_of_fame'][0]['score'], 2_000_000_000)
        self.assertEqual(set(read_verified_json(paths.private_key_map)['keys']), set(records))
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in
                            [paths.private_state, paths.private_key_map, PathsBackup(paths.private_state)]))
        for p in (paths.public_state, paths.public_text, paths.public_id_list):
            self.assert_safe(p.read_text())

    def test_complete_empty_stream_is_noop_even_with_busy_writer(self):
        self.save([self.records[0]])
        before=files(self.config.paths.data_directory)
        with acquire_single_instance_lock(self.config.paths):
            result=self.imported([])
        self.assertFalse(result['changed'])
        self.assertTrue(files(self.config.paths.data_directory)==before)

    def test_malformed_or_truncated_input_never_takes_lock_or_changes_state(self):
        self.save([self.records[0]])
        before=files(self.config.paths.data_directory)
        good=frame([self.records[1]])
        invalid=[good.rsplit('END',1)[0], good.replace(' 1 1\n',' 1 2\n',1),
                 good+'trailing\n', self.records[1]['private_key']+'\n',
                 good.replace(self.records[1]['private_key'], 'F'*128),
                 good.replace(self.records[1]['private_key'], 'not-a-key'),
                 'MESHCORE-PRIVATE 2 0\nEND MESHCORE-PRIVATE 2 0\n',
                 f'{transfer.HEADER} {transfer.key_limit(self.config.boards)+1}\n',
                 'X'*10000+'\n']
        with mock.patch.object(transfer,'acquire_single_instance_lock',side_effect=AssertionError('lock before validation')):
            for text in invalid:
                with self.assertRaises(transfer.TransferError) as caught:
                    transfer.import_keys(self.config,io.StringIO(text),self.errors)
                self.assert_safe(str(caught.exception))
                self.assertTrue(files(self.config.paths.data_directory)==before)

    def test_busy_controller_and_inherited_fd_cannot_bypass_lock(self):
        self.save([self.records[0]])
        before=files(self.config.paths.data_directory)
        with acquire_single_instance_lock(self.config.paths) as lock:
            with mock.patch.dict(os.environ,{'MESHCORE_LOCK_FD':str(lock.fileno())}):
                with self.assertRaisesRegex(transfer.HandoffError, 'writer is unrelated'):
                    self.imported([self.records[1]])
        self.assertTrue(files(self.config.paths.data_directory)==before)

    def test_input_interruption_leaves_everything_unchanged(self):
        class Interrupted(io.StringIO):
            def readline(self, _limit):
                raise KeyboardInterrupt
        self.save([self.records[0]])
        before=files(self.root)
        with self.assertRaises(KeyboardInterrupt):
            transfer.import_keys(self.config,Interrupted(),self.errors)
        self.assertTrue(files(self.root)==before)

    def test_merge_uses_destination_state_at_lock_time(self):
        self.save([self.records[0]])
        latest=self.records[6]
        def acquire(paths, **kwargs):
            self.save([self.records[0],latest])
            return acquire_single_instance_lock(paths, **kwargs)
        with mock.patch.object(transfer,'acquire_single_instance_lock',side_effect=acquire):
            self.imported([self.records[1]])
        _payload, records, _=transfer.read_snapshot(self.config)
        expected=retained_records(*rank_private_records(
            [self.records[0],latest,self.records[1]],self.config.boards))
        self.assertEqual(set(records),set(expected))

    def test_capacity_tracks_the_actual_board_definitions(self):
        boards=replace(self.config.boards,top_repeater_ids=2,top_vanity_keys=3,top_category_keys=4)
        self.assertEqual(transfer.key_limit(boards),2+3+4*len(boards.families))

    def test_snapshot_corruption_is_not_silently_skipped(self):
        self.save([self.records[0]])
        payload=read_verified_json(self.config.paths.private_state)
        for corruption in ('missing','wrong'):
            broken=json.loads(json.dumps(payload))
            row=broken['repeater_ids'][0]
            if corruption=='missing':row.pop('private_key')
            else:row['private_key']='AB'*64
            self.config.paths.private_state.write_text(json.dumps(add_integrity_hash(broken)))
            out=io.StringIO()
            with self.assertRaises(transfer.TransferError):
                transfer.export_keys(self.config,out,self.errors)
            self.assertFalse(out.getvalue())
            before=files(self.config.paths.data_directory)
            with self.assertRaises(transfer.TransferError):self.imported([self.records[1]])
            self.assertTrue(files(self.config.paths.data_directory)==before)

    def test_export_is_one_snapshot_even_if_checkpoint_replaced(self):
        self.save([self.records[0]])
        original=verify_integrity_hash
        def replaced(payload):
            self.save([self.records[1]])
            return original(payload)
        with mock.patch.object(transfer,'verify_integrity_hash',side_effect=replaced):
            text=self.exported()
        keys=transfer.read_keys(io.StringIO(text),6)
        self.assertTrue(keys==[self.records[0]['private_key']])

    def test_export_terminal_requires_explicit_show_and_plain_output_pastes(self):
        self.save([self.records[0]])
        out=TerminalText()
        with self.assertRaisesRegex(transfer.TransferError,'--show'):
            transfer.export_keys(self.config,out,self.errors)
        self.assertFalse(out.getvalue())
        transfer.export_keys(self.config,out,self.errors,show=True)
        keys=transfer.read_keys(TerminalText(out.getvalue()),6)
        self.assertTrue(keys==[self.records[0]['private_key']])

    def test_recovered_checkpoint_and_missing_key_map_use_existing_recovery(self):
        self.save([self.records[0]])
        p=self.config.paths.private_state
        PathsBackup(p).write_bytes(p.read_bytes());p.write_text('{broken')
        self.config.paths.private_key_map.unlink()
        self.assertTrue(self.imported([self.records[1]])['changed'])
        self.assertTrue(verify_integrity_hash(json.loads(p.read_text())))
        self.assertTrue(self.config.paths.private_key_map.exists())
        self.assertIn('verified local backup',self.errors.getvalue())

    def test_command_arguments_never_echo_secrets(self):
        for action in ('exportprivate','importprivate'):
            for argv in ([action,self.records[0]['private_key']],
                         [action,'--bad',self.records[0]['private_key']],
                         [action,'x',self.records[0]['private_key']]):
                out=io.StringIO()
                with contextlib.redirect_stderr(out),self.assertRaises(SystemExit):
                    service.main(argv)
                self.assert_safe(out.getvalue())

    def command(self, action):
        config=self.root/'config.json'
        config.write_text(json.dumps({'data_dir':str(self.config.paths.data_directory), 'resources':{'gpu':'none','desktop':'unused'}}))
        return [sys.executable,'-m','meshcore_vanity.service',action,'--config',str(config)]

    def test_real_cli_pipe_and_restart_persistence(self):
        self.save(self.records)
        export=subprocess.run(self.command('exportprivate'),cwd=ROOT,capture_output=True,text=True,check=True)
        dest=self.root/'dest.json';dest.write_text(json.dumps({'data_dir':str(self.root/'other'),'resources':{'gpu':'none','desktop':'unused'}}))
        command=[sys.executable,'-m','meshcore_vanity.service','importprivate','--config',str(dest)]
        first=subprocess.run(command,cwd=ROOT,input=export.stdout,capture_output=True,text=True,timeout=30)
        self.assertEqual(first.returncode,0,first.stderr)
        self.assertFalse(first.stdout)
        before=files(self.root/'other')
        second=subprocess.run(command,cwd=ROOT,input=export.stdout,capture_output=True,text=True,timeout=30)
        self.assertEqual(second.returncode,0,second.stderr)
        self.assertIn('"changed": false',second.stderr)
        self.assertTrue(before==files(self.root/'other'))
        self.assert_safe(export.stderr+first.stdout+first.stderr+second.stdout+second.stderr)

    def test_real_terminal_echo_restored_on_eof_and_interruption(self):
        for interrupt in (None,signal.SIGINT,signal.SIGTERM,signal.SIGHUP,signal.SIGTSTP):
            master,slave=pty.openpty()
            original=termios.tcgetattr(slave)
            process=subprocess.Popen(self.command('importprivate'),cwd=ROOT,stdin=slave,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                self.assertTrue(select.select([process.stderr],[],[],10)[0], 'paste prompt timeout')
                prompt=process.stderr.readline()
                self.assertIn(b'Echo is disabled',prompt)
                self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
                before=files(self.config.paths.data_directory)
                os.write(master,(self.records[0]['private_key']+'\n').encode())
                if interrupt:process.send_signal(interrupt)
                else:os.write(master,b'\x04')
                stdout,stderr=process.communicate(timeout=30)
                self.assertEqual(process.returncode,130 if interrupt else 0,stderr.decode())
                self.assertEqual(termios.tcgetattr(slave),original)
                if interrupt:self.assertTrue(files(self.config.paths.data_directory)==before)
                self.assert_safe(stdout.decode()+stderr.decode())
                if select.select([master],[],[],0)[0]:self.assert_safe(os.read(master,4096).decode())
            finally:
                if process.poll() is None:process.kill();process.wait()
                os.close(master);os.close(slave)


def PathsBackup(path):
    return path.with_name(path.name+'.bak')


if __name__=='__main__':
    unittest.main()
