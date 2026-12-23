"""The second-monitor command."""
import argparse
import dataclasses
import json
import os
import shutil
import sys
import time

from . import app, daemon, doctor, root, session, settings, thunderbolt
from .util import Problem, run

UNIT = "second-monitor"


def start_daemon():
    """Run the daemon as a user service, so that it outlives the terminal."""
    if not shutil.which("systemd-run"):
        raise Problem("Start the background program first: "
                      "second-monitor daemon")
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    keep = [f"--setenv={k}" for k in
            ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK",
             "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME")
            if k in os.environ]
    me = [sys.executable, "-u", "-m", "second_monitor"]
    command = [
        "systemd-run", "--user", "--collect", "--quiet", f"--unit={UNIT}",
        "--description=Second monitor",
        "--property=PartOf=graphical-session.target",
        # only us: the root helpers clean up by themselves when we end
        "--property=KillMode=mixed", "--property=TimeoutStopSec=40",
        f"--property=WorkingDirectory={here}",
        "--property=ExecStopPost=" + " ".join(
            '"' + x.replace("%", "%%") + '"' for x in [*me, "cleanup"]),
        *keep, *me, "daemon"]
    ok, out = run(*command)
    end = time.monotonic() + 5
    while time.monotonic() < end:
        try:
            return daemon.ask({"do": "status"}, 5)
        except ConnectionError:
            time.sleep(0.05)
            if not ok:  # perhaps the last one is still ending
                ok, out = run(*command)
        except Problem:  # it runs, and will tell the real request too
            return None
    raise Problem("The background program did not start. "
                  + (out if not ok else f"See: journalctl --user -u {UNIT}"))


def ask(request):
    try:
        return daemon.ask(request)
    except ConnectionError:
        start_daemon()
        return daemon.ask(request)


def show(s, as_json):
    if as_json:
        return print(json.dumps(s, indent=2))
    via = s["settings"]["via"]
    print(f"{s['state'].capitalize()}  ({via})" if s["state"] != "off"
          else "Off")
    if "url" not in s:
        return
    if s["wifi"]:
        print(f"Wi-Fi        {s['wifi']['name']}   password  "
              f"{s['wifi']['password']}")
    print(f"Open         {s['url']}")
    if s["fingerprint"]:
        print(f"Certificate  SHA-256 {s['fingerprint']}")
    print("Screen       " + (
        "{width}x{height}, scale {scale:g}".format(**s["screen"])
        if s["screen"] else "waiting for the page to be opened"))
    if s["settings"]["performance"]:
        print("CPU          performance")
    if s["input"] != "off":
        print("Input        " + (
            "the page can use this keyboard and pointer"
            if s["input"] == "on" else "needs HTTPS on the local network, "
            "run: second-monitor set https on"))
    if s["problem"]:
        print(f"Problem      {s['problem']}")


def parser():
    ap = argparse.ArgumentParser(
        prog="second-monitor", description=app.ABOUT)
    sub = ap.add_subparsers(dest="do", required=True, metavar="COMMAND")

    def add(name, text, shows=True):
        p = sub.add_parser(name, help=text, description=text)
        if shows:
            p.add_argument("--json", action="store_true",
                           help="print the full status as JSON")
        return p

    for name, text in (("on", "make the screen available"),
                       ("toggle", "turn on or off")):
        add(name, text).add_argument(
            "--via", choices=settings.VIAS,
            help="how the other computer connects; remembered")
    add("off", "remove the screen and stop listening")
    add("status", "show the address and state")
    p = add("set", "change a setting, or list them all")
    p.add_argument("name", nargs="?", choices=settings.KINDS, metavar="NAME")
    p.add_argument("value", nargs="?")
    add("performance", "keep the CPU at full speed while on").add_argument(
        "value", choices=("on", "off"))
    add("thunderbolt", "set up this computer for a Thunderbolt cable, or "
        "undo that", False).add_argument("value", choices=("setup", "remove"))
    add("tray", "show the tray icon", False)
    add("settings", "open the settings window", False)
    add("perf", "measure the speed; needs the page open and visible", False)
    add("doctor", "check what this computer is ready for", False)
    add("quit", "turn off and stop the background program", False)
    add("daemon", "run the background program here", False)
    return ap


def cleanup():
    """Run by systemd after the daemon ended, also when it was killed."""
    if os.environ.get("SERVICE_RESULT", "success") == "success":
        return
    comp = session.compositor(1)
    if comp.name and comp.name in comp.names():
        comp.remove()
        print("Removed the screen that was left over", flush=True)


def perf():
    before = daemon.ask({"do": "status"}).get("perf", {}).get("done", 0)
    daemon.ask({"do": "perf"})
    last = None
    while True:
        s = daemon.ask({"do": "status"}).get("perf")
        if not s:
            raise Problem("Turned off during the test")
        if s["done"] > before:
            return print(s["text"])
        if s["step"] != last and s["running"]:
            last = s["step"]
            print(f"Testing: {last}", file=sys.stderr)
        elif s["error"] and not s["running"]:
            raise Problem(s["error"])
        time.sleep(0.3)


def act(a):
    if a.do == "daemon":
        return daemon.main()
    if a.do == "doctor":
        found = doctor.check()
        for name, works, text in found:
            print(f"{'ok' if works else '--'}  {name:16} " +
                  text.replace("\n", "\n" + " " * 21))
        return None
    if a.do in ("tray", "settings"):
        try:
            from . import gui
        except (ImportError, ValueError) as e:
            raise Problem(f"The window needs GTK 4, libadwaita and "
                          f"python-gobject: {e}")
        return gui.main(a.do == "settings")
    if a.do == "perf":
        try:
            return perf()
        except ConnectionError:
            raise Problem("Turn on and open the page first")
    if a.do == "thunderbolt":
        port = settings.load().port
        if a.value == "setup":
            thunderbolt.setup(port)
            return print("Thunderbolt is set up" + (
                "" if thunderbolt.plugged() else ". Now plug in the cable"))
        thunderbolt.remove(port)
        return print("Thunderbolt is no longer set up")
    if a.do in ("status", "off", "quit"):  # no need to start it for these
        try:
            answer = daemon.ask({"do": a.do})
        except ConnectionError:
            answer = daemon.Daemon().status()
        return None if a.do == "quit" else show(answer, a.json)
    if a.do == "set" and a.value is None:
        s = dataclasses.asdict(settings.load())
        if a.name:
            s = {a.name: s[a.name]}
        if a.json:
            print(json.dumps(s, indent=2))
        else:
            for k, v in s.items():
                print(f"{k:12} " + ({True: "on", False: "off"}[v]
                                    if isinstance(v, bool) else str(v)))
        return None
    if a.do in ("on", "toggle"):
        request = {"do": a.do, "changes": {"via": a.via} if a.via else {}}
    else:
        name = "performance" if a.do == "performance" else a.name
        settings.check(name, a.value)
        request = {"do": "set", "changes": {name: a.value}}
    show(ask(request), a.json)


def main(argv=None):
    try:
        root.GRAPHICAL = True
        if (argv or sys.argv[1:]) == ["cleanup"]:
            return cleanup()
        act(parser().parse_args(argv))
    except Problem as e:
        sys.exit(f"second-monitor: {e}")
    except KeyboardInterrupt:
        sys.exit(130)
