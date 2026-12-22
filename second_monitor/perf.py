"""The perf test: drives terminals and logs every frame."""
import json
import os
import re
import shutil
import signal
import sys
import threading
import time

from .hotspot import HOTSPOT_IF
from .util import run


HERE = os.path.dirname(os.path.abspath(__file__))
PERF_CLASS = "mon-perf"
SPIKE = 100      # ms of total delay that counts as a spike
PATIENCE = 10    # seconds to wait for the page's half of the results
STAGES = ("cap", "wait", "find", "pack", "net", "draw")
STAGE_NAMES = {"cap": "capture", "wait": "waiting to send",
               "find": "finding changes", "pack": "compressing",
               "net": "network", "draw": "unpack and draw"}

# name, seconds, what the terminal plays
STEPS = [("idle", 2, None), ("open", 5, None), ("close", 4, None),
         ("typing", 6, "typing"), ("ls", 6, "ls"), ("scroll", 6, "scroll"),
         ("pages", 6, "pages"), ("colors", 4, "colors")]
# kitty's cursor animation would add frames of its own, now and then
TERMINALS = {"kitty": ["--class", PERF_CLASS, "-o",
                       "confirm_os_window_close=0", "-o", "cursor_trail=0"],
             "alacritty": ["--class", PERF_CLASS, "-e"],
             "foot": ["--app-id", PERF_CLASS]}


def middle(values, part=0.5):
    values = sorted(values)
    return values[min(int(len(values) * part), len(values) - 1)] \
        if values else 0.0


