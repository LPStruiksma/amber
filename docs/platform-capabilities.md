# QA 003 — F11b-a platform capability investigation

Work #10, depends on F02 freeze v1, F11a and F03 (#9). This is host characterization and independent policy test preparation, not a destructive implementation, Android certification or F08 clearance. See docs/f02-freeze.md, docs/f02-acceptance.md (A03, R05, C03, C05, C06) and docs/f02-engine-contract.md sections 4/6.

## Executed host experiments

Linux 6.18.64 x86_64, Python 3.13.5, disposable temporary directory on overlayfs; secondary temporary directory on tmpfs. Standard library only. Two actual child processes, explicit ordering via synchronous subprocess completion and pipe acknowledgements, no timing sleeps. All contents are synthetic four-byte sentinels. No personal data, media or production files accessed. Six probes completed without assertion failure; the first two deliberately demonstrate unsafe behavior, not passing C03.

| Probe | Observed outcome | Interpretation |
|---|---|---|
| C03 last-check window | Child writes BBBB despite exclusive flock on both separate lock and source; restores size/mtime; parent replaces with CCCC | Both advisory locks plus prior full SHA256 fail to exclude nonparticipant; acknowledged edit lost |
| C03 open writable descriptor | Child opens original before rename, writes BBBB and fsyncs after rename, acknowledges success; pathname contains CCCC and inode differs | Atomic rename does not preserve subsequent writes to old open inode |
| C05 final symlink and parent swap | O_NOFOLLOW rejects final symlink; held directory fd still reads old directory after parent rename/symlink swap; lexical pathname reads other directory | Descriptor binding useful, not namespace authority; final-component nofollow alone insufficient |
| C05 hardlink | nlink=2, same inode; replacing target leaves alias with original bytes | Reject unsupported aliases, don't silently split hardlink semantics |
| C06 local same-filesystem replace | File fsync, replace, directory fsync return success; expected bytes read back | Local primitive available in this probe; no crash/power-loss durability proof |
| C06 cross-device replace | EXDEV between tmpfs and overlayfs; both sentinel files preserved | No automatic copy/unlink fallback |

### Reproduction

The following compact equivalent probe contains the exercised interleavings. Run only on a disposable Linux host with Python 3; it creates and removes isolated temporary directories. The executed local probe used the same ordering and assertions, with explicit child return-code checks and separate output labels; this published compact version has not itself been executed.

```python
import os, tempfile, pathlib, hashlib, subprocess, sys, fcntl, errno
H = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
with tempfile.TemporaryDirectory(prefix="amber-qa-") as d:
    p = pathlib.Path(d)
    s, c, lock = p/"source", p/"candidate", p/"lock"
    s.write_bytes(b"AAAA"); c.write_bytes(b"CCCC")
    st, digest = s.stat(), H(s)
    with lock.open("w") as l, s.open("rb") as sf:
        fcntl.flock(l, fcntl.LOCK_EX); fcntl.flock(sf, fcntl.LOCK_EX)
        assert H(s) == digest
        subprocess.run([sys.executable, "-c",
            'import os,sys,pathlib; p=pathlib.Path(sys.argv[1]); '
            'p.write_bytes(b"BBBB"); os.utime(p,ns=(int(sys.argv[2]),int(sys.argv[3])))',
            str(s), str(st.st_atime_ns), str(st.st_mtime_ns)], check=True)
        assert s.stat().st_size == st.st_size
        assert s.stat().st_mtime_ns == st.st_mtime_ns and H(s) != digest
        os.replace(c, s)
        assert s.read_bytes() == b"CCCC"
    s.write_bytes(b"AAAA"); c.write_bytes(b"CCCC")
    proc = subprocess.Popen([sys.executable, "-u", "-c",
        'import sys,os; f=open(sys.argv[1],"r+b"); print("ready",flush=True); '
        'sys.stdin.readline(); f.write(b"BBBB"); f.flush(); os.fsync(f.fileno()); '
        'print("ack",flush=True); sys.stdin.readline(); f.close()', str(s)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        old = s.stat().st_ino
        assert H(s) == hashlib.sha256(b"AAAA").hexdigest()
        os.replace(c, s)
        proc.stdin.write("go\n"); proc.stdin.flush()
        assert proc.stdout.readline().strip() == "ack"
        assert s.read_bytes() == b"CCCC" and s.stat().st_ino != old
    finally:
        proc.stdin.write("done\n"); proc.stdin.flush()
        proc.communicate(timeout=5)
        assert proc.returncode == 0
    target, link = p/"target", p/"link"
    target.write_bytes(b"T"); link.symlink_to(target)
    try:
        os.open(link, os.O_RDONLY | os.O_NOFOLLOW)
        raise AssertionError("followed symlink")
    except OSError as e:
        assert e.errno == errno.ELOOP
    parent, other = p/"parent", p/"other"
    parent.mkdir(); other.mkdir()
    (parent/"f").write_bytes(b"A"); (other/"f").write_bytes(b"B")
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent.rename(p/"oldparent"); parent.symlink_to(other, target_is_directory=True)
        f = os.open("f", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            assert os.read(f, 1) == b"A"
        finally:
            os.close(f)
        assert (parent/"f").read_bytes() == b"B"
        assert os.fstat(fd).st_ino != parent.stat().st_ino
        try:
            os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            raise AssertionError("followed parent symlink")
        except OSError as e:
            assert e.errno in (errno.ELOOP, errno.ENOTDIR)
    finally:
        os.close(fd)
    alias = p/"alias"; os.link(target, alias)
    assert target.stat().st_nlink == 2 and target.stat().st_ino == alias.stat().st_ino
    c.write_bytes(b"C"); os.replace(c, target)
    assert target.read_bytes() == b"C" and alias.read_bytes() == b"T"
    c.write_bytes(b"D")
    with c.open("rb") as f: os.fsync(f.fileno())
    os.replace(c, s)
    fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)
    assert s.read_bytes() == b"D"
    if pathlib.Path("/dev/shm").is_dir() and os.stat("/dev/shm").st_dev != p.stat().st_dev:
        with tempfile.TemporaryDirectory(dir="/dev/shm", prefix="amber-qa-") as e:
            x = pathlib.Path(e)/"candidate"; x.write_bytes(b"X"); old = H(s)
            try:
                os.replace(x, s)
                raise AssertionError("cross device replace succeeded")
            except OSError as err:
                assert err.errno == errno.EXDEV
            assert H(s) == old and x.read_bytes() == b"X"
    else:
        print("EXDEV probe skipped: no separate device")
```

