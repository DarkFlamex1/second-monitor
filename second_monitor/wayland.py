"""A minimal Wayland client, and one that copies one screen's pixels."""
import array
import ctypes
import mmap
import os
import socket
import struct
import tempfile
import time
import weakref

from .video import Picture, Video, VideoError

HEAL = 0.25      # seconds without damage before a plain copy double-checks

MEMCMP = ctypes.CDLL(None).memcmp
MEMCMP.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]


class WaylandError(Exception):
    pass


class Pixels:
    """A captured picture, still in the memory the compositor wrote it to.

    Can be sliced and compared like bytes. Copying it would take longer than
    most other things we do with it.
    """

    def __init__(self, mem):
        self.mem = mem
        self.at = ctypes.addressof(ctypes.c_char.from_buffer(mem))

    def __len__(self):
        return len(self.mem)

    def __getitem__(self, part):
        return self.mem[part]

    def __eq__(self, other):
        return isinstance(other, Pixels) and len(self) == len(other) and \
            not MEMCMP(self.at, other.at, len(self))


def address(pixels):
    """Where Pixels or bytes are in memory."""
    return pixels.at if isinstance(pixels, Pixels) else \
        ctypes.cast(ctypes.c_char_p(pixels), ctypes.c_void_p).value


class Connection:
    """Just enough of the wire protocol to talk to the compositor."""

    def __init__(self, output_name):
        path = os.environ.get("WAYLAND_DISPLAY", "wayland-0")
        if not path.startswith("/"):
            path = os.path.join(os.environ["XDG_RUNTIME_DIR"], path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.buf = b""
        self.next_id = 2
        self.free = []
        self.handlers = {1: self.on_display}
        self.fds = []          # files the compositor passed us, not used yet
        self.globals = []      # (name, interface, version)
        self.output = None
        try:
            self.sock.connect(path)
            self.find(output_name)
            self.setup()
        except BaseException:
            self.close()
            raise

    def find(self, output_name):
        """List what the compositor offers, and find our screen."""
        def on_registry(op, d):
            name, = struct.unpack_from("=I", d)
            if op == 0:
                n, = struct.unpack_from("=I", d, 4)
                iface = d[8:8 + n - 1].decode()
                ver, = struct.unpack_from("=I", d, 8 + (n + 3 & ~3))
                self.globals.append((name, iface, ver))
            elif self.output and name == found[output_name][0]:
                raise WaylandError(f"screen {output_name} went away")

        self.registry = self.new(on_registry)
        self.send(1, 1, struct.pack("=I", self.registry))
        self.roundtrip()

        found = {}

        def watch(name):
            def on_output(op, d):
                if op == 4:  # its name, which is not the number above
                    n, = struct.unpack_from("=I", d)
                    found[d[4:4 + n - 1].decode()] = name, oid
            oid = self.bind(name, "wl_output", 4, on_output)

        for name, iface, ver in self.globals:
            if iface == "wl_output" and ver >= 4:
                watch(name)
        self.roundtrip()
        if output_name not in found:
            raise WaylandError(f"screen {output_name} is not there")
        self.output = found[output_name][1]

    def setup(self):
        """Bind what else is needed."""

    def get(self, iface, most, handler=None):
        """Bind something by its interface. Returns (id, version), or None."""
        for name, i, ver in self.globals:
            if i == iface:
                ver = min(ver, most)
                return self.bind(name, iface, ver, handler), ver
        return None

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

    def handle(self):
        """Handle the events that have arrived."""
        while len(self.buf) >= 8:
            obj, word = struct.unpack_from("=II", self.buf)
            size = word >> 16
            if len(self.buf) < size:
                break
            data, self.buf = self.buf[8:size], self.buf[size:]
            h = self.handlers.get(obj)
            if h:
                h(word & 0xFFFF, data)

    def receive(self, timeout):
        """Wait for more. False if time runs out."""
        self.sock.settimeout(timeout)
        try:
            got, fds, _, _ = socket.recv_fds(self.sock, 65536, 8)
        except (socket.timeout, BlockingIOError):
            return False
        finally:
            self.sock.settimeout(None)
        self.fds += fds
        if not got:
            raise WaylandError("the compositor closed the connection")
        self.buf += got
        return True

    def pump(self, done, timeout):
        """Handle events until done() is true. False if time runs out."""
        end = time.monotonic() + timeout
        while True:
            self.handle()
            if done():
                return True
            left = end - time.monotonic()
            if left <= 0 or not self.receive(left):
                return False

    def poll(self):
        """Handle events without waiting for any."""
        while self.receive(0):
            self.handle()

    def roundtrip(self):
        hit = []
        self.send(1, 0, struct.pack("=I", self.new(lambda op, d: hit.append(1))))
        if not self.pump(lambda: hit, 5):
            raise WaylandError("the compositor did not answer")

    def close(self):
        self.sock.close()
        for fd in self.fds:
            os.close(fd)
        self.fds = []


class Wayland(Connection):
    """Copies one output's pixels."""

    video = None               # what makes video of our pictures
    films = {}                 # the compositor's names for its buffers

    def close(self):
        super().close()
        self.video = None      # ends it, once nobody uses a picture of it

    def setup(self):
        self.spare = []        # (spec, buffer, its memory), free to use
        self.stamp = 0.0       # when the compositor drew the last copy
        shm = self.get("wl_shm", 1)
        manager = self.get("zwlr_screencopy_manager_v1", 3)
        if not shm or not manager:
            raise WaylandError("the compositor has no wlr-screencopy support")
        self.shm = shm[0]
        self.manager, version = manager
        self.has_done = version >= 3
        self.dmabuf = self.card = None

    def buffer(self, spec):
        """A buffer that no frame uses any more, or a new one."""
        while self.spare:  # frames put theirs back from other threads
            made = self.spare.pop()
            if made[0] == spec:
                return made
            self.send(made[1], 0)  # another size
        return self.make_buffer(spec)

    def make_buffer(self, spec):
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
        return spec, buf, mem

    def find_card(self):
        """Ask which graphics card the compositor draws with."""
        self.dmabuf, version = self.get("zwp_linux_dmabuf_v1", 4) or (None, 0)
        if version < 4:
            raise VideoError("the compositor does not share its pictures")

        def on_feedback(op, d):
            if op == 2:
                self.card, = struct.unpack_from("=Q", d, 4)

        feedback = self.new(on_feedback)
        self.send(self.dmabuf, 2, struct.pack("=I", feedback))
        self.roundtrip()
        self.send(feedback, 0)
        for fd in self.fds:  # a table of formats, which we do not need
            os.close(fd)
        self.fds = []
        if self.card is None:
            raise VideoError("the compositor did not name its graphics card")

    def film_buffer(self, spec):
        """The number of a free buffer on the graphics card."""
        if self.card is None:
            self.find_card()
        if not self.video or self.video.spec != spec:
            for buf in self.films.values():
                self.send(buf, 0)
            self.films, self.video = {}, None
            self.video = Video(self.card, *spec)
        if self.video.spare:
            return self.video.spare.pop()
        number, fd, stride, offset, mod = self.video.buffer()
        try:
            params, buf, (fourcc, w, h) = self.new(), self.new(), spec
            self.send(self.dmabuf, 1, struct.pack("=I", params))
            self.send(params, 1, struct.pack(
                "=IIIII", 0, offset, stride, mod >> 32, mod & 0xFFFFFFFF), fd)
            self.send(params, 3, struct.pack("=IiiII", buf, w, h, fourcc, 0))
            self.send(params, 0)
        finally:
            os.close(fd)
        self.films[number] = buf
        return number

    def capture(self, wait_for_damage, film=False):
        """Return (format, w, h, stride, flipped, pixels), or None.

        With film the last is a Picture, which stays on the graphics card.
        """
        st = {"spec": None, "done": False, "end": None, "flags": 0,
              "card": None}
        made = picture = None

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
            elif op == 5:
                st["card"] = struct.unpack("=III", d)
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
            if film:
                if not st["card"]:
                    raise VideoError("the compositor only copies to memory")
                number = self.film_buffer(st["card"])
                picture = Picture(self.video, number)
                buf = self.films[number]
            else:
                made = self.buffer(st["spec"])
                buf = made[1]
            self.send(frame, 2 if wait_for_damage else 0,
                      struct.pack("=I", buf))
            if not self.pump(lambda: st["end"],
                             HEAL if wait_for_damage else 5):
                if wait_for_damage:
                    return None
                raise WaylandError("a screen copy timed out")
            if st["end"] == "failed":
                raise WaylandError("the screen copy failed")
            if film:
                fourcc, w, h = st["card"]
                return fourcc, w, h, w * 4, bool(st["flags"] & 1), picture
            pixels = Pixels(made[2])
            # not copied: the buffer is ours again once nobody uses the frame
            weakref.finalize(pixels, self.spare.append, made).atexit = False
            made = None
            return (*st["spec"], bool(st["flags"] & 1), pixels)
        finally:
            self.handlers[frame] = None
            self.send(frame, 1)
            if made:
                self.spare.append(made)
