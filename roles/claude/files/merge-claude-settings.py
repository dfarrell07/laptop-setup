#!/usr/bin/env python3
"""Merge the Ansible-managed Claude Code security policy into a user settings.json.

Usage: merge-claude-settings.py SETTINGS_JSON [--check] [--remove-legacy LOCAL_JSON] [--defaults JSON]
       [--retire JSON_LIST] < policy.json

Prints "changed" or "unchanged". Exits non-zero (and leaves the file alone) when
the existing file or the policy is not a JSON object.

Merge rules: user keys are kept; permissions.deny is the de-duplicated union
(policy entries first, retired policy entries dropped); permissions.allow/ask stay the user's; hooks keep the user's
entries and replace earlier managed ones (a hook running the same script as a policy hook, or a RETIRED_HOOKS one); every other policy
key (sandbox, enableAllProjectMcpServers, crossSessionInbound, env keys) overrides
the user's value, merging dictionaries recursively. --defaults (plugin declarations, remoteControlAtStartup)
only adds absent keys, absent marketplace or plugin entries and an entry's absent keys (autoUpdate), so a
user's value, including a disabled plugin or a marketplace's own source, is never changed. --retire names further deny entries to drop
(claude_retired_deny) unless the policy itself still denies them.
"""
import json
import os
import shlex
import sys
import tempfile
import time

# Earlier policy entries that are no longer written: //proc globs break the Linux sandbox (one bind mount per process).
RETIRED_DENY = {'%s(//proc/*/%s)' % (tool, leaf) for tool in ('Read', 'Edit')
                for leaf in ('environ', 'cmdline', 'mem', 'maps', 'smaps', 'fd/**')}
# Earlier policy hooks (script file names) that the policy no longer runs: a settings.json still naming one would run a
# script that a later release stops deploying, and a missing hook script is a blocking error on every call.
RETIRED_HOOKS = {'file-heredoc-guard.py', 'background-guard.py'}
POLICY_KEYS = {'env', 'sandbox', 'cleanupPeriodDays', 'enableAllProjectMcpServers', 'permissions'}


def fail(message):
    sys.exit('merge-claude-settings: ' + message)


def load_object(text, what):
    try:
        value = json.loads(text)
    except ValueError as exc:
        fail('%s is not valid JSON (%s); refusing to overwrite it' % (what, exc))
    if not isinstance(value, dict):
        fail('%s is not a JSON object; refusing to overwrite it' % what)
    return value


def deep_merge(base, override):
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def fill_missing(base, defaults, depth=3):
    """Add absent keys down to `depth` levels: top-level keys, entries (a marketplace or plugin id) and an
    entry's own keys (a marketplace's autoUpdate). A value that exists is the user's and is never changed,
    and an existing entry's nested values (its source) are never mixed with the defaults."""
    result = dict(base)
    for key, value in defaults.items():
        if key not in result:
            result[key] = value
        elif depth > 1 and isinstance(value, dict) and isinstance(result[key], dict):
            result[key] = fill_missing(result[key], value, depth - 1)
    return result


def hook_words(hook):
    """The words of a hook's command, or [] (not a dict, no command, unbalanced quotes: the user's)."""
    try:
        return shlex.split(hook.get('command', ''))
    except (AttributeError, ValueError):
        return []


def hook_script(hook):
    """The script a hook command runs (its last word), or None."""
    return (hook_words(hook) or [None])[-1]


def is_retired_hook(hook, managed):
    """Whether hook is an earlier copy of a retired hook of ours: a command hook that runs, as exactly the command the
    policy's own hooks use (same interpreter and flags), a RETIRED_HOOKS file in the policy's hook folder, whatever its group's
    matcher (a missing script blocks every call it matches). Not a user's `printf %s .../background-guard.py` or a user's
    script of that name elsewhere."""
    words = hook_words(hook)
    if not words or hook.get('type') != 'command':
        return False
    return os.path.basename(words[-1]) in RETIRED_HOOKS and any(
        words[:-1] == m[:-1] and os.path.dirname(os.path.normpath(words[-1])) == os.path.dirname(os.path.normpath(m[-1]))
        for m in managed)


def merge_hooks(current, policy_hooks):
    """Per event: the user's matcher groups without earlier copies of the policy's hooks (same script), then the
    policy's groups. A group left with no hooks is dropped; anything else is kept as it is."""
    result = dict(current) if isinstance(current, dict) else {}
    for event, groups in policy_hooks.items():
        commands = [w for w in (hook_words(h) for g in groups for h in g.get('hooks', [])) if w]  # a prompt hook has none
        managed = {w[-1] for w in commands}
        existing = result.get(event)
        existing = [existing] if isinstance(existing, dict) else existing  # one group written without its list
        kept = []
        for group in existing if isinstance(existing, list) else []:
            if isinstance(group, dict) and isinstance(group.get('hooks'), list) and group['hooks']:
                hooks = [h for h in group['hooks'] if hook_script(h) not in managed and not is_retired_hook(h, commands)]
                if not hooks:
                    continue
                group = dict(group, hooks=hooks)
            kept.append(group)
        result[event] = kept + list(groups)
    return result


