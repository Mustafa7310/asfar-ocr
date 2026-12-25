#!/usr/bin/env python3
"""يبني فهرس البحث لمكتبة «كتبي» من نصوص OCR المنشورة — سكربت واحد لكل شيء.

يعمل في GitHub Actions بلا أي توكن محلي: يقرأ الإصدارات المنشورة عبر GitHub API
(بتوكن Actions التلقائي إن وُجد)، ينزّل نص كل كتاب في المانيفست، ويخرج:

  out/packs/<book>.pack            فهرس كتاب واحد (قاموس + postings، مضغوط)
  out/artifacts/packs-<shard>.tar.gz  حزم كل شارد في ملف واحد للرفع
  out/index.json                   مانيفست الفهرس: لكل كتاب صفحاته وحجمه وبصمته
  out/STATS.md                     الأرقام المقيسة للرفع والتقرير
  out/books.sqlite                 (اختياري --sqlite) قاعدة حزم للاستعلام المحلي

الاستئناف: كل كتاب مكتمل يُسجَّل في out/state.json، فإعادة التشغيل تكمل من حيث توقفت.

الاستخدام:
  python3 index_build.py --manifest manifest/manifest.json --out out
  python3 index_build.py --manifest manifest/manifest.json --out out --sqlite
"""

import argparse
import gzip
import hashlib
import json
import os
import sys
import tarfile
import time
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.dirname(_HERE))   # جذر المستودع حيث حزمة asfar_search
from asfar_search.build import SEP, lib_key, make_chunks          # noqa: E402
from asfar_search.normalize import tokens as ntok                # noqa: E402
from asfar_search.root import root_key, stem                     # noqa: E402

API_ROOT = "https://api.github.com"
MAGIC = b"ASFARIDX1"


# ---------------------------------------------------------------- شبكة
def _req(url, token, accept="application/vnd.github+json"):
    h = {"Accept": accept, "User-Agent": "asfar-index-builder"}
    if token:
        h["Authorization"] = "Bearer " + token
    return urllib.request.Request(url, headers=h)


def gh_json(url, token):
    with urllib.request.urlopen(_req(url, token), timeout=90) as r:
        return json.load(r)


def gh_download(url, dest, token):
    with urllib.request.urlopen(_req(url, token, "application/octet-stream"), timeout=300) as r, open(dest, "wb") as fh:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
    return os.path.getsize(dest)


def list_published(repo, token, prefix="ocr-v1-s"):
    """يرجع {book_id: (url, size)} لكل ملف jsonl.gz منشور."""
    out = {}
    page = 1
    while True:
        rels = gh_json(f"{API_ROOT}/repos/{repo}/releases?per_page=100&page={page}", token)
        if not rels:
            break
        for rel in rels:
            tag = rel.get("tag_name", "")
            if not tag.startswith(prefix):
                continue
            for a in rel.get("assets", []):
                n = a["name"]
                if n.endswith(".jsonl.gz"):
                    out[n[: -len(".jsonl.gz")]] = (a["browser_download_url"], a["size"])
        page += 1
        if len(rels) < 100:
            break
    return out


# ---------------------------------------------------------------- بايتات
def varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def read_pages(path):
    pages = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            pages.append((int(o.get("p", 0)), o.get("t") or ""))
    return pages


def tokenize_book(pages, chunk_pages):
    """صفحات الكتاب ← وحدات بحث (حزم) بثلاثة حقول: حرفي، جذع، جذر."""
    docs = []
    for p0, p1, pnums, text in make_chunks(pages, chunk_pages):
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
        docs.append({"p0": p0, "p1": p1, "pnums": json.loads(pnums),
                     "t": toks, "s": stems, "r": roots})
    return docs


