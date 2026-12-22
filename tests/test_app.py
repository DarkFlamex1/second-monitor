"""Checks settings, the daemon and the command line with a pretend session."""
import contextlib
import dataclasses
import http.client
import io
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from second_monitor import (cli, daemon, frames, root, settings,
                            thunderbolt)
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
                ("picture", "fast", "fast")):
            self.assertEqual(settings.check(name, text), value)

    def test_bad(self):
        for name, value in (
                ("fps", "0"), ("fps", "x"), ("fps", 2.5), ("fps", True),
                ("scale", "nan"), ("port", "80"), ("https", "maybe"),
                ("address", "1.2.3"), ("hotspot_name", ""),
                ("hotspot_name", 'a"b'), ("hotspot_password", "short"),
                ("hotspot_password", "has space"), ("via", "smoke"), ("nothing", "1")):
            with self.subTest(name=name, value=value), \
                    self.assertRaises(Problem):
                settings.check(name, value)


class FakeSession:
    broken = ()                # settings.via that cannot start
    trouble = None

    def __init__(self, s):
        if s.via in self.broken:
            raise Problem("cannot do that")
        self.settings = s
        self.stopped = 0
        self.cpu = s.performance

    def problem(self):
        return self.trouble

    def status(self):
        return {"url": "http://x", "screen": None, "wifi": None,
                "fingerprint": None, "problem": self.trouble}

    def set_performance(self, on):
        self.cpu = on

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

        def slow(s):
            waiting.set()
            go.wait(5)
            return self.make(s)
        self.d.make = slow
        t = threading.Thread(target=self.do, args=("on",))
        t.start()
        waiting.wait(5)
        self.assertEqual(self.do("status")["state"], "starting")
        go.set()
        t.join(5)
        self.assertEqual(self.do("status")["state"], "on")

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
