#!/usr/bin/env -S python3 -I
"""Whether a folder holds work or personal data, for agent-start (docs/agent-start.md, "Data group").

usage: data-group --dir D [--content]

Prints work or personal and exits 0; exits 4, printing nothing on stdout, when only the machine's profile says
personal (a guess, not a confirmation). The reason goes to stderr. Facts come from
~/.local/share/laptop-setup/machine.json (profile, work_orgs, work_dirs, personal_owners, open_orgs).

With --content the answer is delegate's data mark: open, internal (what work means above) or personal. Open only
by an explicit source: every remote of the folder's repository (and its superprojects, submodules, enclosing and
nested repositories) is a public GitHub repository, or a public fork of one, that an open_orgs entry
(github.com/OWNER or github.com/OWNER/REPO) names, as gh says now; it holds even under a work_dirs folder, never
where a work_orgs entry also matches. Anything else stays as above: a folder that is no repository, an unknown or
local remote, a private or unconfirmed one, a mix.

Work when any remote (of the repository, its superprojects, submodules and enclosing repositories), or a GitHub fork's
parent or source (or the owner it was transferred to), is in work_orgs, or the folder is under a work_dirs entry, or
git cannot read a repository, submodule or local-path remote there.
Personal only when every remote is a personal_owners GitHub repository that gh confirms is not a fork of someone
else's. Anything else unrecognised falls back to the machine's profile (no readable profile: work).
"""
import argparse
import functools
import json
import os
import re
import subprocess
import sys

HOME = os.path.expanduser("~")
MACHINE_FILE = f"{HOME}/.local/share/laptop-setup/machine.json"
SSH_443 = {"ssh.github.com": "github.com", "altssh.gitlab.com": "gitlab.com"}
UNREADABLE = "unreadable"


def machine_facts():
    """machine.json as a dict; {} when missing or unreadable."""
    try:
        with open(MACHINE_FILE) as f:
            facts = json.load(f)
    except (OSError, ValueError):
        return {}
    return facts if isinstance(facts, dict) else {}


class Unreadable(Exception):
    """git failed where a remote may be hiding: the folder is treated as work."""


def git_run(cwd, *args):
    """(exit status, stdout) of git in cwd, ignoring an inherited GIT_DIR or GIT_WORK_TREE; status None when git could
    not run or timed out."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    try:  # the folder's own config must not run a program: core.fsmonitor and hooks are how a hostile checkout would
        p = subprocess.run(["git", "-C", cwd, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
                           capture_output=True, timeout=10, env=env)  # bytes: a path may end in \r
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return p.returncode, p.stdout.decode("utf-8", "surrogateescape")


def git_out(cwd, *args):
    """git's stdout in cwd; None when git fails."""
    status, out = git_run(cwd, *args)
    return out if status == 0 else None


def git_need(cwd, *args, ok=(0,)):
    """git's stdout where an empty answer would drop remotes: any status outside ok raises Unreadable."""
    status, out = git_run(cwd, *args)
    if status not in ok:
        raise Unreadable
    return out


def urls_in(out):
    """The URLs in `git remote -v` output: name, tab, URL (which may hold spaces), then (fetch) or (push)."""
    return [line.split("\t", 1)[1].rsplit(" (", 1)[0] for line in out.splitlines() if "\t" in line]


def config_values(repo, pattern, *source, opts=()):
    """The values of the keys matching pattern (keys and values may hold spaces). Status 1 is no match; anything else
    but 0, as for a file that does not parse, raises Unreadable."""
    out = git_need(repo, *opts, "config", *source, "-z", "--get-regexp", pattern, ok=(0, 1))
    return [entry.split("\n", 1)[1] for entry in out.split("\0") if "\n" in entry]


def ssh_host(alias, user=None, port=None):
    """The real host behind an SSH alias (~/.ssh/config Host entries such as github-personal), asked as git asks ssh:
    with the URL's user, since a Match rule may route by it."""
    if alias.startswith("-") or (user or "").startswith("-"):  # a remote URL is untrusted: never an ssh option
        return alias
    try:
        cmd = ["ssh", "-G"] + (["-p", port] if port and port.isdigit() else []) + ["--", f"{user}@{alias}" if user else alias]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return alias
    m = re.search(r"^hostname (\S+)$", out, re.M)
    return m.group(1) if m else alias


def parse_remote(url):
    """-> (host, path segments) for a network remote; None for a local path or anything not understood."""
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)://(?:([^/@]*)@)?(\[[^\]]+\]|[^/:]+)(?::(\d*))?(/.*)?$", url)
    if m:
        scheme, user, host, port, path = m.group(1).lower(), m.group(2), m.group(3), m.group(4), m.group(5) or ""
        if scheme == "file":
            return None
        if "ssh" in scheme:
            host = ssh_host(host, user, port)  # Host aliases (github.com-personal, WorkGit) name another host
    else:
        m = re.match(r"^(?:([^/@:]+)@)?(\[[^\]]+\]|[^/:]+):(.*)$", url)  # scp-like host:path, relative or absolute
        if not m:
            return None
        host, path = ssh_host(m.group(2), m.group(1)), m.group(3)
    host = SSH_443.get(host.lower(), host.lower())  # GitHub's and GitLab's SSH-over-443 hosts are the same forges
    segments = [x for x in re.sub(r"\.git/?$", "", path.strip("/")).split("/") if x]
    if any(x in (".", "..") for x in segments):  # an HTTP client collapses these: the named owner is not the one reached
        return None
    if host.startswith("www."):
        host = host[4:]
    return (host, [x.lower() for x in segments])


