"""Small helpers shared by the other modules."""
import os
import re
import secrets
import subprocess


class Problem(Exception):
    """Something the user should read, in plain words."""


def run(*cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.returncode == 0, (p.stdout + p.stderr).strip()


def saved_code(name, groups, size):
    """A random code, kept so that it needs typing on the other side once."""
    base = os.environ.get("XDG_DATA_HOME") or \
        os.path.expanduser("~/.local/share")
    path = os.path.join(base, "mon", name)
    try:
        with open(path) as f:
            saved = f.read().strip()
        if re.fullmatch(rf"[a-z0-9]{{{size}}}(-[a-z0-9]{{{size}}})"
                        rf"{{{groups - 1}}}", saved):
            return saved
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    letters = "abcdefghjkmnpqrstuvwxyz23456789"
    new = "-".join("".join(secrets.choice(letters) for _ in range(size))
                   for _ in range(groups))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(new + "\n")
    return new
