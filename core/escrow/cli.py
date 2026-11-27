"""The `escrow` command line."""

import argparse
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time

from . import (__version__, changes, config, envscrub, explain, ledger, netlog, policy, record,
               shim, tasks, top, undo)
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
    sid = getattr(args, "id", None)
    if sid is None:  # newest session, but never a throwaway check session
        ids = _visible_ids(root)
        sid = ids[-1] if ids else None
    return get_session(root, sid)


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

RUN_DEFAULTS = {"profile": None, "memory": None, "cpu": None, "tasks": None, "timeout": None,
                "no_cgroup": False, "no_shield": False, "keep_env": None, "no_env_scrub": False,
                "record": False, "no_record": False, "task": None, "command": []}


def _run_args(**kw):
    """A run Namespace with the same defaults as `escrow run` (for ask, task, check, race)."""
    return argparse.Namespace(**dict(RUN_DEFAULTS, **kw))


def _refuse_nesting():
    if os.environ.get("ESCROW_SESSION"):
        raise EscrowError(f"already inside escrow session {os.environ['ESCROW_SESSION']}; "
                          "nested sessions are not allowed")
    if os.getuid() == 0:
        raise EscrowError("run escrow as a normal user, not root")


def _prepare(args, cmd, cwd=None, parent=None, record_ok=True):
    """Create a session for `cmd` and build its launch command.

    Returns (session, launch argv, environment, timeout). `parent` makes it a
    check session stacked on that session's staged layer (see `escrow check`)."""
    _refuse_nesting()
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
    s = new_session(root, cmd, args.profile, cwd or os.getcwd(), limits)
    s.meta["home"] = os.path.realpath(os.path.expanduser("~"))
    s.meta["shield"] = not args.no_shield
    s.meta["timeout"] = timeout
    if args.task:
        s.meta["task"] = args.task
    if parent is not None:
        s.meta["check_of"] = parent.id
        s.meta["parent_upper"] = parent.upper

    # environment scrub: secrets in the environment never reach the agent
    env = dict(os.environ)
    if not args.no_env_scrub:
        keep = list(args.keep_env or []) + list(conf.get("keep_env") or [])
        keep += list(shim.load_agent(os.path.basename(cmd[0])).get("keep_env") or [])
        env, removed = envscrub.scrub(env, keep)
        s.meta["env_scrubbed"] = removed

    launch = [_enter_path(), s.dir]
    strace = shutil.which("strace")
    if strace:
        launch = [strace, "-f", "--seccomp-bpf", "-qq", "-tt", "-e", "trace=connect",
                  "-e", "signal=none", "-o", s.netlog, "--"] + launch
        s.meta["netlog"] = s.netlog
    elif parent is None:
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
        if not args.no_cgroup and parent is None:
            warn("no systemd user session: running WITHOUT cgroup limits")
        s.meta["unit"] = None
    # terminal recording: `script` sits outside the namespaces and the scope
    if record_ok and record.wanted(conf.get("record", "auto"), args.record, args.no_record,
                                   sys.stdin.isatty() and sys.stdout.isatty()):
        launch = record.wrap(launch, s.dir)
        s.meta["recorded"] = True
    s.save()
    if parent is None:
        ledger.append(root, "session-start", session=s.id, cmd=cmd, profile=args.profile,
                      cwd=s.meta["cwd"], limits=limits, shield=s.meta["shield"], timeout=timeout,
                      **({"task": args.task} if args.task else {}),
                      env_scrubbed=s.meta.get("env_scrubbed"))
    return s, launch, env, timeout


def _wait(s, proc, timeout):
    try:
        # with a cgroup, systemd enforces the limit; this wait is the fallback
        code = proc.wait(timeout=(timeout + 10) if timeout and s.meta.get("cgroup") else timeout)
    except subprocess.TimeoutExpired:
        _stop_after_timeout(s, proc)
        code = proc.wait()
    return 128 - code if code < 0 else code


