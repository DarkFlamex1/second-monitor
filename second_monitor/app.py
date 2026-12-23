"""The plain script: turns the screen on until Ctrl+C."""
import argparse
import signal
import threading

from .frames import MODES
from .session import Session
from .settings import Settings
from .util import Problem

ABOUT = "Show an extra Hyprland (or Sway) screen in a browser."


def main(argv=None):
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
    ap.add_argument("--input", action="store_true",
                    help="let the page use the keyboard and pointer of this "
                         "computer; with --lan this needs --https")
    ap.add_argument("--fps", type=int, default=60,
                    help="starting frame rate limit, up to 60 (default 60)")
    ap.add_argument("--scale", type=float, default=2,
                    help="starting desktop scale (default 2)")
    ap.add_argument("--level", type=int, default=6, choices=range(1, 10),
                    help="starting compression; lower it on fast cables "
                         "(default 6)")
    ap.add_argument("--picture", default="balanced", choices=MODES,
                    help="starting picture mode (default balanced)")
    a = ap.parse_args(argv)

    if a.lan and a.hotspot:
        raise SystemExit("Use either --lan or --hotspot")
    if not 0.5 <= a.scale <= 4 or not 1 <= a.fps <= 60:
        raise SystemExit("--scale must be 0.5 to 4, and --fps 1 to 60")
    if a.input and a.lan and not a.https:
        raise SystemExit("--input over --lan needs --https, or others on the "
                         "network could read what you type")
    settings = Settings(
        via="hotspot" if a.hotspot else "lan" if a.lan else "local",
        address=a.lan if a.lan and a.lan != "auto" else "",
        port=a.port, https=a.https, performance=a.performance, fps=a.fps,
        scale=a.scale, level=a.level, picture=a.picture,
        input=a.input)
    stops = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    for sig in stops:
        signal.signal(sig, signal.default_int_handler)
    session = None
    try:
        session = Session(settings)
        if session.hotspot:
            print(f"Wi-Fi  {session.status()['wifi']['name']}   password  "
                  f"{session.hotspot.password}   "
                  f"(channel {session.hotspot.channel})", flush=True)
        print(f"Open  {session.url}", flush=True)
        if session.fingerprint:
            print(f"Certificate SHA-256  {session.fingerprint}", flush=True)
        threading.Event().wait()
    except Problem as e:
        raise SystemExit(str(e))
    except KeyboardInterrupt:
        pass
    finally:
        for sig in stops:  # let the clean-up finish
            signal.signal(sig, signal.SIG_IGN)
        if session:
            session.stop()
