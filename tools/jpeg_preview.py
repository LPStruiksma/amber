"""Disposable single-JPEG candidate preview. Not approved for personal media."""
import argparse
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from PIL import Image, JpegImagePlugin

MAX_BYTES = 32 * 1024 * 1024
MAX_PIXELS = 16_000_000


class PreviewError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise PreviewError(reason)


def classify(data):
    """Narrow ordinary JFIF, 8-bit three-component baseline, one scan only."""
    require(len(data) <= MAX_BYTES and data[:2] == b'\xff\xd8', 'unsupported_input')
    pos, metadata, frame = 2, [], None
    seen = set()
    while pos < len(data):
        require(data[pos:pos+1] == b'\xff' and pos+4 <= len(data), 'invalid_marker')
        marker = data[pos+1]
        length = int.from_bytes(data[pos+2:pos+4], 'big')
        end = pos+2+length
        require(length >= 2 and end <= len(data), 'invalid_length')
        payload = data[pos+4:end]
        pos = end
        if marker in (0xe0, 0xe1):
            require(marker not in seen and frame is None, 'unsupported_metadata')
            if marker == 0xe0:
                require(len(payload) == 14 and payload[:5] == b'JFIF\0' and
                        payload[5] == 1 and payload[6] <= 2 and payload[7] <= 2 and
                        payload[8:10] != b'\0\0' and payload[10:12] != b'\0\0' and
                        payload[12:] == b'\0\0', 'unsupported_jfif')
            else:
                require(payload.startswith(b'Exif\0\0'), 'unsupported_app1')
            metadata.append((marker, payload))
        elif marker == 0xc0:
            require(frame is None and len(payload) == 15 and payload[0] == 8 and
                    payload[5] == 3 and payload[6::3] == b'\x01\x02\x03', 'unsupported_frame')
            h, w = int.from_bytes(payload[1:3], 'big'), int.from_bytes(payload[3:5], 'big')
            require(0 < w*h <= MAX_PIXELS and payload[7] in (0x11, 0x21, 0x22) and
                    payload[10] == payload[13] == 0x11, 'unsupported_dimensions_or_sampling')
            frame = payload
        elif marker == 0xda:
            require(frame is not None and 0xe0 in seen and 0xdb in seen and 0xc4 in seen and
                    len(payload) == 10 and payload[0] == 3 and payload[1::2][:3] == b'\x01\x02\x03' and
                    payload[-3:] == b'\x00\x3f\x00', 'unsupported_scan')
            while True:
                pos = data.find(b'\xff', pos)
                require(pos >= 0 and pos+1 < len(data), 'missing_eoi')
                if data[pos+1] == 0:
                    pos += 2
                    continue
                require(data[pos:pos+2] == b'\xff\xd9' and pos+2 == len(data), 'unsupported_scan_or_tail')
                return tuple(metadata), frame
        elif marker not in (0xdb, 0xc4):
            raise PreviewError('unsupported_marker')
        seen.add(marker)
    raise PreviewError('missing_scan')


def pixels(data):
    with Image.open(io.BytesIO(data)) as im:
        require(im.format == 'JPEG' and im.mode == 'RGB', 'unsupported_color')
        exif = im.getexif()
        if 'exif' in im.info:
            # Only canonical, flat orientation/description EXIF is supported.
            require(set(exif) <= {270, 274} and
                    (274 not in exif or type(exif[274]) is int and 1 <= exif[274] <= 8) and
                    (270 not in exif or type(exif[270]) is str and exif[270].isascii()) and
                    exif.tobytes() == im.info['exif'], 'unsupported_exif')
        im.load()
        return im.size, im.tobytes(), im.info, im.quantization, JpegImagePlugin.get_sampling(im)


def compile_helper(name, directory):
    target = directory / name
    subprocess.run(['cc', str(Path(__file__).with_name(name+'.c')), '-o', str(target), '-ljpeg'],
                   check=True, timeout=30, capture_output=True)
    return target


def validate_pair(original, candidate):
    require(classify(original) == classify(candidate), 'metadata_or_frame_changed')
    require(pixels(original) == pixels(candidate), 'decoded_image_or_metadata_changed')
    with tempfile.TemporaryDirectory(prefix='amber-compare-') as name:
        directory = Path(name)
        a, b = directory/'a.jpg', directory/'b.jpg'
        a.write_bytes(original)
        b.write_bytes(candidate)
        comparator = compile_helper('jpeg_compare', directory)
        result = subprocess.run([str(comparator), str(a), str(b)], capture_output=True, timeout=30)
        require(result.returncode == 0 and not result.stderr, 'coefficient_check_failed')
    require(len(candidate) < len(original), 'no_savings')
    return result.stdout.decode('ascii').strip()


def read_source(source):
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_size <= MAX_BYTES, 'unsupported_source')
        data = stream.read(MAX_BYTES+1)
        after = os.fstat(stream.fileno())
        require(len(data) == before.st_size and (before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                (after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'source_changed')
        return data


def preview(source, output):
    original = read_source(source)
    classify(original)
    pixels(original)
    with tempfile.TemporaryDirectory(prefix='amber-preview-') as name:
        directory = Path(name)
        jpegtran = shutil.which('jpegtran')
        command = ([jpegtran, '-copy', 'all', '-optimize'] if jpegtran else
                   [str(compile_helper('jpeg_demo_coefficients', directory))])
        result = subprocess.run(command, input=original, capture_output=True, timeout=30, check=True)
        require(not result.stderr, 'encoder_warning')
        candidate = result.stdout
    coefficients = validate_pair(original, candidate)
    require(read_source(source) == original, 'source_changed')
    with Path(output).open('xb') as stream:
        stream.write(candidate)
    return dict(original_bytes=len(original), candidate_bytes=len(candidate),
                savings_bytes=len(original)-len(candidate),
                savings_percent=round(100*(len(original)-len(candidate))/len(original), 2),
                coefficients=coefficients, exact_pixels=True, supported_metadata_equal=True,
                actual_reclaimed_bytes=0, disposable_only=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source')
    parser.add_argument('output')
    parser.add_argument('--disposable', action='store_true', required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(preview(args.source, args.output), indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({'status': 'refused', 'reason': str(exc) if isinstance(exc, PreviewError)
                          else 'io_or_codec_failure'}))
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
