"""READ-ONLY measurement for a photo archive: what would a lossy re-save and removing
exact duplicates free? (owner decision 2026-12-07 19:06Z, amber#48: "Measure lossy and
duplicates"). Nothing on the phone changes.

Lossless shrinking freed only 0.3% in the owner's 56 GB social-media export archive, so
this measures the two other levers before any decision:

* Exact duplicates: files with identical bytes (size first, then SHA-256), across every
  folder given. Reported as the bytes freed by keeping one copy of each.
* Lossy re-save: an evenly spread sample of JPEGs is re-encoded in memory with Pillow at
  each target quality (EXIF and ICC kept, chroma subsampling kept, optimized Huffman,
  progressive). Data after the image (Samsung block, Motion Photo video) counts as kept.
  The source quality is estimated from its quantization tables; a photo whose estimated
  quality is already at or below the target is counted as "would skip" (re-saving it
  would lose quality for little gain). Each re-save is scored by PSNR in dB against the
  decoded original (above ~40 dB differences are hard to see; above ~45 dB invisible).
  The sample's percentage is extrapolated to all JPEG bytes.

The printed summary has no file names. The JSON file (--out, kept on the phone) has the
full record, including every error with its exact text.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
import io
import json
import math
import os
from pathlib import Path
import stat
import statistics
import sys
import time
import traceback

from PIL import Image, ImageChops, ImageStat

try:
    from .photo_opportunity import entries
    from . import photo_batch_trailer as trailer
except ImportError:
    from photo_opportunity import entries
    import photo_batch_trailer as trailer

JPEG_EXT = ('.jpg', '.jpeg')
# Larger photos are counted, not re-saved: decoding a 200 MP photo twice can exhaust phone memory.
MAX_RESAVE_PIXELS = 50_000_000
# IJG standard luminance table (Annex K); order does not matter for the sum used below.
STD_LUMA = (16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55,
            14, 13, 16, 24, 40, 57, 69, 56, 14, 17, 22, 29, 51, 87, 80, 62,
            18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113, 92,
            49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99)


def estimate_quality(im):
    """IJG-equivalent quality of the luminance table (1-100), or None without tables."""
    tables = getattr(im, 'quantization', None) or {}
    if 0 not in tables:
        return None
    scale = 100.0 * sum(tables[0]) / sum(STD_LUMA)
    q = (200 - scale) / 2 if scale <= 100 else 5000 / scale
    return max(1, min(100, round(q)))


def psnr(a, b):
    diff = ImageChops.difference(a, b)
    mse = statistics.fmean(r * r for r in ImageStat.Stat(diff).rms)
    return 99.0 if mse == 0 else round(10 * math.log10(255 ** 2 / mse), 2)


def trailer_bytes(raw):
    """Bytes after the first real end-of-image marker (kept as-is by any re-save)."""
    try:
        _, end = trailer.split(raw)
    except Exception:
        return 0
    return len(raw) - end


class TooLarge(Exception):
    pass


def resave(raw, quality):
    """Return (new total bytes, PSNR dB, estimated source quality)."""
    with Image.open(io.BytesIO(raw)) as im:
        if im.width * im.height > MAX_RESAVE_PIXELS:
            raise TooLarge(f'{im.width}x{im.height} over {MAX_RESAVE_PIXELS} pixels')
        im.load()
        source_q = estimate_quality(im)
        options = dict(format='JPEG', quality=quality, optimize=True, progressive=True,
                       subsampling='keep')
        for key in ('exif', 'icc_profile'):
            if im.info.get(key):
                options[key] = im.info[key]
        out = io.BytesIO()
        im.save(out, **options)
        with Image.open(io.BytesIO(out.getvalue())) as again:
            again.load()
            a = im.convert('RGB')
            score = psnr(a, again.convert('RGB'))
    return len(out.getvalue()) + trailer_bytes(raw), score, source_q


def file_hash(path, size):
    h = hashlib.sha256()
    with open(path, 'rb') as stream:
        while chunk := stream.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def measure(roots, *, sample=300, qualities=(92, 85), duplicates=True, progress=None):
    started = time.monotonic()
    errors = []
    by_ext = defaultdict(lambda: [0, 0])
    sizes = defaultdict(list)
    jpegs = []
    seen = set()  # (st_dev, st_ino): overlapping roots, aliases and hard links count once
    aliased = 0
    for root in roots:
        root = Path(root)
        for entry in entries(root):
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                errors.append(dict(stage='stat', path=entry.path, error=f'{type(exc).__name__}: {exc}'))
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            key = (info.st_dev, info.st_ino)
            if key in seen:
                aliased += 1
                continue
            seen.add(key)
            ext = os.path.splitext(entry.name)[1].lower() or '(none)'
            by_ext[ext][0] += 1
            by_ext[ext][1] += info.st_size
            if duplicates and info.st_size:
                sizes[info.st_size].append(entry.path)
            if ext in JPEG_EXT:
                jpegs.append((entry.path, info.st_size))

    dup = dict(groups=0, extra_files=0, bytes_freed=0, by_ext=Counter())
    if duplicates:
        for size, paths in sizes.items():
            if len(paths) < 2:
                continue
            groups = defaultdict(list)
            for p in paths:
                try:
                    groups[file_hash(p, size)].append(p)
                except OSError as exc:
                    errors.append(dict(stage='hash', path=p, error=f'{type(exc).__name__}: {exc}'))
            for same in groups.values():
                if len(same) > 1:
                    dup['groups'] += 1
                    dup['extra_files'] += len(same) - 1
                    dup['bytes_freed'] += size * (len(same) - 1)
                    dup['by_ext'][os.path.splitext(same[0])[1].lower()] += size * (len(same) - 1)
        dup['by_ext'] = dict(dup['by_ext'].most_common())

    jpeg_bytes = sum(s for _, s in jpegs)
    step = max(1, len(jpegs) // sample) if sample else 1
    picked = jpegs[::step][:sample] if sample else jpegs
    per_q = {q: dict(photos=0, original_bytes=0, saved_bytes=0, would_skip_low_quality=0,
                     not_smaller=0, psnr=[]) for q in qualities}
    source_q = Counter()
    reasons = Counter()
    too_large = 0
    for i, (path, size) in enumerate(picked, 1):
        try:
            raw = Path(path).read_bytes()
            # Every quality first; a photo counts for all of them or for none, so the
            # per-quality samples stay the same photos.
            results = [(q, *resave(raw, q)) for q in qualities]
        except TooLarge as exc:
            too_large += 1
            errors.append(dict(stage='too_large', path=path, error=f'TooLarge: {exc}'))
            continue
        except Exception as exc:  # one photo failing must not stop the measurement
            code = type(exc).__name__
            reasons[code] += 1
            errors.append(dict(stage='resave', path=path, error=f'{code}: {exc}',
                               trace=traceback.format_exc()))
            continue
        for q, new, score, sq in results:
            r = per_q[q]
            r['photos'] += 1
            r['original_bytes'] += len(raw)
            if sq is not None and sq <= q:
                r['would_skip_low_quality'] += 1
            elif new >= len(raw):
                r['not_smaller'] += 1
            else:
                r['saved_bytes'] += len(raw) - new
                r['psnr'].append(score)
        sq = results[0][3]
        source_q[(sq // 5 * 5) if sq is not None else 'unknown'] += 1
        if progress and i % 50 == 0:
            print(f'... {i}/{len(picked)} sample photos', file=progress, flush=True)

    lossy = {}
    for q, r in per_q.items():
        pct = 100 * r['saved_bytes'] / r['original_bytes'] if r['original_bytes'] else 0.0
        scores = r.pop('psnr')
        lossy[str(q)] = dict(r, saved_percent=round(pct, 1),
                             estimated_all_jpeg_saved_gb=round(jpeg_bytes * pct / 100 / 1e9, 2),
                             psnr_median=statistics.median(scores) if scores else None,
                             psnr_lowest=min(scores) if scores else None)
    return dict(
        status='ok', read_only=True, roots=[str(r) for r in roots],
        files_by_ext={k: dict(files=v[0], gb=round(v[1] / 1e9, 2))
                      for k, v in sorted(by_ext.items(), key=lambda kv: -kv[1][1])},
        total_gb=round(sum(v[1] for v in by_ext.values()) / 1e9, 2),
        jpeg_files=len(jpegs), jpeg_gb=round(jpeg_bytes / 1e9, 2),
        duplicates=dict(dup, gb_freed=round(dup['bytes_freed'] / 1e9, 2)) if duplicates else None,
        same_file_seen_again=aliased, sample_photos=len(picked), sample_too_large_skipped=too_large,
        source_quality_estimate=dict(sorted(source_q.items(), key=str)),
        lossy=lossy, error_counts=dict(reasons), errors=errors,
        elapsed_seconds=round(time.monotonic() - started, 1))


def summary(r):
    lines = [f"Read-only. {r['total_gb']} GB in total, of which JPEG {r['jpeg_gb']} GB ({r['jpeg_files']} photos)."]
    d = r['duplicates']
    if d is not None:
        lines.append(f"Exact duplicates: {d['extra_files']} extra copies, {d['gb_freed']} GB could go "
                     f"(by type: {', '.join(f'{k} {round(v/1e9, 2)} GB' for k, v in d['by_ext'].items()) or 'none'}).")
    for q, x in r['lossy'].items():
        lines.append(f"Re-save at quality {q}: {x['saved_percent']}% of sample = about "
                     f"{x['estimated_all_jpeg_saved_gb']} GB for all JPEGs; skipped {x['would_skip_low_quality']} "
                     f"already-low-quality, {x['not_smaller']} not smaller; PSNR median {x['psnr_median']} dB, "
                     f"lowest {x['psnr_lowest']} dB.")
    lines.append(f"Sample: {r['sample_photos']} photos ({r['sample_too_large_skipped']} over 50 MP not re-saved); estimated source quality: {r['source_quality_estimate']}.")
    failed = [e for e in r['errors'] if e['stage'] != 'too_large']
    if failed:
        lines.append(f"Errors: {len(failed)} ({r['error_counts']}); full text in the JSON file.")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('folder', nargs='+', help='one or more archive folders')
    parser.add_argument('--sample', type=int, default=300, help='JPEGs to re-save in memory (0 = all)')
    parser.add_argument('--quality', type=int, action='append', help='target quality, repeatable (default 92 and 85; 92 is the original V7 optimizer setting)')
    parser.add_argument('--no-duplicates', action='store_true', help='skip the duplicate check')
    parser.add_argument('--out', default='archive-measure.json', help='full JSON report (kept locally)')
    args = parser.parse_args(argv)
    # Read-only and per-photo: very large photos are measured, not refused.
    Image.MAX_IMAGE_PIXELS = None
    report = measure(args.folder, sample=args.sample, qualities=tuple(args.quality or (92, 85)),
                     duplicates=not args.no_duplicates, progress=sys.stderr)
    Path(args.out).write_text(json.dumps(report, indent=1, sort_keys=True))
    print(summary(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
