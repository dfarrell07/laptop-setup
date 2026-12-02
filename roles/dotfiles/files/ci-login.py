#!/usr/bin/env python3
"""Interactive CI SSO, dedicated kubeconfig, and Podman password-stdin (never a token argument)."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def cluster_matches(base, server):
    result = subprocess.run(base + ['config', 'view', '--minify', '-o', 'jsonpath={.clusters[0].cluster.server}'],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    return result.returncode == 0 and result.stdout.strip().rstrip('/') == server.rstrip('/')


def main():
    for tool in ('oc', 'podman'):
        if not shutil.which(tool):
            print(f'{tool} not installed: make packages', file=sys.stderr)
            return 1
    try:
        args = json.loads((Path.home() / '.config/laptop-setup/ci-login.json').read_text())
    except (OSError, ValueError):
        print('ci-login: configuration missing: make dotfiles', file=sys.stderr)
        return 1
    kubeconfig = os.environ.get('CI_KUBECONFIG') or args['kubeconfig']
    directory = Path(kubeconfig).parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    base = ['oc', '--kubeconfig', kubeconfig]
    try:
        healthy = cluster_matches(base, args['server']) and subprocess.run(
            base + ['whoami'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=15).returncode == 0
    except subprocess.TimeoutExpired:
        healthy = False
    if not healthy or os.environ.get('LAPTOP_LOGINS_REFRESH') == '1' or '--refresh' in sys.argv[1:]:
        if subprocess.run(['oc', 'login', '--web', '--kubeconfig', kubeconfig, '--server', args['server']],
                          check=False).returncode:
            print('ci-login: request a token at https://oauth-openshift.apps.ci.l2s4.p1.openshiftapps.com/oauth/token/request',
                  file=sys.stderr)
            print('ci-login: use oc login --kubeconfig <ci-config> --token=... --server=<ci-server>', file=sys.stderr)
            return 1
    if not cluster_matches(base, args['server']):
        print('ci-login: configured cluster does not match the current kubeconfig server', file=sys.stderr)
        return 1
    result = subprocess.run(base + ['whoami'], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    if result.returncode:
        return 1
    username = result.stdout.strip()
    failed = False
    for registry in args['registries']:
        # Keep the token in memory and stdin only. Capture every tool's raw output.
        token = subprocess.run(base + ['whoami', '-t'], stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
        if token.returncode:
            failed = True
            print(f'{registry}: failed')
            continue
        command = ['podman', 'login', '--username', username, '--password-stdin']
        if args.get('authfile'):
            command += ['--authfile', args['authfile']]
        result = subprocess.run(command + [registry],
                                input=token.stdout, capture_output=True, timeout=30)
        del token
        failed = failed or result.returncode != 0
        print(f"{registry}: {'logged in' if result.returncode == 0 else 'failed'}")
    return int(failed)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        print('ci-login: command unavailable or timed out', file=sys.stderr)
        sys.exit(1)
