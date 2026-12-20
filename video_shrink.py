"""R2: verified H264 -> HEVC shrinking of owner-selected folders.

Dry run is the default and fully encodes/verifies candidates before discarding them.
--apply keeps a durable prepare/rename/commit journal, preserving originals on
refusal and recovering a crash on either side of the atomic same-directory rename.
No background service, resizing, HDR conversion or other codecs.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
import traceback

from tools import photo_batch as pb
from tools import video_preview as vp

JOURNAL = "video_shrink.jsonl"
DRYRUN_CACHE = "video_dryrun_measured.jsonl"  # dry-run only; a dry run never writes the apply journal
MIN_BYTES = 20 * 1000 * 1000
MIN_SAVING = .25
MIN_FREE = 256 * vp.MIB
TIMEOUT = 7200
CANDIDATE_PREFIX = ".amber-video-candidate-"


def binding(path):
    """Stream a video's full SHA256 without loading multi-GB media into RAM.

    Android FUSE may report a late mtime once; retry the complete stat/hash
    transaction, preserving every observed mismatch in the local report.
    """
    for attempt in range(1, pb.BINDING_ATTEMPTS + 1):
        before = path.lstat()
        pb.require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and
                   before.st_ino > 0, "ambiguous_video_file",
                   path=str(path), stat=pb.fields(before))
        sha = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(vp.MIB), b""):
                sha.update(chunk)
        after = path.lstat()
        if pb.fields(before) == pb.fields(after):
            return dict(stat=pb.fields(after), sha256=sha.hexdigest())
        mismatch = dict(path=str(path), attempt=attempt, before=pb.fields(before),
                        after=pb.fields(after), error="video_changed_during_hash")
        pb.BINDING_RETRIES.append(mismatch)
        if attempt == pb.BINDING_ATTEMPTS:
            raise pb.Refused("video_changed_during_hash", **mismatch)
        time.sleep(0.2 * 2 ** (attempt - 1))


def load_dryrun_cache(path, min_saving):
    """{video path: row} measured by earlier dry runs with the same saving rule. A torn last line is ignored."""
    rows = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("min_saving") == min_saving:
            rows[row["path"]] = row
    return rows


def remember_dryrun(path, row):
    """Never stops the run: a video whose row was not written is simply measured again next time."""
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as stream:
            stream.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        print(f"dry-run cache write failed (run goes on): {traceback.format_exc()}", file=sys.stderr)


def candidate_for(path):
    # Fixed name survives a crash; short hash avoids overflowing a long filename.
    digest = hashlib.sha256(os.fsencode(str(path))).hexdigest()[:24]
    return path.with_name(CANDIDATE_PREFIX + digest)


def current(path):
    if not os.path.lexists(path):
        return None
    return binding(path)


def record_failure(report, path, exc):
    report["failures"].append(dict(
        path=str(path), error=f"{type(exc).__name__}: {exc}",
        trace=traceback.format_exc(), detail=getattr(exc, "detail", None)))


def scan_paths(roots, errors):
    seen = set()
    for root in roots:
        for folder, dirs, names in os.walk(root, followlinks=False, onerror=errors.append):
            dirs[:] = sorted(d for d in dirs if d.casefold() not in
                             vp.SKIP_DIRS | {"android"} and
                             not d.startswith(vp.SCRATCH_PREFIX) and
                             not d.startswith(CANDIDATE_PREFIX) and
                             not (Path(folder) / d).is_symlink())
            for name in sorted(names):
                if name.startswith(CANDIDATE_PREFIX) or name.startswith(vp.SCRATCH_PREFIX):
                    continue
                path = Path(folder) / name
                if path.suffix.lower() not in vp.VIDEO_EXT:
                    continue
                # A nested/overlapping root must not process one source twice.
                if path in seen:
                    continue
                seen.add(path)
                yield path


def is_done(row, path):
    if not row or row.get("state") != "committed":
        return False
    now = current(path)
    return now == row["final"] or (now is not None and
                                  pb.relocated(now, row["final"]))


def commit(journal, row, source):
    """Count once only after the rename has been confirmed on disk."""
    candidate = Path(row["candidate"])
    pb.require(not os.path.lexists(candidate), "ambiguous_video_swap",
               source=str(source), candidate=str(candidate))
    os.utime(source, ns=(row["atime_ns"], row["old"]["stat"][4]))
    pb.sync_file(source)
    pb.sync_directory(source.parent)
    final = binding(source)
    pb.require(pb.relocated(final, row["new"]), "ambiguous_video_swap",
               source=str(source), found=final, expected=row["new"])
    saved = row["old"]["stat"][2] - final["stat"][2]
    pb.require(saved > 0, "non_smaller_replacement", source=str(source),
               old_bytes=row["old"]["stat"][2], new_bytes=final["stat"][2])
    journal.write(dict(row, state="committed", final=final, saved_bytes=saved))
    return saved


def reconcile(journal, report, roots):
    """Resume only owner-selected paths; never touch another folder's pending work."""
    for name, row in list(journal.rows.items()):
        if row["state"] not in ("preparing", "prepared"):
            continue
        source, candidate = Path(name), Path(row["candidate"])
        if not any(source == root or root in source.parents for root in roots):
            report["pending_recovery_elsewhere"].append(name)
            continue
        before = current(source)
        if row["state"] == "preparing":
            # 'preparing' is durable before candidate creation; no rename can occur.
            # Do not discard any candidate if the old original cannot be proven.
            pb.require(before == row["old"], "source_changed_during_interrupted_encode",
                       path=name, current=before, expected=row["old"],
                       candidate=str(candidate))
            # A 'preparing' row binds only the original. It does not prove
            # ownership of anything subsequently found at the candidate path:
            # even a regular file could have been created by someone else.
            # Preserve it and refuse recovery rather than deleting user data.
            pb.require(not os.path.lexists(candidate),
                       "unowned_video_candidate_during_recovery",
                       path=name, candidate=str(candidate),
                       expected_source=row["old"], current_source=before)
            journal.write(dict(row, state="reset", reason="interrupted_encode"))
            report["recovered"].append(dict(path=name, action="reset"))
            continue
        # A durable 'prepared' row is the only permission to perform a rename.
        cand_now = current(candidate)
        if cand_now is None and before is not None and pb.relocated(before, row["new"]):
            saved = commit(journal, row, source)
            report["recovered"].append(dict(path=name, action="committed_after_rename",
                                            saved_bytes=saved))
        elif cand_now == row["new"] and before == row["old"]:
            report["recovered"].append(dict(path=name, action="resume_prepared"))
        elif cand_now is None and before == row["old"]:
            journal.write(dict(row, state="reset", reason="candidate_missing_before_rename"))
            report["recovered"].append(dict(path=name, action="reset_missing_candidate"))
        elif cand_now == row["new"]:
            # A different/missing original is ambiguous: do not discard the only
            # verified candidate or modify the original. Require manual inspection.
            raise pb.Refused("source_changed_during_interruption", path=name,
                             current=before, expected_old=row["old"],
                             candidate=cand_now)
        else:
            raise pb.Refused("ambiguous_video_recovery", path=name, source=before,
                             candidate=cand_now, expected_old=row["old"],
                             expected_new=row["new"])


