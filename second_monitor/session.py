"""One stretch of the extra screen being available, from on to off."""
import errno
import json
import os
import time

from . import thunderbolt
from .compositor import Hyprland, Sway
from .frames import JPEG, Screen, Viewer
from .hotspot import HOTSPOT_IP, Hotspot
from .input import Inputs
from .perf import PerfTest
from .root import card_can_be_held, full_speed
from .settings import PAGE as PAGE_SETTINGS, Settings
from .util import Problem, saved_code
from .web import Server, certificate, lan_ip, make_handler

with open(os.path.join(os.path.dirname(__file__), "page.html"),
          encoding="utf-8") as _f:
    PAGE = _f.read()


def compositor(scale):
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        comp = Hyprland(scale)
    elif os.environ.get("SWAYSOCK"):
        comp = Sway(scale)
    else:
        raise Problem("Run this inside Hyprland or Sway.")
    try:
        comp.names()
    except RuntimeError as e:
        raise Problem(str(e))
    return comp


class Session:
    """Starts everything when made, or raises Problem and leaves nothing.

    With on_change, the page shares our settings, and calls it as
    on_change(session, changes) to change them. Without, it keeps its own.
    """

    def __init__(self, settings, on_change=None, logs=None):
        self.settings = settings
        self.on_change = on_change
        self.logs = logs
        # differs between sessions, so that a page which stays open notices
        self.revision = int(time.time() * 1000)
        self.hotspot = self.cpu = self.screen = self.viewer = None
        self.perf = self.server = self.inputs = None
        self.fingerprint = None
        try:
            self.start()
        except BaseException:
            self.stop()
            raise

    def start(self):
        s = self.settings
        comp = compositor(s.scale)
        comp.position = s.position
        host = "127.0.0.1"
        if s.via == "hotspot":
            host = HOTSPOT_IP
            self.hotspot = Hotspot(s.port, s.hotspot_name,
                                   s.hotspot_password)
        elif s.via == "thunderbolt":
            host = thunderbolt.CABLE_IP
            thunderbolt.connect()
        elif s.via == "lan":
            host = s.address or lan_ip()
        # The hotspot's password already keeps others out. Elsewhere this
        # code does.
        base = "" if self.hotspot else "/" + saved_code("link-code", 2, 6)
        only_host = f"{host}:{s.port}" if self.hotspot else None
        shown = "localhost" if s.via == "local" else host
        self.url = f"http{'s' * s.https}://{shown}:{s.port}{base}"
        self.set_performance(s.performance, s.picture)
        self.screen = Screen(comp, s.fps)
        self.screen.hold = self.hold_card
        self.viewer = Viewer(self.screen)
        self.perf = PerfTest(comp, self.screen, self.viewer, self.logs)
        self.inputs = Inputs(self.screen)
        self.inputs.allow(self.input_state() == "on")
        handler = make_handler(base, only_host, self.screen, self.viewer,
                               self.page, self.perf,
                               self if self.on_change else None, self.inputs)
        try:
            server = Server((host, s.port), handler)
        except OSError as e:
            raise Problem(
                {errno.EADDRINUSE: f"Port {s.port} is already in use",
                 errno.EADDRNOTAVAIL: "This computer does not have the "
                 f"address {host}"}.get(e.errno, f"Port {s.port}: {e}"))
        try:
            if s.https:
                ctx, self.fingerprint = certificate(host)
                # the handshake runs in each connection's own thread
                server.socket = ctx.wrap_socket(
                    server.socket, server_side=True,
                    do_handshake_on_connect=False)
            server.start()
        except BaseException:
            server.server_close()
            raise
        self.server = server

    def page(self):
        # shared settings travel beside the defaults, which Reset goes back to
        s = Settings() if self.on_change else self.settings
        shared = json.dumps(self.shared()) if self.on_change else "null"
        return PAGE.replace("__SHARED__", shared).replace(
            "__INPUT__", json.dumps(self.input_state())).replace(
            "__SCALE__", f"{s.scale:g}").replace(
            "__FPS__", str(s.fps)).replace(
            "__MODE__", s.picture if JPEG.lib else "exact").replace(
            "__LEVEL__", str(s.level)).replace(
            "__JPEG__", "true" if JPEG.lib else "false").encode()

    def input_state(self):
        """Whether pages can control this computer: on, off or https."""
        s = self.settings
        if not s.input:
            return "off"
        # others on the network could read every key, passwords too
        return "https" if s.via == "lan" and not s.https else "on"

    def shared(self):
        # the revision first: if they change now, the page just asks again
        revision, s = self.revision, self.settings
        return {"revision": revision, "input": self.input_state(),
                "settings": {k: getattr(s, k) for k in PAGE_SETTINGS}}

    def change(self, changes):
        """Called for the page."""
        if not isinstance(changes, dict) or set(changes) - set(PAGE_SETTINGS):
            raise Problem("The page may not change that")
        self.on_change(self, changes)
        return self.shared()

    def apply(self, new):
        """Use settings that need no restart."""
        old = self.settings
        if new.performance != old.performance or \
                new.performance and new.picture != old.picture:
            self.set_performance(new.performance, new.picture)
        if new.position != old.position:
            self.screen.comp.position = new.position
            self.screen.again()
        if new != old:
            self.settings = new
            self.inputs.allow(self.input_state() == "on")
            self.revision += 1

    def set_performance(self, on, picture):
        if on and not self.cpu:
            self.cpu = full_speed(picture == "video")
            if self.screen:
                self.screen.held = False  # so that it is told again
        elif not on and self.cpu:
            self.cpu.stop()
            self.cpu = None

    def hold_card(self, on):
        """Called when video starts, and when there was none for a while."""
        if self.cpu and card_can_be_held():
            self.cpu.say("fast" if on else "rest")

    def problem(self):
        """What broke since the start, or None."""
        if self.hotspot and not self.hotspot.alive():
            return "The hotspot stopped. Turn it off and on again"
        if self.settings.via == "thunderbolt" and \
                not thunderbolt.have_address():
            return "The Thunderbolt cable is not connected"
        return None

    def status(self):
        size = self.screen.size
        return {
            "url": self.url, "fingerprint": self.fingerprint,
            "screen": {"width": size[0], "height": size[1],
                       "scale": size[2]} if size else None,
            "wifi": {"name": self.hotspot.name, "password": self.hotspot.password,
                     "channel": self.hotspot.channel}
            if self.hotspot else None,
            "perf": {**self.perf.state(), "done": self.perf.done,
                     "text": self.perf.text},
            "input": self.input_state(),
            "problem": self.problem()}

    def stop(self):
        """Undo everything. Each part is tried even if another one fails."""
        steps = [self.perf and self.perf.stop,
                 self.server and self.server.stop,
                 self.screen and self.screen.stop,
                 self.viewer and
                 (lambda: self.viewer.workers.shutdown(wait=False)),
                 self.hotspot and self.hotspot.stop,
                 self.cpu and self.cpu.stop]
        for step in filter(None, steps):
            try:
                step()
            except (OSError, RuntimeError) as e:
                try:
                    print(f"Stopping: {e}", flush=True)
                except OSError:  # the terminal is gone
                    pass
