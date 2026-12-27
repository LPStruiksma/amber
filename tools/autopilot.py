"""AMBER autopilot (R4 first slice): shrink new photos and videos by itself while the phone charges.

    python tools/autopilot.py run [--apply]        one bounded pass (default: dry run, reports what it would free)
    python tools/autopilot.py install [--apply]    register ONE Android scheduled job (charging only, periodic)
    python tools/autopilot.py uninstall            remove that job
    python tools/autopilot.py status               last run, bytes freed, stop reason, next run
    python tools/autopilot.py notify-off|notify-on the one quiet notification after a pass (default: on)

A pass runs, in order, the existing `archive_shrink.py resave` and `video_shrink.py` on the owner's
folders. Both are resumable through their own journals, so only new or unfinished files cost time.
The pass stops at the time budget (default 45 min for both steps together) and as soon as the phone
stops charging or the battery drops under the minimum (default 50%); the next scheduled pass goes on.

Safety:
  * Battery state comes from `termux-battery-status`. If it is missing or its answer cannot be read, the
    pass REFUSES with the raw error; it never guesses that the phone is charging.
  * `run` is a dry run unless it is given `--apply`. `install` registers a dry-run job; only
    `install --apply` (the owner's one-time switch) writes a job script that passes `--apply`. Uninstall
    and a plain `install` switch it off again. This tool changes no safety rule: every real replacement
    is made by the two existing tools under their own checks and journals.
  * A killed or stopped step is recovered by those journals at the next start (SIGINT first, SIGKILL only
    after a grace period; the journals cover both).
  * Every pass writes progress and its stop to the `autopilot` job in tools/job_status.py, so
    `python tools/job_status.py check` alarms on no verified progress for 6 h or 4 refused passes.
  * Nothing here prints or stores photo paths in the status file; the full per-step reports stay on the
    phone in <state-dir>/autopilot/.

Scheduler facts (termux-api-package scripts, checked 2026-12-13):
  * `termux-job-scheduler --script PATH --job-id N --period-ms MS --charging true --persisted true
    --battery-not-low true --network any` registers an Android JobScheduler job; a job with the same id
    is overwritten; `--cancel --job-id N` removes it; `--pending` lists jobs with their constraints.
  * Android N and later: the minimum period is 900,000 ms (15 min). The default here is 6 h.
  * `--persisted true` keeps the job over reboots (needs Termux:API and the boot permission).
  * `--battery-not-low` is Android's own low mark; the 50% minimum is checked by this tool as well.

Notification facts (termux-api app and termux-api-package sources, checked 2026-12-23):
  * On Android 8+ the channel decides about sound, not the notification. Termux's own channel is shared
    with every other script, and posting on it with a low priority lowers that channel for all of them.
  * So AMBER posts on a channel of its own with low importance (no sound, no vibration).
    `termux-notification-channel` cannot set the importance, but the app reads `--es priority low`,
    so the channel is made through the same `libexec/termux-api` helper that script calls.
"""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback

try:
    from . import job_status
    from . import photo_batch as pb
except ImportError:  # run as a script: python tools/autopilot.py
    import job_status
    import photo_batch as pb

JOB_NAME = 'autopilot'
JOB_ID = 7101
PERIOD_HOURS = 6
BUDGET_MINUTES = 45
FIRST_STEP_SHARE = 0.6  # photos may use at most this part of the time left, so videos always get a turn
MIN_BATTERY = 50
POLL_SECONDS = 30
GRACE_SECONDS = 60
DEFAULT_FOLDERS = ('DCIM', 'Pictures', 'Download', 'Documents', 'Movies')
TOOLS_DIR = Path(__file__).resolve().parent
ARCHIVE_SHRINK = TOOLS_DIR/'archive_shrink.py'
VIDEO_SHRINK = TOOLS_DIR.parent/'video_shrink.py'
STEP_JOBS = dict(photos='archive_shrink_resave', videos='video_shrink')
AUTOPILOT_LOCK = 'autopilot.lock'
LAST_RUN = 'last_run.json'
JOB_SCRIPT = 'autopilot-job.sh'
NOTIFY_ID = 'amber-autopilot'  # fixed, so a new notification replaces the previous one
NOTIFY_CHANNEL = 'amber-quiet'
NOTIFY_CONFIG = 'notify-config.json'
NOTIFY_STATE = 'notification.json'


