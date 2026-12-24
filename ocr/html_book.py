"""HTML books (the library's 124 zip books): per-page text in the same JSONL shape as OCR.

Those books ship as ``page-NNN.html`` files next to ``book.html`` — the file number is the book's own
page number, so ``{"p": 40, "t": "…"}`` means the same thing it means for a scanned PDF.
"""
from __future__ import annotations

import gzip
import json
import re
import zipfile
from html.parser import HTMLParser
from pathlib import Path

PAGE_RE = re.compile(r"page[-_]?(\d+)\.html?$", re.I)
CHARSET_RE = re.compile(rb"charset\s*=\s*[\"']?\s*([\w\-]+)", re.I)
SKIP = {"script", "style", "head"}


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in SKIP:
            self._skip += 1
        elif tag in ("p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "td"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def decode(raw: bytes) -> str:
    """Decode a page file using its own meta charset (these books are windows-1256, not UTF-8)."""
    m = CHARSET_RE.search(raw[:4096])
    encodings = []
    if m:
        enc = m.group(1).decode("ascii", "ignore").lower()
        encodings.append("cp1256" if enc in ("windows-1256", "cp1256", "arabic") else enc)
    encodings += ["utf-8", "cp1256"]
    for enc in encodings:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def html_to_text(html: str) -> str:
    p = _Text()
    try:
        p.feed(html)
    except Exception:
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()
    text = "".join(p.parts)
    text = text.replace("\u00a0", " ").replace("\ufeff", "")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _reader(src: Path):
    """Return (names, read_bytes) for a zip archive or an unpacked directory."""
    if src.is_dir():
        names = [str(p.relative_to(src)) for p in sorted(src.rglob("*")) if p.is_file()]
        return names, (lambda n: (src / n).read_bytes())
    z = zipfile.ZipFile(src)
    return z.namelist(), z.read


def extract(zip_path: Path, out_jsonl: Path, *, min_chars: int = 20) -> dict:
    """Write ``out_jsonl`` (gzip) with one line per page and return stats. Accepts a zip or a directory."""
    pages: dict[int, str] = {}
    names, read = _reader(zip_path)
    page_files = [(int(PAGE_RE.search(n.replace("\\", "/")).group(1)), n) for n in names if PAGE_RE.search(n.replace("\\", "/"))]
    if page_files:
        for num, name in sorted(page_files):
            try:
                text = html_to_text(decode(read(name)))
            except Exception:
                continue
            if len(text) >= min_chars:
                pages[num] = text
    else:
        # no per-page files: take every HTML document in order, one JSONL line each
        docs = sorted(n for n in names if n.lower().endswith((".html", ".htm")))
        idx = 0
        for name in docs:
            try:
                text = html_to_text(decode(read(name)))
            except Exception:
                continue
            if len(text) >= min_chars:
                idx += 1
                pages[idx] = text
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    chars = 0
    with gzip.open(out_jsonl, "wt", encoding="utf-8", compresslevel=9) as g:
        for p in sorted(pages):
            chars += len(pages[p])
            g.write(json.dumps({"p": p, "t": pages[p]}, ensure_ascii=False) + "\n")
    return {
        "pages_written": len(pages),
        "chars": chars,
        "chars_per_page": round(chars / max(1, len(pages)), 1),
        "output_bytes": out_jsonl.stat().st_size,
    }
