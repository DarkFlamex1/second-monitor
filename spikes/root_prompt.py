#!/usr/bin/python3
"""Phase 1 test: does a password prompt work from a systemd user service?

Changes nothing on the system. The root script reports who it is, then waits
for its stdin to close, as the hotspot and CPU helpers do, and leaves a note
in a file that we own to prove its clean-up ran.

With --crash, we die by SIGKILL instead of closing stdin.
"""
import os
import signal
import subprocess
import sys

SCRIPT = """
trap 'echo cleaned >> "$1"' EXIT
echo "ready uid=$(id -u)"
cat >/dev/null
"""

note = sys.argv[1]
open(note, "w").close()
p = subprocess.Popen(
    ["pkexec", "/usr/bin/bash", "-c", SCRIPT, "mon-helper", note],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    start_new_session=True)
line = p.stdout.readline().strip()
print("helper said:", line or "nothing", flush=True)
if not line:
    sys.exit(f"pkexec exit code {p.wait()}")
if "--crash" in sys.argv:
    os.kill(os.getpid(), signal.SIGKILL)
p.stdin.close()
print("helper exit code", p.wait(10), flush=True)
