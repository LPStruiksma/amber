"""AMBER Photo R1: lossless JPEG shrink for one chosen folder, with verified replacement.

Default is a dry run: nothing in the folder changes, the report shows what --apply
would reclaim. With --apply each eligible JPEG is re-encoded losslessly (same
coefficients, pixels and metadata as the original), checked again, and swapped in
with an atomic same-directory rename; the report shows the bytes actually reclaimed.

Built on the merged pieces: V7 classification and Motion Photo checks from the
exact owner baseline (baseline_jpeg_preview), the lossless codec and validators
(jpeg_preview), and the persistent prepare/rename/commit journal of
photo_batch_canary, widened from generated fixtures to an owner-chosen folder.

Owner decision (Lukas, 2026-12-04, recorded on amber#48 and docs/status.md):
lossless JPEG only, ordinary floor 5%, AI floor 3%, old optimizer stopped while it
runs, no backups kept, real folders only after the short phone test passes.
"""
import argparse
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback

from PIL import Image

try:
    from . import job_status
    from . import baseline_jpeg_preview as adapter
    from . import photo_batch_trailer as trailer
    from .photo_opportunity import entries
except ImportError:
    import job_status
    import baseline_jpeg_preview as adapter
    import photo_batch_trailer as trailer
    from photo_opportunity import entries

codec = adapter.codec
MIB = 1024 * 1024

# Owner-approved floors (amber#48, 2026-12-04). Change only with an owner decision.
# Skips recorded under other rules are checked again: a newer rule may now accept the photo.
# no-floor-v1: skips for being below the old 5%/3% floor are retried too.
SKIP_RULES = 'no-floor-v1'
# Owner decision 2026-12-06 01:31Z ("Drop the floor"): any lossless saving counts, AI files too.
# Zero savings is still refused (codec 'no_savings', trailer 'no_savings').
ORDINARY_FLOOR = 0.0
AI_FLOOR = 0.0

# Old optimizer scripts from the baseline archive; any running copy means "stop it first".
OLD_OPTIMIZERS = ('photo_storage_optimizer', 'video_storage_optimizer',
                  'media_auto_optimizer', 'jpeg92_auto_watch')
OLD_LOCKS = ('.local/share/photo_storage_optimizer/watch.lock',
             '.local/share/media_auto_optimizer/watch.lock')
V7_DB = '.local/share/photo_storage_optimizer/processed.sqlite3'
CANDIDATE_PREFIX = '.amber-candidate-'


class Refused(codec.PreviewError):
    """Whole-run refusal; carries a specific reason and the raw detail."""

    def __init__(self, reason, **detail):
        super().__init__(reason)
        self.detail = detail


def require(ok, reason, **detail):
    if not ok:
        raise Refused(reason, **detail)


# ---------- file identity -------------------------------------------------

def fields(s):
    return [s.st_dev, s.st_ino, s.st_size, stat.S_IMODE(s.st_mode), s.st_mtime_ns,
            s.st_ctime_ns, s.st_nlink]


# Android shared storage (FUSE) can report a file's times a moment late, e.g. right after
# os.utime, so one read sees them change. Seen on the phone 2026-12-08 (archive_shrink run:
# commit and recovery raised source_changed). A stable read is retried, never assumed.
BINDING_ATTEMPTS = 5
BINDING_RETRIES = []  # (path, attempt, error) of every retried read, kept in reports


def binding(path):
    """Stat plus full SHA256, refusing if the file changes on every attempt to read it."""
    return stable(_binding_once, path)


def stable_read(path):
    """codec.read_source with the same retry for late-reported times."""
    return stable(codec.read_source, path)


def stable(read, path):
    for attempt in range(1, BINDING_ATTEMPTS + 1):
        try:
            return read(path)
        except codec.PreviewError as exc:
            if str(exc) != 'source_changed' or attempt == BINDING_ATTEMPTS:
                raise
            BINDING_RETRIES.append(dict(path=str(path), attempt=attempt, error=str(exc)))
            time.sleep(0.2 * 2 ** (attempt - 1))


def _binding_once(path):
    before = path.lstat()
    codec.require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_ino > 0,
                  'ambiguous_file')
    data = codec.read_source(path)
    after = path.lstat()
    codec.require(fields(before) == fields(after), 'source_changed')
    return dict(stat=fields(after), sha256=hashlib.sha256(data).hexdigest())


def candidate_path(path):
    """A temporary name next to the photo. A long photo name loses its start, so the whole fits in 255 bytes."""
    prefix = f'{CANDIDATE_PREFIX}{os.getpid()}-{time.monotonic_ns()}-'
    name = os.fsencode(path.name)[-(255 - len(prefix)):].decode('utf8', 'ignore')
    return path.with_name(prefix + name)


