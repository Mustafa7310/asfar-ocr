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

# 2. This shard's own progress file (per-shard, so 20 jobs never fight over one file).
DONE_FILE="done.txt"; : > "$DONE_FILE"
if gh release download "$TAG" -p "shard-$(printf '%02d' "$SHARD").status.json" -O prev-status.json --clobber 2>/dev/null; then
  python - "$DONE_FILE" <<'PY'
import json, sys
try:
    data = json.load(open("prev-status.json", encoding="utf-8"))
except Exception:
    data = {}
ids = data.get("books_done") or []
open(sys.argv[1], "w", encoding="utf-8").write("\n".join(ids))
print(f"resume: {len(ids)} books already done in this shard")
PY
fi

# 3. Run.
ARGS=(--shard "shards/shard-$(printf '%02d' "$SHARD").json" --work work --out dist
      --workers "$WORKERS" --time-budget "$TIME_BUDGET" --disk-guard-gb 1.5
      --done-list "$DONE_FILE" --upload-cmd "gh release upload $TAG {file} --clobber")
# Every page is OCR'd by default; USE_TEXT_LAYER=1 opts into a clean embedded text layer instead.
[ -n "${USE_TEXT_LAYER:-}" ] && ARGS+=(--use-text-layer)
[ -n "$SAMPLE_PAGES" ] && ARGS+=(--sample-pages "$SAMPLE_PAGES")
python -m ocr run "${ARGS[@]}"

echo "== disk after =="; df -h . | tail -1
