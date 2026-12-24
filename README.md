# asfar-ocr

OCR خط إنتاج لمكتبة «كتبي» في أسفار: كل كتاب PDF → ملف نص مضغوط، سطر لكل صفحة:

```json
{"p": 12, "t": "نص الصفحة كاملًا…"}
```

المحرك: [Waraqa](https://github.com/ieasybooks/waraqa) (ورقة، Apache-2.0، موديلات ONNX تعمل على المعالج، بلا مفتاح ولا إنترنت بعد التحميل الأول).

## What it does

- **Manifest** from the Asfar catalogue (`libraries.json`) or from a plain links list.
- **Shards** the work into N balanced jobs (default 20) for GitHub Actions.
- **Input shapes**: a single PDF URL, a list of `parts` that are byte-splits of one file (muse splits
  big books into `.part01…`), or an archive (`zip`/`rar`). An archive with PDFs inside is OCR'd from
  the first PDF it holds; an archive of HTML pages is recorded as `html_ready` and needs no OCR.
- **Per book**: download → render every page at 200 dpi (Waraqa's own default) → OCR each page → write
  `<book-id>.jsonl.gz` (`{"p": page, "t": text}`) + `<book-id>.stats.json`.
- **Every page is OCR'd** (the owner's decision: the books are treated as images). A clean embedded
  text layer can be trusted instead with the opt-in flag `--use-text-layer`, off by default.
- **Resumable**: a rerun skips books already published. Time budget and disk guard stop a job
  cleanly before the runner kills it.
- **Publishes** each finished book straight to a GitHub Release (`gh release upload`), one release
  per shard, so a crashed job never loses work and the 1000-asset-per-release cap is never hit.

## Commands

```bash
pip install -r requirements.txt

# 1. manifest from the catalogue snapshot
python -m ocr manifest --catalog data/catalog-2026-12-22.json --out manifest/manifest.json

# 2. split into 20 jobs
python -m ocr shard --manifest manifest/manifest.json --shards 20 --outdir shards

# 3. run one job locally (or on a runner)
python -m ocr run --shard shards/shard-00.json --work work --out dist --workers 4 \
    --time-budget 19800 --upload-cmd 'gh release upload ocr-v1-s00 {file} --clobber'

# 4. aggregate what a run produced
python -m ocr report --dist dist --out dist/index.json

# turn a dumped message file (muse batch) into a verified manifest: downloads every file,
# checks size and sha256, drops mismatches with a reason, groups .part01/.part02 into one book
python scripts/muse_batch.py --text /tmp/batch-01.json --out manifest/batch-01.json --verify

# quality: word recall vs an embedded text layer, or agreement between two readings (200/300 dpi)
python scripts/quality_report.py --book "id=url" --pages 4 --out docs/quality.md

# quality check: word recall of one book against its own embedded text layer
python -m ocr quality --pdf book.pdf --jsonl dist/<id>.jsonl.gz --pages 8
```

## GitHub Actions

`.github/workflows/ocr.yml` — `workflow_dispatch` with: manifest, shards (20), workers (4),
time budget (19800 s), `force_ocr`, `sample_pages`, `release_tag`.

Each job: `ubuntu-latest` (4 vCPU / 16 GB, 6 h ceiling), `timeout-minutes: 350`, models cached
(`~/.cache/huggingface`, 215 MB), `max-parallel: 20`, `fail-fast: false`. Output → Releases, never
artifacts (artifact storage is capped at 500 MB).

`smoke.yml` — 3 books × 6 pages, one job, ~5 minutes: proves the pipeline end to end before a wave.

## Costs and limits

- Public repo ⇒ GitHub-hosted minutes are free, no card, no secrets beyond the automatic
  `GITHUB_TOKEN`. `permissions: contents: write` is all the workflow asks for.
- Disk: a job holds one PDF at a time (largest in the catalogue: 542 MB) plus transient page
  images; page images are deleted per book, and the guard refuses a book when free space is under
  1.5 GB + 2.5 × the file size.
- Output size: ≈ 0.8–1.5 KB per page compressed ⇒ the whole library (**1,019 books / 153,169 pages**) ≈ 120–230 MB.
  (An earlier figure of 230,714 pages was the old catalogue: it counted 51 mushafs, 60 manuscript scans and
  printed Bible editions the owner later dropped, and 48 duplicate entries of the same file. The current
  manifest is the number above.)

## Measured

See [docs/MEASURED.md](docs/MEASURED.md): real timings per page and real quality numbers on five
books of the actual library, plus the capacity math that sets the shard count.

## Licence

Pipeline code: MIT. Waraqa models and runtime: Apache-2.0 (ieasybooks). Book texts belong to
whoever owns the books; this repo ships no book text.
