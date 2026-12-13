"""Autopilot: charging/battery/time-budget policy, resumable passes, scheduler calls. Generated media and fake termux-* commands only."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

from tools import autopilot as ap
from tools import job_status as js
from tests.test_archive_shrink import jpeg

TOOL = str(Path(ap.__file__).absolute())
HAVE_VIDEO = bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root/'home'
        self.home.mkdir()
        self.state = self.root/'state'
        self.bin = self.root/'bin'
        self.bin.mkdir()
        self.battery_file = self.root/'battery.json'
        self.sched_log = self.root/'scheduler.log'
        self.battery(100, 'PLUGGED_AC')
        self.fake('termux-battery-status', f'cat {self.battery_file}')
        self.fake('termux-job-scheduler', f'echo "$@" >> {self.sched_log}\necho \'{{"ok": true}}\'')
        env = dict(PATH=f'{self.bin}{os.pathsep}{os.environ["PATH"]}', HOME=str(self.home))
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.media = self.root/'shared'/'DCIM'
        self.media.mkdir(parents=True)

    def fake(self, name, body):
        p = self.bin/name
        p.write_text(f'#!/bin/sh\n{body}\n')
        p.chmod(p.stat().st_mode | stat.S_IEXEC)

    def battery(self, pct, plugged):
        self.battery_file.write_text(json.dumps(dict(percentage=pct, plugged=plugged, status='CHARGING', health='GOOD')))

    def photo(self, name, seed):
        p = self.media/name
        p.write_bytes(jpeg(seed))
        return p

    def run_pass(self, **kw):
        kw.setdefault('folders', [str(self.media)])
        kw.setdefault('state_dir', self.state)
        kw.setdefault('poll', 0.1)
        kw.setdefault('grace', 5)
        return ap.run(**kw)

    def cli(self, *args, code=0):
        p = subprocess.run([sys.executable, TOOL, *args, '--state-dir', str(self.state)], capture_output=True,
                           text=True, timeout=300, cwd=self.root)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p


class BatteryPolicy(Base):
    def test_missing_battery_command_refuses_with_raw_text_and_never_guesses(self):
        (self.bin/'termux-battery-status').unlink()
        with mock.patch.dict(os.environ, PATH=str(self.bin)):
            with self.assertRaises(ap.pb.Refused) as cm:
                ap.battery()
        self.assertEqual(str(cm.exception), 'battery_status_unavailable')
        self.assertIn('termux-battery-status not found', cm.exception.detail['text'])

    def test_failing_and_unreadable_battery_keep_raw_output(self):
        self.fake('termux-battery-status', 'echo "No Termux:API app" >&2; exit 3')
        with self.assertRaises(ap.pb.Refused) as cm:
            ap.battery()
        self.assertEqual(cm.exception.detail['returncode'], 3)
        self.assertIn('No Termux:API app', cm.exception.detail['stderr'])
        self.fake('termux-battery-status', 'echo "not json"')
        with self.assertRaises(ap.pb.Refused) as cm:
            ap.battery()
        self.assertEqual(str(cm.exception), 'battery_status_unreadable')
        self.assertEqual(cm.exception.detail['stdout'].strip(), 'not json')
        self.fake('termux-battery-status', 'echo \'{"percentage": 80}\'')
        with self.assertRaises(ap.pb.Refused) as cm:
            ap.battery()
        self.assertIn('plugged', cm.exception.detail['text'])

    def test_refused_pass_counts_in_the_status_streak_with_the_raw_reason(self):
        (self.bin/'termux-battery-status').unlink()
        env = dict(os.environ, PATH=str(self.bin) + os.pathsep + '/usr/bin' + os.pathsep + '/bin')
        for _ in range(2):
            p = subprocess.run([sys.executable, TOOL, 'run', '--folder', str(self.media), '--state-dir', str(self.state)],
                               capture_output=True, text=True, env=env, cwd=self.root)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn('termux-battery-status not found', p.stdout)
        data = json.loads((self.state/'status'/'autopilot.json').read_text())
        self.assertEqual(data['attempts_refused_in_a_row'], 2)
        self.assertEqual(data['stop']['code'], 'battery_status_unavailable')
        self.assertIn('termux-battery-status not found', data['stop']['text'] + json.dumps(data['stop']['detail']))

    def test_not_charging_and_low_battery_do_no_work(self):
        photo = self.photo('a.jpg', 1)
        before = sha(photo)
        self.battery(90, 'UNPLUGGED')
        rec = self.run_pass(apply=True)
        self.assertEqual((rec['stop_reason'], rec['steps']), ('not_charging', []))
        self.battery(40, 'PLUGGED_USB')
        rec = self.run_pass(apply=True)
        self.assertEqual((rec['stop_reason'], rec['steps']), ('battery_low', []))
        self.assertEqual(rec['stop_detail']['minimum'], 50)
        self.battery(50, 'PLUGGED_AC')  # exactly the minimum is allowed
        self.assertEqual(self.run_pass()['stop_reason'], 'complete')
        self.assertEqual(sha(photo), before)


class FakeSteps(Base):
    """The two real tools are swapped for scripts that sleep, to test stop policy deterministically."""

    def setUp(self):
        super().setUp()
        sleeper = self.root/'sleeper.py'
        sleeper.write_text(textwrap.dedent('''
            import json, sys, time
            from pathlib import Path
            out = Path(sys.argv[sys.argv.index('--out') + 1])
            out.with_suffix('.started').write_text('1')
            try:
                time.sleep(120)
            except KeyboardInterrupt:
                out.write_text(json.dumps(dict(stop_reason='interrupted', would_replace=2, would_reclaim_bytes=10)))
                sys.exit(130)
        '''))
        for name in ('ARCHIVE_SHRINK', 'VIDEO_SHRINK'):
            patcher = mock.patch.object(ap, name, sleeper)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.photo('a.jpg', 1)

    def test_stops_when_charging_stops_and_keeps_the_partial_counts(self):
        started = self.root/'state'/'autopilot'/'photos.started'

        def unplug():
            for _ in range(100):
                if started.exists():
                    break
                time.sleep(0.05)
            self.battery(80, 'UNPLUGGED')
        import threading
        t = threading.Thread(target=unplug)
        t.start()
        t0 = time.monotonic()
        rec = self.run_pass(budget_minutes=30)
        t.join()
        self.assertLess(time.monotonic() - t0, 20)
        self.assertEqual(rec['stop_reason'], 'not_charging')
        self.assertEqual([s['step'] for s in rec['steps']], ['photos'])  # videos never started
        self.assertEqual(rec['steps'][0]['returncode'], 130)
        self.assertEqual(rec['changed'], 2)

    def test_time_budget_stops_the_child_and_skips_later_steps(self):
        t0 = time.monotonic()
        rec = self.run_pass(budget_minutes=0.02)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertEqual(rec['stop_reason'], 'time_budget')
        # Photos use only their share of the budget, so videos always get a turn.
        self.assertEqual([s['step'] for s in rec['steps']], ['photos', 'videos'])
        self.assertEqual(rec['steps'][0]['stop'][0], 'step_budget')
        self.assertEqual(rec['steps'][1]['stop'][0], 'time_budget')

    def test_a_tool_that_leaves_no_report_still_gives_counts_from_its_job_status(self):
        silent = self.root/'silent.py'
        silent.write_text(textwrap.dedent(f'''
            import sys, time
            sys.path.insert(0, {str(Path(ap.__file__).parent)!r})
            import job_status as js
            st = js.JobStatus({str(self.state)!r}, 'archive_shrink_resave', 'resave', 'dry_run', throttle=0)
            st.started()
            st.progress(would_replace=7, would_reclaim_bytes=12345, already_done=1)
            time.sleep(120)
        '''))
        with mock.patch.object(ap, 'ARCHIVE_SHRINK', silent):
            rec = self.run_pass(budget_minutes=0.1, grace=0.5, steps=('photos',))
        step = rec['steps'][0]
        self.assertEqual((step['counts']['changed'], step['counts']['bytes']), (7, 12345))
        self.assertIn('job status', step['counts_from'])
        self.assertIn('returncode', step['report_missing'])
        self.assertEqual(rec['changed'], 7)

    def test_a_child_that_ignores_sigint_is_killed_after_the_grace_period(self):
        stubborn = self.root/'stubborn.py'
        stubborn.write_text('import signal, time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\ntime.sleep(120)\n')
        with mock.patch.object(ap, 'ARCHIVE_SHRINK', stubborn):
            rec = self.run_pass(budget_minutes=0.02, grace=0.5)
        self.assertEqual(rec['stop_reason'], 'time_budget')
        self.assertLess(rec['steps'][0]['returncode'], 0)  # killed by signal

    def test_failed_step_keeps_the_raw_output(self):
        broken = self.root/'broken.py'
        broken.write_text('import sys\nprint("boom: exact tool error")\nsys.exit(2)\n')
        with mock.patch.object(ap, 'ARCHIVE_SHRINK', broken):
            rec = self.run_pass()
        self.assertEqual(rec['stop_reason'], 'step_failed')
        self.assertIn('boom: exact tool error', rec['stop_detail']['output_tail'])
        self.assertEqual(rec['stop_detail']['returncode'], 2)


class RealTools(Base):
    def test_dry_run_changes_nothing_and_reports_savings(self):
        files = [self.photo(f'p{i}.jpg', i) for i in range(1, 4)]
        before = [sha(f) for f in files]
        p = self.cli('run', '--folder', str(self.media))
        self.assertEqual([sha(f) for f in files], before)
        self.assertIn('Dry run: would replace 3 file(s)', p.stdout)
        self.assertNotIn('p1.jpg', p.stdout)
        last = json.loads((self.state/'autopilot'/'last_run.json').read_text())
        self.assertEqual((last['mode'], last['stop_reason'], last['changed']), ('dry_run', 'complete', 3))
        self.assertGreater(last['bytes'], 0)
        self.assertEqual(sorted(s['step'] for s in last['steps']), ['photos', 'videos'] if HAVE_VIDEO else ['photos'])
        status = json.loads((self.state/'status'/'autopilot.json').read_text())
        self.assertEqual((status['state'], status['mode']), ('complete', 'dry_run'))
        self.assertNotIn(str(self.media), json.dumps(status))

    @unittest.skipUnless(HAVE_VIDEO, 'ffmpeg/ffprobe needed for the video step')
    def test_apply_second_run_touches_only_new_files(self):
        old = [self.photo(f'p{i}.jpg', i) for i in range(1, 3)]
        first = self.run_pass(apply=True)
        self.assertEqual((first['stop_reason'], first['changed']), ('complete', 2))
        shrunk = [sha(f) for f in old]
        second = self.run_pass(apply=True)
        self.assertEqual(second['changed'], 0)
        self.assertEqual(second['steps'][0]['counts']['already_done'], 2)
        new = self.photo('new.jpg', 9)
        new_before = sha(new)
        third = self.run_pass(apply=True)
        self.assertEqual(third['changed'], 1)
        self.assertNotEqual(sha(new), new_before)
        self.assertEqual([sha(f) for f in old], shrunk)

    def test_killed_step_recovers_through_the_existing_journal(self):
        photo = self.photo('hi.jpg', 1)
        original = photo.read_bytes()
        killed = subprocess.run([sys.executable, str(ap.ARCHIVE_SHRINK), 'resave', str(self.media), '--apply',
                                 '--state-dir', str(self.state), '--out', str(self.root/'r.json'),
                                 '--interrupt', 'after_rename'], capture_output=True, text=True, cwd=self.root)
        self.assertEqual(killed.returncode, 74, killed.stdout + killed.stderr)
        rec = self.run_pass(apply=True, steps=('photos',))
        self.assertEqual(rec['stop_reason'], 'complete')
        report = json.loads((self.state/'autopilot'/'photos.json').read_text())
        self.assertEqual(report['recovered']['finished'], 1)
        self.assertLess(len(photo.read_bytes()), len(original))
        self.assertEqual(list(self.root.rglob('.amber-candidate-*')), [])

    def test_missing_named_folder_is_refused_and_default_folders_may_be_partial(self):
        with self.assertRaises(ap.pb.Refused) as cm:
            ap.resolve_folders([str(self.root/'nope')])
        self.assertEqual(str(cm.exception), 'invalid_folder')
        with mock.patch.dict(os.environ, AMBER_SHARED_STORAGE=str(self.root/'shared')):
            existing, missing = ap.resolve_folders(None)
        self.assertEqual([p.name for p in existing], ['DCIM'])
        self.assertEqual(len(missing), 4)
        with mock.patch.dict(os.environ, AMBER_SHARED_STORAGE=str(self.root/'empty')):
            with self.assertRaises(ap.pb.Refused) as cm:
                ap.resolve_folders(None)
        self.assertEqual(str(cm.exception), 'no_folders')

    def test_second_autopilot_refuses_while_one_runs(self):
        fd = ap.lock(self.state)
        self.addCleanup(os.close, fd)
        p = self.cli('run', '--folder', str(self.media), code=2)
        self.assertIn('another_amber_run_active', p.stdout)


class Scheduler(Base):
    def calls(self):
        return self.sched_log.read_text().splitlines() if self.sched_log.exists() else []

    def test_install_dry_run_registers_one_charging_periodic_job_without_apply(self):
        p = self.cli('install')
        self.assertEqual(self.calls(), [f'--script {self.state}/autopilot/autopilot-job.sh --job-id 7101 '
                                        '--period-ms 21600000 --charging true --persisted true '
                                        '--battery-not-low true --network any'])
        script = (self.state/'autopilot'/'autopilot-job.sh').read_text()
        self.assertIn(' run ', script)
        self.assertNotIn('--apply', script)
        self.assertTrue(os.access(self.state/'autopilot'/'autopilot-job.sh', os.X_OK))
        self.assertEqual(json.loads((self.state/'autopilot'/'install.json').read_text())['mode'], 'dry_run')
        self.assertIn('install --apply', p.stderr)

    def test_install_apply_is_the_only_way_to_a_real_job_and_plain_install_switches_it_off(self):
        self.cli('install', '--apply', '--folder', str(self.media), '--period-hours', '4')
        script = (self.state/'autopilot'/'autopilot-job.sh').read_text()
        self.assertIn('--apply', script)
        self.assertIn(f'--folder {self.media}', script)
        self.assertIn('--period-ms 14400000', self.calls()[0])
        self.cli('install')
        self.assertNotIn('--apply', (self.state/'autopilot'/'autopilot-job.sh').read_text())

    def test_uninstall_cancels_the_job_and_removes_the_script(self):
        self.cli('install')
        self.cli('uninstall')
        self.assertEqual(self.calls()[-1], '--cancel --job-id 7101')
        self.assertFalse((self.state/'autopilot'/'autopilot-job.sh').exists())
        self.assertFalse((self.state/'autopilot'/'install.json').exists())

    def test_scheduler_failure_is_reported_with_the_raw_output(self):
        self.fake('termux-job-scheduler', 'echo "Termux:API not installed" >&2; exit 1')
        p = self.cli('install', code=3)
        out = json.loads(p.stdout)
        self.assertFalse(out['installed'])
        self.assertIn('Termux:API not installed', out['scheduler']['stderr'])

    def test_missing_scheduler_refuses_with_raw_reason(self):
        (self.bin/'termux-job-scheduler').unlink()
        env = dict(os.environ, PATH=str(self.bin) + os.pathsep + '/usr/bin' + os.pathsep + '/bin')
        p = subprocess.run([sys.executable, TOOL, 'install', '--state-dir', str(self.state)], capture_output=True,
                           text=True, env=env, cwd=self.root)
        self.assertEqual(p.returncode, 2)
        self.assertIn('termux-job-scheduler not found', p.stdout)

    def test_status_shows_last_run_bytes_stop_and_next_run(self):
        self.photo('a.jpg', 1)
        self.cli('install')
        self.cli('run', '--folder', str(self.media))
        out = json.loads(self.cli('status').stdout)
        self.assertEqual(out['last_run']['stop_reason'], 'complete')
        self.assertEqual(out['last_run']['changed'], 1)
        self.assertGreater(out['last_run']['bytes_freed'], 0)
        self.assertEqual(out['installed']['mode'], 'dry_run')
        self.assertTrue(out['next_run_at_earliest'].endswith('Z'))
        self.assertEqual(out['job_status']['job'], 'autopilot')
        self.assertEqual(out['scheduler_pending']['command'], ['termux-job-scheduler', '--pending'])

    def test_status_before_any_run_is_empty_not_an_error(self):
        out = json.loads(self.cli('status').stdout)
        self.assertIsNone(out['last_run'])
        self.assertIsNone(out['installed'])


if __name__ == '__main__':
    unittest.main()
