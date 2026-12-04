"""Independent practical checks for the bounded preview and generated canary."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from tools import photo_opportunity as scan
from tools import photo_replace_canary as canary

ARCHIVE = os.environ.get('AMBER_BASELINE_ZIP')


@unittest.skipUnless(ARCHIVE, 'local baseline archive required')
class OpportunityAcceptance(unittest.TestCase):
    def test_both_variants_history_independent_and_private(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            im = Image.new('RGB', (320, 241))
            im.putdata([((x*3+y)%256, (y*5+x)%256, (x+y*2)%256)
                        for y in range(241) for x in range(320)])
            for filename, optimized in (('ordinary.jpg', False), ('upfoto_ai.jpg', False),
                                        ('optimized.jpg', True)):
                im.save(root/filename, quality=92, optimize=optimized)
            raw = (root/'ordinary.jpg').read_bytes()
            (root/'protected.jpg').write_bytes(raw+b'unknown-trailer')
            im.save(root/'still.png')
            im.save(root/'animation.gif')
            (root/'video.m4v').write_bytes(b'format sentinel')
            (root/'cache').mkdir()
            (root/'cache'/'hidden.jpg').write_bytes(raw)
            with closing(sqlite3.connect(root/'history.sqlite')) as db, db:
                db.execute('create table processed(path text, bytes integer, mtime_ns integer, outcome text)')
                for filename, outcome in (('ordinary.jpg', 'skip:already-quality-92'),
                                          ('upfoto_ai.jpg', 'compressed-jpeg')):
                    p = root/filename
                    db.execute('insert into processed values(?,?,?,?)',
                               (str(p), p.stat().st_size, p.stat().st_mtime_ns, outcome))
            def snapshot():
                return {str(p.relative_to(root)): (p.stat().st_ino, p.stat().st_mtime_ns,
                                                    p.stat().st_ctime_ns, p.read_bytes())
                        for p in root.rglob('*') if p.is_file()}
            before = snapshot()
            for variant in ('v7', 'service'):
                with self.subTest(variant=variant):
                    result = scan.scan(ARCHIVE, root, variant=variant, min_mb=0, min_free_bytes=0)
                    self.assertEqual(result['stop_reason'], 'complete')
                    self.assertEqual(result['formats_seen'], {'jpeg': 4, 'png': 1, 'gif': 1, 'video': 1, 'other': 1})
                    self.assertEqual(result['baseline_eligible'], {'jpeg': 4, 'png': 1, 'gif': 1})
                    self.assertEqual(result['reasons']['no_savings'], 1)
                    self.assertEqual(result['reasons']['trailing-data-or-motion-photo'], 1)
                    self.assertEqual(result['existing_threshold']['count'], 1)
                    self.assertEqual(result['trial_threshold']['count'], 2)
                    self.assertGreater(result['existing_threshold']['potential_bytes'], 0)
                    self.assertEqual(result['trial_threshold']['potential_bytes'],
                                     2*result['existing_threshold']['potential_bytes'])
                    self.assertEqual(result['actual_reclaimed_bytes'], 0)
                    self.assertFalse(result['history_used'])
                    self.assertNotIn(str(root), json.dumps(result))
                    self.assertEqual(snapshot(), before)
                    print('mixed fixture:', variant, result['existing_threshold'], result['trial_threshold'])

    def test_changed_source_not_counted_and_low_space_preflight(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            source = root/'upfoto_ai.jpg'
            im = Image.new('RGB', (320, 241))
            im.putdata([((x*3+y)%256, (y*5+x)%256, (x+y*2)%256)
                        for y in range(241) for x in range(320)])
            im.save(source, quality=92, optimize=False)
            before = source.read_bytes()
            real = scan.adapter.preview
            def edit_after_preview(*args, **kwargs):
                result = real(*args, **kwargs)
                with source.open('ab') as stream:
                    stream.write(b'QA synthetic edit')
                return result
            with patch.object(scan.adapter, 'preview', side_effect=edit_after_preview):
                result = scan.scan(ARCHIVE, root, min_mb=0, min_free_bytes=0)
            self.assertEqual(result['reasons']['source_changed'], 1)
            self.assertEqual(result['trial_threshold']['potential_bytes'], 0)
            self.assertEqual(source.read_bytes(), before+b'QA synthetic edit')
            with patch.object(scan.adapter, 'preview', side_effect=AssertionError('codec reached')):
                result = scan.scan(ARCHIVE, root, min_mb=0, min_free_bytes=10**30)
            self.assertEqual(result['stop_reason'], 'low_space')
            self.assertEqual(result['jpeg_attempted'], 0)
            self.assertEqual(list(root.iterdir()), [source])


class CanaryAcceptance(unittest.TestCase):
    def test_candidate_changed_before_child_and_rename_failure(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            intent = canary.prepare(root)
            original = (root/'original.jpg').read_bytes()
            candidate = root/'candidate.jpg'
            good = candidate.read_bytes()
            candidate.write_bytes(good+b'QA synthetic edit')
            # Run actual child in a separate interpreter; keep artifacts for inspection.
            code = ('import json,sys; from pathlib import Path; '
                    'from tools import photo_replace_canary as c; '
                    'c.child(Path(sys.argv[1]), json.loads(sys.argv[2]), "success")')
            result = subprocess.run([sys.executable, '-c', code, str(root), json.dumps(intent)],
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 75, result.stderr)
            self.assertEqual(canary.observe(root, intent), 'conflict')
            self.assertEqual((root/'original.jpg').read_bytes(), original)
            self.assertEqual(candidate.read_bytes(), good+b'QA synthetic edit')
            candidate.write_bytes(good)
            with patch.object(canary.os, 'replace', side_effect=OSError('simulated rename failure')):
                with self.assertRaises(OSError):
                    canary.child(root, intent, 'success')
            self.assertEqual(canary.observe(root, intent), 'prepared')
            self.assertEqual((root/'original.jpg').read_bytes(), original)
            self.assertEqual(candidate.read_bytes(), good)


if __name__ == '__main__':
    unittest.main()
