"""The `escrow` command line."""

import argparse
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time

from . import __version__, changes, config, explain, ledger, netlog, policy, top, undo
from .session import (CLEAN, COMMITTED, DISCARDED, PENDING, RUNNING, UNDONE, EscrowError,
                      get_session, new_session, session_ids, state_root, warn, Session)

PROFILES = {
    # name: (network, files, description)
    "coding": ("allowed, logged", "home writable (staged)",
               "normal coding agent; network allowed and logged"),
    "strict": ("allowed, logged", "only the project + agent dirs in $HOME (Landlock)",
               "like coding, but the rest of your home folder is invisible"),
    "offline": ("none (loopback only)", "home writable (staged)",
                "no network at all (private network namespace)"),
}


def _enter_path():
    pkg = os.path.dirname(os.path.abspath(__file__))
    base = os.path.dirname(pkg)
    for cand in (os.path.join(base, "escrow-enter"),
                 os.path.join(base, "libexec", "escrow-enter"),
                 "/usr/lib/escrow/escrow-enter"):
        if os.path.exists(cand):
            return cand
    raise EscrowError("escrow-enter helper not found")


def _have_user_systemd():
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return shutil.which("systemd-run") and os.path.exists(os.path.join(runtime, "bus"))


def _fmt_time(ns):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ns / 1e9)) if ns else "-"


def _session(args, root=None):
    root = root or state_root(quiet=True)
    return get_session(root, getattr(args, "id", None))


def _split_id(items):
    """`escrow commit 3 a b` / `escrow commit a b`: optional leading id."""
    if items and items[0].isdigit():
        return int(items[0]), items[1:]
    return None, items


def _events(s):
    try:
        with open(os.path.join(s.dir, "events.jsonl")) as f:
            return [json.loads(l) for l in f if l.strip()]
    except (OSError, ValueError):
        return []


def _tainted(s):
    return [e for e in _events(s) if e.get("event") == "tripwire"]


def _assessed(s, items):
    found = changes.scan(s)
    selected = changes.select(found, items)
    warnings = policy.assess(selected, s.meta.get("home") or os.path.expanduser("~"))
    return selected, warnings


def _cgroup_dir(s):
    unit = s.meta.get("cgroup")
    if not unit or not s.is_running():
        raise EscrowError(f"session {s.id} is not running (or has no cgroup)")
    cg = top.cgroup_path(unit)
    if not cg:
        raise EscrowError(f"cannot find the cgroup of {unit}")
    return cg


def _stop_after_timeout(s, proc):
    """Fallback for --timeout when systemd did not stop the session (or there is
    no cgroup): kill the whole cgroup if we have one, else the launcher."""
    cg = top.cgroup_path(s.meta["cgroup"]) if s.meta.get("cgroup") else None
    if cg:
        try:
            with open(os.path.join(cg, "cgroup.kill"), "w") as f:
                f.write("1")
            return
        except OSError:
            pass
    proc.kill()


def _append_event(s, event, **data):
    rec = {"time": time.strftime("%H:%M:%S"), "event": event, **data}
    with open(os.path.join(s.dir, "events.jsonl"), "a") as f:
        f.write(json.dumps(rec) + "\n")


# ---------------------------------------------------------------- run

