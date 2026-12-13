"""Read-only PNG measurement (lossless WebP / JPEG XL) on generated images."""
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from PIL import Image, ImageCms

from tools import png_measure as m

TOOL = str(Path(m.__file__).absolute())

FAKE_CJXL = '#!/usr/bin/env python3\nimport shutil, sys\nshutil.copy(sys.argv[1], sys.argv[2])\n'
# Lossless fake: djxl copies back. Lossy fake: djxl flips one pixel.
FAKE_DJXL = '#!/usr/bin/env python3\nimport shutil, sys\nshutil.copy(sys.argv[1], sys.argv[2])\n'
LOSSY_DJXL = ('#!/usr/bin/env python3\nimport sys\nfrom PIL import Image\n'
              'im = Image.open(sys.argv[1]).convert("RGBA"); im.putpixel((0, 0), (1, 2, 3, 4)); im.save(sys.argv[2])\n')


def gradient(size=(160, 120), mode='RGB'):
    im = Image.new(mode, size)
    w, h = size
    px = [(x % 256, y * 2 % 256, (x + y) % 256) + ((255,) if mode == 'RGBA' else ()) for y in range(h) for x in range(w)]
    im.putdata(px)
    return im


def png_bytes(im, **kw):
    out = io.BytesIO()
    im.save(out, format='PNG', **kw)
    return out.getvalue()


def tree(root):
    return sorted((str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime_ns) for p in Path(root).rglob('*'))


class PngMeasureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'shots'
        (self.root / 'sub').mkdir(parents=True)
        self.out = Path(temp.name) / 'report.json'
        rgba = gradient(mode='RGBA')
        for x in range(0, 160, 2):  # transparent pixels that still carry colour data
            rgba.putpixel((x, 5), (200, 100, 50, 0))
        srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
        sixteen = Image.new('I;16', (40, 30))
        sixteen.putdata([(i * 257) % 65536 for i in range(1200)])
        frames = [gradient((32, 32)), gradient((32, 32)).rotate(90), gradient((32, 32)).rotate(180)]
        apng = io.BytesIO()
        frames[0].save(apng, format='PNG', save_all=True, append_images=frames[1:], duration=50)
        self.files = {
            'rgb.png': png_bytes(gradient()),
            'sub/rgba.png': png_bytes(rgba),
            'palette.png': png_bytes(gradient().quantize(16)),
            'icc.png': png_bytes(gradient(), icc_profile=srgb),
            '16bit.png': png_bytes(sixteen),
            'anim.png': apng.getvalue(),
            'broken.png': PNG_BROKEN,
            'note.txt': b'not an image',
        }
        for name, data in self.files.items():
            (self.root / name).write_bytes(data)

    def bins(self, djxl=FAKE_DJXL):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(d, ignore_errors=True))
        for name, body in (('cjxl', FAKE_CJXL), ('djxl', djxl)):
            p = d / name
            p.write_text(body.replace('#!/usr/bin/env python3', f'#!{sys.executable}'))
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return d

    def test_webp_identity_refusals_and_readonly(self):
        before = tree(self.root)
        with mock.patch.dict(os.environ, {'PATH': '/nonexistent'}):
            r = m.measure([self.root], formats=('webp', 'jxl'))
        self.assertEqual(before, tree(self.root))  # nothing written next to the images
        self.assertEqual(r['png_files'], 7)
        w = r['formats']['webp']
        self.assertEqual(w['files'], 4)  # rgb, rgba, palette, icc
        self.assertEqual(w['refused'], {})
        self.assertNotIn('jxl', r['formats'])
        self.assertIn('not on PATH', r['jxl_note'])
        reasons = {x['reason'].split(':')[0].split(' (')[0] for x in r['refusals']}
        self.assertEqual(reasons, {'16-bit PNG', 'animated'})
        self.assertEqual(len(r['errors']), 1)
        self.assertEqual(r['errors'][0]['stage'], 'decode')
        self.assertIn('Error', r['errors'][0]['error'])
        self.assertEqual(w['saved_bytes'], w['source_bytes'] - w['bytes_after'])

    def test_jxl_lossless_counted_and_lossy_refused(self):
        with mock.patch.dict(os.environ, {'PATH': str(self.bins())}):
            r = m.measure([self.root], formats=('jxl',))
        self.assertEqual(r['formats']['jxl']['refused'], {})
        self.assertEqual(r['formats']['jxl']['files'], 4)
        with mock.patch.dict(os.environ, {'PATH': str(self.bins(LOSSY_DJXL))}):
            r = m.measure([self.root], formats=('jxl',))
        x = r['formats']['jxl']
        self.assertEqual(x['refused'], {'decoded pixels differ from the source (RGBA bytes)': 4})
        self.assertEqual(x['saved_bytes'], 0)  # refused candidates count as no saving

    def test_exact_alpha_survives_webp(self):
        im = Image.open(io.BytesIO(self.files['sub/rgba.png'])).convert('RGBA')
        self.assertEqual(im.getpixel((0, 5))[3], 0)
        self.assertGreater(m.encode_webp(im, None, 'RGBA'), 0)  # raises Refused if colour under alpha 0 was dropped

    def test_sample_extrapolates_and_cli_writes_only_report(self):
        before = tree(self.root)
        p = subprocess.run([sys.executable, TOOL, str(self.root), '--format', 'webp', '--sample', '3', '--out', str(self.out)],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(before, tree(self.root))
        report = json.loads(self.out.read_text())
        self.assertEqual(report['sampled'], 3)
        self.assertIn('kill line', p.stdout)
        self.assertNotIn('rgb.png', p.stdout)  # no file names in the printed summary

    def test_out_never_overwrites_existing_file(self):
        victim = self.root / 'rgb.png'
        original = victim.read_bytes()
        p = subprocess.run([sys.executable, TOOL, str(self.root), '--format', 'webp', '--out', str(victim)],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn('already exists', p.stderr)
        self.assertEqual(victim.read_bytes(), original)

    def test_estimate_counts_refused_bytes_in_denominator(self):
        # One eligible PNG plus a large refused 16-bit PNG: the estimate must not scale the saving up.
        root = self.root.parent / 'mixed'
        root.mkdir()
        (root / 'ok.png').write_bytes(self.files['rgb.png'])
        (root / '16.png').write_bytes(self.files['16bit.png'] + b'\0' * 3_000_000)  # refused by IHDR depth
        r = m.measure([root], formats=('webp',))
        w = r['formats']['webp']
        self.assertEqual(r['extrapolation_factor'], 1.0)  # full census
        self.assertEqual(w['estimated_all_saved_bytes'], w['saved_bytes'])
        self.assertFalse(w['clears_kill_line'])
        # sampling: the factor is total bytes over all sampled bytes, refused included
        r = m.measure([root], formats=('webp',), sample=1)
        self.assertEqual(r['extrapolation_factor'], round(r['png_bytes'] / r['sampled_bytes'], 3))


PNG_BROKEN = m.PNG_MAGIC + b'\0\0\0\rIHDR' + b'\0' * 30

if __name__ == '__main__':
    unittest.main()
