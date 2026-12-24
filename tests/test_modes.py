"""Every input kind must come out with the right stats["mode"] — and never with a NameError.

    python tests/test_modes.py            # builds tiny fixtures in a temp dir, no network

Covers: PDF (waraqa OCR), zip of page-NNN.html (html_text), EPUB (epub_text), and an archive with
no text inside (html_ready). The PDF is a one-page blank page, so OCR produces an empty page —
that is fine, the point is the mode and that the code path runs.
"""
from __future__ import annotations

import json
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ocr.book import process_book  # noqa: E402


def make_pdf(path: Path) -> Path:
    """A minimal one-page PDF with a correct xref, so pdfium opens it."""
    objs = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R>>",
        b"<</Length 44>>stream\nBT /F1 12 Tf 20 100 Td (x) Tj ET\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<</Size {len(objs) + 1}/Root 1 0 R>>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(bytes(out))
    return path


def make_html_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("book/page-001.html", "<html><body><p>السلام عليكم</p><p>نص تجريبي للاختبار</p></body></html>")
        z.writestr("book/page-002.html", "<html><body><p>صفحة تانية فيها كلام كتير للاختبار</p></body></html>")
    return path


def make_epub(path: Path) -> Path:
    opf = """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">
 <manifest>
  <item id="c1" href="Text/ch1.xhtml" media-type="application/xhtml+xml"/>
  <item id="c2" href="Text/ch2.xhtml" media-type="application/xhtml+xml"/>
 </manifest>
 <spine><itemref idref="c2"/><itemref idref="c1"/></spine>
</package>"""
    container = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
 <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", container)
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/Text/ch1.xhtml", "<html><body><p>الفصل الأول</p><p>نص عربي للاختبار</p></body></html>")
        z.writestr("OEBPS/Text/ch2.xhtml", "<html><body><p>الفصل الثاني</p><p>نص تاني للاختبار</p></body></html>")
    return path


def make_empty_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("readme.txt", "nothing to read here")
    return path


def run(tmp: Path, name: str, src: Path, expect: str) -> tuple[bool, str]:
    work, out = tmp / f"work-{name}", tmp / f"out-{name}"
    work.mkdir(), out.mkdir()
    job = {"id": name, "title": name, "url": f"file://{src}"}
    # prepare_input only downloads http(s); copy the fixture in place instead
    (work / f"{name}.bin").write_bytes(src.read_bytes())
    stats = process_book(job, work=work, out=out, workers=1, sample_pages=1)
    mode = stats.get("mode")
    ok = mode == expect
    return ok, f"{name}: mode={mode} (expected {expect}) pages={stats.get('pages_written')}"


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="asfar-ocr-test-"))
    cases = [
        ("pdfbook", make_pdf(tmp / "a.pdf"), "waraqa"),
        ("htmlbook", make_html_zip(tmp / "b.zip"), "html_text"),
        ("epubbook", make_epub(tmp / "c.epub"), "epub_text"),
        ("emptyzip", make_empty_zip(tmp / "d.zip"), "html_ready"),
    ]
    failures = 0
    for name, src, expect in cases:
        try:
            ok, line = run(tmp, name, src, expect)
        except Exception as exc:  # a crash is a failure, and must be visible
            ok, line = False, f"{name}: raised {type(exc).__name__}: {exc}"
        print(("PASS " if ok else "FAIL ") + line)
        failures += 0 if ok else 1
    # epub spine order: chapter 2 listed first in the spine must come out as p=1
    out = tmp / "out-epubbook" / "epubbook.jsonl.gz"
    if out.exists():
        import gzip

        recs = [json.loads(l) for l in gzip.open(out, "rt", encoding="utf-8")]
        first = recs[0]["t"] if recs else ""
        ok = "الثاني" in first
        print(("PASS " if ok else "FAIL ") + f"epubbook: spine order respected (first page = {first[:24]!r})")
        failures += 0 if ok else 1
    print(f"\n{failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