def _finish(s, code, elapsed, timeout, quiet=False):
    """Record the end of a session; print the summary unless quiet. Returns the
    pending changes."""
    timed_out = bool(timeout) and elapsed >= timeout - 0.5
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
    ts, _ = record.paths(s.dir)
    ledger.append(s.root, "session-end", session=s.id, exit_code=code,
                  changes=changes.summary(pending), tainted=bool(trips),
                  timed_out=timed_out, panicked=panicked,
                  tripwire=[p for e in trips for p in e.get("paths", [])],
                  remote_destinations=netlog.remote_count(conns),
                  netlog_sha256=ledger.file_sha256(s.netlog) if conns is not None else None,
                  typescript_sha256=ledger.file_sha256(ts) if s.meta.get("recorded") else None)
    if quiet:
        return pending
    print(file=sys.stderr)
    if code == 125:
        print(f"escrow: session {s.id}: sandbox setup failed (see message above)", file=sys.stderr)
        return pending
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
    if s.meta.get("recorded"):
        print(f"escrow: terminal recorded: `escrow replay {s.id}`", file=sys.stderr)
    if pending:
        print(f"escrow: review with `escrow review {s.id}` "
              f"(or escrow diff / commit / discard {s.id})", file=sys.stderr)
    return pending


class _JobSignalsIgnored:
    """^C and ^\\ go to the agent (same terminal), not to escrow."""

    def __enter__(self):
        self.old = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGQUIT)}

    def __exit__(self, *exc):
        for sig, h in self.old.items():
            signal.signal(sig, h)


def _run(args):
    """`escrow run`; returns (exit code, session)."""
    cmd = args.command or [os.environ.get("SHELL", "/bin/bash")]
    s, launch, env, timeout = _prepare(args, cmd)
    print(f"escrow: session {s.id} [{args.profile}] {' '.join(s.meta['cmd'])}", file=sys.stderr)
    print("escrow: writes are staged; nothing reaches your files until you commit", file=sys.stderr)
    removed = s.meta.get("env_scrubbed")
    if removed:
        print(f"escrow: hid {len(removed)} secret environment variable(s) from the agent: "
              f"{', '.join(removed)} (--keep-env NAME to pass one)", file=sys.stderr)
    if timeout:
        print(f"escrow: time limit {timeout}s (the session is stopped when it runs out)",
              file=sys.stderr)
    t0 = time.monotonic()
    with _JobSignalsIgnored():
        code = _wait(s, subprocess.Popen(launch, env=env), timeout)
    _finish(s, code, time.monotonic() - t0, timeout)
    return code, s


def cmd_run(args):
    return _run(args)[0]


# ---------------------------------------------------------------- check

def _check(parent, cmd, profile="offline", timeout=None, out=None):
    """Run `sh -c cmd` on the staged result of `parent` in a throwaway child
    session. Returns the exit code (0 = passed). The parent is not modified,
    apart from the check result recorded in its meta, events and ledger."""
    if parent.is_running():
        raise EscrowError(f"session {parent.id} is still running; check it when it has finished")
    if parent.status != PENDING:
        raise EscrowError(f"session {parent.id} is {parent.status}: nothing staged to check")
    args = _run_args(profile=profile, timeout=timeout, no_record=True)
    child, launch, env, timeout = _prepare(args, ["sh", "-c", cmd], cwd=parent.meta["cwd"],
                                           parent=parent, record_ok=False)
    with _JobSignalsIgnored():
        proc = subprocess.Popen(launch, env=env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=out)
        code = _wait(child, proc, timeout)
    child.remove_layers()  # the check's own writes (caches, build output) are thrown away
    child.update(end_ns=time.time_ns(), exit_code=code, status=DISCARDED)
    rec = {"cmd": cmd, "exit_code": code, "passed": code == 0,
           "time": time.strftime("%Y-%m-%d %H:%M:%S"), "session": child.id}
    parent.update(checks=(parent.meta.get("checks") or []) + [rec])
    _append_event(parent, "check", detail=f"{'PASSED' if code == 0 else f'FAILED (exit {code})'}: {cmd}")
    ledger.append(parent.root, "check", session=parent.id, check_session=child.id, cmd=cmd,
                  exit_code=code, passed=code == 0)
    return code


def _check_items(items):
    """[ID] [--] CMD... -> (id or None, command string)."""
    sid, rest = _split_id(items)
    if rest and rest[0] == "--":
        rest = rest[1:]
    if not rest:
        raise EscrowError("what should the check run? e.g. escrow check -- make test")
    return sid, rest[0] if len(rest) == 1 else shlex.join(rest)


