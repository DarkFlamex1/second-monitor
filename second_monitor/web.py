"""The web server that the other computer's browser talks to."""
import hashlib
import json
import os
import socket
import ssl
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .frames import MODES
from .input import accept_key
from .perf import STEPS
from .util import Problem, run


def tcp_state(sock):
    """What the kernel knows about this connection."""
    try:
        d = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 104)
        v = struct.unpack("=24I", d[8:104])
        name = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_CONGESTION, 16)
        return {"tcp": name.split(b"\0")[0].decode(), "rtt": v[15] / 1000,
                "cwnd": v[18], "resent": v[23]}
    except (OSError, struct.error):
        return {}


def make_handler(base, only_host, screen, viewer, page, perf=None,
                 shared=None, inputs=None):
    """Serve page() at base + "/". With only_host, refuse other names.

    shared is the session when its settings are kept on this computer, and
    None when each browser keeps its own. inputs is what lets pages use the
    keyboard and pointer here.
    """
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def reply(self, code, kind, body, no_video=None):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            if no_video:
                self.send_header("X-No-Video", " ".join(
                    no_video.encode("ascii", "replace").decode().split()))
            if shared:  # tells the page when to fetch the settings again
                self.send_header("X-Settings", str(shared.revision))
                if perf and perf.wanted:
                    self.send_header("X-Perf", "start")
            self.end_headers()
            self.wfile.write(body)

        def hold(self):
            """Keep a connection open to notice when the page goes away."""
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Connection", "close")
            self.end_headers()
            self.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            try:
                while self.connection.recv(64):
                    pass
            except OSError:
                pass
            # another open page, or this one reconnecting, undoes this
            screen.closing()

        def control(self):
            """A WebSocket on which the page sends keys and the pointer."""
            self.close_connection = True
            origin = urlsplit(self.headers.get("Origin", "")).netloc
            key = self.headers.get("Sec-WebSocket-Key")
            if not inputs or not inputs.allowed or not key or \
                    origin != self.headers.get("Host"):
                return self.reply(403, "text/plain", b"Refused")

            def start():
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept_key(key))
                self.end_headers()

            if not inputs.serve(self.connection, self.rfile.read, start):
                self.reply(503, "text/plain", b"No input")

        def do_GET(self):
            url = urlsplit(self.path)
            # Without a code in the link, a web page open on this computer
            # could point its own name at us and read the screen.
            if only_host and self.headers.get("Host") != only_host:
                return self.reply(403, "text/plain", b"Wrong address")
            if base and url.path == base:  # typed without the last slash
                self.send_response(302)
                self.send_header("Location", base + "/")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            if url.path == f"{base}/":
                return self.reply(200, "text/html; charset=utf-8", page())
            if url.path == f"{base}/ping":
                return self.reply(200, "text/plain", b"")
            if shared and url.path == f"{base}/settings":
                return self.reply(200, "application/json",
                                  json.dumps(shared.shared()).encode())
            if url.path == f"{base}/alive":
                return self.hold()
            if url.path == f"{base}/input":
                return self.control()
            if url.path != f"{base}/frame":
                return self.reply(404, "text/plain", b"Not found")
            try:
                q = parse_qs(url.query)
                seq, w, h, fps, level = (int(q[k][0]) for k in
                                         ("seq", "w", "h", "fps", "level"))
                mode = q["mode"][0]
                scale = float(q["scale"][0])
                if not (320 <= w <= 8192 and 320 <= h <= 8192 and
                        0.5 <= scale <= 4 and 1 <= fps <= 60 and
                        1 <= level <= 9 and mode in MODES):
                    raise ValueError
            except (KeyError, ValueError):
                return self.reply(400, "text/plain", b"Bad request")
            screen.seen()
            try:
                screen.configure(w, h, scale, fps, mode == "video")
            except RuntimeError as e:
                print(e, flush=True)
                return self.reply(503, "text/plain", b"No screen")
            body = viewer.next(seq, mode, level)
            trace = viewer.trace
            if trace and body:
                trace[-1].update(tcp_state(self.connection))
            self.reply(200, "application/octet-stream", body,
                       screen.problem if mode == "video" else None)

        def do_POST(self):
            """Change settings; start, follow and finish the perf test."""
            def answer(code, value):
                self.reply(code, "application/json",
                           json.dumps(value).encode())

            path = urlsplit(self.path).path
            size = self.headers.get("Content-Length", "")
            # Other web pages cannot send this content type to us.
            if perf is None or \
                    only_host and self.headers.get("Host") != only_host or \
                    self.headers.get("Content-Type") != "application/json" or \
                    not size.isdigit() or int(size) > 20_000_000:
                self.close_connection = True
                return answer(403, {"error": "Refused"})
            body = self.rfile.read(int(size))
            if shared and path == f"{base}/settings":
                try:
                    answer(200, shared.change(json.loads(body)))
                except (ValueError, Problem) as e:
                    answer(400, {"error": str(e)})
            elif path == f"{base}/perf/start":
                answer(200, {"error": perf.start(),
                             "seconds": sum(s[1] + 1.2 * bool(s[2])
                                            for s in STEPS)})
            elif path == f"{base}/perf/state":
                answer(200, perf.state())
            elif path == f"{base}/perf/finish":
                try:
                    answer(200, {"text": perf.finish(json.loads(body))})
                except (ValueError, KeyError, TypeError, AttributeError,
                        OSError) as e:
                    print(f"Perf test: {e}", flush=True)
                    answer(400, {"error": f"No results: {e}"})
            else:
                answer(404, {"error": "Not found"})

        def handle(self):
            try:
                super().handle()
            except (ConnectionError, ssl.SSLError):
                pass

        def log_message(self, *args):
            pass

    return Handler


