"""Read-only per-photo perceptual quality measurement (amber#79) on generated photos."""
import io
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

from PIL import Image, ImageDraw, ImageFilter

from tools import jnd_measure as j

TOOL = str(Path(j.__file__).absolute())


def flat(size=(320, 240)):
    im = Image.new('RGB', size, (90, 120, 200))
    d = ImageDraw.Draw(im)
    d.rectangle((40, 40, 200, 160), fill=(240, 200, 60))
    return im.filter(ImageFilter.GaussianBlur(2))


def noisy(size=(320, 240), seed=1):
    rng = random.Random(seed)
    im = Image.new('RGB', size)
    im.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(size[0] * size[1])])
    return im


def detailed(size=(320, 240)):
    im = Image.new('RGB', size)
    d = ImageDraw.Draw(im)
    for i in range(0, size[0], 4):
        d.line((i, 0, size[0] - i, size[1]), fill=((i * 7) % 256, (i * 3) % 256, (255 - i) % 256))
    return im


def jpeg(im, quality=98):
    out = io.BytesIO()
    exif = Image.Exif()
    exif[271] = 'SyntheticCam'
    im.save(out, format='JPEG', quality=quality, exif=exif)
    return out.getvalue()


class JndTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.photos = self.root / 'photos'
        self.state = self.root / 'state'
        self.photos.mkdir()
        self.state.mkdir()
        (self.photos / 'flat.jpg').write_bytes(jpeg(flat()))
        (self.photos / 'detailed.jpg').write_bytes(jpeg(detailed()))
        (self.photos / 'noisy.jpg').write_bytes(jpeg(noisy()))

    def run_measure(self, **kw):
        return j.measure([self.photos], sample=0, state_dir=self.state, **kw)

    def test_metric_identical_is_one_and_damage_scores_lower(self):
        im = detailed()
        self.assertAlmostEqual(j.ssim(im, im), 1.0, places=6)
        self.assertLess(j.ssim(im, noisy()), 0.5)

    def test_flat_picks_lower_quality_never_below_target_never_above_92(self):
        r = self.run_measure()
        self.assertEqual(r['sample_photos'], 3)
        by_quality = sorted(r['rows'], key=lambda x: x['chosen_quality'])
        flat_row = min(r['rows'], key=lambda x: x['original'])  # flat is the smallest file
        self.assertLess(flat_row['chosen_quality'], 92)
        for row in r['rows']:
            self.assertLessEqual(row['chosen_quality'], 92)
            if row['target_met']:
                self.assertGreaterEqual(row['score'], r['target'])
        self.assertGreaterEqual(by_quality[-1]['chosen_quality'], flat_row['chosen_quality'])

    def test_one_quality_lower_misses_the_target(self):
        r = self.run_measure()
        for p in sorted(self.photos.iterdir()):
            with Image.open(p) as im:
                im.load()
                row = next(x for x in r['rows'] if x['original'] == p.stat().st_size)
                q = row['chosen_quality']
                if row['target_met'] and q > j.LOWEST_QUALITY:
                    lower = Image.open(io.BytesIO(j.encode(im, q - 1, {})))
                    lower.load()
                    self.assertLess(j.ssim(im, lower), r['target'])

    def test_report_has_extra_versus_q92_and_range(self):
        r = self.run_measure()
        for key in ('extra_gb_estimate', 'extra_gb_range_5_95', 'chosen_quality_distribution',
                    'seconds_per_photo_median', 'q92_gb_saved_estimate', 'kill_criterion_hit'):
            self.assertIn(key, r)
        lo, hi = r['extra_gb_range_5_95']
        self.assertLessEqual(lo, hi)
        self.assertIn('Extra versus quality 92', j.summary(r))

    def test_skips_photos_already_resaved_by_amber(self):
        done = self.photos / 'flat.jpg'
        row = dict(path=str(done), state='committed', final=dict(stat=[0] * 6))
        (self.state / 'archive_journal.jsonl').write_text(json.dumps(row) + '\n')
        r = self.run_measure()
        self.assertEqual(r['skipped_already_resaved'], 1)
        self.assertEqual(r['sample_photos'], 2)

    def test_nothing_changes_and_nothing_extra_is_written(self):
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.photos.iterdir()}
        out = self.root / 'report.json'
        proc = subprocess.run([sys.executable, TOOL, str(self.photos), '--sample', '0',
                               '--state-dir', str(self.state), '--out', str(out)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.photos.iterdir()}
        self.assertEqual(before, after)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['photos', 'report.json', 'state'])
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertTrue(json.loads(out.read_text())['read_only'])
        self.assertNotIn('flat.jpg', proc.stdout)

    def test_broken_photo_is_recorded_and_does_not_stop_the_run(self):
        (self.photos / 'broken.jpg').write_bytes(b'\xff\xd8not a jpeg')
        r = self.run_measure()
        self.assertEqual(r['sample_photos'], 3)
        self.assertTrue(any(e['stage'] == 'measure' and 'broken.jpg' in e['path'] for e in r['errors']))

    def test_uniform_sample_is_repeatable_and_covers_later_population(self):
        population = list(range(999))
        picked = j.select_sample(population, 500)
        self.assertEqual(len(set(picked)), 500)
        self.assertEqual(picked, j.select_sample(population, 500))
        self.assertGreater(max(picked), 900)
        self.assertEqual(j.select_sample(population, 0), population)
        self.assertEqual(j.select_sample(population, 1000), population)

    def test_report_never_overwrites_existing_file_or_symlink(self):
        original = self.photos / 'flat.jpg'
        journal = self.state / 'archive_journal.jsonl'
        journal.write_text('')
        alias = self.root / 'alias.json'
        alias.symlink_to(original)
        dangling = self.root / 'dangling.json'
        dangling.symlink_to(self.root / 'missing')
        before = original.read_bytes(), journal.read_bytes()
        for out in (original, journal, alias, dangling):
            proc = subprocess.run([sys.executable, TOOL, str(self.photos),
                                   '--state-dir', str(self.state), '--out', str(out)],
                                  capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('FileExistsError', proc.stderr)
        self.assertEqual(before, (original.read_bytes(), journal.read_bytes()))
        self.assertFalse((self.root / 'missing').exists())

    def test_full_scan_counts_rejected_files_as_unchanged_bytes(self):
        # One measurable JPEG plus a large unmeasurable one: a full scan must report exactly
        # the measured saving, not extrapolate it over the rejected bytes (review 7739612363).
        for p in self.photos.iterdir():
            p.unlink()
        (self.photos / 'flat.jpg').write_bytes(jpeg(flat()))
        good = j.measure([self.photos], sample=0, state_dir=self.state)
        measured_extra = good['sample_q92_bytes'] - good['sample_jnd_bytes']
        measured_q92_saving = good['sample_original_bytes'] - good['sample_q92_bytes']
        good_size = (self.photos / 'flat.jpg').stat().st_size
        (self.photos / 'rejected.jpg').write_bytes(b'\xff\xd8' + b'\0' * (9 * good_size))
        r = j.measure([self.photos], sample=0, state_dir=self.state)
        self.assertEqual(r['sample_photos'], 1)
        self.assertEqual(r['sample_rejected_files'], 1)
        eligible = sum(p.stat().st_size for p in self.photos.iterdir())
        # Full scan: the byte denominator is every eligible byte, so the extrapolation
        # factor eligible/original is exactly 1 and the estimate equals the measured saving.
        self.assertEqual(r['sample_original_bytes'], eligible)
        self.assertEqual(r['sample_original_bytes'], good_size + r['sample_rejected_bytes'])
        self.assertEqual(r['sample_q92_bytes'] - r['sample_jnd_bytes'], measured_extra)
        self.assertEqual(r['sample_original_bytes'] - r['sample_q92_bytes'], measured_q92_saving)
        self.assertEqual(r['extra_percent_of_original'],
                         round(100 * measured_extra / eligible, 2))
        lo, hi = r['extra_gb_range_5_95']
        self.assertLessEqual(hi, round(measured_extra * 2 / 1e9, 3) + 0.001)

    def test_kill_criterion_flag(self):
        for p in self.photos.iterdir():
            p.unlink()
        (self.photos / 'noisy.jpg').write_bytes(jpeg(noisy()))
        r = self.run_measure()
        self.assertEqual(r['kill_criterion_hit'], r['extra_percent_of_q92_output'] < 5.0)


if __name__ == '__main__':
    unittest.main()
