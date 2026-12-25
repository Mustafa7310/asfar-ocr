"""خط التفريغ النصي لفيديوهات «فيديوهاتي» — المرحلة الأولى: الترجمة (نص فقط، بلا صوت).

يأخذ قائمة فيديوهات ويطلع سجل لكل فيديو بالشكل المتفق عليه:
  {videoId, url, title, lang, segments:[{t0,t1,text}], status, at, source}

مصادر النص بالترتيب:
  1) yt-dlp مباشرة (manual subs ثم auto) — الأفضل لما يشتغل.
  2) مرايا Invidious عامة (API) — لما يوتيوب يحظر الـIP.
  3) فشل: status = no_captions أو blocked حسب سبب الفشل.

لا ينزّل صوت ولا يفرّغ. التفريغ الصوتي مسار منفصل.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
INVIDIOUS = [
    "https://yt.chocolatemoo53.com",
    "https://yewtu.be",
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://iv.melmac.space",
]
YT_CLIENTS = ["ios", "mweb", "web"]
GROUP_SECONDS = 18      # طول المقطع الواحد في الخرج
GROUP_CHARS = 240


def log(msg: str) -> None:
    print(msg, flush=True)


def http_get(url: str, timeout: int = 30) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:  # noqa: BLE001
        return 0, b""


def sh(cmd: list[str], timeout: int = 150) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


def errline(err: str) -> str:
    keep = [l for l in err.splitlines()
            if l.strip() and "Permission error" not in l and "Deprecated Feature" not in l]
    for line in reversed(keep):
        if "ERROR" in line or "bot" in line or "429" in line:
            return line.strip()[:200]
    return keep[-1].strip()[:200] if keep else ""


# ---------- قراءة الترجمة ----------

def parse_json3(text: str) -> list[dict]:
    data = json.loads(text)
    out = []
    for e in data.get("events", []):
        t = "".join(s.get("utf8", "") for s in (e.get("segs") or [])).strip()
        if not t:
            continue
        t0 = e.get("tStartMs", 0) / 1000.0
        out.append({"t0": t0, "t1": t0 + e.get("dDurationMs", 0) / 1000.0, "text": t})
    return out


def parse_vtt(text: str) -> list[dict]:
    out = []
    for block in text.split("\n\n"):
        if "-->" not in block:
            continue
        head, *rest = block.splitlines()
        m = re.search(r"(\d+):(\d+):([\d.]+)\s*-->\s*(\d+):(\d+):([\d.]+)", head)
        if not m:
            continue
        t0 = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        t1 = int(m.group(4)) * 3600 + int(m.group(5)) * 60 + float(m.group(6))
        txt = " ".join(re.sub(r"<[^>]+>", "", l) for l in rest).strip()
        txt = re.sub(r"\s+", " ", txt)
        if txt:
            out.append({"t0": t0, "t1": t1, "text": txt})
    return out


def dedupe(segs: list[dict]) -> list[dict]:
    """ترجمة يوتيوب التلقائية بتكرر السطر المتراكم؛ نشيل التكرار."""
    kept: list[dict] = []
    for s in segs:
        if not kept:
            kept.append(s)
            continue
        prev = kept[-1]["text"]
        cur = s["text"]
        if cur == prev:
            kept[-1]["t1"] = s["t1"]
        elif cur.startswith(prev):
            kept[-1] = {"t0": kept[-1]["t0"], "t1": s["t1"], "text": cur}
        elif prev.startswith(cur):
            kept[-1]["t1"] = s["t1"]
        else:
            kept.append(s)
    return kept


def group(segs: list[dict]) -> list[dict]:
    """تجميع المقاطع الصغيرة في مقاطع ~١٨ ثانية / ٢٤٠ حرف للبحث والتشغيل."""
    out: list[dict] = []
    cur: dict | None = None
    for s in segs:
        if cur is None:
            cur = dict(s)
            continue
        if (s["t1"] - cur["t0"] <= GROUP_SECONDS
                and len(cur["text"]) + len(s["text"]) + 1 <= GROUP_CHARS):
            cur["text"] = f"{cur['text']} {s['text']}"
            cur["t1"] = s["t1"]
        else:
            out.append(cur)
            cur = dict(s)
    if cur:
        out.append(cur)
    return [{"t0": round(s["t0"], 2), "t1": round(s["t1"], 2),
             "text": collapse_repeats(s["text"]).strip()}
            for s in out]



def collapse_repeats(text: str) -> str:
    """يوتيوب بيكرر عبارات جوه نفس المقطع؛ نشيل التكرار المتتالي."""
    toks = text.split()
    i = 0
    while i < len(toks):
        for k in range(min(10, (len(toks) - i) // 2), 1, -1):
            if toks[i:i + k] == toks[i + k:i + 2 * k]:
                del toks[i + k:i + 2 * k]
                break
        else:
            i += 1
    return " ".join(toks)


# ---------- المصادر ----------

def from_ytdlp(vid: str, work: Path) -> tuple[str, list[dict], str]:
    for auto in (False, True):
        for client in YT_CLIENTS:
            d = work / f"{vid}-{client}-{'auto' if auto else 'man'}"
            d.mkdir(parents=True, exist_ok=True)
            flag = "--write-auto-subs" if auto else "--write-subs"
            cmd = ["yt-dlp", "--no-warnings", "--ignore-no-formats-error",
                   "--extractor-args", f"youtube:player_client={client}",
                   "--skip-download", flag, "--sub-langs", "ar.*",
                   "--sub-format", "json3/vtt",
                   "-o", str(d / "%(id)s.%(ext)s"),
                   f"https://www.youtube.com/watch?v={vid}"]
            rc, _o, err = sh(cmd)
            files = sorted(list(d.glob("*.json3")) + list(d.glob("*.vtt")))
            if files:
                txt = files[0].read_text(encoding="utf-8", errors="replace")
                segs = parse_json3(txt) if files[0].suffix == ".json3" else parse_vtt(txt)
                if segs:
                    return ("captions_manual" if not auto else "captions_auto"), segs, ""
            if "429" in err:
                time.sleep(20)
    return "", [], "yt-dlp: مفيش ترجمة"


def from_invidious(vid: str) -> tuple[str, list[dict], str]:
    last = ""
    for base in INVIDIOUS:
        st, body = http_get(f"{base}/api/v1/captions/{vid}")
        if st != 200:
            last = f"{base}: HTTP {st}"
            continue
        try:
            caps = json.loads(body).get("captions", [])
        except Exception:  # noqa: BLE001
            last = f"{base}: رد غير مفهوم"
            continue
        ar = [c for c in caps if (c.get("languageCode", "").startswith("ar")
                                  or "Arabic" in (c.get("label") or ""))]
        if not ar:
            return "", [], "no_captions"
        label = ar[0].get("label") or "Arabic"
        st2, txt = http_get(f"{base}/api/v1/captions/{vid}?label={urllib.parse.quote(label)}", timeout=45)
        if st2 == 200 and txt:
            segs = parse_vtt(txt.decode("utf-8", "replace"))
            if segs:
                auto = "auto" in label.lower()
                return ("captions_auto" if auto else "captions_manual"), segs, ""
        last = f"{base}: نص الترجمة HTTP {st2}"
    return "", [], last or "invidious: فشل"


def title_of(vid: str) -> str:
    rc, out, _e = sh(["yt-dlp", "--no-warnings", "--ignore-no-formats-error",
                      "--extractor-args", "youtube:player_client=ios",
                      "--skip-download", "--print", "%(title)s",
                      f"https://www.youtube.com/watch?v={vid}"], timeout=90)
    return out.strip().splitlines()[0] if rc == 0 and out.strip() else ""


def one(vid: str, url: str, work: Path, want_title: str = "") -> dict:
    started = time.time()
    source, segs, err = from_ytdlp(vid, work)
    if not segs:
        source, segs, err2 = from_invidious(vid)
        if not segs:
            err = err2 if err2 else err
    rec = {
        "videoId": vid,
        "url": url or f"https://www.youtube.com/watch?v={vid}",
        "title": want_title or title_of(vid),
        "lang": "ar",
        "segments": group(dedupe(segs)) if segs else [],
        "status": "ok" if segs else ("no_captions" if err == "no_captions" else "failed"),
        "source": source or None,
        "error": None if segs else err[:200],
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "seconds": round(time.time() - started, 1),
    }
    if segs:
        rec["chars"] = sum(len(s["text"]) for s in rec["segments"])
    return rec


def video_id(url: str) -> str:
    m = re.search(r"(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else ""


def main(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", help="ملف فيه معرّفات أو روابط، سطر لكل فيديو")
    ap.add_argument("--out", default="out/video-texts.json")
    ap.add_argument("--work", default="work/texts")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--pause", type=int, default=3)
    ap.add_argument("--state", default="out/texts-state.json")
    args = ap.parse_args(argv)

    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    state_path = Path(args.state)
    state: dict = json.loads(state_path.read_text()) if state_path.exists() else {}

    items: list[str] = []
    if args.ids:
        for line in Path(args.ids).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            vid = video_id(line) or (line if re.fullmatch(r"[A-Za-z0-9_-]{11}", line) else "")
            if vid:
                items.append(vid)
    if args.limit:
        items = items[: args.limit]
    log(f"فيديوهات: {len(items)} · خلص قبل كده: {len(state)}")

    for i, vid in enumerate(items, 1):
        if vid in state and state[vid].get("status") == "ok":
            continue
        rec = one(vid, "", work)
        state[vid] = rec
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"[{i}/{len(items)}] {vid} → {rec['status']} ({rec.get('chars', 0)} حرف، "
            f"{len(rec['segments'])} مقطع، {rec['seconds']}ث)")
        time.sleep(args.pause)

    ok = {k: v for k, v in state.items() if v.get("status") == "ok"}
    payload = {
        "_meta": {
            "version": 1,
            "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "count": len(ok),
            "failed": len(state) - len(ok),
            "fields": "videoId → {url,title,lang,segments[{t0,t1,text}],status,at,source}",
        },
    }
    payload.update({k: {kk: vv for kk, vv in v.items() if kk != "seconds"} for k, v in ok.items()})
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"اتكتب {out} — {len(ok)} سجل ناجح من {len(state)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
