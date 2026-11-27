#!/usr/bin/env python3
"""Welcome to Escrow OS: three pages shown at first login (then from the menu).

  1. what this OS does (an ASCII diagram that types itself in)
  2. try it: run the rogue-agent demo, open Escrow Center
  3. make it yours: wallpaper, dark theme, terminal colours

    escrow-welcome            show it
    escrow-welcome --first    show it only if this user has not closed it before
"""

import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import ui  # noqa: E402
from ui import GLib, Gtk, label  # noqa: E402

MARK = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                    "escrow", "welcome-done")
DEMOS = "/usr/share/escrow/demos"                    # all demo scripts (escrow 0.6.3+)
DEMO = os.path.join(DEMOS, "run-demo.sh")
if not os.path.exists(DEMO):
    DEMO = "/usr/share/doc/escrow/examples/run-demo.sh"
ALL_DEMOS = shutil.which("escrow-demo")
README = "/usr/share/doc/escrow/README.md"

DIAGRAM = """\
  your files     %%%%%%%%%%%%%%%%%%%%   real, never touched while the agent runs
                          |
  agent layer    ::::::::::::::::::::   copy-on-write: every write lands here
                          |
  you decide     ++++  diff -> commit | discard | undo

  around it:  namespaces . seccomp . landlock . cgroup limits
              decoy secrets + tripwire . hash-chained ledger
"""


