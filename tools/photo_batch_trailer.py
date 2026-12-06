"""Trailer-preserving lossless JPEG shrink (owner decision 2026-12-05, amber#48).

Most Samsung camera photos keep extra data after the JPEG end marker: Samsung's
SEF camera block, Motion Photo video, or multi-picture (MPF) images such as
gain maps. The original safety rules refused all of them. Lukas chose
"Run lossless anyway" (2026-12-05 23:48Z), so this module shrinks only the image
part and keeps everything else exactly:

* the image part is re-encoded with ``jpegtran -copy all -optimize``: same DCT
  coefficients, same decoded pixels;
* every APP/COM metadata segment stays byte-identical, except the offset fields
  of an MPF index, which are moved by exactly the bytes the image part shrank so
  they keep pointing at the same embedded images;
* the trailer is appended byte-for-byte. Samsung SEF and Google Motion Photo
  locate their data from the end of the file, so they stay valid.

``verify`` checks all of that again on the finished bytes, independently of
``build``. Trailers we cannot identify are refused with their signature kept.
"""
import io
import shutil
import struct
import subprocess

from PIL import Image

try:
    from . import jpeg_preview as codec
except ImportError:
    import jpeg_preview as codec

PreviewError = codec.PreviewError
require = codec.require


def split(raw):
    """Walk markers to the first real EOI (V7 jpeg_structure rules).

    Returns (segments, end): segments are (code, payload_start, payload_end) for
    every marker segment before EOI; end is the offset just past EOI.
    """
    require(raw[:2] == b'\xff\xd8', 'not_jpeg')
    pos, segs, scans = 2, [], 0
    while pos < len(raw):
        require(raw[pos] == 0xff, 'bad_marker')
        while pos < len(raw) and raw[pos] == 0xff:
            pos += 1
        require(pos < len(raw), 'truncated_marker')
        code = raw[pos]
        pos += 1
        if code == 0xd9:
            require(scans > 0, 'no_scan')
            return segs, pos
        require(code not in (0, 0xd8, 1, *range(0xd0, 0xd8)), 'unexpected_marker')
        n = int.from_bytes(raw[pos:pos+2], 'big')
        require(n >= 2 and pos+n <= len(raw), 'bad_length')
        segs.append((code, pos+2, pos+n))
        pos += n
        if code == 0xda:
            scans += 1
            while True:
                pos = raw.find(b'\xff', pos)
                require(0 <= pos < len(raw)-1, 'missing_eoi')
                c = raw[pos+1]
                if c == 0 or 0xd0 <= c <= 0xd7:
                    pos += 2
                elif c == 0xff:
                    pos += 1
                else:
                    break
    raise PreviewError('missing_eoi')


def is_metadata(code):
    return 0xe0 <= code <= 0xef or code == 0xfe


def is_mpf(raw, seg):
    code, a, _ = seg
    return code == 0xe2 and raw[a:a+4] == b'MPF\0'


def trailer_kind(raw, segs, tail):
    kinds = []
    if tail.endswith(b'SEFT'):
        kinds.append('samsung_sef')
    xmp = b''.join(raw[a:b] for c, a, b in segs
                   if c == 0xe1 and raw[a:b].startswith(b'http://ns.adobe.com/xap/1.0/'))
    if b'MotionPhoto' in xmp or b'MicroVideo' in xmp or b'ftyp' in tail[:4096]:
        kinds.append('motion_photo_video')
    if any(is_mpf(raw, s) for s in segs):
        kinds.append('mpf_offsets')
    if tail and not kinds:
        kinds.append('zero_padding' if not tail.strip(b'\0') else 'unknown_trailer')
    return '+'.join(kinds) or 'no_trailer'


def tail_signature(tail):
    """First and last 16 bytes of an unidentified trailer, hex: groups trailers by format."""
    return f'head={tail[:16].hex()} end={tail[-16:].hex()}'