## Platform capability conclusions and follow-up gates

No Android/Termux/Gallery test, no device access or emulated shared storage test. No evidence of external authority on Android; even controlled host replacement is not an implementation of authority. No claim that all Linux filesystems behave identically. File and directory fsync returning success is not a durability guarantee. No power-loss, concurrent directory rename stress, case normalization, openat2, file leases, mandatory exclusion, mount changes or Android provider-specific APIs tested. Do not equate any advisory lock, permission change, file lease without full namespace/open-descriptor analysis, or user consent with the required authority. The held-fd case includes acknowledged writes after rename; a cooperating writer protocol could prevent it, but no such coverage of other apps is demonstrated.

F05/F07/F08 must separately establish descriptor-relative traversal of all components, namespace binding and alias rejection, same-filesystem staging, proven durability, plus *continuous* source and namespace exclusion including already-open handles. If any of these is unknown, refuse destructive work. Test the actual future coordinator using C03/C05/C06 reject/preserve or verified exclusion assertions, not the unsafe primitive demonstrations above. Existing F11a remains characterization. A non-destructive output workflow requires separate INT/owner decision; do not silently change contract. C03/F08 remain blocked.

## Policy acceptance A03/R05

The separate tests/test_policy_acceptance.py targets CORE's announced #9 interface resolve_policy(config=..., overrides=..., deployment=...), ConfigError, EffectivePolicy.policy_id/canonical_json() and assert_current. Seven independent unittest methods: default/empty equivalence, canonical digest, top-level immutability, unknown keys, nonmapping inputs, nonstring mapping keys, equal-policy current check. Exact field schema and implementation were not available when drafted; canonical_json is provisionally interpreted as an instance method returning UTF-8 text. No policy tests executed; missing import is an explicit gate blocker, not a skip. No full A03/R05 acceptance claimed.

Remaining schema-dependent tests, to bind to CORE's documented field names before execution:

| Case | Expected |
|---|---|
| Recognized nested keys with wrong types (including bool as integer), NaN/Inf, unsupported schema version, unknown nested keys | ConfigError, no fallback |
| Legacy exact defaults, decimal byte units, JPEG Q92, video 20 MB, savings 20/3/5/1/25%, worker bounds, timeouts | Match frozen contract; compare exact normalized values; no unverified 10 MB default |
| Supported positive override, explicit video threshold override, config vs CLI vs deployment limit | Canonical policy changes only for effective changes; lower authority cannot bypass safety/deployment limits |
| Explicit replace, with and without deployment permission; unknown capability; missing work roots; traversal | Never grants destructive authority under freeze; reject or explicit blocked mode per documented API |
| Reordered keys, equivalent rational representations, caller mutates nested input, nested output mutation | Deterministic identity for semantically equal normalized inputs; immutable effective snapshot |
| Changed recognized valid setting or deployment/protection version; stale candidate policy | Different identity and assert_current rejects stale policy before commit; no destructive test required |
| Savings exact threshold, one byte below, equal size and larger output, invalid sizes | Exact arithmetic, reject non-smaller/invalid; no float-boundary widening |
| Retry policy version change, prior terminal state, protection still active | No accidental re-eligibility; full R05 belongs to F09/F10 integration, not pure F03 |

