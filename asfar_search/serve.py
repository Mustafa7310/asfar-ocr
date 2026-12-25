"""خدمة استعلام محلية على HTTP — بلا مكتبات خارجية (http.server من stdlib).

  python -m asfar_search serve --db out/index.db --data /path/smoke --port 8765
  curl 'http://127.0.0.1:8765/search?q=التوبة&limit=5'
  curl -X POST http://127.0.0.1:8765/search -d '{"q":"الزواج","limit":3}'

الرد JSON: نفس مخرجات Searcher.search (book_id، page، tier، is_root، evidence،
snippet، span، score، elapsed_ms).
"""

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .query import Searcher
from .textstore import TextStore
from .topics import TopicIndex, load_catalog


def make_handler(searcher):
    class Handler(BaseHTTPRequestHandler):
        server_version = "asfar-search/0.1"

        def _send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path.rstrip("/") in ("", "/health"):
                self._send(200, {"ok": True, "books": len(searcher.books), "meta": searcher.meta})
                return
            if u.path.rstrip("/") != "/search":
                self._send(404, {"error": "not found"})
                return
            qs = parse_qs(u.query)
            q = (qs.get("q") or [""])[0]
            limit = int((qs.get("limit") or ["10"])[0])
            topics = (qs.get("topics") or ["1"])[0] not in ("0", "false", "no")
            if not q.strip():
                self._send(400, {"error": "empty q"})
                return
            try:
                self._send(200, searcher.search(q, limit=limit, use_topics=topics))
            except ValueError as exc:
                self._send(400, {"error": str(exc)})

        def do_POST(self):
            u = urlparse(self.path)
            if u.path.rstrip("/") != "/search":
                self._send(404, {"error": "not found"})
                return
            n = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                self._send(400, {"error": "bad json"})
                return
            q = payload.get("q") or payload.get("query") or ""
            try:
                self._send(200, searcher.search(
                    q,
                    limit=int(payload.get("limit", 10)),
                    use_topics=bool(payload.get("topics", True)),
                ))
            except ValueError as exc:
                self._send(400, {"error": str(exc)})

        def log_message(self, fmt, *args):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    return Handler


def serve(db, data_dir=None, port=8765, host="127.0.0.1"):
    ts = TextStore.from_dir(data_dir) if data_dir else None
    s = Searcher(db, ts, TopicIndex(load_catalog()))
    httpd = ThreadingHTTPServer((host, port), make_handler(s))
    print(f"asfar-search on http://{host}:{port}  books={len(s.books)}", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
