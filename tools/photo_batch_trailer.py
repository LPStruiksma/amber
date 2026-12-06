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
  they keep pointing at the same embedded images, and the MPF primary-image size,
  which is set to the new primary JPEG length;
* a trailer is identified only when every non-zero byte lies inside a structure
  walked here: the SEF directory's blocks, an MPF-indexed JPEG or an MP4 box chain;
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


def sef_span(tail):
    """Samsung SEF trailer: data blocks, then 'SEFH' directory, uint32 directory length, 'SEFT'.

    Directory entries (12 bytes: pad, type, offset back from SEFH, length) locate each data
    block before SEFH. Returns the spans (start, end) inside tail of each block and of the
    directory through SEFT, None if there is no SEFT footer, or raises with the exact field
    that did not fit. Bytes between blocks are not covered: they go through the normal check.
    """
    if len(tail) < 8 or not tail.endswith(b'SEFT'):
        return None
    n = struct.unpack('<I', tail[-8:-4])[0]
    h = len(tail) - 8 - n
    require(h >= 0 and tail[h:h+4] == b'SEFH', f'sef_header_missing dir_len={n} tail_bytes={len(tail)}')
    require(h + 12 <= len(tail) - 8, f'sef_directory_short dir_len={n}')
    count = struct.unpack('<I', tail[h+8:h+12])[0]
    require(h + 12 + 12*count <= len(tail) - 8, f'sef_directory_short count={count} dir_len={n}')
    spans = [(h, len(tail))]
    for i in range(count):
        _, typ, off, size = struct.unpack('<HHII', tail[h+12+12*i:h+24+12*i])
        block = h - off
        require(0 <= block and block + size <= h,
                f'sef_block_outside_trailer entry={i} type={typ:#06x} offset={off} size={size} sefh_at={h}')
        spans.append((block, block + size))
    return spans


def mp4_end(tail, pos, limit):
    """End of a top-level MP4 box chain that starts with 'ftyp' at pos, or None."""
    if tail[pos+4:pos+8] != b'ftyp':
        return None
    while pos + 8 <= limit:
        size, typ = struct.unpack('>I4s', tail[pos:pos+8])
        if not all(0x20 <= c < 0x7f for c in typ):
            break
        if size == 1:
            if pos + 16 > limit:
                break
            size = struct.unpack('>Q', tail[pos+8:pos+16])[0]
            if size < 16:
                break
        elif size == 0:
            size = limit - pos
        elif size < 8:
            break
        if pos + size > limit:
            break
        pos += size
    return pos


def trailer_parts(raw, segs, end):
    """Identify every byte after EOI. Returns (kind, uncovered (start, end) or None).

    A trailer counts as identified only when each non-zero byte belongs to a structure we
    can walk: the Samsung SEF block, an MPF-indexed embedded JPEG, or an MP4 box chain
    (Motion Photo video). Metadata that merely names a format identifies nothing.
    """
    tail = raw[end:]
    if not tail:
        return 'no_trailer', None
    kinds, spans = [], []
    sef = sef_span(tail)
    if sef:
        kinds.append('samsung_sef')
        spans.extend(sef)
    for seg in segs:
        if not is_mpf(raw, seg):
            continue
        kinds.append('mpf_offsets')
        for _, off, size, _, base in mpf_entries(raw, seg):
            if off == 0:
                continue
            a = base + off - end
            require(0 <= a and a + size <= len(tail) and tail[a:a+2] == b'\xff\xd8',
                    f'mpf_entry_outside_trailer offset={off} size={size} image_end={end} file={len(raw)}')
            spans.append((a, a + size))
    covered = bytearray(len(tail))
    for a, b in spans:
        covered[a:b] = b'\1' * (b - a)
    pos = 0
    while pos < len(tail):
        if covered[pos]:
            pos += 1
            continue
        limit = covered.find(b'\1', pos)
        limit = len(tail) if limit < 0 else limit
        video = mp4_end(tail, pos, limit)
        if video is None or video == pos:
            if tail[pos] == 0:
                pos += 1
                continue
            return '+'.join(kinds + ['unknown_trailer']), (pos, limit)
        if 'motion_photo_video' not in kinds:
            kinds.append('motion_photo_video')
        covered[pos:video] = b'\1' * (video - pos)
        pos = video
    return '+'.join(kinds) or 'zero_padding', None


def tail_signature(tail, uncovered=None):
    """First and last 16 bytes of the trailer, hex, plus where the unidentified part starts."""
    sig = f'head={tail[:16].hex()} end={tail[-16:].hex()}'
    if uncovered:
        a, b = uncovered
        sig += f' uncovered_at={a} uncovered_bytes={b-a} uncovered_head={tail[a:a+16].hex()}'
    return sig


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


def compare_mpf(original, candidate, seg_o, seg_n, end_o, end_n):
    """MPF segments equal except offsets and the primary size; every embedded image is unchanged.

    The primary entry's size must equal its JPEG's length (SOI..EOI) before and after.
    """
    eo, en = mpf_entries(original, seg_o), mpf_entries(candidate, seg_n)
    require(len(eo) == len(en), 'mpf_entry_count_changed')
    po, pn = bytearray(original[seg_o[1]:seg_o[2]]), bytearray(candidate[seg_n[1]:seg_n[2]])
    for (fo, off_o, size_o, _, base_o), (fn, off_n, size_n, _, base_n) in zip(eo, en):
        if off_o == 0:
            require(off_n == 0, 'mpf_primary_offset_changed')
            require(size_o == end_o and size_n == end_n,
                    f'mpf_primary_size_mismatch original={size_o}/{end_o} candidate={size_n}/{end_n}')
            po[fo-seg_o[1]-4:fo-seg_o[1]] = b'\0'*4
            pn[fn-seg_n[1]-4:fn-seg_n[1]] = b'\0'*4
        else:
            require(size_o == size_n, 'mpf_size_changed')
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
            compare_mpf(original, candidate, a, b, eo, en)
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
    # The owner exception covers photos with data after the image only.
    require(tail, 'no_trailer')
    kind, uncovered = trailer_parts(original, segs, end)
    if uncovered:
        exc = PreviewError('unknown_trailer')
        exc.signature = tail_signature(tail, uncovered)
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
        for (_, off, size, _, base_o), (field, _, _, e, base_n) in zip(old_entries, mpf_entries(frozen, sn)):
            if off == 0:
                # The primary image's size is its SOI..EOI length, which just shrank.
                require(size == end, f'mpf_primary_size_unexpected size={size} image_end={end}')
                new[field-4:field] = struct.pack(e+'I', len(new))
                continue
            target = base_o + off + delta  # the embedded image moves with the trailer
            new_off = target - base_n
            require(new_off > 0, 'mpf_offset_underflow')
            new[field:field+4] = struct.pack(e+'I', new_off)
    candidate = bytes(new) + tail
    verify(original, candidate, comparator)
    return candidate, kind
