"""Verified HEVC re-encode preview for phone videos (R2). Writes nothing to originals.

For each eligible H.264 MP4 the original optimizer would compress, encode a candidate
with the same libx265 command, prove it is good, measure the bytes it would save, then
delete it. Eligibility, the encode command and the 20 MB / 25% thresholds follow the
original video_storage_optimizer.py; the verification is stricter (bit-exact audio,
one-frame duration, colour tags, rotation, full decode).

Candidates go in a hidden temporary folder on the same volume as the scanned folder
(the place a later replacement step needs them), removed when the run ends.
Requires ffmpeg/ffprobe with libx265 (Termux: pkg install ffmpeg).
"""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

MIB = 1024 * 1024
VIDEO_EXT = {'.mp4', '.mov', '.m4v', '.3gp', '.mkv'}
SUPPORTED_EXT = {'.mp4', '.m4v'}
SKIP_DIRS = {'.thumbnails', '.trash', '.trashed', 'cache'}
SCRATCH_PREFIX = '.amber-video-preview-'
HDR_TRANSFER = {'smpte2084', 'arib-std-b67'}
COLOUR_TAGS = ('color_range', 'color_space', 'color_transfer', 'color_primaries')
UNSET = {None, '', 'unknown', 'unspecified', 'reserved'}


class Refused(Exception):
    """A video or run the preview will not process; the message is the raw reason."""


def run(cmd, timeout):
    """Run a command; return (ok, diagnostic, stdout).

    On failure the diagnostic carries the exact exit status (negative = killed by that
    signal) and the full stderr; on timeout it keeps whatever stderr/stdout was captured.
    """
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        text = lambda b: (b.decode(errors='replace') if isinstance(b, bytes) else b or '').strip()
        return False, (f'timeout after {timeout}s; stderr: {text(exc.stderr)!r}; '
                       f'stdout: {text(exc.stdout)!r}'), text(exc.stdout)
    err = (r.stderr or '').strip()
    if r.returncode:
        return False, f'exit {r.returncode}; stderr: {err!r}', r.stdout
    return True, err, r.stdout


def ffprobe(path):
    ok, err, out = run(['ffprobe', '-v', 'error', '-show_format', '-show_streams',
                        '-of', 'json', str(path)], 120)
    if not ok:
        raise Refused('ffprobe-failed: ' + err)
    return json.loads(out)


def rotation(stream):
    """Rotation in degrees from the rotate tag or display matrix side data (0 if none)."""
    tag = stream.get('tags', {}).get('rotate')
    if tag not in (None, '', '0'):
        return int(float(tag)) % 360
    for side in stream.get('side_data_list') or []:
        if 'rotation' in side:
            return int(float(side['rotation'])) % 360
    return 0


def display_matrix(stream):
    """The raw Display Matrix side data text (None if the stream has none)."""
    for side in stream.get('side_data_list') or []:
        if side.get('side_data_type') == 'Display Matrix':
            return side.get('displaymatrix') or repr(side)
    return None


def fps(stream):
    num, _, den = (stream.get('avg_frame_rate') or '0/1').partition('/')
    try:
        return float(num) / float(den) if float(den or 0) else 0.0
    except ValueError:
        return 0.0


