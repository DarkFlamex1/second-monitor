"""Checks settings, the daemon and the command line with a pretend session."""
import contextlib
import dataclasses
import http.client
import io
import json
import os
import shlex
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from second_monitor import (cli, daemon, frames, root, settings,
                            thunderbolt)
from second_monitor.input import KEYS, MODIFIERS, Input, Inputs
from second_monitor.session import Session
from second_monitor.settings import Settings
from second_monitor.util import Problem
from second_monitor.web import Server, make_handler
from tests.test_logic import FakeScreen


class Home(unittest.TestCase):
    """Gives each test its own config and runtime folders."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = mock.patch.dict(os.environ, XDG_CONFIG_HOME=folder.name,
                              XDG_RUNTIME_DIR=folder.name,
                              XDG_DATA_HOME=folder.name)
        env.start()
        self.addCleanup(env.stop)


@unittest.skipIf(sys.version_info < (3, 11), "needs Python 3.11")
class Files(Home):
    def test_saved_and_loaded(self):
        self.assertEqual(settings.load(), Settings())
        new = Settings(via="lan", address="10.0.0.2", https=True, scale=1.25,
                       fps=30)
        settings.save(new)
        self.assertEqual(settings.load(), new)

    def test_partly_written_by_hand(self):
        settings.save(Settings())
        with open(settings.path(), "w") as f:
            f.write("scale = 1\n")
        self.assertEqual(settings.load(), Settings(scale=1.0))

    def test_mistakes_are_named(self):
        settings.save(Settings())
        for text in ("fps = 500", "colour = 1", "fps =", "https = 1"):
            with open(settings.path(), "w") as f:
                f.write(text)
            with self.assertRaisesRegex(Problem, "config.toml"):
                settings.load()


class Values(unittest.TestCase):
    def test_good(self):
        for name, text, value in (
                ("fps", "30", 30), ("scale", "1.5", 1.5), ("https", "on", True),
                ("performance", "off", False), ("address", "", ""),
                ("picture", "fast", "fast"),
                ("resolution", "75%", "75%"),
                ("resolution", "1280x800", "1280x800")):
            self.assertEqual(settings.check(name, text), value)

    def test_bad(self):
        for name, value in (
                ("fps", "0"), ("fps", "x"), ("fps", 2.5), ("fps", True),
                ("scale", "nan"), ("port", "80"), ("https", "maybe"),
                ("address", "1.2.3"), ("resolution", "10x10"),
                ("resolution", "9999x900"), ("hotspot_name", ""),
                ("hotspot_name", 'a"b'), ("hotspot_password", "short"),
                ("hotspot_password", "has space"), ("via", "smoke"), ("nothing", "1")):
            with self.subTest(name=name, value=value), \
                    self.assertRaises(Problem):
                settings.check(name, value)


class FakeSession:
    broken = ()                # settings.via that cannot start
    trouble = None

    def __init__(self, s, on_change=None, logs=None):
        if s.via in self.broken:
            raise Problem("cannot do that")
        self.settings = s
        self.stopped = 0
        self.cpu = s.performance

    def problem(self):
        return self.trouble

    def status(self):
        return {"url": "http://x", "input": "off", "screen": None, "wifi": None,
                "fingerprint": None, "problem": self.trouble}

    def apply(self, new):
        self.settings, self.cpu = new, new.performance

    def stop(self):
        self.stopped += 1


@unittest.skipIf(sys.version_info < (3, 11), "needs Python 3.11")
class Requests(Home):
    def setUp(self):
        super().setUp()
        self.make = type("S", (FakeSession,), {})
        self.d = daemon.Daemon(self.make)

    def do(self, what, **changes):
        return self.d.handle({"do": what, "changes": changes})

    def test_on_and_off(self):
        self.assertEqual(self.do("status")["state"], "off")
        self.assertEqual(self.do("on", via="thunderbolt")["state"], "on")
        session = self.d.session
        self.do("on")
        self.assertIs(self.d.session, session)  # already as wanted
        self.assertEqual(self.do("toggle")["state"], "off")
        self.assertEqual(session.stopped, 1)
        self.assertEqual(self.do("toggle")["settings"]["via"], "thunderbolt")

    def test_only_some_changes_restart(self):
        self.do("on")
        session = self.d.session
        self.do("set", picture="fast", performance="on")
        self.assertIs(self.d.session, session)
        self.assertTrue(session.cpu)
        self.do("set", hotspot_name="other", address="10.0.0.9")
        self.assertIs(self.d.session, session)  # matter to other connections
        self.do("set", port="9000")
        self.assertIsNot(self.d.session, session)
        self.assertEqual((session.stopped, settings.load().port), (1, 9000))

    def test_failure_goes_back_and_is_not_saved(self):
        self.make.broken = ("hotspot",)
        with self.assertRaises(Problem):
            self.do("on", via="hotspot")
        self.assertEqual(self.d.state, "off")
        self.do("on", via="lan")
        for what in ("on", "set"):
            with self.assertRaisesRegex(Problem, "back in use"):
                self.do(what, via="hotspot")
            self.assertEqual(self.do("status")["settings"]["via"], "lan")
            self.assertEqual(self.d.state, "on")
            self.assertEqual(settings.load().via, "lan")

    def test_on_replaces_a_broken_session(self):
        self.do("on")
        old = self.d.session
        old.trouble = "gone"
        self.do("on")
        self.assertIsNot(self.d.session, old)
        self.assertEqual(old.stopped, 1)

    def test_status_answers_while_starting(self):
        go, waiting = threading.Event(), threading.Event()

        def slow(*args):
            waiting.set()
            go.wait(5)
            return self.make(*args)
        self.d.make = slow
        t = threading.Thread(target=self.do, args=("on",))
        t.start()
        waiting.wait(5)
        self.assertEqual(self.do("status")["state"], "starting")
        go.set()
        t.join(5)
        self.assertEqual(self.do("status")["state"], "on")

    def test_an_ended_page_changes_nothing(self):
        self.do("on")
        old = self.d.session
        self.d.from_page(old, {"fps": 30})
        self.assertEqual(settings.load().fps, 30)
        self.do("off")
        with self.assertRaises(Problem):
            self.d.from_page(old, {"fps": 10})
        self.assertEqual(settings.load().fps, 30)

    def test_unknown(self):
        with self.assertRaises(Problem):
            self.do("explode")


@unittest.skipIf(sys.version_info < (3, 11), "needs Python 3.11")
class Socket(Home):
    def setUp(self):
        super().setUp()
        self.d = daemon.Daemon(FakeSession)

    def serve(self):
        server = daemon.make_server(daemon.socket_path(), self.d)
        threading.Thread(target=server.serve_forever, args=(0.05,),
                         daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(args)
        return out.getvalue()

    def test_not_running(self):
        with self.assertRaises(ConnectionError):
            daemon.ask({"do": "status"})
        self.assertEqual(self.cli("status"), "Off\n")

    def test_private(self):
        self.serve()
        mode = os.stat(daemon.socket_path()).st_mode
        self.assertEqual(stat.S_IMODE(mode) & 0o077, 0)

    def test_commands(self):
        self.serve()
        self.assertIn("http://x", self.cli("on", "--via", "lan"))
        self.assertIn("performance", self.cli("performance", "on"))
        s = json.loads(self.cli("set", "fps", "30", "--json"))
        self.assertEqual((s["settings"]["fps"], s["state"]), (30, "on"))
        self.assertEqual(self.cli("off"), "Off\n")
        self.assertIn("lan", self.cli("set", "via"))

    def test_errors(self):
        self.serve()
        with self.assertRaises(SystemExit) as e:
            self.cli("set", "fps", "999")
        self.assertIn("1 to 60", str(e.exception))
        for bad in ([], {"do": 5}, {"do": "set", "changes": {"x": 1}}):
            with self.assertRaises(Problem):
                daemon.ask(bad)
        self.assertEqual(daemon.ask({"do": "status"})["state"], "off")

    def test_quit_answers_first(self):
        self.serve()
        daemon.ask({"do": "on"})
        self.assertEqual(daemon.ask({"do": "quit"})["state"], "off")
        self.assertTrue(self.d.quit.wait(2))


class Stopping(unittest.TestCase):
    def test_open_pages_are_cut_off(self):
        """Or an open page would stay with a session that has ended."""
        screen = FakeScreen()
        viewer = frames.Viewer(screen)
        self.addCleanup(viewer.workers.shutdown)
        server = Server(("127.0.0.1", 0), make_handler(
            "/s", None, screen, viewer, lambda: b"page"))
        server.start()
        port = server.server_port
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(c.close)
        c.request("GET", "/s/ping")
        c.getresponse().read()
        server.stop()
        with self.assertRaises((ConnectionError, http.client.HTTPException)):
            c.request("GET", "/s/ping")
            c.getresponse()
        again = Server(("127.0.0.1", port), None)  # the port is free again
        again.server_close()

    def test_screen_threads_end(self):
        before = threading.active_count()
        comp = mock.Mock()
        screen = frames.Screen(comp, 60)
        screen.stop()
        end = time.monotonic() + 3
        while threading.active_count() > before and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(threading.active_count(), before)


class PageSettings(unittest.TestCase):
    """A real web server and session, without a compositor."""

    def setUp(self):
        self.s = s = Session.__new__(Session)
        s.settings, s.revision = Settings(), 7
        s.on_change = lambda session, changes: session.apply(
            settings.change(session.settings, changes))
        screen = FakeScreen()
        screen.show(320, 320, bytes(320 * 320 * 4))
        s.screen, s.perf = screen, mock.Mock(wanted=False)
        viewer = frames.Viewer(screen)
        self.addCleanup(viewer.workers.shutdown)
        self.made = []

        class Device:
            """Notes what it is told to do."""
            def __init__(self, name):
                self.did = []
                self.end = threading.Event()
                made.append(self)

            def do(self, action):
                if action == ["bad"]:
                    raise ValueError
                self.did.append(action)

            def poll(self):
                pass

            def release(self):
                self.did.append("release")

            def close(self):
                self.end.set()

        made = self.made
        screen.comp = mock.Mock(scroll_speed=lambda: 1.0)
        s.inputs = Inputs(screen, Device)
        self.server = Server(("127.0.0.1", 0), make_handler(
            "/s", None, screen, viewer, s.page, s.perf, s, s.inputs))
        self.server.start()
        self.addCleanup(self.server.stop)

    def ask(self, path, body=None, kind="application/json"):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port,
                                       timeout=5)
        self.addCleanup(c.close)
        c.request("POST" if body is not None else "GET", "/s/" + path, body,
                  {"Content-Type": kind} if body is not None else {})
        r = c.getresponse()
        return r.status, r.read(), r.headers

    def test_change_reaches_both_sides(self):
        frame = "frame?seq=-1&w=320&h=320&fps=60&level=6&mode=exact&scale=2"
        self.assertEqual(self.ask(frame)[2]["X-Settings"], "7")
        self.s.on_change(self.s, {"picture": "fast"})  # as from the tray
        self.assertEqual(self.ask(frame)[2]["X-Settings"], "8")
        self.assertEqual(json.loads(self.ask("settings")[1])["settings"]
                         ["picture"], "fast")
        code, body, _ = self.ask("settings", '{"scale": 1.5}')
        self.assertEqual((code, json.loads(body)["revision"]), (200, 9))
        self.assertEqual(self.s.settings.scale, 1.5)

    def test_refused(self):
        for body in ('{"port": 9000}', '{"hotspot_password": "aaaaaaaa"}',
                     '{"performance": true}', '{"fps": 900}', "[]", "x"):
            self.assertEqual(self.ask("settings", body)[0], 400, body)
        self.assertEqual(self.ask("settings", '{"fps": 30}',
                                  "text/plain")[0], 403)
        self.assertEqual(self.s.settings, Settings())

    def control(self, origin=None):
        """Open the page's WebSocket. Returns (its answer, socket)."""
        host = f"127.0.0.1:{self.server.server_port}"
        sock = socket.create_connection(("127.0.0.1",
                                         self.server.server_port), 5)
        self.addCleanup(sock.close)
        sock.sendall((
            f"GET /s/input HTTP/1.1\r\nHost: {host}\r\n"
            f"Origin: {origin or 'http://' + host}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n").encode())
        got = b""
        while b"\r\n\r\n" not in got:
            got += sock.recv(1)
        return got.decode(), sock

    @staticmethod
    def frame(text, kind=1):
        size = bytes([128 | len(text)]) if len(text) < 126 else \
            b"\xfe" + len(text).to_bytes(2, "big")
        return bytes([128 | kind]) + size + b"abcd" + bytes(
            b ^ b"abcd"[i % 4] for i, b in enumerate(text.encode()))

    def test_input_is_off_until_allowed_here(self):
        self.assertIn(" 403 ", self.control()[0])
        self.assertEqual(self.ask("settings", '{"input": true}')[0], 400)
        self.assertEqual(self.made, [])

    def test_input_refuses_other_sites(self):
        self.s.on_change(self.s, {"input": True})
        self.assertIn(" 403 ", self.control("http://evil.example")[0])
        self.assertEqual(self.made, [])

    def test_input_from_two_pages(self):
        self.s.on_change(self.s, {"input": True})
        (answer, a), (_, b) = self.control(), self.control()
        self.assertIn(" 101 ", answer)
        self.assertIn("s3pPLMBiTxaQ9kYGzzhZRbK+xOo=", answer)
        long = json.dumps([["m", 0.5, 0.25]] * 20)
        a.sendall(self.frame('[["k", "KeyA", 1]]') + self.frame(long))
        a.sendall(self.frame("", 8))
        first, second = self.made
        self.assertTrue(first.end.wait(5))
        self.assertEqual(first.did, [["k", "KeyA", 1]] +
                         [["m", 0.5, 0.25]] * 20 + ["release"])
        self.assertFalse(second.end.is_set())
        self.s.on_change(self.s, {"input": False})  # cuts off the other
        self.assertTrue(second.end.wait(5))
        self.assertEqual(second.did, ["release"])

    def test_odd_input_ends_it(self):
        self.s.on_change(self.s, {"input": True})
        for odd in (self.frame('[["bad"]]'), self.frame("{"),
                    b"\x81\x02[]", b"\x81\xff" + bytes(30)):
            _, sock = self.control()
            sock.sendall(odd)
            self.assertTrue(self.made[-1].end.wait(5), odd)

    def test_input_needs_https_on_the_network(self):
        s = self.s
        for via, https, state in (("lan", False, "https"),
                                  ("lan", True, "on"), ("local", False, "on"),
                                  ("thunderbolt", False, "on")):
            s.settings = Settings(via=via, https=https, input=True)
            self.assertEqual(s.input_state(), state)
        s.settings = Settings(via="lan", https=True)
        self.assertEqual(s.input_state(), "off")

    def test_page_carries_settings(self):
        self.s.on_change(self.s, {"resolution": "1280x800"})
        page = self.s.page().decode()
        self.assertIn('"resolution": "1280x800"', page)
        self.assertNotIn("__", page.replace("__proto__", ""))
        self.s.on_change = None
        self.assertIn("const SHARED = null", self.s.page().decode())


