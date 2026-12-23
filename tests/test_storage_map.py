"""Read-only phone storage map on generated files and isolated journals."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

from PIL import Image

from tools import storage_map as sm


def jpeg(seed=1, quality=98, size=(80, 60)):
    image = Image.new("RGB", size)
    image.putdata([((x * 3 + y + seed) % 256,
                    (y * 5 + x) % 256,
                    (x + y * 2 + seed) % 256)
                   for y in range(size[1]) for x in range(size[0])])
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=quality)
    return out.getvalue()


def video_probe(codec):
    return {
        "streams": [{
            "codec_type": "video", "codec_name": codec,
            "pix_fmt": "yuv420p", "color_transfer": "bt709",
            "color_primaries": "bt709", "sample_aspect_ratio": "1:1",
            "field_order": "progressive", "width": 1920, "height": 1080,
            "avg_frame_rate": "30/1", "duration": "30.0",
            "side_data_list": []
        }],
        "format": {"duration": "30.0"}
    }


class StorageMapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "phone"
        self.root.mkdir()
        (self.root / "DCIM").mkdir()
        (self.root / "Pictures").mkdir()
        (self.root / "Downloads").mkdir()
        (self.root / "Android" / "media" / "com.whatsapp").mkdir(parents=True)
        (self.root / "Android" / "data" / "com.example.app").mkdir(parents=True)
        (self.root / "Android" / "obb" / "com.example.game").mkdir(parents=True)
        self.files = {
            self.root / "DCIM" / "photo.jpg": jpeg(1),
            self.root / "DCIM" / "photo-copy.jpg": jpeg(1),
            self.root / "Pictures" / "old.jpg": jpeg(2, quality=60),
            self.root / "Pictures" / "cover.png": b"\x89PNG\r\n\x1a\nsynthetic",
            self.root / "Downloads" / "archive.zip": b"Z" * 1234,
            self.root / "Downloads" / "voice.mp3": b"M" * 45,
            self.root / "Android" / "media" / "com.whatsapp" / "video.mp4": b"H" * 500,
            self.root / "Android" / "data" / "com.example.app" / "blob.bin": b"B" * 99,
            self.root / "Android" / "obb" / "com.example.game" / "pack.obb": b"O" * 222,
        }
        for path, data in self.files.items():
            path.write_bytes(data)
        self.state = self.base / "state"
        self.state.mkdir()

    def snapshot(self):
        return {path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.files}

    def journals(self):
        archive = [
            {"path": "/local/photo.jpg", "state": "committed",
             "method": "resave_q92 psnr=44.0", "old": {"stat": [1, 2, 1000]},
             "saved_bytes": 207},
            {"path": "/local/duplicate.jpg", "state": "deleted",
             "size": 500}
        ]
        video = [
            {"path": "/local/clip.mp4", "state": "committed",
             "old": {"stat": [1, 2, 1000]}, "saved_bytes": 300}
        ]
        (self.state / sm.ARCHIVE_JOURNAL).write_text(
            "".join(json.dumps(row) + "\n" for row in archive))
        (self.state / sm.VIDEO_JOURNAL).write_text(
            "".join(json.dumps(row) + "\n" for row in video))

    def test_scans_by_top_level_and_android_package_read_only(self):
        before = self.snapshot()
        self.journals()

        def probe(path):
            return video_probe("h264")

        with mock.patch.object(sm.video_preview, "ffprobe", side_effect=probe):
            report = sm.scan([self.root], state_dir=self.state)

        self.assertEqual(self.snapshot(), before)
        self.assertEqual(report["status"], "ok", report["diagnostics"])
        self.assertEqual(report["folders"]["DCIM"]["kinds"]["jpeg"]["files"], 2)
        self.assertEqual(report["folders"]["Pictures"]["kinds"]["png"]["files"], 1)
        self.assertEqual(report["folders"]["Downloads"]["kinds"]["documents_archives"]["bytes"], 1234)
        self.assertEqual(report["folders"]["Android/media/com.whatsapp"]["kinds"]["video_h264"]["files"], 1)
        self.assertEqual(report["folders"]["Android/media"]["bytes"], 500)
        self.assertEqual(report["folders"]["Android/data/com.example.app"]["bytes"], 99)
        self.assertEqual(report["folders"]["Android/data"]["bytes"], 99)
        self.assertEqual(report["folders"]["Android/obb/com.example.game"]["bytes"], 222)
        self.assertEqual(report["folders"]["Android/obb"]["bytes"], 222)
        self.assertEqual(report["photo_refusal_reasons"]["already_quality_60"], 1)
        self.assertEqual(report["already_freed"]["archive_resave_bytes"], 207)
        self.assertEqual(report["already_freed"]["archive_dupes_bytes"], 500)
        self.assertEqual(report["already_freed"]["archive_resave_files"], 1)
        self.assertEqual(report["already_freed"]["archive_dupe_files"], 1)
        self.assertEqual(report["already_freed"]["video_shrink_bytes"], 300)
        self.assertEqual(report["already_freed"]["video_shrink_files"], 1)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            sm.print_summary(report)
        self.assertIn("DCIM", output.getvalue())
        self.assertIn("Already freed:", output.getvalue())
        self.assertIn("Q92 photo refusal reasons: already_quality_60=1", output.getvalue())
        self.assertIn("Largest remaining storage observations:", output.getvalue())
        self.assertIn("Exact duplicate media", output.getvalue())
        print("\nGenerated storage-map fixture output:\n" + output.getvalue())
        self.assertAlmostEqual(report["opportunities"]["q92_resave"]["ratio"], 0.207)
        self.assertAlmostEqual(report["opportunities"]["h264_to_hevc"]["ratio"], 0.3)
        self.assertEqual(report["opportunities"]["exact_duplicates"]["extra_files"], 1)
        self.assertEqual(report["opportunities"]["exact_duplicates"]["estimated_saved_bytes"],
                         len(jpeg(1)))
        self.assertEqual(report["opportunities"]["android_media_bytes"], 500)

    def test_hardlinked_duplicate_is_counted_as_a_refusal(self):
        data = jpeg(17)
        keep = self.root / "DCIM" / "copy-a.jpg"
        linked = self.root / "DCIM" / "copy-b.jpg"
        keep.write_bytes(data)
        linked.write_bytes(data)
        os.link(linked, self.base / "outside-hardlink.jpg")
        with mock.patch.object(sm.video_preview, "ffprobe",
                               side_effect=lambda _path: video_probe("h264")):
            report = sm.scan([self.root], state_dir=self.base / "empty-state")
        self.assertEqual(report["duplicate_refusal_reasons"]["ambiguous_file"], 1)
        self.assertEqual(report["duplicate_candidate_files"], 1)
        self.assertGreater(report["duplicate_candidate_bytes"], 0)

    def test_video_codec_split_and_default_hevc_estimate_zero(self):
        (self.root / "DCIM" / "clip-hevc.mp4").write_bytes(b"V" * 200)
        (self.root / "DCIM" / "clip-other.mkv").write_bytes(b"V" * 300)

        def probe(path):
            return video_probe("hevc" if "hevc" in path.name else
                               "vp9" if "other" in path.name else "h264")

        with mock.patch.object(sm.video_preview, "ffprobe", side_effect=probe):
            report = sm.scan([self.root], state_dir=self.base / "empty-state")
        kinds = report["totals"]["kinds"]
        self.assertEqual(kinds["video_h264"]["files"], 1)
        self.assertEqual(kinds["video_hevc"]["files"], 1)
        self.assertEqual(kinds["video_other"]["files"], 1)
        self.assertEqual(report["opportunities"]["h264_to_hevc"]["ratio"], 0.0)

    def test_unreadable_android_subfolder_keeps_raw_errno_text(self):
        blocked = self.root / "Android" / "data" / "com.example.app"
        real_scandir = os.scandir

        def scandir(path):
            if Path(path) == blocked:
                raise PermissionError(13, "Permission denied", str(path))
            return real_scandir(path)

        with mock.patch.object(sm.os, "scandir", side_effect=scandir):
            report = sm.scan([self.root], state_dir=self.base / "empty-state")
        self.assertEqual(report["status"], "partial")
        matching = [item for item in report["unreadable_folders"]
                    if item["folder"] == str(blocked)]
        self.assertEqual(len(matching), 1)
        self.assertIn("Permission denied", matching[0]["error"])
        self.assertIn("13", matching[0]["error"])
        self.assertTrue(report["folders"]["Android/data/com.example.app"]["unreadable"]
                        .startswith("unreadable:PermissionError:"))
        self.assertEqual(report["folders"]["Android/data"]["unreadable_subfolders"],
                         ["Android/data/com.example.app"])

    def test_main_writes_only_report_and_job_status_not_media(self):
        before = self.snapshot()
        target = self.base / "reports" / "map.json"
        with mock.patch.object(sm.video_preview, "ffprobe",
                               side_effect=lambda _path: video_probe("h264")):
            code = sm.main(["--root", str(self.root), "--state-dir", str(self.state),
                            "--out", str(target)])
        self.assertEqual(code, 0)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(target.is_file())
        self.assertTrue((self.state / "status" / "storage_map.json").is_file())
        self.assertEqual(json.loads(target.read_text())["status"], "ok")

    def test_ctrl_c_leaves_no_partial_report(self):
        target = self.base / "reports" / "interrupted.json"
        with mock.patch.object(sm, "scan", side_effect=KeyboardInterrupt):
            code = sm.main(["--root", str(self.root), "--state-dir", str(self.state),
                            "--out", str(target)])
        self.assertEqual(code, 130)
        self.assertFalse(target.exists())
        self.assertFalse(list(target.parent.glob("*.tmp")) if target.parent.exists() else [])

    def test_report_path_must_be_outside_scanned_media(self):
        with self.assertRaisesRegex(ValueError, "report must be outside"):
            sm._validate_outputs([self.root], self.state, self.root / "storage-map.json")
        with self.assertRaisesRegex(ValueError, "filesystem root"):
            sm._validate_outputs([Path("/")], self.state, self.base / "report.json")
        with self.assertRaisesRegex(ValueError, "AMBER state directory"):
            sm._validate_outputs([self.root], self.state, self.state / "archive_journal.jsonl")

    def test_report_is_complete_json_and_contains_no_stdout_path_assumption(self):
        report = sm.scan([self.root], state_dir=self.base / "empty-state")
        target = self.base / "reports" / "map.json"
        sm.write_report(target, report)
        loaded = json.loads(target.read_text())
        self.assertEqual(loaded["schema_version"], 1)
        self.assertTrue(loaded["read_only"])
        self.assertFalse(list(target.parent.glob("*.tmp")))

    # ---------- Sources: the setting that lets storage fill (amber#77) ----------

    def put(self, relative, size, days_ago=3):
        """A sparse file of this size, last written so many days ago."""
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as stream:
            stream.truncate(size)
        when = time.time() - days_ago * 86400
        os.utime(path, (when, when))
        return path

    def sources(self, codec=lambda path: "h264"):
        """Scan without hashing the big sparse files; returns the section and what is printed."""
        with mock.patch.object(sm.video_preview, "ffprobe",
                               side_effect=lambda path: video_probe(codec(path))), \
                mock.patch.object(sm.archive_shrink, "duplicate_groups", return_value=[]):
            report = sm.scan([self.root], state_dir=self.state)
        json.dumps(report)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            sm.print_summary(report)
        return report["sources"], output.getvalue()

    def test_sources_names_camera_and_messenger_settings_with_gb_a_month(self):
        for number in range(4):
            self.put(f"DCIM/Camera/clip{number}.mp4", 200_000_000)  # 53 Mbit/s
        self.put("DCIM/Camera/small.mp4", 5_000_000)  # 1.3 Mbit/s: not what a camera setting causes
        self.put("DCIM/Camera/old.mp4", 900_000_000, days_ago=45)
        media = "Android/media/com.whatsapp/WhatsApp/Media/"
        self.put(media + "WhatsApp Video/VID-1.mp4", 300_000_000)
        self.put(media + "WhatsApp Video/VID-0.mp4", 150_000_000, days_ago=40)
        self.put(media + "WhatsApp Video/Sent/VID-2.mp4", 700_000_000)
        self.put(media + ".Statuses/s.mp4", 700_000_000)
        self.put("Movies/Telegram/t.mp4", 250_000_000)
        sources, printed = self.sources()
        self.assertEqual([(tip["source"], tip["avoided_bytes_per_month"]) for tip in sources["tips"]],
                         [("WhatsApp", 300_000_000), ("Telegram", 250_000_000), ("camera video", 200_000_000)])
        self.assertEqual(sources["camera_h264_high_bitrate"]["files"], 4)
        self.assertIn("up to 0.30 GB a month. WhatsApp > Settings > Storage and data", printed)
        self.assertIn("the 30 days before: 0.15 GB", printed)
        self.assertIn("camera video: 0.20 GB a month. Samsung Camera > Settings", printed)
        self.assertNotIn(str(self.root), printed)
        self.assertNotIn("clip0", json.dumps(sources))
        print("\nGenerated Sources output:\n" + printed[printed.index("Sources"):])

    def test_sources_prints_nothing_without_evidence(self):
        self.put("DCIM/Camera/new.mp4", 900_000_000)
        self.put("DCIM/Camera/photo.heic", 3_000_000)
        self.put("Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images/a.webp", 1_000_000)
        self.put("Movies/film.mp4", 900_000_000)
        sources, printed = self.sources(
            lambda path: "hevc" if "Camera" in path.parts else "h264")
        self.assertEqual(sources["tips"], [])
        self.assertNotIn("Sources", printed)
        self.assertEqual(sources["camera_video_by_codec"]["video_hevc"]["files"], 1)
        self.assertEqual(sources["camera_photo_by_format"]["heic_heif"]["files"], 1)

    def test_sources_is_quiet_once_the_camera_setting_is_on(self):
        self.put("DCIM/Camera/before.mp4", 900_000_000, days_ago=9)
        self.put("DCIM/Camera/after.mp4", 300_000_000, days_ago=2)
        sources, _ = self.sources(lambda path: "hevc" if path.stem == "after" else "h264")
        self.assertTrue(sources["camera_setting_already_on"])
        self.assertEqual(sources["tips"], [])

    def test_sources_counts_a_video_amber_already_shrunk_as_the_camera_wrote_it(self):
        shrunk = self.put("DCIM/Camera/clip.mp4", 300_000_000)
        alias = self.base / "shared"  # Termux names the same folder ~/storage/shared
        alias.symlink_to(self.root)
        (self.state / sm.VIDEO_JOURNAL).write_text(json.dumps({
            "path": str(alias / "DCIM/Camera/clip.mp4"), "state": "committed", "saved_bytes": 600_000_000,
            "old": {"stat": [1, 2, 900_000_000]}, "final": {"stat": [1, 3, shrunk.stat().st_size]}}) + "\n")
        sources, printed = self.sources(lambda path: "hevc" if path == shrunk else "h264")
        self.assertFalse(sources["camera_setting_already_on"])
        self.assertEqual(sources["tips"][0]["avoided_bytes_per_month"], 600_000_000)
        self.assertIn("1 of them shrunk by AMBER since", printed)

    def test_sources_survives_a_probe_without_duration(self):
        self.put("DCIM/Camera/clip.mp4", 900_000_000)
        probe = video_probe("h264")
        probe["format"] = {"duration": "N/A"}
        with mock.patch.object(sm.video_preview, "eligibility", return_value=(None, "small")), \
                mock.patch.object(sys.modules[__name__], "video_probe", return_value=probe):
            sources, _ = self.sources()
        self.assertEqual(sources["camera_h264_unknown_bitrate_files"], 1)
        self.assertEqual(sources["tips"], [])


if __name__ == "__main__":
    unittest.main()
