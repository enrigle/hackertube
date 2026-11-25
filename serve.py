"""Serve site/ on http://127.0.0.1:8000 and save the page's hides and clicks to feedback.json.

Usage: uv run python serve.py
"""

import json
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
from typing import Any

from build import FEEDBACK, ROOT, clean_feedback, load_json

HOST, PORT = "127.0.0.1", 8000  # localhost only: feedback is personal
MAX_BODY = 1_000_000


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/feedback":
            self.send_json(200, load_json(FEEDBACK, {}))
        else:
            super().do_GET()

    def do_POST(self) -> None:
        if self.path != "/feedback":
            self.send_error(404)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                self.send_error(413)
                return
            fb = clean_feedback(json.loads(self.rfile.read(n)))
        except (ValueError, TypeError) as e:  # bad length, bad JSON, bad shape
            self.send_error(400, str(e))
            return
        tmp = FEEDBACK.with_suffix(".tmp")
        tmp.write_text(json.dumps(fb))
        tmp.replace(FEEDBACK)  # atomic: a crash never leaves half a file
        self.send_json(200, {"ok": True})

    def send_json(self, code: int, obj: Any) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    # ponytail: single-threaded HTTPServer, so two POSTs never race on feedback.json. Fine for one viewer.
    server = HTTPServer((HOST, PORT), partial(Handler, directory=str(ROOT / "site")))
    print(f"MyTube on http://{HOST}:{PORT}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