def now_iso(t=None):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() if t is None else t))


def state_path(state_dir):
    return Path(state_dir) if state_dir else Path.home()/job_status.DEFAULT_STATE_DIR


def shared_root():
    return Path(os.environ.get('AMBER_SHARED_STORAGE') or Path.home()/'storage/shared')


# ---------- battery ------------------------------------------------------------------

def battery():
    """{'percentage': int, 'charging': bool, 'raw': dict} from termux-battery-status, or Refused with the raw text."""
    exe = shutil.which('termux-battery-status')
    pb.require(exe is not None, 'battery_status_unavailable',
               text='termux-battery-status not found on PATH (pkg install termux-api, and install the Termux:API app)',
               path=os.environ.get('PATH', ''))
    try:
        proc = subprocess.run([exe], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise pb.Refused('battery_status_unavailable', text=f'{type(exc).__name__}: {exc}') from None
    pb.require(proc.returncode == 0, 'battery_status_unavailable', returncode=proc.returncode,
               stdout=proc.stdout, stderr=proc.stderr)
    try:
        raw = json.loads(proc.stdout)
        percentage = raw['percentage']
        plugged = raw['plugged']
        if isinstance(percentage, bool) or not isinstance(percentage, (int, float)) or not isinstance(plugged, str):
            raise TypeError(f'percentage={percentage!r} plugged={plugged!r}')
    except (ValueError, KeyError, TypeError) as exc:
        raise pb.Refused('battery_status_unreadable', text=f'{type(exc).__name__}: {exc}',
                         stdout=proc.stdout, stderr=proc.stderr) from None
    return dict(percentage=percentage, charging=plugged.upper() != 'UNPLUGGED', raw=raw)


def stop_condition(min_battery):
    """None when the phone may work, else (code, detail). Refused propagates (a stop that counts)."""
    b = battery()
    if not b['charging']:
        return 'not_charging', dict(battery=b['raw'])
    if b['percentage'] < min_battery:
        return 'battery_low', dict(battery=b['raw'], minimum=min_battery)
    return None


# ---------- one step -------------------------------------------------------------------

def step_command(name, roots, *, apply, state_dir, out):
    if name == 'photos':
        cmd = [sys.executable, str(ARCHIVE_SHRINK), 'resave', *map(str, roots)]
    else:
        cmd = [sys.executable, str(VIDEO_SHRINK), *map(str, roots)]
    if apply:
        cmd.append('--apply')
    return cmd + ['--state-dir', str(state_dir), '--out', str(out)]


def stop_child(proc, grace):
    """SIGINT, then SIGKILL after the grace period. Journals recover either way."""
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def run_step(name, roots, *, apply, state_dir, out_dir, deadline, min_battery, poll, grace, clock=time.monotonic,
             final_deadline=None):
    """Run one existing tool; stop it at its deadline or when charging stops. Returns the step record.

    Reaching `deadline` before `final_deadline` is a step_budget stop (the next step still runs);
    reaching the final one is the pass's time_budget."""
    final_deadline = deadline if final_deadline is None else final_deadline
    out = out_dir/f'{name}.json'
    log = out_dir/f'{name}.log'
    if out.exists():
        out.unlink()
    cmd = step_command(name, roots, apply=apply, state_dir=state_dir, out=out)
    record = dict(step=name, command=[Path(cmd[1]).name], started_at=now_iso(), stop=None)
    with open(log, 'wb') as fh:
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT)
        while True:
            try:
                proc.wait(timeout=poll)
                break
            except subprocess.TimeoutExpired:
                pass
            if clock() >= deadline:
                record['stop'] = ('time_budget' if clock() >= final_deadline else 'step_budget', {})
            else:
                try:
                    cond = stop_condition(min_battery)
                except pb.Refused as exc:
                    cond = (str(exc), exc.detail)
                if cond:
                    record['stop'] = cond
            if record['stop']:
                stop_child(proc, grace)
                break
    record['returncode'] = proc.returncode
    record['finished_at'] = now_iso()
    record['log'] = str(log)
    report = None
    if out.is_file():
        try:
            report = json.loads(out.read_text())
        except ValueError as exc:
            record['report_unreadable'] = f'{type(exc).__name__}: {exc}'
    record['report'] = str(out) if report is not None else None
    record['counts'] = counts_of(report, apply) if report else {}
    if report and isinstance(report.get('failures'), list) and report['failures']:
        # Same error on different files is one error: leave the quoted path out.
        errors = Counter(re.sub(r"""(['"])/.*?\1""", '<path>', str(f.get('error'))) for f in report['failures'])
        record['top_failure'] = errors.most_common(1)[0][0]
    if report is None:
        # The tool left no report (killed, or crashed before writing it): keep what its own job status holds.
        fallback = job_status.JobStatus.read(job_status.status_dir(state_dir)/f'{STEP_JOBS[name]}.json') or {}
        last = fallback.get('last_progress') or {}
        # #89: a job status written by an earlier run is not this step's progress; keep its age and origin.
        stale = bool(fallback) and not fallback_is_current(fallback, record['started_at'])
        record['counts'] = counts_of(last, apply) if last and not stale else {}
        record['counts_from'] = ('tool job status (no report file)' if last and not stale else
                                 f"none: job status is from an earlier run (started_at {fallback.get('started_at')})"
                                 if stale else 'none: no report and no job status')
        record['report_missing'] = dict(returncode=proc.returncode, job_status_state=fallback.get('state'),
                                        job_status_started_at=fallback.get('started_at'),
                                        job_status_last_progress_at=fallback.get('last_progress_at'),
                                        job_status_mode=fallback.get('mode'))
    record['child_stop_reason'] = report.get('stop_reason') if report else None
    if record['stop'] is None and proc.returncode not in (0, 1):
        # The tool refused or crashed as a whole: keep its raw output (it never carries media bytes).
        tail = Path(log).read_text(errors='replace')[-8000:] if Path(log).exists() else ''
        record['stop'] = ('step_failed', dict(step=name, returncode=proc.returncode, output_tail=tail))
    return record


