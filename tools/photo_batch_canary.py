"""Persistent lossless batch canary; generated fixtures ONLY, never personal photos."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import traceback

from PIL import Image

try:
    from . import baseline_jpeg_preview as adapter
except ImportError:
    import baseline_jpeg_preview as adapter

codec = adapter.codec
MIB = 1024 * 1024
NAMES = ('ordinary.jpg', 'upfoto_ai.jpg', 'optimized.jpg', 'protected.jpg')
PREFIX = 'amber-batch-canary-'


def require(ok, reason):
    codec.require(ok, reason)


def sync_directory(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_file(path):
    with path.open('rb') as stream:
        os.fsync(stream.fileno())


def parent_id(root):
    s = root.lstat()
    require(stat.S_ISDIR(s.st_mode) and s.st_ino > 0, 'workspace_changed')
    return [s.st_dev, s.st_ino]


def binding(path):
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_ino > 0,
            'ambiguous_file')
    data = codec.read_source(path)
    after = path.lstat()
    def fields(s):
        return [s.st_dev, s.st_ino, s.st_size, stat.S_IMODE(s.st_mode), s.st_mtime_ns,
                s.st_ctime_ns, s.st_nlink]
    require(fields(before) == fields(after), 'file_changed')
    return dict(stat=fields(after), sha256=hashlib.sha256(data).hexdigest())


def relocated(current, candidate):
    # Rename may change ctime, but not the other recorded fields or content.
    return (current['sha256'] == candidate['sha256'] and
            current['stat'][:5] == candidate['stat'][:5] and current['stat'][6] == 1)


def fixture_bytes():
    image = Image.new('RGB', (320, 241))
    image.putdata([((x*3+y)%256, (y*5+x)%256, (x+y*2)%256)
                   for y in range(241) for x in range(320)])
    def encode(optimize):
        out = io.BytesIO()
        image.save(out, format='JPEG', quality=92, optimize=optimize, subsampling=2)
        return out.getvalue()
    raw = encode(False)
    return dict(zip(NAMES, (raw, raw, encode(True), raw+b'synthetic-motion-tail')))


def space_ok(root, reserve):
    require(type(reserve) is int and reserve >= 0, 'invalid_reserve')
    return all(shutil.disk_usage(path).free >= reserve+2*MIB
               for path in (root, tempfile.gettempdir()))


def save(root, journal):
    require(parent_id(root) == journal['parent'], 'workspace_changed')
    # A leftover temporary journal is deliberately not overwritten or removed.
    pending = root/'journal.next'
    with pending.open('x', encoding='ascii') as stream:
        json.dump(journal, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(pending, root/'journal.json')
    sync_directory(root)


def init(scratch, *, min_free_bytes=64*MIB):
    scratch = Path(scratch).absolute()
    require(scratch.is_dir() and not scratch.is_symlink() and scratch != Path('/'), 'invalid_scratch')
    require(space_ok(scratch, min_free_bytes), 'low_space')
    root = Path(tempfile.mkdtemp(prefix=PREFIX, dir=scratch))
    with (root/'batch.lock').open('xb') as stream:
        os.fsync(stream.fileno())
    journal = dict(version=1, parent=parent_id(root), lock=binding(root/'batch.lock'), files={})
    for name, raw in fixture_bytes().items():
        path = root/name
        with path.open('xb') as stream:
            stream.write(raw)
        os.chmod(path, 0o640)
        os.utime(path, ns=(1700000000000000000, 1700000001000000000))
        sync_file(path)
        journal['files'][name] = dict(state='pending', old=binding(path),
                                      atime_ns=1700000000000000000)
    save(root, journal)
    sync_directory(scratch)
    return root


@contextmanager
def locked(workspace):
    root = Path(workspace).absolute()
    require(root.name.startswith(PREFIX) and root.is_dir() and not root.is_symlink(), 'invalid_workspace')
    fd = os.open(root/'batch.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not os.path.lexists(root/'journal.next'), 'unfinished_journal')
        journal = json.loads(codec.read_source(root/'journal.json'))
        require(journal['version'] == 1 and parent_id(root) == journal['parent'] and
                set(journal['files']) == set(NAMES) and
                binding(root/'batch.lock') == journal['lock'] and
                os.fstat(fd).st_ino == journal['lock']['stat'][1], 'invalid_workspace')
        expected = fixture_bytes()
        for name, row in journal['files'].items():
            require(row['old']['sha256'] == hashlib.sha256(expected[name]).hexdigest() and
                    row['old']['stat'][2] == len(expected[name]) and
                    row['state'] in ('pending', 'skipped', 'prepared', 'committed'), 'invalid_journal')
            if row['state'] in ('prepared', 'committed'):
                require(0 < row['new']['stat'][2] < row['old']['stat'][2] and
                        row['new']['stat'][3:5] == row['old']['stat'][3:5], 'invalid_journal')
        yield root, journal
    finally:
        os.close(fd)


def candidate_path(root, name):
    return root/(name+'.candidate')


def finish(root, journal, name):
    row = journal['files'][name]
    source = root/name
    require(parent_id(root) == journal['parent'] and
            not os.path.lexists(candidate_path(root, name)) and
            relocated(binding(source), row['new']), 'ambiguous_replacement')
    # Only the verified generated replacement is touched here.
    os.utime(source, ns=(row['atime_ns'], row['old']['stat'][4]))
    sync_file(source)
    sync_directory(root)
    row['final'] = binding(source)
    require(relocated(row['final'], row['new']), 'ambiguous_replacement')
    os.utime(source, ns=(row['atime_ns'], row['old']['stat'][4]))
    sync_file(source)
    row['final']['stat'][5] = source.lstat().st_ctime_ns
    row['state'] = 'committed'
    save(root, journal)


def inspect(root, journal):
    """Reconcile completed rename; leave prepared candidates untouched."""
    for name in NAMES:
        row = journal['files'][name]
        current = binding(root/name)
        candidate = candidate_path(root, name)
        exists = os.path.lexists(candidate)
        if row['state'] == 'prepared':
            if exists and current == row['old'] and binding(candidate) == row['new']:
                continue
            if not exists and relocated(current, row['new']):
                finish(root, journal, name)
                continue
            raise codec.PreviewError('ambiguous_replacement')
        expected = row['final'] if row['state'] == 'committed' else row['old']
        require(not exists and current == expected, 'unexpected_fixture_state')


def summary(journal):
    rows = journal['files'].values()
    committed = [r for r in rows if r['state'] == 'committed']
    return dict(status='ok', committed_count=len(committed),
                committed_fixture_bytes=sum(r['old']['stat'][2]-r['new']['stat'][2] for r in committed),
                prepared_count=sum(r['state'] == 'prepared' for r in rows),
                skipped={n: r['reason'] for n,r in journal['files'].items() if r['state'] == 'skipped'},
                pending_count=sum(r['state'] == 'pending' for r in rows),
                actual_library_reclaimed_bytes=0, disposable_only=True, replacement_authorized=False)


def recover(workspace):
    with locked(workspace) as (root, journal):
        inspect(root, journal)
        return summary(journal)


def run(archive, workspace, *, min_free_bytes=64*MIB, interrupt=None):
    require(interrupt in (None, 'before', 'after'), 'invalid_interrupt')
    adapter.load_baseline(archive, 'v7')
    with locked(workspace) as (root, journal):
        inspect(root, journal)
        for name in NAMES:
            row = journal['files'][name]
            if row['state'] in ('committed', 'skipped'):
                continue
            require(space_ok(root, min_free_bytes), 'low_space')
            source, candidate = root/name, candidate_path(root, name)
            if row['state'] == 'pending':
                result = adapter.preview(archive, source, candidate, min_mb=0, jpeg_saving=.05)
                require(binding(source) == row['old'], 'source_changed')
                if result['status'] != 'candidate_created':
                    row.update(state='skipped', reason=result['reason'])
                    save(root, journal)
                    continue
                os.chmod(candidate, row['old']['stat'][3])
                os.utime(candidate, ns=(row['atime_ns'], row['old']['stat'][4]))
                sync_file(candidate)
                row.update(state='prepared', new=binding(candidate))
                require(row['new']['stat'][3:5] == row['old']['stat'][3:5], 'attributes_not_preserved')
                save(root, journal)
            # Revalidate a persisted candidate too, rather than trusting a prior exit.
            require(binding(candidate) == row['new'], 'candidate_changed')
            codec.validate_pair(codec.read_source(source), codec.read_source(candidate))
            require(parent_id(root) == journal['parent'] and binding(source) == row['old'] and
                    binding(candidate) == row['new'], 'source_or_candidate_changed')
            if interrupt == 'before':
                os._exit(73)
            os.replace(candidate, source)
            if interrupt == 'after':
                os._exit(74)
            sync_directory(root)
            finish(root, journal, name)
        return summary(journal)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    start = sub.add_parser('init')
    start.add_argument('--scratch', required=True)
    start.add_argument('--min-free-bytes', type=int, default=64*MIB)
    work = sub.add_parser('run')
    work.add_argument('--baseline', required=True)
    work.add_argument('workspace')
    work.add_argument('--min-free-bytes', type=int, default=64*MIB)
    work.add_argument('--interrupt', choices=('before', 'after'))
    resume = sub.add_parser('recover')
    resume.add_argument('workspace')
    args = parser.parse_args()
    try:
        if args.command == 'init':
            # Local path for command substitution; never publish this path.
            print(init(args.scratch, min_free_bytes=args.min_free_bytes))
            return 0
        report = (recover(args.workspace) if args.command == 'recover' else
                  run(args.baseline, args.workspace, min_free_bytes=args.min_free_bytes,
                      interrupt=args.interrupt))
        print(json.dumps(report, sort_keys=True))
    except codec.PreviewError as exc:
        print(json.dumps(dict(status='blocked', reason=str(exc), replacement_authorized=False)))
        return 2
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # Keep the full raw record: type, exact text and traceback (local output only).
        traceback.print_exc(file=sys.stderr)
        print(json.dumps(dict(status='blocked', reason='io_or_journal_failure',
                              error_type=type(exc).__name__, error=str(exc),
                              replacement_authorized=False)))
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
