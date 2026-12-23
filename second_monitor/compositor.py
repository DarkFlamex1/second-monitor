"""Adding, sizing and removing the extra screen."""
import json
import math
import shlex

from .util import run


def fit(w, h, scale):
    """Trim a size so that the scale divides it evenly, as Hyprland requires.

    Scales count in steps of 1/120. Returns (w, h, scale).
    """
    k = round(scale * 120)
    step = math.lcm(2, k // math.gcd(k, 120))
    return w // step * step, h // step * step, k / 120


class Hyprland:
    def __init__(self, scale):
        self.scale = scale
        self.name = "mac"
        self.position = "auto"

    def create(self):
        if self.name in self.names():
            return  # left over from a run that was killed; take it over
        _, out = run("hyprctl", "output", "create", "headless", self.name)
        if self.name not in self.names():
            raise RuntimeError(f"Hyprland did not create the screen: {out}")

    def names(self):
        ok, out = run("hyprctl", "-j", "monitors", "all")
        if not ok:
            raise RuntimeError(f"hyprctl failed: {out}")
        return [m["name"] for m in json.loads(out)]

    def resize(self, w, h):
        mode = f"{w}x{h}@60"
        where = "auto" if self.position == "auto" else \
            f"auto-{self.position}"
        _, out = run("hyprctl", "keyword", "monitor",
                     f"{self.name},{mode},{where},{self.scale:.6g}")
        if out != "ok":  # Lua configs use eval instead of keyword
            _, out2 = run("hyprctl", "eval",
                          f'hl.monitor({{output="{self.name}", mode="{mode}", '
                          f'position="{where}", scale={self.scale:.6g}}})')
            if out2 != "ok":
                print(f"Could not set the size: {out} / {out2}", flush=True)

    def remove(self):
        run("hyprctl", "output", "remove", self.name)

    def scroll_speed(self):
        """What is set for touchpads. It is not applied to virtual ones."""
        _, out = run("hyprctl", "-j", "getoption",
                     "input:touchpad:scroll_factor")
        try:
            return float(json.loads(out)["float"])
        except (ValueError, KeyError, TypeError):
            return 1.0

    def launch(self, cmd):
        """Open a program on this screen without moving the focus."""
        _, out = run("hyprctl", "-j", "monitors", "all")
        space = next(m["activeWorkspace"]["id"] for m in json.loads(out)
                     if m["name"] == self.name)
        line = shlex.join(cmd)
        _, out = run("hyprctl", "eval",
                     f"hl.exec_cmd({json.dumps(line)}, {{workspace="
                     f'"{space} silent", no_initial_focus=true}})')
        if out != "ok":  # configs that are not Lua
            _, out = run("hyprctl", "dispatch", "exec",
                         f"[workspace {space} silent;noinitialfocus] {line}")
            if out != "ok":
                raise RuntimeError(f"Hyprland did not start {cmd[0]}: {out}")

    def windows(self, cls):
        _, out = run("hyprctl", "-j", "clients")
        return [c["pid"] for c in json.loads(out) if c["class"] == cls]


class Sway:
    def __init__(self, scale):
        self.scale = scale
        self.name = None

    def names(self):
        ok, out = run("swaymsg", "-r", "-t", "get_outputs")
        if not ok:
            raise RuntimeError(f"swaymsg failed: {out}")
        return [o["name"] for o in json.loads(out)]

    def create(self):
        before = set(self.names())
        _, out = run("swaymsg", "create_output")
        new = set(self.names()) - before
        if not new:
            raise RuntimeError(f"Sway did not create the screen: {out}")
        self.name = new.pop()

    def resize(self, w, h):
        run("swaymsg", f"output {self.name} mode --custom {w}x{h}@60Hz "
                       f"scale {self.scale:.6g}")

    def scroll_speed(self):
        return 1.0

    def remove(self):
        if self.name:
            run("swaymsg", f"output {self.name} unplug")
