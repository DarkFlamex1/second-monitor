"""Checks what this computer is ready for. Changes nothing."""
import os
import shutil

from . import thunderbolt
from .frames import JPEG
from .hotspot import Hotspot, wifi_state
from .session import compositor
from .util import Problem, run
from .video import VideoError, load

PATH = os.environ.get("PATH", "") + ":/usr/sbin:/sbin"


def missing(*tools):
    return [t for t in tools if not shutil.which(t, path=PATH)]


def desktop():
    return True, type(compositor(1)).__name__


def pictures():
    return bool(JPEG.lib), "libjpeg-turbo found" if JPEG.lib else \
        "libjpeg-turbo is missing, so only the exact mode works"


def video():
    if not os.path.exists("/proc/driver/nvidia"):
        return False, "needs an NVIDIA card, the other modes do not"
    try:
        load()
    except VideoError as e:
        return False, str(e)
    return True, "ready, if the desktop runs on the NVIDIA card"


def prompts():
    return not missing("pkexec"), "pkexec is missing, which the hotspot and " \
        "performance mode need" if missing("pkexec") else "pkexec found"


def hotspot():
    gone = missing("bash", "iw", "wpa_supplicant", "dnsmasq", "iptables",
                   "ip6tables")
    if gone:
        return False, "missing: " + ", ".join(gone)
    ok, out = run("iw", "dev")
    state = wifi_state(out) if ok else None
    if not state:
        return False, "no Wi-Fi interface found"
    phy, parent, _, ch, mhz = state
    if ch is None:
        return True, "not on any Wi-Fi, so the channel is free to choose"
    Hotspot.check_channel(phy, parent, ch, mhz)
    return True, f"can share channel {ch}"


def cable():
    if missing("nmcli"):
        return False, "NetworkManager is missing"
    if not thunderbolt.known():
        return False, "not set up, run: second-monitor thunderbolt setup"
    if not thunderbolt.plugged():
        return False, "set up, but no cable is plugged in"
    return True, "connected" if thunderbolt.have_address() else \
        "plugged in, connects when turned on"


def https():
    return not missing("openssl"), "openssl is missing" \
        if missing("openssl") else "openssl found"


def firewall():
    return True, "ufw is on: thunderbolt setup allows the cable, but lan " \
        "needs its own rule, see the README" \
        if thunderbolt.firewall_on() else "ufw is not on"


CHECKS = [("Desktop", desktop), ("Pictures", pictures),
          ("Video", video),
          ("Password prompt", prompts), ("Hotspot", hotspot),
          ("Thunderbolt", cable), ("HTTPS", https), ("Firewall", firewall)]


def check():
    """Returns [(name, works, explanation)]."""
    found = []
    for name, test in CHECKS:
        try:
            found.append((name, *test()))
        except Problem as e:
            found.append((name, False, str(e)))
    return found