class Keys(unittest.TestCase):
    def test_linux_numbers(self):
        for name, number in (("KeyA", 30), ("KeyM", 50), ("Space", 57),
                             ("F10", 68), ("NumpadDecimal", 83), ("F12", 88),
                             ("AltRight", 100), ("ArrowDown", 108),
                             ("Delete", 111), ("MetaLeft", 125),
                             ("ContextMenu", 127), ("F13", 183)):
            self.assertEqual(KEYS[name], number, name)

    def device(self):
        d = Input.__new__(Input)
        d.down, d.held, d.locked = set(), set(), 16
        d.modifiers, d.keyboard, d.pointer = MODIFIERS, "keyboard", "pointer"
        d.sent = []
        d.send = lambda obj, op, data=b"", fd=None: d.sent.append(
            (obj, op, struct.unpack(f"={len(data) // 4}I", data)))
        return d

    def test_modifiers_are_told(self):
        d = self.device()
        for action in (["k", "MetaLeft", 1], ["k", "ShiftLeft", 1],
                       ["k", "MetaLeft", 0], ["k", "CapsLock", 1],
                       ["k", "NoSuchKey", 1], ["k", "MetaLeft", 0]):
            d.do(action)
        self.assertEqual([s[2][::2] for s in d.sent if s[1] == 2],
                         [(64, 16), (65, 16), (1, 16), (1, 18)])

    def test_scroll_speed(self):
        d = self.device()
        d.speed = 0.2
        d.do(["s", 0, 10])
        d.do(["s", 0, 10, 1])
        self.assertEqual([s[2][1:] for s in d.sent if s[1] == 3],
                         [(0, 512), (0, 2560)])

    def test_movement(self):
        d = self.device()
        d.sent = []
        d.send = lambda obj, op, data=b"", fd=None: d.sent.append((op, data))
        d.do(["r", -1.5, 1e6])
        op, data = d.sent[0]
        self.assertEqual((op, struct.unpack("=Iii", data)[1:]),
                         (0, (-384, 5000 * 256)))

    def test_nonsense(self):
        for action in (["m", "a", 1], ["m", 1], ["x"], [], ["m", 1e999, 0],
                       ["b", 0], ["s", None, 1]):
            with self.assertRaises((ValueError, TypeError), msg=action):
                self.device().do(action)