class Server(ThreadingHTTPServer):
    """A web server that can be stopped while pages are open."""
    daemon_threads = True

    def __init__(self, *args):
        self.open = set()
        self.closing = False
        self.lock = threading.Lock()
        super().__init__(*args)

    def process_request(self, request, client_address):
        with self.lock:
            self.open.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        with self.lock:
            self.open.discard(request)
        super().shutdown_request(request)

    def handle_error(self, request, client_address):
        if not self.closing:
            super().handle_error(request, client_address)

    def start(self):
        threading.Thread(target=self.serve_forever, args=(0.1,),
                         daemon=True).start()

    def stop(self):
        """Also ends open connections, or their pages would never notice."""
        self.closing = True
        self.shutdown()
        self.server_close()
        with self.lock:
            for sock in self.open:
                try:  # not SSLSocket's own version: another thread uses it
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
                except OSError:
                    pass


def lan_ip():
    """The address this computer uses on its main network. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
        except OSError:
            raise Problem("No network found. Give this computer's address")


def certificate(ip):
    """Make a self-signed certificate for this address, or reuse it."""
    base = os.environ.get("XDG_DATA_HOME") or \
        os.path.expanduser("~/.local/share")
    folder = os.path.join(base, "mon")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    cert = os.path.join(folder, f"{ip}.crt")
    key = os.path.join(folder, f"{ip}.key")
    try:
        good = os.path.exists(key) and os.path.exists(cert) and run(
            "openssl", "x509", "-in", cert, "-noout", "-checkend", "86400")[0]
        if not good:
            old = os.umask(0o077)
            try:
                ok, out = run(
                    "openssl", "req", "-x509", "-newkey", "ec",
                    "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-days", "365", "-subj", "/CN=mon.py screen",
                    "-addext", f"subjectAltName=IP:{ip},DNS:localhost",
                    "-addext", "extendedKeyUsage=serverAuth",
                    "-keyout", key, "-out", cert)
            finally:
                os.umask(old)
            if not ok:
                raise Problem(f"openssl failed: {out}")
    except FileNotFoundError:
        raise Problem("HTTPS needs the openssl command")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    with open(cert) as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    return ctx, hashlib.sha256(der).hexdigest()
