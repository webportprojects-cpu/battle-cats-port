#!/usr/bin/env python3
"""serve_game.py - the local launcher this port expects.

A static host can serve the files but cannot do the three things index.html asks the server for:

  /proxy?url=...   the game's own network traffic (first-run asset download, online features). The browser cannot
                   call the game's servers directly: they send no CORS headers and the CDN cookies must be replayed
                   server side. index.html posts the method, the headers (as URL-encoded JSON) and the body here and
                   reads the answer back from the X-Proxy-* response headers.
  /page-log        the tail of the log, so a tab that froze or crashed still leaves the reason on disk.
  /wv/<host>/...   the game's in-game web pages (WebView), served same-origin so the page can look inside them.

It also sends the Cross-Origin-Opener-Policy / Cross-Origin-Embedder-Policy headers the threaded build needs for
SharedArrayBuffer, and sets the arecomp_server cookie so index.html knows it may start online; on a static host the
cookie is absent, the game stays offline and no failing /proxy or /page-log requests are made at all.

Usage:
    python serve_game.py                 # http://127.0.0.1:8000/
    python serve_game.py 9000            # another port
    python serve_game.py 8000 0.0.0.0    # reachable from another machine (e.g. a Chromebook on the network)

Python 3 standard library only.
"""

import http.server
import json
import os
import re
import socketserver
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
HOST = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"

MIME = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".wasm": "application/wasm",
    ".data": "application/octet-stream",
    ".json": "application/json",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}

# threads need SharedArrayBuffer, which the browser only hands out to a cross-origin isolated page
ISOLATION = (
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Embedder-Policy", "require-corp"),
    ("Cross-Origin-Resource-Policy", "cross-origin"),
)

BLOCK = 1 << 20

# a WebView page's jump to the app's own scheme (see webview/webview_api)
API_SCHEME = "ponos-api://"
API_PATH = "/wv-api/"
# a page's scripts are asked for under a new URL: a copy the browser cached before this server rewrote them would
# still jump to the dead custom scheme (their own pages answer with Last-Modified and no Cache-Control)
SCRIPT_SRC = re.compile(r'(<script\b[^>]*\bsrc=["\'])([^"\']+)(["\'])', re.I)


