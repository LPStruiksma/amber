"""Phone job status: last verified progress, full stop reason, named stop store, installed revision.

A long AMBER phone job (photo_batch.py, archive_shrink.py resave|dupes) keeps one small JSON file
per job in <state-dir>/status/ (default ~/.local/share/amber/status/). It is the only place a seat,
the phone worker or Lukas needs to read to know whether a job is moving. It holds counts, codes,
the full non-sensitive stop text and the name of the store that holds a stop. It never holds photo
paths, folder names or media: the full raw record of a run stays in the job's own JSON report and
stdout on the phone, and `stop.detail_kept_out` says which keys were left out for that reason.

Rules this implements (autodev docs/agents/standing-rules.md section 7, R-LIVE-01..04):
  * Alarm (R-LIVE-01): `check` reads the status files. A job that shows no real progress for 6 h,
    or was refused 4 times in a row, reads `stalled` (never `idle`); the alarm names a route
    (`next:strategy` + `priority:max` on a work item) and `check --route` sets it with `gh` and
    alerts Lukas in a comment. A note alone is no alarm.
  * One reset (R-LIVE-02): every stop names its store and the one command that clears it. This
    module keeps the only latched state (the status files); `python tools/job_status.py reset`
    clears all of them. Run locks are held by the running process and release when it exits; the
    journal is history, never a stop.
  * Fix reaches the runtime (R-LIVE-03): the installed revision is the git blob hash of every
    tools/*.py file next to this one. `check --fetch-main` compares them with live `main`; a file
    on the phone that is older than main by more than 2 h alarms with the named owner (Lukas) and
    the exact install commands.

Storage weather (amber#76): at the start and end of each job a sample of free/total bytes of shared
storage is appended to <status>/storage_samples.jsonl (numbers only, no paths). `show` ends with one
plain line: fill rate (GB/day, AMBER's own savings added back), forecast full date with a range, and
days gained by AMBER in the last 7 days. With fewer than 3 samples over 2 days it says so.
No background sampler: a sample is only taken when an AMBER command already runs.

Never let a status write stop a job: a write failure is printed to stderr in full and the job goes on.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import traceback
import urllib.request

SCHEMA = 'amber-job-status/v1'
STATUS_SUBDIR = 'status'
WINDOW_SECONDS = 6 * 3600
REFUSAL_LIMIT = 4
REVISION_LAG_SECONDS = 2 * 3600
WRITE_THROTTLE_SECONDS = 10
REPO = 'LPStruiksma/amber'
ALARM_LABELS = ('next:strategy', 'priority:max')
DEFAULT_STATE_DIR = '.local/share/amber'
# Keys that carry a photo or folder path: kept in the job's own report, not in the status file.
SAMPLES_FILE = 'storage_samples.jsonl'
MIN_SAMPLES = 3
MIN_SPAN_SECONDS = 2 * 86400
GAIN_WINDOW_SECONDS = 7 * 86400
DAY = 86400
# Report keys: cumulative per job (journal totals) and per run.
CUMULATIVE_KEYS = ('total_reclaimed_by_amber_bytes', 'total_reclaimed_by_archive_shrink_bytes')
RUN_KEYS = ('freed_bytes',)
PRIVATE_KEYS = frozenset({'folder', 'roots', 'at', 'path', 'paths', 'tmp', 'keep', 'remove'})


def now_iso(t):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))


def parse_iso(text):
    return time.mktime(time.strptime(text, '%Y-%m-%dT%H:%M:%SZ')) - time.timezone


def status_dir(state_dir=None, home=None):
    base = Path(state_dir) if state_dir else Path(home or Path.home())/DEFAULT_STATE_DIR
    return base/STATUS_SUBDIR


def git_blob_sha(path):
    data = Path(path).read_bytes()
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def installed_revision(tools_dir=None):
    """git blob hash of each tools/*.py file next to this one: equals main's blob when it is current."""
    tools_dir = Path(tools_dir or Path(__file__).resolve().parent)
    return {f'tools/{p.name}': git_blob_sha(p) for p in sorted(tools_dir.glob('*.py'))}


def describe_stop(code, detail, state_dir):
    """(store, reset) for a stop code: where the stop is held and the one thing that clears it."""
    home = str(Path.home())

    def short(p):
        p = str(p)
        return '~' + p[len(home):] if p.startswith(home) else p

    if code == 'another_amber_run_active':
        lock = detail.get('lock') or str(Path(state_dir)/'photo_batch.lock')
        return (f'run lock {short(lock)}, held by the other running AMBER process',
                'stop the other AMBER run; the lock is released by the system when it exits '
                '(nothing to delete)')
    if code == 'old_optimizer_running':
        return ('processes or watcher lock of the old optimizer (see detail.processes / detail.held_locks)',
                'stop the old optimizer (pkill -f photo_storage_optimizer) and run again')
    if code == 'low_space':
        return ('free space on the shared-storage volume (see detail.low_space)',
                'free space on the phone, then run again')
    if code in ('invalid_folder', 'scratch_inside_folder', 'missing_compiler', 'invalid_interrupt'):
        return ('command line or toolchain; no stored state',
                'fix the command line or install the missing tool named in the text, then run again')
    return ('none: no state is kept for this stop, the next run retries',
            'run again; if it stops the same way, python tools/job_status.py check routes it')


def scrub(detail):
    """(kept, left_out): path-carrying keys stay in the job's own report, not in the status file."""
    kept = {k: v for k, v in (detail or {}).items() if k not in PRIVATE_KEYS}
    left_out = sorted(k for k in (detail or {}) if k in PRIVATE_KEYS)
    return kept, left_out


def failure_summary(report):
    """Per-file failures of a finished run: total, and each distinct non-sensitive error text with its
    count. Paths are left out; the full per-file record is the job's own report (`full_record`)."""
    items = [*report.get('failures', []), *report.get('errors', []), *report.get('refused', [])]
    texts = {}
    for item in items:
        text = item.get('reason') or item.get('error') or 'no error text recorded'
        texts[text] = texts.get(text, 0) + 1
    return dict(total=len(items), texts=[dict(text=t, count=n) for t, n in sorted(texts.items(), key=lambda kv: -kv[1])])


# ---------- storage weather -----------------------------------------------------------

def default_disk_usage(state_dir):
    """(free, total) bytes of shared storage; the state dir's volume when shared storage is absent."""
    shared = Path.home()/'storage'/'shared'
    target = Path(os.environ.get('AMBER_STORAGE_PATH') or (shared if shared.is_dir() else state_dir))
    u = shutil.disk_usage(target)
    return u.free, u.total


def record_sample(status_path, t, disk_usage, job, **extra):
    """Append one sample. Never raises: a failure is printed in full and the job goes on."""
    try:
        free, total = disk_usage()
        row = dict(t=now_iso(t), free=free, total=total, job=job, **extra)
        path = Path(status_path).parent/SAMPLES_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as f:
            f.write(json.dumps(row, sort_keys=True) + '\n')
    except Exception:
        print(f'storage sample failed (job goes on): {traceback.format_exc()}', file=sys.stderr)


def load_samples(state_dir=None):
    path = status_dir(state_dir)/SAMPLES_FILE
    rows = []
    try:
        for line in path.read_text().splitlines():
            try:
                row = json.loads(line)
                parse_iso(row['t'])
                rows.append(row)
            except (ValueError, KeyError):
                continue  # a torn or foreign line is skipped, the rest still counts
    except OSError:
        pass
    return sorted(rows, key=lambda r: r['t'])


def amber_freed_deltas(rows):
    """[(t, bytes AMBER freed since that job's previous sample)] from the cumulative/per-run fields."""
    last, out = {}, []
    for r in rows:
        freed = r.get('amber_run_bytes') or 0
        if 'amber_total_bytes' in r:
            freed += max(0, r['amber_total_bytes'] - last.get(r['job'], 0))
            last[r['job']] = r['amber_total_bytes']
        if freed:
            out.append((parse_iso(r['t']), freed))
    return out


def storage_weather(rows, *, now):
    """Dict with fill rate, forecast range and days gained, or {'enough_data': False, 'text': ...}."""
    pts = [(parse_iso(r['t']), r['free']) for r in rows]
    span = pts[-1][0] - pts[0][0] if pts else 0
    if len(pts) < MIN_SAMPLES or span < MIN_SPAN_SECONDS:
        return dict(enough_data=False, samples=len(pts), span_days=round(span/DAY, 2),
                    text=f'Storage weather: not enough data yet ({len(pts)} samples over {span/DAY:.1f} days; '
                         f'needs {MIN_SAMPLES} over {MIN_SPAN_SECONDS//DAY} days).')
    deltas = amber_freed_deltas(rows)
    # Free space AMBER's savings added back out: what free would be had AMBER never freed anything.
    adj = [(t, f - sum(b for dt, b in deltas if dt <= t)) for t, f in pts]
    n = len(adj)
    mt = sum(t for t, _ in adj)/n
    my = sum(y for _, y in adj)/n
    sxx = sum((t - mt)**2 for t, _ in adj)
    slope = sum((t - mt)*(y - my) for t, y in adj)/sxx  # bytes/second, negative = filling
    resid = sum((y - (my + slope*(t - mt)))**2 for t, y in adj)
    se = (resid/(n - 2)/sxx)**0.5 if n > 2 else 0.0
    rate = -slope*DAY
    se_day = se*DAY
    free_now = pts[-1][1]
    freed_week = sum(b for dt, b in deltas if now - GAIN_WINDOW_SECONDS < dt <= now)
    out = dict(enough_data=True, samples=n, span_days=round(span/DAY, 2), rate_gb_per_day=round(rate/1e9, 3),
               rate_se_gb_per_day=round(se_day/1e9, 3), free_gb=round(free_now/1e9, 1),
               freed_7d_gb=round(freed_week/1e9, 2), days_gained=None, full_date=None, full_range=None)
    if rate - se_day <= 0:
        out['text'] = (f'Storage weather: no stable fill trend yet ({rate/1e9:+.2f} GB/day, uncertainty '
                       f'{se_day/1e9:.2f}); {free_now/1e9:.0f} GB free; AMBER freed {freed_week/1e9:.1f} GB in 7 days.')
        return out
    date = lambda days: time.strftime('%Y-%m-%d', time.gmtime(now + days*DAY))
    mid = free_now/rate
    early, late = free_now/(rate + se_day), free_now/(rate - se_day)
    out.update(full_date=date(mid), full_range=[date(early), date(late)],
               days_gained=round(freed_week/rate, 1))
    out['text'] = (f'Storage weather: filling {rate/1e9:.2f} GB/day (without AMBER); full about {date(mid)} '
                   f'(range {date(early)} to {date(late)}); AMBER freed {freed_week/1e9:.1f} GB in 7 days '
                   f'= {freed_week/rate:.1f} days gained.')
    return out


def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, path)


class JobStatus:
    """One job's status file. Writes never raise: a failure goes to stderr in full."""

    def __init__(self, state_dir, job, command, mode, *, clock=time.time, tools_dir=None, throttle=WRITE_THROTTLE_SECONDS,
                 disk_usage=None):
        self.state_dir = Path(state_dir) if state_dir else Path.home()/DEFAULT_STATE_DIR
        self.path = status_dir(self.state_dir)/f'{job}.json'
        self.clock = clock
        self.throttle = throttle
        self.disk_usage = disk_usage or (lambda: default_disk_usage(self.state_dir))
        self.last_write = 0.0
        self.previous = self.read(self.path) or {}
        self.refused_in_a_row = self.previous.get('attempts_refused_in_a_row', 0)
        t = clock()
        self.data = dict(schema=SCHEMA, job=job, command=command, mode=mode, state='running', pid=os.getpid(),
                         started_at=now_iso(t),
                         last_progress_at=self.previous.get('last_progress_at', now_iso(t)),
                         last_progress=self.previous.get('last_progress', {}),
                         attempts_refused_in_a_row=self.refused_in_a_row, stop=None,
                         installed_revision=installed_revision(tools_dir), updated_at=now_iso(t))

    def started(self):
        """Call once the run lock is held: only the running process may write 'running'."""
        self.data['last_progress_at'] = now_iso(self.clock())
        self._write(force=True)
        self._sample('start')

    def _sample(self, when, report=None):
        extra = {}
        if report and self.data.get('mode') != 'dry_run':
            for k in CUMULATIVE_KEYS:
                if isinstance(report.get(k), int):
                    extra['amber_total_bytes'] = report[k]
            for k in RUN_KEYS:
                if isinstance(report.get(k), int):
                    extra['amber_run_bytes'] = report[k]
        record_sample(self.path, self.clock(), self.disk_usage, self.data['job'], when=when, **extra)

    @staticmethod
    def read(path):
        try:
            return json.loads(Path(path).read_text())
        except (OSError, ValueError):
            return None

    def _write(self, force=False):
        t = self.clock()
        if not force and t - self.last_write < self.throttle:
            return
        self.data['updated_at'] = now_iso(t)
        try:
            _atomic_write(self.path, self.data)
            self.last_write = t
        except OSError:
            print(f'job status write failed (job goes on): {traceback.format_exc()}', file=sys.stderr)

    def progress(self, **counts):
        """Real progress: a photo checked or swapped. Resets the refusal streak."""
        self.data['last_progress_at'] = now_iso(self.clock())
        self.data['last_progress'] = counts
        self.data['attempts_refused_in_a_row'] = 0
        self._write()

    def refused(self, code, text, detail=None, **extra):
        """The whole run was refused before or during work: a stop that counts toward the streak."""
        self._stop('refused', code, text, detail, streak=True, **extra)

    def crashed(self, exc):
        self._stop('refused', type(exc).__name__, str(exc), dict(trace=traceback.format_exc()), streak=True)

    def finish(self, report, report_file=None):
        reason = report.get('stop_reason', 'complete')
        counts = {k: v for k, v in report.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        self.data['last_progress'] = counts or self.data['last_progress']
        failures = failure_summary(report)
        if reason in ('complete', 'limit'):
            self.data['last_progress_at'] = now_iso(self.clock())
            self.data['state'] = 'complete'
            self.data['stop'] = dict(code=reason, text='finished as asked' if reason == 'complete' else
                                     'stopped at the --limit given on the command line',
                                     store='none', reset='none needed')
            self.data['failures'] = failures
            self.data['full_record'] = report_file
            self.data['attempts_refused_in_a_row'] = 0
            self._write(force=True)
            self._sample('end', report)
        else:
            self._stop('stopped', reason, f'run stopped early: {reason}', report.get(reason) or {}, streak=False)
            self.data['failures'] = failures
            self.data['full_record'] = report_file
            self._write(force=True)
            self._sample('end', report)

    def _stop(self, state, code, text, detail, *, streak):
        detail = dict(detail or {})
        store, reset = describe_stop(code, detail, self.state_dir)
        kept, left_out = scrub(detail)
        if code == 'another_amber_run_active' and self.previous.get('state') == 'running':
            # The other run owns the file: note the blocked attempt there, do not overwrite its state.
            current = self.read(self.path) or self.previous
            current['blocked_attempt'] = dict(at=now_iso(self.clock()), code=code, text=text, store=store, reset=reset)
            self.data = current
            self._write(force=True)
            return
        self.data['state'] = state
        if streak:
            self.data['attempts_refused_in_a_row'] = self.refused_in_a_row + 1
        self.data['stop'] = dict(code=code, text=text, store=store, reset=reset, detail=kept,
                                 detail_kept_out=left_out, at=now_iso(self.clock()))
        self._write(force=True)
        self._sample('end')


# ---------- reading: the alarm --------------------------------------------------------

def evaluate(data, *, now, main=None, window=WINDOW_SECONDS, refusal_limit=REFUSAL_LIMIT,
             lag_limit=REVISION_LAG_SECONDS):
    """Verdict for one job status. `main` is {file: dict(blob=, committed_at=)} from live main, or None."""
    reasons, alarm = [], False
    age = now - parse_iso(data['last_progress_at'])
    state = data['state']
    streak = data.get('attempts_refused_in_a_row', 0)
    stop = data.get('stop') or {}
    if streak >= refusal_limit:
        verdict, alarm = 'stalled', True
        reasons.append(f"refused {streak} runs in a row; last stop {stop.get('code')}: {stop.get('text')} "
                       f"(held by: {stop.get('store')}; reset: {stop.get('reset')})")
    elif state != 'complete' and age > window:
        verdict, alarm = 'stalled', True
        reasons.append(f"no verified progress for {age/3600:.1f} h (state {state}); "
                       f"last stop {stop.get('code')}: {stop.get('text')}" if stop else
                       f"no verified progress for {age/3600:.1f} h while state is {state}")
    elif state in ('refused', 'stopped'):
        verdict = 'stopped'
        reasons.append(f"{stop.get('code')}: {stop.get('text')} (held by: {stop.get('store')}; reset: {stop.get('reset')})")
    else:
        verdict = state
    failures = data.get('failures') or {}
    if state == 'complete' and failures.get('total'):
        verdict, alarm = 'complete_with_failures', True
        reasons.append(f"{failures['total']} per-file failures; most common: "
                       + '; '.join(f"{t['count']}x {t['text']}" for t in failures['texts'][:5])
                       + f" (full record: {data.get('full_record')})")
    out = dict(job=data['job'], verdict=verdict, alarm=alarm, reasons=reasons,
               last_progress_at=data['last_progress_at'], last_progress=data.get('last_progress'),
               stop=stop or None, route=None, owner=None)
    if main is not None:
        stale = [(f, m) for f, m in sorted(main.items())
                 if f in data['installed_revision'] and data['installed_revision'][f] != m['blob']
                 and now - parse_iso(m['committed_at']) > lag_limit]
        if stale:
            out['alarm'] = True
            out['owner'] = 'Lukas'
            out['revision_lag'] = [dict(file=f, installed=data['installed_revision'][f], main=m['blob'],
                                        main_changed_at=m['committed_at'],
                                        lag_hours=round((now - parse_iso(m['committed_at'])) / 3600, 1))
                                   for f, m in stale]
            out['reasons'].append(f"installed tools are older than main by more than {lag_limit/3600:.0f} h: "
                                  + ', '.join(f for f, _ in stale))
    if out['alarm']:
        out['route'] = dict(labels=list(ALARM_LABELS), repo=REPO)
    return out


def install_commands(stale, main_sha, tools_dir='"$AMBER_TOOLS"'):
    return [f'curl -fsSL -o {tools_dir}/{f.split("/", 1)[1]} '
            f'https://raw.githubusercontent.com/{REPO}/{main_sha}/{f}' for f in stale]


def _get_json(url):
    request = urllib.request.Request(url, headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'amber-job-status'})
    with urllib.request.urlopen(request, timeout=30) as r:
        return json.loads(r.read())


def fetch_main(files):
    """Blob hash and last commit time on main for each tools file; raises with the raw error."""
    api = f'https://api.github.com/repos/{REPO}'
    tree = _get_json(f'{api}/git/trees/main?recursive=1')
    blobs = {e['path']: e['sha'] for e in tree['tree'] if e['type'] == 'blob'}
    head = _get_json(f'{api}/commits/main')['sha']
    main = {}
    for f in files:
        if f in blobs:
            commit = _get_json(f'{api}/commits?path={f}&sha=main&per_page=1')[0]
            main[f] = dict(blob=blobs[f], committed_at=commit['commit']['committer']['date'], main_sha=head)
    return main


def set_route(result, issue, run=None):
    run = run or subprocess.run
    """Put the alarm on a work item: labels + a comment that alerts Lukas. Returns what happened, raw."""
    repo, _, number = issue.partition('#')
    lines = [f"Alarm (R-LIVE-01): AMBER phone job `{result['job']}` reads **{result['verdict']}** "
             f"(last verified progress {result['last_progress_at']}).", *[f'- {r}' for r in result['reasons']]]
    if result.get('owner'):
        lines.append(f"Owner: @LPStruiksma installs the newer tools on the phone: {result.get('install', [])}")
    body = '\n'.join(lines)
    steps = [['gh', 'issue', 'edit', number, '-R', repo, *[a for lab in result['route']['labels'] for a in ('--add-label', lab)]],
             ['gh', 'issue', 'comment', number, '-R', repo, '--body', body]]
    log = []
    for cmd in steps:
        try:
            p = run(cmd, capture_output=True, text=True)
            log.append(dict(cmd=cmd[:4], returncode=p.returncode, stdout=p.stdout, stderr=p.stderr))
        except OSError as exc:
            log.append(dict(cmd=cmd[:4], error=f'{type(exc).__name__}: {exc}'))
    return log


# ---------- CLI ------------------------------------------------------------------------

def load_all(state_dir=None):
    d = status_dir(state_dir)
    return [json.loads(p.read_text()) for p in sorted(d.glob('*.json'))] if d.is_dir() else []


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('show', 'check', 'reset'))
    parser.add_argument('--state-dir')
    parser.add_argument('--fetch-main', action='store_true', help='compare installed tools with live main (public API)')
    parser.add_argument('--route', action='store_true', help='on alarm, label and comment on --issue with gh')
    parser.add_argument('--issue', default=os.environ.get('AMBER_ALARM_ISSUE'), help='REPO#N work item for the alarm')
    args = parser.parse_args(argv)
    if args.command == 'reset':
        d = status_dir(args.state_dir)
        removed = sorted(p.name for p in d.glob('*.json')) if d.is_dir() else []
        for name in removed:
            (d/name).unlink()
        print(json.dumps(dict(reset='all job status files', removed=removed,
                              not_touched='run locks (released by their process), journals (history), '
                                          f'{SAMPLES_FILE} (storage history)'), indent=1))
        return 0
    jobs = load_all(args.state_dir)
    if args.command == 'show':
        print(json.dumps(jobs, indent=1, sort_keys=True))
        print(storage_weather(load_samples(args.state_dir), now=time.time())['text'])
        return 0
    main_info, fetch_error = None, None
    if args.fetch_main:
        files = sorted({f for j in jobs for f in j['installed_revision']})
        try:
            main_info = fetch_main(files)
        except Exception:
            fetch_error = traceback.format_exc()
    results = [evaluate(j, now=time.time(), main=main_info) for j in jobs]
    if main_info:
        sha = next(iter(main_info.values()))['main_sha']
        for r in results:
            if r.get('revision_lag'):
                r['install'] = install_commands([x['file'] for x in r['revision_lag']], sha)
    alarmed = [r for r in results if r['alarm']]
    report = dict(jobs=results, alarm=bool(alarmed), main_fetch_error=fetch_error)
    code = 1 if alarmed else 0
    if alarmed and args.route:
        if not args.issue:
            report['route_error'] = 'alarm_target_missing: pass --issue REPO#N or set AMBER_ALARM_ISSUE'
            code = 3
        else:
            report['route_log'] = [set_route(r, args.issue) for r in alarmed]
            failed = [step for log in report['route_log'] for step in log if step.get('returncode') != 0]
            if failed:
                report['route_error'] = 'route_failed: the alarm was NOT set; raw gh output is in route_log'
                code = 4
    print(json.dumps(report, indent=1, sort_keys=True))
    return code


if __name__ == '__main__':
    sys.exit(main())
