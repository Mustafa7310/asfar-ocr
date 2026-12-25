"""قياس ثانٍ على runner: هل فيه أي طريق يوتيوب بيشتغل من IP مركز بيانات؟

يجرّب:
1) عملاء مختلفة لسحب الترجمة.
2) مزوّد PO token (bgutil) مع عميل web.
3) مرايا Invidious (قائمة حديثة) و Piped.
4) نداء timedtext مباشر.

كل النتائج تُكتب في $GITHUB_STEP_SUMMARY (تُقرأ من صفحة الـrun) وفي out/probe2.json.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

VID = os.environ.get("VID", "KY21joKom5Y")
OUT = Path("out")
W = Path("work/p2")
OUT.mkdir(parents=True, exist_ok=True)
W.mkdir(parents=True, exist_ok=True)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
report: dict = {"video": VID, "tests": {}}


def sh(cmd: list[str], timeout: int = 180) -> tuple[int, str, str, float]:
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr, round(time.time() - t0, 1)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout", round(time.time() - t0, 1)


def errline(err: str) -> str:
    keep = [l for l in err.splitlines()
            if l.strip() and "Permission error" not in l and "Deprecated Feature" not in l]
    for line in reversed(keep):
        if "ERROR" in line or "bot" in line or "429" in line:
            return line.strip()[:200]
    return keep[-1].strip()[:200] if keep else ""


def get(url: str, timeout: int = 30, headers: dict | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(4_000_000)
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:  # noqa: BLE001
        return 0, b""


def caption_try(label: str, extra: list[str], auto: bool = True) -> dict:
    d = W / f"cap-{label}"
    d.mkdir(parents=True, exist_ok=True)
    flag = "--write-auto-subs" if auto else "--write-subs"
    cmd = ["yt-dlp", "--no-warnings", "--ignore-no-formats-error", *extra,
           "--skip-download", flag, "--sub-langs", "ar.*,ar", "--sub-format", "json3",
           "-o", str(d / "%(id)s.%(ext)s"), f"https://www.youtube.com/watch?v={VID}"]
    rc, _o, err, dt = sh(cmd, timeout=150)
    files = sorted(d.glob("*.json3"))
    res = {"rc": rc, "seconds": dt, "got": bool(files), "error": errline(err)}
    if files:
        data = json.loads(files[0].read_text(encoding="utf-8", errors="replace"))
        evs = [e for e in data.get("events", []) if (e.get("segs") or [])]
        res.update({"bytes": files[0].stat().st_size, "events": len(evs),
                    "sample": "".join(s.get("utf8", "") for s in (evs[2].get("segs") or []))[:80] if len(evs) > 2 else ""})
    return res


def main() -> int:
    rc, out, err, _ = sh(["yt-dlp", "--version"], timeout=60)
    report["yt_dlp"] = out.strip()

    # ١) عملاء مختلفة
    clients = ["web_safari", "web_embedded", "tv_embedded", "android_vr", "mweb", "ios", "web"]
    for c in clients:
        report["tests"][f"client_{c}"] = caption_try(
            c, ["--extractor-args", f"youtube:player_client={c}"])
        time.sleep(2)

    # ٢) PO token provider (bgutil)
    try:
        srv = subprocess.Popen(["npx", "--yes", "bgutil-ytdlp-pot-provider"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sh(["python", "-m", "pip", "install", "-q", "bgutil-ytdlp-pot-provider"], timeout=180)
        time.sleep(8)
        report["tests"]["pot_web"] = caption_try("pot-web", [
            "--extractor-args", "youtube:player_client=web",
            "--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"])
        report["tests"]["pot_mweb"] = caption_try("pot-mweb", [
            "--extractor-args", "youtube:player_client=mweb",
            "--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"])
        srv.terminate()
    except Exception as exc:  # noqa: BLE001
        report["tests"]["pot_error"] = f"{type(exc).__name__}: {exc}"[:200]

    # ٣) timedtext مباشر
    st, body = get(f"https://www.youtube.com/api/timedtext?v={VID}&lang=ar&kind=asr&fmt=json3")
    report["tests"]["timedtext_direct"] = {"status": st, "bytes": len(body)}

    # ٤) Invidious
    inv = {}
    st, body = get("https://api.invidious.io/instances.json?sort_by=health")
    if st == 200:
        try:
            for name, meta in json.loads(body):
                if meta.get("type") == "https" and meta.get("api"):
                    inv[meta.get("uri", f"https://{name}")] = meta.get("monitor", {}).get("uptime")
        except Exception:  # noqa: BLE001
            pass
    report["invidious_instances"] = list(inv)[:12]
    for base in list(inv)[:6]:
        st1, b1 = get(f"{base}/api/v1/captions/{VID}")
        st2, b2 = get(f"{base}/api/v1/videos/{VID}")
        captions = []
        if st2 == 200:
            try:
                captions = [c.get("label") for c in json.loads(b2).get("captions", [])]
            except Exception:  # noqa: BLE001
                pass
        report["tests"][f"invidious_{base}"] = {"captions_status": st1, "captions_bytes": len(b1),
                                                "video_status": st2, "labels": captions[:5]}
        time.sleep(1)

    # ٥) Piped
    st, body = get("https://piped-instances.kavin.rocks/")
    piped = []
    if st == 200:
        try:
            piped = [i.get("api_url") for i in json.loads(body) if i.get("api_url")][:5]
        except Exception:  # noqa: BLE001
            pass
    for api in piped:
        st1, b1 = get(f"{api}/streams/{VID}", timeout=40)
        subs = []
        if st1 == 200:
            try:
                subs = [s.get("name") for s in json.loads(b1).get("subtitles", [])]
            except Exception:  # noqa: BLE001
                pass
        report["tests"][f"piped_{api}"] = {"status": st1, "bytes": len(b1), "subtitles": subs[:5]}

    (OUT / "probe2.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    lines = ["# probe2 — هل فيه طريق شغّال من مركز بيانات؟", "",
             f"video: {VID} · yt-dlp {report['yt_dlp']}", "",
             "| الاختبار | نجح؟ | بايت | تفاصيل |", "|---|---|---|---|"]
    for k, v in report["tests"].items():
        if isinstance(v, dict):
            ok = "✅" if v.get("got") or v.get("bytes") else "—"
            detail = v.get("error") or v.get("labels") or v.get("subtitles") or v.get("status") or ""
            lines.append(f"| {k} | {ok} | {v.get('bytes', v.get('captions_bytes', ''))} | {str(detail)[:90]} |")
        else:
            lines.append(f"| {k} | — | | {str(v)[:90]} |")
    lines += ["", "Invidious instances:", ", ".join(report.get("invidious_instances", [])[:8])]
    summary = "\n".join(lines)
    (OUT / "PROBE2.md").write_text(summary + "\n", encoding="utf-8")
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
