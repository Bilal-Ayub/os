#!/usr/bin/env python3
"""Tiny HTTP server for iso/test-iso.sh (stdlib only, localhost only).

The VM reaches it as http://10.0.2.2:PORT (QEMU user networking).
  GET  /demo/<file>      a script from demo/
  GET  /build/<file>     a .deb from build/
  GET  /build/debs.txt   the four .debs of the current version (for demo-all.sh --debs)
  POST /out              output of a command typed by iso/vmrun.sh (saved as OUTDIR/vmrun.out)
  POST /results          a .tar.gz of the results folder: saved and unpacked into OUTDIR

    python3 iso/demo-server.py [--port 8765] [--out ~/iso-build/demo-results]
"""
import argparse
import http.server
import io
import os
import re
import sys
import tarfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def version():
    src = open(os.path.join(REPO, "core", "escrow", "__init__.py")).read()
    return re.search(r'__version__ = "([^"]+)"', src).group(1)


class Handler(http.server.BaseHTTPRequestHandler):
    out = None

    def log_message(self, fmt, *args):
        print(time.strftime("%H:%M:%S"), self.address_string(), fmt % args, flush=True)

    def _send(self, code, body, ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/build/debs.txt":
            v = version()
            names = [f"{p}_{v}_all.deb" for p in ("escrow", "escrow-shims", "escrow-branding", "escrow-desktop")]
            missing = [n for n in names if not os.path.exists(os.path.join(REPO, "build", n))]
            if missing:
                return self._send(404, ("missing: " + " ".join(missing) + "\n").encode())
            return self._send(200, ("\n".join(names) + "\n").encode())
        m = re.fullmatch(r"/(demo|build)/([A-Za-z0-9._+-]+)", path)
        if not m:
            return self._send(404, b"not found\n")
        f = os.path.join(REPO, m.group(1), m.group(2))
        if not os.path.isfile(f):
            return self._send(404, b"not found\n")
        with open(f, "rb") as fh:
            self._send(200, fh.read(), "application/octet-stream")

    def do_POST(self):
        if self.path == "/out":   # iso/vmrun.sh: output of one command typed into the VM
            data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            os.makedirs(self.out, exist_ok=True)
            with open(os.path.join(self.out, "vmrun.out"), "wb") as fh:
                fh.write(data)
            print("OUT", len(data), flush=True)
            return self._send(200, b"ok\n")
        if self.path != "/results":
            return self._send(404, b"not found\n")
        n = int(self.headers.get("Content-Length", 0))
        data = self.rfile.read(n)
        name = re.sub(r"[^A-Za-z0-9._-]", "_", self.headers.get("X-Name") or time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(self.out, exist_ok=True)
        with open(os.path.join(self.out, name + ".tar.gz"), "wb") as fh:
            fh.write(data)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
            t.extractall(self.out, filter="data")
        dest = os.path.join(self.out, name)
        with open(os.path.join(self.out, "LATEST"), "w") as fh:
            fh.write(dest + "\n")
        print(f"RESULTS {dest}", flush=True)
        self._send(200, (dest + "\n").encode())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--out", default=os.path.expanduser("~/iso-build/demo-results"))
    a = ap.parse_args()
    Handler.out = a.out
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"demo-server: http://127.0.0.1:{a.port} (VM: http://10.0.2.2:{a.port}), results -> {a.out}",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)


main()
