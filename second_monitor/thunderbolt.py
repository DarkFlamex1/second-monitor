"""Using a Thunderbolt cable between the two computers."""
import os
import re
import shutil
import socket

from .root import RootHelper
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
                      "Run: second-monitor thunderbolt setup")
    ok, out = run("nmcli", "--wait", "15", "connection", "up", PROFILE)
    if not ok or not have_address():
        raise Problem(f"The cable did not connect: {out}")


def firewall_on():
    """Whether ufw is on, as far as can be told without root."""
    try:
        with open("/etc/ufw/ufw.conf") as f:
            return bool(re.search(r"^ENABLED=yes", f.read(), re.M))
    except OSError:
        return False


def setup(port):
    """Create the network profile and allow it through ufw. Can be repeated.

    NetworkManager lets the desktop user add the profile; ufw needs root.
    """
    if not shutil.which("nmcli"):
        raise Problem("Thunderbolt needs NetworkManager")
    if not known():
        ok, out = run(
            "nmcli", "connection", "add", "type", "ethernet",
            "ifname", CABLE_IF, "con-name", PROFILE, "ipv4.method", "shared",
            "ipv4.addresses", f"{CABLE_IP}/24", "ipv6.method", "disabled",
            "connection.autoconnect-priority", "10")
        if not ok:
            raise Problem(f"NetworkManager: {out}")
    if firewall_on():
        RootHelper("Firewall", ["firewall", "add", str(port)]).stop()
    if plugged():
        connect()


def remove(port):
    if firewall_on():  # first, as it is the part that can be refused
        RootHelper("Firewall", ["firewall", "remove", str(port)]).stop()
    if known():
        ok, out = run("nmcli", "connection", "delete", PROFILE)
        if not ok:
            raise Problem(f"NetworkManager: {out}")
