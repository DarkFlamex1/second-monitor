"""The command line program."""
import argparse
import os
import signal
from http.server import ThreadingHTTPServer

from .compositor import Hyprland, Sway
from .frames import JPEG, MODES, Screen, Viewer
from .hotspot import HOTSPOT_IP, Hotspot
from .perf import PerfTest
from .root import cpu_performance
from .util import saved_code
from .web import certificate, lan_ip, make_handler

ABOUT = "Show an extra Hyprland (or Sway) screen in a browser. View only."


def main():
    ap = argparse.ArgumentParser(description=ABOUT)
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
    with open(os.path.join(os.path.dirname(__file__), "page.html"),
              encoding="utf-8") as f:
        page = f.read()
    page = page.replace("__SCALE__", f"{a.scale:g}").replace(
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
