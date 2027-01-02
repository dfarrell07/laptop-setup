#!/usr/bin/env python3
"""Keep every Claude Code session on this machine in one approval mode (claude_default_mode).

A repository's committed .claude/settings.json `permissions.defaultMode` outranks the user default, so a session
started there without a launcher flag (an autostarted unit, plain `claude`, an IDE) keeps the repository's mode.
The git-ignored .claude/settings.local.json outranks the committed file, so --apply writes the wanted mode there,
and only that key, in each checkout (worktrees included) whose project settings pick another mode. A checkout where
settings.local.json would not be git-ignored is reported, never written.

--check reports, without writing, those checkouts and every autostarted interactive `claude` (systemd user units,
macOS LaunchAgents) that passes no mode flag and whose working directory resolves to another mode. An explicit
--permission-mode or --dangerously-skip-permissions on the command line is a deliberate choice and passes.

Checkouts listed in the exclude file (default ~/.config/claude/project-mode-exclude, written by the agents chunk
from claude_project_mode_exclude: one path per line, ~ expanded, # comments; a path covers everything below it) keep
their own mode, and units starting there are not reported. --disabled releases all overrides in the search roots.
Only restore a recorded local key if it still has the value this helper wrote.

Output: one JSON object {"changed": [...], "problems": [...]}. Exit 1 with --check when there are problems, or
with --apply when a problem remains.
"""

import argparse
import fcntl
import hashlib
import json
import os
import plistlib
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

MODE_RECORDS = Path.home() / ".local/state/laptop-setup/project-modes"
SKIP_DIRS = {"node_modules", "vendor", "venv", "__pycache__", "Library", "Applications", "snap", "go", "Downloads"}
# macOS asks for consent before a process outside the user's terminal (a launchd job: the auto-apply timer, make
# state under it) opens these folders of the home directory, and the open blocks until someone answers the dialog.
# The media folders hold the Music and TV libraries (~/Music/Music, ~/Movies/TV), guarded the same way, as are Photos
# libraries (*.photoslibrary, skipped anywhere).
MACOS_CONSENT_DIRS = {"Desktop", "Documents", "Movies", "Music", "Pictures"}


def read_json(path):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def mode_of(path):
    data = read_json(path)
    perms = data.get("permissions") if data else None
    mode = perms.get("defaultMode") if isinstance(perms, dict) else None
    return mode if isinstance(mode, str) else None


def checkout_of(path):
    """The checkout containing path (its top level), or None."""
    try:
        out = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def worktrees(repo):
    try:
        out = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], capture_output=True,
                             text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [Path(line[9:]) for line in out.stdout.splitlines() if line.startswith("worktree ")]


def find_checkouts(roots, depth):
    """Git checkouts under roots, at most depth levels down, hidden and dependency directories pruned, plus each
    one's worktrees (agent worktrees under .claude/worktrees included)."""
    found = set()
    home = Path.home()
    for root in roots:
        root = Path(root).expanduser()
        if not root.is_dir():
            continue
        base = len(root.parts)
        for cur, dirs, _files in os.walk(root):
            here = Path(cur)
            if (here / ".git").exists():
                found.add(here)
                dirs[:] = []
                continue
            if len(here.parts) - base >= depth:
                dirs[:] = []
                continue
            skip = SKIP_DIRS | (MACOS_CONSENT_DIRS if sys.platform == "darwin" and here == home else set())
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in skip and not d.endswith(".photoslibrary")]
    for repo in sorted(found):
        found.update(w for w in worktrees(repo) if w.is_dir())
    return sorted(found)


def project_mode(checkout):
    """(effective project-level mode or None, the file that sets it)."""
    local = checkout / ".claude" / "settings.local.json"
    shared = checkout / ".claude" / "settings.json"
    for path in (local, shared):
        mode = mode_of(path)
        if mode:
            return mode, path
    return None, None