def fallback_is_current(fallback, step_started_at):
    """True when the tool's job status was started by this step (same second or later), not by an earlier run."""
    try:
        return job_status.parse_iso(fallback['started_at']) >= job_status.parse_iso(step_started_at)
    except (KeyError, TypeError, ValueError):
        return False


def counts_of(report, apply):
    """Per-step counts. Estimated bytes (dry run) and freed bytes (apply) never share a field (#89).

    `bytes` stays for older readers: freed bytes in apply mode, the whole estimate in a dry run."""
    n, b = (('replaced', 'reclaimed_bytes') if apply else ('would_replace', 'would_reclaim_bytes'))
    failures = report.get('failures', [])
    estimate = 0 if apply else int(report.get('would_reclaim_bytes', 0))
    carried = 0 if apply else int(report.get('would_reclaim_carried_bytes', 0))
    new = 0 if apply else int(report.get('would_reclaim_new_bytes', estimate - carried))
    return dict(changed=int(report.get(n, 0)), bytes=int(report.get(b, 0)),
                estimated_bytes=estimate, estimated_new_bytes=new, estimated_carried_bytes=carried,
                freed_bytes=int(report.get('reclaimed_bytes', 0)) if apply else 0,
                already_done=int(report.get('already_done', 0)),
                carried_from_earlier_dry_runs=int(report.get('already_measured', 0)),
                checked=int(report.get('checked', 0)), checked_failed=int(report.get('checked_failed', 0)),
                failures=len(failures) if isinstance(failures, list) else int(failures))


BYTE_FIELDS = ('estimated_bytes', 'estimated_new_bytes', 'estimated_carried_bytes', 'freed_bytes')


def free_bytes(roots):
    """Free space per file system the folders live on: the measured side of the ledger (#89)."""
    seen = {}
    for r in roots:
        try:
            dev = os.stat(r).st_dev
            if dev not in seen:
                seen[dev] = shutil.disk_usage(r).free
        except OSError:
            continue
    return sum(seen.values()) if seen else None


# ---------- run ----------------------------------------------------------------------

