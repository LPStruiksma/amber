"""Baseline-first disposable JPEG adapter. Never invoke legacy worker on input.

Requires the exact owner-supplied AMBER_baseline.zip, Pillow and the merged
jpeg_preview dependencies. The compare command generates its own fixtures.
"""
import argparse
import hashlib
import io
import json
import math
from pathlib import Path
import subprocess
import tempfile
import types
import zipfile

from PIL import Image

try:
    from . import jpeg_preview as codec
except ImportError:
    import jpeg_preview as codec

ARCHIVE_SHA256 = 'd08d67c555b1ea0a42943b3380babd4946259150b9395be4b476fa1daa81b264'
MEMBERS = {'v7': 'photo_storage_optimizer_v7.py',
           'service': 'photo_storage_optimizer_service.py'}


def load_baseline(archive, variant):
    """Use only the exact audited local archive; do not extract or run main."""
    with Path(archive).open('rb') as stream:
        raw = stream.read(38501)
    codec.require(hashlib.sha256(raw).hexdigest() == ARCHIVE_SHA256, 'baseline_archive_mismatch')
    codec.require(variant in MEMBERS, 'unknown_baseline_variant')
    with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
        source = bundle.read(MEMBERS[variant])
    module = types.ModuleType('_amber_baseline_preview')
    module.__file__ = MEMBERS[variant]
    limit = Image.MAX_IMAGE_PIXELS
    try:
        exec(compile(source, module.__file__, 'exec'), module.__dict__)
    finally:
        Image.MAX_IMAGE_PIXELS = limit
    return module


def preview(archive, source, output, *, variant='v7', min_mb=6.0,
            jpeg_saving=.20, ai_saving=.03, ai_folders=(), allow_app13=False):
    """Apply legacy classification and thresholds, but only lossless encoding."""
    codec.require(math.isfinite(min_mb) and min_mb >= 0 and
                  math.isfinite(jpeg_saving) and 0 <= jpeg_saving < 1 and
                  math.isfinite(ai_saving) and 0 <= ai_saving < 1, 'invalid_threshold')
    base = load_baseline(archive, variant)
    source, output = Path(source), Path(output)
    original = codec.read_source(source)
    classification = base.kind(source.absolute(), len(original),
                               [Path(p).absolute() for p in ai_folders], min_mb * 1_000_000)
    report = dict(variant=variant, original_bytes=len(original), candidate_bytes=None,
                  baseline_q92=None, required_savings_percent=None, candidate_savings_bytes=0,
                  actual_reclaimed_bytes=0, disposable_only=True)
    if not classification or classification[0] != 'jpeg':
        return dict(report, status='skipped', reason='baseline_ineligible')
    _, is_ai = classification
    required = ai_saving if is_ai else jpeg_saving
    report['required_savings_percent'] = 100 * required
    with tempfile.TemporaryDirectory(prefix='amber-baseline-preview-') as name:
        scratch = Path(name)
        snapshot, candidate = scratch/'source.jpg', scratch/'candidate.jpg'
        snapshot.write_bytes(original)
        reason = base.special_jpeg(snapshot, allow_app13=allow_app13)
        if reason:
            return dict(report, status='skipped', reason=reason)
        with Image.open(snapshot) as im:
            if im.format != 'JPEG' or getattr(im, 'n_frames', 1) != 1 or im.mode not in ('RGB', 'L'):
                return dict(report, status='skipped', reason='baseline_unsupported_image')
            if any(tag == 'APP14' for tag, _ in im.applist) and (im.mode != 'RGB' or im.info.get('adobe_transform') != 1):
                return dict(report, status='skipped', reason='baseline_unsupported_adobe')
            report['baseline_q92'] = base.has_q92(im)
        # Lossless-first: unlike the legacy worker, Q92 does not skip this attempt.
        try:
            result = codec.preview(snapshot, candidate)
        except codec.PreviewError as exc:
            return dict(report, status='skipped', reason=str(exc))
        report['candidate_bytes'] = result['candidate_bytes']
        report['candidate_savings_bytes'] = result['savings_bytes']
        report.update(coefficients=result['coefficients'], exact_pixels=True, supported_metadata_equal=True)
        if result['savings_bytes'] < len(original) * required:
            return dict(report, status='skipped', reason='savings_below_baseline_threshold')
        codec.require(codec.read_source(source) == original, 'source_changed')
        with output.open('xb') as stream:
            stream.write(candidate.read_bytes())
    return dict(report, status='candidate_created', reason='lossless')


def compare(archive, variant='v7'):
    """Actual legacy worker versus lossless-first, on generated fixtures only."""
    base = load_baseline(archive, variant)
    rows = []
    image = Image.new('RGB', (320, 241))
    image.putdata([((x*3+y)%256, (y*5+x)%256, (x+y*2)%256)
                   for y in range(241) for x in range(320)])
    exif = Image.Exif()
    exif[270] = 'AMBER synthetic baseline comparison'
    exif[274] = 1
    with tempfile.TemporaryDirectory(prefix='amber-baseline-comparison-') as name:
        root = Path(name)
        for quality, optimized, ai in ((92, False, False), (95, False, False),
                                       (92, True, False), (95, True, False),
                                       (92, False, True), (92, True, True)):
            label = ('upfoto_' if ai else '') + f'q{quality}-'+('optimized' if optimized else 'unoptimized')
            original, legacy, candidate = (root/(label+s) for s in ('-original.jpg', '-legacy.jpg', '-candidate.jpg'))
            image.save(original, quality=quality, optimize=optimized, subsampling=2,
                       exif=exif, dpi=(300, 300))
            raw = original.read_bytes()
            legacy.write_bytes(raw)
            # Exact original worker, ONLY on this locally generated throwaway copy.
            kind = base.kind(original, len(raw), [], 0)
            codec.require(kind == ('jpeg', ai), 'comparison_classification_mismatch')
            _, outcome, _, _ = base.optimize_worker((str(legacy), *kind, .20, .05, False, 45, 1))
            result = preview(archive, original, candidate, variant=variant, min_mb=0)
            with Image.open(original) as a, Image.open(legacy) as b:
                legacy_pixels_equal = a.tobytes() == b.tobytes()
            codec.require(original.read_bytes() == raw, 'comparison_source_changed')
            rows.append(dict(fixture=label, original_bytes=len(raw),
                             legacy_outcome=outcome, legacy_retained_bytes=legacy.stat().st_size,
                             legacy_exact_pixels=legacy_pixels_equal, preview=result))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', required=True, help='local exact AMBER_baseline.zip')
    parser.add_argument('--variant', choices=tuple(MEMBERS), default='v7')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('compare', help='generate disposable synthetic comparison fixtures')
    single = sub.add_parser('preview')
    single.add_argument('source')
    single.add_argument('output')
    single.add_argument('--disposable', action='store_true', required=True)
    single.add_argument('--min-mb', type=float, default=6.0)
    single.add_argument('--jpeg-saving', type=float, default=.20)
    single.add_argument('--ai-folder', action='append', default=[])
    single.add_argument('--allow-app13', action='store_true')
    args = parser.parse_args()
    try:
        result = (compare(args.baseline, args.variant) if args.command == 'compare' else
                  preview(args.baseline, args.source, args.output, variant=args.variant,
                          min_mb=args.min_mb, jpeg_saving=args.jpeg_saving,
                          ai_folders=args.ai_folder, allow_app13=args.allow_app13))
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps(dict(status='refused', reason=str(exc) if isinstance(exc, codec.PreviewError)
                              else 'io_or_codec_failure')))
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
