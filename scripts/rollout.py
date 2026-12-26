#!/usr/bin/env python3
"""Chunk registry helper: validate rollout_enable, print --skip-tags, print status.

A chunk's name is its Ansible tag. rollout_enable (config.yml) is 'all' or a list of chunk
names; every other chunk is skipped with --skip-tags. Exit status 2 means invalid input.
"""
import argparse
import difflib
import json
import platform
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = ROOT / 'group_vars/all/rollout.yml'
CONFIG = ROOT / 'config.yml'
RISKS = ('low', 'medium', 'high')
NAME = re.compile(r'^[a-z][a-z0-9_]*$')
RESERVED = {'all', 'always', 'become', 'common', 'never', 'secret', 'system', 'tagged', 'untagged'}  # tags with a meaning of their own


class RolloutError(Exception):
    pass


def type_name(value):
    """Plain builtin type name (ansible's YAML loader returns str subclasses)."""
    return next(t.__name__ for t in type(value).__mro__ if t.__module__ == 'builtins')


def load_yaml(path, parser=None):
    path = Path(path)
    if not path.exists():
        return {}
    if parser is None:
        try:
            from ansible.parsing.dataloader import DataLoader
        except Exception as error:  # not installed, or too old for this Python (an AttributeError)
            raise RolloutError(f'{path.name} needs ansible to be read, which does not load in {sys.executable} '
                               f'({type(error).__name__}); run make bootstrap') from None
    try:
        text = path.read_text()
        data = DataLoader().load(text, show_content=False) if parser is None else parser(text)
    except OSError as error:
        raise RolloutError(f'cannot read {path}: {error.strerror}') from None
    except Exception as error:  # ansible raises several parser error types
        raise RolloutError(f'{path.name} is not valid YAML ({type(error).__name__}); fix it and retry') from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise RolloutError(f'{path.name} must contain a mapping')
    return data


def load_catalog(registry=REGISTRY, parser=None):
    """Return (catalog, default) with the catalog validated; order is the file order."""
    data = load_yaml(registry, parser)
    catalog = data.get('rollout_catalog')
    if not isinstance(catalog, dict) or not catalog:
        raise RolloutError('rollout_catalog must be a non-empty mapping')
    seen = []
    for name, entry in catalog.items():
        if not isinstance(name, str) or not NAME.fullmatch(name) or name in RESERVED:
            raise RolloutError(f'chunk name {name!r} must match {NAME.pattern} and not be a reserved tag (it is an Ansible tag)')
        if not isinstance(entry, dict):
            raise RolloutError(f'chunk {name}: entry must be a mapping')
        if not isinstance(entry.get('desc'), str) or not entry['desc']:
            raise RolloutError(f'chunk {name}: desc is required')
        if entry.get('risk') not in RISKS:
            raise RolloutError(f'chunk {name}: risk must be one of {", ".join(RISKS)}')
        for field in ('requires', 'verify', 'verify_macos', 'paths', 'user_paths'):
            value = entry.get(field, [])
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise RolloutError(f'chunk {name}: {field} must be a list of strings')
        for flag in ('linux_only', 'secrets', 'sudo', 'nosudo', 'sudo_macos'):
            if not isinstance(entry.get(flag, False), bool):
                raise RolloutError(f'chunk {name}: {flag} must be true or false')
        full = entry.get('owner_checks_full', [])
        if not isinstance(full, list) or not set(full) <= {'linux', 'macos'}:
            raise RolloutError(f'chunk {name}: owner_checks_full must be a list of linux and macos')
        for need in entry.get('requires', []):
            if need not in seen:
                raise RolloutError(f'chunk {name}: requires {need}, which must be listed earlier')
        seen.append(name)
    return catalog, data.get('rollout_enable', 'all')


RENAMED_CHUNKS = {'agents_fleet': 'agents_swarm'}


def suggest(name, known):
    renamed = RENAMED_CHUNKS.get(name)
    if renamed and renamed in known:
        return f" (renamed to '{renamed}')"
    close = difflib.get_close_matches(name, known, n=1)
    return f" (did you mean '{close[0]}'?)" if close else ''