def cmd_check(args):
    args.id, cmd = _check_items(args.items)
    s = _session(args)
    print(f"escrow: checking session {s.id} with: {cmd}  "
          f"(on the staged result, in a throwaway {args.profile} session)", file=sys.stderr)
    code = _check(s, cmd, args.profile, args.timeout)
    if code == 0:
        print(changes.color(f"escrow: check PASSED for session {s.id}", "1;32"))
        return 0
    print(changes.color(f"escrow: check FAILED for session {s.id} (exit {code})", "1;31"))
    return 1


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
            "undoable": bool(undo.pending(s)) if st in (COMMITTED, PENDING) else False,
            "task": m.get("task"), "check_of": m.get("check_of"),
            "checks": m.get("checks") or [], "env_scrubbed": m.get("env_scrubbed") or [],
            "recorded": bool(m.get("recorded"))}


def _visible_ids(root, show_all=False):
    """Session ids for listings: throwaway check sessions are hidden."""
    ids = session_ids(root)
    if show_all:
        return ids
    return [i for i in ids if not Session(root, i).meta.get("check_of")]


def _label(m):
    """The command column: the command, marked with its task and last check."""
    out = " ".join(m["cmd"])
    if m.get("task"):
        out = f"[task {m['task']}] {out}"
    if m.get("check_of"):
        out = f"[check of {m['check_of']}] {out}"
    if m.get("checks"):
        out = f"[check {'ok' if m['checks'][-1]['passed'] else 'FAILED'}] {out}"
    return out


def _print_json(data):
    json.dump(data, sys.stdout, indent=1, ensure_ascii=False)
    print()


def cmd_ls(args):
    root = state_root(quiet=True)
    ids = _visible_ids(root, args.all)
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
        cmd = _label(s.meta)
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
    out["transcript"] = record.text(s.dir, limit=200_000) if s.meta.get("recorded") else None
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
    if m.get("task"):
        print(f"task      started by the scheduled task {m['task']!r} (escrow task ls)")
    if m.get("check_of"):
        print(f"check of  session {m['check_of']} (throwaway check session)")
    if m.get("env_scrubbed") is not None:
        hidden = ", ".join(m["env_scrubbed"]) or "none found"
        print(f"env       secret variables hidden from the agent: {hidden}")
    for c in m.get("checks") or []:
        res = "PASSED" if c["passed"] else f"FAILED (exit {c['exit_code']})"
        print(f"check     {c['time']}  {res}  {c['cmd']}")
    if m.get("recorded"):
        print(f"recorded  terminal output saved: escrow replay {s.id}")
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
    if args.check:
        print(f"escrow: checking the staged result first: {args.check}", file=sys.stderr)
        code = _check(s, args.check)
        if code != 0:
            print(f"escrow: REFUSED: the check failed (exit {code}); nothing was committed. "
                  f"See `escrow log {s.id}`.", file=sys.stderr)
            return 1
        print(changes.color("escrow: check PASSED", "1;32"))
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


# ---------------------------------------------------------------- ask

def cmd_ask(args):
    """Natural-language shell: the local model proposes ONE command, which runs
    inside a staged session and is then reviewed like any agent's work."""
    _refuse_nesting()
    request = " ".join(args.request).strip()
    if not request:
        raise EscrowError('what should be done? e.g. escrow ask "make a file hello.txt that says hello"')
    print("Asking the local model for a command...", file=sys.stderr)
    try:
        data, url, model = explain.ask(request, os.getcwd())
    except explain.ExplainError as e:
        print(f"escrow: ask: {e}", file=sys.stderr)
        return 1
    cmd = data["command"]
    risk = str(data.get("risk") or "?")
    color = {"low": "32", "medium": "33", "high": "1;31"}.get(risk, "")
    print(f"\nProposed command ({model}; advisory, written by the model):")
    print(f"  {changes.color(cmd, '1')}")
    if data.get("explanation"):
        print(f"  {str(data['explanation']).strip()}")
    print(f"  risk (the model's guess): {changes.color(risk.upper(), color)}")
    if args.dry:
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            raise EscrowError("not a terminal: pass --yes to run it (it still runs staged)")
        if input("\nRun it inside a staged session? [Y/n] ").strip().lower() not in ("", "y", "yes"):
            print("escrow: not run")
            return 1
    sys.stdout.flush()
    print(file=sys.stderr)
    code, s = _run(_run_args(profile=args.profile, command=["sh", "-c", cmd]))
    if s.status == PENDING:
        print()
        cmd_review(argparse.Namespace(id=s.id, explain=False))
    return code


# ---------------------------------------------------------------- replay

