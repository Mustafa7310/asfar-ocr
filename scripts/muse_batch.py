"""Turn a dumped message file (muse / group chat / observations JSON) into a verified OCR manifest.

The links are read from a FILE, never from a shell line: this script is the only place that touches
them, and it prints counts and filenames, not URLs.

  python scripts/muse_batch.py --text /tmp/pachat.json --out manifest/batch-01.json --verify

Manifest shape (same as `python -m ocr manifest --links`):
  {"schema":1,"source":"muse-batch-01","books":[{"id","title","url"|"parts","pages"?,"bytes","sha256"}],
   "verify":{"checked":n,"ok":n,"failed":[{"name","reason"}]}}
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ocr.manifest import slug  # noqa: E402
from ocr.util import UA, URL_SAFE, free_gb  # noqa: E402

URL_RE = re.compile(r"https?://[^\s<>\"'\]\)]+")
SHA_RE = re.compile(r"\b[a-fA-F0-9]{64}\b")
SIZE_RE = re.compile(r"(\d[\d,\.]*)\s*(GB|MB|KB|bytes?|بايت|ميجا|جيجا|كيلو)", re.I)
PART_RE = re.compile(r"^(.*?)\.part(\d+)$", re.I)
DOC_RE = re.compile(r"([^\s/\\\"']+\.(?:pdf|zip|rar|7z|docx?|epub|html?))", re.I)

SIZE_MULT = {"gb": 1e9, "giga": 1e9, "جيجا": 1e9, "mb": 1e6, "mega": 1e6, "ميجا": 1e6,
             "kb": 1e3, "kilo": 1e3, "كيلو": 1e3, "byte": 1, "bytes": 1, "بايت": 1}


def load_text(path: Path) -> str:
    """Raw file text, or the concatenated message bodies of an observations-sql JSON dump."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    try:
        data = json.loads(raw)
    except Exception:
        return raw
    if isinstance(data, dict) and "rows" in data:
        cols = [c.lower() for c in data.get("columns", [])]
        idx = next((i for i, c in enumerate(cols) if c in ("body", "text", "message")), None)
        parts = []
        for row in data["rows"]:
            cell = row[idx] if idx is not None and idx < len(row) else " ".join(map(str, row))
            parts.append(str(cell))
        return "\n\n".join(parts)
    if isinstance(data, list):
        return "\n\n".join(json.dumps(x, ensure_ascii=False) if not isinstance(x, str) else x for x in data)
    return raw


def _size(text: str) -> int | None:
    for m in SIZE_RE.finditer(text):
        num = float(m.group(1).replace(",", ""))
        unit = m.group(2).lower().rstrip("s")
        mult = SIZE_MULT.get(unit) or SIZE_MULT.get(unit.rstrip("."))
        if mult:
            return int(num * mult)
    return None


def _meta(line: str) -> dict:
    """Filename / size / sha256 carried by one line of the dump."""
    out: dict = {}
    m = DOC_RE.search(line)
    if m:
        out["name"] = m.group(1)
    size = _size(line)
    if size:
        out["bytes"] = size
    sha = SHA_RE.search(line)
    if sha:
        out["sha256"] = sha.group(0).lower()
    return out


def extract(text: str) -> list[dict]:
    """One record per file, with the name/size/sha256 announced near its link.

    Handles the shapes muse/chat dumps come in: a label line above the link, everything on one line,
    blank-line separated blocks, and byte-parts of one file (several links in a row, or one per line).
    A label's filename wins over the name inside the URL.
    """
    records: list[dict] = []
    pending: dict = {}
    open_parts: dict[str, dict] = {}
    for line in text.splitlines():
        urls = [u.rstrip(".,;:)»") for u in URL_RE.findall(line)]
        if not urls:
            if line.strip():
                pending.update(_meta(line))
            else:
                pending = {}
                open_parts = {}
            continue
        inline = _meta(line)
        name = pending.get("name") or inline.get("name")
        size = pending.get("bytes") or inline.get("bytes")
        sha = pending.get("sha256") or inline.get("sha256")
        for u in urls:
            base = urllib.parse.unquote(Path(urllib.parse.urlparse(u).path).name)
            m = PART_RE.match(base)
            if m:
                stem = m.group(1)
                rec = open_parts.get(stem)
                if rec is None:
                    rec = {"name": name or stem, "parts_raw": [], "bytes": size, "sha256": sha}
                    records.append(rec)
                    open_parts[stem] = rec
                rec["parts_raw"].append((int(m.group(2)), u))
            else:
                records.append({"name": name or base, "url": u, "bytes": size, "sha256": sha})
        pending = {}
    for rec in records:
        if "parts_raw" in rec:
            parts = sorted(rec.pop("parts_raw"))
            rec["parts"] = [u for _, u in parts]
            rec["url"] = rec["parts"][0]
    return records