def eligibility(path, size, min_bytes, probe=ffprobe):
    """Baseline eligibility (video_storage_optimizer_service.info) with specific reasons.

    Returns (details, 'eligible') or (None, reason). Reasons keep the baseline names and
    append the raw value that triggered them, e.g. 'unusual-pixel-format:yuv420p10le'.
    """
    if size < min_bytes:
        return None, 'small'
    if path.suffix.lower() not in SUPPORTED_EXT:
        return None, 'container-not-supported:' + path.suffix.lower()
    data = probe(path)
    streams = data.get('streams', [])
    v = [s for s in streams if s.get('codec_type') == 'video']
    a = [s for s in streams if s.get('codec_type') == 'audio']
    if len(v) != 1 or len(a) > 1 or len(streams) != len(v) + len(a):
        kinds = ','.join(sorted(str(s.get('codec_type')) + ':' + str(s.get('codec_name'))
                                for s in streams))
        return None, 'complex-streams:' + kinds
    v = v[0]
    if v.get('codec_name') != 'h264':
        return None, 'not-h264:' + str(v.get('codec_name'))
    side = [str(s.get('side_data_type')) for s in v.get('side_data_list') or []]
    if any('DOVI' in s or 'Dolby' in s for s in side):
        return None, 'dolby-vision'
    if v.get('pix_fmt') not in ('yuv420p', 'yuvj420p'):
        return None, 'unusual-pixel-format:' + str(v.get('pix_fmt'))
    if v.get('color_transfer') in HDR_TRANSFER or v.get('color_primaries') == 'bt2020':
        return None, f"hdr:{v.get('color_transfer')}/{v.get('color_primaries')}"
    if v.get('sample_aspect_ratio') not in (None, '1:1', '0:1'):
        return None, 'non-square-pixels:' + str(v.get('sample_aspect_ratio'))
    if v.get('field_order') not in (None, 'unknown', 'progressive'):
        return None, 'interlaced:' + str(v.get('field_order'))
    # Portrait phone videos are stored as landscape pixels plus a Display Matrix (#53):
    # they are encoded without auto-rotation and the matrix must come through exactly.
    if [s for s in side if s != 'Display Matrix'] or side.count('Display Matrix') > 1:
        return None, 'video-side-data:' + ','.join(side)
    if v.get('tags', {}).get('rotate'):
        return None, 'rotation-metadata:' + str(v['tags']['rotate'])
    if a and a[0].get('codec_name') not in ('aac', 'mp3'):
        return None, 'audio-not-mp4-compatible:' + str(a[0].get('codec_name'))
    duration = float(data.get('format', {}).get('duration') or 0)
    if not 5 <= duration <= 7200:
        return None, (f'duration-outside-range:{duration}' if data.get('format', {}).get('duration')
                      else f"duration-outside-range:{duration} (format.duration={data.get('format', {}).get('duration')!r})")
    if v.get('width', 0) < 320 or v.get('height', 0) < 240:
        return None, f"tiny-resolution:{v.get('width')}x{v.get('height')}"
    rate = fps(v)
    if rate < 10 or rate > 60.1:
        return None, f"unusual-framerate:{rate:.3f} (avg_frame_rate={v.get('avg_frame_rate')!r})"
    return dict(duration=duration, size=size, fps=rate, audio=bool(a), video=v,
                rotation=rotation(v) if display_matrix(v) is not None else None,
                audio_stream=a[0] if a else None), 'eligible'


def command(src, dest, seconds=None, start=None, keep_rotation=False):
    """The original optimizer's encode command, unchanged unless keep_rotation.

    keep_rotation adds the input option -noautorotate, so a rotated (portrait) video keeps
    its stored pixels and ffmpeg copies its display matrix instead of rotating the frames.
    """
    c = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y']
    if start is not None:
        c += ['-ss', str(round(start, 3))]
    if keep_rotation:
        c += ['-noautorotate']
    c += ['-i', str(src), '-map', '0:v:0', '-map', '0:a:0?', '-map_metadata', '0',
          '-map_chapters', '0', '-c:v', 'libx265', '-preset', 'medium', '-crf', '20',
          '-pix_fmt', 'yuv420p', '-tag:v', 'hvc1', '-c:a', 'copy', '-movflags', '+faststart']
    if seconds is not None:
        c += ['-t', str(seconds)]
    c += ['-f', 'mp4', str(dest)]
    return c


def audio_hash(path, timeout):
    ok, err, out = run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(path), '-map', '0:a:0',
                        '-c', 'copy', '-f', 'hash', '-hash', 'sha256', '-'], timeout)
    if not ok:
        raise Refused('audio-hash-failed: ' + err)
    return out.strip()


def stream_duration(data, stream):
    for value in (stream.get('duration'), data.get('format', {}).get('duration')):
        try:
            if value not in (None, 'N/A'):
                return float(value)
        except ValueError:
            pass
    return 0.0


