"""Archive shrink: quality-92 re-save and exact-duplicate removal, on generated photos only."""
import io
import json
import os
import signal
import struct
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from PIL import Image, JpegImagePlugin

from tools import archive_shrink as s
from tools import photo_batch_trailer as trailer
from tests.test_photo_batch_trailer import mp4, sef_block, sef_tail

TOOL = str(Path(s.__file__).absolute())


def jpeg(seed, quality=98, size=(320, 241), mode='RGB'):
    image = Image.new('RGB', size)
    w, h = size
    # Smooth gradients with mild texture, like a photo (a re-save scores well above MIN_PSNR).
    image.putdata([((x+seed*7) % 256, (y + (x*y) % 7) % 256, ((x+y)//2 + seed) % 256) for y in range(h) for x in range(w)])
    if mode != 'RGB':
        image = image.convert(mode)
    out = io.BytesIO()
    exif = Image.Exif()
    exif[271] = 'SyntheticCam'
    exif[274] = 6  # orientation must survive untouched
    image.save(out, format='JPEG', quality=quality, exif=exif.tobytes(), comment=b'synthetic comment')
    raw = out.getvalue()
    # Add an XMP segment right after SOI so every kind of metadata is covered.
    xmp = b'http://ns.adobe.com/xap/1.0/\0<x:xmpmeta xmlns:x="adobe:ns:meta/">synthetic</x:xmpmeta>'
    return raw[:2] + b'\xff\xe1' + (len(xmp)+2).to_bytes(2, 'big') + xmp + raw[2:]


def mpf_photo(seed):
    """Quality-98 primary with an MPF index pointing at a secondary JPEG after the end marker."""
    secondary = jpeg(seed+50, size=(64, 48))

    def build(sec_offset, primary_size):
        tiff = b'II*\0' + struct.pack('<I', 8)
        ifd = struct.pack('<H', 3) + struct.pack('<HHI4s', 0xb000, 7, 4, b'0100')
        ifd += struct.pack('<HHII', 0xb001, 4, 1, 2)
        ifd += struct.pack('<HHII', 0xb002, 7, 32, 8 + 2 + 3*12 + 4) + struct.pack('<I', 0)
        entries = struct.pack('<IIIHH', 0x030000, primary_size, 0, 0, 0)
        entries += struct.pack('<IIIHH', 0, len(secondary), sec_offset, 0, 0)
        app2 = b'MPF\0' + tiff + ifd + entries
        raw = jpeg(seed)
        i = raw.index(b'\xff\xdb')
        return raw[:i] + b'\xff\xe2' + struct.pack('>H', len(app2)+2) + app2 + raw[i:]
    probe = build(0, 0)
    base = probe.index(b'MPF\0') + 4
    raw = build(len(probe) - base, len(probe))
    return raw + secondary, secondary


def segments(raw):
    segs, _ = trailer.split(raw)
    return s.metadata(raw, segs)


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root/'home'
        self.home.mkdir()
        self.state = self.root/'state'

    def write(self, rel, raw):
        p = self.root/rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        os.utime(p, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
        return p

    def resave(self, roots, **kw):
        return s.run_resave(roots, state_dir=self.state, home=self.home, old_patterns=(), **kw)

    def dupes(self, roots, **kw):
        return s.run_dupes(roots, state_dir=self.state, home=self.home, old_patterns=(), **kw)

    def cli(self, *args, code=0):
        env = dict(os.environ, HOME=str(self.home))
        p = subprocess.run([sys.executable, TOOL, *args, '--state-dir', str(self.state),
                            '--out', str(self.root/'report.json')],
                           capture_output=True, text=True, timeout=120, env=env, cwd=self.root)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p


class ResaveTests(Base):
    def setUp(self):
        super().setUp()
        self.hi = self.write('a/hi.jpg', jpeg(1))
        self.grey = self.write('a/sub/grey.JPEG', jpeg(2, mode='L'))
        self.low = self.write('a/low.jpg', jpeg(3, quality=80))
        self.motion = self.write('a/motion.jpg', jpeg(4) + b'ftypmp42synthetic-video')
        self.padded = self.write('a/padded.jpg', jpeg(5) + b'\0' * 64)
        self.cmyk = self.write('a/cmyk.jpg', jpeg(6, mode='CMYK'))
        self.png = self.write('a/x.png', b'not a photo')

    def snapshot(self):
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob('*') if p.is_file()
                and self.state not in p.parents}

    def test_dry_run_changes_nothing_and_counts(self):
        before = self.snapshot()
        r = self.resave([self.root/'a'])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.state/s.JOURNAL).exists())
        self.assertEqual(r['would_replace'], 3)  # hi, grey, padded
        self.assertGreater(r['would_reclaim_bytes'], 0)
        self.assertEqual(r['reasons']['already_quality_80'], 1)
        self.assertEqual(r['reasons']['has_trailer'], 1)
        self.assertEqual(r['reasons']['unsupported_mode'], 1)
        refused = {Path(x['path']).name: x['reason'] for x in r['refusals']}
        self.assertTrue(refused['motion.jpg'].startswith('has_trailer kind=unknown_trailer bytes=23 '), refused['motion.jpg'])
        self.assertIn('head=6674797', refused['motion.jpg'])  # raw signature kept
        self.assertEqual(r['trailer_kinds'], {'unknown_trailer head=667479706d703432': 1})
        self.assertEqual(refused['cmyk.jpg'], 'unsupported_mode CMYK')

    def test_apply_keeps_metadata_dates_and_trailer_padding(self):
        originals = {p: p.read_bytes() for p in (self.hi, self.grey, self.padded)}
        untouched = {p: p.read_bytes() for p in (self.low, self.motion, self.cmyk, self.png)}
        r = self.resave([self.root/'a'], apply=True, min_free_bytes=0)
        self.assertEqual(r['replaced'], 3, r)
        for p, old in originals.items():
            new = p.read_bytes()
            self.assertLess(len(new), len(old))
            self.assertEqual(segments(new), segments(old))  # EXIF, XMP, comment byte-identical
            self.assertEqual(p.stat().st_mtime_ns, 1_600_000_000_000_000_000)
            with Image.open(p) as im:
                self.assertEqual(abs(s.estimate_quality(im) - 92) <= 2, True)
                self.assertEqual(im.getexif()[274], 6)
        self.assertTrue(self.padded.read_bytes().endswith(b'\0' * 64))
        for p, old in untouched.items():
            self.assertEqual(p.read_bytes(), old)
        self.assertEqual(r['reclaimed_bytes'], sum(len(o) - len(p.read_bytes()) for p, o in originals.items()))
        self.assertEqual([x for x in self.root.rglob('.amber-candidate-*')], [])
        again = self.resave([self.root/'a'], apply=True, min_free_bytes=0)
        self.assertEqual((again['replaced'], again['already_done']), (0, 3))
        self.assertEqual(again['already_checked'], 2)  # trailer and CMYK refusals are journaled
        self.assertEqual(again['reasons']['already_quality_80'], 1)  # header check, never journaled
        self.assertEqual(again['total_reclaimed_by_archive_shrink_bytes'], r['reclaimed_bytes'])

    def test_low_psnr_is_refused_and_original_kept(self):
        old = self.hi.read_bytes()
        r = self.resave([self.root/'a'], apply=True, min_psnr=99, min_free_bytes=0)
        self.assertEqual(r['replaced'], 0)
        self.assertEqual(self.hi.read_bytes(), old)
        self.assertTrue(any(x['reason'].startswith('psnr_below_minimum') for x in r['refusals']))

    def test_skips_under_older_rules_are_checked_again(self):
        sef = self.write('a/sef.jpg', jpeg(10) + sef_tail())
        info = sef.stat()
        old = dict(stat=[info.st_dev, info.st_ino, info.st_size, info.st_mode & 0o7777, info.st_mtime_ns,
                         info.st_ctime_ns, info.st_nlink], sha256='x')
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state/s.JOURNAL).write_text(json.dumps(dict(
            path=str(sef), state='skipped', reason='has_trailer kind=samsung_sef bytes=1', old=old,
            rules='resave-q92-v1')) + '\n')
        r = self.resave([self.root/'a'])
        self.assertEqual(r['already_checked'], 0)
        self.assertEqual(r['would_replace'], 4)  # hi, grey, padded and the retried SEF photo

    def test_known_trailers_are_kept_byte_for_byte(self):
        for tail in (sef_tail(), mp4(), b'\0' * 8 + sef_tail()):
            raw = jpeg(7) + tail
            new, _ = s.resave(raw)
            self.assertTrue(new.endswith(tail))
            self.assertLess(len(new), len(raw))
            self.assertEqual(segments(new), segments(raw))
            with Image.open(io.BytesIO(raw)) as x, Image.open(io.BytesIO(new)) as y:
                self.assertEqual(JpegImagePlugin.get_sampling(x), JpegImagePlugin.get_sampling(y))

    def test_mpf_offsets_follow_the_moved_image(self):
        raw, secondary = mpf_photo(8)
        new, _ = s.resave(raw)
        segs, end = trailer.split(new)
        [mpf] = [x for x in segs if trailer.is_mpf(new, x)]
        (_, off0, size0, _, base), (_, off1, size1, _, _) = trailer.mpf_entries(new, mpf)
        self.assertEqual((off0, size0), (0, end))
        self.assertEqual(new[base+off1:base+off1+size1], secondary)
        self.assertLess(len(new), len(raw))
        with Image.open(io.BytesIO(new)) as im:  # Pillow follows the MPF index
            self.assertEqual(im.format, 'MPO')
            im.seek(1)
            self.assertEqual(im.size, (64, 48))
        # A wrong offset is caught by the independent verify.
        field = trailer.mpf_entries(new, mpf)[1][0]
        bad = new[:field] + struct.pack('<I', off1 + 1) + new[field+4:]
        with self.assertRaises(s.PreviewError):
            s.verify(raw, bad)

    def test_stale_pointers_and_unknown_data_stay_refused(self):
        mpv2 = sef_tail(data=sef_block(0x0a30, b'MotionPhoto_Data', b'mpv2' + struct.pack('>II', 100, 200)),
                        typ=0x0a30)
        with self.assertRaises(s.PreviewError) as cm:
            s.resave(jpeg(9) + mpv2)
        self.assertIn('kind=refused(sef_absolute_video_offset', str(cm.exception))
        with self.assertRaises(s.PreviewError) as cm:
            s.resave(jpeg(9) + b'\x07junk' + sef_tail())
        self.assertTrue(str(cm.exception).startswith('has_trailer kind=samsung_sef+unknown_trailer'), str(cm.exception))

    def test_verify_catches_metadata_and_colour_damage(self):
        raw = jpeg(8)
        good, _ = s.resave(raw)
        bad = good.replace(b'SyntheticCam', b'SyntheticCaX')
        with self.assertRaises(s.PreviewError) as cm:
            s.verify(raw, bad)
        self.assertEqual(str(cm.exception), 'metadata_changed')
        swapped = io.BytesIO()
        with Image.open(io.BytesIO(raw)) as im:
            r, g, b = im.split()
            Image.merge('RGB', (b, g, r)).save(swapped, format='JPEG', quality=92)
        body = swapped.getvalue()
        segs, end = trailer.split(body)
        first = next(x for x in segs if not trailer.is_metadata(x[0]))
        fake = b'\xff\xd8' + b''.join(segments(raw)) + body[first[1]-4:end]
        with self.assertRaises(s.PreviewError) as cm:
            s.verify(raw, fake)
        self.assertTrue(str(cm.exception).startswith('psnr_below_minimum'), str(cm.exception))

    def test_interrupted_runs_recover(self):
        old = self.hi.read_bytes()
        self.cli('resave', str(self.root/'a'), '--apply', '--interrupt', 'before_rename', code=73)
        self.assertEqual(self.hi.read_bytes(), old)
        self.assertEqual(len(list(self.root.rglob('.amber-candidate-*'))), 1)
        self.cli('resave', str(self.root/'a'), '--apply', '--interrupt', 'after_rename', code=74)
        self.assertEqual(list(self.root.rglob('.amber-candidate-*')), [])
        p = self.cli('resave', str(self.root/'a'), '--apply')
        report = json.loads((self.root/'report.json').read_text())
        self.assertEqual(report['recovered']['finished'], 1)
        self.assertEqual(report['recovered']['reset'], 0)
        self.assertLess(len(self.hi.read_bytes()), len(old))
        self.assertEqual(segments(self.hi.read_bytes()), segments(old))
        self.assertIn('Re-saved', p.stdout)
        self.assertNotIn('hi.jpg', p.stdout)

    def test_limit_and_dry_run_cli(self):
        p = self.cli('resave', str(self.root/'a'), '--limit', '1')
        self.assertIn('Dry run', p.stdout)
        report = json.loads((self.root/'report.json').read_text())
        self.assertEqual((report['checked'], report['stop_reason']), (1, 'limit'))


class DryRunResumeTests(Base):
    """A pass cut short by SIGINT keeps its report, and the next dry run goes on past what was measured."""

    def setUp(self):
        super().setUp()
        self.photos = [self.write(f'a/p{i}.jpg', jpeg(i)) for i in range(1, 6)]

    def interrupt_after(self, n):
        real, calls = s.resave, []

        def wrapper(*args, **kw):
            result = real(*args, **kw)
            calls.append(1)
            if len(calls) == n:
                os.kill(os.getpid(), signal.SIGINT)
            return result
        return mock.patch.object(s, 'resave', wrapper)

    def test_sigint_ends_as_a_report_with_the_counts_and_the_next_dry_run_resumes(self):
        before = {p: p.read_bytes() for p in self.photos}
        with self.interrupt_after(2):
            first = self.resave([self.root/'a'])
        self.assertEqual((first['stop_reason'], first['checked'], first['would_replace']), ('interrupted', 2, 2))
        self.assertGreater(first['would_reclaim_bytes'], 0)
        second = self.resave([self.root/'a'])
        self.assertEqual((second['stop_reason'], second['already_measured'], second['checked']), ('complete', 2, 3))
        self.assertEqual(second['would_replace'], 5)
        self.assertGreater(second['would_reclaim_bytes'], first['would_reclaim_bytes'])
        third = self.resave([self.root/'a'])
        self.assertEqual((third['already_measured'], third['checked']), (5, 0))
        self.assertEqual(third['would_reclaim_bytes'], second['would_reclaim_bytes'])
        self.assertEqual({p: p.read_bytes() for p in self.photos}, before)
        self.assertFalse((self.state/s.JOURNAL).exists())  # a dry run never writes the apply journal

    def test_a_changed_photo_is_measured_again(self):
        self.resave([self.root/'a'])
        self.photos[0].write_bytes(jpeg(40))
        again = self.resave([self.root/'a'])
        self.assertEqual((again['already_measured'], again['checked']), (4, 1))

    def test_a_torn_cache_line_is_ignored(self):
        self.resave([self.root/'a'])
        cache = self.state/s.DRYRUN_CACHE
        cache.write_text(cache.read_text() + '{"path": "tor')
        self.assertEqual(self.resave([self.root/'a'])['already_measured'], 5)

    def test_sigint_in_apply_mode_stops_between_files_and_keeps_the_journal_consistent(self):
        with self.interrupt_after(2):
            first = self.resave([self.root/'a'], apply=True)
        self.assertEqual((first['stop_reason'], first['replaced']), ('interrupted', 2))  # the file in flight finishes
        second = self.resave([self.root/'a'], apply=True)
        self.assertEqual((second['stop_reason'], second['already_done']), ('complete', 2))
        self.assertEqual(second['replaced'], 3)

    def test_cli_sigint_writes_the_report_file_and_exits_clean(self):
        script = self.root/'run.py'
        script.write_text(f"""
import os, signal, sys
sys.path.insert(0, {str(Path(TOOL).parent)!r})
import archive_shrink as s
real = s.resave
calls = []
def wrapper(*a, **k):
    r = real(*a, **k)
    calls.append(1)
    if len(calls) == 1:
        os.kill(os.getpid(), signal.SIGINT)
    return r
s.resave = wrapper
sys.exit(s.main(['resave', {str(self.root/'a')!r}, '--state-dir', {str(self.state)!r}, '--out', {str(self.root/'report.json')!r}]))
""")
        p = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, HOME=str(self.home)), cwd=self.root)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        report = json.loads((self.root/'report.json').read_text())
        self.assertEqual((report['stop_reason'], report['would_replace']), ('interrupted', 1))
        status = json.loads((self.state/'status'/'archive_shrink_resave.json').read_text())
        self.assertEqual(status['stop']['code'], 'interrupted')


