"""Run with AMBER_BASELINE_ZIP pointing to the exact local owner archive."""
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from tools import baseline_jpeg_preview as adapter


@unittest.skipUnless(os.environ.get('AMBER_BASELINE_ZIP'), 'local baseline archive required')
class BaselinePreviewTests(unittest.TestCase):
    def setUp(self):
        self.archive = Path(os.environ['AMBER_BASELINE_ZIP'])
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        image = Image.new('RGB', (320, 241))
        image.putdata([((x*3+y)%256, (y*5+x)%256, (x+y*2)%256)
                       for y in range(241) for x in range(320)])
        raw = io.BytesIO()
        image.save(raw, quality=92, optimize=False, format='JPEG')
        self.data = raw.getvalue()

    def test_exact_archive_and_two_worker_variants(self):
        for variant in ('v7', 'service'):
            with self.subTest(variant=variant):
                rows = adapter.compare(self.archive, variant)
                self.assertEqual(len(rows), 6)
                by_name = {r['fixture']: r for r in rows}
                q92 = by_name['upfoto_q92-unoptimized']
                self.assertEqual(q92['legacy_outcome'], 'skip:already-quality-92')
                self.assertEqual(q92['preview']['status'], 'candidate_created')
                self.assertTrue(q92['preview']['exact_pixels'])
                self.assertGreater(q92['preview']['candidate_savings_bytes'], 0)
                self.assertEqual(by_name['q92-unoptimized']['preview']['reason'], 'savings_below_baseline_threshold')
                self.assertEqual(by_name['upfoto_q92-optimized']['preview']['reason'], 'no_savings')
                self.assertEqual(by_name['q95-unoptimized']['legacy_outcome'], 'compressed-jpeg')
                self.assertFalse(by_name['q95-unoptimized']['legacy_exact_pixels'])

    def test_default_threshold_and_protected_tail(self):
        source, output = self.root/'ordinary.jpg', self.root/'candidate.jpg'
        source.write_bytes(self.data)
        report = adapter.preview(self.archive, source, output)
        self.assertEqual(report['reason'], 'baseline_ineligible')
        protected = self.data + b'synthetic-tail'
        source.write_bytes(protected)
        report = adapter.preview(self.archive, source, output, min_mb=0)
        self.assertEqual(report['reason'], 'trailing-data-or-motion-photo')
        self.assertFalse(output.exists())
        self.assertEqual(source.read_bytes(), protected)

    def test_zero_floor_and_ai_threshold_owner_decision(self):
        # Owner decision 2026-12-06 01:31Z "Drop the floor": jpeg_saving=0 and ai_saving=0 are valid.
        source = self.root/'ordinary.jpg'
        source.write_bytes(self.data)
        report = adapter.preview(self.archive, source, self.root/'zero.jpg', min_mb=0, jpeg_saving=0)
        self.assertEqual((report['status'], report['required_savings_percent']), ('candidate_created', 0))
        self.assertGreater(report['candidate_savings_bytes'], 0)
        ai = self.root/'upfoto_ai.jpg'
        ai.write_bytes(self.data)
        strict = adapter.preview(self.archive, ai, self.root/'ai-strict.jpg', min_mb=0, ai_saving=.99)
        self.assertEqual(strict['reason'], 'savings_below_baseline_threshold')
        loose = adapter.preview(self.archive, ai, self.root/'ai-zero.jpg', min_mb=0, ai_saving=0)
        self.assertEqual(loose['status'], 'candidate_created')
        for bad in (dict(jpeg_saving=-.01), dict(jpeg_saving=1), dict(ai_saving=-.01), dict(ai_saving=float('nan'))):
            with self.subTest(bad=bad), self.assertRaises(adapter.codec.PreviewError):
                adapter.preview(self.archive, source, self.root/'bad.jpg', min_mb=0, **bad)

    def test_preview_never_calls_legacy_worker_and_no_overwrite(self):
        source, output = self.root/'upfoto_original.jpg', self.root/'candidate.jpg'
        source.write_bytes(self.data)
        base = adapter.load_baseline(self.archive, 'v7')
        with patch.object(base, 'optimize_worker', side_effect=AssertionError('lossy worker called')), \
             patch.object(adapter, 'load_baseline', return_value=base):
            report = adapter.preview(self.archive, source, output)
            self.assertEqual(report['status'], 'candidate_created')
            self.assertTrue(report['baseline_q92'])
            self.assertEqual(report['required_savings_percent'], 3.0)
            original_candidate = output.read_bytes()
            with self.assertRaises(FileExistsError):
                adapter.preview(self.archive, source, output)
        self.assertEqual(source.read_bytes(), self.data)
        self.assertEqual(output.read_bytes(), original_candidate)

    def test_archive_mismatch_refused(self):
        wrong = self.root/'wrong.zip'
        wrong.write_bytes(b'wrong')
        with self.assertRaisesRegex(adapter.codec.PreviewError, 'baseline_archive_mismatch'):
            adapter.load_baseline(wrong, 'v7')


if __name__ == '__main__':
    unittest.main()
