"""Process one book: download -> (text layer | Waraqa OCR) -> per-page JSONL.gz + stats."""
from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .util import ARABIC_RE, arabic_share, download, log, norm_ar, url_filename

MAGIC = {b"%PDF": "pdf", b"PK\x03\x04": "zip", b"Rar!": "rar", b"7z\xbc\xaf": "7z"}

MIN_ARABIC_CHARS = 40          # a page below this is "empty" for search
TEXT_LAYER_MIN_SHARE = 0.45    # arabic letters / all letters, to trust an embedded text layer
TEXT_LAYER_MIN_PAGES = 0.60    # share of pages that must pass, else the PDF is treated as scanned
FRAGMENT_MAX_SHORT = 0.22      # share of 1-2 char tokens above which a layer is treated as fragmented


def _pdfium():
    import pypdfium2 as pdfium
    return pdfium


def detect_kind(path: Path) -> str:
    with open(path, "rb") as f:
        head = f.read(8)
    for magic, kind in MAGIC.items():
        if head.startswith(magic):
            return kind
    return "unknown"


def prepare_input(job: dict, work: Path) -> Path:
    """Download the book (one URL or several ``parts`` that are byte-splits of one file) into ``work``."""
    book_id = job["id"]
    parts = job.get("parts") or []
    target = work / f"{book_id}.bin"
    if target.exists() and target.stat().st_size > 0:  # downloads land atomically, so any file here is whole
        return target
    if parts:
        chunks = []
        for i, url in enumerate(parts, 1):
            part = work / f"{book_id}.part{i:02d}"
            download(url, part)
            chunks.append(part)
        with open(target, "wb") as out:
            for part in chunks:
                with open(part, "rb") as f:
                    shutil.copyfileobj(f, out, 1 << 20)
                part.unlink(missing_ok=True)
    else:
        download(job["url"], target)
    return target


def unpack_archive(path: Path, work: Path, kind: str) -> Path | None:
    """Unpack a zip/rar/7z archive into ``work/<name>/``; returns the directory or None."""
    dest = work / (path.stem + ".x")
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    if kind == "zip":
        import zipfile

        with zipfile.ZipFile(path) as z:
            z.extractall(dest)
        return dest
    sevenzip = os.environ.get("SEVENZIP")
    if not sevenzip:
        for name in ("7zz", "7z", "7za", "7zr"):
            sevenzip = shutil.which(name)
            if sevenzip:
                break
    if not sevenzip:
        return None
    proc = subprocess.run([sevenzip, "x", "-y", f"-o{dest}", str(path)], capture_output=True, text=True)
    if proc.returncode != 0:
        log(f"  7z failed: {proc.stderr[-300:]}")
        return None
    return dest


def _zip_pdfs(path: Path, work: Path, limit: int = 8) -> list[Path]:
    """PDF members inside a zip, extracted to ``work`` (empty when the archive holds no PDF)."""
    import zipfile

    out: list[Path] = []
    with zipfile.ZipFile(path) as z:
        members = [m for m in z.infolist() if m.filename.lower().endswith(".pdf") and m.file_size > 2048]
        for m in members[:limit]:
            dest = work / f"member-{len(out):02d}.pdf"
            with z.open(m) as src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            out.append(dest)
    return out


def pdf_page_count(pdf: Path) -> int:
    pdfium = _pdfium()
    doc = pdfium.PdfDocument(str(pdf))
    try:
        return len(doc)
    finally:
        doc.close()


def extract_text_layer(pdf: Path, pages: list[int] | None = None) -> dict[int, str]:
    """Embedded text layer per 1-based page (empty string when the page has none)."""
    pdfium = _pdfium()
    doc = pdfium.PdfDocument(str(pdf))
    out: dict[int, str] = {}
    try:
        n = len(doc)
        for i in (pages or range(1, n + 1)):
            page = doc[i - 1]
            try:
                tp = page.get_textpage()
                out[i] = tp.get_text_range() or ""
            finally:
                page.close()
    finally:
        doc.close()
    return out


def text_layer_ok(pdf: Path, sample: int = 12) -> tuple[bool, dict]:
    """Decide whether the PDF's own text layer is good enough to use instead of OCR."""
    total = pdf_page_count(pdf)
    if total == 0:
        return False, {"reason": "no pages"}
    step = max(1, total // sample)
    pages = sorted({p for p in range(1, total + 1, step)} | {total})
    got = extract_text_layer(pdf, pages)
    good = 0
    chars = 0
    for p in pages:
        t = got.get(p, "")
        chars += len(ARABIC_RE.findall(t))
        if _layer_page_ok(t):
            good += 1
    share = good / max(1, len(pages))
    return share >= TEXT_LAYER_MIN_PAGES, {
        "sampled_pages": len(pages),
        "good_pages": good,
        "share": round(share, 3),
        "arabic_chars_sampled": chars,
    }


def _layer_page_ok(text: str) -> bool:
    """A page's embedded text is usable only if it is real words, not diacritics split into their own runs."""
    if len(ARABIC_RE.findall(text)) < MIN_ARABIC_CHARS or arabic_share(text) < TEXT_LAYER_MIN_SHARE:
        return False
    tokens = [t for t in text.split() if any(ch.isalnum() for ch in t)]
    if len(tokens) < 15:
        return False
    short = sum(1 for t in tokens if len(t) <= 2)
    return (short / len(tokens)) <= FRAGMENT_MAX_SHORT


def _even_pages(total: int, k: int) -> list[int]:
    if k >= total:
        return list(range(1, total + 1))
    step = total / k
    return sorted({max(1, min(total, round(step * i + step / 2))) for i in range(k)})


def _natural_key(path: Path):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(path))]


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}


