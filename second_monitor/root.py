"""Parts that need root, and undo themselves when we end."""
import glob
import os
import shutil
import subprocess

from .util import Problem


GRAPHICAL = False  # ask in a window instead of the terminal


class RootHelper:
    """A shell script run by root until its stdin closes.

    That happens however this program ends, so the script can always undo
    what it did. It says "ready" once it is set up.
    """

    def __init__(self, what, script, args, first=""):
        self.what = what
        if GRAPHICAL:
            if not shutil.which("pkexec"):
                raise Problem(f"{what} needs the pkexec command")
            root = ["pkexec", shutil.which("bash")]
        else:
            if subprocess.run(["sudo", "-v"]).returncode:
                raise Problem("sudo was refused")
            root = ["sudo", "-n", "bash"]
        # its own process group, so Ctrl+C reaches only us and it can clean up
        self.proc = subprocess.Popen(
            [*root, "-c", script, "mon-helper", *args],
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
CPU_ROOT = r"""
set -u
files=("$1"/cpu[0-9]*/cpufreq/energy_performance_preference)
old=()
restore() {
  trap '' INT TERM HUP
  for i in "${!old[@]}"; do
    # leave it alone if something else changed it meanwhile
    [ "$(cat "${files[i]}")" != performance ] ||
      echo "${old[i]}" > "${files[i]}"
  done
} 2>/dev/null
trap restore EXIT
trap 'exit 1' INT TERM HUP
for i in "${!files[@]}"; do
  now=$(cat "${files[i]}") || { echo "error could not read it"; exit 1; }
  old[i]=$now
  echo performance 2>/dev/null > "${files[i]}" ||
    { echo "error could not change it"; exit 1; }
done
echo ready
cat >/dev/null
"""


def cpu_performance():
    """Keep the CPU from slowing down between frames. None if not needed."""
    now = set()
    for path in glob.glob(CPU_FOLDER + "/cpu[0-9]*/cpufreq/"
                          "energy_performance_preference"):
        with open(path) as f:
            now.add(f.read().strip())
    if not now:
        print("CPU mode: this computer has no such setting", flush=True)
        return None
    if now == {"performance"}:
        print("CPU mode: already performance, left as it is", flush=True)
        return None
    print("Changing the CPU mode needs root", flush=True)
    helper = RootHelper("CPU mode", CPU_ROOT, [CPU_FOLDER])
    print(f"CPU mode: performance, back to {', '.join(sorted(now))} "
          "at the end", flush=True)
    return helper
