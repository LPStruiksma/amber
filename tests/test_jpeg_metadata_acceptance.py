"""Practical lossless metadata checks using synthetic JPEGs only."""
import io
from pathlib import Path
import struct
import tempfile
import unittest

from PIL import Image, ImageCms


def marker(code, payload):
    return bytes((255, code)) + struct.pack('>H', len(payload) + 2) + payload


def camera_jpeg(profile, *, orientation=6, optimize=False):
    w, h = 320, 241
    image = Image.frombytes('RGB', (w, h), bytes(v for y in range(h) for x in range(w)
        for v in ((x*3+y)%256, (y*5+x)%256, (x+y*2)%256)))
    exif = Image.Exif()
    exif[271] = 'Synthetic camera'
    exif[272] = 'Synthetic model'
    exif[274] = orientation
    exif[306] = '2026:01:02 03:04:05'
    exif[34665] = {36867: '2026:01:02 03:04:05', 33434: .01, 34855: 100, 37386: 4.0}
    stream = io.BytesIO()
    image.save(stream, format='JPEG', quality=92, optimize=optimize, subsampling=2,
               dpi=(300, 300), exif=exif, icc_profile=profile)
    return stream.getvalue()


def replace_icc(raw, pieces):
    pos = 2
    while pos < len(raw):
        end = pos+2+int.from_bytes(raw[pos+2:pos+4], 'big')
        if raw[pos+1] == 0xe2 and raw[pos+4:end].startswith(b'ICC_PROFILE\0'):
            return raw[:pos] + b''.join(marker(0xe2, b'ICC_PROFILE\0'+p) for p in pieces) + raw[end:]
        pos = end
    raise AssertionError('missing fixture ICC segment')


def inspect(data):
    with Image.open(io.BytesIO(data)) as im:
        im.load()
        return (im.size, im.mode, im.tobytes(), im.quantization,
                im.info.get('exif'), im.info.get('icc_profile'), im.info.get('dpi'))


class MetadataFixtures(unittest.TestCase):
    def test_camera_metadata_fixture_and_incomplete_icc_control(self):
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
        raw = camera_jpeg(profile)
        small = camera_jpeg(profile, optimize=True)
        self.assertLess(len(small), len(raw))
        self.assertEqual(inspect(raw), inspect(small))
        changed = camera_jpeg(profile, orientation=1, optimize=True)
        self.assertEqual(inspect(small)[:4], inspect(changed)[:4])
        self.assertNotEqual(inspect(small)[4], inspect(changed)[4])
        split = replace_icc(raw, (b'\x01\x02'+profile[:294], b'\x02\x02'+profile[294:]))
        self.assertEqual(inspect(raw), inspect(split))
        incomplete = replace_icc(raw, (b'\x01\x02'+profile,))
        self.assertIsNone(inspect(incomplete)[5])
        with Image.open(io.BytesIO(raw)) as im:
            self.assertEqual(im.getexif()[274], 6)
            self.assertEqual(im.getexif().get_ifd(34665)[34855], 100)


class MetadataAcceptance(unittest.TestCase):
    def setUp(self):
        from tools import jpeg_preview
        self.codec = jpeg_preview
        self.profile = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
        self.raw = camera_jpeg(self.profile)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name)/'original.jpg'
        self.output = Path(temp.name)/'candidate.jpg'

    def test_camera_metadata_lossless_and_no_savings(self):
        self.source.write_bytes(self.raw)
        result = self.codec.preview(self.source, self.output)
        candidate = self.output.read_bytes()
        self.assertLess(len(candidate), len(self.raw))
        self.assertEqual(result['savings_bytes'], len(self.raw)-len(candidate))
        self.assertEqual(inspect(self.raw), inspect(candidate))
        self.assertEqual(self.source.read_bytes(), self.raw)
        no_savings = self.output.with_name('repeat.jpg')
        with self.assertRaises(self.codec.PreviewError):
            self.codec.preview(self.output, no_savings)
        self.assertFalse(no_savings.exists())
        self.assertEqual(self.output.read_bytes(), candidate)

    def test_orientation_change_rejected(self):
        changed = camera_jpeg(self.profile, orientation=1, optimize=True)
        with self.assertRaises(self.codec.PreviewError):
            self.codec.validate_pair(self.raw, changed)

    def test_protected_and_incomplete_color_metadata_refused(self):
        cases = (self.raw+b'unknown-trailer',
                 self.raw[:2]+marker(0xe2, b'MPF\0synthetic')+self.raw[2:],
                 self.raw[:2]+marker(0xe1, b'http://ns.adobe.com/xap/1.0/\0<synthetic MotionPhoto="1"/>')+self.raw[2:],
                 self.raw[:2]+marker(0xe1, b'http://ns.adobe.com/xap/1.0/\0<synthetic hdrgm:Version="1.0"/>')+self.raw[2:],
                 replace_icc(self.raw, (b'\x01\x02'+self.profile,)))
        for raw in cases:
            with self.subTest(length=len(raw)):
                self.source.write_bytes(raw)
                with self.assertRaises(self.codec.PreviewError):
                    self.codec.preview(self.source, self.output)
                self.assertEqual(self.source.read_bytes(), raw)
                self.assertFalse(self.output.exists())


if __name__ == '__main__':
    unittest.main()