def keep_attributes(candidate, old, atime):
    """Give the candidate the original's mode and times; return its binding, or refuse with the exact values.

    Android shared storage decides the mode itself: it accepts a chmod and ignores it on purpose
    ("chmod/chown should NEVER be implemented", MediaProvider jni/FuseDaemon.cpp), and every new file
    gets 0660. A photo that another route stored as 0770 can then never get an equal copy (phone
    2026-12-27: 669 of 671 photos). So a mode that the file system left as it was is accepted, a mode
    changed to anything else is not. The modification time must always be exact."""
    want, given = old['stat'][3], stat.S_IMODE(candidate.lstat().st_mode)
    refused = ''
    if given != want:
        try:
            os.chmod(candidate, want)
        except PermissionError as exc:  # the other way for a file system to keep its own mode
            refused = f' chmod={exc.strerror}'
    os.utime(candidate, ns=(atime, old['stat'][4]))
    sync_file(candidate)
    new = binding(candidate)
    mode, mtime = new['stat'][3:5]
    codec.require(mtime == old['stat'][4], f"attributes_not_preserved mtime_ns={old['stat'][4]}->{mtime}")
    codec.require(mode == want or (mode == given and mode & 0o600 == 0o600),
                  f'attributes_not_preserved mode={want:#o}->{mode:#o} created={given:#o}{refused}')
    return new


def relocated(current, candidate):
    # A rename keeps content, size, mode and mtime; the inode and ctime may change.
    return (current['sha256'] == candidate['sha256'] and
            current['stat'][2:5] == candidate['stat'][2:5] and current['stat'][6] == 1)


def same_file(a, b):
    return a['sha256'] == b['sha256'] and a['stat'][:5] == b['stat'][:5]


DIR_FSYNC_ERRORS = []
UNKNOWN_TRAILERS = []  # signatures of trailers the trailer path does not recognise
TRAILER_FALLBACKS = []  # (baseline refusal that sent a photo to the trailer path, outcome)
TRAILER_DETAILS = []  # (refusal code, full refusal text) from the trailer path


def sync_directory(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    except OSError as exc:
        # Some FUSE mounts (Android shared storage) do not support fsync on a
        # directory; the rename itself is still atomic. Kept raw in the report.
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF, errno.EPERM, errno.EACCES):
            raise
        DIR_FSYNC_ERRORS.append(dict(path=str(root), error=f'{type(exc).__name__}: {exc}'))
    finally:
        os.close(fd)


def sync_file(path):
    with open(path, 'rb') as stream:
        os.fsync(stream.fileno())


# ---------- old optimizer and single-process lock ---------------------------

def old_optimizer_processes(patterns=OLD_OPTIMIZERS, unreadable=None):
    found = []
    proc = Path('/proc')
    if not proc.is_dir():
        return found
    for d in proc.iterdir():
        if not d.name.isdecimal() or int(d.name) == os.getpid():
            continue
        try:
            argv = (d/'cmdline').read_bytes().split(b'\0')
        except OSError as exc:
            # Process ended or belongs to another app; kept so the check is auditable.
            if unreadable is not None:
                unreadable.append(dict(pid=int(d.name), error=f'{type(exc).__name__}: {exc}'))
            continue
        text = ' '.join(a.decode('utf8', 'replace') for a in argv if a)
        # A running script: an argument whose file name is one of the old optimizers.
        names = [os.path.basename(a.decode('utf8', 'replace')) for a in argv]
        if any(n.startswith(p) and n.endswith('.py') for n in names for p in patterns):
            found.append(dict(pid=int(d.name), cmdline=text))
    return found