def cmd_run(args):
    if os.environ.get("ESCROW_SESSION"):
        raise EscrowError(f"already inside escrow session {os.environ['ESCROW_SESSION']}; "
                          "nested sessions are not allowed")
    if os.getuid() == 0:
        raise EscrowError("run escrow as a normal user, not root")
    cmd = args.command or [os.environ.get("SHELL", "/bin/bash")]
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise EscrowError("nothing to run")
    # command line > ~/.config/escrow/escrow.toml > /etc/escrow/escrow.toml > built-in
    conf = config.load()["run"]
    for key in ("profile", "memory", "cpu", "tasks", "timeout"):
        if getattr(args, key) is None:
            setattr(args, key, conf.get(key))
    if args.profile not in PROFILES:
        raise EscrowError(f"unknown profile {args.profile!r} in the settings file "
                          f"(choose from {', '.join(sorted(PROFILES))})")
    try:
        timeout = config.parse_duration(args.timeout)
    except ValueError as e:
        raise EscrowError(str(e))
    root = state_root()
    limits = {"memory": str(args.memory), "cpu": str(args.cpu), "tasks": str(args.tasks)}
    s = new_session(root, cmd, args.profile, os.getcwd(), limits)
    s.meta["home"] = os.path.realpath(os.path.expanduser("~"))
    s.meta["shield"] = not args.no_shield
    s.meta["timeout"] = timeout

    launch = [_enter_path(), s.dir]
    strace = shutil.which("strace")
    if strace:
        launch = [strace, "-f", "--seccomp-bpf", "-qq", "-tt", "-e", "trace=connect",
                  "-e", "signal=none", "-o", s.netlog, "--"] + launch
        s.meta["netlog"] = s.netlog
    else:
        warn("strace is not installed: network connections will NOT be logged")
    if not args.no_cgroup and _have_user_systemd():
        scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                 f"--unit={s.meta['unit']}",
                 "-p", f"MemoryMax={args.memory}", "-p", "MemorySwapMax=0",
                 "-p", f"CPUQuota={args.cpu}",
                 "-p", f"TasksMax={args.tasks}"]
        if timeout:
            # runaway guard: systemd stops the whole scope when the lease runs out
            scope += ["-p", f"RuntimeMaxSec={timeout}s"]
        launch = scope + ["--"] + launch
        s.meta["cgroup"] = f"{s.meta['unit']}.scope"
    else:
        if not args.no_cgroup:
            warn("no systemd user session: running WITHOUT cgroup limits")
        s.meta["unit"] = None
    s.save()
    ledger.append(root, "session-start", session=s.id, cmd=cmd, profile=args.profile,
                  cwd=s.meta["cwd"], limits=limits, shield=s.meta["shield"], timeout=timeout)

    print(f"escrow: session {s.id} [{args.profile}] {' '.join(cmd)}", file=sys.stderr)
    print("escrow: writes are staged; nothing reaches your files until you commit", file=sys.stderr)
    if timeout:
        print(f"escrow: time limit {timeout}s (the session is stopped when it runs out)",
              file=sys.stderr)
    old = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGQUIT)}
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(launch)
        try:
            # with a cgroup, systemd enforces the limit; this wait is the fallback
            code = proc.wait(timeout=(timeout + 10) if timeout and s.meta.get("cgroup") else timeout)
        except subprocess.TimeoutExpired:
            _stop_after_timeout(s, proc)
            code = proc.wait()
    finally:
        for sig, h in old.items():
            signal.signal(sig, h)
    code = 128 - code if code < 0 else code
    timed_out = bool(timeout) and time.monotonic() - t0 >= timeout - 0.5

    pending = changes.scan(s)
    status = PENDING if pending else CLEAN
    if pending:
        changes.snapshot_bases(s, pending)  # common ancestors for a later 3-way merge
    else:
        s.remove_layers()
    trips = _tainted(s)
    panicked = any(e.get("event") == "panic" for e in _events(s))
    s.update(end_ns=time.time_ns(), exit_code=code, status=status, tainted=bool(trips),
             timed_out=timed_out, panicked=panicked)
    conns = netlog.parse(s.meta.get("netlog"))
    ledger.append(root, "session-end", session=s.id, exit_code=code,
                  changes=changes.summary(pending), tainted=bool(trips),
                  timed_out=timed_out, panicked=panicked,
                  tripwire=[p for e in trips for p in e.get("paths", [])],
                  remote_destinations=netlog.remote_count(conns),
                  netlog_sha256=ledger.file_sha256(s.netlog) if conns is not None else None)

    print(file=sys.stderr)
    if code == 125:
        print(f"escrow: session {s.id}: sandbox setup failed (see message above)", file=sys.stderr)
        return 125
    print(f"escrow: session {s.id} finished (exit {code}): {changes.summary(pending)}", file=sys.stderr)
    if timed_out:
        print(f"escrow: session {s.id} hit its {timeout}s time limit and was stopped; "
              "what it wrote so far is kept for review", file=sys.stderr)
    if panicked:
        print(f"escrow: session {s.id} was stopped by `escrow panic`", file=sys.stderr)
    if trips:
        print(f"escrow: session {s.id} is TAINTED: the agent opened decoy secrets. "
              "Discard is recommended.", file=sys.stderr)
    if conns is not None:
        print(f"escrow: {netlog.remote_count(conns)} remote destination(s) contacted "
              f"(escrow log {s.id})", file=sys.stderr)
    if pending:
        print(f"escrow: review with `escrow review {s.id}` "
              f"(or escrow diff / commit / discard {s.id})", file=sys.stderr)
    return code


# ---------------------------------------------------------------- inspect

