"""READ-ONLY measurement (amber#79, idea 7 of autodev#2381): what does a per-photo
"just-noticeable" JPEG quality save compared with plain quality 92?

For each sampled JPEG that AMBER has not re-saved yet, the tool binary-searches the lowest
JPEG quality (in memory, Pillow, same settings as the quality-92 re-save: EXIF/ICC kept,
chroma subsampling kept, optimized Huffman, progressive) whose result still scores at or
above a perceptual target against the decoded original. The search never goes above 92:
a photo that misses the target even at 92 simply stays at 92, like today's re-save. Then it
compares the total bytes with a plain quality-92 re-save of the same photos.

Metric (scale cited, because the result depends on it):
* ``ssim`` (default, needs only Pillow, runs in Termux): mean structural similarity
  (Wang et al. 2004, 8x8 windows, C1=(0.01*255)^2, C2=(0.03*255)^2) of the luma channel,
  over an evenly spread grid of up to --blocks windows per photo. 1.0 is identical; the
  default target 0.99 is a stated, tunable number, not a standard. The tool prints the
  score plain quality 92 reaches on the same sample so the target can be read against it.
* ``ssimulacra2`` (optional, only if ``pip install ssimulacra2`` works, needs numpy/scipy):
  SSIMULACRA 2 (libjxl scale: 30 low, 50 medium, 70 high, 90 very high / hard to tell from
  the original). Pass ``--metric ssimulacra2 --target 90``.
Butteraugli and jpegli were not used: no Termux package or pure-Python build exists to
rely on; the measurement says so rather than guess.

Photos AMBER already re-saved (a committed row in the archive or photo journal) are
skipped and counted: they are never encoded twice. Nothing is written except the report
JSON (--out); temporary files exist only for the optional ssimulacra2 metric, in a
temporary folder that is removed.

Kill criterion (the round's): under 5% extra saving over quality 92 ends the idea. "Extra"
is the bytes saved beyond the quality-92 output, as a percent of that output; the original
-bytes percent is printed too, so either reading is visible.

The printed summary has no file names. The JSON file keeps full records, errors included.
"""
import argparse
from collections import Counter
import io
import json
import math
from pathlib import Path
import random
import sys
import tempfile
import time
import traceback

from PIL import Image

try:
    from . import archive_measure as am
    from . import archive_shrink as shrink
    from . import photo_batch as pb
except ImportError:
    import archive_measure as am
    import archive_shrink as shrink
    import photo_batch as pb

REFERENCE_QUALITY = 92
LOWEST_QUALITY = 40
DEFAULT_TARGET = {'ssim': 0.99, 'ssimulacra2': 90.0}
WINDOW = 8
C1, C2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
JOURNALS = (shrink.JOURNAL, 'photo_journal.jsonl')
KILL_PERCENT = 5.0


# ---------- metric ------------------------------------------------------------

def luma_grid(im, blocks):
    """Pixel rows of 8x8 luma windows on an evenly spread grid (about `blocks` windows)."""
    luma = im.convert('L')
    w, h = luma.size
    cols, rows = w // WINDOW, h // WINDOW
    if cols < 1 or rows < 1:
        return luma, [(0, 0)]
    stride = max(1, math.ceil(math.sqrt(cols * rows / max(1, blocks))))
    return luma, [(x * WINDOW, y * WINDOW) for y in range(0, rows, stride) for x in range(0, cols, stride)]


def pixels(im):
    return list(im.get_flattened_data() if hasattr(im, 'get_flattened_data') else im.getdata())


def window_ssim(a, b):
    n = len(a)
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a) / (n - 1) if n > 1 else 0.0
    vb = sum((x - mb) ** 2 for x in b) / (n - 1) if n > 1 else 0.0
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (n - 1) if n > 1 else 0.0
    return ((2 * ma * mb + C1) * (2 * cov + C2)) / ((ma * ma + mb * mb + C1) * (va + vb + C2))


def ssim(original, candidate, blocks=1500):
    """Mean luma SSIM over a spread grid of 8x8 windows. 1.0 = identical."""
    luma_a, grid = luma_grid(original, blocks)
    luma_b = candidate.convert('L')
    total = 0.0
    for x, y in grid:
        box = (x, y, min(x + WINDOW, luma_a.width), min(y + WINDOW, luma_a.height))
        total += window_ssim(pixels(luma_a.crop(box)), pixels(luma_b.crop(box)))
    return total / len(grid)


