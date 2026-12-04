"""Independent disposable baseline-first acceptance; local audited archive required."""
import io
import os
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, JpegImagePlugin
from tools import baseline_jpeg_preview as adapter


def inspect(data):
    with Image.open(io.BytesIO(data)) as im:
        im.load()
        return (im.size, im.mode, im.tobytes(), im.quantization,
                JpegImagePlugin.get_sampling(im), im.info.get('exif'),
                im.info.get('jfif_density'), im.info.get('dpi'))


@unittest.skipUnless(os.environ.get('AMBER_BASELINE_ZIP'), 'local baseline archive required')
class BaselineAcceptance(unittest.TestCase):
    def setUp(self):
        self.archive = Path(os.environ['AMBER_BASELINE_ZIP'])
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_large_ordinary_q92_q95_economics_and_exact_output(self):
        # Above the real 6 MB discovery threshold; intentionally noisy, not
        # representative photos. Lower threshold is only a disposable test.
        image = Image.frombytes('RGB', (3072, 2560),
                                random.Random(42).randbytes(3072 * 2560 * 3))
        exif = Image.Exif()
        exif[274] = 1
        exif[270] = 'Synthetic QA fixture'
        for variant, quality in (('v7', 92), ('service', 95)):
            with self.subTest(variant=variant, quality=quality):
                source = self.root / f'ordinary-{quality}.jpg'
                output = self.root / f'candidate-{quality}.jpg'
                image.save(source, quality=quality, optimize=False, subsampling=2,
                           exif=exif, dpi=(300, 300))
                raw = source.read_bytes()
                self.assertGreater(len(raw), 6_000_000)
                base = adapter.load_baseline(self.archive, variant)
                with patch.object(base, 'optimize_worker', side_effect=AssertionError('unexpected legacy worker')), \
                     patch.object(adapter, 'load_baseline', return_value=base):
                    default = adapter.preview(self.archive, source, output, variant=variant)
                    self.assertEqual(default['reason'], 'savings_below_baseline_threshold')
                    self.assertEqual(default['required_savings_percent'], 20.0)
                    self.assertIs(default['baseline_q92'], quality == 92)
                    self.assertFalse(output.exists())
                    lower = adapter.preview(self.archive, source, output, variant=variant, jpeg_saving=.05)
                self.assertEqual(lower['status'], 'candidate_created')
                self.assertEqual(lower['required_savings_percent'], 5.0)
                self.assertEqual(lower['candidate_bytes'], default['candidate_bytes'])
                candidate = output.read_bytes()
                self.assertEqual(len(candidate), lower['candidate_bytes'])
                self.assertEqual(len(raw) - len(candidate), lower['candidate_savings_bytes'])
                self.assertEqual(lower['actual_reclaimed_bytes'], 0)
                self.assertEqual(inspect(raw), inspect(candidate))
                self.assertEqual(source.read_bytes(), raw)

    def test_ai_folder_and_occupied_output(self):
        folder = self.root / 'synthetic-ai'
        folder.mkdir()
        source, output = folder / 'ordinary.jpg', self.root / 'candidate.jpg'
        im = Image.new('RGB', (320, 241))
        im.putdata([((x*3+y)%256, (y*5+x)%256, (x+y*2)%256)
                    for y in range(241) for x in range(320)])
        im.save(source, quality=92, optimize=False)
        raw = source.read_bytes()
        for variant in ('v7', 'service'):
            with self.subTest(variant=variant):
                self.assertEqual(adapter.preview(self.archive, source, output, variant=variant)['reason'],
                                 'baseline_ineligible')
                report = adapter.preview(self.archive, source, output, variant=variant, ai_folders=(folder,))
                self.assertEqual(report['status'], 'candidate_created')
                self.assertEqual(report['required_savings_percent'], 3.0)
                candidate = output.read_bytes()
                self.assertEqual(inspect(raw), inspect(candidate))
                with self.assertRaises(FileExistsError):
                    adapter.preview(self.archive, source, output, variant=variant, ai_folders=(folder,))
                self.assertEqual(output.read_bytes(), candidate)
                self.assertEqual(source.read_bytes(), raw)
                output.unlink()  # QA-owned temporary output only

    def test_protected_and_non_jpeg_never_reach_encoder(self):
        stream = io.BytesIO()
        Image.new('RGB', (32, 32)).save(stream, format='JPEG')
        raw = stream.getvalue()
        cases = [('ordinary.jpg', raw + b'unknown-tail'),
                 ('ordinary.jpg', raw[:2] + b'\xff\xe2\x00\x06MPF\0' + raw[2:]),
                 ('ordinary.png', raw), ('ordinary.gif', raw)]
        output = self.root / 'candidate.jpg'
        for variant in ('v7', 'service'):
            for name, data in cases:
                with self.subTest(variant=variant, name=name, length=len(data)):
                    source = self.root / name
                    source.write_bytes(data)
                    with patch.object(adapter.codec, 'preview', side_effect=AssertionError('encoder reached')):
                        report = adapter.preview(self.archive, source, output, variant=variant, min_mb=0)
                    self.assertEqual(report['status'], 'skipped')
                    self.assertEqual(source.read_bytes(), data)
                    self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()