def collect_images(source: Path, work: Path, book_id: str) -> list[Path]:
    """Page images inside an unpacked archive or a zip, extracted and in natural order."""
    if source.is_dir():
        return sorted((p for p in source.rglob("*") if p.suffix.lower() in IMAGE_SUFFIXES), key=_natural_key)
    import zipfile

    dest = work / f"{book_id}.imgs"
    dest.mkdir(parents=True, exist_ok=True)
    out: list[Path] = []
    with zipfile.ZipFile(source) as z:
        for i, name in enumerate(n for n in z.namelist() if Path(n).suffix.lower() in IMAGE_SUFFIXES):
            target = dest / f"{i:05d}{Path(name).suffix.lower()}"
            with z.open(name) as src, open(target, "wb") as f:
                shutil.copyfileobj(src, f, 1 << 20)
            out.append(target)
    return sorted(out, key=_natural_key)


def _run_waraqa(inputs: list[Path], outdir: Path, pages: list[int] | None, workers: int, image_mode: bool = False) -> float:
    """Run the Waraqa book converter over a PDF or a list of page images; returns wall seconds."""
    outdir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-c", "import sys; from waraqa.cli import main; sys.exit(main())",
        *[str(p) for p in inputs], "-o", str(outdir), "--workers", str(workers), "--page-breaks",
    ]
    if image_mode:
        cmd.append("--page")
    if pages and not image_mode:
        cmd += ["--pages", ",".join(str(p) for p in pages)]
    env = dict(os.environ)
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("OMP_NUM_THREADS", "1")  # each worker process stays single-threaded
    t0 = time.time()
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    dt = time.time() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"waraqa failed rc={proc.returncode}: {proc.stderr[-2000:]}")
    return dt


