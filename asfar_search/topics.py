"""الطبقة الموضوعية: كلمة المستخدم ← موضوع ← مصطلحاته، والبحث يتوسّع بها.

قاعدة الطلب الحاكمة: «الجذر يوسّع بس ما يشهدش». أي أن مطابقة الجذر تُدخل الصفحة
في البحث، لكنها لا تُحتسب شاهدًا على الموضوع. الشاهد يحتاج مطابقة حرفية (أو جذعية
قريبة) لمصطلح من مصطلحات الموضوع نفسه.

مصدر الموضوعات: topicCatalog في تطبيق أسفار نفسه
(asfar-flutter/lib/data/search_engine.dart) — ٣٠ موضوعًا — مضافًا إليه ملف
data/topics_extra.json بموضوعات وُلدت من مفردات هذه المكتبة تحديدًا.
"""

import json
import os

from .normalize import normalize, tokens as ntok
from .root import root_key, stem

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.path.dirname(HERE), "data")


def load_catalog(extra=True):
    with open(os.path.join(DATA, "topics.json"), encoding="utf-8") as fh:
        base = json.load(fh)
    topics = dict(base["topics"])
    if extra:
        p = os.path.join(DATA, "topics_extra.json")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as fh:
                more = json.load(fh)
            for name, terms in more["topics"].items():
                topics.setdefault(name, [])
                for t in terms:
                    if t not in topics[name]:
                        topics[name].append(t)
    return topics


class TopicIndex:
    """فهرس موضوعات صغير في الذاكرة: مفتاح مصطلح ← (موضوع، قوة المطابقة)."""

    def __init__(self, topics):
        self.topics = topics
        self.by_norm = {}   # مفتاح مطبع ← [(topic, strength)]
        self.by_stem = {}
        self.by_root = {}
        for name, terms in topics.items():
            for t in terms:
                n = normalize(t)
                if not n:
                    continue
                self._add(self.by_norm, n, name, "exact")
                self._add(self.by_stem, stem(n), name, "stem")
                self._add(self.by_root, root_key(n), name, "root")
        # مصطلحات كل موضوع مطبّعة، للتوسيع
        self.expand = {
            name: sorted({normalize(t) for t in terms if normalize(t)})
            for name, terms in topics.items()
        }

    @staticmethod
    def _add(index, key, name, strength):
        if not key:
            return
        bucket = index.setdefault(key, [])
        if all(b[0] != name for b in bucket):
            bucket.append((name, strength))

    def match_word(self, word):
        """يرجع [(topic, strength)] لكلمة واحدة: حرفي ثم جذعي ثم جذري."""
        n = normalize(word)
        if not n:
            return []
        if n in self.by_norm:
            return self.by_norm[n]
        s = stem(n)
        if s in self.by_stem:
            return self.by_stem[s]
        r = root_key(n)
        if r in self.by_root:
            return [(name, "root") for name, _ in self.by_root[r]]
        return []

    def match_text(self, text):
        """موضوعات نص كامل، مرتبة: أقوى دليل أولًا."""
        found = {}
        for w in ntok(text):
            for name, strength in self.match_word(w):
                rank = {"exact": 0, "stem": 1, "root": 2}[strength]
                if name not in found or rank < found[name][0]:
                    found[name] = (rank, strength)
        out = [{"topic": k, "strength": v[1]} for k, v in found.items()]
        out.sort(key=lambda x: (x["strength"] != "exact", x["strength"] != "stem", x["topic"]))
        return out

    def expansion_terms(self, topic_names, exclude=()):
        """مصطلحات الموضوعات المطلوبة، بعد استثناء ما في الاستعلام أصلًا."""
        ex = {normalize(t) for t in exclude}
        terms = []
        for name in topic_names:
            for t in self.expand.get(name, []):
                if t not in ex and t not in terms:
                    terms.append(t)
        return terms
