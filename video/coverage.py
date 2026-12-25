"""عيّنة تغطية: ١٠ فيديوهات عربية متنوعة — كام واحد عنده ترجمة عربية، وجودة النص.

يشتغل على runner: يبحث بنفسه عن الفيديوهات (IP جديد)، يجرّب الترجمة اليدوية ثم التلقائية،
ويطبع جدول تغطية + عيّنات نص. pacing بين الفيديوهات لتجنّب 429.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

W = Path("work/cov")
OUT = Path("out")
W.mkdir(parents=True, exist_ok=True)
OUT.mkdir(parents=True, exist_ok=True)
CLIENT = "ios"
PACE = int(os.environ.get("PACE", "8"))
WANT = int(os.environ.get("WANT", "10"))

QUERIES = [
    "ytsearch5:محاضرة دينية",
    "ytsearch3:خطبة قصيرة",
    "ytsearch3:شرح رياضيات بالعربي",
    "ytsearch3:أخبار اليوم مصر",
    "ytsearch3:بودكاست عربي حوار",
    "ytsearch3:تلاوة قرآن",
    "ytsearch3:مقطع مضحك قصير shorts",
    "ytsearch3:وثائقي عربي",
    "ytsearch3:دروس إنجليزي للمبتدئين",
    "ytsearch3:مراجعة موبايل عربي",
]


def sh(cmd: list[str], timeout: int = 150) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


def useful(err: str) -> str:
    keep = [l for l in err.splitlines()
            if l.strip() and "Permission error" not in l and "Deprecated Feature" not in l]
    for line in reversed(keep):
        if any(k in line for k in ("ERROR", "429", "bot", "subtitles", "format")):
            return line[:160]
    return keep[-1][:160] if keep else ""


def search(q: str) -> list[dict]:
    rc, out, err = sh(["yt-dlp", "--no-warnings", "--flat-playlist",
                       "--print", "%(id)s\t%(duration)s\t%(channel)s\t%(title)s", q], timeout=120)
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 4:
            rows.append({"id": parts[0], "dur": parts[1], "channel": parts[2], "title": parts[3]})
    if not rows:
        print("search failed:", q, useful(err), flush=True)
    return rows


def fetch(vid: str, auto: bool) -> tuple[list[Path], str]:
    d = W / f"{vid}-{'auto' if auto else 'manual'}"
    d.mkdir(parents=True, exist_ok=True)
    flag = "--write-auto-subs" if auto else "--write-subs"
    cmd = ["yt-dlp", "--no-warnings", "--ignore-no-formats-error",
           "--extractor-args", f"youtube:player_client={CLIENT}",
           "--skip-download", flag, "--sub-langs", "ar.*,ar",
           "--sub-format", "json3", "-o", str(d / "%(id)s.%(ext)s"),
           f"https://www.youtube.com/watch?v={vid}"]
    rc, _o, err = sh(cmd, timeout=150)
    files = sorted(d.glob("*.json3"))
    if not files and "429" in err:
        time.sleep(45)
        rc, _o, err = sh(cmd, timeout=150)
        files = sorted(d.glob("*.json3"))
    return files, err


def parse(path: Path) -> list[tuple[float, float, str]]:
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    segs = []
    for e in data.get("events", []):
        t = "".join(s.get("utf8", "") for s in (e.get("segs") or [])).strip()
        if not t:
            continue
        t0 = e.get("tStartMs", 0) / 1000.0
        segs.append((t0, t0 + e.get("dDurationMs", 0) / 1000.0, t))
    return segs


def main() -> int:
    cands: list[dict] = []
    seen: set[str] = set()
    for q in QUERIES:
        for r in search(q):
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            cands.append(r)
        time.sleep(2)
    print("candidates:", len(cands), flush=True)

    # تنويع: أطوال مختلفة + قنوات مختلفة
    picks: list[dict] = []
    used_ch: set[str] = set()
    for bucket_rule in (("short", 4), ("mid", 4), ("long", 3)):
        name, cap = bucket_rule
        got = 0
        for r in cands:
            try:
                dur = int(r["dur"])
            except (TypeError, ValueError):
                continue
            b = "short" if dur < 90 else "mid" if dur < 600 else "long"
            if b != name or got >= cap:
                continue
            if r["channel"] in used_ch:
                continue
            r["bucket"] = b
            picks.append(r)
            used_ch.add(r["channel"])
            got += 1
    picks = picks[:WANT]
    print("picks:", len(picks), flush=True)

    results = []
    for i, r in enumerate(picks):
        vid = r["id"]
        manual, err_m = fetch(vid, auto=False)
        kind, files, err = ("manual", manual, err_m)
        if not files:
            auto_files, err_a = fetch(vid, auto=True)
            kind, files, err = ("auto", auto_files, err_a) if auto_files else ("none", [], err_a)
        rec = {"id": vid, "dur": r["dur"], "channel": r["channel"], "title": r["title"], "kind": kind}
        if files:
            segs = parse(files[0])
            chars = sum(len(t) for _, _, t in segs)
            covered = segs[-1][1] if segs else 0
            rec.update({"segments": len(segs), "chars": chars, "covered_s": round(covered),
                        "chars_per_min": round(chars / (covered / 60)) if covered else 0,
                        "sample": [t for _, _, t in segs[1:4]]})
        else:
            rec["error"] = useful(err)
        results.append(rec)
        print(json.dumps(rec, ensure_ascii=False)[:500], flush=True)
        if i + 1 < len(picks):
            time.sleep(PACE + random.randint(0, 4))

    have = [r for r in results if r["kind"] != "none"]
    auto = [r for r in have if r["kind"] == "auto"]
    manual = [r for r in have if r["kind"] == "manual"]
    cpm = [r["chars_per_min"] for r in have if r.get("chars_per_min")]
    lines = ["# تغطية الترجمة العربية", "",
             f"- الفيديوهات المفحوصة: {len(results)}",
             f"- عندها ترجمة عربية: {len(have)} (يدوية {len(manual)}، تلقائية {len(auto)})",
             f"- بلا ترجمة: {len(results) - len(have)}",
             f"- متوسط الحروف/دقيقة للنص المتاح: {round(sum(cpm) / len(cpm)) if cpm else '—'}",
             "",
             "| # | الطول | النوع | حرف/دقيقة | العنوان |",
             "|---|------|------|-----------|---------|"]
    for i, r in enumerate(results, 1):
        lines.append(f"| {i} | {r['dur']}s | {r['kind']} | {r.get('chars_per_min', '—')} | {r['title'][:55]} |")
    for r in results:
        if r.get("sample"):
            lines += ["", f"**{r['title'][:70]}** ({r['kind']})", "```"] + r["sample"] + ["```"]
    summary = "\n".join(lines)
    (OUT / "COVERAGE.md").write_text(summary + "\n", encoding="utf-8")
    (OUT / "coverage.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n" + summary, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
