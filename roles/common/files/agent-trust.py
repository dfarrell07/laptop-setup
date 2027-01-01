#!/usr/bin/env python3
"""Pre-trust directories in an agent CLI's own state file, so it does not ask "trust this folder?" there.

Usage: agent-trust.py claude|codex|agy STATE_FILE [--check] [--remove|--revoke] DIR...

  claude  .claude.json: projects[DIR].hasTrustDialogAccepted = true
  codex   config.toml:  [projects."DIR"] trust_level = "trusted" (an existing [projects."DIR"] table is left alone)
  agy     antigravity-cli/settings.json: DIR appended to trustedWorkspaces

Only adds trust and changes nothing else; --remove instead takes back the trust entries for DIR (agent-start, for the
worktrees it removes): Claude's project entry, agy's workspace, and a Codex table only in the exact form this adds. --revoke is for a folder that outlives the session: the same, but
Claude's project entry stays with only its trust flag withdrawn. A missing state file is left missing (the tool creates it
on first run; the next provisioning run adds the entries). The tools rewrite these files while running, so the write
is skipped, not forced, when the file changes between reading and replacing it. Prints "changed", "unchanged",
"missing" or "busy"; with --check for Codex, when nothing would be added, also "declined" when some DIR already has a [projects."DIR"] table whose trust_level is
not "trusted" (the owner's choice, so no trust). Adding never touches such a table and still adds the DIRs that have none.
"""
import json
import os
import re
import sys
import tempfile


def claude(text, dirs):
    data = json.loads(text)
    projects = data.setdefault('projects', {})
    for path in dirs:
        # A new entry gets the structural fields Claude Code itself writes for a project, so nothing reads a
        # missing list or map.
        entry = projects.setdefault(path, {
            'allowedTools': [], 'mcpContextUris': [], 'mcpServers': {}, 'enabledMcpjsonServers': [],
            'disabledMcpjsonServers': [], 'hasClaudeMdExternalIncludesApproved': False,
            'hasClaudeMdExternalIncludesWarningShown': False})
        entry['hasTrustDialogAccepted'] = True
    return json.dumps(data, indent=2, ensure_ascii=False) + '\n'


def claude_remove(text, dirs):
    data = json.loads(text)
    for path in dirs:
        data.get('projects', {}).pop(path, None)
    return json.dumps(data, indent=2, ensure_ascii=False) + '\n'


def claude_revoke(text, dirs):
    data = json.loads(text)
    for path in dirs:
        entry = data.get('projects', {}).get(path)
        if entry and entry.get('hasTrustDialogAccepted'):
            entry['hasTrustDialogAccepted'] = False
    return json.dumps(data, indent=2, ensure_ascii=False) + '\n'


def agy_remove(text, dirs):
    data = json.loads(text)
    if isinstance(data.get('trustedWorkspaces'), list):
        data['trustedWorkspaces'] = [path for path in data['trustedWorkspaces'] if path not in dirs]
    return json.dumps(data, indent=2, ensure_ascii=False) + '\n'