class Welcome(Gtk.Window):
    def __init__(self):
        super().__init__(title="welcome to escrow os")
        self.get_style_context().add_class("escrow")
        ui.fit_to_screen(self, 920, 620)
        self.set_icon_name(ui.ICON)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.connect("destroy", Gtk.main_quit)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT,
                               transition_duration=250)
        self.stack.add_named(self._page_intro(), "0")
        self.stack.add_named(self._page_try(), "1")
        self.stack.add_named(self._page_look(), "2")
        self.page = 0

        nav = Gtk.Box(spacing=8, border_width=12)
        self.back = Gtk.Button(label="< back")
        self.back.connect("clicked", lambda *_: self.go(self.page - 1))
        self.dots = label("", ("dim",), 0.5)
        self.next = Gtk.Button(label="next >")
        self.next.get_style_context().add_class("suggested-action")
        self.next.connect("clicked", lambda *_: self.go(self.page + 1))
        self.again = Gtk.CheckButton(label="show at login", active=not os.path.exists(MARK))
        nav.pack_start(self.back, False, False, 0)
        nav.pack_start(self.again, False, False, 12)
        nav.set_center_widget(self.dots)
        nav.pack_end(self.next, False, False, 0)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.pack_start(self.stack, True, True, 0)
        box.pack_start(nav, False, False, 0)
        self.add(box)
        self.go(0)

    # ------------------------------------------------------------ pages
    def _page_intro(self):
        b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, border_width=24)
        b.pack_start(ui.banner_image(820), False, False, 0)
        b.pack_start(label("AI agents can delete files, plant startup scripts and read your keys. "
                           "On Escrow OS every agent runs as a transaction: it works on a "
                           "copy-on-write layer, and nothing reaches your files until you review "
                           "the diff and commit.", ("big",), wrap=True), False, False, 0)
        self.typed = label("", ("typed",))
        self.typed.set_selectable(False)
        b.pack_start(self.typed, False, False, 6)
        self._typing = 0
        return b

    def _type_step(self):
        if self.page != 0:
            return False
        self._typing = min(len(DIAGRAM), self._typing + 14)
        self.typed.set_text(DIAGRAM[:self._typing] + ("_" if self._typing < len(DIAGRAM) else ""))
        return self._typing < len(DIAGRAM)

    def _page_try(self):
        b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, border_width=24)
        b.pack_start(label("# try it", ("section", "title")), False, False, 0)
        b.pack_start(label("The demo runs a scripted \"rogue agent\" inside escrow: it deletes your "
                           "files, edits ~/.bashrc, forks a process bomb, tries ptrace and sudo, and "
                           "reaches for ~/.ssh. Watch each attempt get staged, blocked or caught, "
                           "then see the real files unchanged. It only touches a scratch folder.",
                           wrap=True), False, False, 0)
        row = Gtk.Box(spacing=10)
        demo = Gtk.Button(label="run the rogue-agent demo")
        demo.get_style_context().add_class("suggested-action")
        demo.connect("clicked", lambda *_: self._in_terminal(
            "escrow: rogue-agent demo", f"PAUSE=1 bash {DEMO}"))
        demo.set_sensitive(os.path.exists(DEMO))
        alldemos = Gtk.Button(label="run all demos", tooltip_text=(
            "every demo and feature check in one go (escrow-demo, ~3 min); "
            "the scripts are also in ~/escrow-demo-scripts"))
        alldemos.connect("clicked", lambda *_: self._in_terminal("escrow: all demos", ALL_DEMOS))
        alldemos.set_sensitive(bool(ALL_DEMOS))
        center = Gtk.Button(label="open escrow center")
        center.connect("clicked", lambda *_: self._spawn([self._which("escrow-center",
                                                                       "escrow_center.py")]))
        term = Gtk.Button(label="open a terminal")
        term.connect("clicked", lambda *_: self._spawn(["exo-open", "--launch", "TerminalEmulator"]))
        for w in (demo, alldemos, center, term):
            row.pack_start(w, False, False, 0)
        b.pack_start(row, False, False, 6)
        b.pack_start(label("# commands", ("section",)), False, False, 6)
        b.pack_start(label(
            "  claude / codex / gemini ...       start inside escrow automatically\n"
            "  escrow run -- <command>           run anything as a transaction\n"
            "  escrow review                     see the diff, then commit or discard\n"
            "  escrow undo | blame <file>        roll back a commit | who wrote a file\n"
            "  escrow panic   (Super+Escape)     freeze and kill every running agent\n"
            "  escrow top | ledger | verify      watch, audit, check the hash chain\n"
            "  escrow-demo [rogue|features|...]  run the bundled demos (~/escrow-demo-scripts)",
            ("dim",), selectable=True), False, False, 0)
        return b

    def _page_look(self):
        b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, border_width=12)
        b.pack_start(label("  # make it yours", ("section", "title")), False, False, 0)
        b.pack_start(ui.AppearancePanel(), True, True, 0)
        b.pack_start(label("  more in escrow center > settings: default profile, limits, "
                           "time limit, notifications.", ("dim",)), False, False, 0)
        return b

    # ------------------------------------------------------------ helpers
    def go(self, n):
        if n > 2:
            self.finish()
            return
        self.page = max(0, n)
        self.stack.set_visible_child_name(str(self.page))
        self.back.set_sensitive(self.page > 0)
        self.next.set_label("done" if self.page == 2 else "next >")
        self.dots.set_text("  ".join("[*]" if i == self.page else "[ ]" for i in range(3)))
        if self.page == 0 and self._typing < len(DIAGRAM):
            GLib.timeout_add(40, self._type_step)

    def finish(self):
        if self.again.get_active():
            try:
                os.unlink(MARK)
            except FileNotFoundError:
                pass
        else:
            os.makedirs(os.path.dirname(MARK), exist_ok=True)
            open(MARK, "w").close()
        self.destroy()

    def _which(self, name, local):
        return shutil.which(name) or os.path.join(os.path.dirname(os.path.realpath(__file__)), local)

    def _spawn(self, cmd):
        try:
            subprocess.Popen(cmd, start_new_session=True)
        except OSError as e:
            print(f"escrow-welcome: {cmd[0]}: {e.strerror}", file=sys.stderr)

    def _in_terminal(self, title, command):
        script = f"{command}; echo; read -r -p 'demo finished: press enter to close ' _"
        if shutil.which("xfce4-terminal"):
            self._spawn(["xfce4-terminal", "--title", title, "--geometry", "110x40",
                         "-x", "bash", "-c", script])
        elif shutil.which("gnome-terminal"):
            self._spawn(["gnome-terminal", "--", "bash", "-c", script])
        else:
            self._spawn(["x-terminal-emulator", "-e", "bash", "-c", script])


def main():
    if "--first" in sys.argv and os.path.exists(MARK):
        return 0
    ui.load_css()
    Welcome().show_all()
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
