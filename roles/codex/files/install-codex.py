"""Stage the locked launcher and native package together in npm's global layout."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def install(source, prefix, platform):
    scope = prefix / 'lib/node_modules/@openai'
    target = scope / 'codex'
    command = prefix / 'bin/codex'
    scope.mkdir(parents=True, exist_ok=True)
    command.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=prefix) as tmp:
        stage = Path(tmp)
        for name in ('package.json', 'package-lock.json'):
            shutil.copyfile(source / name, stage / name)
        subprocess.run(['npm', 'ci', '--ignore-scripts', '--include=optional', '--no-audit', '--no-fund',
                        '--registry=https://registry.npmjs.org'], cwd=stage, check=True)
        launcher = stage / 'node_modules/@openai/codex'
        # npm tolerates integrity failures for optional dependencies. Require this platform's package
        # before running the launcher, and nest it as npm install -g does.
        native = launcher.with_name('codex-' + platform)
        if not (native / 'package.json').is_file():
            sys.exit('npm ci did not install the locked native package for ' + platform)
        nested = launcher / 'node_modules/@openai'
        nested.mkdir(parents=True, exist_ok=True)
        native.rename(nested / native.name)
        manifest = json.loads((launcher / 'package.json').read_text())
        entry = manifest['bin']['codex']
        pin = json.loads((stage / 'package.json').read_text())['dependencies']['@openai/codex']
        if subprocess.check_output([launcher / entry, '--version'], text=True).strip() != 'codex-cli ' + pin:
            sys.exit('Unexpected staged Codex version')
        if os.path.lexists(command) and (not command.is_symlink() or command.resolve() != (target / entry).resolve()):
            sys.exit('Refusing to replace an unrelated launcher: ' + str(command))
        previous = None
        if os.path.lexists(target):
            if target.is_symlink() or json.loads((target / 'package.json').read_text()).get('name') != '@openai/codex':
                sys.exit('Refusing to replace an unrelated directory: ' + str(target))
            # Keep the prior tree outside staging. It can contain other files, even with a valid manifest.
            previous = Path(tempfile.mkdtemp(prefix='codex-previous-', dir=prefix)) / 'codex'
            target.rename(previous)
        try:
            launcher.rename(target)
            if not command.is_symlink():
                command.symlink_to(os.path.relpath(target / entry, command.parent))
        except OSError:
            if previous and not target.exists():
                previous.rename(target)
            raise


if __name__ == '__main__':
    install(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
