"""اختبارات على بيانات الـsmoke الحقيقية (٣ كتب × ٦ صفحات).

  python3 -m unittest discover -s tests -v
"""

import gzip
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from asfar_search import build as build_mod
from asfar_search.normalize import normalize, tokens
from asfar_search.pack import PackSearcher, build_pack
from asfar_search.query import Searcher
from asfar_search.root import root_key, stem
from asfar_search.textstore import TextStore
from asfar_search.topics import TopicIndex, load_catalog

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.path.dirname(HERE), "text")


def _sources():
    out = []
    for n in sorted(os.listdir(DATA)):
        if n.endswith(".jsonl.gz"):
            out.append((n[: -len(".jsonl.gz")], os.path.join(DATA, n)))
    return out


_HAVE_DATA = os.path.isdir(DATA) and any(n.endswith(".jsonl.gz") for n in os.listdir(DATA)) if os.path.isdir(DATA) else False


class TestNormalize(unittest.TestCase):
    def test_tashkeel(self):
        self.assertEqual(normalize("الْحَياة"), normalize("الحياة"))

    def test_hamza(self):
        for a, b in [("أحمد", "احمد"), ("إيمان", "ايمان"), ("آمن", "امن"), ("مؤمن", "مومن")]:
            self.assertEqual(normalize(a), normalize(b), (a, b))

    def test_alef_maqsura_and_ta_marbuta(self):
        self.assertEqual(normalize("هدى"), normalize("هدي"))
        self.assertEqual(normalize("مدرسة"), normalize("مدرسه"))

    def test_tatweel(self):
        self.assertEqual(normalize("كتابــــة"), normalize("كتابه"))

    def test_digits(self):
        self.assertEqual(normalize("٦٥"), "65")

    def test_tokens(self):
        self.assertEqual(tokens("قال  الربُّ: «سلامٌ»"), ["قال", "الرب", "سلام"])


class TestRoot(unittest.TestCase):
    def test_same_family(self):
        fam = ["الزواج", "زواج", "يتزوج", "تزوج", "الزوج"]
        self.assertEqual(len({root_key(w) for w in fam}), 1, [root_key(w) for w in fam])

    def test_stem_keeps_weak(self):
        self.assertEqual(stem("الزواج"), "زواج")
        self.assertEqual(stem("المسيح"), "سيح")

    def test_different_roots_differ(self):
        self.assertNotEqual(root_key("الكتاب"), root_key("الزواج"))


class TestSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not _HAVE_DATA:
            raise unittest.SkipTest("مجلد text/ (عينات OCR) غير موجود — الاختبارات تحتاج عيّنة")
        cls.tmp = tempfile.mkdtemp()
        cls.db = os.path.join(cls.tmp, "t.db")
        cls.stats = build_mod.build(_sources(), cls.db)
        cls.ts = TextStore.from_dir(DATA)
        cls.ti = TopicIndex(load_catalog())
        cls.s = Searcher(cls.db, cls.ts, cls.ti)

    def test_literal_beats_root(self):
        r = self.s.search("التوبة", limit=10)
        tiers = [h["tier"] for h in r["hits"]]
        order = {"exact": 0, "stem": 1, "root": 2, "topic_exact": 3, "topic_stem": 4, "topic_root": 5}
        self.assertEqual(tiers, sorted(tiers, key=lambda t: order[t]), tiers)

    def test_root_results_are_flagged(self):
        r = self.s.search("التوبة", limit=10)
        for h in r["hits"]:
            self.assertEqual(h["is_root"], h["tier"] in ("root", "topic_root"))
            if h["is_root"]:
                self.assertEqual(h["tier"], "root")   # لا جذر في الطبقة الموضوعية هنا

    def test_tashkeel_query_matches_plain(self):
        a = self.s.search("التوبة", limit=5)
        b = self.s.search("التَّوْبَة", limit=5)
        self.assertEqual([(h["book_id"], h["page"]) for h in a["hits"]],
                         [(h["book_id"], h["page"]) for h in b["hits"]])

    def test_result_fields(self):
        r = self.s.search("المسيح", limit=3)
        self.assertGreater(r["count"], 0)
        h = r["hits"][0]
        for k in ("book_id", "book_title", "page", "tier", "score", "snippet", "span"):
            self.assertIn(k, h)
        self.assertTrue(h["marks"], h["snippet"][:80])
        self.assertEqual(h["snippet_kind"], "ocr")
        self.assertFalse(h["verbatim"])
        # ما نضيفش علامات اقتباس حوالين المطابقة؛ أي « في النص أصله من الصفحة
        a, b = h["marks"][0]
        from asfar_search.normalize import normalize as _n
        self.assertEqual(_n(h["snippet"][a:b]), _n("المسيح"))

    def test_topic_expansion(self):
        r = self.s.search("زواج", limit=10)
        self.assertTrue(r["topics"], "لا موضوع لكلمة زواج")
        self.assertTrue(any(t["topic"] == "الأسرة والزواج" for t in r["topics"]))

    def test_root_never_testifies_for_topic(self):
        """أي نتيجة دخلت بمطابقة جذر موضوعي لازم تكون evidence=false."""
        for q in ("التوبة", "زواج", "المسيح", "الحياة", "السماء", "إنجيل"):
            r = self.s.search(q, limit=20)
            for h in r["hits"]:
                if h["tier"].startswith("topic_"):
                    self.assertIn("evidence", h)
                    if h["tier"] == "topic_root":
                        self.assertFalse(h["evidence"], (q, h))
                else:
                    self.assertTrue(h["evidence"])

    def test_snippet_on_diacritized_page(self):
        """صفحات المكتبة مشكولة: المقتطف لازم يلقى الكلمة داخل نص فيه تشكيل ويرجع span وmarks."""
        r = self.s.search("الحُجَّة", limit=3)
        self.assertGreater(r["count"], 0)
        h = r["hits"][0]
        self.assertGreater(h["hits_in_page"], 0, h["snippet"][:80])
        self.assertIsNotNone(h["span"])
        a, b = h["marks"][0]
        # المطابقة قد تكون على «حجة» بلا «ال» (طبقة الجذع)، فالمهم أنها هي الكلمة
        self.assertIn(normalize(h["snippet"][a:b]), {"الحجه", "حجه"})

    def test_phrase_present(self):
        """عبارة موجودة فعلًا: ترجع، والتظليل على العبارة كلها، والتشكيل ما يفرقش."""
        r = self.s.search("رسول الله", limit=5)
        self.assertGreater(r["count"], 0)
        h = r["hits"][0]
        self.assertTrue(r["phrase"]["requested"])
        a, b = h["marks"][0]
        self.assertEqual(normalize(h["snippet"][a:b]), normalize("رسول الله"))
        r2 = self.s.search("رَسُولُ اللَّهِ", limit=5)
        self.assertEqual([(x["book_id"], x["page"]) for x in r["hits"]],
                         [(x["book_id"], x["page"]) for x in r2["hits"]])

    def test_phrase_words_not_adjacent(self):
        """كلمتان موجودتان في نفس الصفحة لكن غير متجاورتين: تُستبعدان ولا تُعرضان كعبارة."""
        # «رسول» و«القرآن» في صفحة 607 من كتاب بصائر لكن غير متجاورتين
        both = self.s.search("رسول القرآن", limit=5)
        self.assertEqual(both["count"], 0)
        self.assertEqual(both["state"], "no_match")
        self.assertGreater(both["phrase"]["dropped"], 0)
        self.assertIn("غير متجاورة", both["hint"])

    def test_empty(self):
        self.assertEqual(self.s.search("   ")["count"], 0)

    def test_pack_matches_sqlite(self):
        pk = os.path.join(self.tmp, "t.pack")
        st = build_pack(DATA, pk)
        self.assertEqual(st["docs"], self.stats["pages"])
        ps = PackSearcher(pk)
        # وحدتان مختلفتان (pack يفهرس صفحة، والمحرك يفهرس حزمة ١٦ صفحة) فلا نتوقّع
        # نفس الترتيب؛ المطلوب أن يتقاطعا في أعلى النتائج.
        got = {(r["book_id"], r["page"]) for r in ps.search([normalize("المسيح")], field="t", limit=5)}
        fts = {(h["book_id"], h["page"]) for h in self.s.search("المسيح", limit=5)["hits"]}
        self.assertTrue(got & fts, (got, fts))


