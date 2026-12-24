"""Summarise what the releases actually contain: books, pages, modes, speed, coverage per shard.

  python scripts/published_report.py --repo Mustafa7310/asfar-ocr --tag ocr-v1 --manifest manifest/manifest.json
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

API = "https://api.github.com/repos/{repo}/releases?per_page=100"


def fetch(url: str):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "asfar-ocr"}), timeout=40) as r:
        return json.load(r)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="Mustafa7310/asfar-ocr")
    ap.add_argument("--tag", default="ocr-v1", help="release tag family prefix")
    ap.add_argument("--manifest", default="manifest/manifest.json")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    rels = fetch(API.format(repo=args.repo))
    wanted = [(rel["tag_name"], a["browser_download_url"]) for rel in rels
              if rel["tag_name"].startswith(args.tag)
              for a in rel["assets"] if a["name"].endswith(".stats.json")]

    def one(item):
        tag, url = item
        try:
            return tag, fetch(url)
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=16) as pool:
        stats = [r for r in pool.map(one, wanted) if r]

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    total_pages = sum(b.get("pages") or 0 for b in manifest["books"])
    planned = {b["id"] for b in manifest["books"]}

    pages = sum(s.get("pages_written") or 0 for _, s in stats)
    chars = sum(s.get("chars") or 0 for _, s in stats)
    ocr_secs = sum(s.get("ocr_seconds") or 0 for _, s in stats)
    modes = Counter(s.get("mode") for _, s in stats)
    done = {s["id"] for _, s in stats if s.get("mode") in ("waraqa", "html_text", "epub_text")}
    skipped = {s["id"] for _, s in stats if str(s.get("mode", "")).startswith("skipped")}
    by_shard = defaultdict(lambda: {"books": 0, "pages": 0})
    for tag, s in stats:
        by_shard[tag]["books"] += 1
        by_shard[tag]["pages"] += s.get("pages_written") or 0

    summary = {
        "releases": len({t for t, _ in stats}),
        "books_processed": len(stats),
        "books_with_text": len(done & planned),
        "books_skipped": len(skipped),
        "planned_books": len(planned),
        "pages_written": pages,
        "planned_pages": total_pages,
        "coverage_pct": round(100 * pages / total_pages, 2) if total_pages else None,
        "chars": chars,
        "mean_seconds_per_page": round(ocr_secs / pages, 3) if pages else None,
        "modes": dict(modes),
        "per_shard": {k: v for k, v in sorted(by_shard.items())},
        "remaining_books": len(planned - done - skipped),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
