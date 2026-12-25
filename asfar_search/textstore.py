"""مخزن نصوص الصفحات: يقرأ من ملفات OCR الأصلية <book-id>.jsonl.gz بلا تكرارها في الفهرس.

الفهرس لا يحتفظ بنص الصفحات (النص الخام ~300 ميجا للمكتبة كلها)؛ يحتفظ فقط بأرقام
الصفحات وروابطها إلى ملف الكتاب. عند الحاجة إلى مقتطف تُقرأ الصفحة من ملفها،
ويُحتفظ بالكتاب كاملًا في الذاكرة مؤقتًا (كل كتاب بضعة مئات من الكيلوبايت).
"""

import gzip
import json
import os
from collections import OrderedDict


class TextStore:
    def __init__(self, sources, cache_books=8):
        # sources: {book_id: path_to_jsonl_gz}
        self.sources = dict(sources)
        self.cache = OrderedDict()
        self.cache_books = cache_books

    @classmethod
    def from_dir(cls, directory):
        src = {}
        for name in sorted(os.listdir(directory)):
            if name.endswith(".jsonl.gz"):
                src[name[: -len(".jsonl.gz")]] = os.path.join(directory, name)
        return cls(src)

    def _load(self, book_id):
        if book_id in self.cache:
            self.cache.move_to_end(book_id)
            return self.cache[book_id]
        path = self.sources.get(book_id)
        if not path or not os.path.exists(path):
            pages = {}
        else:
            pages = {}
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    pages[int(obj.get("p", 0))] = obj.get("t") or ""
        self.cache[book_id] = pages
        if len(self.cache) > self.cache_books:
            self.cache.popitem(last=False)
        return pages

    def page(self, book_id, page_no):
        return self._load(book_id).get(int(page_no), "")

    def stats(self, book_id):
        path = self.sources.get(book_id)
        if not path:
            return {}
        sp = path[: -len(".jsonl.gz")] + ".stats.json"
        if os.path.exists(sp):
            try:
                with open(sp, encoding="utf-8") as fh:
                    return json.load(fh)
            except ValueError:
                return {}
        return {}
