"""Checks the logic that needs no desktop, network or root.

    python3 -m unittest
"""
import mmap
import os
import random
import stat
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zlib
from http.server import ThreadingHTTPServer
from unittest import mock

from second_monitor import frames, util
from second_monitor.compositor import fit
from second_monitor.frames import Viewer
from second_monitor.hotspot import channel_problem, wifi_state
from second_monitor.perf import PerfTest, middle
from second_monitor.wayland import Pixels, Wayland
from second_monitor.web import make_handler

IW_DEV = """phy#0
\tUnnamed/non-netdev interface
\t\twdev 0x2
\t\taddr aa:bb:cc:00:00:02
\t\ttype P2P-device
\tInterface wlan0
\t\tifindex 3
\t\taddr aa:bb:cc:00:00:01
\t\ttype managed
\t\tchannel 36 (5180 MHz), width: 80 MHz, center1: 5210 MHz
"""
CHANNELS = """Band 1:
\t* 2412 MHz [1]
\t  Maximum TX power: 20.0 dBm
\t* 2467 MHz [12] (disabled)
Band 2:
\t* 5180 MHz [36]
\t  Maximum TX power: 20.0 dBm
\t* 5260 MHz [52]
\t  Maximum TX power: 20.0 dBm
\t  Radar detection
\t* 5745 MHz [149]
\t  No IR
"""


class Sizes(unittest.TestCase):
    def test_scale_divides_size(self):
        for w, h, scale in ((1920, 1200, 2), (1921, 1201, 1.5),
                            (2560, 1440, 1.25), (1707, 1067, 1.333)):
            fw, fh, fs = fit(w, h, scale)
            self.assertLessEqual((fw, fh), (w, h))
            self.assertAlmostEqual(fw / fs, round(fw / fs), places=6)
            self.assertAlmostEqual(fh / fs, round(fh / fs), places=6)

    def test_good_size_is_kept(self):
        self.assertEqual(fit(1920, 1200, 2), (1920, 1200, 2))


class Wifi(unittest.TestCase):
    def test_reads_connected_interface(self):
        self.assertEqual(wifi_state(IW_DEV), (
            "phy0", "wlan0", "aa:bb:cc:00:00:01", 36, 5180))

    def test_not_connected(self):
        text = IW_DEV[:IW_DEV.index("\t\tchannel")]
        self.assertEqual(wifi_state(text)[3:], (None, None))

    def test_no_wifi(self):
        self.assertIsNone(wifi_state(""))

    def test_channels(self):
        self.assertIsNone(channel_problem(CHANNELS, 2412))
        self.assertIsNone(channel_problem(CHANNELS, 5180))
        self.assertIn("not allowed here", channel_problem(CHANNELS, 2467))
        self.assertIn("radar", channel_problem(CHANNELS, 5260))
        self.assertIn("hosting", channel_problem(CHANNELS, 5745))
        self.assertIn("not allowed here", channel_problem(CHANNELS, 9999))


class Codes(unittest.TestCase):
    def test_kept_private_and_replaced_when_broken(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, XDG_DATA_HOME=d):
            code = util.saved_code("x", 4, 4)
            self.assertRegex(code, r"^[a-z0-9]{4}(-[a-z0-9]{4}){3}$")
            self.assertEqual(util.saved_code("x", 4, 4), code)
            path = os.path.join(d, "mon", "x")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            with open(path, "w") as f:
                f.write("broken!")
            self.assertRegex(util.saved_code("x", 4, 4), r"^[a-z0-9-]{19}$")


def picture(w, h, seed=1):
    return random.Random(seed).randbytes(w * h * 4)


class FakeScreen:
    """Hands out frames without a compositor."""

    def __init__(self):
        self.seq, self.frame = 0, None

    def show(self, w, h, px):
        self.seq += 1
        self.frame = (1, w, h, w * 4, False, px)

    def newer(self, seq, timeout):
        return self.seq, self.frame, 0.0, 0.0

    def seen(self):
        pass

    closing = seen

    def configure(self, *args):
        pass


class Browser:
    """Applies exact pieces the way the page does."""

    def __init__(self):
        self.seq, self.px, self.pieces = -1, b"", 0

    def take(self, body):
        seq, w, h = struct.unpack_from("<III", body)
        if len(self.px) != w * h * 4:
            self.px = bytearray(w * h * 4)
        at, self.pieces = 44, 0
        while at < len(body):
            x, y, pw, ph, jpeg, size = struct.unpack_from("<6I", body, at)
            assert not jpeg
            data = zlib.decompress(body[at + 24:at + 24 + size])
            for r in range(ph):
                to = ((y + r) * w + x) * 4
                self.px[to:to + pw * 4] = data[r * pw * 4:(r + 1) * pw * 4]
            at += 24 + size
            self.pieces += 1
        self.seq = seq


