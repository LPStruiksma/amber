"""Read-only twin finder (amber#74) on generated photos: original, resized, recompressed and
stripped copies, plus unrelated look-alikes. No real media."""
import hashlib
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

from tools import twins

TOOL = str(Path(twins.__file__).absolute())


def scene(seed, size=(640, 480), moved=0):
    """A blobby generated 'photo'; `moved` shifts the big shapes (a look-alike, not a copy)."""
    rnd = random.Random(seed)
    im = Image.new('RGB', size, tuple(rnd.randrange(256) for _ in range(3)))
    d = ImageDraw.Draw(im)
    for _ in range(14):
        x, y = rnd.randrange(size[0]), rnd.randrange(size[1])
        r = rnd.randrange(40, 160)
        dx = moved * rnd.choice((-1, 1))
        d.ellipse((x - r + dx, y - r, x + r + dx, y + r + moved // 2),
                  fill=tuple(rnd.randrange(256) for _ in range(3)))
    return im.filter(ImageFilter.GaussianBlur(3))


def save(im, path, quality=95, exif=True, mtime=None):
    out = io.BytesIO()
    options = dict(format='JPEG', quality=quality)
    if exif:
        e = Image.Exif()
        e[271] = 'SyntheticCam'
        e.get_ifd(0x8769)[36867] = '2024:05:01 10:00:00'
        options['exif'] = e
    im.save(out, **options)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(out.getvalue())
    if mtime:
        os.utime(path, (mtime, mtime))
    return len(out.getvalue())


def tree_hash(root):
    h = hashlib.sha256()
    for p in sorted(Path(root).rglob('*')):
        if p.is_file():
            h.update(str(p).encode() + p.read_bytes())
    return h.hexdigest()


class TwinsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cam, ig, wa = self.root / 'Camera', self.root / 'Instagram', self.root / 'WhatsApp'
        self.cam, self.ig, self.wa = cam, ig, wa
        base = scene(1)
        save(base, cam / 'a.jpg', 95, mtime=1_700_000_000)
        save(base.resize((320, 240)), ig / 'a_ig.jpg', 70, exif=False, mtime=1_710_000_000)
        save(base.resize((480, 360)), wa / 'a_wa.jpg', 60, exif=False, mtime=1_720_000_000)
        base2 = scene(2)
        save(base2, cam / 'b.jpg', 95)
        save(base2, ig / 'b_recompressed.jpg', 40, exif=False)  # same pixels, lower quality
        save(scene(3), cam / 'c.jpg', 95)
        save(scene(3, moved=70), ig / 'c_lookalike.jpg', 95)     # similar layout, different photo
        save(scene(4), cam / 'solo.jpg', 95)
        self.report = twins.measure([str(cam), str(ig), str(wa)])
        self.by_worse = {Path(p['worse']).name: p for p in self.report['pairs']}

    def test_derived_copies_pair_with_their_original(self):
        for name in ('a_ig.jpg', 'a_wa.jpg', 'b_recompressed.jpg'):
            self.assertIn(name, self.by_worse)
            self.assertEqual(Path(self.by_worse[name]['keeper']).name, 'b.jpg' if name.startswith('b') else 'a.jpg')
        self.assertEqual(len(self.report['pairs']), 3)

    def test_keeper_is_never_the_derived_copy(self):
        worse = {Path(p['worse']).name for p in self.report['pairs']}
        self.assertFalse(worse & {'a.jpg', 'b.jpg', 'c.jpg', 'solo.jpg'})

    def test_lookalikes_and_singles_are_not_paired(self):
        names = {Path(p['worse']).name for p in self.report['pairs']} | {Path(p['keeper']).name for p in self.report['pairs']}
        self.assertFalse(names & {'c.jpg', 'c_lookalike.jpg', 'solo.jpg'})

    def test_evidence_and_gb(self):
        self.assertEqual(self.by_worse['a_ig.jpg']['evidence'][0], 'smaller_pixels')
        self.assertIn('exif_stripped', self.by_worse['a_ig.jpg']['evidence'])
        self.assertEqual(self.by_worse['b_recompressed.jpg']['evidence'][0], 'lower_jpeg_quality')
        total = sum(self.by_worse[n]['worse_bytes'] for n in ('a_ig.jpg', 'a_wa.jpg', 'b_recompressed.jpg'))
        got = sum(v['bytes'] for v in self.report['worse_copies'].values())
        self.assertEqual(got, total)
        self.assertTrue(self.report['kill_criterion']['met'])  # a few KB is far below 2 GB
        self.assertIn(self.by_worse['a_ig.jpg']['confidence'], ('high', 'medium'))

    def test_same_folder_pairs_only_on_request(self):
        d = self.root / 'burst'
        base = scene(9)
        save(base, d / 'x.jpg', 95)
        save(base.resize((300, 225)), d / 'x_small.jpg', 70, exif=False)
        self.assertEqual(twins.measure([str(d)])['pairs'], [])
        self.assertEqual(len(twins.measure([str(d)], same_folder=True)['pairs']), 1)

    def test_different_capture_time_is_not_a_twin(self):
        d = self.root / 'times'
        base = scene(11)
        save(base, d / 'one' / 'p.jpg', 95)
        out = io.BytesIO()
        e = Image.Exif()
        e[271] = 'SyntheticCam'
        e.get_ifd(0x8769)[36867] = '2024:05:02 11:11:11'
        base.resize((300, 225)).save(out, format='JPEG', quality=70, exif=e)
        (d / 'two').mkdir()
        (d / 'two' / 'q.jpg').write_bytes(out.getvalue())
        r = twins.measure([str(d)])
        self.assertEqual(r['pairs'], [])
        self.assertEqual(r['pair_counts']['rejected_capture_time_differs'], 1)

    def test_bad_file_is_recorded_not_fatal(self):
        (self.cam / 'broken.jpg').write_bytes(b'\xff\xd8not a jpeg')
        r = twins.measure([str(self.cam), str(self.ig), str(self.wa)])
        self.assertEqual(len(r['pairs']), 3)
        self.assertEqual(r['errors'][0]['stage'], 'read')
        self.assertIn('broken.jpg', r['errors'][0]['path'])

    def test_cli_is_read_only_and_summary_has_no_paths(self):
        before = tree_hash(self.root)
        out = Path(tempfile.mkdtemp()) / 'report.json'
        done = subprocess.run([sys.executable, TOOL, str(self.cam), str(self.ig), str(self.wa), '--out', str(out)],
                              capture_output=True, text=True, cwd=str(Path(TOOL).parent))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(before, tree_hash(self.root))
        self.assertNotIn(str(self.root), done.stdout)
        self.assertNotIn('a_ig', done.stdout)
        self.assertEqual(len(json.loads(out.read_text())['pairs']), 3)
        print(done.stdout)

    def test_out_inside_scanned_folder_is_refused(self):
        done = subprocess.run([sys.executable, TOOL, str(self.cam), '--out', str(self.cam / 'r.json')],
                              capture_output=True, text=True, cwd=str(Path(TOOL).parent))
        self.assertEqual(done.returncode, 2)
        self.assertFalse((self.cam / 'r.json').exists())

    def test_out_cannot_overwrite_media_by_alias_traversal_or_existing_file(self):
        link = self.root / 'alias'
        link.symlink_to(self.cam)
        victim = self.ig / 'a_ig.jpg'
        before = tree_hash(self.root / 'Camera'), victim.read_bytes()
        for out in (link / 'new.json',                       # symlink alias of a scanned folder
                    self.cam / '..' / 'Camera' / 'new.json',   # parent traversal
                    victim,                                    # existing media outside Camera
                    self.root / 'alias' / 'a.jpg'):            # existing media through the alias
            done = subprocess.run([sys.executable, TOOL, str(self.cam), str(self.wa), '--out', str(out)],
                                  capture_output=True, text=True, cwd=str(Path(TOOL).parent))
            self.assertEqual(done.returncode, 2, (out, done.stdout, done.stderr))
        self.assertEqual(before, (tree_hash(self.cam), victim.read_bytes()))
        self.assertFalse((self.cam / 'new.json').exists())

    def test_chain_is_not_counted_unless_final_pair_verifies(self):
        # A (camera, 2024:05:01) > B (mid size, no EXIF) > C (small, EXIF 2024:05:09). A-B and B-C pass
        # on their own; A-C has conflicting capture times, so C must not be reported against A.
        d = self.root / 'chain'
        base = scene(21)
        save(base, d / 'A' / 'a.jpg', 95)
        save(base.resize((480, 360)), d / 'B' / 'b.jpg', 80, exif=False)
        out = io.BytesIO()
        e = Image.Exif()
        e[271] = 'SyntheticCam'
        e.get_ifd(0x8769)[36867] = '2024:05:09 09:09:09'
        base.resize((240, 180)).save(out, format='JPEG', quality=60, exif=e)
        (d / 'C').mkdir()
        (d / 'C' / 'c.jpg').write_bytes(out.getvalue())
        r = twins.measure([str(d / 'A'), str(d / 'B'), str(d / 'C')])
        worse = {Path(p['worse']).name: Path(p['keeper']).name for p in r['pairs']}
        self.assertEqual(worse, {'b.jpg': 'a.jpg'})        # c.jpg is not counted against a.jpg
        self.assertEqual(r['pair_counts']['dropped_chain_not_verified'], 1)
        self.assertNotIn('c.jpg', {Path(p['keeper']).name for p in r['pairs']} | set(worse))

    def test_chain_with_consistent_endpoints_reports_final_keeper(self):
        d = self.root / 'chain2'
        base = scene(22)
        save(base, d / 'A' / 'a.jpg', 95)
        save(base.resize((480, 360)), d / 'B' / 'b.jpg', 80, exif=False)
        save(base.resize((240, 180)), d / 'C' / 'c.jpg', 60, exif=False)
        r = twins.measure([str(d / 'A'), str(d / 'B'), str(d / 'C')])
        worse = {Path(p['worse']).name: Path(p['keeper']).name for p in r['pairs']}
        self.assertEqual(worse, {'b.jpg': 'a.jpg', 'c.jpg': 'a.jpg'})
        for p in r['pairs']:
            self.assertIn(p['confidence'], ('high', 'medium'))

    def test_media_is_only_ever_opened_for_reading(self):
        source = Path(TOOL).read_text()
        self.assertEqual(source.count("open(out, 'x')"), 1)  # the report, exclusive create, nothing else
        self.assertNotIn('write_text', source)
        for word in ('os.remove', 'unlink', 'os.rename', 'shutil', "'wb'", "'ab'", "'r+b'"):
            self.assertNotIn(word, source)


if __name__ == '__main__':
    unittest.main()
