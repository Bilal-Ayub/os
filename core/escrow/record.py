"""Session recording (`script`) and `escrow replay` (`scriptreplay`).

`escrow run` can wrap the whole launch in util-linux `script`, which puts the
agent on a new pseudo-terminal (pty) and copies everything it prints, with
timing, into two files in the session directory:

    <session>/typescript   the raw terminal output
    <session>/timing       when each chunk was printed

`script` runs OUTSIDE the namespaces and outside the systemd scope, so the
recording is written by escrow, not by the agent: it is never staged, the
agent cannot edit it, and a cgroup kill or time limit stops the agent but not
the recorder. `escrow replay` plays it back at the original speed (or faster),
next to the diff, so a reviewer can see what the agent showed on screen.
"""

import os
import re
import shlex
import shutil
import subprocess

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>]")


def paths(session_dir):
    return os.path.join(session_dir, "typescript"), os.path.join(session_dir, "timing")


def available():
    return shutil.which("script") is not None


def wanted(setting, forced_on, forced_off, stdin_tty):
    """Record? --record / --no-record win; else [run] record = auto|true|false."""
    if forced_off or not available():
        return False
    if forced_on:
        return True
    s = str(setting).lower()
    if s in ("false", "off", "no", "0"):
        return False
    if s in ("true", "on", "yes", "1"):
        return True
    return stdin_tty  # auto: record interactive runs only


def wrap(launch, session_dir):
    """The launch command, run under `script` on a new pty."""
    ts, timing = paths(session_dir)
    return ["script", "-q", "-e", "-f", "-T", timing, "-O", ts, "-c", shlex.join(launch)]


def text(session_dir, limit=None):
    """The recorded output as plain text (escape codes and script's own
    header/footer lines removed), or None if the session was not recorded."""
    ts, _ = paths(session_dir)
    try:
        with open(ts, "rb") as f:
            data = f.read()
    except OSError:
        return None
    s = ANSI.sub("", data.decode("utf-8", "replace")).replace("\x00", "")
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    lines = [l for l in s.split("\n") if not l.startswith(("Script started", "Script done"))]
    out = "\n".join(lines).strip("\n") + "\n"
    return out[-limit:] if limit else out


def replay(session_dir, speed=1.0):
    ts, timing = paths(session_dir)
    return subprocess.call(["scriptreplay", "-T", timing, "-O", ts, "-d", str(speed)])