def _stream_hash(url: str, dest: Path) -> tuple[int, str]:
    req = urllib.request.Request(urllib.parse.quote(url, safe=URL_SAFE), headers={"User-Agent": UA})
    h = hashlib.sha256()
    total = 0
    with urllib.request.urlopen(req, timeout=180) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
            f.write(chunk)
    return total, h.hexdigest()


def verify(records: list[dict], tmpdir: Path) -> tuple[list[dict], list[dict]]:
    ok, failed = [], []
    for rec in records:
        urls = rec.get("parts") or [rec["url"]]
        dest = tmpdir / f"verify-{slug(rec['name'])}.bin"
        try:
            if len(urls) == 1:
                size, digest = _stream_hash(urls[0], dest)
            else:
                h = hashlib.sha256()
                size = 0
                for i, u in enumerate(urls, 1):
                    part = tmpdir / f"verify-{slug(rec['name'])}.p{i:02d}"
                    s, _ = _stream_hash(u, part)
                    with open(part, "rb") as f:
                        for chunk in iter(lambda: f.read(1 << 20), b""):
                            h.update(chunk)
                    size += s
                    part.unlink(missing_ok=True)
                digest = h.hexdigest()
        except Exception as exc:
            failed.append({"name": rec["name"], "reason": f"download failed: {exc}"[:300]})
            dest.unlink(missing_ok=True)
            continue
        problems = []
        if rec.get("bytes") and abs(size - rec["bytes"]) > max(2048, rec["bytes"] * 0.002):
            problems.append(f"size {size} != announced {rec['bytes']}")
        if rec.get("sha256") and digest != rec["sha256"]:
            problems.append("sha256 mismatch")
        if size < 2048:
            problems.append(f"too small ({size} bytes)")
        rec["bytes"] = size
        rec["sha256"] = rec["sha256"] or digest
        rec["verified"] = not problems
        dest.unlink(missing_ok=True)
        if problems:
            failed.append({"name": rec["name"], "reason": "; ".join(problems)})
        else:
            ok.append(rec)
    return ok, failed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--text", required=True, help="dumped message file (text or observations-sql JSON)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--source", default="muse-batch")
    ap.add_argument("--verify", action="store_true", help="download every file and check size/sha256")
    ap.add_argument("--min-free-gb", type=float, default=2.0)
    args = ap.parse_args(argv)

    records = extract(load_text(Path(args.text)))
    seen, unique = set(), []
    for rec in records:
        key = rec.get("sha256") or rec.get("url") or "|".join(rec.get("parts") or [])
        if key in seen:
            continue
        seen.add(key)
        unique.append(rec)
    print(f"records found: {len(records)} (unique {len(unique)})", flush=True)

    failed: list[dict] = []
    if args.verify:
        tmpdir = Path(tempfile.mkdtemp(prefix="muse-verify-"))
        if free_gb(tmpdir) < args.min_free_gb:
            print(f"refusing to verify: only {free_gb(tmpdir):.1f} GB free", file=sys.stderr)
            return 2
        t0 = time.time()
        unique, failed = verify(unique, tmpdir)
        print(f"verified {len(unique)} in {time.time()-t0:.0f}s, {len(failed)} rejected", flush=True)
        for f in failed:
            print("  rejected:", f["name"], "—", f["reason"], flush=True)

    books, used = [], set()
    for rec in unique:
        title = rec.get("name") or "book"
        bid = slug(title)
        if bid in used:
            n = 2
            while f"{bid}-{n}" in used:
                n += 1
            bid = f"{bid}-{n}"
        used.add(bid)
        job = {
            "id": bid,
            "title": title,
            "format": Path(title).suffix.lower().lstrip(".") or "pdf",
            "bytes": rec.get("bytes"),
            "sha256": rec.get("sha256"),
            "verified": rec.get("verified"),
        }
        if rec.get("parts"):
            job["parts"] = rec["parts"]
            job["url"] = rec["parts"][0]
        else:
            job["url"] = rec["url"]
        books.append(job)

    manifest = {
        "schema": 1,
        "source": args.source,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "books": books,
        "counts": {
            "books": len(books),
            "bytes": sum(b.get("bytes") or 0 for b in books),
            "rejected": len(failed),
        },
        "verify": {"checked": len(unique) + len(failed), "ok": len(unique), "failed": failed},
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {args.out}: {manifest['counts']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
