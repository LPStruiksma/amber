"""Read-only storage inventory and opportunity estimate for AMBER.

The report is local to the phone. No media file is opened for writing, replaced,
renamed or deleted. The only writes are the completed JSON report and the normal
AMBER job-status file. Video codec inspection uses ffprobe; eligibility is checked
with video_preview.eligibility and does not encode.
"""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
import traceback

try:
    from . import archive_shrink
    from . import job_status
    from . import video_preview
except ImportError:
    import archive_shrink
    import job_status
    import video_preview

try:
    import video_shrink
    VIDEO_MIN_BYTES = video_shrink.MIN_BYTES
except ImportError:
    VIDEO_MIN_BYTES = 20 * 1000 * 1000

SCHEMA_VERSION = 1
DEFAULT_ROOT = "/storage/emulated/0"
STATE_DIR = Path.home() / ".local/share/amber"
ARCHIVE_JOURNAL = "archive_journal.jsonl"
VIDEO_JOURNAL = "video_shrink.jsonl"

IMAGE_JPEG = {".jpg", ".jpeg"}
IMAGE_HEIF = {".heic", ".heif"}
IMAGE_PNG = {".png"}
IMAGE_OTHER = {".gif", ".webp", ".bmp", ".tif", ".tiff", ".dng", ".raw", ".cr2",
               ".nef", ".arw", ".orf", ".rw2", ".avif"}
AUDIO = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma", ".amr"}
DOCUMENTS = {
    ".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".csv", ".xls",
    ".xlsx", ".ods", ".ppt", ".pptx", ".odp", ".epub", ".json", ".xml",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".zst", ".tgz",
    ".iso", ".apk", ".db", ".sqlite", ".html", ".htm"
}
VIDEO_EXT = video_preview.VIDEO_EXT
VIDEO_TYPES = ("video_h264", "video_hevc", "video_other")
KINDS = ("jpeg", "heic_heif", "png", "other_images", *VIDEO_TYPES,
         "audio", "documents_archives", "other")
GIB = 1024 ** 3
GB = 1_000_000_000

# "Sources": what arrived lately, and the one phone setting that would have kept it small.
SOURCE_DAYS = 30
SOURCE_MIN_BYTES = 100 * 1000 * 1000  # under 0.1 GB a month a setting is not worth changing
HIGH_BITRATE = 10_000_000  # bit/s; phone cameras record H.264 above this, received clips stay below
HEVC_FLOOR_RATIO = 0.25  # no journal sample yet: the least AMBER accepts for a video swap
WHATSAPP_RECEIVED = ("whatsapp images", "whatsapp video", "whatsapp animated gifs",
                     "whatsapp audio", "whatsapp documents")
CAMERA_TIP = ("Samsung Camera > Settings > Advanced video options > High efficiency videos: on "
              "(on newer One UI versions: Settings > Video format)")
CAMERA_CITE = "https://www.samsung.com/us/support/answer/ANS10001353"
MESSENGER_TIPS = {
    "WhatsApp": ("WhatsApp > Settings > Storage and data > Media auto-download: untick videos, photos, "
                 "audio and documents (Media visibility only hides files from the gallery)",
                 "https://faq.whatsapp.com/366146522333492/?cms_platform=android"),
    "WhatsApp Business": ("WhatsApp Business > Settings > Storage and data > Media auto-download: untick "
                          "videos, photos, audio and documents",
                          "https://faq.whatsapp.com/366146522333492/?cms_platform=android"),
    "Telegram": ("Telegram > Settings > Data and Storage > Save to Gallery: off",
                 "https://bugs.telegram.org/c/11028"),
}


def classify_extension(path):
    ext = path.suffix.casefold()
    if ext in IMAGE_JPEG:
        return "jpeg"
    if ext in IMAGE_HEIF:
        return "heic_heif"
    if ext in IMAGE_PNG:
        return "png"
    if ext in IMAGE_OTHER:
        return "other_images"
    if ext in AUDIO:
        return "audio"
    if ext in DOCUMENTS:
        return "documents_archives"
    if ext in VIDEO_EXT:
        return "video_other"
    return "other"


def _new_bucket():
    return {"files": 0, "bytes": 0,
            "kinds": {kind: {"files": 0, "bytes": 0} for kind in KINDS}}


