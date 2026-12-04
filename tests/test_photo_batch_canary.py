"""Persistent restart controls with generated fixtures and the local baseline ZIP."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import photo_batch_canary as c


@unittest.skipUnless(os.environ.get('AMBER_BASELINE_ZIP'), 'local baseline archive required')
class BatchCanaryTests(unittest.TestCase):
    def setUp(self):
        self.archive = Path(os.environ['AMBER_BASELINE_ZIP']).absolute()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)
        self.root = c.init(self.scratch, min_free_bytes=0)
        self.before = {name: (self.root/name).read_bytes() for name in c.NAMES}
        self.attrs = {name: ((self.root/name).stat().st_mode, (self.root/name).stat().st_mtime_ns)
                      for name in c.NAMES}

    def cli(self, command, *args, code=0):
        options = ['--baseline', str(self.archive), '--min-free-bytes', '0'] if command == 'run' else []
        p = subprocess.run([sys.executable, str(Path(c.__file__).absolute()), command,
                            *options, str(self.root), *args], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, code, p.stdout+p.stderr)
        return json.loads(p.stdout) if p.stdout else None

    def test_persistent_restart_and_exactly_once(self):
        self.cli('run', '--interrupt', 'before', code=73)
        prepared = self.cli('recover')
        self.assertEqual((prepared['prepared_count'], prepared['committed_fixture_bytes']), (1, 0))
        self.assertEqual((self.root/'ordinary.jpg').read_bytes(), self.before['ordinary.jpg'])
        self.cli('run', '--interrupt', 'after', code=74)
        recovered = self.cli('recover')
        self.assertEqual((recovered['prepared_count'], recovered['committed_count']), (0, 1))
        self.assertGreater(recovered['committed_fixture_bytes'], 0)
        complete = self.cli('run')
        self.assertEqual(complete['committed_count'], 2)
        self.assertEqual(complete['prepared_count'], 0)
        self.assertEqual(complete['pending_count'], 0)
        self.assertEqual(complete['committed_fixture_bytes'], sum(len(raw)-(self.root/name).stat().st_size
                                                               for name, raw in self.before.items()))
        self.assertEqual(complete['skipped'], {'optimized.jpg': 'no_savings',
                                              'protected.jpg': 'trailing-data-or-motion-photo'})
        self.assertEqual(self.cli('recover'), complete)
        self.assertEqual(self.cli('run'), complete)
        self.assertFalse(complete['replacement_authorized'])
        for name in c.NAMES:
            path = self.root/name
            self.assertEqual((path.stat().st_mode, path.stat().st_mtime_ns), self.attrs[name])
            if name in complete['skipped']:
                self.assertEqual(path.read_bytes(), self.before[name])
            else:
                self.assertEqual(c.codec.pixels(path.read_bytes()), c.codec.pixels(self.before[name]))
        self.assertFalse(list(self.root.glob('*.candidate')))

    def test_changed_source_preserved(self):
        self.cli('run', '--interrupt', 'before', code=73)
        source = self.root/'ordinary.jpg'
        changed = source.read_bytes()+b'synthetic edit'
        source.write_bytes(changed)
        self.assertEqual(self.cli('recover', code=2)['status'], 'blocked')
        self.assertEqual(self.cli('run', code=2)['status'], 'blocked')
        self.assertEqual(source.read_bytes(), changed)
        self.assertTrue(c.candidate_path(self.root, source.name).is_file())

    def test_changed_candidate_preserved(self):
        self.cli('run', '--interrupt', 'before', code=73)
        candidate = c.candidate_path(self.root, 'ordinary.jpg')
        changed = candidate.read_bytes()+b'synthetic edit'
        candidate.write_bytes(changed)
        self.assertEqual(self.cli('recover', code=2)['status'], 'blocked')
        self.assertEqual(self.cli('run', code=2)['status'], 'blocked')
        self.assertEqual(candidate.read_bytes(), changed)
        self.assertEqual((self.root/'ordinary.jpg').read_bytes(), self.before['ordinary.jpg'])

    def test_rename_error_and_retry(self):
        self.cli('run', '--interrupt', 'before', code=73)
        with patch.object(c.os, 'replace', side_effect=OSError('synthetic rename failure')):
            with self.assertRaises(OSError):
                c.run(self.archive, self.root, min_free_bytes=0)
        self.assertEqual(c.recover(self.root)['prepared_count'], 1)
        self.assertEqual((self.root/'ordinary.jpg').read_bytes(), self.before['ordinary.jpg'])
        self.assertEqual(self.cli('run')['committed_count'], 2)

    def test_low_space_and_lock(self):
        with self.assertRaisesRegex(c.codec.PreviewError, 'low_space'):
            c.run(self.archive, self.root, min_free_bytes=10**30)
        self.assertEqual(c.recover(self.root)['pending_count'], 4)
        with (self.root/'batch.lock').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.cli('run', code=2)['status'], 'blocked')
        self.assertEqual(c.recover(self.root)['committed_count'], 0)
        self.assertFalse(list(self.root.glob('*.candidate')))

    def test_unknown_workspace_and_unfinished_intent(self):
        with self.assertRaises(c.codec.PreviewError):
            c.recover(self.scratch)
        (self.root/'journal.next').write_text('interrupted journal write')
        self.assertEqual(self.cli('run', code=2)['reason'], 'unfinished_journal')
        self.assertEqual(self.cli('recover', code=2)['reason'], 'unfinished_journal')
        self.assertEqual((self.root/'journal.next').read_text(), 'interrupted journal write')
        self.assertEqual((self.root/'ordinary.jpg').read_bytes(), self.before['ordinary.jpg'])

    def test_raw_exception_text_survives(self):
        (self.root/'batch.lock').unlink()
        p = subprocess.run([sys.executable, str(Path(c.__file__).absolute()), 'recover', str(self.root)],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2, p.stdout+p.stderr)
        report = json.loads(p.stdout)
        self.assertEqual(report['reason'], 'io_or_journal_failure')
        self.assertEqual(report['error_type'], 'FileNotFoundError')
        self.assertIn('batch.lock', report['error'])
        self.assertIn('FileNotFoundError', p.stderr)


if __name__ == '__main__':
    unittest.main()
