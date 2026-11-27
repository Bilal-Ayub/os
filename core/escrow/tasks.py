"""Background and scheduled agents: `escrow task add|ls|run|rm`.

A task is a systemd USER timer + service pair (no root needed):

    ~/.config/systemd/user/escrow-task-<name>.timer     when to run
    ~/.config/systemd/user/escrow-task-<name>.service   what to run:
        escrow run --task <name> --timeout 30m -- <agent command>

The agent runs unattended, but inside a normal escrow session: its writes
are staged and wait as a pending session (the "inbox": escrow ls,
escrow-notify, Escrow Center) until a human commits or discards them.
Staging first is what makes an unattended agent acceptable.

A record of each task is kept in <state root>/tasks/<name>.json.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time

PREFIX = "escrow-task-"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$")


def unit_dir():
    return os.environ.get("ESCROW_UNIT_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"),
        "systemd", "user")


def task_dir(root):
    return os.path.join(root, "tasks")


def escrow_command():
    """How the service unit starts escrow: the same interpreter and script
    that is running now (the installed /usr/bin/escrow, or the repo copy)."""
    return [sys.executable, "-I", os.path.abspath(sys.argv[0])]


def sd_quote(arg):
    """Quote one argument for a systemd ExecStart= line."""
    s = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{s}"'


def unit_texts(name, task, env):
    run = escrow_command() + ["run", "--task", name, "--profile", task["profile"],
                              "--timeout", task["timeout"], "--"] + task["cmd"]
    environment = "".join(f"Environment={sd_quote(f'{k}={v}')}\n" for k, v in sorted(env.items()))
    service = (
        "# Written by `escrow task add`; remove with `escrow task rm`.\n"
        "[Unit]\n"
        f"Description=Escrow scheduled agent: {name}\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={task['cwd']}\n"
        f"{environment}"
        f"ExecStart={' '.join(sd_quote(a) for a in run)}\n"
    )
    if task.get("every"):
        when = f"OnActiveSec={task['every']}s\nOnUnitActiveSec={task['every']}s\n"
    else:
        when = f"OnCalendar={task['at']}\nPersistent=true\n"
    timer = (
        "# Written by `escrow task add`; remove with `escrow task rm`.\n"
        "[Unit]\n"
        f"Description=Escrow scheduled agent: {name}\n\n"
        "[Timer]\n"
        f"{when}"
        "AccuracySec=1s\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service, timer


def unit_paths(name):
    base = os.path.join(unit_dir(), PREFIX + name)
    return base + ".service", base + ".timer"


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def systemctl(*args):
    if not shutil.which("systemctl"):
        return 1, "systemctl not found"
    r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)
    return r.returncode, (r.stdout if r.returncode == 0 else r.stderr or r.stdout).strip()


def add(root, name, task, enable=True):
    """Write the units and the record; enable the timer. Returns a note."""
    env = {k: os.environ[k] for k in ("ESCROW_STATE_DIR", "ESCROW_LLM_URL") if os.environ.get(k)}
    service, timer = unit_texts(name, task, env)
    svc_path, timer_path = unit_paths(name)
    _write(svc_path, service)
    _write(timer_path, timer)
    os.makedirs(task_dir(root), mode=0o700, exist_ok=True)
    task = dict(task, name=name, created=time.strftime("%Y-%m-%d %H:%M:%S"),
                units=[svc_path, timer_path])
    _write(os.path.join(task_dir(root), name + ".json"), json.dumps(task, indent=1) + "\n")
    if not enable:
        return "timer written, not enabled (--no-enable)"
    rc, msg = systemctl("daemon-reload")
    if rc == 0:
        rc, msg = systemctl("enable", "--now", PREFIX + name + ".timer")
    return "timer enabled" if rc == 0 else f"could not enable the timer: {msg}"


def load(root, name):
    try:
        with open(os.path.join(task_dir(root), name + ".json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def names(root):
    try:
        return sorted(n[:-5] for n in os.listdir(task_dir(root)) if n.endswith(".json"))
    except FileNotFoundError:
        return []


def next_run(name):
    """Wall-clock time of the next run, from `systemctl --user list-timers`."""
    rc, out = systemctl("list-timers", "--all", "--output=json", PREFIX + name + ".timer")
    try:
        usec = json.loads(out)[0]["next"] if rc == 0 else 0
    except (ValueError, IndexError, KeyError, TypeError):
        usec = 0
    if not usec:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(usec / 1e6))


def remove(root, name):
    systemctl("disable", "--now", PREFIX + name + ".timer")
    for p in unit_paths(name) + (os.path.join(task_dir(root), name + ".json"),):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
    systemctl("daemon-reload")