def _add_file(report, bucket, kind, size):
    row = report["folders"].setdefault(bucket, _new_bucket())
    row["files"] += 1
    row["bytes"] += size
    row["kinds"][kind]["files"] += 1
    row["kinds"][kind]["bytes"] += size
    total = report["totals"]
    total["files"] += 1
    total["bytes"] += size
    total["kinds"][kind]["files"] += 1
    total["kinds"][kind]["bytes"] += size
    callback = report.get("_progress_callback")
    if callback and total["files"] % 100 == 0:
        callback(phase="inventory", files=total["files"], bytes=total["bytes"])


def _diagnostic(report, stage, path, exc, *, trace=True):
    item = {"stage": stage, "path": str(path),
            "error": f"{type(exc).__name__}: {exc}"}
    if trace:
        item["trace"] = traceback.format_exc()
    report["diagnostics"].append(item)


def _unreadable(report, bucket, path, exc):
    report["unreadable_folders"].append({
        "folder": str(path), "error": f"{type(exc).__name__}: {exc}",
        "unreadable": f"unreadable:{type(exc).__name__}: {exc}"
    })
    report["folders"].setdefault(bucket, _new_bucket())
    report["folders"][bucket]["unreadable"] = f"unreadable:{type(exc).__name__}: {exc}"
    _diagnostic(report, "list_directory", path, exc)


def messenger_of(path):
    """The app that saved a received file here by itself, or None. What the owner sent does not count."""
    parts = [part.casefold() for part in Path(path).parts[:-1]]
    if any(part in ("sent", ".statuses") for part in parts):
        return None
    if any(part in WHATSAPP_RECEIVED or part.replace("whatsapp business", "whatsapp") in WHATSAPP_RECEIVED
           for part in parts):
        business = "com.whatsapp.w4b" in parts or any(part.startswith("whatsapp business") for part in parts)
        return "WhatsApp Business" if business else "WhatsApp"
    # "Save to Gallery" writes Pictures/Telegram and Movies/Telegram next to Telegram's own cache.
    if any(pair in (("pictures", "telegram"), ("movies", "telegram")) for pair in zip(parts, parts[1:])):
        return "Telegram"
    return None


def is_camera(path):
    parts = [part.casefold() for part in Path(path).parts[:-1]]
    return ("dcim", "camera") in zip(parts, parts[1:])


def _note_source(report, path, info, kind, probed):
    """Keep what the Sources section needs about one recent file; the paths stay in memory only."""
    age_days = (report["_now"] - info.st_mtime) / 86400
    if not 0 <= age_days < 2 * SOURCE_DAYS:
        return
    recent = age_days < SOURCE_DAYS
    app = messenger_of(path)
    if app:
        row = report["_messengers"].setdefault(app, {"files": 0, "bytes": 0, "earlier_files": 0, "earlier_bytes": 0})
        row["files" if recent else "earlier_files"] += 1
        row["bytes" if recent else "earlier_bytes"] += info.st_size
    elif recent and is_camera(path):
        if path.suffix.casefold() in VIDEO_EXT:
            report["_camera_videos"].append((str(path), info.st_size, info.st_mtime, kind, _duration(probed)))
        elif kind in ("jpeg", "heic_heif", "png", "other_images"):
            row = report["_camera_photos"].setdefault(kind, {"files": 0, "bytes": 0})
            row["files"] += 1
            row["bytes"] += info.st_size