def prepare(journal, source, before, details, timeout, min_saving):
    candidate = candidate_for(source)
    pb.require(not os.path.lexists(candidate), "candidate_path_occupied",
               source=str(source), candidate=str(candidate))
    row = journal.write(dict(path=str(source), state="preparing", old=before,
                             candidate=str(candidate), atime_ns=source.stat().st_atime_ns))
    # Work scratch is separate from the durable candidate, all on the same volume.
    with tempfile.TemporaryDirectory(prefix=vp.SCRATCH_PREFIX, dir=source.parent) as tmp:
        result = vp.measure(source, Path(tmp), details, source.stat(follow_symlinks=False),
                            timeout, min_saving, None, keep=candidate)
    if result["reason"] != "verified":
        journal.write(dict(row, state="skipped", reason=result["reason"], measured=result))
        return None, result
    os.chmod(candidate, before["stat"][3])
    os.utime(candidate, ns=(row["atime_ns"], before["stat"][4]))
    pb.sync_file(candidate)
    pb.sync_directory(candidate.parent)
    after = binding(candidate)
    pb.require(binding(source) == before, "source_changed_before_prepared",
               source=str(source))
    row = journal.write(dict(row, state="prepared", new=after, measured=result))
    return row, result


def replace(journal, row, timeout, min_saving, min_bytes):
    source, candidate = Path(row["path"]), Path(row["candidate"])
    old_now, new_now = binding(source), binding(candidate)
    pb.require(old_now == row["old"], "source_changed_before_replace", source=str(source),
               current=old_now, expected=row["old"])
    pb.require(new_now == row["new"], "candidate_changed_before_replace",
               candidate=str(candidate), current=new_now, expected=row["new"])
    saved = old_now["stat"][2] - new_now["stat"][2]
    pb.require(saved > 0 and saved >= min_saving * old_now["stat"][2],
               "savings_below_floor", source=str(source), saved_bytes=saved,
               old_bytes=old_now["stat"][2], floor=min_saving)
    details, why = vp.eligibility(source, old_now["stat"][2], min_bytes)
    pb.require(details is not None, "no_longer_eligible", source=str(source), eligibility_reason=why)
    verdict = vp.verify(source, candidate, details, timeout)
    pb.require(verdict == "ok", "final_video_verification_failed",
               source=str(source), candidate=str(candidate), verdict=verdict)
    pb.require(binding(source) == row["old"] and
               binding(candidate) == row["new"], "video_changed_during_final_check",
               source=str(source), candidate=str(candidate))
    os.replace(candidate, source)
    pb.sync_directory(source.parent)
    return commit(journal, row, source)