def _info(s, n_changes=None):
    """One session as a plain dict (the --json schema)."""
    m, st = s.meta, s.status
    if n_changes is None:
        n_changes = len(changes.scan(s)) if st in (RUNNING, PENDING) else 0
    return {"id": s.id, "status": st, "running": st == RUNNING, "profile": m["profile"],
            "cmd": m["cmd"], "agent": changes.agent_name(m), "cwd": m["cwd"],
            "start_ns": m["start_ns"], "end_ns": m.get("end_ns"),
            "exit_code": m.get("exit_code"), "changes": n_changes,
            "tainted": bool(m.get("tainted")) or bool(_tainted(s)),
            "timed_out": bool(m.get("timed_out")), "panicked": bool(m.get("panicked")),
            "timeout": m.get("timeout"), "limits": m.get("limits"), "cgroup": m.get("cgroup"),
            "undoable": bool(undo.pending(s)) if st in (COMMITTED, PENDING) else False}


def _print_json(data):
    json.dump(data, sys.stdout, indent=1, ensure_ascii=False)
    print()


def cmd_ls(args):
    root = state_root(quiet=True)
    ids = session_ids(root)
    if args.json:
        _print_json([_info(Session(root, sid)) for sid in ids])
        return 0
    if args.summary:  # one line, no layer scan: for fastfetch, motd, panels
        sessions = [Session(root, sid) for sid in ids]
        sts = [(s.status, s.meta.get("tainted")) for s in sessions]
        pend = sum(1 for st, _ in sts if st == PENDING)
        run = sum(1 for st, _ in sts if st == RUNNING)
        bad = sum(1 for st, t in sts if t and st in (PENDING, RUNNING))
        parts = [f"{pend} waiting for review" if pend else "nothing waiting for review"]
        if run:
            parts.append(f"{run} running")
        if bad:
            parts.append(f"{bad} TAINTED")
        print(", ".join(parts))
        return 0
    if args.quiet:
        for sid in ids:
            print(sid)
        return 0
    if not ids:
        print("no sessions")
        return 0
    print(f"{'ID':>3}  {'STATUS':<10} {'PROFILE':<8} {'STARTED':<19}  {'CHANGES':>7}  COMMAND")
    for sid in ids:
        s = Session(root, sid)
        st = s.status
        n = len(changes.scan(s)) if st in (RUNNING, PENDING) else 0
        cmd = " ".join(s.meta["cmd"])
        flag = "!" if s.meta.get("tainted") else " "
        print(f"{sid:>3}{flag} {st:<10} {s.meta['profile']:<8} {_fmt_time(s.meta['start_ns'])}  "
              f"{n:>7}  {cmd[:60]}")
    if any(Session(root, i).meta.get("tainted") for i in ids):
        print("(! = tainted: the agent opened decoy secrets)")
    return 0


def _print_warnings(selected, warnings):
    n = len(policy.risky(selected))
    if n:
        print(changes.color(f"\n{n} change(s) flagged as risky (persistence, credentials or "
                            "config that runs code).", "1;31"))
    for w in warnings:
        print(changes.color(f"WARNING: {w}", "1;31"))


def cmd_diff(args):
    s = _session(args)
    pending, warnings = _assessed(s, args.paths)
    if not pending:
        print(f"session {s.id}: no pending changes")
        return 0
    if s.is_running():
        print(f"(session {s.id} is still running; this is a live view)\n")
    for line in changes.stat_lines(pending):
        print(line)
    print(f"\n{changes.summary(pending)}")
    _print_warnings(pending, warnings)
    if not args.stat:
        print()
        changes.print_diff(pending)
    return 0


def _log_json(s):
    pending, warnings = _assessed(s, [])
    conns = netlog.parse(s.meta.get("netlog"))
    out = _info(s, len(pending))
    out["changes_list"] = [{"kind": c.kind, "path": c.path, "type": c.ftype,
                            "note": c.note, "risk": c.risk} for c in pending]
    out["warnings"] = warnings
    out["events"] = _events(s)
    out["network"] = None if conns is None else [
        {"time": c.time, "family": c.family, "addr": c.addr, "port": c.port,
         "result": c.result, "local": c.local} for c in conns]
    out["remote_destinations"] = netlog.remote_count(conns)
    out["conflicts"] = changes.conflicts(pending, s.meta["start_ns"]) if pending else []
    return out


