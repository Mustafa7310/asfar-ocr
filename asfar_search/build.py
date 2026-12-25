"""باني الفهرس على شكل «حزم صفحات» — الشكل الذي يستوعبه D1 Free.

لماذا حزم وليس صفحة لكل صف: D1 Free يسمح بـ١٠٠ ألف صف مكتوب في اليوم، وكل صف
FTS5 يجرّ معه صفوفًا ظل. صف لكل صفحة = ١٩٢٬١٨٣ صفحة ⇒ أسبوعان كتابة. حزمة ١٦
صفحة ⇒ ١٢٬٠١٢ وحدة ⇒ أقل من يوم واحد، ودقة الصفحة تُستعاد عند الاستعلام من نص
الحزمة نفسه (الحزمة تحتفظ بنص صفحاتها مفصولة بـ U+001E).

الجداول (نفسها تصلح لـSQLite محليًا ولـD1):

  meta(key, value)                      إصدار المخطط وإحصاءات البناء
  books(id, lib, title, pages, chars, active_ver)
  chunks(cid, book, ver, p0, p1, text)  نص الحزمة = صفحات مفصولة بـ U+001E
  import_ckpt(book_id, lib, shard, units_done, units_total, rows_written,
              status, schema_ver, updated_at)
  fts_<lib>(lit, stem, root)            FTS5 contentless لكل مكتبة، rowid = cid

الإصدارات بدل الحذف: إعادة استيراد كتاب تُدخل إصدارًا جديدًا وتُحوّل active_ver
في صف واحد. لهذا لا نحتاج حذفًا من جداول FTS (contentless لا يدعمه في SQLite
القديم)، والكتاب لا يظهر نصف مفهرس أبدًا.
"""

import gzip
import json
import os
import sqlite3
import time

from .normalize import tokens as ntok
from .root import root_key, stem

SCHEMA_VER = 2
SEP = "\x1e"          # فاصل الصفحات داخل نص الحزمة
CHUNK_PAGES = 16
# تقدير صفوف D1 لكل وحدة: صف الحزمة + صفوف FTS5 الظل (بيانات + فهرس + مقاسات).
D1_ROWS_PER_CHUNK = 4.2

SCHEMA = """
PRAGMA journal_mode = OFF;
PRAGMA synchronous = OFF;
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE books(id TEXT PRIMARY KEY, lib TEXT, title TEXT, pages INTEGER, chars INTEGER, active_ver INTEGER);
CREATE TABLE chunks(cid INTEGER PRIMARY KEY, book TEXT NOT NULL, ver INTEGER NOT NULL,
                    p0 INTEGER NOT NULL, p1 INTEGER NOT NULL, pnums TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX chunks_book ON chunks(book, ver);
CREATE TABLE import_ckpt(book_id TEXT PRIMARY KEY, lib TEXT, shard TEXT,
                         units_done INTEGER, units_total INTEGER, rows_written INTEGER,
                         status TEXT, schema_ver INTEGER, updated_at TEXT);
"""


def lib_key(name):
    """اسم مكتبة صالح لاسم جدول FTS."""
    k = "".join(ch if ch.isalnum() else "_" for ch in (name or "default"))
    return ("l_" + k)[:40]


def iter_pages(path):
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            yield int(obj.get("p", 0)), (obj.get("t") or "")


def _meta_for(path):
    sp = path[: -len(".jsonl.gz")] + ".stats.json"
    if os.path.exists(sp):
        try:
            with open(sp, encoding="utf-8") as fh:
                d = json.load(fh)
            return d.get("title") or "", d.get("library") or "default"
        except ValueError:
            pass
    return "", "default"


def make_chunks(pages, chunk_pages=CHUNK_PAGES):
    """pages: [(رقم، نص)] ← [(p0, p1, نص الحزمة)]."""
    out = []
    buf = []
    for pno, text in pages:
        buf.append((pno, text))
        if len(buf) >= chunk_pages:
            out.append(buf)
            buf = []
    if buf:
        out.append(buf)
    return [(b[0][0], b[-1][0], json.dumps([p for p, _t in b]), SEP.join(t for _p, t in b)) for b in out]


