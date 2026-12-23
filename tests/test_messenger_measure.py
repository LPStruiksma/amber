"""Messenger media measurement on generated trees only; nothing in a messenger folder may change."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.test_storage_map import jpeg, video_probe
from tools import messenger_measure as mm

WHATSAPP = "Android/media/com.whatsapp/WhatsApp/Media/"
HAVE_VIDEO = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "phone"
        self.state = self.base / "state"
        self.root.mkdir()
        self.state.mkdir()

    def put(self, relative, data=None, size=None):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as stream:
            stream.write(data or b"")
            if size:
                stream.truncate(size)
        return path

    def snapshot(self):
        return {str(path): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
                for path in self.root.rglob("*") if path.is_file()}

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mm.main(["--root", str(self.root), "--state-dir", str(self.state),
                            "--out", str(self.base / "report.json"), *args])
        return code, out.getvalue(), err.getvalue()


class Counting(Base):
    """Sparse files stand for big videos; the probe is faked, the counting is real."""

    def measure(self, codec=lambda path: "h264", ratio=0.5, **kw):
        fake = dict(videos=3, bytes=100, saved_bytes=50, under_minimum=0, failures=[], stopped=None, ratio=ratio, rows=[])
        with mock.patch.object(mm.video_preview, "ffprobe", side_effect=lambda path: video_probe(codec(path))), \
                mock.patch.object(mm, "sample_ratio", return_value=fake):
            return mm.measure(self.root, state_dir=self.state, **kw)

    def test_a_forwarded_clip_counts_once_as_duplicate_and_never_also_as_shrinkable(self):
        for place in ("WhatsApp Video/VID-1.mp4", "WhatsApp Video/Sent/VID-2.mp4"):
            self.put(WHATSAPP + place, b"clip", 30_000_000)
        self.put("Movies/Telegram/same.mp4", b"clip", 30_000_000)
        self.put(WHATSAPP + "WhatsApp Video/other.mp4", b"other", 40_000_000)
        self.put("DCIM/Camera/same.mp4", b"clip", 30_000_000)  # not a messenger folder
        report = self.measure()
        self.assertEqual((report["duplicates"]["groups"], report["duplicates"]["extra_files"]), (1, 2))
        self.assertEqual(report["duplicates"]["bytes"], 60_000_000)
        self.assertEqual(report["videos"]["eligible_files"], 2)
        self.assertEqual(report["videos"]["eligible_bytes"], 70_000_000)
        self.assertEqual(report["videos"]["eligible_but_duplicate_files"], 2)
        self.assertEqual(report["videos"]["shrinkable_bytes"], 35_000_000)
        self.assertEqual(report["gain_bytes"], 95_000_000)
        self.assertEqual(report["verdict"], "killed")
        self.assertEqual(report["totals"]["files"], 4)

    def test_refusals_keep_their_reason_and_databases_are_only_counted_by_size(self):
        self.put(WHATSAPP + "WhatsApp Video/hevc.mp4", b"a", 30_000_000)
        self.put(WHATSAPP + "WhatsApp Video/small.mp4", b"b", 5_000_000)
        database = self.put("Android/media/com.whatsapp/WhatsApp/Databases/msgstore.db.crypt15", b"private")
        opened = []
        real = open

        def watch(path, *args, **kw):
            opened.append(str(path))
            return real(path, *args, **kw)
        with mock.patch("builtins.open", side_effect=watch):
            report = self.measure(lambda path: "hevc" if path.stem == "hevc" else "h264")
        self.assertEqual(report["videos"]["refusal_reasons"], {"not-h264:hevc": 1, "small": 1})
        self.assertNotIn(str(database), opened)
        self.assertEqual(report["apps"]["WhatsApp"]["kinds"]["other"]["bytes"], 7)

    def test_verdict_goes_on_at_two_gb_and_stays_open_when_the_ratio_is_unknown(self):
        self.put(WHATSAPP + "WhatsApp Video/a.mp4", b"a", 3_000_000_000)
        with mock.patch.object(mm.archive_shrink, "duplicate_groups", return_value=[]):
            self.assertEqual(self.measure(ratio=0.7)["verdict"], "go on")
            self.assertEqual(self.measure(ratio=0.3)["verdict"], "killed")
            unknown = self.measure(ratio=None)
        self.assertEqual((unknown["verdict"], unknown["videos"]["shrinkable_bytes"]), ("undecided", None))
        self.assertEqual(self.measure_text(unknown).count("unknown"), 3)

    def test_a_missing_ffprobe_or_failed_hash_never_reads_as_killed(self):
        path = self.put(WHATSAPP + "WhatsApp Video/a.mp4", b"a", 3_000_000_000)
        with mock.patch.object(mm.archive_shrink, "duplicate_groups", return_value=[]), \
                mock.patch.object(mm.video_preview, "ffprobe", side_effect=FileNotFoundError(2, "No such file", "ffprobe")):
            report = mm.measure(self.root, state_dir=self.state)
        self.assertEqual((report["verdict"], report["unmeasured_bytes"]), ("undecided", 3_000_000_000))
        self.assertIn("Not measured: 3.00 GB", self.measure_text(report))

        def failed(roots, errors, progress=None):
            errors.append(dict(stage="hash", path=str(path), error="OSError: [Errno 5] Input/output error"))
            return []
        with mock.patch.object(mm.archive_shrink, "duplicate_groups", side_effect=failed):
            self.assertEqual(self.measure(ratio=0.1)["verdict"], "undecided")

    def test_a_small_unreadable_video_does_not_block_the_verdict(self):
        self.put(WHATSAPP + "WhatsApp Video/a.mp4", b"a", 30_000_000)
        with mock.patch.object(mm.video_preview, "ffprobe", side_effect=RuntimeError("moov atom not found")):
            self.assertEqual(mm.measure(self.root, state_dir=self.state)["verdict"], "killed")

    def test_the_journal_ratio_alone_never_says_go_on(self):
        self.put(WHATSAPP + "WhatsApp Video/a.mp4", b"a", 4_000_000_000)
        (self.state / mm.sm.VIDEO_JOURNAL).write_text(json.dumps(
            {"path": "/x.mp4", "state": "committed", "saved_bytes": 60, "old": {"stat": [1, 2, 100]}}) + "\n")
        with mock.patch.object(mm.archive_shrink, "duplicate_groups", return_value=[]):
            self.assertEqual(self.measure(ratio=None)["verdict"], "undecided")

    def measure_text(self, report):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            mm.print_summary(report)
        return out.getvalue()

    def test_the_journal_of_camera_videos_is_only_a_fallback_and_says_so(self):
        self.put(WHATSAPP + "WhatsApp Video/a.mp4", b"a", 30_000_000)
        (self.state / mm.sm.VIDEO_JOURNAL).write_text(json.dumps(
            {"path": "/x.mp4", "state": "committed", "saved_bytes": 60, "old": {"stat": [1, 2, 100]}}) + "\n")
        self.assertEqual(self.measure(ratio=0.3)["videos"]["saving_ratio"], 0.3)
        report = self.measure(ratio=None)
        self.assertEqual(report["videos"]["saving_ratio"], 0.6)
        self.assertIn("likely too high", report["videos"]["ratio_source"])

    def test_no_messenger_folder_and_an_unreadable_one_are_told_apart(self):
        self.assertEqual(self.measure()["verdict_reason"], "no messenger folder found")
        folder = self.root / "Android/media/com.whatsapp"
        folder.mkdir(parents=True)
        real = os.lstat

        def refuse(path, *args, **kw):
            if str(path) == str(folder):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kw)
        with mock.patch.object(mm.os, "lstat", side_effect=refuse):
            report = self.measure()
        self.assertEqual((report["verdict"], report["verdict_reason"]), ("killed", "no messenger folder can be read"))
        self.assertEqual(report["status"], "partial")
        self.assertIn("Permission denied", json.dumps(report["diagnostics"]))


class RealTools(Base):
    def test_photos_only_run_changes_nothing_and_prints_no_path(self):
        self.put(WHATSAPP + "WhatsApp Images/IMG-1.jpg", jpeg(1))
        self.put(WHATSAPP + "WhatsApp Images/Sent/IMG-2.jpg", jpeg(1))
        self.put("Pictures/Telegram/other.jpg", jpeg(2))
        before = self.snapshot()
        code, out, err = self.cli()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("1 extra copies (1 groups", out)
        self.assertNotIn("IMG-", out)
        report = json.loads((self.base / "report.json").read_text())
        self.assertEqual(len(report["duplicates"]["paths"]), 1)
        status = (self.state / "status" / "messenger_measure.json").read_text()
        self.assertNotIn("IMG-", status)

    def test_report_inside_shared_storage_is_refused(self):
        code, _, err = self.cli("--out", str(self.root / "report.json"))
        self.assertEqual(code, 2)
        self.assertIn("outside all scanned folders", err)
        self.assertEqual(self.cli("--samples", "-1")[0], 2)

    @unittest.skipUnless(HAVE_VIDEO, "ffmpeg/ffprobe not installed")
    def test_the_ratio_is_measured_on_the_messenger_videos_themselves(self):
        folder = self.root / (WHATSAPP + "WhatsApp Video")
        folder.mkdir(parents=True)
        for name, options in (("fat", ["-b:v", "6M", "-minrate", "6M", "-maxrate", "6M", "-bufsize", "6M"]),
                              ("lean", ["-crf", "38"])):
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=6",
                            "-c:v", "libx264", "-preset", "ultrafast" if name == "fat" else "medium", "-pix_fmt", "yuv420p",
                            *options, str(folder / f"{name}.mp4")], check=True)
        shutil.copyfile(folder / "fat.mp4", folder / "fat-again.mp4")
        before = self.snapshot()
        temp = self.base / "tmp"
        temp.mkdir()
        with mock.patch.object(mm.sm, "VIDEO_MIN_BYTES", 1), mock.patch.object(tempfile, "tempdir", str(temp)):
            code, out, err = self.cli()
        self.assertEqual(code, 0, out + err)
        print("\n" + out.replace(str(self.base), "<temp>"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(temp.iterdir()), [])
        video = json.loads((self.base / "report.json").read_text())["videos"]
        self.assertEqual((video["sample"]["videos"], video["sample"]["failures"]), (2, []))
        self.assertEqual(video["sample"]["under_minimum"], 1)  # the lean clip is not worth a re-encode
        self.assertGreater(video["saving_ratio"], 0.25)
        self.assertEqual(video["eligible_but_duplicate_files"], 1)

    def test_a_clip_that_cannot_be_encoded_keeps_the_raw_error(self):
        path = self.put(WHATSAPP + "WhatsApp Video/a.mp4", b"not a video", 30_000)
        with mock.patch.object(mm.video_preview, "ffprobe", return_value=video_probe("h264")), \
                mock.patch.object(mm.video_preview, "run", return_value=(False, "exit 1; stderr: 'moov atom not found'", "")):
            sample = mm.sample_ratio([(str(path), 30_000)], 12)
        self.assertIsNone(sample["ratio"])
        self.assertIn("moov atom not found", sample["failures"][0]["error"])
        stopped = mm.sample_ratio([(str(path), 30_000)], 12, budget=0)
        self.assertIn("time budget", stopped["stopped"])


if __name__ == "__main__":
    unittest.main()