def git_marker_above(d):
    """Whether d or a directory above it, on the same file system, holds a .git (a repository, worktree or
    submodule). Like git, the search stops at a mount point. An empty .git directory is no repository: Codex's
    sandbox makes one in each writable root (/tmp, $TMPDIR) while a command runs, as a mount point."""
    d = os.path.abspath(d)
    try:
        dev = os.stat(d).st_dev
    except OSError:
        return False
    while True:
        marker = os.path.join(d, ".git")
        if os.path.lexists(marker):
            try:
                if not os.path.isdir(marker) or os.path.islink(marker) or os.listdir(marker):
                    return True
            except OSError:  # a .git we cannot list may hide a repository
                return True
        up = os.path.dirname(d)
        try:
            if up == d or os.stat(up).st_dev != dev:
                return False
        except OSError:
            return False
        d = up


def relative_url(base, rel):
    """A relative submodule URL (../x/y.git) resolved against a remote URL, as git does; unresolvable stays relative,
    which parse_remote reads as unknown."""
    m = re.match(r"^(.*?[:/])([^:]*)$", base.rstrip("/")) if ("://" in base or ":" in base) else None
    if not m:
        return rel
    prefix, path = m.group(1), m.group(2).split("/")
    if "://" in base:  # keep scheme://host/ out of the path
        h = re.match(r"^([^:]+://[^/]+/)(.*)$", base.rstrip("/"))
        if not h:
            return rel
        prefix, path = h.group(1), h.group(2).split("/")
    for part in rel.split("/"):
        if part == "..":
            if not path:
                return rel
            path.pop()
        elif part not in ("", "."):
            path.append(part)
    return prefix + "/".join(path)


def bare_root(d):
    """The bare repository d is in, or None: git may refuse one that isn't named (safe.bareRepository=explicit).
    A checkout found first wins."""
    while not os.path.lexists(os.path.join(d, ".git")):
        if os.path.isfile(os.path.join(d, "HEAD")) and os.path.isdir(os.path.join(d, "objects")):
            return d
        up = os.path.dirname(d)
        if up == d:
            break
        d = up
    return None


def remotes(d, written, *opts):
    """The remote URLs of the repository at d, as git uses them (after insteadOf); `written` collects them as the
    config writes them."""
    written.extend(config_values(d, r"^remote\..*\.(url|pushurl)$", opts=opts))
    # a branch whose remote is a URL (`git push -u URL`) names that host as a remote does, so a work one makes the folder work
    written.extend(v for v in config_values(d, r"^branch\..*\.(push)?remote$", opts=opts) if parse_remote(v))
    return urls_in(git_need(d, *opts, "remote", "-v"))


def with_local_remotes(d, places, written, *opts):
    """The remotes of the repository at d and, one hop further, of each local-path one (a mirror, another checkout)."""
    urls = remotes(d, written, *opts)
    base = chomp(git_out(d, "rev-parse", "--show-toplevel") or "") or d  # what a relative path is relative to
    for url in list(urls):
        local = url[7:] if url.startswith("file://") else url
        local = os.path.expanduser(local)
        if parse_remote(url) is None:
            local = os.path.join(base, local)
        if not (os.path.isabs(local) and os.path.isdir(local)):
            continue
        places.append(local)
        if os.path.lexists(os.path.join(local, ".git")):
            urls.extend(remotes(local, written))
        elif os.path.isfile(os.path.join(local, "HEAD")):  # bare: named, as safe.bareRepository=explicit wants
            urls.extend(remotes(local, written, "--git-dir=."))
    return urls


def repo_urls(cwd, places, written):
    """Remote URLs of the repository at cwd, its superprojects, submodules (recursively, .gitmodules too) and enclosing
    repositories. None outside a repository, UNREADABLE when a .git here or above, a submodule or a local-path remote
    can't be read, else a URL list. `places` collects the directories involved (the toplevel, the shared git dir of a
    worktree, superprojects, enclosing repositories, local-path remotes) for the work_dirs check, and `written` the
    URLs as configured, before insteadOf."""
    try:
        if git_out(cwd, "rev-parse", "--git-dir") is not None:
            return walk_repo(cwd, places, written)
        bare = bare_root(cwd)
        if bare is None:
            return UNREADABLE if git_marker_above(cwd) else None
        places.append(bare)
        urls = with_local_remotes(bare, places, written, "--git-dir=.") + bare_submodule_urls(bare, written)
        return urls + enclosing_remotes(bare, places, written, {bare})
    except Unreadable:
        return UNREADABLE


def enclosing_remotes(top, places, written, seen):
    """The remotes of every repository around top: a clone or scratch repository inside another."""
    urls, outer = [], os.path.dirname(top)
    while outer != os.path.dirname(outer) and git_marker_above(outer):
        found = chomp(git_need(outer, "rev-parse", "--show-toplevel"))  # an enclosing repository git can't read
        if found not in seen:
            seen.add(found)
            places.append(found)
            urls.extend(remotes(found, written))
        outer = os.path.dirname(found)
    return urls