def pixels(data):
    mem = mmap.mmap(-1, len(data))
    mem[:] = data
    return Pixels(mem)


class Buffers(unittest.TestCase):
    """Captured pictures are used where they are, without a copy."""

    def setUp(self):
        self.wl = wl = Wayland.__new__(Wayland)
        self.sent, self.made, wl.spare = [], [], []
        wl.handlers, wl.has_done, wl.stamp = {}, True, 0.0
        wl.manager, wl.output, ids = 1, 2, iter(range(100, 999))
        self.answer = True

        def new(handler=None):
            at = next(ids)
            wl.handlers[at] = handler
            return at

        def send(obj, op, data=b"", fd=None):
            self.sent.append((obj, op))

        def pump(done, timeout):
            on = [h for h in wl.handlers.values() if h][-1]
            if not done():
                if not self.asked:
                    self.asked = True
                    on(0, struct.pack("=IIII", 1, *self.size, self.size[0] * 4))
                    on(6, b"")
                elif self.answer:
                    self.made_last[2][:] = bytes([self.shade]) * (
                        self.size[0] * self.size[1] * 4)
                    on(2, struct.pack("=III", 0, 1, 0))
            return done()

        def make(spec):
            self.made.append((spec, new(), mmap.mmap(-1, spec[2] * spec[3])))
            return self.made[-1]

        pick = wl.buffer

        def buffer(spec):
            self.made_last = pick(spec)
            return self.made_last

        wl.new, wl.send, wl.pump = new, send, pump
        wl.make_buffer, wl.buffer = make, buffer
        self.size = 8, 4

    def shoot(self, shade):
        self.asked, self.shade = False, shade
        return self.wl.capture(True)

    def test_a_frame_in_use_is_never_overwritten(self):
        kept = [self.shoot(i) for i in range(4)]
        for i, frame in enumerate(kept):
            self.assertEqual(frame[5][:], bytes([i]) * 128)
        self.assertEqual(len(self.made), 4)

    def test_buffers_are_used_again(self):
        old = None
        for i in range(20):
            new = self.shoot(i)
            self.assertNotEqual(old, new)
            old = new
        self.assertEqual(len(self.made), 2)

    def test_nothing_new_gives_the_buffer_back(self):
        self.answer = False
        for i in range(5):
            self.assertIsNone(self.shoot(i))
        self.assertEqual(len(self.made), 1)

    def test_other_size_drops_old_buffers(self):
        self.shoot(1)
        self.size = 16, 4
        frame = self.shoot(2)
        self.assertEqual(len(frame[5]), 256)
        self.assertIn((self.made[0][1], 0), self.sent)