def run(roots, *, apply=False, state_dir=None, min_bytes=MIN_BYTES,
        min_saving=MIN_SAVING, min_free=MIN_FREE, timeout=TIMEOUT,
        limit=0, progress=None):
    roots = [Path(p).absolute() for p in roots]
    pb.require(bool(roots), "missing_folders")
    for root in roots:
        pb.require("android" not in [part.casefold() for part in root.parts],
                   "android_app_folder_excluded", path=str(root))
        pb.require(root.is_dir() and not root.is_symlink() and root != Path("/"),
                   "invalid_folder", path=str(root), is_directory=root.is_dir())
    pb.require(0 <= min_saving < 1 and min_bytes >= 0 and min_free >= 0 and
               timeout > 0 and type(limit) is int and limit >= 0,
               "invalid_settings", min_saving=min_saving, min_bytes=min_bytes,
               min_free=min_free, timeout=timeout, limit=limit)
    for tool in ("ffmpeg", "ffprobe"):
        pb.require(shutil.which(tool), "missing_dependency", tool=tool, fix="pkg install ffmpeg")
    state_dir = Path(state_dir or Path.home() / ".local/share/amber")
    pb.DIR_FSYNC_ERRORS.clear()
    pb.BINDING_RETRIES.clear()
    report = dict(mode="apply" if apply else "dry_run", roots=list(map(str, roots)),
                  scanned=0, eligible=0, attempted=0, replaced=0, would_replace=0,
                  reclaimed_bytes=0, would_reclaim_bytes=0, already_done=0, already_measured=0,
                  would_reclaim_new_bytes=0, would_reclaim_carried_bytes=0,
                  reasons={}, failures=[], recovered=[], pending_recovery_elsewhere=[],
                  videos=[], stop_reason="complete")
    reasons, walk_errors = Counter(), []
    with pb.run_lock(state_dir), pb.StopOnSigint() as stop:
        unreadable = pb.check_old_optimizer(Path.home())
        report["unreadable_processes_during_optimizer_check"] = unreadable
        journal = pb.Journal(state_dir / JOURNAL, read_only=not apply)
        if apply:
            reconcile(journal, report, roots)
        else:
            report["pending_recovery"] = [p for p, r in journal.rows.items()
                                          if r["state"] in ("preparing", "prepared")]
        cache_path = state_dir / DRYRUN_CACHE
        cache = {} if apply else load_dryrun_cache(cache_path, min_saving)
        for source in scan_paths(roots, walk_errors):
            if stop.requested:
                report["stop_reason"] = "interrupted"
                break
            if limit and report["attempted"] >= limit:
                report["stop_reason"] = "limit"
                break
            report["scanned"] += 1
            row = journal.rows.get(str(source))
            try:
                if is_done(row, source):
                    report["already_done"] += 1
                    continue
                info = source.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    reasons[f"ambiguous_file:mode={info.st_mode},nlink={info.st_nlink}"] += 1
                    continue
                details, why = vp.eligibility(source, info.st_size, min_bytes)
                if not details:
                    reasons[why] += 1
                    continue
                report["eligible"] += 1
                hit = cache.get(str(source))
                if hit and hit["stat"] == list(pb.fields(info)[:5]):
                    # Measured by an earlier dry run and unchanged since: carry its result, no encode.
                    report["already_measured"] += 1
                    if hit["reason"] == "verified":
                        report["would_replace"] += 1
                        report["would_reclaim_bytes"] += hit["saved_bytes"]
                        report["would_reclaim_carried_bytes"] += hit["saved_bytes"]
                        outcome = "would_replace"
                    else:
                        reasons[hit["reason"]] += 1
                        outcome = hit["reason"]
                    report["videos"].append(dict(path=str(source), outcome=outcome,
                                                 details=dict(cached=True, **hit)))
                    continue
                before = binding(source)
                free = shutil.disk_usage(source.parent).free
                required = min_free + 2 * info.st_size
                if free < required:
                    report["stop_reason"] = "low_space"
                    report["low_space"] = dict(path=str(source), free_bytes=free,
                                                needed_bytes=required)
                    break
                report["attempted"] += 1
                if progress:
                    print(f"[{report['attempted']}] verifying {source}", file=progress, flush=True)
                if apply:
                    if row and row.get("state") == "prepared":
                        prepared = row
                        result = row.get("measured", {})
                    else:
                        prepared, result = prepare(journal, source, before, details,
                                                   timeout, min_saving)
                    if prepared is not None:
                        saved = replace(journal, prepared, timeout, min_saving, min_bytes)
                        report["replaced"] += 1
                        report["reclaimed_bytes"] += saved
                        outcome = "replaced"
                    else:
                        reasons[result["reason"]] += 1
                        outcome = result["reason"]
                else:
                    with tempfile.TemporaryDirectory(prefix=vp.SCRATCH_PREFIX,
                                                     dir=source.parent) as tmp:
                        result = vp.measure(source, Path(tmp), details, info,
                                            timeout, min_saving, None)
                    pb.require(binding(source) == before, "source_changed_during_preview",
                               source=str(source))
                    remember_dryrun(cache_path, dict(
                        path=str(source), stat=list(pb.fields(info)[:5]), reason=result["reason"],
                        saved_bytes=result.get("saved_bytes", 0), min_saving=min_saving))
                    if result["reason"] == "verified":
                        saved = result["saved_bytes"]
                        report["would_replace"] += 1
                        report["would_reclaim_bytes"] += saved
                        report["would_reclaim_new_bytes"] += saved
                        outcome = "would_replace"
                    else:
                        reasons[result["reason"]] += 1
                        outcome = result["reason"]
                report["videos"].append(dict(path=str(source), outcome=outcome,
                                             details=result))
                if progress:
                    print(f"    {outcome}: {result.get('saved_bytes', 0)/1e9:.3f} GB",
                          file=progress, flush=True)
            except (OSError, ValueError, vp.Refused, pb.Refused) as exc:
                # A prepared swap must remain recoverable. Stop on identity or journal
                # failures instead of moving on and accidentally overwriting it.
                if apply and journal.rows.get(str(source), {}).get("state") in (
                        "preparing", "prepared"):
                    raise
                record_failure(report, source, exc)
        report["unreadable_folders"] = [dict(error=f"{type(e).__name__}: {e}",
                                                folder=e.filename) for e in walk_errors]
        if walk_errors and report["stop_reason"] == "complete":
            report["stop_reason"] = "incomplete_unreadable_folders"
        report["reasons"] = dict(reasons.most_common())
        report["total_reclaimed_in_journal_bytes"] = journal.total_saved
        report["binding_retries"] = list(pb.BINDING_RETRIES)
        report["directory_fsync_unsupported"] = list(pb.DIR_FSYNC_ERRORS)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", nargs="+", help="owner-selected video folders (recursive)")
    parser.add_argument("--apply", action="store_true", help="replace verified smaller videos")
    parser.add_argument("--state-dir", help="journal and shared AMBER lock location")
    parser.add_argument("--limit", type=int, default=0,
                        help="max eligible videos to encode (0 = all; useful for a phone canary)")
    parser.add_argument("--out", default="video-shrink.json", help="full local JSON report")
    args = parser.parse_args(argv)
    try:
        report = run(args.folder, apply=args.apply, state_dir=args.state_dir,
                     limit=args.limit, progress=sys.stderr)
    except KeyboardInterrupt:
        print("Interrupted: source remains or journal recovers a completed rename on restart.",
              file=sys.stderr)
        return 130
    except Exception as exc:
        print(json.dumps(dict(status="refused", reason=f"{type(exc).__name__}: {exc}",
                              detail=getattr(exc, "detail", None),
                              trace=traceback.format_exc()), indent=2), file=sys.stderr)
        return 2
    Path(args.out).write_text(json.dumps(report, indent=2, sort_keys=True))
    key = "reclaimed_bytes" if args.apply else "would_reclaim_bytes"
    count = "replaced" if args.apply else "would_replace"
    print(f"{'Replaced' if args.apply else 'Dry run: would replace'} "
          f"{report[count]} video(s), {report[key]/1e9:.3f} GB "
          f"{'freed' if args.apply else 'would be freed'}; "
          f"{report['already_done']} previously completed; "
          f"{report['already_measured']} carried from earlier dry runs; "
          + ('' if args.apply else
             f"estimate only: {report['would_reclaim_new_bytes']/1e9:.3f} GB newly measured, "
             f"{report['would_reclaim_carried_bytes']/1e9:.3f} GB carried; ")
          + f""
          f"stop={report['stop_reason']}; full report: {args.out}")
    return 0 if not report["failures"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
