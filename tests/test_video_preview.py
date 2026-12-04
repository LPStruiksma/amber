"""Video R2 preview on tiny synthetic clips generated here with ffmpeg."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from tools import video_preview as vp


def has_x265():
    if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
        return False
    out = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True).stdout
    return 'libx265' in out and 'libx264' in out


def make(path, *extra_in, vcodec=('-c:v', 'libx264', '-crf', '2', '-pix_fmt', 'yuv420p'),
         audio=True, seconds=6, size='320x240'):
    cmd = ['ffmpeg', '-v', 'error', '-y', *extra_in, '-f', 'lavfi', '-i',
           f'testsrc=s={size}:r=30:d={seconds}']
    if audio:
        cmd += ['-f', 'lavfi', '-i', f'sine=f=440:d={seconds}', '-c:a', 'aac', '-shortest']
    subprocess.run(cmd + list(vcodec) + [str(path)], check=True)


def tree(root):
    """Name, bytes and content hash of everything under root (detects any write)."""
    return {str(p.relative_to(root)): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in sorted(Path(root).rglob('*')) if p.is_file()}


@unittest.skipUnless(has_x265(), 'ffmpeg with libx264 and libx265 required')
class VideoPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name) / 'DCIM'
        cls.root.mkdir()
        r = cls.root
        make(r / 'a_good.mp4')
        make(r / 'b_silent.mp4', audio=False)
        make(r / 'c_tenbit.mp4', vcodec=('-c:v', 'libx264', '-crf', '2', '-pix_fmt', 'yuv420p10le'))
        make(r / 'd_hevc.mp4', vcodec=('-c:v', 'libx265', '-crf', '20', '-tag:v', 'hvc1', '-x265-params', 'log-level=error'))
        make(r / 'e_short.mp4', seconds=2)
        for name, opts in (('f_rotated.mp4', ['-display_rotation', '90']),
                           ('f_rot180.mp4', ['-display_rotation', '180']),
                           ('f_rotflip.mp4', ['-display_rotation', '-90', '-display_hflip'])):
            subprocess.run(['ffmpeg', '-v', 'error', '-y', *opts, '-i', str(r / 'a_good.mp4'),
                            '-c', 'copy', str(r / name)], check=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(r / 'a_good.mp4'), '-c', 'copy',
                        str(r / 'g_clip.mov')], check=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(r / 'a_good.mp4'), '-f', 'lavfi',
                        '-i', 'sine=f=220:d=6', '-map', '0', '-map', '1', '-c:v', 'copy',
                        '-c:a', 'aac', str(r / 'h_two_audio.mp4')], check=True)
        (r / 'cache').mkdir()
        shutil.copy(r / 'a_good.mp4', r / 'cache' / 'hidden.mp4')
        (r / 'notes.txt').write_text('not a video')

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def scan(self, **kw):
        kw.setdefault('min_mb', 0)
        kw.setdefault('max_videos', 10)
        kw.setdefault('min_free_bytes', 0)
        kw.setdefault('sample', False)
        return vp.scan(self.root, **kw)

    def test_verified_savings_and_folder_untouched(self):
        before = tree(self.root)
        report = self.scan()
        self.assertEqual(tree(self.root), before)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), sorted(
            ['a_good.mp4', 'b_silent.mp4', 'c_tenbit.mp4', 'd_hevc.mp4', 'e_short.mp4',
             'f_rot180.mp4', 'f_rotated.mp4', 'f_rotflip.mp4', 'g_clip.mov', 'h_two_audio.mp4', 'cache', 'notes.txt']))
        self.assertTrue(report['scratch_removed'])
        self.assertTrue(report['scratch_same_volume'])
        self.assertEqual(report['attempted'], 5)
        self.assertEqual(report['reasons']['verified'], 5)
        for row in report['videos']:
            self.assertEqual(row['reason'], 'verified')
            self.assertEqual(row['saved_bytes'], row['input_bytes'] - row['candidate_bytes'])
            self.assertGreater(row['saved_percent'], 25)
            self.assertNotIn('path', row)
        t = report['totals']
        self.assertEqual(t['baseline_count'], 5)
        self.assertEqual(t['verified_saved_bytes'], sum(r['saved_bytes'] for r in report['videos']))
        self.assertNotIn(str(self.root), json.dumps(report))
        self.assertEqual(report['actual_reclaimed_bytes'], 0)

    def test_refusals_keep_raw_reasons(self):
        reasons = self.scan()['reasons']
        self.assertEqual(reasons['unusual-pixel-format:yuv420p10le'], 1)
        self.assertEqual(reasons['not-h264:hevc'], 1)
        self.assertEqual(reasons['duration-outside-range:2.0'], 1)
        self.assertEqual(reasons['container-not-supported:.mov'], 1)
        self.assertEqual(reasons['complex-streams:audio:aac,audio:aac,video:h264'], 1)
        self.assertNotIn('hidden', json.dumps(reasons))

    def test_limits_and_paths_option(self):
        report = self.scan(max_videos=1, show_paths=True)
        self.assertEqual(report['stop_reason'], 'video_limit')
        self.assertEqual(report['attempted'], 1)
        self.assertEqual(report['videos'][0]['path'], str(self.root / 'a_good.mp4'))
        self.assertEqual(self.scan(max_bytes=1000)['stop_reason'], 'byte_limit')
        low = self.scan(min_free_bytes=1 << 62)
        self.assertTrue(low['stop_reason'].startswith('low_space:free='))
        self.assertEqual(low['attempted'], 0)

    def test_baseline_threshold_and_sample_shortcut(self):
        report = self.scan(min_saving=0.99)
        self.assertEqual(report['reasons']['verified-below-threshold'], 5)
        self.assertEqual(report['totals']['baseline_count'], 0)
        self.assertGreater(report['totals']['verified_saved_bytes'], 0)
        sampled = self.scan(sample=True, min_saving=0.99)
        self.assertTrue(all(r['reason'].startswith('sample-unlikely-to-save:') for r in sampled['videos']))

    def test_bad_candidate_is_rejected_with_reason(self):
        real = vp.command

        def scaled(src, dest, seconds=None, start=None, **kw):
            c = real(src, dest, seconds, start, **kw)
            return c[:c.index('-c:v')] + ['-vf', 'scale=160:120'] + c[c.index('-c:v'):]
        with patch.object(vp, 'command', scaled):
            report = self.scan(max_videos=1)
        self.assertEqual(report['videos'][0]['reason'], 'verify-failed:resolution-changed:320x240->160x120')
        self.assertEqual(report['totals']['baseline_count'], 0)

    def test_audio_must_be_bit_exact(self):
        real = vp.command

        def reencoded(src, dest, seconds=None, start=None, **kw):
            c = real(src, dest, seconds, start, **kw)
            i = c.index('-c:a')
            return c[:i] + ['-c:a', 'aac', '-b:a', '64k'] + c[i + 2:]
        with patch.object(vp, 'command', reencoded):
            report = self.scan(max_videos=1)
        self.assertTrue(report['videos'][0]['reason'].startswith('verify-failed:audio-not-bit-exact:'))

    def test_source_change_during_encode_is_not_counted(self):
        real = vp.run

        def touching(cmd, timeout):
            result = real(cmd, timeout)
            if 'libx265' in cmd and '-t' not in cmd:
                os.utime(cmd[cmd.index('-i') + 1])
            return result
        with patch.object(vp, 'run', touching):
            report = self.scan(max_videos=1)
        self.assertEqual(report['videos'][0]['reason'], 'source-changed')
        self.assertEqual(report['totals']['verified_saved_bytes'], 0)

    def test_failure_inside_measurement_keeps_row_reason(self):
        def broken(*args, **kw):
            raise vp.Refused('ffprobe-failed: synthetic probe error')
        err, out = io.StringIO(), io.StringIO()
        with patch.object(vp, 'verify', broken), patch('sys.stderr', err), patch('sys.stdout', out):
            code = vp.main([str(self.root), '--min-mb', '0', '--min-free-bytes', '0', '--no-sample'])
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertEqual([r['reason'] for r in report['videos']],
                         ['ffprobe-failed: synthetic probe error'] * 3)
        self.assertEqual(report['totals']['verified_saved_bytes'], 0)

    def test_run_keeps_exit_status_and_timeout_output(self):
        ok, err, _ = vp.run(['sh', '-c', 'echo partial >&2; exit 7'], 10)
        self.assertEqual((ok, err), (False, "exit 7; stderr: 'partial'"))
        ok, err, _ = vp.run(['sh', '-c', 'kill -9 $$'], 10)
        self.assertEqual((ok, err), (False, "exit -9; stderr: ''"))
        ok, err, _ = vp.run(['sh', '-c', 'echo early >&2; echo out; sleep 5'], 1)
        self.assertFalse(ok)
        self.assertEqual(err, "timeout after 1s; stderr: 'early'; stdout: 'out'")

    def test_scratch_cleanup_failure_is_reported(self):
        real = shutil.rmtree
        with patch.object(vp.shutil, 'rmtree', side_effect=PermissionError(13, 'Permission denied', 'x')):
            report = self.scan(max_videos=1)
        self.assertEqual(report['scratch_cleanup_error'], "PermissionError: [Errno 13] Permission denied: 'x'")
        left = report['scratch_left_behind']
        self.assertFalse(report['scratch_removed'])
        self.assertTrue(Path(left).name.startswith(vp.SCRATCH_PREFIX))
        self.assertEqual(report['videos'][0]['reason'], 'verified')
        real(left)
        clean = self.scan(max_videos=1)
        self.assertIsNone(clean['scratch_cleanup_error'])
        self.assertIsNone(clean['scratch_left_behind'])

    def test_unparseable_probe_values_keep_raw_text(self):
        def probe(rate, duration):
            v = dict(codec_type='video', codec_name='h264', pix_fmt='yuv420p', width=320, height=240,
                     avg_frame_rate=rate)
            return lambda path: dict(streams=[v], format=dict(duration=duration))
        mp4 = Path('x.mp4')
        self.assertEqual(vp.eligibility(mp4, 1, 0, probe('30/1', None))[1],
                         "duration-outside-range:0.0 (format.duration=None)")
        self.assertEqual(vp.eligibility(mp4, 1, 0, probe('abc', '6'))[1],
                         "unusual-framerate:0.000 (avg_frame_rate='abc')")

    def test_unreadable_folder_is_reported_not_skipped(self):
        locked = self.root / 'zz_locked'
        real = os.scandir

        def scandir(path='.'):
            if isinstance(path, (str, os.PathLike)) and Path(path) == locked:
                raise PermissionError(13, 'Permission denied', str(locked))
            return real(path)
        locked.mkdir()
        self.addCleanup(locked.rmdir)
        with patch('os.scandir', scandir):
            report = self.scan()
        self.assertEqual(report['stop_reason'], 'incomplete_unreadable_folders')
        msg = f"PermissionError: [Errno 13] Permission denied: '{locked}'"
        self.assertEqual(report['unreadable_folders'], [dict(error=msg, errno=13, folder=str(locked))])
        self.assertEqual(report['reasons']['folder-read-failure:' + msg], 1)
        self.assertEqual(report['reasons']['verified'], 5)
        self.assertEqual(self.scan()['unreadable_folders'], [])

    def test_portrait_videos_keep_their_display_matrix(self):
        report = self.scan()
        rows = {r['index']: r for r in report['videos']}
        self.assertEqual(sorted(r['rotation'] for r in rows.values()), [0, 0, 90, 180, 270])
        for row in rows.values():
            self.assertEqual(row['reason'], 'verified')
            self.assertEqual(row['resolution'], '320x240')
        # The pixels are never rotated: ffmpeg with -noautorotate copies the matrix as is.
        self.assertIn('-noautorotate', vp.command('a', 'b', keep_rotation=True))
        self.assertNotIn('-noautorotate', vp.command('a', 'b'))

    def test_portrait_without_noautorotate_is_refused(self):
        real = vp.command

        def autorotating(src, dest, seconds=None, start=None, keep_rotation=False):
            return real(src, dest, seconds, start)
        with patch.object(vp, 'command', autorotating):
            report = self.scan(show_paths=True)
        by_name = {Path(r['path']).name: r['reason'] for r in report['videos']}
        self.assertEqual(by_name['f_rotated.mp4'], 'verify-failed:resolution-changed:320x240->240x320')
        self.assertEqual(by_name['f_rot180.mp4'], 'verify-failed:rotation-changed:180->0')
        self.assertEqual(by_name['a_good.mp4'], 'verified')

    def test_changed_display_matrix_is_refused(self):
        src_v = dict(codec_type='video', codec_name='h264', width=320, height=240, pix_fmt='yuv420p',
                     duration='6.0', side_data_list=[dict(side_data_type='Display Matrix',
                                                          displaymatrix='A', rotation=90)])
        cand_v = dict(src_v, codec_name='hevc', side_data_list=[dict(side_data_type='Display Matrix',
                                                                     displaymatrix='B', rotation=90)])
        details = dict(audio=False, video=src_v, fps=30.0, duration=6.0)
        why = vp.verify(Path('src.mp4'), Path('cand.mp4'), details, 10,
                        probe=lambda p: dict(streams=[cand_v], format=dict(duration='6.0')))
        self.assertEqual(why, "display-matrix-changed:'A'->'B'")

    def test_other_side_data_still_refused(self):
        v = dict(codec_type='video', codec_name='h264', pix_fmt='yuv420p', width=320, height=240,
                 avg_frame_rate='30/1', side_data_list=[dict(side_data_type='Display Matrix'),
                                                        dict(side_data_type='Spherical Mapping')])
        probe = lambda p: dict(streams=[v], format=dict(duration='6'))
        self.assertEqual(vp.eligibility(Path('x.mp4'), 1, 0, probe)[1],
                         'video-side-data:Display Matrix,Spherical Mapping')

    def test_cli_prints_table_and_json(self):
        err, out = io.StringIO(), io.StringIO()
        with patch('sys.stderr', err), patch('sys.stdout', out):
            code = vp.main([str(self.root), '--min-mb', '0', '--min-free-bytes', '0', '--max-videos', '1'])
        self.assertEqual(code, 0)
        self.assertIn('Nothing was changed.', err.getvalue())
        self.assertEqual(json.loads(out.getvalue())['attempted'], 1)
        with patch('sys.stdout', out):
            self.assertEqual(vp.main([str(self.root / 'missing')]), 2)


@unittest.skipUnless(os.environ.get('AMBER_BASELINE_ZIP') and has_x265(), 'local baseline archive required')
class BaselineParityTests(unittest.TestCase):
    """The preview must keep the original optimizer's command and eligibility verdicts."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        with zipfile.ZipFile(os.environ['AMBER_BASELINE_ZIP']) as z:
            (self.dir / 'base.py').write_bytes(z.read('video_storage_optimizer_service.py'))
        spec = importlib.util.spec_from_file_location('amber_video_baseline', self.dir / 'base.py')
        self.base = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.base)

    def test_same_encode_command(self):
        for args in ((), (5, 1.5)):
            self.assertEqual(vp.command('in.mp4', 'out.mp4', *args), self.base.command('in.mp4', 'out.mp4', *args))

    def test_same_eligibility_verdicts(self):
        clips = {'good.mp4': {}, 'tenbit.mp4': dict(vcodec=('-c:v', 'libx264', '-pix_fmt', 'yuv420p10le')),
                 'hevc.mp4': dict(vcodec=('-c:v', 'libx265', '-x265-params', 'log-level=error')), 'short.mp4': dict(seconds=2),
                 'tiny.mp4': dict(size='160x120')}
        for name, kw in clips.items():
            make(self.dir / name, **kw)
            mine = vp.eligibility(self.dir / name, (self.dir / name).stat().st_size, 0)[1]
            theirs = self.base.info(self.dir / name, 0)[1]
            self.assertEqual(mine.split(':')[0], theirs, name)


if __name__ == '__main__':
    unittest.main()