def build(sources, out_path, chunk_pages=CHUNK_PAGES, rebuild=True,
          books_total=None, progress=None):
    """sources: [(book_id, path)] — يبني الفهرس بكتاب كتاب (بلا تجميع المكتبة في الذاكرة).

    المكتبة كلها ٥٦٣ مليون حرف ≈ ١٫١ جيجا نص: لا تُجمع في الذاكرة أبدًا. كل كتاب
    يُدرج ويُفرغ قبل التالي، فالبناء يصمد على أي حجم وبلا سقف ذاكرة.
    """
    if rebuild and os.path.exists(out_path):
        os.remove(out_path)
    con = sqlite3.connect(out_path)
    con.executescript(SCHEMA)
    cur = con.cursor()
    t0 = time.time()
    cid = 0
    rows_written = 0
    libs = {}
    total_pages = total_chars = total_tokens = total_chunks = 0
    total_books = 0

    for book_id, path in sources:
        title, lib = _meta_for(path)
        key = lib_key(lib)
        if key not in libs:
            libs[key] = lib
            cur.execute(
                f'CREATE VIRTUAL TABLE IF NOT EXISTS fts_{key} '
                f"USING fts5(lit, stem, root, content='', detail=column)"
            )
        pages = list(iter_pages(path))
        chunks = make_chunks(pages, chunk_pages)
        chars = sum(len(t) for _p, t in pages)
        chunk_rows, fts_rows = [], []
        for p0, p1, pnums, text in chunks:
            cid += 1
            toks = ntok(text)
            total_tokens += len(toks)
            stems, roots = [], []
            seen_s, seen_r = set(), set()
            for t in toks:
                st = stem(t)
                if st not in seen_s:
                    seen_s.add(st)
                    stems.append(st)
                rt = root_key(t)
                if rt not in seen_r:
                    seen_r.add(rt)
                    roots.append(rt)
            chunk_rows.append((cid, book_id, 1, p0, p1, pnums, text))
            fts_rows.append((cid, " ".join(toks), " ".join(stems), " ".join(roots)))
        cur.executemany("INSERT INTO chunks(cid, book, ver, p0, p1, pnums, text) VALUES (?,?,?,?,?,?,?)", chunk_rows)
        cur.executemany(f"INSERT INTO fts_{key}(rowid, lit, stem, root) VALUES (?,?,?,?)", fts_rows)
        cur.execute(
            "INSERT OR REPLACE INTO books(id, lib, title, pages, chars, active_ver) VALUES (?,?,?,?,?,1)",
            (book_id, lib, title, len(pages), chars),
        )
        cur.execute(
            "INSERT OR REPLACE INTO import_ckpt(book_id, lib, shard, units_done, units_total, rows_written, "
            "status, schema_ver, updated_at) VALUES (?,?,?,?,?,?,'done',?,?)",
            (book_id, lib, key, len(chunks), len(chunks), int(len(chunks) * D1_ROWS_PER_CHUNK) + 2,
             SCHEMA_VER, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
        )
        con.commit()                       # كل كتاب ذرّي: إما يدخل كاملًا أو لا يدخل
        total_pages += len(pages)
        total_chars += chars
        total_chunks += len(chunks)
        total_books += 1
        rows_written += int(len(chunks) * D1_ROWS_PER_CHUNK) + 2
        if progress and total_books % 25 == 0:
            progress(total_books, total_pages, total_tokens)

    stats = {
        "schema_ver": SCHEMA_VER,
        "chunk_pages": chunk_pages,
        "books": total_books,
        "pages": total_pages,
        "chunks": total_chunks,
        "chars": total_chars,
        "tokens": total_tokens,
        "libs": list(libs.keys()),
        "rows_written_est": rows_written,
        "build_seconds": round(time.time() - t0, 2),
    }
    cur.executemany(
        "INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
        [(k, json.dumps(v, ensure_ascii=False)) for k, v in stats.items()]
        + [("books_total", json.dumps(books_total if books_total is not None else total_books))],
    )
    con.commit()
    for key in libs:
        cur.execute(f"INSERT INTO fts_{key}(fts_{key}) VALUES('optimize')")
    con.commit()
    stats["db_bytes"] = os.path.getsize(out_path)
    con.close()
    return stats
