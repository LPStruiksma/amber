"""Generated-media regression checks for the owner-folder HEVC workflow (amber#68)."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

import video_shrink as shrink
from tools import video_batch_canary as fixtures
from tools import video_preview as vp


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "ffmpeg/ffprobe needed for generated HEVC fixtures")
class VideoShrinkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.folder = base / "owner-selected"
        self.folder.mkdir()
        self.state = base / "state"
        self.video = self.folder / "clip.mp4"
        fixtures.generate(self.video)
        self.original_hash = digest(self.video)
        self.original_mtime = self.video.stat().st_mtime_ns

    def execute(self, *, apply=False):
        return shrink.run([self.folder], apply=apply, state_dir=self.state,
                          min_bytes=0, min_saving=0, min_free=0, timeout=600)

    def test_dry_run_measures_but_never_replaces(self):
        report = self.execute()
        self.assertEqual(report["mode"], "dry_run")
        self.assertEqual(report["would_replace"], 1, report)
        self.assertGreater(report["would_reclaim_bytes"], 0)
        print(f"Generated dry-run: {report['scanned']} videos, "
              f"{report['would_replace']} would replace, "
              f"{report['would_reclaim_bytes']} bytes would be freed")
        self.assertEqual(digest(self.video), self.original_hash)
        self.assertEqual(self.video.stat().st_mtime_ns, self.original_mtime)
        self.assertFalse((self.state / shrink.JOURNAL).exists())

    def test_second_dry_run_carries_the_first_measurement_without_encoding(self):
        first = self.execute()
        self.assertEqual((first["would_replace"], first["already_measured"]), (1, 0), first)
        with unittest.mock.patch.object(shrink.vp, "measure", side_effect=AssertionError("encoded again")):
            second = self.execute()
        self.assertEqual((second["would_replace"], second["already_measured"]), (1, 1), second)
        self.assertEqual(second["would_reclaim_bytes"], first["would_reclaim_bytes"])
        self.assertFalse((self.state / shrink.JOURNAL).exists())
        self.video.write_bytes(self.video.read_bytes() + b"\0")  # changed since: measured again
        with unittest.mock.patch.object(shrink.vp, "measure", wraps=shrink.vp.measure) as measure:
            third = self.execute()
        self.assertEqual(third["already_measured"], 0)
        self.assertEqual(measure.call_count, 1)

    def test_sigint_between_videos_ends_as_a_report(self):
        second = self.folder / "clip2.mp4"
        shutil.copy(self.video, second)
        real = shrink.vp.measure

        def measure_then_interrupt(*args, **kwargs):
            result = real(*args, **kwargs)
            os.kill(os.getpid(), __import__("signal").SIGINT)
            return result
        with unittest.mock.patch.object(shrink.vp, "measure", side_effect=measure_then_interrupt):
            report = self.execute()
        self.assertEqual(report["stop_reason"], "interrupted")
        self.assertEqual(report["would_replace"], 1)

    def test_apply_and_rerun_count_exactly_once(self):
        first = self.execute(apply=True)
        self.assertEqual(first["replaced"], 1, first)
        self.assertGreater(first["reclaimed_bytes"], 0)
        self.assertEqual(self.video.stat().st_mtime_ns, self.original_mtime)
        self.assertEqual(vp.ffprobe(self.video)["streams"][0]["codec_name"], "hevc")
        second = self.execute(apply=True)
        self.assertEqual(second["already_done"], 1, second)
        self.assertEqual(second["replaced"], 0, second)
        self.assertEqual(second["total_reclaimed_in_journal_bytes"],
                         first["reclaimed_bytes"])

    def crash_during_swap(self, phase):
        # The child exits without finally/cleanup, exercising a real persisted journal.
        code = """
import os, sys
import video_shrink as shrink
real_replace = os.replace
source = sys.argv[1]
phase = sys.argv[3]
def interrupted(src, dst):
    if str(dst) == source:
        if phase == 'after':
            real_replace(src, dst)
        os._exit(74 if phase == 'after' else 73)
    return real_replace(src, dst)
os.replace = interrupted
shrink.run([sys.argv[4]], apply=True, state_dir=sys.argv[2],
           min_bytes=0, min_saving=0, min_free=0, timeout=600)
