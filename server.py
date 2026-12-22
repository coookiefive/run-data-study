"""Local-only classroom demo. No third-party dependencies or external services."""
import argparse
import json
import secrets
import socket
import sys
import threading
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST, PORT = "127.0.0.1", 18765
ORIGIN = f"http://{HOST}:{PORT}"
API = "/api/simulations"
# Synthetic 500 m intervals, measured in seconds.
COURSES = {"steady": [180] * 6, "progressive": [205, 190, 175, 160, 145, 130],
           "interval": [195, 135, 195, 135, 195, 135]}
PAGE = Path(__file__).with_name("index.html").read_bytes()
HISTORY = deque(maxlen=10)
LOCK = threading.Lock()


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Demo(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass

    def send(self, status, data):
        html = isinstance(data, bytes)
        body = data if html else json.dumps(data, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8" if html else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        if (self.headers.get_all("Host") != [f"{HOST}:{PORT}"]
                or self.headers.get_all("Origin", []) not in ([], [ORIGIN])
                or self.headers.get("Sec-Fetch-Site", "none") not in ("none", "same-origin")):
            self.send(403, {"error": "local_only"})
            return False
        return True

    def do_GET(self):
        if not self.allowed():
            return
        if self.path in ("/", "/index.html"):
            return self.send(200, PAGE)
        if self.path == API:
            with LOCK:
                records = list(HISTORY)
            return self.send(200, {"receipts": records})
        self.send(404, {"error": "not_found"})

    def do_POST(self):
        if not self.allowed():
            return
        if self.path != API:
            return self.send(404, {"error": "not_found"})
        if self.headers.get_content_type() != "application/json":
            return self.send(415, {"error": "json_required"})
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isdigit() or "Transfer-Encoding" in self.headers:
            return self.send(400, {"error": "invalid_length"})
        if len(lengths[0]) > 4 or int(lengths[0]) > 512:
            return self.send(413, {"error": "too_large"})
        try:
            data = json.loads(self.rfile.read(int(lengths[0])).decode("utf-8"))
        except (ValueError, UnicodeError):
            return self.send(400, {"error": "invalid_json"})
        name = data.get("scenario") if isinstance(data, dict) else None
        if (type(name) is not str or name not in COURSES
                or set(data) != {"scenario", "distance_m", "duration_s"}
                or type(data["distance_m"]) is not int or data["distance_m"] != 3000
                or type(data["duration_s"]) is not int or data["duration_s"] != sum(COURSES[name])):
            return self.send(422, {"error": "demo_summaries_only"})
        receipt = dict(data, id="demo-" + secrets.token_hex(6), simulation=True)
        with LOCK:
            HISTORY.appendleft(receipt)
        self.send(201, receipt)


def main():
    parser = argparse.ArgumentParser(description="Run Data Study / local simulation")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    try:
        server = LocalServer((HOST, PORT), Demo)
    except OSError:
        print("Cannot start the local demo. Port 18765 may already be in use.", flush=True)
        if not args.no_browser and sys.stdin.isatty():
            input("Press Enter to exit.")
        return 1
    with server:
        print("Run Data Study | LOCAL SIMULATION ONLY\n" + ORIGIN +
              "/#simulate\nClose this window or press Ctrl+C to stop.", flush=True)
        if not args.no_browser:
            webbrowser.open(ORIGIN + "/#simulate")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