def cmd_replay(args):
    s = _session(args)
    if not s.meta.get("recorded") or not os.path.exists(record.paths(s.dir)[0]):
        raise EscrowError(f"session {s.id} was not recorded "
                          "(interactive runs are recorded; or use: escrow run --record -- ...)")
    if args.text or not sys.stdout.isatty():
        sys.stdout.write(record.text(s.dir) or "")
        return 0
    print(f"escrow: replaying session {s.id} at {args.speed}x (what the agent showed on screen)",
          file=sys.stderr)
    code = record.replay(s.dir, args.speed)
    print(file=sys.stderr)
    return code


# ---------------------------------------------------------------- task

def _fmt_secs(n):
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if n % size == 0:
            return f"{n // size}{unit}"
    return f"{n}s"


def _schedule(t):
    return f"every {_fmt_secs(t['every'])}" if t.get("every") else f"at {t['at']}"


def cmd_task(args):
    root = state_root(quiet=True)
    if args.task_action == "add":
        _refuse_nesting()  # an agent must not schedule itself
        name = args.name
        if not tasks.NAME_RE.match(name):
            raise EscrowError("task names use letters, digits, '-' and '_' (max 41)")
        if tasks.load(root, name):
            raise EscrowError(f"task {name!r} already exists (escrow task rm {name} first)")
        cmd = _task_command(args)
        if bool(args.every) == bool(args.at):
            raise EscrowError("say when: --every DURATION (e.g. 1h, 1d) or --at CALENDAR (e.g. 03:00)")
        if not cmd:
            raise EscrowError("what should the task run? escrow task add NAME --every 1d -- <command>")
        try:
            every = config.parse_duration(args.every) if args.every else None
            config.parse_duration(args.timeout)
        except ValueError as e:
            raise EscrowError(str(e))
        profile = args.profile or config.load()["run"].get("profile", "coding")
        t = {"cmd": cmd, "every": every, "at": args.at, "profile": profile,
             "timeout": args.timeout, "cwd": os.getcwd()}
        note = tasks.add(root, name, t, enable=not args.no_enable)
        print(f"escrow: task {name}: `{shlex.join(cmd)}` {_schedule(t)}, in a staged "
              f"{profile} session (time limit {args.timeout}); {note}")
        print("escrow: its results wait for review in `escrow ls` (and Escrow Center)")
        return 0
    if args.task_action == "ls":
        found = tasks.names(root)
        if not found:
            print("no tasks (add one: escrow task add NAME --every 1d -- <command>)")
            return 0
        last = {}
        for sid in session_ids(root):
            n = Session(root, sid).meta.get("task")
            if n:
                last[n] = sid
        print(f"{'NAME':<16} {'SCHEDULE':<14} {'LAST':>5}  {'NEXT RUN':<28} COMMAND")
        for name in found:
            t = tasks.load(root, name) or {}
            print(f"{name:<16} {_schedule(t):<14} {last.get(name, '-'):>5}  "
                  f"{tasks.next_run(name)[:28]:<28} {shlex.join(t.get('cmd', []))}")
        return 0
    t = tasks.load(root, args.name)
    if not t:
        raise EscrowError(f"no task {args.name!r} (see escrow task ls)")
    if args.task_action == "rm":
        tasks.remove(root, args.name)
        print(f"escrow: task {args.name} removed (timer stopped, unit files deleted)")
        return 0
    # run: now, in the foreground, exactly as the timer would
    os.chdir(t["cwd"])
    return cmd_run(_run_args(profile=t["profile"], timeout=t["timeout"], task=args.name,
                             command=list(t["cmd"])))


# ---------------------------------------------------------------- race