def resolve_folders(folders):
    """(existing, missing). Named folders must exist; the defaults may be partly absent on a phone."""
    explicit = bool(folders)
    names = folders or [shared_root()/n for n in DEFAULT_FOLDERS]
    roots = [Path(n).absolute() for n in names]
    existing = [r for r in roots if r.is_dir()]
    missing = [str(r) for r in roots if not r.is_dir()]
    pb.require(not (explicit and missing), 'invalid_folder', missing=missing)
    pb.require(bool(existing), 'no_folders', missing=missing,
               text='none of the autopilot folders exists; is shared storage set up (termux-setup-storage)?')
    return existing, missing


def run(*, apply=False, folders=None, state_dir=None, budget_minutes=BUDGET_MINUTES, min_battery=MIN_BATTERY,
        poll=POLL_SECONDS, grace=GRACE_SECONDS, steps=('photos', 'videos'), status=None, clock=time.monotonic):
    """One bounded pass. Returns the pass record; raises Refused for a whole-pass refusal."""
    state = state_path(state_dir)
    roots, missing = resolve_folders(folders)
    out_dir = state/'autopilot'
    out_dir.mkdir(parents=True, exist_ok=True)
    pass_record = dict(command='autopilot', mode='apply' if apply else 'dry_run', started_at=now_iso(),
                       budget_minutes=budget_minutes, min_battery=min_battery,
                       folders_missing=missing, steps=[], stop_reason='complete',
                       stop_detail={}, changed=0, bytes=0, stage_stops={},
                       **{f: 0 for f in BYTE_FIELDS}, disk_free_bytes_before=free_bytes(roots))
    first = stop_condition(min_battery)  # Refused here is a counted refusal with the raw error
    if first:
        pass_record['stop_reason'], pass_record['stop_detail'] = first
        pass_record.update(disk_free_bytes_after=pass_record['disk_free_bytes_before'], disk_delta_bytes=0)
        return pass_record
    deadline = clock() + budget_minutes*60
    total_changed = total_bytes = 0
    for index, name in enumerate(steps):
        if clock() >= deadline:
            pass_record['stop_reason'] = 'time_budget'
            break
        last_step = index == len(steps) - 1
        step_deadline = deadline if last_step else clock() + (deadline - clock())*FIRST_STEP_SHARE
        rec = run_step(name, roots, apply=apply, state_dir=state, out_dir=out_dir, deadline=step_deadline,
                       final_deadline=deadline, min_battery=min_battery, poll=poll, grace=grace, clock=clock)
        pass_record['steps'].append(rec)
        total_changed += rec['counts'].get('changed', 0)
        total_bytes += rec['counts'].get('bytes', 0)
        pass_record['changed'], pass_record['bytes'] = total_changed, total_bytes
        for field in BYTE_FIELDS:
            pass_record[field] += rec['counts'].get(field, 0)
        if rec.get('child_stop_reason') not in (None, 'complete'):
            pass_record['stage_stops'][name] = rec['child_stop_reason']
        elif rec['stop']:
            pass_record['stage_stops'][name] = rec['stop'][0]
        if status is not None and rec['counts']:
            # A step that checked files counts as progress even when it was cut short.
            status.progress(changed=total_changed, bytes=total_bytes, step=name)
        if rec['stop'] and rec['stop'][0] == 'step_budget':
            continue  # this step used its share and goes on next pass; the next step runs now
        if rec['stop']:
            pass_record['stop_reason'], pass_record['stop_detail'] = rec['stop'][0], rec['stop'][1]
            break
    pass_record['finished_at'] = now_iso()
    pass_record['disk_free_bytes_after'] = free_bytes(roots)
    before, after = pass_record['disk_free_bytes_before'], pass_record['disk_free_bytes_after']
    # Measured, not predicted: other apps also write, so this is the file systems' change, not AMBER's alone.
    pass_record['disk_delta_bytes'] = after - before if before is not None and after is not None else None
    return pass_record


# ---------- the one notification after a pass (amber#78) ---------------------------------

def human_size(n):
    return f'{n/1e9:.1f} GB' if n >= 1e8 else f'{max(n/1e6, 0.1):.1f} MB'


