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


def sef_block(typ=0x0a01, name=b'Image_UTC_Data', payload=b'1700000000000'):
    """One SEF data block as ExifTool reads it: pad+type, name length, name, payload."""
    return struct.pack('<HHI', 0, typ, len(name)) + name + payload


def sef_tail(data=None, offset=None, typ=0x0a01, size=None):
    """Samsung SEF layout: data block, SEFH directory (one entry), directory length, SEFT."""
    data = sef_block(typ) if data is None else data
    offset = len(data) if offset is None else offset
    size = len(data) if size is None else size
    directory = b'SEFH' + struct.pack('<II', 107, 1) + struct.pack('<HHII', 0, typ, offset, size)
    return data + directory + struct.pack('<I', len(directory)) + b'SEFT'


def mp4(payload=bytes(range(256)) * 20):
    ftyp = struct.pack('>I', 24) + b'ftypmp42' + b'\0\0\0\0' + b'isommp42'
    return ftyp + struct.pack('>I', 8 + len(payload)) + b'mdat' + payload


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
        video = mp4()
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
        self.assertEqual(str(caught.exception), f'trailer_changed original={len(sef_tail())} candidate={len(sef_tail())}')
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

    def test_mpf_primary_size_follows_new_length(self):
        raw, _ = mpf_photo(10)
        cand, _ = t.build(raw, self.cmp)
        _, end = t.split(cand)
        [seg] = [s for s in t.split(cand)[0] if t.is_mpf(cand, s)]
        self.assertEqual(t.mpf_entries(cand, seg)[0][2], end)
        stale = bytearray(cand)
        field = t.mpf_entries(cand, seg)[0][0] - 4
        stale[field:field+4] = struct.pack('<I', t.split(raw)[1])
        with self.assertRaises(t.PreviewError) as caught:
            t.verify(raw, bytes(stale), self.cmp)
        self.assertTrue(str(caught.exception).startswith('mpf_primary_size_mismatch '))

    def test_metadata_alone_identifies_nothing(self):
        xmp = (b'http://ns.adobe.com/xap/1.0/\0<x:xmpmeta xmlns:x="adobe:ns:meta/" '
               b'xmlns:Camera="http://ns.google.com/photos/1.0/camera/" Camera:MotionPhoto="0"/>')
        raw = jpeg(11)
        i = raw.index(b'\xff\xdb')
        raw = raw[:i] + b'\xff\xe1' + struct.pack('>H', len(xmp)+2) + xmp + raw[i:]
        with self.assertRaises(t.PreviewError) as caught:
            t.build(raw + b'mystery-data', self.cmp)
        self.assertEqual(str(caught.exception), 'unknown_trailer')
        mpf, _ = mpf_photo(12)
        with self.assertRaises(t.PreviewError) as caught:
            t.build(mpf + b'mystery-data', self.cmp)
        self.assertEqual(str(caught.exception), 'unknown_trailer')
        self.assertIn('uncovered_head=6d797374', caught.exception.signature)
        with self.assertRaises(t.PreviewError) as caught:
            t.build(jpeg(13) + b'mystery' + sef_tail(), self.cmp)
        self.assertEqual(str(caught.exception), 'unknown_trailer')

    def test_combined_trailer_and_bad_sef_directory(self):
        raw, secondary = mpf_photo(14)
        raw = raw + mp4() + b'\0' * 16 + sef_tail()
        cand, kind = t.build(raw, self.cmp)
        self.assertEqual(kind, 'samsung_sef+mpf_offsets+motion_photo_video')
        with self.assertRaises(t.PreviewError) as caught:
            t.build(jpeg(15) + sef_tail(offset=9999), self.cmp)
        self.assertTrue(str(caught.exception).startswith('sef_block_outside_trailer entry=0 type=0x0a01 offset=9999'))

    def test_sef_motion_photo_with_absolute_video_offset_refused(self):
        video = mp4()
        raw = jpeg(17)
        pointer = sef_block(0x0a30, b'MotionPhoto_Data', b'mpv2' + struct.pack('>II', len(raw), len(video)))
        with self.assertRaises(t.PreviewError) as caught:
            t.build(raw + video + sef_tail(data=pointer, typ=0x0a30), self.cmp)
        self.assertEqual(str(caught.exception),
                         f'sef_absolute_video_offset entry=0 offset={len(raw)} size={len(video)}')
        # The same block holding the video itself (no absolute offset) is fine.
        embedded = sef_block(0x0a30, b'MotionPhoto_Data', video)
        cand, kind = t.build(raw + sef_tail(data=embedded, typ=0x0a30), self.cmp)
        self.assertEqual(kind, 'samsung_sef')

    def test_xmp_primary_item_length_refused(self):
        def with_xmp(raw, body):
            xmp = (b'http://ns.adobe.com/xap/1.0/\0<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF '
                   b'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description '
                   b'xmlns:Container="http://ns.google.com/photos/1.0/container/" '
                   b'xmlns:Item="http://ns.google.com/photos/1.0/container/item/" '
                   b'xmlns:I2="http://ns.google.com/photos/1.0/container/item/">'
                   b'<Container:Directory><rdf:Seq>' + body +
                   b'</rdf:Seq></Container:Directory></rdf:Description></rdf:RDF></x:xmpmeta>')
            i = raw.index(b'\xff\xdb')
            return raw[:i] + b'\xff\xe1' + struct.pack('>H', len(xmp)+2) + xmp + raw[i:]
        video = mp4()
        items = (b'<rdf:li rdf:parseType="Resource"><Container:Item Item:Mime="image/jpeg" '
                 b'Item:Semantic="Primary" Item:Length="%d"/></rdf:li>'
                 b'<rdf:li rdf:parseType="Resource"><Container:Item Item:Mime="video/mp4" '
                 b'Item:Semantic="MotionPhoto" Item:Length="%d"/></rdf:li>')
        raw = with_xmp(jpeg(19), items % (12345, len(video))) + video
        with self.assertRaises(t.PreviewError) as caught:
            t.build(raw, self.cmp)
        self.assertTrue(str(caught.exception).startswith("xmp_primary_length length='12345' "))
        # Same meaning, other serializations: single quotes, another prefix, element form.
        for primary in (b"<Container:Item Item:Semantic='Primary' Item:Length='12345'/>",
                        b'<Container:Item I2:Semantic="Primary" I2:Length="12345"/>',
                        b'<Container:Item><Item:Semantic>Primary</Item:Semantic>'
                        b'<Item:Length>12345</Item:Length></Container:Item>'):
            body = b'<rdf:li rdf:parseType="Resource">' + primary + b'</rdf:li>'
            with self.subTest(primary=primary), self.assertRaises(t.PreviewError) as caught:
                t.build(with_xmp(jpeg(19), body) + video, self.cmp)
            self.assertTrue(str(caught.exception).startswith("xmp_primary_length length='12345' "))
        # Any XMP that does not parse is refused, whatever it mentions.
        xmp = b'http://ns.adobe.com/xap/1.0/\0<x:xmpmeta><unclosed></x:xmpmeta>'
        raw = jpeg(19)
        i = raw.index(b'\xff\xdb')
        broken = raw[:i] + b'\xff\xe1' + struct.pack('>H', len(xmp)+2) + xmp + raw[i:] + video
        with self.assertRaises(t.PreviewError) as caught:
            t.build(broken, self.cmp)
        self.assertTrue(str(caught.exception).startswith('xmp_unparsable '))
        # Primary length 0 (the usual form): only end-relative lengths remain, which stay valid.
        raw = with_xmp(jpeg(19), items % (0, len(video))) + video
        cand, kind = t.build(raw, self.cmp)
        self.assertEqual(kind, 'motion_photo_video')

    def test_malformed_sef_block_refused(self):
        bad = struct.pack('<HHI', 0, 0x0a01, 999) + b'short'
        with self.assertRaises(t.PreviewError) as caught:
            t.build(jpeg(18) + sef_tail(data=bad), self.cmp)
        self.assertEqual(str(caught.exception), 'sef_block_malformed entry=0 type=0x0a01 size=13 name_length=999')

    def test_bytes_between_sef_blocks_are_not_covered(self):
        block = sef_block()
        data = block + b'unidentified-extension'
        # The directory indexes only the block; the extension after it is not a block.
        tail = sef_tail(data=data, offset=len(data), size=len(block))
        with self.assertRaises(t.PreviewError) as caught:
            t.build(jpeg(16) + tail, self.cmp)
        self.assertEqual(str(caught.exception), 'unknown_trailer')
        self.assertIn(f'uncovered_at={len(block)} ', caught.exception.signature)

    def test_photo_without_trailer_refused(self):
        with self.assertRaises(t.PreviewError) as caught:
            t.build(jpeg(8), self.cmp)
        self.assertEqual(str(caught.exception), 'no_trailer')

    def test_huge_photo_refused_per_photo(self):
        from unittest import mock
        with mock.patch.object(t.Image, 'MAX_IMAGE_PIXELS', 1000):
            with self.assertRaises(t.PreviewError) as caught:
                t.build(jpeg(9) + sef_tail(), self.cmp)
        self.assertTrue(str(caught.exception).startswith('pixel_check_failed: DecompressionBombError: '))

    def test_verify_catches_changed_metadata(self):
        raw = jpeg(7) + sef_tail()
        cand, _ = t.build(raw, self.cmp)
        i = cand.index(b'SyntheticCam')
        with self.assertRaises(t.PreviewError) as caught:
            t.verify(raw, cand[:i] + b'X' + cand[i+1:], self.cmp)
        self.assertRegex(str(caught.exception), r'^metadata_changed index=\d+ marker=0xe1 bytes=\d+/\d+$')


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
                      'motion.jpg': jpeg(12) + mp4(b'video'),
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
        # The baseline refusal that led to each fallback stays visible, also on success.
        self.assertEqual(sorted((f['baseline_refusal'], f['outcome'], f['count']) for f in report['trailer_fallbacks']),
                         [('trailing-data-or-motion-photo', o, 1) for o in (
                             'lossless_kept_trailer:motion_photo_video', 'lossless_kept_trailer:mpf_offsets',
                             'lossless_kept_trailer:samsung_sef', 'trailer_path: unknown_trailer')])
        rows = [json.loads(line) for line in
                (self.home/'.local/share/amber/photo_journal.jsonl').read_text().splitlines()]
        committed = [r for r in rows if r['state'] == 'committed']
        self.assertEqual(len(committed), 3)
        [skip] = [r for r in rows if r['state'] == 'skipped']
        self.assertEqual((skip['trailer_refusal'], skip['baseline_refusal']),
                         ('unknown_trailer', 'trailing-data-or-motion-photo'))
        self.assertTrue(skip['trailer_signature'].startswith('head=6d797374'))
        for r in committed:
            self.assertEqual(r['baseline_refusal'], 'trailing-data-or-motion-photo')
            self.assertTrue(r['method'].startswith('lossless_kept_trailer:'))
        [sig] = report['unknown_trailer_signatures']
        self.assertEqual(sig['count'], 1)
        self.assertTrue(sig['signature'].startswith('head=6d797374'))
        for n in ('sef.jpg', 'mpf.jpg', 'motion.jpg'):
            new = (self.folder/n).read_bytes()
            self.assertGreater(t.verify(self.files[n], new, t.codec.compile_helper(
                'jpeg_compare', Path(tempfile.mkdtemp()))), 0)

    def test_skip_cached_under_older_rules_is_checked_again(self):
        report = self.cli('--apply')
        self.assertEqual(report['replaced'], 3)
        journal = self.home/'.local/share/amber/photo_journal.jsonl'
        # A skip written before the trailer path existed (no rules field) for an unchanged photo.
        rows = [json.loads(line) for line in journal.read_text().splitlines()]
        [mystery] = [r for r in rows if r['path'].endswith('mystery.jpg') and r['state'] == 'skipped']
        self.assertEqual(mystery['rules'], b.SKIP_RULES)
        stale = dict(mystery, reason='trailing-data-or-motion-photo')
        del stale['rules']
        with journal.open('a') as stream:
            stream.write(json.dumps(stale) + '\n')
        again = self.cli('--apply')
        self.assertEqual((again['jpeg_checked'], again['already_checked_by_amber'], again['already_done_by_amber']),
                         (1, 0, 3))
        self.assertEqual(again['reasons'], {'trailing-data-or-motion-photo; trailer_path: unknown_trailer': 1})
        third = self.cli('--apply')
        self.assertEqual((third['jpeg_checked'], third['already_checked_by_amber']), (0, 1))

    def test_missing_tool_refusal_is_retried_after_install(self):
        from unittest import mock
        real = shutil.which
        with mock.patch.object(t.shutil, 'which', lambda name: None if name == 'jpegtran' else real(name)):
            first = b.run(self.archive, self.folder, apply=True, home=self.home, min_mb=0, min_free_bytes=0)
        self.assertEqual(first['replaced'], 0)
        self.assertEqual(first['reasons']['trailing-data-or-motion-photo; trailer_path: missing_jpegtran'], 3)
        rows = [json.loads(line) for line in
                (self.home/'.local/share/amber/photo_journal.jsonl').read_text().splitlines()]
        missing = [r for r in rows if r.get('trailer_refusal', '').startswith('missing_jpegtran')]
        self.assertEqual([r['rules'] for r in missing], [None] * 3)
        again = b.run(self.archive, self.folder, apply=True, home=self.home, min_mb=0, min_free_bytes=0)
        self.assertEqual(again['replaced'], 3)


