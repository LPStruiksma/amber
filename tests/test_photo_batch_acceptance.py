"""Independent persistent batch controls; only generated fixture workspaces."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from PIL import Image
from tools import photo_batch_canary as c


@unittest.skipUnless(os.environ.get('AMBER_BASELINE_ZIP'), 'local baseline archive required')
class BatchAcceptance(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = c.init(Path(temp.name), min_free_bytes=0)
        self.archive = Path(os.environ['AMBER_BASELINE_ZIP']).absolute()
        self.cli_path = Path(c.__file__).absolute()

    def cli(self, command, *args, code=0):
        options = ['--baseline', str(self.archive), '--min-free-bytes', '0'] if command == 'run' else []
        p = subprocess.run([sys.executable, str(self.cli_path), command,
                            *options, str(self.root), *args], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return json.loads(p.stdout) if p.stdout else None

    def test_exit_after_replacement_before_committed_journal(self):
        self.cli('run', '--interrupt', 'before', code=73)
        source = self.root/'ordinary.jpg'
        raw = source.read_bytes()
        old = source.stat()
        candidate = c.candidate_path(self.root, source.name)
        new = candidate.read_bytes()
        # A new worker exits just before persisting the committed record,
        # after rename, validation and timestamp restoration in finish().
        script = '''import os, sys
from tools import photo_batch_canary as c
save = c.save
def stop(root, journal):
    if journal['files']['ordinary.jpg']['state'] == 'committed':
        os._exit(76)
    save(root, journal)
c.save = stop
c.run(sys.argv[1], sys.argv[2], min_free_bytes=0)
'''
        process = subprocess.run([sys.executable, '-c', script, str(self.archive), str(self.root)],
                                 capture_output=True, timeout=60)
        self.assertEqual(process.returncode, 76, process.stderr)
        self.assertEqual(source.read_bytes(), new)
        self.assertFalse(candidate.exists())
        journal = json.loads((self.root/'journal.json').read_text())
        self.assertEqual(journal['files']['ordinary.jpg']['state'], 'prepared')
        recovered = self.cli('recover')
        self.assertEqual(recovered['committed_count'], 1)
        self.assertEqual(recovered['committed_fixture_bytes'], len(raw)-len(new))
        self.assertEqual(self.cli('recover'), recovered)
        with tempfile.TemporaryDirectory() as name:
            a = Path(name)/'before.jpg'
            a.write_bytes(raw)
            with Image.open(a) as original, Image.open(source) as optimized:
                self.assertEqual(original.tobytes(), optimized.tobytes())
                self.assertEqual(original.quantization, optimized.quantization)
        self.assertEqual((source.stat().st_mode, source.stat().st_mtime_ns),
                         (old.st_mode, old.st_mtime_ns))
        complete = self.cli('run')
        self.assertEqual(complete['committed_count'], 2)
        self.assertEqual(complete['committed_fixture_bytes'], 2*(len(raw)-len(new)))
        self.assertEqual(self.cli('recover'), complete)
        self.assertEqual(complete['actual_library_reclaimed_bytes'], 0)
        print('restart accounting:', recovered['committed_fixture_bytes'], complete['committed_fixture_bytes'])

    def test_same_size_timestamp_restored_edit_blocks_recovery(self):
        self.cli('run', '--interrupt', 'before', code=73)
        source = self.root/'ordinary.jpg'
        original = source.read_bytes()
        old = source.stat()
        modified = original[:-1]+bytes([original[-1]^1])
        source.write_bytes(modified)
        os.utime(source, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual((source.stat().st_size, source.stat().st_mtime_ns),
                         (old.st_size, old.st_mtime_ns))
        candidate = c.candidate_path(self.root, source.name)
        staged = candidate.read_bytes()
        journal = (self.root/'journal.json').read_bytes()
        for command in ('recover', 'run'):
            self.assertEqual(self.cli(command, code=2)['status'], 'blocked')
            self.assertEqual(source.read_bytes(), modified)
            self.assertEqual(candidate.read_bytes(), staged)
            self.assertEqual((self.root/'journal.json').read_bytes(), journal)


if __name__ == '__main__':
    unittest.main()
