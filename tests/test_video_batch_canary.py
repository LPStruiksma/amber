"""Video R2 replacement canary on clips the tool generates itself (amber#55).

Interruptions are real: the CLI runs as a child process that exits at the named point,
then a fresh process recovers.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import video_batch_canary as vbc
from tools import video_preview as vp

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / 'tools' / 'video_batch_canary.py'


def has_x265():
    if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
        return False
    out = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True).stdout
    return 'libx265' in out and 'libx264' in out


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def snapshot(root):
    return {p.name: sha(p) for p in sorted(Path(root).iterdir()) if p.name.endswith('.mp4') and not p.name.startswith('.')}


@unittest.skipUnless(has_x265(), 'ffmpeg with libx264 and libx265 required')
class VideoBatchCanaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.scratch = Path(tmp.name)
        self.ws = vbc.init(self.scratch, min_free_bytes=0)

    def cli(self, *args):
        r = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True,
                           timeout=600)
        return r.returncode, r.stdout, r.stderr

    def journal(self):
        return json.loads((self.ws / 'journal.json').read_text())

    def test_interrupt_before_and_after_rename_then_exactly_once(self):
        before = snapshot(self.ws)
        sizes = {n: (self.ws / n).stat().st_size for n in vbc.CLIPS}
        mtimes = {n: (self.ws / n).stat().st_mtime_ns for n in vbc.CLIPS}

        code, _, _ = self.cli('run', str(self.ws), '--interrupt', 'before_rename')
        self.assertEqual(code, 73)
        self.assertEqual(snapshot(self.ws), before, 'killed before rename: no source changed')
        self.assertEqual(self.journal()['clips']['ordinary.mp4']['state'], 'prepared')
        self.assertTrue(vbc.candidate_path(self.ws, 'ordinary.mp4').exists())

        code, _, _ = self.cli('run', str(self.ws), '--interrupt', 'after_rename')
        self.assertEqual(code, 74)
        j = self.journal()
        self.assertEqual(j['clips']['ordinary.mp4']['state'], 'prepared')
        self.assertEqual(j['reclaimed_bytes'], 0, 'nothing counted until committed')
        self.assertFalse(vbc.candidate_path(self.ws, 'ordinary.mp4').exists())

        code, out, err = self.cli('run', str(self.ws))
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report['recovered'], [dict(clip='ordinary.mp4', action='committed_after_rename')])
        clips = report['clips']
        self.assertEqual(clips['ordinary.mp4']['state'], 'committed')
        self.assertEqual(clips['portrait.mp4']['state'], 'committed')
        self.assertEqual(clips['portrait.mp4']['rotation'], 90)
        self.assertEqual(clips['already_hevc.mp4'], dict(state='rejected', reason='not-h264:hevc',
                                                         input_bytes=sizes['already_hevc.mp4']))
        self.assertEqual(clips['protected_10bit.mp4']['reason'], 'unusual-pixel-format:yuv420p10le')
        # Actual on-disk shrink, measured from the files, equals what the journal counted.
        actual = sum(sizes[n] - (self.ws / n).stat().st_size for n in vbc.CLIPS)
        self.assertGreater(actual, 0)
        self.assertEqual(report['reclaimed_bytes'], actual)
        self.assertEqual(report['reclaimed_this_run'], actual)
        for n in ('ordinary.mp4', 'portrait.mp4'):
            self.assertGreaterEqual(sizes[n] - (self.ws / n).stat().st_size, 0.25 * sizes[n])
            self.assertEqual((self.ws / n).stat().st_mtime_ns, mtimes[n])
            self.assertEqual(vp.ffprobe(self.ws / n)['streams'][0]['codec_name'], 'hevc')
        for n in ('already_hevc.mp4', 'protected_10bit.mp4'):
            self.assertEqual(sha(self.ws / n), before[n], 'rejected clips untouched')
        portrait = [s for s in vp.ffprobe(self.ws / 'portrait.mp4')['streams']
                    if s['codec_type'] == 'video'][0]
        self.assertEqual(vp.rotation(portrait), 90)
        self.assertEqual((portrait['width'], portrait['height']), (320, 240))

        code, out, _ = self.cli('run', str(self.ws))
        again = json.loads(out)
        self.assertEqual((again['reclaimed_this_run'], again['encoded_this_run']), (0, 0))
        self.assertEqual(again['reclaimed_bytes'], actual)
        code, out, _ = self.cli('recover', str(self.ws))
        self.assertEqual((code, json.loads(out)['reclaimed_this_run']), (0, 0))

    def test_kill_during_encode_resets_and_completes(self):
        before = snapshot(self.ws)
        code, _, _ = self.cli('run', str(self.ws), '--interrupt', 'during_encode')
        self.assertEqual(code, 75)
        self.assertEqual(self.journal()['clips']['ordinary.mp4']['state'], 'preparing')
        self.assertEqual(snapshot(self.ws), before)
        report = vbc.run(self.ws, min_free_bytes=0)
        self.assertEqual(report['recovered'][0], dict(clip='ordinary.mp4', action='reset_interrupted_encode'))
        self.assertEqual(report['committed_count'], 2)

    def test_source_changed_while_interrupted_is_left_alone(self):
        code, _, _ = self.cli('run', str(self.ws), '--interrupt', 'before_rename')
        self.assertEqual(code, 73)
        with (self.ws / 'ordinary.mp4').open('ab') as f:
            f.write(b'synthetic concurrent edit')
        edited = sha(self.ws / 'ordinary.mp4')
        report = vbc.run(self.ws, min_free_bytes=0)
        self.assertEqual(report['clips']['ordinary.mp4']['state'], 'abandoned')
        self.assertEqual(report['clips']['ordinary.mp4']['reason'], 'source_changed_while_interrupted')
        self.assertEqual(sha(self.ws / 'ordinary.mp4'), edited)
        self.assertFalse(vbc.candidate_path(self.ws, 'ordinary.mp4').exists())
        self.assertEqual(report['reclaimed_bytes'], report['clips']['portrait.mp4']['saved_bytes'])

    def test_source_change_during_encode_is_rejected(self):
        real = vp.run

        def touching(cmd, timeout):
            result = real(cmd, timeout)
            if 'libx265' in cmd and str(self.ws / 'ordinary.mp4') in cmd:
                os.utime(self.ws / 'ordinary.mp4')
            return result
        with patch.object(vp, 'run', touching):
            report = vbc.run(self.ws, min_free_bytes=0)
        row = report['clips']['ordinary.mp4']
        self.assertEqual((row['state'], row['reason']), ('rejected', 'source-changed'))
        self.assertFalse(vbc.candidate_path(self.ws, 'ordinary.mp4').exists())
        self.assertNotIn('saved_bytes', row)

    def test_existing_folders_and_unknown_files_are_refused(self):
        media = self.scratch / 'DCIM'
        media.mkdir()
        shutil.copy(self.ws / 'ordinary.mp4', media / 'ordinary.mp4')
        before = snapshot(media)
        code, out, _ = self.cli('run', str(media))
        self.assertEqual((code, json.loads(out)['reason']), (2, 'not_a_canary_workspace'))
        self.assertEqual(snapshot(media), before)
        # A look-alike name without the bound journal is refused too.
        fake = self.scratch / (vbc.PREFIX + 'fake')
        shutil.copytree(self.ws, fake)
        with self.assertRaises(vbc.Refused) as caught:
            vbc.run(fake)
        self.assertEqual(str(caught.exception), 'not_a_canary_workspace')

        # Includes sample.mp4, the name the preview's own cleanup uses (Codex finding on #57).
        strangers = {}
        for name in ('sample.mp4', 'stranger.mp4'):
            shutil.copy(self.ws / 'ordinary.mp4', self.ws / name)
            strangers[name] = sha(self.ws / name)
        report = vbc.run(self.ws, min_free_bytes=0)
        self.assertEqual(report['unknown_lineage'], ['sample.mp4', 'stranger.mp4'])
        self.assertEqual(report['committed_count'], 2)
        self.assertEqual({n: sha(self.ws / n) for n in strangers}, strangers)

    def test_low_space_stops_before_any_change(self):
        before = snapshot(self.ws)
        report = vbc.run(self.ws, min_free_bytes=1 << 62)
        self.assertEqual(report['stop_reason'], 'low_space')
        self.assertEqual(report['low_space']['at'], 'ordinary.mp4')
        self.assertGreater(report['low_space']['needed_bytes'], report['low_space']['free_bytes'])
        self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(report['reclaimed_bytes'], 0)

    def test_ambiguous_state_stops_with_raw_detail(self):
        code, _, _ = self.cli('run', str(self.ws), '--interrupt', 'before_rename')
        self.assertEqual(code, 73)
        vbc.candidate_path(self.ws, 'ordinary.mp4').write_bytes(b'not our candidate')
        code, out, _ = self.cli('run', str(self.ws))
        refusal = json.loads(out)
        self.assertEqual((code, refusal['reason'], refusal['clip']), (2, 'ambiguous_state', 'ordinary.mp4'))
        self.assertEqual(refusal['candidate']['sha256'], hashlib.sha256(b'not our candidate').hexdigest())
        self.assertEqual(refusal['source'], refusal['expected_old'])

    def test_preview_still_deletes_every_candidate(self):
        clip = self.ws / 'ordinary.mp4'
        info = clip.stat()
        details, why = vp.eligibility(clip, info.st_size, 0)
        work = Path(tempfile.mkdtemp(dir=self.scratch))
        out = vp.measure(clip, work, details, info, 300, 0.25, None)
        self.assertEqual(out['reason'], 'verified')
        self.assertEqual(list(work.iterdir()), [])
        kept = work / 'kept.mp4'
        out = vp.measure(clip, work, details, info, 300, 0.99, None, keep=kept)
        self.assertEqual(out['reason'], 'verified-below-threshold')
        self.assertFalse(kept.exists(), 'a kept candidate is deleted unless verified')


if __name__ == '__main__':
    unittest.main()
