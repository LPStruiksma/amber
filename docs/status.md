# Integration status — INT 019
#42/#43 merged 04d4dcc0/29392f93. INT reviewed scanner/canary and all test diffs, verified main source/test/dependency blobs against QA: scanner e53a71b27e919ffac6e1818aa8faab94c8dd9d28; canary 2ba209734be5239437f0d0567aa4d48a3cb022ca; tests ea0f5540ebd610181bcfd5414dbf1e8418561e90, ade282823bfaa0c2c8a81ccac62e523baf3a1589, c82a3740194ddb837655193cd0b0c179da1aec07. Exact local archive reopened and SHA256 verified d08d67c555b1ea0a42943b3380babd4946259150b9395be4b476fa1daa81b264 (38,500 bytes), no public raw source. QA actual 8/8 photo workflow methods pass; mixed synthetic folder measured 2,545 potential bytes under existing 20%/3% thresholds vs 5,090 at trial 5%/3%, both variants, all input/history bytes unchanged, PNG/GIF/video visible but not evaluated. Already optimized/protected controls refused, source change not counted, low-space refusal before codec. QA previously 27/27 JPEG/baseline regressions on unchanged dependencies, not rerun this round. Canary actual generated 27,118 -> 24,573 B: normal replacement, abrupt child exit before/after rename, changed source, changed candidate, rename failure controls passed; ephemeral parent-owned cleanup, not persistent production recovery, no parent-death/power-loss/Android durability or writer exclusion. INT did not independently execute tests. Main foundation CI run 47281526503 completed successfully; not scanner/canary coverage. No production release or actual library reclamation.

## Owner can try now
Optional bounded read-only opportunity scan on selected stable ordinary photo folder, old optimizer and children stopped, no concurrent edits/imports. Download exact private baseline attachment to Downloads (do not publish). No DB reads/writes; no lossy pass or original modification, temporary candidates discarded. Default 100 entries, 50 files, 20 JPEG attempts, 256 MiB eligible input observed, 120s cooperative deadline (in-flight work may exceed), 6MB default threshold and existing AI rules; owner command increases preflight free-space reserve to 256MiB plus 5x input size. Reserve is not hard allocation cap; stop if storage critical, no forced retry. PNG/GIF/video counts only. Earlier phone synthetic narrow preview worked; expanded metadata/scan not yet run on Android. Report aggregate JSON only. No permanent output copies, zero actual reclaimed bytes. Optional phone canary deferred to next usable manual release test rather than more isolated commands.

```sh
(
  archive="$HOME/storage/downloads/AMBER_baseline.zip"
  test -f "$archive" || { echo 'Download AMBER_baseline.zip first'; exit 1; }
  read -r -p "Folder to inspect (absolute path): " folder
  case "$folder" in /storage/emulated/0/*|/sdcard/*) ;; *) echo 'Choose a specific shared-storage photo folder'; exit 1;; esac
  test -d "$folder" || exit 1
  work=$(mktemp -d "$HOME/amber-scan.XXXXXX") || exit 1
  cd "$work" || exit 1
  base=https://raw.githubusercontent.com/LPStruiksma/amber/29392f93ac7f009d903c708d244e6c7a145e77e7/tools
  for f in photo_opportunity.py baseline_jpeg_preview.py jpeg_preview.py jpeg_compare.c jpeg_demo_coefficients.c; do
    curl -fsSL "$base/$f" -o "$f" || exit 1
  done
  mkdir "$work/tmp" || exit 1
  TMPDIR="$work/tmp" python photo_opportunity.py --baseline "$archive" "$folder" --min-free-bytes 268435456
)
```

## Next deliverable
- CORE #25: implement minimal practical lossless-only manual batch replacement prototype confined to generated disposable fixture directory (no general user-media replacement entry point yet). Reuse scanner/adapter and baseline same-dir rename; include durable intent, source/candidate/parent identity, full hash immediately before replace, timestamps/mode preservation, free-space preflight, single manual process lock, straightforward interruption recovery and exactly-once savings accounting, stop on ambiguous state. Demonstrate persistent recovery after actual process exit (not just child observed by live parent). Keep compact, no full framework. Prepare combined owner canary command in new scratch for INT review; do not deploy. Preserve old JPEG/PNG/GIF/video/history behavior; do not claim new lossy generation permission. If useful, add simple read-only scan without archive friction only after review of reuse/provenance; do not publish archive. Prioritize user-visible storage reclamation once approved.
- QA #26: review/test exact disposable batch and real interruption/restart, unchanged source/candidate mismatch, protected/no-savings, free space/rename failure and accounting. Focus on realistic data-loss risks; check actual device scan evidence if provided. Coordinate with CORE, two PR limit. No feature creep.
- INT: owner decision still needed before real media replacement: accept bounded manual lossless workflow with stop all other optimizer jobs, avoid edits/sync, full content check, validated atomic same-dir rename, recovery and no permanent backups; unquantified residual external-writer race remains. Recommend 5% ordinary lossless floor (AI existing 3%, lossy/PNG/GIF/video defaults unchanged). Owner urgency not consent. Do not waive C03/F08 until explicit owner/INT decision and actual implementation/device validation. No real-media rollout, automatic deletion or AutoDev. Existing old manual optimizer is distinct prior working tool with known risks. No new legacy destructive behavior authorized.