def rewrite_page(text):
    text = text.replace(API_SCHEME, API_PATH + API_SCHEME)

    def bust(match):
        src = match.group(2)
        if src.startswith(("data:", "javascript:", "#")) or "?" in src:
            return match.group(0)
        return match.group(1) + src + "?wv=1" + match.group(3)

    return SCRIPT_SRC.sub(bust, text)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Let the guest see a 3xx itself; following it silently would hide it from the game's HTTP layer."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "serve_game"

    # the console is for this script's own errors, not one line per asset download
    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        for name, value in ISOLATION:
            self.send_header(name, value)
        super().end_headers()

    # ---- routing ---------------------------------------------------------------------------------------------
    def do_GET(self):
        self.route()

    def do_HEAD(self):
        self.route()

    def do_POST(self):
        self.route()

    def route(self):
        path = urllib.parse.urlsplit(self.path)
        try:
            if path.path == "/proxy":
                self.proxy(path)
            elif path.path == "/page-log":
                self.page_log(path)
            elif path.path.startswith("/wv/"):
                self.webview(path)
            elif path.path.startswith(API_PATH):
                self.webview_api()
            else:
                self.static(path.path)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the tab went away mid-response
        except Exception as exc:  # never leave a request hanging: the page waits on these
            self.plain(500, "serve_game error: %s" % exc)

    # ---- helpers ---------------------------------------------------------------------------------------------
    def plain(self, code, text, extra=None):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (extra or ()):
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    # ---- static files ----------------------------------------------------------------------------------------
    def static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        target = os.path.normpath(os.path.join(ROOT, urllib.parse.unquote(path).lstrip("/")))
        if not target.startswith(ROOT) or not os.path.isfile(target):
            self.plain(404, "not found: %s" % path)
            return
        size = os.path.getsize(target)
        ctype = MIME.get(os.path.splitext(target)[1].lower(), "application/octet-stream")
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            try:
                first, _, last = rng[6:].split(",")[0].partition("-")
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                elif last:  # suffix range: the last N bytes
                    start = max(0, size - int(last))
                end = min(end, size - 1)
                if start > end:
                    raise ValueError
                status = 206
            except ValueError:
                self.plain(416, "bad range")
                return
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        if target.endswith(".html"):
            # the cookie is how the page learns that /proxy exists here (see index.html LAUNCHER)
            self.send_header("Set-Cookie", "arecomp_server=1; Path=/; SameSite=Lax")
            self.send_header("Cache-Control", "no-cache")
        elif target.endswith(".js"):
            self.send_header("Cache-Control", "no-cache")
        else:
            # the build's parts never change under a name; the browser keeping them is what makes a reload bearable
            self.send_header("Cache-Control", "public, max-age=600")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(target, "rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(BLOCK, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    # ---- the game's own network traffic ----------------------------------------------------------------------
    def proxy(self, url):
        query = urllib.parse.parse_qs(url.query)
        target = (query.get("url") or [""])[0]
        if not target:
            self.plain(400, "missing url")
            return
        method = (self.headers.get("X-Proxy-Method") or self.command or "GET").upper()
        headers = {}
        raw = self.headers.get("X-Proxy-Headers")
        if raw:
            try:
                headers = json.loads(urllib.parse.unquote(raw))
            except ValueError:
                headers = {}
        if not isinstance(headers, dict):
            headers = {}
        # a request the browser shaped must not drag its own connection headers along
        for name in [h for h in headers if str(h).lower() in
                     ("host", "connection", "content-length", "accept-encoding", "origin", "referer",
                      "sec-fetch-mode", "sec-fetch-site", "sec-fetch-dest")]:
            del headers[name]
        data = self.body()
        request = urllib.request.Request(target, data=data if data else None,
                                         headers={str(k): str(v) for k, v in headers.items()}, method=method)
        try:
            answer = OPENER.open(request, timeout=90)
            status, rheaders = answer.status, dict(answer.headers)
        except urllib.error.HTTPError as exc:  # a real answer from the server: hand its status to the game
            answer, status, rheaders = exc, exc.code, dict(exc.headers or {})
        except Exception as exc:
            # index.html turns X-Proxy-Status 0 into a failed request for the game
            self.plain(200, "", (("X-Proxy-Status", "0"),
                                 ("X-Proxy-Error", ("%s: %s" % (type(exc).__name__, exc))[:300])))
            return
        self.send_response(200)
        self.send_header("X-Proxy-Status", str(status))
        self.send_header("X-Proxy-Headers", urllib.parse.quote(json.dumps(rheaders)))
        length = rheaders.get("Content-Length")
        if length and str(length).isdigit():
            self.send_header("Content-Length", str(length))
            self.end_headers()
            left = int(length)
            while left > 0:
                chunk = answer.read(min(BLOCK, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)
        else:  # unknown length: close-delimited, which the page's stream reader handles
            self.close_connection = True
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = answer.read(BLOCK)
                if not chunk:
                    break
                self.wfile.write(chunk)
        try:
            answer.close()
        except Exception:
            pass

    # ---- in-game web pages (WebView) -------------------------------------------------------------------------
    def webview(self, url):
        rest = url.path[len("/wv/"):]
        host, _, tail = rest.partition("/")
        if not host:
            self.plain(404, "no host")
            return
        target = "https://" + host + "/" + tail
        if url.query:
            target += "?" + url.query
        request = urllib.request.Request(target, headers={"User-Agent": self.headers.get("User-Agent") or "serve_game",
                                                           "Accept-Encoding": "identity"})
        try:
            answer = OPENER.open(request, timeout=60)
            status, rheaders = answer.status, dict(answer.headers)
        except urllib.error.HTTPError as exc:
            answer, status, rheaders = exc, exc.code, dict(exc.headers or {})
        except Exception as exc:
            self.plain(502, "webview fetch failed: %s" % exc)
            return
        ctype = rheaders.get("Content-Type") or rheaders.get("content-type") or ""
        length = rheaders.get("Content-Length") or rheaders.get("content-length")
        body = None
        if any(word in ctype.lower() for word in ("html", "javascript", "ecmascript")):
            # A page cannot open a custom scheme from a browser frame: Chrome drops 'ponos-api://...' silently, so
            # the age confirmation's OK (and any other such jump) would do nothing. Those navigations become a
            # same-origin path instead, which index.html's viewHook forwards to the game as onWebViewFilter.
            try:
                body = rewrite_page(answer.read().decode("utf-8", "replace")).encode("utf-8")
            except Exception:
                body = None
        self.send_response(status)
        for name in ("Content-Type", "Last-Modified") + (("Cache-Control",) if body is None else ()):
            value = rheaders.get(name, rheaders.get(name.lower()))
            if value:
                self.send_header(name, value)
        if body is not None:
            # the rewrite must win over a copy the browser kept from before the server had it
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
        elif length:
            self.send_header("Content-Length", str(length))
        else:
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command == "HEAD":
            return
        if body is not None:
            self.wfile.write(body)
        else:
            while True:
                chunk = answer.read(BLOCK)
                if not chunk:
                    break
                self.wfile.write(chunk)
        try:
            answer.close()
        except Exception:
            pass

    def webview_api(self):
        """The custom-scheme jump a WebView page made (see webview above): an empty page, so the frame stays
        where it was until index.html posts the URL to the game and steps back."""
        body = b"<!DOCTYPE html><meta charset=\"utf-8\"><title></title><body style=\"margin:0;background:#000\"></body>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # ---- the log of a tab that could not stay open -----------------------------------------------------------
    def page_log(self, url):
        reason = (urllib.parse.parse_qs(url.query).get("reason") or ["log"])[0]
        data = self.body()
        with open(os.path.join(ROOT, "page_log.txt"), "ab") as fh:
            fh.write(("===== %s %s =====\n" % (reason, self.headers.get("Date") or "")).encode("utf-8"))
            fh.write(data + b"\n")
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    os.chdir(ROOT)
    httpd = Server((HOST, PORT), Handler)
    where = "http://127.0.0.1:%d/" % PORT if HOST in ("127.0.0.1", "localhost") else "http://%s:%d/" % (HOST, PORT)
    print("serving %s on %s  (Ctrl+C to stop)" % (ROOT, where))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()
