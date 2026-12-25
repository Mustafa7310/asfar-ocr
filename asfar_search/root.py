"""تجذيع عربي خفيف — نفس فكرة lib/core/ar_root.dart في تطبيق أسفار.

الفكرة المعلنة في الطلب: «شيل السوابق واللواحق وحروف العلة». هذه الوحدة تفعلها
على ثلاث درجات، من الأدق إلى الأوسع:

  normalize → «الْحَياة» = «الحياه»
  stem      → تجريد السوابق واللواحق مع إبقاء حروف العلة: «الحياه» = «حيا»
  root_key  → هيكل الحروف الصحيحة: تُحذف حروف العلة (ا و ي) وتُدمج المضعّفات،
              فتصير «زواج» و«يتزوج» و«الزوج» = «زج»

هذا تجذيع سطحي متساهل، لا محلل صرفي: لا يستنتج جذورًا ثلاثية بدقة ولا يميز
الأوزان. لذلك — وهذا شرط في الطلب — نتائج الجذر تُرتَّب بعد الحرفي دايمًا،
وتُوسم «root»، ولا تُقبل شاهدًا على موضوع.
"""

from .normalize import normalize

# سوابق مركّبة أولًا (الأطول أولًا)، ثم المفردة.
_PREFIXES = (
    "وبال", "وكال", "فبال", "ولل", "وال", "بال", "كال", "فال", "لل", "ال",
    "است", "فاست", "وست", "ست", "ان", "اف",
    "و", "ف", "ب", "ك", "ل", "سي", "سن", "سوف",
    "ي", "ت", "ن", "ا", "م",
)

# حروف المضارعة/الأسماء التي لا تُجرَّد إذا بدأ الباقي بحرف علة («توبة» ليست «وبة»).
_FORM_LETTERS = {"ي", "ت", "ن", "ا", "م"}

_SUFFIXES = (
    "هما", "كما", "تما", "وها", "وهم", "وهن",
    "ها", "هم", "هن", "كم", "كن", "نا", "ني", "يه",
    "ات", "ون", "ين", "ان", "وا", "تم", "تن", "تي", "ية",
    "ه", "ة", "ي", "ك", "ت", "ا", "و", "ن",
)

_WEAK = {"\u0627", "\u0648", "\u064a", "\u0621"}   # ا و ي ء
_MIN = 3          # أقل طول يبقى بعد التجريد


def _strip_prefix(tok):
    for p in _PREFIXES:
        if not tok.startswith(p):
            continue
        if len(tok) - len(p) < _MIN:
            continue
        rest = tok[len(p):]
        if rest in _PREFIXES or rest in _SUFFIXES:
            continue
        # «توبة» ليست «وبة»: لا تُجرَّد حرف مضارعة/BOD إذا بدأ الباقي بحرف علة وكان قصيرًا
        if len(p) == 1 and p in _FORM_LETTERS and rest[0] in _WEAK and len(rest) <= 3:
            continue
        return rest
    return tok


def _strip_suffix(tok):
    for s in _SUFFIXES:
        if not tok.endswith(s):
            continue
        if len(tok) - len(s) < _MIN:
            continue
        rest = tok[: len(tok) - len(s)]
        if rest in _PREFIXES or rest in _SUFFIXES:
            continue
        return rest
    return tok


def _strip_suffix2(tok):
    """لاحقة ثانية، فقط للواحق الطويلة (ات، ون، ين، ان، ها، هم، نا…) لا للحروف المفردة."""
    for s in _SUFFIXES:
        if len(s) < 2 or not tok.endswith(s):
            continue
        if len(tok) - len(s) < _MIN:
            continue
        rest = tok[: len(tok) - len(s)]
        if rest in _PREFIXES or rest in _SUFFIXES:
            continue
        return rest
    return tok


def stem(word):
    """تجريد السوابق واللواحق مع إبقاء حروف العلة (الدرجة الوسطى)."""
    tok = normalize(word)
    if not tok:
        return ""
    tok = tok.split()[0]
    if len(tok) <= 3:
        return tok
    cur = _strip_prefix(tok)
    cur = _strip_prefix(cur)      # سابقة ثانية: يتــ، استــ، الانــ
    cur = _strip_suffix(cur)
    nxt = _strip_suffix2(cur)     # لاحقة ثانية: ــاتها، ــينهم
    if len(nxt) >= _MIN:
        cur = nxt
    return cur if len(cur) >= _MIN else tok


def _skeleton(word):
    """هيكل الحروف الصحيحة: حذف حروف العلة (ا و ي ء) ودمج المضعّف وحذف الهاء الطرفية."""
    out = []
    for ch in word:
        if ch in _WEAK:
            continue
        if out and out[-1] == ch:      # تضعيف: علّم = علم
            continue
        out.append(ch)
    while out and out[-1] == "\u0647":
        out.pop()
    return "".join(out)


def root_key(word):
    """الجذر التقريبي. يرجع الجذع نفسه إذا كان الهيكل أقصر من حرفين."""
    tok = normalize(word)
    if not tok:
        return ""
    tok = tok.split()[0]
    st = stem(tok)
    sk = _skeleton(st)
    return sk if len(sk) >= 2 else st


def analyze(word):
    """تفصيل مفيد للتشخيص والعرض: الكلمة، المطبع، الجذع، الجذر."""
    n = normalize(word)
    return {"word": word, "norm": n, "stem": stem(n), "root": root_key(n)}
