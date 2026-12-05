"""Photo R1 command on generated photo folders: dry run, apply, kill/restart, refusals."""
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from PIL import Image

from tools import photo_batch as b

TOOL = str(Path(b.__file__).absolute())


def jpeg(seed, optimize=False, tail=b''):
    image = Image.new('RGB', (320, 241))
    image.putdata([((x*3+y+seed) % 256, (y*5+x) % 256, (x+y*2+seed) % 256)
                   for y in range(241) for x in range(320)])
    out = io.BytesIO()
    image.save(out, format='JPEG', quality=92, optimize=optimize, subsampling=2)
    return out.getvalue()+tail


@unittest.skipUnless(os.environ.get('AMBER_BASELINE_ZIP'), 'local baseline archive required')
class PhotoBatchTests(unittest.TestCase):
    def setUp(self):
        self.archive = str(Path(os.environ['AMBER_BASELINE_ZIP']).absolute())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.home, self.folder = root/'home', root/'Pictures'
        (self.folder/'sub').mkdir(parents=True)
        self.home.mkdir()
        self.files = {
            'a.jpg': jpeg(1), 'sub/b.jpg': jpeg(2), 'upfoto_c.jpg': jpeg(3),
            'optimized.jpg': jpeg(4, optimize=True),
            'motion.jpg': jpeg(5, tail=b'synthetic-motion-tail'),
            'notes.png': b'\x89PNG not touched',
        }
        for name, raw in self.files.items():
            path = self.folder/name
            path.write_bytes(raw)
            os.chmod(path, 0o640)
            os.utime(path, ns=(1700000000000000000, 1700000001000000000))

    def cli(self, *args, code=0):
        env = dict(os.environ, HOME=str(self.home))
        p = subprocess.run([sys.executable, TOOL, '--baseline', self.archive, str(self.folder),
                            '--min-mb', '0', '--min-free-bytes', '0', *args],
                           capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(p.returncode, code, p.stdout+p.stderr)
        return json.loads(p.stdout) if p.stdout else None

    def sizes(self):
        return {n: (self.folder/n).stat().st_size for n in self.files}

    def test_dry_run_changes_nothing(self):
        report = self.cli()
        self.assertEqual(report['mode'], 'dry_run')
        self.assertEqual(report['would_replace'], 3)
        self.assertGreater(report['would_reclaim_bytes'], 0)
        self.assertEqual(report['reclaimed_bytes'], 0)
        for name, raw in self.files.items():
            self.assertEqual((self.folder/name).read_bytes(), raw)
        self.assertFalse(list(self.folder.rglob('.amber-candidate-*')))

    def test_apply_replaces_losslessly_and_counts_once(self):
        dry = self.cli()
        before = self.sizes()
        report = self.cli('--apply')
        after = self.sizes()
        actual = sum(before[n]-after[n] for n in self.files)
        self.assertEqual(report['replaced'], 3)
        self.assertEqual(report['reclaimed_bytes'], actual)
        self.assertEqual(report['reclaimed_bytes'], dry['would_reclaim_bytes'])
        self.assertEqual(report['total_reclaimed_by_amber_bytes'], actual)
        self.assertEqual(report['reasons']['no_savings'], 1)
        # An unidentified trailer stays protected; both refusals are kept in the reason.
        [motion] = [k for k in report['reasons'] if k.startswith('trailing-data-or-motion-photo')]
        self.assertEqual(motion, 'trailing-data-or-motion-photo; trailer_path: unknown_trailer')
        self.assertEqual(report['reasons'][motion], 1)
        for name in ('optimized.jpg', 'motion.jpg', 'notes.png'):
            self.assertEqual((self.folder/name).read_bytes(), self.files[name])
        for name in ('a.jpg', 'sub/b.jpg', 'upfoto_c.jpg'):
            path = self.folder/name
            self.assertLess(after[name], before[name])
            self.assertEqual(b.codec.pixels(path.read_bytes()), b.codec.pixels(self.files[name]))
            self.assertEqual((oct(path.stat().st_mode & 0o777), path.stat().st_mtime_ns),
                             ('0o640', 1700000001000000000))
        again = self.cli('--apply')
        self.assertEqual((again['replaced'], again['reclaimed_bytes'], again['already_done_by_amber']), (0, 0, 3))
        self.assertEqual((again['jpeg_checked'], again['already_checked_by_amber']), (0, 2))
        self.assertEqual(again['skip_reasons_from_earlier_runs'],
                         {'no_savings': 1, motion: 1})
        self.assertEqual(again['total_reclaimed_by_amber_bytes'], actual)
        self.assertFalse(list(self.folder.rglob('.amber-candidate-*')))

    def test_kill_between_rename_and_journal_counts_once(self):
        before = self.sizes()
        self.cli('--apply', '--interrupt', 'after_rename', code=74)
        report = self.cli('--apply')
        self.assertEqual(report['recovered']['finished'], 1)
        after = self.sizes()
        actual = sum(before[n]-after[n] for n in self.files)
        self.assertEqual(report['total_reclaimed_by_amber_bytes'], actual)
        self.assertEqual(report['replaced'] + report['recovered']['finished'], 3)
        self.assertFalse(list(self.folder.rglob('.amber-candidate-*')))

    def test_kill_before_rename_keeps_original_then_finishes(self):
        self.cli('--apply', '--interrupt', 'before_rename', code=73)
        self.assertEqual(len(list(self.folder.rglob('.amber-candidate-*'))), 1)
        for name, raw in self.files.items():
            self.assertEqual((self.folder/name).read_bytes(), raw)
        report = self.cli('--apply')
        self.assertEqual(report['recovered']['reset'], 1)
        self.assertEqual(report['replaced'], 3)
        self.assertFalse(list(self.folder.rglob('.amber-candidate-*')))

    def test_kill_after_preparing_record(self):
        self.cli('--apply', '--interrupt', 'after_preparing', code=75)
        report = self.cli('--apply')
        self.assertEqual((report['recovered']['reset'], report['replaced']), (1, 3))

    def test_edit_while_interrupted_keeps_the_edit(self):
        self.cli('--apply', '--interrupt', 'before_rename', code=73)
        [candidate] = self.folder.rglob('.amber-candidate-*')
        source = candidate.with_name(candidate.name.split('-', 4)[-1])
        edited = source.read_bytes()+b'synthetic edit'
        source.write_bytes(edited)
        report = self.cli('--apply')
        self.assertEqual(report['recovered']['abandoned'][0]['reason'], 'source_changed_while_interrupted')
        self.assertEqual(source.read_bytes(), edited)
        self.assertFalse(list(self.folder.rglob('.amber-candidate-*')))

    def test_torn_journal_line_is_ignored(self):
        self.cli('--apply', '--interrupt', 'after_rename', code=74)
        journal = self.home/'.local/share/amber/photo_journal.jsonl'
        with journal.open('ab') as stream:
            stream.write(b'{"path": "torn')
        report = self.cli('--apply')
        self.assertEqual(report['recovered']['finished'], 1)
        torn = report['recovered']['torn_journal_tail']
        self.assertEqual(torn['raw'], '{"path": "torn')
        self.assertEqual(Path(torn['saved_at']).read_bytes(), b'{"path": "torn')
        self.assertEqual(report['total_reclaimed_by_amber_bytes'],
                         sum(len(raw)-(self.folder/n).stat().st_size for n, raw in self.files.items()))

    def test_refuses_while_old_optimizer_runs(self):
        old = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)',
                                'photo_storage_optimizer_v7.py', 'watch'])
        self.addCleanup(old.wait)
        self.addCleanup(old.kill)
        report = self.cli('--apply', code=2)
        self.assertEqual(report['reason'], 'old_optimizer_running')
        self.assertEqual(report['processes'][0]['pid'], old.pid)
        for name, raw in self.files.items():
            self.assertEqual((self.folder/name).read_bytes(), raw)

    def test_refuses_when_old_watcher_lock_held(self):
        import fcntl
        lock = self.home/'.local/share/photo_storage_optimizer/watch.lock'
        lock.parent.mkdir(parents=True)
        with lock.open('w') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            report = self.cli('--apply', code=2)
        self.assertEqual(report['reason'], 'old_optimizer_running')
        self.assertEqual(report['held_locks'], [str(lock)])

    def test_refuses_second_run(self):
        import fcntl
        state = self.home/'.local/share/amber'
        state.mkdir(parents=True)
        with (state/'photo_batch.lock').open('w') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.assertEqual(self.cli('--apply', code=2)['reason'], 'another_amber_run_active')

    def test_low_space_stops_before_any_change(self):
        report = self.cli('--apply', '--min-free-bytes', str(1 << 60))
        self.assertEqual((report['stop_reason'], report['replaced']), ('low_space', 0))
        for name, raw in self.files.items():
            self.assertEqual((self.folder/name).read_bytes(), raw)

    def test_v7_history_stale_skip_vs_compressed(self):
        db = self.home/b.V7_DB
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(db)
        conn.execute('CREATE TABLE processed (path TEXT PRIMARY KEY, bytes INTEGER, mtime_ns INTEGER, '
                     'outcome TEXT, updated TEXT)')
        def row(name, outcome):
            s = (self.folder/name).stat()
            conn.execute('INSERT INTO processed VALUES (?,?,?,?,NULL)',
                         (str(self.folder/name), s.st_size, s.st_mtime_ns, outcome))
        row('a.jpg', 'skip:already-quality-92')
        row('optimized.jpg', 'compressed-jpeg')
        conn.commit()
        conn.close()
        raw_db = db.read_bytes()
        report = self.cli('--apply')
        h = report['by_history']
        self.assertEqual(h['skipped_earlier_by_v7'], dict(count=1, shrunk=1, saved_bytes=h['skipped_earlier_by_v7']['saved_bytes'],
                                                          reasons={'lossless': 1}))
        self.assertGreater(h['skipped_earlier_by_v7']['saved_bytes'], 0)
        self.assertEqual(h['already_compressed_by_v7']['reasons'], {'no_savings': 1})
        self.assertEqual(h['no_v7_record']['count'], 3)
        self.assertEqual(db.read_bytes(), raw_db)

    def test_edit_during_validation_keeps_the_edit(self):
        from unittest import mock
        real = b.codec.validate_pair
        target = self.folder/'a.jpg'
        edited = self.files['a.jpg']+b'synthetic edit'

        def editing(original, candidate):
            result = real(original, candidate)
            # Only the final pre-swap check runs while the candidate sits beside the source.
            if list(self.folder.glob('.amber-candidate-*-a.jpg')) and target.read_bytes() == self.files['a.jpg']:
                target.write_bytes(edited)
            return result
        with mock.patch.object(b.codec, 'validate_pair', editing):
            report = b.run(self.archive, self.folder, apply=True, home=self.home, min_mb=0,
                           min_free_bytes=0)
        self.assertEqual(target.read_bytes(), edited)
        self.assertEqual(report['reasons']['source_changed_before_replace'], 1)
        self.assertEqual(report['replaced'], 2)
        self.assertFalse(list(self.folder.rglob('.amber-candidate-*')))

    def short_write_on(self, state):
        """Half of the first journal record in `state` is written, then the disk is full."""
        import errno
        real, hit = os.write, []

        def fake(fd, data):
            if len(hit) == 1:
                hit.append(2)
                raise OSError(errno.ENOSPC, 'No space left on device')
            if not hit and f'"state": "{state}"'.encode() in bytes(data):
                hit.append(1)
                return real(fd, bytes(data)[:len(data)//2])
            return real(fd, data)
        return fake

    def journal_is_clean(self):
        raw = (self.home/'.local/share/amber/photo_journal.jsonl').read_bytes()
        self.assertTrue(raw.endswith(b'\n'))
        for line in raw.splitlines():
            json.loads(line)

    def test_short_write_of_prepared_record_stops_before_rename(self):
        from unittest import mock
        with mock.patch.object(b.os, 'write', self.short_write_on('prepared')):
            with self.assertRaises(b.Refused) as caught:
                b.run(self.archive, self.folder, apply=True, home=self.home, min_mb=0, min_free_bytes=0)
        self.assertEqual(str(caught.exception), 'journal_write_failed')
        self.assertIn('No space left on device', caught.exception.detail['error'])
        self.journal_is_clean()
        for name, raw in self.files.items():
            self.assertEqual((self.folder/name).read_bytes(), raw)
        before = self.sizes()
        report = self.cli('--apply')
        self.assertEqual((report['recovered']['reset'], report['replaced']), (1, 3))
        self.assertEqual(report['total_reclaimed_by_amber_bytes'],
                         sum(before[n]-(self.folder/n).stat().st_size for n in self.files))
        self.assertFalse(list(self.folder.rglob('.amber-candidate-*')))

    def test_short_write_of_committed_record_is_finished_once(self):
        from unittest import mock
        before = self.sizes()
        with mock.patch.object(b.os, 'write', self.short_write_on('committed')):
            with self.assertRaises(b.Refused):
                b.run(self.archive, self.folder, apply=True, home=self.home, min_mb=0, min_free_bytes=0)
        self.journal_is_clean()
        report = self.cli('--apply')
        self.assertEqual(report['recovered']['finished'], 1)
        self.assertEqual(report['total_reclaimed_by_amber_bytes'],
                         sum(before[n]-(self.folder/n).stat().st_size for n in self.files))

    def test_dry_run_after_interrupted_apply_elsewhere_writes_nothing(self):
        other = self.folder.parent/'Other'
        other.mkdir()
        (other/'x.jpg').write_bytes(jpeg(9))
        env = dict(os.environ, HOME=str(self.home))
        p = subprocess.run([sys.executable, TOOL, '--baseline', self.archive, str(other), '--min-mb', '0',
                            '--min-free-bytes', '0', '--apply', '--interrupt', 'after_rename'],
                           capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(p.returncode, 74, p.stdout+p.stderr)
        journal = self.home/'.local/share/amber/photo_journal.jsonl'
        snapshot = lambda: ({q: (q.read_bytes(), q.stat().st_mtime_ns, q.stat().st_atime_ns)
                             for q in other.iterdir()}, journal.read_bytes())
        before = snapshot()
        report = self.cli()
        self.assertEqual(snapshot(), before)
        self.assertEqual([r['state'] for r in report['recovered']['pending']], ['prepared'])
        self.assertEqual(report['recovered']['finished'], 0)
        for name, raw in self.files.items():
            self.assertEqual((self.folder/name).read_bytes(), raw)

    def test_limit(self):
        report = self.cli('--apply', '--limit', '1')
        self.assertEqual((report['jpeg_checked'], report['stop_reason']), (1, 'limit'))


class PhotoBatchUnitTests(unittest.TestCase):
    """Run in public CI too (no baseline archive needed)."""

    def test_floors_match_owner_decision(self):
        self.assertEqual((b.ORDINARY_FLOOR, b.AI_FLOOR), (0.05, 0.03))

    def test_all_sizes_by_default_owner_decision(self):
        import inspect
        self.assertEqual(inspect.signature(b.run).parameters['min_mb'].default, 0.0)

    def test_journal_last_record_wins_and_torn_tail_dropped(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/'j.jsonl'
            j = b.Journal(path)
            j.write(dict(path='/x', state='preparing'))
            j.write(dict(path='/x', state='committed', saved_bytes=5))
            with path.open('ab') as stream:
                stream.write(b'{"path": "/y", "sta')
            again = b.Journal(path)
            self.assertEqual(again.rows['/x']['state'], 'committed')
            self.assertNotIn('/y', again.rows)
            self.assertEqual(len(path.read_bytes().splitlines()), 2)  # both good lines kept

    def test_unterminated_last_record_is_terminated(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/'j.jsonl'
            path.write_bytes(b'{"path": "/x", "state": "preparing"}')
            b.Journal(path).write(dict(path='/y', state='reset'))
            again = b.Journal(path)
            self.assertEqual((again.rows['/x']['state'], again.rows['/y']['state']), ('preparing', 'reset'))

    def test_total_keeps_savings_when_path_processed_again(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/'j.jsonl'
            j = b.Journal(path)
            j.write(dict(path='/x', state='committed', saved_bytes=7))
            j.write(dict(path='/x', state='preparing'))
            j.write(dict(path='/x', state='skipped', reason='no_savings'))
            with path.open('ab') as stream:
                stream.write(b'{"torn')
            self.assertEqual(b.Journal(path).total_saved, 7)

    def test_failed_subprocess_output_kept(self):
        exc = subprocess.CalledProcessError(1, ['cc'], output=b'', stderr=b'jpeglib.h: No such file')
        self.assertEqual(b.process_output(exc), {'stderr': 'jpeglib.h: No such file'})

    def test_short_os_write_is_completed(self):
        from unittest import mock
        real = os.write
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/'j.jsonl'
            with mock.patch.object(b.os, 'write', lambda fd, data: real(fd, bytes(data)[:3])):
                b.Journal(path).write(dict(path='/x', state='prepared'))
            self.assertEqual(b.Journal(path).rows['/x']['state'], 'prepared')

    def test_corrupt_middle_line_refused(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/'j.jsonl'
            path.write_bytes(b'garbage\n{"path": "/x", "state": "reset"}\n')
            with self.assertRaises(b.Refused) as caught:
                b.Journal(path)
            self.assertEqual(str(caught.exception), 'journal_corrupt')

    def test_old_optimizer_detected_by_cmdline(self):
        old = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)',
                                'video_storage_optimizer.py', 'run'])
        self.addCleanup(old.wait)
        self.addCleanup(old.kill)
        self.assertIn(old.pid, [p['pid'] for p in b.old_optimizer_processes()])


if __name__ == '__main__':
    unittest.main()