def cmd_log(args):
    s = _session(args)
    if args.json:
        _print_json(_log_json(s))
        return 0
    m = s.meta
    print(f"session   {s.id}  ({s.status}){'  TAINTED' if m.get('tainted') else ''}")
    print(f"command   {' '.join(m['cmd'])}")
    net, files, _ = PROFILES.get(m["profile"], ("?", "?", ""))
    print(f"profile   {m['profile']}  network: {net}; files: {files}")
    print(f"cwd       {m['cwd']}")
    print(f"started   {_fmt_time(m['start_ns'])}")
    print(f"ended     {_fmt_time(m['end_ns'])}   exit code: {m['exit_code']}")
    lim = m["limits"]
    cg = m.get("cgroup") or "none (no cgroup limits applied)"
    print(f"cgroup    {cg}  memory={lim['memory']} cpu={lim['cpu']} tasks={lim['tasks']}")
    print(f"shield    {'on (decoy secrets + tripwire)' if m.get('shield', True) else 'off'}")
    if m.get("timeout"):
        print(f"timeout   {m['timeout']}s{'  (HIT: stopped by the time limit)' if m.get('timed_out') else ''}")
    if m.get("panicked"):
        print("panic     stopped by `escrow panic`")
    print(f"layers    {s.dir}")
    ev = _events(s)
    if ev:
        print("\nevents:")
        for e in ev:
            detail = e.get("detail") or ", ".join(e.get("paths", [])) or e.get("by", "")
            print(f"  {e.get('time', '')}  {e['event']:<16} {detail}")
    print("\nnetwork (connect() calls made by the agent):")
    for line in netlog.report(netlog.parse(m.get("netlog")), include_unix=args.all):
        print("  " + line)
    return 0


# ---------------------------------------------------------------- decide

def _check_decidable(s):
    if s.is_running():
        raise EscrowError(f"session {s.id} is still running; wait for the agent to exit")
    if s.status in (COMMITTED, DISCARDED, CLEAN, UNDONE):
        raise EscrowError(f"session {s.id} is already {s.status}")


def _confirm(prompt, assume_yes):
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        raise EscrowError("not a terminal: pass --yes to confirm")
    return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def _do_commit(s, selected, force, accept_risk, markers=False):
    risky = policy.risky(selected)
    if risky and not accept_risk:
        print("escrow: REFUSED: these changes are flagged as risky:", file=sys.stderr)
        for c in risky:
            print(f"  {c.path}: {c.risk}", file=sys.stderr)
        print("escrow: nothing was committed. Commit other paths, discard, or re-run with "
              "--accept-risk after reading the diff.", file=sys.stderr)
        return 1
    try:
        done, skipped, merged = changes.apply(s, selected, force=force, markers=markers)
    except changes.Conflict as e:
        print("escrow: CONFLICT: these files changed on disk after the session started,",
              file=sys.stderr)
        print("        and could not be merged automatically:", file=sys.stderr)
        for p in e.paths:
            hint = ("  (overlapping edits; --markers writes <<<<<<< conflict markers)"
                    if p in e.mergeable else "")
            print(f"  {p}{hint}", file=sys.stderr)
        print("escrow: nothing was committed. Commit other paths, use --markers to resolve "
              "by hand, or --force to let the agent's copy win.", file=sys.stderr)
        return 1
    for p, n in merged.items():
        how = "merged cleanly (3-way)" if n == 0 else f"merged with {n} conflict(s) marked: edit it"
        print(f"escrow: {p}: {how}")
    for c in skipped:
        warn(f"skipped {c.path} ({c.note})")
    ledger.append(s.root, "commit", session=s.id, forced=force, merged=merged,
                  accepted_risks=[{"path": c.path, "risk": c.risk} for c in risky],
                  changes=[{"kind": c.kind, "path": c.path,
                            "sha256": ledger.file_sha256(c.path) if c.ftype == "file"
                            and c.kind != changes.DELETED else None} for c in done])
    remaining = changes.scan(s)
    if remaining:
        s.update(status=PENDING)
        print(f"escrow: committed {len(done)} change(s); {len(remaining)} still pending "
              f"in session {s.id}")
    else:
        s.remove_layers()
        s.update(status=COMMITTED, decided_ns=time.time_ns())
        print(f"escrow: committed {len(done)} change(s); session {s.id} is closed")
    print(f"escrow: changed your mind? `escrow undo {s.id}` puts the old files back")
    return 0


