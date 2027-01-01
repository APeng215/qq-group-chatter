"""Local only. No outbound SSH connection until a dashboard read is requested."""
import http.server
import json
import re
import subprocess
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PORT = 17890
HOST = f"127.0.0.1:{PORT}"
STATIC = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
          "/app.js": ("app.js", "text/javascript")}
REMOTE = (r"cd /d D:\qq-group-chatter && "
          r"C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe -I -X utf8 -")
SLOTS = threading.BoundedSemaphore(2)


def query(path):
    if path == "/api/list":
        args = ["list"]
    else:
        match = re.fullmatch(r"/api/(round|context)/([a-fA-F0-9-]{16,64})", path)
        if not match:
            raise ValueError("unknown endpoint")
        args = list(match.groups())
    result = subprocess.run(["/usr/bin/ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                             "-oConnectTimeout=6", "-oClearAllForwardings=yes", "shennai", REMOTE, *args],
                            input=(ROOT / "read_traces.py").read_bytes(), capture_output=True,
                            timeout=20, check=True)
    return json.loads(result.stdout)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, code, body=b"", mime="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'; object-src 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != HOST:
            return self.respond(403)
        if self.path in STATIC:
            name, mime = STATIC[self.path]
            return self.respond(200, (ROOT / name).read_bytes(), mime)
        if (self.headers.get("X-Shennai-Read") != "1" or
                self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin" or
                self.headers.get("Origin", "http://" + HOST) != "http://" + HOST):
            return self.respond(403)
        if not SLOTS.acquire(blocking=False):
            return self.respond(429)
        try:
            data = query(self.path)
            if data is None:
                return self.respond(404)
            self.respond(200, json.dumps(data, ensure_ascii=False).encode(), "application/json")
        except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
            self.respond(503)
        except ValueError:
            self.respond(404)
        finally:
            SLOTS.release()


class LocalServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass  # No trace data in launchd logs.


if __name__ == "__main__":
    LocalServer(("127.0.0.1", PORT), Handler).serve_forever()
