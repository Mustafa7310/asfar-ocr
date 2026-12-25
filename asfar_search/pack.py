"""صيغة التخزين المضغوطة: قاموس مصطلحات + postings، بلا SQLite وبلا أي مكتبة خارجية.

الملف الناتج ملف واحد قابل للتنزيل من أي استضافة ثابتة، ويفكّ ضغطه القارئ في الذاكرة.
الهدف: أصغر حجم ممكن للمكتبة كلها مع بقاء الاستعلام فوريًا.

التخطيط (بعد gzip):
  b'ASFARIDX1'
  varint(len(header_json)) + header_json (utf-8)
  [قسم لكل حقل: lit / stem / root]
     قاموس: لكل مصطلح (مرتب): varint(len)+bytes, varint(df), varint(offset)
     postings: لكل مصطلح: df مرة: varint(docid_delta), varint(tf)

الترتيب داخل القاموس مفروز، فيمكن البحث الثنائي دون تحميل القاموس كله.
"""

import gzip
import json
import math
import os
import struct

MAGIC = b"ASFARIDX1"


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _read_varint(buf, i):
    shift = 0
    val = 0
    while True:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7


def _tokenize_pages(data_dir):
    from .build import iter_pages
    from .normalize import tokens as ntok
    from .root import root_key, stem

    books = []
    for name in sorted(os.listdir(data_dir)):
        if not name.endswith(".jsonl.gz"):
            continue
        bid = name[: -len(".jsonl.gz")]
        for page_no, text in iter_pages(os.path.join(data_dir, name)):
            toks = ntok(text)
            stems, roots = [], []
            seen_s, seen_r = set(), set()
            for t in toks:
                s = stem(t)
                if s not in seen_s:
                    seen_s.add(s)
                    stems.append(s)
                r = root_key(t)
                if r not in seen_r:
                    seen_r.add(r)
                    roots.append(r)
            books.append({"book": bid, "page": page_no, "t": toks, "s": stems, "r": roots})
    return books


def build_pack(data_dir, out_path, fields=("t", "s", "r")):
    """يبني الملف المضغوط من ملفات OCR مباشرة (مستقلًا عن قاعدة SQLite)."""
    docs = _tokenize_pages(data_dir)
    header = {
        "version": 1,
        "docs": [[d["book"], d["page"]] for d in docs],
        "doclen": {f: [len(d[f]) for d in docs] for f in fields},
        "fields": {},
    }
    payload = bytearray()

    for f in fields:
        postings = {}
        for i, d in enumerate(docs):
            for tok in d[f]:
                lst = postings.setdefault(tok, [])
                if lst and lst[-1][0] == i:
                    lst[-1][1] += 1
                else:
                    lst.append([i, 1])
        terms = sorted(postings)
        dict_bytes = bytearray()
        post_bytes = bytearray()
        off = 0
        for term in terms:
            lst = postings[term]
            tb = term.encode("utf-8")
            dict_bytes += _varint(len(tb)) + tb
            dict_bytes += _varint(len(lst)) + _varint(off)
            prev = 0
            for docid, tf in lst:
                post_bytes += _varint(docid - prev) + _varint(tf)
                prev = docid
            off += len(post_bytes) - (off if False else 0) * 0
            off = len(post_bytes)
        header["fields"][f] = {
            "terms": len(terms),
            "dict_len": len(dict_bytes),
            "post_len": len(post_bytes),
        }
        payload += dict_bytes + post_bytes

    header["terms"] = {f: header["fields"][f]["terms"] for f in fields}
    hb = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    blob = MAGIC + _varint(len(hb)) + hb + bytes(payload)
    with gzip.open(out_path, "wb", compresslevel=9) as fh:
        fh.write(blob)
    raw = os.path.getsize(out_path)
    return {
        "pack": out_path,
        "docs": len(docs),
        "terms": header["terms"],
        "raw_bytes": len(blob),
        "gz_bytes": raw,
        "gz_mb": round(raw / 1e6, 3),
        "bytes_per_page": round(raw / max(1, len(docs)), 1),
    }


