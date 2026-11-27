"""Environment scrub: secret environment variables never reach the agent.

The secret shield hides ~/.aws and friends, but a key exported in the shell
(AWS_SECRET_ACCESS_KEY, GITHUB_TOKEN, ...) would still be inherited by the
agent like any other environment variable. `escrow run` therefore starts the
whole launch chain (strace, systemd-run, escrow-enter, the agent) with a copy
of the environment that has these names removed.

An agent usually needs exactly one key (its own API key), so names can be
kept: `--keep-env NAME`, `[run] keep_env = [...]` in escrow.toml, or
`keep_env = [...]` in the agent's /etc/escrow/agents.d/<name>.toml.
Only the removed NAMES are ever recorded, never the values.
"""

import fnmatch

SECRET_PATTERNS = [
    "*TOKEN*", "*SECRET*", "*PASSW*", "*_KEY", "*_KEYS", "*CREDENTIAL*", "*COOKIE*",
    "*KEYRING*", "AWS_*", "AZURE_*", "GOOGLE_APPLICATION_CREDENTIALS", "SSH_AUTH_SOCK",
    "GPG_AGENT_INFO", "KRB5CCNAME", "DOCKER_AUTH_CONFIG",
]
# Needed by escrow itself and the desktop session; never removed.
NEVER = ["ESCROW_*", "XDG_*", "DBUS_*", "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM"]


def _match(name, patterns):
    up = name.upper()
    return any(fnmatch.fnmatchcase(up, p) for p in patterns)


def is_secret(name):
    return _match(name, SECRET_PATTERNS) and not _match(name, NEVER)


def scrub(env, keep=()):
    """(copy of env without secret names, sorted list of removed names)."""
    keep = set(keep or ())
    removed = sorted(n for n in env if n not in keep and is_secret(n))
    clean = {k: v for k, v in env.items() if k not in removed}
    return clean, removed
