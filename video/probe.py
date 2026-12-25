"""قياس أولي: هل يوتيوب يسمح بسحب الترجمة أو الصوت من runner تابع لـ GitHub؟

يشغّل على runner عادي، ويطبع JSON بالنتائج:
- لكل عميل (ios/mweb/web/tv): هل نزلت الترجمة العربية؟ كام مقطع/حرف/بايت وكام ثانية.
- هل ينفع تنزيل الصوت؟ بأي عميل؟ ولا كله محظور.
- لو الصوت نزل: تفريغ بـ faster-whisper مع قياس الزمن ونسبة الزمن للصوت.

مفيش أي رفع ولا نشر هنا. الخرج artifact فقط.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

VID = os.environ.get("VID", "KY21joKom5Y")
PLAIN = os.environ.get("PLAIN", "FcGeHPmpGG0")
MODEL = os.environ.get("MODEL", "small")
OUT = Path("out")
OUT.mkdir(parents=True, exist_ok=True)
WORK = Path("work")
WORK.mkdir(parents=True, exist_ok=True)

CAPTION_CLIENTS = ["ios", "mweb", "web", "tv", "android"]
AUDIO_CLIENTS = ["ios", "mweb", "web", "android", "tv"]
INVIDIOUS = [
    "https://inv.nadeko.net",
    "https://yewtu.be",
    "https://invidious.nerdvpn.de",
]


def clean(stderr: str, limit: int = 300) -> str:
    lines = [
        l for l in stderr.splitlines()
        if l.strip() and "Permission error" not in l and "Deprecated Feature" not in l
    ]
    return lines[-1][:limit] if lines else ""


def run(cmd: list[str], timeout: int = 600) -> tuple[int, str, str, float]:
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr, round(time.time() - t0, 1)
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s", round(time.time() - t0, 1)


def parse_json3(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    segs = []
    for e in data.get("events", []):
        txt = "".join(s.get("utf8", "") for s in (e.get("segs") or [])).strip()
        if not txt:
            continue
        t0 = e.get("tStartMs", 0) / 1000.0
        t1 = t0 + (e.get("dDurationMs", 0) / 1000.0)
        segs.append({"t0": round(t0, 2), "t1": round(t1, 2), "text": txt})
    return segs


def probe_captions(vid: str) -> dict:
    res: dict = {"video_id": vid, "clients": {}}
    for c in CAPTION_CLIENTS:
        d = WORK / f"subs-{vid}-{c}"
        d.mkdir(parents=True, exist_ok=True)
        cmd = [
            "yt-dlp", "--no-warnings", "--ignore-no-formats-error",
            "--extractor-args", f"youtube:player_client={c}",
            "--skip-download", "--write-subs", "--write-auto-subs",
            "--sub-langs", "ar.*,ar", "--sub-format", "json3",
            "-o", str(d / "%(id)s.%(ext)s"),
            f"https://www.youtube.com/watch?v={vid}",
        ]
        rc, _out, err, dt = run(cmd, timeout=180)
        files = sorted(d.glob("*.json3"))
        entry: dict = {"rc": rc, "seconds": dt}
        if files:
            segs = parse_json3(files[0])
            entry.update({
                "file": files[0].name,
                "bytes": files[0].stat().st_size,
                "segments": len(segs),
                "chars": sum(len(s["text"]) for s in segs),
                "covered_seconds": segs[-1]["t1"] if segs else 0,
                "sample": [s["text"] for s in segs[2:7]],
            })
            res["clients"][c] = entry
            res["chosen"] = {"client": c, "file": str(files[0]), "segments": len(segs)}
            res["segments"] = segs
            return res
        entry["error"] = clean(err)
        res["clients"][c] = entry
    return res


def probe_audio(vid: str) -> dict:
    res: dict = {"video_id": vid, "clients": {}, "invidious": {}}
    d = WORK / f"audio-{vid}"
    d.mkdir(parents=True, exist_ok=True)
    for c in AUDIO_CLIENTS:
        args = ["yt-dlp", "--no-warnings", "--no-playlist"]
        if c:
            args += ["--extractor-args", f"youtube:player_client={c}"]
        args += ["-f", "bestaudio/best", "-x", "--audio-format", "m4a",
                 "-o", str(d / f"{c or 'default'}.%(ext)s"),
                 f"https://www.youtube.com/watch?v={vid}"]
        rc, _out, err, dt = run(args, timeout=240)
        got = sorted(d.glob(f"{c or 'default'}.*"))
        entry = {"rc": rc, "seconds": dt}
        if got and got[0].stat().st_size > 50_000:
            entry.update({"file": str(got[0]), "bytes": got[0].stat().st_size})
            res["clients"][c or "default"] = entry
            res["chosen"] = {"client": c or "default", "file": str(got[0])}
            return res
        entry["error"] = clean(err)
        res["clients"][c or "default"] = entry
    # بدائل: مرايا Invidious تعمل كوسيط للصوت
    for base in INVIDIOUS:
        target = d / "invidious.m4a"
        rc, _out, err, dt = run(
            ["curl", "-sSL", "--max-time", "180", "-o", str(target),
             f"{base}/latest_version?id={vid}&itag=140"], timeout=200)
        size = target.stat().st_size if target.exists() else 0
        res["invidious"][base] = {"rc": rc, "seconds": dt, "bytes": size}
        if rc == 0 and size > 200_000:
            res["chosen"] = {"client": f"invidious:{base}", "file": str(target)}
            return res
        if target.exists():
            target.unlink()
    return res


def transcribe(path: str, model_name: str) -> dict:
    from faster_whisper import WhisperModel

    t0 = time.time()
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    load_s = round(time.time() - t0, 1)
    t0 = time.time()
    segs, info = model.transcribe(path, language="ar", beam_size=5, vad_filter=True)
    out = []
    for s in segs:
        out.append({"t0": round(s.start, 2), "t1": round(s.end, 2), "text": s.text.strip()})
    trans_s = round(time.time() - t0, 1)
    dur = out[-1]["t1"] if out else 0
    return {
        "model": model_name,
        "load_seconds": load_s,
        "transcribe_seconds": trans_s,
        "audio_seconds": dur,
        "rtf": round(trans_s / dur, 2) if dur else None,
        "segments": len(out),
        "chars": sum(len(s["text"]) for s in out),
        "sample": [s["text"] for s in out[2:7]],
        "segments_out": out,
    }


def main() -> int:
    report: dict = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "runner": {
            "cpus": os.cpu_count(),
            "mem_gb": round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e9, 1),
        },
        "videos": {},
    }
    rc, out, _e, _dt = run(["yt-dlp", "--version"], timeout=60)
    report["runner"]["yt_dlp"] = out.strip()

    for label, vid in (("with_captions", VID), ("no_captions", PLAIN)):
        v: dict = {}
        print(f"### {label} {vid}: captions", flush=True)
        cap = probe_captions(vid)
        v["captions"] = {k: cap[k] for k in cap if k != "segments"}
        print(json.dumps(v["captions"].get("clients"), ensure_ascii=False), flush=True)

        print(f"### {label} {vid}: audio", flush=True)
        aud = probe_audio(vid)
        v["audio"] = aud
        print(json.dumps({k: aud[k] for k in aud if k != "segments"}, ensure_ascii=False), flush=True)

        if aud.get("chosen"):
            try:
                tr = transcribe(aud["chosen"]["file"], MODEL)
                v["whisper"] = {k: tr[k] for k in tr if k != "segments_out"}
                (OUT / f"transcript-{vid}-{MODEL}.json").write_text(
                    json.dumps({"videoId": vid, "lang": "ar", "model": MODEL,
                                "segments": tr["segments_out"]}, ensure_ascii=False, indent=1),
                    encoding="utf-8")
                print(json.dumps(v["whisper"], ensure_ascii=False), flush=True)
            except Exception as exc:  # noqa: BLE001
                v["whisper_error"] = f"{type(exc).__name__}: {exc}"[:400]
                print(v["whisper_error"], flush=True)
        report["videos"][label] = v

    (OUT / "probe.json").write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                    encoding="utf-8")

    lines = ["# قياس التفريغ من runner", "",
             f"CPUs: {report['runner']['cpus']} · RAM: {report['runner']['mem_gb']} GB · yt-dlp {report['runner']['yt_dlp']}", ""]
    for label, v in report["videos"].items():
        lines.append(f"## {label}")
        cap = v["captions"].get("chosen")
        if cap:
            cl = v["captions"]["clients"][cap["client"]]
            lines.append(f"- الترجمة: نجحت على عميل `{cap['client']}` — {cl['segments']} مقطع، "
                         f"{cl['chars']} حرف، {cl['bytes']} بايت، {cl['seconds']} ث")
        else:
            lines.append("- الترجمة: مفيش (كل العملاء فشلوا)")
            for c, e in v["captions"]["clients"].items():
                lines.append(f"  - `{c}`: {e.get('error', '')[:160]}")
        aud = v["audio"].get("chosen")
        if aud:
            lines.append(f"- الصوت: نزل عبر `{aud['client']}` — {os.path.getsize(aud['file'])//1024} كيلوبايت")
        else:
            lines.append("- الصوت: محظور (كل العملاء + مرايا Invidious فشلت)")
            for c, e in v["audio"]["clients"].items():
                lines.append(f"  - `{c}`: {e.get('error', '')[:160]}")
        w = v.get("whisper")
        if w:
            lines.append(f"- تفريغ {w['model']}: {w['transcribe_seconds']} ث لصوت {w['audio_seconds']} ث "
                         f"(RTF {w['rtf']})، تحميل النموذج {w['load_seconds']} ث، {w['chars']} حرف")
        if v.get("whisper_error"):
            lines.append(f"- تفريغ: خطأ {v['whisper_error']}")
    summary = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(summary + "\n", encoding="utf-8")
    print("\n" + summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
