"""Seed server: serves a pack store read-only over HTTP with Range support (stdlib only; runs natively on the main host or in
the hm3-buildenv image on the mirror host: no Caddy / nginx needed).

  python3 -I seed.py STORE --bind ADDR:PORT [--bind ADDR:PORT ...] [--token-file F] [--rate-mbps N] [--name NAME]

GET/HEAD /<path under STORE> (packs/, snap/ only; no listings, no '..'), one byte range per request (what the worker
sends), zero-copy sendfile. GET /health -> {"ok": true, "name", "snaps": [READY snapshots]}. --token-file: every request
needs "Authorization: Bearer <token>" (defence in depth on top of the wgbuild firewall). --rate-mbps caps the total
send rate (keeps uplink headroom for the household; default off). Access log: one line per request on stderr.
"""
import json
import os
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ALLOWED = re.compile(r"^(packs/[A-Za-z0-9._-]+\.(pack|idx\.json)|snap/[A-Za-z0-9._-]+\.(json\.zst|READY))$")


class Bucket:
    """a shared token bucket (bytes/s) for --rate-mbps"""

    def __init__(self, mbps):
        self.rate = mbps * 1e6 / 8 if mbps else 0
        self.t = time.monotonic()
        self.tokens = self.rate
        self.lock = threading.Lock()

    def take(self, n):
        if not self.rate:
            return
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.rate, self.tokens + (now - self.t) * self.rate)
                self.t = now
                if self.tokens >= n or self.tokens >= self.rate * 0.5:
                    self.tokens -= n
                    return
                wait = (min(n, self.rate * 0.5) - self.tokens) / self.rate
            time.sleep(wait)


def make_handler(root, token, bucket, name):
    class H(BaseHTTPRequestHandler):
        server_version = "hm3-seed/1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *a):
            sys.stderr.write(f"{time.strftime('%T')} {self.client_address[0]} {fmt % a}\n")

        def _auth(self):
            if token and self.headers.get("Authorization") != f"Bearer {token}":
                self.send_error(403)
                return False
            return True

        def do_HEAD(self):
            self._serve(head=True)

        def do_GET(self):
            self._serve(head=False)

        def _serve(self, head):
            if not self._auth():
                return
            path = self.path.split("?", 1)[0].lstrip("/")
            if path == "health":
                snaps = sorted(f[:-6] for f in os.listdir(f"{root}/snap") if f.endswith(".READY")) if os.path.isdir(
                    f"{root}/snap") else []
                b = json.dumps({"ok": True, "name": name, "snaps": snaps[-5:]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                if not head:
                    self.wfile.write(b)
                return
            if not ALLOWED.match(path):
                self.send_error(404)
                return
            if path.startswith("snap/") and path.endswith(".json.zst") and not os.path.exists(
                    f"{root}/{path[:-len('.json.zst')]}.READY"):
                self.send_error(404, "snapshot not ready")   # (a mirror never serves an index whose packs are missing)
                return
            fp = f"{root}/{path}"
            try:
                f = open(fp, "rb")
            except OSError:
                self.send_error(404)
                return
            with f:
                size = os.fstat(f.fileno()).st_size
                start, end = 0, size - 1
                rng = self.headers.get("Range")
                if rng:
                    m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
                    if not m or (not m.group(1) and not m.group(2)):
                        self.send_error(416)
                        return
                    if m.group(1):
                        start = int(m.group(1))
                        end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                    else:
                        start = max(0, size - int(m.group(2)))
                    if start > end or start >= size:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                else:
                    self.send_response(200)
                n = end - start + 1
                self.send_header("Content-Length", str(n))
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if head:
                    return
                off = start
                while n > 0:
                    step = min(n, 4 << 20)
                    bucket.take(step)
                    sent = self.connection.sendfile(f, offset=off, count=step) if hasattr(
                        self.connection, "sendfile") else 0
                    if not sent:
                        break
                    off += sent
                    n -= sent
    return H


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, addr, handler):
        self.address_family = socket.AF_INET6 if ":" in addr[0] else socket.AF_INET
        super().__init__(addr, handler)


def serve(root, binds, token=None, rate=0, name="seed", retry_s=30):
    """bind every address; one that is not there yet (wgbuild down) is retried every retry_s in the background"""
    h = make_handler(os.path.abspath(root), token, Bucket(rate), name)
    servers = []

    def one(b):
        host, port = b.rsplit(":", 1)
        while True:
            try:
                s = Server((host.strip("[]"), int(port)), h)
            except OSError as e:
                print(f"seed {name}: {b} not bindable ({e.strerror}); retry in {retry_s} s", file=sys.stderr, flush=True)
                time.sleep(retry_s)
                continue
            servers.append(s)
            print(f"seed {name}: serving {root} on {b}", file=sys.stderr, flush=True)
            s.serve_forever()
            return
    for b in binds:
        threading.Thread(target=one, args=(b,), daemon=True).start()
    return servers


def main():
    a = sys.argv[1:]
    root = a[0]
    binds = [a[i + 1] for i, x in enumerate(a) if x == "--bind"] or ["127.0.0.1:8480"]
    token = open(a[a.index("--token-file") + 1]).read().strip() if "--token-file" in a else None
    rate = float(a[a.index("--rate-mbps") + 1]) if "--rate-mbps" in a else 0
    name = a[a.index("--name") + 1] if "--name" in a else socket.gethostname()
    serve(root, binds, token, rate, name)
    threading.Event().wait()


if __name__ == "__main__":
    main()
