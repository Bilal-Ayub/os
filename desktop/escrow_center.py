#!/usr/bin/env python3
"""Escrow Center: review what AI agents did, then commit or discard, on the desktop.

    escrow-center                 open the window
    escrow-center --session 7     open it on session 7
    escrow-center --panic         freeze + kill every running session (keyboard shortcut)

Every action runs the `escrow` command (`escrow commit 7 --yes`, ...), so the
rules, the policy gate and the ledger stay in one place; the window only reads
`escrow ls --json` / `escrow log --json` and shows them.
"""

import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import ui  # noqa: E402
from ui import GLib, Gtk, esc, label  # noqa: E402
from gi.repository import Gio, Pango  # noqa: E402

try:
    from escrow import config  # noqa: E402
except ImportError:  # escrow not installed: settings tab is read-only
    config = None

APP_ID = "os.escrow.Center"
C = {}  # palette colours for Pango markup (filled from palette.css)


def palette():
    path = ui.data_file("palette.css")
    if path:
        with open(path) as f:
            for line in f:
                if line.startswith("@define-color escrow_"):
                    name, value = line.split()[1:3]
                    C[name.replace("escrow_", "")] = value.rstrip(";")
    C.setdefault("amber", "#d6ad66")
    C.setdefault("red", "#d0614f")
    C.setdefault("green", "#8fb573")
    C.setdefault("dim", "#525252")
    C.setdefault("fg", "#dcdcdc")


def span(text, color, bold=False):
    return f'<span foreground="{C.get(color, color)}"{" weight=\"bold\"" if bold else ""}>{esc(text)}</span>'


def status_tag(s):
    if s.get("running"):
        t = span("[running]", "amber")
    elif s["status"] == "pending":
        t = span("[staged]", "fg", True)
    elif s["status"] == "committed":
        t = span("[committed]", "green")
    elif s["status"] == "undone":
        t = span("[undone]", "dim")
    else:
        t = span(f"[{s['status']}]", "dim")
    if s.get("tainted"):
        t += " " + span("[TAINTED]", "red", True)
    if s.get("timed_out"):
        t += " " + span("[timeout]", "amber")
    if s.get("panicked"):
        t += " " + span("[panic]", "red")
    return t


def when(ns):
    return time.strftime("%d %b %H:%M", time.localtime(ns / 1e9)) if ns else "-"


class CenterWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="escrow center")
        self.get_style_context().add_class("escrow")
        self.set_icon_name(ui.ICON)
        self.current = None        # selected session id
        self.detail = None         # its `escrow log --json`
        self.sessions = {}
        self._last_list = None
        self._busy = False
        self._listing = False

        hb = Gtk.HeaderBar(show_close_button=True, title="escrow center")
        self.set_titlebar(hb)
        self.hb = hb
        ui.fit_to_screen(self, 1200, 740)        # after set_titlebar: it allows for the header bar
        panic = Gtk.Button(label="PANIC", tooltip_text="freeze and kill every running session "
                                                       "(their staged changes are kept)")
        panic.get_style_context().add_class("panic")
        panic.connect("clicked", lambda *_: self.act(["panic"]))
        hb.pack_start(panic)
        for text, cb in (("settings", self.open_settings), ("ledger", self.open_ledger)):
            b = Gtk.Button(label=text)
            b.connect("clicked", lambda _b, cb=cb: cb())
            hb.pack_end(b)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, position=430)
        paned.pack1(self._build_list(), resize=False, shrink=True)
        paned.pack2(self._build_detail(), resize=True, shrink=False)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.pack_start(paned, True, True, 0)
        self.status = label("", ("status",))
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        outer.pack_start(self.status, False, False, 0)
        self.add(outer)
        self.refresh()
        GLib.timeout_add_seconds(2, self.refresh)

    # ------------------------------------------------------------ left: sessions
    def _build_list(self):
        # id, status markup, agent, changes, started, command
        self.store = Gtk.ListStore(int, str, str, str, str, str)
        tv = Gtk.TreeView(model=self.store, headers_visible=True, enable_search=False)
        for i, (title, markup) in enumerate((("#", False), ("status", True), ("agent", False),
                                              ("changes", False), ("started", False))):
            r = Gtk.CellRendererText()
            col = Gtk.TreeViewColumn(title, r, **({"markup": i} if markup else {"text": i}))
            tv.append_column(col)
        tv.set_tooltip_column(5)
        tv.get_selection().connect("changed", self._on_select)
        self.list_view = tv
        sw = Gtk.ScrolledWindow()
        sw.add(tv)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.pack_start(label("  # sessions", ("section",)), False, False, 6)
        box.pack_start(sw, True, True, 0)
        self.empty_hint = label("  no sessions yet.\n  agents you start (claude, codex, ...) or\n"
                                "  `escrow run -- <command>` show up here.", ("dim",))
        box.pack_start(self.empty_hint, False, False, 12)
        return box

    # ------------------------------------------------------------ right: one session
    def _build_detail(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.head = label("  select a session", ("big",), markup=True, selectable=True)
        # one line each, cut with "…" (full text in the tooltip): wrapping long
        # paths made the header, and so the window, too big for small screens
        self.head.set_ellipsize(Pango.EllipsizeMode.END)
        box.pack_start(self.head, False, False, 8)

        nb = Gtk.Notebook()
        self.nb = nb
        # changes: list (tick what to commit) + diff of the selected path
        self.cstore = Gtk.ListStore(bool, str, str, str)   # selected, kind markup, path, risk markup
        cv = Gtk.TreeView(model=self.cstore)
        tog = Gtk.CellRendererToggle()
        tog.connect("toggled", self._toggle)
        cv.append_column(Gtk.TreeViewColumn("", tog, active=0))
        cv.append_column(Gtk.TreeViewColumn("", Gtk.CellRendererText(), markup=1))
        pr = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.START)
        pc = Gtk.TreeViewColumn("path", pr, text=2)
        pc.set_expand(True)
        cv.append_column(pc)
        cv.append_column(Gtk.TreeViewColumn("policy gate", Gtk.CellRendererText(), markup=3))
        cv.get_selection().connect("changed", self._on_change_select)
        self.changes_view = cv
        csw = Gtk.ScrolledWindow()
        csw.add(cv)
        self.diff = self._textview()
        cpaned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, position=220)
        cpaned.pack1(csw, resize=False, shrink=True)
        cpaned.pack2(self._scrolled(self.diff), resize=True, shrink=True)
        nb.append_page(cpaned, Gtk.Label(label="# changes"))

        self.net = self._textview()
        nb.append_page(self._scrolled(self.net), Gtk.Label(label="# network"))
        self.events = self._textview()
        nb.append_page(self._scrolled(self.events), Gtk.Label(label="# events"))
        self.transcript = self._textview()
        nb.append_page(self._scrolled(self.transcript), Gtk.Label(label="# transcript"))
        ai =Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        ab = Gtk.Button(label="ask the local model (advisory only)", halign=Gtk.Align.START)
        ab.connect("clicked", self._explain)
        self.ai_button = ab
        ai.pack_start(ab, False, False, 6)
        self.ai = self._textview()
        ai.pack_start(self._scrolled(self.ai), True, True, 0)
        self.ai_page = ai
        nb.append_page(ai, Gtk.Label(label="# ai summary"))
        box.pack_start(nb, True, True, 0)

        bar = Gtk.ActionBar()
        self.btn = {}
        for key, text, style, cb, pack in (
                ("commit_sel", "commit ticked", None, self.commit_selected, "start"),
                ("commit", "commit all", "suggested-action", self.commit_all, "start"),
                ("discard", "discard", "destructive-action", self.discard, "start"),
                ("undo", "undo commit", None, self.undo, "start"),
                ("kill", "kill", "destructive-action", lambda: self.control("kill"), "end"),
                ("thaw", "thaw", None, lambda: self.control("thaw"), "end"),
                ("freeze", "freeze", None, lambda: self.control("freeze"), "end")):
            b = Gtk.Button(label=text)
            if style:
                b.get_style_context().add_class(style)
            b.connect("clicked", lambda _b, cb=cb: cb())
            (bar.pack_start if pack == "start" else bar.pack_end)(b)
            self.btn[key] = b
        box.pack_start(bar, False, False, 0)
        self._sensitize(None)
        return box

    def _textview(self):
        tv = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                          wrap_mode=Gtk.WrapMode.NONE, left_margin=8, top_margin=6)
        buf = tv.get_buffer()
        for name, color in (("add", "green"), ("del", "red"), ("hunk", "amber"),
                            ("dim", "dim"), ("amber", "amber"), ("bad", "red")):
            buf.create_tag(name, foreground=C.get(color, color))
        buf.create_tag("bold", weight=Pango.Weight.BOLD)
        return tv

    def _scrolled(self, w):
        sw = Gtk.ScrolledWindow()
        sw.add(w)
        return sw

    def _write(self, tv, lines):
        """lines: [(text, tag or None)]"""
        buf = tv.get_buffer()
        buf.set_text("")
        for text, tag in lines:
            it = buf.get_end_iter()
            if tag:
                buf.insert_with_tags_by_name(it, text + "\n", tag)
            else:
                buf.insert(it, text + "\n")

    # ------------------------------------------------------------ data
    def refresh(self):
        if not self._listing:
            self._listing = True
            ui.in_thread(lambda: ui.escrow_json("ls", "--json"), self._got_list)
        return True

    def _got_list(self, data):
        self._listing = False
        if data is None:
            self.set_status(f"cannot read sessions (is escrow installed? tried {ui.ESCROW})")
            return
        key = repr(data)
        if key != self._last_list:
            self._last_list = key
            self.sessions = {s["id"]: s for s in data}
            sel = self.current
            self.store.clear()
            for s in reversed(data):  # newest first
                n = s["changes"]
                self.store.append([s["id"], status_tag(s), s["agent"],
                                   str(n) if s["status"] in ("pending", "running") else "-",
                                   when(s["start_ns"]), " ".join(s["cmd"])])
            self.empty_hint.set_visible(not data)
            pend = sum(1 for s in data if s["status"] == "pending")
            run = sum(1 for s in data if s["running"])
            self.hb.set_subtitle(f"{pend} waiting for review" + (f", {run} running" if run else ""))
            if sel is not None:
                self.select(sel, reload=sel in self.sessions and self.sessions[sel]["running"])
        elif self.current in self.sessions and self.sessions[self.current]["running"]:
            self.load_detail(self.current)  # live view while the agent works

    def select(self, sid, reload=True):
        for row in self.store:
            if row[0] == sid:
                self.list_view.get_selection().select_iter(row.iter)
                if reload:
                    self.load_detail(sid)
                return True
        return False

    def _on_select(self, selection):
        model, it = selection.get_selected()
        if it is None:
            return
        sid = model[it][0]
        if sid != self.current:
            self.current = sid
            self._write(self.diff, [])
            self._write(self.ai, [])
            self.load_detail(sid)

    def load_detail(self, sid):
        ui.in_thread(lambda: ui.escrow_json("log", str(sid), "--json"),
                     lambda d: self._got_detail(sid, d))

    def _got_detail(self, sid, d):
        if d is None or sid != self.current:
            return
        self.detail = d
        cmd = " ".join(d["cmd"])
        self.head.set_tooltip_text(cmd)
        if len(cmd) > 110:
            cmd = cmd[:107] + "..."
        lim = d.get("limits") or {}
        self.head.set_markup(
            f"  session {d['id']}  {status_tag(d)}\n"
            f"  {span('$ ' + cmd, 'fg', True)}\n"
            f"  {span(f'profile {d['profile']} · exit {d['exit_code']} · cwd {d['cwd']} · '
                       f'mem {lim.get('memory')} cpu {lim.get('cpu')} tasks {lim.get('tasks')}', 'dim')}"
            + self._extra_head(d))
        ticked = {row[2]: row[0] for row in self.cstore}
        self.cstore.clear()
        kinds = {"A": span("A", "green", True), "M": span("M", "amber", True),
                 "D": span("D", "red", True), "R": span("R", "red", True)}
        for c in d["changes_list"]:
            risk = span("RISK: " + c["risk"], "red", True) if c["risk"] else span("ok", "dim")
            self.cstore.append([ticked.get(c["path"], not c["risk"]), kinds.get(c["kind"], c["kind"]),
                                c["path"], risk])
        if not d["changes_list"]:
            self._write(self.diff, [("no staged changes" if d["status"] in ("pending", "running")
                                     else f"session is {d['status']}: nothing staged", "dim")])
        # network: irreversible
        lines = [("already happened: discard cannot undo network traffic", "amber"), ("", None)]
        if d["network"] is None:
            lines.append(("(no network log: strace was not available)", "dim"))
        else:
            seen = {}
            for n in d["network"]:
                if n["family"] == "unix":
                    continue
                k = (n["addr"], n["port"])
                seen.setdefault(k, [n, 0])[1] += 1
            for n, cnt in seen.values():
                where = "local " if n["local"] else "REMOTE"
                lines.append((f"{n['time']}  {where}  {n['addr']}:{n['port']}  {n['result']}"
                              f"{'  x' + str(cnt) if cnt > 1 else ''}", None if n["local"] else "amber"))
            if not seen:
                lines.append(("no network connections", "dim"))
        self._write(self.net, lines)
        ev = [(f"{e.get('time', '')}  {e.get('event', ''):<14} "
               f"{e.get('detail') or ', '.join(e.get('paths', [])) or e.get('by', '')}",
               "bad" if e.get("event") in ("tripwire", "panic") else None) for e in d["events"]]
        for w in d.get("warnings") or []:
            ev.append((f"WARNING: {w}", "bad"))
        if d.get("conflicts"):
            ev.append((f"changed on disk since the session started (3-way merge at commit): "
                       f"{', '.join(d['conflicts'])}", "amber"))
        self._write(self.events, ev or [("no events", "dim")])
        tr = d.get("transcript")
        self._write(self.transcript, [(tr.rstrip("\n"), None)] if tr else [
            ("not recorded (interactive runs are recorded; or: escrow run --record -- ...)", "dim")])
        self._sensitize(d)

    def _extra_head(self, d):
        """0.6: scheduled task, last check, hidden secret variables."""
        bits = []
        if d.get("task"):
            bits.append(span(f"scheduled task {d['task']}", "amber"))
        if d.get("checks"):
            c = d["checks"][-1]
            bits.append(span(f"check passed: {c['cmd']}", "green") if c["passed"]
                        else span(f"check FAILED: {c['cmd']}", "red", True))
        if d.get("env_scrubbed"):
            bits.append(span(f"{len(d['env_scrubbed'])} secret env var(s) hidden", "dim"))
        return ("\n  " + " · ".join(bits)) if bits else ""

    def _sensitize(self, d):
        st = d["status"] if d else None
        running = bool(d and d.get("running"))
        decidable = st == "pending" and not running
        for k in ("commit", "commit_sel", "discard"):
            self.btn[k].set_sensitive(decidable)
        self.btn["undo"].set_sensitive(bool(d and d.get("undoable") and not running))
        for k in ("freeze", "thaw", "kill"):
            self.btn[k].set_sensitive(running)
        explain_on = (config.load()["desktop"].get("explain", "auto") != "off") if config else True
        self.ai_page.set_visible(explain_on)
        self.ai_button.set_sensitive(st in ("pending", "running"))

    def _toggle(self, renderer, path):
        self.cstore[path][0] = not self.cstore[path][0]

    def _on_change_select(self, selection):
        model, it = selection.get_selected()
        if it is None or self.current is None:
            return
        path, sid = model[it][2], self.current
        ui.in_thread(lambda: ui.run_escrow("diff", str(sid), path), lambda r: self._got_diff(r))

    def _got_diff(self, res):
        code, out, err = res
        lines = []
        for l in (out or err).splitlines():
            tag = None
            if l.startswith("+++") or l.startswith("---"):
                tag = "dim"
            elif l.startswith("+"):
                tag = "add"
            elif l.startswith("-"):
                tag = "del"
            elif l.startswith("@@"):
                tag = "hunk"
            elif "RISK" in l or "WARNING" in l:
                tag = "bad"
            lines.append((l, tag))
        self._write(self.diff, lines)

    def _explain(self, *_):
        sid = self.current
        self._write(self.ai, [("asking the local model... (10-30 s on a laptop CPU)", "dim")])
        self.ai_button.set_sensitive(False)

        def done(res):
            code, out, err = res
            self.ai_button.set_sensitive(True)
            if sid != self.current:
                return
            lines = [("the diff was written by the agent: this summary is ADVISORY only", "amber"),
                     ("", None)]
            for l in (out + ("\n" + err if code else "")).splitlines():
                lines.append((l, "bad" if l.strip().startswith("!") else
                               "amber" if "risk:" in l else None))
            self._write(self.ai, lines)
        ui.in_thread(lambda: ui.run_escrow("explain", str(sid), timeout=180), done)

    # ------------------------------------------------------------ actions
    def set_status(self, text):
        self.status.set_text(text)

    def ask(self, title, text, ok="ok", destructive=False):
        d = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.WARNING,
                              buttons=Gtk.ButtonsType.NONE, text=title)
        d.get_style_context().add_class("escrow-dialog")
        d.format_secondary_text(text)
        d.add_button("cancel", Gtk.ResponseType.CANCEL)
        b = d.add_button(ok, Gtk.ResponseType.OK)
        b.get_style_context().add_class("destructive-action" if destructive else "suggested-action")
        r = d.run()
        d.destroy()
        return r == Gtk.ResponseType.OK

    def act(self, args, then=None):
        if self._busy:
            return
        self._busy = True
        self.set_status("$ escrow " + " ".join(args))

        def done(res):
            self._busy = False
            code, out, err = res
            text = (out.strip().splitlines() or err.strip().splitlines() or [""])[-1]
            self.set_status(("ok: " if code == 0 else f"exit {code}: ") + text)
            if then:
                then(code, out, err)
            elif code != 0:
                self.ask(f"escrow {args[0]} failed", (err or out).strip()[-1500:], ok="close")
            self._last_list = None
            self.refresh()
            if self.current is not None:
                self.load_detail(self.current)
        ui.in_thread(lambda: ui.run_escrow(*args), done)

    def _commit(self, paths, extra=()):
        d = self.detail
        if d is None:
            return
        if d.get("tainted") and not extra and not self.ask(
                "this session is TAINTED",
                "The agent opened decoy secrets (~/.ssh, ~/.aws, ...). Discard is recommended.\n"
                "Commit anyway?", ok="commit anyway", destructive=True):
            return
        args = ["commit", str(d["id"]), *paths, "--yes", *extra]

        def then(code, out, err):
            if code == 0:
                return
            if "REFUSED" in err:
                risky = "\n".join(l.strip() for l in err.splitlines() if l.startswith("  "))
                if self.ask("the policy gate refused risky changes",
                            f"{risky}\n\nThese can run code later or give access. Commit them anyway? "
                            "The override is recorded in the ledger.", ok="accept risk and commit",
                            destructive=True):
                    self.act(args + ["--accept-risk"])
            elif "CONFLICT" in err:
                files = "\n".join(l.strip() for l in err.splitlines() if l.startswith("  "))
                d2 = Gtk.MessageDialog(transient_for=self, modal=True, buttons=Gtk.ButtonsType.NONE,
                                       message_type=Gtk.MessageType.WARNING,
                                       text="these files changed on disk since the session started")
                d2.get_style_context().add_class("escrow-dialog")
                d2.format_secondary_text(files + "\n\nNon-overlapping edits merge automatically; "
                                         "these overlap.")
                d2.add_button("cancel", Gtk.ResponseType.CANCEL)
                d2.add_button("write conflict markers", 1)
                d2.add_button("agent's copy wins", 2)
                r = d2.run()
                d2.destroy()
                if r in (1, 2):
                    self.act(args + (["--markers"] if r == 1 else ["--force"]))
            else:
                self.ask("commit failed", (err or out).strip()[-1500:], ok="close")
        self.act(args, then)

    def commit_all(self):
        self._commit([])

    def commit_selected(self):
        paths = [row[2] for row in self.cstore if row[0]]
        if not paths:
            self.set_status("tick the changes to commit first")
            return
        self._commit(paths)

    def discard(self):
        d = self.detail
        if d and self.ask(f"discard session {d['id']}?",
                          f"Throw away all {len(d['changes_list'])} staged change(s). Your real files "
                          "were never touched.", ok="discard", destructive=True):
            self.act(["discard", str(d["id"]), "--yes"])

    def undo(self):
        d = self.detail
        if not d or not self.ask(f"undo session {d['id']}'s commit?",
                                 "Puts the old files back (from the undo journal).", ok="undo"):
            return

        def then(code, out, err):
            if code != 0 and "REFUSED" in err and self.ask(
                    "files changed after the commit",
                    err.strip()[-1200:] + "\n\nUndo anyway (loses those newer edits)?",
                    ok="undo anyway", destructive=True):
                self.act(["undo", str(d["id"]), "--yes", "--force"])
        self.act(["undo", str(d["id"]), "--yes"], then)

    def control(self, action):
        if self.detail:
            self.act([action, str(self.detail["id"])])

    # ------------------------------------------------------------ windows
    def open_ledger(self):
        LedgerWindow(self).show_all()

    def open_settings(self):
        SettingsDialog(self).run_and_close()