def pack_docs(docs):
    """يبني ملف pack لكتاب واحد من وحداته: قاموس + postings لكل حقل."""
    header = {
        "version": 1,
        "chunks": [[d["p0"], d["p1"], d["pnums"]] for d in docs],
        "doclen": {f: [len(d[f]) for d in docs] for f in ("t", "s", "r")},
        "fields": {},
    }
    payload = bytearray()
    for f in ("t", "s", "r"):
        postings = {}
        for i, d in enumerate(docs):
            for tok in d[f]:
                lst = postings.setdefault(tok, [])
                if lst and lst[-1][0] == i:
                    lst[-1][1] += 1
                else:
                    lst.append([i, 1])
        terms = sorted(postings)
        dbytes, pbytes = bytearray(), bytearray()
        off = 0
        for term in terms:
            tb = term.encode("utf-8")
            lst = postings[term]
            dbytes += varint(len(tb)) + tb + varint(len(lst)) + varint(off)
            prev = 0
            for docid, tf in lst:
                pbytes += varint(docid - prev) + varint(tf)
                prev = docid
            off = len(pbytes)
        header["fields"][f] = {"terms": len(terms), "dict_len": len(dbytes), "post_len": len(pbytes)}
        payload += dbytes + pbytes
    hb = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    blob = MAGIC + varint(len(hb)) + hb + bytes(payload)
    return gzip.compress(blob, 9), len(docs), len(blob)


class Aggregate:
    """فهرس مجمّع لعدة كتب: قاموس مشترك + postings بمعرّفات حزم عالمية + جدول كتب.

    الذاكرة محكومة بعدد المصطلحات لا بعدد الكلمات: كل مصطلح يحمل bytearray صغيرًا
    من postings، والحزم تُمرَّر واحدة واحدة.
    """

    def __init__(self, chunk_pages):
        self.chunk_pages = chunk_pages
        self.fields = {f: {} for f in ("t", "s", "r")}      # term -> bytearray
        self.last = {f: {} for f in ("t", "s", "r")}        # term -> آخر docid
        self.chunks = []                                    # [book_idx, p0, p1, pnums]
        self.books = []
        self.doclen = {f: [] for f in ("t", "s", "r")}
        self.df = {f: {} for f in ("t", "s", "r")}          # term -> عدد الحزم التي تحويه

    def __len__(self):
        return len(self.books)

    def add_book(self, rec, docs):
        book_idx = len(self.books)
        self.books.append({"id": rec["id"], "title": rec["title"], "library": rec["library"],
                           "pages": rec["pages"], "chars": rec["chars"],
                           "first_chunk": len(self.chunks), "chunks": len(docs)})
        for d in docs:
            docid = len(self.chunks)
            for f in ("t", "s", "r"):
                post, last = self.fields[f], self.last[f]
                counts = {}
                for tok in d[f]:
                    counts[tok] = counts.get(tok, 0) + 1
                for tok, tf in counts.items():
                    buf = post.get(tok)
                    if buf is None:
                        buf = post[tok] = bytearray()
                        last[tok] = 0        # القارئ يبدأ prev=0، فالفرق الأول = docid نفسه
                    buf += varint(docid - last[tok]) + varint(tf)
                    last[tok] = docid
                    self.df[f][tok] = self.df[f].get(tok, 0) + 1
                self.doclen[f].append(len(d[f]))
            self.chunks.append([book_idx, d["p0"], d["p1"], d["pnums"]])

    def write(self, path):
        header = {
            "version": 2,
            "kind": "aggregate",
            "chunk_pages": self.chunk_pages,
            "books": self.books,
            "chunks": self.chunks,
            "doclen": self.doclen,
            "fields": {},
        }
        payload = bytearray()
        for f in ("t", "s", "r"):
            post = self.fields[f]
            terms = sorted(post)
            dbytes = bytearray()
            pbytes = bytearray()
            off = 0
            for term in terms:
                tb = term.encode("utf-8")
                body = bytes(post[term])
                dbytes += varint(len(tb)) + tb + varint(self.df[f][term]) + varint(off)
                pbytes += body
                off = len(pbytes)
            header["fields"][f] = {"terms": len(terms), "dict_len": len(dbytes), "post_len": len(pbytes)}
            payload += dbytes + pbytes
        hb = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        blob = MAGIC + varint(len(hb)) + hb + bytes(payload)
        with open(path, "wb") as fh:
            fh.write(gzip.compress(blob, 9))
        return len(blob)


