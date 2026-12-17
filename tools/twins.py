"""READ-ONLY twin finder (amber#74, idea 1 of autodev#2381): the same shot saved twice in
different quality, e.g. an Instagram or WhatsApp copy next to the camera original.

    python tools/twins.py <folder> [<folder> ...] [--out twins-report.json]

Nothing is changed or removed. Media files are opened for reading only; the single file
written is a NEW JSON report (exclusive create; refused when --out exists or, after
resolving symlinks and '..', lies inside a scanned folder).

How a pair is found and judged:
1. Every JPEG/PNG/WebP gets a 64-bit perceptual hash (dHash, 9x8 grey, EXIF orientation
   applied). Hashes within HASH_MAX bits of each other are candidates (found with a
   7-chunk pigeonhole index, so nothing within HASH_MAX is missed and the scan stays fast).
   Flat or near-empty hashes are ignored; they match everything. Two photos in the same
   folder are not paired unless --same-folder is given (bursts look alike).
2. Capture time (EXIF DateTimeOriginal): when both photos have one and they differ the
   pair is dropped; they are different moments.
3. The derived copy is chosen by evidence, never by name: smaller pixel size (by at
   least 5%), else a JPEG quality estimate at least 5 points lower, else a file at most
   70% of the other's size. Stripped EXIF and a later mtime are supporting evidence only.
   No primary evidence (same size, quality and bytes) means no pair: that is an exact or
   near-exact duplicate, handled by archive_shrink dupes, not here.
4. Visual check: the better copy is scaled to the twin's size (at most 128 px on the long
   side) and compared by SSIM (8x8 blocks, grey) and PSNR. SSIM below SSIM_REJECT drops the pair.
5. Confidence: high = SSIM >= 0.92, hash distance <= 4 and (equal capture times or two
   or more pieces of evidence); medium = SSIM >= 0.85; low = SSIM >= 0.75.
A file that is worse than several others is counted once, against the best keeper. When that
keeper is itself worse than a third photo, the final pair is re-verified with every gate above;
if it fails the worse copy is not counted (dropped_chain_not_verified).

Not found: crops (different aspect ratio), photos edited beyond recompression, HEIC/RAW.
Kill criterion of the idea: under 2 GB of worse copies at high+medium confidence.

The printed summary has no file names. Paths live only in the JSON report on the phone.
"""
import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import stat
import sys
import time
import traceback

from PIL import Image, ImageOps

try:
    from .photo_opportunity import entries
    from .archive_measure import estimate_quality
except ImportError:
    from photo_opportunity import entries
    from archive_measure import estimate_quality

EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp')
HASH_MAX = 6            # max differing bits out of 64 for a candidate
MIN_BITS, MAX_BITS = 8, 56   # a hash with fewer/more set bits is flat: ignored
PIXEL_GAP = 0.05
QUALITY_GAP = 5
SIZE_RATIO = 0.7
ASPECT_TOLERANCE = 0.03
SSIM_HIGH, SSIM_MEDIUM, SSIM_REJECT = 0.92, 0.85, 0.75
KILL_BELOW_BYTES = 2_000_000_000
# 7 chunks of the 64-bit hash: two hashes differing in at most 6 bits always share an
# equal chunk (pigeonhole), so indexing by chunk finds every pair within HASH_MAX.
CHUNKS = ((0, 10), (10, 10), (20, 9), (29, 9), (38, 9), (47, 9), (56, 8))
assert sum(n for _, n in CHUNKS) == 64 and len(CHUNKS) > HASH_MAX


class Photo:
    __slots__ = ('path', 'root', 'size', 'mtime', 'w', 'h', 'quality', 'taken',
                 'has_exif', 'hash')


def dhash(im):
    small = im.convert('L').resize((9, 8), Image.BOX)
    px = small.tobytes()
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    return bits


