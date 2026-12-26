"""A web site on this machine, for the importer to fetch from."""

import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Site:
    def __init__(self):
        self.pages, self.redirects, self.requests = {}, {}, []
        self.kind = "text/html; charset=utf-8"
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                site.requests.append((self.path, dict(self.headers)))
                if self.path in site.redirects:
                    self.send_response(302)
                    self.send_header("Location", site.redirects[self.path])
                    self.send_header("Set-Cookie", "seen=1; Path=/")
                    self.end_headers()
                elif self.path == "/trickle":
                    self.send_response(200)
                    self.send_header("Content-Type", site.kind)
                    self.end_headers()
                    try:
                        for _ in range(100):
                            self.wfile.write(b" ")
                            self.wfile.flush()
                            time.sleep(0.1)
                    except OSError:
                        pass
                elif self.path in site.pages:
                    self.send_response(200)
                    self.send_header("Content-Type", site.kind)
                    self.end_headers()
                    self.wfile.write(site.pages[self.path].encode())
                else:
                    self.send_error(404, "secret server detail")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server.server_port}{path}"
