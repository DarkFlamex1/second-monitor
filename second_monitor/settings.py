"""The settings, and the file that keeps them."""
import dataclasses
import ipaddress
import json
import os
import re
import tempfile

from .frames import MODES
from .util import Problem

VIAS = ("local", "lan", "hotspot", "thunderbolt")


@dataclasses.dataclass(frozen=True)
class Settings:
    via: str = "local"
    address: str = ""          # for lan; empty finds it
    port: int = 8000
    https: bool = False
    hotspot_name: str = "linux-screen"
    hotspot_password: str = ""  # empty uses a generated one
    performance: bool = False
    fps: int = 60
    scale: float = 2.0
    level: int = 6
    picture: str = "balanced"
    resolution: str = "match"  # the window, a share of it, or like 1920x1200
    position: str = "auto"
    notifications: bool = True
    awake: bool = True         # keep the Wi-Fi radio from dozing
    input: bool = False        # let pages use the keyboard and pointer here


CHOICES = {"via": VIAS, "picture": tuple(MODES),
           "position": ("auto", "left", "right", "up", "down")}
LIMITS = {"port": (1024, 65535), "fps": (1, 60), "scale": (0.5, 4),
          "level": (1, 9)}
# changing one of these while on means starting again
RESTART = {"via", "port", "https"}
# what the page may change; the rest is for this computer alone
PAGE = ("resolution", "scale", "fps", "picture", "level", "awake")
RESTART_IF = {"address": "lan", "hotspot_name": "hotspot",
              "hotspot_password": "hotspot"}
# the helper refuses anything else, as it writes these to a file as root
TEXTS = {"hotspot_name": (r"[A-Za-z0-9 ._-]{1,32}",
                          "1 to 32 letters, digits, spaces or . _ -"),
         "hotspot_password": (r"([A-Za-z0-9._-]{8,63})?",
                              "8 to 63 letters, digits or . _ -, or empty")}
WORDS = {"on": True, "true": True, "yes": True,
         "off": False, "false": False, "no": False}
KINDS = {f.name: type(f.default) for f in dataclasses.fields(Settings)}


def check(name, value):
    """The value in its proper type, from text too. Raises Problem."""
    if name not in KINDS:
        raise Problem(f"There is no setting {name}. "
                      f"There are: {', '.join(KINDS)}")
    kind = KINDS[name]
    if kind is bool:
        value = WORDS.get(value.lower()) if isinstance(value, str) else value
        if not isinstance(value, bool):
            raise Problem(f"{name} must be on or off")
        return value
    if name == "address":
        try:
            return str(ipaddress.IPv4Address(value)) if value else ""
        except ValueError:
            raise Problem("address must be an IPv4 address, or empty")
    if name in TEXTS:
        pattern, words = TEXTS[name]
        if not isinstance(value, str) or not re.fullmatch(pattern, value) \
                or value != value.strip():
            raise Problem(f"{name} must be {words}")
        return value
    if name == "resolution":
        size = re.fullmatch(r"(\d{3,4})x(\d{3,4})", str(value))
        if value not in ("match", "75%", "50%") and not (
                size and all(320 <= int(n) <= 8192 for n in size.groups())):
            raise Problem("resolution must be match, 75%, 50% or a size "
                          "like 1920x1200, each side 320 to 8192")
        return value
    if name in CHOICES:
        if value not in CHOICES[name]:
            raise Problem(f"{name} must be one of: "
                          f"{', '.join(CHOICES[name])}")
        return value
    low, high = LIMITS[name]
    try:
        if isinstance(value, bool) or \
                kind is int and isinstance(value, float) and value % 1:
            raise ValueError
        value = kind(value)
        if not low <= value <= high:
            raise ValueError
    except (TypeError, ValueError):
        raise Problem(f"{name} must be a number from {low} to {high}")
    return value


def change(settings, changes):
    return dataclasses.replace(
        settings, **{k: check(k, v) for k, v in changes.items()})


def restarts(old, new):
    """Does going from old to new settings mean starting again?"""
    return any(getattr(old, k) != getattr(new, k) for k in
               RESTART | {k for k, v in RESTART_IF.items() if new.via == v})


def path():
    base = os.environ.get("XDG_CONFIG_HOME") or \
        os.path.expanduser("~/.config")
    return os.path.join(base, "second-monitor", "config.toml")


def load():
    import tomllib  # Python 3.11; the plain script works without it
    try:
        with open(path(), "rb") as f:
            return change(Settings(), tomllib.load(f))
    except FileNotFoundError:
        return Settings()
    except (tomllib.TOMLDecodeError, Problem) as e:
        raise Problem(f"{path()}: {e}")


def save(settings):
    lines = ["# Written by second-monitor. You can edit the values."]
    lines += [f"{k} = {json.dumps(v)}"
              for k, v in dataclasses.asdict(settings).items()]
    folder = os.path.dirname(path())
    os.makedirs(folder, exist_ok=True)
    # write beside it, then swap, so that it is never half written
    fd, new = tempfile.mkstemp(dir=folder)
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(new, path())
    except BaseException:
        os.unlink(new)
        raise
