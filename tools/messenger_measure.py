#!/usr/bin/env python3
"""READ-ONLY: what WhatsApp, Telegram and Signal media hold twice, and what a verified HEVC shrink would free (amber#80).

    python tools/messenger_measure.py [--root /storage/emulated/0] [--samples 12] [--out messenger-measure.json]

Nothing is changed or removed, and no chat database is opened (files that are no photo or video are only
counted by size). The report is the one file it publishes; sample clips live in a temp folder and are deleted.

It is the storage map's own inventory (tools/storage_map.py), the duplicate finder of
`archive_shrink.py dupes` and the video rules of `video_shrink.py`, pointed at messenger folders:
1. Total GB by kind for each messenger folder that exists and can be read.
2. Exact duplicates: same size and same SHA-256. One copy of each group is kept, the others count.
3. Videos `video_shrink.py` would accept (H.264, 20 MB or more, and its other rules). A video that is an
   extra copy is counted as a duplicate, never also as shrinkable.
4. The saving ratio is measured on these videos: a 5 second centre clip of up to --samples of them is
   encoded with AMBER's own command. Messenger videos are already compressed, so the ratio of the camera
   videos in the video_shrink journal says little about them; it is used only when no clip could be encoded.
   A clip that would save less than AMBER's 25% minimum counts as no saving at all.

Kill criterion of the idea: folders unreadable from Termux, or under 2 GB to gain.
The printed summary has no paths or file names; those stay in the JSON report on the phone.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import stat
import sys
import tempfile
import time
import traceback

try:
    from . import archive_shrink, job_status, storage_map as sm, video_preview
except ImportError:  # run as a script: python tools/messenger_measure.py
    import archive_shrink
    import job_status
    import storage_map as sm
    import video_preview

# Where the apps keep media, or put copies for the gallery, relative to shared storage.
PLACES = {
    "WhatsApp": ("Android/media/com.whatsapp", "WhatsApp", "Pictures/WhatsApp", "Movies/WhatsApp"),
    "WhatsApp Business": ("Android/media/com.whatsapp.w4b", "WhatsApp Business"),
    "Telegram": ("Android/media/org.telegram.messenger", "Android/media/org.telegram.messenger.web",
                 "Android/media/org.thunderdog.challegram", "Telegram", "Pictures/Telegram", "Movies/Telegram",
                 "Download/Telegram"),
    "Signal": ("Android/media/org.thoughtcrime.securesms", "Signal", "Pictures/Signal", "Movies/Signal"),
}
MIN_SAVING = 0.25        # video_shrink.py replaces nothing that saves less
SAMPLES = 12
SAMPLE_SECONDS = 5
SAMPLE_BUDGET_SECONDS = 600
SEED = 80
KILL_BELOW_BYTES = 2 * sm.GB


def find_places(root, report):
    """[(app, folder)] that exist. An absent folder is normal; one that cannot be looked at is recorded raw."""
    found = []
    for app, places in PLACES.items():
        for place in places:
            path = Path(root) / place
            try:
                info = os.lstat(path)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                sm._unreadable(report, app, path, exc)
                continue
            if stat.S_ISDIR(info.st_mode):
                found.append((app, path))
    return found


def duplicates(roots, report, progress=None):
    """(extra paths, bytes, groups): the copies `archive_shrink.py dupes` would remove, keeping one of each group."""
    errors, extras, size_total = [], set(), 0
    groups = archive_shrink.duplicate_groups(roots, errors, progress=progress)
    refused = report["duplicate_refusal_reasons"]
    for size, _, paths in groups:
        for path in paths[1:]:
            try:
                info = os.lstat(path)
            except OSError as exc:
                refused[f"{type(exc).__name__}: {exc}"] += 1
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                refused["ambiguous_file"] += 1  # archive_shrink.full_hash refuses the same
                continue
            extras.add(path)
            size_total += size
    for item in errors:
        refused[f"{item['stage']}: {item['error']}"] += 1
        report["diagnostics"].append(dict(stage=f"duplicate_{item['stage']}", path=item["path"], error=item["error"]))
    return extras, size_total, len(groups)


def sample_ratio(videos, count, *, budget=SAMPLE_BUDGET_SECONDS, clock=time.monotonic, progress=None):
    """Encode a centre clip of up to `count` videos, picked at random with a fixed seed. Sizes only; clips are deleted."""
    picked = sorted(videos) if len(videos) <= count else random.Random(SEED).sample(sorted(videos), count)
    out = dict(videos=0, bytes=0, saved_bytes=0, under_minimum=0, failures=[], stopped=None, ratio=None, rows=[])
    started = clock()
    with tempfile.TemporaryDirectory(prefix="amber-messenger-") as work:
        for path, size in picked:
            left = budget - (clock() - started)
            if left <= 0:
                out["stopped"] = f"time budget of {budget} s used"
                break
            clip = Path(work) / "clip.mp4"
            try:
                details, reason = video_preview.eligibility(Path(path), size, 0)
                if details is None:
                    raise ValueError(f"no longer eligible: {reason}")
                seconds = min(SAMPLE_SECONDS, max(2, int(details["duration"] * .3)))
                start = max(0, (details["duration"] - seconds) / 2)
                ok, error, _ = video_preview.run(video_preview.command(
                    path, clip, seconds, start, keep_rotation=details["rotation"] is not None), max(1, left))
                if not ok or not clip.exists():
                    raise RuntimeError(error or "exit 0 but no clip")
                projected = clip.stat().st_size / seconds * details["duration"] / size
            except Exception as exc:
                out["failures"].append(dict(path=path, error=f"{type(exc).__name__}: {exc}"))
                continue
            finally:
                clip.unlink(missing_ok=True)
            saving = 1 - projected
            kept = saving >= MIN_SAVING
            out["videos"] += 1
            out["bytes"] += size
            out["saved_bytes"] += int(size * saving) if kept else 0
            out["under_minimum"] += not kept
            out["rows"].append(dict(path=path, bytes=size, projected_saving=round(saving, 3)))
            if progress:
                progress(phase="sampling", clips=out["videos"])
    if out["bytes"]:
        out["ratio"] = out["saved_bytes"] / out["bytes"]
    return out


def unmeasured(diagnostics):
    """(bytes, files of unknown size) that failed to be probed or compared, so their gain is unknown, not zero."""
    sizes, blind = {}, 0
    for item in diagnostics:
        stage, path = item["stage"], item["path"]
        if stage != "ffprobe" and stage != "stat" and not stage.startswith("duplicate_"):
            continue  # a photo that cannot be decoded has no part in the gain; folders are counted apart
        try:
            size = os.lstat(path).st_size
        except OSError:
            blind += 1
            continue
        if stage != "ffprobe" or size >= sm.VIDEO_MIN_BYTES:  # smaller videos are never shrunk
            sizes[path] = size
    return sum(sizes.values()), blind


def verdict(places, unreadable, certain, unknown, blind=0):
    """The round's kill criterion. `killed` only when even everything unknown could not reach the line."""
    if not places:
        return ("killed", "no messenger folder can be read") if unreadable else ("killed", "no messenger folder found")
    size, line = sm._human_bytes, sm._human_bytes(KILL_BELOW_BYTES)
    if certain >= KILL_BELOW_BYTES:
        return "go on", f"{size(certain)} to gain"
    if unreadable or blind:
        return "undecided", f"{size(certain)} to gain in what could be read; part could not be read"
    if certain + unknown >= KILL_BELOW_BYTES:
        return "undecided", f"{size(certain)} measured, but {size(unknown)} could not be measured (reasons in JSON)"
    return "killed", f"{size(certain)} to gain, under {line}"


