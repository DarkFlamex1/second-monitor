"""Capturing the screen, finding changes and compressing them."""
import ctypes
import math
import os
import struct
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

from .compositor import fit
from .wayland import MEMCMP, Wayland, WaylandError, address


BAND = 32        # rows compared at a time
CELL = 128       # columns compared at a time
MAX_CHUNK = 128  # most rows compressed as one piece
MAX_WIDE = 1024  # and most columns
STILL = 0.3      # seconds without changes before lossy parts are made exact
REFINE = 150_000  # about how many bytes of that to send at once
CLOSED = 2       # seconds from closing the page to removing the screen
LOST = 30        # the same when the page just goes quiet (Wi-Fi, sleep)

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
        self.redo = False      # set the size again although it is the same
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
        while not self.stopped:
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
            if want != self.size or self.redo:
                self.redo = False
                self.size = want
                w, h, self.comp.scale = want
                self.comp.resize(w, h)
                print(f"Screen size {w}x{h}, scale {scale:g}", flush=True)

    def again(self):
        """Have the next request set the size once more."""
        self.redo = True

    def loop(self):
        wl = None
        while not self.stopped:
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
            if self.frame != got:
                with self.cond:
                    if not self.attached:
                        continue
                    self.frame = got
                    self.taken = time.monotonic()
                    self.age = min(max(self.taken - wl.stamp, 0), 1)
                    self.seq += 1
                    self.cond.notify_all()
            time.sleep(max(0, self.gap - (time.monotonic() - start)))
        if wl:
            wl.close()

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
        start = address(px)
        # Pixel format 2 is R,G,B,x. For B,G,R,x this swaps red and blue, and
        # the page swaps them back, as it does for exact pieces.
        bad = self.lib.tjCompress2(
            mine.handle, start + y * stride + x * 4, w, stride, h, 2,
            ctypes.byref(out), ctypes.byref(size), sub, quality, 1024)
        return None if bad else mine.buf[:size.value]


JPEG = Jpeg()


class Gather:
    """Puts the rows of one rectangle together, with pixman if there is one.

    Python would hold up the other threads while it does this row by row.
    """

    def __init__(self):
        try:
            lib = ctypes.CDLL("libpixman-1.so.0")
        except OSError:
            self.lib = None
            return
        ptr, num = ctypes.c_void_p, ctypes.c_int
        lib.pixman_image_create_bits.restype = ptr
        lib.pixman_image_create_bits.argtypes = [
            ctypes.c_uint, num, num, ptr, num]
        lib.pixman_image_unref.argtypes = [ptr]
        lib.pixman_image_composite32.restype = None
        lib.pixman_image_composite32.argtypes = [num, ptr, ptr, ptr] + \
            [num] * 8
        self.lib = lib
        self.local = threading.local()

    def rows(self, px, stride, rect, step=1):
        """Every step-th row. Good until this thread asks for the next."""
        x, y, w, h = rect
        if not self.lib:
            return b"".join([px[r:r + w * 4] for r in range(
                y * stride + x * 4, (y + h) * stride + x * 4, stride * step)])
        h = math.ceil(h / step)
        size = w * h * 4
        mine = self.local
        if len(getattr(mine, "buf", b"")) < size:
            mine.buf = bytearray(max(size, MAX_WIDE * MAX_CHUNK * 4))
            mine.at = ctypes.addressof(ctypes.c_char.from_buffer(mine.buf))
        lib, made = self.lib, []
        try:
            for at, wide in ((address(px) + y * stride + x * 4, stride * step),
                             (mine.at, w * 4)):
                # 32 bits a pixel; the same on both sides, so a plain copy
                made.append(lib.pixman_image_create_bits(
                    0x20028888, w, h, at, wide))
                if not made[-1]:
                    raise MemoryError("pixman")
            lib.pixman_image_composite32(  # 1 is: replace what was there
                1, made[0], None, made[1], 0, 0, 0, 0, 0, 0, w, h)
        finally:
            for image in filter(None, made):
                lib.pixman_image_unref(image)
        return memoryview(mine.buf)[:size]


GATHER = Gather()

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
            new_at, old_at = address(new), address(old)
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
        lossy = MODES[mode] if JPEG.lib else None
        if lossy:
            quality, worth, tiny = lossy
            # A sample of rows tells pictures apart cheaply: they barely
            # shrink, so trying the exact way first would waste time.
            some = GATHER.rows(px, stride, rect, 8)
            picture = len(zlib.compress(some, 1)) > len(some) * 0.45
            exact = None if picture else \
                zlib.compress(GATHER.rows(px, stride, rect), level)
            if picture or len(exact) > w * h * 4 * tiny:
                jpeg = JPEG.pack(px, stride, x, y, w, h, quality)
                if jpeg and (picture or len(jpeg) < len(exact) * worth):
                    return True, jpeg
            if exact:
                return False, exact
        return False, zlib.compress(GATHER.rows(px, stride, rect), level)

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