class RootPrompt(unittest.TestCase):
    def helper(self, code):
        """Runs a harmless helper through a pretend pkexec."""
        with tempfile.TemporaryDirectory() as d:
            for name, text in (("pkexec", code),
                               ("helper", "echo ready; cat >/dev/null")):
                with open(os.path.join(d, name), "w") as f:
                    f.write(f"#!/bin/sh\n{text}\n")
                os.chmod(os.path.join(d, name), 0o755)
            with mock.patch.object(root, "GRAPHICAL", True), \
                    mock.patch.object(root, "HELPER", d + "/helper"), \
                    mock.patch.dict(os.environ, PATH=d + ":" +
                                    os.environ["PATH"]):
                return root.RootHelper("Test", ["cpu"])

    def test_cancelled(self):
        with self.assertRaisesRegex(Problem, "cancelled"):
            self.helper("exit 126")

    def test_allowed(self):
        h = self.helper('exec "$@"')
        self.assertTrue(h.alive())
        h.stop()
        self.assertFalse(h.alive())


class Helper(unittest.TestCase):
    """The root script's checks, which all come before it needs root."""

    def run_it(self, *args, stdin=""):
        p = subprocess.run(["bash", "-p", root.HELPER, *args], input=stdin,
                           capture_output=True, text=True, timeout=10)
        return p.returncode, p.stdout.strip()

    def load(self, code):
        p = subprocess.run(["bash", "-c", f". {shlex.quote(root.HELPER)}\n"
                            + code], capture_output=True, text=True,
                           timeout=10)
        return p.stdout

    def test_refuses(self):
        good = "linux-screen\nabcd-efgh\n"
        for args, stdin, why in (
                ((), "", "action"), (("cpu", "x"), "", "action"),
                (("sh",), "", "action"),
                (("firewall", "add", "22"), "", "port"),
                (("firewall", "add", "8000;id"), "", "port"),
                (("firewall", "reset", "8000"), "", "action"),
                (("hotspot", "lo", "36", "5180", "8000"), good, "Wi-Fi"),
                (("hotspot", "../x", "36", "5180", "8000"), good, "Wi-Fi"),
                (("hotspot", "lo", "x[$(id)]", "5180", "8000"), good,
                 "channel"),
                (("hotspot", "lo", "36", "5180", "99999"), good, "port"),
                (("hotspot", "lo", "36", "5180", "8000"),
                 'a"\nabcd-efgh\n', "name"),
                (("hotspot", "lo", "36", "5180", "8000"),
                 'a\nabcd"efgh}\n', "password"),
                (("hotspot", "lo", "36", "5180", "8000"), "a\n", "password")):
            with self.subTest(args=args, stdin=stdin):
                code, out = self.run_it(*args, stdin=stdin)
                self.assertEqual(code, 2)
                self.assertRegex(out, f"^error .*{why}")

    def hold(self, words, then=""):
        """What it does to the graphics card and one CPU, given these."""
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(d + "/cpu0/cpufreq")
            mode = d + "/cpu0/cpufreq/energy_performance_preference"
            with open(mode, "w") as f:
                f.write("balance_power\n")
            out = self.load(f"""
                cpus={shlex.quote(d)}
                nvidia-smi() {{
                  case $1 in --format*) echo '2100, 6001' ;;
                    *) echo "$*" >&3 ;; esac; }}
                exec 3>&1
                cpu < <(printf '{words}'; {then or ':'})""")
            with open(mode) as f:
                self.assertEqual(f.read(), "balance_power\n")
        return out.splitlines()

    def test_card_is_held_only_when_told(self):
        fast = ["--lock-memory-clocks=5400,6001",
                "--lock-gpu-clocks=1260,2100"]
        rest = ["--reset-gpu-clocks", "--reset-memory-clocks"]
        self.assertEqual(self.hold(""), ["ready"])
        self.assertEqual(self.hold("rest\\nodd; id\\n"), ["ready"])
        self.assertEqual(self.hold("fast\\nrest\\n"), ["ready", *fast, *rest])
        # it ends without a word, as when the app is killed
        self.assertEqual(self.hold("fast\\n"), ["ready", *fast, *rest])
        self.assertEqual(self.hold("fast\\n", "sleep .5; kill $$"),
                         ["ready", *fast, *rest])

    def test_wifi_config(self):
        wide = self.load("config name password 40 5200")
        self.assertIn("vht_center_freq1=5210", wide)
        self.assertIn("ht40=-1", wide)
        self.assertIn('  ssid="name"', wide)
        self.assertNotIn("vht", self.load("config name password 6 2437"))

    def test_firewall_rules(self):
        code = "ufw() { echo ufw $* >&2; }\nexec 2>&1\nfirewall %s 8000"
        self.assertEqual(self.load(code % "add").splitlines(), [
            "ufw allow in on thunderbolt0 to any port 67 proto udp",
            "ufw allow in on thunderbolt0 to any port 8000 proto tcp",
            "ready"])
        self.assertIn("ufw delete allow in on thunderbolt0 to any port 8000",
                      self.load(code % "remove"))


