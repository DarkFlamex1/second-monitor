"""A separate Wi-Fi network for the other computer."""
import os
import re
import shlex
import shutil

from . import root
from .util import Problem, run, saved_code


HOTSPOT_IP = "10.77.0.1"
HOTSPOT_IF = "monap"


def wifi_state(text):
    """Read `iw dev`. Returns (phy, interface, mac, channel, MHz)."""
    best = phy = None
    for part in re.split(r"^(?=phy#)|^\s+(?=Interface |Unnamed)", text,
                         flags=re.M):
        m = re.match(r"phy#(\d+)", part)
        if m:
            phy = "phy" + m[1]
        name = re.match(r"Interface (\S+)", part)
        if not name or not re.search(r"^\s+type managed$", part, re.M):
            continue
        mac = re.search(r"^\s+addr (\S+)", part, re.M)[1]
        ch = re.search(r"^\s+channel (\d+) \((\d+)", part, re.M)
        found = (phy, name[1], mac, *(map(int, ch.groups()) if ch
                                      else (None, None)))
        if best is None or ch and best[3] is None:
            best = found
    return best


def channel_problem(text, mhz):
    """Why a hotspot may not use this frequency, from `iw phy X channels`."""
    m = re.search(rf"^\s*\* {mhz} MHz(.*(?:\n(?!\s*\*|Band).*)*)", text, re.M)
    if not m or "disabled" in m[1]:
        return "is not allowed here"
    if re.search("radar", m[1], re.I):
        return "is shared with radar, where this computer may not host"
    if re.search(r"no.?IR", m[1], re.I):
        return "does not allow hosting"
    return None


class Hotspot:
    """A Wi-Fi of our own beside the normal connection, without internet."""

    def __init__(self, port, name, password=""):
        for tool in ("pkexec" if root.GRAPHICAL else "sudo", "bash", "iw",
                     "wpa_supplicant", "dnsmasq", "iptables", "ip6tables"):
            if not shutil.which(tool, path=os.environ.get("PATH", "") +
                                ":/usr/sbin:/sbin"):
                raise Problem(f"The hotspot needs the {tool} command")
        ok, out = run("iw", "dev")
        state = wifi_state(out) if ok else None
        if not state:
            raise Problem("No Wi-Fi interface found")
        phy, parent, _, ch, mhz = state
        if ch is None:
            ch, mhz = 36, 5180  # not on any Wi-Fi, so free to choose
        else:
            self.check_channel(phy, parent, ch, mhz)
        password = password or saved_code("hotspot-password", 4, 4)
        print("The hotspot needs root to set up Wi-Fi and the firewall",
              flush=True)
        self.helper = root.RootHelper(
            "Hotspot", ["hotspot", parent, str(ch), str(mhz), str(port)],
            f"{name}\n{password}\n")
        self.stop = self.helper.stop
        self.alive = self.helper.alive
        self.name, self.password, self.channel = name, password, ch

    @staticmethod
    def check_channel(phy, parent, ch, mhz):
        """One radio, one channel: we must host where we are connected."""
        ok, name = run("nmcli", "-g", "GENERAL.CONNECTION", "device", "show",
                       parent) if shutil.which("nmcli") else (False, "")
        name = name if ok and name else "YOUR-WIFI"
        lock = (f"  nmcli connection modify {shlex.quote(name)} "
                "802-11-wireless.band bg\n"
                f"  nmcli connection up {shlex.quote(name)}\n"
                "Undo it later with band \"\" in place of band bg.")
        ok, out = run("iw", "phy", phy, "channels")
        why = channel_problem(out, mhz) if ok else None
        if why:
            raise Problem(
                f"The hotspot must share your Wi-Fi's channel, but channel "
                f"{ch} {why}.\nEither set the router to channel 36-48 or "
                f"149-161, or stay on 2.4 GHz (slower):\n{lock}")
        ok, band = run("nmcli", "-g", "802-11-wireless.band", "connection",
                       "show", name) if ok else (False, "")
        if ok and not band:
            print("Note: if this computer moves to another Wi-Fi channel, "
                  "the hotspot drops.\nTo hold it on 2.4 GHz:\n" + lock
                  if mhz < 3000 else
                  "Note: if this computer moves to another Wi-Fi channel, "
                  "the hotspot drops.", flush=True)