class AggregateSearcher:
    """قارئ الفهرس المجمّع: بحث عبر عدة كتب من ملف واحد.

    يرجع لكل نتيجة: الكتاب، مدى الصفحات في الحزمة، ورقم الحزمة العالمية. تحديد
    الصفحة الدقيقة يتم عند العميل بعد جلب نص الكتاب (النص ليس داخل الفهرس).
    """

    def __init__(self, path, k1=1.2, b=0.75):
        with gzip.open(path, "rb") as fh:
            blob = fh.read()
        if not blob.startswith(MAGIC):
            raise ValueError("not an asfar pack")
        n, i = _read_varint(blob, len(MAGIC))
        self.header = json.loads(blob[i: i + n].decode("utf-8"))
        i += n
        if self.header.get("kind") != "aggregate":
            raise ValueError("not an aggregate pack")
        self.blob = blob
        self.books = self.header["books"]
        self.chunks = self.header["chunks"]
        self.doclen = self.header["doclen"]
        self.k1, self.b = k1, b
        self.maps, self.base = {}, {}
        pos = i
        for f in self.header["fields"]:
            info = self.header["fields"][f]
            dstart = pos
            dmap = {}
            j = dstart
            for _ in range(info["terms"]):
                ln, j = _read_varint(blob, j)
                term = blob[j: j + ln].decode("utf-8")
                j += ln
                df, j = _read_varint(blob, j)
                off, j = _read_varint(blob, j)
                dmap[term] = (df, off)
            self.maps[f] = dmap
            self.base[f] = dstart + info["dict_len"]
            pos = self.base[f] + info["post_len"]
        self.N = max(1, len(self.chunks))
        self.avgdl = {f: (sum(self.doclen[f]) / self.N if self.N else 1) for f in self.header["fields"]}

    def _postings(self, f, term):
        if term not in self.maps[f]:
            return None
        df, off = self.maps[f][term]
        i = self.base[f] + off
        prev, out = 0, []
        for _ in range(df):
            d, i = _read_varint(self.blob, i)
            tf, i = _read_varint(self.blob, i)
            prev += d
            out.append((prev, tf))
        return out

    def search(self, terms, field="t", limit=10):
        import math
        scores = {}
        for t in terms:
            hits = self._postings(field, t)
            if not hits:
                return []
            df, _ = self.maps[field][t]
            idf = math.log(1 + (self.N - df + 0.5) / (df + 0.5))
            avg = self.avgdl[field] or 1
            for docid, tf in hits:
                dl = self.doclen[field][docid] or 1
                s = idf * (tf * (self.k1 + 1)) / (tf + self.k1 * (1 - self.b + self.b * dl / avg))
                scores[docid] = scores.get(docid, 0.0) + s
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])[:limit]
        out = []
        for docid, sc in ranked:
            book_idx, p0, p1, pnums = self.chunks[docid]
            b = self.books[book_idx]
            out.append({"book_id": b["id"], "title": b.get("title", ""), "chunk": docid,
                        "p0": p0, "p1": p1, "pages": pnums, "score": round(sc, 4)})
        return out


class PackSearcher:
    """قارئ الصيغة المضغوطة: يفكّ الضغط في الذاكرة ويجيب بنفس BM25."""

    def __init__(self, path, k1=1.2, b=0.75):
        with gzip.open(path, "rb") as fh:
            blob = fh.read()
        if not blob.startswith(MAGIC):
            raise ValueError("not an asfar pack")
        n, i = _read_varint(blob, len(MAGIC))
        self.header = json.loads(blob[i: i + n].decode("utf-8"))
        i += n
        self.blob = blob
        self.docs = self.header["docs"]
        self.doclen = self.header["doclen"]
        self.k1, self.b = k1, b
        self.maps = {}
        self.base = {}
        pos = i
        for f in self.header["fields"]:
            info = self.header["fields"][f]
            dstart = pos
            dmap = {}
            j = dstart
            for _ in range(info["terms"]):
                ln, j = _read_varint(blob, j)
                term = blob[j: j + ln].decode("utf-8")
                j += ln
                df, j = _read_varint(blob, j)
                off, j = _read_varint(blob, j)
                dmap[term] = (df, off)
            self.maps[f] = dmap
            self.base[f] = dstart + info["dict_len"]
            pos = self.base[f] + info["post_len"]
        self.N = max(1, len(self.docs))
        self.avgdl = {f: (sum(self.doclen[f]) / self.N if self.N else 1) for f in self.header["fields"]}

    def _postings(self, f, term):
        if term not in self.maps[f]:
            return None
        df, off = self.maps[f][term]
        i = self.base[f] + off
        prev = 0
        out = []
        for _ in range(df):
            d, i = _read_varint(self.blob, i)
            tf, i = _read_varint(self.blob, i)
            prev += d
            out.append((prev, tf))
        return out

    def _score(self, f, term, hits):
        df, _ = self.maps[f][term]
        idf = math.log(1 + (self.N - df + 0.5) / (df + 0.5))
        avg = self.avgdl[f] or 1
        for docid, tf in hits:
            dl = self.doclen[f][docid] or 1
            s = idf * (tf * (self.k1 + 1)) / (tf + self.k1 * (1 - self.b + self.b * dl / avg))
            yield docid, s

    def search(self, terms, field="t", limit=10):
        scores = {}
        for t in terms:
            hits = self._postings(field, t)
            if not hits:
                return []
            for docid, s in self._score(field, t, hits):
                scores[docid] = scores.get(docid, 0.0) + s
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])[:limit]
        return [
            {"book_id": self.docs[d][0], "page": self.docs[d][1], "score": round(s, 4)}
            for d, s in ranked
        ]