class Cable(unittest.TestCase):
    def go(self, action, known, ufw=True, refuse=False):
        did = []

        def helper(what, args):
            did.append(" ".join(args))
            if refuse:
                raise Problem("refused")
            return mock.Mock()

        def run(*cmd):
            did.append(" ".join(cmd[:3]))
            return True, ""
        with mock.patch.multiple(
                thunderbolt, RootHelper=helper, run=run, known=lambda: known,
                plugged=lambda: False, firewall_on=lambda: ufw), \
                mock.patch.object(thunderbolt.shutil, "which",
                                  return_value="x"):
            try:
                action(8000)
            except Problem:
                did.append("problem")
        return did

    def test_setup(self):
        both = ["nmcli connection add", "firewall add 8000"]
        self.assertEqual(self.go(thunderbolt.setup, False), both)
        self.assertEqual(self.go(thunderbolt.setup, True), both[1:])
        self.assertEqual(self.go(thunderbolt.setup, False, False), both[:1])

    def test_remove(self):
        self.assertEqual(self.go(thunderbolt.remove, True), [
            "firewall remove 8000", "nmcli connection delete"])
        self.assertEqual(self.go(thunderbolt.remove, True, refuse=True), [
            "firewall remove 8000", "problem"])


class SettingsAreComplete(unittest.TestCase):
    def test_every_setting_can_be_checked(self):
        for name, value in dataclasses.asdict(Settings()).items():
            self.assertEqual(settings.check(name, value), value)


if __name__ == "__main__":
    unittest.main()
