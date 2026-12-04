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
import warnings

from PIL import Image, JpegImagePlugin

MAX_BYTES = 32 * 1024 * 1024
MAX_PIXELS = 16_000_000


class PreviewError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise PreviewError(reason)


def classify(data):
    """Ordinary 8-bit baseline grayscale/YCbCr, one scan, supported APP metadata."""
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
        if marker in (0xe0, 0xe1, 0xe2):
            require((marker == 0xe2 or marker not in seen) and frame is None, 'unsupported_metadata')
            if marker == 0xe0:
                require(len(payload) == 14 and payload[:5] == b'JFIF\0' and
                        payload[5] == 1 and payload[6] <= 2 and payload[7] <= 2 and
                        payload[8:10] != b'\0\0' and payload[10:12] != b'\0\0' and
                        payload[12:] == b'\0\0', 'unsupported_jfif')
            elif marker == 0xe1:
                require(payload.startswith(b'Exif\0\0'), 'unsupported_app1')
            else:
                require(payload.startswith(b'ICC_PROFILE\0') and len(payload) > 14,
                        'unsupported_app2')
            metadata.append((marker, payload))
        elif marker == 0xc0:
            require(frame is None and len(payload) >= 6 and payload[0] == 8,
                    'unsupported_frame')
            count = payload[5]
            require(count in (1, 3) and len(payload) == 6+3*count and
                    payload[6::3] == bytes(range(1, count+1)), 'unsupported_frame')
            h, w = int.from_bytes(payload[1:3], 'big'), int.from_bytes(payload[3:5], 'big')
            sampling_ok = (payload[7] == 0x11 if count == 1 else
                           payload[7] in (0x11, 0x21, 0x22) and payload[10] == payload[13] == 0x11)
            require(0 < w*h <= MAX_PIXELS and sampling_ok, 'unsupported_dimensions_or_sampling')
            frame = payload
        elif marker == 0xda:
            require(frame is not None and (0xe0 in seen or 0xe1 in seen) and
                    0xdb in seen and 0xc4 in seen, 'unsupported_scan')
            count = frame[5]
            require(len(payload) == 4+2*count and payload[0] == count and
                    payload[1:1+2*count:2] == bytes(range(1, count+1)) and
                    payload[-3:] == b'\x00\x3f\x00', 'unsupported_scan')
            chunks = [p for code, p in metadata if code == 0xe2]
            if chunks:
                require(count == 3 and all(p[12] == i and p[13] == len(chunks)
                                           for i, p in enumerate(chunks, 1)), 'unsupported_icc_sequence')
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


# Common camera tags with self-contained values; no thumbnails, MakerNote,
# unknown private tags or embedded image/offset-bearing extensions.
_IFD0 = {256, 257, 270, 271, 272, 274, 282, 283, 296, 305, 306, 315,
         33432, 34665, 34853}
_EXIF = {33434, 33437, 34850, 34855, 34864, 34865, 34866, 36864, 36867,
         36868, 36880, 36881, 36882, 37121, 37122, 37377, 37378, 37379,
         37380, 37381, 37382, 37383, 37384, 37385, 37386, 37520, 37521,
         37522, 40960, 40961, 40962, 40963, 41495, 41728, 41729, 41985,
         41986, 41987, 41988, 41989, 41990, 41991, 41992, 41993, 41994,
         41996, 42032, 42033, 42034, 42035, 42036, 42037}


def check_exif(im):
    if 'exif' not in im.info:
        return
    raw = im.info['exif']
    require(not any(token in raw.lower() for token in
                    (b'motionphoto', b'microvideo', b'gainmap', b'hdrgm', b'gcontainer')),
            'unsupported_exif')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            exif = im.getexif()
            require(set(exif) <= _IFD0 and
                    (274 not in exif or type(exif[274]) is int and 1 <= exif[274] <= 8) and
                    (270 not in exif or type(exif[270]) is str and exif[270].isascii()),
                    'unsupported_exif')
            details = exif.get_ifd(34665) if 34665 in exif else {}
            gps = exif.get_ifd(34853) if 34853 in exif else {}
            require(set(details) <= _EXIF and set(gps) <= set(range(32)), 'unsupported_exif')
            require(40961 not in details or details[40961] in (1, 65535), 'unsupported_exif_color')
            # Canonical roundtrip is a conservative layout check only. The
            # encoder copies the original APP bytes, never this serialization.
            require(exif.tobytes() == raw, 'unsupported_exif')
    except (OSError, ValueError, TypeError, KeyError, IndexError, SyntaxError, Warning) as exc:
        if isinstance(exc, PreviewError):
            raise
        raise PreviewError('unsupported_exif') from None


def check_icc(im):
    chunks = [payload for tag, payload in im.applist if tag == 'APP2']
    if not chunks and 'icc_profile' not in im.info:
        return
    raw = im.info.get('icc_profile')
    require(raw == b''.join(p[14:] for p in chunks), 'unsupported_icc')
    require(isinstance(raw, bytes) and 128 <= len(raw) <= 1024*1024 and
            int.from_bytes(raw[:4], 'big') == len(raw) and raw[36:40] == b'acsp' and
            raw[12:16] in (b'mntr', b'scnr') and raw[16:20] == b'RGB ' and
            raw[20:24] in (b'XYZ ', b'Lab ') and im.mode == 'RGB', 'unsupported_icc')
    try:
        from PIL import ImageCms
    except ImportError:
        raise PreviewError('unsupported_icc') from None
    try:
        profile = ImageCms.ImageCmsProfile(io.BytesIO(raw))
        require(profile.profile.is_matrix_shaper, 'unsupported_icc')
        # Verify the profile is usable for ordinary RGB interpretation.
        ImageCms.buildTransform(profile, ImageCms.createProfile('sRGB'), 'RGB', 'RGB')
    except (ImportError, OSError, ValueError, TypeError, ImageCms.PyCMSError):
        raise PreviewError('unsupported_icc') from None


def pixels(data):
    with Image.open(io.BytesIO(data)) as im:
        require(im.format == 'JPEG' and im.mode in ('RGB', 'L'), 'unsupported_color')
        check_exif(im)
        check_icc(im)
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
