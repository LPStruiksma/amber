"""Independent R0 diagnostic acceptance; synthetic directories only."""
import errno
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import android_traversal as traversal


class TraversalAcceptance(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="amber-qa-traversal-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.anchor = self.root / "private-anchor"
        self.anchor.mkdir()
        self.scratch = self.anchor / "private-scratch"
        self.scratch.mkdir()
        self.marker = self.scratch / "private-marker.bin"
        self.marker.write_bytes(b"synthetic sentinel")
        self.digest = hashlib.sha256(self.marker.read_bytes()).hexdigest()

    def safe(self, report):
        self.assertIs(report["replacement_authorized"], False)
        self.assertEqual(report["cleanup"], "not_created")
        self.assertEqual(set(report), {"schema_version", "status", "mode", "stage", "level",
            "errno_category", "exact_names", "namespace_recheck", "scratch_readable",
            "anchor_ancestors_verified", "replacement_authorized", "cleanup"})
        output = json.dumps(report)
        for secret in (str(self.root), self.anchor.name, self.scratch.name, self.marker.name, "private-error"):
            self.assertNotIn(secret, output)
        self.assertEqual(hashlib.sha256(self.marker.read_bytes()).hexdigest(), self.digest)

    def test_denial_at_entry_listing_no_fallback(self):
        with patch.object(traversal.os, "listdir", side_effect=PermissionError(errno.EACCES, "private-error")) as listing:
            with patch.object(traversal.os, "supports_fd", {listing}):
                report = traversal.diagnose(self.scratch)
                self.assertEqual(listing.call_count, 1)
        self.assertEqual((report["status"], report["mode"], report["stage"], report["level"], report["errno_category"]),
                         ("blocked", "strict", "entry_name", 1, "access_denied"))
        self.safe(report)

    def test_explicit_anchor_ancestor_alias_is_not_certified(self):
        alias = self.root / "private-alias"
        alias.symlink_to(self.root, target_is_directory=True)
        anchored = traversal.diagnose(alias / self.anchor.name / self.scratch.name,
                                      anchor=alias / self.anchor.name)
        strict = traversal.diagnose(alias / self.anchor.name / self.scratch.name)
        self.assertEqual(strict["status"], "blocked")
        self.assertEqual(anchored["status"], "partial")
        self.assertFalse(anchored["anchor_ancestors_verified"])
        self.assertEqual(anchored["exact_names"], "pass")
        self.safe(strict)
        self.safe(anchored)

    def test_real_mount_crossing_below_anchor(self):
        if not Path("/dev/shm").is_dir() or os.stat("/dev").st_dev == os.stat("/dev/shm").st_dev:
            self.skipTest("host separate tmpfs mount unavailable")
        with tempfile.TemporaryDirectory(dir="/dev/shm", prefix="amber-qa-") as temp:
            target = Path(temp)
            before = list(target.iterdir())
            strict = traversal.diagnose(target)
            blocked = traversal.diagnose(target, anchor="/dev")
            self.assertEqual(strict["status"], "ok")
            self.assertEqual((blocked["status"], blocked["stage"], blocked["level"], blocked["errno_category"]),
                             ("blocked", "mount_boundary", 1, "mount_crossing"))
            self.assertEqual(list(target.iterdir()), before)
            self.safe(strict)
            self.safe(blocked)

    def test_descendant_replacement_between_walks(self):
        moved = self.root / "retained"
        real = traversal._walk
        calls = []
        def swap(*args):
            calls.append(1)
            if len(calls) == 2:
                self.scratch.rename(moved)
                self.scratch.mkdir()
                self.marker.write_bytes(b"synthetic sentinel")
            return real(*args)
        with patch.object(traversal, "_walk", side_effect=swap):
            report = traversal.diagnose(self.scratch, anchor=self.anchor)
        self.assertEqual((report["status"], report["stage"], report["errno_category"]),
                         ("blocked", "recheck", "namespace_changed"))
        self.assertEqual(len(calls), 2)
        self.assertEqual((moved / self.marker.name).read_bytes(), b"synthetic sentinel")
        self.safe(report)

    def test_missing_mount_identity_blocks_all_modes(self):
        for kwargs in ({}, {"anchor": self.anchor}, {"ancestor_mode": "opath"}):
            with self.subTest(kwargs=kwargs), patch.object(traversal, "_mount_id", side_effect=ValueError("private-error")):
                report = traversal.diagnose(self.scratch, **kwargs)
                self.assertEqual((report["status"], report["stage"], report["level"], report["errno_category"]),
                                 ("blocked", "mount_identity", 0, "unsupported"))
                self.safe(report)

    def test_actual_cli_read_only_audit(self):
        # Audit only the diagnostic call, after imports. Reject file opens other
        # than read-only directory handles and procfs fdinfo, plus mutations.
        code = '''import codecs, json, os, sys
from tools import android_traversal as t
# Initialize the codec before auditing diagnostic file access.
codecs.lookup('ascii')
def audit(event, args):
    if event == 'open':
        path, mode, flags = args
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            raise AssertionError('write open')
        if not flags & os.O_DIRECTORY and not (isinstance(path, str) and path.startswith('/proc/self/fdinfo/')):
            raise AssertionError('unexpected file open')
    if event in ('os.mkdir', 'os.remove', 'os.rmdir', 'os.rename', 'os.link', 'os.symlink', 'os.chmod', 'os.utime', 'os.truncate'):
        raise AssertionError('mutation')
sys.addaudithook(audit)
for kwargs in ({}, {'anchor': sys.argv[2]}, {'ancestor_mode': 'opath'}):
    print(json.dumps(t.diagnose(sys.argv[1], **kwargs)))
'''
        before = self.marker.stat()
        p = subprocess.run([sys.executable, "-c", code, str(self.scratch), str(self.anchor)],
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        reports = [json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual([r["status"] for r in reports], ["ok", "partial", "partial"])
        for report in reports:
            self.safe(report)
        after = self.marker.stat()
        self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns),
                         (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns))
        self.assertEqual(list(self.scratch.iterdir()), [self.marker])

    def test_repeated_observations_close_descriptors(self):
        if not Path("/proc/self/fd").is_dir():
            self.skipTest("host descriptor accounting unavailable")
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(10):
            self.safe(traversal.diagnose(self.scratch))
            self.safe(traversal.diagnose(self.scratch, anchor=self.anchor))
            self.safe(traversal.diagnose(self.scratch / "missing", anchor=self.anchor))
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)


if __name__ == "__main__":
    unittest.main()
