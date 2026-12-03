"""R0 synthetic scratch probe, not a media optimizer or capability certificate.

Run only after review, in an existing owner-controlled, quiescent scratch
directory. No existing files are opened for writing, no inventory, no
replacement, no recursive cleanup. This is not a hostile-writer boundary.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
import shutil
import stat
import uuid


_CHECKS = ("scratch_traversal", "exclusive_directory", "exclusive_file",
           "regular_single_link", "stable_stat", "full_hash",
           "descriptor_relative_read", "opath_pin", "procfs_descriptor",
           "procfs_mount_id", "file_fsync", "directory_fsync",
           "namespace_recheck")
_FILESYSTEMS = frozenset({"overlay", "tmpfs", "ext4", "xfs", "btrfs",
                          "fuse", "fuseblk", "sdcardfs", "esdfs", "f2fs"})
_PAYLOAD = b"AMBER R0 synthetic capability probe v1\n"
_NAME = "fixture.bin"


def _report():
    return dict(schema_version=1, status="blocked", cleanup="not_created",
                filesystem="unknown", free_bytes=None, jpegtran_available=False,
                replacement_authorized=False,
                checks={name: "not_run" for name in _CHECKS})


def _parts(path):
    path = os.fspath(path)
    if (type(path) is not str or not path.startswith("/") or
            "\\" in path or any(ord(c) < 32 or ord(c) == 127 or
                                 0xD800 <= ord(c) <= 0xDFFF for c in path)):
        raise ValueError("invalid scratch")
    parts = path[1:].split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("invalid scratch")
    return parts


def _supported():
    return (all(hasattr(os, n) for n in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK"))
            and all(f in os.supports_dir_fd for f in
                    (os.open, os.mkdir, os.stat, os.unlink, os.rmdir))
            and os.stat in os.supports_follow_symlinks
            and os.listdir in os.supports_fd
            and hasattr(os, "fstatvfs"))


def _own(stack, fd):
    stack.callback(os.close, fd)
    return fd


def _identity(s):
    if s.st_ino <= 0:
        raise ValueError("unavailable identity")
    return s.st_dev, s.st_ino, stat.S_IFMT(s.st_mode)


def _stat_binding(s):
    return (_identity(s), s.st_nlink, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _walk(stack, parts):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = _own(stack, os.open("/", flags))
    chain = [_identity(os.fstat(fd))]
    for part in parts:
        # Exact entry names, not canonicalization through symlinks.
        if part not in os.listdir(fd):
            raise ValueError("unresolved component")
        fd = _own(stack, os.open(part, flags, dir_fd=fd))
        chain.append(_identity(os.fstat(fd)))
    return fd, tuple(chain)


def _entry(parent, name):
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


def _read(fd):
    os.lseek(fd, 0, os.SEEK_SET)
    result = bytearray()
    while len(result) <= len(_PAYLOAD):
        piece = os.read(fd, len(_PAYLOAD) + 1 - len(result))
        if not piece:
            break
        result.extend(piece)
    return bytes(result)


def _mount(fd):
    try:
        with open("/proc/self/fdinfo/" + str(fd), encoding="ascii") as stream:
            ids = [int(line.split(":", 1)[1]) for line in stream
                   if line.startswith("mnt_id:")]
        if len(ids) != 1 or ids[0] <= 0:
            return False, "unknown"
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as stream:
            kinds = [line.split(" - ", 1)[1].split()[0] for line in stream
                     if line.split(" ", 1)[0] == str(ids[0])]
        if len(kinds) != 1:
            return False, "unknown"
        kind = kinds[0]
        if kind.startswith("fuse."):
            kind = "fuse"
        return True, kind if kind in _FILESYSTEMS else "other"
    except (OSError, ValueError, IndexError):
        return False, "unknown"


def _attempt(checks, name, fn):
    try:
        checks[name] = "pass" if fn() else "fail"
    except (OSError, ValueError, NotImplementedError):
        checks[name] = "unavailable"


def _namespace(parts, chain, parent, directory, directory_name):
    with ExitStack() as fresh:
        current, current_chain = _walk(fresh, parts)
        return (current_chain == chain and
                _identity(os.fstat(current)) == _identity(os.fstat(parent)) and
                _identity(_entry(current, directory_name)) == _identity(os.fstat(directory)))


def _cleanup(parts, chain, parent, directory, directory_name, fixture,
             fixture_created, report):
    # No recursive cleanup, no lookup outside the pinned directory.
    # The checks reduce accidental namespace mistakes, not concurrent hostile
    # mutation between check and unlink/rmdir. Caller must control scratch.
    try:
        if directory is None or not _namespace(parts, chain, parent, directory, directory_name):
            return
        expected = {_NAME} if fixture_created else set()
        if set(os.listdir(directory)) != expected:
            return
        if fixture_created:
            if fixture is None:
                return
            observed = _entry(directory, _NAME)
            owned = os.fstat(fixture)
            if (_identity(observed) != _identity(owned) or
                    not stat.S_ISREG(owned.st_mode) or owned.st_nlink != 1 or
                    observed.st_nlink != 1):
                return
            # Refuse removal if fixture contents have become unexpected.
            data = _read(fixture)
            if not _PAYLOAD.startswith(data):
                return
            if not _namespace(parts, chain, parent, directory, directory_name):
                return
            if _stat_binding(_entry(directory, _NAME)) != _stat_binding(os.fstat(fixture)):
                return
            os.unlink(_NAME, dir_fd=directory)
        if os.listdir(directory) or not _namespace(parts, chain, parent, directory, directory_name):
            return
        os.rmdir(directory_name, dir_fd=parent)
        report["cleanup"] = "removed"
    except (OSError, ValueError, NotImplementedError):
        return


def probe(scratch):
    """Return only aggregate, JSON-compatible observations. No private paths."""
    report = _report()
    checks = report["checks"]
    try:
        report["jpegtran_available"] = shutil.which("jpegtran") is not None
    except (OSError, ValueError):
        pass
    if not _supported():
        checks["scratch_traversal"] = "unavailable"
        return report
    try:
        parts = _parts(scratch)
        with ExitStack() as stack:
            parent, chain = _walk(stack, parts)
            checks["scratch_traversal"] = "pass"
            try:
                space = os.fstatvfs(parent)
                free = space.f_bavail * space.f_frsize
                if free >= 0:
                    report["free_bytes"] = free
            except (OSError, ValueError, NotImplementedError):
                pass
            mounted, report["filesystem"] = _mount(parent)
            checks["procfs_mount_id"] = "pass" if mounted else "unavailable"
            directory_name = "amber-probe-" + uuid.uuid4().hex
            directory = fixture = None
            created_identity = None
            fixture_created = False
            try:
                os.mkdir(directory_name, mode=0o700, dir_fd=parent)
            except OSError:
                checks["exclusive_directory"] = "fail"
                return report
            report["cleanup"] = "retained"
            checks["exclusive_directory"] = "pass"
            try:
                created_identity = _identity(_entry(parent, directory_name))
                if created_identity[2] != stat.S_IFDIR:
                    raise ValueError("unexpected scratch entry")
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
                opened = _own(stack, os.open(directory_name, flags, dir_fd=parent))
                if _identity(os.fstat(opened)) != created_identity:
                    raise ValueError("scratch identity changed")
                directory = opened
                if not _namespace(parts, chain, parent, directory, directory_name):
                    raise ValueError("namespace changed")
                if os.listdir(directory):
                    raise ValueError("unexpected entries")
                flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
                fixture = _own(stack, os.open(_NAME, flags, 0o600, dir_fd=directory))
                fixture_created = True
                checks["exclusive_file"] = "pass"
                initial = os.fstat(fixture)
                if (not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1 or
                        _identity(initial) != _identity(_entry(directory, _NAME))):
                    checks["regular_single_link"] = "fail"
                    raise ValueError("unsupported fixture")
                checks["regular_single_link"] = "pass"
                offset = 0
                while offset < len(_PAYLOAD):
                    count = os.write(fixture, _PAYLOAD[offset:])
                    if count <= 0:
                        raise OSError("short write")
                    offset += count
                _attempt(checks, "file_fsync", lambda: os.fsync(fixture) is None)
                before = os.fstat(fixture)
                raw = _read(fixture)
                after = os.fstat(fixture)
                checks["full_hash"] = "pass" if (
                    hashlib.sha256(raw).digest() == hashlib.sha256(_PAYLOAD).digest()) else "fail"
                checks["stable_stat"] = "pass" if (
                    _stat_binding(before) == _stat_binding(after) and
                    after.st_size == len(_PAYLOAD) and after.st_ctime_ns > 0) else "fail"

                def reopened(name, relative):
                    with ExitStack() as reads:
                        options = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK
                        if relative:
                            options |= os.O_NOFOLLOW
                            fd = _own(reads, os.open(name, options, dir_fd=directory))
                        else:
                            fd = _own(reads, os.open(name, options))
                        return (_stat_binding(os.fstat(fd)) == _stat_binding(after)
                                and _read(fd) == _PAYLOAD)

                _attempt(checks, "descriptor_relative_read", lambda: reopened(_NAME, True))
                if hasattr(os, "O_PATH"):
                    try:
                        pin = _own(stack, os.open(_NAME, os.O_PATH | os.O_NOFOLLOW |
                                                  os.O_CLOEXEC, dir_fd=directory))
                        checks["opath_pin"] = "pass" if _stat_binding(os.fstat(pin)) == _stat_binding(after) else "fail"
                        if checks["opath_pin"] == "pass":
                            _attempt(checks, "procfs_descriptor", lambda: reopened(
                                "/proc/self/fd/" + str(pin), False))
                    except (OSError, ValueError, NotImplementedError):
                        checks["opath_pin"] = "unavailable"
                else:
                    checks["opath_pin"] = "unavailable"
                _attempt(checks, "directory_fsync", lambda: os.fsync(directory) is None)
                _attempt(checks, "namespace_recheck", lambda: (
                    _namespace(parts, chain, parent, directory, directory_name) and
                    _stat_binding(_entry(directory, _NAME)) == _stat_binding(os.fstat(fixture))))
            except (OSError, ValueError, NotImplementedError):
                pass
            finally:
                _cleanup(parts, chain, parent, directory, directory_name,
                         fixture, fixture_created, report)
    except (OSError, TypeError, ValueError, NotImplementedError):
        if checks["scratch_traversal"] == "not_run":
            checks["scratch_traversal"] = "fail"
    if report["cleanup"] == "removed":
        required = ("scratch_traversal", "exclusive_directory", "exclusive_file",
                    "regular_single_link", "stable_stat", "full_hash",
                    "descriptor_relative_read", "namespace_recheck")
        if all(checks[key] == "pass" for key in required):
            report["status"] = "ok" if all(v == "pass" for v in checks.values()) else "partial"
    return report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default error can echo private arguments.
        raise ValueError("invalid arguments")


def main(argv=None):
    parser = _Parser(description="AMBER synthetic scratch capability probe")
    parser.add_argument("--scratch", required=True, help="existing controlled absolute scratch directory")
    try:
        args = parser.parse_args(argv)
        report = probe(args.scratch)
    except (OSError, TypeError, ValueError, NotImplementedError):
        report = _report()
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] in ("ok", "partial") else 2


if __name__ == "__main__":
    raise SystemExit(main())