# ---------------------------------------------------------------- بناء
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True, help="مانيفست المكتبة (v3)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--repo", default="Mustafa7310/asfar-ocr")
    ap.add_argument("--chunk-pages", type=int, default=16)
    ap.add_argument("--work", default=None, help="مجلد التنزيل المؤقت")
    ap.add_argument("--shard-size", type=int, default=50, help="عدد الكتب في كل ملف tar")
    ap.add_argument("--books-per-pack", type=int, default=100,
                    help="عدد الكتب في الفهرس المجمّع (0 = بلا تجميع)")
    ap.add_argument("--limit", type=int, default=0, help="للتجربة: أول N كتاب")
    args = ap.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    work = args.work or os.path.join(args.out, "work")
    for d in (args.out, work, os.path.join(args.out, "packs"),
              os.path.join(args.out, "artifacts"), os.path.join(args.out, "aggregates")):
        os.makedirs(d, exist_ok=True)

    man = json.load(open(args.manifest, encoding="utf-8"))
    books = man["books"] if isinstance(man, dict) else man
    if args.limit:
        books = books[: args.limit]
    wanted = {b["id"]: b for b in books}
    print(f"manifest: {len(wanted)} كتابًا", flush=True)

    published = list_published(args.repo, token)
    print(f"published: {len(published)} ملفًا", flush=True)

    state_path = os.path.join(args.out, "state.json")
    state = json.load(open(state_path)) if os.path.exists(state_path) else {"done": {}, "missing": []}
    t0 = time.time()
    totals = {"books": 0, "pages": 0, "chars": 0, "chunks": 0, "pack_bytes": 0}
    agg = None
    aggregates = []

    for i, (bid, meta) in enumerate(sorted(wanted.items()), 1):
        if bid in state["done"]:
            rec = state["done"][bid]
        else:
            if bid not in published:
                state["missing"].append(bid)
                continue
            url, _size = published[bid]
            local = os.path.join(work, bid + ".jsonl.gz")
            if not os.path.exists(local):
                gh_download(url, local, token)
            pages = read_pages(local)
            chars = sum(len(t) for _p, t in pages)
            docs = tokenize_book(pages, args.chunk_pages)
            blob, nchunks, raw = pack_docs(docs)
            pack_path = os.path.join(args.out, "packs", bid + ".pack")
            with open(pack_path, "wb") as fh:
                fh.write(blob)
            rec = {
                "id": bid,
                "title": meta.get("title", bid),
                "library": meta.get("library") or "default",
                "pages": len(pages),
                "chars": chars,
                "chunks": nchunks,
                "pack": f"packs/{bid}.pack",
                "pack_bytes": len(blob),
                "raw_bytes": raw,
                "sha256": hashlib.sha256(blob).hexdigest()[:16],
            }
            if args.books_per_pack:
                if agg is None:
                    agg = Aggregate(args.chunk_pages)
                agg.add_book(rec, docs)
                if len(agg) >= args.books_per_pack:
                    agg_path = os.path.join(args.out, "aggregates", f"agg-s{len(aggregates):02d}.pack")
                    raw_bytes = agg.write(agg_path)
                    aggregates.append({
                        "file": f"aggregates/agg-s{len(aggregates):02d}.pack",
                        "bytes": os.path.getsize(agg_path),
                        "raw_bytes": raw_bytes,
                        "books": len(agg),
                        "chunks": len(agg.chunks),
                        "sha256": hashlib.sha256(open(agg_path, "rb").read()).hexdigest()[:16],
                        "first_book": agg.books[0]["id"],
                        "last_book": agg.books[-1]["id"],
                    })
                    print(f"aggregate agg-s{len(aggregates)-1:02d}: "
                          f"{os.path.getsize(agg_path)/1e6:.1f} MB, {len(agg)} كتب, {len(agg.chunks)} حزمة", flush=True)
                    agg = None
            state["done"][bid] = rec
            with open(state_path, "w", encoding="utf-8") as fh:
                json.dump(state, fh, ensure_ascii=False)
            try:
                os.remove(local)          # ما نحتفظش بالنص بعد الفهرسة
            except OSError:
                pass
        totals["books"] += 1
        totals["pages"] += rec["pages"]
        totals["chars"] += rec["chars"]
        totals["chunks"] += rec["chunks"]
        totals["pack_bytes"] += rec["pack_bytes"]
        if i % 25 == 0:
            print(f"  {i}/{len(wanted)} books, {totals['pages']} pages, "
                  f"{totals['pack_bytes']/1e6:.1f} MB, {time.time()-t0:.0f}s", flush=True)

    # آخر مجمّع لو فيه كتب أقل من الحد
    if agg is not None and len(agg):
        agg_path = os.path.join(args.out, "aggregates", f"agg-s{len(aggregates):02d}.pack")
        raw_bytes = agg.write(agg_path)
        aggregates.append({
            "file": f"aggregates/agg-s{len(aggregates):02d}.pack",
            "bytes": os.path.getsize(agg_path),
            "raw_bytes": raw_bytes,
            "books": len(agg),
            "chunks": len(agg.chunks),
            "sha256": hashlib.sha256(open(agg_path, "rb").read()).hexdigest()[:16],
            "first_book": agg.books[0]["id"],
            "last_book": agg.books[-1]["id"],
        })
        print(f"aggregate agg-s{len(aggregates)-1:02d}: {os.path.getsize(agg_path)/1e6:.1f} MB, "
              f"{len(agg)} كتب, {len(agg.chunks)} حزمة", flush=True)

    # تجميع الحزم في ملفات رفع (<١٠٠٠ أصل لكل إصدار، وكل ملف صغير)
    items = sorted(state["done"].values(), key=lambda r: r["id"])
    shards = [items[i: i + args.shard_size] for i in range(0, len(items), args.shard_size)]
    artifacts = []
    for n, group in enumerate(shards):
        name = f"packs-s{n:02d}.tar.gz"
        path = os.path.join(args.out, "artifacts", name)
        with tarfile.open(path, "w:gz") as tar:
            for rec in group:
                tar.add(os.path.join(args.out, rec["pack"]), arcname=rec["pack"])
        artifacts.append({"name": name, "bytes": os.path.getsize(path), "books": len(group)})
        print(f"artifact {name}: {os.path.getsize(path)/1e6:.1f} MB, {len(group)} كتب", flush=True)

    index = {
        "schema": 1,
        "chunk_pages": args.chunk_pages,
        "books": len(items),
        "pages": totals["pages"],
        "chars": totals["chars"],
        "chunks": totals["chunks"],
        "pack_bytes": totals["pack_bytes"],
        "missing_books": state["missing"],
        "artifacts": artifacts,
        "aggregates": aggregates,
        "books_per_pack": args.books_per_pack,
        "book_index": {r["id"]: {k: r[k] for k in ("title", "library", "pages", "chars", "chunks", "pack", "pack_bytes", "sha256")} for r in items},
    }
    with open(os.path.join(args.out, "index.json"), "w", encoding="utf-8") as fh:
        json.dump(index, fh, ensure_ascii=False)

    stats = [
        "# فهرس البحث — أرقام البناء",
        "",
        f"- الكتب المفهرسة: **{index['books']}**",
        f"- الصفحات: **{index['pages']:,}**",
        f"- الحروف: **{index['chars']:,}**",
        f"- الحزم (١٦ صفحة): **{index['chunks']:,}**",
        f"- حجم الحزم المضغوط: **{index['pack_bytes']/1e6:.1f} ميجا** "
        f"({index['pack_bytes']/max(1,index['pages']):.0f} بايت/صفحة)",
        f"- ملفات الرفع: **{len(artifacts)}** ملفًا، أكبر واحد "
        f"**{max((a['bytes'] for a in artifacts), default=0)/1e6:.1f} ميجا**",
        f"- فهارس مجمّعة: **{len(aggregates)}** ملفًا"
        + (f"، أكبر واحد **{max((a['bytes'] for a in aggregates), default=0)/1e6:.1f} ميجا**"
           if aggregates else ""),
        f"- كتب بلا نص منشور: **{len(state['missing'])}**",
        f"- زمن البناء: **{(time.time()-t0)/60:.1f} دقيقة**",
        "",
    ]
    with open(os.path.join(args.out, "STATS.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(stats))
    print("\n".join(stats), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