def verify(src, cand, details, timeout, probe=ffprobe):
    """Prove the candidate is a faithful re-encode. Returns 'ok' or the raw failure reason."""
    data = probe(cand)
    streams = data.get('streams', [])
    vs = [s for s in streams if s.get('codec_type') == 'video']
    au = [s for s in streams if s.get('codec_type') == 'audio']
    kinds = sorted(s.get('codec_type') for s in streams)
    want = sorted(['video'] + (['audio'] if details['audio'] else []))
    if kinds != want:
        return f"stream-kinds-changed:{','.join(want)}->{','.join(map(str, kinds))}"
    v, src_v = vs[0], details['video']
    if v.get('codec_name') != 'hevc':
        return 'bad-output-video:' + str(v.get('codec_name'))
    if v.get('pix_fmt') != 'yuv420p':
        return 'pixel-format-changed:' + str(v.get('pix_fmt'))
    if (v.get('width'), v.get('height')) != (src_v.get('width'), src_v.get('height')):
        return (f"resolution-changed:{src_v.get('width')}x{src_v.get('height')}->"
                f"{v.get('width')}x{v.get('height')}")
    if rotation(v) != rotation(src_v):
        return f'rotation-changed:{rotation(src_v)}->{rotation(v)}'
    if display_matrix(v) != display_matrix(src_v):
        return f'display-matrix-changed:{display_matrix(src_v)!r}->{display_matrix(v)!r}'
    for tag in COLOUR_TAGS:
        before, after = src_v.get(tag), v.get(tag)
        if before not in UNSET and after != before:
            return f'colour-tag-changed:{tag}:{before}->{after}'
        if before in UNSET and tag != 'color_range' and after not in UNSET:
            return f'colour-tag-changed:{tag}:{before}->{after}'
    # Unset range on 8-bit yuv420p means limited ("tv"); libx265 writes that explicitly.
    if src_v.get('color_range') in UNSET and v.get('color_range') not in UNSET | {'tv'}:
        return f"colour-tag-changed:color_range:{src_v.get('color_range')}->{v.get('color_range')}"
    frame = 1.0 / details['fps']
    before = stream_duration({'format': {'duration': details['duration']}}, src_v)
    after = stream_duration(data, v)
    if abs(after - before) > frame + 1e-6:
        return (f'duration-changed:{before:.6f}->{after:.6f} (raw source stream/format '
                f"{src_v.get('duration')!r}/{details['duration']!r}, candidate "
                f"{v.get('duration')!r}/{data.get('format', {}).get('duration')!r})")
    if details['audio']:
        a = au[0]
        if a.get('codec_name') != details['audio_stream'].get('codec_name'):
            return f"audio-codec-changed:{details['audio_stream'].get('codec_name')}->{a.get('codec_name')}"
        h_src, h_cand = audio_hash(src, timeout), audio_hash(cand, timeout)
        if h_src != h_cand:
            return f'audio-not-bit-exact:{h_src}->{h_cand}'
    ok, err, _ = run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(cand),
                      '-map', '0', '-f', 'null', '-'], timeout)
    if not ok or err:
        return 'decode-failed:' + (err or 'nonzero exit')
    return 'ok'


def videos(root, skip, errors):
    """Walk the folder like the original optimizer, skipping caches, Android data and scratch.

    Folders that cannot be read are appended to errors (the exact OSError) instead of
    being skipped silently, which is os.walk's default.
    """
    for base, dirs, files in os.walk(root, onerror=errors.append):
        dirs[:] = sorted(d for d in dirs if d.casefold() not in SKIP_DIRS and
                         not d.startswith(SCRATCH_PREFIX) and Path(base, d) != skip and
                         not (Path(base).name == 'Android' and d in ('data', 'obb', 'media')))
        for name in sorted(files):
            path = Path(base) / name
            if path.suffix.lower() in VIDEO_EXT:
                yield path


def identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def scan(root, *, max_videos=3, max_bytes=1024 * MIB, max_seconds=1800, min_mb=20.0,
         min_saving=0.25, min_free_bytes=256 * MIB, sample_seconds=5, sample=True,
         scratch=None, show_paths=False, encode_timeout=3600):
    """Encode, verify, measure and delete candidates for up to max_videos eligible videos."""
    if not all(type(x) is int and x > 0 for x in (max_videos, max_bytes, max_seconds, encode_timeout)):
        raise Refused(f'invalid_limit: max_videos={max_videos!r} max_bytes={max_bytes!r} '
                      f'max_seconds={max_seconds!r} encode_timeout={encode_timeout!r} (positive ints)')
    for tool in ('ffmpeg', 'ffprobe'):
        if shutil.which(tool) is None:
            raise Refused('missing_dependency:' + tool + ' (Termux: pkg install ffmpeg)')
    root = Path(root).absolute()
    if not root.is_dir() or root.is_symlink() or root == Path('/'):
        raise Refused(f'invalid_root: {root} (is_dir={root.is_dir()}, is_symlink={root.is_symlink()})')
    parent = Path(scratch).absolute() if scratch else root
    started = time.monotonic()
    counts, formats, reasons = Counter(), Counter(), Counter()
    rows = []
    totals = dict(input_bytes=0, candidate_bytes=0, verified_saved_bytes=0,
                  baseline_saved_bytes=0, baseline_count=0)
    stop = 'complete'
    work = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=parent))
    same_volume = os.stat(work).st_dev == os.stat(root).st_dev
    attempted_bytes = 0
    walk_errors = []
    try:
        for path in videos(root, work, walk_errors):
            if counts['attempted'] >= max_videos:
                stop = 'video_limit'
                break
            if time.monotonic() - started >= max_seconds:
                stop = 'time_limit'
                break
            counts['files'] += 1
            row = None
            formats[path.suffix.lower()] += 1
            try:
                info = path.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    reasons['not-regular-file'] += 1
                    continue
                if info.st_nlink != 1:
                    reasons[f'hard-linked:{info.st_nlink}'] += 1
                    continue
                details, why = eligibility(path, info.st_size, int(min_mb * 1e6))
                if not details:
                    reasons[why] += 1
                    continue
                counts['eligible'] += 1
                if attempted_bytes + info.st_size > max_bytes:
                    stop = 'byte_limit'
                    break
                free = shutil.disk_usage(work).free
                need = max(info.st_size * 2, min_free_bytes)
                if free < need:
                    stop = f'low_space:free={free},need={need}'
                    break
                counts['attempted'] += 1
                attempted_bytes += info.st_size
                remaining = max(60, int(max_seconds - (time.monotonic() - started)))
                timeout = min(encode_timeout, remaining)
                row = dict(index=counts['attempted'], input_bytes=info.st_size,
                           duration_s=round(details['duration'], 3),
                           resolution=f"{details['video'].get('width')}x{details['video'].get('height')}",
                           rotation=details['rotation'] or 0)
                if show_paths:
                    row['path'] = str(path)
                rows.append(row)
                result = measure(path, work, details, info, timeout, min_saving,
                                 sample_seconds if sample else None)
                row.update(result)
                reasons[result['reason']] += 1
                if result['reason'] in ('verified', 'verified-below-threshold'):
                    totals['input_bytes'] += info.st_size
                    totals['candidate_bytes'] += result['candidate_bytes']
                    totals['verified_saved_bytes'] += max(0, result['saved_bytes'])
                    if result['reason'] == 'verified':
                        totals['baseline_count'] += 1
                        totals['baseline_saved_bytes'] += result['saved_bytes']
            except (Refused, OSError, ValueError, subprocess.SubprocessError) as exc:
                why = str(exc) if isinstance(exc, Refused) else \
                    f'io-or-codec-failure:{type(exc).__name__}:{exc}'
                reasons[why] += 1
                if row is not None and 'reason' not in row:
                    row['reason'] = why
    finally:
        for exc in walk_errors:
            reasons[f'folder-read-failure:{type(exc).__name__}: {exc}'] += 1
        if walk_errors and stop == 'complete':
            stop = 'incomplete_unreadable_folders'
        cleanup_error = None
        try:
            shutil.rmtree(work)
        except OSError as exc:
            cleanup_error = f'{type(exc).__name__}: {exc}'
    return dict(
        stop_reason=stop, files_examined=counts['files'], eligible=counts['eligible'],
        attempted=counts['attempted'], formats_seen=dict(formats), reasons=dict(reasons),
        videos=rows, totals=totals, attempted_input_bytes=attempted_bytes,
        thresholds=dict(min_mb=min_mb, min_saving_percent=round(min_saving * 100, 1)),
        encode=dict(codec='libx265', preset='medium', crf=20, audio='copy'),
        scratch_same_volume=same_volume, scratch_removed=not work.exists(),
        scratch_cleanup_error=cleanup_error,
        unreadable_folders=[dict(error=f'{type(e).__name__}: {e}', errno=e.errno, folder=e.filename)
                            for e in walk_errors],
        scratch_left_behind=str(work) if work.exists() else None,
        elapsed_seconds=round(time.monotonic() - started, 3),
        actual_reclaimed_bytes=0, originals_modified=False)