def cmd_commit(args):
    args.id, paths = _split_id(args.items)
    s = _session(args)
    _check_decidable(s)
    selected, warnings = _assessed(s, paths)
    if not selected:
        print("escrow: nothing to commit" + (" under those paths" if paths else ""))
        return 0
    for line in changes.stat_lines(selected):
        print(line)
    _print_warnings(selected, warnings)
    if s.meta.get("tainted"):
        print(changes.color(f"WARNING: session {s.id} is tainted (the agent went for your "
                            "secrets). Discard is recommended.", "1;31"))
    if not _confirm(f"Commit these {len(selected)} change(s) to the real filesystem?", args.yes):
        print("escrow: aborted")
        return 1
    return _do_commit(s, selected, args.force, args.accept_risk, args.markers)


def _do_discard(s):
    n = len(changes.scan(s))
    s.remove_layers()
    s.update(status=DISCARDED, decided_ns=time.time_ns())
    ledger.append(s.root, "discard", session=s.id, changes_dropped=n)
    print(f"escrow: discarded session {s.id}; your files were never touched")
    return 0


def cmd_discard(args):
    s = _session(args)
    _check_decidable(s)
    n = len(changes.scan(s))
    if not _confirm(f"Throw away all {n} staged change(s) of session {s.id}?", args.yes):
        print("escrow: aborted")
        return 1
    return _do_discard(s)


def cmd_review(args):
    s = _session(args)
    _check_decidable(s)
    if args.explain:
        _explain(s)
        print()
    pending, warnings = _assessed(s, [])
    conns = netlog.parse(s.meta.get("netlog"))
    print(f"Session {s.id}: {' '.join(s.meta['cmd'])}  (exit {s.meta['exit_code']})\n")
    trips = _tainted(s)
    if trips:
        paths = sorted({p for e in trips for p in e.get("paths", [])})
        print(changes.color("TAINTED: the agent opened decoy secrets: " + ", ".join(paths), "1;41;97"))
        print("Discard is recommended.\n")
    print("Staged file changes (reversible: nothing has been written yet):")
    for line in changes.stat_lines(pending) or ["none"]:
        print("  " + line)
    print(f"  {changes.summary(pending)}")
    _print_warnings(pending, warnings)
    print("\nNetwork activity (IRREVERSIBLE: this already happened; Discard cannot undo it):")
    for line in netlog.report(conns):
        print("  " + line)
    print()
    if not sys.stdin.isatty():
        print(f"Decide with: escrow commit {s.id} [paths] --yes   or   escrow discard {s.id} --yes")
        return 0
    while True:
        ans = input("[c]ommit all, [d]iscard all, [v]iew full diff, [q]uit (decide later): ").strip().lower()
        if ans in ("v", "view"):
            changes.print_diff(pending)
        elif ans in ("c", "commit"):
            accept = False
            if policy.risky(pending):
                accept = input("Risky changes included. Type 'accept risk' to commit them anyway: "
                               ).strip().lower() == "accept risk"
                if not accept:
                    print("escrow: not committed")
                    continue
            return _do_commit(s, pending, force=False, accept_risk=accept)
        elif ans in ("d", "discard"):
            return _do_discard(s)
        elif ans in ("q", "quit", ""):
            print(f"escrow: session {s.id} stays pending")
            return 0


UNDO_VERB = {"remove": "delete (the commit created it)",
             "rmdir": "delete dir if empty (the commit created it)",
             "restore": "put back the original", "chmod": "put back the old mode"}


def cmd_undo(args):
    s = _session(args)
    if s.is_running():
        raise EscrowError(f"session {s.id} is still running")
    journals = undo.pending(s)
    if not journals:
        why = {COMMITTED: "it was committed without an undo journal",
               UNDONE: "it was already undone"}.get(s.status, f"it is {s.status}, nothing was committed")
        raise EscrowError(f"session {s.id} has nothing to undo ({why})")
    entries = [e for _, data in journals for e in data["entries"]]
    print(f"Undo {len(journals)} commit(s) of session {s.id}:")
    for e in sorted(entries, key=lambda e: e["path"]):
        lost = "   ! NO BACKUP: cannot be undone" if e.get("lost") else ""
        print(f"  {e['path']}: {UNDO_VERB[e['action']]}{lost}")
    if not _confirm(f"Undo these {len(entries)} change(s) on the real filesystem?", args.yes):
        print("escrow: aborted")
        return 1
    try:
        res = undo.revert(s, force=args.force)
    except undo.Conflict as e:
        print("escrow: REFUSED: these paths changed after the commit, so undoing would "
              "destroy those newer edits:", file=sys.stderr)
        for p in e.paths:
            print(f"  {p}", file=sys.stderr)
        print("escrow: nothing was undone. Re-run with --force to put the old files back anyway.",
              file=sys.stderr)
        return 1
    ledger.append(s.root, "undo", session=s.id, commits=res["commits"], forced=args.force,
                  restored=res["restored"], removed=res["removed"],
                  kept=res["kept"], lost=res["lost"])
    if s.status == COMMITTED:
        s.update(status=UNDONE, decided_ns=time.time_ns())
    print(f"escrow: undid session {s.id}: {res['restored']} restored, {res['removed']} removed")
    for p in res["kept"]:
        warn(f"kept {p}: the commit created it, but it has new files in it now")
    for p in res["lost"]:
        warn(f"could not restore {p}: it had no backup")
    return 0