def enabled_chunks(catalog, setting):
    """Resolve rollout_enable to the enabled chunk names in registry order; raise on bad input."""
    names = list(catalog)
    if setting == 'all':
        return names
    if not isinstance(setting, list) or not all(isinstance(v, str) for v in setting):
        raise RolloutError(f"config.yml: rollout_enable is {setting!r} ({type_name(setting)}); use 'all' or a list of chunk names "
                           f"such as [packages, ssh_client] (make status shows them all)")
    unknown = [v for v in setting if v not in catalog]
    if unknown:
        hints = '; '.join(f"unknown chunk '{v}'{suggest(v, names)}" for v in unknown)
        raise RolloutError(f"rollout_enable: {hints}. Valid: {' '.join(names)}")
    if len(set(setting)) != len(setting):
        dup = sorted({v for v in setting if setting.count(v) > 1})
        raise RolloutError(f"rollout_enable lists a chunk twice: {' '.join(dup)}")
    wanted = set(setting)
    missing = [f'{n} needs {r}' for n in names if n in wanted
               for r in catalog[n].get('requires', []) if r not in wanted]
    if missing:
        raise RolloutError('rollout_enable is missing prerequisites (add them): ' + '; '.join(missing))
    return [n for n in names if n in wanted]


def resolve(registry=REGISTRY, config=CONFIG, parser=None):
    catalog, default = load_catalog(registry, parser)
    setting = load_yaml(config, parser).get('rollout_enable', default)
    return catalog, enabled_chunks(catalog, setting)


def checks_for(entry, linux=None):
    """Smoke checks proving a chunk applied on this OS: verify, plus verify_macos on macOS."""
    linux = host_is_linux() if linux is None else linux
    return entry.get('verify', []) + ([] if linux else entry.get('verify_macos', []))


def needs_sudo(entry, linux=None):
    """Whether applying the chunk asks for sudo here: sudo (default true), except on macOS when sudo_macos is false."""
    linux = host_is_linux() if linux is None else linux
    return entry.get('sudo', True) and (linux or entry.get('sudo_macos', True))


def host_is_linux():
    return platform.system() == 'Linux'


def checks_are_full(entry, linux=None):
    """True when the chunk's no-root checks cover every root and key task on this platform (catalog owner_checks_full)."""
    linux = host_is_linux() if linux is None else linux
    return ('linux' if linux else 'macos') in entry.get('owner_checks_full', [])


def not_here(catalog, chunks, linux=None):
    """Chunks among `chunks` whose roles do nothing on this OS (linux_only on macOS)."""
    if host_is_linux() if linux is None else linux:
        return []
    return [n for n in chunks if catalog[n].get('linux_only')]


def skip_tags(catalog, enabled):
    return [n for n in catalog if n not in enabled]


def closure(catalog, name):
    """Chunks that name transitively requires (they may host its tasks through inherited tags)."""
    seen, todo = set(), list(catalog[name].get('requires', []))
    while todo:
        need = todo.pop()
        if need not in seen:
            seen.add(need)
            todo.extend(catalog[need].get('requires', []))
    return seen


def require_enabled(catalog, enabled, name):
    if name not in catalog:
        raise RolloutError(f"unknown chunk '{name}'{suggest(name, list(catalog))}. Valid: {' '.join(catalog)}")
    if name not in enabled:
        raise RolloutError(f"chunk '{name}' is not enabled; add it to rollout_enable in config.yml (make status shows the list)")


def chunk_selection(catalog, name):
    """The --tags value and skipped tags that select exactly one chunk (see chunk_args)."""
    system = name.startswith('sys_')
    required = closure(catalog, name)
    keep = {name} | (required if not system else {n for n in required if not n.startswith('sys_')})
    return f"common,{'system' if system else name}", [n for n in catalog if n not in keep]