class Changes(unittest.TestCase):
    def test_pixels_work_like_bytes(self):
        w, h = 300, 100
        old = picture(w, h)
        new = bytearray(old)
        new[(50 * w + 280) * 4] ^= 1
        a, b = pixels(old), pixels(new)
        self.assertEqual(a, pixels(old))
        self.assertNotEqual(a, b)
        want = Viewer.rects(w, h, w * 4, bytes(new), old)
        self.assertEqual(Viewer.rects(w, h, w * 4, b, a), want)
        self.assertEqual(len(want), 1)
        for mode in frames.MODES:
            self.assertEqual(
                Viewer.pack(b, w * 4, (0, 0, w, h), mode, 6),
                Viewer.pack(bytes(new), w * 4, (0, 0, w, h), mode, 6))

    def test_browser_ends_up_with_the_same_pixels(self):
        w, h, rnd = 1300, 331, random.Random(5)  # not multiples of a cell
        screen = FakeScreen()
        viewer, browser = Viewer(screen), Browser()
        self.addCleanup(viewer.workers.shutdown)
        px = bytearray(picture(w, h))
        for _ in range(12):
            screen.show(w, h, bytes(px))
            browser.take(viewer.next(browser.seq))
            self.assertEqual(bytes(browser.px), bytes(px))
            for _ in range(rnd.randrange(1, 6)):
                at = rnd.randrange(w * h) * 4
                px[at] ^= 255

    def test_one_pixel_sends_one_cell(self):
        w, h = 1024, 256
        old = bytes(w * h * 4)
        new = bytearray(old)
        new[(100 * w + 300) * 4] = 9
        self.assertEqual(Viewer.rects(w, h, w * 4, bytes(new), old),
                         [[2 * frames.CELL, 3 * frames.BAND,
                           frames.CELL, frames.BAND]])

    def test_no_change(self):
        px = picture(256, 64)
        self.assertEqual(
            Viewer.rects(256, 64, 1024, px, bytes(bytearray(px))), [])

    def test_pieces_cover_all_and_stay_small(self):
        w, h = 2500, 700
        seen = bytearray(w * h)
        for x, y, pw, ph in Viewer.rects(w, h, w * 4, b"", None):
            self.assertLessEqual(pw, frames.MAX_WIDE)
            self.assertLessEqual(ph, frames.MAX_CHUNK)
            for r in range(y, y + ph):
                for at in (r * w + x, r * w + x + pw - 1):
                    self.assertEqual(seen[at], 0)
                seen[r * w + x:r * w + x + pw] = b"\1" * pw
        self.assertEqual(sum(seen), w * h)

    @unittest.skipUnless(frames.GATHER.lib, "needs pixman")
    def test_gathering_is_the_same_with_and_without_pixman(self):
        w, h, rnd = 1100, 150, random.Random(3)
        stride = w * 4 + 64  # rows may have something after them
        px = random.Random(4).randbytes(stride * h)
        plain = frames.Gather()
        plain.lib = None
        for _ in range(200):
            x, y = rnd.randrange(w), rnd.randrange(h)
            rect = (x, y, rnd.randint(1, w - x), rnd.randint(1, h - y))
            for step in (1, 8):
                want = plain.rows(px, stride, rect, step)
                for data in (px, pixels(px)):
                    self.assertEqual(
                        frames.GATHER.rows(data, stride, rect, step), want)

    @unittest.skipUnless(frames.JPEG.lib, "needs libjpeg-turbo")
    def test_pictures_become_jpeg_and_flat_parts_do_not(self):
        w, h = 256, 128
        self.assertTrue(Viewer.pack(picture(w, h), w * 4, (0, 0, w, h),
                                    "fast", 6)[0])
        self.assertFalse(Viewer.pack(bytes(w * h * 4), w * 4, (0, 0, w, h),
                                     "fast", 6)[0])
        self.assertFalse(Viewer.pack(picture(w, h), w * 4, (0, 0, w, h),
                                     "exact", 6)[0])


class Perf(unittest.TestCase):
    def test_middle(self):
        self.assertEqual(middle([]), 0.0)
        self.assertEqual(middle([3, 1, 2]), 2)
        self.assertEqual(middle(range(100), .95), 95)

    def test_spike_names_the_slow_stage(self):
        def frame(i, net):
            f = dict(id=i, t=i, step="ls", refine=False, bytes=1, cap=1,
                     wait=1, find=1, pack=1, net=net, draw=1)
            return {**f, "total": 5 + net}
        found = PerfTest.spikes([*(frame(i, 2) for i in range(9)),
                                 frame(9, 300)])
        self.assertEqual([(s["id"], s["cause"]) for s in found], [(9, "net")])


class Web(unittest.TestCase):
    def serve(self, base, only_host=None):
        screen = FakeScreen()
        screen.show(320, 320, bytes(320 * 320 * 4))
        viewer = Viewer(screen)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(
            base, only_host, screen, viewer, lambda: b"the page"))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(viewer.workers.shutdown)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def get(self, url, **kw):
        try:
            with urllib.request.urlopen(url, timeout=5, **kw) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    def test_code_is_needed(self):
        at = self.serve("/secret")
        self.assertEqual(self.get(at + "/secret"), (200, b"the page"))
        self.assertEqual(self.get(at + "/")[0], 404)
        self.assertEqual(self.get(at + "/wrong/")[0], 404)

    def test_other_names_are_refused(self):
        at = self.serve("", "10.77.0.1:8000")
        self.assertEqual(self.get(at + "/")[0], 403)

    def test_frame(self):
        at = self.serve("/s") + "/s/frame?seq=-1&h=320&fps=60&level=6" \
            "&mode=exact&scale=2&w="
        self.assertEqual(self.get(at + "99999")[0], 400)
        code, body = self.get(at + "320")
        self.assertEqual(code, 200)
        browser = Browser()
        browser.take(body)
        self.assertEqual(bytes(browser.px), bytes(320 * 320 * 4))

    def test_perf_refuses_other_pages(self):
        at = self.serve("/s")
        self.assertEqual(self.get(at + "/s/perf/start", data=b"{}")[0], 403)


if __name__ == "__main__":
    unittest.main()
