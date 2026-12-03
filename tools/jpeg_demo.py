"""P01 disposable synthetic JPEG demo, not a real-media optimizer.

Usage: python tools/jpeg_demo.py NEW_DIRECTORY
Requires Pillow plus jpegtran, or a C compiler and libjpeg development headers.
The output directory must not exist. Both JPEGs are retained for inspection.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from PIL import Image, JpegImagePlugin


def make_fixture(path):
    width, height = 1024, 768
    pixels = bytes(v for y in range(height) for x in range(width)
                   for v in ((x // 4 + y // 8) % 256,
                             (y // 3 + x // 16) % 256,
                             ((x // 64 ^ y // 64) * 28) % 256))
    image = Image.frombytes("RGB", (width, height), pixels)
    exif = Image.Exif()
    exif[274] = 1  # orientation
    exif[270] = "AMBER synthetic demonstration"
    with path.open("xb") as stream:
        image.save(stream, format="JPEG", quality=92, optimize=False,
                   subsampling=2, dpi=(300, 300), exif=exif)


def inspect(path):
    with Image.open(path) as image:
        if image.format != "JPEG" or image.mode != "RGB":
            raise ValueError("unexpected synthetic JPEG format")
        image.load()
        metadata = {k: image.info.get(k) for k in
                    ("exif", "jfif", "jfif_version", "jfif_unit", "jfif_density", "dpi", "icc_profile")}
        return (image.size, image.mode, image.tobytes(), metadata,
                image.quantization, JpegImagePlugin.get_sampling(image))


def run(directory):
    directory = Path(directory)
    directory.mkdir()  # refuse an existing directory, never overwrite a file
    source = directory / "original.jpg"
    candidate = directory / "candidate.jpg"
    make_fixture(source)
    before = source.read_bytes()
    with tempfile.TemporaryDirectory(prefix="amber-jpeg-build-") as build:
        jpegtran = shutil.which("jpegtran")
        if jpegtran:
            command = [jpegtran, "-copy", "all", "-optimize"]
            backend = "jpegtran"
        else:
            compiler = shutil.which("cc")
            if not compiler:
                raise RuntimeError("install jpegtran, or cc and libjpeg development headers")
            executable = Path(build) / "jpeg_coefficients"
            helper = Path(__file__).with_name("jpeg_demo_coefficients.c")
            subprocess.run([compiler, str(helper), "-o", str(executable), "-ljpeg"],
                           check=True, timeout=30)
            command = [str(executable)]
            backend = "libjpeg coefficient API"
        with source.open("rb") as inp, candidate.open("xb") as out:
            subprocess.run(command, stdin=inp, stdout=out, check=True, timeout=30)
    original = inspect(source)
    output = inspect(candidate)
    if source.read_bytes() != before:
        raise ValueError("source changed")
    if original != output:
        raise ValueError("candidate validation failed; original retained")
    size = candidate.stat().st_size
    if size >= len(before):
        raise ValueError("candidate not smaller; original retained")
    return dict(backend=backend, original_bytes=len(before), candidate_bytes=size,
                candidate_savings_bytes=len(before)-size,
                candidate_savings_percent=round(100*(len(before)-size)/len(before), 2),
                dimensions=list(original[0]), exact_decoded_pixels=True,
                supported_metadata_equal=True, quantization_and_sampling_equal=True,
                original_sha256=hashlib.sha256(before).hexdigest(),
                original_unchanged=True, actual_reclaimed_bytes=0,
                synthetic_only=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", help="new directory for generated original and candidate")
    args = parser.parse_args()
    print(json.dumps(run(args.directory), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
