"""Parts that need root, and undo themselves when we end."""
import glob
import os
import shutil
import subprocess

from .util import Problem


GRAPHICAL = False  # ask in a window instead of the terminal
HELPER = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "helper")


def helper_command():
    """An installed helper runs as itself, which gives the password prompt a
    proper text. From a source folder it needs bash, and shows its path."""
    if os.stat(HELPER).st_uid == 0:
        return [HELPER]
    return [shutil.which("bash"), "-p", HELPER]


class RootHelper:
    """One action of the helper script, run by root until its stdin closes.

    That happens however this program ends, so the script can always undo
    what it did. It says "ready" once it is set up.
    """

    def __init__(self, what, args, first=""):
        self.what = what
        if GRAPHICAL:
            if not shutil.which("pkexec"):
                raise Problem(f"{what} needs the pkexec command")
            root = ["pkexec"]
        else:
            if subprocess.run(["sudo", "-v"]).returncode:
                raise Problem("sudo was refused")
            root = ["sudo", "-n"]
        # its own process group, so Ctrl+C reaches only us and it can clean up
        self.proc = subprocess.Popen(
            [*root, *helper_command(), *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            preexec_fn=os.setpgrp)
        try:
            self.proc.stdin.write(first)
            self.proc.stdin.flush()
        except BrokenPipeError:
            pass
        line = self.proc.stdout.readline().strip()
        if line != "ready":
            rest = self.proc.stdout.read()
            self.stop()
            if GRAPHICAL and self.proc.returncode in (126, 127):
                raise Problem(f"{what}: the password prompt was cancelled "
                              "or refused")
            raise Problem(f"{what}: {line or 'failed'}\n{rest}".rstrip())

    def say(self, word):
        """Pass on a word while it runs."""
        try:
            self.proc.stdin.write(word + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError):  # it has ended
            pass

    def alive(self):
        return self.proc.poll() is None

    def stop(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(15)
            self.proc.stdout.close()
        except subprocess.TimeoutExpired:
            print(f"{self.what} is still shutting down", flush=True)


CPU_FOLDER = "/sys/devices/system/cpu"


def card_can_be_held():
    return os.path.exists("/proc/driver/nvidia") and \
        bool(shutil.which("nvidia-smi"))


def full_speed(video):
    """Keep the CPU from slowing down between frames. None if not needed.

    With video, the helper is also there to do that for an NVIDIA card, from
    when it is told "fast" until "rest".
    """
    video = video and card_can_be_held()
    now = set()
    for path in glob.glob(CPU_FOLDER + "/cpu[0-9]*/cpufreq/"
                          "energy_performance_preference"):
        with open(path) as f:
            now.add(f.read().strip())
    if video and now <= {"performance"}:
        print("Holding the graphics card's speed needs root", flush=True)
        return RootHelper("Performance mode", ["cpu"])
    if not now:
        print("CPU mode: this computer has no such setting", flush=True)
        return None
    if now == {"performance"}:
        print("CPU mode: already performance, left as it is", flush=True)
        return None
    print("Changing the CPU mode needs root", flush=True)
    helper = RootHelper("CPU mode", ["cpu"])
    print(f"CPU mode: performance, back to {', '.join(sorted(now))} "
          "at the end", flush=True)
    return helper
