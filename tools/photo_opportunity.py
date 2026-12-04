"""Bounded read-only opportunity preview using the exact local V7 baseline.
No database access, visible exports, original replacements or lossy encoding.
Set TMPDIR before invoking to select a private scratch volume.
"""
import argparse
from collections import Counter
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time

try:
    from . import baseline_jpeg_preview as adapter
except ImportError:
    import baseline_jpeg_preview as adapter

MIB = 1024 * 1024


def entries(root):
    """Stream entries, preserving V7 directory exclusions without unbounded os.walk lists."""
    with ExitStack() as stack:
        pending = [(root, stack.enter_context(os.scandir(root)))]
        while pending:
            parent, iterator = pending[-1]
            entry = next(iterator, None)
            if entry is None:
                iterator.close()
                pending.pop()
                continue
            yield entry
            if entry.is_dir(follow_symlinks=False) and not (
                    entry.name.casefold() in ('.thumbnails', '.trash', '.trashed', 'cache') or
                    parent.name == 'Android' and entry.name in ('data', 'obb')):
                path = Path(entry.path)
                pending.append((path, stack.enter_context(os.scandir(path))))


def scan(archive, root, *, variant='v7', max_entries=100, max_files=50,
         max_candidates=20, max_bytes=256*MIB, max_seconds=120,
         min_free_bytes=64*MIB, min_mb=6.0, ai_folders=(), scratch=None):
    """Return measured aggregates. Deadline is checked between entries/candidates."""
    for value in (max_entries, max_files, max_candidates, max_bytes, max_seconds):
        adapter.codec.require(type(value) is int and value > 0, 'invalid_limit')
    adapter.codec.require(type(min_free_bytes) is int and min_free_bytes >= 0 and
                          math.isfinite(min_mb) and min_mb >= 0, 'invalid_limit')
    root = Path(root).absolute()
    adapter.codec.require(root.is_dir() and not root.is_symlink() and root != Path('/'), 'invalid_root')
    # Scratch uses the same temp volume as the existing adapter and codec.
    temp_root = Path(tempfile.gettempdir()).resolve()
    if scratch is not None:
        adapter.codec.require(Path(scratch).resolve() == temp_root, 'set_TMPDIR_before_start')
    adapter.codec.require(not temp_root.is_relative_to(root.resolve()), 'scratch_inside_scan_root')
    base = adapter.load_baseline(archive, variant)
    adapter.codec.require(shutil.which('cc') is not None, 'missing_compiler')
    ai_dirs = [Path(p).absolute() for p in ai_folders]
    counts, formats, eligible, reasons = Counter(), Counter(), Counter(), Counter()
    before_bytes = existing_bytes = trial_bytes = 0
    existing_count = trial_count = 0
    seen_files = set()
    started = time.monotonic()
    stop = 'complete'
    with tempfile.TemporaryDirectory(prefix='amber-opportunity-', dir=temp_root) as work:
        with ExitStack() as closing:
            stream = entries(root)
            closing.callback(stream.close)
            try:
                while True:
                    if counts['entries'] >= max_entries:
                        stop = 'entry_limit'; break
                    if counts['files'] >= max_files:
                        stop = 'file_limit'; break
                    if counts['attempted_jpeg'] >= max_candidates:
                        stop = 'candidate_limit'; break
                    if time.monotonic() - started >= max_seconds:
                        stop = 'time_limit'; break
                    if shutil.disk_usage(temp_root).free < min_free_bytes:
                        stop = 'low_space'; break
                    entry = next(stream, None)
                    if entry is None:
                        break
                    counts['entries'] += 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        counts['files'] += 1
                        path = Path(entry.path)
                        ext = path.suffix.casefold()
                        fmt = ('jpeg' if ext in base.JPEG_EXT else 'png' if ext in base.PNG_EXT else
                               'gif' if ext in base.GIF_EXT else 'video' if ext in ('.mp4', '.m4v') else 'other')
                        formats[fmt] += 1
                        kind = base.kind(path, info.st_size, ai_dirs, min_mb*1_000_000)
                        if not kind:
                            reasons['baseline_ineligible'] += 1
                            continue
                        eligible[kind[0]] += 1
                        if kind[0] != 'jpeg':
                            reasons['existing_format_not_evaluated'] += 1
                            continue
                        identity = (info.st_dev, info.st_ino)
                        if info.st_ino <= 0 or info.st_nlink != 1 or identity in seen_files:
                            reasons['ambiguous_file_identity'] += 1
                            continue
                        seen_files.add(identity)
                        if info.st_size > adapter.codec.MAX_BYTES:
                            reasons['input_size_cap'] += 1
                            continue
                        if before_bytes + info.st_size > max_bytes:
                            stop = 'byte_limit'; break
                        if shutil.disk_usage(temp_root).free < min_free_bytes + 5*info.st_size:
                            stop = 'low_space'; break
                        before_bytes += info.st_size
                        counts['attempted_jpeg'] += 1
                        output = Path(work)/'candidate.jpg'
                        try:
                            # Candidate may be validated even below the baseline savings floor.
                            result = adapter.preview(archive, path, output, variant=variant,
                                                     min_mb=min_mb, ai_folders=ai_dirs)
                            after = path.stat(follow_symlinks=False)
                            if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
                                    info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns):
                                reasons['source_changed'] += 1
                                continue
                            reasons[result['reason']] += 1
                            if result.get('baseline_q92') is True:
                                counts['q92_examined'] += 1
                            if result.get('exact_pixels') and result.get('supported_metadata_equal'):
                                saved = result['candidate_savings_bytes']
                                size = result['original_bytes']
                                if result['status'] == 'candidate_created':
                                    existing_count += 1
                                    existing_bytes += saved
                                # AI keeps its existing 3% threshold; ordinary trial is 5%.
                                if saved*100 >= size*(3 if kind[1] else 5):
                                    trial_count += 1
                                    trial_bytes += saved
                        finally:
                            # Only this private, newly owned output name is ever removed.
                            if output.exists():
                                output.unlink()
                    except (OSError, ValueError, subprocess.SubprocessError):
                        reasons['io_or_codec_failure'] += 1
            except OSError:
                reasons['directory_read_failure'] += 1
                stop = 'directory_read_failure'
    return dict(stop_reason=stop, entries_examined=counts['entries'], files_examined=counts['files'],
                jpeg_attempted=counts['attempted_jpeg'], jpeg_input_bytes=before_bytes,
                q92_examined=counts['q92_examined'],
                formats_seen=dict(formats), baseline_eligible=dict(eligible), reasons=dict(reasons),
                existing_threshold=dict(ordinary_percent=20, ai_percent=3, count=existing_count,
                                        potential_bytes=existing_bytes),
                trial_threshold=dict(ordinary_percent=5, ai_percent=3, count=trial_count,
                                     potential_bytes=trial_bytes),
                elapsed_seconds=round(time.monotonic()-started, 3), actual_reclaimed_bytes=0,
                history_used=False, originals_modified=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', required=True)
    parser.add_argument('folder')
    parser.add_argument('--variant', choices=('v7', 'service'), default='v7')
    parser.add_argument('--max-entries', type=int, default=100)
    parser.add_argument('--max-files', type=int, default=50)
    parser.add_argument('--max-candidates', type=int, default=20)
    parser.add_argument('--max-bytes', type=int, default=256*MIB)
    parser.add_argument('--max-seconds', type=int, default=120)
    parser.add_argument('--min-free-bytes', type=int, default=64*MIB)
    parser.add_argument('--min-mb', type=float, default=6.0)
    parser.add_argument('--ai-folder', action='append', default=[])
    args = parser.parse_args()
    try:
        report = scan(args.baseline, args.folder, variant=args.variant, max_entries=args.max_entries,
                      max_files=args.max_files, max_candidates=args.max_candidates, max_bytes=args.max_bytes,
                      max_seconds=args.max_seconds, min_free_bytes=args.min_free_bytes, min_mb=args.min_mb,
                      ai_folders=args.ai_folder)
    except (OSError, ValueError, subprocess.SubprocessError):
        print(json.dumps({'status': 'refused', 'reason': 'invalid_input_or_dependency'}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
