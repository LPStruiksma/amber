"""Synthetic camera metadata expansion: no personal images or writes to inputs."""
import io
from pathlib import Path
import tempfile
import unittest

from PIL import Image, ImageCms, TiffImagePlugin
from tools import jpeg_preview as p


def fixture(*, gray=False, optimize=False, maker_note=False, description='Synthetic camera'):
    width, height = 320, 241
    pixels = bytes(v for y in range(height) for x in range(width)
                   for v in ((x // 4 + y // 8) % 256,
                             (y // 3 + x // 16) % 256,
                             ((x // 64 ^ y // 64) * 28) % 256))
    im = Image.frombytes('RGB', (width, height), pixels)
    exif = Image.Exif()
    exif[270] = description
    exif[271] = 'Synthetic make'
    exif[272] = 'Synthetic model'
    exif[274] = 6
    exif[306] = '2026:01:01 12:00:00'
    exif[34665] = {33434: TiffImagePlugin.IFDRational(1, 125),
                   33437: TiffImagePlugin.IFDRational(28, 10), 34855: 100,
                   36867: '2026:01:01 12:00:00', 40961: 1,
                   40962: width, 40963: height}
    if maker_note:
        exif[34665][37500] = b'opaque maker note'
    # Synthetic GPS location, not a personal fixture.
    exif[34853] = {1: 'N', 2: (TiffImagePlugin.IFDRational(0),)*3,
                   3: 'E', 4: (TiffImagePlugin.IFDRational(0),)*3}
    params = {} if gray else {'icc_profile': ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()}
    if gray:
        im = im.convert('L')
    raw = io.BytesIO()
    im.save(raw, format='JPEG', quality=92, optimize=optimize, exif=exif, dpi=(300, 300), **params)
    return raw.getvalue()


def segment(marker, payload):
    return b'\xff' + bytes([marker]) + (len(payload)+2).to_bytes(2, 'big') + payload


def split_icc(raw):
    metadata, _ = p.classify(raw)
    original = next(payload for marker, payload in metadata if marker == 0xe2)
    body = original[14:]
    mid = len(body)//2
    first = segment(0xe2, b'ICC_PROFILE\0\x01\x02'+body[:mid])
    second = segment(0xe2, b'ICC_PROFILE\0\x02\x02'+body[mid:])
    return raw.replace(segment(0xe2, original), first+second, 1), first, second


class CameraMetadataTests(unittest.TestCase):
    def run_candidate(self, raw):
        with tempfile.TemporaryDirectory() as name:
            a, b = Path(name)/'input.jpg', Path(name)/'output.jpg'
            a.write_bytes(raw)
            result = p.preview(a, b)
            self.assertEqual(a.read_bytes(), raw)
            self.assertGreater(result['savings_bytes'], 0)
            self.assertIn('equal=yes', result['coefficients'])
            candidate = b.read_bytes()
            self.assertEqual(p.classify(raw), p.classify(candidate))
            self.assertEqual(p.pixels(raw), p.pixels(candidate))
            return result, candidate

    def test_camera_nested_exif_gps_and_rgb_icc(self):
        raw = fixture()
        _, candidate = self.run_candidate(raw)
        with Image.open(io.BytesIO(candidate)) as image:
            self.assertEqual(image.getexif()[274], 6)
            self.assertEqual(image.getexif().get_ifd(34665)[34855], 100)
            self.assertEqual(image.getexif().get_ifd(34853)[1], 'N')
            self.assertIsNotNone(image.info['icc_profile'])

    def test_split_icc_and_exif_only(self):
        raw, first, second = split_icc(fixture())
        self.run_candidate(raw)
        metadata, _ = p.classify(raw)
        jfif = next(payload for marker, payload in metadata if marker == 0xe0)
        self.run_candidate(raw.replace(segment(0xe0, jfif), b'', 1))
        for invalid in (raw.replace(first+second, second+first, 1),
                        raw.replace(second, b'', 1), raw.replace(second, first, 1)):
            with self.assertRaisesRegex(p.PreviewError, 'unsupported_icc_sequence'):
                p.classify(invalid)

    def test_grayscale(self):
        _, candidate = self.run_candidate(fixture(gray=True))
        with Image.open(io.BytesIO(candidate)) as image:
            self.assertEqual(image.mode, 'L')

    def test_unsupported_metadata_no_output(self):
        raw = fixture()
        metadata, _ = p.classify(raw)
        icc = next(payload for marker, payload in metadata if marker == 0xe2)
        broken = raw.replace(segment(0xe2, icc), segment(0xe2, icc[:50]), 1)
        motion = segment(0xe1, b'http://ns.adobe.com/xap/1.0/\0MotionPhoto')
        for data in (fixture(maker_note=True), broken, raw+b'tail',
                     raw[:2]+motion+raw[2:], fixture(description='synthetic gainmap')):
            with self.subTest(length=len(data)), tempfile.TemporaryDirectory() as name:
                a, b = Path(name)/'input.jpg', Path(name)/'output.jpg'
                a.write_bytes(data)
                with self.assertRaises(p.PreviewError):
                    p.preview(a, b)
                self.assertEqual(a.read_bytes(), data)
                self.assertFalse(b.exists())

    def test_changed_metadata_and_no_savings(self):
        raw = fixture()
        _, candidate = self.run_candidate(raw)
        for other in (candidate,):
            with self.assertRaisesRegex(p.PreviewError, 'no_savings'):
                p.validate_pair(other, other)
        changed = fixture(optimize=True, description='Changed camera description')
        with self.assertRaisesRegex(p.PreviewError, 'metadata_or_frame_changed'):
            p.validate_pair(raw, changed)
        metadata, _ = p.classify(candidate)
        profile = next(payload for marker, payload in metadata if marker == 0xe2)
        changed_profile = bytearray(profile)
        # Change only a profile header byte (raw metadata comparison rejects it).
        changed_profile[14+44] ^= 1
        modified = candidate.replace(segment(0xe2, profile), segment(0xe2, changed_profile), 1)
        with self.assertRaisesRegex(p.PreviewError, 'metadata_or_frame_changed'):
            p.validate_pair(raw, modified)


if __name__ == '__main__':
    unittest.main()