def measure(path, work, details, info, timeout, min_saving, sample_seconds, keep=None):
    """Encode one candidate in work/, verify it, return sizes and the reason.

    The preview never passes keep, so its candidate is always deleted. A replacement
    step passes keep=<candidate path>: that file is kept only when the result is
    'verified' (the caller then owns it) and deleted on every other outcome.
    """
    cand = keep or work / 'candidate.mp4'
    test = work / 'sample.mp4'
    out = {}
    try:
        if sample_seconds:
            # Baseline shortcut: a centre sample predicts the full-size ratio.
            secs = min(sample_seconds, max(2, int(details['duration'] * .3)))
            start = max(0, (details['duration'] - secs) / 2)
            ok, err, _ = run(command(path, test, secs, start,
                                     keep_rotation=details['rotation'] is not None), timeout)
            if not ok or not test.exists():
                return dict(reason='sample-encode-failed:' + (err if not ok else
                                                              f'exit 0 but no output file; stderr: {err!r}'))
            ratio = test.stat().st_size / secs * details['duration'] / info.st_size
            out['sample_projected_ratio'] = round(ratio, 3)
            if ratio > 1 - min_saving - 0.05:
                out['reason'] = f'sample-unlikely-to-save:{ratio:.3f}'
                return out
        began = time.monotonic()
        ok, err, _ = run(command(path, cand, keep_rotation=details['rotation'] is not None), timeout)
        out['encode_seconds'] = round(time.monotonic() - began, 1)
        if not ok or not cand.exists():
            out['reason'] = 'encode-failed:' + (err if not ok else
                                                f'exit 0 but no output file; stderr: {err!r}')
            return out
        if identity(path.stat(follow_symlinks=False)) != identity(info):
            out['reason'] = 'source-changed'
            return out
        size = cand.stat().st_size
        out.update(candidate_bytes=size, saved_bytes=info.st_size - size,
                   saved_percent=round((info.st_size - size) * 100 / info.st_size, 1))
        why = verify(path, cand, details, timeout)
        if why != 'ok':
            out['reason'] = 'verify-failed:' + why
            return out
        if identity(path.stat(follow_symlinks=False)) != identity(info):
            out['reason'] = 'source-changed'
            return out
        out['reason'] = ('verified' if (info.st_size - size) >= min_saving * info.st_size
                         else 'verified-below-threshold')
        return out
    finally:
        for f in (cand, test):
            if f.exists() and not (f == keep and out.get('reason') == 'verified'):
                f.unlink()


def table(report):
    """Plain-text per-video and total summary for people (stderr)."""
    lines = ['#  input MB  candidate MB  saved MB  saved %  result']
    for r in report['videos']:
        mb = lambda k: f"{r[k] / 1e6:.1f}" if k in r else '-'
        lines.append(f"{r['index']:<2} {mb('input_bytes'):>8}  {mb('candidate_bytes'):>12}  "
                     f"{mb('saved_bytes'):>8}  {str(r.get('saved_percent', '-')):>7}  {r['reason']}")
    t = report['totals']
    lines.append(f"Verified: {t['verified_saved_bytes'] / 1e6:.1f} MB could be saved; "
                 f"{t['baseline_count']} video(s) pass the {report['thresholds']['min_saving_percent']}% "
                 f"threshold for {t['baseline_saved_bytes'] / 1e6:.1f} MB. Nothing was changed.")
    return '\n'.join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('folder')
    ap.add_argument('--max-videos', type=int, default=3)
    ap.add_argument('--max-bytes', type=int, default=1024 * MIB)
    ap.add_argument('--max-seconds', type=int, default=1800,
                    help='checked between videos; caps each encode timeout too')
    ap.add_argument('--min-mb', type=float, default=20.0, help='baseline: 20')
    ap.add_argument('--min-saving', type=float, default=0.25, help='baseline: 0.25')
    ap.add_argument('--min-free-bytes', type=int, default=256 * MIB)
    ap.add_argument('--sample-seconds', type=int, default=5)
    ap.add_argument('--no-sample', action='store_true', help='always encode the full video')
    ap.add_argument('--scratch', help='folder for the temporary candidate (default: the scanned folder)')
    ap.add_argument('--show-paths', action='store_true', help='include file paths in the report')
    args = ap.parse_args(argv)
    try:
        report = scan(args.folder, max_videos=args.max_videos, max_bytes=args.max_bytes,
                      max_seconds=args.max_seconds, min_mb=args.min_mb, min_saving=args.min_saving,
                      min_free_bytes=args.min_free_bytes, sample_seconds=args.sample_seconds,
                      sample=not args.no_sample, scratch=args.scratch, show_paths=args.show_paths)
    except Refused as exc:
        print(json.dumps({'status': 'refused', 'reason': str(exc)}))
        return 2
    except OSError as exc:
        print(json.dumps({'status': 'refused', 'reason': f'{type(exc).__name__}: {exc}'}))
        return 2
    print(table(report), file=sys.stderr)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
