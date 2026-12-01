# QA 001 — F11a baseline regression evidence
Date: 2026-12-01. Work: #3 / F11a. Depends on INT 001 and supplied baseline; informs F02, F07, F08, F11b. No production code, media, or service changes.

## Provenance and reproduction
Independently extracted the project attachment AMBER_baseline.zip (SHA256 d08d67c555b1ea0a42943b3380babd4946259150b9395be4b476fa1daa81b264). All seven extracted file hashes matched docs/baseline-manifest.md. Independently ran bash -n on each shell file: both passed. Installed-device equivalence not established. Source remains outside GitHub pending INT privacy/import review.

Run against an independently hash-verified disposable extraction:
```sh
AMBER_BASELINE_DIR=/path/to/disposable/extraction python tests/test_f11a.py
```
Observed environment: Linux, Python 3.13.5, Pillow 12.3.0, FFmpeg/ffprobe 7.1.5 (libx264 and h264_metadata bitstream filter available). No optipng, gifsicle or jpegtran. Tests generate all media in per-test temporary directories and import the supplied modules without running their entry points. No production database or real media accessed. For general reproducibility use a compatible Pillow version, Python 3.9+ (observed only 3.13.5), and ffmpeg with libx264 and h264_metadata. Video test skips if ffmpeg/ffprobe absent; missing encoder/filter is an error.

Executed final script: 8 unittest methods, 0 failures, 0 skips, 1.385 seconds. **One method intentionally characterizes a reproduced safety violation; green runner does not mean safe baseline.** The committed test blob SHA b536f41eb12b0802e77f48d4c3f059f354df9fc4 matches local tested Git blob. No CI or Android execution.

## Expected versus actual
| Test | Contract expectation | Actual (manual and service variants) |
|---|---|---|
| JPEG classification | Baseline/progressive RGB and both permitted APP14 flags eligible; protected variants unchanged | 4 eligible classifications and 8 protected fixture worker skips per photo engine; source SHA256 unchanged |
| APP14/APP13 | Permitted synthetic RGB APP14 and opt-in APP13 retained | Both flag patterns in both engines compressed; smaller, decoded RGB dimensions retained, APP14 and APP13 bytes identical |
| PNG | Identical decoded RGBA and metadata allowed; changed pixel or ancillary metadata rejected | Validator accepted redundant opaque alpha and rejected both negative cases; trailer parser returned unknown and known AI trailer bytes; 16-bit generator header confirmed |
| GIF | Preserve rendered frames and timing; reject unknown trailers | Validator accepted identical animation and rejected changed timing; trailer parser rejected extra bytes |
| Replacement error | Preserve source and remove candidate on replace failure | Injected OSError at actual replacement call; unchanged SHA256 and no temporary candidate |
| Source mtime edit | Reject if source changed | Injected mtime change after candidate creation; both workers returned source-changed skip and content SHA256 unchanged |
| Same-size same-mtime edit | Preserve concurrent edit, reject replacement | **FAIL safety contract**: both workers returned compressed-jpeg and edited source digest was replaced; reproduced deterministically |
| Video classifier | Ordinary H264 eligible; PQ/BT2020-tagged H264 and tiny clip protected | Both video variants returned expected classification, source SHA256 unchanged |

## Release blocker — F08 / F05 / F07
The test changes a JFIF density byte on a disposable JPEG after the candidate has been encoded, restores the original nanosecond mtime, and confirms the legacy signature still matches. Both photo workers then overwrite the edit. The green characterization test deliberately asserts the observed unsafe legacy behavior, not the desired behavior; replace it with a strict reject-and-preserve assertion when the transactional interface is implemented. INT should require content-sensitive revalidation plus coordinated writers, including a test for a race after final validation; a hash alone is not a complete concurrency solution. This is a deterministic injected interleaving, not a physical multi-process test. No real data lost.

## Remaining matrix and limitations
- APP13 and Motion/HDR/MPF/SEF markers are synthetic probes, not fully conformant Photoshop, Motion Photo, MPF, gain-map or Samsung camera files. Known AI PNG trailer is taken at runtime from the baseline constant; no real media or trailer bytes published.
- JPEG positive case checks decode, dimensions, APP13/14 and savings, not full color fidelity, EXIF/ICC/orientation, perceptual quality or lossless coefficients. Baseline recompression is lossy.
- PNG/GIF direct validators and trailer parsing only, not optimizer worker acceptance, timeout, 16-bit/unknown-trailer rejection or exact trailer preservation through actual optipng/gifsicle. GIF disposal/transparency fixture is basic; add disposal 3, partial frames, loop variations.
- Video uses a synthetic H264 stream tagged PQ/BT2020, not genuine HDR capture; no HEVC, VFR, audio packet preservation, multi-stream, full decode, quality or savings test. Add generated fixtures and strict PTS/audio hashes later.
- No low-space, process kill before/after rename, competing process, ledger recovery, rename/move or repeat lossy encode tests yet; F11b requires frozen interfaces and disposable fault-injection harness. Android/Termux/Gallery checks separately required.
- During fixture development a high-entropy 4:4:4 JPEG at 256x256 triggered Pillow's optimized encoder error; changed input to a deterministic interpolated RGB pattern to reach replacement path. HDR flags alone did not survive the initial encoder invocation; final fixture uses h264_metadata to write the relevant VUI fields. Initial failing exploratory runs are not counted as final test results. High-entropy JPEG behavior warrants separate portability test; no claim about installed Pillow.
- Tests use intentionally low JPEG savings threshold and video min_bytes=0 to reach logic with small generated inputs, not production eligibility defaults. No optimization services started, no deployment.
- Rollback: revert/remove the two QA-only files, no migration, no runtime effects. Do not mark F11b or M1 complete from this evidence. F11a submitted for INT review; outstanding coverage explicitly documented.
