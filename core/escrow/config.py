"""Escrow settings: built-in defaults < /etc/escrow/escrow.toml < ~/.config/escrow/escrow.toml.

    [run]       profile, memory, cpu, tasks, timeout   defaults for `escrow run`
                keep_env = [...]   secret env names the agent may still see
                record = "auto"|true|false   record the terminal (auto: when interactive)
    [desktop]   notify = true|false, explain = "auto"|"off"
    [llm]       url, model                             (see explain.py)

Command-line options always win. The user file is what the Settings window of
Escrow Center edits. Agents cannot change it behind your back: a write to
~/.config/escrow inside a session is staged, and the policy gate flags it.
"""

import os
import tomllib

SYSTEM = "/etc/escrow/escrow.toml"
DEFAULTS = {
    "run": {"profile": "coding", "memory": "4G", "cpu": "200%", "tasks": 512, "timeout": "",
            "keep_env": [], "record": "auto"},
    "desktop": {"notify": True, "explain": "auto"},
    "llm": {},
}


def user_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "escrow", "escrow.toml")


def _read(path):
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def load():
    """Merged settings (a fresh dict every call)."""
    out = {k: dict(v) for k, v in DEFAULTS.items()}
    for path in (os.environ.get("ESCROW_SYSTEM_CONFIG", SYSTEM), user_path()):
        for section, values in _read(path).items():
            if isinstance(values, dict):
                out.setdefault(section, {}).update(values)
    return out


def _toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def save_user(settings):
    """Write {section: {key: value}} to the user file (atomically)."""
    path = user_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = ["# Escrow user settings (written by Escrow Center; safe to edit by hand).", ""]
    for section, values in settings.items():
        if not values:
            continue
        lines.append(f"[{section}]")
        for k, v in values.items():
            lines.append(f"{k} = {_toml_value(v)}")
        lines.append("")
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w") as f:
        f.write("\n".join(lines))
    os.replace(tmp, path)
    return path


def parse_duration(text):
    """'90', '90s', '5m', '1h', '1h30m', '1d' -> seconds (int). '' or None -> None."""
    if text in (None, "", 0):
        return None
    s = str(text).strip().lower()
    if s.isdigit():
        return int(s)
    total, num = 0, ""
    for ch in s:
        if ch.isdigit():
            num += ch
        elif ch in "smhd" and num:
            total += int(num) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[ch]
            num = ""
        else:
            raise ValueError(f"bad duration {text!r} (use e.g. 90s, 5m, 1h, 1d)")
    if num:
        total += int(num)
    if total <= 0:
        raise ValueError(f"bad duration {text!r}")
    return total