def _duration(probed):
    try:
        return float(((probed or {}).get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0


def build_sources(report, history):
    """Name the setting that lets storage fill, with the GB a month it would have avoided."""
    ratio = history["hevc_ratio"]
    ratio_source = "video_shrink journal"
    if ratio is None:
        ratio, ratio_source = HEVC_FLOOR_RATIO, "no journal sample yet; AMBER's 25% minimum per video"
    codecs, high, unknown = {}, {"files": 0, "bytes": 0, "avoided": 0, "shrunk_files": 0}, 0
    newest = {"video_h264": 0.0, "video_hevc": 0.0}
    for name, size, mtime, kind, duration in report["_camera_videos"]:
        saved = None
        done = history["video_committed"].get(os.path.realpath(name))
        if done and done["new_size"] == size:
            # AMBER already swapped this one: the camera wrote the larger H.264 file.
            kind, size, saved = "video_h264", done["old_size"], done["saved_bytes"]
        row = codecs.setdefault(kind, {"files": 0, "bytes": 0})
        row["files"] += 1
        row["bytes"] += size
        if kind in newest:
            newest[kind] = max(newest[kind], mtime)
        if kind != "video_h264":
            continue
        if duration <= 0:
            unknown += 1
        elif size * 8 / duration >= HIGH_BITRATE:
            high["files"] += 1
            high["bytes"] += size
            high["shrunk_files"] += saved is not None
            high["avoided"] += saved if saved is not None else int(size * ratio)
    # A newer recording that is HEVC as it left the camera shows the setting is on by now.
    switched = newest["video_hevc"] > newest["video_h264"] > 0
    tips = []
    if high["avoided"] >= SOURCE_MIN_BYTES and not switched:
        tips.append({"source": "camera video", "setting": CAMERA_TIP, "cite": CAMERA_CITE,
                     "avoided_bytes_per_month": high["avoided"],
                     "detail": f"{high['files']} H.264 videos at high bitrate, {_human_bytes(high['bytes'])} as recorded"
                               + (f", {high['shrunk_files']} of them shrunk by AMBER since" if high["shrunk_files"] else "")
                               + f"; saving ratio {ratio:.1%} ({ratio_source})"})
    for app, row in sorted(report["_messengers"].items()):
        if row["bytes"] >= SOURCE_MIN_BYTES:
            setting, cite = MESSENGER_TIPS[app]
            tips.append({"source": app, "setting": setting, "cite": cite, "avoided_bytes_per_month": row["bytes"],
                         "upper_bound": True,
                         "detail": f"{row['files']} received files; the {SOURCE_DAYS} days before: "
                                   f"{_human_bytes(row['earlier_bytes'])}; what you open by hand still arrives"})
    tips.sort(key=lambda item: (-item["avoided_bytes_per_month"], item["source"]))
    return {"days": SOURCE_DAYS, "camera_video_by_codec": codecs, "camera_photo_by_format": report["_camera_photos"],
            "camera_h264_high_bitrate": high, "camera_h264_unknown_bitrate_files": unknown,
            "camera_setting_already_on": switched, "messengers": report["_messengers"], "tips": tips}


def _video_details(path, size, report):
    """Probe once, then reuse the result for the existing eligibility rules."""
    try:
        probed = video_preview.ffprobe(path)
    except Exception as exc:
        _diagnostic(report, "ffprobe", path, exc)
        report["video_refusal_reasons"][f"ffprobe:{type(exc).__name__}: {exc}"] += 1
        return "video_other", None, None

    streams = probed.get("streams", [])
    videos = [s for s in streams if s.get("codec_type") == "video"]
    codec = videos[0].get("codec_name") if videos else None
    kind = ("video_h264" if codec == "h264" else
            "video_hevc" if codec in ("hevc", "h265") else "video_other")
    details, reason = video_preview.eligibility(
        path, size, VIDEO_MIN_BYTES, probe=lambda _path: probed)
    if details is None:
        report["video_refusal_reasons"][reason] += 1
    else:
        report["video_eligible_files"] += 1
        report["video_eligible_bytes"] += size
        report["_eligible_videos"].append((str(path), size))
    return kind, details, probed


def _photo_opportunity(path, size, report):
    """Apply archive_shrink's read-only Q92 skip checks without encoding."""
    try:
        quality = archive_shrink.header_quality(path)
        if quality is None:
            report["photo_refusal_reasons"]["no_quantization_table"] += 1
            return
        if quality <= archive_shrink.QUALITY:
            report["photo_refusal_reasons"][f"already_quality_{quality}"] += 1
            return
        from PIL import Image
        # Reject huge/unsupported JPEGs from their headers before reading the
        # whole file into memory for the trailer/metadata checks.
        with Image.open(path) as image:
            if image.width * image.height > archive_shrink.MAX_PIXELS:
                report["photo_refusal_reasons"]["too_large"] += 1
                return
            if image.mode not in ("RGB", "L"):
                report["photo_refusal_reasons"][f"unsupported_mode:{image.mode}"] += 1
                return
        raw = path.read_bytes()
        archive_shrink.check_source(raw, archive_shrink.QUALITY)
        report["photo_eligible_files"] += 1
        report["photo_eligible_bytes"] += size
    except Exception as exc:
        reason = str(exc) or f"{type(exc).__name__}: {exc}"
        report["photo_refusal_reasons"][reason] += 1
        # A refusal is expected for specific trailer/metadata rules; still retain
        # unexpected I/O/decoder failures in the full local diagnostic record.
        if isinstance(exc, (OSError, MemoryError)):
            _diagnostic(report, "q92_eligibility", path, exc)


def _inspect_file(entry, bucket, info, report, seen):
    if not stat.S_ISREG(info.st_mode):
        return
    identity = (info.st_dev, info.st_ino)
    if identity in seen:
        report["repeated_file_references"] += 1
        return
    seen.add(identity)
    path = Path(entry.path)
    size = info.st_size
    kind, probed = classify_extension(path), None
    if path.suffix.casefold() in VIDEO_EXT:
        kind, _, probed = _video_details(path, size, report)
    elif kind == "jpeg":
        _photo_opportunity(path, size, report)
    _note_source(report, path, info, kind, probed)
    _add_file(report, bucket, kind, size)


def _scan_directory(path, bucket, report, seen):
    try:
        with os.scandir(path) as iterator:
            entries = sorted(iterator, key=lambda item: item.name.casefold())
    except OSError as exc:
        _unreadable(report, bucket, path, exc)
        return
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError as exc:
            _diagnostic(report, "stat", entry.path, exc)
            report["stat_error_count"] += 1
            continue
        if stat.S_ISDIR(info.st_mode):
            _scan_directory(Path(entry.path), bucket, report, seen)
        elif stat.S_ISREG(info.st_mode):
            _inspect_file(entry, bucket, info, report, seen)
        # Symlinks and special files are observed but never followed/opened.


def _scan_android(android, report, seen):
    """Keep media, data and obb visible as separate read-only storage areas."""
    try:
        with os.scandir(android) as iterator:
            entries = sorted(iterator, key=lambda item: item.name.casefold())
    except OSError as exc:
        _unreadable(report, "Android", android, exc)
        return
    special = {"media", "data", "obb"}
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError as exc:
            _diagnostic(report, "stat", entry.path, exc)
            report["stat_error_count"] += 1
            continue
        if not stat.S_ISDIR(info.st_mode):
            if stat.S_ISREG(info.st_mode):
                _inspect_file(entry, "Android", info, report, seen)
            continue
        section = entry.name.casefold()
        if section not in special:
            _scan_directory(Path(entry.path), "Android", report, seen)
            continue
        section_path = Path(entry.path)
        report["folders"].setdefault(f"Android/{section}", _new_bucket())
        try:
            with os.scandir(section_path) as children:
                child_entries = sorted(children, key=lambda item: item.name.casefold())
        except OSError as exc:
            _unreadable(report, f"Android/{section}", section_path, exc)
            continue
        for child in child_entries:
            try:
                child_info = child.stat(follow_symlinks=False)
            except OSError as exc:
                _unreadable(report, f"Android/{section}/{child.name}",
                            Path(child.path), exc)
                report["stat_error_count"] += 1
                continue
            bucket = (f"Android/{section}/{child.name}"
                      if stat.S_ISDIR(child_info.st_mode) else f"Android/{section}")
            if stat.S_ISDIR(child_info.st_mode):
                _scan_directory(Path(child.path), bucket, report, seen)
            elif stat.S_ISREG(child_info.st_mode):
                _inspect_file(child, bucket, child_info, report, seen)


def _empty_report(roots):
    return {
        "schema_version": SCHEMA_VERSION, "status": "scanning", "read_only": True,
        "roots": [str(root) for root in roots],
        "folders": {}, "totals": {"files": 0, "bytes": 0,
                                  "kinds": {kind: {"files": 0, "bytes": 0} for kind in KINDS}},
        "photo_eligible_files": 0, "photo_eligible_bytes": 0,
        "photo_refusal_reasons": Counter(),
        "video_eligible_files": 0, "video_eligible_bytes": 0,
        "video_refusal_reasons": Counter(),
        "duplicate_candidate_files": 0, "duplicate_candidate_bytes": 0,
        "duplicate_groups": 0, "duplicate_refusal_reasons": Counter(),
        "stat_error_count": 0, "repeated_file_references": 0,
        "unreadable_folders": [], "diagnostics": [],
        "_started": time.monotonic(), "_now": time.time(),
        "_camera_videos": [], "_camera_photos": {}, "_messengers": {}, "_eligible_videos": [],
    }


def _aggregate_android_sections(report):
    """Add Android/media|data|obb roll-ups while retaining package-level rows."""
    for section in ("media", "data", "obb"):
        key = f"Android/{section}"
        direct = report["folders"].get(key)
        children = [(name, row) for name, row in report["folders"].items()
                    if name.startswith(key + "/")]
        if direct is None and not children:
            continue
        aggregate = _new_bucket()
        source_rows = ([(key, direct)] if direct is not None else []) + children
        unreadable_children = []
        for name, source in source_rows:
            aggregate["files"] += source["files"]
            aggregate["bytes"] += source["bytes"]
            for kind in KINDS:
                aggregate["kinds"][kind]["files"] += source["kinds"][kind]["files"]
                aggregate["kinds"][kind]["bytes"] += source["kinds"][kind]["bytes"]
            if source.get("unreadable"):
                if name == key:
                    aggregate["unreadable"] = source["unreadable"]
                else:
                    unreadable_children.append(name)
        if children:
            aggregate["includes_subfolders"] = [name for name, _ in children]
        if unreadable_children:
            aggregate["unreadable_subfolders"] = unreadable_children
        report["folders"][key] = aggregate


def _journal_rows(path, report):
    """Return the last durable row for each path; journal reads never write state."""
    rows = {}
    try:
        with path.open("r", encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                try:
                    row = json.loads(line)
                    name = row.get("path")
                    if name:
                        rows[name] = row
                except (ValueError, TypeError) as exc:
                    report["diagnostics"].append({
                        "stage": "journal_parse", "path": str(path), "line": number,
                        "error": f"{type(exc).__name__}: {exc}",
                        "trace": traceback.format_exc()
                    })
    except FileNotFoundError:
        return rows
    except OSError as exc:
        _diagnostic(report, "journal_read", path, exc)
    return rows


def _journal_saved_bytes(rows):
    saved = 0
    for row in rows.values():
        if row.get("state") == "committed":
            saved += int(row.get("saved_bytes", 0) or 0)
        elif row.get("state") == "deleted":
            saved += int(row.get("size", 0) or 0)
    return saved


def _history_archive_categories(rows):
    resave = dupes = resave_files = duplicate_files = 0
    for row in rows.values():
        if row.get("state") == "committed" and str(row.get("method", "")).startswith("resave_q92"):
            resave += int(row.get("saved_bytes", 0) or 0)
            resave_files += 1
        elif row.get("state") == "deleted":
            dupes += int(row.get("size", 0) or 0)
            duplicate_files += 1
    return resave, dupes, resave_files, duplicate_files


def _history_ratio(rows, *, method_prefix=None):
    old_bytes = saved_bytes = 0
    for row in rows.values():
        if row.get("state") != "committed":
            continue
        if method_prefix and not str(row.get("method", "")).startswith(method_prefix):
            continue
        old = row.get("old") or {}
        binding = old.get("stat") or []
        if len(binding) < 3:
            continue
        size = int(binding[2] or 0)
        saved = int(row.get("saved_bytes", 0) or 0)
        if size > 0 and saved > 0:
            old_bytes += size
            saved_bytes += saved
    return (saved_bytes / old_bytes) if old_bytes else None


def _committed_videos(rows):
    """Sizes before and after for every video AMBER swapped, by real path (Termux reaches
    the same folder as ~/storage/shared and as /storage/emulated/0)."""
    found = {}
    for name, row in rows.items():
        old, new = ((row.get(key) or {}).get("stat") or [] for key in ("old", "final"))
        if row.get("state") == "committed" and len(old) >= 3 and len(new) >= 3:
            found[os.path.realpath(name)] = {"old_size": int(old[2]), "new_size": int(new[2]),
                                                "saved_bytes": int(row.get("saved_bytes", 0) or 0)}
    return found


def read_history(state_dir, report):
    archive_rows = _journal_rows(Path(state_dir) / ARCHIVE_JOURNAL, report)
    video_rows = _journal_rows(Path(state_dir) / VIDEO_JOURNAL, report)
    archive_resave, archive_dupes, archive_resave_files, archive_dupe_files = _history_archive_categories(archive_rows)
    video_files = sum(1 for row in video_rows.values() if row.get("state") == "committed")
    return {
        "archive_saved_bytes": _journal_saved_bytes(archive_rows),
        "archive_resave_bytes": archive_resave,
        "archive_dupes_bytes": archive_dupes,
        "archive_resave_files": archive_resave_files,
        "archive_dupe_files": archive_dupe_files,
        "video_saved_bytes": _journal_saved_bytes(video_rows),
        "video_files": video_files,
        "q92_ratio": _history_ratio(archive_rows, method_prefix="resave_q92"),
        "hevc_ratio": _history_ratio(video_rows),
        "video_committed": _committed_videos(video_rows),
        "archive_rows": len(archive_rows), "video_rows": len(video_rows)
    }


def _human_bytes(value):
    return f"{value / GB:.2f} GB"


def _build_opportunities(report, history):
    q92_ratio = history["q92_ratio"]
    q92_source = "archive_shrink journal" if q92_ratio is not None else "amber#61 measured baseline (20.7%)"
    if q92_ratio is None:
        q92_ratio = 0.207
    hevc_ratio = history["hevc_ratio"]
    hevc_source = "video_shrink journal" if hevc_ratio is not None else "no journal sample; estimate defaults to 0"
    if hevc_ratio is None:
        hevc_ratio = 0.0

    photo_estimate = int(report["photo_eligible_bytes"] * q92_ratio)
    video_estimate = int(report["video_eligible_bytes"] * hevc_ratio)
    media_bytes = report["folders"].get("Android/media", {}).get("bytes", 0)
    hevc_bytes = report["totals"]["kinds"]["video_hevc"]["bytes"]

    levers = []
    if report["photo_eligible_bytes"]:
        levers.append({"name": "Q92 photo re-save", "bytes": photo_estimate,
                       "detail": f"{report['photo_eligible_files']} source-eligible JPEGs (output size/PSNR still checked at encode); "
                                 f"measured ratio {q92_ratio:.1%} ({q92_source})"})
    if report["duplicate_candidate_bytes"]:
        levers.append({"name": "Exact duplicate media", "bytes": report["duplicate_candidate_bytes"],
                       "detail": f"{report['duplicate_candidate_files']} extra identical media files across "
                                 f"{report['duplicate_groups']} groups; exact byte matches"})
    if report["video_eligible_bytes"]:
        levers.append({"name": "H.264 to HEVC", "bytes": video_estimate,
                       "detail": f"{report['video_eligible_files']} eligible videos; ratio {hevc_ratio:.1%} ({hevc_source})"})
    if media_bytes:
        levers.append({"name": "Android/media", "bytes": media_bytes,
                       "detail": "media stored outside AMBER's usual named archive folders"})
    if hevc_bytes:
        levers.append({"name": "Already-HEVC video", "bytes": hevc_bytes,
                       "detail": "already HEVC; not a current AMBER re-encode opportunity"})
    levers.sort(key=lambda item: (-item["bytes"], item["name"]))
    return {
        "q92_resave": {"eligible_files": report["photo_eligible_files"],
                       "eligible_bytes": report["photo_eligible_bytes"],
                       "estimated_saved_bytes": photo_estimate, "ratio": q92_ratio,
                       "ratio_source": q92_source,
                       "refusal_reason_counts": dict(report["photo_refusal_reasons"].most_common())},
        "h264_to_hevc": {"eligible_files": report["video_eligible_files"],
                         "eligible_bytes": report["video_eligible_bytes"],
                         "estimated_saved_bytes": video_estimate, "ratio": hevc_ratio,
                         "ratio_source": hevc_source,
                         "refusal_reason_counts": dict(report["video_refusal_reasons"].most_common())},
        "exact_duplicates": {
            "groups": report["duplicate_groups"],
            "extra_files": report["duplicate_candidate_files"],
            "estimated_saved_bytes": report["duplicate_candidate_bytes"],
            "refusal_reason_counts": dict(report["duplicate_refusal_reasons"].most_common())
        },
        "already_hevc_bytes": hevc_bytes,
        "android_media_bytes": media_bytes,
        "biggest_levers": levers[:3]
    }


def _validate_outputs(roots, state_dir, output):
    """Keep report and job-status writes outside scanned media and journal files."""
    resolved_roots = [Path(root).expanduser().resolve() for root in roots]
    for root in resolved_roots:
        if root == Path("/"):
            raise ValueError("refusing to scan the filesystem root")
    resolved_state = Path(state_dir).expanduser().resolve()
    for label, target in (("state directory", state_dir), ("report", output)):
        resolved = Path(target).expanduser().resolve()
        if any(resolved == root or root in resolved.parents for root in resolved_roots):
            raise ValueError(f"{label} must be outside all scanned folders")
        if label == "report" and (resolved == resolved_state or resolved_state in resolved.parents):
            raise ValueError("report must be outside the AMBER state directory")


def scan(roots, *, state_dir=None, progress=None):
    roots = [Path(root).expanduser().absolute() for root in roots]
    report = _empty_report(roots)
    if progress:
        report["_progress_callback"] = progress
    seen = set()
    duplicate_roots = []
    for root_index, root in enumerate(roots):
        label_prefix = "" if root_index == 0 else f"named/{root.name}"
        if root == Path("/") or not root.is_dir() or root.is_symlink():
            exc = NotADirectoryError(f"not a readable/allowed directory: {root}")
            _unreadable(report, label_prefix or "(root)", root, exc)
            continue
        duplicate_roots.append(root)
        try:
            with os.scandir(root) as iterator:
                entries = sorted(iterator, key=lambda item: item.name.casefold())
        except OSError as exc:
            _unreadable(report, label_prefix or "(root)", root, exc)
            continue
        for entry in entries:
            bucket = f"{label_prefix}/{entry.name}" if label_prefix else entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                _diagnostic(report, "stat", entry.path, exc)
                report["stat_error_count"] += 1
                continue
            if stat.S_ISDIR(info.st_mode):
                if not label_prefix and entry.name.casefold() == "android":
                    _scan_android(Path(entry.path), report, seen)
                else:
                    _scan_directory(Path(entry.path), bucket, report, seen)
            elif stat.S_ISREG(info.st_mode):
                _inspect_file(entry, label_prefix or "(root files)", info, report, seen)
        if progress:
            progress(roots_done=root_index + 1, roots_total=len(roots),
                     files=report["totals"]["files"], bytes=report["totals"]["bytes"])

    _aggregate_android_sections(report)

    # Reuse the existing duplicate-media detector. It hashes only equal-size
    # candidates and reports hypothetical savings; it never unlinks anything.
    duplicate_errors = []
    try:
        groups = archive_shrink.duplicate_groups(
            duplicate_roots, duplicate_errors,
            progress=(lambda **counts: progress(**counts)) if progress else None)
        report["duplicate_groups"] = len(groups)
        for size, digest, paths in groups:
            extras = paths[1:]
            try:
                keep_info = Path(paths[0]).lstat()
            except OSError as exc:
                report["duplicate_refusal_reasons"][f"kept_copy:{type(exc).__name__}: {exc}"] += len(extras)
                continue
            if not stat.S_ISREG(keep_info.st_mode) or keep_info.st_nlink != 1:
                report["duplicate_refusal_reasons"]["ambiguous_file"] += len(extras)
                continue
            for extra in extras:
                try:
                    info = Path(extra).lstat()
                except OSError as exc:
                    report["duplicate_refusal_reasons"][f"duplicate:{type(exc).__name__}: {exc}"] += 1
                    continue
                # archive_shrink.full_hash() refuses anything other than a
                # single-link regular file immediately before deletion.
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    report["duplicate_refusal_reasons"]["ambiguous_file"] += 1
                    continue
                report["duplicate_candidate_files"] += 1
                report["duplicate_candidate_bytes"] += size
    except Exception as exc:
        _diagnostic(report, "duplicate_scan", ", ".join(map(str, roots)), exc)
        report["duplicate_refusal_reasons"][f"{type(exc).__name__}: {exc}"] += 1
    for item in duplicate_errors:
        reason = f"{item.get('stage', 'scan')}: {item.get('error', 'unknown error')}"
        report["duplicate_refusal_reasons"][reason] += 1
        report["diagnostics"].append({
            "stage": f"duplicate_{item.get('stage', 'scan')}",
            "path": item.get("path"),
            "error": item.get("error", "unknown error")
        })

    history = read_history(state_dir or STATE_DIR, report)
    report["already_freed"] = {
        "archive_resave_bytes": history["archive_resave_bytes"],
        "archive_dupes_bytes": history["archive_dupes_bytes"],
        "archive_resave_files": history["archive_resave_files"],
        "archive_dupe_files": history["archive_dupe_files"],
        "archive_shrink_bytes": history["archive_saved_bytes"],
        "video_shrink_bytes": history["video_saved_bytes"],
        "video_shrink_files": history["video_files"],
        "total_bytes": history["archive_saved_bytes"] + history["video_saved_bytes"]
    }
    report["journal_rows"] = {"archive_shrink": history["archive_rows"],
                              "video_shrink": history["video_rows"]}
    report["opportunities"] = _build_opportunities(report, history)
    report["sources"] = build_sources(report, history)
    for key in ("_now", "_camera_videos", "_camera_photos", "_messengers", "_eligible_videos"):
        report.pop(key)
    report["photo_refusal_reasons"] = dict(report["photo_refusal_reasons"].most_common())
    report["video_refusal_reasons"] = dict(report["video_refusal_reasons"].most_common())
    report["duplicate_refusal_reasons"] = dict(report["duplicate_refusal_reasons"].most_common())
    report.pop("_progress_callback", None)
    report["status"] = "partial" if report["unreadable_folders"] or report["diagnostics"] else "ok"
    report["stop_reason"] = "complete" if report["status"] == "ok" else "incomplete_scan"
    report["elapsed_seconds"] = round(time.monotonic() - report.pop("_started", time.monotonic()), 1)
    return report


def _compact_reason_counts(reasons):
    counts = Counter()
    for reason, count in reasons.items():
        # Keep stdout aggregate-only; the exact text and path remain in JSON.
        label = str(reason).split(" ", 1)[0].split(":", 1)[0]
        counts[label] += count
    return counts


def print_summary(report):
    print("AMBER storage map — read-only")
    print(f"Scanned {report['totals']['files']} files ({_human_bytes(report['totals']['bytes'])}).")
    print("Folder | Files | Total | By kind")
    for folder, data in sorted(report["folders"].items(), key=lambda item: -item[1]["bytes"]):
        kinds = [f"{kind}:{value['files']}/{_human_bytes(value['bytes'])}"
                 for kind, value in data["kinds"].items() if value["files"]]
        suffix = f" | {data['unreadable']}" if data.get("unreadable") else ""
        if data.get("unreadable_subfolders"):
            suffix += f" | {len(data['unreadable_subfolders'])} unreadable package(s)"
        if data.get("includes_subfolders"):
            suffix += " | includes package rows"
        print(f"{folder} | {data['files']} | {_human_bytes(data['bytes'])} | "
              + (", ".join(kinds) or "—") + suffix)
    freed = report["already_freed"]
    print(f"Already freed: Q92 re-save {freed['archive_resave_files']} files / {_human_bytes(freed['archive_resave_bytes'])}; "
          f"duplicates {freed['archive_dupe_files']} files / {_human_bytes(freed['archive_dupes_bytes'])}; "
          f"video {freed['video_shrink_files']} files / {_human_bytes(freed['video_shrink_bytes'])}; "
          f"combined {_human_bytes(freed['total_bytes'])}.")
    for lever, reasons in (
            ("Q92 photo", report["photo_refusal_reasons"]),
            ("H.264 to HEVC", report["video_refusal_reasons"]),
            ("Exact duplicate", report["duplicate_refusal_reasons"])):
        compact = _compact_reason_counts(reasons)
        if compact:
            counts = ", ".join(f"{name}={count}" for name, count in compact.most_common())
            print(f"{lever} refusal reasons: {counts} (full text in JSON).")
    print("Largest remaining storage observations:")
    for item in report["opportunities"]["biggest_levers"]:
        print(f"- {item['name']}: {_human_bytes(item['bytes'])} — {item['detail']}.")
    if report["sources"]["tips"]:
        print(f"Sources (last {report['sources']['days']} days): the setting that stops it")
        for tip in report["sources"]["tips"]:
            print(f"- {tip['source']}: {'up to ' if tip.get('upper_bound') else ''}"
                  f"{_human_bytes(tip['avoided_bytes_per_month'])} a month. {tip['setting']}.")
            print(f"  {tip['detail']}. Source: {tip['cite']}")
    if report["unreadable_folders"]:
        print(f"Unreadable folders: {len(report['unreadable_folders'])}; "
              "the JSON report keeps each exact errno and error text.")


def write_report(path, report):
    """Publish only a complete JSON document; an interrupted write leaves no temp file."""
    path = Path(path).expanduser().absolute()
    payload = json.dumps(report, indent=2, sort_keys=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                          dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", nargs="*", help="additional folders to include in the scan")
    parser.add_argument("--root", default=DEFAULT_ROOT, help=f"shared-storage root (default: {DEFAULT_ROOT})")
    parser.add_argument("--state-dir", default=str(STATE_DIR), help="AMBER journals and job-status directory")
    parser.add_argument("--out", default="storage-map.json", help="local full JSON report")
    args = parser.parse_args(argv)
    roots = [args.root, *args.folders]
    try:
        _validate_outputs(roots, args.state_dir, args.out)
    except ValueError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 2
    status = job_status.JobStatus(args.state_dir, "storage_map",
                                  "python tools/storage_map.py", "read_only")
    try:
        status.started()
        report = scan(roots, state_dir=args.state_dir,
                      progress=lambda **counts: status.progress(**counts))
        write_report(args.out, report)
        # The status file is a shared diagnostic surface; keep full OS text,
        # traces and owner paths in the local report. This bounded status copy
        # names the failing stage and points to the exact local diagnostic record.
        status_report = dict(report)
        status_report["failures"] = [
            {"error": f"{item['stage']}: full diagnostic in {Path(args.out).name}"}
            for item in report["diagnostics"]
        ]
        status.finish(status_report, Path(args.out).name)
    except KeyboardInterrupt as exc:
        status.crashed(exc)
        print("Interrupted. No report was published.", file=sys.stderr)
        return 130
    except Exception as exc:
        status.crashed(exc)
        print(json.dumps({"status": "refused", "reason": f"{type(exc).__name__}: {exc}",
                          "trace": traceback.format_exc()}, indent=2), file=sys.stderr)
        return 2
    print_summary(report)
    print(f"Full local report: {Path(args.out).expanduser().absolute()}")
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