def cmd_race(args):
    """Run several attempts side by side, each in its own session; check each
    one; commit the best and discard the rest."""
    _refuse_nesting()
    attempts = list(args.attempts)
    if args.n:
        if len(attempts) != 1:
            raise EscrowError("-n N repeats ONE attempt: give one command with -n, or several without it")
        attempts *= args.n
    if len(attempts) < 2:
        raise EscrowError("a race needs at least two attempts (several commands, or one with -n N)")
    runs = []
    for a in attempts:
        s, launch, env, timeout = _prepare(_run_args(profile=args.profile, timeout=args.timeout,
                                                     no_record=True), ["sh", "-c", a], record_ok=False)
        runs.append({"s": s, "cmd": a, "launch": launch, "env": env, "timeout": timeout})
    print(f"escrow: race: {len(runs)} attempts side by side in sessions "
          f"{', '.join(str(r['s'].id) for r in runs)} (all staged)", file=sys.stderr)
    t0 = time.monotonic()
    with _JobSignalsIgnored():
        for r in runs:
            r["log"] = open(os.path.join(r["s"].dir, "output.log"), "wb")
            r["proc"] = subprocess.Popen(r["launch"], env=r["env"], stdin=subprocess.DEVNULL,
                                         stdout=r["log"], stderr=subprocess.STDOUT)
        waiting = list(runs)
        while waiting:
            for r in list(waiting):
                c = r["proc"].poll()
                elapsed = time.monotonic() - t0
                if c is None and r["timeout"] and elapsed > r["timeout"] + 10:
                    _stop_after_timeout(r["s"], r["proc"])
                    continue
                if c is not None:
                    r["code"], r["elapsed"] = (128 - c if c < 0 else c), elapsed
                    waiting.remove(r)
            time.sleep(0.05)
    for r in runs:
        r["log"].close()
        _finish(r["s"], r["code"], r["elapsed"], r["timeout"], quiet=True)
        selected, _ = _assessed(r["s"], [])
        r["changes"], r["risky"], r["check"] = len(selected), len(policy.risky(selected)), None
        if args.check and r["s"].status == PENDING:
            with open(os.path.join(r["s"].dir, "output.log"), "ab") as out:
                r["check"] = _check(r["s"], args.check, out=out)

    def good(r):
        if r["changes"] == 0 or r["s"].meta.get("tainted"):
            return False
        return r["check"] == 0 if args.check else r["code"] == 0
    ranked = sorted((r for r in runs if good(r)), key=lambda r: (r["risky"], r["elapsed"]))
    winner = ranked[0] if ranked else None

    print(f"\n {'#':>2}  {'SESSION':>7}  {'EXIT':>4}  {'CHECK':<6} {'CHANGES':>7}  {'RISKY':>5}  "
          f"{'TIME':>6}  COMMAND")
    for i, r in enumerate(runs, 1):
        chk = "-" if r["check"] is None else ("PASS" if r["check"] == 0 else "FAIL")
        mark = "*" if r is winner else " "
        print(f"{mark}{i:>2}  {r['s'].id:>7}  {r['code']:>4}  {chk:<6} {r['changes']:>7}  "
              f"{r['risky']:>5}  {r['elapsed']:>5.1f}s  {r['cmd'][:50]}")
    print(f"(each attempt's output: {os.path.join(runs[0]['s'].root, '<session>', 'output.log')})")
    ledger.append(runs[0]["s"].root, "race", sessions=[r["s"].id for r in runs], check=args.check,
                  winner=winner["s"].id if winner else None)
    if winner is None:
        why = "passed the check" if args.check else "finished cleanly with changes"
        print(f"\nescrow: no attempt {why}; all are kept for review (escrow diff ID / discard ID)")
        return 1
    print(f"\n* = best: session {winner['s'].id} "
          f"({'passed the check, ' if args.check else ''}{winner['risky']} risky, "
          f"finished in {winner['elapsed']:.1f}s)")
    chosen = winner
    if not args.yes:
        if not sys.stdin.isatty():
            print(f"Decide with: escrow commit {winner['s'].id} --yes, then escrow discard ID "
                  "for the others (or rerun with -y)")
            return 0
        ans = input(f"Commit which attempt? [1-{len(runs)}, n = none, Enter = "
                    f"#{runs.index(winner) + 1}] ").strip().lower()
        if ans in ("n", "no", "none"):
            print("escrow: nothing committed; all attempts stay pending")
            return 0
        if ans.isdigit() and 1 <= int(ans) <= len(runs):
            chosen = runs[int(ans) - 1]
        if chosen["s"].status != PENDING:
            print(f"escrow: session {chosen['s'].id} has nothing to commit")
            return 1
    selected, _ = _assessed(chosen["s"], [])
    rc = _do_commit(chosen["s"], selected, force=False, accept_risk=args.accept_risk)
    if rc != 0:
        print("escrow: the other attempts are kept pending", file=sys.stderr)
        return rc
    for r in runs:
        if r is not chosen and r["s"].status == PENDING:
            _do_discard(r["s"])
    return 0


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

def _task_options(p):
    p.add_argument("--every", metavar="DURATION", help="repeat interval, e.g. 30m, 1h, 1d")
    p.add_argument("--at", metavar="CALENDAR", help="systemd calendar time, e.g. 03:00 or daily")
    p.add_argument("--profile", choices=sorted(PROFILES), default=None)
    p.add_argument("--timeout", default="30m", metavar="DURATION",
                   help="time limit of each run (default 30m)")
    p.add_argument("--no-enable", action="store_true", help="write the units but do not start the timer")


