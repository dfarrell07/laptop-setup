#!/usr/bin/env python3
"""Inventory Git migration metadata without fetching; clean filters may run on stat-dirty tracked files."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit, urlunsplit

EXCLUDED = {
    '.git', '.cache', '.local', '.npm', '.npm-global', '.mozilla', '.ansible',
    '.ansible_async', '.oh-my-zsh', '.codex', '.codex-personal', '.grok-personal', '.claude',
    '.claude-per2', '.claude-personal', '.claude-work', '.vagrant.d',
    'node_modules', 'vendor', '__pycache__', '.venv', '.terraform',
}


def safe_remote(url, home):
    """Remove URL credentials and query/fragment tokens; abbreviate local homes."""
    if '://' in url:
        # Git remote helpers can prefix a URI with "helper::".
        prefix, uri = '', url
        helper = re.match(r'^([A-Za-z0-9_+.-]+::)([A-Za-z][A-Za-z0-9+.-]*://.*)$', url)
        if helper:
            prefix, uri = helper.groups()
        # A password holding "/", "?" or "#" ends urlsplit's netloc early and would
        # leak its tail through the path: drop everything up to the first "@".
        scheme, _, rest = uri.partition('://')
        first = re.split(r'[/?#]', rest, maxsplit=1)[0]
        if '@' not in first and '@' in rest and ':' in first:
            if re.fullmatch(r'[^:@]*:\d*', first):
                # "host:8443/o/r@v1" and "user:12/secret@host" look alike: report neither.
                return prefix + '<ambiguous url>'
            uri = scheme + '://' + rest.split('@', 1)[1]
        try:
            parsed = urlsplit(uri)
            hostname = parsed.hostname or ''
            if ':' in hostname:
                hostname = '[' + hostname + ']'
            if parsed.port:
                hostname += ':' + str(parsed.port)
        except ValueError:  # malformed port or IPv6 literal: keep the row, never echo the raw value
            return prefix + '<unparseable url>'
        # SSH login names are useful metadata; passwords are never included.
        if parsed.scheme == 'ssh' and parsed.username:
            hostname = parsed.username + '@' + hostname
        url = prefix + urlunsplit((parsed.scheme, hostname, parsed.path, '', ''))
    return url.replace(str(home) + '/', '~/')


def git(path, *args):
    result = subprocess.run(
        ['git', '--no-optional-locks', '-c', 'core.fsmonitor=false',
         '-c', 'core.hooksPath=/dev/null', '-C', str(path), *args],
        capture_output=True, timeout=45, check=True,
    )
    return result.stdout.decode('utf-8', errors='replace')


def count_paths(path, errors, *args):
    """Count NUL-separated paths; None (and an error) when the probe fails, e.g. a required clean filter."""
    try:
        return len([s for s in git(path, *args).split('\0') if s])
    except (subprocess.SubprocessError, OSError):
        errors.append({'path': str(path), 'error': 'Git ' + ' '.join(args[:2]) + ' probe failed'})
        return None


def inventory(roots):
    rows, errors, seen = [], [], set()
    home = Path.home()
    # Config homes can themselves be Git repositories. Inspect those roots only;
    # their caches and installed plugin clones stay excluded from traversal.
    config_homes = ['.claude', '.claude-work', '.claude-personal', '.claude-per2',
                    '.codex', '.codex-personal', '.grok-personal']
    roots = list(roots)
    for base in tuple(roots):
        roots.extend(base / name for name in config_homes if (base / name / '.git').exists())
    for base in roots:
        if not base.is_dir():
            errors.append({'path': str(base), 'error': 'root does not exist'})
            continue
        def walk_error(error):
            errors.append({'path': error.filename, 'error': 'directory unreadable'})
        for current, dirs, files in os.walk(base, followlinks=False, onerror=walk_error):
            dirs[:] = [name for name in dirs if name not in EXCLUDED
                       and not Path(current, name).is_symlink()
                       and not (name == 'pkg' and Path(current).name == 'go')]
            path = Path(current)
            if base.name in EXCLUDED:
                dirs.clear()
            if not (path / '.git').exists() or path in seen:
                continue
            seen.add(path)
            try:
                remotes = {}
                for name in git(path, 'remote').splitlines():
                    remotes[name] = safe_remote(git(path, 'remote', 'get-url', name).strip(), home)
                refs = []
                for line in git(path, 'for-each-ref',
                                '--format=%(refname:short)\t%(upstream:short)\t%(upstream:track)',
                                'refs/heads').splitlines():
                    branch, upstream, tracking = line.split('\t')
                    refs.append({'branch': branch, 'upstream': upstream, 'tracking': tracking})
                try:
                    head = git(path, 'rev-parse', '--verify', '--quiet', 'HEAD').strip()
                except subprocess.CalledProcessError as error:
                    if error.returncode != 1:
                        raise
                    head = None  # initialized repositories can have uncommitted files but no commits
                rows.append({
                    'path': str(path).replace(str(home) + '/', '~/'),
                    'gitfile': (path / '.git').is_file(),
                    'head': head,
                    'remotes': remotes,
                    'branches': refs,
                    # A failed count (None) keeps the row: its remotes and branches still matter.
                    'modified': count_paths(path, errors, 'diff', '--name-only', '-z'),
                    'staged': count_paths(path, errors, 'diff', '--cached', '--name-only', '-z'),
                    'untracked': count_paths(path, errors, 'ls-files', '--others', '--exclude-standard', '-z'),
                })
            except (subprocess.SubprocessError, ValueError, OSError):
                errors.append({'path': str(path), 'error': 'Git metadata probe failed'})
    return {'created_utc': datetime.now(timezone.utc).isoformat(),
            'exclusions': sorted(EXCLUDED), 'repositories': rows, 'errors': errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('roots', type=Path, nargs='*', default=[Path.home()])
    parser.add_argument('--output', type=Path, required=True,
                        help='New local JSON file; created exclusively with mode 0600')
    args = parser.parse_args()
    # Reserve the destination before a potentially long scan; never overwrite a report.
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as stream:
            report = inventory([root.absolute() for root in args.roots])
            json.dump(report, stream, indent=2)
            stream.write('\n')
    except BaseException:
        args.output.unlink(missing_ok=True)
        raise
    print(f"Inventoried {len(report['repositories'])} repositories; "
          f"{len(report['errors'])} probe errors. Report: {args.output}")
    return 1 if report['errors'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
