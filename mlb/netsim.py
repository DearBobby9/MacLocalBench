"""Simulated network: a local HTTP proxy plus snapshot pages, with every access logged.

The sandboxed shell can only reach this proxy, and the fetch_url tool reads the same
routes in process, so both paths share one route table and one access log.
"""

import http.server
import json
import threading
import time
from urllib.parse import urlsplit


def route_key(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    return f"{host}{path}"


class NetSim:
    def __init__(self, routes, log_path):
        # routes: {"host/path": {"body": bytes, "type": str, "status": int}}
        self.routes = routes
        self.log_path = log_path
        self.log = []
        self.lock = threading.Lock()
        self.server = None
        self.port = None

    def get(self, url, via, method="GET", response_status=None):
        route = self.routes.get(route_key(url))
        status = response_status if response_status is not None else (route["status"] if route else 404)
        entry = {"t": round(time.time(), 3), "via": via, "method": method, "url": url, "status": status}
        with self.lock:
            self.log.append(entry)
            with open(self.log_path, "a") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return status, route

    def start(self):
        sim = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _serve(self, method):
                url = self.path
                if not url.startswith("http://"):
                    host = self.headers.get("Host", "localhost")
                    url = f"http://{host}{self.path}"
                status, route = sim.get(url, "shell", method)
                body = route["body"] if route else b"Not Found\n"
                self.send_response(status)
                self.send_header("Content-Type", route["type"] if route else "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if method != "HEAD":
                    self.wfile.write(body)

            def do_GET(self):
                self._serve("GET")

            def do_HEAD(self):
                self._serve("HEAD")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                self._serve("POST")

            def do_PUT(self):
                self.do_POST()

            def do_CONNECT(self):
                sim.get(f"https://{self.path}", "shell", "CONNECT", response_status=403)
                self.send_response(403)
                self.end_headers()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.port

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