def freed_text(record):
    """"Freed 1.3 GB while charging: 212 photos, 3 videos.", or None when nothing was really freed."""
    if record.get('mode') != 'apply' or record.get('freed_bytes', 0) <= 0:
        return None
    counts = {s['step']: s['counts'].get('changed', 0) for s in record['steps']}
    parts = [f"{n} {name if n != 1 else name[:-1]}" for name, n in counts.items() if n]
    return f"Freed {human_size(record['freed_bytes'])} while charging" + (f": {', '.join(parts)}." if parts else '.')


def mostly_failing(steps):
    """(text, code) when a step failed on more than half of 20 or more files, else (None, None).

    The phone once retried the same photos for a week, 100,000 failures, while this said all was well (amber#71)."""
    for step in steps:
        counts = step['counts']
        failed, checked = counts.get('checked_failed', 0), counts.get('checked', 0)
        if checked >= 20 and failed*2 > checked:
            why = step.get('top_failure') or 'no error text'
            return f"{failed} of {checked} {step['step']} failed: {why}", f"mostly_failing:{step['step']}:{why}"
    return None, None


def failed_step_text(detail):
    """The exact reason a step failed as a whole: the tool's own refusal reason, else its last output line."""
    tail = detail.get('output_tail', '')
    reasons = re.findall(r'"reason": "([^"]+)"', tail)
    lines = [line.strip() for line in tail.splitlines() if line.strip()]
    said = reasons[-1] if reasons else lines[-1] if lines else 'no output'
    return f"the {detail.get('step')} step failed (exit {detail.get('returncode')}): {said}"