def ssimulacra2_score(original, candidate):
    try:
        from ssimulacra2 import compute_ssimulacra2
    except ImportError as exc:
        raise SystemExit(f'--metric ssimulacra2 needs `pip install ssimulacra2` (and numpy/scipy): {exc}')
    with tempfile.TemporaryDirectory() as temp:
        a, b = Path(temp) / 'a.png', Path(temp) / 'b.png'
        original.convert('RGB').save(a)
        candidate.convert('RGB').save(b)
        return float(compute_ssimulacra2(str(a), str(b)))


def make_metric(name, blocks):
    if name == 'ssim':
        return lambda a, b: ssim(a, b, blocks)
    if name == 'ssimulacra2':
        return ssimulacra2_score
    raise SystemExit(f'unknown metric {name}')


# ---------- per-photo search --------------------------------------------------

def encode(im, quality, extras):
    out = io.BytesIO()
    im.save(out, format='JPEG', quality=quality, optimize=True, progressive=True, subsampling='keep', **extras)
    return out.getvalue()


def search(im, extras, metric, target, lowest=LOWEST_QUALITY, highest=REFERENCE_QUALITY):
    """Lowest quality in [lowest, highest] scoring >= target, by binary search.

    Returns (quality, bytes, score, cache {quality: (bytes, score)}, met). If even `highest` misses the target the
    photo stays at `highest` (met False). Quality 92 itself is always encoded and scored
    first, because the comparison needs it anyway.
    """
    cache = {}

    def run(q):
        if q not in cache:
            data = encode(im, q, extras)
            with Image.open(io.BytesIO(data)) as again:
                again.load()
                cache[q] = (len(data), metric(im, again))
        return cache[q]

    top = run(highest)
    if top[1] < target:
        return highest, top[0], top[1], cache, False
    lo, hi = lowest, highest
    while lo < hi:
        mid = (lo + hi) // 2
        if run(mid)[1] >= target:
            hi = mid
        else:
            lo = mid + 1
    size, score = run(lo)
    return lo, size, score, cache, True


def measure_photo(raw, metric, target):
    with Image.open(io.BytesIO(raw)) as im:
        if im.width * im.height > am.MAX_RESAVE_PIXELS:
            raise am.TooLarge(f'{im.width}x{im.height} over {am.MAX_RESAVE_PIXELS} pixels')
        im.load()
        source_q = am.estimate_quality(im)
        extras = {k: im.info[k] for k in ('exif', 'icc_profile') if im.info.get(k)}
        started = time.monotonic()
        trailer = am.trailer_bytes(raw)
        q, size, score, cache, met = search(im, extras, metric, target)
        seconds = time.monotonic() - started
        ref_size, ref_score = cache[REFERENCE_QUALITY]
        tries = len(cache)
    original = len(raw)

    def after(quality, new):
        # A re-save only happens above the target quality and only if smaller (as today).
        if source_q is not None and source_q <= quality:
            return original, 'skip_low_quality'
        if new + trailer >= original:
            return original, 'not_smaller'
        return new + trailer, 'resaved'

    q92_bytes, q92_why = after(REFERENCE_QUALITY, ref_size)
    jnd_bytes, jnd_why = after(q, size)
    return dict(original=original, source_quality=source_q, chosen_quality=q, target_met=met,
                score=round(score, 5), q92_score=round(ref_score, 5), q92_bytes=q92_bytes,
                q92_outcome=q92_why, jnd_bytes=jnd_bytes, jnd_outcome=jnd_why, tries=tries,
                seconds=round(seconds, 3))


# ---------- selection, report -------------------------------------------------

def already_resaved(state_dir):
    done = set()
    for name in JOURNALS:
        path = Path(state_dir) / name
        if not path.exists():
            continue
        journal = pb.Journal(path, read_only=True)
        done.update(p for p, row in journal.rows.items() if row.get('state') == 'committed')
    return done