def merge(existing, policy, retire=()):
    policy = dict(policy)
    perms = policy.pop('permissions', {})
    hooks = policy.pop('hooks', None)
    merged = deep_merge(existing, policy)
    if hooks is not None:
        merged['hooks'] = merge_hooks(existing.get('hooks'), hooks)
    current = merged.get('permissions', {})
    if not isinstance(current, dict):
        fail('existing "permissions" is not an object; refusing to overwrite it')
    user_deny = current.get('deny', [])
    if not isinstance(user_deny, list) or not all(isinstance(d, str) for d in user_deny):
        fail('existing "permissions.deny" is not a list of strings; refusing to overwrite it')
    retired = (RETIRED_DENY | set(retire)) - set(perms.get('deny', []))
    deny = [d for d in dict.fromkeys(list(perms.get('deny', [])) + user_deny) if d not in retired]
    out_perms = deep_merge(current, {k: v for k, v in perms.items() if k not in ('deny', 'allow', 'ask')})
    for key in ('allow', 'ask'):
        if key not in current and key in perms:
            out_perms[key] = perms[key]
    out_perms['deny'] = deny
    merged['permissions'] = out_perms
    return merged


def is_legacy_policy_file(data):
    perms = data.get('permissions', {})
    return (set(data) <= POLICY_KEYS and 'sandbox' in data and isinstance(perms, dict)
            and set(perms) <= {'deny'})


def read_text(path):
    """The file's text, or None when it does not exist."""
    try:
        with open(path, encoding='utf-8') as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def write_settings(path, old_text, new_text):
    """Replace path with new_text unless it no longer holds old_text (then False: merge again). The previous text is
    kept in a unique .bak file; no temporary file is left behind on any failure."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or '.', prefix='.settings-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(new_text)
        os.chmod(tmp, 0o600)
        backup = None
        if old_text is not None:
            stamp = time.strftime('%Y%m%dT%H%M%S')
            for attempt in range(100):
                backup = '%s.bak-%s%s' % (path, stamp, '-%d' % attempt if attempt else '')
                try:
                    bfd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    break
                except FileExistsError:
                    continue
            else:
                fail('could not create a unique backup name for ' + path)
            with os.fdopen(bfd, 'w', encoding='utf-8') as handle:
                handle.write(old_text)
        if read_text(path) != old_text:  # changed since it was read: this backup and text are stale
            if backup:
                os.unlink(backup)
            os.unlink(tmp)
            return False
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:  # already replaced into place or removed above
            pass
        raise
    return True


def main(argv):
    args = argv[1:]
    check = '--check' in args
    options = {}
    for name in ('--remove-legacy', '--defaults', '--retire'):
        if name in args:
            index = args.index(name)
            if index + 1 >= len(args):
                fail(name + ' needs a value')
            options[name] = args[index + 1]
            del args[index:index + 2]
    legacy = options.get('--remove-legacy')
    defaults = load_object(options.get('--defaults', '{}'), '--defaults')
    try:
        retire = json.loads(options.get('--retire', '[]'))
    except ValueError as exc:
        fail('--retire is not valid JSON (%s)' % exc)
    if not isinstance(retire, list) or not all(isinstance(entry, str) for entry in retire):
        fail('--retire must be a JSON list of strings')
    args = [a for a in args if a != '--check']
    if len(args) != 1:
        fail('usage: SETTINGS_JSON [--check] [--remove-legacy LOCAL_JSON] [--defaults JSON] [--retire JSON_LIST] < policy.json')
    # Write through a symlinked settings.json instead of replacing the link.
    path = os.path.realpath(args[0])
    policy = load_object(sys.stdin.read(), 'policy')
    # Claude Code writes settings.json too: merge again when it changed after the read, so no edit is lost.
    for _ in range(5):
        old_text = read_text(path)
        existing = load_object(old_text, path) if old_text else {}
        new_text = json.dumps(fill_missing(merge(existing, policy, retire), defaults), indent=2) + '\n'
        changed = old_text is None or existing != json.loads(new_text) or \
            (os.stat(path).st_mode & 0o777) != 0o600
        if not changed or check or write_settings(path, old_text, new_text):
            break
    else:
        fail(path + ' kept changing while the policy was merged into it; nothing written: run the same make apply '
             'again')
    if legacy and os.path.exists(legacy):
        try:
            with open(legacy, encoding='utf-8') as handle:
                data = json.load(handle)
        except ValueError:
            data = None
        if isinstance(data, dict) and is_legacy_policy_file(data):
            changed = True
            if not check:
                os.remove(legacy)
    print('changed' if changed else 'unchanged')


if __name__ == '__main__':
    main(sys.argv)