class LedgerWindow(Gtk.Window):
    def __init__(self, parent):
        super().__init__(title="escrow ledger", transient_for=parent)
        self.get_style_context().add_class("escrow")
        ui.fit_to_screen(self, 1000, 560)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.verdict = label("  checking the hash chain...", ("big",))
        box.pack_start(self.verdict, False, False, 8)
        tv = Gtk.TextView(editable=False, monospace=True, left_margin=8)
        self.buf = tv.get_buffer()
        sw = Gtk.ScrolledWindow()
        sw.add(tv)
        box.pack_start(sw, True, True, 0)
        self.add(box)
        ui.in_thread(lambda: (ui.run_escrow("verify"), ui.run_escrow("ledger", "-n", "300")), self._got)

    def _got(self, res):
        (vc, vout, verr), (lc, lout, lerr) = res
        ctx = self.verdict.get_style_context()
        ctx.add_class("ok" if vc == 0 else "bad")
        self.verdict.set_text("  " + (vout or verr).strip())
        self.buf.set_text(lout or lerr)


class SettingsDialog(Gtk.Dialog):
    def __init__(self, parent):
        super().__init__(title="settings", transient_for=parent, modal=True)
        self.get_style_context().add_class("escrow")
        ui.fit_to_screen(self, 900, 560)
        nb = Gtk.Notebook()
        nb.append_page(ui.AppearancePanel(), Gtk.Label(label="# appearance"))
        nb.append_page(self._escrow_page(), Gtk.Label(label="# escrow"))
        self.get_content_area().pack_start(nb, True, True, 0)
        self.add_button("close", Gtk.ResponseType.CLOSE)
        if config:
            save = self.add_button("save escrow settings", Gtk.ResponseType.APPLY)
            save.get_style_context().add_class("suggested-action")
        self.show_all()

    def _escrow_page(self):
        g = Gtk.Grid(column_spacing=16, row_spacing=10, border_width=14)
        if not config:
            g.attach(label("escrow is not installed", ("bad",)), 0, 0, 1, 1)
            return g
        s = config.load()
        run, desk = s["run"], s["desktop"]
        self.profile = Gtk.ComboBoxText()
        for p in ("coding", "strict", "offline"):
            self.profile.append(p, p)
        self.profile.set_active_id(str(run.get("profile", "coding")))
        self.memory = Gtk.Entry(text=str(run.get("memory", "4G")))
        self.cpu = Gtk.Entry(text=str(run.get("cpu", "200%")))
        self.tasks = Gtk.SpinButton.new_with_range(16, 65536, 16)
        self.tasks.set_value(int(run.get("tasks", 512)))
        self.timeout = Gtk.Entry(text=str(run.get("timeout") or ""), placeholder_text="none, or 30m / 2h")
        self.notify = Gtk.Switch(active=bool(desk.get("notify", True)), halign=Gtk.Align.START)
        self.explain = Gtk.Switch(active=desk.get("explain", "auto") != "off", halign=Gtk.Align.START)
        rows = [("# defaults for agent sessions", None),
                ("profile", self.profile), ("memory limit (MemoryMax)", self.memory),
                ("cpu limit (CPUQuota)", self.cpu), ("process limit (TasksMax)", self.tasks),
                ("time limit (RuntimeMaxSec)", self.timeout),
                ("# desktop", None), ("notifications", self.notify), ("ai summary tab", self.explain)]
        for i, (text, w) in enumerate(rows):
            if w is None:
                g.attach(label(text, ("section",)), 0, i, 2, 1)
            else:
                g.attach(label(text), 0, i, 1, 1)
                g.attach(w, 1, i, 1, 1)
        g.attach(label(f"saved to {config.user_path()}\n"
                       "command-line options and per-agent files in /etc/escrow/agents.d still win.",
                       ("dim",)), 0, len(rows), 2, 1)
        return g

    def run_and_close(self):
        while self.run() == Gtk.ResponseType.APPLY:
            try:
                if self.timeout.get_text().strip():
                    config.parse_duration(self.timeout.get_text())
                path = config.save_user({
                    "run": {"profile": self.profile.get_active_id(), "memory": self.memory.get_text().strip(),
                            "cpu": self.cpu.get_text().strip(), "tasks": int(self.tasks.get_value()),
                            "timeout": self.timeout.get_text().strip()},
                    "desktop": {"notify": self.notify.get_active(),
                                "explain": "auto" if self.explain.get_active() else "off"}})
                self.get_transient_for().set_status(f"saved {path}")
                break
            except ValueError as e:
                self.get_transient_for().set_status(f"not saved: {e}")
        self.destroy()


def notify(summary, body, urgency="normal"):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "Escrow OS", "-i", ui.ICON, "-u", urgency, summary, body])
    else:
        print(f"{summary}: {body}")


class CenterApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.win = None

    def do_startup(self):
        Gtk.Application.do_startup(self)
        palette()
        ui.load_css()

    def do_command_line(self, cmdline):
        args = cmdline.get_arguments()[1:]
        if "--panic" in args:
            code, out, err = ui.run_escrow("panic")
            if "no running sessions" in out or code != 0:  # escrow-notify reports real stops
                notify("Escrow OS: panic", (out + err).replace("escrow: ", "").strip() or "done")
            return 0
        new = self.win is None
        if new:
            self.win = CenterWindow(self)
        self.win.show_all()
        if new:
            self.win.nb.set_current_page(0)
        self.win.empty_hint.set_visible(not self.win.sessions)
        self.win.present()
        if "--session" in args:
            i = args.index("--session")
            if i + 1 < len(args) and args[i + 1].isdigit():
                sid = int(args[i + 1])
                self.win.current = sid
                GLib.timeout_add(600, lambda: (self.win.select(sid), False)[1])
        return 0


if __name__ == "__main__":
    sys.exit(CenterApp().run(sys.argv))