class TestChunkedDesign(unittest.TestCase):
    """التصميم المعدّل: حزم ١٦ صفحة، تغطية/حالة، وتصدير D1."""

    @classmethod
    def setUpClass(cls):
        if not _HAVE_DATA:
            raise unittest.SkipTest("مجلد text/ (عينات OCR) غير موجود — الاختبارات تحتاج عيّنة")
        cls.tmp = tempfile.mkdtemp()
        cls.db = os.path.join(cls.tmp, "c.db")
        cls.stats = build_mod.build(_sources(), cls.db)
        cls.ts = TextStore.from_dir(DATA)
        cls.ti = TopicIndex(load_catalog())

    def test_chunk_shape(self):
        self.assertEqual(self.stats["schema_ver"], 2)
        self.assertLessEqual(self.stats["chunks"], self.stats["pages"])
        con = sqlite3.connect(self.db)
        rows = con.execute("SELECT pnums FROM chunks").fetchall()
        for (pn,) in rows:
            nums = json.loads(pn)
            self.assertTrue(1 <= len(nums) <= 16, nums)

    def test_page_resolved_inside_chunk(self):
        """الصفحة ترجع هي الصفحة اللي فيها الكلمة فعلًا، مش أول صفحة في الحزمة."""
        s = Searcher(self.db, self.ts, self.ti)
        for q in ("التوبة", "الحُجَّة", "السماوات"):
            r = s.search(q, limit=3)
            for h in r["hits"]:
                if h["tier"] != "exact":
                    continue
                page_text = self.ts.page(h["book_id"], h["page"])
                self.assertIn(normalize(q), normalize(page_text), (q, h["page"]))

    def test_coverage_states(self):
        full = Searcher(self.db, self.ts, self.ti)
        self.assertEqual(full.search("التوبة", limit=3)["state"], "ok")
        partial = Searcher(self.db, self.ts, self.ti, manifest_total=1079)
        r = partial.search("التوبة", limit=3)
        self.assertEqual(r["state"], "partial_match")
        self.assertIn("1079", r["hint"])
        r2 = partial.search("كلمةلاوجودلها", limit=3)
        self.assertEqual(r2["state"], "not_indexed_yet")
        self.assertIn("لسه ما اتفهرستش", r2["hint"])

    def test_d1_export_roundtrip(self):
        """دفعات SQL المصدَّرة لـD1 لازم تعيد نفس النتائج على قاعدة جديدة."""
        from asfar_search.d1 import export
        out = os.path.join(self.tmp, "d1")
        plan = export(self.db, out, budget=80000)
        self.assertGreater(plan["books"], 0)
        fresh = os.path.join(self.tmp, "fresh.db")
        con = sqlite3.connect(fresh)
        con.executescript(open(os.path.join(out, "schema.sql")).read())
        for name in sorted(os.listdir(os.path.join(out, "batches"))):
            con.executescript(open(os.path.join(out, "batches", name)).read())
        con.commit()
        con.close()
        a = Searcher(self.db, self.ts, self.ti)
        b = Searcher(fresh, self.ts, self.ti)
        for q in ("التوبة", "المسيح", "السماوات", "زواج"):
            ra = [(h["tier"], h["book_id"], h["page"]) for h in a.search(q, limit=5)["hits"]]
            rb = [(h["tier"], h["book_id"], h["page"]) for h in b.search(q, limit=5)["hits"]]
            self.assertEqual(ra, rb, q)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestAggregatePack(unittest.TestCase):
    """الفهرس المجمّع: قاموس مشترك + معرّفات حزم عالمية + جدول كتب."""

    def test_aggregate_roundtrip(self):
        if not _HAVE_DATA:
            raise unittest.SkipTest("مجلد text/ غير موجود")
        import importlib.util
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location("index_build", os.path.join(root, "github", "index_build.py"))
        ib = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ib)
        from asfar_search.pack import AggregateSearcher
        agg = ib.Aggregate(16)
        for bid, path in _sources():
            pages = ib.read_pages(path)
            rec = {"id": bid, "title": bid, "library": "default",
                   "pages": len(pages), "chars": sum(len(t) for _p, t in pages)}
            agg.add_book(rec, ib.tokenize_book(pages, 16))
        tmp = tempfile.mkdtemp()
        out = os.path.join(tmp, "agg.pack")
        agg.write(out)
        s = AggregateSearcher(out)
        self.assertEqual(len(s.books), len(_sources()))
        self.assertEqual(len(s.chunks), sum(b["chunks"] for b in s.books))
        r = s.search([normalize("المسيح")], "t", limit=5)
        self.assertTrue(r)
        for hit in r:
            self.assertIn(hit["book_id"], [b["id"] for b in s.books])
            self.assertLessEqual(hit["p0"], hit["p1"])
