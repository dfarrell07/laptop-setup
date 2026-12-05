"""Encrypted, synthetic secret variables for role tests. Never opens a workstation vault."""
import json
from pathlib import Path
import subprocess


def secret_fixture(directory, variables):
    """Move old fixture aliases into one encrypted namespace; return public vars and vars_files."""
    import yaml
    from ansible.parsing.vault import VaultLib, VaultSecret
    root = Path(__file__).resolve().parent.parent
    aliases = json.loads((root / 'scripts/secret-vars.json').read_text())
    public = dict(variables or {})
    secrets = dict(public.pop('_secrets', {}))
    for alias, field in aliases.items():
        if alias in public:
            secrets[field] = public.pop(alias)
    # Standalone role fixtures that exercise settings opt out of an absent login explicitly.
    public.setdefault('codex_work_login_enabled', 'vault_codex_api_key' in secrets)
    if not secrets:
        return public, []
    password = subprocess.check_output([str(root / 'scripts/vault-pass-ci.sh')]).strip()
    path = Path(directory) / 'secrets.fixture.yml'
    path.write_bytes(VaultLib([('default', VaultSecret(password))]).encrypt(yaml.safe_dump({'_secrets': secrets}).encode()))
    path.chmod(0o600)
    return public, [str(path)]
