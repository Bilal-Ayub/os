"""Escrow OS appearance: wallpaper, dark theme, terminal colours (Xfce and GNOME).

No GTK here: plain xfconf-query / gsettings calls, so the Welcome app, Escrow
Center's Settings and scripts can all share it.
"""

import glob
import os
import shutil
import subprocess

WALLPAPER_DIR = os.environ.get("ESCROW_WALLPAPER_DIR", "/usr/share/backgrounds/escrow")
DEFAULT_WALLPAPER = "escrow-wallpaper.jpg"
TERMINAL_SCHEME = "/usr/share/xfce4/terminal/colorschemes/escrow.theme"
NAMES = {"escrow-wallpaper": "Terrain", "escrow-layers": "Layers",
         "escrow-starfield": "Starfield", "escrow-signal": "Signal"}


def _run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None


def desktop():
    d = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    if "xfce" in d:
        return "xfce"
    if "gnome" in d or "ubuntu" in d:
        return "gnome"
    if shutil.which("xfconf-query"):
        return "xfce"
    return "gnome" if shutil.which("gsettings") else None


def wallpapers():
    """[(name, path)], the default (the supplied Terrain wallpaper) first."""
    files = sorted(glob.glob(os.path.join(WALLPAPER_DIR, "*.jpg")) +
                   glob.glob(os.path.join(WALLPAPER_DIR, "*.png")),
                   key=lambda p: (os.path.basename(p) != DEFAULT_WALLPAPER, p))
    out = []
    for p in files:
        stem = os.path.splitext(os.path.basename(p))[0]
        out.append((NAMES.get(stem, stem.replace("escrow-", "").title()), p))
    return out


# ---------------------------------------------------------------- xfconf helpers

def xf_get(channel, prop):
    r = _run("xfconf-query", "-c", channel, "-p", prop)
    return r.stdout.strip() if r and r.returncode == 0 else None


def xf_set(channel, prop, value, kind="string"):
    r = _run("xfconf-query", "-c", channel, "-p", prop, "-s", str(value))
    if not r or r.returncode != 0:
        _run("xfconf-query", "-c", channel, "-p", prop, "-n", "-t", kind, "-s", str(value))


def xf_reset(channel, prop):
    _run("xfconf-query", "-c", channel, "-p", prop, "-r")


def xf_list(channel):
    r = _run("xfconf-query", "-c", channel, "-l")
    return r.stdout.split() if r and r.returncode == 0 else []


# ---------------------------------------------------------------- wallpaper

def current_wallpaper():
    if desktop() == "xfce":
        for p in xf_list("xfce4-desktop"):
            if p.endswith("/last-image"):
                return xf_get("xfce4-desktop", p)
    elif desktop() == "gnome":
        r = _run("gsettings", "get", "org.gnome.desktop.background", "picture-uri")
        if r and r.returncode == 0:
            return r.stdout.strip().strip("'").replace("file://", "")
    return None


def set_wallpaper(path):
    if desktop() == "xfce":
        props = [p for p in xf_list("xfce4-desktop") if p.endswith("/last-image")]
        if not props:
            r = _run("xrandr", "--listmonitors")
            mons = [l.split()[-1] for l in (r.stdout.splitlines()[1:] if r else [])]
            props = [f"/backdrop/screen0/monitor{m}/workspace0/last-image" for m in mons]
        for p in props:
            xf_set("xfce4-desktop", p, path)
    elif desktop() == "gnome":
        uri = "file://" + path
        for key in ("picture-uri", "picture-uri-dark"):
            _run("gsettings", "set", "org.gnome.desktop.background", key, uri)


# ---------------------------------------------------------------- dark theme

def is_dark():
    if desktop() == "xfce":
        return (xf_get("xsettings", "/Net/ThemeName") or "").lower().endswith("dark")
    r = _run("gsettings", "get", "org.gnome.desktop.interface", "color-scheme")
    return bool(r and "dark" in r.stdout)


def set_dark(on):
    if desktop() == "xfce":
        has_grey = os.path.isdir("/usr/share/themes/Greybird")
        gtk = ("Greybird-dark" if has_grey else "Adwaita-dark") if on else ("Greybird" if has_grey else "Adwaita")
        xf_set("xsettings", "/Net/ThemeName", gtk)
        if os.path.isdir("/usr/share/themes/Greybird-dark/xfwm4"):
            xf_set("xfwm4", "/general/theme", "Greybird-dark" if on else "Greybird")
        icons = "elementary-xfce-dark" if on else "elementary-xfce"
        if os.path.isdir(f"/usr/share/icons/{icons}"):
            xf_set("xsettings", "/Net/IconThemeName", icons)
    elif desktop() == "gnome":
        _run("gsettings", "set", "org.gnome.desktop.interface", "color-scheme",
             "prefer-dark" if on else "default")
        _run("gsettings", "set", "org.gnome.desktop.interface", "gtk-theme", "Yaru-dark" if on else "Yaru")


# ---------------------------------------------------------------- terminal

_TERM_KEYS = {"ColorForeground": "/color-foreground", "ColorBackground": "/color-background",
              "ColorCursor": "/color-cursor", "ColorBold": "/color-bold",
              "ColorSelection": "/color-selection",
              "ColorSelectionBackground": "/color-selection-background",
              "ColorPalette": "/color-palette"}
_TERM_FLAGS = ("/color-cursor-use-default", "/color-bold-use-default", "/color-selection-use-default")


def terminal_scheme_on():
    bg = xf_get("xfce4-terminal", "/color-background")
    return bool(bg) and bg.lower() in ("#000000", "#000")


def set_terminal_scheme(on):
    if not shutil.which("xfconf-query"):
        return
    if not on:
        for prop in list(_TERM_KEYS.values()) + list(_TERM_FLAGS):
            xf_reset("xfce4-terminal", prop)
        return
    try:
        with open(TERMINAL_SCHEME) as f:
            values = dict(l.strip().split("=", 1) for l in f if "=" in l)
    except OSError:
        return
    for key, prop in _TERM_KEYS.items():
        if key in values:
            xf_set("xfce4-terminal", prop, values[key])
    for prop in _TERM_FLAGS:
        xf_set("xfce4-terminal", prop, "false", "bool")
    xf_set("xfce4-terminal", "/font-use-system", "false", "bool")
    xf_set("xfce4-terminal", "/font-name", "DejaVu Sans Mono 11")
