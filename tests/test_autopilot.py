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

    def test_a_job_status_left_by_an_earlier_run_is_not_counted_as_this_steps_progress(self):
        old = js.JobStatus(str(self.state), 'archive_shrink_resave', 'resave', 'dry_run', throttle=0,
                           clock=lambda: time.time() - 3600)
        old.started()
        old.progress(would_replace=5, would_reclaim_bytes=999, already_done=0)
        mute = self.root/'mute.py'
        mute.write_text('import time\ntime.sleep(120)\n')
        with mock.patch.object(ap, 'ARCHIVE_SHRINK', mute):
            rec = self.run_pass(budget_minutes=0.05, grace=0.5, steps=('photos',))
        step = rec['steps'][0]
        self.assertEqual(step['counts'], {})
        self.assertIn('earlier run', step['counts_from'])
        self.assertTrue(step['report_missing']['job_status_started_at'].endswith('Z'))
        self.assertEqual((rec['changed'], rec['estimated_bytes']), (0, 0))

    def test_a_stage_that_stops_early_names_its_reason_in_the_pass(self):
        lowspace = self.root/'lowspace.py'
        lowspace.write_text(textwrap.dedent('''
            import json, sys
            from pathlib import Path
            out = Path(sys.argv[sys.argv.index('--out') + 1])
            out.write_text(json.dumps(dict(stop_reason='low_space', low_space=dict(free_bytes=1, needed_bytes=9),
                                           would_replace=0, would_reclaim_bytes=0)))
        '''))
        with mock.patch.object(ap, 'ARCHIVE_SHRINK', lowspace):
            rec = self.run_pass(steps=('photos',))
        self.assertEqual(rec['stage_stops'], {'photos': 'low_space'})
        self.assertIn('photos=low_space', ap.summary_line(rec, apply=False))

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

    def test_two_previews_of_the_same_input_report_zero_new_bytes_and_nothing_freed(self):
        files = [self.photo(f'p{i}.jpg', i) for i in range(1, 4)]
        first = self.run_pass(steps=('photos',))
        second = self.run_pass(steps=('photos',))
        self.assertGreater(first['estimated_new_bytes'], 0)
        self.assertEqual(first['estimated_carried_bytes'], 0)
        self.assertEqual(second['estimated_new_bytes'], 0)
        self.assertEqual(second['estimated_carried_bytes'], first['estimated_bytes'])
        self.assertEqual(second['estimated_bytes'], first['estimated_bytes'])
        self.assertEqual((first['freed_bytes'], second['freed_bytes']), (0, 0))
        self.assertIsInstance(second['disk_delta_bytes'], int)
        line = ap.summary_line(second, apply=False)
        self.assertIn('0.000 GB newly measured', line)
        self.assertIn('0 GB freed', line)
        self.assertTrue(all(f.exists() for f in files))

    def test_photo_estimate_and_freed_bytes_match_independently_measured_sizes(self):
        files = [self.photo(f'p{i}.jpg', i) for i in range(1, 4)]
        sizes = {f: f.stat().st_size for f in files}
        preview = self.run_pass(steps=('photos',))
        applied = self.run_pass(apply=True, steps=('photos',))
        measured = sum(sizes[f] - f.stat().st_size for f in files)
        self.assertGreater(measured, 0)
        self.assertEqual(applied['freed_bytes'], measured)
        self.assertEqual(preview['estimated_bytes'], measured)
        self.assertEqual(applied['estimated_bytes'], 0)

    @unittest.skipUnless(HAVE_VIDEO, 'ffmpeg/ffprobe needed for the video step')
    def test_video_estimate_splits_new_and_carried_and_freed_matches_measured_size(self):
        import video_shrink as shrink
        from tools import video_batch_canary as fixtures
        clip = self.media/'clip.mp4'
        fixtures.generate(clip)
        size = clip.stat().st_size

        def go(apply=False):
            return shrink.run([self.media], apply=apply, state_dir=self.state, min_bytes=0, min_saving=0,
                              min_free=0, timeout=600)
        first, second = go(), go()
        self.assertGreater(first['would_reclaim_new_bytes'], 0)
        self.assertEqual(first['would_reclaim_carried_bytes'], 0)
        self.assertEqual((second['would_reclaim_new_bytes'], second['would_reclaim_carried_bytes']),
                         (0, first['would_reclaim_bytes']))
        counts = ap.counts_of(second, apply=False)
        self.assertEqual((counts['estimated_new_bytes'], counts['freed_bytes']), (0, 0))
        applied = go(apply=True)
        self.assertEqual(applied['reclaimed_bytes'], size - clip.stat().st_size)
        self.assertEqual(ap.counts_of(applied, apply=True)['freed_bytes'], size - clip.stat().st_size)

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
        # #89: a refused registration is not saved as an installed job.
        self.assertFalse((self.state/'autopilot'/'install.json').exists())
        failed = json.loads((self.state/'autopilot'/'install-failed.json').read_text())
        self.assertIn('Termux:API not installed', failed['scheduler']['stderr'])
        status = json.loads(self.cli('status').stdout)
        self.assertIsNone(status['installed'])
        self.assertEqual(status['install_failed']['scheduler']['returncode'], 1)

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
        # #89: a dry run frees nothing; its figure is an estimate in its own field.
        self.assertEqual(out['last_run']['bytes_freed'], 0)
        self.assertGreater(out['last_run']['bytes_estimated'], 0)
        self.assertEqual(out['installed']['mode'], 'dry_run')
        self.assertTrue(out['next_run_at_earliest'].endswith('Z'))
        self.assertEqual(out['job_status']['job'], 'autopilot')
        self.assertEqual(out['scheduler_pending']['command'], ['termux-job-scheduler', '--pending'])

    def test_status_before_any_run_is_empty_not_an_error(self):
        out = json.loads(self.cli('status').stdout)
        self.assertIsNone(out['last_run'])
        self.assertIsNone(out['installed'])


