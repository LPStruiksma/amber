"""READ-ONLY measurement for PNG screenshots and graphics: what would lossless WebP and
lossless JPEG XL save? (idea round autodev#2381 idea 2, amber#75). Nothing on the phone
changes; candidates live only in a temp directory that is removed at the end.

Per PNG (and with --gif, still GIFs) the tool encodes lossless WebP (Pillow/libwebp,
method 6, exact=True so colour under transparent pixels survives) and, when `cjxl` and
`djxl` are on PATH (Termux: `pkg install libjxl`), lossless JPEG XL (`cjxl -d 0`).
Each candidate is decoded again and must be pixel-identical to the source in RGBA
(alpha included) with the same ICC profile bytes; otherwise the candidate is refused with
the raw reason. Counted savings only use verified candidates.

Refused up front, with the exact text in the JSON report: animated images, 16-bit PNGs
(Pillow reads them at 8 bit, so identity could not be proven), images over 50 MP.

The kill line of the unit: under 1 GB saved, or the result cannot open in Samsung Gallery.
The summary prints the estimate against it. The printed summary has no file names; the
JSON file (--out, kept on the phone; never overwrites an existing file) has every refusal and error with its full text.
"""
import argparse
from collections import Counter, defaultdict
import io
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time

from PIL import Image

try:
    from .photo_opportunity import entries
except ImportError:
    from photo_opportunity import entries

MAX_PIXELS = 50_000_000
KILL_LINE_BYTES = 1_000_000_000
PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
FORMATS = ('webp', 'jxl')


class Refused(Exception):
    """A file or candidate that cannot be measured; the text is the raw reason."""


def png_bit_depth(raw):
    """Bit depth from the IHDR chunk (byte 24), or None when the header is not a PNG."""
    if raw[:8] != PNG_MAGIC or raw[12:16] != b'IHDR' or len(raw) < 26:
        return None
    return raw[24]


def reference(raw, allow_gif):
    """Decode the source once: (RGBA image, icc bytes or None). Raises Refused."""
    depth = png_bit_depth(raw)
    if depth == 16:
        raise Refused('16-bit PNG: Pillow reads 16-bit channels at 8 bit, so pixel identity cannot be proven')
    with Image.open(io.BytesIO(raw)) as im:
        kind = im.format
        if kind not in ('PNG',) + (('GIF',) if allow_gif else ()):
            raise Refused(f'format {kind} not measured')
        if getattr(im, 'is_animated', False) or getattr(im, 'n_frames', 1) > 1:
            raise Refused(f'animated ({getattr(im, "n_frames", "?")} frames, {kind})')
        if im.width * im.height > MAX_PIXELS:
            raise Refused(f'{im.width}x{im.height} over {MAX_PIXELS} pixels')
        im.load()
        icc = im.info.get('icc_profile')
        return im.convert('RGBA'), icc, im.mode


def same_pixels(a, b):
    if a.size != b.size:
        raise Refused(f'size changed {a.size} -> {b.size}')
    if a.tobytes() != b.tobytes():
        raise Refused('decoded pixels differ from the source (RGBA bytes)')


def encode_webp(im, icc, mode):
    out = io.BytesIO()
    options = dict(format='WEBP', lossless=True, quality=100, method=6, exact=True)
    if icc:
        options['icc_profile'] = icc
    im.save(out, **options)
    data = out.getvalue()
    with Image.open(io.BytesIO(data)) as back:
        back.load()
        if icc != back.info.get('icc_profile'):
            raise Refused('ICC profile not preserved by WebP')
        same_pixels(im, back.convert('RGBA'))
    return len(data)


def jxl_tools():
    return shutil.which('cjxl'), shutil.which('djxl')


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        raise Refused(f'{cmd[0]} exit {p.returncode}: {(p.stderr or p.stdout).strip()}')


def encode_jxl(im, icc, work):
    """Encode the verified-RGBA reference losslessly; ICC is carried via the PNG we hand to cjxl."""
    cjxl, djxl = jxl_tools()
    src, enc, dec = work / 'in.png', work / 'out.jxl', work / 'back.png'
    options = dict(format='PNG')
    if icc:
        options['icc_profile'] = icc
    im.save(src, **options)
    for p in (enc, dec):
        p.unlink(missing_ok=True)
    run([cjxl, str(src), str(enc), '-d', '0', '-e', '7', '--quiet'])
    run([djxl, str(enc), str(dec), '--quiet'])
    with Image.open(dec) as back:
        back.load()
        if icc != back.info.get('icc_profile'):
            raise Refused('ICC profile not preserved by JPEG XL')
        same_pixels(im, back.convert('RGBA'))
    return enc.stat().st_size


