#!/usr/bin/env python3
"""chrome-clone-clean (roles/claude/files/chrome-clone-clean.sh, docs/chrome.md § "Chrome's code-sign clones"): the real
script against a fixture clone directory with fake ps, lsof and plutil, and its LaunchAgent wiring."""
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
CLEAN = ROOT / 'roles/claude/files/chrome-clone-clean.sh'
ANSIBLE = ROOT / '.venv/bin/ansible'
DEFAULTS = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
RUNNING = '159.0.8154.59'
CHROME_PS = ('/private/var/folders/x/X/com.google.Chrome.code_sign_clone/code_sign_clone.aaaa/Google Chrome.app.bundle'
             f'/Contents/Frameworks/Google Chrome Framework.framework/Versions/{RUNNING}/Helpers'
             '/Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper --type=renderer\n')


def render(template, tmp, **variables):
    if not ANSIBLE.exists():
        raise unittest.SkipTest('no .venv ansible')
    vars_file = Path(tmp) / f'vars-{time.monotonic_ns()}.json'
    vars_file.write_text(json.dumps({**DEFAULTS, '_claude_instances': [], **variables}))
    out = Path(tmp) / f'out-{time.monotonic_ns()}'
    result = subprocess.run(
        [str(ANSIBLE), 'localhost', '-m', 'template', '-a', f'src={ROOT}/roles/claude/templates/{template} dest={out}',
         '-e', f'@{vars_file}', '-i', 'localhost,', '-c', 'local'],
        capture_output=True, text=True, timeout=120, cwd=tmp,
        env={**os.environ, 'ANSIBLE_LOCAL_TEMP': tmp, 'ANSIBLE_REMOTE_TEMP': tmp, 'HOME': tmp})
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return out.read_text()


def task_named(path, name):
    def walk(tasks):
        for task in tasks:
            if task.get('name') == name:
                return task
            found = walk(task.get('block', []))
            if found:
                return found
        return None
    return walk(yaml.safe_load((ROOT / path).read_text()))


class CleanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()  # macOS: /var is a link to /private/var
        self.dir = self.base / 'X/com.google.Chrome.code_sign_clone'
        self.dir.mkdir(parents=True)
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.ps_out = self.base / 'ps.out'
        self.ps_out.write_text('/bin/zsh\n' + CHROME_PS)
        self.lsof_out = self.base / 'lsof.out'
        self.lsof_out.write_text('p1\nn/bin/zsh\n')  # a system-wide snapshot (lsof -Fn)
        self.fake('ps', f'cat {self.ps_out}')
        self.fake('lsof', f'cat {self.lsof_out}; exit 1')  # exits 1 on harmless warnings
        self.fake('plutil', 'for last; do :; done; cat "$last"')  # the fixture Info.plist holds just the version
        self.now = time.time()

    def fake(self, name, body):
        path = self.bin / name
        path.write_text(f'#!/bin/sh\n{body}\n')
        path.chmod(0o755)

    def clone(self, name, version, days_old=10):
        unit = self.dir / f'code_sign_clone.{name}'
        contents = unit / 'Google Chrome.app.bundle/Contents'
        contents.mkdir(parents=True)
        if version:
            (contents / 'Info.plist').write_text(version)
        (contents / 'Frameworks').mkdir()
        (contents / 'Frameworks/big').write_text('x')
        (contents / 'Frameworks').chmod(0o555)  # read-only directories inside, as in the real bundle
        old = self.now - days_old * 86400
        os.utime(unit, (old, old))
        return unit

    def clean(self, *args, expect=0):
        env = dict(os.environ, CHROME_CLONE_CLEAN_PATH=f'{self.bin}:/usr/bin:/bin',
                   CHROME_CLONE_CLEAN_CUTOFF=str(int(self.now - 2 * 86400)))
        result = subprocess.run(['bash', str(CLEAN), *(args or ['2', str(self.dir)])],
                                capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return result.stdout

    def test_only_old_clones_of_versions_no_chrome_runs_and_nothing_holds_go(self):
        stale = self.clone('stale1', '158.0.1.2')
        young = self.clone('young1', '158.0.1.2', days_old=1)
        running = self.clone('runs11', RUNNING)
        unknown = self.clone('nover1', None)
        held = self.clone('held11', '157.0.0.1')
        self.lsof_out.write_text(f'p123\nn{held}/Google Chrome.app.bundle/Contents/Frameworks/big\n')
        other = self.dir / 'not-a-clone'
        other.mkdir()
        os.utime(other, (0, 0))
        link = self.dir / 'code_sign_clone.link11'
        link.symlink_to(self.base)
        out = self.clean()
        self.assertFalse(stale.exists())
        self.assertIn(f'removed {stale} (Chrome 158.0.1.2)', out)
        for kept in (young, running, unknown, held, other, link):
            self.assertTrue(kept.exists() or kept.is_symlink(), kept)
        self.assertTrue(self.base.exists())

    def test_ps_failure_removes_nothing(self):
        stale = self.clone('stale2', '158.0.1.2')
        self.fake('ps', 'exit 1')
        self.clean(expect=1)
        self.assertTrue(stale.exists())

    def test_lsof_without_processes_removes_nothing(self):
        stale = self.clone('stale3', '158.0.1.2')
        self.lsof_out.write_text('')
        self.clean(expect=1)
        self.assertTrue(stale.exists())

    def test_a_process_naming_a_path_in_the_copy_keeps_it(self):
        main = self.clone('main11', '156.0.0.1')  # a main Chrome process alone: no helper names its version
        self.ps_out.write_text(f'{main}/Google Chrome.app.bundle/Contents/MacOS/Google Chrome --flag\n')
        self.clean()
        self.assertTrue(main.exists())

    def test_missing_dir_is_fine_and_bad_arguments_are_refused(self):
        self.clean('2', str(self.base / 'nope'))
        self.clean('0', str(self.dir), expect=2)
        self.clean('x', expect=2)
        self.clean('2', 'relative', expect=2)


class WiringTests(unittest.TestCase):
    def test_launch_agent_runs_the_installed_script_daily_with_a_log(self):
        install = task_named('roles/claude/tasks/agent_tmp.yml', 'Deploy chrome-clone-clean (macOS)')
        self.assertEqual(install['ansible.builtin.copy']['src'], 'chrome-clone-clean.sh')
        with tempfile.TemporaryDirectory() as tmp:
            plist = plistlib.loads(render('chrome-clone-clean.plist.j2', tmp, ansible_managed='managed',
                                          ansible_facts={'user_dir': '/Users/u', 'user_uid': 501}).encode())
        self.assertEqual(plist['Label'], 'com.laptop-setup.chrome-clone-clean')
        self.assertEqual(plist['ProgramArguments'], ['/bin/bash', '/Users/u/.local/bin/chrome-clone-clean', '2'])
        self.assertEqual(plist['StandardOutPath'], '/Users/u/Library/Logs/chrome-clone-clean.log')
        self.assertIn('Hour', plist['StartCalendarInterval'])
        loader = task_named('roles/claude/tasks/agent_tmp.yml', 'Load the Chrome clone cleanup LaunchAgent (macOS)')
        self.assertEqual(loader['vars']['_launchd_agent_label'], 'com.laptop-setup.chrome-clone-clean')


if __name__ == '__main__':
    unittest.main()
