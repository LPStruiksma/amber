"""F11a: isolated synthetic baseline checks; never run service entry points."""
import hashlib
import importlib.util
import os
from pathlib import Path
import random
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, PngImagePlugin

if 'AMBER_BASELINE_DIR' not in os.environ:
    raise unittest.SkipTest('local baseline directory required (AMBER_BASELINE_DIR)')

BASE = Path(os.environ['AMBER_BASELINE_DIR']).resolve()


def load(name):
    spec = importlib.util.spec_from_file_location(name, BASE / (name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PHOTOS = [load(n) for n in ('photo_storage_optimizer_v7', 'photo_storage_optimizer_service')]
VIDEOS = [load(n) for n in ('video_storage_optimizer', 'video_storage_optimizer_service')]


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def segment(code, payload):
    return bytes((255, code)) + struct.pack('>H', len(payload) + 2) + payload


class Corpus(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='amber-f11a-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jpg = self.root / 'base.jpg'
        self.im = Image.frombytes('RGB', (32, 32), random.Random(11).randbytes(32 * 32 * 3)).resize((256, 256), Image.Resampling.BILINEAR)
        self.im.save(self.jpg, quality=100, subsampling=0)

    def variant(self, name, marker=b'', tail=b''):
        p = self.root / (name + '.jpg')
        raw = self.jpg.read_bytes()
        p.write_bytes(raw[:2] + marker + raw[2:] + tail)
        return p

    def worker(self, mod, p, app13=False):
        return mod.optimize_worker((str(p), 'jpeg', False, 0.01, 0.01, app13, 5, 1))[1]

    def test_jpeg_classification_and_protected_worker(self):
        adobe = lambda flags: segment(238, b'Adobe' + struct.pack('>HHHB', 100, flags, 0, 1))
        progressive = self.root / 'progressive.jpg'
        self.im.save(progressive, progressive=True)
        cmyk = self.root / 'cmyk.jpg'
        self.im.convert('CMYK').save(cmyk)
        fixtures = [(self.jpg, None), (progressive, None),
                    (self.variant('rgb-c000', adobe(0xc000)), None),
                    (self.variant('rgb-4000', adobe(0x4000)), None),
                    (cmyk, 'special-APP14'),
                    (self.variant('app13', segment(237, b'QA synthetic')), 'special-APP13'),
                    (self.variant('unknown', segment(235, b'QA unknown')), 'special-APP11'),
                    (self.variant('tail', tail=b'QA trailer'), 'trailing-data-or-motion-photo'),
                    (self.variant('sef', tail=b'SEFHsyntheticSEFT'), 'trailing-data-or-motion-photo'),
                    (self.variant('motion', segment(225, b'http://ns.adobe.com/xap/1.0/\0MotionPhoto')), 'motion-or-HDR-metadata'),
                    (self.variant('hdr', segment(225, b'http://ns.adobe.com/xap/1.0/\0hdrgm:GainMap')), 'motion-or-HDR-metadata'),
                    (self.variant('mpf', segment(226, b'MPF\0synthetic')), 'special-APP2-MPF-or-other')]
        for mod in PHOTOS:
            for p, expected in fixtures:
                with self.subTest(module=mod.__name__, fixture=p.name):
                    before = digest(p)
                    self.assertEqual(mod.special_jpeg(p), expected)
                    if expected:
                        self.assertEqual(self.worker(mod, p), 'skip:' + expected)
                    self.assertEqual(digest(p), before)

    def test_jpeg_metadata_and_acceptance(self):
        for mod in PHOTOS:
            for flags in (0xc000, 0x4000):
                with self.subTest(module=mod.__name__, flags=flags):
                    marker = segment(238, b'Adobe' + struct.pack('>HHHB', 100, flags, 0, 1))
                    p = self.variant('accept', marker + segment(237, b'QA synthetic'))
                    old = p.stat().st_size
                    with Image.open(p) as im:
                        meta = mod.app13_blocks(im)
                    self.assertEqual(self.worker(mod, p, True), 'compressed-jpeg')
                    self.assertLess(p.stat().st_size, old)
                    with Image.open(p) as im:
                        im.load()
                        self.assertEqual((im.size, im.mode, im.info.get('adobe_transform')), ((256, 256), 'RGB', 1))
                        self.assertEqual(mod.app13_blocks(im), meta)
                    self.assertEqual(mod.adobe_payloads(mod.jpeg_structure(p)[1]), [marker[4:]])

    def test_png_validation(self):
        a, b = self.root / 'a.png', self.root / 'b.png'
        meta = PngImagePlugin.PngInfo()
        meta.add_text('QA', 'synthetic')
        rgb = self.im.resize((32, 32))
        rgb.save(a, pnginfo=meta)
        rgb.convert('RGBA').save(b, pnginfo=meta)
        for mod in PHOTOS:
            with self.subTest(module=mod.__name__):
                before = digest(a)
                rgb.convert('RGBA').save(b, pnginfo=meta)
                chunks = mod.png_chunks(a)
                self.assertEqual(mod.validate_png(a, b, chunks), (True, 'ok'))
                changed = rgb.copy()
                changed.putpixel((0, 0), (0, 0, 0))
                changed.save(b, pnginfo=meta)
                self.assertEqual(mod.validate_png(a, b, chunks), (False, 'png-pixels-changed'))
                rgb.save(b)
                self.assertEqual(mod.validate_png(a, b, chunks), (False, 'png-metadata-changed'))
                b.write_bytes(a.read_bytes() + b'QA trailer')
                self.assertEqual(mod.png_end_and_tail(b)[1], b'QA trailer')
                b.write_bytes(a.read_bytes() + mod.KNOWN_AI_SEF)
                self.assertEqual(mod.png_end_and_tail(b)[1], mod.KNOWN_AI_SEF)
                Image.new('I;16', (16, 16), 4097).save(b)
                self.assertEqual(b.read_bytes()[24], 16)
                self.assertEqual(digest(a), before)

    def test_gif_validation(self):
        a, b = self.root / 'a.gif', self.root / 'b.gif'
        frames = [Image.new('RGBA', (16, 16), c) for c in ('red', 'blue')]
        for im in frames:
            im.putpixel((0, 0), (0, 0, 0, 0))
        def save(p, duration):
            frames[0].save(p, save_all=True, append_images=frames[1:], duration=duration, loop=2, disposal=2)
        save(a, [100, 200])
        for mod in PHOTOS:
            with self.subTest(module=mod.__name__):
                before = digest(a)
                save(b, [100, 200])
                self.assertTrue(mod.validate_gif(a, b))
                save(b, [100, 300])
                self.assertFalse(mod.validate_gif(a, b))
                b.write_bytes(a.read_bytes() + b'QA trailer')
                with self.assertRaises(ValueError):
                    mod.gif_metadata(b)
                self.assertEqual(digest(a), before)

    def test_replacement_error(self):
        for mod in PHOTOS:
            with self.subTest(module=mod.__name__):
                p = self.variant('replace-error')
                before = digest(p)
                with patch.object(mod.os, 'replace', side_effect=OSError('synthetic failure')) as replace:
                    self.assertTrue(self.worker(mod, p).startswith('error:OSError'))
                    replace.assert_called_once()
                self.assertEqual(digest(p), before)
                self.assertEqual(list(self.root.glob('.*.storage-opt-*')), [])

    def test_changed_mtime_rejected(self):
        for mod in PHOTOS:
            with self.subTest(module=mod.__name__):
                p = self.variant('mtime')
                old = p.stat()
                original = mod.preserve_adobe_metadata
                def change(src, dst):
                    result = original(src, dst)
                    os.utime(src, ns=(old.st_atime_ns, old.st_mtime_ns + 1000000000))
                    return result
                before = digest(p)
                with patch.object(mod, 'preserve_adobe_metadata', side_effect=change):
                    self.assertEqual(self.worker(mod, p), 'skip:source-changed-during-encoding')
                self.assertEqual(digest(p), before)

    def test_same_signature_mutation_observed_gap(self):
        # Characterization, not a safety pass: current baseline overwrites this edit.
        for mod in PHOTOS:
            with self.subTest(module=mod.__name__):
                p = self.variant('same-signature')
                old = p.stat()
                original = mod.preserve_adobe_metadata
                edited = []
                def change(src, dst):
                    result = original(src, dst)
                    raw = bytearray(src.read_bytes())
                    raw[13] ^= 1  # JFIF density byte, same length
                    src.write_bytes(raw)
                    os.utime(src, ns=(old.st_atime_ns, old.st_mtime_ns))
                    self.assertEqual(mod.signature(src), (old.st_size, old.st_mtime_ns))
                    edited.append(digest(src))
                    return result
                with patch.object(mod, 'preserve_adobe_metadata', side_effect=change):
                    self.assertEqual(self.worker(mod, p), 'compressed-jpeg')
                self.assertNotEqual(digest(p), edited[0])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg/ffprobe unavailable')
    def test_video_classification(self):
        for name, options, expected in [
            ('ordinary', [], 'eligible'), ('hdr', ['-bsf:v', 'h264_metadata=colour_primaries=9:transfer_characteristics=16:matrix_coefficients=9'], 'hdr'),
            ('tiny', ['-vf', 'scale=160:120'], 'tiny-resolution')]:
            p = self.root / (name + '.mp4')
            subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
                            'testsrc2=size=320x240:rate=15', '-t', '6', '-c:v', 'libx264',
                            '-threads', '1', *options, str(p)], check=True, timeout=30)
            before = digest(p)
            for mod in VIDEOS:
                with self.subTest(module=mod.__name__, fixture=name):
                    self.assertEqual(mod.info(p, 0)[1], expected)
                    self.assertEqual(digest(p), before)


if __name__ == '__main__':
    unittest.main(verbosity=2)
