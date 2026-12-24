#!/usr/bin/env bash
# Run one OCR shard on a GitHub Actions runner and publish each book to a Release.
# Env: GH_TOKEN (provided by Actions), RELEASE_TAG, WORKERS, TIME_BUDGET, FORCE_OCR, SAMPLE_PAGES
set -euo pipefail

SHARD="${1:?usage: run_shard.sh <shard-index>}"
BASE_TAG="${RELEASE_TAG:-ocr-v1}"
# One release per shard: GitHub caps a release at 1000 assets, and 1000+ books would hit that.
TAG="${BASE_TAG}-s$(printf '%02d' "$SHARD")"
WORKERS="${WORKERS:-4}"
TIME_BUDGET="${TIME_BUDGET:-19800}"          # 5h30, inside the 6h job cap
SAMPLE_PAGES="${SAMPLE_PAGES:-}"

mkdir -p dist work shards

echo "== disk before =="; df -h . | tail -1

# 1. Release must exist so every job can publish as it goes.
if ! gh release view "$TAG" >/dev/null 2>&1; then
  gh release create "$TAG" --title "OCR text ($TAG)" \
    --notes "Per-book OCR text: <book-id>.jsonl.gz, one JSON object per page {\"p\": page, \"t\": text}." \
    || gh release view "$TAG" >/dev/null   # lost a race with another job: fine
fi

# 2. Done list — GLOBAL, not per shard: a book already published must be skipped even when a new
#    manifest puts it in a different shard. Two sources:
#      a) every published <id>.jsonl.gz across all releases of this tag family
#      b) books_done recorded in any shard status file (covers permanently skipped books)
REPO="${GITHUB_REPOSITORY:-Mustafa7310/asfar-ocr}"
DONE_FILE="done.txt"
mkdir -p .done-status
gh api "repos/$REPO/releases?per_page=100" --paginate --jq '.[].assets[].name' 2>/dev/null \
  | grep -E '\.jsonl\.gz$' | sed 's/\.jsonl\.gz$//' | sort -u > "$DONE_FILE" || : > "$DONE_FILE"
for t in $(gh release list --limit 200 --json tagName -q '.[].tagName' 2>/dev/null | grep "^${BASE_TAG}-s" || true); do
  mkdir -p ".done-status/$t"
  gh release download "$t" -p 'shard-*.status.json' -D ".done-status/$t" --clobber 2>/dev/null || true
done
python - "$DONE_FILE" <<'UNION9X'
import json, pathlib, sys
done = {ln.strip() for ln in pathlib.Path(sys.argv[1]).read_text(encoding="utf-8").splitlines() if ln.strip()}
before = len(done)
for f in pathlib.Path(".done-status").rglob("*.json"):
    try:
        done |= set(json.loads(f.read_text(encoding="utf-8")).get("books_done") or [])
    except Exception:
        pass
pathlib.Path(sys.argv[1]).write_text("\n".join(sorted(done)), encoding="utf-8")
print(f"done list: {len(done)} ids ({len(done) - before} from shard status files)")
UNION9X

# 3. Run.
ARGS=(--shard "shards/shard-$(printf '%02d' "$SHARD").json" --work work --out dist
      --workers "$WORKERS" --time-budget "$TIME_BUDGET" --disk-guard-gb 1.5
      --done-list "$DONE_FILE" --upload-cmd "gh release upload $TAG {file} --clobber")
# Every page is OCR'd by default; USE_TEXT_LAYER=1 opts into a clean embedded text layer instead.
[ -n "${USE_TEXT_LAYER:-}" ] && ARGS+=(--use-text-layer)
[ -n "$SAMPLE_PAGES" ] && ARGS+=(--sample-pages "$SAMPLE_PAGES")
python -m ocr run "${ARGS[@]}"

echo "== disk after =="; df -h . | tail -1
