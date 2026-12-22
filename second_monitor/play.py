"""Keeps a perf test terminal busy. Run as a program, not imported."""
import os
import shlex
import subprocess
import sys
import time


def play(what):
    """Runs inside a test terminal and keeps it busy until it is closed."""
    out = sys.stdout
    listing = ["ls", "-la", "--color=always", "/usr/bin"]
    lines = subprocess.run(listing, capture_output=True, text=True,
                           errors="replace").stdout.splitlines()
    cols, rows = os.get_terminal_size()
    n = 0
    while True:
        if what == "typing":
            out.write("the quick brown fox jumps over the lazy dog "[n % 44])
            pause = 0.08
        elif what == "ls":
            subprocess.run(listing)
            pause = 0.4
        elif what == "scroll":
            out.write(lines[n % len(lines)] + "\n")
            pause = 0.03
        elif what == "pages":  # move down through a text, then up again
            top = abs((n * 3) % 600 - 300)
            out.write("\033[H" + "\n".join(
                line + "\033[0m\033[K" for line in lines[top:top + rows - 1]))
            pause = 0.033
        elif what == "colors":  # every cell changes: the worst case
            out.write("\033[H" + "\n".join("".join(
                f"\033[48;2;{(x * 5 + n * 9) % 256};{(y * 7 + n * 5) % 256};"
                f"{(x + y + n * 3) * 3 % 256}m " for x in range(cols))
                for y in range(rows)))
            pause = 0.05
        else:  # "once": one listing, then stay open
            subprocess.run(["sh", "-c", shlex.join(listing) + " | head -100"])
            pause = 3600
        out.flush()
        n += 1
        time.sleep(pause)


if __name__ == "__main__":
    play(sys.argv[1])