def bootstrap_range(rows, eligible_bytes, resamples=1000, seed=79):
    """5th-95th percentile of extrapolated extra bytes, resampling the sampled photos."""
    rng = random.Random(seed)
    totals = []
    for _ in range(resamples):
        pick = [rows[rng.randrange(len(rows))] for _ in rows]
        orig = sum(r['original'] for r in pick)
        totals.append(eligible_bytes * sum(r['q92_bytes'] - r['jnd_bytes'] for r in pick) / orig)
    totals.sort()
    return totals[int(0.05 * (len(totals) - 1))], totals[int(0.95 * (len(totals) - 1))]


def select_sample(population, sample):
    """Reproducible uniform sample without replacement; zero means all."""
    if sample < 0:
        raise ValueError('sample must be nonnegative')
    if not sample or sample >= len(population):
        return population
    return random.Random(79).sample(population, sample)


def measure(roots, *, sample=500, metric='ssim', target=None, blocks=1500, state_dir=None,
            progress=None):
    started = time.monotonic()
    target = DEFAULT_TARGET[metric] if target is None else target
    score = make_metric(metric, blocks)
    state_dir = Path(state_dir or Path.home() / '.local/share/amber')
    done = already_resaved(state_dir)
    errors, jpegs, skipped_resaved, skipped_bytes = [], [], 0, 0
    for _, entry, info, error in shrink.candidate_files([Path(r).absolute() for r in roots]):
        if error is not None:
            errors.append(dict(stage='stat', path=entry.path, error=f'{type(error).__name__}: {error}'))
            continue
        if not shrink.is_jpeg_name(entry.name):
            continue
        if entry.path in done:
            skipped_resaved += 1
            skipped_bytes += info.st_size
            continue
        jpegs.append((entry.path, info.st_size))
    eligible_bytes = sum(s for _, s in jpegs)
    picked = select_sample(sorted(jpegs), sample)
    rows, reasons, too_large = [], Counter(), 0
    rejected_bytes = []  # selected but unmeasurable: counted as unchanged bytes (zero savings)
    for i, (path, size) in enumerate(picked, 1):
        try:
            rows.append(measure_photo(Path(path).read_bytes(), score, target))
        except am.TooLarge as exc:
            too_large += 1
            rejected_bytes.append(size)
            errors.append(dict(stage='too_large', path=path, error=f'TooLarge: {exc}'))
        except Exception as exc:  # one photo failing must not stop the measurement
            reasons[type(exc).__name__] += 1
            rejected_bytes.append(size)
            errors.append(dict(stage='measure', path=path, error=f'{type(exc).__name__}: {exc}',
                               trace=traceback.format_exc()))
        if progress and i % 25 == 0:
            print(f'... {i}/{len(picked)} sample photos', file=progress, flush=True)

    report = dict(status='ok', read_only=True, metric=metric, target=target, blocks=blocks,
                  reference_quality=REFERENCE_QUALITY, roots=[str(r) for r in roots],
                  eligible_jpeg_files=len(jpegs), eligible_jpeg_gb=round(eligible_bytes / 1e9, 3),
                  skipped_already_resaved=skipped_resaved,
                  skipped_already_resaved_gb=round(skipped_bytes / 1e9, 3),
                  sample_photos=len(rows), sample_too_large_skipped=too_large,
                  sample_rejected_files=len(rejected_bytes),
                  sample_rejected_bytes=sum(rejected_bytes),
                  error_counts=dict(reasons), errors=errors, rows=rows)
    if rows:
        # Byte ratios cover every selected file: a rejected one stays as it is (no saving),
        # so a full scan reports exactly the measured savings and a sample is not inflated.
        observed = rows + [dict(original=b, q92_bytes=b, jnd_bytes=b) for b in rejected_bytes]
        orig = sum(r['original'] for r in observed)
        q92 = sum(r['q92_bytes'] for r in observed)
        jnd = sum(r['jnd_bytes'] for r in observed)
        extra = q92 - jnd
        lo, hi = bootstrap_range(observed, eligible_bytes)
        qs = Counter(r['chosen_quality'] for r in rows)
        times = sorted(r['seconds'] for r in rows)
        report.update(
            sample_original_bytes=orig, sample_q92_bytes=q92, sample_jnd_bytes=jnd,
            q92_saved_percent_of_original=round(100 * (orig - q92) / orig, 2),
            jnd_saved_percent_of_original=round(100 * (orig - jnd) / orig, 2),
            extra_percent_of_original=round(100 * extra / orig, 2),
            extra_percent_of_q92_output=round(100 * extra / q92, 2) if q92 else None,
            extra_gb_estimate=round(eligible_bytes * extra / orig / 1e9, 3),
            extra_gb_range_5_95=[round(lo / 1e9, 3), round(hi / 1e9, 3)],
            q92_gb_saved_estimate=round(eligible_bytes * (orig - q92) / orig / 1e9, 3),
            chosen_quality_distribution=dict(sorted(qs.items())),
            target_not_met_at_92=sum(not r['target_met'] for r in rows),
            q92_mean_score=round(sum(r['q92_score'] for r in rows) / len(rows), 5),
            jnd_mean_score=round(sum(r['score'] for r in rows) / len(rows), 5),
            seconds_per_photo_median=times[len(times) // 2], seconds_per_photo_max=times[-1],
            kill_criterion_hit=bool(q92 and 100 * extra / q92 < KILL_PERCENT))
    report['elapsed_seconds'] = round(time.monotonic() - started, 1)
    return report


def summary(r):
    lines = [f"Read-only. {r['eligible_jpeg_files']} JPEGs not yet re-saved ({r['eligible_jpeg_gb']} GB); "
             f"{r['skipped_already_resaved']} already re-saved skipped. Metric {r['metric']}, target {r['target']}, "
             f"sample {r['sample_photos']}."]
    if not r['sample_photos']:
        lines.append('No photo could be measured; see the JSON file.')
        return '\n'.join(lines)
    lines += [
        f"Plain quality {r['reference_quality']} saves {r['q92_saved_percent_of_original']}% of the sample "
        f"(about {r['q92_gb_saved_estimate']} GB over all eligible photos); per-photo quality saves "
        f"{r['jnd_saved_percent_of_original']}%.",
        f"Extra versus quality {r['reference_quality']}: {r['extra_gb_estimate']} GB (5-95% range "
        f"{r['extra_gb_range_5_95'][0]} to {r['extra_gb_range_5_95'][1]} GB) = {r['extra_percent_of_original']}% of "
        f"original bytes = {r['extra_percent_of_q92_output']}% of the quality-92 output.",
        f"Chosen quality (count): {r['chosen_quality_distribution']}; target missed even at 92: "
        f"{r['target_not_met_at_92']}. Mean score: quality 92 {r['q92_mean_score']}, per-photo {r['jnd_mean_score']}.",
        f"Time per photo (search plus both encodes, this device): median {r['seconds_per_photo_median']} s, "
        f"max {r['seconds_per_photo_max']} s.",
        ('KILL CRITERION HIT: under 5% extra over quality 92. Post the numbers, label nothing further.'
         if r['kill_criterion_hit'] else 'Kill criterion (under 5% extra over quality 92) not hit.')]
    failed = [e for e in r['errors'] if e['stage'] != 'too_large']
    if failed:
        lines.append(f"Errors: {len(failed)} ({r['error_counts']}); full text in the JSON file.")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('folder', nargs='+', help='one or more photo folders (read-only)')
    parser.add_argument('--sample', type=int, default=500, help='JPEGs to measure (0 = all)')
    parser.add_argument('--metric', choices=('ssim', 'ssimulacra2'), default='ssim')
    parser.add_argument('--target', type=float, help='score to stay at or above (ssim 0.99, ssimulacra2 90)')
    parser.add_argument('--blocks', type=int, default=1500, help='ssim: 8x8 windows per photo')
    parser.add_argument('--state-dir', help='AMBER journal folder, read only (default ~/.local/share/amber)')
    parser.add_argument('--out', default='jnd-measure.json', help='full JSON report (kept locally)')
    args = parser.parse_args(argv)
    Image.MAX_IMAGE_PIXELS = None  # read-only and per photo: huge photos are skipped by MAX_RESAVE_PIXELS
    report = measure(args.folder, sample=args.sample, metric=args.metric, target=args.target,
                     blocks=args.blocks, state_dir=args.state_dir, progress=sys.stderr)
    with Path(args.out).open('x', encoding='utf-8') as output:
        json.dump(report, output, indent=1, sort_keys=True)
    print(summary(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
