"""Build an OCR work manifest from the Asfar catalog (libraries.json) or a plain links list."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

SLUG_RE = re.compile(r"[^A-Za-z0-9_\-]+")


def slug(text: str, fallback: str = "book") -> str:
    base = SLUG_RE.sub("-", text or "").strip("-")[:60]
    if not base or not re.search(r"[A-Za-z]", base):
        base = fallback
    h = hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:8]
    return f"{base}-{h}"


def from_catalog(catalog: dict, exclude_libraries=(), exclude_title=None) -> dict:
    """Catalogue -> {books: [ocr jobs], skipped: {reason: [ids]}, counts}."""
    books = []
    for lib in catalog.get("libraries", []):
        for b in lib.get("books", []):
            books.append({**b, "_library": lib.get("name")})
    jobs, skipped, excluded = [], {}, []
    import re as _re

    title_re = _re.compile(exclude_title, _re.I) if exclude_title else None
    for b in books:
        if b.get("_library") in exclude_libraries or (title_re and title_re.search(b.get("title") or "")):
            excluded.append({"id": b.get("id"), "title": b.get("title"), "library": b.get("_library")})
            continue
        link = (b.get("link") or "").strip()
        fmt = (b.get("format") or "").lower()
        rec = {
            "catalog_id": b.get("id"),
            "title": b.get("title"),
            "library": b.get("_library"),
            "format": fmt,
            "pages": b.get("pages") or 0,
            "size_mb": b.get("size_mb"),
            "url": link or None,
        }
        if not link:
            skipped.setdefault("no_public_link", []).append(b.get("id"))
            continue
        if fmt == "pdf":
            rec["id"] = slug(b.get("id") or b.get("title") or link)
            rec["kind"] = "pdf_ocr"
            jobs.append(rec)
        elif fmt in ("zip", "rar", "7z", "html", "htm"):
            # archives: the pipeline unpacks them, OCRs any PDF inside, and records HTML-only ones as ready
            rec["id"] = slug(b.get("id") or b.get("title") or link)
            rec["kind"] = "archive"
            rec["pages"] = b.get("pages") or 0
            jobs.append(rec)
        elif fmt == "epub":
            rec["id"] = slug(b.get("id") or b.get("title") or link)
            rec["kind"] = "epub_text"
            jobs.append(rec)
        elif fmt in ("doc", "docx"):
            skipped.setdefault("text_extract_no_ocr", []).append(b.get("id"))
        elif fmt == "exe":
            skipped.setdefault("windows_executable_no_text", []).append(b.get("id"))
        elif fmt == "chm":
            skipped.setdefault("compiled_help_needs_extract", []).append(b.get("id"))
        else:
            skipped.setdefault(f"needs_unpack_{fmt or 'unknown'}", []).append(b.get("id"))
    # one job per file: the catalogue lists some books twice (topic library + author library)
    merged: dict[str, dict] = {}
    for job in jobs:
        key = job.get("url") or "|".join(job.get("parts") or [])
        if key in merged:
            merged[key].setdefault("catalog_ids", [merged[key].get("catalog_id")]).append(job.get("catalog_id"))
            merged[key]["libraries"] = merged[key].get("libraries", [merged[key].get("library")]) + [job.get("library")]
            continue
        merged[key] = job
    jobs = list(merged.values())
    for job in jobs:
        if "catalog_ids" in job:
            job["catalog_ids"] = [c for c in job["catalog_ids"] if c]

    return {
        "schema": 1,
        "source": "catalog",
        "books": sorted(jobs, key=lambda j: -(j.get("pages") or 0)),
        "skipped": {k: v for k, v in skipped.items()},
        "excluded": excluded,
        "counts": {
            "ocr_jobs": len(jobs),
            "ocr_pages": sum(j.get("pages") or 0 for j in jobs),
            "skipped": {k: len(v) for k, v in skipped.items()},
            "excluded": len(excluded),
        },
    }


def from_links(links: list[dict]) -> dict:
    """[{'url','title','pages'?}] -> manifest."""
    jobs = []
    for item in links:
        parts = item.get("parts") or []
        url = item.get("url") or (parts[0] if parts else None)
        if not url:
            continue
        jobs.append({
            "id": item.get("id") or slug(item.get("title") or url),
            "title": item.get("title") or Path(url).name,
            "url": url,
            "parts": item.get("parts"),
            "format": "pdf",
            "pages": item.get("pages") or 0,
            "size_mb": item.get("size_mb"),
            "library": item.get("library"),
            "kind": "pdf_ocr",
        })
    return {"schema": 1, "source": "links", "books": jobs,
            "counts": {"ocr_jobs": len(jobs), "ocr_pages": sum(j.get("pages") or 0 for j in jobs)}}


def load_manifest(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))