# ---------------------------------------------------------------- explain

def _explain(s):
    """Print the local model's advisory summary of a session."""
    pending, warnings = _assessed(s, [])
    verified = [f"RISKY change {c.path}: {c.risk}" for c in policy.risky(pending)] + warnings
    trips = sorted({p for e in _tainted(s) for p in e.get("paths", [])})
    if trips:
        verified.append("TRIPWIRE: the agent opened decoy secret files " + ", ".join(trips))
    conflicts = changes.conflicts(pending, s.meta["start_ns"])
    if conflicts:
        verified.append(f"{len(conflicts)} file(s) changed on disk since the session started")
    conns = netlog.parse(s.meta.get("netlog"))
    net = netlog.report(conns)
    buf = io.StringIO()
    changes.print_diff(pending, out=buf)
    stat = [l for l in changes.stat_lines(pending)]
    prompt = explain.build_prompt(s.meta, stat, buf.getvalue(), verified, net)
    print("Asking the local model (advisory only; the diff was written by the agent and may "
          "try to manipulate the summary)...", file=sys.stderr)
    try:
        data, url, model = explain.explain(prompt)
    except explain.ExplainError as e:
        print(f"escrow: explain: {e}", file=sys.stderr)
        return 1
    risk_color = {"low": "32", "medium": "33", "high": "1;31"}.get(data.get("risk"), "")
    print(f"\nAI summary ({model} at {url}; advisory):")
    print(f"  {data.get('summary', '').strip()}")
    print(f"  risk: {changes.color(str(data.get('risk', '?')).upper(), risk_color)}"
          f"   suggestion: {data.get('recommendation', '?')}")
    for c in data.get("concerns") or []:
        print(f"  - {c}")
    if verified:
        print("\nVerified by escrow (not by the model):")
        for v in verified:
            print(changes.color(f"  ! {v}", "1;31"))
    return 0


def cmd_explain(args):
    s = _session(args)
    if s.status not in (PENDING, RUNNING):
        raise EscrowError(f"session {s.id} is {s.status}: nothing to explain")
    return _explain(s)


# ---------------------------------------------------------------- control

def cmd_control(args):
    """freeze / thaw / kill a running session through its cgroup."""
    s = _session(args)
    cg = _cgroup_dir(s)
    target, value = {"freeze": ("cgroup.freeze", "1"), "thaw": ("cgroup.freeze", "0"),
                     "kill": ("cgroup.kill", "1")}[args.action]
    with open(os.path.join(cg, target), "w") as f:
        f.write(value)
    ledger.append(s.root, args.action, session=s.id)
    print(f"escrow: session {s.id}: {args.action} done ({target})")
    return 0


def cmd_panic(args):
    """Stop every running session at once: freeze (so nothing can react), then kill.
    Staged changes are kept for review; nothing is committed or discarded."""
    root = state_root(quiet=True)
    stopped, skipped = [], []
    for sid in session_ids(root):
        s = Session(root, sid)
        if not s.is_running():
            continue
        cg = top.cgroup_path(s.meta["cgroup"]) if s.meta.get("cgroup") else None
        if not cg:
            skipped.append(sid)
            continue
        for target in ("cgroup.freeze", "cgroup.kill"):
            try:
                with open(os.path.join(cg, target), "w") as f:
                    f.write("1")
            except OSError as e:
                warn(f"session {sid}: {target}: {e.strerror}")
        try:
            _append_event(s, "panic", detail="stopped by escrow panic")
        except OSError:
            pass
        stopped.append(sid)
    ledger.append(root, "panic", sessions=stopped, not_stopped=skipped)
    if not stopped and not skipped:
        print("escrow: panic: no running sessions")
    for sid in stopped:
        print(f"escrow: panic: session {sid} frozen and killed (its staged changes are kept)")
    for sid in skipped:
        warn(f"session {sid} has no cgroup (started without systemd), so panic cannot stop it")
    return 1 if skipped else 0


