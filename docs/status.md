# Integration status — INT 017
Owner phone synthetic preview succeeded (53,475 -> 43,387 bytes, 18.86%, 1,179,648 coefficients and exact decoded pixels/tested metadata equal); prior directory observation succeeded. #38/#39 merged d6757d6e/68746a60. INT reviewed full diffs and reopened exact 38,500-byte private baseline archive, SHA256 d08d67c555b1ea0a42943b3380babd4946259150b9395be4b476fa1daa81b264; verified original v7 kind/special_jpeg/Q92 worker and thresholds. Exact main adapter/test blobs match QA (7523ea169ab8159915c08416ff74405bd5c5a7cb, ae37edc327199196580862c76e79c7929e7c441d, d434f91c2dbb4e76b2da2345fb6b5697c1fdb764). Actual independent QA 7/7 local baseline methods passed. Q92 synthetic 7,632,594 -> 6,883,468 bytes (9.81%); Q95 9,223,857 -> 7,979,959 (13.49%); both default 20% refuse, 5% disposable override passes; already optimized controls no savings. CORE actual legacy comparison: Q92 skip vs 9.36% lossless potential; Q95 legacy 27.63% lossy vs 10.53% exact lossless; AI 3% threshold accepted. Synthetic noise not representative library; zero reclaimed bytes. Current adapter reuses original classification and protection but narrow new validator accepts less than baseline. Raw archive not published; local tests not in public CI; INT did not rerun tests this round. Adapter has no Android run. No production change to thresholds or replacement.

## Next practical round
- INT approves optional one-file preview on owner-selected disposable COPY of a non-Motion ordinary JPEG, preferably <=10MB and <=16MP, using already phone-tested standalone preview at pinned merged commit below. Source read-only, output exclusive in new scratch; narrow metadata rejection expected on many real camera images. No scan/overwrite/delete, send aggregate result only. This is not baseline adapter execution. No new diagnostic round. Main foundation CI post-merge status to verify; no dependency on foundation for this unchanged non-destructive preview.
- CORE #25: broaden lossless preview just enough to handle common ordinary real-photo EXIF/ICC and baseline-supported formats while preserving raw marker payloads/interpretation and exact coefficient/pixel validation; reuse baseline special_jpeg where practical, no wholesale parser rewrite. Aim for concrete before/after on synthetic camera-like metadata, not broad unknown APP/Motion/HDR support. Provide a small manual batch opportunity preview design (bounded chosen folder, no original changes) reusing existing discovery/protection; report candidates and potential bytes, no full framework. Consider 5% trial lossless threshold (owner decision pending; existing defaults unchanged). In parallel design simple same-directory validated atomic replacement/recovery on disposable fixtures only using baseline worker pattern, final full-content verification, stop other optimizer jobs, handle interruption; document residual external writer race. No real-media overwrite and no weakening C03/F08 until explicit owner/INT decision.
- QA #26: independently exercise new ordinary metadata fixtures and practical refusal/no savings, confirm baseline behavior; review disposable replacement design and identify only realistic data-loss risks. Keep it small. No additional device diagnostic project. Coordinate with CORE, two PR limit.
- Owner decision requested: practical manual in-place workflow (stop watcher/children and avoid edits/sync while running; verify complete source immediately before atomic replacement, candidate validated, minimal recovery; remaining noncooperating writer race cannot be excluded) versus strict writer exclusion/export-only. Recommend practical manual contract for bounded, tested lossless release; no deployment/authority change until explicitly accepted and implemented/tested. Keep Motion/protected media excluded and no repeat lossy pass. Continue baseline video unchanged; next focus after photo milestone. No AutoDev, source publication/license decision or production writes.

## Optional owner preview
Make a disposable copy yourself first, choose small ordinary JPEG, paste absolute path without quotes at prompt. Do not select Motion Photo or original. Output remains separate; no storage reclaimed. Report JSON only; if refused, no retry loop.
```sh
(
  read -r -p "Path to a disposable JPEG copy: " photo
  test -n "$photo" && test -f "$photo" || exit 1
  work=$(mktemp -d "$HOME/amber-real-preview.XXXXXX") || exit 1
  cd "$work" || exit 1
  base=https://raw.githubusercontent.com/LPStruiksma/amber/68746a60d379b5daeea86079e7acdb1a923bc4ec/tools
  for f in jpeg_preview.py jpeg_demo_coefficients.c jpeg_compare.c; do
    curl -fsSL "$base/$f" -o "$f" || exit 1
  done
  out=$(mktemp -d /storage/emulated/0/AMBER-preview.XXXXXX) || exit 1
  python jpeg_preview.py "$photo" "$out/optimized.jpg" --disposable
)
```
