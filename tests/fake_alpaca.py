"""A local HTTP server that imitates the documented paging of /v2/stocks/bars.

It serves invented bars from mdp.synthetic. It exists so that a separate process can be killed in
the middle of a real HTTP download.
"""

import base64
import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class FakeAlpaca:
    def __init__(self, bars, block_on_request=None):
        self.bars = bars
        self.block_on_request = block_on_request
        self.queries = []
        self.blocked = threading.Event()
        self.release = threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                query = {name: values[0] for name, values in parse_qs(url.query).items()}
                fake.queries.append(query)
                if len(fake.queries) == fake.block_on_request:
                    fake.blocked.set()
                    fake.release.wait(30)
                    return
                assert url.path == "/v2/stocks/bars"
                assert self.headers["APCA-API-KEY-ID"] == "test-key"
                body = json.dumps(fake.respond(query)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def respond(self, query):
        start, end = (datetime.fromisoformat(query[k]).astimezone(UTC) for k in ("start", "end"))
        rows = self.bars[(self.bars["ts"] >= start) & (self.bars["ts"] <= end)]
        offset = int(base64.b64decode(query["page_token"])) if "page_token" in query else 0
        limit = int(query["limit"])
        page = rows.iloc[offset : offset + limit]
        more = offset + limit < len(rows)
        token = base64.b64encode(str(offset + limit).encode()).decode() if more else None
        items = [
            {
                "t": row.ts.isoformat().replace("+00:00", "Z"),
                "o": row.open,
                "h": row.high,
                "l": row.low,
                "c": row.close,
                "v": row.volume,
                "n": 1,
                "vw": row.close,
            }
            for row in page.itertuples()
        ]
        bars = {query["symbols"]: items} if items else {}
        return {"bars": bars, "currency": "USD", "next_page_token": token}

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
