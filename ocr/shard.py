"""Split a manifest into N balanced shards (one GitHub Actions job each)."""
from __future__ import annotations

from .manifest import load_manifest


def cost(book: dict) -> int:
    """Pages when known; otherwise a conservative guess so unknown-length books do not pile up."""
    pages = book.get("pages") or 0
    if pages:
        return pages
    if book.get("kind") == "epub_text" or (book.get("format") or "").lower() == "epub":
        return 5  # text extraction, seconds per book
    size = book.get("size_mb") or 0
    return max(60, int(size * 10))  # booklet of unknown length: 10 pages per MB, at least 60


def split(manifest: dict, shards: int, max_pages: int | None = None) -> list[dict]:
    """Greedy longest-processing-time balancing on estimated cost; deterministic."""
    books = sorted(manifest["books"], key=lambda b: (-cost(b), b["id"]))
    bins: list[dict] = [{"shard": i, "books": [], "pages": 0, "cost": 0} for i in range(shards)]
    for b in books:
        pages = b.get("pages") or 0
        c = cost(b)
        if max_pages:
            room = [x for x in bins if x["cost"] + c <= max_pages]
            target = min(room or bins, key=lambda x: (x["cost"], len(x["books"]), x["shard"]))
        else:
            target = min(bins, key=lambda x: (x["cost"], len(x["books"]), x["shard"]))
        target["books"].append(b)
        target["pages"] += pages
        target["cost"] += c
    out = []
    for x in bins:
        out.append({
            "schema": 1,
            "shard": x["shard"],
            "books": x["books"],
            "pages": x["pages"],
            "cost": x["cost"],
            "max_pages": max_pages,
        })
    return out


def shard_from_file(path, shards, max_pages=None):
    return split(load_manifest(path), shards, max_pages)
