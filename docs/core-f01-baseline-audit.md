# F01 — CORE 001 baseline audit

Date: 2026-12-01. Status: static audit delivered for INT/QA review, **not release approval**.
Scope: exact owner-supplied AMBER_baseline.zip, all seven members. No source import, implementation, real-media execution, or deployment. References below are source member names and 1-based lines in the supplied archive, not links to public source. The existing baseline manifest remains authoritative for member SHA-256 values.

## 1. Provenance and verification

- Archive SHA-256: d08d67c555b1ea0a42943b3380babd4946259150b9395be4b476fa1daa81b264.
- 38,500 archive bytes, seven regular files, 115,172 uncompressed bytes, 2,499 lines. All seven member SHA-256 values match docs/baseline-manifest.md exactly.
- Commands executed on extracted disposable copies: unzip -t AMBER_baseline.zip (pass); sha256sum on archive and seven members (7/7 match); python -m py_compile separately on each Python member (5/5 pass); bash -n separately on each shell member (2/2 pass, including shutdown).
- Host Python 3.13.5, SQLite 3.46.1, Pillow 12.3.0; ffmpeg, ffprobe and inotifywait present on PATH; optipng and gifsicle not found on PATH. No runtime media tests or imports of baseline modules executed. Termux/Android/device behavior and installed equivalence not tested.
- Privacy screening: inspected all source and searched for email patterns, common credential assignments, private-key headers and URL patterns. No matches for first three; the two URL matches are an ordinary Adobe metadata namespace in duplicated photo code. Generic platform paths and AI classification literals are present. No media/database payload in ZIP. This is not a guarantee of absence of secrets, provenance/licensing clearance, or permission to publish source. No raw scripts, paths, fixture payloads, logs or metadata copied into this PR.

## 2. Component and CLI inventory

| Member | Lines | Role / entry points | Dependencies |
|---|---:|---|---|
| photo_storage_optimizer_v7.py (P) | 1009 | scan, run, watch, install-watch, stop-watch | Python standard library (SQLite, fcntl, threads, subprocess), Pillow; optipng for PNG, gifsicle for GIF; optional inotifywait; Termux:Boot/wake lock for installed watcher |
| photo_storage_optimizer_service.py (PS) | 1022 | Same modes, adds repeatable --file to scan/run | Same as P |
| video_storage_optimizer.py (V) | 158 | scan, run; replacement separately opt-in | Python standard library, ffprobe, ffmpeg with libx265 and MP4 support |
| video_storage_optimizer_service.py (VS) | 165 | Same modes, adds repeatable --file; stricter source/target checks | Same as V |
| media_auto_optimizer.py (W) | 122 | Polling orchestrator, invokes PS/VS per file | Python standard library, SQLite, fcntl, child Python; sysfs battery status or termux-battery-status |
| start_media_optimizer.sh (S) | 12 | Start detached watcher; write PID/log | Termux Bash, pgrep, nohup, Python, termux-wake-lock |
| stop_media_optimizer.sh (T) | 11 | Signal watcher by PID, remove PID file, unlock | Termux Bash, kill, termux-wake-unlock |

**Photo (P 947–1009; PS 959–1022):** scan/run take repeatable --root, --workers (4 default, 1–8), mutually exclusive --jpeg-only / --png-only; PS also --file. Watch/install-watch take repeatable required --folder, --poll 45 seconds, --settle 5 seconds (minima 10/2). Shared options --ai-folder repeatable, --min-mb 6 (decimal), --jpeg-saving .20, --png-saving .05, --png-timeout 45s (also GIF), --png-opt-level 1 (0–7), --allow-app13 off by default. Threshold is strictly greater than 6 MB for ordinary photos/GIF; JPEG/PNG AI classification by filename or configured directory bypasses ordinary size cutoff (P 89–112). AI JPEG savings 3%, AI PNG 1%, GIF uses ordinary PNG threshold. run is destructive without a separate replace flag. scan does not encode or replace media but opens/migrates the ledger. install-watch writes launcher and executable, signals old installed watcher and can disable older launcher; stop-watch signals matching installed processes and removes launcher.