def mpf_entries(raw, seg):
    """Yield (absolute position of the 4-byte offset field, offset, size) for each MP entry.

    Offsets are relative to the MPF TIFF header (payload start + 4).
    """
    _, a, b = seg
    base = a + 4
    order = raw[base:base+2]
    require(order in (b'II', b'MM'), 'mpf_bad_byte_order')
    e = '<' if order == b'II' else '>'
    require(struct.unpack(e+'H', raw[base+2:base+4])[0] == 42, 'mpf_bad_header')
    ifd = base + struct.unpack(e+'I', raw[base+4:base+8])[0]
    require(base+8 <= ifd and ifd+2 <= b, 'mpf_bad_ifd')
    count = struct.unpack(e+'H', raw[ifd:ifd+2])[0]
    entries_at = entries_len = None
    for i in range(count):
        t = ifd + 2 + 12*i
        require(t+12 <= b, 'mpf_bad_ifd')
        tag, typ, n, value = struct.unpack(e+'HHII', raw[t:t+12])
        if tag == 0xb002:
            require(typ == 7 and n % 16 == 0, 'mpf_bad_entry_table')
            entries_at, entries_len = base + value, n
    require(entries_at is not None and entries_at + entries_len <= b, 'mpf_no_entry_table')
    out = []
    for i in range(entries_len // 16):
        p = entries_at + 16*i
        _, size, offset = struct.unpack(e+'III', raw[p:p+12])
        out.append((p+8, offset, size, e, base))
    return out


def compare_mpf(original, candidate, seg_o, seg_n):
    """MPF segments equal except offsets; every non-primary entry points at the same bytes."""
    eo, en = mpf_entries(original, seg_o), mpf_entries(candidate, seg_n)
    require(len(eo) == len(en), 'mpf_entry_count_changed')
    po, pn = bytearray(original[seg_o[1]:seg_o[2]]), bytearray(candidate[seg_n[1]:seg_n[2]])
    for (fo, off_o, size_o, _, base_o), (fn, off_n, size_n, _, base_n) in zip(eo, en):
        require(size_o == size_n, 'mpf_size_changed')
        if off_o == 0:
            require(off_n == 0, 'mpf_primary_offset_changed')
        else:
            require(original[base_o+off_o:base_o+off_o+size_o] == candidate[base_n+off_n:base_n+off_n+size_n]
                    and candidate[base_n+off_n:base_n+off_n+2] == b'\xff\xd8', 'mpf_entry_not_preserved')
        po[fo-seg_o[1]:fo-seg_o[1]+4] = b'\0'*4
        pn[fn-seg_n[1]:fn-seg_n[1]+4] = b'\0'*4
    require(po == pn, 'mpf_segment_changed')


def pixels(head):
    try:
        with Image.open(io.BytesIO(head)) as im:
            im.load()
            return im.size, im.mode, im.tobytes()
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError) as exc:
        # e.g. a 200 MP photo over Pillow's pixel limit: refuse this photo only, keep the cause.
        raise PreviewError(f'pixel_check_failed: {type(exc).__name__}: {exc}') from exc


def coefficients_equal(a, b, comparator):
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory(prefix='amber-trailer-cmp-') as name:
        pa, pb = Path(name)/'a.jpg', Path(name)/'b.jpg'
        pa.write_bytes(a)
        pb.write_bytes(b)
        result = subprocess.run([str(comparator), str(pa), str(pb)], capture_output=True, timeout=60)
        require(result.returncode == 0 and not result.stderr,
                f'coefficient_check_failed rc={result.returncode} '
                f'{result.stderr.decode("utf8", "replace").strip()}')


def verify(original, candidate, comparator):
    """Independent check of a finished candidate. Returns saved bytes."""
    so, eo = split(original)
    sn, en = split(candidate)
    require(original[eo:] == candidate[en:], 'trailer_changed')
    mo = [s for s in so if is_metadata(s[0])]
    mn = [s for s in sn if is_metadata(s[0])]
    require(len(mo) == len(mn), 'metadata_segment_count_changed')
    for a, b in zip(mo, mn):
        require(a[0] == b[0], 'metadata_order_changed')
        if is_mpf(original, a):
            require(is_mpf(candidate, b), 'mpf_lost')
            compare_mpf(original, candidate, a, b)
        else:
            require(original[a[1]:a[2]] == candidate[b[1]:b[2]], 'metadata_changed')
    coefficients_equal(original[:eo], candidate[:en], comparator)
    require(pixels(original[:eo]) == pixels(candidate[:en]), 'decoded_pixels_changed')
    require(len(candidate) < len(original), 'no_savings')
    return len(original) - len(candidate)


def build(original, comparator):
    """Return (candidate bytes, trailer kind) or raise PreviewError with the reason."""
    segs, end = split(original)
    head, tail = original[:end], original[end:]
    kind = trailer_kind(original, segs, tail)
    # The owner exception covers photos with data after the image only.
    require(tail, 'no_trailer')
    if 'unknown_trailer' in kind:
        exc = PreviewError('unknown_trailer')
        exc.signature = tail_signature(tail)
        raise exc
    jpegtran = shutil.which('jpegtran')
    require(jpegtran is not None, 'missing_jpegtran (Termux: pkg install libjpeg-turbo-progs)')
    result = subprocess.run([jpegtran, '-copy', 'all', '-optimize'], input=head, capture_output=True,
                            timeout=60)
    require(result.returncode == 0 and not result.stderr,
            f'jpegtran rc={result.returncode} {result.stderr.decode("utf8", "replace").strip()}')
    new = bytearray(result.stdout)
    new_segs, new_end = split(bytes(new))
    require(new_end == len(new), 'jpegtran_output_has_trailer')
    delta = len(new) - len(head)  # negative when smaller
    old_mpf = [s for s in segs if is_mpf(original, s)]
    new_mpf = [s for s in new_segs if is_mpf(bytes(new), s)]
    require(len(old_mpf) == len(new_mpf), 'mpf_lost')
    for so, sn in zip(old_mpf, new_mpf):
        old_entries = mpf_entries(original, so)
        frozen = bytes(new)
        for (_, off, _, _, base_o), (field, _, _, e, base_n) in zip(old_entries, mpf_entries(frozen, sn)):
            if off == 0:
                continue
            target = base_o + off + delta  # the embedded image moves with the trailer
            new_off = target - base_n
            require(new_off > 0, 'mpf_offset_underflow')
            new[field:field+4] = struct.pack(e+'I', new_off)
    candidate = bytes(new) + tail
    verify(original, candidate, comparator)
    return candidate, kind
