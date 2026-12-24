"""Real quality numbers per book type: word recall against an embedded text layer where one exists,
otherwise agreement between two independent readings (200 dpi vs 300 dpi) plus noise indicators.

  python scripts/quality_report.py --book "id=url" --book "id2=url2" --pages 4 --out docs/quality.md

A book id is looked up in the release tags (`ocr-v1-sNN`) for its published `<id>.jsonl.gz`;
pass `--jsonl id=path` to use a local file instead.
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ocr.book import extract_text_layer, pdf_page_count, _layer_page_ok
from ocr.quality import cer, word_recall
from ocr.util import ARABIC_RE, arabic_share, download, norm_ar

API = "https://api.github.com/repos/{repo}/releases?per_page=30"
TOKEN_RE = re.compile(r"\S+")


def find_jsonl(repo: str, book_id: str, dest: Path) -> Path | None:
    try:
        rels = json.load(urllib.request.urlopen(API.format(repo=repo), timeout=30))
    except Exception as exc:
        print("release lookup failed:", exc, file=sys.stderr)
        return None
    for rel in rels:
        for a in rel.get("assets", []):
            if a["name"] == f"{book_id}.jsonl.gz":
                return download(a["browser_download_url"], dest)
    return None


def noise(text: str) -> dict:
    toks = [t for t in text.split() if any(c.isalnum() for c in t)]
    if not toks:
        return {"tokens": 0, "short": 1.0, "latin_inside": 0.0}
    short = sum(1 for t in toks if len(t) <= 2) / len(toks)
    latin = sum(1 for t in toks if re.search(r"[A-Za-z]", t) and ARABIC_RE.search(t)) / len(toks)
    return {"tokens": len(toks), "short": round(short, 3), "latin_inside": round(latin, 3)}


def second_reading(pdf: Path, pages: list[int], outdir: Path) -> dict[int, str]:
    """OCR the same pages at 300 dpi (independent of the 200 dpi pass) for the agreement metric."""
    import subprocess

    outdir.mkdir(parents=True, exist_ok=True)
    code = (
        "import waraqa.book.source as s; s.DPI=300; s.MAX_SIDE=3300\n"
        "from waraqa.cli import main\n"
        f"raise SystemExit(main(['{pdf}','-o','{outdir}','--workers','1','--pages','"
        + ",".join(str(p) for p in pages) + "']))"
    )
    subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True)
    out: dict[int, str] = {}
    jsonl = outdir / "book.jsonl"
    if jsonl.exists():
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                out[int(rec["page"])] = rec.get("text") or ""
    return out


def measure(pdf: Path, texts: dict[int, str], pages: int, work: Path) -> dict:
    available = sorted(texts)
    if not available:
        return {"method": "none", "pages": 0}
    step = max(1, len(available) // pages)
    wanted = available[::step][:pages] or available[:pages]
    layer = extract_text_layer(pdf, wanted)
    good = [p for p in wanted if _layer_page_ok(layer.get(p, ""))]
    # A layer that is itself a bad OCR pass is not ground truth: judge it before trusting it.
    def layer_is_clean(p: int) -> bool:
        toks = layer.get(p, "").split()
        if len(toks) < 20:
            return False
        short = sum(1 for t in toks if len(t) <= 2) / len(toks)
        return short <= 0.2

    clean = [p for p in good if layer_is_clean(p)]
    has_layer = len(clean) >= max(1, len(wanted) // 2)
    rows = []
    if has_layer:
        for p in clean:
            truth = layer.get(p, "")
            rows.append({"page": p, "recall": round(word_recall(texts[p], truth), 3),
                         "cer": round(cer(texts[p], truth), 3), **noise(texts[p])})
        return {"method": "text_layer", "pages": len(rows), "layer_reliable": True,
                "recall": round(sum(r["recall"] for r in rows) / len(rows), 3) if rows else None,
                "cer": round(sum(r["cer"] for r in rows) / len(rows), 3) if rows else None,
                "rows": rows}
    second = second_reading(pdf, wanted, work / "300dpi")
    rows = []
    for p in wanted:
        if p not in second:
            continue
        a, b = texts[p], second[p]
        agree = min(word_recall(a, b), word_recall(b, a))
        rows.append({"page": p, "agreement": round(agree, 3), **noise(a)})
    return {"method": "two_readings", "pages": len(rows),
            "agreement": round(sum(r["agreement"] for r in rows) / len(rows), 3) if rows else None,
            "short_tokens": round(sum(r["short"] for r in rows) / len(rows), 3) if rows else None,
            "rows": rows}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", action="append", default=[], help="id=url (repeatable)")
    ap.add_argument("--jsonl", action="append", default=[], help="id=path to a local .jsonl.gz")
    ap.add_argument("--repo", default="Mustafa7310/asfar-ocr")
    ap.add_argument("--pages", type=int, default=4)
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    work = Path(tempfile.mkdtemp(prefix="qr-"))
    local = dict(x.split("=", 1) for x in args.jsonl)
    results = []
    for spec in args.book:
        book_id, url = spec.split("=", 1)
        pdf = Path(url) if Path(url).exists() else download(url, work / f"{book_id}.pdf")
        if book_id in local:
            jsonl = Path(local[book_id])
        else:
            jsonl = find_jsonl(args.repo, book_id, work / f"{book_id}.jsonl.gz")
        if not jsonl or not jsonl.exists():
            print(f"{book_id}: no published text yet, skipped")
            continue
        texts = {r["p"]: r["t"] for r in (json.loads(l) for l in gzip.open(jsonl, "rt", encoding="utf-8"))}
        res = measure(pdf, texts, args.pages, work)
        res.update(book=book_id, url=url)
        results.append(res)
        key = "recall" if res["method"] == "text_layer" else "agreement"
        print(f"{book_id}: {res['method']} {res.get(key)} over {res['pages']} pages", flush=True)

    if args.out and results:
        lines = ["# Quality, measured on real books", "",
                 "| book | method | pages | number | short tokens |", "|---|---|---|---|---|"]
        for r in results:
            key = "recall" if r["method"] == "text_layer" else "agreement"
            lines.append(f"| `{r['book']}` | {r['method']} | {r['pages']} | {key} {r.get(key)} | {r.get('short_tokens', '')} |")
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
        Path(args.out).with_suffix(".json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
        print("wrote", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