**Video (V 78–95; VS 84–102):** scan/run; --root, --min-mb 20, --min-saving .25, --sample-seconds 5, --no-sample, --limit 0 (unlimited), --timeout 3600s, --replace off by default; VS --file repeatable. scan creates/opens DB even though it does not change media. run without --replace builds and validates disposable output but does not commit it. Directory discovery recognizes five extensions, eligibility restricts to MP4/M4V. Source threshold is inclusive (unlike photo). VS adds square-pixel filter and output audio codec/pixel format checks; V lacks these; VS duplicates interlace check. Neither variant validates numeric option ranges systematically.

**Orchestrator (W 49–120):** --root, --poll 300s (min 30), --settle 180s (min 60), --max-per-cycle 20. Prioritizes photos, excludes selected hidden/cache/app directories, watches JPEG/PNG/GIF/MP4/M4V. Invokes PS run with 6 MB, one worker, APP13 allowed; VS run with 20 MB, 25% minimum, --replace; child timeout 7200s. Video only starts while charging/full, unknown power fails closed for video. This is not continuous power enforcement. W invokes distinct service scripts rather than importing a common engine.

Photo variants differ only in explicit-file batch selection and CLI switch (PS 687–705, 969). Remaining core algorithms are duplicated; video variants differ in above filters and explicit-file support. Preserve both user workflows while eliminating drift after F02. Actual phone package versions and current manual preference not established by archive.

## 3. State, identity and migration inventory

No real databases inspected. Schema derived from CREATE TABLE and query statements; names/types only, no row values or locations.

| Owner | Table | Fields and semantics |
|---|---|---|
| P / PS | processed | path TEXT PRIMARY KEY; bytes INTEGER NOT NULL; mtime_ns INTEGER NOT NULL; outcome TEXT NOT NULL; updated TEXT DEFAULT CURRENT_TIMESTAMP |
| P / PS | optimizer_migrations | name TEXT PRIMARY KEY; one-time v7 marker causes deletion of previous special-APP14 skip rows |
| V / VS | completed | path TEXT PRIMARY KEY; size INTEGER; mtime_ns INTEGER; saved INTEGER; at INTEGER (epoch seconds) |
| W | seen | path TEXT PRIMARY KEY; size INTEGER; mtime_ns INTEGER; first_stable REAL; attempted INTEGER DEFAULT 0 |

P/PS share one ledger with WAL and 20s connection timeout (P 137–170); mark every non-error result, including transient PNG/GIF timeouts and source-changed skips. APP13 skip can be reconsidered when flag enabled. Bulk commits every 100 results or final; watcher commits per result (P 704–739, 832–859). Photo uses path string, not universal canonical identity; V/VS use realpath key, log only completed replacements; W uses realpath and records attempted on any zero exit, resetting only on size/mtime change. No content hash, generation identifier, schema user_version, cross-store migration, durable queue state machine or transaction journal. SQLite durability is distinct from file replacement durability. Migration must preserve historical outcomes/savings, identify provenance/uncertainty, avoid copying personal rows into fixtures, and not equate old attempts/skips with successful compression.

## 4. Protection and validation inventory

### Photo JPEG (P/PS identical through worker at line 648)
- Full marker/scan walk to first EOI; rejects nonempty trailer (including zero padding, despite stale comment), malformed structure, metadata after first SOS, non-allowlisted APP14 (193–243).
- Pre-SOS APP filtering permits JFIF/JFXX, Exif, ordinary XMP subject to literal Motion/HDR token scan, ICC, two exact RGB Adobe APP14 forms, optional APP13; rejects other APP segments including MPF/unknown APP2 and extended/unknown APP1 (273–341). Pillow checks single JPEG frame, RGB/L, recognized APP14 transform and Q92 quantization table equality (515–527).
- Re-encode Q92, keep subsampling, optimize. Pass Exif/ICC/XMP/comment/DPI; optional APP13 raw graft with byte comparison (4 MB validation cap). APP14 branch re-grafts selected APP1/2/13/14/COM payloads, verifies decoder equivalence before/after graft, then validates decoded dimensions and known metadata fields, reparses output (246–270, 528–559).
- Gaps: not a comprehensive semantics parser; arbitrary ordinary XMP/Exif/JFXX content, multiple comments/metadata records and auxiliary thumbnails may escape preservation or classification; APP13 allowlist is a broad flag, not semantic proof. Non-Adobe path lacks raw segment equality for most metadata; DPI/subsampling/mode not explicitly compared after encoding. No perceptual/region metric. Q92 tables do not prove compression history and are not content identity. Require independent fixture validation before broadening allowlists.