"""
        done = subprocess.run([sys.executable, "-c", code, str(self.video),
                               str(self.state), phase, str(self.folder)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=660)
        self.assertEqual(done.returncode, 74 if phase == "after" else 73,
                         done.stdout + done.stderr)
        journal = self.state / shrink.JOURNAL
        rows = [json.loads(line) for line in journal.read_text().splitlines()]
        self.assertEqual(rows[-1]["state"], "prepared", rows)

    def test_interrupted_encode_resets_without_replacing(self):
        code = """
import os, sys
import video_shrink as shrink
def interrupted(*args, **kwargs):
    os._exit(75)
shrink.vp.measure = interrupted
shrink.run([sys.argv[1]], apply=True, state_dir=sys.argv[2],
           min_bytes=0, min_saving=0, min_free=0)
"""
        done = subprocess.run([sys.executable, "-c", code,
                               str(self.folder), str(self.state)], timeout=30)
        self.assertEqual(done.returncode, 75)
        self.assertEqual(digest(self.video), self.original_hash)
        report = self.execute(apply=True)
        self.assertEqual(report["recovered"][0]["action"], "reset")
        self.assertEqual(report["replaced"], 1)

    def test_interrupted_encode_preserves_unowned_candidate(self):
        # A preparing journal proves no swap occurred, but does not confer
        # ownership of a file occupying the deterministic candidate name.
        code = """
import os, sys
import video_shrink as shrink
def interrupted(*args, **kwargs):
    os._exit(75)
shrink.vp.measure = interrupted
shrink.run([sys.argv[1]], apply=True, state_dir=sys.argv[2],
           min_bytes=0, min_saving=0, min_free=0)
"""
        done = subprocess.run([sys.executable, "-c", code,
                               str(self.folder), str(self.state)], timeout=30)
        self.assertEqual(done.returncode, 75)
        candidate = shrink.candidate_for(self.video)
        unrelated = b"unrelated user-owned media: do not delete on recovery"
        candidate.write_bytes(unrelated)
        with self.assertRaisesRegex(shrink.pb.Refused,
                                    "unowned_video_candidate_during_recovery"):
            self.execute(apply=True)
        self.assertEqual(candidate.read_bytes(), unrelated)
        self.assertEqual(digest(self.video), self.original_hash)
        rows = [json.loads(line) for line in
                (self.state / shrink.JOURNAL).read_text().splitlines()]
        self.assertEqual(rows[-1]["state"], "preparing")
        self.assertEqual(len([r for r in rows if r["state"] == "committed"]), 0)

    def test_crash_after_rename_reconciles_once(self):
        self.crash_during_swap("after")
        report = self.execute(apply=True)
        self.assertEqual(report["replaced"], 0, report)
        self.assertEqual(report["already_done"], 1, report)
        self.assertEqual(report["recovered"][0]["action"], "committed_after_rename")
        self.assertGreater(report["total_reclaimed_in_journal_bytes"], 0)
        again = self.execute(apply=True)
        self.assertEqual(again["total_reclaimed_in_journal_bytes"],
                         report["total_reclaimed_in_journal_bytes"])
        self.assertEqual(self.video.stat().st_mtime_ns, self.original_mtime)

    def test_crash_before_rename_resumes_verified_candidate(self):
        self.crash_during_swap("before")
        self.assertEqual(digest(self.video), self.original_hash)
        report = self.execute(apply=True)
        self.assertEqual(report["replaced"], 1, report)
        self.assertEqual(report["recovered"][0]["action"], "resume_prepared")
        self.assertEqual(self.video.stat().st_mtime_ns, self.original_mtime)

    def test_unsupported_10_bit_is_not_touched(self):
        protected = self.folder / "protected.mp4"
        fixtures.generate(protected, vcodec=("libx264", "-crf", "2",
                                             "-pix_fmt", "yuv420p10le"))
        old = digest(protected)
        report = self.execute(apply=True)
        self.assertEqual(digest(protected), old)
        self.assertTrue(any("unusual-pixel-format" in k for k in report["reasons"]),
                        report)


if __name__ == "__main__":
    unittest.main()
