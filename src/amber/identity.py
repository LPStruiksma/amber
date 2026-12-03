"""F05 read-only Linux descriptor observations, never commit authority."""
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import os
import stat
import sys
import time
import uuid


class IdentityError(ValueError):
    def __init__(self, reason_code):
        self.reason_code = reason_code
        super().__init__(reason_code)


@dataclass(frozen=True, slots=True)
class ContentId:
    algorithm: str
    digest: str
    byte_length: int


@dataclass(frozen=True, slots=True)
class PathKey:
    root_id: str
    relative_path: str


@dataclass(frozen=True, slots=True)
class DirectoryIdentity:
    device: int
    inode: int
    mount_id: int


@dataclass(frozen=True, slots=True)
class FileIdentity:
    filesystem_identity: int  # Linux mount ID, local to this mount namespace
    device: int
    inode: int
    file_type: str
    link_count: int
    size: int
    mtime_ns: int
    ctime_ns: int
    platform_generation_if_available: None = None


@dataclass(frozen=True, slots=True)
class SourceToken:
    token_version: int
    token_id: str
    path_key: PathKey
    root_path: str
    parent_identity: DirectoryIdentity
    namespace_identity: tuple
    file_identity: FileIdentity
    content_id: ContentId
    observed_at_ns: int
    inspection_id: str


# Restrict observation to explicitly supported local filesystem families.
# This is NOT a certification of device, mount options or writer exclusion.
_LOCAL_FS = frozenset({"overlay", "tmpfs", "ext4", "xfs", "btrfs"})


def _fail(code):
    raise IdentityError(code)


