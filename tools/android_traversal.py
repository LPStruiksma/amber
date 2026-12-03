"""Read-only R0 directory localization; never establishes replacement authority.

An explicit anchor trusts its ancestor spelling/namespace; only the anchor's
final component and descendants are checked. No fallback from strict mode.
O_PATH mode observes no-follow lookup, not exact directory-entry spelling.
No fixture creation, media access, or permission escalation.
"""
import argparse
from contextlib import ExitStack
import errno
import json
import os
import stat


class _Blocked(Exception):
    def __init__(self, stage, level, category):
        self.stage, self.level, self.category = stage, level, category


_ERRNOS = {errno.EACCES: "access_denied", errno.EPERM: "access_denied",
           errno.ENOENT: "not_found", errno.ENOTDIR: "not_directory",
           errno.ELOOP: "symlink_or_loop", errno.ENOSYS: "unsupported",
           errno.EINVAL: "unsupported", errno.EXDEV: "mount_crossing",
           errno.EIO: "io_error"}


def _call(stage, level, function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except OSError as exc:
        raise _Blocked(stage, level, _ERRNOS.get(exc.errno, "other_io")) from None
    except (ValueError, TypeError, NotImplementedError):
        raise _Blocked(stage, level, "unsupported") from None


def _parts(path):
    path = os.fspath(path)
    if (type(path) is not str or not path.startswith("/") or "\\" in path or
            any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in path)):
        raise ValueError("invalid path")
    parts = path[1:].split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("invalid path")
    return path, parts


def _own(stack, fd):
    stack.callback(os.close, fd)
    return fd


def _mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as stream:
        ids = [int(line.split(":", 1)[1]) for line in stream if line.startswith("mnt_id:")]
    if len(ids) != 1 or ids[0] <= 0:
        raise ValueError("mount identity unavailable")
    return ids[0]


def _binding(fd, level):
    s = _call("stat_identity", level, os.fstat, fd)
    if not stat.S_ISDIR(s.st_mode) or s.st_ino <= 0:
        raise _Blocked("stat_identity", level, "identity_unavailable")
    mount = _call("mount_identity", level, _mount_id, fd)
    return s.st_dev, s.st_ino, mount


def _walk(stack, start, parts, mode, anchored):
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    flags |= os.O_RDONLY if mode == "read" else os.O_PATH
    fd = _own(stack, _call("anchor_open" if anchored else "root_open", 0,
                           os.open, start, flags))
    chain = [_binding(fd, 0)]
    for level, name in enumerate(parts, 1):
        if mode == "read" and name not in _call("entry_name", level, os.listdir, fd):
            raise _Blocked("entry_name", level, "exact_name_missing")
        fd = _own(stack, _call("component_open", level, os.open, name, flags, dir_fd=fd))
        current = _binding(fd, level)
        if anchored and (current[0], current[2]) != (chain[0][0], chain[0][2]):
            raise _Blocked("mount_boundary", level, "mount_crossing")
        chain.append(current)
    return fd, tuple(chain)


def _report(mode="invalid"):
    return dict(schema_version=1, status="blocked", mode=mode,
                stage="input", level=None, errno_category="invalid_request",
                exact_names="not_run", namespace_recheck="not_run",
                scratch_readable="not_run", anchor_ancestors_verified=False,
                replacement_authorized=False, cleanup="not_created")


def diagnose(scratch, *, anchor=None, ancestor_mode="read"):
    """Observe directory traversal only; all levels are relative to start.

    Anchor is an explicit trusted absolute boundary, not a bypass attempt or
    proof of its ancestors. Scratch must be a strict lexical descendant.
    O_PATH and anchor are distinct modes; anchor always uses exact-name reads.
    A successful diagnostic does not authorize the original fixture probe.
    """
    report = _report()
    try:
        _, parts = _parts(scratch)
        if type(ancestor_mode) is not str or ancestor_mode not in ("read", "opath"):
            return report
        anchored = anchor is not None
        if anchored:
            start, prefix = _parts(anchor)
            if ancestor_mode != "read" or parts[:len(prefix)] != prefix or len(parts) <= len(prefix):
                return report
            parts = parts[len(prefix):]
        else:
            start = "/"
        report["mode"] = "anchor" if anchored else ("strict" if ancestor_mode == "read" else "opath")
    except (ValueError, TypeError):
        return report
    try:
        if (not all(hasattr(os, n) for n in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC")) or
                os.open not in os.supports_dir_fd or
                (ancestor_mode == "read" and os.listdir not in os.supports_fd) or
                (ancestor_mode == "opath" and not hasattr(os, "O_PATH"))):
            raise _Blocked("platform", None, "unsupported")
        with ExitStack() as held:
            fd, chain = _walk(held, start, parts, ancestor_mode, anchored)
            report["exact_names"] = "pass" if ancestor_mode == "read" else "unavailable"
            # Test a readable handle to the same directory without opening any file.
            read_fd = _own(held, _call("scratch_read", len(parts), os.open, ".",
                           os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd))
            if _binding(read_fd, len(parts)) != chain[-1]:
                raise _Blocked("scratch_read", len(parts), "namespace_changed")
            report["scratch_readable"] = "pass"
            with ExitStack() as fresh:
                current, current_chain = _walk(fresh, start, parts, ancestor_mode, anchored)
                if current_chain != chain or _binding(fd, len(parts)) != _binding(current, len(parts)):
                    raise _Blocked("recheck", len(parts), "namespace_changed")
            report["namespace_recheck"] = "pass"
            report["anchor_ancestors_verified"] = not anchored and ancestor_mode == "read"
            report.update(status="partial" if anchored or ancestor_mode == "opath" else "ok",
                          stage="complete", level=len(parts), errno_category="none")
    except _Blocked as exc:
        report.update(stage=exc.stage, level=exc.level, errno_category=exc.category)
    return report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid arguments")


def main(argv=None):
    parser = _Parser(description="AMBER read-only traversal localization")
    parser.add_argument("--scratch", required=True)
    parser.add_argument("--anchor", help="explicit trusted absolute directory boundary")
    parser.add_argument("--ancestor-mode", choices=("read", "opath"), default="read")
    try:
        args = parser.parse_args(argv)
        report = diagnose(args.scratch, anchor=args.anchor, ancestor_mode=args.ancestor_mode)
    except ValueError:
        report = _report()
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] in ("ok", "partial") else 2


if __name__ == "__main__":
    raise SystemExit(main())