The policy tests must be run against the exact CORE commit (record SHA, Python version, command and counts); failures distinguish interface drift from safety defects. If CORE publishes a different concrete API, adapt independently via scoped QA changes, not policy implementation or weakened assertions. No broadening eligibility.

Rollback: remove the two QA-only files. No runtime, state migration or deployment effects.

## QA 004 — INT 004 follow-up (2026-12-02)

**Exact published compact probe executed.** Extracted the fenced Python source into a disposable local file; Git blob SHA-1 of extracted GitHub code and local executed file both equal `09a7c112abb9d843797e10eea5424f04b940d9fe`. Python 3.13.5, Linux 6.18.64 x86_64; overlayfs temporary root and tmpfs separate device. Ran `python probe.py` with assertions enabled: exit 0, no output, no EXDEV skip message. All six characterization groups reproduced, including both unsafe C03 outcomes; no claim of Android authority, coordinator acceptance or crash durability. This supersedes the earlier compact-snippet execution limitation only.

**Policy suite expanded to 18 independent unittest methods**, including the original seven and eleven schema-bound cases: nested type/range validation, frozen economic defaults and service profile, explicit override and owner floor/cap precedence, preview-only freeze and lexical scope, caller input aliasing and nested immutability, no mutable instance dictionary, stale policy identity including inactive owner limits, exact integer savings boundaries, inconsistent sampling policy, and resolver-only construction against ordinary accidental misuse (not a hostile Python security boundary). Field names are from #12; the construction case follows CORE 004's announced revision. This replaces the earlier seven-method draft scope. Full R05 retry state semantics remain F09/F10 integration; raw JSON duplicate-key parsing, actual path/descriptor enforcement, physical device, and external-writer authority remain separate gates.

**Execution blocked at revised CORE dependency:** at last check #12 head was still initial `6e9f104d3dbff0609333db1f2f3036cb6ac78bfb`; CORE 004 has claimed the immutability/constructor fix but no revised head was published. Zero independent policy methods and zero CORE methods executed this activation; do not treat 18 authored methods as passes. Direct Git clone also unavailable in this container (DNS failure); exact source can be retrieved through the GitHub connector and hash-checked before testing when revision is available. Do not validate the initial known-defective head as if revised. Test both suites against pinned revised head with `PYTHONPATH=src python -m unittest discover -s tests -p 'test_policy*.py' -v`; record the exact Git blobs, method counts, errors/failures/skips and environment. Keep #11 draft until that execution and any necessary interface reconciliation; no new PR, production code, media access or rollout. F08/C03 stay blocked.

## QA 005 — independent execution of revised F03 (2026-12-02)

INT 004 verification completed. CORE #12 pinned head `6410aab6700aa4306e43bc5c8ba0627ebfa94c0d`; QA #11 pre-evidence head `c133ab063d833deba821825044e9ae99dd67aec4`. Retrieved the three exact UTF-8 source files through the GitHub connector at those immutable refs and transcribed into an isolated temporary test tree because direct raw GitHub access still failed DNS. All three local Git blob SHA-1 values matched the fetched GitHub blob values, independently checked with git hash-object before execution:

| File | Exact blob |
|---|---|
| src/amber/policy.py | eadd7f39a2b28b12fa46fc13167864a8b94dbae7 |
| tests/test_policy.py | ba657cb7b90797089f9942b9def82ba0b2ef53ef |
| tests/test_policy_acceptance.py | 4fd3abac097874577b308d1e8ed35e7ef9b0f5ee |

Environment Python 3.13.5, Linux 6.18.64 x86_64 GNU/Linux. Executed from the isolated tree with `PYTHONPATH=src python -m unittest discover -s tests -p 'test_policy*.py' -v`. Actual combined runner output: Ran 28 tests in 0.007s; OK. CORE 10/10, QA 18/18, zero failures, errors or skips. No edits to tested source or tests. The previous QA 003/004 dependency blocker is superseded by this run. Verified ordinary immutability including no mutable instance dictionary, rejected direct construction/dataclass replacement/state restoration, canonical default identity compatibility, input ownership, invalid nested configuration, owner caps/floors and explicit video override, lexical scope, preview restrictions, stale identity, and integer savings boundaries. All tests are synthetic and pure; no actual media or device access.

**Recommendation:** accept F03 within the frozen non-destructive scope and the F11b-a policy test deliverable, subject to INT review/integration. This is not full F11b, full A03 across future commit integration, or R05 retry-state acceptance (F09/F10). Not a security boundary against malicious Python reflection; raw JSON duplicate-key parser, actual namespace/symlink enforcement, encoder and coordinator integration, resource calibration and device/CI tests remain outside this run. Python 3.10+ required by CORE; only 3.13.5 tested independently. No baseline suite rerun this activation. Earlier QA 004 compact host probe evidence remains separate characterization; C03/F08 and Android external writer authority remain blocked. No merge, production writes or rollout. Rollback: revert the QA-only files; no runtime or migration effects.
