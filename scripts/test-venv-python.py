#!/usr/bin/env python3
"""The Makefile's .venv rule: a venv on a Python newer than 3.14 (or a broken one) is rebuilt even when it is newer than the lock,
and with only a newer Python available the rule refuses with a fix instead of building a venv ansible-core cannot run on.

The rule is cut out of the Makefile and run by GNU make in a scratch directory against fake interpreters."""
import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAKE = shutil.which('gmake') or shutil.which('make')

# A fake interpreter answering only what the rule asks: the version check, ensurepip and -m venv DIR (which copies itself
# into DIR/bin/python next to a pip that succeeds)
FAKE = textwrap.dedent('''\
    #!/bin/sh
    VERSION={version}
    case "$*" in
      *fcntl*) exec "{python}" "$@" ;;
      *version_info*) [ "$VERSION" -le 314 ]; exit $? ;;
      *ensurepip*) exit {ensurepip} ;;
      *"-m venv"*) for last; do :; done; mkdir -p "$last/bin"; cp "$0" "$last/bin/python"
        printf '#!/bin/sh\\nexit 0\\n' > "$last/bin/pip"; chmod +x "$last/bin/pip"; exit 0 ;;
    esac
    exit 3
    ''')


def venv_rule():
    lines = (ROOT / 'Makefile').read_text().split('\n')
    start = next(i for i, line in enumerate(lines) if line.startswith('.PHONY: .venv'))
    while lines[start - 1].startswith('#'):
        start -= 1
    target = next(i for i in range(start, len(lines)) if lines[i].startswith('.venv:'))
    end = next(i for i in range(target + 1, len(lines)) if not lines[i].startswith('\t'))
    return '\n'.join(lines[start:end]) + '\n'


def gnu_make():
    if not MAKE:
        return False
    return 'GNU Make' in subprocess.run([MAKE, '--version'], capture_output=True, text=True).stdout


@unittest.skipUnless(gnu_make(), 'needs GNU make')
class VenvPythonTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.bin = self.dir / 'fakebin'
        self.bin.mkdir()
        tools = self.dir / 'tools'  # only the tools the recipe uses: no real python on PATH
        tools.mkdir()
        for tool in ('sh', 'mkdir', 'cp', 'rm', 'touch', 'chmod', 'printf', 'echo', 'test', '['):
            found = shutil.which(tool, path='/usr/bin:/bin')
            if found:
                (tools / tool).symlink_to(found)
        self.tools = tools
        (self.dir / 'Makefile').write_text(venv_rule())
        self.env = {'PATH': f'{self.bin}:{self.tools}', 'HOME': str(self.dir), 'LC_ALL': 'C'}
        self.stamp = self.dir / '.venv/.installed'
        self.fake(self.bin / 'python3', 314)
        lock = self.dir / 'requirements-test.lock'
        lock.write_text('')
        old = time.time() - 3600
        os.utime(lock, (old, old))

    def fake(self, path, version, ensurepip=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(FAKE.format(python=sys.executable, version=version, ensurepip=0 if ensurepip else 1))
        path.chmod(0o755)

    def make(self):
        return subprocess.run([MAKE, '.venv'], cwd=self.dir, env=self.env, capture_output=True, text=True, timeout=60)

    def venv_version(self):
        text = (self.dir / '.venv/bin/python').read_text()
        return next(line.split('=')[1] for line in text.splitlines() if line.startswith('VERSION='))

    def test_a_315_venv_newer_than_the_lock_is_rebuilt_on_314(self):
        self.fake(self.dir / '.venv/bin/python', 315)
        self.fake(self.bin / 'python3', 315)
        self.fake(self.bin / 'python3.14', 314)
        result = self.make()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Rebuilding .venv', result.stdout)
        self.assertEqual(self.venv_version(), '314')

    def test_a_314_venv_newer_than_the_lock_is_left_alone(self):
        self.fake(self.dir / '.venv/bin/python', 314)
        self.fake(self.dir / '.venv/bin/pip', 314)
        self.stamp.touch()
        self.fake(self.bin / 'python3.14', 314)
        result = self.make()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('Rebuilding', result.stdout)
        self.assertNotIn('install --require-hashes', result.stdout)

    def test_a_venv_whose_python_no_longer_runs_is_rebuilt(self):
        (self.dir / '.venv/bin').mkdir(parents=True)
        (self.dir / '.venv/bin/python').symlink_to(self.dir / 'gone/python3.15')
        self.fake(self.bin / 'python3.14', 314)
        result = self.make()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Rebuilding .venv', result.stdout)
        self.assertEqual(self.venv_version(), '314')

    def test_only_a_newer_python_refuses_with_the_fix(self):
        self.fake(self.bin / 'python3', 315)
        result = self.make()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('brew install python@3.14', result.stderr)
        self.assertFalse((self.dir / '.venv').exists())

    def test_an_older_python3_is_used_when_python314_is_missing(self):
        self.fake(self.bin / 'python3', 313)
        result = self.make()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.venv_version(), '313')

    def test_a_python314_without_ensurepip_falls_back_to_an_older_python3(self):
        self.fake(self.bin / 'python3', 313)
        self.fake(self.bin / 'python3.14', 314, ensurepip=False)
        result = self.make()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.venv_version(), '313')

    def test_interrupted_creation_is_retried_even_if_the_directory_is_new(self):
        (self.dir / '.venv/bin').mkdir(parents=True)
        result = self.make()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.stamp.exists())
        self.assertEqual(self.venv_version(), '314')

    def test_failed_install_is_retried(self):
        self.fake(self.dir / '.venv/bin/python', 314)
        pip = self.dir / '.venv/bin/pip'
        self.fake(pip, 314)  # fake interpreter refuses install
        self.assertNotEqual(self.make().returncode, 0)
        self.assertFalse(self.stamp.exists())
        pip.write_text('#!/bin/sh\nexit 0\n')
        self.assertEqual(self.make().returncode, 0)
        self.assertTrue(self.stamp.exists())

    def test_a_second_make_waits_and_reuses_the_finished_build(self):
        with (self.dir / 'requirements-test.lock').open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            (self.dir / '.venv/bin').mkdir(parents=True)
            with subprocess.Popen([MAKE, '.venv'], cwd=self.dir, env=self.env) as second:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        second.wait(timeout=0.5)
                    self.fake(self.dir / '.venv/bin/python', 313)
                    self.fake(self.dir / '.venv/bin/pip', 313)  # a second install would fail
                    self.stamp.touch()
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                self.assertEqual(second.wait(timeout=60), 0)
                self.assertEqual(self.venv_version(), '313')


if __name__ == '__main__':
    unittest.main()