def submodule_urls(repo):
    """The submodule URLs of the repository at repo: what its config records (by `submodule init`, or an override) and
    what its .gitmodules declares."""
    urls = config_values(repo, r"^submodule\..*\.url$")
    if os.path.lexists(os.path.join(repo, ".gitmodules")):
        urls += config_values(repo, r"\.url$", "-f", ".gitmodules")
    for blob in ((":.gitmodules", "HEAD:.gitmodules") if not os.path.lexists(os.path.join(repo, ".gitmodules")) else ()):
        # the work tree copy is gone: what the index and HEAD declare still counts
        urls += blob_urls(repo, blob)
    return urls


def blob_urls(repo, blob, opts=()):
    """The URLs a committed or indexed .gitmodules declares; none when there is no such file, Unreadable when it is there but git
    cannot parse it."""
    status, out = git_run(repo, *opts, "config", "--blob", blob, "-z", "--list")
    if status == 0:
        return [e.split("\n", 1)[1] for e in out.split("\0") if "\n" in e and e.split("\n", 1)[0].endswith(".url")]
    ref, _, path = blob.partition(":")  # listed in the tree or index, whether or not git can read the object
    if ref and git_run(repo, *opts, "rev-parse", "--verify", "--quiet", ref + "^{commit}")[0] != 0:
        branch = git_run(repo, *opts, "symbolic-ref", "--quiet", "--no-recurse", ref)
        target = branch[1].strip()
        if (branch[0] == 0 and git_run(repo, *opts, "show-ref", "--verify", "--quiet", target)[0] == 1
                and git_run(repo, *opts, "symbolic-ref", "--quiet", target)[0] != 0):  # not a dangling symref
            return []  # a branch with no commit yet (an unborn HEAD): nothing committed to read
        raise Unreadable  # a ref that is there but whose commit git cannot read
    listed = git_run(repo, *opts, "ls-tree", ref, "--", path) if ref else git_run(repo, *opts, "ls-files", "--stage", "--", path)
    if listed[0] != 0 or listed[1].strip():
        raise Unreadable
    return []


def bare_submodule_urls(here, written):
    """The submodule URLs a bare repository's config records, resolved as walk_repo does for a checkout."""
    opts, urls = ("--git-dir=.",), []
    found = config_values(here, r"^submodule\..*\.url$", opts=opts)
    found += blob_urls(here, "HEAD:.gitmodules", opts)  # what a clone of this repository declares, though it has no work tree
    for url in found:
        declared = []
        if url.startswith(("./", "../")):
            declared = [relative_url(base, url) for base in config_values(here, r"^remote\..*\.url$", opts=opts)]
        for each in declared or [url]:
            written.append(each)
            for where, extra in ((os.sep, ()), (here, opts)):  # as a clone would rewrite it, and by this repository's rules
                urls.append(git_need(where, *extra, "ls-remote", "--get-url", "--", each).strip())
    return urls


def walk_repo(cwd, places, written):
    """repo_urls for a folder git reads; raises Unreadable."""
    common = chomp(git_need(cwd, "rev-parse", "--git-common-dir"))  # relative to cwd
    places.append(os.path.join(cwd, common))  # a linked worktree's or a submodule's real repository

    in_tree = git_need(cwd, "rev-parse", "--is-inside-work-tree").strip() == "true"  # not bare, not inside .git
    top = chomp(git_need(cwd, "rev-parse", "--show-toplevel" if in_tree else "--absolute-git-dir"))
    if not in_tree and os.path.basename(top) == ".git":  # inside a checkout's .git: judged as the checkout
        return walk_repo(os.path.dirname(top), places, written)
    places.append(top)
    urls = with_local_remotes(top, places, written)
    subs = []
    if in_tree:  # every checked-out submodule; one git cannot read fails the whole walk, never a partial list
        listing = git_need(top, "submodule", "foreach", "--quiet", "--recursive",
                           r"""printf '%s\0' "$toplevel/$sm_path" """)
        subs = [x for x in listing.split("\0") if x]
    for sub in subs:
        urls.extend(remotes(sub, written))
    for repo in [top, *subs]:  # each one's submodule URLs: those submodules may not be checked out
        for url in submodule_urls(repo):
            declared = []
            if url.startswith(("./", "../")):  # relative to that repository's remotes as configured, before insteadOf
                declared = [relative_url(base, url) for base in config_values(repo, r"^remote\..*\.url$")]
            for each in declared or [url]:
                written.append(each)
                # rewritten as a clone would be (outside any repository) and by the rules that apply here, which
                # include an includeIf on this git dir, so on the submodule's too; nothing is contacted
                for where in (os.sep, repo):
                    urls.append(git_need(where, "ls-remote", "--get-url", "--", each).strip())
    sup, seen = top, {top}
    while in_tree:  # every enclosing superproject, not only the nearest
        sup = chomp(git_need(sup, "rev-parse", "--show-superproject-working-tree"))
        if not sup or sup in seen:
            break
        seen.add(sup)
        places.append(sup)
        urls.extend(remotes(sup, written))
    return urls + enclosing_remotes(top, places, written, seen)


