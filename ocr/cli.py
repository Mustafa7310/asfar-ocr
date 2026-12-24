"""asfar-ocr command line.

  manifest  catalog/libraries.json -> manifest.json
  shard     manifest.json -> shards/shard-XX.json (N balanced jobs)
  run       execute one shard (download -> OCR -> JSONL.gz, resumable, time/disk guarded)
  report    aggregate the stats a run wrote
  quality   word recall / CER of one book against its embedded text layer
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .book import process_book
from .manifest import from_catalog, from_links, load_manifest, slug
from .shard import split
from .util import free_gb, log, read_json, write_json

DEFAULT_SEC_PER_PAGE = 3.5  # conservative wall-clock per page with 4 workers on 4 vCPU


def cmd_manifest(args) -> int:
    if args.links:
        links = json.loads(Path(args.links).read_text(encoding="utf-8"))
        man = from_links(links)
    else:
        man = from_catalog(json.loads(Path(args.catalog).read_text(encoding="utf-8")),
                           exclude_libraries=args.exclude_library or (),
                           exclude_title=args.exclude_title)
    write_json(Path(args.out), man)
    log(f"manifest: {man['counts']}")
    return 0


def cmd_shard(args) -> int:
    man = load_manifest(args.manifest)
    shards = split(man, args.shards, args.max_pages)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    for s in shards:
        write_json(outdir / f"shard-{s['shard']:02d}.json", s)
    log(f"{len(shards)} shards; pages per shard: {[s['pages'] for s in shards]}")
    return 0


def _upload(cmd_template: str, file: Path) -> bool:
    if not cmd_template or not file.exists():
        return True
    cmd = cmd_template.replace("{file}", str(file))
    proc = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if proc.returncode != 0:
        log(f"  upload failed ({file.name}): {proc.stderr[-500:]}")
        return False
    return True


def cmd_run(args) -> int:
    shard = load_manifest(args.shard)
    work = Path(args.work)
    out = Path(args.out)
    work.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    done_ids = set()
    if args.done_list and Path(args.done_list).exists():
        done_ids = {x.strip() for x in Path(args.done_list).read_text(encoding="utf-8").splitlines() if x.strip()}
    t0 = time.time()
    budget = args.time_budget
    sec_per_page = args.sec_per_page or DEFAULT_SEC_PER_PAGE
    stats_rows, errors, done, skipped, too_big = [], [], [], [], []
    for job in shard["books"]:
        if job["id"] in done_ids or (out / f"{job['id']}.jsonl.gz").exists():
            done.append(job["id"])
            continue
        pages = job.get("pages") or 0
        if args.sample_pages:
            pages = min(pages or args.sample_pages, args.sample_pages)
        est = (pages or 300) * sec_per_page + 60
        elapsed = time.time() - t0
        if est > budget:
            # Never silently starve a book: a book bigger than a whole job budget is reported, not skipped.
            too_big.append(job["id"])
            log(f"  TOO BIG {job['id']}: est {est/3600:.1f} h > job budget {budget/3600:.1f} h — needs page-range splitting")
            continue
        if elapsed + est > budget:
            skipped.append(job["id"])
            log(f"  skip {job['id']} (est {est/60:.0f} min, {((budget-elapsed)/60):.0f} min left)")
            continue
        if free_gb(work) < args.disk_guard_gb + (job.get("size_mb") or 300) * 2.5 / 1000:
            skipped.append(job["id"])
            log(f"  skip {job['id']} (disk guard: {free_gb(work):.1f} GB free)")
            continue
        if args.limit_books and len(stats_rows) >= args.limit_books:
            skipped.append(job["id"])
            continue
        log(f"book {job['id']} ({pages or '?'} pages) {job.get('title')}")
        try:
            st = process_book(
                job, work=work, out=out, workers=args.workers,
                force_ocr=not args.use_text_layer, sample_pages=args.sample_pages, keep_pdf=args.keep_pdf,
            )
        except Exception as exc:  # one bad book must not kill the shard
            log(f"  ERROR {job['id']}: {exc}")
            errors.append({"id": job["id"], "error": str(exc)[:500]})
            continue
        stats_rows.append(st)
        if st.get("mode") == "html_ready":
            # no text produced: keep it out of the done list so a later run with a text extractor retries it
            skipped.append(job["id"])
        else:
            done.append(job["id"])
        if st.get("seconds_per_page") and st["mode"] == "waraqa":
            measured = [r["seconds_per_page"] for r in stats_rows if r["mode"] == "waraqa"]
            sec_per_page = max(1.0, sum(measured) / len(measured))
        _upload(args.upload_cmd, out / f"{job['id']}.jsonl.gz")
        _upload(args.upload_cmd, out / f"{job['id']}.stats.json")
        if not args.keep_pdf:
            shutil.rmtree(work / f"{job['id']}.wq", ignore_errors=True)
    status = {
        "shard": shard.get("shard"),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_seconds": round(time.time() - t0, 1),
        "books_done": done,
        "books_skipped": skipped,
        "books_too_big": too_big,
        "errors": errors,
        "pages_done": sum(r.get("pages_written", 0) for r in stats_rows),
        "chars": sum(r.get("chars", 0) for r in stats_rows),
    }
    write_json(out / f"shard-{shard.get('shard', 0):02d}.status.json", status)
    _upload(args.upload_cmd, out / f"shard-{shard.get('shard', 0):02d}.status.json")
    log(f"shard done: {len(done)} books, {status['pages_done']} pages, "
        f"{len(skipped)} skipped, {len(errors)} errors, {status['elapsed_seconds']/60:.0f} min")
    # A book that fails is recorded in the status file and retried next run; the shard itself did its
    # job, so the job must not be marked failed (51 good books are not a failed job).
    if errors and args.fail_on_book_error:
        return 1
    return 0


def cmd_report(args) -> int:
    rows = []
    for p in sorted(Path(args.dist).glob("*.stats.json")):
        try:
            rows.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            pass
    if not rows:
        log("no stats found")
        return 1
    wq = [r for r in rows if r.get("mode") == "waraqa"]
    tl = [r for r in rows if r.get("mode") == "text_layer"]
    def agg(xs, key):
        v = [r[key] for r in xs if r.get(key) is not None]
        return round(sum(v) / len(v), 3) if v else None
    summary = {
        "books": len(rows),
        "pages": sum(r.get("pages_written", 0) for r in rows),
        "chars": sum(r.get("chars", 0) for r in rows),
        "output_mb": round(sum(r.get("output_bytes", 0) for r in rows) / 1e6, 2),
        "ocr_books": len(wq),
        "ocr_seconds_per_page_mean": agg(wq, "seconds_per_page"),
        "ocr_seconds_per_page_max": max([r.get("seconds_per_page", 0) for r in wq], default=None),
        "text_layer_books": len(tl),
        "text_layer_seconds_per_page_mean": agg(tl, "seconds_per_page"),
        "empty_page_share": round(sum(r.get("empty_pages", 0) for r in rows) / max(1, sum(r.get("pages_written", 0) for r in rows)), 3),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if args.out:
        write_json(Path(args.out), {"summary": summary, "books": rows})
    return 0


def cmd_quality(args) -> int:
    from .quality import compare
    res = compare(Path(args.pdf), Path(args.jsonl), args.pages)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    if args.out:
        write_json(Path(args.out), res)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="asfar-ocr", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("manifest", help="catalog/libraries.json -> manifest.json")
    m.add_argument("--catalog")
    m.add_argument("--links", help="JSON list of {url,title,pages} instead of the catalog")
    m.add_argument("--exclude-library", action="append", default=[],
                   help="Skip books in this library name (repeatable)")
    m.add_argument("--exclude-title", default=None, help="Skip books whose title matches this regex")
    m.add_argument("--out", required=True)
    m.set_defaults(func=cmd_manifest)

    s = sub.add_parser("shard", help="manifest -> N balanced shards")
    s.add_argument("--manifest", required=True)
    s.add_argument("--shards", type=int, default=20)
    s.add_argument("--max-pages", type=int, default=None)
    s.add_argument("--outdir", required=True)
    s.set_defaults(func=cmd_shard)

    r = sub.add_parser("run", help="run one shard")
    r.add_argument("--shard", required=True)
    r.add_argument("--work", default="/work")
    r.add_argument("--out", default="dist")
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--time-budget", type=int, default=5 * 3600 + 30 * 60)
    r.add_argument("--disk-guard-gb", type=float, default=1.5)
    r.add_argument("--sec-per-page", type=float, default=None)
    r.add_argument("--use-text-layer", action="store_true",
                   help="OPT-IN: use a clean embedded text layer instead of OCR (off by default: every page is OCR'd)")
    r.add_argument("--sample-pages", type=int, default=None, help="only K evenly spaced pages per book (testing)")
    r.add_argument("--keep-pdf", action="store_true")
    r.add_argument("--limit-books", type=int, default=None)
    r.add_argument("--done-list", default=None)
    r.add_argument("--upload-cmd", default=None, help="shell template run after each book, {file} replaced")
    r.add_argument("--fail-on-book-error", action="store_true",
                   help="exit non-zero if any single book failed (default: only a shard-level crash fails)")
    r.set_defaults(func=cmd_run)

    p = sub.add_parser("report", help="aggregate dist/*.stats.json")
    p.add_argument("--dist", default="dist")
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_report)

    q = sub.add_parser("quality", help="word recall vs embedded text layer")
    q.add_argument("--pdf", required=True)
    q.add_argument("--jsonl", required=True)
    q.add_argument("--pages", type=int, default=6)
    q.add_argument("--out", default=None)
    q.set_defaults(func=cmd_quality)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