def read_photo(path, root, info):
    p = Photo()
    p.path, p.root, p.size, p.mtime = path, root, info.st_size, info.st_mtime
    with Image.open(path) as im:
        w, h = im.size
        exif = im.getexif()
        if exif.get(274, 1) in (5, 6, 7, 8):
            w, h = h, w
        taken = None
        try:
            taken = exif.get_ifd(0x8769).get(36867)
        except Exception:
            pass
        p.taken = str(taken).strip() if taken else None
        p.has_exif = bool(exif.get(271) or exif.get(272) or p.taken)
        p.quality = estimate_quality(im) if im.format == 'JPEG' else None
        p.w, p.h = w, h
        if im.format == 'JPEG':
            im.draft('L', (128, 128))
        im.load()
        p.hash = dhash(ImageOps.exif_transpose(im))
    return p


def candidates(photos, same_folder):
    index = defaultdict(list)
    for i, p in enumerate(photos):
        for k, (lo, n) in enumerate(CHUNKS):
            index[(k, (p.hash >> lo) & ((1 << n) - 1))].append(i)
    seen = set()
    for bucket in index.values():
        for a_pos, a in enumerate(bucket):
            for b in bucket[a_pos + 1:]:
                if (a, b) in seen:
                    continue
                seen.add((a, b))
                dist = bin(photos[a].hash ^ photos[b].hash).count('1')
                if dist <= HASH_MAX:
                    pa, pb = photos[a], photos[b]
                    if not same_folder and os.path.dirname(pa.path) == os.path.dirname(pb.path):
                        continue
                    yield a, b, dist


def judge(a, b):
    """Return (better, worse, evidence list) or None when neither is clearly derived."""
    pa, pb = a.w * a.h, b.w * b.h
    if pa >= pb * (1 + PIXEL_GAP):
        better, worse, why = a, b, 'smaller_pixels'
    elif pb >= pa * (1 + PIXEL_GAP):
        better, worse, why = b, a, 'smaller_pixels'
    elif a.quality is not None and b.quality is not None and abs(a.quality - b.quality) >= QUALITY_GAP:
        better, worse = (a, b) if a.quality > b.quality else (b, a)
        why = 'lower_jpeg_quality'
    elif min(a.size, b.size) <= SIZE_RATIO * max(a.size, b.size):
        better, worse = (a, b) if a.size > b.size else (b, a)
        why = 'smaller_file'
    else:
        return None
    evidence = [why]
    if better.has_exif and not worse.has_exif:
        evidence.append('exif_stripped')
    if worse.mtime > better.mtime:
        evidence.append('later_mtime')
    return better, worse, evidence


def rank(p):
    return (p.w * p.h, p.quality or 0, p.size)


def pixels_of(path, box):
    with Image.open(path) as im:
        if im.format == 'JPEG':
            im.draft('L', (box[0] * 2, box[1] * 2))
        im.load()
        grey = ImageOps.exif_transpose(im).convert('L').resize(box, Image.BOX)
    return grey.tobytes(), box


