"""Shared fixture setup for vault script tests. Never opens a host vault or password helper."""
import os
import shutil
import subprocess
from pathlib import Path


def fixture_vault(repo, relative):
    repo = Path(repo)
    (repo / 'scripts').mkdir(exist_ok=True)
    shutil.copy(Path(__file__).with_name('vault-path.sh'), repo / 'scripts/vault-path.sh')
    shutil.copy(Path(__file__).with_name('vault-lock.py'), repo / 'scripts/vault-lock.py')
    vault = repo / relative
    vault.parent.mkdir(parents=True, exist_ok=True)
    vault.write_text('vault_placeholder: ""\n')
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    for args in (['init', '-q'], ['add', relative], ['commit', '-qm', 'fixture']):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false',
                        *args], cwd=repo, env=env, check=True, capture_output=True)
    return vault