def process_book(
    job: dict,
    *,
    work: Path,
    out: Path,
    workers: int = 4,
    force_ocr: bool = False,
    sample_pages: int | None = None,
    keep_pdf: bool = False,
) -> dict:
    """Produce ``out/<id>.jsonl.gz`` (one JSON object per page: {"p": n, "t": text}) and return stats."""
    book_id = job["id"]
    t_start = time.time()
    work.mkdir(parents=True, exist_ok=True)
    pdf = work / f"{book_id}.pdf"
    stats: dict = {
        "id": book_id,
        "title": job.get("title"),
        "catalog_id": job.get("catalog_id"),
        "url": job.get("url"),
        "library": job.get("library"),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "workers": workers,
        "mode": None,
        "sample_pages": sample_pages,
    }
    image_inputs: list[Path] | None = None
    raw = prepare_input(job, work)
    kind = detect_kind(raw)
    stats["input_kind"] = kind
    stats["input_bytes"] = raw.stat().st_size
    is_epub = False
    if kind == "zip":
        # an EPUB is a zip too: META-INF/container.xml tells them apart
        try:
            import zipfile

            with zipfile.ZipFile(raw) as _z:
                is_epub = "META-INF/container.xml" in _z.namelist()
        except Exception:
            is_epub = False
        stats["epub"] = is_epub
    if kind in ("zip", "rar", "7z"):
        inner = _zip_pdfs(raw, work) if kind == "zip" else []
        stats["zip_pdf_members"] = len(inner)
        if not inner:
            # No PDF inside: the library's HTML books carry one page-NNN.html per page — take their text.
            from .html_book import extract as extract_html

            target = out / f"{book_id}.jsonl.gz"
            source = raw
            if kind != "zip":
                unpacked = unpack_archive(raw, work, kind)
                stats["unpacked"] = bool(unpacked)
                if unpacked is None:
                    stats["mode"] = f"skipped_{kind}"
                    stats["note"] = "archive needs an unpacker (7z not available)"
                    (out / f"{book_id}.stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
                    log(f"  {book_id}: skipped ({kind}, no unpacker)")
                    return stats
                source = unpacked
                pdfs = sorted(source.rglob("*.pdf"))
                stats["archive_pdf_members"] = len(pdfs)
                if pdfs:
                    raw = pdfs[0]
                    kind = "pdf"
                    stats["note"] = f"OCR of the first PDF inside the {kind} archive ({len(pdfs)} found)"
            try:
                hst = extract_html(source, target)
            except Exception as exc:  # a broken archive must not kill the shard
                hst = {"pages_written": 0, "error": str(exc)[:300]}
            stats.update(hst)
            if hst.get("pages_written"):
                stats["mode"] = "epub_text" if is_epub else "html_text"
                stats["note"] = ("text taken from the EPUB spine (no OCR)" if is_epub
                                 else "text taken from the book's own HTML page files (no OCR)")
                stats["seconds_per_page"] = 0.0
                stats["empty_pages"] = 0
                stats["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                stats["total_seconds"] = round(time.time() - t_start, 2)
                (out / f"{book_id}.stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
                if not keep_pdf:
                    raw.unlink(missing_ok=True)
                log(f"  {book_id}: {stats['mode']} {stats['pages_written']}p {stats['output_bytes']/1e3:.0f}KB")
                return stats
            imgs = collect_images(source, work, book_id)
            if len(imgs) >= 3:
                stats["image_pages"] = len(imgs)
                image_inputs = imgs
                stats["note"] = f"archive of page images: OCR of {len(imgs)} images"
            else:
                stats["mode"] = "html_ready"
                stats["note"] = "archive holds no PDF, no readable HTML and fewer than 3 page images"
                (out / f"{book_id}.stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
                log(f"  {book_id}: html_ready (no text inside)")
                return stats
        if inner:
            raw = inner[0]
            stats["note"] = f"OCR of the first PDF inside the archive ({len(inner)} found)"
    elif kind != "pdf":
        stats["mode"] = f"skipped_{kind}"
        stats["note"] = "not a PDF (needs unpacking/another reader)"
        (out / f"{book_id}.stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"  {book_id}: skipped ({kind})")
        return stats
    if image_inputs:
        pdf = raw
        total = len(image_inputs)
    else:
        pdf = raw if raw.suffix == ".pdf" else raw.rename(raw.with_suffix(".pdf"))
        total = pdf_page_count(pdf)
    stats["pdf_bytes"] = pdf.stat().st_size
    stats["pages_total"] = total
    pages = _even_pages(total, sample_pages) if sample_pages else None
    stats["pages_requested"] = len(pages) if pages else total

    use_layer = False
    if not force_ocr and not image_inputs:
        ok, why = text_layer_ok(pdf)
        stats["text_layer"] = why
        use_layer = ok

    if use_layer:
        stats["mode"] = "text_layer"
        t0 = time.time()
        got = extract_text_layer(pdf, pages)
        stats["ocr_seconds"] = round(time.time() - t0, 2)
    else:
        stats["mode"] = "waraqa"
        tmp = work / f"{book_id}.wq"
        shutil.rmtree(tmp, ignore_errors=True)
        inputs = image_inputs or [pdf]
        if image_inputs and pages:  # sampling an image book = choose those images, not a page range
            inputs = [image_inputs[p - 1] for p in pages if 0 < p <= len(image_inputs)]
        stats["ocr_seconds"] = round(_run_waraqa(inputs, tmp, pages, workers, image_mode=bool(image_inputs)), 2)
        got = {}
        jsonl = tmp / "book.jsonl"
        if not jsonl.exists():
            raise RuntimeError("waraqa produced no book.jsonl")
        with open(jsonl, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                got[int(rec["page"])] = rec.get("text") or ""
        shutil.rmtree(tmp, ignore_errors=True)

    if image_inputs and pages and got:
        # sampling an image book: keep the book's own image numbers, not 1..K
        remap = {i + 1: orig for i, orig in enumerate(pages[: len(got)])}
        got = {remap.get(k, k): v for k, v in got.items()}

    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{book_id}.jsonl.gz"
    chars = 0
    empty = 0
    with gzip.open(target, "wt", encoding="utf-8", compresslevel=9) as g:
        for p in sorted(got):
            text = got[p].strip()
            chars += len(text)
            if len(ARABIC_RE.findall(text)) < MIN_ARABIC_CHARS:
                empty += 1
            g.write(json.dumps({"p": p, "t": text}, ensure_ascii=False) + "\n")

    stats.update(
        pages_written=len(got),
        chars=chars,
        chars_per_page=round(chars / max(1, len(got)), 1),
        empty_pages=empty,
        output_bytes=target.stat().st_size,
        total_seconds=round(time.time() - t_start, 2),
        seconds_per_page=round(stats["ocr_seconds"] / max(1, len(got)), 3),
        finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    if not keep_pdf:
        pdf.unlink(missing_ok=True)
        if raw != pdf and raw.exists():
            raw.unlink(missing_ok=True)
    (out / f"{book_id}.stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"  {book_id}: {stats['mode']} {stats['pages_written']}p "
        f"{stats['seconds_per_page']}s/p {stats['output_bytes']/1e3:.0f}KB")
    return stats