def compare(path_a, path_b, worse_size):
    """(ssim, psnr) of the two photos scaled to the twin's size (long side at most 128)."""
    w, h = worse_size
    scale = min(1.0, 128 / max(w, h))
    box = (max(16, round(w * scale) // 8 * 8), max(16, round(h * scale) // 8 * 8))
    da, _ = pixels_of(path_a, box)
    db, _ = pixels_of(path_b, box)
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    total, blocks, sq_err = 0.0, 0, 0
    for i in range(len(da)):
        sq_err += (da[i] - db[i]) ** 2
    for by in range(0, box[1] - 7, 8):
        for bx in range(0, box[0] - 7, 8):
            xs, ys = [], []
            for row in range(by, by + 8):
                o = row * box[0] + bx
                xs += da[o:o + 8]
                ys += db[o:o + 8]
            mx, my = sum(xs) / 64, sum(ys) / 64
            vx = sum((x - mx) ** 2 for x in xs) / 63
            vy = sum((y - my) ** 2 for y in ys) / 63
            cv = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / 63
            total += ((2 * mx * my + c1) * (2 * cv + c2)) / ((mx * mx + my * my + c1) * (vx + vy + c2))
            blocks += 1
    mse = sq_err / len(da)
    psnr = 99.0 if mse == 0 else round(10 * math.log10(255 ** 2 / mse), 2)
    return round(total / max(1, blocks), 4), psnr


def confidence(ssim, dist, same_time, evidence):
    if ssim >= SSIM_HIGH and dist <= 4 and (same_time or len(evidence) >= 2):
        return 'high'
    if ssim >= SSIM_MEDIUM:
        return 'medium'
    if ssim >= SSIM_REJECT:
        return 'low'
    return None


def measure(roots, *, same_folder=False, progress=None):
    started = time.monotonic()
    errors, photos, seen = [], [], set()
    aliased = skipped_flat = 0
    for root in roots:
        for entry in entries(Path(root)):
            try:
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or os.path.splitext(entry.name)[1].lower() not in EXTENSIONS:
                    continue
                key = (info.st_dev, info.st_ino)
                if key in seen:
                    aliased += 1
                    continue
                seen.add(key)
                p = read_photo(entry.path, str(root), info)
            except Exception as exc:  # one unreadable photo must not stop the measurement
                errors.append(dict(stage='read', path=entry.path, error=f'{type(exc).__name__}: {exc}',
                                   trace=traceback.format_exc()))
                continue
            if not MIN_BITS <= bin(p.hash).count('1') <= MAX_BITS:
                skipped_flat += 1
                continue
            photos.append(p)
            if progress and len(photos) % 2000 == 0:
                print(f'... hashed {len(photos)} photos', file=progress, flush=True)

    counts = Counter()

    def evaluate(pa, pb, dist):
        """Every gate on one pair, using only that pair's own evidence. Returns a record or None."""
        if pa.taken and pb.taken and pa.taken != pb.taken:
            counts['rejected_capture_time_differs'] += 1
            return None
        if abs(pa.w / pa.h - pb.w / pb.h) > ASPECT_TOLERANCE * (pa.w / pa.h):
            counts['rejected_aspect_differs'] += 1
            return None
        verdict = judge(pa, pb)
        if verdict is None:
            counts['no_quality_difference'] += 1
            return None
        better, worse, evidence = verdict
        try:
            ssim, psnr = compare(better.path, worse.path, (worse.w, worse.h))
        except Exception as exc:
            errors.append(dict(stage='compare', path=worse.path, error=f'{type(exc).__name__}: {exc}',
                               trace=traceback.format_exc()))
            return None
        level = confidence(ssim, dist, bool(pa.taken and pa.taken == pb.taken), evidence)
        if level is None:
            counts['rejected_not_visually_same'] += 1
            return None
        return dict(better=better, worse=worse, keeper=better, evidence=evidence, ssim=ssim, psnr=psnr,
                    hash_distance=dist, confidence=level)

    best = {}  # id(worse photo) -> directly verified record with the highest-ranked keeper
    for n, (a, b, dist) in enumerate(candidates(photos, same_folder), 1):
        counts['candidates'] += 1
        record = evaluate(photos[a], photos[b], dist)
        if record is not None:
            old = best.get(id(record['worse']))
            if old is None or rank(record['better']) > rank(old['better']):
                best[id(record['worse'])] = record
        if progress and n % 500 == 0:
            print(f'... judged {n} candidate pairs', file=progress, flush=True)

    # Similarity is not transitive. A keeper that is itself worse than another photo is
    # replaced by that photo only after the final pair passes every gate on its own; a
    # worse copy whose final keeper does not verify is not counted (it would be removable
    # only if its direct keeper stays, and that keeper is itself marked for removal).
    for key, rec in list(best.items()):
        w, top = rec['worse'], rec['better']
        while id(top) in best and rank(best[id(top)]['better']) > rank(top):
            top = best[id(top)]['better']
        if top is not rec['better']:
            dist = bin(w.hash ^ top.hash).count('1')
            direct = None
            if dist <= HASH_MAX and (same_folder or os.path.dirname(w.path) != os.path.dirname(top.path)):
                direct = evaluate(w, top, dist)
            if direct is None or direct['worse'] is not w:
                counts['dropped_chain_not_verified'] += 1
                del best[key]
                continue
            best[key] = direct
    buckets = {k: dict(photos=0, bytes=0) for k in ('high', 'medium', 'low')}
    per_root = defaultdict(lambda: dict(photos=0, bytes=0))
    pairs = []
    for rec in best.values():
        w = rec['worse']
        buckets[rec['confidence']]['photos'] += 1
        buckets[rec['confidence']]['bytes'] += w.size
        if rec['confidence'] != 'low':
            per_root[w.root]['photos'] += 1
            per_root[w.root]['bytes'] += w.size
        pairs.append(dict(confidence=rec['confidence'], worse=w.path, worse_bytes=w.size,
                          worse_pixels=[w.w, w.h], worse_jpeg_quality=w.quality,
                          keeper=rec['keeper'].path, keeper_bytes=rec['keeper'].size,
                          keeper_pixels=[rec['keeper'].w, rec['keeper'].h],
                          keeper_jpeg_quality=rec['keeper'].quality,
                          evidence=rec['evidence'], ssim=rec['ssim'], psnr=rec['psnr'],
                          hash_distance=rec['hash_distance']))
    pairs.sort(key=lambda r: ({'high': 0, 'medium': 1, 'low': 2}[r['confidence']], -r['worse_bytes']))
    trusted = buckets['high']['bytes'] + buckets['medium']['bytes']
    for v in buckets.values():
        v['gb'] = round(v['bytes'] / 1e9, 3)
    return dict(
        status='ok', read_only=True, roots=[str(r) for r in roots],
        photos_hashed=len(photos), skipped_flat_or_empty_hash=skipped_flat, same_file_seen_again=aliased,
        pair_counts=dict(counts), worse_copies=buckets,
        trusted_gb=round(trusted / 1e9, 3),
        per_folder={k: dict(v, gb=round(v['bytes'] / 1e9, 3)) for k, v in per_root.items()},
        kill_criterion=dict(below_gb=KILL_BELOW_BYTES / 1e9, met=trusted < KILL_BELOW_BYTES),
        pairs=pairs, errors=errors, elapsed_seconds=round(time.monotonic() - started, 1))


def summary(r):
    b = r['worse_copies']
    lines = [f"Read-only. {r['photos_hashed']} photos compared across {len(r['roots'])} folder(s); "
             f"{r['pair_counts'].get('candidates', 0)} look-alike candidates checked."]
    for level in ('high', 'medium', 'low'):
        lines.append(f"Lower-quality twins, {level} confidence: {b[level]['photos']} photos, {b[level]['gb']} GB.")
    lines.append(f"High + medium: {r['trusted_gb']} GB could go after your review.")
    for i, (root, v) in enumerate(sorted(r['per_folder'].items(), key=lambda kv: -kv[1]['bytes']), 1):
        lines.append(f"Folder {i} (high+medium): {v['photos']} photos, {v['gb']} GB.")
    if r['kill_criterion']['met']:
        lines.append(f"Kill criterion met: under {r['kill_criterion']['below_gb']:g} GB of trusted twins. "
                     "Close the unit as Killed with these numbers.")
    counts = {k: v for k, v in r['pair_counts'].items() if k != 'candidates'}
    if counts:
        lines.append(f'Dropped candidates: {counts}.')
    if r['errors']:
        lines.append(f"Errors: {len(r['errors'])}; full text in the JSON file.")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('folder', nargs='+', help='photo folders to compare against each other')
    parser.add_argument('--same-folder', action='store_true', help='also pair photos in the same folder')
    parser.add_argument('--out', default='twins-report.json', help='NEW file for the full JSON report incl. review list (must not exist)')
    args = parser.parse_args(argv)
    # Resolve symlinks and '..' so an alias of a scanned folder cannot hide the report path.
    out = Path(args.out).resolve()
    for root in args.folder:
        if Path(root).resolve() in (out, *out.parents):
            print(f'Refusing: --out {out} is inside scanned folder {root}', file=sys.stderr)
            return 2
    if os.path.lexists(args.out):
        print(f'Refusing: --out {out} already exists; the report is only written to a new file', file=sys.stderr)
        return 2
    Image.MAX_IMAGE_PIXELS = None
    report = measure(args.folder, same_folder=args.same_folder, progress=sys.stderr)
    try:
        with open(out, 'x') as stream:  # exclusive create: never truncates or follows onto an existing file
            json.dump(report, stream, indent=1, sort_keys=True)
    except FileExistsError:
        print(f'Refusing: --out {out} appeared during the scan; not overwriting', file=sys.stderr)
        return 2
    print(summary(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
