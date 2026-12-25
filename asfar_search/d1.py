"""تصدير الفهرس إلى دفعات SQL لـD1: استيراد resumable بميزانية يومية.

كل كتاب = ملف SQL واحد مستقل: يدرج إصداره الجديد من الحزم + صفوف FTS في جدول
مكتبته + صف الكتاب + صف الحالة. إعادة تشغيل نفس الملف آمنة (INSERT OR REPLACE على
المفاتيح، والحزم تُدرج بإصدار جديد ثم يُحوّل active_ver في آخر الملف).

الخطة (`plan.json`) ترتّب الكتب وتقول أيها يدخل في ميزانية اليوم:
  python3 -m asfar_search d1plan --db out/index.db --out d1 --budget 80000
  wrangler d1 execute asfar-s0 --remote --file d1/batches/book-05e1688d.sql
"""

import json
import os
import sqlite3

from .build import D1_ROWS_PER_CHUNK, SCHEMA_VER, lib_key
from .normalize import tokens as ntok
from .root import root_key, stem


def _esc(v):
    if v is None:
        return "NULL"
    if isinstance(v, (int, float)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS books(id TEXT PRIMARY KEY, lib TEXT, title TEXT, pages INTEGER, chars INTEGER, active_ver INTEGER);
CREATE TABLE IF NOT EXISTS chunks(cid INTEGER PRIMARY KEY, book TEXT NOT NULL, ver INTEGER NOT NULL,
                                  p0 INTEGER NOT NULL, p1 INTEGER NOT NULL, pnums TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chunks_book ON chunks(book, ver);
CREATE TABLE IF NOT EXISTS import_ckpt(book_id TEXT PRIMARY KEY, lib TEXT, shard TEXT,
                                       units_done INTEGER, units_total INTEGER, rows_written INTEGER,
                                       status TEXT, schema_ver INTEGER, updated_at TEXT);
"""


def write_schema(out_dir):
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "schema.sql")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(SCHEMA_SQL)
    return path


def export(db_path, out_dir, budget=80000, shard="s0", per_file_books=1):
    os.makedirs(os.path.join(out_dir, "batches"), exist_ok=True)
    write_schema(out_dir)
    con = sqlite3.connect(db_path)
    cur = con.cursor()
    books = cur.execute("SELECT id, lib, title, pages, chars, active_ver FROM books").fetchall()
    plan = []
    used = 0
    for book_id, lib, title, pages, chars, ver in books:
        key = lib_key(lib)
        rows = cur.execute(
            "SELECT cid, ver, p0, p1, pnums, text FROM chunks WHERE book=? ORDER BY cid", (book_id,)
        ).fetchall()
        # جداول FTS5 المحتواها فارغ (contentless) لا تُقرأ، فالكلمات تُعاد من نص الحزمة
        fts_rows = []
        for cid, _v, _p0, _p1, _pn, text in rows:
            toks = ntok(text)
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
            fts_rows.append((cid, " ".join(toks), " ".join(stems), " ".join(roots)))
        units = len(rows)
        rows_written = int(units * D1_ROWS_PER_CHUNK) + 2
        name = f"{book_id}.sql"
        lines = [
            "PRAGMA defer_foreign_keys = 1;",
            f"CREATE VIRTUAL TABLE IF NOT EXISTS fts_{key} USING fts5(lit, stem, root, content='', detail=column);",
        ]
        for cid, cver, p0, p1, pnums, text in rows:
            lines.append(
                "INSERT OR REPLACE INTO chunks(cid, book, ver, p0, p1, pnums, text) VALUES "
                f"({cid}, {_esc(book_id)}, {cver}, {p0}, {p1}, {_esc(pnums)}, {_esc(text)});"
            )
        for rid, lit, st, rt in fts_rows:
            lines.append(
                f"INSERT OR REPLACE INTO fts_{key}(rowid, lit, stem, root) VALUES "
                f"({rid}, {_esc(lit)}, {_esc(st)}, {_esc(rt)});"
            )
        lines.append(
            "INSERT OR REPLACE INTO books(id, lib, title, pages, chars, active_ver) VALUES "
            f"({_esc(book_id)}, {_esc(lib)}, {_esc(title)}, {pages}, {chars}, {ver});"
        )
        lines.append(
            "INSERT OR REPLACE INTO import_ckpt(book_id, lib, shard, units_done, units_total, "
            "rows_written, status, schema_ver, updated_at) VALUES "
            f"({_esc(book_id)}, {_esc(lib)}, {_esc(shard)}, {units}, {units}, {rows_written}, "
            f"'done', {SCHEMA_VER}, datetime('now'));"
        )
        path = os.path.join(out_dir, "batches", name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        fits = used + rows_written <= budget
        plan.append({
            "book_id": book_id,
            "lib": lib,
            "shard": shard,
            "file": f"batches/{name}",
            "chunks": units,
            "rows_written_est": rows_written,
            "bytes": os.path.getsize(path),
            "fits_today": fits,
        })
        if fits:
            used += rows_written
    # meta: إجمالي الكتب في المانيفست، حتى تعمل coverage/state على D1
    total = cur.execute("SELECT value FROM meta WHERE key='books_total'").fetchone()
    total = json.loads(total[0]) if total else len(plan)
    with open(os.path.join(out_dir, "batches", "_meta.sql"), "w", encoding="utf-8") as fh:
        fh.write(f"INSERT OR REPLACE INTO meta(key, value) VALUES ('books_total', '{int(total)}');\n")
        fh.write(f"INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_ver', '{SCHEMA_VER}');\n")

    summary = {
        "schema_ver": SCHEMA_VER,
        "budget": budget,
        "books": len(plan),
        "rows_written_est_total": sum(p["rows_written_est"] for p in plan),
        "rows_written_today": used,
        "books_today": sum(1 for p in plan if p["fits_today"]),
        "days_needed": round(sum(p["rows_written_est"] for p in plan) / max(1, budget), 2),
        "plan": plan,
    }
    with open(os.path.join(out_dir, "plan.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=1)
    con.close()
    return summary