class AndroidStorageTests(Base):
    """Phone 2026-12-08: FUSE storage reported a file's times late right after os.utime."""

    def setUp(self):
        super().setUp()
        self.hi = self.write('a/hi.jpg', jpeg(1))

    def test_late_times_are_retried_and_counted(self):
        from unittest import mock
        from tools import photo_batch as pb
        real, calls = pb.codec.read_source, []

        def flaky(path):
            calls.append(path)
            if len(calls) % 3 == 0 and len(calls) < 12:  # every third read flaps, as on the phone
                raise pb.codec.PreviewError('source_changed')
            return real(path)
        with mock.patch.object(pb.codec, 'read_source', flaky), mock.patch.object(pb.time, 'sleep'):
            r = self.resave([self.root/'a'], apply=True, min_free_bytes=0)
        self.assertEqual((r['replaced'], r['failures']), (1, []), (r['reasons'], r['refusals']))
        self.assertTrue(r['binding_retries'])

    def test_recovery_does_not_stop_on_a_failed_commit(self):
        from unittest import mock
        from tools import photo_batch as pb
        self.cli('resave', str(self.root/'a'), '--apply', '--interrupt', 'after_rename', code=74)
        real = pb.commit
        def failing(journal, row, source):
            raise pb.codec.PreviewError('source_changed')
        with mock.patch.object(pb, 'commit', failing):
            r = self.resave([self.root/'a'], apply=True, min_free_bytes=0)
        self.assertEqual(len(r['recovered']['abandoned']), 1)
        self.assertIn('commit_failed: source_changed', r['recovered']['abandoned'][0]['reason'])
        self.assertEqual(r['already_done'] + r['replaced'], 0)
        self.assertEqual(r['reasons'].get('already_quality_92', 0) + r['reasons'].get('already_quality_91', 0)
                         + r['reasons'].get('already_quality_93', 0), 1)  # re-saved file is not re-saved again
        self.assertIn('could not confirm: 1', s.summary(r))
        del real

    def test_recovery_keeps_the_full_detail_of_a_failed_commit(self):
        from unittest import mock
        from tools import photo_batch as pb
        self.cli('resave', str(self.root/'a'), '--apply', '--interrupt', 'after_rename', code=74)
        def mismatch(journal, row, source):
            raise pb.Refused('ambiguous_replacement', path=str(source), final=dict(sha256='f'), expected=row['new'])
        with mock.patch.object(pb, 'commit', mismatch):
            self.resave([self.root/'a'], apply=True, min_free_bytes=0)
        rows = [json.loads(x) for x in (self.state/s.JOURNAL).read_text().splitlines()]
        [row] = [x for x in rows if x['state'] == 'abandoned']
        self.assertEqual(row['reason'], 'commit_failed: ambiguous_replacement')
        self.assertEqual(row['detail']['final'], dict(sha256='f'))
        self.assertEqual(row['detail']['expected']['sha256'], row['new']['sha256'])
        self.assertIn('Traceback', row['trace'])