def needs_key(catalog, enabled, name, config=None, linux=None):
    """Whether `make apply CHUNK=name` reads the vault (a YubiKey touch) with these settings.

    A chunk marked secrets may select no secret field here (agents on a personal profile has no API
    key or Jira token to install); pre-flight then loads no vault, and the apply asks for no touch.
    """
    if not catalog[name].get('secrets', False):
        return False
    if config is None:
        config = machine_settings()
        if config is None:
            return True  # unreadable settings: assume the touch rather than hide a step
    tags, skip = chunk_selection(catalog, name)
    try:
        return bool(secret_fields(catalog, enabled, [tags], skip, config, linux, grub_eligible=lambda: cached_grub_eligible(config)))
    except (RolloutError, OSError):
        return True  # a setting or host file it cannot judge: assume the touch rather than hide a step


_GRUB_ELIGIBLE = {}


def cached_grub_eligible(config):
    """host_grub_eligible once per process and CA path setting: status reports ask for every chunk, and on RHEL it runs
    systemctl. The cache is process-wide; a test that changes the host answer clears _GRUB_ELIGIBLE."""
    paths = (config or {}).get('csb_ca_cert_paths')
    key = repr(paths)
    if key not in _GRUB_ELIGIBLE:
        _GRUB_ELIGIBLE[key] = host_grub_eligible(config)
    return _GRUB_ELIGIBLE[key]


def chunk_args(catalog, enabled, name, linux=None, no_sudo=False):
    """Extra ansible-playbook arguments that apply exactly one enabled chunk.

    no_sudo (make NOSUDO=1): run a sudo chunk without a password, skipping its become-tagged (root-only)
    tasks. Everything else applies; a later run with sudo applies the rest.
    """
    require_enabled(catalog, enabled, name)
    if not_here(catalog, [name], linux):
        raise RolloutError(f"'{name}' is Linux-only: its roles do nothing on this OS, so there is nothing to plan or apply")
    system = name.startswith('sys_')
    if no_sudo and (system or not catalog[name].get('nosudo', True)):
        raise RolloutError(f"'{name}': every task needs root, so NOSUDO=1 would apply nothing; run it with sudo")
    # System sub-chunks share the `system` role tag (its untagged prerequisites must run), so they are
    # selected by complement; every other chunk is selected by its own tag. Required chunks stay unskipped:
    # intra-role features inherit their parent's tag (login_shell inside desktop) and a system chunk must still
    # keep required non-system chunks unskipped for tasks selected by their inherited tags. Other
    # system chunks stay skipped, because the `system` tag would otherwise select them too.
    tags, skip = chunk_selection(catalog, name)
    sudo = needs_sudo(catalog[name], linux) and not no_sudo
    if not sudo:
        skip.append('become')
    args = ['--tags', tags]
    if skip:
        args += ['--skip-tags', ','.join(skip)]
    if sudo:
        args.append('--ask-become-pass')
    return args


# Only public switches belong here. Secret values never participate in key selection.
SECRET_SETTINGS = ('profile', 'notes_enabled', 'system_grub_password_enabled', 'codex_enabled',
                   'codex_work_login_enabled', 'notes_transcrypt_enabled', 'drive_sync_oauth_enabled', 'drive_sync_seed_tokens',
                   'acli_login_enabled', 'swarm_gh_token_enabled', 'acli_site', 'containers_registry_login_enabled',
                   'drive_sync_accounts', 'drive_sync_readonly_accounts', 'ssh_rh_git_key_enabled', 'containers_macos_machine_enabled',
                   'containers_macos_machine_registries', 'csb_ca_cert_paths')