def codex_remove(text, dirs):
    import tomllib  # Python 3.11+, needed for Codex only
    new = text
    for path in dirs:
        new = new.replace('\n[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(path), '\n')
    if new == text:
        return text
    old = tomllib.loads(text)
    expected = dict(old, projects={k: v for k, v in old.get('projects', {}).items() if k not in dirs})
    got = tomllib.loads(new)
    if dict(got, projects=got.get('projects', {})) != expected:
        sys.exit('agent-trust: could not remove project trust safely; remove [projects."DIR"] tables by hand')
    return new


def codex_declined(text, dirs):
    import tomllib
    try:
        projects = tomllib.loads(text).get('projects', {})
    except ValueError:  # the editor reports a file that does not parse
        return False
    # the tools key trust by the resolved path, so a table naming a link is the owner's word for its target too
    refused = set()
    for key, value in projects.items():
        if not (isinstance(value, dict) and value.get('trust_level') == 'trusted'):
            refused.update((key, os.path.realpath(key)))
    return any(path in refused for path in dirs)


def agy(text, dirs):
    data = json.loads(text)
    trusted = data.setdefault('trustedWorkspaces', [])
    if not isinstance(trusted, list):
        sys.exit('agent-trust: trustedWorkspaces is not a list')
    trusted.extend(path for path in dirs if path not in trusted)
    return json.dumps(data, indent=2, ensure_ascii=False) + '\n'


def codex(text, dirs):
    import tomllib  # Python 3.11+, needed for Codex only, so Claude and agy work on an older python3 too
    old = tomllib.loads(text)
    projects = old.get('projects', {})
    missing = [path for path in dirs if path not in projects]
    if not missing:
        return text
    tables = ''.join('\n[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(path) for path in missing)
    new = text if not text or text.endswith('\n') else text + '\n'
    new += tables
    expected = dict(old, projects=dict(projects, **{path: {'trust_level': 'trusted'} for path in missing}))
    try:
        ok = tomllib.loads(new) == expected
    except tomllib.TOMLDecodeError:  # for example projects = {...} as an inline table
        ok = False
    if not ok:
        sys.exit('agent-trust: could not add project trust safely; add [projects."DIR"] tables by hand')
    return new


EDITORS = {'claude': claude, 'codex': codex, 'agy': agy}
REMOVERS = {'claude': claude_remove, 'codex': codex_remove, 'agy': agy_remove}
REVOKERS = dict(REMOVERS, claude=claude_revoke)


def main(argv):
    args = [a for a in argv[1:] if a not in ('--check', '--remove', '--revoke')]
    check = '--check' in argv
    edit = REMOVERS if '--remove' in argv else REVOKERS if '--revoke' in argv else EDITORS
    if len(args) < 2 or args[0] not in EDITORS:
        sys.exit('agent-trust: usage: claude|codex|agy STATE_FILE [--check] [--remove|--revoke] DIR...')
    kind, path = args[0], os.path.realpath(args[1])
    for d in args[2:]:
        if not d.startswith('/') or re.search(r'[\x00-\x1f\x7f]', d):
            sys.exit('agent-trust: %r is not an absolute path' % d)
    # The tools key trust by the resolved path, so a directory under a symlink (~/src -> /data/src) is trusted
    # under both spellings.
    normal = [os.path.normpath(d) for d in args[2:]]
    dirs = list(dict.fromkeys(normal + [os.path.realpath(d) for d in normal]))
    if not os.path.exists(path):
        print('missing')
        return
    before = os.stat(path)
    with open(path, encoding='utf-8') as handle:
        old = handle.read()
    # A folder the owner lists as not trusted, under either spelling, is left alone whole: the other spelling is not added either
    declined = set()
    if kind == 'codex' and edit is EDITORS:
        for d in normal:
            spellings = [d, os.path.realpath(d)]
            if codex_declined(old, spellings):
                declined.update(spellings)
    dirs = [d for d in dirs if d not in declined]
    try:
        new = edit[kind](old, dirs) if dirs else old
    except ValueError as error:  # tomllib.TOMLDecodeError is a ValueError
        sys.exit('agent-trust: %s does not parse (%s); left unchanged' % (path, error))
    if kind != 'codex' and json.loads(new) == json.loads(old):
        new = old  # already trusted: keep the tool's own formatting
    changed = new != old
    if check and not changed and declined:
        print('declined')
        return
    if changed and not check:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.agent-trust-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(new)
            os.chmod(tmp, 0o600)
            now = os.stat(path)
            if (now.st_mtime_ns, now.st_size, now.st_ino) != (before.st_mtime_ns, before.st_size, before.st_ino):
                print('busy')  # a running session rewrote it; the next run adds the entries
                return
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    print('changed' if changed else 'unchanged')


if __name__ == '__main__':
    main(sys.argv)