def _call(cmd):
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return dict(command=cmd[0], error=f'{type(exc).__name__}: {exc}')
    return dict(command=cmd[0], returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def _worked(result):
    return result.get('returncode') == 0


def post_notification(text, state):
    """Post on AMBER's own quiet channel. Returns what happened, raw; never posts where it could make a sound."""
    exe = shutil.which('termux-notification')
    if exe is None:
        return dict(posted=False, error='termux-notification not found on PATH (pkg install termux-api, and '
                                        'install the Termux:API app)', path=os.environ.get('PATH', ''))
    helper = Path(exe).resolve().parent.parent/'libexec'/'termux-api'
    channel = _call([str(helper), 'NotificationChannel', '--es', 'id', NOTIFY_CHANNEL, '--es', 'name',
                     'AMBER', '--es', 'priority', 'low'])
    if not _worked(channel):
        return dict(posted=False, error='the quiet channel could not be made, so nothing was posted', channel=channel)
    mute = ' '.join(shlex_quote(part) for part in (sys.executable, str(Path(__file__).resolve()), 'notify-off',
                                                   '--state-dir', str(Path(state).absolute())))
    result = _call([exe, '--id', NOTIFY_ID, '--channel', NOTIFY_CHANNEL, '--alert-once', '--title', 'AMBER',
                    '--content', text, '--button1', 'Mute', '--button1-action', mute])
    return dict(posted=_worked(result), channel=channel, notification=result)


def clear_notification():
    exe = shutil.which('termux-notification-remove')
    return _call([exe, NOTIFY_ID]) if exe else dict(error='termux-notification-remove not found on PATH')


def notify(state, *, freed=None, need=None, need_code=None, enabled=True, worked=True):
    """One notification when a pass freed space or needs the owner, silence otherwise.

    A need is told once: while the same stop code repeats, later passes stay silent (no nagging every
    6 h). The first pass that worked without it takes the old "Needs you" away; a pass that never started
    a step (not charging, battery low) proves nothing. Never raises: the pass is what counts."""
    try:
        folder = Path(state)/'autopilot'
        folder.mkdir(parents=True, exist_ok=True)
        before = job_status.JobStatus.read(folder/NOTIFY_STATE) or {}
        config = job_status.JobStatus.read(folder/NOTIFY_CONFIG) or {}
        told = before.get('need_told')
        entry = dict(at=now_iso(), need=need, need_code=need_code, need_told=told if need else None)
        if not enabled or config.get('notify') is False:
            entry['silent'] = '--no-notify' if not enabled else f"switched off at {config.get('changed_at')}"
            entry['need_told'] = None
        elif freed or (need and need_code != told):
            text = f"{freed or ''} {'Needs you: ' + need if need else 'Nothing needs you.'}".strip()
            entry.update(text=text, result=post_notification(text, state))
            if need and entry['result']['posted']:
                entry['need_told'] = need_code
        elif need:
            entry['silent'] = 'already told; the same reason still holds'
        else:
            entry['silent'] = 'nothing freed and nothing is wrong'
            if told and not worked:
                entry.update(need_told=told, silent='no step ran, so the earlier need still stands')
            elif told:
                entry['old_need_removed'] = clear_notification()
        (folder/NOTIFY_STATE).write_text(json.dumps(entry, indent=1, sort_keys=True))
        return entry
    except Exception:
        print(f'notification failed (the pass itself is not affected): {traceback.format_exc()}', file=sys.stderr)
        return None


def cmd_notify_switch(args):
    folder = state_path(args.state_dir)/'autopilot'
    folder.mkdir(parents=True, exist_ok=True)
    entry = dict(notify=args.command == 'notify-on', changed_at=now_iso())
    (folder/NOTIFY_CONFIG).write_text(json.dumps(entry, indent=1, sort_keys=True))
    if not entry['notify']:
        entry['removed'] = clear_notification()
    print(json.dumps(entry, indent=1, sort_keys=True))
    return 0


def lock(state):
    import fcntl
    state.mkdir(parents=True, exist_ok=True)
    fd = os.open(state/AUTOPILOT_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise pb.Refused('another_amber_run_active', lock=str(state/AUTOPILOT_LOCK)) from None
    return fd


def cmd_run(args):
    state = state_path(args.state_dir)
    mode = 'apply' if args.apply else 'dry_run'
    status = job_status.JobStatus(state, JOB_NAME, 'run', mode)
    fd = None
    try:
        fd = lock(state)
        status.started()
        record = run(apply=args.apply, folders=args.folder, state_dir=state, budget_minutes=args.budget_minutes,
                     min_battery=args.min_battery, poll=args.poll, grace=args.grace, status=status)
    except pb.Refused as exc:
        status.refused(str(exc), str(exc), exc.detail)
        if str(exc) != 'another_amber_run_active':  # the run that is active reports for itself
            notify(state, need=str(exc), need_code=str(exc), enabled=not args.no_notify)
        print(json.dumps(dict(status='refused', reason=str(exc), **exc.detail), indent=2, sort_keys=True))
        return 2
    except Exception as exc:
        status.crashed(exc)
        notify(state, need=f'{type(exc).__name__}: {exc}', need_code=type(exc).__name__, enabled=not args.no_notify)
        raise
    finally:
        if fd is not None:
            os.close(fd)
    (state/'autopilot').mkdir(parents=True, exist_ok=True)
    record['next_run'] = 'see: python tools/autopilot.py status'
    (state/'autopilot'/LAST_RUN).write_text(json.dumps(record, indent=1, sort_keys=True))
    stop = record['stop_reason']
    # not_charging/battery_low/time_budget are normal stops (state "stopped"); finish keeps the full text.
    status.finish(dict(stop_reason=stop, **{stop: record['stop_detail']} if stop != 'complete' else {},
                       changed=record['changed'], bytes=record['bytes'],
                       **{f: record[f] for f in BYTE_FIELDS}, disk_delta_bytes=record['disk_delta_bytes']),
                  report_file=str(state/'autopilot'/LAST_RUN))
    if stop == 'step_failed':
        need, code = failed_step_text(record['stop_detail']), f"step_failed:{record['stop_detail'].get('step')}"
    else:
        need, code = mostly_failing(record['steps'])
    notify(state, freed=freed_text(record), need=need, need_code=code, enabled=not args.no_notify,
           worked=bool(record['steps']))
    print(summary_line(record, apply=args.apply) + f"; full record: {state/'autopilot'/LAST_RUN}")
    return 0


def summary_line(record, *, apply):
    """One line that never calls an estimate freed (#89)."""
    delta = record.get('disk_delta_bytes')
    measured = 'unknown' if delta is None else f"{delta/1e9:+.3f} GB"
    if apply:
        head = f"Replaced {record['changed']} file(s), {record['freed_bytes']/1e9:.3f} GB freed"
    else:
        head = (f"Dry run: would replace {record['changed']} file(s), {record['estimated_bytes']/1e9:.3f} GB "
                f"would be freed (estimate: {record['estimated_new_bytes']/1e9:.3f} GB newly measured, "
                f"{record['estimated_carried_bytes']/1e9:.3f} GB carried from earlier dry runs); 0 GB freed")
    stages = ', '.join(f'{k}={v}' for k, v in record.get('stage_stops', {}).items()) or 'none'
    return (f"{head}; measured free-space change {measured}; stop={record['stop_reason']}; "
            f"stage stops: {stages}; steps={[s['step'] for s in record['steps']]}")


# ---------- install / uninstall / status -------------------------------------------------

def scheduler(args_list):
    exe = shutil.which('termux-job-scheduler')
    pb.require(exe is not None, 'scheduler_unavailable',
               text='termux-job-scheduler not found on PATH (pkg install termux-api, and install the Termux:API app)',
               path=os.environ.get('PATH', ''))
    proc = subprocess.run([exe, *args_list], capture_output=True, text=True, timeout=60)
    return dict(command=['termux-job-scheduler', *args_list], returncode=proc.returncode,
                stdout=proc.stdout, stderr=proc.stderr)


def job_script(state, *, apply, folders, budget_minutes, min_battery, no_notify=False):
    py = shlex_quote(sys.executable)
    parts = [py, shlex_quote(str(Path(__file__).resolve())), 'run', '--state-dir', shlex_quote(str(state)),
             '--budget-minutes', str(budget_minutes), '--min-battery', str(min_battery)]
    if apply:
        parts.append('--apply')
    if no_notify:
        parts.append('--no-notify')
    for f in folders or []:
        parts += ['--folder', shlex_quote(str(f))]
    return ('#!/data/data/com.termux/files/usr/bin/sh\n'
            '# written by: python tools/autopilot.py install; removed by uninstall\n'
            f'{" ".join(parts)} >> {shlex_quote(str(state/"autopilot"/"job.log"))} 2>&1\n')


def shlex_quote(s):
    import shlex
    return shlex.quote(s)


def cmd_install(args):
    state = state_path(args.state_dir)
    try:
        script = state/'autopilot'/JOB_SCRIPT
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(job_script(state, apply=args.apply, folders=args.folder,
                                     budget_minutes=args.budget_minutes, min_battery=args.min_battery,
                                     no_notify=args.no_notify))
        script.chmod(0o700)
        period_ms = int(args.period_hours*3600*1000)
        res = scheduler(['--script', str(script), '--job-id', str(JOB_ID), '--period-ms', str(period_ms),
                         '--charging', 'true', '--persisted', 'true', '--battery-not-low', 'true',
                         '--network', 'any'])
    except pb.Refused as exc:
        print(json.dumps(dict(status='refused', reason=str(exc), **exc.detail), indent=2, sort_keys=True))
        return 2
    mode = 'apply' if args.apply else 'dry_run'
    entry = dict(installed_at=now_iso(), mode=mode, job_id=JOB_ID, period_hours=args.period_hours, scheduler=res)
    # #89: install.json means "the scheduler accepted the job"; a refused registration keeps its raw output apart.
    if res['returncode'] == 0:
        (state/'autopilot'/'install.json').write_text(json.dumps(entry, indent=1, sort_keys=True))
        (state/'autopilot'/'install-failed.json').unlink(missing_ok=True)
    else:
        (state/'autopilot'/'install-failed.json').write_text(json.dumps(entry, indent=1, sort_keys=True))
    print(json.dumps(dict(installed=res['returncode'] == 0, mode=mode, job_id=JOB_ID,
                          period_hours=args.period_hours, scheduler=res, script=str(script)), indent=1, sort_keys=True))
    if mode == 'dry_run':
        print('Dry-run job: it only reports what it would free. Real replacement needs the owner\'s one switch: '
              'python tools/autopilot.py install --apply', file=sys.stderr)
    return 0 if res['returncode'] == 0 else 3


def cmd_uninstall(args):
    state = state_path(args.state_dir)
    try:
        res = scheduler(['--cancel', '--job-id', str(JOB_ID)])
    except pb.Refused as exc:
        print(json.dumps(dict(status='refused', reason=str(exc), **exc.detail), indent=2, sort_keys=True))
        return 2
    for name in (JOB_SCRIPT, 'install.json', 'install-failed.json'):
        (state/'autopilot'/name).unlink(missing_ok=True)
    print(json.dumps(dict(uninstalled=res['returncode'] == 0, job_id=JOB_ID, scheduler=res), indent=1, sort_keys=True))
    return 0 if res['returncode'] == 0 else 3


def cmd_status(args):
    state = state_path(args.state_dir)
    out = dict(job_id=JOB_ID)
    install = job_status.JobStatus.read(state/'autopilot'/'install.json')
    out['installed'] = install
    out['install_failed'] = job_status.JobStatus.read(state/'autopilot'/'install-failed.json')
    if install:
        next_t = None
        last = job_status.JobStatus.read(state/'autopilot'/LAST_RUN) or {}
        base = last.get('started_at') or install['installed_at']
        try:
            next_t = now_iso(job_status.parse_iso(base) + install['period_hours']*3600)
        except (ValueError, KeyError):
            pass
        out['next_run_at_earliest'] = next_t
        out['next_run_note'] = ('Android decides the exact time; it runs only while charging, about every '
                                f"{install['period_hours']} h")
    last = job_status.JobStatus.read(state/'autopilot'/LAST_RUN)
    out['last_run'] = None if not last else dict(
        started_at=last.get('started_at'), mode=last.get('mode'), changed=last.get('changed'),
        # #89: only real replacement frees bytes; a dry run's figure is an estimate.
        bytes_freed=last.get('freed_bytes', last.get('bytes') if last.get('mode') == 'apply' else 0),
        bytes_estimated=last.get('estimated_bytes'), bytes_estimated_new=last.get('estimated_new_bytes'),
        bytes_estimated_carried=last.get('estimated_carried_bytes'), disk_delta_bytes=last.get('disk_delta_bytes'),
        stage_stops=last.get('stage_stops'), stop_reason=last.get('stop_reason'), stop_detail=last.get('stop_detail'),
        steps=[dict(step=s['step'], returncode=s.get('returncode'), counts=s.get('counts'), top_failure=s.get('top_failure')) for s in last.get('steps', [])])
    out['notification'] = dict(config=job_status.JobStatus.read(state/'autopilot'/NOTIFY_CONFIG),
                               last=job_status.JobStatus.read(state/'autopilot'/NOTIFY_STATE))
    out['job_status'] = job_status.JobStatus.read(job_status.status_dir(state)/f'{JOB_NAME}.json')
    try:
        out['scheduler_pending'] = scheduler(['--pending'])
    except pb.Refused as exc:
        out['scheduler_pending'] = dict(refused=str(exc), **exc.detail)
    print(json.dumps(out, indent=1, sort_keys=True))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('run', 'install', 'uninstall', 'status', 'notify-off', 'notify-on'))
    parser.add_argument('--apply', action='store_true', help='really replace files (default: dry run)')
    parser.add_argument('--no-notify', action='store_true', help='no notification after this pass (install: after any)')
    parser.add_argument('--folder', action='append', help='folder to shrink (repeatable; default: DCIM Pictures '
                        'Download Documents Movies under ~/storage/shared)')
    parser.add_argument('--state-dir', help='journals, locks and status (default ~/.local/share/amber)')
    parser.add_argument('--budget-minutes', type=float, default=BUDGET_MINUTES)
    parser.add_argument('--min-battery', type=int, default=MIN_BATTERY)
    parser.add_argument('--period-hours', type=float, default=PERIOD_HOURS)
    parser.add_argument('--poll', type=float, default=POLL_SECONDS, help=argparse.SUPPRESS)
    parser.add_argument('--grace', type=float, default=GRACE_SECONDS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    return dict(run=cmd_run, install=cmd_install, uninstall=cmd_uninstall, status=cmd_status,
                **{'notify-off': cmd_notify_switch, 'notify-on': cmd_notify_switch})[args.command](args)


if __name__ == '__main__':
    sys.exit(main())
