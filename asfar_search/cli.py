"""واجهة سطر الأوامر: build / query / serve / stats / bench / pack.

أمثلة:
  python -m asfar_search build --data /path/smoke --db out/index.db
  python -m asfar_search query "التوبة" --db out/index.db
  python -m asfar_search serve --db out/index.db --port 8765
"""

import argparse
import json
import os
import sys

from . import build as build_mod
from .normalize import normalize
from .query import Searcher
from .root import analyze
from .textstore import TextStore
from .topics import TopicIndex, load_catalog


def _open(db, data_dir=None):
    ts = None
    if data_dir:
        ts = TextStore.from_dir(data_dir)
    else:
        # نفس مجلد قاعدة البيانات أو مجلد data بجانبه
        for cand in (os.path.join(os.path.dirname(os.path.abspath(db)), "text"),
                     os.path.join(os.path.dirname(os.path.abspath(db)))):
            if os.path.isdir(cand) and any(n.endswith(".jsonl.gz") for n in os.listdir(cand)):
                ts = TextStore.from_dir(cand)
                break
    ti = TopicIndex(load_catalog())
    return Searcher(db, ts, ti)


def cmd_build(a):
    src = []
    for name in sorted(os.listdir(a.data)):
        if name.endswith(".jsonl.gz"):
            src.append((name[: -len(".jsonl.gz")], os.path.join(a.data, name)))
    if not src:
        print("no .jsonl.gz in", a.data, file=sys.stderr)
        return 2
    st = build_mod.build(src, a.db, books_total=a.books_total,
                         progress=lambda b, p, t: print(f"  books={b} pages={p} tokens={t}", file=sys.stderr))
    print(json.dumps(st, ensure_ascii=False, indent=1))
    return 0


def cmd_query(a):
    s = _open(a.db, a.data)
    res = s.search(a.text, limit=a.limit, use_topics=not a.no_topics, explain=a.explain)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0
    print(f"الاستعلام: {res['query']}   (مطبع: {res['normalized']})")
    print(f"الجذور: {res['terms']['root']}   الجذوع: {res['terms']['stem']}")
    if res["topics"]:
        print("موضوعات: " + "، ".join(f"{t['topic']} ({t['strength']})" for t in res["topics"]))
    if res["expansion_terms"]:
        print("توسيع: " + "، ".join(res["expansion_terms"]))
    print(f"عدد النتائج: {res['count']}   الزمن: {res['elapsed_ms']} مللي")
    for i, h in enumerate(res["hits"], 1):
        tag = h["tier"] + ("/شاهد" if h.get("evidence") else "/غير شاهد")
        print(f"\n{i}. [{tag}] {h['book_title']} — ص {h['page']} (درجة {h['score']})")
        print("   " + h["snippet"])
    return 0


def cmd_analyze(a):
    for w in a.words:
        print(json.dumps(analyze(w), ensure_ascii=False))
    return 0


def cmd_stats(a):
    s = _open(a.db, a.data)
    print(json.dumps(s.meta, ensure_ascii=False, indent=1))
    print("books:", json.dumps(s.books, ensure_ascii=False, indent=1))
    return 0


def cmd_serve(a):
    from .serve import serve
    serve(a.db, a.data, port=a.port, host=a.host)
    return 0


def cmd_bench(a):
    from .bench import run_bench
    out = run_bench(a.db, a.data, a.queries, repeat=a.repeat)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


def cmd_d1plan(a):
    from .d1 import export
    out = export(a.db, a.out, budget=a.budget, shard=a.shard)
    print(json.dumps({k: out[k] for k in ("schema_ver", "budget", "books", "rows_written_est_total",
                                          "rows_written_today", "books_today", "days_needed")},
                     ensure_ascii=False, indent=1))
    return 0


def cmd_pack(a):
    from .pack import build_pack
    out = build_pack(a.data, a.out)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="asfar_search", description="بحث مكتبة أسفار المحلي")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="بناء الفهرس من ملفات jsonl.gz")
    b.add_argument("--data", required=True)
    b.add_argument("--db", required=True)
    b.add_argument("--books-total", type=int, default=None, help="إجمالي كتب المانيفست (للتغطية)")
    b.set_defaults(func=cmd_build)

    q = sub.add_parser("query", help="استعلام")
    q.add_argument("text")
    q.add_argument("--db", required=True)
    q.add_argument("--data", default=None, help="مجلد ملفات jsonl.gz للمقتطفات")
    q.add_argument("--limit", type=int, default=10)
    q.add_argument("--no-topics", action="store_true")
    q.add_argument("--json", action="store_true")
    q.add_argument("--explain", action="store_true")
    q.set_defaults(func=cmd_query)

    an = sub.add_parser("analyze", help="تطبيع/تجذيع كلمات")
    an.add_argument("words", nargs="+")
    an.set_defaults(func=cmd_analyze)

    st = sub.add_parser("stats", help="إحصاءات الفهرس")
    st.add_argument("--db", required=True)
    st.add_argument("--data", default=None)
    st.set_defaults(func=cmd_stats)

    sv = sub.add_parser("serve", help="خدمة HTTP محلية")
    sv.add_argument("--db", required=True)
    sv.add_argument("--data", default=None)
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--host", default="127.0.0.1")
    sv.set_defaults(func=cmd_serve)

    be = sub.add_parser("bench", help="قياس زمن الاستعلام")
    be.add_argument("--db", required=True)
    be.add_argument("--data", default=None)
    be.add_argument("--queries", required=True, help="ملف JSON فيه قائمة استعلامات")
    be.add_argument("--repeat", type=int, default=5)
    be.set_defaults(func=cmd_bench)

    dp = sub.add_parser("d1plan", help="تصدير دفعات SQL لـD1 مع خطة استيراد وميزانية يومية")
    dp.add_argument("--db", required=True)
    dp.add_argument("--out", required=True)
    dp.add_argument("--budget", type=int, default=80000)
    dp.add_argument("--shard", default="s0")
    dp.set_defaults(func=cmd_d1plan)

    pk = sub.add_parser("pack", help="تصدير صيغة مضغوطة: قاموس + postings")
    pk.add_argument("--data", required=True, help="مجلد ملفات jsonl.gz")
    pk.add_argument("--db", default=None)
    pk.add_argument("--out", required=True)
    pk.set_defaults(func=cmd_pack)

    a = p.parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
