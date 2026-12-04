"""Video R2 replacement canary: generated clips in a tool-created workspace ONLY.

`init` makes a fresh workspace (a new folder inside --scratch) and generates its own
H.264 clips with ffmpeg: an ordinary clip, a portrait clip (display matrix), an
already-HEVC clip and a 10-bit clip. `run` re-encodes each eligible clip with the
#49/#54 preview encoder and verification, then swaps it in with a same-directory
atomic rename under a durable journal, counting reclaimed bytes exactly once.
`recover` reconciles an interrupted run without encoding anything new.

It never accepts an existing media folder: `run` and `recover` refuse any folder that
`init` did not create (name prefix, journal bound to the folder and its lock file).
Not an approved production workflow; real videos stay untouched (amber#55).
"""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import traceback

try:
    from . import video_preview as vp
except ImportError:
    import video_preview as vp

MIB = 1024 * 1024
PREFIX = 'amber-video-canary-'
VERSION = 1
MIN_SAVING = 0.25  # baseline video_storage_optimizer floor, unchanged
CLIPS = ('ordinary.mp4', 'portrait.mp4', 'already_hevc.mp4', 'protected_10bit.mp4')
OWN_FILES = {'journal.json', 'batch.lock'}
STATES = ('pending', 'preparing', 'prepared', 'committed', 'rejected', 'abandoned')
CANDIDATE_SUFFIX = '.amber-candidate.mp4'


class Refused(Exception):
    """Whole-run stop with a specific reason and the raw state that caused it."""

    def __init__(self, reason, **detail):
        super().__init__(reason)
        self.detail = detail


def require(ok, reason, **detail):
    if not ok:
        raise Refused(reason, **detail)


# ---------- identity --------------------------------------------------------

def fields(s):
    return [s.st_dev, s.st_ino, s.st_size, stat.S_IMODE(s.st_mode), s.st_mtime_ns,
            s.st_ctime_ns, s.st_nlink]


def binding(path):
    """Stat plus full SHA256; refuses if the file changes while it is hashed."""
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_ino > 0,
            'ambiguous_file', path=path.name, stat=fields(before))
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(MIB), b''):
            h.update(block)
    after = path.lstat()
    require(fields(before) == fields(after), 'file_changed_while_hashing', path=path.name,
            before=fields(before), after=fields(after))
    return dict(stat=fields(after), sha256=h.hexdigest())


def relocated(current, candidate):
    """A rename keeps content, size, mode and mtime; inode is the candidate's, ctime may move."""
    return (current['sha256'] == candidate['sha256'] and
            current['stat'][:5] == candidate['stat'][:5] and current['stat'][6] == 1)


def sync_file(path):
    with path.open('rb') as stream:
        os.fsync(stream.fileno())


