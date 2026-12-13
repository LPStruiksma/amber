"""Phone job status: progress, full stop reasons with a named store, alarm routes, installed revision."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from tools import job_status as js
from tools import photo_batch as pb
from tools import archive_shrink as s
from tests.test_archive_shrink import jpeg

T0 = 1_800_000_000.0


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class JobStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)/'state'
        self.clock = Clock()

    def job(self, name='archive_shrink_resave'):
        return js.JobStatus(self.state, name, 'resave', 'dry_run', clock=self.clock, throttle=0)

    def read(self, name='archive_shrink_resave'):
        return json.loads((self.state/'status'/f'{name}.json').read_text())

    def test_progress_is_recorded_and_complete_reads_ok(self):
        st = self.job()
        st.started()
        self.clock.t += 60
        st.progress(checked=5, replaced=2)
        data = self.read()
        self.assertEqual(data['last_progress'], dict(checked=5, replaced=2))
        self.assertEqual(data['last_progress_at'], js.now_iso(T0 + 60))
        st.finish(dict(stop_reason='complete', checked=5))
        verdict = js.evaluate(self.read(), now=T0 + 120)
        self.assertEqual((verdict['verdict'], verdict['alarm']), ('complete', False))

    def test_silent_running_job_reads_stalled_after_window_never_idle(self):
        st = self.job()
        st.started()
        self.assertEqual(js.evaluate(self.read(), now=T0 + 5*3600)['verdict'], 'running')
        late = js.evaluate(self.read(), now=T0 + 6*3600 + 1)
        self.assertEqual((late['verdict'], late['alarm']), ('stalled', True))
        self.assertEqual(late['route']['labels'], ['next:strategy', 'priority:max'])

    def test_refusal_keeps_full_text_store_and_reset_and_counts_a_streak(self):
        for n in range(1, 5):
            st = self.job('photo_batch')
            st.refused('old_optimizer_running', 'old_optimizer_running',
                       dict(processes=['python photo_storage_optimizer.py'], held_locks=[], folder='/storage/private/folder'))
            data = self.read('photo_batch')
            self.assertEqual(data['attempts_refused_in_a_row'], n)
            self.clock.t += 600
        stop = data['stop']
        self.assertEqual(stop['code'], 'old_optimizer_running')
        self.assertIn('old optimizer', stop['store'])
        self.assertIn('stop the old optimizer', stop['reset'])
        self.assertEqual(stop['detail']['processes'], ['python photo_storage_optimizer.py'])
        self.assertNotIn('/storage/private', json.dumps(data))
        self.assertEqual(stop['detail_kept_out'], ['folder'])
        verdict = js.evaluate(data, now=self.clock.t)
        self.assertEqual((verdict['verdict'], verdict['alarm']), ('stalled', True))
        self.assertIn('refused 4 runs in a row', verdict['reasons'][0])
        self.assertIn('old_optimizer_running', verdict['reasons'][0])

    def test_progress_resets_the_streak_and_refusal_does_not_hide_the_stall_age(self):
        st = self.job()
        st.refused('low_space', 'low space', {})
        self.assertEqual(self.read()['attempts_refused_in_a_row'], 1)
        st = self.job()
        st.started()
        st.progress(checked=1)
        self.assertEqual(self.read()['attempts_refused_in_a_row'], 0)
        self.clock.t += 7*3600
        st = self.job()
        st.refused('low_space', 'low space', {})
        self.assertEqual(self.read()['last_progress_at'], js.now_iso(T0))
        self.assertTrue(js.evaluate(self.read(), now=self.clock.t)['alarm'])

    def test_blocked_second_run_does_not_overwrite_the_running_job(self):
        first = self.job()
        first.started()
        first.progress(checked=3)
        second = self.job()
        second.refused('another_amber_run_active', 'another_amber_run_active', dict(lock='/x/photo_batch.lock'))
        data = self.read()
        self.assertEqual(data['state'], 'running')
        self.assertEqual(data['last_progress'], dict(checked=3))
        self.assertEqual(data['blocked_attempt']['code'], 'another_amber_run_active')

    def test_stale_installed_revision_alarms_with_owner_and_install_commands(self):
        st = self.job()
        st.started()
        st.finish(dict(stop_reason='complete'))
        data = self.read()
        f = 'tools/job_status.py'
        main = {f: dict(blob='0'*40, committed_at=js.now_iso(T0 - 3*3600), main_sha='a'*40)}
        verdict = js.evaluate(data, now=T0, main=main)
        self.assertTrue(verdict['alarm'])
        self.assertEqual(verdict['owner'], 'Lukas')
        self.assertEqual(verdict['revision_lag'][0]['file'], f)
        self.assertEqual(verdict['revision_lag'][0]['lag_hours'], 3.0)
        cmds = js.install_commands([f], 'a'*40)
        self.assertIn('raw.githubusercontent.com/LPStruiksma/amber/' + 'a'*40 + '/tools/job_status.py', cmds[0])
        recent = {f: dict(blob='0'*40, committed_at=js.now_iso(T0 - 3600), main_sha='a'*40)}
        self.assertFalse(js.evaluate(data, now=T0, main=recent)['alarm'])
        same = {f: dict(blob=data['installed_revision'][f], committed_at=js.now_iso(T0 - 9*3600), main_sha='a'*40)}
        self.assertFalse(js.evaluate(data, now=T0, main=same)['alarm'])

    def test_set_route_runs_gh_and_keeps_raw_output(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='HTTP 403: secondary rate limit')
        result = dict(job='photo_batch', verdict='stalled', last_progress_at='x', reasons=['r'],
                      route=dict(labels=list(js.ALARM_LABELS), repo=js.REPO))
        log = js.set_route(result, 'LPStruiksma/amber#66', run=run)
        self.assertIn('next:strategy', calls[0])
        self.assertIn('priority:max', calls[0])
        self.assertEqual(log[1]['stderr'], 'HTTP 403: secondary rate limit')

    def test_reset_clears_all_status_files_only(self):
        self.job().started()
        self.job('photo_batch').started()
        (self.state/'photo_batch.lock').write_text('')
        self.assertEqual(js.main(['reset', '--state-dir', str(self.state)]), 0)
        self.assertEqual(list((self.state/'status').glob('*.json')) if (self.state/'status').exists() else [], [])
        self.assertTrue((self.state/'photo_batch.lock').exists())

    def test_check_cli_exit_codes_and_missing_alarm_target(self):
        st = self.job()
        st.started()
        data = self.read()
        data['last_progress_at'] = js.now_iso(__import__('time').time() - 7*3600)
        (self.state/'status'/'archive_shrink_resave.json').write_text(json.dumps(data))
        self.assertEqual(js.main(['check', '--state-dir', str(self.state)]), 1)
        old = os.environ.pop('AMBER_ALARM_ISSUE', None)
        try:
            self.assertEqual(js.main(['check', '--route', '--state-dir', str(self.state)]), 3)
        finally:
            if old:
                os.environ['AMBER_ALARM_ISSUE'] = old

    def test_finish_keeps_per_file_failures_and_alarms(self):
        st = self.job()
        st.started()
        report = dict(stop_reason='complete', status='ok_with_failures', checked=3,
                      failures=[dict(path='/private/a.jpg', error='OSError: boom', trace='x'),
                                dict(path='/private/b.jpg', error='OSError: boom'),
                                dict(path='/private/c.jpg', reason='io_or_codec_failure', error='y')])
        st.finish(report, report_file='archive-resave.json')
        data = self.read()
        self.assertEqual(data['failures']['total'], 3)
        self.assertEqual(data['failures']['texts'][0], dict(text='OSError: boom', count=2))
        self.assertEqual(data['full_record'], 'archive-resave.json')
        self.assertNotIn('/private', json.dumps(data))
        verdict = js.evaluate(data, now=T0 + 60)
        self.assertEqual((verdict['verdict'], verdict['alarm']), ('complete_with_failures', True))
        self.assertIn('2x OSError: boom', verdict['reasons'][0])

    def test_failed_route_exits_loudly_with_raw_output(self):
        st = self.job()
        st.started()
        data = self.read()
        data['last_progress_at'] = js.now_iso(time.time() - 7*3600)
        (self.state/'status'/'archive_shrink_resave.json').write_text(json.dumps(data))
        failing = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout='', stderr='HTTP 403: Resource not accessible')
        real = js.subprocess.run
        js.subprocess.run = failing
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                code = js.main(['check', '--route', '--issue', 'LPStruiksma/amber#66', '--state-dir', str(self.state)])
        finally:
            js.subprocess.run = real
        self.assertEqual(code, 4)
        report = json.loads(out.getvalue())
        self.assertIn('NOT set', report['route_error'])
        self.assertEqual(report['route_log'][0][0]['stderr'], 'HTTP 403: Resource not accessible')


class ToolIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.photos = self.root/'photos'
        self.photos.mkdir()
        (self.photos/'a.jpg').write_bytes(jpeg(1))
        self.state = self.root/'state'

    def run_tool(self, *extra):
        return subprocess.run([sys.executable, s.__file__, 'resave', str(self.photos), '--state-dir', str(self.state),
                               '--out', str(self.root/'out.json'), *extra], capture_output=True, text=True,
                              env=dict(os.environ, HOME=str(self.root)))

    def test_resave_dry_run_leaves_progress_and_complete_status(self):
        p = self.run_tool()
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads((self.state/'status'/'archive_shrink_resave.json').read_text())
        self.assertEqual(data['state'], 'complete')
        self.assertEqual(data['last_progress']['checked'], 1)
        self.assertEqual(data['stop']['code'], 'complete')
        self.assertIn('tools/job_status.py', data['installed_revision'])
        self.assertNotIn(str(self.photos), json.dumps(data))

    def test_long_duplicate_scan_counts_as_progress_in_both_modes(self):
        for n in range(3):
            (self.photos/f'dup{n}.jpg').write_bytes(jpeg(2))
        clock = Clock()
        for mode in (False, True):
            state = self.root/f'dstate{mode}'
            st = js.JobStatus(state, 'archive_shrink_dupes', 'dupes', 'x', clock=clock, throttle=0)
            beats = []
            orig = st.progress
            st.progress = lambda **c: (clock.__setattr__('t', clock.t + 7*3600), beats.append(c), orig(**c))
            report = s.run_dupes([self.photos], apply=mode, state_dir=state, home=self.root, status=st)
            phases = {b.get('phase') for b in beats}
            self.assertTrue({'listing', 'hashing', 'groups'} <= phases, phases)
            self.assertGreaterEqual(report['deleted' if mode else 'would_delete'], 1)
            data = json.loads((state/'status'/'archive_shrink_dupes.json').read_text())
            self.assertFalse(js.evaluate(data, now=clock.t + 3600)['verdict'] == 'stalled')

    def test_refused_run_writes_stop_with_store(self):
        p = subprocess.run([sys.executable, s.__file__, 'resave', str(self.root/'missing'), '--state-dir', str(self.state)],
                           capture_output=True, text=True, env=dict(os.environ, HOME=str(self.root)))
        self.assertEqual(p.returncode, 2)
        data = json.loads((self.state/'status'/'archive_shrink_resave.json').read_text())
        self.assertEqual(data['state'], 'refused')
        self.assertEqual(data['stop']['code'], 'invalid_folder')
        self.assertIn('fix the command line', data['stop']['reset'])
        self.assertNotIn('missing', json.dumps(data['stop']['detail']))


if __name__ == '__main__':
    unittest.main()


class StorageWeatherTest(unittest.TestCase):
    """amber#76: forecast line from synthetic free-space samples."""
    GB = 10**9
    NOW = T0 + 10*86400

    def rows(self, frees, *, step=86400, freed=None, noise=None):
        out = []
        for i, f in enumerate(frees):
            r = dict(t=js.now_iso(T0 + i*step), free=int(f), total=256*self.GB, job='photo_batch', when='end')
            if freed and i in freed:
                r['amber_total_bytes'] = freed[i]
            out.append(r)
        return out

    def test_too_few_samples_says_so(self):
        w = js.storage_weather(self.rows([100*self.GB, 99*self.GB]), now=self.NOW)
        self.assertFalse(w['enough_data'])
        self.assertIn('not enough data', w['text'])
        w = js.storage_weather(self.rows([100*self.GB, 99*self.GB, 98*self.GB], step=3600), now=self.NOW)
        self.assertFalse(w['enough_data'])  # 3 samples but only 2 hours

    def test_steady_fill(self):
        w = js.storage_weather(self.rows([(100 - 2*i)*self.GB for i in range(6)]), now=T0 + 5*86400)
        self.assertTrue(w['enough_data'])
        self.assertAlmostEqual(w['rate_gb_per_day'], 2.0, places=2)
        self.assertEqual(w['full_date'], js.time.strftime('%Y-%m-%d', js.time.gmtime(T0 + 5*86400 + 45*86400)))
        self.assertIn('filling 2.00 GB/day', w['text'])
        self.assertEqual(w['days_gained'], 0.0)

    def test_amber_savings_excluded_and_counted(self):
        # Phone fills 2 GB/day; on day 3 AMBER frees 4 GB (free space jumps up), journal total 4 GB.
        frees = [100, 98, 96, 98, 96, 94]
        frees = [f*self.GB for f in frees]
        w = js.storage_weather(self.rows(frees, freed={3: 4*self.GB, 4: 4*self.GB}), now=T0 + 5*86400)
        self.assertAlmostEqual(w['rate_gb_per_day'], 2.0, places=2)
        self.assertAlmostEqual(w['freed_7d_gb'], 4.0, places=2)
        self.assertAlmostEqual(w['days_gained'], 2.0, places=1)  # cumulative total counted once, not twice
        self.assertIn('2.0 days gained', w['text'])

    def test_noisy_series_gives_range_and_no_trend_text(self):
        w = js.storage_weather(self.rows([x*self.GB for x in (100, 103, 99, 104, 98, 102)]), now=T0 + 5*86400)
        self.assertTrue(w['enough_data'])
        self.assertIn('no stable fill trend', w['text'])
        noisy = [100, 97.5, 97, 94.5, 94.5, 90]
        w = js.storage_weather(self.rows([x*self.GB for x in noisy]), now=T0 + 5*86400)
        lo, hi = w['full_range']
        self.assertLessEqual(lo, w['full_date'])
        self.assertLessEqual(w['full_date'], hi)

    def test_hook_samples_at_start_and_end_and_show_prints_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)/'state'
            clock = Clock()
            job = js.JobStatus(state, 'photo_batch', 'photo_batch', 'apply', clock=clock, throttle=0,
                               disk_usage=lambda: (50*self.GB, 256*self.GB))
            job.started()
            clock.t += 60
            job.finish(dict(stop_reason='complete', total_reclaimed_by_amber_bytes=3*self.GB))
            rows = js.load_samples(state)
            self.assertEqual([r['when'] for r in rows], ['start', 'end'])
            self.assertEqual(rows[1]['amber_total_bytes'], 3*self.GB)
            self.assertNotIn('path', json.dumps(rows))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                js.main(['show', '--state-dir', str(state)])
            self.assertIn('Storage weather: not enough data yet (2 samples', out.getvalue().splitlines()[-1])
            with contextlib.redirect_stdout(io.StringIO()):
                js.main(['reset', '--state-dir', str(state)])
            self.assertEqual(len(js.load_samples(state)), 2)  # reset clears stops, keeps history

    def test_dry_run_counts_no_savings(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = js.JobStatus(Path(tmp), 'photo_batch', 'photo_batch', 'dry_run', clock=Clock(), throttle=0,
                               disk_usage=lambda: (1, 2))
            job.finish(dict(stop_reason='complete', total_reclaimed_by_amber_bytes=99))
            self.assertNotIn('amber_total_bytes', js.load_samples(tmp)[0])

    def test_failing_disk_usage_never_stops_job(self):
        def boom():
            raise OSError('no such volume')
        with tempfile.TemporaryDirectory() as tmp:
            job = js.JobStatus(Path(tmp), 'photo_batch', 'photo_batch', 'apply', clock=Clock(), throttle=0, disk_usage=boom)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                job.started()
            self.assertIn('no such volume', err.getvalue())
            self.assertEqual(job.data['state'], 'running')