def _blame_ledger(root, path):
    """Newest commit record that wrote `path`, plus whether a later undo reverted it."""
    hit, undone = None, False
    for r in ledger.records(root):
        if r.get("event") == "undo" and hit and r.get("session") == hit[0].get("session"):
            undone = True
        elif r.get("event") == "commit":
            for c in r.get("changes") or []:
                if c.get("path") == path:
                    hit, undone = (r, c), False
    return hit, undone


def cmd_blame(args):
    """Which agent session wrote this file?"""
    root = state_root(quiet=True)
    path = os.path.abspath(args.path)
    if not os.path.lexists(path):
        raise EscrowError(f"{args.path}: no such file")
    prov = changes.read_provenance(path)
    (hit, undone) = _blame_ledger(root, path)
    if hit is None and path != os.path.realpath(path):
        (hit, undone) = _blame_ledger(root, os.path.realpath(path))
    sha = ledger.file_sha256(path)
    if not hit and not prov:
        print(f"{path}: not written by an agent session (none recorded in the ledger)")
        return 1
    rec, ch = hit if hit else (None, None)
    sid = rec.get("session") if rec else prov["session"]
    agent, cmd = (prov or {}).get("agent"), None
    if sid in session_ids(root):
        m = Session(root, sid).meta
        agent, cmd = agent or changes.agent_name(m), " ".join(m["cmd"])
    print(path)
    print(f"  written by  session {sid} ({agent or '?'})"
          f"{' at ' + rec['time'] if rec else ''}")
    if cmd:
        print(f"  command     {cmd}")
    if ch is not None:
        if undone:
            state = "that commit was UNDONE since"
        elif ch.get("sha256") and ch["sha256"] == sha:
            state = "unchanged since that commit (sha256 matches the ledger)"
        else:
            state = "edited again after that commit (sha256 differs from the ledger)"
        print(f"  content     {state}")
    src = []
    if prov:
        ok = "" if (rec is None or prov["session"] == sid) else " (DISAGREES with the ledger)"
        src.append(f"xattrs user.escrow.*{ok}")
    if rec:
        src.append(f"ledger record #{rec['seq']}")
    print(f"  source      {' + '.join(src)}")
    return 0


def cmd_top(args):
    return top.run(state_root(quiet=True), args.interval, args.once)


def cmd_ledger(args):
    root = state_root(quiet=True)
    recs = ledger.records(root)
    if args.session is not None:
        recs = [r for r in recs if r.get("session") == args.session]
    for r in recs[-args.n:] if args.n else recs:
        extra = {k: v for k, v in r.items() if k not in ("seq", "time", "event", "session", "prev", "hash")}
        detail = json.dumps(extra, ensure_ascii=False)
        if len(detail) > 140 and not args.full:
            detail = detail[:137] + "..."
        print(f"{r['seq']:>4}  {r['time']}  {r['event']:<14} s{r.get('session', '-')}  {detail}")
    return 0


def cmd_verify(args):
    ok, n, info = ledger.verify(state_root(quiet=True))
    if ok:
        print(f"ledger OK: {n} record(s), chain intact. Head: {info}")
        return 0
    print(f"ledger BROKEN after {n} valid record(s): {info}")
    return 1


# ---------------------------------------------------------------- main

