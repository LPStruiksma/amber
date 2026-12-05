"""READ-ONLY measurement: what would a trailer-preserving lossless shrink save?

96% of the owner's camera photos carry data after the JPEG end marker (Samsung
camera block, Motion Photo video), so the current safety rules refuse them all.
This tool changes nothing. For every JPEG in the folder it splits the file into
the JPEG image and the trailing data, losslessly re-encodes the image part in
private scratch (jpegtran -copy all -optimize), checks the DCT coefficients are
identical and every APP/COM metadata segment is byte-identical, and reports the
bytes a trailer-preserving swap would save. It also classifies what the trailer
is and flags MPF (multi-picture) offsets, which point past the image and would
need rewriting if the image part shrinks.

Prints aggregate counts only (no file names) so the output can be shared.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

try:
    from .photo_opportunity import entries
    from . import jpeg_preview as codec
except ImportError:
    from photo_opportunity import entries
    import jpeg_preview as codec

JPEG_EXT = ('.jpg', '.jpeg')


def split(raw):
    """Return (segments before first SOS, end of image incl. EOI). Same walk as V7 jpeg_structure."""
    if raw[:2] != b'\xff\xd8':
        raise ValueError('not_jpeg')
    pos, segs, scans = 2, [], 0
    while pos < len(raw):
        if raw[pos] != 0xff:
            raise ValueError('bad_marker')
        while pos < len(raw) and raw[pos] == 0xff:
            pos += 1
        if pos >= len(raw):
            raise ValueError('truncated_marker')
        code = raw[pos]
        pos += 1
        if code == 0xd9:
            if not scans:
                raise ValueError('no_scan')
            return segs, pos
        if code in (0, 0xd8, 1, *range(0xd0, 0xd8)):
            raise ValueError('unexpected_marker')
        n = int.from_bytes(raw[pos:pos+2], 'big')
        if n < 2 or pos+n > len(raw):
            raise ValueError('bad_length')
        segs.append((code, raw[pos+2:pos+n], scans))
        pos += n
        if code == 0xda:
            scans += 1
            while True:
                pos = raw.find(b'\xff', pos)
                if pos < 0 or pos+1 >= len(raw):
                    raise ValueError('missing_eoi')
                c = raw[pos+1]
                if c == 0 or 0xd0 <= c <= 0xd7 or c == 0xff:
                    pos += 2 if c != 0xff else 1
                    continue
                break
    raise ValueError('missing_eoi')


def metadata(segs):
    return [(c, p) for c, p, _ in segs if 0xe0 <= c <= 0xef or c == 0xfe]


def trailer_kind(segs, tail):
    xmp = b''.join(p for c, p, _ in segs if c == 0xe1 and p.startswith(b'http://ns.adobe.com/xap/1.0/'))
    kinds = []
    if tail.endswith(b'SEFT'):
        kinds.append('samsung_sef')
    if b'ftyp' in tail[:4096] or b'MotionPhoto' in xmp or b'MicroVideo' in xmp:
        kinds.append('motion_photo_video')
    if any(c == 0xe2 and p.startswith(b'MPF\0') for c, p, _ in segs):
        kinds.append('mpf_offsets')
    if tail and not kinds:
        kinds.append('other_trailer' if tail.strip(b'\0') else 'zero_padding')
    return '+'.join(kinds) or 'no_trailer'


def measure(root, limit=0):
    jpegtran = shutil.which('jpegtran')
    codec.require(jpegtran is not None, 'missing_jpegtran (Termux: pkg install libjpeg-turbo-progs)')
    started = time.monotonic()
    out = dict(files_seen=0, jpeg_measured=0, jpeg_bytes=0, by_trailer={}, refused=Counter(),
               errors=[], read_only=True)
    with tempfile.TemporaryDirectory(prefix='amber-trailer-measure-') as name:
        scratch = Path(name)
        comparator = codec.compile_helper('jpeg_compare', scratch)
        a, b = scratch/'a.jpg', scratch/'b.jpg'
        for entry in entries(Path(root)):
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                out['errors'].append(f'stat: {type(exc).__name__}: {exc}')
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            out['files_seen'] += 1
            if not entry.name.casefold().endswith(JPEG_EXT) or entry.name.startswith('.'):
                continue
            if limit and out['jpeg_measured'] >= limit:
                out['stop_reason'] = 'limit'
                break
            try:
                raw = Path(entry.path).read_bytes()
                segs, end = split(raw)
            except (OSError, ValueError) as exc:
                out['refused'][f'parse: {exc}'] += 1
                continue
            head, tail = raw[:end], raw[end:]
            kind = trailer_kind(segs, tail)
            row = out['by_trailer'].setdefault(kind, dict(count=0, bytes=0, head_bytes=0, tail_bytes=0,
                                                          lossless_ok=0, saved_bytes=0,
                                                          at_least_5pct=0, saved_bytes_5pct=0,
                                                          percent_hist=Counter()))
            row['count'] += 1
            row['bytes'] += len(raw)
            row['head_bytes'] += len(head)
            row['tail_bytes'] += len(tail)
            out['jpeg_measured'] += 1
            out['jpeg_bytes'] += len(raw)
            try:
                result = subprocess.run([jpegtran, '-copy', 'all', '-optimize'], input=head,
                                        capture_output=True, timeout=60)
                if result.returncode or result.stderr:
                    out['refused'][f'jpegtran rc={result.returncode}: '
                                   f'{result.stderr.decode("utf8", "replace").strip()}'] += 1
                    continue
                new = result.stdout
                new_segs, new_end = split(new)
                if new_end != len(new):
                    out['refused']['jpegtran_output_has_trailer'] += 1
                    continue
                if metadata(new_segs) != metadata(segs):
                    out['refused']['metadata_segments_changed'] += 1
                    continue
                a.write_bytes(head)
                b.write_bytes(new)
                cmp_ = subprocess.run([str(comparator), str(a), str(b)], capture_output=True, timeout=60)
                if cmp_.returncode:
                    out['refused'][f'coefficients_differ rc={cmp_.returncode}'] += 1
                    continue
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                out['refused'][f'{type(exc).__name__}: {exc}'] += 1
                continue
            saved = len(head) - len(new)
            pct = 100*saved/len(raw)
            row['lossless_ok'] += 1
            row['saved_bytes'] += max(saved, 0)
            row['percent_hist'][f'{min(int(pct), 20)}%' if pct >= 0 else 'grew'] += 1
            if pct >= 5:
                row['at_least_5pct'] += 1
                row['saved_bytes_5pct'] += saved
            if out['jpeg_measured'] % 100 == 0:
                print(f'... {out["jpeg_measured"]} photos measured', file=sys.stderr, flush=True)
    for row in out['by_trailer'].values():
        row['percent_hist'] = dict(sorted(row['percent_hist'].items()))
        row['saved_mb'] = round(row['saved_bytes']/1e6, 1)
        row['saved_mb_5pct'] = round(row['saved_bytes_5pct']/1e6, 1)
    out['refused'] = dict(out['refused'])
    out['total_saved_mb'] = round(sum(r['saved_bytes'] for r in out['by_trailer'].values())/1e6, 1)
    out['total_saved_mb_5pct'] = round(sum(r['saved_bytes_5pct'] for r in out['by_trailer'].values())/1e6, 1)
    out['total_mb'] = round(out['jpeg_bytes']/1e6, 1)
    out['elapsed_seconds'] = round(time.monotonic()-started, 1)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('folder')
    parser.add_argument('--limit', type=int, default=0, help='stop after this many JPEGs (0 = all)')
    args = parser.parse_args(argv)
    try:
        report = measure(args.folder, args.limit)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        import traceback
        traceback.print_exc(file=sys.stderr)
        print(json.dumps(dict(status='refused', reason=f'{type(exc).__name__}: {exc}',
                              **{k: getattr(exc, k).decode('utf8', 'replace')
                                 for k in ('stdout', 'stderr') if getattr(exc, k, None)})))
        return 2
    print(json.dumps(report, indent=1, sort_keys=True))
    print(f"\nRead-only: {report['jpeg_measured']} photos, {report['total_mb']} MB. Trailer-preserving "
          f"lossless shrink would save {report['total_saved_mb']} MB "
          f"({report['total_saved_mb_5pct']} MB from photos saving at least 5%).", file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
