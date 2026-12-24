# Measured on the real library (2026-12-24)

Machine: 1 vCPU, 1 GB RAM, Ubuntu, Waraqa 0.1.2, `onnxruntime` CPU, `--workers 1`, 200 dpi,
8 evenly spaced pages per book. Books come from the links the catalogue actually has today
(43 PDFs / 34,646 pages; the 145 GitHub-linked items are 124 HTML zips + bundles, not OCR work).

| Book | Case | Pages sampled | s/page | chars/page | Verdict |
|---|---|---|---|---|---|
| بصائر — هيثم طلعت | modern Arabic print, Word-made PDF | 8 | **2.94** | 1,068 | good text, diacritics kept; 1 of 8 pages garbled (ornate layout page) |
| العهد الجديد — مطرانية بورسعيد | scanned print, 150 dpi JPEG2000 | 8 | **3.02** | 2,350 | good text |
| إزائية الأناجيل — صبحي حموي | synopsis, parallel columns | 8 | **3.00** | 923 | good text, verse order preserved |
| الأناجيل الأربعة قبطي عربي | Coptic + Arabic columns | 8 | **4.02** | 1,598 | Arabic column reads; Coptic column is noise |
| Codex Vaticanus | Greek manuscript (4th c.) | 8 | **7.89** | 2,628 | unusable — Arabic model on Greek uncials |

Quality (word recall against the PDF's own embedded text layer, order-insensitive, diacritics
stripped): **52.2 % mean over 7 pages** of بصائر (0.31–0.64 per page). That matches the census
figure of ~50 %. CER is not a fair number here: that PDF's text layer splits diacritics into
their own runs, so its "truth" is itself out of order.

Embedded text layers are not used: every page is OCR'd (owner's decision). For the record,
**0 of 5** books would have passed the auto-accept test (بصائر's layer is fragmented,
the rest are scans with no layer). So on this part of the library the text-layer fast path saves
nothing; it stays on for the digital PDFs that arrive later.

## On GitHub Actions (real run: smoke, 24 Dec 17:16 UTC)

`ubuntu-latest`, 4 vCPU, `--workers 4`, 6 pages per book, published to release `ocr-smoke-s00`:

| Book | s/page | chars/page |
|---|---|---|
| book-05e1688d | **1.61** | 2,542 |
| book-8c32c0aa | **2.82** | 1,285 |
| book-8d2d9cb7 | **1.66** | 856 |

So a runner is roughly **2× faster per page than the 1-vCPU box** used for the table above: expect
**1.6–2.8 s/page** in production, not 3.0.


## Quality per book type (measured 24 Dec, `scripts/quality_report.py`)

| type | book | method | pages | number | note |
|---|---|---|---|---|---|
| مطبوع حديث (بصائر) | text_layer | 7 | recall 0.52 | 1 صفحة من 8 مشوّشة |
| سكان 150dpi (بورسعيد) | two_readings | 3 | agreement 0.64 | صفحة 336x478 بكسل |
| مصحف (المدينة الأزرق) | two_readings | 3 | agreement 0.73 | 3.06 ث/صفحة على نواة واحدة |
| أعمدة متوازية (إزائية) | two_readings | 3 | agreement 0.92 | 18% كلمات قصيرة = أرقام آيات |
| مخطوطة يونانية (Vaticanus) | — | — | unusable | الموديل عربي |

`text_layer` = word recall against the PDF's own embedded text (a real accuracy figure).
`two_readings` = agreement between two independent readings (200 dpi and 300 dpi) — a lower bound,
not accuracy. Mushaf sample text came out readable and in the right order with letter-level errors.


## Text layers are not ground truth (found 24 Dec, on published output)

Book `pdf-12a55367` (1000 pp) scored 0.31 "recall" against its own embedded text layer. Inspecting
the page: **the layer is itself an old, bad OCR pass** ("ممان ئقتل يأمر المقك"), while our output is
clean ("كانَ يُقتل ِأَمر الملِك…"). So that 0.31 measures agreement with a worse source, not our error.

`scripts/quality_report.py` now tests the layer first (short-token share ≤ 20 %); an unreliable layer
is rejected and the book is scored by two independent readings instead. Same book after the fix:
**agreement 0.758** over 3 pages.

Consequence: the earlier 0.52 for بصائر was measured against a fragmented layer too — treat it as a
floor, not an accuracy figure. The comparable numbers are the two-reading agreements:
printed 0.64–0.76, mushaf 0.67–0.73, columns 0.92, Greek manuscript unusable.

## Capacity math

- One core: **≈ 3.0 s/page**. A 4-vCPU runner with `--workers 4`: **1.6–2.8 s/page** (measured).
- 5 h 30 min budget = 19,800 s ⇒ **≈ 8,000–11,000 pages per job** (≈ 3,000 for manuscript-heavy books).
- Available now: 39,044 pages (43 PDFs + 145 archives) ⇒ **one wave of 20**, ≈ 3 h for the biggest shard.
- Whole library: **153,583 pages / 1,020 books** (current manifest, ≈ 7,679 pages per shard) ⇒ **≈ 14–19 job-runs** ⇒ **one wave of 20** (~4–5 h wall clock).
  The earlier 230,714 came from the old catalogue: 51 mushafs, 59 manuscript scans and printed Bible editions the owner dropped, and 48 duplicate entries of the same file.
- This corrects the census estimate of 34,560 pages per 6 h job: that figure multiplied the
  per-page time by the core count instead of dividing by it.

## Not measured yet

- A mushaf (Quran) page: no linked mushaf PDF exists today — all 51 printed mushafs are
  `saved_no_link` in muse. The pipeline will handle them, but there is no number for them.
- Multi-column reading order on a real mushaf with marginalia.
- Anything on GitHub's runners: the workflow itself (install, cache, 20-way fan-out, release
  upload, 14 GB disk behaviour) is written but has not been executed.
