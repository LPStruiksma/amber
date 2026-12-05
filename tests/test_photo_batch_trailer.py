"""Trailer-preserving lossless shrink on generated Samsung-style photos."""
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from PIL import Image

from tools import photo_batch as b
from tools import photo_batch_trailer as t

TOOL = str(Path(b.__file__).absolute())


def jpeg(seed, size=(320, 241), app2=b''):
    image = Image.new('RGB', size)
    w, h = size
    image.putdata([((x*3+y+seed) % 256, (y*5+x) % 256, (x+y*2+seed) % 256) for y in range(h) for x in range(w)])
    out = io.BytesIO()
    exif = Image.Exif()
    exif[271] = 'SyntheticCam'
    image.save(out, format='JPEG', quality=92, subsampling=2, exif=exif)
    raw = out.getvalue()
    if app2:
        # After JFIF/Exif, as in camera files (Exif, then MPF).
        i = raw.index(b'\xff\xdb')
        raw = raw[:i] + b'\xff\xe2' + struct.pack('>H', len(app2)+2) + app2 + raw[i:]
    return raw


def mpf_photo(seed):
    """Primary JPEG with an MPF index pointing at a secondary JPEG appended after EOI."""
    secondary = jpeg(seed+50, (64, 48))
    def mpf(sec_offset, primary_size):
        tiff = b'II*\0' + struct.pack('<I', 8)
        ifd = struct.pack('<H', 3)
        ifd += struct.pack('<HHI4s', 0xb000, 7, 4, b'0100')
        ifd += struct.pack('<HHII', 0xb001, 4, 1, 2)
        entries_at = 8 + 2 + 3*12 + 4
        ifd += struct.pack('<HHII', 0xb002, 7, 32, entries_at) + struct.pack('<I', 0)
        entries = struct.pack('<IIIHH', 0x030000, primary_size, 0, 0, 0)
        entries += struct.pack('<IIIHH', 0, len(secondary), sec_offset, 0, 0)
        return b'MPF\0' + tiff + ifd + entries
    probe = jpeg(seed, app2=mpf(0, 0))
    base = probe.index(b'MPF\0') + 4
    raw = jpeg(seed, app2=mpf(len(probe) - base, len(probe)))
    return raw + secondary, secondary


def sef_tail():
    return b'\0\0' + b'SEFH' + b'samsung-camera-block' * 3 + struct.pack('<I', 64) + b'SEFT'


@unittest.skipUnless(shutil.which('jpegtran') and shutil.which('cc'), 'jpegtran and cc required')
class TrailerBuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cmp = t.codec.compile_helper('jpeg_compare', Path(temp.name))

    def test_sef_trailer_kept_byte_for_byte(self):
        raw = jpeg(1) + sef_tail()
        cand, kind = t.build(raw, self.cmp)
        self.assertEqual(kind, 'samsung_sef')
        self.assertTrue(cand.endswith(sef_tail()))
        self.assertLess(len(cand), len(raw))

    def test_motion_photo_video_kept(self):
        video = b'\0\0\0\x18ftypmp42' + bytes(range(256)) * 20
        raw = jpeg(2) + video
        cand, kind = t.build(raw, self.cmp)
        self.assertEqual(kind, 'motion_photo_video')
        self.assertTrue(cand.endswith(video))

    def test_mpf_offsets_moved_to_same_image(self):
        raw, secondary = mpf_photo(3)
        cand, kind = t.build(raw, self.cmp)
        self.assertEqual(kind, 'mpf_offsets')
        segs, _ = t.split(cand)
        [seg] = [s for s in segs if t.is_mpf(cand, s)]
        entries = t.mpf_entries(cand, seg)
        _, off, size, _, base = entries[1]
        self.assertEqual(cand[base+off:base+off+size], secondary)
        self.assertNotEqual(off, t.mpf_entries(raw, [s for s in t.split(raw)[0] if t.is_mpf(raw, s)][0])[1][1])

    def test_unknown_trailer_refused_with_signature(self):
        with self.assertRaises(t.PreviewError) as caught:
            t.build(jpeg(4) + b'mystery-data', self.cmp)
        self.assertEqual(str(caught.exception), 'unknown_trailer')
        self.assertTrue(caught.exception.signature.startswith('head=6d797374'))

    def test_verify_catches_changed_trailer_and_bad_mpf(self):
        raw = jpeg(5) + sef_tail()
        cand, _ = t.build(raw, self.cmp)
        with self.assertRaises(t.PreviewError) as caught:
            t.verify(raw, cand[:-1] + b'X', self.cmp)
        self.assertEqual(str(caught.exception), 'trailer_changed')
        raw, _ = mpf_photo(6)
        cand, _ = t.build(raw, self.cmp)
        segs, _ = t.split(cand)
        [seg] = [s for s in segs if t.is_mpf(cand, s)]
        field = t.mpf_entries(cand, seg)[1][0]
        broken = bytearray(cand)
        broken[field] ^= 1
        with self.assertRaises(t.PreviewError) as caught:
            t.verify(raw, bytes(broken), self.cmp)
        self.assertEqual(str(caught.exception), 'mpf_entry_not_preserved')

    def test_verify_catches_changed_metadata(self):
        raw = jpeg(7) + sef_tail()
        cand, _ = t.build(raw, self.cmp)
        i = cand.index(b'SyntheticCam')
        with self.assertRaises(t.PreviewError) as caught:
            t.verify(raw, cand[:i] + b'X' + cand[i+1:], self.cmp)
        self.assertEqual(str(caught.exception), 'metadata_changed')


