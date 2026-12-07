"""Read-only archive measurement (lossy re-save + exact duplicates) on generated photos."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from PIL import Image

from tools import archive_measure as m

TOOL = str(Path(m.__file__).absolute())


def jpeg(seed, quality=98, size=(320, 241)):
    image = Image.new('RGB', size)
    w, h = size
    image.putdata([((x*3+y+seed) % 256, (y*5+x) % 256, (x+y*2+seed) % 256) for y in range(h) for x in range(w)])
    out = io.BytesIO()
    exif = Image.Exif()
    exif[271] = 'SyntheticCam'
    image.save(out, format='JPEG', quality=quality, exif=exif)
    return out.getvalue()


class ArchiveMeasureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        a, b = self.root/'export', self.root/'enhanced'
        (a/'sub').mkdir(parents=True)
        b.mkdir()
        self.files = {
            a/'hi1.jpg': jpeg(1), a/'sub/hi2.JPEG': jpeg(2), a/'low.jpg': jpeg(3, quality=60),
            a/'dup.jpg': jpeg(4), b/'dup copy.jpg': jpeg(4), b/'clip.mp4': b'\0' * 5000,
            a/'clip.mp4': b'\0' * 5000, a/'broken.jpg': b'\xff\xd8not a jpeg',
        }
        for path, raw in self.files.items():
            path.write_bytes(raw)

    def snapshot(self):
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.files}

    def test_measures_and_changes_nothing(self):
        before = self.snapshot()
        r = m.measure([self.root/'export', self.root/'enhanced'], sample=0, qualities=(92, 85))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(r['jpeg_files'], 6)
        self.assertEqual(r['files_by_ext']['.mp4']['files'], 2)
        d = r['duplicates']
        self.assertEqual((d['groups'], d['extra_files']), (2, 2))
        self.assertEqual(d['bytes_freed'], 5000 + len(jpeg(4)))
        for q in ('92', '85'):
            x = r['lossy'][q]
            self.assertEqual(x['photos'], 5)  # broken.jpg is an error, not a photo
            self.assertEqual(x['would_skip_low_quality'], 1)  # low.jpg is quality 60
            self.assertGreater(x['saved_bytes'], 0)
            self.assertGreater(x['psnr_median'], 30)
        self.assertGreater(r['lossy']['85']['saved_bytes'], r['lossy']['92']['saved_bytes'])
        # The broken photo keeps its exact error, path and trace (raw diagnostics).
        [err] = r['errors']
        self.assertEqual(err['stage'], 'resave')
        self.assertTrue(err['path'].endswith('broken.jpg'))
        self.assertIn('Error', err['error'].split(':')[0])
        self.assertIn('Traceback', err['trace'])
        self.assertEqual(sum(r['error_counts'].values()), 1)

    def test_overlapping_and_repeated_roots_count_each_file_once(self):
        a = self.root/'export'
        once = m.measure([a], sample=0, qualities=(92,))
        twice = m.measure([a, a/'sub', a, Path(str(a) + '/.')], sample=0, qualities=(92,))
        for key in ('jpeg_files', 'jpeg_gb', 'total_gb'):
            self.assertEqual(twice[key], once[key], key)
        self.assertEqual(twice['duplicates']['extra_files'], once['duplicates']['extra_files'])
        self.assertGreater(twice['same_file_seen_again'], 0)
        os_link = a/'hardlink.jpg'
        os_link.hardlink_to(a/'hi1.jpg')
        linked = m.measure([a], sample=0, qualities=(92,))
        self.assertEqual(linked['duplicates']['extra_files'], once['duplicates']['extra_files'])

    def test_samples_stay_aligned_and_huge_photos_are_skipped(self):
        from unittest import mock
        real = m.resave
        def flaky(raw, q):
            if q == 85 and raw == jpeg(1):
                raise ValueError('synthetic failure at 85 only')
            return real(raw, q)
        with mock.patch.object(m, 'resave', flaky):
            r = m.measure([self.root/'export'], sample=0, qualities=(92, 85))
        self.assertEqual(r['lossy']['92']['photos'], r['lossy']['85']['photos'])
        self.assertEqual(r['error_counts'].get('ValueError'), 1)
        with mock.patch.object(m, 'MAX_RESAVE_PIXELS', 1000):
            r = m.measure([self.root/'export'], sample=0, qualities=(92,))
        self.assertEqual(r['sample_too_large_skipped'], 4)
        skipped = [e for e in r['errors'] if e['stage'] == 'too_large']
        self.assertEqual(len(skipped), 4)
        self.assertTrue(all(e['path'] and e['error'].startswith('TooLarge: 320x241 over 1000 pixels') for e in skipped))
        self.assertEqual(r['lossy']['92']['photos'], 0)

    def test_quality_estimate(self):
        for q in (60, 85, 92, 98):
            with Image.open(io.BytesIO(jpeg(5, quality=q))) as im:
                self.assertLessEqual(abs(m.estimate_quality(im) - q), 2, q)

    def test_trailer_counts_as_kept(self):
        raw = jpeg(6) + b'synthetic-trailer' * 100
        new, _, _ = m.resave(raw, 85)
        self.assertGreaterEqual(new, len(b'synthetic-trailer' * 100))
        self.assertEqual(m.trailer_bytes(raw), len(b'synthetic-trailer' * 100))

    def test_sample_is_spread_and_cli_writes_report(self):
        out = self.root/'report.json'
        p = subprocess.run([sys.executable, TOOL, str(self.root/'export'), '--sample', '2',
                            '--quality', '90', '--out', str(out)], capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(out.read_text())
        self.assertEqual(r['sample_photos'], 2)
        self.assertEqual(list(r['lossy']), ['90'])
        self.assertIn('Re-save at quality 90', p.stdout)
        self.assertNotIn('hi1.jpg', p.stdout)  # summary has no file names


if __name__ == '__main__':
    unittest.main()
