# F11a — Initial regression matrix
Design only; no tests executed yet. Use generated fixtures, never personal files. Every rejection asserts source SHA256 unchanged. Every acceptance asserts expected dimensions, metadata, decoding and savings; lossless cases additionally assert coefficients or rendered pixels.

| Fixture | Expected behavior |
|---|---|
| Ordinary baseline/progressive RGB JPEG | Eligible subject to policy |
| Adobe APP14 RGB transform 1, flags c000 and 4000 | Eligible with validated color and metadata |
| CMYK APP14 transform 2 | Protected |
| APP13 | Preserve exact bytes when permitted |
| Unknown APP or JPEG trailer | Protected |
| Synthetic SEF or Motion Photo marker | Protected; not a substitute for real device fixture |
| MPF and HDR gain map | Protected |
| PNG RGB/RGBA, redundant alpha | Identical rendered pixels |
| PNG 16-bit and unknown trailer | Protected under legacy policy |
| Recognized AI PNG trailer | Preserve exact bytes and validate structure |
| GIF disposal, timing, transparency, loop | Identical rendered animation and timing |
| H264 ordinary MP4 | Eligible only under existing policy |
| HEVC, HDR, unusual streams | Protected |
| Variable frame rate, audio | Preserve timing and audio or reject |
| Timeout, low space, corrupt candidate | Source unchanged |
| Concurrent edit, competing process | Reject or serialize |
| Interrupt before/after rename | Recover consistent file and ledger |
| Rename/move of optimized file | No repeat lossy encode |

Next: bind expected outcomes to audited legacy code, implement generators and tests, then run in CI. Physical Samsung Gallery checks remain separate.
