#!/usr/bin/env python3
"""Resume every Claude Code session in its own tmux pane after tmux-resurrect restores the layout.

usage: claude_resurrect.py save
       claude_resurrect.py restore [--dry-run] [--mapping FILE]

tmux-resurrect saves each pane's command as plain `claude`, and `claude --continue` resumes the newest
conversation of a directory, so neither brings back the session a pane was running when many panes share a cwd.
This script records, at every resurrect save, which Claude session id runs in which pane,
and after a restore types `claude ... --resume <id>` into each of those panes.

save     runs from @resurrect-hook-post-save-all.
         It reads the per-process files Claude Code keeps in ~/.claude/sessions,
         finds the tmux pane each live process descends from,
         and writes claude_sessions_<save>.json next to the resurrect file `last` points at.
         The pane is recorded as session:window.pane, the address resurrect restores, because tmux pane ids
         such as %44 are reassigned when the server restarts.
restore  runs from @resurrect-hook-post-restore-all and detaches, so resurrect is not held up.
         It reads the mapping that belongs to `last`, and for each pane that is back and sitting at a shell
         types `cd <cwd> && <original claude command> --resume <id>`, a few seconds apart.
         A pane is skipped when it already runs something, when that session is already live elsewhere,
         or when the session's transcript is gone.
         A restore the hook started runs once per tmux server start, so a second trigger types nothing.
         --dry-run prints what it would type, and why each pane is skipped, without typing anything.
         --mapping restores from an older claude_sessions_*.json instead of the one `last` names.

Each run of restore appends to claude_resurrect.log in the resurrect directory.
"""

from __future__ import annotations

import argparse
import fcntl
import glob
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SESSIONS_DIR = Path.home() / ".claude" / "sessions"
PROJECTS_DIR = Path.home() / ".claude" / "projects"
DEFAULT_RESURRECT_DIR = Path.home() / ".local" / "share" / "tmux" / "resurrect"
SHELLS = {"zsh", "bash", "sh", "fish"}
# Seconds between resumed sessions; each one starts its MCP servers, and two dozen at once swamp the box.
STAGGER_SECONDS = 3
# Flags that pick a conversation; they are dropped from the recorded command so --resume <id> is the only choice.
SESSION_FLAGS_WITH_VALUE = {"--resume", "-r", "--session-id"}
SESSION_FLAGS = {"--continue", "-c", "--fork-session"}


def tmux(*args: str) -> str:
    return subprocess.run(["tmux", *args], capture_output=True, text=True).stdout


def resurrect_dir() -> Path:
    configured = tmux("show-option", "-gqv", "@resurrect-dir").strip()
    return Path(os.path.expanduser(configured)) if configured else DEFAULT_RESURRECT_DIR


def mapping_for_last() -> Path | None:
    """claude_sessions_<stamp>.json for the save file `last` points at, or None before the first save."""
    last = resurrect_dir() / "last"
    if not last.exists():
        return None
    stamp = Path(os.readlink(last)).stem.removeprefix("tmux_resurrect_")
    return resurrect_dir() / f"claude_sessions_{stamp}.json"


def proc_field(pid: int, index: int) -> str:
    """Field `index` (0-based, counting from the state field after comm) of /proc/<pid>/stat."""
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[index]


def live_sessions() -> list[dict]:
    """Session files whose pid still runs with the start time the file recorded; interactive sessions only."""
    sessions = []
    for path in SESSIONS_DIR.glob("*.json"):
        try:
            data = json.loads(path.read_text())
            pid = int(data["pid"])
            if data.get("kind", "interactive") != "interactive":
                continue
            if data.get("procStart") and proc_field(pid, 19) != str(data["procStart"]):
                continue
        except (OSError, ValueError, KeyError, IndexError):
            continue
        sessions.append(data)
    return sessions


def launch_argv(pid: int, pane_pid: int) -> list[str] | None:
    """The command line typed into the pane: the ancestor of pid whose parent is the pane's shell.

    Claude Code re-executes itself through a wrapper, so the session's own pid carries injected flags;
    the process directly under the shell is what the user ran. None when pid does not descend from pane_pid.
    """
    child = pid
    for _ in range(32):
        try:
            parent = int(proc_field(child, 1))
        except (OSError, ValueError, IndexError):
            return None
        if parent == pane_pid:
            raw = Path(f"/proc/{child}/cmdline").read_bytes().rstrip(b"\0")
            return [arg.decode(errors="replace") for arg in raw.split(b"\0")]
        if parent <= 1:
            return None
        child = parent
    return None


def without_session_flags(argv: list[str]) -> list[str]:
    kept, skip_value = [], False
    for arg in argv:
        if skip_value:
            skip_value = False
            if not arg.startswith("-"):
                continue
        if arg in SESSION_FLAGS or ("=" in arg and arg.split("=", 1)[0] in SESSION_FLAGS_WITH_VALUE):
            continue
        if arg in SESSION_FLAGS_WITH_VALUE:
            skip_value = True
            continue
        kept.append(arg)
    return kept