def build_parser():
    p = argparse.ArgumentParser(
        prog="escrow",
        description="Run AI agents as reversible transactions: every write is staged "
                    "on a copy-on-write layer until you review and commit it.")
    p.add_argument("--version", action="version", version=f"escrow {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    r = sub.add_parser("run", help="run a command (an agent) inside a new session")
    # defaults (None) come from the settings files: see config.py
    r.add_argument("--profile", choices=sorted(PROFILES), default=None,
                   help="coding: network logged; strict: also hide the rest of $HOME; "
                        "offline: no network (default: coding)")
    r.add_argument("--memory", default=None, help="cgroup MemoryMax (default 4G)")
    r.add_argument("--cpu", default=None, help="cgroup CPUQuota (default 200%%)")
    r.add_argument("--tasks", type=int, default=None, help="cgroup TasksMax (default 512)")
    r.add_argument("--timeout", default=None, metavar="DURATION",
                   help="stop the session after this long, e.g. 90s, 10m, 1h "
                        "(systemd RuntimeMaxSec; its changes are kept for review)")
    r.add_argument("--no-cgroup", action="store_true", help="do not apply cgroup limits")
    r.add_argument("--no-shield", action="store_true",
                   help="let the agent see your real ~/.ssh, ~/.aws, ... (no decoys)")
    r.add_argument("command", nargs=argparse.REMAINDER, help="-- command [args...] (default: $SHELL)")
    r.set_defaults(func=cmd_run)

    ls = sub.add_parser("ls", help="list sessions")
    ls.add_argument("-q", "--quiet", action="store_true", help="only print session ids")
    ls.add_argument("--json", action="store_true", help="machine-readable output")
    ls.add_argument("--summary", action="store_true", help="one line: how many wait for review")
    ls.set_defaults(func=cmd_ls)

    d = sub.add_parser("diff", help="show staged changes (risky ones are flagged)")
    d.add_argument("id", nargs="?", type=int)
    d.add_argument("paths", nargs="*")
    d.add_argument("--stat", action="store_true", help="only the list of changed paths")
    d.set_defaults(func=cmd_diff)

    l = sub.add_parser("log", help="show session details, events and network activity")
    l.add_argument("id", nargs="?", type=int)
    l.add_argument("--all", action="store_true", help="include unix-socket connections")
    l.add_argument("--json", action="store_true",
                   help="machine-readable: details, changes with risk flags, events, network")
    l.set_defaults(func=cmd_log)

    v = sub.add_parser("review", help="review a session and decide: commit or discard")
    v.add_argument("id", nargs="?", type=int)
    v.add_argument("--explain", action="store_true", help="first show a local AI summary")
    v.set_defaults(func=cmd_review)

    e = sub.add_parser("explain", help="plain-English summary of a session by a local LLM (advisory)")
    e.add_argument("id", nargs="?", type=int)
    e.set_defaults(func=cmd_explain)

    t = sub.add_parser("top", help="live view of running sessions (cgroup CPU, memory, tasks, PSI)")
    t.add_argument("-i", "--interval", type=float, default=2.0, help="seconds between refreshes")
    t.add_argument("--once", action="store_true", help="print one snapshot and exit")
    t.set_defaults(func=cmd_top)

    c = sub.add_parser("commit", help="apply staged changes (all, or only some paths)")
    c.add_argument("items", nargs="*", metavar="[ID] [PATH ...]")
    c.add_argument("--force", action="store_true", help="overwrite files changed since the session started")
    c.add_argument("--accept-risk", action="store_true", help="also commit changes flagged as risky")
    c.add_argument("--markers", action="store_true",
                   help="on overlapping edits, write the 3-way merge with conflict markers")
    c.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    c.set_defaults(func=cmd_commit)

    x = sub.add_parser("discard", help="throw away all staged changes of a session")
    x.add_argument("id", nargs="?", type=int)
    x.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    x.set_defaults(func=cmd_discard)

    u = sub.add_parser("undo", help="roll back a committed session (puts the old files back)")
    u.add_argument("id", nargs="?", type=int)
    u.add_argument("--force", action="store_true",
                   help="also undo paths that were changed again after the commit")
    u.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    u.set_defaults(func=cmd_undo)

    for action, text in (("freeze", "pause every process of a running session (cgroup.freeze)"),
                         ("thaw", "resume a frozen session"),
                         ("kill", "kill every process of a running session (cgroup.kill)")):
        a = sub.add_parser(action, help=text)
        a.add_argument("id", nargs="?", type=int)
        a.set_defaults(func=cmd_control, action=action)

    sub.add_parser("panic", help="freeze and kill EVERY running session now "
                                 "(staged changes are kept)").set_defaults(func=cmd_panic)

    b = sub.add_parser("blame", help="which agent session wrote this file? (xattrs + ledger)")
    b.add_argument("path")
    b.set_defaults(func=cmd_blame)

    g = sub.add_parser("ledger", help="show the hash-chained audit ledger")
    g.add_argument("--session", type=int, help="only records of this session")
    g.add_argument("-n", type=int, default=0, help="only the last N records")
    g.add_argument("--full", action="store_true", help="do not shorten long records")
    g.set_defaults(func=cmd_ledger)

    sub.add_parser("verify", help="check the ledger's hash chain").set_defaults(func=cmd_verify)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except EscrowError as e:
        print(f"escrow: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130
