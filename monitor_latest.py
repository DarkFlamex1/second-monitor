#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Show an extra Hyprland (or Sway) screen in a browser. View only.

Needs no packages. Run it from a terminal inside your desktop session:

    uv run monitor_latest.py --lan --https

and open the address it prints on the other computer. The browser warns once
about the self-signed certificate: compare its SHA-256 fingerprint with the one
printed here. Without --https, --lan is unencrypted. Or leave both out and
tunnel, which is encrypted and gives no warning:

    ssh -L 8000:localhost:8000 you@linux-ip

Or connect over a hotspot, without internet access:

    uv run monitor_latest.py --hotspot

It asks for your sudo password, prints the Wi-Fi name and password, and stays
on its own home Wi-Fi meanwhile. It needs iw, wpa_supplicant, dnsmasq and
iptables. Ctrl+C removes the hotspot again.

The extra screen goes away when you close the page. Press Ctrl+C to quit.
"""
import argparse
import array
import base64
import ctypes
import glob
import hashlib
import json
import math
import mmap
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

BAND = 32        # rows compared at a time
CELL = 128       # columns compared at a time
MAX_CHUNK = 128  # most rows compressed as one piece
MAX_WIDE = 1024  # and most columns
STILL = 0.3      # seconds without changes before lossy parts are made exact
REFINE = 150_000  # about how many bytes of that to send at once
CLOSED = 2       # seconds from closing the page to removing the screen
LOST = 30        # the same when the page just goes quiet (Wi-Fi, sleep)
HEAL = 0.25      # seconds without damage before a plain copy double-checks


# ---------------------------------------------------------------- compositor

def run(*cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.returncode == 0, (p.stdout + p.stderr).strip()


def fit(w, h, scale):
    """Trim a size so that the scale divides it evenly, as Hyprland requires.

    Scales count in steps of 1/120. Returns (w, h, scale).
    """
    k = round(scale * 120)
    step = math.lcm(2, k // math.gcd(k, 120))
    return w // step * step, h // step * step, k / 120


class Hyprland:
    def __init__(self, scale):
        self.scale = scale
        self.name = "mac"

    def create(self):
        if self.name in self.names():
            return  # left over from a run that was killed; take it over
        _, out = run("hyprctl", "output", "create", "headless", self.name)
        if self.name not in self.names():
            raise RuntimeError(f"Hyprland did not create the screen: {out}")

    def names(self):
        ok, out = run("hyprctl", "-j", "monitors", "all")
        if not ok:
            raise RuntimeError(f"hyprctl failed: {out}")
        return [m["name"] for m in json.loads(out)]

    def resize(self, w, h):
        mode = f"{w}x{h}@60"
        _, out = run("hyprctl", "keyword", "monitor",
                     f"{self.name},{mode},auto,{self.scale:.6g}")
        if out != "ok":  # Lua configs use eval instead of keyword
            _, out2 = run("hyprctl", "eval",
                          f'hl.monitor({{output="{self.name}", mode="{mode}", '
                          f'position="auto", scale={self.scale:.6g}}})')
            if out2 != "ok":
                print(f"Could not set the size: {out} / {out2}", flush=True)

    def remove(self):
        run("hyprctl", "output", "remove", self.name)

    def launch(self, cmd):
        """Open a program on this screen without moving the focus."""
        _, out = run("hyprctl", "-j", "monitors", "all")
        space = next(m["activeWorkspace"]["id"] for m in json.loads(out)
                     if m["name"] == self.name)
        line = shlex.join(cmd)
        _, out = run("hyprctl", "eval",
                     f"hl.exec_cmd({json.dumps(line)}, {{workspace="
                     f'"{space} silent", no_initial_focus=true}})')
        if out != "ok":  # configs that are not Lua
            _, out = run("hyprctl", "dispatch", "exec",
                         f"[workspace {space} silent;noinitialfocus] {line}")
            if out != "ok":
                raise RuntimeError(f"Hyprland did not start {cmd[0]}: {out}")

    def windows(self, cls):
        _, out = run("hyprctl", "-j", "clients")
        return [c["pid"] for c in json.loads(out) if c["class"] == cls]


class Sway:
    def __init__(self, scale):
        self.scale = scale
        self.name = None

    def names(self):
        ok, out = run("swaymsg", "-r", "-t", "get_outputs")
        if not ok:
            raise RuntimeError(f"swaymsg failed: {out}")
        return [o["name"] for o in json.loads(out)]

    def create(self):
        before = set(self.names())
        _, out = run("swaymsg", "create_output")
        new = set(self.names()) - before
        if not new:
            raise RuntimeError(f"Sway did not create the screen: {out}")
        self.name = new.pop()

    def resize(self, w, h):
        run("swaymsg", f"output {self.name} mode --custom {w}x{h}@60Hz "
                       f"scale {self.scale:.6g}")

    def remove(self):
        if self.name:
            run("swaymsg", f"output {self.name} unplug")


# ------------------------------------------------- minimal Wayland client

class WaylandError(Exception):
    pass


class Wayland:
    """Just enough of the wire protocol to copy one output's pixels."""

    def __init__(self, output_name):
        path = os.environ.get("WAYLAND_DISPLAY", "wayland-0")
        if not path.startswith("/"):
            path = os.path.join(os.environ["XDG_RUNTIME_DIR"], path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.buf = b""
        self.next_id = 2
        self.free = []
        self.handlers = {1: self.on_display}
        self.pool = None
        self.stamp = 0.0       # when the compositor drew the last copy
        try:
            self.sock.connect(path)
            self.bind_all(output_name)
        except BaseException:
            self.close()
            raise

    def bind_all(self, output_name):
        globals_ = []

        def on_registry(op, d):
            if op == 0:
                name, n = struct.unpack_from("=II", d)
                iface = d[8:8 + n - 1].decode()
                ver, = struct.unpack_from("=I", d, 8 + (n + 3 & ~3))
                globals_.append((name, iface, ver))

        self.registry = self.new(on_registry)
        self.send(1, 1, struct.pack("=I", self.registry))
        self.roundtrip()

        self.output = self.shm = self.manager = None
        found = {}
        for name, iface, ver in globals_:
            if iface == "wl_shm":
                self.shm = self.bind(name, iface, 1)
            elif iface == "zwlr_screencopy_manager_v1":
                self.manager = self.bind(name, iface, min(ver, 3))
                self.has_done = ver >= 3
            elif iface == "wl_output" and ver >= 4:
                def on_output(op, d, box=[]):
                    if op == 4:
                        n, = struct.unpack_from("=I", d)
                        found[d[4:4 + n - 1].decode()] = box[0]
                box = []
                oid = self.bind(name, iface, 4,
                                lambda op, d, b=box: on_output(op, d, b))
                box.append(oid)
        self.roundtrip()
        if not self.manager:
            raise WaylandError("the compositor has no wlr-screencopy support")
        self.output = found.get(output_name)
        if not self.output:
            raise WaylandError(f"screen {output_name} is not there")

    def new(self, handler=None):
        if self.free:
            oid = self.free.pop()
        else:
            oid, self.next_id = self.next_id, self.next_id + 1
        self.handlers[oid] = handler
        return oid

    def bind(self, name, iface, ver, handler=None):
        oid = self.new(handler)
        s = iface.encode() + b"\0"
        s = struct.pack("=I", len(s)) + s + b"\0" * (-len(s) % 4)
        self.send(self.registry, 0,
                  struct.pack("=I", name) + s + struct.pack("=II", ver, oid))
        return oid

    def send(self, obj, op, data=b"", fd=None):
        msg = struct.pack("=II", obj, (8 + len(data)) << 16 | op) + data
        if fd is None:
            self.sock.sendall(msg)
        else:
            self.sock.sendmsg([msg], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                       array.array("i", [fd]))])

    def on_display(self, op, d):
        if op == 0:
            _, code, n = struct.unpack_from("=III", d)
            raise WaylandError(d[12:12 + n - 1].decode(errors="replace"))
        oid, = struct.unpack("=I", d)
        self.handlers.pop(oid, None)
        self.free.append(oid)

    def pump(self, done, timeout):
        """Handle events until done() is true. False if time runs out."""
        end = time.monotonic() + timeout
        while True:
            while len(self.buf) >= 8:
                obj, word = struct.unpack_from("=II", self.buf)
                size = word >> 16
                if len(self.buf) < size:
                    break
                data, self.buf = self.buf[8:size], self.buf[size:]
                h = self.handlers.get(obj)
                if h:
                    h(word & 0xFFFF, data)
            if done():
                return True
            left = end - time.monotonic()
            if left <= 0:
                return False
            self.sock.settimeout(left)
            try:
                got = self.sock.recv(65536)
            except socket.timeout:
                return False
            finally:
                self.sock.settimeout(None)
            if not got:
                raise WaylandError("the compositor closed the connection")
            self.buf += got

    def roundtrip(self):
        hit = []
        self.send(1, 0, struct.pack("=I", self.new(lambda op, d: hit.append(1))))
        if not self.pump(lambda: hit, 5):
            raise WaylandError("the compositor did not answer")

    def ensure_buffer(self, spec):
        if self.pool and self.pool[0] == spec:
            return self.pool[1], self.pool[2]
        self.drop_buffer()
        fmt, w, h, stride = spec
        # shared memory: a nameless file in the in-memory runtime folder
        with tempfile.TemporaryFile(dir=os.environ["XDG_RUNTIME_DIR"]) as f:
            os.ftruncate(f.fileno(), stride * h)
            mem = mmap.mmap(f.fileno(), stride * h)
            pool = self.new()
            self.send(self.shm, 0,
                      struct.pack("=Ii", pool, stride * h), f.fileno())
        buf = self.new()
        self.send(pool, 0, struct.pack("=IiiiiI", buf, 0, w, h, stride, fmt))
        self.send(pool, 1)
        self.pool = (spec, buf, mem)
        return buf, mem

    def drop_buffer(self):
        if self.pool:
            self.send(self.pool[1], 0)
            self.pool[2].close()
            self.pool = None

    def capture(self, wait_for_damage):
        """Return (format, w, h, stride, flipped, pixels), or None."""
        st = {"spec": None, "done": False, "end": None, "flags": 0}

        def on_frame(op, d):
            if op == 0:
                st["spec"] = struct.unpack("=IIII", d)
                st["done"] = st["done"] or not self.has_done
            elif op == 1:
                st["flags"], = struct.unpack("=I", d)
            elif op == 2:
                hi, lo, ns = struct.unpack("=III", d)
                self.stamp = (hi << 32 | lo) + ns / 1e9
                st["end"] = "ready"
            elif op == 3:
                st["end"] = "failed"
            elif op == 6:
                st["done"] = True

        frame = self.new(on_frame)
        self.send(self.manager, 0,
                  struct.pack("=IiI", frame, 1, self.output))
        try:
            if not self.pump(lambda: st["done"] or st["end"], 5):
                raise WaylandError("no answer to a screen copy")
            if st["end"] or not st["spec"]:
                raise WaylandError("the screen copy was refused")
            buf, mem = self.ensure_buffer(st["spec"])
            self.send(frame, 2 if wait_for_damage else 0,
                      struct.pack("=I", buf))
            if not self.pump(lambda: st["end"],
                             HEAL if wait_for_damage else 5):
                if wait_for_damage:
                    return None
                raise WaylandError("a screen copy timed out")
            if st["end"] == "failed":
                raise WaylandError("the screen copy failed")
            return (*st["spec"], bool(st["flags"] & 1), mem[:])
        finally:
            self.handlers[frame] = None
            self.send(frame, 1)

    def close(self):
        self.sock.close()


