"""قياس زمن الاستعلام على فهرس حقيقي."""

import json
import statistics
import time

from .query import Searcher
from .textstore import TextStore
from .topics import TopicIndex, load_catalog


def run_bench(db, data_dir, queries_path, repeat=5, limit=10):
    with open(queries_path, encoding="utf-8") as fh:
        qs = json.load(fh)
    if isinstance(qs, dict):
        qs = qs.get("queries", [])
    ts = TextStore.from_dir(data_dir) if data_dir else None
    s = Searcher(db, ts, TopicIndex(load_catalog()))
    rows = []
    all_ms = []
    for item in qs:
        q = item["q"] if isinstance(item, dict) else item
        times = []
        counts = []
        for _ in range(repeat):
            r = s.search(q, limit=limit)
            times.append(r["elapsed_ms"])
            counts.append(r["count"])
        rows.append({
            "q": q,
            "count": counts[-1],
            "ms_min": round(min(times), 3),
            "ms_mean": round(statistics.mean(times), 3),
            "ms_max": round(max(times), 3),
        })
        all_ms.extend(times)
    all_ms.sort()
    p95 = all_ms[min(len(all_ms) - 1, int(0.95 * len(all_ms)))]
    return {
        "queries": len(rows),
        "repeat": repeat,
        "samples": len(all_ms),
        "ms_mean": round(statistics.mean(all_ms), 3),
        "ms_p50": round(all_ms[len(all_ms) // 2], 3),
        "ms_p95": round(p95, 3),
        "ms_max": round(all_ms[-1], 3),
        "rows": rows,
    }
