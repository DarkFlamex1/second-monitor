"""Using a Thunderbolt cable between the two computers."""
import os
import shutil
import socket

from .util import Problem, run

CABLE_IP = "10.78.0.1"
CABLE_IF = "thunderbolt0"
PROFILE = "tb-screen"


def have_address():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((CABLE_IP, 0))
            return True
        except OSError:
            return False


def plugged():
    return os.path.exists(f"/sys/class/net/{CABLE_IF}")


def known():
    return bool(shutil.which("nmcli")) and \
        run("nmcli", "connection", "show", PROFILE)[0]


def connect():
    """Make sure the cable has our address."""
    if not plugged():
        raise Problem("No Thunderbolt cable found. Plug it in at both ends")
    if have_address():
        return
    if not known():
        raise Problem("Thunderbolt is not set up yet. "
                      "See Thunderbolt > Setup in the README")
    ok, out = run("nmcli", "--wait", "15", "connection", "up", PROFILE)
    if not ok or not have_address():
        raise Problem(f"The cable did not connect: {out}")