### PNG/GIF (P/PS 384–503, 560–627)
- PNG: parse chunks, reject APNG acTL, dSIG, unknown trailer and 16-bit. Exact known AI trailer exception; strip into disposable copy then reattach and verify bytes. optipng creates new output; require all ancillary chunk payloads/order equal, same size and single frame, identical decoded RGBA channels. No resize. Parser does not explicitly validate CRCs, chunk ordering, unknown critical/unsafe-to-copy semantics or all color/metadata interpretation. Pillow pixel equality and copied ancillary bytes are necessary, not sufficient for unknown metadata semantics. Missing optipng treated as error; timeout recorded as skip.
- GIF: parse blocks, reject trailer, malformed/unknown extensions and user-input flag; preserve app/comment blocks and pixel aspect. gifsicle -O3; compare size, frame count, loop, per-frame duration and composited RGBA. No explicit disposal/transparency control equivalence beyond render comparison; arbitrary application extensions accepted and copied, semantics unverified. Test loop boundaries and background/disposal cases. Missing gifsicle is error.

### Video (V 12–69, 108–152; VS 12–75, 115–159)
- ffprobe filter: MP4/M4V, exactly one video and at most one audio, no other streams, H264, 8-bit 4:2:0 formats, reject flagged HDR/BT2020, interlace, video side-data, rotation, unsupported audio codec, durations outside 5–7200s, dimensions below 320x240, average fps outside 10–60.1. VS adds sample aspect ratio check. Unknown/missing color and field-order fields can pass. Average fps is not a VFR or timing integrity test.
- Center sample estimate, five percentage-point headroom, final savings threshold; encode libx265 medium CRF20 yuv420p hvc1, copy audio, map metadata and chapters, faststart. Candidate probe checks HEVC, dimensions, audio count, duration tolerance max(0.5s, 1%); VS checks audio codec and pixel format. Full **video-only** decode with xerror. Source sample and encode may be expensive; free-space floor max(2x source size, 100 MiB) checked once.
- Gaps: no audio payload/timestamp comparison or audio decode, no frame count/PTS/VFR verification, no SAR/rotation/range/primaries/transfer/matrix equality, no chapter/tag equality, no candidate quality test, no full inspection of packet-level HDR/side-data or attached/hidden structures. For yuvj420p to yuv420p, range semantics require explicit verification. A valid decode is not proof of semantic equivalence. Retain H264-to-HEVC policy only; reject unknown structures and unsupported semantics until proven.

## 5. Risk register and F02 handoff

Severity is CORE's proposed engineering triage, not observed data loss. All findings are static; tests below are proposed, not executed.

