"""Split a manifest into N balanced shards (one GitHub Actions job each)."""
from __future__ import annotations

from .manifest import load_manifest


def split(manifest: dict, shards: int, max_pages: int | None = None) -> list[dict]:
    """Greedy longest-processing-time balancing on page count; deterministic."""
    books = sorted(manifest["books"], key=lambda b: (-(b.get("pages") or 0), b["id"]))
    bins: list[dict] = [{"shard": i, "books": [], "pages": 0} for i in range(shards)]
    for b in books:
        pages = b.get("pages") or 0
        if max_pages:
            room = [x for x in bins if x["pages"] + pages <= max_pages]
            target = min(room or bins, key=lambda x: (x["pages"], len(x["books"]), x["shard"]))
        else:
            target = min(bins, key=lambda x: (x["pages"], len(x["books"]), x["shard"]))
        target["books"].append(b)
        target["pages"] += pages
    out = []
    for x in bins:
        out.append({
            "schema": 1,
            "shard": x["shard"],
            "books": x["books"],
            "pages": x["pages"],
            "max_pages": max_pages,
        })
    return out


def shard_from_file(path, shards, max_pages=None):
    return split(load_manifest(path), shards, max_pages)
