import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from amber.identity import IdentityError, inspect_source, revalidate_source


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.file = self.root / "file.bin"
        self.data = b"synthetic data" * 100
        self.file.write_bytes(self.data)

    def inspect(self, name="file.bin", **kw):
        return inspect_source(self.root, name, root_id="synthetic", **kw)

    def test_digest_and_immutable_token(self):
        token = self.inspect(chunk_size=7)
        self.assertEqual(token.content_id.digest, hashlib.sha256(self.data).hexdigest())
        self.assertEqual(token.content_id.byte_length, len(self.data))
        self.assertEqual(token.file_identity.inode, self.file.stat().st_ino)
        self.assertFalse(hasattr(token, "__dict__"))
        with self.assertRaises(FrozenInstanceError):
            token.content_id.digest = "bad"
        fresh = revalidate_source(self.root, token)
        self.assertNotEqual(token.token_id, fresh.token_id)
        self.assertEqual(token.content_id, fresh.content_id)
        self.assertEqual(self.file.read_bytes(), self.data)

    def test_same_size_mtime_edit(self):
        token = self.inspect()
        old = self.file.stat()
        self.file.write_bytes(b"x" * len(self.data))
        os.utime(self.file, ns=(old.st_atime_ns, old.st_mtime_ns))
        with self.assertRaises(IdentityError):
            revalidate_source(self.root, token)
        self.assertEqual(self.file.read_bytes(), b"x" * len(self.data))

    def test_mutation_at_each_boundary(self):
        for stage in ("after_open", "after_chunk", "after_hash", "before_recheck"):
            with self.subTest(stage=stage):
                self.file.write_bytes(self.data)
                old = self.file.stat()
                fired = False
                def fault(actual):
                    nonlocal fired
                    if actual == stage and not fired:
                        fired = True
                        self.file.write_bytes(b"z" * len(self.data))
                        os.utime(self.file, ns=(old.st_atime_ns, old.st_mtime_ns))
                with self.assertRaises(IdentityError):
                    self.inspect(chunk_size=11, fault=fault)
                self.assertTrue(fired)
                self.assertEqual(self.file.read_bytes(), b"z" * len(self.data))

    def test_move_copy_and_same_bytes_replacement(self):
        token = self.inspect()
        moved = self.root / "moved.bin"
        self.file.rename(moved)
        with self.assertRaises(IdentityError):
            revalidate_source(self.root, token)
        other = self.inspect("moved.bin")
        self.assertEqual(other.content_id, token.content_id)
        shutil.copyfile(moved, self.file)
        self.assertEqual(self.inspect().content_id, token.content_id)
        with self.assertRaises(IdentityError):
            revalidate_source(self.root, token)

    def test_symlink_hardlink_fifo_and_paths(self):
        (self.root / "link").symlink_to(self.file)
        (self.root / "folder").symlink_to(self.root, target_is_directory=True)
        os.mkfifo(self.root / "fifo")
        for name in ("link", "folder/file.bin", "fifo", "../file.bin", "./file.bin", "/file.bin", "a//b", ""):
            with self.subTest(name=name), self.assertRaises(IdentityError):
                self.inspect(name)
        with self.assertRaises(IdentityError):
            inspect_source(self.root / "folder", "file.bin", root_id="synthetic")
        with self.assertRaises(IdentityError):
            self.inspect(exclusions=[str(self.file)])
        os.link(self.file, self.root / "hard")
        for name in ("file.bin", "hard"):
            with self.assertRaises(IdentityError):
                self.inspect(name)

    def test_namespace_swap(self):
        sub = self.root / "sub"
        sub.mkdir()
        (sub / "file").write_bytes(self.data)
        def fault(stage):
            if stage == "before_recheck":
                sub.rename(self.root / "old")
                sub.mkdir()
                (sub / "file").write_bytes(self.data)
        with self.assertRaises(IdentityError):
            self.inspect("sub/file", fault=fault)
        self.assertEqual((self.root / "old/file").read_bytes(), self.data)
        self.assertEqual((sub / "file").read_bytes(), self.data)

    def test_empty_and_bad_inputs(self):
        self.file.write_bytes(b"")
        self.assertEqual(self.inspect().content_id.digest, hashlib.sha256(b"").hexdigest())
        for kw in ({"chunk_size": True}, {"chunk_size": 0}, {"exclusions": "bad"}, {"exclusions": ["relative"]}):
            with self.subTest(kw=kw), self.assertRaises(IdentityError):
                self.inspect(**kw)


if __name__ == "__main__":
    unittest.main()