| ID / priority | Evidence and consequence | Backlog / expected test |
|---|---|---|
| R01 Critical | P 513, 628–635; V 99,139–152; VS equivalent: source check compares only size+mtime, not device/inode/hash, and separate check/rename leaves race window. Candidate can replace newer source even with successful encode. | F05/F07/F08: same-size same-mtime mutation, rename/symlink swap, competing writer, validate before commit and reject stale token. Cooperative locks alone do not control external writers. |
| R02 Critical | P 634 vs 724–727; V 149–152; W 107–114: atomic namespace replacement not atomic with DB; no fsync/file+directory durability or recoverable intent; crash after rename loses ledger update; abrupt termination can leave temps. Photo result mark re-stats path, may record different generation. | F04/F08/F11b: fault injection before/after rename and ledger commit, restart reconciliation against before/after fingerprints, cleanup only owned temps. |
| R03 Critical | P 701–712, 814–824; W 75–79; S 5–11: no global writer lock across manual, photo watcher, orchestrator, video; overlapping roots/repeated --file can duplicate photo jobs. Startup checks obsolete photo version, not all active workers. | F07: one shared lock domain, dedup canonical identities, lock lifecycle spanning subprocess termination; contention tests. |
| R04 High | P 152–170, 526; V 99–101; W 89–94: path+stat cache misses moves, can suppress changed same-signature files; JPEG Q92/HEVC shortcuts only partial generation-loss protection. | F04/F05/F06: move/copy, changed generation, ambiguous legacy rows, no repeat lossy encode. |
| R05 High | W 57–62,107–114; P 724–739: child zero exit covers skips, per-file errors, nothing eligible, success; all become attempted in W. Photo skip records include transient timeout/source change. VS returns normal exit after caught per-file errors. | F09/F12: machine-readable typed outcomes, distinguish retryable/permanent/deferred/success, bounded retry/backoff, policy-version reconsideration. |
| R06 High | PS 687–705 canonicalizes explicit path before checking symlink, losing original link identity; VS 105–109 explicit paths bypass walk symlink checks; P event enqueue/settle lacks symlink/exclusion/root revalidation (757–811). Walk policies differ (P 115–129, V 71–76, W 34–40). | F03/F07/F10: one eligibility/exclusion policy and explicit-file scope, check path components and symlinks before commit; test outside-root and duplicate aliases. |
| R07 High | P 193–341, 528–559: conservative trailer and APP guards good, but recognized prefixes/keyword scan and limited metadata checks are not complete protection; JPEG quality not calibrated. | F10/P03/P04/P05: APP0/JFXX, repeated APP1/COM, unknown HDR/MPF/Motion variants, exact APP13/APP14; fail closed and assert unchanged SHA. |
| R08 High | V 17–69 / VS 17–75: incomplete stream/timing/color/audio integrity checks as detailed above. | F10/V01/V04/V05: VFR, audio packets, color/range, HDR/rotation/side-data; protect or verify. |
| R09 High | W 20–32,101–107; S/T: charging only checked before video; photo has no space floor; no thermal/power/space continuous guard; stop signals only watcher PID without identity validation or controlled child shutdown; no signal handler in W. | A04/A05/A07/A08/F08: power transitions, low disk, PID reuse, orphan child/graceful cancel. |
| R10 Medium | P 137–149,681–695; V 92–94: scan mutates state (photo migration can delete old skip rows); help wording should distinguish no media write from no state write. | F04/F12: truly read-only inspection or explicit migration; migration idempotency and history reconciliation. |
| R11 Medium | P 412–453,456–503: PNG/GIF strict rendered comparisons but parser/extension semantics gaps; PNG metadata byte comparison may conservatively reject legitimate representations. | P07/P08/F10: malformed CRC/chunk/extension fixtures, GIF loop boundary, APNG/proprietary trailers protected. |
| R12 Medium | P 710–739: GIF omitted from printed compressed counts; PS explicit-file branch does not populate stats; W count is attempts not success; source filenames logged. V numeric CLI unchecked; photo queue unbounded, inotify stderr not drained, no durable queue. | F03/F12/A01/A02/A10: validated config, structured privacy-safe diagnostics, all media counts, bounded queue; distinguish estimate vs actual savings. |
| R13 Medium | P 630–634 / V 148–149: preserve timestamps only (photo even ignores utime error); no explicit mode/ownership/xattrs or Android MediaStore refresh, actual behavior platform-specific. | F08/A09: preserve required attributes or reject, device Gallery canary. |

### Recommended sequencing (proposal only; INT freezes contracts)
1. F02 define Candidate/SourceToken, protection classification with reason + policy version, ValidationResult, typed Outcome, immutable transaction intent and recovery state, configuration and service contract; engines produce disposable candidates only, coordinator owns writes.
2. F03/F04/F05/F07/F08 precede destructive processing: centralized validated policy; transactional migration dry-run on synthetic schema; full fingerprints for committed identity and revalidation; shared lock + journal and recovery; no claims of filesystem/DB atomicity without tested reconciliation.
3. F06/F09/F10/F11b: generation history, retry distinctions, explicit protection registry, independent fixtures and fault injection; retain thresholds and conservative gates until owner/INT-approved changes. Distinguish legacy behavior from target contract. Do not treat currently eligible as safe.
4. QA F11a should independently cover R01–R11, and record expected vs actual legacy results. Test copied synthetic files only; separate device tests. No rollout until verified gate and owner approval.

## 6. Gate, limitations, rollback

F01 static deliverable available; INT must review and independently decide issue closure and F02 dispatch. Exact source acquisition verified against manifest; installed source equivalence, runtime dependencies on device, licensing/privacy clearance for source import, empirical fixture/quality results and physical-device semantics remain unverified. No production changes, no tests against real media, no code implementation; no claims of runtime safety. Source publication remains gated by INT. Rollback: revert this documentation-only commit or close PR; no device or schema rollback needed.