def measure(root, *, state_dir=None, samples=SAMPLES, progress=None):
    root = Path(root).expanduser().absolute()
    started = time.monotonic()
    report = sm._empty_report([root])
    if progress:
        report["_progress_callback"] = progress
    places = find_places(root, report)
    seen = set()
    for app, path in places:
        sm._scan_directory(path, app, report, seen)
    roots = [path for _, path in places]
    extras, duplicate_bytes, groups = duplicates(roots, report, progress)
    eligible = [(path, size) for path, size in report["_eligible_videos"] if path not in extras]
    eligible_bytes = sum(size for _, size in eligible)

    journal = sm.read_history(state_dir or sm.STATE_DIR, report)["hevc_ratio"]
    sample = sample_ratio(eligible, samples, progress=progress)
    if sample["ratio"] is not None:
        ratio, source = sample["ratio"], f"{sample['videos']} of these videos, measured"
    elif journal is not None:
        ratio, source = journal, "video_shrink journal: camera videos, likely too high for messenger videos"
    else:
        ratio, source = (0.0, "nothing eligible") if not eligible else (None, "unknown: no clip encoded, no journal")
    shrinkable = None if ratio is None else int(eligible_bytes * ratio)
    # Only a ratio measured on these videos counts as certain; the journal's is a hint.
    failed_bytes, blind = unmeasured(report["diagnostics"])
    measured = sample["ratio"] is not None
    decision, why = verdict(places, report["unreadable_folders"], duplicate_bytes + (shrinkable if measured else 0),
                            failed_bytes + (0 if measured else eligible_bytes), blind)
    out = {
        "schema": "amber-messenger-measure/v1", "read_only": True,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "places": [dict(app=app, path=str(path)) for app, path in places],
        "apps": report["folders"], "totals": report["totals"],
        "duplicates": dict(groups=groups, extra_files=len(extras), bytes=duplicate_bytes, paths=sorted(extras),
                           refusal_reasons=dict(report["duplicate_refusal_reasons"].most_common())),
        "videos": dict(eligible_files=len(eligible), eligible_bytes=eligible_bytes,
                       eligible_but_duplicate_files=report["video_eligible_files"] - len(eligible),
                       saving_ratio=ratio, ratio_source=source, journal_ratio=journal, shrinkable_bytes=shrinkable,
                       sample=sample, refusal_reasons=dict(report["video_refusal_reasons"].most_common())),
        "gain_bytes": duplicate_bytes + (shrinkable or 0), "unmeasured_bytes": failed_bytes,
        "verdict": decision, "verdict_reason": why,
        "unreadable_folders": report["unreadable_folders"], "diagnostics": report["diagnostics"],
    }
    whole = not (out["unreadable_folders"] or out["diagnostics"])
    out["status"] = "ok" if whole else "partial"
    out["stop_reason"] = "complete" if whole else "incomplete_scan"
    out["elapsed_seconds"] = round(time.monotonic() - started, 1)
    return out


