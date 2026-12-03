# Integration status — INT 016
Working single-file candidate preview #36/#37 merged c9750d85/f320ce15. INT reviewed complete diffs and matched all five implementation/test blobs plus existing demo helper to QA evidence. Independent QA actual 11/11 methods pass, including changed coefficient/metadata, unknown tail, existing output and no savings controls. CORE 53,475 -> 43,387 bytes (-18.86%); QA independent 5,325 -> 4,044 (-24.06%); exact decoded samples, represented coefficients and supported metadata equal. Both originals retained, zero actual reclaimed storage. Main foundation CI run 47229418601 success; preview tests not in foundation CI. INT did not rerun JPEG tests locally this round. Same underlying libjpeg implementation for encoder fallback and comparator; jpegtran path not exercised. Strict narrow JFIF/flat EXIF subset, 32 MiB/16M pixels, no general metadata or real-media approval. Partial output possible if interrupted. No production replacement or C03/F08 change.

Owner's prior anchored and O_PATH directory observations completed successfully (partial by design). INT approves first synthetic-only shared-storage JPEG preview using newly generated tiny fixture and exclusive output, pinned f320ce1598a23be33226dfcc9628ca2a4a07d4bf. Private compiler staging; controlled newly created scratch; normal Termux, stop on missing dependencies/error. No existing files modified, no photo library scan. This tests actual file read/create and codec availability; does not establish anchored production identity or durability, no separate fsync claims. Owner command below. Actual phone result succeeded; see owner evidence below. Do not install compiler blindly if storage constrained; report missing dependency first. Existing Pillow likely available, not confirmed.

## Next practical round
- INT review owner actual preview result. Discuss practical manual in-place risk contract versus export in plain language before authorizing real-media writes. Keep C03/F08 gate until explicit decision.
- CORE #25: baseline-first targeted integration prototype, using exact AMBER_baseline.zip photo_storage_optimizer_v7.py and service variant, not another rewrite. INT reopened archive: optimize_worker calls special_jpeg, checks RGB/L, APP14, has_q92 then Pillow Q92/keep subsampling/optimize and metadata validation; optipng/gifsicle paths already present. Design/implement minimal disposable candidate path or adapter adding lossless-first before has_q92 (never add a lossy pass to unknown lineage), preserve baseline protection/threshold/CLI behavior, broaden validated ordinary metadata only where supported, keep PNG/GIF/video untouched. Make measurable comparison to existing Q92 optimize=True on same synthetic/disposable input, including no-savings already-optimized controls. No production overwrite. Avoid publishing raw baseline without privacy/provenance/license approval. If actual archive unavailable, use audited source and disclose. Focus on useful incremental storage benefit, not architectural compliance.
- QA #26: review baseline-first candidate change, compare sizes and meaningful preservation against actual baseline, keep tests practical. Help resolve any phone codec dependency issue. Next report real results and residual restrictions. No new isolated filesystem diagnostics. CORE/QA may proceed concurrently within two PR limit. No owner-approved real-media processing. Existing video workflow H264->HEVC CRF20 medium/audio copy via ffmpeg confirmed from archive; retain and improve after photo milestone. No production changes or license decision.

## Owner synthetic demo command
```sh
(
  python -c 'from PIL import Image' || exit 1
  command -v cc >/dev/null || { echo 'Missing C compiler'; exit 1; }
  test -f "$PREFIX/include/jpeglib.h" || { echo 'Missing libjpeg headers'; exit 1; }
  work=$(mktemp -d "$HOME/amber-preview.XXXXXX") || exit 1
  cd "$work" || exit 1
  base=https://raw.githubusercontent.com/LPStruiksma/amber/f320ce1598a23be33226dfcc9628ca2a4a07d4bf/tools
  for file in jpeg_demo.py jpeg_preview.py jpeg_demo_coefficients.c jpeg_compare.c; do
    curl -fsSL "$base/$file" -o "$file" || exit 1
  done
  scratch=$(mktemp -d /storage/emulated/0/AMBER-photo.XXXXXX) || exit 1
  python -c 'from pathlib import Path; from jpeg_demo import make_fixture; import sys; make_fixture(Path(sys.argv[1]))' "$scratch/original.jpg" || exit 1
  python jpeg_preview.py "$scratch/original.jpg" "$scratch/optimized.jpg" --disposable
)
```

## Owner physical JPEG result
Owner physical synthetic JPEG preview succeeded: original 53475 bytes, candidate 43387, savings 10088 (18.86%), blocks=18432 coefficients=1179648 equal=yes, exact_pixels=true, supported_metadata_equal=true, actual_reclaimed_bytes=0, disposable_only=true. Matches host demo sizes and coefficient count; no missing dependency reported, backend not reported. This is physical proof of successful synthetic file read/create and candidate codec/validation on owner's normal Termux shared-storage workflow, not broad real-media or in-place replacement approval. Both copies retained. No further diagnostic round required. Next baseline-first comparison/integration remains CORE/QA priority, followed by a representative disposable ordinary-photo preview. INT will discuss realistic manual replacement residual risks before changing C03/F08. No production writes or new user commands in this update.