class FixedModeTests(Base):
    """amber#71: Android accepts a chmod and ignores it, so a 0770 photo can never get a 0770 copy."""

    def setUp(self):
        super().setUp()
        self.folder = self.root/'archive'
        self.folder.mkdir()
        self.photo = self.folder/'a.jpg'
        self.photo.write_bytes(jpeg(1))
        os.chmod(self.photo, 0o770)
        os.utime(self.photo, ns=(1700000000000000000, 1700000001000000000))

    def resave(self):
        return s.run_resave([self.folder], apply=True, state_dir=self.state, home=self.home)

    def test_a_mode_the_file_system_keeps_to_itself_does_not_stop_the_swap(self):
        size = self.photo.stat().st_size
        for refusal in (None, PermissionError(1, 'Operation not permitted')):
            self.photo.write_bytes(jpeg(1))
            os.chmod(self.photo, 0o770)
            os.utime(self.photo, ns=(1700000000000000000, 1700000001000000000))
            with mock.patch.object(s.pb.os, 'chmod', side_effect=refusal):
                report = self.resave()
            self.assertEqual((report['replaced'], report['failures'], report['checked_failed']), (1, [], 0))
            self.assertLess(self.photo.stat().st_size, size)
            self.assertEqual(self.photo.stat().st_mtime_ns, 1700000001000000000)
        self.assertEqual(self.resave()['already_done'], 1)

    def test_a_working_chmod_still_keeps_the_mode(self):
        self.assertEqual(self.resave()['replaced'], 1)
        self.assertEqual(self.photo.stat().st_mode & 0o777, 0o770)

    def test_another_mode_or_time_is_refused_with_both_values(self):
        raw, chmod, utime = self.photo.read_bytes(), os.chmod, os.utime
        with mock.patch.object(s.pb.os, 'chmod', side_effect=lambda p, mode: chmod(p, 0o640 if mode == 0o770 else mode)):
            report = self.resave()
        self.assertRegex(report['failures'][0]['error'], r'attributes_not_preserved mode=0o770->0o640 created=0o6\d\d')
        with mock.patch.object(s.pb.os, 'utime', side_effect=lambda p, ns: utime(p, ns=(ns[0], ns[1] + 10**9))):
            report = self.resave()
        self.assertIn('mtime_ns=1700000001000000000->1700000002000000000', report['failures'][0]['error'])
        self.assertEqual(report['checked_failed'], 1)
        self.assertEqual(self.photo.read_bytes(), raw)
        self.assertEqual([p.name for p in self.folder.iterdir()], ['a.jpg'])

    def test_a_name_as_long_as_the_file_system_allows(self):
        for name in ('x'*251 + '.jpg', '\u00e9'*125 + '.jpg'):
            self.photo = self.photo.rename(self.folder/name)
            self.photo.write_bytes(jpeg(2))
            candidate = s.pb.candidate_path(self.photo)
            self.assertLessEqual(len(os.fsencode(candidate.name)), 255)
            self.assertTrue(candidate.name.endswith('.jpg'))
            self.assertEqual(self.resave()['replaced'], 1)