def measure(roots, *, sample=0, gif=False, formats=FORMATS, progress=None):
    started = time.monotonic()
    errors, found, seen = [], [], set()
    skipped_not_regular = aliased = 0
    exts = ('.png',) + (('.gif',) if gif else ())
    all_bytes = 0
    for root in roots:
        for entry in entries(Path(root)):
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                errors.append(dict(stage='stat', path=entry.path, error=f'{type(exc).__name__}: {exc}'))
                continue
            if not stat.S_ISREG(info.st_mode):
                skipped_not_regular += 1
                continue
            key = (info.st_dev, info.st_ino)
            if key in seen:
                aliased += 1
                continue
            seen.add(key)
            all_bytes += info.st_size
            if entry.name.lower().endswith(exts):
                found.append((entry.path, info.st_size))
    total_files, total_found_bytes = len(found), sum(s for _, s in found)
    chosen = found
    if sample and sample < len(found):
        step = len(found) / sample
        chosen = [found[int(i * step)] for i in range(sample)]
    jxl = jxl_tools()
    jxl_note = None
    active = [f for f in formats if f != 'jxl' or all(jxl)]
    if 'jxl' in formats and not all(jxl):
        jxl_note = f'cjxl={jxl[0]} djxl={jxl[1]}: not on PATH, JPEG XL not measured (Termux: pkg install libjxl, then check `command -v cjxl djxl`)'
    stats = {f: dict(files=0, source_bytes=0, new_bytes=0, refused=Counter()) for f in active}
    refused_files = Counter()
    refusal_log = []
    measured_bytes = 0
    with tempfile.TemporaryDirectory(prefix='amber-png-measure-') as tmp:
        work = Path(tmp)
        for n, (path, size) in enumerate(chosen, 1):
            if progress and n % 25 == 0:
                print(f'  {n}/{len(chosen)} PNGs', file=progress, flush=True)
            try:
                raw = Path(path).read_bytes()
                im, icc, mode = reference(raw, gif)
            except Refused as exc:
                refused_files[str(exc).split(':')[0].split(' (')[0]] += 1
                refusal_log.append(dict(path=path, stage='source', reason=str(exc)))
                continue
            except Exception as exc:
                errors.append(dict(stage='decode', path=path, error=f'{type(exc).__name__}: {exc}'))
                continue
            measured_bytes += size
            for f in active:
                s = stats[f]
                s['files'] += 1
                s['source_bytes'] += size
                try:
                    new = encode_webp(im, icc, mode) if f == 'webp' else encode_jxl(im, icc, work)
                except Refused as exc:
                    s['refused'][str(exc).split(':')[0]] += 1
                    refusal_log.append(dict(path=path, stage=f, reason=str(exc)))
                    s['new_bytes'] += size  # a refused file keeps its original size
                    continue
                except Exception as exc:
                    errors.append(dict(stage=f, path=path, error=f'{type(exc).__name__}: {exc}'))
                    s['refused']['error'] += 1
                    s['new_bytes'] += size
                    continue
                # A bigger candidate is never taken: the file stays a PNG.
                s['new_bytes'] += min(new, size)
    # Extrapolate from every sampled byte (refused and unreadable files included): a full census gives 1.0.
    sampled_bytes = sum(size for _, size in chosen)
    scale = total_found_bytes / sampled_bytes if sampled_bytes else 0
    formats_out = {}
    for f, s in stats.items():
        saved = s['source_bytes'] - s['new_bytes']
        est = round(saved * scale)
        formats_out[f] = dict(
            files=s['files'], source_bytes=s['source_bytes'], bytes_after=s['new_bytes'],
            saved_bytes=saved, saved_percent=round(100 * saved / s['source_bytes'], 1) if s['source_bytes'] else 0.0,
            estimated_all_saved_bytes=est, estimated_all_saved_gb=round(est / 1e9, 3),
            clears_kill_line=est >= KILL_LINE_BYTES, refused=dict(s['refused']))
    return dict(
        roots=[str(r) for r in roots], seconds=round(time.monotonic() - started, 1),
        all_files_bytes=all_bytes, png_files=total_files, png_bytes=total_found_bytes,
        png_gb=round(total_found_bytes / 1e9, 3), sampled=len(chosen), sampled_bytes=sampled_bytes, measured_bytes=measured_bytes,
        extrapolation_factor=round(scale, 3), aliased_skipped=aliased, not_regular_skipped=skipped_not_regular,
        source_refused=dict(refused_files), formats=formats_out, jxl_note=jxl_note,
        kill_line_bytes=KILL_LINE_BYTES, refusals=refusal_log, errors=errors,
        gallery_check='NOT DONE HERE: Samsung Gallery opening a WebP/JXL result needs a phone check (see docs/status.md)')


def summary(r):
    lines = [f"Read-only. {r['png_files']} image files, {r['png_gb']} GB; measured {r['sampled']} "
             f"(extrapolated x{r['extrapolation_factor']})."]
    for f, x in r['formats'].items():
        lines.append(f"Lossless {f}: {x['saved_percent']}% smaller on the measured files = about "
                     f"{x['estimated_all_saved_gb']} GB for all; kill line (1 GB) "
                     f"{'CLEARED' if x['clears_kill_line'] else 'NOT cleared'}; refused: {x['refused'] or 'none'}.")
    if r['jxl_note']:
        lines.append(r['jxl_note'])
    if r['source_refused']:
        lines.append(f"Refused sources: {r['source_refused']} (full text in the JSON file).")
    if r['errors']:
        lines.append(f"Errors: {len(r['errors'])} (full text in the JSON file).")
    lines.append(r['gallery_check'])
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('folder', nargs='+', help='one or more folders (recursive)')
    parser.add_argument('--sample', type=int, default=0, help='evenly spread PNGs to encode (0 = all)')
    parser.add_argument('--gif', action='store_true', help='also measure still (non-animated) GIFs')
    parser.add_argument('--format', action='append', choices=FORMATS, help='repeatable; default webp and jxl')
    parser.add_argument('--out', default='png-measure.json', help='full JSON report (kept locally)')
    args = parser.parse_args(argv)
    Image.MAX_IMAGE_PIXELS = None
    report = measure(args.folder, sample=args.sample, gif=args.gif,
                     formats=tuple(args.format or FORMATS), progress=sys.stderr)
    # Exclusive create: --out can never overwrite an existing file, so a typo cannot destroy media.
    try:
        with open(args.out, 'x') as stream:
            stream.write(json.dumps(report, indent=1, sort_keys=True))
    except FileExistsError:
        print(f'Refused: --out {args.out} already exists; the report was not written. Choose a new file name.', file=sys.stderr)
        print(summary(report))
        return 2
    print(summary(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
