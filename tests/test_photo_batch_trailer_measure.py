"""Read-only trailer measurement on generated photos."""
import io
from pathlib import Path
import shutil
import tempfile
import unittest

from PIL import Image

from tools import photo_batch_trailer_measure as m


def jpeg(seed, tail=b''):
    image = Image.new('RGB', (320, 241))
    image.putdata([((x*3+y+seed) % 256, (y*5+x) % 256, (x+y*2+seed) % 256)
                   for y in range(241) for x in range(320)])
    out = io.BytesIO()
    exif = Image.Exif()
    exif[271] = 'SyntheticCam'
    image.save(out, format='JPEG', quality=92, subsampling=2, exif=exif)
    return out.getvalue()+tail


@unittest.skipUnless(shutil.which('jpegtran') and shutil.which('cc'), 'jpegtran and cc required')
class TrailerMeasureTests(unittest.TestCase):
    def test_measures_without_changing_anything(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            files = {'plain.jpg': jpeg(1), 'sef.jpg': jpeg(2, b'\0'*8+b'samsung-block'+b'SEFT'),
                     'motion.jpg': jpeg(3, b'\0\0\0\x18ftypmp42synthetic-video')}
            for n, raw in files.items():
                (root/n).write_bytes(raw)
            stats = {n: (root/n).stat().st_mtime_ns for n in files}
            report = m.measure(root)
            for n, raw in files.items():
                self.assertEqual((root/n).read_bytes(), raw)
                self.assertEqual((root/n).stat().st_mtime_ns, stats[n])
            t = report['by_trailer']
            self.assertEqual(set(t), {'no_trailer', 'samsung_sef', 'motion_photo_video'})
            for kind in t.values():
                self.assertEqual((kind['count'], kind['lossless_ok']), (1, 1))
                self.assertGreater(kind['saved_bytes'], 0)
            self.assertEqual(t['samsung_sef']['tail_bytes'], 25)
            self.assertEqual(report['refused'], {})

    def test_split_finds_tail(self):
        segs, end = m.split(jpeg(4, b'TAIL'))
        self.assertEqual(jpeg(4, b'TAIL')[end:], b'TAIL')


if __name__ == '__main__':
    unittest.main()