class DupesTests(Base):
    def setUp(self):
        super().setUp()
        self.enhancer, self.enhanced, self.export = self.root/'enhancer', self.root/'enhanced', self.root/'export'
        a, b = jpeg(1), jpeg(2)
        self.files = {
            'enhancer/a.jpg': a, 'enhanced/a copy.jpg': a, 'export/sub/a.jpg': a,
            'enhanced/b.jpg': b, 'export/b.jpg': b, 'export/b2.jpg': b,
            'export/c.mp4': b'\1' * 900, 'export/c (1).mp4': b'\1' * 900,
            'export/unique.jpg': jpeg(3), 'enhancer/empty': b'', 'export/empty2': b'',
            'export/meta.json': b'{"same": 1}', 'enhanced/meta.json': b'{"same": 1}',
        }
        for rel, raw in self.files.items():
            self.write(rel, raw)
        self.order = [self.enhancer, self.enhanced, self.export]

    def present(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob('*')
                      if p.is_file() and self.state not in p.parents and self.home not in p.parents)

    def test_owner_folder_priority(self):
        before = self.present()
        r = self.dupes(self.order)
        self.assertEqual(self.present(), before)
        self.assertEqual((r['groups'], r['would_delete']), (3, 5))
        r = self.dupes(self.order, apply=True)
        self.assertEqual(r['deleted'], 5)
        # AI Photo Enhancer copy wins over all; Already Enhanced wins over the export.
        self.assertEqual(self.present(), sorted([
            'enhancer/a.jpg', 'enhanced/b.jpg', 'export/c (1).mp4', 'export/unique.jpg',
            'enhancer/empty', 'export/empty2', 'export/meta.json', 'enhanced/meta.json']))
        self.assertEqual(r['freed_bytes'], 2*len(self.files['enhancer/a.jpg']) + 2*len(self.files['enhanced/b.jpg']) + 900)
        self.assertEqual(r['by_folder'][str(self.export)]['files'], 4)
        self.assertEqual(r['by_folder'][str(self.enhanced)]['files'], 1)
        self.assertNotIn(str(self.enhancer), r['by_folder'])
        journal = [json.loads(x) for x in (self.state/s.JOURNAL).read_text().splitlines()]
        self.assertEqual(sum(1 for x in journal if x['state'] == 'deleted'), 5)

    def test_hard_links_and_repeated_roots_are_not_duplicates(self):
        (self.export/'link.jpg').hardlink_to(self.export/'unique.jpg')
        r = self.dupes([self.export, self.export, self.export/'sub'], apply=True)
        self.assertTrue((self.export/'link.jpg').exists() and (self.export/'unique.jpg').exists())
        self.assertEqual(r['deleted'], 2)  # b2 (kept b.jpg) and c.mp4

    def test_changed_copy_is_not_deleted(self):
        from unittest import mock
        real = s.full_hash
        def edited(path):
            if path.endswith('b2.jpg'):
                raise s.PreviewError('duplicate_changed')
            return real(path)
        with mock.patch.object(s, 'full_hash', edited):
            r = self.dupes(self.order, apply=True)
        self.assertTrue((self.export/'b2.jpg').exists())
        self.assertEqual(len(r['refused']), 1)
        self.assertIn('duplicate_changed', r['refused'][0]['reason'])

    def test_interrupted_delete_recovers_and_cli_summary_has_no_names(self):
        self.cli('dupes', *map(str, self.order), '--apply', '--interrupt', 'before_unlink', code=73)
        p = self.cli('dupes', *map(str, self.order), '--apply')
        report = json.loads((self.root/'report.json').read_text())
        self.assertEqual(report['recovered_deletes'], 1)
        self.assertIn('Deleted', p.stdout)
        self.assertIn('first folder in this order: enhancer > enhanced > export', p.stdout)
        self.assertNotIn('a.jpg', p.stdout)
        p = self.cli('dupes', *map(str, self.order))
        self.assertIn('would delete 0', p.stdout)


if __name__ == '__main__':
    unittest.main()
