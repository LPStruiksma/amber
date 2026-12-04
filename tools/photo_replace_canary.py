"""Disposable-only atomic replacement canary. Generates all files itself.
No existing photo, ledger or general-purpose replacement input is accepted.
Run in a controlled scratch directory; not an approved production workflow.
"""
import argparse
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from PIL import Image

try:
    from . import jpeg_preview as codec
except ImportError:
    import jpeg_preview as codec

MIB = 1024 * 1024
SCENARIOS = ('success', 'stop_before_rename', 'stop_after_rename', 'changed_source')


def digest(path):
    return hashlib.sha256(codec.read_source(path)).hexdigest()


def sync_file(path):
    with path.open('rb') as stream:
        os.fsync(stream.fileno())


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare(root):
    source, candidate = root/'original.jpg', root/'candidate.jpg'
    im = Image.new('RGB', (320, 241))
    im.putdata([((x*3+y)%256, (y*5+x)%256, (x+y*2)%256)
                for y in range(241) for x in range(320)])
    with source.open('xb') as stream:
        im.save(stream, format='JPEG', quality=92, optimize=False)
    result = codec.preview(source, candidate)
    # The preview already validates samples, coefficients and metadata.
    old, new = digest(source), digest(candidate)
    codec.require(old != new, 'no_savings')
    os.chmod(candidate, stat.S_IMODE(source.stat().st_mode))
    sync_file(source)
    sync_file(candidate)
    intent = dict(old=old, new=new, original_bytes=result['original_bytes'],
                  candidate_bytes=result['candidate_bytes'])
    with (root/'intent.json').open('x', encoding='ascii') as stream:
        json.dump(intent, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(root)
    return intent


def child(root, intent, scenario):
    source, candidate = root/'original.jpg', root/'candidate.jpg'
    if scenario == 'changed_source':
        # Deliberately edit ONLY the generated canary fixture.
        with source.open('ab') as stream:
            stream.write(b'synthetic concurrent edit')
            stream.flush()
            os.fsync(stream.fileno())
    if digest(source) != intent['old'] or digest(candidate) != intent['new']:
        os._exit(75)
    if scenario == 'stop_before_rename':
        os._exit(73)
    os.replace(candidate, source)
    if scenario == 'stop_after_rename':
        os._exit(74)
    sync_directory(root)
    os._exit(0 if digest(source) == intent['new'] else 2)


def run_child(root, intent, scenario):
    try:
        child(root, intent, scenario)
    except BaseException:
        os._exit(2)


def observe(root, expected):
    """Inspect state; never retry replacement, roll back or remove a source."""
    with (root/'intent.json').open(encoding='ascii') as stream:
        intent = json.load(stream)
    if intent != expected:
        return 'conflict'
    source, candidate = root/'original.jpg', root/'candidate.jpg'
    old_or_new = digest(source)
    if candidate.exists() and digest(candidate) == intent['new']:
        return 'prepared' if old_or_new == intent['old'] else 'conflict'
    if not candidate.exists() and old_or_new == intent['new']:
        sync_directory(root)
        return 'replaced_observed'
    return 'conflict'


def run(scratch, *, min_free_bytes=64*MIB):
    scratch = Path(scratch).absolute()
    codec.require(scratch.is_dir() and not scratch.is_symlink() and scratch != Path('/'), 'invalid_scratch')
    codec.require(type(min_free_bytes) is int and min_free_bytes >= 0, 'invalid_limit')
    if any(shutil.disk_usage(path).free < min_free_bytes + 2*MIB
           for path in (scratch, tempfile.gettempdir())):
        return dict(status='blocked', reason='low_space', scenarios={}, actual_reclaimed_bytes=0)
    expected = {'success': (0, 'replaced_observed'), 'stop_before_rename': (73, 'prepared'),
                'stop_after_rename': (74, 'replaced_observed'), 'changed_source': (75, 'conflict')}
    results = {}
    with tempfile.TemporaryDirectory(prefix='amber-replace-canary-', dir=scratch) as name:
        for scenario in SCENARIOS:
            root = Path(name)/scenario
            root.mkdir()
            intent = prepare(root)
            process = multiprocessing.get_context('spawn').Process(
                target=run_child, args=(root, intent, scenario))
            process.start()
            process.join(30)
            if process.is_alive():
                process.kill()
                process.join()
            code = process.exitcode
            process.close()
            observed = observe(root, intent)
            preserved_edit = (scenario != 'changed_source' or
                              (root/'original.jpg').read_bytes().endswith(b'synthetic concurrent edit'))
            results[scenario] = dict(exit_code=code, observed=observed,
                                     original_bytes=intent['original_bytes'], candidate_bytes=intent['candidate_bytes'],
                                     passed=(code, observed) == expected[scenario] and preserved_edit)
    return dict(status='ok' if all(r['passed'] for r in results.values()) else 'blocked',
                scenarios=results, actual_reclaimed_bytes=0, disposable_only=True,
                replacement_authorized=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scratch', required=True)
    args = parser.parse_args()
    try:
        report = run(args.scratch)
    except (OSError, ValueError, subprocess.SubprocessError):
        report = dict(status='blocked', reason='canary_io_or_validation_failure', actual_reclaimed_bytes=0)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report['status'] == 'ok' else 2


if __name__ == '__main__':
    raise SystemExit(main())
