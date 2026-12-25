"""خدمة الاستعلام على فهرس الحزم — حرفي أولًا ثم جذعي ثم جذري موسوم.

كل نتيجة تحمل:
  book_id, page, tier (exact|stem|root|topic_*), is_root, score
  snippet + span (موضع المطابقة داخل نص الصفحة) + marks (مواضع التظليل)
  snippet_kind="ocr", verbatim=False, ocr_quality  ← النص مستخرج آليًا، ليس اقتباسًا
  evidence: هل الصفحة شاهد على الموضوع أم دخلت بمطابقة جذر فقط

والرد كله يحمل coverage + state، ليفرّق المستخدم بين «مفيش نتائج» و«الكتاب لسه
ما اتفهرسش»:
  ok | partial_match | no_match | not_indexed_yet
"""

import json
import re
import sqlite3
import time

from .build import SEP, lib_key
from .normalize import normalize, tokens as ntok
from .root import root_key, stem

TIER_RANK = {"exact": 0, "stem": 1, "root": 2, "topic_exact": 3, "topic_stem": 4, "topic_root": 5}
_WORD_RE = re.compile(
    r"[0-9A-Za-z\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]+"
)
SNIPPET_WORDS = 16


def _q(t):
    return '"' + t.replace('"', "") + '"'


def _and(terms, col=None):
    return " AND ".join(f"{col} : {_q(t)}" if col else _q(t) for t in terms)


def _or(terms, col=None):
    return " OR ".join(f"{col} : {_q(t)}" if col else _q(t) for t in terms)


def _phrase(terms):
    return _q(" ".join(terms))