@unittest.skipUnless(os.environ.get('AMBER_BASELINE_ZIP') and shutil.which('jpegtran'),
                     'local baseline archive and jpegtran required')
class HugePhotoRunTests(unittest.TestCase):
    def test_pixel_limit_refuses_one_photo_and_run_continues(self):
        from unittest import mock
        archive = str(Path(os.environ['AMBER_BASELINE_ZIP']).absolute())
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            folder, home = root/'DCIM', root/'home'
            folder.mkdir()
            home.mkdir()
            (folder/'huge_plain.jpg').write_bytes(jpeg(20, (400, 300)))
            (folder/'huge_sef.jpg').write_bytes(jpeg(22, (400, 300)) + sef_tail())
            (folder/'small.jpg').write_bytes(jpeg(21, (64, 48)) + sef_tail())
            # 400x300 = 120,000 px is over 2x the patched limit (bomb); 64x48 is under.
            with mock.patch.object(t.Image, 'MAX_IMAGE_PIXELS', 50_000):
                report = b.run(archive, folder, apply=True, home=home, min_mb=0, min_free_bytes=0)
            # Plain huge photo: the baseline's Image.open raises; recorded per photo, run continues.
            self.assertEqual(report['status'], 'ok_with_failures')
            [failure] = report['failures']
            self.assertIn('DecompressionBombError', failure['error'])
            # Huge photo with a trailer: the trailer path refuses it with the exact cause.
            [bomb] = [k for k in report['reasons'] if k.endswith('trailer_path: pixel_check_failed')]
            self.assertEqual(report['reasons'][bomb], 1)
            [refusal] = report['trailer_refusals']
            [text] = refusal['texts']
            self.assertEqual(refusal['code'], 'pixel_check_failed')
            self.assertTrue(text.startswith('pixel_check_failed: DecompressionBombError: '), text)
            rows = [json.loads(line) for line in (home/'.local/share/amber/photo_journal.jsonl').read_text().splitlines()]
            [row] = [r for r in rows if r['path'].endswith('huge_sef.jpg') and r['state'] == 'skipped']
            self.assertEqual(row['trailer_refusal'], text)
            self.assertEqual(report['replaced'], 1)


if __name__ == '__main__':
    unittest.main()
