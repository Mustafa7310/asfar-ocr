"""OCR the Asfar «اقتباساتي» images (one release of quote images) with Waraqa.

One shard:
  python scripts/quotes_ocr.py --shard-index 0 --shard-count 8 --outdir out/quotes

Merge every shard into the deliverable:
  python scripts/quotes_ocr.py --merge --outdir out/quotes --out quotes-text.json

Output records are keyed by sha256 of the image bytes:
  {sha256, grid, w, h, chars, text, status, folder, name}
status: ok | suspect | non_arabic | empty  (pending when merged without text)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

AR = re.compile(r"[\u0621-\u064A]")
DIAC = re.compile(r"[\u064B-\u0652]")
LAT = re.compile(r"[A-Za-z]")
UA = "asfar-ocr/0.1"


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _headers(repo: str | None = None, auth: bool = True) -> dict[str, str]:
    """Only send the token when it belongs to the repo we read.

    A GITHUB_TOKEN is scoped to the workflow's own repository: sending it to another
    repository turns a public 200 into a 403, so it is dropped for foreign repos.
    """
    h = {"User-Agent": UA}
    tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    here = os.environ.get("GITHUB_REPOSITORY")
    if auth and tok and (not here or not repo or here.lower() == repo.lower()):
        h["Authorization"] = f"Bearer {tok}"
    return h


def _get(url: str, repo: str | None = None, timeout: int = 60):
    """GET with a token for our own repo, and a token-free retry on 403."""
    try:
        req = urllib.request.Request(url, headers=_headers(repo))
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403) and "Authorization" in _headers(repo):
            log(f"{e.code} with token, retrying without it: {url[:80]}")
            req = urllib.request.Request(url, headers=_headers(repo, auth=False))
            return urllib.request.urlopen(req, timeout=timeout)
        raise


def release_assets_html(repo: str, tag: str) -> list[dict]:
    """Read the public release page — no API, so no unauthenticated rate limit.

    https://github.com/<repo>/releases/expanded_assets/<tag> lists every asset link.
    """
    url = f"https://github.com/{repo}/releases/expanded_assets/{tag}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (asfar-ocr)"})
    with urllib.request.urlopen(req, timeout=120) as r:
        html = r.read().decode("utf-8", "replace")
    names = sorted(set(re.findall(r"/releases/download/" + re.escape(tag) + r"/([^\"'?#]+)", html)))
    out = [{"name": n, "url": f"https://github.com/{repo}/releases/download/{tag}/{n}", "bytes": 0} for n in names]
    log(f"{len(out)} assets from the release page")
    return out


def release_assets_api(repo: str, tag: str) -> list[dict]:
    url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
    out: list[dict] = []
    page = 1
    while True:
        with _get(f"{url}?per_page=100&page={page}", repo=repo) as r:
            d = json.load(r)
        assets = d.get("assets") or []
        out += [{"name": a["name"], "url": a["browser_download_url"], "bytes": a["size"]} for a in assets]
        if len(assets) < 100:
            break
        page += 1
    return out


def release_assets(repo: str, tag: str) -> list[dict]:
    """Release-page scraping first (no API quota), API only as a fallback."""
    try:
        assets = release_assets_html(repo, tag)
        if assets:
            return assets
        log("release page returned nothing, falling back to the API")
    except Exception as e:  # noqa: BLE001
        log(f"release page failed ({e}), falling back to the API")
    return release_assets_api(repo, tag)


def q2_assets(repo: str = "Mustafa7310/asfar-library-transfer", tag: str = "quotes2-large-files") -> list[dict]:
    """The quotes2 zips (55 archives) — read from the public release page, no API."""
    url = f"https://github.com/{repo}/releases/expanded_assets/{tag}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (asfar-ocr)"})
    with urllib.request.urlopen(req, timeout=120) as r:
        html = r.read().decode("utf-8", "replace")
    names = sorted(set(re.findall(r"/releases/download/" + re.escape(tag) + r"/([^\"'?#]+)", html)))
    return [{"name": n, "url": f"https://github.com/{repo}/releases/download/{tag}/{n}"}
            for n in names if n.lower().endswith(".zip")]


def unzip(zip_path: Path, dest: Path) -> list[Path]:
    import zipfile

    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(dest)
    return sorted(p for p in dest.rglob("*") if p.suffix.lower() in (".jpg", ".jpeg", ".png"))


def parts(name: str) -> tuple[str, str]:
    stem = name.rsplit(".", 1)[0]
    bits = stem.split("-")
    if len(bits) >= 3:
        return "-".join(bits[:2]), "-".join(bits[2:])
    return "", stem


def grid72(path: Path) -> list[float]:
    """9x8 area-weighted luminance grid, 1 decimal — the app's own fingerprint.

    Mirrors the Android implementation exactly: raw float luminance (0.299/0.587/0.114),
    fractional cell bounds, area weights, no PIL resize.
    """
    import math

    import numpy as np
    from PIL import Image, ImageOps

    im = ImageOps.exif_transpose(Image.open(path))
    w, h = im.size
    if w * h > 12_000_000:
        scale = math.sqrt(12_000_000 / (w * h))
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.BOX)
        w, h = im.size
    a = np.asarray(im.convert("RGBA"), dtype=np.float64)
    lum = 0.299 * a[:, :, 0] + 0.587 * a[:, :, 1] + 0.114 * a[:, :, 2]
    g = np.zeros((8, 9))
    for gy in range(8):
        y0, y1 = gy * h / 8, (gy + 1) * h / 8
        ys = list(range(int(math.floor(y0)), int(math.ceil(y1))))
        wy = np.array([min(y1, y + 1) - max(y0, y) for y in ys])
        keep = wy > 0
        ys = [y for y, k in zip(ys, keep) if k]
        wy = wy[keep]
        for gx in range(9):
            x0, x1 = gx * w / 9, (gx + 1) * w / 9
            xs = list(range(int(math.floor(x0)), int(math.ceil(x1))))
            wx = np.array([min(x1, x + 1) - max(x0, x) for x in xs])
            keepx = wx > 0
            xs = [x for x, k in zip(xs, keepx) if k]
            wx = wx[keepx]
            if not ys or not xs:
                continue
            g[gy, gx] = (wy @ lum[np.ix_(ys, xs)] @ wx) / (wy.sum() * wx.sum())
    return [round(float(v), 1) for v in g.reshape(-1)]


TITLE_WORDS = ("تأليف", "المؤلف", "الجزء", "سلسلة", "دار النشر", "الطبعة", "ترجمة")
VERSE = re.compile(r"\d+\s*[:\u0660-\u0669]\s*\d+|\u0660-\u0669]+\s*:\s*[\u0660-\u0669]+")


def kind_of(text: str, w: int = 0, h: int = 0) -> str:
    """page | cover | manuscript | blank | photo.

    cover only when it is a title page: fewer than 15 words with no quoted sentence and
    no verse reference, or fewer than 60 words that name a title-page field (تأليف، سلسلة،
    الجزء، الطبعة، دار النشر، ترجمة). Quoted verses and full sentences are pages.
    """
    t = (text or "").strip()
    toks = [x for x in re.split(r"\s+", t) if x]
    lines = t.count("\n") + 1 if t else 0
    mixed = sum(1 for x in toks if AR.search(x) and LAT.search(x)) / max(1, len(toks))
    if mixed >= 0.04 and len(t) >= 100:
        return "manuscript"
    if not t:
        return "blank"
    quoted = any(q in t for q in ("«", "»", '"', "“", "”")) or bool(VERSE.search(t))
    if len(toks) < 15 and lines < 6 and not quoted:
        return "cover"
    if len(toks) < 60 and any(wd in t for wd in TITLE_WORDS):
        return "cover"
    if len(t) < 60 and not quoted:
        return "photo"
    return "page"


def classify(text: str) -> str:
    ar = len(AR.findall(text))
    if len(text) < 40:
        return "empty"
    if ar < 40:
        return "non_arabic"
    toks = [t for t in re.split(r"\s+", text) if t]
    heavy = sum(1 for t in toks if len(DIAC.findall(t)) >= 3)
    onechar = sum(1 for t in toks if len(t) == 1)
    mixed = sum(1 for t in toks if AR.search(t) and LAT.search(t))
    if (heavy + onechar + mixed) / max(1, len(toks)) > 0.30:
        return "suspect"
    return "ok"


def ocr_batch(paths: list[Path], outdir: Path, workers: int) -> dict[int, str]:
    outdir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-c", "import sys; from waraqa.cli import main; sys.exit(main())",
        *[str(p) for p in paths], "-o", str(outdir), "--workers", str(workers), "--page", "--page-breaks",
    ]
    env = dict(os.environ)
    env.setdefault("OMP_NUM_THREADS", "1")
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    got: dict[int, str] = {}
    jl = outdir / "book.jsonl"
    if jl.exists():
        with open(jl, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                got[int(rec["page"]) - 1] = rec.get("text") or ""
    if proc.returncode != 0:
        log(f"waraqa rc={proc.returncode}: {proc.stderr[-300:]}")
    return got


def run_shard_q2(args) -> int:
    """Process whole zips: download, unpack, skip images we already have, OCR the rest."""
    known: set[str] = set()
    if args.known:
        with open(args.known, encoding="utf-8") as f:
            known = set(json.load(f).keys())
    zips = q2_assets()[args.shard_index :: args.shard_count]
    log(f"shard {args.shard_index}: {len(zips)} zips, {len(known)} known hashes")
    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"q2-{args.shard_index:02d}.jsonl"
    work = Path(args.workdir)
    work.mkdir(parents=True, exist_ok=True)
    for z in zips:
        zp = work / z["name"]
        if not (zp.exists() and zp.stat().st_size > 0):
            with _get(z["url"], timeout=600) as r, open(zp, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
        files = unzip(zp, work / z["name"].replace(".zip", ""))
        log(f"{z['name']}: {len(files)} images")
        pending: list[Path] = []
        for p in files:
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            if h in known:
                continue
            pending.append(p)
        for i in range(0, len(pending), args.batch):
            chunk = pending[i : i + args.batch]
            got: dict[str, str] = {}

            def attempt(sub: list[Path]) -> None:
                wq = work / "wq"
                shutil.rmtree(wq, ignore_errors=True)
                g = ocr_batch(sub, wq, args.workers)
                if g:
                    got.update(g)
                    return
                if len(sub) == 1:
                    log(f"  {sub[0].name}: failed alone")
                    return
                mid = len(sub) // 2
                attempt(sub[:mid])
                attempt(sub[mid:])

            attempt(chunk)
            with open(target, "a", encoding="utf-8") as f:
                for j, p in enumerate(chunk):
                    text = (got.get(j) or "").strip()
                    if j not in got:
                        continue
                    folder, name = parts(p.name)
                    w = h2 = 0
                    try:
                        from PIL import Image

                        with Image.open(p) as im:
                            w, h2 = im.size
                    except Exception:
                        pass
                    f.write(json.dumps({
                        "asset": p.name,
                        "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                        "grid": grid72(p),
                        "w": w,
                        "h": h2,
                        "chars": len(text),
                        "text": text,
                        "status": classify(text),
                        "kind": kind_of(text, w, h2),
                        "folder": folder,
                        "name": name,
                        "source": "q2",
                    }, ensure_ascii=False) + "\n")
        shutil.rmtree(work / z["name"].replace(".zip", ""), ignore_errors=True)
        zp.unlink(missing_ok=True)
    return 0


def run_shard(args) -> int:
    if args.mode == "q2":
        return run_shard_q2(args)
    if args.assets_file:
        raw = json.loads(Path(args.assets_file).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("assets") or []
        assets = sorted(({"name": a["name"], "url": a["browser_download_url"], "bytes": a["size"]} for a in raw),
                        key=lambda a: a["name"])
    else:
        assets = release_assets(args.repo, args.tag)
    if args.limit:
        assets = assets[: args.limit]
    mine = assets[args.shard_index :: args.shard_count]
    log(f"{len(assets)} images total, shard {args.shard_index}/{args.shard_count} has {len(mine)}")
    img = Path(args.workdir) / "img"
    img.mkdir(parents=True, exist_ok=True)

    def fetch(a: dict) -> None:
        p = img / a["name"]
        if p.exists() and p.stat().st_size > 0 and (not a["bytes"] or p.stat().st_size == a["bytes"]):
            return
        tmp = p.with_suffix(p.suffix + ".part")
        with _get(a["url"], timeout=180) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        tmp.replace(p)

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(fetch, mine))
    log("downloads done")

    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"shard-{args.shard_index:02d}.jsonl"
    t0 = time.time()
    for i in range(0, len(mine), args.batch):
        chunk = mine[i : i + args.batch]
        work = Path(args.workdir) / f"wq-{args.shard_index}"
        shutil.rmtree(work, ignore_errors=True)
        got = ocr_batch([img / a["name"] for a in chunk], work, args.workers)
        with open(target, "a", encoding="utf-8") as f:
            for j, a in enumerate(chunk):
                p = img / a["name"]
                text = (got.get(j) or "").strip()
                folder, name = parts(a["name"])
                w = h = 0
                try:
                    from PIL import Image, ImageOps

                    with Image.open(p) as im:
                        w, h = im.size
                except Exception:
                    pass
                f.write(json.dumps({
                    "asset": a["name"],
                    "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                    "grid": grid72(p),
                    "w": w,
                    "h": h,
                    "chars": len(text),
                    "text": text,
                    "status": classify(text),
                    "kind": kind_of(text, w, h),
                    "folder": folder,
                    "name": name,
                }, ensure_ascii=False) + "\n")
        shutil.rmtree(work, ignore_errors=True)
        log(f"shard {args.shard_index}: {min(i + args.batch, len(mine))}/{len(mine)} ({(time.time() - t0) / (i + len(chunk)):.2f}s/img)")
    return 0


def run_merge(args) -> int:
    out = Path(args.outdir)
    rows: dict[str, dict] = {}
    files = sorted(out.glob("shard-*.jsonl"))
    for p in files:
        with open(p, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                r = json.loads(line)
                h = r["sha256"]
                if h in rows:  # identical bytes: count once
                    rows[h].setdefault("dup_assets", []).append(r["asset"])
                    continue
                r["dup_assets"] = []
                rows[h] = r
    text_out = {}
    hash_out = {}
    for h, r in rows.items():
        if "kind" not in r:
            r["kind"] = kind_of(r.get("text") or "", r.get("w", 0), r.get("h", 0))
        text_out[h] = {k: r[k] for k in ("sha256", "grid", "w", "h", "chars", "text", "status", "kind", "folder", "name")}
        hash_out[h] = {k: r[k] for k in ("asset", "folder", "name", "w", "h", "grid", "dup_assets")}
    Path(args.out).write_text(json.dumps(text_out, ensure_ascii=False, indent=0), encoding="utf-8")
    Path(args.hash_map).write_text(json.dumps(hash_out, ensure_ascii=False, indent=0), encoding="utf-8")
    from collections import Counter

    summary = {
        "shards": len(files),
        "records": len(text_out),
        "status": dict(Counter(v["status"] for v in text_out.values())),
        "total_chars": sum(v["chars"] for v in text_out.values()),
        "arabic_chars": sum(len(AR.findall(v["text"])) for v in text_out.values()),
        "mean_chars": round(sum(v["chars"] for v in text_out.values()) / max(1, len(text_out))),
    }
    log(json.dumps(summary, ensure_ascii=False))
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False), flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="Mustafa7310/asfar-flutter")
    ap.add_argument("--tag", default="quotes-v1")
    ap.add_argument("--shard-index", type=int, default=0)
    ap.add_argument("--shard-count", type=int, default=1)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--batch", type=int, default=40)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workdir", default="/tmp/quotes")
    ap.add_argument("--outdir", default="out/quotes")
    ap.add_argument("--assets-file", default="", help="local JSON of release assets (offline testing)")
    ap.add_argument("--mode", default="v1", choices=("v1", "q2"), help="v1 = quotes-v1 images, q2 = quotes2 zips")
    ap.add_argument("--known", default="", help="existing quotes-text.json: skip hashes already covered")
    ap.add_argument("--merge", action="store_true")
    ap.add_argument("--out", default="quotes-text.json")
    ap.add_argument("--hash-map", default="hash-map.json")
    args = ap.parse_args()
    return run_merge(args) if args.merge else run_shard(args)


if __name__ == "__main__":
    sys.exit(main())