def _parts(value, absolute):
    if absolute:
        try:
            value = os.fspath(value)
        except TypeError:
            _fail("source.invalid_path")
    if (type(value) is not str or value.startswith("/") != absolute or
            "\\" in value or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        _fail("source.invalid_path")
    parts = value[1:].split("/") if absolute else value.split("/")
    if any(p in ("", ".", "..") for p in parts):
        _fail("source.invalid_path")
    return value, parts


def _mount(fd):
    try:
        with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as stream:
            ids = [int(line.split(":", 1)[1]) for line in stream if line.startswith("mnt_id:")]
        if len(ids) != 1 or ids[0] <= 0:
            _fail("source.unsupported_namespace")
        return ids[0]
    except (OSError, ValueError) as exc:
        raise IdentityError("source.unsupported_namespace") from exc


def _check_mount(mount_id):
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as stream:
            kinds = [line.split(" - ", 1)[1].split()[0] for line in stream
                     if line.split(" ", 1)[0] == str(mount_id)]
        if len(kinds) != 1 or kinds[0] not in _LOCAL_FS:
            _fail("source.unsupported_namespace")
    except (OSError, ValueError, IndexError) as exc:
        raise IdentityError("source.unsupported_namespace") from exc


def _directory(fd):
    s = os.fstat(fd)
    if not stat.S_ISDIR(s.st_mode) or s.st_ino <= 0:
        _fail("source.unsupported_namespace")
    return DirectoryIdentity(s.st_dev, s.st_ino, _mount(fd))


def _file(fd):
    s = os.fstat(fd)
    if not stat.S_ISREG(s.st_mode):
        _fail("source.not_regular")
    if s.st_nlink != 1:
        _fail("source.alias_unsafe")
    if s.st_ino <= 0 or s.st_size < 0 or s.st_ctime_ns <= 0:
        _fail("source.unsupported_namespace")
    return FileIdentity(_mount(fd), s.st_dev, s.st_ino, "regular", s.st_nlink,
                        s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _own(stack, fd):
    stack.callback(os.close, fd)
    return fd


def _exact_name(parent, name):
    # Reject case/normalization aliases where lookup might accept a spelling
    # not actually present in the directory. Requires directory read access.
    if name not in os.listdir(parent):
        _fail("source.namespace_changed")


def _walk(stack, root_parts, relative_parts):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = _own(stack, os.open("/", flags))
    chain = [_directory(parent)]
    for i, part in enumerate(root_parts + relative_parts[:-1]):
        _exact_name(parent, part)
        parent = _own(stack, os.open(part, flags, dir_fd=parent))
        chain.append(_directory(parent))
        if i >= len(root_parts) and (chain[-1].device, chain[-1].mount_id) != (
                chain[len(root_parts)].device, chain[len(root_parts)].mount_id):
            _fail("source.mount_crossing")
    root = chain[len(root_parts)]
    _check_mount(root.mount_id)
    name = relative_parts[-1]
    _exact_name(parent, name)
    # Pin a path without opening a potentially special device/FIFO for I/O.
    pinned = _own(stack, os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent))
    identity = _file(pinned)
    if (identity.device, identity.filesystem_identity) != (root.device, root.mount_id):
        _fail("source.mount_crossing")
    return pinned, tuple(chain), identity


def inspect_source(root, relative_path, *, root_id, exclusions=(), chunk_size=1048576, fault=None):
    """Observe exact bytes and namespace; no snapshot or writer exclusion proof.

    Callers supply trusted allowlisted roots and exclusions. No stat-only fallback.
    Synthetic fault callbacks: after_open, after_chunk, after_hash, before_recheck.
    Reading may update atime; this module never requests source writes.
    """
    if (sys.platform != "linux" or not all(hasattr(os, x) for x in
            ("O_PATH", "O_NOFOLLOW", "O_DIRECTORY", "O_CLOEXEC", "O_NONBLOCK")) or
            os.open not in os.supports_dir_fd or os.listdir not in os.supports_fd):
        _fail("source.unsupported_namespace")
    root, root_parts = _parts(root, True)
    relative_path, rel_parts = _parts(relative_path, False)
    if (type(root_id) is not str or not root_id or any(ord(c) < 32 or ord(c) == 127 for c in root_id) or
            type(chunk_size) is not int or not 1 <= chunk_size <= 16 * 1024 * 1024 or
            type(exclusions) not in (tuple, list) or (fault is not None and not callable(fault))):
        _fail("source.invalid_request")
    absolute = root + "/" + relative_path
    for exclusion in exclusions:
        exclusion, _ = _parts(exclusion, True)
        if absolute == exclusion or absolute.startswith(exclusion + "/"):
            _fail("source.excluded")
    hook = fault if fault is not None else lambda stage: None
    try:
        with ExitStack() as stack:
            pinned, chain, initial = _walk(stack, root_parts, rel_parts)
            # Linux procfs magic link refers to the pinned regular inode, not
            # a fresh lookup of the untrusted source name.
            fd = _own(stack, os.open(f"/proc/self/fd/{pinned}", os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK))
            if _file(fd) != initial:
                _fail("source.changed")
            hook("after_open")
            digest = hashlib.sha256()
            remaining = initial.size
            while remaining:
                data = os.read(fd, min(chunk_size, remaining))
                if not data:
                    _fail("source.changed")
                digest.update(data)
                remaining -= len(data)
                hook("after_chunk")
            if os.read(fd, 1):
                _fail("source.changed")
            hook("after_hash")
            if _file(fd) != initial or _file(pinned) != initial:
                _fail("source.changed")
            hook("before_recheck")
            with ExitStack() as fresh:
                other, current_chain, current = _walk(fresh, root_parts, rel_parts)
                if chain != current_chain or initial != current or _file(other) != initial or _file(fd) != initial:
                    _fail("source.changed")
            return SourceToken(1, uuid.uuid4().hex, PathKey(root_id, relative_path), root,
                               chain[-1], chain, initial, ContentId("sha256", digest.hexdigest(), initial.size),
                               time.time_ns(), uuid.uuid4().hex)
    except OSError as exc:
        raise IdentityError("source.namespace_or_io_error") from exc


def revalidate_source(root, token, *, exclusions=(), chunk_size=1048576, fault=None):
    """Full fresh observation; IDs/timestamp differ, stable binding must match."""
    if type(token) is not SourceToken or token.token_version != 1:
        _fail("source.invalid_token")
    current = inspect_source(root, token.path_key.relative_path, root_id=token.path_key.root_id,
                             exclusions=exclusions, chunk_size=chunk_size, fault=fault)
    def binding(t):
        return (t.path_key, t.root_path, t.parent_identity, t.namespace_identity, t.file_identity, t.content_id)
    if binding(current) != binding(token):
        _fail("source.changed")
    return current
