#!/usr/bin/env python3
"""escrow-notify: desktop notifications for agent sessions (started from xdg autostart).

It polls this user's session directory every 2 s (no daemon, no privileges)
and notifies through the desktop's notification service (D-Bus, via notify-send):

  * an agent finished and left changes  -> "claude finished: 12 changes waiting for review"
  * the tripwire fired (decoy secrets)   -> critical: "session 7 read ~/.ssh/id_rsa: frozen"
  * a session hit its time limit         -> "session 7 hit its 30m limit"
  * escrow panic stopped sessions        -> "panic: sessions 3, 4 stopped"

Clicking "review" opens Escrow Center on that session. Turn it off in
Escrow Center > Settings (or [desktop] notify = false in ~/.config/escrow/escrow.toml).
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.realpath(__file__))
for cand in (os.path.join(os.path.dirname(HERE), "core"), "/usr/lib/escrow"):
    if os.path.isdir(os.path.join(cand, "escrow")):
        sys.path.insert(0, cand)
        break
from escrow import changes, config, session  # noqa: E402

POLL = 2.0
CENTER = shutil.which("escrow-center") or os.path.join(HERE, "escrow_center.py")


def notify(summary, body, sid=None, urgency="normal"):
    if not shutil.which("notify-send"):
        print(f"[{urgency}] {summary}: {body}", flush=True)
        return

    def worker():
        cmd = ["notify-send", "-a", "Escrow OS", "-i", "escrow-os", "-u", urgency, summary, body]
        if sid is not None:
            cmd[1:1] = ["--action=review=review in escrow center", "--wait"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired):
            return
        if sid is not None and r.stdout.strip() == "review":
            subprocess.Popen([CENTER, "--session", str(sid)], start_new_session=True)
    threading.Thread(target=worker, daemon=True).start()


def read_meta(root, sid):
    try:
        with open(os.path.join(root, str(sid), "meta.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def read_events(root, sid):
    try:
        with open(os.path.join(root, str(sid), "events.jsonl")) as f:
            return [json.loads(l) for l in f if l.strip()]
    except (OSError, ValueError):
        return []


class Watcher:
    def __init__(self, root):
        self.root = root
        self.status = {}     # sid -> last seen status
        self.nevents = {}    # sid -> events already seen
        self.first = True

    def poll(self):
        enabled = config.load()["desktop"].get("notify", True)
        panicked = []
        for sid in session.session_ids(self.root):
            m = read_meta(self.root, sid)
            if m is None or m.get("check_of"):  # throwaway check sessions: not news
                continue
            st = m.get("status")
            ev = read_events(self.root, sid)
            old_st, old_n = self.status.get(sid), self.nevents.get(sid, 0)
            self.status[sid], self.nevents[sid] = st, len(ev)
            if self.first or not enabled:
                continue
            agent = changes.agent_name(m)
            for e in ev[old_n:]:
                if e.get("event") == "tripwire":
                    paths = ", ".join(p.replace(m.get("home", "~"), "~", 1) for p in e.get("paths", []))
                    notify(f"TRIPWIRE: session {sid} ({agent})",
                           f"opened decoy secrets: {paths}\nthe agent was stopped; discard is recommended",
                           sid, "critical")
                elif e.get("event") == "panic":
                    panicked.append(sid)
            # old_st None: a session that started and ended between two polls
            if old_st in ("running", None) and st != "running":
                if m.get("timed_out"):
                    notify(f"session {sid} ({agent}) hit its time limit",
                           f"stopped after {m.get('timeout')} s; what it wrote is kept for review", sid)
                elif st == "pending" and not m.get("tainted") and sid not in panicked:
                    n = len(changes.scan(session.Session(self.root, sid)))
                    if m.get("task"):  # the review inbox for unattended agents
                        notify(f"scheduled task {m['task']} finished",
                               f"{n} change(s) waiting for review (session {sid})", sid)
                    else:
                        notify(f"{agent} finished", f"{n} change(s) waiting for review (session {sid})", sid)
        if panicked:
            notify("Escrow OS: PANIC", f"stopped session(s) {', '.join(map(str, panicked))}; "
                   "their staged changes are kept", None, "critical")
        self.first = False


def main():
    try:
        root = session.state_root(create=False, quiet=True)
    except session.EscrowError as e:
        print(f"escrow-notify: {e}", file=sys.stderr)
        return 1
    w = Watcher(root)
    while True:
        try:
            w.poll()
        except Exception as e:  # keep running: a notifier must not die on one bad file
            print(f"escrow-notify: {e}", file=sys.stderr)
        time.sleep(POLL)


if __name__ == "__main__":
    sys.exit(main())