def enabled_switch(config, name, default=False):
    value = config.get(name, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ('true', 'yes', 'on', '1', 'false', 'no', 'off', '0'):
        return value.lower() in ('true', 'yes', 'on', '1')
    raise RolloutError(f'{name} must be true or false')


def host_grub_eligible(config=None):
    """Mirror the GRUB RHEL CSB guard before eager CLI password loading.

    Play 0 supplies the authoritative gathered-fact result instead. For the
    wrapper only RHEL needs the CSB unit/CA probes (same criteria as csb_detect).
    """
    release = Path('/etc/os-release')
    if not release.exists() or not re.search(r'^ID=["\']?rhel["\']?$', release.read_text(), re.M):
        return True
    variables = load_yaml(ROOT / 'group_vars/all/vars.yml')
    anchors = Path('/etc/pki/ca-trust/source/anchors')
    paths = (config or {}).get('csb_ca_cert_paths', variables.get('csb_ca_cert_paths', []))
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise RolloutError('csb_ca_cert_paths must be a list of paths')
    has_ca = any(Path(path).exists() for path in paths) or any(anchors.glob('*RH*IT*Root*CA*')) or any(anchors.glob('*RH*Eng*CA*'))
    if not has_ca:
        return True
    try:
        unit = subprocess.run(['systemctl', 'list-unit-files', 'fapolicyd.service'],
                              capture_output=True, text=True, timeout=10, check=False)
        return not (unit.returncode == 0 and 'fapolicyd.service' in unit.stdout)
    except (OSError, subprocess.TimeoutExpired):
        return True  # let Play 0 resolve eligibility; never silently omit a required secret


def secret_fields(catalog, enabled, tags=(), skipped=(), config=None, linux=None, grub_eligible=None):
    """Fields read by the effective secret tasks, after role tags and chunk exclusions.

    A skipped inherited tag suppresses the task even when another tag selects it. Keep
    this aligned with the static tag/registry regression in test-keyless.py.
    """
    config = config or {}
    for switch in SECRET_SETTINGS:
        if switch not in ('profile', 'acli_site', 'drive_sync_accounts', 'drive_sync_readonly_accounts', 'containers_macos_machine_registries', 'csb_ca_cert_paths') and switch in config:
            enabled_switch(config, switch)
    linux = host_is_linux() if linux is None else linux
    tags = {tag.strip() for group in tags for tag in group.split(',') if tag.strip()} or {'all'}
    skipped = {tag.strip() for group in skipped for tag in group.split(',') if tag.strip()}
    if 'secret' in tags:
        raise RolloutError("secret is skip-only; use NOKEY=1 or --skip-tags secret, never --tags secret")
    skipped.update(skip_tags(catalog, enabled))
    skipped.update(not_here(catalog, list(catalog), linux))
    if skipped.intersection({'secret', 'all', 'tagged'}):
        return []

    def selected(*inherited):
        inherited = set(inherited) | {'secret'}
        return not inherited.intersection(skipped) and bool(tags.intersection(inherited | {'all', 'tagged'}))

    fields = set()
    if selected('ssh', 'ssh_client'):
        fields.update(('vault_ssh_auth_key', 'vault_ssh_auth_key_pub', 'vault_ssh_signing_key', 'vault_ssh_signing_key_pub'))
        if config.get('profile', 'work') == 'work' and enabled_switch(config, 'ssh_rh_git_key_enabled', True):
            fields.add('vault_rh_git_key')
    # Only a selected authorized_keys writer needs the vault's replacement keys.
    if selected('ssh', 'ssh_client', 'ssh_authorized_keys'):
        fields.add('vault_ssh_auth_key_pub')
    if selected('notes', 'repos') and enabled_switch(config, 'notes_enabled') and enabled_switch(config, 'notes_transcrypt_enabled', True):
        fields.add('vault_notes_transcrypt_password')
    if selected('codex', 'agents') and config.get('profile', 'work') == 'work' and enabled_switch(config, 'codex_enabled', True) and enabled_switch(config, 'codex_work_login_enabled', True):
        fields.add('vault_codex_api_key')
    site = config.get('acli_site', 'redhat.atlassian.net' if config.get('profile', 'work') == 'work' else '')
    if selected('claude', 'agents', 'acli') and enabled_switch(config, 'acli_login_enabled', True) and site:
        fields.add('vault_acli_api_token')
    # Optional: load_secrets.yml checks its shape when set; an empty or absent value is not a failure (swarm_gh.yml)
    if selected('claude', 'agents', 'swarm_gh') and enabled_switch(config, 'swarm_gh_token_enabled', config.get('profile', 'work') == 'work'):
        fields.add('vault_gh_review_token')
    if (selected('containers') and enabled_switch(config, 'containers_registry_login_enabled', True)
            and (linux or (enabled_switch(config, 'containers_macos_machine_enabled', True)
                           and config.get('containers_macos_machine_registries',
                                          ['registry.redhat.io'] if config.get('profile', 'work') == 'work' else [])))):
        fields.add('vault_registry_tokens')
    if selected('drive_sync') and config.get('profile', 'work') != 'work' and config.get('drive_sync_accounts', []) and enabled_switch(config, 'drive_sync_oauth_enabled', True):
        fields.update(('vault_drive_oauth_client_id', 'vault_drive_oauth_client_secret'))
        if enabled_switch(config, 'drive_sync_seed_tokens', True):
            fields.add('vault_drive_tokens')
    # Pull-only accounts (any profile) need the OAuth client and never a token: the owner consents on the machine.
    if selected('drive_sync') and config.get('drive_sync_readonly_accounts', []) and enabled_switch(config, 'drive_sync_oauth_enabled', True):
        fields.update(('vault_drive_oauth_client_id', 'vault_drive_oauth_client_secret'))
    # Enabling the password reads its hash. Removing deployed protection needs the key's authorization but no hash,
    # so it asks for the marker load_secrets.yml does not require in the vault.
    if linux and selected('system', 'sys_optional', 'become'):
        eligible = (host_grub_eligible(config) if grub_eligible is None
                    else grub_eligible() if callable(grub_eligible) else grub_eligible)
        if eligible:
            enabled = enabled_switch(config, 'system_grub_password_enabled')
            fields.add('vault_grub_password_hash' if enabled else 'grub_password_removal')
    return sorted(fields)


def fields_from_cli(catalog, enabled, arguments, config_path=CONFIG):
    # Reuse Ansible's option and -e parsers, including repeated selectors and
    # clustered short options. Parsing never starts a CLI or password helper.
    from ansible.cli.playbook import PlaybookCLI
    from ansible.parsing.dataloader import DataLoader
    from ansible.parsing.splitter import parse_kv
    cli = PlaybookCLI(['ansible-playbook'] + list(arguments))
    cli.init_parser()
    options = cli.parser.parse_args(cli.args[1:])
    config = load_yaml(config_path)
    for value in options.extra_vars:
        if value.startswith('@'):
            raise RolloutError('@file extra-vars are forbidden')
        extra = DataLoader().load(value) if value.startswith(('{', '[')) else parse_kv(value)
        if not isinstance(extra, dict):
            raise RolloutError('extra-vars must be a mapping')
        config.update(extra)
    return secret_fields(catalog, enabled, options.tags, options.skip_tags, config)


def confirm_high_risk(catalog, name):
    if catalog[name]['risk'] != 'high':
        return
    if not sys.stdin.isatty():
        raise RolloutError(f"'{name}' is a high-risk chunk (it can lock you out or break boot): run it from a terminal")
    # stderr, never stdout: make captures stdout as ansible-playbook arguments
    sys.stderr.write(f"'{name}' is high risk: {catalog[name]['desc']}.\n"
                     'See docs/rollout-recovery.md and keep a second session open.\n'
                     f'Type the chunk name ({name}) to continue: ')
    sys.stderr.flush()
    if sys.stdin.readline().strip() != name:
        raise RolloutError('not confirmed')


def verify_command(catalog, enabled, name=None):
    return checks_command(catalog, [name] if name else enabled)


def root_command(catalog, enabled, name=None):
    """The sudo re-run for root-only checks: system chunks only, so no user check runs against root's HOME."""
    system = [c for c in ([name] if name else enabled) if c.startswith('sys_')]
    return checks_command(catalog, system) if system else None


def next_step(catalog, name):
    """The hint after a successful make apply: verify only when a smoke check is mapped to it."""
    if checks_for(catalog.get(name, {})):
        if name.startswith('sys_'):
            return (f'Next: make verify CHUNK={name} (root-only checks WARN as a normal user; run them as root: sudo '
                    + ' '.join(root_command(catalog, [name])) + ')')
        return f'Next: make verify CHUNK={name}'
    return (f'Next: make plan CHUNK={name} and look for changed=0 '
            f'(no smoke check is mapped to it; see docs/rollout-recovery.md ## {name})')


def checks_command(catalog, chunks):
    checks = []
    for chunk in chunks:
        for check in checks_for(catalog[chunk]):
            if check not in checks:
                checks.append(check)
    if not checks:
        return None
    kinds = {c.startswith('sys_') for c in chunks}
    scope = ['--system-only'] if kinds == {True} else ['--user-only'] if kinds == {False} else []
    return [str(ROOT / 'scripts/smoke-test.sh'), *scope, '--only', ','.join(checks)]


def key_need(catalog, enabled, name, config, linux):
    """needs_key with these settings; with none, whether the chunk can ever ask for the key (its catalog flag)."""
    if config is None:
        return bool(catalog[name].get('secrets', False))
    return needs_key(catalog, enabled, name, config, linux)


def machine_settings():
    """default.config.yml under config.yml, as pre-flight sees them; None when either cannot be read."""
    try:
        return {**load_yaml(ROOT / 'default.config.yml'), **load_yaml(CONFIG)}
    except RolloutError:
        return None


def next_hint(catalog, enabled, linux=None, config=None):
    """Suggest where to start, preferring a chunk that asks for neither the password nor the key here (status cannot
    tell what was applied)."""
    here = [n for n in enabled if not not_here(catalog, [n], linux)]
    first = next((n for n in here if not needs_sudo(catalog[n], linux) and not key_need(catalog, enabled, n, config, linux)),
                 here[0] if here else None)
    if not first:
        return 'Next: add chunks to rollout_enable in config.yml'
    return f'Start with: make plan CHUNK={first}, then the other ON chunks in table order'


def status_table(catalog, enabled, linux=None, config=None):
    """The make status table. needs: what make apply CHUNK=x asks for on this OS; with settings, also whether this
    machine's settings make its apply read the vault at all (agents on a personal profile does not, unless swarm_gh_token_enabled is set)."""
    width = max(len(n) for n in catalog)
    lines = [f'{"#":>2}  {"chunk":<{width}}  {"risk":<6}  {"state":<5}  {"needs":<5}  description']
    for i, (name, entry) in enumerate(catalog.items(), 1):
        state = 'n/a' if not_here(catalog, [name], linux) else 'ON' if name in enabled else 'off'
        # an off chunk: what it would ask for once enabled (its own tag is skipped while it is off)
        root, key = needs_sudo(entry, linux), key_need(catalog, list(enabled) + [name] * (name not in enabled), name, config, linux)
        needs = '-' if state == 'n/a' else 'both' if root and key else 'root' if root else 'key' if key else 'none'
        lines.append(f'{i:>2}  {name:<{width}}  {entry["risk"]:<6}  {state:<5}  {needs:<5}  {entry["desc"]}')
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('command', choices=['skip-tags', 'status', 'chunk-args', 'banner', 'verify', 'next-step', 'secret-fields', 'secret-settings'])
    parser.add_argument('chunk', nargs='?', default='')
    parser.add_argument('--request', help='JSON tags, skipped, config and linux from Play 0')
    parser.add_argument('--ansible-args', nargs=argparse.REMAINDER)
    parser.add_argument('--no-key', action='store_true', help='skip secret tasks and use no vault password')
    parser.add_argument('--no-sudo', action='store_true', help='chunk-args without sudo: skip root-only (become) tasks')
    parser.add_argument('--preview', action='store_true', help='chunk-args for a read-only preview: skip the high-risk confirmation')
    parser.add_argument('--config', default=str(CONFIG))
    args = parser.parse_args(argv)
    if args.command == 'secret-settings':
        print(json.dumps(SECRET_SETTINGS))
        return 0
    try:
        if args.command == 'secret-fields' and args.request is not None:
            try:
                request = json.loads(args.request)
            except ValueError as error:
                raise RolloutError(f'--request is not valid JSON ({error})') from None
            if not isinstance(request, dict):
                raise RolloutError(f'--request must be a JSON object, not {type(request).__name__}')
            catalog, default = load_catalog()
            enabled = enabled_chunks(catalog, request.pop('enabled', default))
        else:
            catalog, enabled = resolve(config=args.config)
    except RolloutError as error:
        print(f'ERROR: {error}', file=sys.stderr)
        return 2
    off = skip_tags(catalog, enabled)
    if args.command == 'secret-fields':
        try:
            if args.request is not None:
                fields = secret_fields(catalog, enabled, **request)
            else:
                fields = fields_from_cli(catalog, enabled, args.ansible_args or [], args.config)
            print(json.dumps(fields))
        except (RolloutError, ValueError, TypeError) as error:
            print(f'ERROR: {error}', file=sys.stderr)
            return 2
    elif args.command == 'skip-tags':
        print(','.join(off))
    elif args.command == 'banner':
        if off:
            print(f'ROLLOUT: {len(enabled)} of {len(catalog)} chunks enabled; make applies only those. '
                  f'Skipped: {", ".join(off)}. (make status lists them)', file=sys.stderr)
    elif args.command == 'status':
        settings = machine_settings()
        print('\n'.join(status_table(catalog, enabled, config=settings)))
        if not_here(catalog, list(catalog)):
            print('\nn/a: Linux-only chunk; its roles do nothing on this OS, so make all and make verify pass over it.')
        if off:
            print(f'\nmake all applies only the ON chunks ({len(enabled)} of {len(catalog)}).')
            print(next_hint(catalog, enabled, config=settings))
        else:
            print('\nAll chunks are enabled. make all applies every one; apply one at a time with make plan CHUNK=x and make apply CHUNK=x '
                  '(a rollout_enable list limits make all).')
            print(next_hint(catalog, list(catalog), config=settings))
    elif args.command == 'next-step':
        print(next_step(catalog, args.chunk))
    elif args.command in ('chunk-args', 'verify'):
        name = args.chunk
        try:
            if args.command == 'chunk-args':
                if not name:
                    raise RolloutError('chunk-args needs a chunk name')
                result = chunk_args(catalog, enabled, name, no_sudo=args.no_sudo)
                if args.no_key:
                    result += ['--skip-tags', 'secret']
                if args.no_sudo and needs_sudo(catalog[name]):
                    # stderr, never stdout: make captures stdout as ansible-playbook arguments
                    print(f"NOSUDO: root-only tasks of '{name}' are skipped (shown as skipping), including any "
                          f"security settings among them (macOS: application firewall, pmset, tailscaled daemon); "
                          f"apply them later with: make apply CHUNK={name}", file=sys.stderr)
                if not args.preview:
                    confirm_high_risk(catalog, name)
                print(' '.join(result))
                return 0
            if name:
                require_enabled(catalog, enabled, name)
        except RolloutError as error:
            print(f'ERROR: {error}', file=sys.stderr)
            return 2
        targets = [name] if name else enabled
        skipped = not_here(catalog, targets)
        for chunk in skipped:
            print(f'N/A   {chunk} (Linux-only chunk; nothing to verify on this OS)')
        if name and skipped:
            return 0
        if skipped:
            enabled = [c for c in enabled if c not in skipped]
        command = verify_command(catalog, enabled, name or None)
        if command is None:
            print(f"no smoke check is mapped to {name or 'the enabled chunks'} yet, so its state is unknown; "
                  f"run make plan CHUNK={name or '<chunk>'} and look for changed=0")
            return 1
        code = subprocess.run(command).returncode
        if code == 0:
            print('\nNext: make status')
        else:
            where = name or 'the failing chunk'
            print(f'\nNext: see docs/rollout-recovery.md for {where}')
            root = root_command(catalog, enabled, name or None)
            if root:
                print('Root-only checks show WARN or SKIP as a normal user; run them as root: sudo ' + ' '.join(root))
        return code
    return 0


if __name__ == '__main__':
    sys.exit(main())