def print_summary(report):
    size = sm._human_bytes
    print("AMBER messenger media — read-only")
    for app, data in sorted(report["apps"].items(), key=lambda item: -item[1]["bytes"]):
        kinds = ", ".join(f"{kind} {row['files']}/{size(row['bytes'])}"
                          for kind, row in data["kinds"].items() if row["files"])
        print(f"{app}: {data['files']} files, {size(data['bytes'])}" + (f" ({kinds})" if kinds else ""))
    dup, video = report["duplicates"], report["videos"]
    print(f"Saved twice: {size(dup['bytes'])} in {dup['extra_files']} extra copies ({dup['groups']} groups, same bytes).")
    ratio = "unknown" if video["saving_ratio"] is None else f"{video['saving_ratio']:.1%}"
    gain = "unknown" if video["shrinkable_bytes"] is None else size(video["shrinkable_bytes"])
    print(f"Shrinkable video: {gain} of {size(video['eligible_bytes'])} in {video['eligible_files']} videos "
          f"(saving {ratio}, {video['ratio_source']}).")
    sample = video["sample"]
    if sample["videos"] or sample["failures"]:
        print(f"Sample: {sample['videos']} clips, {sample['under_minimum']} would save under {MIN_SAVING:.0%}, "
              f"{len(sample['failures'])} failed" + (f"; {sample['stopped']}" if sample["stopped"] else "") + ".")
    for name, reasons in (("Video", video["refusal_reasons"]), ("Duplicate", dup["refusal_reasons"])):
        compact = sm._compact_reason_counts(reasons)
        if compact:
            print(f"{name} refusal reasons: " + ", ".join(f"{k}={n}" for k, n in compact.most_common())
                  + " (full text in JSON).")
    if report["unreadable_folders"]:
        print(f"Unreadable folders: {len(report['unreadable_folders'])}; the JSON keeps each exact error.")
    if report["unmeasured_bytes"]:
        print(f"Not measured: {size(report['unmeasured_bytes'])} failed to be probed or compared; exact errors in JSON.")
    print(f"To gain: {size(report['gain_bytes'])}. Verdict: {report['verdict']} — {report['verdict_reason']}.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=sm.DEFAULT_ROOT, help=f"shared storage (default: {sm.DEFAULT_ROOT})")
    parser.add_argument("--samples", type=int, default=SAMPLES, help="videos to encode a short clip of (0: none)")
    parser.add_argument("--state-dir", default=str(sm.STATE_DIR), help="AMBER journals and job-status directory")
    parser.add_argument("--out", default="messenger-measure.json", help="local full JSON report")
    args = parser.parse_args(argv)
    try:
        if args.samples < 0:
            raise ValueError(f"--samples must be 0 or more, not {args.samples}")
        root = Path(args.root).expanduser()
        if not root.is_dir():
            raise ValueError(f"not a readable folder: {root}")
        sm._validate_outputs([root], args.state_dir, args.out)
    except (OSError, ValueError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 2
    status = job_status.JobStatus(args.state_dir, "messenger_measure", "python tools/messenger_measure.py", "read_only")
    try:
        status.started()
        report = measure(root, state_dir=args.state_dir, samples=args.samples,
                         progress=lambda **counts: status.progress(**counts))
        sm.write_report(args.out, report)
        # Paths and full OS text stay in the local report; the status names the stage and points there.
        status.finish(dict(stop_reason=report["stop_reason"], gain_bytes=report["gain_bytes"],
                           failures=[dict(error=f"{item['stage']}: full diagnostic in {Path(args.out).name}")
                                     for item in report["diagnostics"]]), Path(args.out).name)
    except KeyboardInterrupt as exc:
        status.crashed(exc)
        print("Interrupted. No report was published.", file=sys.stderr)
        return 130
    except Exception as exc:
        status.crashed(exc)
        print(json.dumps(dict(status="refused", reason=f"{type(exc).__name__}: {exc}",
                              trace=traceback.format_exc()), indent=2), file=sys.stderr)
        return 2
    print_summary(report)
    print(f"Full local report: {Path(args.out).expanduser().absolute()}")
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