# -------------------------------------------------------------------- frames

# wl_shm formats: bytes in memory are B,G,R,x or R,G,B,x
BGR = {0, 1}
RGB = {0x34324241, 0x34324258}


class Screen:
    def __init__(self, comp, fps):
        self.comp = comp
        self.gap = 1 / fps
        self.cond = threading.Condition()
        self.frame = None      # (format, w, h, stride, flipped, pixels)
        self.seq = 0
        self.taken = 0.0       # when the newest frame was captured
        self.age = 0.0         # how old it was by then, in seconds
        self.last_seen = 0.0
        self.size = None
        self.size_lock = threading.Lock()
        self.attached = False
        self.stopped = False
        self.deadline = 0.0    # when to remove the screen
        self.warned = None
        threading.Thread(target=self.loop, daemon=True).start()
        threading.Thread(target=self.watch, daemon=True).start()

    def seen(self):
        self.last_seen = time.monotonic()
        self.deadline = self.last_seen + LOST

    def closing(self):
        self.deadline = time.monotonic() + CLOSED

    def watch(self):
        while True:
            time.sleep(0.25)
            if self.attached and time.monotonic() > self.deadline:
                with self.size_lock:
                    if time.monotonic() > self.deadline:
                        self.detach()

    def detach(self):
        """Remove the screen. Call with size_lock held."""
        if self.attached:
            self.attached = False
            self.size = None
            self.comp.remove()
            with self.cond:
                self.frame = None
            print("Page closed, screen removed", flush=True)

    def stop(self):
        with self.size_lock:
            self.stopped = True
            self.detach()

    def configure(self, w, h, scale, fps):
        self.gap = 1 / fps
        want = fit(w, h, scale)
        with self.size_lock:
            if self.stopped:
                raise RuntimeError("stopping")
            if not self.attached:
                self.comp.create()
                self.attached = True
            if want != self.size:
                self.size = want
                w, h, self.comp.scale = want
                self.comp.resize(w, h)
                print(f"Screen size {w}x{h}, scale {scale:g}", flush=True)

    def loop(self):
        wl = None
        while True:
            if not self.attached and wl:
                wl.close()
                wl = None
            if not self.size or time.monotonic() - self.last_seen > 3:
                time.sleep(0.03)
                continue
            start = time.monotonic()
            try:
                if wl is None:
                    wl = Wayland(self.comp.name)
                    got = wl.capture(False)
                else:
                    got = wl.capture(True) or wl.capture(False)
                if got[0] not in BGR | RGB:
                    raise WaylandError(
                        f"pixel format {got[0]:#x} is not supported; "
                        "use an 8-bit mode for this screen")
                self.warned = None
            except (WaylandError, OSError) as e:
                if self.attached and str(e) != self.warned:
                    self.warned = str(e)
                    print(f"Capture: {e}; retrying", flush=True)
                if wl:
                    wl.close()
                wl = None
                time.sleep(0.2)
                continue
            old = self.frame
            if old is None or old != got:
                with self.cond:
                    if not self.attached:
                        continue
                    self.frame = got
                    self.taken = time.monotonic()
                    self.age = min(max(self.taken - wl.stamp, 0), 1)
                    self.seq += 1
                    self.cond.notify_all()
            time.sleep(max(0, self.gap - (time.monotonic() - start)))

    def newer(self, seq, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.frame and self.seq != seq, timeout)
            return self.seq, self.frame, self.taken, self.age


class Jpeg:
    """The system's libjpeg-turbo, if there is one."""

    def __init__(self):
        self.lib = None
        for name in ("libturbojpeg.so.0", "libturbojpeg.so"):
            try:
                lib = ctypes.CDLL(name)
                break
            except OSError:
                pass
        else:
            return
        ptr, num = ctypes.c_void_p, ctypes.c_int
        lib.tjInitCompress.restype = ptr
        lib.tjInitCompress.argtypes = []
        lib.tjBufSize.restype = ctypes.c_ulong
        lib.tjBufSize.argtypes = [num, num, num]
        lib.tjCompress2.restype = num
        lib.tjCompress2.argtypes = [
            ptr, ptr, num, num, num, num, ctypes.POINTER(ptr),
            ctypes.POINTER(ctypes.c_ulong), num, num, num]
        self.lib = lib
        self.local = threading.local()

    def pack(self, px, stride, x, y, w, h, quality):
        """Compress one rectangle. None if that did not work."""
        sub = 0 if quality >= 90 else 2  # full or quarter colour detail
        mine = self.local
        if not hasattr(mine, "handle"):
            mine.handle = self.lib.tjInitCompress()
            mine.buf = ctypes.create_string_buffer(
                self.lib.tjBufSize(MAX_WIDE, MAX_CHUNK, 0))
        out = ctypes.c_void_p(ctypes.addressof(mine.buf))
        size = ctypes.c_ulong(len(mine.buf))
        start = ctypes.cast(ctypes.c_char_p(px), ctypes.c_void_p).value
        # Pixel format 2 is R,G,B,x. For B,G,R,x this swaps red and blue, and
        # the page swaps them back, as it does for exact pieces.
        bad = self.lib.tjCompress2(
            mine.handle, start + y * stride + x * 4, w, stride, h, 2,
            ctypes.byref(out), ctypes.byref(size), sub, quality, 1024)
        return None if bad else mine.buf[:size.value]


JPEG = Jpeg()
MEMCMP = ctypes.CDLL(None).memcmp
MEMCMP.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
# Picture modes: JPEG quality, how much smaller than the exact version a JPEG
# must be to be worth it, and how far something must shrink by itself for JPEG
# not to be tried at all. Text and flat colours mostly stay exact.
MODES = {"exact": None, "balanced": (85, 0.4, 0.08), "fast": (60, 0.9, 0.01),
         "fastest": (35, 1.0, 0.003)}