@functools.lru_cache(maxsize=None)
def repo_owners(owner, name):
    """The owners GitHub gives for a repository: its own (another one after a transfer, which the old URL still
    reaches) and its parent's and source's (fork of a fork); None when gh can't say, an empty answer included. Asked
    once a run and never kept:
    a stored answer would hide a transfer."""
    try:
        p = subprocess.run(["gh", "api", "--hostname", "github.com", f"repos/{owner}/{name}", "--jq",
                            "[.owner.login, .parent.owner.login, .source.owner.login] | map(select(. != null))"
                            " | join(\" \")"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    owners = frozenset(p.stdout.lower().split())
    return owners if p.returncode == 0 and owners else None


@functools.lru_cache(maxsize=None)
def github_repo(owner, name):
    """(private, own full name, parent's, source's) as GitHub says now, names lowercased and empty when none; None when
    gh can't say. Asked once a run and never kept."""
    try:
        p = subprocess.run(["gh", "api", "--hostname", "github.com", f"repos/{owner}/{name}", "--jq",
                            "[(.private or ((.visibility // \"public\") != \"public\")), .full_name, (.parent.full_name // \"\"), (.source.full_name // \"\")] | @tsv"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    fields = p.stdout.rstrip("\n").split("\t")
    if p.returncode != 0 or len(fields) != 4 or fields[0] not in ("true", "false") or not fields[1]:
        return None
    return fields[0] == "true", *[f.lower() for f in fields[1:]]


@functools.lru_cache(maxsize=None)
def commit_in(owner, name, sha):
    """Whether GitHub has commit sha in owner/name now (a fork's own network included): True, False, or None when gh can't
    say (an outage, a timeout or an odd answer is not a 'no'). Asked once a run and never kept."""
    try:
        p = subprocess.run(["gh", "api", "--hostname", "github.com", f"repos/{owner}/{name}/commits/{sha}", "--jq", ".sha"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode == 0:
        return True if p.stdout.strip() == sha else None
    return False if re.search(r"HTTP (404|422)|No commit found", p.stderr) else None


NO_REPLACE = ("--no-replace-objects",)  # a replace ref can't fake a root; a legacy info/grafts file is refused below


def history_gap(repo, bare):
    """None when the repository at repo shares history with every GitHub repository any of its own remotes names (fetch, push
    and extra URLs, as written and after insteadOf: one of its root commits is there), else why not: a `git init` that only
    had a remote added is not a clone of it. A copied root with new commits on top passes: that is a clone with unpublished
    work. Fails closed: gh unable to say, a repository git cannot read."""
    opts = ("--git-dir=.",) if bare else ()
    try:
        urls = [*config_values(repo, r"^remote\..*\.(url|pushurl)$", opts=opts), *urls_in(git_need(repo, *opts, "remote", "-v"))]
        for name in git_need(repo, *opts, "remote").split("\n"):  # every fetch and push URL of each remote, after insteadOf
            if name:
                for push in ((), ("--push",)):
                    urls.extend(git_need(repo, *opts, "remote", "get-url", *push, "--all", "--", name).splitlines())
    except Unreadable:
        return f"{repo} has remotes git cannot read"
    github = []
    for url in dict.fromkeys(urls):
        p = parse_remote(url)
        if not p or p[0] != "github.com" or len(p[1]) != 2:
            return f"{url} is not a plain GitHub OWNER/REPO remote"
        github.append(p[1])
    if not github:
        return None
    grafts = chomp(git_out(repo, *opts, "rev-parse", "--git-path", "info/grafts") or "")
    if grafts and os.path.exists(os.path.join(repo, grafts)):  # core.graftsFile is not honoured by every git: refuse the legacy file
        return f"{repo} has a graft file"
    status, out = git_run(repo, *NO_REPLACE, *opts, "rev-list", "--max-parents=0", "HEAD")
    roots = out.split()
    if status != 0 or not roots:
        return f"{repo} has no commit that is in its remote's history"
    for owner, name in dict.fromkeys(map(tuple, github)):
        found = []
        for r in roots[:8]:  # more than eight roots: only the first eight are asked
            found.append(commit_in(owner, name, r))
            if found[-1]:
                break
        if not found[-1]:
            if None in found:
                return f"gh could not say about {owner}/{name}"
            return f"no commit of {repo} is in {owner}/{name}: not a clone of it"
    return None


def open_entry(full, entries):
    """Whether github.com/owner/repo is named by an open_orgs entry: github.com/owner or github.com/owner/repo."""
    owner = full.split("/", 1)[0]
    return f"github.com/{owner}" in entries or f"github.com/{full}" in entries


OPEN_URL = re.compile(r"^(?:(https|ssh)://(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9.-]+(?::(\d+))?/|"
                      r"(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9.-]+:)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?$")


def open_url_ok(url):
    """Whether url is a plain https or ssh remote (or scp-like) of exactly OWNER/REPO: no query, fragment, odd userinfo,
    other scheme or port, no more path. What git reaches and what parse_remote reads can differ for anything else."""
    m = OPEN_URL.match(url)
    if not m:
        return False
    scheme, port = m.group(1), m.group(2)
    return port is None or (scheme == "https" and port == "443") or (scheme == "ssh" and port in ("22", "443"))


def open_remote(url, entries, work):
    """None when this remote is open (a public GitHub repository an entry names, or a public fork of such ones, none of
    them a work org's), else why not."""
    p = parse_remote(url)
    if not p or p[0] != "github.com" or len(p[1]) != 2 or not open_url_ok(url):
        return f"{url} is not a plain GitHub OWNER/REPO remote"
    info = github_repo(p[1][0], p[1][1])
    if info is None:
        return f"gh could not say about {p[1][0]}/{p[1][1]}"
    private, full, parent, source = info
    for n in (full, parent, source):  # a transfer or an upstream into a work org: work wins over every name gh gives
        if n and is_work("github.com", n.split("/"), work):
            return f"{n} is a work_orgs one"
    if private:
        return f"{full} is private"
    names = [n for n in dict.fromkeys((parent, source)) if n] or [full]  # a fork is judged by what it forks
    for n in names:
        if not open_entry(n, entries):
            return f"{n} is in no open_orgs entry"
        if n != full:  # the upstream's own visibility
            owner, _, name = n.partition("/")
            up = github_repo(owner, name)
            if up is None or up[0]:
                return f"{n} is private or gh could not say"
            for m in up[1:]:  # the upstream may itself have moved into a work org
                if m and is_work("github.com", m.split("/"), work):
                    return f"{m} is a work_orgs one"
            if not open_entry(up[1], entries):
                return f"{up[1]} is in no open_orgs entry"
    return None


def chomp(out):
    """git's one-line answer without its line end only: a folder name may end in a space or even a newline."""
    return out[:-1] if out.endswith("\n") else out


ENV_OVERRIDES = ("GIT_SSH", "GIT_SSH_COMMAND", "GIT_PROXY_COMMAND", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG")
CONFIG_OVERRIDE = re.compile(r"sshcommand|gitproxy|insteadof|\burl\.|\.url\b|pushurl|include|lfs|\.vcs\b|"
                             r"branch\.[^=]*remote|filter\.|customtransfer", re.I)


def env_override():
    """Whether the environment steers git's transport or rewrites URLs (git_run drops GIT_* from what it asks): a
    launcher's GIT_CONFIG_PARAMETERS for commit.gpgsign is harmless, one for core.sshCommand or insteadOf is not."""
    if any(os.environ.get(k) for k in ENV_OVERRIDES):
        return True
    keyed = [v for k, v in os.environ.items() if k.startswith("GIT_CONFIG_KEY_")]
    return any(CONFIG_OVERRIDE.search(v) for v in [os.environ.get("GIT_CONFIG_PARAMETERS", ""), *keyed])


# keys that send git elsewhere than the URL shows: a command, a remote helper, an LFS endpoint or transfer agent, a filter
# program, or a branch whose remote is a URL
TRANSPORT_KEYS = (r"^(core\.(sshcommand|gitproxy)|remote\..*\.(vcs|lfsurl|lfspushurl)|lfs\.(url|pushurl|standalonetransferagent"
                  r"|customtransfer\..*)|lfs\..*\.(url|pushurl)|filter\..*\.(smudge|process)|branch\..*\.(push)?remote)$")
LFS_KEYS = r"^(lfs\..*url|remote\..*\.lfs(push)?url)$"


# the filter commands `git lfs install` writes; git runs a filter through a shell, so anything after them would run too
LFS_FILTER = re.compile(r"git-lfs (?:(?:smudge|clean)(?: --skip)? -- %f|filter-process(?: --skip)?)")


def odd_value(line):
    """Whether a `git config --get-regexp` line is not the harmless kind: a branch's remote that is only a name, or a
    filter that is git-lfs's own."""
    key, _, value = line.partition(" ")
    if key.lower().startswith("branch."):
        return bool(re.search(r"[/:\\]", value))
    if key.lower().startswith("filter."):
        return not LFS_FILTER.fullmatch(value)
    return True


def common_dir(d, *opts):
    """The shared git directory of the repository at d (a linked worktree's is its parent's), links resolved; None when git
    cannot say."""
    out = git_out(d, *opts, "rev-parse", "--git-common-dir")
    if not out or not chomp(out):
        return None
    path = chomp(out)
    return os.path.realpath(path if os.path.isabs(path) else os.path.join(d, path))


def transport_override(d, *opts, shared=None):
    """Whether git at d reaches remotes or objects through something the URL does not show (core.sshCommand, core.gitProxy,
    GIT_SSH, a remote helper, an LFS endpoint or agent, a filter program, config set in the environment). A repository git
    cannot ask counts too: it is not known to be clean. `shared`: the shared git directory when d is a linked worktree of
    the folder's own repository: the `branch.*.remote` lines that file itself holds (`git push -u URL` leaves them) are the
    folder's own state, judged with the folder; every other line counts, includes (onbranch, gitdir) and config.worktree too."""
    if env_override():
        return True
    status, out = git_run(d, *opts, "config", "--show-origin", "-z", "--get-regexp", TRANSPORT_KEYS)
    fields = out.split("\0")  # origin, then "key\nvalue", NUL-ended each: a value with a line break cannot hide its second line
    lines = []
    for origin, entry in zip(fields[0::2], fields[1::2]):
        key, _, value = entry.partition("\n")
        if value.splitlines() not in ([value], []):  # any line break (\n, \r, \x1c, U+2028 ...): the lines are judged apart
            return True
        if shared and key.lower().startswith("branch.") and origin.startswith("file:") and \
                os.path.realpath(os.path.join(d, origin[5:])) == os.path.realpath(os.path.join(shared, "config")):
            continue
        lines.append(f"{key} {value}")
    if status == 0 and not lines:
        status = 1
    if status not in (0, 1) or (status == 0 and any(odd_value(line) for line in lines)):
        return True
    # a committed .lfsconfig points LFS elsewhere, from the work tree, the index or HEAD (a bare repository has HEAD only)
    for source in ((["-f", ".lfsconfig"] if not opts and os.path.lexists(os.path.join(d, ".lfsconfig")) else []),
                   *(["--blob", b] for b in (("HEAD:.lfsconfig",) if opts else (":.lfsconfig", "HEAD:.lfsconfig")))):
        if source:
            status, out = git_run(d, *opts, "config", *source, "--get-regexp", LFS_KEYS)
            if status == 0 and out.strip():
                return True
    return False


def nested_remotes(cwd, written, limit=20000, places=None):
    """-> (remote URLs, ok) of every repository in the tree around the folder that its own git does not list (untracked
    clones, scratch repositories, those inside them, siblings): the walk starts at the outermost enclosing repository's
    top level and goes on past a problem, so a work remote found later is still seen. ok is False when a folder cannot
    be read, a repository has no remote or an odd transport, a symlink leaves the tree, or the walk passes limit."""
    NESTED_REPOS.clear()
    top = chomp(git_out(cwd, "rev-parse", "--show-toplevel") or "")
    topts = ()
    if not top:
        top = bare_root(cwd) or ""  # a bare repository named directly has no top level
        topts = ("--git-dir=.",)
    if not top:
        return [], False
    root = top
    while os.path.dirname(root) != root:
        up = os.path.dirname(root)
        if git_marker_above(up):
            outer = chomp(git_out(up, "rev-parse", "--show-toplevel") or "")
            if not outer or outer == root:
                return [], False
            root = outer
        elif bare_root(up):  # a bare repository (a mirror) that holds this checkout
            root = bare_root(up)
        else:
            break
    urls, seen, real, ok = [], 0, os.path.realpath(root), not transport_override(top, *topts)
    own_common = common_dir(top, *topts)  # a linked worktree of this repository shares its config and remotes

    def same_repo(path, *opts):
        return own_common if own_common is not None and common_dir(path, *opts) == own_common else None

    def fail(err):
        nonlocal ok
        ok = False
    for here, dirs, files in os.walk(root, followlinks=False, onerror=fail):
        seen += 1
        if seen > limit:
            return urls, False
        for d in dirs + files:
            path = os.path.join(here, d)
            if os.path.islink(path):
                target = os.path.realpath(path)
                if places is not None:
                    places.append(target)  # a work_dirs folder or file behind a link still counts
                    LINK_TARGETS.append(target)
                if target != real and not target.startswith(real + os.sep):
                    ok = False  # a link out of the tree: what it holds is not judged
        dirs[:] = [d for d in dirs if d != ".git"]
        bare = (not os.path.lexists(os.path.join(here, ".git")) and os.path.isfile(os.path.join(here, "HEAD"))
                and os.path.isdir(os.path.join(here, "objects")) and os.path.isdir(os.path.join(here, "refs")))
        if os.path.realpath(here) == os.path.realpath(top):
            pass  # the folder itself: its own remotes are judged elsewhere
        elif bare or os.path.lexists(os.path.join(here, ".git")):
            if places is not None:  # recorded before its config is read: a clone kept for work stays work if git cannot read it
                places.append(here)
            NESTED_REPOS.append((here, bare))
            mine = []
            try:
                opts = ("--git-dir=.",) if bare else ()
                found = with_local_remotes(here, mine, written, *opts)  # its own remotes; none: a repository nothing is known of
                every = bare_submodule_urls(here, written) if bare else repo_urls(here, mine, written)  # and its submodules
                if any(os.path.isdir(x) and transport_override(x, shared=same_repo(x)) for x in dict.fromkeys(mine) if x != here):
                    ok = False  # a local mirror or a git dir that rewrites where it fetches from
                    NESTED_UNREADABLE.append(here)
                urls.extend(found)
                if isinstance(every, list):
                    urls.extend(every)
                odd = transport_override(here, *opts, shared=not bare and same_repo(here))
                if not found or not isinstance(every, list) or odd:
                    ok = False
                    if not isinstance(every, list) or odd:
                        NESTED_UNREADABLE.append(here)  # one that cannot be judged: nothing about the folder is confirmed
            except Unreadable:
                ok = False
                NESTED_UNREADABLE.append(here)
            finally:
                if places is not None:  # for the work_dirs check, whatever git could read: a clone or mirror kept for work
                    places.extend(mine)
    return urls, ok


def open_signal(top_dir, urls, written, entries, work, places=()):
    """-> (True | False, why, every remote seen around the folder, as configured and as git uses it)."""
    if urls == UNREADABLE:
        return False, "no repository remote to judge", []
    written = list(written)
    base = list(places)
    nested, ok = nested_remotes(top_dir, written, places=places if isinstance(places, list) else None)
    bare_top = git_out(top_dir, "rev-parse", "--show-toplevel") is None and bare_root(top_dir) is not None
    own = git_out(top_dir, *(("--git-dir=.",) if bare_top else ()), "remote")  # a repository with none (a scratch one inside a clone) is not judged by what is around it
    ok = ok and (own is None or bool(own.strip()))
    ok = ok and not any(os.path.isdir(p) and transport_override(p) for p in dict.fromkeys(base))  # local remotes, git dirs
    NESTED_URLS.extend(nested)
    seen = list(dict.fromkeys(written + list(urls) + nested))  # as written, and as git uses them after insteadOf
    for url in seen:  # a work org behind any remote (a fork's parent, a transfer) beats everything
        why = open_remote(url, entries, work)
        if why and why.endswith("is a work_orgs one"):
            return "work", why, seen
    if not entries:
        return False, "no open_orgs entry", seen
    if not urls:
        return False, "no repository remote to judge", seen
    if not ok:
        return (False, "a folder around this one cannot be read, a repository there has no remote or an odd transport, or "
                "there are too many folders", seen)
    for url in seen:
        why = open_remote(url, entries, work)
        if why:
            return False, why, seen
    for d, is_bare in [(bare_root(top_dir) if bare_top else top_dir, bare_top), *NESTED_REPOS]:
        gap = history_gap(d, is_bare)  # the folder's repository and every one in the tree around it, each against its own remotes
        if gap:
            return False, gap, seen
    return True, "every remote is a public repository named by open_orgs", seen


def is_work(host, segments, work):
    """A work_orgs entry names an owner on any host (`org`), a group or subgroup on a host (`host/org`,
    `host/group/subgroup`) or a whole host (`host.tld`)."""
    if host in work or (segments and segments[0] in work):
        return True
    return any(f"{host}/{'/'.join(segments[:k])}" in work for k in range(1, len(segments)))


def within(path, roots):
    """Whether path is one of roots or below one (real paths)."""
    p = os.path.realpath(path)
    return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def folder_roots(cwd):
    """The folder itself and the checkout it belongs to (also from inside .git or a bare repository) with its shared git dir:
    what the child sees, not the repositories around it."""
    roots = [cwd]
    top = chomp(git_out(cwd, "rev-parse", "--show-toplevel") or "")
    if not top:
        gdir = chomp(git_out(cwd, "rev-parse", "--absolute-git-dir") or "")
        top = os.path.dirname(gdir) if os.path.basename(gdir) == ".git" else gdir or bare_root(cwd) or ""
        if gdir and os.path.isfile(os.path.join(gdir, "commondir")):  # a linked checkout's admin directory, wherever it lives
            try:  # .git/worktrees/NAME: the file gitdir there names the linked checkout's .git file
                with open(os.path.join(gdir, "gitdir"), "rb") as f:
                    top = os.path.dirname(os.path.join(gdir, os.fsdecode(f.read()).rstrip("\n"))) or top
            except OSError:
                pass
    if top:
        roots.append(top)
    common = chomp(git_out(cwd, "rev-parse", "--git-common-dir") or "")
    if common:
        roots.append(os.path.join(cwd, common))
    return roots


def under_work_dir(places, dirs, scope=None):
    """The work_dirs entry (a tree kept for work, whatever the remotes say) that holds any of places, or lies inside one of
    the places in scope (the folder and what is below it: not the repositories around it), by device and inode, so symlinks
    and a case-insensitive file system can't hide one; None when none does."""
    entries = []
    for d in dirs:
        path = os.path.expanduser(d)
        if not os.path.isabs(path):
            print(f"data-group: machine.json work_dirs entry {d!r} is not an absolute path; ignored", file=sys.stderr)
            continue
        try:
            entries.append((d, os.stat(path), path))
        except OSError:
            continue  # no such folder on this machine
    for d, _, path in entries:  # a work_dirs folder inside one of the places (below the folder, or behind a link to a parent)
        up = os.path.realpath(path)
        while True:
            for place in places:
                if scope is not None and not within(place, scope):
                    continue
                try:
                    if os.path.samestat(os.stat(up), os.stat(place)):
                        return d
                except OSError:
                    pass
            parent = os.path.dirname(up)
            if parent == up:
                break
            up = parent
    for place in places:
        p = os.path.realpath(place)
        while entries:
            try:
                st = os.stat(p)
            except OSError:
                st = None
            for d, est, _ in entries:
                if st and os.path.samestat(st, est):
                    return d
            parent = os.path.dirname(p)
            if parent == p:
                break
            p = parent
    return None


NESTED_UNREADABLE = []  # nested repositories git could not read: nothing about the folder is confirmed
NESTED_REPOS = []  # (path, is bare) of the repositories inside or around the folder
NESTED_URLS = []  # the effective remote URLs of the repositories inside the folder
LINK_TARGETS = []  # where symlinks inside the folder lead: a work_dirs folder below one makes the folder work
UNKNOWN = []  # set when git could not read a repository here: the folder's class is unknown, not just unconfirmed
UNCONFIRMED = []  # set when "work" is only the fail-closed answer for a remote gh could not check


def repo_signal(cwd, facts, content=False):
    """-> ("open"|"work"|"personal"|None, why); None says nothing, so the machine's profile is the only guess. Open
    only with content, from open_orgs."""
    def strings(key):
        v = facts.get(key)
        return [x.strip() for x in v if isinstance(x, str) and x.strip()] if isinstance(v, list) else []
    work = {o.lower() for o in strings("work_orgs")}
    mine = {o.lower() for o in strings("personal_owners")}
    places, written = [cwd], []
    NESTED_UNREADABLE.clear()
    NESTED_URLS.clear()
    LINK_TARGETS.clear()
    UNCONFIRMED.clear()
    UNKNOWN.clear()
    urls = repo_urls(cwd, places, written)
    if content and isinstance(urls, list) and not any(
            p and is_work(p[0], p[1], work) for p in map(parse_remote, [*written, *urls])):
        is_open, why, seen = open_signal(cwd, urls, written, {o.lower() for o in strings("open_orgs")}, work, places)
        if is_open == "work":
            return "work", why
        if is_open:
            return "open", why
        for u in seen:  # a work remote found in a nested repository is work, whatever the profile would guess
            p = parse_remote(u)
            if p and is_work(p[0], p[1], work):
                return "work", f"repository {'/'.join([p[0], *p[1][:1]])} (in a repository around this folder)"
    roots = folder_roots(cwd)
    hit = under_work_dir([*places, *roots], strings("work_dirs"), scope=[os.path.realpath(x) for x in (*roots, *LINK_TARGETS)])
    if hit:
        return "work", f"under {hit}"
    if urls == UNREADABLE:
        UNKNOWN.append(cwd)
        return "work", "a repository git cannot read here (ownership, a broken config): treated as work"
    if NESTED_UNREADABLE:  # a repository inside that git cannot read could be a work one
        UNKNOWN.append(cwd)
        return "work", f"a repository inside this folder that git cannot read ({NESTED_UNREADABLE[0]}): treated as work"
    for u in dict.fromkeys(written):  # a URL an insteadOf replaced can still say work; it never says personal
        p = parse_remote(u)
        if p and is_work(p[0], p[1], work):
            return "work", f"repository {'/'.join([p[0], *p[1][:1]])} (as configured)"
    if not urls and not NESTED_URLS:
        return None, "no repository remote"
    parsed = [(u, parse_remote(u)) for u in urls]
    text = ", ".join(sorted({f"{p[0]}/{p[1][0]}" if p and p[1] else (p[0] if p else u) for u, p in parsed}))
    text = text or "(none of its own; the repositories inside it)"
    if any(p and is_work(p[0], p[1], work) for _, p in parsed):
        return "work", f"repository {text}"
    unknown = foreign = False
    for _, p in parsed + [(u, parse_remote(u)) for u in dict.fromkeys(NESTED_URLS)]:
        # GitHub remotes, nested repositories' too: moved to, or a fork of, a work repository or anyone else's?
        if p and p[0] == "github.com" and len(p[1]) >= 2 and (work or p[1][0] in mine):
            owners = repo_owners(p[1][0], p[1][1])
            if owners is None:
                unknown = True
            elif any(is_work(p[0], [o, p[1][1]], work) for o in owners):
                return "work", f"repository {text} (owned by or forked from {', '.join(sorted(owners))})"
            elif any(o not in mine for o in owners - {p[1][0]}):
                foreign = True
    if unknown and work:  # with work orgs configured, a possible fork of one is treated as work until gh can say
        UNCONFIRMED.append(text)
        return "work", f"repository {text} (gh could not say whether it is a fork of a work repository)"
    if unknown or foreign:  # a fork of someone else's repository (an employer's, when work_orgs is empty) isn't yours
        note = "moved to or forked from another owner" if foreign else "gh could not check forks"
        return None, f"repository {text}: {note}"
    if not urls:  # no remote of its own: what only the repositories inside it say is not enough
        return None, "no repository remote"
    inside = [(u, parse_remote(u)) for u in dict.fromkeys(NESTED_URLS)]
    if any(p is None or p[0] != "github.com" or len(p[1]) < 2 or p[1][0] not in mine for _, p in parsed + inside):
        return None, f"repository {text} is not a personal_owners one"  # only GitHub's fork parents are checked
    return "personal", f"repository {text}"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="data-group", allow_abbrev=False)
    parser.add_argument("--dir", required=True)
    parser.add_argument("--content", action="store_true",
                        help="answer open, internal or personal (delegate's data mark) instead of work or personal")
    parser.add_argument("--strict", action="store_true",
                        help="with --content: exit 4 for any answer the machine's profile alone gave (guessed personal, or internal on a work machine)")
    args = parser.parse_args(argv)
    if args.strict and not args.content:
        parser.error("--strict needs --content")
    try:  # from inside D, so that git and ssh -G see what a session started there would
        os.chdir(os.path.expanduser(args.dir))
    except OSError as e:
        print(f"data-group: error: --dir {args.dir}: {e.strerror}", file=sys.stderr)
        return 2
    facts = machine_facts()
    group, why = repo_signal(os.getcwd(), facts, args.content)
    mark = {"work": "internal"} if args.content else {}
    if group:
        print(f"data-group: {mark.get(group, group)} ({why})", file=sys.stderr)
        print(mark.get(group, group))
        # --content: internal only because gh could not check a fork (an outage) is not confirmed: exit 5 says so, with
        # the strict answer printed, so a caller that needs a confirmed class (a scheduler's checkout class) refuses it
        if args.content and group == "work" and UNKNOWN:
            return 6  # git could not read a repository here: the class is unknown (launchers refuse; no 0 for a strict caller)
        return 5 if args.content and UNCONFIRMED and group == "work" else 0
    if facts.get("profile") == "personal":
        print(f"data-group: only this machine's profile says personal ({why})", file=sys.stderr)
        return 4
    if args.strict:
        print(f"data-group: only this machine's profile says internal ({why}): not confirmed", file=sys.stderr)
        return 4
    print(f"data-group: {mark.get('work', 'work')} (this machine's profile; {why})", file=sys.stderr)
    print(mark.get("work", "work"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