class Searcher:
    def __init__(self, db_path, text_store=None, topic_index=None, manifest_total=None):
        self.con = sqlite3.connect(db_path, check_same_thread=False)
        self.ts = text_store
        self.ti = topic_index
        self.meta = {}
        for k, v in self.con.execute("SELECT key, value FROM meta"):
            try:
                self.meta[k] = json.loads(v)
            except (TypeError, ValueError):
                self.meta[k] = v
        self.books = {}
        for bid, title, lib, pages in self.con.execute("SELECT id, title, lib, pages FROM books"):
            self.books[bid] = {"title": title, "lib": lib, "pages": pages}
        self.libs = {}
        shadow = ("_data", "_idx", "_docsize", "_config")
        for (name,) in self.con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'fts\\_%' ESCAPE '\\'"
        ):
            if name.endswith(shadow):      # جداول FTS5 الظل ليست فهارس
                continue
            key = name[4:]
            for bid, info in self.books.items():
                if lib_key(info["lib"]) == key:
                    self.libs[key] = info["lib"]
                    break
            self.libs.setdefault(key, key)
        self.books_total = int(
            manifest_total
            if manifest_total is not None
            else self.meta.get("books_total", len(self.books))
        )
        self.pending = int(self.meta.get("books_pending", 0))

    # ---------- طبقات ----------
    def _pass(self, key, expr, weights, limit):
        if not expr:
            return []
        tbl = f'fts_{key}'
        w = (", " + ", ".join(str(x) for x in weights)) if weights else ""
        # بلا علامات تنصيص حول اسم الجدول: SQLite يقرأ "x" في WHERE كنص لا كمعرّف
        sql = f"SELECT rowid, bm25({tbl}{w}) AS s FROM {tbl} WHERE {tbl} MATCH ? ORDER BY s LIMIT ?"
        try:
            rows = self.con.execute(sql, (expr, limit)).fetchall()
        except sqlite3.OperationalError as exc:
            raise ValueError(f"bad query: {exc}") from exc
        return [(rid, -s) for rid, s in rows]

    def _across(self, expr_fn, weights, limit, tiers):
        """ينفّذ تعبيرًا على جدول FTS لكل مكتبة ويرجع {cid: rec}."""
        out = {}
        for key in self.libs:
            for rid, s in self._pass(key, expr_fn, weights, limit):
                if rid not in out:
                    out[rid] = {"tier": tiers[0], "score": s}
        return out

    def _direct(self, norms, stems, roots, limit, root_min=5, root_cap=5, wide=False):
        out = {}
        # حرفي: كل الكلمات (AND)، ثم العبارة، ثم أي كلمة (OR) — والخطط الأخيرة للتعدد فقط
        attempts = [("and", _and(norms), False)]
        if len(norms) > 1:
            attempts.append(("phrase", _phrase(norms), False))
            attempts.append(("or", _or(norms), True))
        for kind, expr, relaxed in attempts:
            if not expr:
                continue
            try:
                got = self._across(expr, None, limit, ("exact",))
            except ValueError:
                # detail=column لا يدعم عبارات؛ نسقط إلى AND بدل الفشل
                continue
            for cid, rec in got.items():
                rec["relaxed"] = relaxed
                out.setdefault(cid, rec)
            if out:
                break
        for cid, rec in self._across(_and(stems, "stem"), (1.0, 0.0, 0.0), limit, ("stem",)).items():
            rec["relaxed"] = False
            out.setdefault(cid, rec)
        if wide or len(out) < root_min:
            added = 0
            for cid, rec in self._across(_and(roots, "root"), (0.0, 0.0, 1.0), limit, ("root",)).items():
                if cid not in out:
                    rec["relaxed"] = False
                    out[cid] = rec
                    added += 1
                    if added >= root_cap:
                        break
        return out

    def _flat(self, terms):
        """مصطلح من كلمتين («ابن الإنسان») يُفكَّك إلى كلمات، لأن detail=column بلا عبارات."""
        out = []
        for t in terms:
            for w in ntok(t):
                if w not in out:
                    out.append(w)
        return out

    def _topic(self, terms, limit):
        out = {}
        if not terms:
            return out
        terms = self._flat(terms)
        norms = [normalize(t) for t in terms]
        stems = [stem(t) for t in terms]
        roots = [root_key(t) for t in terms]
        for cid, rec in self._across(_and(norms), None, limit, ("topic_exact",)).items():
            rec["evidence"] = True
            out[cid] = rec
        for cid, rec in self._across(_and(stems, "stem"), (1.0, 0.0, 0.0), limit, ("topic_stem",)).items():
            if cid not in out:
                rec["evidence"] = True
                out[cid] = rec
        added = 0
        for cid, rec in self._across(_and(roots, "root"), (0.0, 0.0, 1.0), limit, ("topic_root",)).items():
            if cid not in out:
                rec["evidence"] = False      # الجذر يوسّع ولا يشهد
                out[cid] = rec
                added += 1
                if added >= 5:
                    break
        return out

    # ---------- الصفحة والمقتطف ----------
    @staticmethod
    def _page_slice(text, off):
        """يرجع (فهرس الصفحة داخل الحزمة، بداية، نهاية) لموضع داخل نص الحزمة."""
        start = 0
        for i, seg in enumerate(text.split(SEP)):
            end = start + len(seg)
            if start <= off <= end:
                return i, start, end
            start = end + 1
        segs = text.split(SEP)
        return len(segs) - 1, len(text) - len(segs[-1]), len(text)

    def _locate(self, text, keys):
        """مواضع المطابقة مع درجتها: 0 حرفي، 1 جذع، 2 جذر.

        نفضّل الحرفي دايمًا لتحديد الصفحة والمقتطف: نتيجة دخلت بالجذر لا يجوز أن
        يعرض مقتطفها كأنها مطابقة حرفية للكلمة.
        """
        hits = []
        cache = {}          # الكلمة تتكرر كثيرًا في الصفحة: تطبيع/تجذيع مرة واحدة لكل شكل
        for m in _WORD_RE.finditer(text):
            w = m.group(0)
            c = cache.get(w)
            if c is None:
                n = normalize(w)
                c = (n, stem(n), root_key(n))
                cache[w] = c
            n, st, rt = c
            if n in keys["norm"]:
                kind = 0
            elif st in keys["stem"]:
                kind = 1
            elif rt in keys["root"]:
                kind = 2
            else:
                continue
            hits.append((m.start(), m.end(), kind))
        return hits

    @staticmethod
    def _phrase_span(text, phrase_tokens):
        """موضع العبارة في نص الحزمة (بداية أول كلمة ← نهاية آخر كلمة)، أو None."""
        toks = [(m.start(), m.end(), normalize(m.group(0))) for m in _WORD_RE.finditer(text)]
        n = len(phrase_tokens)
        if n == 0:
            return None
        for i in range(len(toks) - n + 1):
            if [t[2] for t in toks[i:i + n]] == phrase_tokens:
                return (toks[i][0], toks[i + n - 1][1])
        return None

    @staticmethod
    def _has_phrase(text, phrase_tokens):
        """هل العبارة موجودة فعلًا بكلماتها المتجاورة؟ (بعد التطبيع: تشكيل وهمزات)"""
        if not phrase_tokens:
            return True
        toks = ntok(text)
        n = len(phrase_tokens)
        if n == 1:
            return phrase_tokens[0] in toks
        for i in range(len(toks) - n + 1):
            if toks[i:i + n] == phrase_tokens:
                return True
        return False

    def snippet(self, page_text, hits, words=SNIPPET_WORDS):
        if not page_text:
            return {"snippet": "", "span": None, "marks": [], "hits": 0}
        if not hits:
            head = " ".join(page_text.split()[: words * 2])
            return {"snippet": head[:400], "span": None, "marks": [], "hits": 0}
        first = hits[0][0]
        start = max(0, first - 1)
        pre = list(_WORD_RE.finditer(page_text, 0, start))
        if len(pre) > words:
            start = pre[-words].start()
        tail = list(_WORD_RE.finditer(page_text, hits[0][1]))
        end = tail[words - 1].end() if len(tail) >= words else len(page_text)
        raw = page_text[start:end]
        lead = len(raw) - len(raw.lstrip())
        snip = raw.strip().replace("\n", " ").replace("\r", " ")
        marks = []
        for hs, he in hits:
            if hs < start or he > end:
                continue
            a, b = hs - start - lead, he - start - lead
            if 0 <= a < b <= len(snip):
                marks.append([a, b])
        return {"snippet": snip, "span": [hits[0][0], hits[0][1]], "marks": marks, "hits": len(hits)}

    def _quality(self, book):
        if not self.ts or not hasattr(self.ts, "stats"):
            return None
        st = self.ts.stats(book) or {}
        if not st:
            return None
        return {
            "chars_per_page": st.get("chars_per_page"),
            "mode": st.get("mode"),
            "note": "نص مستخرج آليًا (OCR) — غير مُدقَّق مقابل الصفحة المطبوعة",
        }

    # ---------- البحث ----------
    def search(self, query, limit=20, use_topics=True, explain=False, wide=False):
        t_start = time.perf_counter()
        words = ntok(query)
        if not words:
            return self._empty(query)
        norms, stems, roots = [], [], []
        for w in words:
            if w not in norms:
                norms.append(w)
            s = stem(w)
            if s not in stems:
                stems.append(s)
            r = root_key(w)
            if r not in roots:
                roots.append(r)
        keys = {"norm": set(norms), "stem": set(stems), "root": set(roots)}

        phrase_tokens = ntok(query) if len(ntok(query)) > 1 else None
        pool = self._direct(norms, stems, roots, limit=200, wide=wide)
        topics, expansion = [], []
        if use_topics and self.ti is not None:
            topics = self.ti.match_text(query)
            names = [t["topic"] for t in topics]
            expansion = self.ti.expansion_terms(names, exclude=words)
            if expansion:
                for cid, rec in self._topic(expansion, limit=200).items():
                    if cid not in pool:
                        rec["expanded_by"] = names
                        pool[cid] = rec

        ranked = sorted(pool.items(), key=lambda kv: (TIER_RANK[kv[1]["tier"]], -kv[1]["score"]))
        phrase_info = {"requested": bool(phrase_tokens), "checked": 0, "dropped": 0}
        if phrase_tokens:
            # فحص العبارة بعد مطابقة FTS: نستبعد من لا تحوي الكلمات متجاورة
            verified = []
            for cid, rec in ranked:
                row = self.con.execute("SELECT text FROM chunks WHERE cid=?", (cid,)).fetchone()
                if not row:
                    continue
                phrase_info["checked"] += 1
                if self._has_phrase(row[0], phrase_tokens):
                    verified.append((cid, rec))
                else:
                    phrase_info["dropped"] += 1
                if len(verified) >= limit:
                    break
            ranked = verified
        else:
            ranked = ranked[:limit]

        hits = []
        for cid, rec in ranked:
            row = self.con.execute(
                "SELECT book, pnums, text FROM chunks WHERE cid=?", (cid,)
            ).fetchone()
            if not row:
                continue
            book, pnums, text = row
            pnums = json.loads(pnums)
            all_hits = self._locate(text, keys)
            best = min((h[2] for h in all_hits), default=0)
            top = [(a, b) for a, b, k in all_hits if k == best]
            if phrase_tokens:
                pspan = self._phrase_span(text, phrase_tokens)
                if pspan:
                    top = [pspan]
            idx, s0, s1 = self._page_slice(text, top[0][0]) if top else (0, 0, 0)
            page_text = text[s0:s1]
            page_hits = [(a - s0, b - s0) for a, b in top if s0 <= a and b <= s1]
            sn = self.snippet(page_text, page_hits)
            page = pnums[idx] if idx < len(pnums) else pnums[-1]
            hit = {
                "book_id": book,
                "book_title": (self.books.get(book) or {}).get("title", book),
                "page": page,
                "tier": rec["tier"],
                "is_root": rec["tier"] in ("root", "topic_root"),
                "score": round(rec["score"], 4),
                "snippet": sn["snippet"],
                "span": sn["span"],
                "marks": sn["marks"],
                "hits_in_page": sn["hits"],
                "snippet_kind": "ocr",
                "verbatim": False,
                "ocr_quality": self._quality(book),
                "evidence": bool(rec.get("evidence", True)),
                "relaxed": bool(rec.get("relaxed", False)),
            }
            if rec["tier"].startswith("topic_"):
                hit["expanded_by"] = rec.get("expanded_by") or []
            hits.append(hit)

        return self._finish(query, norms, stems, roots, topics, expansion, hits, t_start, explain,
                            phrase_info)

    def _empty(self, query):
        return {
            "query": query, "normalized": "", "terms": {"norm": [], "stem": [], "root": []},
            "topics": [], "expansion_terms": [], "hits": [], "count": 0, "elapsed_ms": 0.0,
            "coverage": self.coverage(), "state": "no_match", "hint": "اكتب كلمة للبحث.",
        }

    def coverage(self):
        indexed = len(self.books)
        pages = sum((b.get("pages") or 0) for b in self.books.values())
        total = max(self.books_total, indexed)
        return {
            "books_total": total,
            "books_indexed": indexed,
            "books_pending": max(0, total - indexed),
            "pages_indexed": pages,
            "state": "complete" if indexed >= total else "partial",
        }

    def _finish(self, query, norms, stems, roots, topics, expansion, hits, t_start, explain=False,
                phrase_info=None):
        cov = self.coverage()
        if hits:
            state = "ok" if cov["state"] == "complete" else "partial_match"
            hint = ""
            if cov["state"] != "complete":
                hint = (f"بحثت في {cov['books_indexed']} كتابًا مفهرسًا من {cov['books_total']}، "
                        f"وفيه {cov['books_pending']} كتابًا لسه ما اتفهرستش.")
        else:
            if phrase_info and phrase_info["requested"] and phrase_info["dropped"]:
                state = "no_match"
                hint = (f"مفيش عبارة مطابقة. الكلمات موجودة في {phrase_info['dropped']} حزمة "
                        f"لكنها غير متجاورة بنفس الترتيب. جرّب كل كلمة لوحدها، أو كلمة أعم.")
            elif cov["books_pending"] > 0:
                state = "not_indexed_yet"
                hint = (f"مفيش نتائج في {cov['books_indexed']} كتابًا مفهرسًا. "
                        f"فيه {cov['books_pending']} كتابًا من {cov['books_total']} لسه ما اتفهرستش، "
                        f"والكلمة قد تكون فيها.")
            else:
                state = "no_match"
                hint = f"بحثت في {cov['books_indexed']} كتابًا ({cov['pages_indexed']} صفحة) ومفيش نتائج. جرّب كلمة أعم."
        out = {
            "query": query,
            "normalized": " ".join(norms),
            "terms": {"norm": norms, "stem": stems, "root": roots},
            "topics": topics,
            "expansion_terms": expansion,
            "hits": hits,
            "count": len(hits),
            "coverage": cov,
            "phrase": phrase_info or {"requested": False, "checked": 0, "dropped": 0},
            "state": state,
            "hint": hint,
            "elapsed_ms": round((time.perf_counter() - t_start) * 1000, 3),
        }
        if explain:
            c = {}
            for h in hits:
                c[h["tier"]] = c.get(h["tier"], 0) + 1
            out["tier_counts"] = c
        return out