class Viewer:
    """Remembers what the browser has, so only changed parts are sent."""

    def __init__(self, screen):
        self.screen = screen
        self.have = None
        self.seq = -1
        self.lossy = {}        # cells (column, band) the browser has as
                               # JPEG, and since when
        self.changed = 0.0     # when something last moved
        self.count = 0
        self.trace = None      # a list while a perf test runs
        self.lock = threading.Lock()
        self.workers = ThreadPoolExecutor(os.cpu_count() or 4)

    @staticmethod
    def rects(w, h, stride, new, old, cells=None, wide=MAX_WIDE):
        """Rectangles (x, y, w, h) covering what changed, or given cells."""
        done, open_ = [], {}
        if old is not None:  # compare in place: copying whole frames is slow
            new_at, old_at = (ctypes.cast(ctypes.c_char_p(p), ctypes.c_void_p)
                              .value for p in (new, old))
        cols = range(0, w, CELL)
        for y in range(0, h, BAND):
            n = min(BAND, h - y)
            a, b = y * stride, (y + n) * stride
            if cells is not None:
                hit = [(x // CELL, y // BAND) in cells for x in cols]
            elif old is None:
                hit = [True] * len(cols)
            elif not MEMCMP(new_at + a, old_at + a, b - a):
                hit = []
            else:
                hit = [False] * len(cols)
                same = [(0, len(cols))]  # runs of cells with no change yet
                for r in range(a, b, stride):
                    left = []
                    for c, d in same:
                        p, q = r + c * CELL * 4, r + min(d * CELL, w) * 4
                        if new[p:q] == old[p:q]:
                            left.append((c, d))
                            continue
                        for i in range(c, d):
                            p = r + i * CELL * 4
                            q = min(p + CELL * 4, r + w * 4)
                            if new[p:q] != old[p:q]:
                                hit[i] = True
                            elif left and left[-1][1] == i:
                                left[-1] = (left[-1][0], i + 1)
                            else:
                                left.append((i, i + 1))
                    same = left
                    if not same:
                        break
            runs, start = [], None
            for i, on in enumerate([*hit, False]):
                if start is not None and (
                        not on or (i - start) * CELL >= wide):
                    x = start * CELL
                    runs.append((x, min(i * CELL, w) - x))
                    start = None
                if on and start is None:
                    start = i
            still = {}
            for run in runs:  # grow the piece above when it lines up
                rect = open_.pop(run, None)
                if rect and rect[3] + n <= MAX_CHUNK:
                    rect[3] += n
                else:
                    if rect:
                        done.append(rect)
                    rect = [run[0], y, run[1], n]
                still[run] = rect
            done += open_.values()
            open_ = still
        return done + list(open_.values())

    @staticmethod
    def cells(rect):
        x, y, w, h = rect
        return {(i // CELL, j // BAND) for i in range(x, x + w, CELL)
                for j in range(y, y + h, BAND)}

    @staticmethod
    def pack(px, stride, rect, mode, level):
        """Returns (is JPEG, data)."""
        x, y, w, h = rect
        rows = [px[r:r + w * 4] for r in
                range(y * stride + x * 4, (y + h) * stride + x * 4, stride)]
        lossy = MODES[mode] if JPEG.lib else None
        if lossy:
            quality, worth, tiny = lossy
            # A sample of rows tells pictures apart cheaply: they barely
            # shrink, so trying the exact way first would waste time.
            some = b"".join(rows[::8])
            picture = len(zlib.compress(some, 1)) > len(some) * 0.45
            exact = None if picture else zlib.compress(b"".join(rows), level)
            if picture or len(exact) > w * h * 4 * tiny:
                jpeg = JPEG.pack(px, stride, x, y, w, h, quality)
                if jpeg and (picture or len(jpeg) < len(exact) * worth):
                    return True, jpeg
            if exact:
                return False, exact
        return False, zlib.compress(b"".join(rows), level)

    def exact(self, frame, cells, level, budget):
        """Exact versions of some of these cells, about budget bytes."""
        fmt, w, h, stride, flipped, px = frame
        # small pieces, so that a new change never waits long behind them
        todo = self.rects(w, h, stride, px, None, cells,
                          2 * CELL) if cells else []
        rects, packed, size = [], [], 0
        while todo and size < budget:
            some, todo = todo[:2], todo[2:]
            new = list(self.workers.map(
                lambda r: self.pack(px, stride, r, "exact", level), some))
            rects += some
            packed += new
            size += sum(len(d) for _, d in new)
        return rects, packed

    def next(self, client_seq, mode="exact", level=6):
        asked = time.monotonic()
        with self.lock:
            if client_seq != self.seq:
                self.have, self.seq, self.lossy = None, -1, {}
            wait = 1.0
            if self.lossy:
                wait = 0 if mode == "exact" else \
                    max(0, self.changed + STILL - asked)
            seq, frame, taken, age = self.screen.newer(self.seq, wait)
            if frame is None:
                return b""
            refine = seq == self.seq
            if refine and not self.lossy:
                return b""
            start = found = time.monotonic()
            fmt, w, h, stride, flipped, px = frame
            if refine:
                # nothing moved: replace JPEG parts with exact ones, a few at
                # a time so that new changes never wait long
                rects, packed = self.exact(frame, self.lossy, level, REFINE)
            else:
                self.changed = start
                old = self.have[5] if self.have and \
                    self.have[:5] == frame[:5] else None
                if old is None:
                    self.lossy = {}
                rects = self.rects(w, h, stride, px, old)
                found = time.monotonic()
                packed = list(self.workers.map(
                    lambda r: self.pack(px, stride, r, mode, level), rects))
                # something keeps moving: use small frames to sharpen the
                # parts that have been still for a while
                room = REFINE // 3 - sum(len(d) for _, d in packed)
                if room > 0 and self.lossy:
                    fresh = set().union(*map(self.cells, rects))
                    rest = {c for c, t in self.lossy.items()
                            if start - t > 1 and c not in fresh}
                    more = self.exact(frame, rest, level, room)
                    rects, packed = rects + more[0], packed + more[1]
            for rect, (jpeg, _) in zip(rects, packed):
                for c in self.cells(rect):
                    if jpeg:
                        self.lossy[c] = start
                    else:
                        self.lossy.pop(c, None)
            now = time.monotonic()
            # the times are in ms: waiting to be sent, compressing, the whole
            # time this request spent here, and capturing; last, how much of
            # the screen is JPEG now
            total = math.ceil(w / CELL) * math.ceil(h / BAND)
            self.count += 1
            if self.trace is not None:
                self.trace.append({
                    "id": self.count, "seq": seq, "t": start,
                    "taken": taken, "refine": refine, "cap": age * 1000,
                    "wait": (start - taken) * 1000,
                    "find": (found - start) * 1000,
                    "pack": (now - found) * 1000,
                    "bytes": sum(len(d) for _, d in packed),
                    "pieces": len(rects),
                    "jpeg": sum(j for j, _ in packed),
                    "changed": sum(r[2] * r[3] for r in rects) / (w * h)})
            out = [struct.pack("<IIIIIfffffI", seq, w, h, stride // 4,
                               (fmt in BGR) | flipped << 1 | refine << 2,
                               (start - max(taken, 0)) * 1000,
                               (now - start) * 1000, (now - asked) * 1000,
                               age * 1000, len(self.lossy) / total, self.count)]
            for rect, (jpeg, z) in zip(rects, packed):
                out += [struct.pack("<IIIIII", *rect, jpeg, len(z)), z]
            self.have, self.seq = frame, seq
            return b"".join(out)


# ----------------------------------------------------------------- perf test

PERF_CLASS = "mon-perf"
SPIKE = 100      # ms of total delay that counts as a spike
PATIENCE = 10    # seconds to wait for the page's half of the results
STAGES = ("cap", "wait", "find", "pack", "net", "draw")
STAGE_NAMES = {"cap": "capture", "wait": "waiting to send",
               "find": "finding changes", "pack": "compressing",
               "net": "network", "draw": "unpack and draw"}
# name, seconds, what the terminal plays
STEPS = [("idle", 2, None), ("open", 5, None), ("close", 4, None),
         ("typing", 6, "typing"), ("ls", 6, "ls"), ("scroll", 6, "scroll"),
         ("pages", 6, "pages"), ("colors", 4, "colors")]
TERMINALS = {"kitty": ["--class", PERF_CLASS, "-o",
                       "confirm_os_window_close=0"],
             "alacritty": ["--class", PERF_CLASS, "-e"],
             "foot": ["--app-id", PERF_CLASS]}


def play(what):
    """Runs inside a test terminal and keeps it busy until it is closed."""
    out = sys.stdout
    listing = ["ls", "-la", "--color=always", "/usr/bin"]
    lines = subprocess.run(listing, capture_output=True, text=True,
                           errors="replace").stdout.splitlines()
    cols, rows = os.get_terminal_size()
    n = 0
    while True:
        if what == "typing":
            out.write("the quick brown fox jumps over the lazy dog "[n % 44])
            pause = 0.08
        elif what == "ls":
            subprocess.run(listing)
            pause = 0.4
        elif what == "scroll":
            out.write(lines[n % len(lines)] + "\n")
            pause = 0.03
        elif what == "pages":  # move down through a text, then up again
            top = abs((n * 3) % 600 - 300)
            out.write("\033[H" + "\n".join(
                line + "\033[0m\033[K" for line in lines[top:top + rows - 1]))
            pause = 0.033
        elif what == "colors":  # every cell changes: the worst case
            out.write("\033[H" + "\n".join("".join(
                f"\033[48;2;{(x * 5 + n * 9) % 256};{(y * 7 + n * 5) % 256};"
                f"{(x + y + n * 3) * 3 % 256}m " for x in range(cols))
                for y in range(rows)))
            pause = 0.05
        else:  # "once": one listing, then stay open
            subprocess.run(["sh", "-c", shlex.join(listing) + " | head -100"])
            pause = 3600
        out.flush()
        n += 1
        time.sleep(pause)


def middle(values, part=0.5):
    values = sorted(values)
    return values[min(int(len(values) * part), len(values) - 1)] \
        if values else 0.0


class PerfTest:
    """Drives terminals on the extra screen and logs how every frame did."""

    def __init__(self, comp, screen, viewer):
        self.comp, self.screen, self.viewer = comp, screen, viewer
        self.folder = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "perf-logs")
        self.lock = threading.Lock()
        self.thread = None
        self.running = False
        self.quit = threading.Event()
        self.step = ""
        self.error = ""
        self.marks = []
        self.begin = 0.0
        self.trace = None      # our half of the results, until joined

    def start(self):
        """Returns an error message, or an empty string."""
        if not hasattr(self.comp, "launch"):
            return "The perf test needs Hyprland"
        term = next((t for t in TERMINALS if shutil.which(t)), None)
        if not term:
            return "The perf test needs " + ", ".join(TERMINALS)
        with self.lock:
            if self.running:
                return "A perf test is already running"
            if self.quit.is_set() or not self.screen.attached:
                return "The screen is not ready"
            self.running, self.error, self.marks = True, "", []
            self.term = [term, *TERMINALS[term]]
            self.begin = time.monotonic()
            self.trace = self.viewer.trace = []
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()
        print("Perf test started", flush=True)
        return ""

    def open(self, what):
        self.comp.launch([*self.term, sys.executable,
                          os.path.abspath(__file__), "--play", what])

    def close(self, most=99):
        for pid in self.comp.windows(PERF_CLASS)[:most]:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def mark(self, name):
        self.step = name
        self.marks.append((time.monotonic(), name))

    def pause(self, seconds):
        if self.quit.wait(seconds) or not self.screen.attached:
            raise RuntimeError("The test was interrupted")

    def run(self):
        try:
            self.close()  # left over from a run that was killed
            for name, seconds, what in STEPS:
                if what:
                    self.mark("setup")
                    self.close()
                    self.open(what)
                    self.pause(1.2)
                self.mark(name)
                if name == "open":
                    for _ in range(4):
                        self.open("once")
                        self.pause(seconds / 4)
                elif name == "close":
                    for _ in range(4):
                        self.close(1)
                        self.pause(seconds / 4)
                else:
                    self.pause(seconds)
        except (RuntimeError, StopIteration, ValueError, KeyError) as e:
            self.error = str(e) or type(e).__name__
        finally:
            self.mark("end")
            self.close()
            self.running = False
        trace = self.trace
        self.quit.wait(PATIENCE)
        if self.trace is trace and self.viewer.trace is trace:
            print("Perf test: the page sent no results, saving ours",
                  flush=True)
            self.finish(None)

    def stop(self):
        self.quit.set()
        if self.thread:
            self.thread.join(5)

    def state(self):
        return {"running": self.running, "step": self.step,
                "error": self.error}

    def finish(self, sent):
        """Join the browser's half with ours, write the logs, summarize.

        With None there is only our half. The page may still send its own
        later, which writes a complete log.
        """
        with self.lock:
            trace = self.trace
            if self.running or trace is None:
                raise ValueError("no finished test")
            self.viewer.trace = None
            if sent:
                self.trace = None
        alone = sent is None
        sent = sent or {"frames": [{"id": f["id"], "net": 0, "draw": 0}
                                   for f in trace],
                        "pings": [], "settings": {}}
        theirs = {int(f["id"]): f for f in sent["frames"]}
        frames = []
        for f in map(dict, trace):
            f["t"] -= self.begin
            f["taken"] -= self.begin
            f["step"] = next((n for t, n in reversed(self.marks)
                              if t - self.begin <= f["t"]), "setup")
            other = theirs.get(f["id"])
            if other:
                f["net"], f["draw"] = float(other["net"]), float(other["draw"])
                f["total"] = sum(f[k] for k in STAGES)
            frames.append(f)
        pings = [(str(p["step"])[:20], float(p["ms"])) for p in sent["pings"]]
        settings = {k: sent["settings"].get(k) for k in
                    ("mode", "level", "awake", "fps", "scale", "res",
                     "width", "height", "browser")}
        spikes = self.spikes(frames)
        text = self.report(frames, pings, settings, spikes)
        if alone:
            text = "The page sent no results: net and draw are missing\n" + text
        os.makedirs(self.folder, exist_ok=True)
        path = os.path.join(self.folder, time.strftime("%Y%m%d-%H%M%S") +
                            ("-server-only" if alone else ""))
        with open(path + ".txt", "w") as f:
            f.write(text + "\n")
        data = {"settings": settings, "error": self.error,
                "load": os.getloadavg(), "wifi": self.wifi(),
                "marks": [(t - self.begin, n) for t, n in self.marks],
                "spikes": spikes, "pings": pings, "frames": frames}
        with open(path + ".json", "w") as f:
            json.dump(data, f, default=lambda v: None)
        print(f"{text}\nLogs  {path}.txt and .json", flush=True)
        return text

    @staticmethod
    def wifi():
        """Signal and speed of the hotspot link, if that is what we use."""
        ok, out = run("iw", "dev", HOTSPOT_IF, "station", "dump") \
            if shutil.which("iw") else (False, "")
        return dict(re.findall(
            r"^\s+(signal|tx bitrate|rx bitrate|tx retries|tx failed):"
            r"\s+(.+)$", out, re.M)) if ok else {}

    @staticmethod
    def spikes(frames):
        """Slow frames, each with the stage furthest above its usual time."""
        real = [f for f in frames if "total" in f and not f["refine"]]
        usual = {k: middle([f[k] for f in real]) for k in STAGES}
        found = []
        for f in real:
            if f["total"] < SPIKE:
                continue
            cause = max(STAGES, key=lambda k: f[k] - usual[k])
            before = next((b for b in frames if b["id"] == f["id"] - 1), None)
            found.append({
                "id": f["id"], "t": f["t"], "step": f["step"],
                "total": f["total"], "cause": cause, "ms": f[cause],
                "usual": usual[cause], "bytes": f["bytes"],
                "after_refine": bool(before and before["refine"] and
                                     cause == "wait")})
        return found

    def report(self, frames, pings, settings, spikes):
        real = [f for f in frames if "total" in f and not f["refine"]]
        out = [f"Perf test  {settings['mode']}, level {settings['level']}, "
               f"{settings['width']}x{settings['height']}, "
               f"limit {settings['fps']} fps, "
               f"keep awake {'on' if settings['awake'] else 'off'}"
               if settings["mode"] else "Perf test"]
        if self.error:
            out.append(f"Stopped early: {self.error}")
        out += ["", "Milliseconds. Delay runs from drawn on Linux to drawn "
                "in the browser.", "",
                "step     fps  delay  p95  max | capt wait find pack  net "
                "draw |   KB ping spikes"]
        ends = [t - self.begin for t, _ in self.marks]
        for name in [s[0] for s in STEPS] + ["all"]:
            some = [f for f in real if name in (f["step"], "all")]
            length = sum(b - a for a, b, (_, n) in
                         zip(ends, ends[1:], self.marks) if name in (n, "all"))
            trip = [ms for n, ms in pings if name in (n, "all")]
            if not some or not length:
                out.append(f"{name:7}  no changes" + " " * 40 +
                           f"ping {middle(trip):.0f}")
                continue
            total = [f["total"] for f in some]
            mean = [sum(f[k] for f in some) / len(some)
                    for k in (*STAGES, "bytes")]
            out.append(
                f"{name:7} {len(some) / length:4.0f} "
                f"{sum(total) / len(total):6.0f} {middle(total, .95):4.0f} "
                f"{max(total):4.0f} | " +
                " ".join(f"{v:4.0f}" for v in mean[:-1]) +
                f" | {mean[-1] / 1000:4.0f} {middle(trip):4.0f} "
                f"{sum(s['step'] == name or name == 'all' for s in spikes):6}")
        out += ["", f"{len(spikes)} spikes of {SPIKE} ms or more"]
        for cause in sorted({s["cause"] for s in spikes}, key=lambda c: -sum(
                s["cause"] == c for s in spikes)):
            hits = sum(s["cause"] == cause for s in spikes)
            out.append(f"  {STAGE_NAMES[cause]}: {hits}")
        if spikes:
            out += ["", "Worst"]
        for s in sorted(spikes, key=lambda s: -s["total"])[:10]:
            out.append(
                f"  {s['t']:5.1f} s  {s['step']:7} {s['total']:4.0f} ms  "
                f"{STAGE_NAMES[s['cause']]} {s['ms']:.0f} ms "
                f"(usually {s['usual']:.0f}), {s['bytes'] / 1000:.0f} KB" +
                (", behind sharpening" if s["after_refine"] else ""))
        return "\n".join(out)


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


# ----------------------------------------------------------------------- web

PAGE = r"""<!doctype html><meta charset=utf-8><title>Linux screen</title>
<style>
html,body{margin:0;height:100%;background:#000;overflow:hidden;cursor:none;
font:14px/1.4 system-ui,sans-serif;color:#f2f2f2}
canvas{display:block;position:absolute}
.box{position:fixed;background:#17181bf2;border:1px solid #3a3c42;
border-radius:10px;box-sizing:border-box}
[hidden]{display:none!important}
#m{left:50%;bottom:32px;transform:translateX(-50%);padding:10px 16px}
#m:empty{display:none}
#stats{right:12px;top:12px;padding:10px 14px;width:232px;font-size:12px;
pointer-events:none}
#stats div{display:flex;justify-content:space-between;gap:12px}
#stats span:last-child{font-variant-numeric:tabular-nums}
#stats span:first-child{color:#a9acb4}
#menu{left:50%;top:50%;transform:translate(-50%,-50%);width:360px;
max-width:calc(100vw - 24px);max-height:calc(100vh - 24px);overflow:auto;
padding:20px;cursor:default}
#menu h1{font-size:16px;margin:0 0 14px}
#menu label{display:flex;align-items:center;justify-content:space-between;
gap:16px;min-height:40px}
#menu select,#menu input[type=number],#menu button{font:inherit;color:inherit;
background:#26282d;border:1px solid #4a4d55;border-radius:6px;height:32px;
padding:0 10px;box-sizing:border-box}
#menu select{width:190px;flex:none}
#menu input[type=number]{width:84px}
#menu input[type=checkbox]{width:18px;height:18px;accent-color:#6ea8fe}
#menu :focus-visible{outline:2px solid #6ea8fe;outline-offset:1px}
#custom{display:flex;gap:8px;align-items:center;justify-content:flex-end;
padding:4px 0 8px}
.hint{margin:-4px 0 6px;color:#a9acb4;font-size:12px}
#note{color:#a9acb4;font-size:12px;margin:6px 0 16px}
#perf{left:50%;top:50%;transform:translate(-50%,-50%);padding:16px 20px;
max-width:calc(100vw - 24px);max-height:calc(100vh - 24px);overflow:auto;
cursor:default}
#perf.small{top:auto;bottom:84px;transform:translateX(-50%);padding:10px 16px}
#perf pre{font:12px/1.5 ui-monospace,Menlo,monospace;margin:0 0 12px}
#perf.small pre{margin:0}
#perf button{font:inherit;color:inherit;background:#26282d;cursor:pointer;
border:1px solid #4a4d55;border-radius:6px;height:32px;padding:0 14px}
#row{display:flex;gap:8px}
#row button{flex:1;cursor:pointer}
#row button:hover{background:#33363d}
</style>
<canvas id=c></canvas>
<div id=stats class=box hidden></div>
<div id=menu class=box role=dialog aria-label="Screen settings" hidden>
<h1>Screen settings</h1>
<label>Resolution <select id=res>
<option value=match>Match this screen
<option value=0.75>75% of this screen
<option value=0.5>50% of this screen
<option>3840x2160<option>2560x1600<option>2560x1440<option>1920x1200
<option>1920x1080<option value=custom>Custom</select></label>
<div id=custom hidden><input id=cw type=number min=320 max=8192
aria-label=Width> × <input id=ch type=number min=320 max=8192
aria-label=Height> <button id=apply>Apply</button></div>
<label>Desktop scale <select id=scale></select></label>
<label>Picture (1-4) <select id=mode>
<option value=exact>1 Exact<option value=balanced>2 Balanced
<option value=fast>3 Fast<option value=fastest>4 Fastest</select></label>
<p class=hint id=modehint></p>
<label>Compression <select id=level>
<option value=1>Light<option value=3>Medium<option value=6>Strong
<option value=9>Maximum</select></label>
<label>Keep Wi-Fi awake (W) <input id=awake type=checkbox></label>
<label>Frame rate limit <select id=fps></select></label>
<label>Show statistics (S) <input id=showstats type=checkbox></label>
<p id=note></p>
<div id=row><button id=test>Perf test</button>
<button id=full>Full screen</button><button id=reset>Reset</button>
<button id=close>Close (M)</button></div></div>
<div id=perf class=box hidden><pre id=perftext></pre>
<button id=perfclose>Close</button></div>
<div id=m class=box>Click for full screen. M for settings, S for statistics</div>
<script>
const $ = id => document.getElementById(id);
const c = $('c'), m = $('m');
const gl = c.getContext('webgl2', {alpha:false, antialias:false});
if (!gl) m.textContent = 'This browser has no WebGL 2';
const sh = (t, s) => { const x = gl.createShader(t); gl.shaderSource(x, s);
  gl.compileShader(x); gl.attachShader(p, x); };
const p = gl.createProgram();
sh(gl.VERTEX_SHADER, `#version 300 es
void main(){ vec2 v = vec2(gl_VertexID & 1, gl_VertexID >> 1) * 4. - 1.;
  gl_Position = vec4(v, 0, 1); }`);
// texelFetch copies each pixel exactly, with no filtering
sh(gl.FRAGMENT_SHADER, `#version 300 es
precision highp float; precision highp sampler2D;
uniform sampler2D t; uniform int h; uniform bool bgr, flip; out vec4 o;
void main(){ ivec2 q = ivec2(gl_FragCoord.xy); if (!flip) q.y = h - 1 - q.y;
  vec4 v = texelFetch(t, q, 0); o = vec4(bgr ? v.bgr : v.rgb, 1); }`);
gl.linkProgram(p); gl.useProgram(p);
const u = n => gl.getUniformLocation(p, n);
const uh = u('h'), ub = u('bgr'), uf = u('flip');
let log = [], last = null, rtts = [];
let W = 0, H = 0, S = 0, seq = -1, tex = null;

// ---- settings, kept in this browser until --scale or --fps changes
const START = {res:'match', cw:1920, ch:1200, scale:__SCALE__, fps:__FPS__,
               stats:false, mode:'__MODE__', level:__LEVEL__, awake:true};
const KEY = 'mon2 __SCALE__ __FPS__ __MODE__ __LEVEL__';
const JPEG = __JPEG__;
let set = {...START};
try { set = {...set, ...JSON.parse(localStorage.getItem(KEY))}; } catch {}
const save = () => {
  try { localStorage.setItem(KEY, JSON.stringify(set)); } catch {} };

function shape(w, h, stride) {
  if (w === W && h === H && stride === S) return;
  W = w; H = h; S = stride; c.width = w; c.height = h;
  gl.deleteTexture(tex); tex = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D, tex);
  gl.texStorage2D(gl.TEXTURE_2D, 1, gl.RGBA8, stride, h);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
  gl.viewport(0, 0, w, h);
  place();
}
let zoom = 1;
function place() {
  if (!W) return;
  const r = devicePixelRatio;
  const vw = Math.round(innerWidth * r), vh = Math.round(innerHeight * r);
  // match: one screen pixel for one Linux pixel. Other sizes fill the window.
  zoom = Math.min(vw / W, vh / H);
  if (set.res === 'match' && zoom >= 1 && zoom < 1.05) zoom = 1;
  const w = Math.round(W * zoom), h = Math.round(H * zoom);
  c.style.width = w / r + 'px'; c.style.height = h / r + 'px';
  c.style.left = Math.floor((vw - w) / 2) / r + 'px';
  c.style.top = Math.floor((vh - h) / 2) / r + 'px';
  c.style.imageRendering = Number.isInteger(zoom) ? 'pixelated' : 'auto';
  note();
}
const inflate = async b => new Uint8Array(await new Response(
  new Blob([b]).stream().pipeThrough(new DecompressionStream('deflate'))
).arrayBuffer());

const unjpeg = b => createImageBitmap(new Blob([b], {type:'image/jpeg'}),
                                      {colorSpaceConversion:'none'});

let query = '', timer;
function measure() {
  const clamp = v => Math.min(8192, Math.max(320, Math.round(v)));
  let w = innerWidth * devicePixelRatio, h = innerHeight * devicePixelRatio;
  if (set.res === 'custom') { w = set.cw; h = set.ch; }
  else if (set.res.includes('x')) [w, h] = set.res.split('x').map(Number);
  else if (set.res !== 'match') { w *= +set.res; h *= +set.res; }
  query = `w=${clamp(w)}&h=${clamp(h)}&scale=${set.scale}&fps=${set.fps}` +
    `&mode=${set.mode}&level=${set.level}`;
  place();
}
addEventListener('resize', () => {
  place(); clearTimeout(timer); timer = setTimeout(measure, 300); });

// ---- menu
function options(el, values, text) {
  if (!values.includes(set[el.id])) values.push(set[el.id]);
  el.replaceChildren(...values.sort((a, b) => a - b)
    .map(v => new Option(text(v), v)));
}
const HINTS = {
  exact: 'Shows every pixel exactly, but pictures and video are slower.',
  balanced: 'Keeps text sharp and compresses pictures, ' +
    'then sharpens them when nothing is moving.',
  fast: 'Compresses more while things move, then sharpens when they stop.',
  fastest: 'Looks rough during movement, then sharpens when it stops.'};
function show() {
  if (!JPEG) set.mode = 'exact';
  $('mode').value = set.mode; $('mode').disabled = !JPEG;
  $('modehint').textContent = JPEG ? HINTS[set.mode]
    : 'Other modes need libjpeg-turbo on the Linux computer.';
  if (![...$('level').options].some(o => +o.value === set.level))
    $('level').add(new Option('Level ' + set.level, set.level));
  $('level').value = set.level; $('awake').checked = set.awake;
  options($('scale'), [1, 1.25, 1.5, 1.75, 2, 2.5, 3], v => v * 100 + '%');
  options($('fps'), [10, 15, 30, 60], v => v + ' fps');
  $('res').value = set.res; $('scale').value = set.scale;
  $('fps').value = set.fps; $('cw').value = set.cw; $('ch').value = set.ch;
  $('custom').hidden = set.res !== 'custom';
  $('showstats').checked = set.stats; $('stats').hidden = !set.stats;
  measure();
}
function note() {
  $('note').textContent = !W ? '' : `Now ${W} × ${H}. ` + (zoom === 1 ?
    'Pixel for pixel, the sharpest setting.' :
    `Resized to ${Math.round(zoom * 100)}% to fill the window` +
    (Number.isInteger(zoom) ? '.' : ', so text is softer.'));
}
function change(k, v) { set[k] = v; log = []; save(); show(); }
function menu(open) {
  $('menu').hidden = !open;
  document.body.style.cursor = open ? 'default' : '';
  if (open) $('res').focus(); else document.activeElement.blur();
}
$('res').onchange = e => change('res', e.target.value);
$('scale').onchange = e => change('scale', +e.target.value);
$('fps').onchange = e => change('fps', +e.target.value);
$('mode').onchange = e => change('mode', e.target.value);
$('level').onchange = e => change('level', +e.target.value);
$('awake').onchange = e => change('awake', e.target.checked);
$('showstats').onchange = e => change('stats', e.target.checked);
$('apply').onclick = () => {
  const v = id => Math.min(8192, Math.max(320, Math.round(+$(id).value) || 0));
  set.cw = v('cw'); change('ch', v('ch')); };
$('reset').onclick = () => { set = {...START}; save(); show(); };
$('close').onclick = () => menu(false);
const full = () => document.fullscreenElement ? document.exitFullscreen()
  : document.documentElement.requestFullscreen();
$('full').onclick = full;
document.addEventListener('fullscreenchange', () => $('full').textContent =
  document.fullscreenElement ? 'Exit full screen' : 'Full screen');
addEventListener('click', e => {
  if ($('perf').contains(e.target)) return;
  if ($('menu').contains(e.target)) return;
  if (!$('menu').hidden) menu(false);
  else if (!document.fullscreenElement) full();
});
addEventListener('keydown', e => {
  if (e.metaKey || e.ctrlKey || e.altKey || e.repeat) return;
  const k = e.key.toLowerCase();
  if (k === 'm') menu($('menu').hidden);
  else if (k === 's') change('stats', !set.stats);
  else if (k === 'w') change('awake', !set.awake);
  else if ('1234'.includes(k) && e.target.type !== 'number')
    { if (JPEG) change('mode', Object.keys(HINTS)[k - 1]); }
  else if (k === 'escape') menu(false);
  else if (k === 'enter' && (e.target === $('cw') || e.target === $('ch')))
    $('apply').click();
  else return;
  e.preventDefault();
});

// ---- statistics over the last few seconds
const SPAN = 3000;
function stats() {
  if (!set.stats) return;
  const now = performance.now();
  log = log.filter(f => now - f.at < SPAN);
  rtts = rtts.filter(f => now - f.at < SPAN);
  const moving = log.filter(f => !f.refine);
  if (moving.length) {
    last = {worst: Math.max(...moving.map(f => f.delay))};
    for (const k of ['delay', 'cap', 'wait', 'pack', 'net', 'draw', 'size',
                     'part'])
      last[k] = moving.reduce((a, f) => a + f[k], 0) / moving.length;
  }
  const trip = rtts.map(f => f.ms);
  const ms = v => last ? v.toFixed(1) + ' ms' : '–';
  const l = last || {};
  const rows = [
    ['Frame rate', moving.length ? (moving.length * 1000 / SPAN).toFixed(0)
      + ' fps' : 'idle, no changes'],
    ['Total delay', ms(l.delay)],
    ['  Worst', ms(l.worst)],
    ['  Capture', ms(l.cap)],
    ['  Waiting to send', ms(l.wait)],
    ['  Compress', ms(l.pack)],
    ['  Network', ms(l.net)],
    ['  Unpack and draw', ms(l.draw)],
    ['Wi-Fi round trip', trip.length ? (trip.reduce((a, b) => a + b, 0) /
      trip.length).toFixed(0) + ' ms, worst ' + Math.max(...trip).toFixed(0)
      : '–'],
    ['Bandwidth', (log.reduce((a, f) => a + f.size, 0) * 8e-3 / SPAN).toFixed(1)
      + ' Mbit/s'],
    ['Frame size', last ? (l.size / 1024).toFixed(0) + ' KB' : '–'],
    ['Screen changed', last ? (l.part * 100).toFixed(0) + '%' : '–'],
    ['Resolution', `${W} × ${H}`],
    ['Desktop scale', Math.round(set.scale * 100) + '%'],
    ['Picture', set.mode + (zoom === 1 ? ', 1:1'
      : `, shown at ${Math.round(zoom * 100)}%`)],
    ['Exact right now', Math.floor(100 - jpegPart * 100) + '%'],
    ['Wi-Fi kept awake', set.awake ? 'yes' : 'no']];
  $('stats').replaceChildren(...rows.map(([a, b]) => {
    const d = document.createElement('div');
    for (const t of [a, b]) {
      const s = document.createElement('span'); s.textContent = t; d.append(s);
    }
    if (a[0] === ' ') d.style.paddingLeft = '10px';
    return d;
  }));
}
let shown = false, jpegPart = 0;
setInterval(stats, 500);
show();
setTimeout(() => { shown = true; m.textContent = ''; }, 6000);

async function loop() {
  for (;;) {
    try {
      const t0 = performance.now();
      const r = await fetch(`frame?seq=${seq}&${query}`, {cache:'no-store'});
      if (!r.ok) throw 0;
      const b = await r.arrayBuffer(), t1 = performance.now();
      follow();
      if (shown) m.textContent = '';
      if (!b.byteLength) continue;
      const d = new DataView(b), g = i => d.getUint32(i, true), jobs = [];
      const f = i => d.getFloat32(i, true);
      for (let i = 44; i < b.byteLength;) {
        const box = [g(i), g(i + 4), g(i + 8), g(i + 12)], len = g(i + 20);
        const z = new Uint8Array(b, i + 24, len);
        jobs.push((g(i + 16) ? unjpeg(z) : inflate(z)).then(a => [box, a]));
        i += 24 + len;
      }
      const parts = await Promise.all(jobs);
      shape(g(4), g(8), g(12));
      let area = 0;
      for (const [box, a] of parts) {
        area += box[2] * box[3];
        gl.texSubImage2D(gl.TEXTURE_2D, 0, ...box,
                         gl.RGBA, gl.UNSIGNED_BYTE, a);
        if (a.close) a.close();
      }
      gl.uniform1i(uh, H); gl.uniform1i(ub, g(16) & 1);
      gl.uniform1i(uf, g(16) >> 1 & 1);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      seq = g(0);
      const at = performance.now(), wait = f(20), pack = f(24);
      const cap = f(32); jpegPart = f(36);
      const net = Math.max(0, t1 - t0 - f(28)), draw = at - t1;
      if (rec) rec.frames.push({id: g(40), net, draw});
      log.push({at, cap, wait, pack, net, draw, refine: g(16) & 4,
                delay: cap + wait + pack + net + draw,
                size: b.byteLength, part: area / (W * H)});
      if (log.length > 400) log.shift();
    } catch (e) {
      seq = -1; m.textContent = 'Reconnecting…';
      await new Promise(r => setTimeout(r, 1000));
    }
  }
}
async function alive() {  // never finishes; it ends when this page closes
  for (;;) {
    try { await (await fetch('alive', {cache:'no-store'})).text(); } catch {}
    await new Promise(r => setTimeout(r, 1000));
  }
}
async function ping() {
  // Wi-Fi radios doze between packets and then answer late. A steady trickle
  // of tiny requests keeps both ends awake, and measures the round trip.
  for (;;) {
    const t = performance.now();
    try {
      await (await fetch('ping', {cache:'no-store'})).text();
      const at = performance.now(); rtts.push({at, ms: at - t});
      if (rec) rec.pings.push({step: rec.step, ms: at - t});
      if (rtts.length > 400) rtts.shift();
    } catch {}
    await new Promise(r => setTimeout(r, set.awake && !document.hidden
      ? 20 : 1000));
  }
}
// ---- perf test: Linux drives its terminals, this page adds its timings
let rec = null;
const post = async (path, body = {}) => (await fetch('perf/' + path, {
  method:'POST', headers:{'Content-Type':'application/json'},
  body:JSON.stringify(body)})).json();
function perfBox(text, small) {
  $('perftext').textContent = text; $('perf').hidden = false;
  $('perf').classList.toggle('small', small);
  $('perfclose').hidden = small;
  document.body.style.cursor = small ? '' : 'default';
}
async function follow() {
  // Called by a timer and by every frame reply, so that neither a stopped
  // timer nor a lost request can leave the test hanging.
  const now = performance.now(), mine = rec;
  if (!mine || !mine.done || now - (mine.asked || 0) < 250) return;
  mine.asked = now;
  try {
    const state = await post('state');
    if (rec !== mine) return;
    if (!state.running) return mine.done();
    mine.step = state.step;
    perfBox(`Perf test: ${state.step}, ${Math.max(0,
      Math.ceil((mine.end - performance.now()) / 1000))} s left`, true);
  } catch {}
}
setInterval(follow, 300);
async function perfTest() {
  if (rec) return;
  menu(false);
  rec = {frames:[], pings:[], step:'idle', settings:{...set, width:W,
         height:H, browser:navigator.userAgent}};
  try {
    const go = await post('start');
    if (go.error) throw go.error;
    rec.end = performance.now() + go.seconds * 1000;
    await new Promise(done => { rec.done = done; follow(); });
    const done = await post('finish', rec);
    perfBox(done.text || done.error, false);
  } catch (e) { perfBox('Perf test failed: ' + e, false); }
  rec = null;
}
$('test').onclick = perfTest;
$('perfclose').onclick = () => { $('perf').hidden = true;
  document.body.style.cursor = ''; };
alive(); ping();
c.addEventListener('webglcontextlost', () => location.reload());
if (gl) loop();
</script>"""


def make_handler(base, only_host, screen, viewer, page, perf=None):
    """Serve the page at base + "/". With only_host, refuse other names."""
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def reply(self, code, kind, body):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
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
                return self.reply(200, "text/html; charset=utf-8", page)
            if url.path == f"{base}/ping":
                return self.reply(200, "text/plain", b"")
            if url.path == f"{base}/alive":
                return self.hold()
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
                screen.configure(w, h, scale, fps)
            except RuntimeError as e:
                print(e, flush=True)
                return self.reply(503, "text/plain", b"No screen")
            body = viewer.next(seq, mode, level)
            trace = viewer.trace
            if trace and body:
                trace[-1].update(tcp_state(self.connection))
            self.reply(200, "application/octet-stream", body)

        def do_POST(self):
            """Start the perf test, follow it, and take in its results."""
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
            if path == f"{base}/perf/start":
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


def lan_ip():
    """The address this computer uses on its main network. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
        except OSError:
            raise SystemExit("No network found. Give the address: --lan IP")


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
                raise SystemExit(f"openssl failed: {out}")
    except FileNotFoundError:
        raise SystemExit("--https needs the openssl command")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    with open(cert) as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    return ctx, hashlib.sha256(der).hexdigest()


# -------------------------------------------------------------- root helpers

class RootHelper:
    """A shell script run by sudo until its stdin closes.

    That happens however this program ends, so the script can always undo
    what it did. It says "ready" once it is set up.
    """

    def __init__(self, what, script, args, first=""):
        self.what = what
        if subprocess.run(["sudo", "-v"]).returncode:
            raise SystemExit("sudo was refused")
        # its own process group, so Ctrl+C reaches only us and it can clean up
        self.proc = subprocess.Popen(
            ["sudo", "-n", "bash", "-c", script, "mon-helper", *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            preexec_fn=os.setpgrp)
        try:
            self.proc.stdin.write(first)
            self.proc.stdin.flush()
        except BrokenPipeError:
            pass
        line = self.proc.stdout.readline().strip()
        if line != "ready":
            rest = self.proc.stdout.read()
            self.stop()
            raise SystemExit(f"{what}: {line or 'failed'}\n{rest}".rstrip())

    def stop(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(15)
        except subprocess.TimeoutExpired:
            print(f"{self.what} is still shutting down", flush=True)


CPU_FOLDER = "/sys/devices/system/cpu"
CPU_ROOT = r"""
set -u
files=("$1"/cpu[0-9]*/cpufreq/energy_performance_preference)
old=()
restore() {
  trap '' INT TERM HUP
  for i in "${!old[@]}"; do
    # leave it alone if something else changed it meanwhile
    [ "$(cat "${files[i]}")" != performance ] ||
      echo "${old[i]}" > "${files[i]}"
  done
} 2>/dev/null
trap restore EXIT
trap 'exit 1' INT TERM HUP
for i in "${!files[@]}"; do
  now=$(cat "${files[i]}") || { echo "error could not read it"; exit 1; }
  old[i]=$now
  echo performance 2>/dev/null > "${files[i]}" ||
    { echo "error could not change it"; exit 1; }
done
echo ready
cat >/dev/null
"""


def cpu_performance():
    """Keep the CPU from slowing down between frames. None if not needed."""
    now = set()
    for path in glob.glob(CPU_FOLDER + "/cpu[0-9]*/cpufreq/"
                          "energy_performance_preference"):
        with open(path) as f:
            now.add(f.read().strip())
    if not now:
        print("CPU mode: this computer has no such setting", flush=True)
        return None
    if now == {"performance"}:
        print("CPU mode: already performance, left as it is", flush=True)
        return None
    print("Changing the CPU mode needs root", flush=True)
    helper = RootHelper("CPU mode", CPU_ROOT, [CPU_FOLDER])
    print(f"CPU mode: performance, back to {', '.join(sorted(now))} "
          "at the end", flush=True)
    return helper


# ------------------------------------------------------------------- hotspot

HOTSPOT_IP = "10.77.0.1"
HOTSPOT_IF = "monap"
HOTSPOT_NAME = "linux-screen"

# Runs as root. It lives until its stdin closes, which happens however this
# program ends, and then undoes everything. Nothing here survives a reboot.
HOTSPOT_ROOT = r"""
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
parent=$1 ifc=$2 mac=$3 ip=$4 port=$5
nm=/run/NetworkManager/conf.d/90-mon.conf
dir= wpa= dhcp= saving=

unhook() {  # remove our firewall chains
  for t in iptables ip6tables; do
    for c in INPUT FORWARD; do
      while $t -w -D $c -i $ifc -j MON_$c; do :; done
    done
    while $t -w -D FORWARD -o $ifc -j DROP; do :; done
    for c in INPUT FORWARD; do $t -w -F MON_$c; $t -w -X MON_$c; done
  done
} 2>/dev/null

reload() { nmcli general reload conf >/dev/null 2>&1 || true; }

cleanup() {
  trap '' INT TERM HUP
  set +e
  [ -z "$dhcp" ] || kill $dhcp
  [ -z "$wpa" ] || kill $wpa
  wait
  iw dev $ifc del
  [ -z "$saving" ] || iw dev $parent set power_save on
  unhook
  rm -f $nm
  reload
  [ -z "$dir" ] || rm -rf "$dir"
} 2>/dev/null

fail() {
  echo "error $1"
  [ ! -s "$dir/log" ] || tail -n 8 "$dir/log"
  exit 1
}

read -r config64
umask 077
trap cleanup EXIT
trap 'exit 1' INT TERM HUP
dir=$(mktemp -d /run/mon.XXXXXX)
iw dev $ifc del 2>/dev/null || true  # left over from a run that was killed
unhook || true

# keep NetworkManager away from the new interface
if [ -d /run/NetworkManager ]; then
  mkdir -p -m 755 /run/NetworkManager/conf.d
  printf '[device-mon]\nmatch-device=interface-name:%s\nmanaged=0\n' \
    $ifc > $nm
  chmod 644 $nm
  reload
fi

# The other computer reaches the page and an address, nothing else: no other
# service here, and nothing beyond this computer.
fw() { $t -w "$@" 2>>"$dir/log" || fail "could not set up the firewall"; }
for t in iptables ip6tables; do
  fw -N MON_INPUT
  fw -N MON_FORWARD
  if [ $t = iptables ]; then
    fw -A MON_INPUT -p tcp -d $ip --dport $port -j ACCEPT
    fw -A MON_INPUT -p udp --dport 67 -j ACCEPT
  fi
  fw -A MON_INPUT -j DROP
  fw -A MON_FORWARD -j DROP
  fw -I INPUT -i $ifc -j MON_INPUT
  fw -I FORWARD -i $ifc -j MON_FORWARD
  fw -I FORWARD -o $ifc -j DROP
done

# an access point from the start: the card allows only one client interface
iw dev $parent interface add $ifc type __ap addr $mac 2>>"$dir/log" ||
  fail "could not add a second Wi-Fi interface"
echo 1 > /proc/sys/net/ipv6/conf/$ifc/disable_ipv6 2>/dev/null || true

printf %s "$config64" | base64 -d > "$dir/wpa.conf"
wpa_supplicant -i $ifc -D nl80211 -c "$dir/wpa.conf" >>"$dir/log" 2>&1 &
wpa=$!
n=0
until grep -q AP-ENABLED "$dir/log"; do
  n=$((n + 1))
  kill -0 $wpa 2>/dev/null && [ $n -lt 75 ] ||
    fail "the hotspot did not start"
  sleep 0.2
done
ip addr add $ip/24 dev $ifc
ip link set $ifc up

# Wi-Fi delays vary a lot, which makes TCP think packets are lost and slow to a
# crawl. BBR ignores that, and the rest helps where it is not available.
net="${ip%.*}.0/24 dev $ifc scope link src $ip initcwnd 40 rto_min 300ms"
modprobe tcp_bbr 2>/dev/null || true
ip route replace $net congctl bbr 2>/dev/null ||
  ip route replace $net 2>>"$dir/log" || true
case $(iw dev $parent get power_save 2>/dev/null) in
  *on) iw dev $parent set power_save off 2>/dev/null && saving=1 ;;
esac

# options 3 and 6 left empty: no router and no DNS for the other computer
dnsmasq --keep-in-foreground --conf-file=/dev/null --port=0 \
  --interface=$ifc --except-interface=lo --bind-interfaces \
  --dhcp-range=${ip%.*}.10,${ip%.*}.50,1h --dhcp-option=3 --dhcp-option=6 \
  --dhcp-authoritative --dhcp-leasefile="$dir/leases" --user=root \
  --pid-file= --log-facility=- >>"$dir/log" 2>&1 &
dhcp=$!
sleep 0.5
kill -0 $dhcp 2>/dev/null || fail "dnsmasq did not start"
echo ready
cat >/dev/null
"""


def wifi_state(text):
    """Read `iw dev`. Returns (phy, interface, mac, channel, MHz)."""
    best = phy = None
    for part in re.split(r"^(?=phy#)|^\s+(?=Interface |Unnamed)", text,
                         flags=re.M):
        m = re.match(r"phy#(\d+)", part)
        if m:
            phy = "phy" + m[1]
        name = re.match(r"Interface (\S+)", part)
        if not name or not re.search(r"^\s+type managed$", part, re.M):
            continue
        mac = re.search(r"^\s+addr (\S+)", part, re.M)[1]
        ch = re.search(r"^\s+channel (\d+) \((\d+)", part, re.M)
        found = (phy, name[1], mac, *(map(int, ch.groups()) if ch
                                      else (None, None)))
        if best is None or ch and best[3] is None:
            best = found
    return best


def channel_problem(text, mhz):
    """Why a hotspot may not use this frequency, from `iw phy X channels`."""
    m = re.search(rf"^\s*\* {mhz} MHz(.*(?:\n(?!\s*\*|Band).*)*)", text, re.M)
    if not m or "disabled" in m[1]:
        return "is not allowed here"
    if re.search("radar", m[1], re.I):
        return "is shared with radar, where this computer may not host"
    if re.search(r"no.?IR", m[1], re.I):
        return "does not allow hosting"
    return None


def hotspot_config(name, password, ch, mhz):
    wide = ""
    mid = 5210 if 36 <= ch <= 48 else 5775 if 149 <= ch <= 161 else 0
    if mhz > 5000 and mid:  # 80 MHz
        side = 1 if ch in (36, 44, 149, 157) else -1
        wide = (f"\n  ht40={side}\n  vht=1\n  max_oper_chwidth=1"
                f"\n  vht_center_freq1={mid}")
    return f"""ap_scan=2
network={{
  ssid="{name}"
  mode=2
  frequency={mhz}
  key_mgmt=WPA-PSK
  proto=RSN
  pairwise=CCMP
  group=CCMP
  psk="{password}"{wide}
}}
"""


def saved_code(name, groups, size):
    """A random code, kept so that it needs typing on the other side once."""
    base = os.environ.get("XDG_DATA_HOME") or \
        os.path.expanduser("~/.local/share")
    path = os.path.join(base, "mon", name)
    try:
        with open(path) as f:
            saved = f.read().strip()
        if re.fullmatch(rf"[a-z0-9]{{{size}}}(-[a-z0-9]{{{size}}})"
                        rf"{{{groups - 1}}}", saved):
            return saved
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    letters = "abcdefghjkmnpqrstuvwxyz23456789"
    new = "-".join("".join(secrets.choice(letters) for _ in range(size))
                   for _ in range(groups))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(new + "\n")
    return new


class Hotspot:
    """A Wi-Fi of our own beside the normal connection, without internet."""

    def __init__(self, port):
        for tool in ("sudo", "bash", "iw", "wpa_supplicant", "dnsmasq",
                     "iptables", "ip6tables"):
            if not shutil.which(tool, path=os.environ.get("PATH", "") +
                                ":/usr/sbin:/sbin"):
                raise SystemExit(f"--hotspot needs the {tool} command")
        ok, out = run("iw", "dev")
        state = wifi_state(out) if ok else None
        if not state:
            raise SystemExit("No Wi-Fi interface found")
        phy, parent, mac, ch, mhz = state
        if ch is None:
            ch, mhz = 36, 5180  # not on any Wi-Fi, so free to choose
        else:
            self.check_channel(phy, parent, ch, mhz)
        # same address with the "made up locally" bit flipped
        mac = f"{int(mac[:2], 16) ^ 2:02x}{mac[2:]}"

        password = saved_code("hotspot-password", 4, 4)
        config = hotspot_config(HOTSPOT_NAME, password, ch, mhz)
        print("The hotspot needs root to set up Wi-Fi and the firewall",
              flush=True)
        self.helper = RootHelper(
            "Hotspot", HOTSPOT_ROOT,
            [parent, HOTSPOT_IF, mac, HOTSPOT_IP, str(port)],
            base64.b64encode(config.encode()).decode() + "\n")
        self.stop = self.helper.stop
        print(f"Wi-Fi  {HOTSPOT_NAME}   password  {password}   "
              f"(channel {ch})", flush=True)

    @staticmethod
    def check_channel(phy, parent, ch, mhz):
        """One radio, one channel: we must host where we are connected."""
        ok, name = run("nmcli", "-g", "GENERAL.CONNECTION", "device", "show",
                       parent) if shutil.which("nmcli") else (False, "")
        name = name if ok and name else "YOUR-WIFI"
        lock = (f"  nmcli connection modify {shlex.quote(name)} "
                "802-11-wireless.band bg\n"
                f"  nmcli connection up {shlex.quote(name)}\n"
                "Undo it later with band \"\" in place of band bg.")
        ok, out = run("iw", "phy", phy, "channels")
        why = channel_problem(out, mhz) if ok else None
        if why:
            raise SystemExit(
                f"The hotspot must share your Wi-Fi's channel, but channel "
                f"{ch} {why}.\nEither set the router to channel 36-48 or "
                f"149-161, or stay on 2.4 GHz (slower):\n{lock}")
        ok, band = run("nmcli", "-g", "802-11-wireless.band", "connection",
                       "show", name) if ok else (False, "")
        if ok and not band:
            print("Note: if this computer moves to another Wi-Fi channel, "
                  "the hotspot drops.\nTo hold it on 2.4 GHz:\n" + lock
                  if mhz < 3000 else
                  "Note: if this computer moves to another Wi-Fi channel, "
                  "the hotspot drops.", flush=True)


def main():
    if sys.argv[1:2] == ["--play"]:  # inside a perf test terminal
        return play(sys.argv[2])
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--lan", nargs="?", const="auto", metavar="IP",
                    help="listen on the local network; give this "
                         "computer's IP if the detected one is wrong")
    ap.add_argument("--hotspot", action="store_true",
                    help="make a separate Wi-Fi without internet for the "
                         "other computer, and listen only there")
    ap.add_argument("--https", action="store_true",
                    help="encrypt, with a self-signed certificate")
    ap.add_argument("--performance", action="store_true",
                    help="keep the CPU at full speed while running; needs "
                         "sudo and uses more power")
    ap.add_argument("--fps", type=int, default=60,
                    help="starting frame rate limit, up to 60 (default 60)")
    ap.add_argument("--scale", type=float, default=2,
                    help="starting desktop scale (default 2)")
    ap.add_argument("--level", type=int, default=6, choices=range(1, 10),
                    help="starting compression; lower it on fast cables "
                         "(default 6)")
    ap.add_argument("--picture", default="balanced", choices=MODES,
                    help="starting picture mode (default balanced)")
    a = ap.parse_args()

    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        comp = Hyprland(a.scale)
    elif os.environ.get("SWAYSOCK"):
        comp = Sway(a.scale)
    else:
        raise SystemExit("Run this from a terminal inside Hyprland or Sway.")

    if a.lan and a.hotspot:
        raise SystemExit("Use either --lan or --hotspot")
    host = "127.0.0.1"
    if a.hotspot:
        host = HOTSPOT_IP
    if a.lan:
        host = lan_ip() if a.lan == "auto" else a.lan
    if not 0.5 <= a.scale <= 4 or not 1 <= a.fps <= 60:
        raise SystemExit("--scale must be 0.5 to 4, and --fps 1 to 60")
    page = PAGE.replace("__SCALE__", f"{a.scale:g}").replace(
        "__FPS__", str(a.fps)).replace(
        "__MODE__", a.picture if JPEG.lib else "exact").replace(
        "__LEVEL__", str(a.level)).replace(
        "__JPEG__", "true" if JPEG.lib else "false").encode()
    # The hotspot's password already keeps others out. Elsewhere this code does.
    base = "" if a.hotspot else "/" + saved_code("link-code", 1, 6)
    only_host = f"{host}:{a.port}" if a.hotspot else None
    try:
        comp.names()
    except RuntimeError as e:
        raise SystemExit(e)
    hotspot = Hotspot(a.port) if a.hotspot else None
    cpu = cpu_performance() if a.performance else None
    screen = Screen(comp, a.fps)
    viewer = Viewer(screen)
    perf = PerfTest(comp, screen, viewer)
    server = ThreadingHTTPServer(
        (host, a.port),
        make_handler(base, only_host, screen, viewer, page, perf))
    server.daemon_threads = True
    if a.https:
        ctx, print_ = certificate(host)
        # the handshake runs in each connection's own thread
        server.socket = ctx.wrap_socket(server.socket, server_side=True,
                                        do_handshake_on_connect=False)
    stops = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    for sig in stops:
        signal.signal(sig, signal.default_int_handler)
    try:
        shown = host if a.lan or a.hotspot else "localhost"
        scheme = "https" if a.https else "http"
        print(f"Open  {scheme}://{shown}:{a.port}{base}", flush=True)
        if a.https:
            print(f"Certificate SHA-256  {print_}", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for sig in stops:  # let the clean-up finish
            signal.signal(sig, signal.SIG_IGN)
        try:
            perf.stop()
            screen.stop()
        except OSError:  # the terminal is gone, so printing fails
            pass
        for helper in (hotspot, cpu):
            if helper:
                helper.stop()


if __name__ == "__main__":
    main()
