"""Disposable P01 preview acceptance, using generated ordinary JFIF JPEGs.

FixtureOracle can run before CORE publishes the preview. PreviewAcceptance
uses the published CLI contract; no real media or replacement is involved.
Requires Pillow; the existing demo helper and cc/libjpeg are used only by
coefficient-control tests.
"""
import io
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import unittest

from PIL import Image, JpegImagePlugin


ROOT = Path(__file__).resolve().parents[1]
PREVIEW = ROOT / "tools" / "jpeg_preview.py"


def make_jpeg(path, *, optimize=False):
    width, height = 320, 241
    pixels = bytes(v for y in range(height) for x in range(width)
                   for v in ((x // 4 + y // 8) % 256,
                             (y // 3 + x // 16) % 256,
                             ((x // 64 ^ y // 64) * 28) % 256))
    with Image.frombytes("RGB", (width, height), pixels) as image:
        image.save(path, format="JPEG", quality=92, optimize=optimize, subsampling=2)


def inspect(data):
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        return (image.size, image.mode, image.tobytes(), image.quantization,
                JpegImagePlugin.get_sampling(image), image.info.get("jfif_density"))


def changed_density(data):
    # Pillow's generated JFIF APP0 is first, with one-byte units and
    # two big-endian density fields. Change only the X density.
    if data[:11] != b"\xff\xd8\xff\xe0\x00\x10JFIF\x00":
        raise AssertionError("unexpected fixture JFIF header")
    result = bytearray(data)
    result[15] = 2 if result[15] != 2 else 3
    return bytes(result)


def changed_coefficient(raw, directory):
    # Test-only alteration of the already integrated demo helper. It
    # changes one quantized DC value in the first component/block,
    # without re-encoding pixels or changing quantization tables.
    helper = (ROOT / "tools" / "jpeg_demo_coefficients.c").read_text()
    needle = "    coefficients = jpeg_read_coefficients(&src);"
    if helper.count(needle) != 1:
        raise AssertionError("unexpected fixture helper")
    changed = helper.replace(needle, needle + "\n"
        "    JBLOCKARRAY row = (*src.mem->access_virt_barray)"
        "((j_common_ptr)&src, coefficients[0], 0, 1, TRUE);\n"
        "    row[0][0][0] += 16;")
    c = directory / "changed.c"
    c.write_text(changed)
    exe = directory / "changed"
    subprocess.run(["cc", str(c), "-o", str(exe), "-ljpeg"],
                   check=True, capture_output=True, timeout=30)
    return subprocess.run([str(exe)], input=raw, check=True,
                          capture_output=True, timeout=30).stdout


class FixtureOracle(unittest.TestCase):
    def test_ordinary_metadata_tail_and_no_savings_controls(self):
        with tempfile.TemporaryDirectory() as temp:
            source, optimized = Path(temp) / "source.jpg", Path(temp) / "optimized.jpg"
            make_jpeg(source)
            make_jpeg(optimized, optimize=True)
            raw, small = source.read_bytes(), optimized.read_bytes()
            self.assertTrue(raw.endswith(b"\xff\xd9"))
            self.assertTrue(small.endswith(b"\xff\xd9"))
            self.assertLess(len(small), len(raw))
            self.assertEqual(inspect(raw), inspect(small))
            metadata = changed_density(small)
            self.assertEqual(inspect(metadata)[:-1], inspect(small)[:-1])
            self.assertNotEqual(inspect(metadata)[-1], inspect(small)[-1])
            tail = raw + b"synthetic unknown trailer"
            self.assertEqual(inspect(tail), inspect(raw))
            self.assertFalse(tail.endswith(b"\xff\xd9"))
            # Repeated optimized encoding of identical pixels is a stable
            # no-savings control on the local pinned encoder.
            repeat = Path(temp) / "repeat.jpg"
            make_jpeg(repeat, optimize=True)
            self.assertEqual(repeat.read_bytes(), small)

    def test_changed_coefficient_fixture(self):
        if not shutil.which("cc"):
            self.skipTest("fixture writer requires cc/libjpeg headers")
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            source = directory / "source.jpg"
            make_jpeg(source)
            raw = source.read_bytes()
            altered = changed_coefficient(raw, directory)
            a, b = inspect(raw), inspect(altered)
            self.assertEqual(a[:2], b[:2])
            self.assertEqual(a[3:], b[3:])
            self.assertNotEqual(a[2], b[2])
            self.assertEqual(source.read_bytes(), raw)


class PreviewAcceptance(unittest.TestCase):
    def setUp(self):
        self.assertTrue(PREVIEW.is_file(), "CORE preview is not present")
        temp = tempfile.TemporaryDirectory(prefix="amber-qa-jpeg-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source.jpg"
        self.output = self.root / "candidate.jpg"
        make_jpeg(self.source)

    def run_preview(self):
        before = self.source.read_bytes()
        result = subprocess.run([sys.executable, str(PREVIEW), str(self.source),
                                 str(self.output), "--disposable"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(self.source.read_bytes(), before)
        return result

    def test_ordinary_candidate_smaller_and_pixels_metadata_equal(self):
        result = self.run_preview()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        original, candidate = self.source.read_bytes(), self.output.read_bytes()
        self.assertLess(len(candidate), len(original))
        self.assertEqual(inspect(original), inspect(candidate))

    def test_validator_rejects_valid_metadata_and_coefficient_changes(self):
        from tools import jpeg_preview as preview
        original = self.source.read_bytes()
        result = self.run_preview()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        candidate = self.output.read_bytes()
        changed_metadata = changed_density(candidate)
        self.assertNotEqual(preview.classify(original), preview.classify(changed_metadata))
        with self.assertRaisesRegex(preview.PreviewError, "metadata_or_frame_changed"):
            preview.validate_pair(original, changed_metadata)
        altered = changed_coefficient(original, self.root)
        self.assertEqual(preview.classify(original), preview.classify(altered))
        with self.assertRaisesRegex(preview.PreviewError, "decoded_image_or_metadata_changed"):
            preview.validate_pair(original, altered)
        modified = self.root / "changed.jpg"
        modified.write_bytes(altered)
        comparator = preview.compile_helper("jpeg_compare", self.root)
        good = subprocess.run([str(comparator), str(self.source), str(self.output)],
                              capture_output=True, timeout=30)
        bad = subprocess.run([str(comparator), str(self.source), str(modified)],
                             capture_output=True, timeout=30)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertIn(b"blocks=1880 coefficients=120320 equal=yes", good.stdout)
        self.assertEqual(bad.returncode, 1, bad.stderr)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(self.output.read_bytes(), candidate)

    def test_unknown_tail_rejected_without_output(self):
        self.source.write_bytes(self.source.read_bytes() + b"synthetic unknown trailer")
        result = self.run_preview()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())

    def test_existing_output_preserved(self):
        self.output.write_bytes(b"existing output sentinel")
        result = self.run_preview()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.output.read_bytes(), b"existing output sentinel")

    def test_no_savings_rejected_without_output(self):
        make_jpeg(self.source, optimize=True)
        result = self.run_preview()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