def held_old_locks(home):
    held = []
    for rel in OLD_LOCKS:
        path = Path(home)/rel
        if not path.is_file():
            continue
        fd = os.open(path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            held.append(str(path))
        finally:
            os.close(fd)
    return held


def check_old_optimizer(home, patterns=OLD_OPTIMIZERS):
    unreadable = []
    running = old_optimizer_processes(patterns, unreadable)
    locks = held_old_locks(home)
    require(not running and not locks, 'old_optimizer_running', processes=running, held_locks=locks,
            unreadable_processes=unreadable,
            fix='stop it first: bash ~/storage/downloads/stop_media_optimizer.sh, '
                'or python photo_storage_optimizer_v7.py stop-watch')
    return unreadable


@contextmanager
def run_lock(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir/'photo_batch.lock', os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('another_amber_run_active', lock=str(state_dir/'photo_batch.lock')) from None
        yield
    finally:
        os.close(fd)


# ---------- graceful stop ------------------------------------------------------

class StopOnSigint:
    """SIGINT asks a long run to stop between files, never in the middle of one.

    The run then ends as a normal report with stop_reason 'interrupted' (autopilot and the phone job
    runner stop a pass with SIGINT and need the counts). Off the main thread it does nothing."""

    def __init__(self):
        self.requested = False
        self.previous = None

    def __enter__(self):
        try:
            self.previous = signal.signal(signal.SIGINT, lambda *_: setattr(self, 'requested', True))
        except ValueError:
            self.previous = None
        return self

    def __exit__(self, *exc):
        if self.previous is not None:
            signal.signal(signal.SIGINT, self.previous)


# ---------- append-only journal ---------------------------------------------

class Journal:
    """One JSON record per line, fsynced. The last record for a path wins.

    A torn final line (power cut mid-write) is ignored: that transition never
    became durable, and recovery handles the state before it.
    """

    def __init__(self, path, read_only=False):
        self.path = path
        self.read_only = read_only  # dry run: never repair or append
        self.broken = None
        self.rows = {}
        self.total_saved = 0  # every committed record ever written, not only the latest per path
        self.torn_tail = None
        self.torn_saved_at = None
        if path.exists():
            raw = path.read_bytes()
            lines = raw.split(b'\n')
            good = []
            for number, line in enumerate(lines, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    require(number == len(lines), 'journal_corrupt', line=number, path=str(path))
                    self.torn_tail = line
                    continue
                good.append(line)
                self._load(record)
            if read_only:
                pass
            elif self.torn_tail is not None:
                # Keep the raw torn bytes durably for diagnosis before repairing.
                saved = path.with_name(f'{path.name}.torn-{time.strftime("%Y%m%dT%H%M%S")}-{os.getpid()}')
                with saved.open('xb') as stream:
                    stream.write(self.torn_tail)
                    stream.flush()
                    os.fsync(stream.fileno())
                sync_directory(path.parent)
                self.torn_saved_at = str(saved)
                # Rewrite without the torn line (all earlier lines kept) so appends stay parseable.
                tmp = path.with_suffix('.rewrite')
                tmp.write_bytes(b''.join(line+b'\n' for line in good))
                sync_file(tmp)
                os.replace(tmp, path)
                sync_directory(path.parent)
            elif raw and not raw.endswith(b'\n'):
                # A complete last record that lost its newline: terminate it before appending.
                self._append(b'\n')

    def _load(self, record):
        self.rows[record['path']] = record
        if record['state'] == 'committed':
            self.total_saved += record.get('saved_bytes', 0)

    def _append(self, data):
        """Append all of data durably, or raise with the journal rolled back.

        A short or failed write (e.g. storage full) is truncated back to the
        previous end, and the journal refuses further appends this run, so no
        state advances and no rename follows an incomplete record.
        """
        require(not self.read_only, 'journal_read_only')
        require(self.broken is None, 'journal_write_failed', **(self.broken or {}))
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            start = os.fstat(fd).st_size
            try:
                rest = memoryview(data)
                while rest:
                    n = os.write(fd, rest)
                    if n <= 0:
                        raise OSError(errno.EIO, f'os.write wrote {n} of {len(rest)} bytes')
                    rest = rest[n:]
                os.fsync(fd)
            except OSError as exc:
                detail = dict(journal=str(self.path), error=f'{type(exc).__name__}: {exc}',
                              trace=traceback.format_exc(), record=data.decode('utf8', 'replace'))
                try:
                    os.ftruncate(fd, start)
                    os.fsync(fd)
                except OSError as undo:
                    detail['rollback_error'] = f'{type(undo).__name__}: {undo}'
                self.broken = detail
                raise Refused('journal_write_failed', **detail) from exc
        finally:
            os.close(fd)

    def write(self, record):
        record = dict(record, at=time.strftime('%Y-%m-%dT%H:%M:%S%z'))
        self._append(json.dumps(record, sort_keys=True).encode()+b'\n')
        self._load(record)
        return record


# ---------- V7 history (read only) ------------------------------------------

def open_history(db_path):
    if not Path(db_path).is_file():
        return None, 'no_v7_history_file'
    try:
        conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=5)
        conn.execute('SELECT 1 FROM processed LIMIT 1').fetchall()
        return conn, None
    except sqlite3.Error as exc:
        return None, f'v7_history_unreadable: {type(exc).__name__}: {exc}'


def history_label(conn, path, size, mtime_ns):
    """How the old V7 optimizer left this file. Never writes or resets history."""
    if conn is None:
        return 'no_v7_record'
    for key in dict.fromkeys((str(path), os.path.realpath(path))):
        row = conn.execute('SELECT bytes,mtime_ns,outcome FROM processed WHERE path=?',
                           (key,)).fetchone()
        if row:
            break
    else:
        return 'no_v7_record'
    if (row[0], row[1]) != (size, mtime_ns):
        return 'v7_record_outdated'
    if row[2].startswith('compressed'):
        return 'already_compressed_by_v7'
    return 'skipped_earlier_by_v7'


# ---------- compiler helper cache -------------------------------------------

@contextmanager
def cached_helpers():
    """Compile the libjpeg helpers once per run instead of once per photo."""
    original = codec.compile_helper
    cache = {}
    with tempfile.TemporaryDirectory(prefix='amber-helpers-') as name:
        def compile_once(helper, _directory):
            if helper not in cache:
                cache[helper] = original(helper, Path(name))
            return cache[helper]
        codec.compile_helper = compile_once
        try:
            yield
        finally:
            codec.compile_helper = original


# ---------- recovery --------------------------------------------------------

def recover(journal):
    """Reconcile every unfinished record left by an interrupted run."""
    outcome = dict(finished=0, reset=0, abandoned=[])
    for path_s, row in list(journal.rows.items()):
        if row['state'] not in ('preparing', 'prepared'):
            continue
        source, candidate = Path(path_s), Path(row['candidate'])
        cand_exists = os.path.lexists(candidate)
        try:
            current = binding(source) if os.path.lexists(source) else None
        except (OSError, codec.PreviewError) as exc:
            current = dict(error=f'{type(exc).__name__}: {exc}')
        if row['state'] == 'preparing':
            # The rename only ever follows a durable 'prepared' record, so the source is untouched.
            if cand_exists:
                os.unlink(candidate)
                sync_directory(candidate.parent)
            journal.write(dict(path=path_s, state='reset', reason='interrupted_before_prepared'))
            outcome['reset'] += 1
            continue
        if not cand_exists and current and 'sha256' in current and relocated(current, row['new']):
            try:
                commit(journal, row, source)
            except codec.PreviewError as exc:
                # The new file is in place and verified by content; only the final check failed.
                # Record it instead of stopping every later run (phone 2026-12-08).
                record = journal.write(dict(path=path_s, state='abandoned', reason=f'commit_failed: {exc}',
                                            old=row['old'], new=row['new'], current=current,
                                            error=f'{type(exc).__name__}: {exc}', trace=traceback.format_exc(),
                                            detail=getattr(exc, 'detail', None)))
                outcome['abandoned'].append(dict(path=path_s, reason=record['reason'], current=current))
                continue
            outcome['finished'] += 1
            continue
        if cand_exists:
            cand = binding(candidate)
            require(cand['sha256'] == row['new']['sha256'], 'unknown_file_at_candidate_path',
                    candidate=str(candidate), found=cand, expected=row['new'])
            os.unlink(candidate)
            sync_directory(candidate.parent)
            if current and current.get('sha256') == row['old']['sha256']:
                journal.write(dict(path=path_s, state='reset', reason='interrupted_before_rename'))
                outcome['reset'] += 1
                continue
            reason = 'source_changed_while_interrupted'
        else:
            reason = ('candidate_missing_source_unchanged'
                      if current and current.get('sha256') == row['old']['sha256'] else
                      'ambiguous_after_interrupt')
        record = journal.write(dict(path=path_s, state='abandoned', reason=reason,
                                    old=row['old'], new=row['new'], current=current))
        outcome['abandoned'].append(dict(path=path_s, reason=reason, current=record['current']))
    return outcome


def pending_recovery(journal):
    """Dry run: list what --apply would recover, touching nothing."""
    pending = [dict(path=p, state=r['state'], candidate=r.get('candidate'))
               for p, r in journal.rows.items() if r['state'] in ('preparing', 'prepared')]
    return dict(finished=0, reset=0, abandoned=[], pending=pending,
                note='an earlier --apply run was interrupted; the next --apply run finishes it' if pending else None)


def commit(journal, row, source):
    os.utime(source, ns=(row['atime_ns'], row['old']['stat'][4]))
    sync_file(source)
    sync_directory(source.parent)
    final = binding(source)
    require(relocated(final, row['new']), 'ambiguous_replacement', path=str(source),
            final=final, expected=row['new'])
    saved = row['old']['stat'][2] - final['stat'][2]
    return journal.write(dict(path=str(source), state='committed', old=row['old'], new=row['new'],
                              final=final, saved_bytes=saved, kind=row.get('kind'),
                              history=row.get('history'), method=row.get('method'),
                              baseline_refusal=row.get('baseline_refusal')))


# ---------- main loop -------------------------------------------------------

def run(archive, folder, *, apply=False, state_dir=None, home=None, min_mb=0.0, ai_folders=(),
        limit=0, min_free_bytes=256*MIB, old_patterns=OLD_OPTIMIZERS, interrupt=None, status=None):
    home = Path(home or Path.home())
    state_dir = Path(state_dir or home/'.local/share/amber')
    folder = Path(folder).absolute()
    require(folder.is_dir() and not folder.is_symlink() and folder != Path('/'), 'invalid_folder',
            folder=str(folder))
    temp_root = Path(tempfile.gettempdir()).resolve()
    require(not temp_root.is_relative_to(folder.resolve()), 'scratch_inside_folder', tmp=str(temp_root))
    require(interrupt in (None, 'after_preparing', 'before_rename', 'after_rename'), 'invalid_interrupt')
    base = adapter.load_baseline(archive, 'v7')
    require(shutil.which('cc') is not None, 'missing_compiler', fix='pkg install clang libjpeg-turbo')
    unreadable_processes = check_old_optimizer(home, old_patterns)
    ai_dirs = [Path(p).absolute() for p in ai_folders]
    started = time.monotonic()
    UNKNOWN_TRAILERS.clear()
    TRAILER_FALLBACKS.clear()
    TRAILER_DETAILS.clear()
    with run_lock(state_dir), cached_helpers():
        status and status.started()
        journal = Journal(state_dir/'photo_journal.jsonl', read_only=not apply)
        # Recovery writes (removes candidates, finishes renames): only with --apply.
        recovered = recover(journal) if apply else pending_recovery(journal)
        if journal.torn_tail is not None:
            recovered['torn_journal_tail'] = dict(saved_at=journal.torn_saved_at,
                                                  raw=journal.torn_tail.decode('utf8', 'replace'))
        history, history_note = open_history(home/V7_DB)
        report = dict(mode='apply' if apply else 'dry_run', folder=str(folder),
                      floors=dict(ordinary_percent=ORDINARY_FLOOR*100, ai_percent=AI_FLOOR*100),
                      recovered=recovered, history_note=history_note, files_seen=0, jpeg_checked=0,
                      replaced=0, would_replace=0, reclaimed_bytes=0, would_reclaim_bytes=0,
                      jpeg_bytes_checked=0, already_done_by_amber=0, already_checked_by_amber=0,
                      skip_reasons_from_earlier_runs={}, reasons={}, by_history={},
                      failures=[], stop_reason='complete',
                      unreadable_processes_during_old_optimizer_check=unreadable_processes)

        def tally(label, reason, saved=0):
            report['reasons'][reason] = report['reasons'].get(reason, 0)+1
            h = report['by_history'].setdefault(label, dict(count=0, shrunk=0, saved_bytes=0, reasons={}))
            h['count'] += 1
            h['reasons'][reason] = h['reasons'].get(reason, 0)+1
            if saved:
                h['shrunk'] += 1
                h['saved_bytes'] += saved

        for entry in entries(folder):
            if limit and report['jpeg_checked'] >= limit:
                report['stop_reason'] = 'limit'
                break
            if entry.name.startswith(CANDIDATE_PREFIX):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                report['failures'].append(dict(path=entry.path, error=f'{type(exc).__name__}: {exc}'))
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            report['files_seen'] += 1
            path = Path(entry.path)
            kind = base.kind(path, info.st_size, ai_dirs, min_mb*1_000_000)
            if not kind or kind[0] != 'jpeg':
                continue
            label = history_label(history, path, info.st_size, info.st_mtime_ns)
            done = journal.rows.get(str(path))
            if done and done['state'] == 'committed' and fields(info)[:5] == done['final']['stat'][:5]:
                report['already_done_by_amber'] += 1
                continue
            if (done and done['state'] == 'skipped' and done.get('old') and
                    done.get('rules') == SKIP_RULES and fields(info)[:5] == done['old']['stat'][:5]):
                # Unchanged since AMBER last checked it: same answer, no need to re-encode.
                report['already_checked_by_amber'] += 1
                report['skip_reasons_from_earlier_runs'][done['reason']] = (
                    report['skip_reasons_from_earlier_runs'].get(done['reason'], 0)+1)
                continue
            report['jpeg_checked'] += 1
            report['jpeg_bytes_checked'] += info.st_size
            free = min(shutil.disk_usage(folder).free, shutil.disk_usage(temp_root).free)
            if free < min_free_bytes + 4*info.st_size:
                report['stop_reason'] = 'low_space'
                report['low_space'] = dict(free_bytes=free, needed_bytes=min_free_bytes+4*info.st_size,
                                           at=str(path))
                break
            try:
                saved = (process(archive, journal, path, kind, label, ai_dirs, interrupt=interrupt) if apply else
                         measure(archive, path, kind, ai_dirs, min_mb))
            except (OSError, ValueError, subprocess.SubprocessError, Image.DecompressionBombError) as exc:
                # Per-photo refusal (e.g. a 200 MP photo over Pillow's pixel limit); the run continues.
                if isinstance(exc, Refused):
                    raise
                reason = str(exc) if isinstance(exc, codec.PreviewError) else f'{type(exc).__name__}: {exc}'
                report['failures'].append(dict(path=str(path), reason=reason,
                                               error=f'{type(exc).__name__}: {exc}',
                                               trace=traceback.format_exc(), **process_output(exc)))
                tally(label, reason)
                continue
            reason, amount = saved
            tally(label, reason, amount)
            if amount:
                key = ('replaced', 'reclaimed_bytes') if apply else ('would_replace', 'would_reclaim_bytes')
                report[key[0]] += 1
                report[key[1]] += amount
            if status:
                status.progress(jpeg_checked=report['jpeg_checked'], replaced=report['replaced'],
                                would_replace=report['would_replace'], reclaimed_bytes=report['reclaimed_bytes'],
                                would_reclaim_bytes=report['would_reclaim_bytes'], files_seen=report['files_seen'])
        report['total_reclaimed_by_amber_bytes'] = journal.total_saved
        # Every occurrence, distinct by error text, with its count.
        seen = {}
        for e in DIR_FSYNC_ERRORS:
            seen.setdefault(e['error'], dict(e, count=0))['count'] += 1
        report['directory_fsync_unsupported'] = list(seen.values())
        groups = {}
        for u in UNKNOWN_TRAILERS:
            g = groups.setdefault(u['signature'], dict(signature=u['signature'], count=0, bytes=0))
            g['count'] += 1
            g['bytes'] += u['bytes']
        report['unknown_trailer_signatures'] = sorted(groups.values(), key=lambda g: -g['count'])
        fallbacks = {}
        for refusal, outcome in TRAILER_FALLBACKS:
            key = (refusal, outcome)
            fallbacks.setdefault(key, dict(baseline_refusal=refusal, outcome=outcome, count=0))['count'] += 1
        report['trailer_fallbacks'] = sorted(fallbacks.values(), key=lambda g: -g['count'])
        # Every distinct full refusal text per code, with its count.
        refusals = {}
        for code, text in TRAILER_DETAILS:
            g = refusals.setdefault(code, dict(code=code, count=0, texts={}))
            g['count'] += 1
            g['texts'][text] = g['texts'].get(text, 0) + 1
        report['trailer_refusals'] = sorted(refusals.values(), key=lambda g: -g['count'])
        report['elapsed_seconds'] = round(time.monotonic()-started, 1)
        report['status'] = 'ok' if not report['failures'] else 'ok_with_failures'
        return report


def process_output(exc):
    """Captured stdout/stderr of a failed compiler or encoder run, in full."""
    out = {}
    for key in ('stdout', 'stderr'):
        value = getattr(exc, key, None)
        if value:
            out[key] = value.decode('utf8', 'replace') if isinstance(value, bytes) else str(value)
    return out


# Skip reasons where a trailer-preserving attempt cannot help: nothing structural refused it.
NOT_STRUCTURAL = ('no_savings', 'savings_below_baseline_threshold', 'baseline_ineligible', 'source_changed')


# Refusals caused by the device setup (a missing or failing tool), not by the photo. They
# are journaled without SKIP_RULES, so the next run checks the photo again once fixed.
ENVIRONMENT_REFUSALS = ('missing_jpegtran', 'jpegtran', 'coefficient_check_failed')


def skip_rules(refusal_text):
    code = re.match(r'[a-z_0-9]*', refusal_text or '').group()
    return None if code in ENVIRONMENT_REFUSALS else SKIP_RULES


def comparator():
    return codec.compile_helper('jpeg_compare', Path(tempfile.gettempdir()))


def trailer_attempt(path, is_ai, refused_reason):
    """Owner decision 2026-12-05: retry a structurally refused photo keeping its trailer.

    Returns (reason, candidate bytes or None). The baseline refusal that sent the photo
    here is kept in every outcome: in the reason when the trailer path also refuses, and
    in TRAILER_FALLBACKS (report) and the journal's baseline_refusal field when it succeeds.
    """
    original = codec.read_source(path)
    try:
        candidate, kind = trailer.build(original, comparator())
    except codec.PreviewError as exc:
        # Reason keys use the refusal code so the report groups; the full text (offsets,
        # sizes, subprocess output) goes to the journal row and the report's trailer_refusals.
        text = str(exc)
        code = re.match(r'[a-z_0-9]*', text).group() or text
        detail = dict(trailer_refusal=text)
        if getattr(exc, 'signature', None):
            UNKNOWN_TRAILERS.append(dict(signature=exc.signature, bytes=len(original)))
            detail['trailer_signature'] = exc.signature
        TRAILER_DETAILS.append((code, text))
        outcome = f'trailer_path: {code}'
        TRAILER_FALLBACKS.append((refused_reason, outcome))
        return f'{refused_reason}; {outcome}', None, detail
    floor = AI_FLOOR if is_ai else ORDINARY_FLOOR
    saved = len(original) - len(candidate)
    if saved <= 0 or saved < len(original)*floor:
        TRAILER_FALLBACKS.append((refused_reason, 'trailer_path: savings_below_floor'))
        return f'{refused_reason}; trailer_path: savings_below_floor', None, {}
    TRAILER_FALLBACKS.append((refused_reason, f'lossless_kept_trailer:{kind}'))
    return f'lossless_kept_trailer:{kind}', candidate, {}


def measure(archive, path, kind, ai_dirs, min_mb):
    """Dry run: build the candidate in private scratch only, measure, discard."""
    with tempfile.TemporaryDirectory(prefix='amber-dry-') as name:
        result = adapter.preview(archive, path, Path(name)/'candidate.jpg', min_mb=min_mb,
                                 jpeg_saving=ORDINARY_FLOOR, ai_saving=AI_FLOOR,
                                 ai_folders=ai_dirs)
    if result['status'] == 'candidate_created':
        return 'lossless', result['candidate_savings_bytes']
    if result['reason'] in NOT_STRUCTURAL:
        return result['reason'], 0
    reason, candidate, _ = trailer_attempt(path, kind[1], result['reason'])
    return reason, (result['original_bytes'] - len(candidate)) if candidate else 0


def process(archive, journal, path, kind, label, ai_dirs, *, interrupt=None):
    old = binding(path)
    atime = path.lstat().st_atime_ns
    candidate = candidate_path(path)
    row = journal.write(dict(path=str(path), state='preparing', candidate=str(candidate), old=old,
                             atime_ns=atime, kind=kind[0] + ('/ai' if kind[1] else ''), history=label))
    if interrupt == 'after_preparing':
        os._exit(75)
    try:
        # min_mb=0: the size threshold was already applied when the file was selected.
        result = adapter.preview(archive, path, candidate, min_mb=0, jpeg_saving=ORDINARY_FLOOR,
                                 ai_saving=AI_FLOOR, ai_folders=ai_dirs)
    except BaseException as exc:
        if os.path.lexists(candidate):
            os.unlink(candidate)
        journal.write(dict(path=str(path), state='reset', reason='preview_raised',
                           error=f'{type(exc).__name__}: {exc}', trace=traceback.format_exc(),
                           **process_output(exc)))
        raise
    method, baseline_refusal, detail = 'lossless', None, {}
    if result['status'] != 'candidate_created' and result['reason'] not in NOT_STRUCTURAL:
        baseline_refusal = result['reason']
        try:
            method, data, detail = trailer_attempt(path, kind[1], result['reason'])
            if data is not None:
                with candidate.open('xb') as stream:
                    stream.write(data)
                result = dict(status='candidate_created')
            else:
                result = dict(status='skipped', reason=method)
        except BaseException as exc:
            if os.path.lexists(candidate):
                os.unlink(candidate)
            journal.write(dict(path=str(path), state='reset', reason='trailer_attempt_raised',
                               error=f'{type(exc).__name__}: {exc}', trace=traceback.format_exc(),
                               **process_output(exc)))
            raise
    if result['status'] != 'candidate_created':
        journal.write(dict(path=str(path), state='skipped', reason=result['reason'], old=old,
                           history=label, rules=skip_rules(detail.get('trailer_refusal')),
                           baseline_refusal=baseline_refusal, **detail))
        return result['reason'], 0
    try:
        new = keep_attributes(candidate, old, atime)
    except BaseException as exc:
        os.unlink(candidate)
        journal.write(dict(path=str(path), state='reset', reason='candidate_setup_failed',
                           error=f'{type(exc).__name__}: {exc}', trace=traceback.format_exc()))
        raise
    row = journal.write(dict(row, state='prepared', new=new, method=method, baseline_refusal=baseline_refusal))
    # Last checks immediately before the swap: full hash of the source, pixels, metadata, coefficients.
    try:
        source_bytes, cand_bytes = codec.read_source(path), codec.read_source(candidate)
        codec.require(hashlib.sha256(source_bytes).hexdigest() == old['sha256'] and
                      same_file(binding(path), old), 'source_changed_before_replace')
        codec.require(hashlib.sha256(cand_bytes).hexdigest() == new['sha256'], 'candidate_changed')
        if method == 'lossless':
            codec.validate_pair(source_bytes, cand_bytes)
        else:
            trailer.verify(source_bytes, cand_bytes, comparator())
        floor = AI_FLOOR if kind[1] else ORDINARY_FLOOR
        saved = old['stat'][2]-new['stat'][2]
        codec.require(saved > 0 and saved >= old['stat'][2]*floor, 'savings_below_floor')
        # Validation takes a while: bind the source again (full hash) right before the swap.
        codec.require(binding(path) == old, 'source_changed_before_replace')
        codec.require(binding(candidate) == new, 'candidate_changed')
    except codec.PreviewError as exc:
        os.unlink(candidate)
        sync_directory(path.parent)
        journal.write(dict(path=str(path), state='skipped', reason=str(exc), old=old, history=label,
                           rules=skip_rules(str(exc)), baseline_refusal=baseline_refusal))
        return str(exc), 0
    if interrupt == 'before_rename':
        os._exit(73)
    os.replace(candidate, path)
    sync_directory(path.parent)
    if interrupt == 'after_rename':
        os._exit(74)
    record = commit(journal, row, path)
    return method, record['saved_bytes']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--baseline', required=True, help='exact owner AMBER_baseline.zip')
    parser.add_argument('folder', help='photo folder to shrink, e.g. /storage/emulated/0/DCIM/Camera')
    parser.add_argument('--apply', action='store_true', help='really replace photos (default: dry run)')
    parser.add_argument('--limit', type=int, default=0, help='stop after this many JPEGs (0 = no limit)')
    # Owner decision 2026-12-04 (amber#48): lossless shrinking covers all sizes; V7's 6 MB rule
    # was for its lossy re-encode. --min-mb 6 restores it.
    parser.add_argument('--min-mb', type=float, default=0.0, help='minimum size in MB for ordinary photos (default: all sizes)')
    parser.add_argument('--ai-folder', action='append', default=[])
    parser.add_argument('--min-free-bytes', type=int, default=256*MIB)
    parser.add_argument('--state-dir', help='journal and lock folder (default ~/.local/share/amber)')
    parser.add_argument('--interrupt', choices=('after_preparing', 'before_rename', 'after_rename'),
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    status = job_status.JobStatus(args.state_dir, 'photo_batch', 'photo_batch', 'apply' if args.apply else 'dry_run')
    try:
        report = run(args.baseline, args.folder, apply=args.apply, state_dir=args.state_dir,
                     min_mb=args.min_mb, ai_folders=args.ai_folder, limit=args.limit,
                     min_free_bytes=args.min_free_bytes, interrupt=args.interrupt, status=status)
    except Refused as exc:
        status.refused(str(exc), str(exc), exc.detail)
        print(json.dumps(dict(status='refused', reason=str(exc), **exc.detail), indent=2, sort_keys=True))
        return 2
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        status.crashed(exc)
        traceback.print_exc(file=sys.stderr)
        print(json.dumps(dict(status='refused', reason=str(exc) if isinstance(exc, codec.PreviewError)
                              else f'{type(exc).__name__}: {exc}', error_type=type(exc).__name__,
                              error=str(exc), trace=traceback.format_exc(), **process_output(exc)),
                         indent=2, sort_keys=True))
        return 2
    status.finish(report, report_file='stdout of this run (the JSON printed above the summary)')
    print(json.dumps(report, indent=2, sort_keys=True))
    mb = (report['reclaimed_bytes'] if args.apply else report['would_reclaim_bytes'])/1e6
    verb = 'Reclaimed' if args.apply else 'Dry run: --apply would reclaim'
    print(f"\n{verb} {mb:.1f} MB from {report['replaced'] if args.apply else report['would_replace']} "
          f"photos ({report['jpeg_checked']} checked). AMBER total so far: "
          f"{report['total_reclaimed_by_amber_bytes']/1e6:.1f} MB.", file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
