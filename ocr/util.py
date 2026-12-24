"""Shared helpers: Arabic normalisation, downloads, disk guard, logging."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Runners and cron shells are not always UTF-8; never let a log line kill a shard.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

URL_SAFE = ":/?#[]@!$&'()*+,;=%"

ARABIC_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)
PRESENTATION_RE = re.compile(r"[\uFB50-\uFDFF\uFE70-\uFEFF]")
UA = "asfar-ocr/0.1 (+https://github.com/ieasybooks/waraqa)"


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def norm_ar(text: str) -> str:
    """Normalise Arabic for comparison/search: NFKC (presentation forms -> letters), strip diacritics,
    tatweel, unify alef/ya/ta-marbuta variants, drop punctuation and digits."""
    t = unicodedata.normalize("NFKC", text)
    t = t.replace("\u0640", "")  # tatweel
    t = re.sub(r"[\u064B-\u0652\u0670\u06D6-\u06ED\u0640]", "", t)  # harakat + quranic marks
    t = re.sub(r"[إأآٱ]", "ا", t)
    t = t.replace("ى", "ي").replace("ة", "ه")
    t = re.sub(r"[^\w\u0600-\u06FF]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def arabic_share(text: str) -> float:
    if not text:
        return 0.0
    letters = LETTER_RE.findall(text)
    if not letters:
        return 0.0
    return len(ARABIC_RE.findall(text)) / len(letters)


def free_gb(path: str | Path) -> float:
    return shutil.disk_usage(str(path)).free / 1e9


def download(url: str, dest: Path, *, min_bytes: int = 1024, retries: int = 3, timeout: int = 120) -> Path:
    """Download http(s) -> dest with retries. Verifies size. Returns dest."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size >= min_bytes:
        return dest
    last = None
    for attempt in range(1, retries + 1):
        part = dest.with_suffix(dest.suffix + ".part")
        try:
            # catalogue links sometimes carry raw Arabic or Latin-1 names: percent-encode them
            safe_url = urllib.parse.quote(url, safe=URL_SAFE)
            req = urllib.request.Request(safe_url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r, open(part, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            size = part.stat().st_size
            if size < min_bytes:
                raise IOError(f"too small: {size} bytes")
            part.replace(dest)
            return dest
        except (urllib.error.URLError, IOError, OSError, TimeoutError) as exc:
            last = exc
            log(f"  download attempt {attempt} failed: {exc}")
            if part.exists():
                part.unlink(missing_ok=True)
            time.sleep(min(30, 5 * attempt))
    raise RuntimeError(f"download failed: {url}: {last}")


def url_filename(url: str) -> str:
    name = urllib.parse.unquote(Path(urllib.parse.urlparse(url).path).name)
    return re.sub(r"[^\w.\-\u0600-\u06FF]+", "_", name)[:120] or "book.pdf"


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default
