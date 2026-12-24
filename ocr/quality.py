"""Measure OCR quality against a page's embedded text layer (word recall + character error rate)."""
from __future__ import annotations

import gzip
import json
from collections import Counter
from pathlib import Path

from .book import extract_text_layer, pdf_page_count
from .util import norm_ar


def _words(text: str) -> list[str]:
    return [w for w in norm_ar(text).split() if w]


def word_recall(ocr_text: str, truth_text: str) -> float:
    """Share of ground-truth words present in the OCR output (multiset, so repeats count)."""
    truth = Counter(_words(truth_text))
    got = Counter(_words(ocr_text))
    total = sum(truth.values())
    if total == 0:
        return 0.0
    hit = sum(min(c, got.get(w, 0)) for w, c in truth.items())
    return hit / total


def cer(ocr_text: str, truth_text: str) -> float:
    """Character error rate (Levenshtein / len(truth)) on normalised text."""
    a = norm_ar(ocr_text)
    b = norm_ar(truth_text)
    if not b:
        return 1.0
    prev = list(range(len(a) + 1))
    for i, cb in enumerate(b, 1):
        cur = [i]
        for j, ca in enumerate(a, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] / max(1, len(b))


def compare(pdf: Path, jsonl_gz: Path, pages: int = 6) -> dict:
    got: dict[int, str] = {}
    with gzip.open(jsonl_gz, "rt", encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            got[rec["p"]] = rec["t"]
    wanted = sorted(got)[:pages] if pages else sorted(got)
    truth = extract_text_layer(pdf, wanted)
    rows = []
    for p in wanted:
        if p not in got:
            continue
        t = truth.get(p, "")
        if len(t) < 80:
            continue
        rows.append({
            "page": p,
            "recall": round(word_recall(got[p], t), 3),
            "cer": round(cer(got[p], t), 3),
            "ocr_chars": len(got[p]),
            "truth_chars": len(t),
        })
    if not rows:
        return {"pages_compared": 0, "note": "no page had a usable text layer"}
    return {
        "pages_compared": len(rows),
        "word_recall_mean": round(sum(r["recall"] for r in rows) / len(rows), 3),
        "cer_mean": round(sum(r["cer"] for r in rows) / len(rows), 3),
        "rows": rows,
    }