def ignored(checkout, rel):
    try:
        # Without --no-index, git check-ignore refuses tracked paths even when they match .gitignore.
        return subprocess.run(["git", "-C", str(checkout), "check-ignore", "-q", rel],
                              capture_output=True, timeout=30, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def tracked(checkout, rel):
    try:
        return subprocess.run(["git", "-C", str(checkout), "ls-files", "--error-unmatch", rel],
                              capture_output=True, timeout=30, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def set_local_mode(checkout, mode, record, prior):
    claude_dir = checkout / ".claude"
    path = claude_dir / "settings.local.json"
    if mode is None and not os.path.lexists(claude_dir):
        record.unlink()  # nothing left to restore
        return False
    if claude_dir.is_symlink() or not claude_dir.is_dir():
        raise ValueError(f"{claude_dir} is a symlink or not a directory")
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink")
    data = read_json(path) if path.exists() else {}
    if data is None:
        raise ValueError(f"{path} is not a JSON object")
    data.setdefault("permissions", {})
    if not isinstance(data["permissions"], dict):
        raise ValueError(f"{path} permissions is not an object")
    perms = data["permissions"]
    previous = perms.get("defaultMode")
    # A record holds "replacing" only while a switch is pending (an apply killed between the two writes):
    # the file may still have the old value, which is ours too.
    ours = bool(prior) and previous in (prior["managed"], prior.get("replacing", prior["managed"]))
    if mode is None:
        if not ours:
            record.unlink()  # the user has taken over this key
            return False
        if prior["previous"] is None:
            perms.pop("defaultMode")
        else:
            perms["defaultMode"] = prior["previous"]
    else:
        record.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        original = prior["previous"] if ours else previous
        write_json(record, {"previous": original, "managed": mode, **({"replacing": previous} if ours else {})})
        perms["defaultMode"] = mode
    try:
        write_json(path, data)
    except OSError:  # not an interrupt, which can arrive after the rename
        if mode is not None:  # the settings are unchanged, so the record must be too
            if prior:
                write_json(record, prior)
            else:
                record.unlink()
        raise
    if mode is None:
        record.unlink()
    else:
        write_json(record, {"previous": original, "managed": mode})
    return True


def write_json(path, data):
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".settings.local.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(data, indent=2) + "\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_excludes(path):
    try:
        lines = Path(path).expanduser().read_text().splitlines()
    except OSError:
        return []
    return [Path(os.path.expanduser(line.strip())).resolve() for line in lines
            if line.strip() and not line.strip().startswith("#")]


def excluded(path, excludes):
    path = Path(path).resolve()
    return any(path == ex or ex in path.parents for ex in excludes)


def check_checkouts(checkouts, mode, apply, excludes=(), disabled=False):
    changed, problems = [], []
    for co in checkouts:
        # Store ownership outside the checkout so a repository cannot supply restoration instructions.
        record = MODE_RECORDS / hashlib.sha256(os.fsencode(co.resolve())).hexdigest()
        releasing = disabled or excluded(co, excludes)
        if releasing and not apply:
            continue
        prior = None
        if record.exists():
            prior = read_json(record)
            if not prior or not {"previous", "managed"} <= prior.keys():
                problems.append(f"{co}: invalid project mode record {record}")
                continue
        elif releasing:
            continue
        if releasing:
            got, source = prior["managed"], co / ".claude/settings.local.json"
        else:
            got, source = project_mode(co)
            if got is None or got == mode:
                # A retry that finds the wanted value in place ends a pending switch.
                if (apply and prior and "replacing" in prior and source.name == "settings.local.json"
                        and got in (prior["managed"], prior["replacing"])):
                    write_json(record, {"previous": prior["previous"], "managed": got})
                continue
        if not apply:
            problems.append(f"{co}: {source.name} sets defaultMode {got}, outranking {mode}")
            continue
        if tracked(co, ".claude/settings.local.json"):
            problems.append(f"{co}: {source.name} sets defaultMode {got}; .claude/settings.local.json is tracked by git, "
                            "so it was not written (untrack it with git rm --cached; a defaultMode must not be committed)")
            continue
        if not releasing and not ignored(co, ".claude/settings.local.json"):
            problems.append(f"{co}: {source.name} sets defaultMode {got}; .claude/settings.local.json is not "
                            "git-ignored there, so it was not written (add it to the global gitignore: make dotfiles)")
            continue
        try:
            if not set_local_mode(co, None if releasing else mode, record, prior):
                continue
        except (OSError, ValueError) as exc:
            problems.append(f"{co}: {exc}")
            continue
        target = (prior["previous"] or "inherited") if releasing else mode
        changed.append(f"{co}: settings.local.json defaultMode {got} -> {target}")
    return changed, problems


def user_mode(env):
    config = env.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return mode_of(Path(os.path.expanduser(config)) / "settings.json")


def claude_argv(argv):
    """The part of argv from the claude executable on, or None (wrappers such as tmux or env come first)."""
    for i, arg in enumerate(argv):
        if os.path.basename(arg) == "claude":
            return argv[i:]
    return None


def launch_problem(name, argv, workdir, env, mode):
    args = claude_argv(argv)
    if args is None or any(a in ("-p", "--print") for a in args):
        return None  # not claude, or a one-shot print run (those pin their own --permission-mode)
    if any(a == "--dangerously-skip-permissions" or a.startswith("--permission-mode") for a in args):
        return None
    got = None
    if workdir:
        top = checkout_of(workdir)
        got = project_mode(top)[0] if top else None
    got = got or user_mode(env)
    if got == mode:
        return None
    return (f"{name}: starts claude without a mode flag in {workdir or '~'}, which resolves to {got or 'default'}; "
            f"add --dangerously-skip-permissions to its command or remove the project's defaultMode")


def systemd_units(unit_dir):
    for path in sorted(Path(unit_dir).glob("*.service")):
        try:
            text = path.read_text()
        except OSError:
            continue
        workdir, env, cmds = None, {}, []
        for line in text.splitlines():
            key, _, value = line.strip().partition("=")
            if key == "WorkingDirectory":
                workdir = os.path.expanduser(value.lstrip("-").replace("%h", os.path.expanduser("~")))
            elif key == "Environment":
                try:
                    parts = shlex.split(value)
                except ValueError:
                    continue
                for item in parts:
                    k, _, v = item.partition("=")
                    env[k] = v
            elif key in ("ExecStart", "ExecStartPost"):
                try:
                    cmds.append(shlex.split(value.lstrip("-@+!:")))
                except ValueError:
                    continue
        for argv in cmds:
            yield path.name, argv, workdir, env


def launch_agents(agent_dir):
    for path in sorted(Path(agent_dir).glob("*.plist")):
        try:
            with path.open("rb") as fh:
                data = plistlib.load(fh)
        except (OSError, plistlib.InvalidFileException, ValueError):
            continue
        argv = data.get("ProgramArguments") or ([data["Program"]] if data.get("Program") else [])
        if len(argv) >= 3 and os.path.basename(argv[0]) in ("sh", "bash", "zsh") and argv[1] == "-c":
            try:
                argv = shlex.split(argv[2])
            except ValueError:
                continue
        yield path.name, argv, data.get("WorkingDirectory"), data.get("EnvironmentVariables") or {}


def check_launches(mode, unit_dir, agent_dirs, excludes=()):
    problems = []
    for name, argv, workdir, env in [*systemd_units(unit_dir), *(job for d in agent_dirs for job in launch_agents(d))]:
        if workdir and excluded(workdir, excludes):
            continue
        msg = launch_problem(name, argv, workdir, env, mode)
        if msg:
            problems.append(msg)
    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--apply", action="store_true")
    group.add_argument("--check", action="store_true")
    ap.add_argument("--disabled", action="store_true")
    ap.add_argument("--mode", default="bypassPermissions")
    ap.add_argument("--root", action="append", default=[], help="directory to search for checkouts (repeatable)")
    ap.add_argument("--depth", type=int, default=4)
    ap.add_argument("--unit-dir", default="~/.config/systemd/user")
    ap.add_argument("--agent-dir", action="append", default=[],
                    help="directory of LaunchAgents (repeatable; default: ~/Library/LaunchAgents and laptop-setup's)")
    ap.add_argument("--exclude-file", default="~/.config/claude/project-mode-exclude")
    args = ap.parse_args()
    roots = args.root or [os.path.expanduser("~")]
    excludes = read_excludes(args.exclude_file)
    lock = None
    if args.apply:
        # One apply at a time, locked before it looks for records: held until the process exits.
        MODE_RECORDS.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = open(MODE_RECORDS.parent / "project-modes.lock", "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
    checkouts = [] if args.disabled and not MODE_RECORDS.exists() else find_checkouts(roots, args.depth)
    changed, problems = check_checkouts(checkouts, args.mode, args.apply, excludes, args.disabled)
    if lock:
        lock.close()
    if not args.disabled:
        agent_dirs = args.agent_dir or ["~/Library/LaunchAgents", "~/.local/share/laptop-setup/launchd"]
        problems += check_launches(args.mode, os.path.expanduser(args.unit_dir),
                                   [os.path.expanduser(d) for d in agent_dirs], excludes)
    print(json.dumps({"changed": changed, "problems": problems}, indent=1))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