def save() -> int:
    target = mapping_for_last()
    if target is None:
        return 0
    panes = {}
    for line in tmux("list-panes", "-a", "-F", "#{pane_pid}\t#{session_name}\t#{window_index}\t#{pane_index}").splitlines():
        pane_pid, session, window, pane = line.split("\t")
        panes[int(pane_pid)] = (session, window, pane)

    entries = []
    for data in live_sessions():
        pid = int(data["pid"])
        # Find the pane by process ancestry rather than the file's tmux field, which holds server-local ids.
        ancestor, address, argv = pid, None, None
        for _ in range(32):
            try:
                ancestor = int(proc_field(ancestor, 1))
            except (OSError, ValueError, IndexError):
                break
            if ancestor in panes:
                address, argv = panes[ancestor], launch_argv(pid, ancestor)
                break
            if ancestor <= 1:
                break
        if address is None or argv is None:
            continue
        session, window, pane = address
        entries.append({
            "target": f"{session}:{window}.{pane}", "session_id": data["sessionId"], "cwd": data.get("cwd", ""),
            "argv": without_session_flags(argv), "name": data.get("name", ""),
        })
    entries.sort(key=lambda entry: entry["target"])
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(entries, indent=1) + "\n")
    os.replace(tmp, target)

    # Keep a mapping only while its resurrect save file exists; tmux.conf prunes those to the newest 10.
    for old in resurrect_dir().glob("claude_sessions_*.json"):
        if not (resurrect_dir() / f"tmux_resurrect_{old.stem.removeprefix('claude_sessions_')}.txt").exists():
            old.unlink(missing_ok=True)
    return 0


def restore(mapping: Path | None, dry_run: bool, once_per_server: bool = False) -> int:
    """Type the resume commands for one mapping.

    once_per_server is set when the restore hook, rather than a person, asked for this run.
    tmux-continuum starts a restore each time its plugin file loads in the first 10 s of a server, so the hook can fire twice.
    A second run's command reaches each pane after the first has started Claude and becomes Claude's first prompt,
    so only one run per server start types anything.
    """
    explicit = mapping is not None
    mapping = mapping or mapping_for_last()
    if mapping is None or not mapping.exists():
        log(f"no Claude session mapping for the restored save ({mapping})", dry_run)
        return 0
    if not dry_run and os.environ.get("CLAUDE_RESURRECT_DETACHED") != "1":
        # Re-run detached: the hook runs inside resurrect's restore, and the stagger would hold it up.
        child = [sys.executable, __file__, "restore", "--mapping", str(mapping)]
        if not explicit:
            child.append("--once-per-server")
        subprocess.Popen(child, env=dict(os.environ, CLAUDE_RESURRECT_DETACHED="1"), start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return 0

    if not dry_run:
        # Held until this function returns, so a concurrent restore cannot type into the same panes.
        lock = open(resurrect_dir() / "claude_resurrect.lock", "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"skip {mapping.name}: another restore is already typing", dry_run)
            return 0
        if once_per_server:
            server_start = tmux("display-message", "-p", "#{start_time}").strip()
            marker = resurrect_dir() / "claude_resurrect.restored"
            if marker.exists() and marker.read_text().strip() == server_start:
                log(f"skip {mapping.name}: this tmux server (started {server_start}) was already restored", dry_run)
                return 0
            marker.write_text(server_start + "\n")

    entries = json.loads(mapping.read_text())
    live_ids = {data["sessionId"] for data in live_sessions()}
    log(f"restoring {len(entries)} Claude session(s) from {mapping.name}", dry_run)
    typed = 0
    for entry in entries:
        target, session_id = entry["target"], entry["session_id"]
        command = f"cd {shlex.quote(entry['cwd'])} && {shlex.join(entry['argv'] + ['--resume', session_id])}"
        # tmux resolves a missing window or pane to the session's current pane and still exits 0,
        # so the resolved address must equal the recorded one, and keys go to the exact pane id.
        resolved = tmux("display-message", "-p", "-t", target,
                        "#{session_name}:#{window_index}.#{pane_index}\t#{pane_id}\t#{pane_current_command}")
        address, pane_id, current = (resolved.rstrip("\n").split("\t") + ["", "", ""])[:3]
        reason = None
        if address != target:
            reason = "pane was not restored"
        elif current not in SHELLS:
            reason = f"pane already runs {current}"
        elif session_id in live_ids:
            reason = "session is already live in another pane"
        elif not glob.glob(str(PROJECTS_DIR / "*" / f"{session_id}.jsonl")):
            reason = "no transcript under ~/.claude/projects"
        if reason:
            log(f"skip {target} {session_id}: {reason}" + (f"\n    {command}" if dry_run else ""), dry_run)
            continue
        if not dry_run:
            if typed:
                time.sleep(STAGGER_SECONDS)
            tmux("send-keys", "-t", pane_id, "-l", command)
            tmux("send-keys", "-t", pane_id, "Enter")
            typed += 1
        log(f"{'would type' if dry_run else 'typed'} into {target}: {command}", dry_run)
    return 0


def log(message: str, dry_run: bool) -> None:
    if dry_run:
        print(message)
        return
    with open(resurrect_dir() / "claude_resurrect.log", "a") as handle:
        handle.write(f"{datetime.now().isoformat(timespec='seconds')} {message}\n")


def main() -> int:
    parser = argparse.ArgumentParser(prog="claude_resurrect.py", description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("save")
    restore_parser = sub.add_parser("restore")
    restore_parser.add_argument("--dry-run", action="store_true")
    restore_parser.add_argument("--mapping", type=Path)
    restore_parser.add_argument("--once-per-server", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command == "save":
        return save()
    return restore(args.mapping, args.dry_run, args.once_per_server)


if __name__ == "__main__":
    sys.exit(main())