class PerfTest:
    """Drives terminals on the extra screen and logs how every frame did."""

    def __init__(self, comp, screen, viewer, folder=None):
        self.comp, self.screen, self.viewer = comp, screen, viewer
        self.folder = folder or os.path.join(
            os.path.dirname(HERE), "perf-logs")
        self.wanted = False    # ask the page to start a test
        self.done = 0          # finished tests, and what the last one said
        self.text = ""
        self.lock = threading.Lock()
        self.thread = None
        self.running = False
        self.quit = threading.Event()
        self.step = ""
        self.error = ""
        self.marks = []
        self.begin = 0.0
        self.trace = None      # our half of the results, until joined

    def start(self):
        """Returns an error message, or an empty string."""
        self.wanted = False
        if not hasattr(self.comp, "launch"):
            return "The perf test needs Hyprland"
        term = next((t for t in TERMINALS if shutil.which(t)), None)
        if not term:
            return "The perf test needs " + ", ".join(TERMINALS)
        with self.lock:
            if self.running:
                return "A perf test is already running"
            if self.quit.is_set() or not self.screen.attached:
                return "The screen is not ready"
            self.running, self.error, self.marks = True, "", []
            self.term = [term, *TERMINALS[term]]
            self.begin = time.monotonic()
            self.trace = self.viewer.trace = []
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()
        print("Perf test started", flush=True)
        return ""

    def open(self, what):
        self.comp.launch([*self.term, sys.executable,
                          os.path.join(HERE, "play.py"), what])

    def close(self, most=99):
        for pid in self.comp.windows(PERF_CLASS)[:most]:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def mark(self, name):
        self.step = name
        self.marks.append((time.monotonic(), name))

    def pause(self, seconds):
        if self.quit.wait(seconds) or not self.screen.attached:
            raise RuntimeError("The test was interrupted")

    def run(self):
        try:
            self.close()  # left over from a run that was killed
            for name, seconds, what in STEPS:
                if what:
                    self.mark("setup")
                    self.close()
                    self.open(what)
                    self.pause(1.2)
                self.mark(name)
                if name == "open":
                    for _ in range(4):
                        self.open("once")
                        self.pause(seconds / 4)
                elif name == "close":
                    for _ in range(4):
                        self.close(1)
                        self.pause(seconds / 4)
                else:
                    self.pause(seconds)
        except (RuntimeError, StopIteration, ValueError, KeyError) as e:
            self.error = str(e) or type(e).__name__
        finally:
            self.mark("end")
            self.close()
            self.running = False
        trace = self.trace
        self.quit.wait(PATIENCE)
        if self.trace is trace and self.viewer.trace is trace:
            print("Perf test: the page sent no results, saving ours",
                  flush=True)
            self.finish(None)

    def stop(self):
        self.quit.set()
        if self.thread:
            self.thread.join(5)

    def state(self):
        return {"running": self.running, "step": self.step,
                "error": self.error}

    def finish(self, sent):
        """Join the browser's half with ours, write the logs, summarize.

        With None there is only our half. The page may still send its own
        later, which writes a complete log.
        """
        with self.lock:
            trace = self.trace
            if self.running or trace is None:
                raise ValueError("no finished test")
            self.viewer.trace = None
            if sent:
                self.trace = None
        alone = sent is None
        sent = sent or {"frames": [{"id": f["id"], "net": 0, "draw": 0}
                                   for f in trace],
                        "pings": [], "settings": {}}
        theirs = {int(f["id"]): f for f in sent["frames"]}
        frames = []
        for f in map(dict, trace):
            f["t"] -= self.begin
            f["taken"] -= self.begin
            f["step"] = next((n for t, n in reversed(self.marks)
                              if t - self.begin <= f["t"]), "setup")
            other = theirs.get(f["id"])
            if other:
                f["net"], f["draw"] = float(other["net"]), float(other["draw"])
                f["total"] = sum(f[k] for k in STAGES)
            frames.append(f)
        pings = [(str(p["step"])[:20], float(p["ms"])) for p in sent["pings"]]
        settings = {k: sent["settings"].get(k) for k in
                    ("mode", "level", "awake", "fps", "scale", "res",
                     "width", "height", "browser")}
        spikes = self.spikes(frames)
        text = self.report(frames, pings, settings, spikes)
        if alone:
            text = "The page sent no results: net and draw are missing\n" + text
        os.makedirs(self.folder, exist_ok=True)
        path = os.path.join(self.folder, time.strftime("%Y%m%d-%H%M%S") +
                            ("-server-only" if alone else ""))
        with open(path + ".txt", "w") as f:
            f.write(text + "\n")
        data = {"settings": settings, "error": self.error,
                "load": os.getloadavg(), "wifi": self.wifi(),
                "marks": [(t - self.begin, n) for t, n in self.marks],
                "spikes": spikes, "pings": pings, "frames": frames}
        with open(path + ".json", "w") as f:
            json.dump(data, f, default=lambda v: None)
        print(f"{text}\nLogs  {path}.txt and .json", flush=True)
        self.text = f"{text}\n\nLogs  {path}.txt and .json"
        self.done += 1
        return text

    @staticmethod
    def wifi():
        """Signal and speed of the hotspot link, if that is what we use."""
        ok, out = run("iw", "dev", HOTSPOT_IF, "station", "dump") \
            if shutil.which("iw") else (False, "")
        return dict(re.findall(
            r"^\s+(signal|tx bitrate|rx bitrate|tx retries|tx failed):"
            r"\s+(.+)$", out, re.M)) if ok else {}

    @staticmethod
    def spikes(frames):
        """Slow frames, each with the stage furthest above its usual time."""
        real = [f for f in frames if "total" in f and not f["refine"]]
        usual = {k: middle([f[k] for f in real]) for k in STAGES}
        found = []
        for f in real:
            if f["total"] < SPIKE:
                continue
            cause = max(STAGES, key=lambda k: f[k] - usual[k])
            before = next((b for b in frames if b["id"] == f["id"] - 1), None)
            found.append({
                "id": f["id"], "t": f["t"], "step": f["step"],
                "total": f["total"], "cause": cause, "ms": f[cause],
                "usual": usual[cause], "bytes": f["bytes"],
                "after_refine": bool(before and before["refine"] and
                                     cause == "wait")})
        return found

    def report(self, frames, pings, settings, spikes):
        real = [f for f in frames if "total" in f and not f["refine"]]
        out = [f"Perf test  {settings['mode']}, level {settings['level']}, "
               f"{settings['width']}x{settings['height']}, "
               f"limit {settings['fps']} fps, "
               f"keep awake {'on' if settings['awake'] else 'off'}"
               if settings["mode"] else "Perf test"]
        if self.error:
            out.append(f"Stopped early: {self.error}")
        out += ["", "Milliseconds. Delay runs from drawn on Linux to drawn "
                "in the browser.", "",
                "step     fps  delay  p95  max | capt wait find pack  net "
                "draw |   KB ping spikes"]
        ends = [t - self.begin for t, _ in self.marks]
        for name in [s[0] for s in STEPS] + ["all"]:
            some = [f for f in real if name in (f["step"], "all")]
            length = sum(b - a for a, b, (_, n) in
                         zip(ends, ends[1:], self.marks) if name in (n, "all"))
            trip = [ms for n, ms in pings if name in (n, "all")]
            if not some or not length:
                out.append(f"{name:7}  no changes" + " " * 40 +
                           f"ping {middle(trip):.0f}")
                continue
            total = [f["total"] for f in some]
            mean = [sum(f[k] for f in some) / len(some)
                    for k in (*STAGES, "bytes")]
            out.append(
                f"{name:7} {len(some) / length:4.0f} "
                f"{sum(total) / len(total):6.0f} {middle(total, .95):4.0f} "
                f"{max(total):4.0f} | " +
                " ".join(f"{v:4.0f}" for v in mean[:-1]) +
                f" | {mean[-1] / 1000:4.0f} {middle(trip):4.0f} "
                f"{sum(s['step'] == name or name == 'all' for s in spikes):6}")
        out += ["", f"{len(spikes)} spikes of {SPIKE} ms or more"]
        for cause in sorted({s["cause"] for s in spikes}, key=lambda c: -sum(
                s["cause"] == c for s in spikes)):
            hits = sum(s["cause"] == cause for s in spikes)
            out.append(f"  {STAGE_NAMES[cause]}: {hits}")
        if spikes:
            out += ["", "Worst"]
        for s in sorted(spikes, key=lambda s: -s["total"])[:10]:
            out.append(
                f"  {s['t']:5.1f} s  {s['step']:7} {s['total']:4.0f} ms  "
                f"{STAGE_NAMES[s['cause']]} {s['ms']:.0f} ms "
                f"(usually {s['usual']:.0f}), {s['bytes'] / 1000:.0f} KB" +
                (", behind sharpening" if s["after_refine"] else ""))
        return "\n".join(out)
