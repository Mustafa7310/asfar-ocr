# Runbook

## First time (repo setup)
1. Repo `Mustafa7310/asfar-ocr`, public. Contents of this folder at the repo root.
2. Settings → Actions → General → Workflow permissions: "Read and write permissions" (the workflow
   also asks for `contents: write` itself).
3. Run **smoke** once (`workflow_dispatch`). Expect ~5 minutes: 3 books × 6 pages, publishes to
   release `ocr-smoke`. If it fails, read the failing step's log before anything else.

## Wave on what is already linked
`ocr` workflow inputs:

| input | value |
|---|---|
| manifest | `manifest/manifest.json` |
| shards | `20` |
| workers | `4` |
| time_budget | `19800` |
| release_tag | `ocr-v1` |
| use_text_layer | empty (OCR every page) |

Resume is **global, not per shard**: the done list is rebuilt from every published `<id>.jsonl.gz`
across all `ocr-vX-sNN` releases plus the `books_done` of every shard status file. A book already
published is skipped even when a new manifest puts it in a different shard.

Mushafs are excluded by decision (owner, 24 Dec): library «المصاحف المطبوعة» (51 books, 32,943 pages)
plus a `^مصحف` title guard. Books *about* the mushaf stay in.

Current catalogue (2026-12-24): **1127 jobs** — 1054 PDFs + 124 EPUBs, 230,657 pages, all links on
GitHub releases (`books-v1/v2/v3`, `books-epub`). Skipped with a reason: 4 exe, 1 chm, 4 with no link.
20 shards, 11,723–11,724 cost each: ≈ 3.3 h per job at the measured 0.955 s/page.
Largest shard ≈ 3.7 k pages ≈ 3.2 h at the measured 3 s/page.

## When muse sends the 872 links
muse links are temporary (~48 h) and big files arrive split.

1. Build a links JSON: `[{"title": "...", "url": "https://...", "pages": 320}, …]`, or for a split
   book `{"title": "...", "parts": ["…part01", "…part02"]}`.
2. `python -m ocr manifest --links links.json --out manifest/manifest-muse.json` (commit it).
3. Dispatch `ocr` with `manifest=manifest/manifest-muse.json`, `release_tag=ocr-v2`, `shards=20`.
   Do it inside the 48 h window; a job re-downloads nothing after a book is published, but a link
   that expired before its job ran must be re-requested from muse.
4. Expect ≈ 230 k pages ⇒ ≈ 35 job-runs ⇒ two waves of 20 (~11 h wall clock). Rerunning the same
   workflow resumes: books already published are skipped.

## Watching progress
Public API, no token needed:
`https://api.github.com/repos/Mustafa7310/asfar-ocr/releases` → assets per tag `ocr-v1-sNN`.
Each book adds `<id>.jsonl.gz` + `<id>.stats.json`; `index.json` on the base release aggregates them.

## Book modes in `stats.json`
`waraqa` (OCR, `{"p","t"}` per page), `html_text` (the book's own `page-NNN.html` files, same JSONL
shape, no OCR), `html_ready` (archive with nothing readable — retried on the next run),
`skipped_rar` / `skipped_unknown` (needs an unpacker, not OCR).

## Reading the output
`<id>.jsonl.gz`, one JSON object per line: `{"p": 12, "t": "نص الصفحة"}` — page numbers are the
PDF's own 1-based page numbers. `stats.json` has pages, chars, seconds per page, empty pages, mode.
