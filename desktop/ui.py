"""Shared GTK pieces for Escrow Center, the Welcome app and Settings.

Look: black, monospace, amber accent, flat widgets, ASCII status tags; the
colours come from palette.css, which branding/make-art.py generates from the
wallpaper.
"""

import json
import os
import shutil
import subprocess
import sys
import threading

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIRS = [HERE, "/usr/share/escrow/desktop"]


def _escrow_lib():
    """Make `import escrow` work in-tree (core/) and installed (/usr/lib/escrow)."""
    for cand in (os.path.join(os.path.dirname(HERE), "core"), "/usr/lib/escrow"):
        if os.path.isdir(os.path.join(cand, "escrow")):
            sys.path.insert(0, cand)
            return


_escrow_lib()
import look  # noqa: E402

ESCROW = os.environ.get("ESCROW_BIN") or shutil.which("escrow") or "/usr/bin/escrow"
ICON = "escrow-os"


def data_file(name):
    for d in DATA_DIRS:
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return None


def load_css():
    """palette.css (generated colour names) + escrow.css, as one provider."""
    text = ""
    for name in ("palette.css", "escrow.css"):
        path = data_file(name)
        if path:
            with open(path) as f:
                text += f.read() + "\n"
    prov = Gtk.CssProvider()
    try:
        prov.load_from_data(text.encode())
    except GLib.Error as e:
        print(f"escrow: css: {e.message}", file=sys.stderr)
        return
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), prov,
                                             Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def run_escrow(*args, timeout=600):
    """Run the escrow CLI; returns (code, stdout, stderr)."""
    try:
        p = subprocess.run([ESCROW, *args], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"escrow {' '.join(args)}: timed out"
    except OSError as e:
        return 127, "", f"cannot run {ESCROW}: {e.strerror}"


def escrow_json(*args):
    code, out, err = run_escrow(*args)
    if code != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def in_thread(work, done):
    """Run work() in a thread, then done(result) on the GTK main loop."""
    def target():
        res = work()
        GLib.idle_add(lambda: (done(res), False)[1])
    threading.Thread(target=target, daemon=True).start()


def _workarea(win=None):
    """The usable part of the monitor (screen minus panels), or None."""
    disp = Gdk.Display.get_default()
    if disp is None:
        return None
    gw = win.get_window() if win is not None else None
    mon = (disp.get_monitor_at_window(gw) if gw else None) or disp.get_primary_monitor() \
        or (disp.get_monitor(0) if disp.get_n_monitors() else None)
    return mon.get_workarea() if mon else None


def fit_to_screen(win, width, height, margin=24):
    """Open win at width x height, but never larger than the screen's work area.

    A fixed default size put Escrow Center's bottom buttons below the edge of a
    small VM screen (Hyper-V's 1024x768). GTK's default size leaves out the
    header bar (client-side titlebar, ~50 px) and the frame, so those are
    measured once the window is mapped and the size is corrected then."""
    area = _workarea()
    chrome = 64 if win.get_titlebar() is not None else 0    # first guess at header bar + frame
    if area is not None:
        width = min(width, area.width - margin)
        height = min(height, area.height - margin - chrome)
    win.set_default_size(max(width, 400), max(height, 300))

    def clamp(*_):
        a = _workarea(win)
        if a is None:
            return False
        w, h = win.get_size()                    # content size, as set_default_size uses
        alloc = win.get_allocation()             # whole toplevel: + header bar and frame
        extra_w, extra_h = max(alloc.width - w, 0), max(alloc.height - h, 0)
        nw = min(w, a.width - margin - extra_w)
        nh = min(h, a.height - margin - extra_h)
        if (nw, nh) != (w, h):
            win.resize(nw, nh)
        x, y = win.get_position()
        nx = min(max(x, a.x), a.x + a.width - nw - extra_w)
        ny = min(max(y, a.y), a.y + a.height - nh - extra_h)
        if (nx, ny) != (x, y):
            win.move(nx, ny)
        return False

    win.connect("map-event", clamp)


def label(text="", css=(), xalign=0.0, wrap=False, selectable=False, markup=False):
    lb = Gtk.Label(xalign=xalign)
    lb.set_markup(text) if markup else lb.set_text(text)
    lb.set_line_wrap(wrap)
    lb.set_selectable(selectable)
    for c in css:
        lb.get_style_context().add_class(c)
    return lb


def esc(text):
    return GLib.markup_escape_text(str(text))


def banner_image(max_width=760):
    """The ASCII banner (rendered PNG), scaled to fit."""
    path = "/usr/share/escrow/escrow-banner.png"
    if not os.path.exists(path):
        path = os.path.join(os.path.dirname(HERE), "branding", "art", "escrow-banner.png")
    try:
        pb = GdkPixbuf.Pixbuf.new_from_file(path)
        if pb.get_width() > max_width:
            pb = pb.scale_simple(max_width, int(pb.get_height() * max_width / pb.get_width()),
                                 GdkPixbuf.InterpType.BILINEAR)
        return Gtk.Image.new_from_pixbuf(pb)
    except GLib.Error:
        return label("ESCROW OS", ("title",))


class AppearancePanel(Gtk.Box):
    """Wallpaper thumbnails + dark theme + terminal colours (used by Settings and Welcome)."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.set_border_width(12)
        self.add(label("# wallpaper", ("section",)))
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.SINGLE, max_children_per_line=4,
                           min_children_per_line=2, column_spacing=8, row_spacing=8,
                           homogeneous=True)
        current = look.current_wallpaper()
        self._paths = []
        for name, path in look.wallpapers():
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            try:
                pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 200, 125, True)
                box.add(Gtk.Image.new_from_pixbuf(pb))
            except GLib.Error:
                box.add(label("[no preview]", ("dim",), 0.5))
            box.add(label(name.lower(), ("dim",), 0.5))
            flow.add(box)
            self._paths.append(path)
            if current and os.path.realpath(current) == os.path.realpath(path):
                flow.select_child(flow.get_child_at_index(len(self._paths) - 1))
        flow.connect("child-activated", self._pick)
        self.add(flow)

        grid = Gtk.Grid(column_spacing=16, row_spacing=10)
        self.dark = Gtk.Switch(active=look.is_dark(), halign=Gtk.Align.START)
        self.dark.connect("notify::active", lambda s, _: look.set_dark(s.get_active()))
        grid.attach(label("dark theme"), 0, 0, 1, 1)
        grid.attach(self.dark, 1, 0, 1, 1)
        if look.desktop() == "xfce":
            self.term = Gtk.Switch(active=look.terminal_scheme_on(), halign=Gtk.Align.START)
            self.term.connect("notify::active", lambda s, _: look.set_terminal_scheme(s.get_active()))
            grid.attach(label("escrow terminal colours"), 0, 1, 1, 1)
            grid.attach(self.term, 1, 1, 1, 1)
        self.add(label("# theme", ("section",)))
        self.add(grid)

    def _pick(self, flow, child):
        look.set_wallpaper(self._paths[child.get_index()])
