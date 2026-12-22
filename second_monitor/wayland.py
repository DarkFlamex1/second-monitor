"""A minimal Wayland client that copies one screen's pixels."""
import array
import mmap
import os
import socket
import struct
import tempfile
import time

HEAL = 0.25      # seconds without damage before a plain copy double-checks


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