def _task_command(args):
    """argparse hands everything after NAME to `command`, options included:
    parse the options before `--` here; the rest is the command."""
    rest = list(args.command)
    if "--" not in rest:
        raise EscrowError("put the command after --: escrow task add NAME --every 1d -- <command>")
    i = rest.index("--")
    if i:
        p = argparse.ArgumentParser(prog="escrow task add NAME", add_help=False)
        _task_options(p)
        p.parse_args(rest[:i], namespace=args)
    return rest[i + 1:]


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
    r.add_argument("--keep-env", action="append", metavar="NAME",
                   help="let the agent see this secret environment variable (repeatable)")
    r.add_argument("--no-env-scrub", action="store_true",
                   help="pass every environment variable, secrets included")
    r.add_argument("--record", action="store_true",
                   help="record the terminal output (default: when interactive)")
    r.add_argument("--no-record", action="store_true", help="do not record the terminal")
    r.add_argument("--task", help=argparse.SUPPRESS)  # set by scheduled task units
    r.add_argument("command", nargs=argparse.REMAINDER, help="-- command [args...] (default: $SHELL)")
    r.set_defaults(func=cmd_run)

    ls = sub.add_parser("ls", help="list sessions")
    ls.add_argument("-q", "--quiet", action="store_true", help="only print session ids")
    ls.add_argument("--json", action="store_true", help="machine-readable output")
    ls.add_argument("--summary", action="store_true", help="one line: how many wait for review")
    ls.add_argument("--all", action="store_true", help="also show throwaway check sessions")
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
    c.add_argument("--check", metavar="CMD",
                   help="first run CMD (e.g. 'make test') on the staged result; refuse if it fails")
    c.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    c.set_defaults(func=cmd_commit)

    k = sub.add_parser("check", help="run tests on a session's staged result, in a throwaway session")
    k.add_argument("--profile", choices=sorted(PROFILES), default="offline",
                   help="profile of the check session (default: offline)")
    k.add_argument("--timeout", default=None, metavar="DURATION", help="time limit for the check")
    k.add_argument("items", nargs=argparse.REMAINDER, metavar="[ID] -- CMD")
    k.set_defaults(func=cmd_check)

    a = sub.add_parser("ask", help="say what you want; the local AI proposes a command, "
                                   "which runs staged")
    a.add_argument("request", nargs="+", help='e.g. "make a file hello.txt that says hello"')
    a.add_argument("--dry", action="store_true", help="only show the proposed command")
    a.add_argument("-y", "--yes", action="store_true", help="run it without asking (still staged)")
    a.add_argument("--profile", choices=sorted(PROFILES), default=None)
    a.set_defaults(func=cmd_ask)

    rp = sub.add_parser("replay", help="play back what a session showed on its terminal")
    rp.add_argument("id", nargs="?", type=int)
    rp.add_argument("--speed", type=float, default=1.0, help="2 = twice as fast")
    rp.add_argument("--text", action="store_true", help="print the output as plain text")
    rp.set_defaults(func=cmd_replay)

    tk = sub.add_parser("task", help="scheduled agents (systemd user timers); results wait for review")
    tsub = tk.add_subparsers(dest="task_action", required=True, metavar="ACTION")
    ta = tsub.add_parser("add", help="schedule a command: escrow task add NAME --every 1d -- CMD")
    ta.add_argument("name")
    _task_options(ta)
    ta.add_argument("command", nargs=argparse.REMAINDER, help="[options] -- command [args...]")
    tsub.add_parser("ls", help="list scheduled tasks")
    for act, text in (("run", "run a task now, in the foreground"), ("rm", "remove a task")):
        tsub.add_parser(act, help=text).add_argument("name")
    tk.set_defaults(func=cmd_task)

    rc = sub.add_parser("race", help="run several attempts side by side; commit the best one")
    rc.add_argument("attempts", nargs="+", metavar="CMD", help="shell command of each attempt")
    rc.add_argument("-n", type=int, default=0, help="repeat one attempt N times")
    rc.add_argument("--check", metavar="CMD", help="test each attempt's staged result with CMD")
    rc.add_argument("--profile", choices=sorted(PROFILES), default=None)
    rc.add_argument("--timeout", default=None, metavar="DURATION")
    rc.add_argument("--accept-risk", action="store_true", help="also commit risky changes")
    rc.add_argument("-y", "--yes", action="store_true",
                    help="commit the best attempt and discard the rest without asking")
    rc.set_defaults(func=cmd_race)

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
