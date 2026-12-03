"""F11b-c independent read-only identity acceptance; synthetic files only.

Run: PYTHONPATH=src python -m unittest discover -s tests -p 'test_identity*.py' -v
Passing observations are not proof of external-writer exclusion or F08 safety.
"""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from amber.identity import IdentityError, inspect_source, revalidate_source


class IdentityAcceptance(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="amber-identity-qa-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "root"
        self.root.mkdir()
        self.source = self.root / "file.bin"
        self.data = bytes(range(256)) * 37 + b"tail"
        self.source.write_bytes(self.data)

    def inspect(self, name="file.bin", **kwargs):
        return inspect_source(self.root, name, root_id="synthetic", **kwargs)

    def reject(self, action, reason=None):
        with self.assertRaises(IdentityError) as cm:
            action()
        self.assertTrue(cm.exception.reason_code.startswith("source."))
        if reason is not None:
            self.assertEqual(cm.exception.reason_code, reason)

    def test_exact_hash_and_read_only_fields(self):
        before = self.source.stat()
        first = self.inspect(chunk_size=13)
        second = revalidate_source(self.root, first, chunk_size=4096)
        self.assertEqual(first.content_id.algorithm, "sha256")
        self.assertEqual(first.content_id.digest, hashlib.sha256(self.data).hexdigest())
        self.assertEqual(first.content_id.byte_length, len(self.data))
        self.assertEqual(first.content_id, second.content_id)
        self.assertEqual(first.file_identity, second.file_identity)
        self.assertEqual(first.parent_identity, first.namespace_identity[-1])
        self.assertEqual(first.file_identity.inode, before.st_ino)
        self.assertEqual(first.file_identity.device, before.st_dev)
        self.assertEqual(first.file_identity.link_count, 1)
        self.assertNotEqual(first.token_id, second.token_id)
        self.assertNotEqual(first.inspection_id, second.inspection_id)
        self.assertEqual(self.source.read_bytes(), self.data)
        after = self.source.stat()
        self.assertEqual((before.st_size, before.st_mtime_ns, before.st_ctime_ns),
                         (after.st_size, after.st_mtime_ns, after.st_ctime_ns))
        # Atime is deliberately not asserted: reads can update it.

    def test_external_same_signature_edit_after_observation(self):
        token = self.inspect()
        before = self.source.stat()
        code = ('import os,sys; p=sys.argv[1]; s=os.stat(p); '
                'f=open(p,"r+b"); f.seek(-4,2); f.write(b"EDIT"); '
                'f.flush(); os.fsync(f.fileno()); f.close(); '
                'os.utime(p,ns=(s.st_atime_ns,s.st_mtime_ns))')
        subprocess.run([sys.executable, "-c", code, str(self.source)],
                       check=True, timeout=10)
        after = self.source.stat()
        self.assertEqual((before.st_size, before.st_mtime_ns),
                         (after.st_size, after.st_mtime_ns))
        self.reject(lambda: revalidate_source(self.root, token), "source.changed")
        self.assertEqual(self.source.read_bytes(), self.data[:-4] + b"EDIT")
        self.assertNotEqual(self.inspect().content_id, token.content_id)

    def test_external_write_during_hash(self):
        for boundary in ("after_open", "after_chunk", "after_hash", "before_recheck"):
            with self.subTest(boundary=boundary):
                self.source.write_bytes(self.data)
                original = self.source.stat()
                hits = []
                def fault(stage):
                    if stage == boundary and not hits:
                        hits.append(stage)
                        subprocess.run([sys.executable, "-c",
                            'import os,sys; p=sys.argv[1]; s=os.stat(p); '
                            'f=open(p,"r+b"); f.write(b"EDIT"); f.close(); '
                            'os.utime(p,ns=(s.st_atime_ns,s.st_mtime_ns))',
                            str(self.source)], check=True, timeout=10)
                self.reject(lambda: self.inspect(chunk_size=1024, fault=fault))
                self.assertEqual(hits, [boundary])
                self.assertEqual(self.source.read_bytes(), b"EDIT" + self.data[4:])
                after = self.source.stat()
                self.assertEqual((original.st_size, original.st_mtime_ns),
                                 (after.st_size, after.st_mtime_ns))

    def test_truncate_and_append_during_hash(self):
        for operation in ("truncate", "append"):
            with self.subTest(operation=operation):
                self.source.write_bytes(self.data)
                fired = []
                def fault(stage):
                    if stage == "after_chunk" and not fired:
                        fired.append(stage)
                        if operation == "truncate":
                            self.source.write_bytes(b"short")
                        else:
                            with self.source.open("ab") as stream:
                                stream.write(b"added")
                self.reject(lambda: self.inspect(chunk_size=8, fault=fault))
                self.assertEqual(fired, ["after_chunk"])
                self.assertEqual(self.source.read_bytes(),
                                 b"short" if operation == "truncate" else self.data + b"added")

    def test_move_copy_and_unrelated_occupant_across_roots(self):
        old = self.inspect()
        other = self.base / "other"
        other.mkdir()
        moved = other / "moved.bin"
        self.source.rename(moved)
        self.reject(lambda: revalidate_source(self.root, old))
        self.assertFalse(self.source.exists())
        token = inspect_source(other, "moved.bin", root_id="other")
        self.assertEqual(old.content_id, token.content_id)
        self.assertNotEqual(old.path_key, token.path_key)
        self.reject(lambda: revalidate_source(other, old))
        shutil.copyfile(moved, self.source)
        self.assertEqual(self.inspect().content_id, old.content_id)
        self.reject(lambda: revalidate_source(self.root, old))
        self.source.write_bytes(b"unrelated")
        self.assertNotEqual(self.inspect().content_id, old.content_id)
        self.reject(lambda: revalidate_source(self.root, old))
        self.assertEqual(moved.read_bytes(), self.data)
        self.assertEqual(self.source.read_bytes(), b"unrelated")

    def test_leaf_substitution_while_descriptor_is_open(self):
        moved = self.root / "retained.bin"
        fired = []
        def fault(stage):
            if stage == "after_open":
                fired.append(stage)
                self.source.rename(moved)
                self.source.write_bytes(self.data)
        self.reject(lambda: self.inspect(fault=fault))
        self.assertEqual(fired, ["after_open"])
        self.assertEqual(self.source.read_bytes(), self.data)
        self.assertEqual(moved.read_bytes(), self.data)
        self.assertNotEqual(self.source.stat().st_ino, moved.stat().st_ino)

    def test_parent_and_root_symlink_substitution(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "file.bin").write_bytes(b"outside sentinel")
        for level in ("parent", "root"):
            with self.subTest(level=level):
                directory = self.root / "sub" if level == "parent" else self.root
                if level == "parent":
                    directory.mkdir()
                    (directory / "file.bin").write_bytes(self.data)
                moved = self.base / ("retained-" + level)
                fired = []
                def fault(stage):
                    if stage == "before_recheck":
                        fired.append(stage)
                        directory.rename(moved)
                        directory.symlink_to(outside, target_is_directory=True)
                name = "sub/file.bin" if level == "parent" else "file.bin"
                self.reject(lambda: self.inspect(name, fault=fault))
                self.assertEqual(fired, ["before_recheck"])
                self.assertEqual((moved / "file.bin").read_bytes(), self.data)
                self.assertEqual((outside / "file.bin").read_bytes(), b"outside sentinel")
                directory.unlink()
                moved.rename(directory)

    def test_alias_introduced_during_observation(self):
        alias = self.root / "alias.bin"
        fired = []
        def fault(stage):
            if stage == "after_hash":
                fired.append(stage)
                os.link(self.source, alias)
        self.reject(lambda: self.inspect(fault=fault), "source.alias_unsafe")
        self.assertEqual(fired, ["after_hash"])
        self.assertEqual(alias.read_bytes(), self.data)
        self.assertEqual(alias.stat().st_ino, self.source.stat().st_ino)
        self.reject(lambda: self.inspect("alias.bin"), "source.alias_unsafe")
        self.reject(lambda: self.inspect(), "source.alias_unsafe")

    def test_exclusion_boundary_and_symlink_escape(self):
        deny = self.root / "deny"
        deny.mkdir()
        (deny / "file.bin").write_bytes(b"excluded")
        sibling = self.root / "deny-other"
        sibling.mkdir()
        (sibling / "file.bin").write_bytes(b"allowed")
        self.reject(lambda: self.inspect("deny/file.bin", exclusions=[str(deny)]),
                    "source.excluded")
        self.assertEqual(self.inspect("deny-other/file.bin", exclusions=[str(deny)]).content_id.digest,
                         hashlib.sha256(b"allowed").hexdigest())
        (self.root / "escape").symlink_to(self.base, target_is_directory=True)
        self.reject(lambda: self.inspect("escape/root/file.bin"))
        self.reject(lambda: self.inspect("FILE.BIN"))
        self.assertEqual((deny / "file.bin").read_bytes(), b"excluded")

    def test_mount_crossing_rejected(self):
        # Host capability probe, not proof for Android or all mount types.
        if not Path("/dev/shm").is_dir() or os.stat("/dev").st_dev == os.stat("/dev/shm").st_dev:
            self.skipTest("no separate /dev/shm device for mount crossing probe")
        with tempfile.TemporaryDirectory(dir="/dev/shm", prefix="amber-qa-") as temp:
            path = Path(temp) / "fixture.bin"
            path.write_bytes(b"synthetic mount fixture")
            token = inspect_source(Path(temp), "fixture.bin", root_id="tmpfs")
            self.assertEqual(token.content_id.digest, hashlib.sha256(path.read_bytes()).hexdigest())
            self.reject(lambda: inspect_source("/dev", str(path.relative_to("/dev")),
                                               root_id="dev"), "source.mount_crossing")
            self.assertEqual(path.read_bytes(), b"synthetic mount fixture")

    def test_descriptor_cleanup_after_failures(self):
        def count():
            return len(os.listdir("/proc/self/fd"))
        before = count()
        for _ in range(12):
            self.inspect()
            self.reject(lambda: self.inspect("missing"))
            def fault(stage):
                if stage == "after_chunk":
                    raise RuntimeError("synthetic callback failure")
            with self.assertRaises(RuntimeError):
                self.inspect(chunk_size=1, fault=fault)
        self.assertEqual(count(), before)
        self.assertEqual(self.source.read_bytes(), self.data)


if __name__ == "__main__":
    unittest.main()