class Notification(Base):
    """amber#78: one quiet notification when a pass freed space or needs the owner, silence otherwise."""

    def setUp(self):
        super().setUp()
        self.log = self.root/'notifications.log'
        helper = self.root/'libexec'/'termux-api'
        helper.parent.mkdir()
        helper.write_text(f'#!/bin/sh\necho "channel $@" >> {self.log}\n')
        helper.chmod(0o755)
        self.helper = helper
        self.fake('termux-notification', f'echo "post $@" >> {self.log}')
        self.fake('termux-notification-remove', f'echo "remove $@" >> {self.log}')

    def log_lines(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def posts(self):
        return [line for line in self.log_lines() if line.startswith('post')]

    def last(self):
        return json.loads((self.state/'autopilot'/'notification.json').read_text())

    def broken_battery(self):
        self.fake('termux-battery-status', 'echo "No Termux:API app" >&2; exit 3')

    def record(self, **kw):
        steps = [dict(step='photos', counts=dict(changed=212)), dict(step='videos', counts=dict(changed=1))]
        return dict(dict(mode='apply', freed_bytes=1_310_000_000, steps=steps), **kw)

    def test_a_pass_that_mostly_fails_needs_the_owner_and_says_why(self):
        tool = self.root/'failing.py'
        report = dict(replaced=2, reclaimed_bytes=1_562_700, checked=671, checked_failed=669, stop_reason='complete',
                      failures=[dict(path=f'/p/{i}.jpg', error=f"PreviewError: mode of '/p/{i}.jpg'") for i in range(669)])
        tool.write_text('import sys\nfrom pathlib import Path\n'
                        f'Path(sys.argv[sys.argv.index("--out")+1]).write_text({json.dumps(report)!r})\n')
        with mock.patch.object(ap, 'ARCHIVE_SHRINK', tool):
            record = ap.run(apply=True, folders=[str(self.media)], state_dir=self.state, steps=('photos',))
        text, code = ap.mostly_failing(record['steps'])
        self.assertEqual(text, '669 of 671 photos failed: PreviewError: mode of <path>')
        self.assertTrue(code.startswith('mostly_failing:photos'))
        for checked, failed in ((671, 99), (10, 10), (0, 0)):
            self.assertEqual(ap.mostly_failing([dict(step='photos', counts=dict(checked=checked, checked_failed=failed))]),
                             (None, None))

    def test_text_names_gb_photos_and_videos_and_never_calls_an_estimate_freed(self):
        self.assertEqual(ap.freed_text(self.record()), 'Freed 1.3 GB while charging: 212 photos, 1 video.')
        self.assertEqual(ap.freed_text(self.record(freed_bytes=4_200_000)),
                         'Freed 4.2 MB while charging: 212 photos, 1 video.')
        self.assertIsNone(ap.freed_text(self.record(mode='dry_run')))
        self.assertIsNone(ap.freed_text(self.record(freed_bytes=0)))

    def test_a_pass_that_freed_space_posts_once_and_an_idle_pass_stays_silent(self):
        photo = self.photo('a.jpg', 1)
        size = photo.stat().st_size
        self.cli('run', '--apply', '--folder', str(self.media))
        self.assertLess(photo.stat().st_size, size)
        self.assertEqual(len(self.posts()), 1)
        self.assertIn(f'Freed {ap.human_size(size - photo.stat().st_size)} while charging: 1 photo. Nothing needs you.',
                      self.posts()[0])
        self.assertIn('--id amber-autopilot --channel amber-quiet', self.posts()[0])
        # Its own low channel; a priority on the post itself would lower Termux's shared channel.
        self.assertIn('--es id amber-quiet --es name AMBER --es priority low', self.log_lines()[0])
        self.assertNotIn('--priority', self.posts()[0])
        self.assertNotIn(str(self.media), self.posts()[0])
        self.cli('run', '--apply', '--folder', str(self.media))
        self.battery(90, 'UNPLUGGED')
        self.cli('run', '--apply', '--folder', str(self.media))
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.last()['silent'], 'nothing freed and nothing is wrong')

    def test_a_dry_run_that_only_estimates_stays_silent(self):
        self.photo('a.jpg', 1)
        self.cli('run', '--folder', str(self.media))
        self.assertEqual(self.log_lines(), [])

    def test_a_refusal_is_told_once_with_its_exact_reason_and_taken_away_when_it_is_over(self):
        self.broken_battery()
        for _ in range(3):
            self.cli('run', '--folder', str(self.media), code=2)
        self.assertEqual(len(self.posts()), 1)
        self.assertIn('Needs you: battery_status_unavailable', self.posts()[0])
        self.assertIn('already told', self.last()['silent'])
        self.battery(100, 'PLUGGED_AC')
        self.fake('termux-battery-status', f'cat {self.battery_file}')
        self.battery(100, 'UNPLUGGED')
        self.cli('run', '--folder', str(self.media))  # no step ran: this proves nothing
        self.assertEqual(self.last()['need_told'], 'battery_status_unavailable')
        self.battery(100, 'PLUGGED_AC')
        self.cli('run', '--folder', str(self.media))
        self.assertEqual(self.log_lines()[-1], 'remove amber-autopilot')
        self.broken_battery()  # it comes back: told again
        self.cli('run', '--folder', str(self.media), code=2)
        self.assertEqual(len(self.posts()), 2)

    def test_a_failed_step_gives_the_tools_own_reason(self):
        self.assertEqual(ap.failed_step_text(dict(step='videos', returncode=2, output_tail='{\n "reason": "ffmpeg_missing",\n}')),
                         'the videos step failed (exit 2): ffmpeg_missing')
        self.assertEqual(ap.failed_step_text(dict(step='photos', returncode=3, output_tail='Trace\nKeyError: x\n')),
                         'the photos step failed (exit 3): KeyError: x')
        self.assertEqual(ap.failed_step_text(dict(step='photos', returncode=-9, output_tail='')),
                         'the photos step failed (exit -9): no output')

    def test_another_active_run_needs_nobody(self):
        fd = ap.lock(self.state)
        self.addCleanup(os.close, fd)
        self.cli('run', '--folder', str(self.media), code=2)
        self.assertEqual(self.log_lines(), [])

    def test_no_notify_and_the_mute_switch_turn_it_off(self):
        self.broken_battery()
        self.cli('run', '--no-notify', '--folder', str(self.media), code=2)
        self.cli('notify-off')
        self.cli('run', '--folder', str(self.media), code=2)
        self.assertEqual(self.posts(), [])
        self.assertIn('switched off at', self.last()['silent'])
        self.cli('notify-on')
        self.cli('run', '--folder', str(self.media), code=2)
        self.assertEqual(len(self.posts()), 1)
        self.assertIn('notify-off --state-dir', self.posts()[0])  # the Mute button
        self.cli('install', '--no-notify')
        self.assertIn('--no-notify', (self.state/'autopilot'/'autopilot-job.sh').read_text())

    def test_missing_command_or_channel_is_recorded_raw_and_the_pass_goes_on(self):
        self.helper.write_text('#!/bin/sh\necho "app too old" >&2\nexit 7\n')
        self.photo('a.jpg', 1)
        self.cli('run', '--apply', '--folder', str(self.media))
        self.assertEqual(self.posts(), [])  # never on a channel that could make a sound
        self.assertEqual((self.last()['result']['channel']['returncode'], self.last()['result']['channel']['stderr']),
                         (7, 'app too old\n'))
        (self.bin/'termux-notification').unlink()
        self.photo('b.jpg', 2)
        self.cli('run', '--apply', '--folder', str(self.media))
        self.assertIn('termux-notification not found', self.last()['result']['error'])
        status = json.loads(self.cli('status').stdout)
        self.assertFalse(status['notification']['last']['result']['posted'])
        self.assertEqual(status['last_run']['stop_reason'], 'complete')


if __name__ == '__main__':
    unittest.main()
