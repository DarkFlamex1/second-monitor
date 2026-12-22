"""The background program. The command line and the tray both talk to it.

It listens on a socket that only this user can reach. A request is one line
of JSON, {"do": "on", ...}, and so is the answer: the status, or {"error"}.
"""
import dataclasses
import fcntl
import json
import os
import signal
import socket
import socketserver
import threading
import time
import traceback

from . import settings
from .session import Session
from .util import Problem


def socket_path():
    folder = os.environ.get("XDG_RUNTIME_DIR")
    if not folder:
        raise Problem("XDG_RUNTIME_DIR is not set. "
                      "Run this in your desktop session")
    return os.path.join(folder, "second-monitor.sock")


def logs_folder():
    base = os.environ.get("XDG_DATA_HOME") or \
        os.path.expanduser("~/.local/share")
    return os.path.join(base, "second-monitor", "perf-logs")


class Daemon:
    def __init__(self, make=Session):
        self.make = make
        self.lock = threading.Lock()  # one change at a time
        self.session = None
        self.state = "off"     # off, starting, on or stopping
        self.quit = threading.Event()

    def handle(self, request):
        """Returns the answer. Raises Problem."""
        what = request.get("do")
        if what == "status":  # never waits, not even for a password prompt
            return self.status()
        if what == "perf":
            return self.perf()
        if what not in ("on", "off", "toggle", "set", "quit"):
            raise Problem(f"Unknown request: {what}")
        changes = request.get("changes") or {}
        with self.lock:
            if self.quit.is_set():
                raise Problem("The background program is stopping")
            if what == "toggle":
                what = "off" if self.session else "on"
            if what == "set":
                self.set(changes)
            elif what == "on":
                self.on(changes)
            else:
                self.off()
        return self.status()

    def on(self, changes):
        """Turn on, or switch over if already on with other settings."""
        old = settings.load()
        new = settings.change(old, changes)
        if self.session and self.session.problem():
            self.off()
        if self.session:
            self.switch(new)
        else:
            self.start(new)
        if new != old:  # remember only what worked
            settings.save(new)

    def set(self, changes):
        old = settings.load()
        new = settings.change(old, changes)
        if self.session:
            self.switch(new)
        if new != old:
            settings.save(new)

    def switch(self, new):
        """Change what is on. If that fails, go back to what worked."""
        before = self.session.settings
        if not settings.restarts(before, new):
            return self.session.apply(new)
        self.off()
        try:
            self.start(new)
        except Problem as e:
            try:
                self.start(before)
            except Problem:
                raise e
            raise Problem(f"{e}\nThe old settings are back in use")

    def from_page(self, session, changes):
        with self.lock:
            if session is not self.session:
                raise Problem("This connection has ended")
            self.set(changes)

    def perf(self):
        """Have the open page start a perf test, as it takes part in it."""
        session = self.session
        if not session or not session.screen.attached:
            raise Problem("Turn on and open the page first")
        session.perf.wanted = True
        end = time.monotonic() + 5
        while session.perf.wanted and time.monotonic() < end:
            time.sleep(0.05)
        if session.perf.wanted:
            session.perf.wanted = False
            raise Problem("The page did not answer. Keep it open and visible")
        return self.status()

    def start(self, new):
        self.state = "starting"
        try:
            self.session = self.make(new, self.from_page, logs_folder())
        finally:
            self.state = "on" if self.session else "off"

    def off(self):
        if self.session:
            self.state = "stopping"
            try:
                self.session.stop()
            finally:
                self.session, self.state = None, "off"

    def status(self):
        session = self.session
        out = {"state": self.state}
        if session:
            out.update(session.status(),
                       settings=dataclasses.asdict(session.settings))
        else:
            out["settings"] = dataclasses.asdict(settings.load())
        return out


def offline():
    """The status while no daemon runs."""
    try:
        now, problem = settings.load(), None
    except Problem as e:
        now, problem = settings.Settings(), str(e)
    return {"state": "off", "settings": dataclasses.asdict(now),
            "problem": problem}


def make_server(path, daemon):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                request = json.loads(self.rfile.readline(65536))
                if not isinstance(request, dict):
                    raise ValueError
                answer = daemon.handle(request)
            except ValueError:
                answer = {"error": "Bad request"}
            except Problem as e:
                answer = {"error": str(e)}
            except Exception as e:  # a bug; keep running and say so
                traceback.print_exc()
                answer = {"error": f"Something went wrong: {e!r}"}
            try:
                self.wfile.write(json.dumps(answer).encode() + b"\n")
            except OSError:  # whoever asked has left
                pass
            if answer.get("state") and request.get("do") == "quit":
                daemon.quit.set()

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    old = os.umask(0o177)
    try:
        return Server(path, Handler)
    finally:
        os.umask(old)


def main():
    path = socket_path()
    lock = open(path + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Problem("The background program is already running")
    if os.path.exists(path):  # left over from a run that was killed
        os.unlink(path)
    daemon = Daemon()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: daemon.quit.set())
    server = make_server(path, daemon)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print("Ready", flush=True)
    daemon.quit.wait()
    with daemon.lock:  # lets a change that is under way finish
        daemon.off()
    server.shutdown()
    os.unlink(path)


def ask(request, timeout=None):
    """Send a request to the daemon. Raises ConnectionError if it is not
    running, and Problem if it refuses."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        try:
            s.connect(socket_path())
        except FileNotFoundError:
            raise ConnectionRefusedError
        s.sendall(json.dumps(request).encode() + b"\n")
        with s.makefile("rb") as f:
            line = f.readline()
    if not line:
        raise Problem("The background program ended before it answered")
    answer = json.loads(line)
    if "error" in answer:
        raise Problem(answer["error"])
    return answer
