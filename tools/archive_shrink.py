"""AMBER archive shrink: quality-92 re-save and exact-duplicate removal for photo archives.

Owner decision (Lukas, 2026-12-07 20:29Z, amber#48, card "Which lossy re-save should I
build for the photo archives?"): "Quality 92 + remove duplicates". The read-only
measurement (tools/archive_measure.py, amber#61) estimated about 15 GB from a quality-92
re-save and 1.6 GB from exact duplicates across his four archive folders.

Two commands. Both are dry runs unless --apply is given.

  resave FOLDER...   Re-encode JPEGs whose estimated quality is above 92 at quality 92
                     (Pillow, chroma subsampling kept, optimized Huffman, progressive).
                     Every APP/COM metadata segment of the original (EXIF, XMP, ICC,
                     IPTC, comments) is copied byte-for-byte into the new file; the
                     encoder's own Adobe APP14 marker is the only exception. The file
                     date and mode stay the same. The swap reuses the photo command's
                     durable journal, full-hash checks right before the rename, atomic
                     same-folder rename and crash recovery.
                     Data after the image (Samsung SEF, Motion Photo video, MPF images)
                     is kept byte-for-byte when every byte of it is identified, with MPF
                     offsets moved to the same images (as the lossless camera path).
                     Refused, original untouched: unidentified data after the image, stale
                     absolute pointers (SEF mpv2, Google primary length), CMYK or other colour
                     modes, over 50 MP, quality already 92 or lower, not smaller, or a
                     re-save scoring under --min-psnr dB against the decoded original.

  dupes FOLDER...    Delete exact duplicate photos and videos (same size and SHA-256;
                     other files such as JSON or HTML sidecars are never touched). One copy is kept per
                     group: the one in the earliest folder on the command line, then the
                     first path in sorted order. Hard links and the same file reached
                     twice count once and are never deleted. Right before each delete
                     both the kept copy and the duplicate are hashed again in full.

The full report (paths, every refusal with its exact text and trace) goes to --out on the
phone; the printed summary has no file names.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import sys
import time
import traceback

from PIL import Image, JpegImagePlugin

try:
    from . import job_status
    from . import photo_batch as pb
    from . import photo_batch_trailer as trailer
    from .archive_measure import estimate_quality, psnr, file_hash
    from .photo_opportunity import entries
except ImportError:
    import job_status
    import photo_batch as pb
    import photo_batch_trailer as trailer
    from archive_measure import estimate_quality, psnr, file_hash
    from photo_opportunity import entries

codec = pb.codec
PreviewError = codec.PreviewError
require = codec.require

QUALITY = 92  # owner decision 2026-12-07 20:29Z; same as the original V7 optimizer
MIN_PSNR = 36.0  # sample lowest at 92 was 38.1 dB; a broken re-save scores far lower
MAX_PIXELS = 50_000_000
JPEG_EXT = ('.jpg', '.jpeg')
# Owner words 2026-12-07 20:31Z: "if a media file is ...". Only photos and videos are
# ever deleted as duplicates; sidecars (JSON, HTML) in exports stay.
MEDIA_EXT = ('.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif', '.gif', '.bmp', '.tif', '.tiff', '.dng',
             '.mp4', '.mov', '.m4v', '.3gp', '.mkv', '.webm', '.avi')
ADOBE = 0xee
# Skips journaled under other rules are checked again. v2: identified trailers (SEF, Motion
# Photo, MPF) are now kept, so photos skipped as has_trailer under v1 are retried.
SKIP_RULES = 'resave-q92-v2'
JOURNAL = 'archive_journal.jsonl'
DRYRUN_CACHE = 'archive_dryrun_measured.jsonl'  # dry-run only; the apply journal is never written by a dry run


# ---------- re-save -----------------------------------------------------------

def metadata(raw, segs):
    """Every APP/COM segment, marker included, in file order (Adobe APP14 excluded)."""
    return [raw[a-4:b] for code, a, b in segs if trailer.is_metadata(code) and code != ADOBE]


def check_source(raw, quality=QUALITY):
    """Structure checks before any decoding. Returns (segments, end, tail).

    Data after the image is kept byte-for-byte only when every non-zero byte is identified
    (Samsung SEF blocks, MPF-indexed images, MP4 video; photo_batch_trailer.trailer_parts) and
    nothing holds an absolute pointer the smaller image would make stale (SEF mpv2 video offset,
    Google Container primary Item:Length). Same rules as the lossless camera-photo path.
    """
    segs, end = trailer.split(raw)
    tail = raw[end:]
    has_mpf = any(trailer.is_mpf(raw, s) for s in segs)
    if tail.strip(b'\0') or has_mpf:
        try:
            kind, uncovered = trailer.trailer_parts(raw, segs, end)
        except PreviewError as exc:
            raise PreviewError(f'has_trailer kind=refused({exc}) bytes={len(tail)} image_end={end} '
                               f'{trailer.tail_signature(tail)}') from exc
        if uncovered:
            raise PreviewError(f'has_trailer kind={kind} bytes={len(tail)} image_end={end} '
                               f'{trailer.tail_signature(tail, uncovered)}')
        stale = trailer.xmp_primary_length(raw, segs)
        require(stale is None, f'{stale} image_end={end}')
    return segs, end, tail


def rewrite_mpf(raw, segs, end, candidate):
    """Point every MPF entry of the candidate at the same embedded image, which moved with the
    trailer, and set the primary size to the new primary length (as photo_batch_trailer.build)."""
    new = bytearray(candidate)
    new_segs, new_end = trailer.split(candidate)
    old_mpf = [s for s in segs if trailer.is_mpf(raw, s)]
    new_mpf = [s for s in new_segs if trailer.is_mpf(candidate, s)]
    require(len(old_mpf) == len(new_mpf), f'mpf_lost original={len(old_mpf)} candidate={len(new_mpf)}')
    for so, sn in zip(old_mpf, new_mpf):
        for (_, off, size, _, base_o), (field, _, _, e, base_n) in zip(
                trailer.mpf_entries(raw, so), trailer.mpf_entries(candidate, sn)):
            if off == 0:
                require(size == end, f'mpf_primary_size_unexpected size={size} image_end={end}')
                new[field-4:field] = struct.pack(e+'I', new_end)
                continue
            new_off = new_end + (base_o + off - end) - base_n
            require(new_off > 0, f'mpf_offset_underflow offset={off}')
            new[field:field+4] = struct.pack(e+'I', new_off)
    return bytes(new)


def resave(raw, quality=QUALITY, min_psnr=MIN_PSNR):
    """Return the quality-92 candidate bytes, or raise PreviewError with the exact reason."""
    segs, end, tail = check_source(raw, quality)
    with Image.open(io.BytesIO(raw)) as im:
        require(im.format in ('JPEG', 'MPO'), f'not_jpeg format={im.format}')
        require(im.width * im.height <= MAX_PIXELS, f'too_large {im.width}x{im.height} over {MAX_PIXELS} pixels')
        require(im.mode in ('RGB', 'L'), f'unsupported_mode {im.mode}')
        source_q = estimate_quality(im)
        require(source_q is not None, 'no_quantization_table')
        require(source_q > quality, f'already_quality_{source_q}')
        im.load()
        # Same chroma subsampling as the original ('keep' refuses MPO files, so read it out).
        options = {}
        if im.mode != 'L':  # greyscale has no chroma
            options['subsampling'] = JpegImagePlugin.get_sampling(im)
            require(options['subsampling'] != -1, f'unknown_subsampling layers={getattr(im, "layer", None)}')
        out = io.BytesIO()
        im.save(out, format='JPEG', quality=quality, optimize=True, progressive=True, **options)
    new = out.getvalue()
    new_segs, new_end = trailer.split(new)
    require(new_end == len(new), f'encoder_output_has_trailer extra={len(new)-new_end}')
    # The encoder writes its own JFIF/APP markers first; everything from the first
    # table/frame segment on is the image itself.
    first = next(i for i, s in enumerate(new_segs) if not trailer.is_metadata(s[0]))
    require(all(not trailer.is_metadata(s[0]) for s in new_segs[first:]), 'encoder_metadata_after_tables')
    body = new[new_segs[first][1]-4:new_end]
    candidate = b'\xff\xd8' + b''.join(metadata(raw, segs)) + body + tail
    if any(trailer.is_mpf(raw, s) for s in segs):
        candidate = rewrite_mpf(raw, segs, end, candidate)
    verify(raw, candidate, quality, min_psnr)
    return candidate, source_q


def verify(original, candidate, quality=QUALITY, min_psnr=MIN_PSNR):
    """Independent check of the finished bytes against the original. Returns the PSNR."""
    segs_o, end_o = trailer.split(original)
    segs_n, end_n = trailer.split(candidate)
    require(candidate[end_n:] == original[end_o:], 'tail_changed')
    mo = [s for s in segs_o if trailer.is_metadata(s[0]) and s[0] != ADOBE]
    mn = [s for s in segs_n if trailer.is_metadata(s[0]) and s[0] != ADOBE]
    require(len(mo) == len(mn), f'metadata_changed count original={len(mo)} candidate={len(mn)}')
    for i, (a, b) in enumerate(zip(mo, mn)):
        require(a[0] == b[0], f'metadata_changed index={i} marker={a[0]:#04x}/{b[0]:#04x}')
        if trailer.is_mpf(original, a):
            require(trailer.is_mpf(candidate, b), f'metadata_changed mpf_lost index={i}')
            # Equal except offsets and primary size; every embedded image byte-identical.
            trailer.compare_mpf(original, candidate, a, b, end_o, end_n)
        else:
            require(original[a[1]:a[2]] == candidate[b[1]:b[2]], 'metadata_changed')
    require(len(candidate) < len(original), f'not_smaller original={len(original)} candidate={len(candidate)}')
    with Image.open(io.BytesIO(original)) as a, Image.open(io.BytesIO(candidate)) as b:
        require(a.size == b.size, f'size_changed {a.size} -> {b.size}')
        require(a.mode == b.mode, f'mode_changed {a.mode} -> {b.mode}')
        q = estimate_quality(b)
        require(q is not None and abs(q - quality) <= 2, f'unexpected_quality {q}')
        a.load()
        b.load()
        score = psnr(a.convert('RGB'), b.convert('RGB'))
    require(score >= min_psnr, f'psnr_below_minimum {score} < {min_psnr}')
    return score


def header_quality(path):
    """Estimated quality from the file header only (no decode), or None."""
    with Image.open(path) as im:
        return estimate_quality(im) if im.format in ('JPEG', 'MPO') else None


def is_jpeg_name(name):
    return os.path.splitext(name)[1].lower() in JPEG_EXT


def candidate_files(roots):
    """Regular files under the roots, each inode once (overlapping roots, hard links)."""
    seen = set()
    for index, root in enumerate(roots):
        for entry in entries(Path(root)):
            if entry.name.startswith(pb.CANDIDATE_PREFIX):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                yield index, entry, None, exc
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            key = (info.st_dev, info.st_ino)
            if key in seen:
                continue
            seen.add(key)
            yield index, entry, info, None


def swap(journal, path, min_psnr, interrupt=None):
    """Build, verify and swap one photo. Returns (reason, saved bytes)."""
    old = pb.binding(path)
    atime = path.lstat().st_atime_ns
    candidate = path.with_name(f'{pb.CANDIDATE_PREFIX}{os.getpid()}-{time.monotonic_ns()}-{path.name}')
    row = journal.write(dict(path=str(path), state='preparing', candidate=str(candidate), old=old,
                             atime_ns=atime, kind='jpeg', method=f'resave_q{QUALITY}'))
    if interrupt == 'after_preparing':
        os._exit(75)
    try:
        raw = pb.stable_read(path)
        require(hashlib.sha256(raw).hexdigest() == old['sha256'], 'source_changed')
        data, source_q = resave(raw, QUALITY, min_psnr)
    except PreviewError as exc:
        journal.write(dict(path=str(path), state='skipped', reason=str(exc), old=old, rules=SKIP_RULES))
        return str(exc), 0
    except BaseException as exc:
        journal.write(dict(path=str(path), state='reset', reason='resave_raised',
                           error=f'{type(exc).__name__}: {exc}', trace=traceback.format_exc()))
        raise
    try:
        with candidate.open('xb') as stream:
            stream.write(data)
        if stat.S_IMODE(candidate.lstat().st_mode) != old['stat'][3]:
            os.chmod(candidate, old['stat'][3])
        os.utime(candidate, ns=(atime, old['stat'][4]))
        pb.sync_file(candidate)
        new = pb.binding(candidate)
        require(new['stat'][3:5] == old['stat'][3:5], 'attributes_not_preserved')
    except BaseException as exc:
        if os.path.lexists(candidate):
            os.unlink(candidate)
        journal.write(dict(path=str(path), state='reset', reason='candidate_setup_failed',
                           error=f'{type(exc).__name__}: {exc}', trace=traceback.format_exc()))
        raise
    row = journal.write(dict(row, state='prepared', new=new, source_quality=source_q))
    try:
        source_bytes, cand_bytes = pb.stable_read(path), pb.stable_read(candidate)
        require(hashlib.sha256(source_bytes).hexdigest() == old['sha256'] and
                pb.same_file(pb.binding(path), old), 'source_changed_before_replace')
        require(hashlib.sha256(cand_bytes).hexdigest() == new['sha256'], 'candidate_changed')
        score = verify(source_bytes, cand_bytes, QUALITY, min_psnr)
        require(pb.binding(path) == old, 'source_changed_before_replace')
        require(pb.binding(candidate) == new, 'candidate_changed')
    except PreviewError as exc:
        os.unlink(candidate)
        pb.sync_directory(path.parent)
        journal.write(dict(path=str(path), state='skipped', reason=str(exc), old=old, rules=SKIP_RULES))
        return str(exc), 0
    if interrupt == 'before_rename':
        os._exit(73)
    os.replace(candidate, path)
    pb.sync_directory(path.parent)
    if interrupt == 'after_rename':
        os._exit(74)
    record = pb.commit(journal, dict(row, method=f'resave_q{QUALITY} psnr={score}'), path)
    return f'resaved_q{QUALITY}', record['saved_bytes']


def reason_code(text):
    return text.split(' ')[0].split(':')[0] if text else text



def load_dryrun_cache(path, min_psnr):
    """{photo path: row} measured by earlier dry runs under the same rules. A torn last line is ignored."""
    rows = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('rules') == SKIP_RULES and row.get('quality') == QUALITY and row.get('min_psnr') == min_psnr:
            rows[row['path']] = row
    return rows


def remember_dryrun(path, row):
    """Append one measured photo. A failed write never stops the run: the photo is simply measured again next time."""
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as stream:
            stream.write(json.dumps(row, sort_keys=True) + '\n')
    except OSError:
        print(f'dry-run cache write failed (run goes on): {traceback.format_exc()}', file=sys.stderr)


def run_resave(roots, *, apply=False, state_dir=None, home=None, limit=0, min_psnr=MIN_PSNR,
               min_free_bytes=256*pb.MIB, old_patterns=pb.OLD_OPTIMIZERS, interrupt=None, progress=None, status=None):
    home = Path(home or Path.home())
    state_dir = Path(state_dir or home/'.local/share/amber')
    roots = [Path(r).absolute() for r in roots]
    for r in roots:
        pb.require(r.is_dir() and not r.is_symlink() and r != Path('/'), 'invalid_folder', folder=str(r))
    unreadable = pb.check_old_optimizer(home, old_patterns)
    started = time.monotonic()
    pb.DIR_FSYNC_ERRORS.clear()
    pb.BINDING_RETRIES.clear()
    with pb.run_lock(state_dir), pb.StopOnSigint() as stop:
        status and status.started()
        journal = pb.Journal(state_dir/JOURNAL, read_only=not apply)
        recovered = pb.recover(journal) if apply else pb.pending_recovery(journal)
        cache_path = state_dir/DRYRUN_CACHE
        cache = {} if apply else load_dryrun_cache(cache_path, min_psnr)
        report = dict(command='resave', mode='apply' if apply else 'dry_run', quality=QUALITY,
                      min_psnr=min_psnr, roots=[str(r) for r in roots], recovered=recovered,
                      files_seen=0, jpeg_seen=0, jpeg_bytes_seen=0, checked=0, replaced=0,
                      would_replace=0, reclaimed_bytes=0, would_reclaim_bytes=0,
                      # #89: a dry-run estimate is split into what this run measured and what it carried
                      # from earlier dry runs, so two previews of the same input show zero new bytes.
                      would_reclaim_new_bytes=0, would_reclaim_carried_bytes=0,
                      already_done=0, already_checked=0, already_measured=0, reasons={}, refusals=[], failures=[],
                      stop_reason='complete',
                      unreadable_processes_during_old_optimizer_check=unreadable)
        reasons = Counter()
        kinds = Counter()
        for _, entry, info, error in candidate_files(roots):
            if stop.requested:
                report['stop_reason'] = 'interrupted'
                break
            if error is not None:
                report['failures'].append(dict(path=entry.path, error=f'{type(error).__name__}: {error}'))
                continue
            report['files_seen'] += 1
            if not is_jpeg_name(entry.name):
                continue
            report['jpeg_seen'] += 1
            report['jpeg_bytes_seen'] += info.st_size
            path = Path(entry.path)
            done = journal.rows.get(str(path))
            if done and done['state'] == 'committed' and pb.fields(info)[:5] == done['final']['stat'][:5]:
                report['already_done'] += 1
                continue
            if (done and done['state'] == 'skipped' and done.get('rules') == SKIP_RULES and
                    pb.fields(info)[:5] == done['old']['stat'][:5]):
                report['already_checked'] += 1
                reasons[reason_code(done['reason'])] += 1
                continue
            try:
                # Cheap header check first: most archive photos are already at 92 or lower.
                q = header_quality(path)
            except (OSError, ValueError, SyntaxError) as exc:
                reasons[type(exc).__name__] += 1
                report['failures'].append(dict(path=str(path), error=f'{type(exc).__name__}: {exc}',
                                               trace=traceback.format_exc()))
                continue
            if q is not None and q <= QUALITY:
                reasons[f'already_quality_{q}'] += 1
                continue
            hit = cache.get(str(path))
            if hit and hit['stat'] == list(pb.fields(info)[:5]):
                # Measured by an earlier dry run and unchanged since: carry its result, spend no time on it.
                report['already_measured'] += 1
                reason, saved = hit['reason'], hit['saved']
            else:
                hit = None
                if limit and report['checked'] >= limit:
                    report['stop_reason'] = 'limit'
                    break
                report['checked'] += 1
                free = shutil.disk_usage(path.parent).free
                if apply and free < min_free_bytes + 2*info.st_size:
                    report['stop_reason'] = 'low_space'
                    report['low_space'] = dict(free_bytes=free, needed_bytes=min_free_bytes+2*info.st_size, at=str(path))
                    break
            try:
                if hit:
                    pass
                elif apply:
                    reason, saved = swap(journal, path, min_psnr, interrupt=interrupt)
                else:
                    try:
                        raw = pb.stable_read(path)
                        data, _ = resave(raw, QUALITY, min_psnr)
                        reason, saved = f'resaved_q{QUALITY}', len(raw) - len(data)
                    except PreviewError as exc:
                        reason, saved = str(exc), 0
            except pb.Refused:
                raise
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, MemoryError) as exc:
                reasons[type(exc).__name__] += 1
                report['failures'].append(dict(path=str(path), error=f'{type(exc).__name__}: {exc}',
                                               trace=traceback.format_exc()))
                continue
            if not apply and not hit:
                remember_dryrun(cache_path, dict(path=str(path), stat=list(pb.fields(info)[:5]), reason=reason,
                                                 saved=saved, rules=SKIP_RULES, quality=QUALITY, min_psnr=min_psnr))
            reasons[reason_code(reason)] += 1
            if saved:
                key = ('replaced', 'reclaimed_bytes') if apply else ('would_replace', 'would_reclaim_bytes')
                report[key[0]] += 1
                report[key[1]] += saved
                if not apply:
                    report['would_reclaim_carried_bytes' if hit else 'would_reclaim_new_bytes'] += saved
            elif not reason.startswith('already_quality_'):
                report['refusals'].append(dict(path=str(path), reason=reason))
                if reason.startswith('has_trailer kind='):
                    kind = reason.split(' ')[1][5:]
                    head = reason.split('head=')[1][:16] if 'head=' in reason else '?'
                    kinds[f'{kind} head={head}'] += 1
            if status:
                status.progress(checked=report['checked'], replaced=report['replaced'],
                                would_replace=report['would_replace'], reclaimed_bytes=report['reclaimed_bytes'],
                                would_reclaim_bytes=report['would_reclaim_bytes'], files_seen=report['files_seen'])
            if progress and report['checked'] % 50 == 0:
                print(f"... {report['checked']} checked, {report['would_reclaim_bytes' if not apply else 'reclaimed_bytes']/1e6:.0f} MB",
                      file=progress, flush=True)
        report['reasons'] = dict(reasons.most_common())
        report['trailer_kinds'] = dict(kinds.most_common())
        report['total_reclaimed_by_archive_shrink_bytes'] = journal.total_saved
        report['binding_retries'] = list(pb.BINDING_RETRIES)
        report['directory_fsync_unsupported'] = list({e['error']: e for e in pb.DIR_FSYNC_ERRORS}.values())
        report['elapsed_seconds'] = round(time.monotonic() - started, 1)
        report['status'] = 'ok' if not report['failures'] else 'ok_with_failures'
        return report


# ---------- duplicates --------------------------------------------------------

def duplicate_groups(roots, errors, progress=None):
    """[(size, sha256, [paths, kept copy first])] for files with identical bytes.

    `progress(**counts)` is called for every file listed and every file hashed: a long scan is progress."""
    by_size = defaultdict(list)
    listed = hashed = 0
    for index, entry, info, error in candidate_files(roots):
        listed += 1
        if progress:
            progress(phase='listing', files_listed=listed)
        if error is not None:
            errors.append(dict(stage='stat', path=entry.path, error=f'{type(error).__name__}: {error}'))
            continue
        if info.st_size and os.path.splitext(entry.name)[1].lower() in MEDIA_EXT:
            by_size[info.st_size].append((index, entry.path))
    groups = []
    for size, items in by_size.items():
        if len(items) < 2:
            continue
        by_hash = defaultdict(list)
        for index, p in items:
            try:
                by_hash[file_hash(p, size)].append((index, p))
            except OSError as exc:
                errors.append(dict(stage='hash', path=p, error=f'{type(exc).__name__}: {exc}'))
            hashed += 1
            if progress:
                progress(phase='hashing', files_listed=listed, files_hashed=hashed)
        for digest, same in by_hash.items():
            if len(same) > 1:
                groups.append((size, digest, [p for _, p in sorted(same)]))
    groups.sort(key=lambda g: g[2][0])
    return groups


def full_hash(path):
    """SHA-256 of a regular, single-link file, refusing if it changes while read."""
    before = os.lstat(path)
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, 'ambiguous_file')
    digest = file_hash(path, before.st_size)
    after = os.lstat(path)
    require(pb.fields(before) == pb.fields(after), 'source_changed')
    return digest, before.st_size


def recover_deletes(journal):
    done = 0
    for p, row in list(journal.rows.items()):
        if row['state'] == 'deleting':
            gone = not os.path.lexists(p)
            journal.write(dict(row, state='deleted' if gone else 'delete_reset',
                               reason='interrupted_after_unlink' if gone else 'interrupted_before_unlink'))
            done += 1
    return done


def run_dupes(roots, *, apply=False, state_dir=None, home=None, old_patterns=pb.OLD_OPTIMIZERS,
              interrupt=None, status=None):
    home = Path(home or Path.home())
    state_dir = Path(state_dir or home/'.local/share/amber')
    roots = [Path(r).absolute() for r in roots]
    for r in roots:
        pb.require(r.is_dir() and not r.is_symlink() and r != Path('/'), 'invalid_folder', folder=str(r))
    unreadable = pb.check_old_optimizer(home, old_patterns)
    started = time.monotonic()
    with pb.run_lock(state_dir):
        status and status.started()
        journal = pb.Journal(state_dir/JOURNAL, read_only=not apply)
        recovered = recover_deletes(journal) if apply else None
        errors = []
        groups = duplicate_groups(roots, errors, progress=(lambda **c: status.progress(**c)) if status else None)
        report = dict(command='dupes', mode='apply' if apply else 'dry_run', roots=[str(r) for r in roots],
                      recovered_deletes=recovered, groups=len(groups), deleted=0, would_delete=0,
                      freed_bytes=0, would_free_bytes=0, by_folder={}, refused=[], errors=errors,
                      kept_and_removed=[], unreadable_processes_during_old_optimizer_check=unreadable)

        def folder_of(p):
            for r in roots:
                if Path(p).is_relative_to(r):
                    return str(r)
            return str(Path(p).parent)

        for group_number, (size, digest, paths) in enumerate(groups, 1):
            if status:
                status.progress(phase='groups', groups_done=group_number-1, groups=len(groups),
                                deleted=report['deleted'], would_delete=report['would_delete'])
            keep, extras = paths[0], paths[1:]
            report['kept_and_removed'].append(dict(keep=keep, remove=extras, bytes_each=size))
            for p in extras:
                f = report['by_folder'].setdefault(folder_of(p), dict(files=0, bytes=0))
                f['files'] += 1
                f['bytes'] += size
                if not apply:
                    report['would_delete'] += 1
                    report['would_free_bytes'] += size
                    continue
                try:
                    # Both copies hashed again in full right before the delete.
                    require(full_hash(keep) == (digest, size), 'kept_copy_changed')
                    require(full_hash(p) == (digest, size), 'duplicate_changed')
                except (PreviewError, OSError) as exc:
                    report['refused'].append(dict(path=p, keep=keep, reason=f'{type(exc).__name__}: {exc}'))
                    continue
                journal.write(dict(path=p, state='deleting', keep=keep, sha256=digest, size=size))
                if interrupt == 'before_unlink':
                    os._exit(73)
                os.unlink(p)
                pb.sync_directory(Path(p).parent)
                journal.write(dict(path=p, state='deleted', keep=keep, sha256=digest, size=size))
                report['deleted'] += 1
                report['freed_bytes'] += size
                if status:
                    status.progress(deleted=report['deleted'], freed_bytes=report['freed_bytes'],
                                    groups=report['groups'])
        report['elapsed_seconds'] = round(time.monotonic() - started, 1)
        report['status'] = 'ok' if not (errors or report['refused']) else 'ok_with_failures'
        return report


# ---------- CLI -------------------------------------------------------------

def summary(r):
    if r['command'] == 'dupes':
        verb = 'Deleted' if r['mode'] == 'apply' else 'Dry run: --apply would delete'
        n, b = ((r['deleted'], r['freed_bytes']) if r['mode'] == 'apply' else
                (r['would_delete'], r['would_free_bytes']))
        lines = [f"{verb} {n} duplicate copies, {b/1e9:.2f} GB ({r['groups']} groups; one copy of each kept).",
                 'Kept copy comes from the first folder in this order: ' +
                 ' > '.join(os.path.basename(x) for x in r['roots']) + '.']
        for i, (folder, x) in enumerate(sorted(r['by_folder'].items(), key=lambda kv: -kv[1]['bytes']), 1):
            lines.append(f"  folder {i} ({os.path.basename(folder)}): {x['files']} copies, {x['bytes']/1e9:.2f} GB")
        if r['refused'] or r['errors']:
            lines.append(f"Refused {len(r['refused'])}, errors {len(r['errors'])}; full text in the JSON file.")
        return '\n'.join(lines)
    apply = r['mode'] == 'apply'
    verb = 'Re-saved' if apply else 'Dry run: --apply would re-save'
    n, b = (r['replaced'], r['reclaimed_bytes']) if apply else (r['would_replace'], r['would_reclaim_bytes'])
    lines = [f"{verb} {n} photos at quality {r['quality']}, freeing {b/1e9:.2f} GB "
             f"({r['checked']} above quality {r['quality']} checked; {r['jpeg_seen']} JPEGs seen in total; "
             f"stop: {r['stop_reason']}).",
             f"Reasons: {r['reasons']}."]
    if r.get('trailer_kinds'):
        lines.append(f"Data after the image (refused): {r['trailer_kinds']}.")
    if r.get('already_measured'):
        lines.append(f"Carried from earlier dry runs (unchanged since, not measured again): {r['already_measured']}.")
    if not apply:
        lines.append(f"Estimate only, nothing freed: newly measured {r.get('would_reclaim_new_bytes', 0)/1e9:.2f} GB, "
                     f"carried from earlier dry runs {r.get('would_reclaim_carried_bytes', 0)/1e9:.2f} GB.")
    if r['already_done'] or r['already_checked']:
        lines.append(f"Skipped as done in an earlier run: {r['already_done']} re-saved, {r['already_checked']} checked.")
    rec = r.get('recovered') or {}
    if rec.get('finished') or rec.get('abandoned'):
        lines.append(f"Finished from an earlier run: {rec.get('finished', 0)}; could not confirm: {len(rec.get('abandoned') or [])}.")
    if r['failures']:
        groups = Counter(f['error'][:80] for f in r['failures'])
        lines.append(f"Failures: {len(r['failures'])}; full text in the JSON file. Most common: "
                     + '; '.join(f'{n}x {e}' for e, n in groups.most_common(5)))
    if apply:
        lines.append(f"Archive shrink total so far: {r['total_reclaimed_by_archive_shrink_bytes']/1e9:.2f} GB.")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('resave', 'dupes'))
    parser.add_argument('folder', nargs='+', help='one or more archive folders')
    parser.add_argument('--apply', action='store_true', help='really change files (default: dry run)')
    parser.add_argument('--limit', type=int, default=0, help='resave: stop after this many photos (0 = all)')
    parser.add_argument('--min-psnr', type=float, default=MIN_PSNR, help=argparse.SUPPRESS)
    parser.add_argument('--state-dir', help='journal and lock folder (default ~/.local/share/amber)')
    parser.add_argument('--out', default=None, help='full JSON report (default archive-<command>.json)')
    parser.add_argument('--interrupt', choices=('after_preparing', 'before_rename', 'after_rename', 'before_unlink'),
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    Image.MAX_IMAGE_PIXELS = None  # MAX_PIXELS above refuses huge photos per photo instead
    out = Path(args.out or f'archive-{args.command}.json')
    mode = 'apply' if args.apply else 'dry_run'
    status = job_status.JobStatus(args.state_dir, f'archive_shrink_{args.command}', args.command, mode)
    try:
        if args.command == 'resave':
            report = run_resave(args.folder, apply=args.apply, state_dir=args.state_dir, limit=args.limit,
                                min_psnr=args.min_psnr, interrupt=args.interrupt, progress=sys.stderr, status=status)
        else:
            report = run_dupes(args.folder, apply=args.apply, state_dir=args.state_dir, interrupt=args.interrupt,
                               status=status)
    except pb.Refused as exc:
        status.refused(str(exc), str(exc), exc.detail)
        print(json.dumps(dict(status='refused', reason=str(exc), **exc.detail), indent=2, sort_keys=True))
        return 2
    except Exception as exc:
        status.crashed(exc)
        raise
    out.write_text(json.dumps(report, indent=1, sort_keys=True))
    status.finish(report, report_file=str(out))
    print(summary(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
