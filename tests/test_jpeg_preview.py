import io
from pathlib import Path
import tempfile
import unittest
import subprocess

from PIL import Image
from tools import jpeg_preview as p


def fixture(*, optimize=False, progressive=False, description='synthetic', altered=False):
    im = Image.new('RGB', (160, 128))
    im.putdata([((x*3+y)%256, (y*5+x)%256, (x+y*2+int(altered)*20)%256)
                for y in range(128) for x in range(160)])
    exif = Image.Exif()
    exif[270] = description
    exif[274] = 1
    stream = io.BytesIO()
    im.save(stream, format='JPEG', quality=92, optimize=optimize, progressive=progressive,
            exif=exif, dpi=(300, 300))
    return stream.getvalue()


class PreviewTests(unittest.TestCase):
    def test_candidate_and_exclusive_output(self):
        with tempfile.TemporaryDirectory() as name:
            a, b = Path(name)/'source.jpg', Path(name)/'candidate.jpg'
            original = fixture()
            a.write_bytes(original)
            result = p.preview(a, b)
            self.assertGreater(result['savings_bytes'], 0)
            self.assertEqual(a.read_bytes(), original)
            candidate = b.read_bytes()
            self.assertEqual(p.pixels(original), p.pixels(candidate))
            with self.assertRaises(FileExistsError):
                p.preview(a, b)
            self.assertEqual(b.read_bytes(), candidate)
            with self.assertRaises(FileExistsError):
                p.preview(a, a)
            self.assertEqual(a.read_bytes(), original)

    def test_protected_and_unsupported_rejected(self):
        original = fixture()
        for data in (original+b'video-tail', original[:-2], fixture(progressive=True),
                     original[:2]+b'\xff\xe2\x00\x06MPF\0'+original[2:]):
            with self.subTest(length=len(data)), tempfile.TemporaryDirectory() as name:
                a, b = Path(name)/'source.jpg', Path(name)/'candidate.jpg'
                a.write_bytes(data)
                with self.assertRaises(p.PreviewError):
                    p.preview(a, b)
                self.assertEqual(a.read_bytes(), data)
                self.assertFalse(b.exists())

    def test_changed_metadata_and_no_savings(self):
        original = fixture()
        for candidate in (fixture(optimize=True, description='changed'), original):
            with self.assertRaises(p.PreviewError):
                p.validate_pair(original, candidate)

    def test_comparator_rejects_changed_coefficients(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            a, b = directory/'a.jpg', directory/'b.jpg'
            a.write_bytes(fixture())
            b.write_bytes(fixture(altered=True))
            comparator = p.compile_helper('jpeg_compare', directory)
            result = subprocess.run([str(comparator), str(a), str(b)], capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 1)


if __name__ == '__main__':
    unittest.main()
