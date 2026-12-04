"""Synthetic mixed-folder test with the exact local baseline archive."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from tools import photo_opportunity as p


@unittest.skipUnless(os.environ.get('AMBER_BASELINE_ZIP'), 'local baseline archive required')
class OpportunityTests(unittest.TestCase):
    def setUp(self):
        self.archive = Path(os.environ['AMBER_BASELINE_ZIP'])
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        im = Image.new('RGB', (320, 241))
        im.putdata([((x*3+y)%256, (y*5+x)%256, (x+y*2)%256)
                    for y in range(241) for x in range(320)])
        for name, optimize in (('ordinary.jpg', False), ('upfoto_ai.jpg', False), ('optimized.jpg', True)):
            im.save(self.root/name, quality=92, optimize=optimize, subsampling=2)
        raw = (self.root/'ordinary.jpg').read_bytes()
        (self.root/'protected.jpg').write_bytes(raw+b'synthetic-motion-tail')
        im.save(self.root/'still.png')
        im.save(self.root/'animation.gif')
        (self.root/'video.mp4').write_bytes(b'synthetic format sentinel')
        (self.root/'cache').mkdir()
        (self.root/'cache'/'hidden.jpg').write_bytes(raw)
        (self.root/'alias.jpg').symlink_to(self.root/'ordinary.jpg')
        # Simulate both historical outcomes without giving the preview a DB path.
        with closing(sqlite3.connect(self.root/'history.sqlite')) as db, db:
            db.execute('create table processed(path text, bytes integer, mtime_ns integer, outcome text)')
            for name, outcome in (('ordinary.jpg', 'skip:already-quality-92'), ('upfoto_ai.jpg', 'compressed-jpeg')):
                path = self.root/name
                db.execute('insert into processed values(?,?,?,?)',
                           (str(path), path.stat().st_size, path.stat().st_mtime_ns, outcome))
        self.before = {x.relative_to(self.root): x.read_bytes() for x in self.root.rglob('*')
                       if x.is_file() and not x.is_symlink()}

    def assert_unchanged(self):
        self.assertEqual(self.before, {x.relative_to(self.root): x.read_bytes() for x in self.root.rglob('*')
                                      if x.is_file() and not x.is_symlink()})

    def test_mixed_folder_actual_candidates_and_history(self):
        result = p.scan(self.archive, self.root, min_mb=0, min_free_bytes=0)
        self.assertEqual(result['stop_reason'], 'complete')
        self.assertEqual(result['formats_seen'], {'jpeg': 4, 'png': 1, 'gif': 1, 'video': 1, 'other': 1})
        self.assertEqual(result['jpeg_attempted'], 4)
        self.assertEqual(result['q92_examined'], 3)
        self.assertEqual(result['reasons']['no_savings'], 1)
        self.assertEqual(result['reasons']['trailing-data-or-motion-photo'], 1)
        self.assertEqual(result['existing_threshold']['count'], 1)
        self.assertEqual(result['trial_threshold']['count'], 2)
        self.assertEqual(result['trial_threshold']['potential_bytes'], 2*result['existing_threshold']['potential_bytes'])
        self.assertEqual(result['actual_reclaimed_bytes'], 0)
        self.assertFalse(result['history_used'])
        self.assert_unchanged()

    def test_limits_and_free_space(self):
        for kwargs, expected in (({'max_entries': 1}, 'entry_limit'),
                                 ({'max_files': 1}, 'file_limit'),
                                 ({'max_candidates': 1}, 'candidate_limit'),
                                 ({'max_bytes': 1}, 'byte_limit'),
                                 ({'min_free_bytes': 10**30}, 'low_space')):
            with self.subTest(expected=expected):
                result = p.scan(self.archive, self.root, min_mb=0, **kwargs)
                self.assertEqual(result['stop_reason'], expected)
                self.assert_unchanged()
        with patch.object(p.time, 'monotonic', side_effect=[0, 121, 121]):
            result = p.scan(self.archive, self.root, min_mb=0)
        self.assertEqual(result['stop_reason'], 'time_limit')
        self.assertEqual(result['jpeg_attempted'], 0)

    def test_default_threshold_and_no_legacy_worker(self):
        base = p.adapter.load_baseline(self.archive, 'v7')
        with patch.object(base, 'optimize_worker', side_effect=AssertionError('legacy worker called')), \
             patch.object(p.adapter, 'load_baseline', return_value=base):
            result = p.scan(self.archive, self.root, min_free_bytes=0)
        self.assertEqual(result['jpeg_attempted'], 1)
        self.assertEqual(result['existing_threshold']['count'], 1)
        self.assert_unchanged()


if __name__ == '__main__':
    unittest.main()