def sync_directory(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def folder_id(root):
    s = root.lstat()
    require(stat.S_ISDIR(s.st_mode), 'workspace_changed', stat=fields(s))
    return [s.st_dev, s.st_ino]


# ---------- workspace and journal -------------------------------------------

def generate(path, *, portrait=False, vcodec=('libx264', '-crf', '2', '-pix_fmt', 'yuv420p')):
    """A 6 s 320x240 30 fps test pattern with AAC audio; portrait gets a 90 degree matrix."""
    body = ['-f', 'lavfi', '-i', 'testsrc=s=320x240:r=30:d=6', '-f', 'lavfi', '-i',
            'sine=f=440:d=6', '-c:a', 'aac', '-shortest', '-c:v', *vcodec]
    if 'libx265' in vcodec:
        body += ['-tag:v', 'hvc1', '-x265-params', 'log-level=error']
    if not portrait:
        ok, err, _ = vp.run(['ffmpeg', '-nostdin', '-v', 'error', *body, '-f', 'mp4', str(path)], 300)
        require(ok, 'fixture_generation_failed', clip=path.name, ffmpeg=err)
        return
    plain = path.with_name('.landscape-' + path.name)
    generate(plain)
    ok, err, _ = vp.run(['ffmpeg', '-nostdin', '-v', 'error', '-display_rotation', '90', '-i',
                         str(plain), '-c', 'copy', '-f', 'mp4', str(path)], 300)
    plain.unlink()
    require(ok, 'fixture_generation_failed', clip=path.name, ffmpeg=err)


def save(root, journal):
    require(folder_id(root) == journal['folder'], 'workspace_changed')
    pending = root / 'journal.next'
    with pending.open('x', encoding='utf8') as stream:
        json.dump(journal, stream, sort_keys=True, indent=1)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(pending, root / 'journal.json')
    sync_directory(root)


def init(scratch, *, min_free_bytes=64 * MIB):
    """Create a new workspace and its clips. Returns the workspace path (local only)."""
    for tool in ('ffmpeg', 'ffprobe'):
        require(shutil.which(tool), 'missing_dependency', tool=tool, fix='pkg install ffmpeg')
    scratch = Path(scratch).absolute()
    require(scratch.is_dir() and not scratch.is_symlink() and scratch != Path('/'),
            'invalid_scratch', is_dir=scratch.is_dir(), is_symlink=scratch.is_symlink())
    free = shutil.disk_usage(scratch).free
    require(free >= min_free_bytes + 16 * MIB, 'low_space', free_bytes=free,
            needed_bytes=min_free_bytes + 16 * MIB)
    root = Path(tempfile.mkdtemp(prefix=PREFIX, dir=scratch))
    with (root / 'batch.lock').open('xb') as stream:
        os.fsync(stream.fileno())
    generate(root / 'ordinary.mp4')
    generate(root / 'portrait.mp4', portrait=True)
    generate(root / 'already_hevc.mp4', vcodec=('libx265', '-crf', '20', '-pix_fmt', 'yuv420p'))
    generate(root / 'protected_10bit.mp4', vcodec=('libx264', '-crf', '2', '-pix_fmt', 'yuv420p10le'))
    journal = dict(version=VERSION, folder=folder_id(root), lock=binding(root / 'batch.lock'),
                   clips={}, reclaimed_bytes=0)
    for name in CLIPS:
        path = root / name
        os.utime(path, ns=(1700000000000000000, 1700000001000000000))
        sync_file(path)
        journal['clips'][name] = dict(state='pending', old=binding(path),
                                      atime_ns=1700000000000000000)
    save(root, journal)
    sync_directory(scratch)
    return root


@contextmanager
def locked(workspace):
    """Open a workspace init created; anything else is refused before any write."""
    root = Path(workspace).absolute()
    require(root.name.startswith(PREFIX) and root.is_dir() and not root.is_symlink() and
            (root / 'journal.json').is_file() and (root / 'batch.lock').is_file(),
            'not_a_canary_workspace', name=root.name, is_dir=root.is_dir(),
            has_journal=(root / 'journal.json').is_file())
    fd = os.open(root / 'batch.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('another_canary_run_active') from None
        require(not os.path.lexists(root / 'journal.next'), 'unfinished_journal_write')
        journal = json.loads((root / 'journal.json').read_text(encoding='utf8'))
        require(journal.get('version') == VERSION and journal.get('folder') == folder_id(root) and
                binding(root / 'batch.lock') == journal.get('lock') and
                os.fstat(fd).st_ino == journal['lock']['stat'][1] and
                set(journal.get('clips', {})) == set(CLIPS), 'not_a_canary_workspace',
                reason_detail='journal not bound to this folder and lock file')
        for name, row in journal['clips'].items():
            require(row.get('state') in STATES, 'invalid_journal', clip=name, row=row)
        yield root, journal
    finally:
        os.close(fd)


def candidate_path(root, name):
    return root / ('.' + name + CANDIDATE_SUFFIX)


def unknown_files(root):
    """Files init did not create: rejected as unknown lineage and never touched."""
    known = set(CLIPS) | OWN_FILES | {candidate_path(root, n).name for n in CLIPS}
    return sorted(p.name for p in root.iterdir() if p.name not in known)


# ---------- recovery --------------------------------------------------------

def current(path):
    if not os.path.lexists(path):
        return None
    try:
        return binding(path)
    except (Refused, OSError) as exc:
        return dict(error=f'{type(exc).__name__}: {exc}', detail=getattr(exc, 'detail', None))


def commit(root, journal, name):
    """The rename has happened: restore timestamps, prove the new file, count bytes once."""
    row = journal['clips'][name]
    source = root / name
    require(not os.path.lexists(candidate_path(root, name)), 'ambiguous_replacement', clip=name,
            why='candidate still present after rename')
    os.utime(source, ns=(row['atime_ns'], row['old']['stat'][4]))
    sync_file(source)
    sync_directory(root)
    final = binding(source)
    require(relocated(final, row['new']), 'ambiguous_replacement', clip=name, final=final,
            expected=row['new'])
    saved = row['old']['stat'][2] - final['stat'][2]
    row.update(state='committed', final=final, saved_bytes=saved)
    journal['reclaimed_bytes'] += saved
    save(root, journal)
    return saved


def reconcile(root, journal, report):
    """Finish or roll back unfinished records. Never encodes; never touches a changed source."""
    for name in CLIPS:
        row = journal['clips'][name]
        source, cand = root / name, candidate_path(root, name)
        src_now = current(source)
        if row['state'] == 'preparing':
            # Killed while encoding: the source was never renamed over (only 'prepared' allows it).
            if os.path.lexists(cand):
                cand.unlink()
                sync_directory(root)
            if src_now == row['old']:
                row['state'] = 'pending'
                report['recovered'].append(dict(clip=name, action='reset_interrupted_encode'))
            else:
                row.update(state='abandoned', reason='source_changed_while_interrupted',
                           current=src_now)
                report['recovered'].append(dict(clip=name, action='abandoned',
                                                reason=row['reason']))
            save(root, journal)
        elif row['state'] == 'prepared':
            cand_now = current(cand)
            if cand_now is None and src_now and 'sha256' in src_now and relocated(src_now, row['new']):
                report['reclaimed_this_run'] += commit(root, journal, name)
                report['recovered'].append(dict(clip=name, action='committed_after_rename'))
            elif cand_now == row['new'] and src_now == row['old']:
                report['recovered'].append(dict(clip=name, action='resume_before_rename'))
            elif cand_now == row['new']:
                # The source changed while we were down: keep it as it is, drop our candidate.
                cand.unlink()
                sync_directory(root)
                row.update(state='abandoned', reason='source_changed_while_interrupted',
                           current=src_now)
                save(root, journal)
                report['recovered'].append(dict(clip=name, action='abandoned', reason=row['reason']))
            else:
                raise Refused('ambiguous_state', clip=name, source=src_now, candidate=cand_now,
                              expected_old=row['old'], expected_new=row['new'])
        elif row['state'] == 'committed':
            require(src_now == row['final'] or (src_now and 'sha256' in src_now and
                                                relocated(src_now, row['final'])),
                    'committed_clip_changed', clip=name, current=src_now, final=row['final'])
            require(not os.path.lexists(cand), 'ambiguous_state', clip=name,
                    why='candidate present for committed clip')


# ---------- one clip --------------------------------------------------------

def prepare(root, journal, name, report, timeout):
    """Encode and verify a candidate next to the source; durable 'prepared' on success."""
    row = journal['clips'][name]
    source, cand = root / name, candidate_path(root, name)
    info = source.stat(follow_symlinks=False)
    now = binding(source)
    if now != row['old']:
        row.update(state='rejected', reason='source_changed_before_encode', current=now)
        save(root, journal)
        return False
    details, why = vp.eligibility(source, info.st_size, 0)
    if not details:
        row.update(state='rejected', reason=why)
        save(root, journal)
        return False
    row.update(state='preparing', candidate=cand.name)
    save(root, journal)
    if report['interrupt'] == 'during_encode':
        os._exit(75)
    report['encoded_this_run'] += 1
    # measure() cleans up work/sample.mp4: give it its own folder so no workspace file
    # (e.g. an unknown-lineage sample.mp4) can be removed. The candidate stays next to the source.
    with tempfile.TemporaryDirectory(prefix='amber-video-measure-') as work:
        result = vp.measure(source, Path(work), details, info, timeout, MIN_SAVING, None, keep=cand)
    if result['reason'] != 'verified':
        row.update(state='rejected', reason=result['reason'], measured=result)
        save(root, journal)
        return False
    os.chmod(cand, row['old']['stat'][3])
    os.utime(cand, ns=(row['atime_ns'], row['old']['stat'][4]))
    sync_file(cand)
    sync_directory(root)
    new = binding(cand)
    row.update(state='prepared', new=new, measured=result,
               rotation=details['rotation'] or 0)
    save(root, journal)
    return True


def replace(root, journal, name, report, timeout):
    """Fresh identity, full hashes and verification immediately before the atomic rename."""
    row = journal['clips'][name]
    source, cand = root / name, candidate_path(root, name)
    src_now, cand_now = binding(source), binding(cand)
    problem = None
    if src_now != row['old']:
        problem = 'source_changed_before_replace'
    elif cand_now != row['new']:
        problem = 'candidate_changed_before_replace'
    elif row['old']['stat'][2] - row['new']['stat'][2] < MIN_SAVING * row['old']['stat'][2]:
        problem = (f"savings_below_floor:{row['old']['stat'][2]}->{row['new']['stat'][2]}"
                   f" (floor {MIN_SAVING:.0%})")
    else:
        details, why = vp.eligibility(source, src_now['stat'][2], 0)
        problem = None if details else 'no_longer_eligible:' + why
        if details:
            check = vp.verify(source, cand, details, timeout)
            problem = None if check == 'ok' else 'verify-failed:' + check
    if not problem and (binding(source) != row['old'] or binding(cand) != row['new']):
        problem = 'source_or_candidate_changed_during_final_check'
    if problem:
        cand.unlink()
        sync_directory(root)
        row.update(state='abandoned', reason=problem, current=current(source))
        save(root, journal)
        return 0
    if report['interrupt'] == 'before_rename':
        os._exit(73)
    os.replace(cand, source)
    sync_directory(root)
    if report['interrupt'] == 'after_rename':
        os._exit(74)
    return commit(root, journal, name)


# ---------- runs ------------------------------------------------------------

def summary(journal, report):
    clips = {}
    for name, row in journal['clips'].items():
        entry = dict(state=row['state'])
        for key in ('reason', 'saved_bytes', 'rotation'):
            if key in row:
                entry[key] = row[key]
        entry['input_bytes'] = row['old']['stat'][2]
        if 'new' in row:
            entry['candidate_bytes'] = row['new']['stat'][2]
        clips[name] = entry
    report.update(clips=clips, reclaimed_bytes=journal['reclaimed_bytes'],
                  committed_count=sum(r['state'] == 'committed' for r in journal['clips'].values()),
                  disposable_only=True, actual_library_reclaimed_bytes=0,
                  replacement_authorized=False)
    report.pop('interrupt', None)
    return report


def new_report(interrupt=None):
    return dict(status='ok', stop_reason='complete', recovered=[], reclaimed_this_run=0,
                encoded_this_run=0, interrupt=interrupt)


def recover(workspace):
    with locked(workspace) as (root, journal):
        report = new_report()
        reconcile(root, journal, report)
        report['unknown_lineage'] = unknown_files(root)
        return summary(journal, report)


def run(workspace, *, min_free_bytes=64 * MIB, encode_timeout=600, interrupt=None):
    require(interrupt in (None, 'during_encode', 'before_rename', 'after_rename'),
            'invalid_interrupt', interrupt=interrupt)
    for tool in ('ffmpeg', 'ffprobe'):
        require(shutil.which(tool), 'missing_dependency', tool=tool, fix='pkg install ffmpeg')
    with locked(workspace) as (root, journal):
        report = new_report(interrupt)
        reconcile(root, journal, report)
        report['unknown_lineage'] = unknown_files(root)
        for name in CLIPS:
            row = journal['clips'][name]
            if row['state'] not in ('pending', 'prepared'):
                continue
            size = row['old']['stat'][2]
            free = shutil.disk_usage(root).free
            if free < min_free_bytes + 2 * size:
                report.update(stop_reason='low_space', low_space=dict(
                    free_bytes=free, needed_bytes=min_free_bytes + 2 * size, at=name))
                break
            if row['state'] == 'pending':
                if not prepare(root, journal, name, report, encode_timeout):
                    continue
            report['reclaimed_this_run'] += replace(root, journal, name, report, encode_timeout)
        return summary(journal, report)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    start = sub.add_parser('init', help='create a new workspace with generated clips')
    start.add_argument('--scratch', required=True)
    start.add_argument('--min-free-bytes', type=int, default=64 * MIB)
    work = sub.add_parser('run', help='replace eligible clips in a workspace init created')
    work.add_argument('workspace')
    work.add_argument('--min-free-bytes', type=int, default=64 * MIB)
    work.add_argument('--interrupt', choices=('during_encode', 'before_rename', 'after_rename'),
                      help=argparse.SUPPRESS)
    again = sub.add_parser('recover', help='reconcile an interrupted run, encode nothing')
    again.add_argument('workspace')
    args = parser.parse_args(argv)
    try:
        if args.command == 'init':
            # Local path for command substitution; never publish it.
            print(init(args.scratch, min_free_bytes=args.min_free_bytes))
            return 0
        report = (recover(args.workspace) if args.command == 'recover' else
                  run(args.workspace, min_free_bytes=args.min_free_bytes, interrupt=args.interrupt))
    except Refused as exc:
        print(json.dumps(dict(status='refused', reason=str(exc), **exc.detail,
                              replacement_authorized=False), indent=2, sort_keys=True, default=str))
        return 2
    except (OSError, ValueError, KeyError, TypeError, vp.Refused, subprocess.SubprocessError) as exc:
        trace = traceback.format_exc()
        print(trace, file=sys.stderr)
        print(json.dumps(dict(status='refused', reason=f'{type(exc).__name__}: {exc}',
                              error_type=type(exc).__name__, error=str(exc), trace=trace,
                              replacement_authorized=False), indent=2, sort_keys=True))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