@unittest.skipUnless(os.environ.get('AMBER_BASELINE_ZIP') and shutil.which('jpegtran'),
                     'local baseline archive and jpegtran required')
class TrailerApplyTests(unittest.TestCase):
    def setUp(self):
        self.archive = str(Path(os.environ['AMBER_BASELINE_ZIP']).absolute())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.home, self.folder = root/'home', root/'DCIM'
        self.folder.mkdir()
        self.home.mkdir()
        mpf, self.secondary = mpf_photo(10)
        self.files = {'sef.jpg': jpeg(11) + sef_tail(), 'mpf.jpg': mpf,
                      'motion.jpg': jpeg(12) + b'\0\0\0\x18ftypmp42video',
                      'mystery.jpg': jpeg(13) + b'mystery-data'}
        for n, raw in self.files.items():
            (self.folder/n).write_bytes(raw)

    def cli(self, *args, code=0):
        env = dict(os.environ, HOME=str(self.home))
        p = subprocess.run([sys.executable, TOOL, '--baseline', self.archive, str(self.folder),
                            '--min-free-bytes', '0', *args], capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(p.returncode, code, p.stdout+p.stderr)
        return json.loads(p.stdout)

    def test_dry_run_then_apply(self):
        dry = self.cli()
        for n, raw in self.files.items():
            self.assertEqual((self.folder/n).read_bytes(), raw)
        self.assertEqual(dry['would_replace'], 3)
        before = {n: len(r) for n, r in self.files.items()}
        report = self.cli('--apply')
        self.assertEqual(report['replaced'], 3)
        self.assertEqual(report['reclaimed_bytes'], dry['would_reclaim_bytes'])
        self.assertEqual(report['reclaimed_bytes'],
                         sum(before[n] - (self.folder/n).stat().st_size for n in self.files))
        self.assertEqual((self.folder/'mystery.jpg').read_bytes(), self.files['mystery.jpg'])
        self.assertTrue((self.folder/'sef.jpg').read_bytes().endswith(sef_tail()))
        self.assertEqual(sorted(k for k in report['reasons'] if k.startswith('lossless')),
                         ['lossless_kept_trailer:motion_photo_video', 'lossless_kept_trailer:mpf_offsets',
                          'lossless_kept_trailer:samsung_sef'])
        [mystery] = [k for k in report['reasons'] if 'unknown_trailer' in k]
        self.assertEqual('trailing-data-or-motion-photo; trailer_path: unknown_trailer', mystery)
        [sig] = report['unknown_trailer_signatures']
        self.assertEqual(sig['count'], 1)
        self.assertTrue(sig['signature'].startswith('head=6d797374'))
        for n in ('sef.jpg', 'mpf.jpg', 'motion.jpg'):
            new = (self.folder/n).read_bytes()
            self.assertGreater(t.verify(self.files[n], new, t.codec.compile_helper(
                'jpeg_compare', Path(tempfile.mkdtemp()))), 0)


if __name__ == '__main__':
    unittest.main()
