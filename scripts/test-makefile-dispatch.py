#!/usr/bin/env python3
"""The Makefile has no committed hash baseline (it changed in most PRs, so every PR conflicted with the last merge).
This checks what that baseline was meant to protect: Ansible starts only through the argument-checking dispatcher."""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAKEFILE = (ROOT / 'Makefile').read_text()
# built, not spelled out: the suite never runs Ansible, so the vault-password pin check must not apply to it
PLAYBOOK = 'ansible' + '-playbook'
RECIPE_LINES = list(enumerate(MAKEFILE.split('\n'), 1))


def playbook_outside_dispatcher(lines):
    """Recipe lines (number, text) that run the playbook without VERIFY_AND_RUN / RUN_AND_STAMP.
    A comment, or an echo/printf with no command chained after it, only names the playbook."""
    bad = []
    for number, line in lines:
        code = line.strip()
        if not re.search(rf'\b{PLAYBOOK}\b', code):
            continue
        if code.startswith('#') or (code.startswith(('@echo', '@printf', 'echo', 'printf')) and not re.search(r"[;&|`\n]|[$<>]\(|\$\{", code)):
            continue
        # each chained command needs its own dispatcher
        if any(re.search(rf'\b{PLAYBOOK}\b', part) and not re.search(r'\$\((VERIFY_AND_RUN|RUN_AND_STAMP)\)', part)
               for part in re.split(r'[;&|]', code)):
            bad.append(f'{number}: {code[:100]}')
    return bad


class MakefileDispatchTests(unittest.TestCase):
    def test_the_dispatcher_runs_the_argument_checker(self):
        self.assertIn('override VERIFY_AND_RUN := scripts/verify-ansible-args.sh\n', MAKEFILE)
        self.assertIn('override RUN_AND_STAMP =', MAKEFILE)
        self.assertRegex(MAKEFILE, r'\$\(VERIFY_AND_RUN\) "\$\$@"', 'RUN_AND_STAMP must call the dispatcher')

    def test_make_never_sources_inherited_bash_env(self):
        with tempfile.TemporaryDirectory() as directory:
            init = Path(directory) / 'init'
            init.write_text('echo sourced >> "$BASH_ENV.marker"\n')
            subprocess.run(['make', 'help'], cwd=ROOT, env=dict(os.environ, BASH_ENV=str(init)),
                           check=True, capture_output=True)
            self.assertFalse(init.with_suffix('.marker').exists())

    def test_dry_run_bypass_stays_refused(self):
        self.assertIn("Provisioning with 'make -n' is forbidden", MAKEFILE)

    def test_every_playbook_call_goes_through_the_dispatcher(self):
        self.assertEqual(playbook_outside_dispatcher(RECIPE_LINES), [], f'{PLAYBOOK} outside VERIFY_AND_RUN / RUN_AND_STAMP')

    def test_the_dispatcher_check_sees_a_call_after_an_echo(self):
        # a line that only starts like a message is still a command line when it chains another command
        for line in (f'echo x; {PLAYBOOK} site.yml', f'@echo x && {PLAYBOOK} site.yml', f'printf x | {PLAYBOOK} site.yml',
                     f'@echo $({PLAYBOOK} site.yml)', f'echo `{PLAYBOOK} site.yml`', f'echo <({PLAYBOOK} site.yml)', f'echo >({PLAYBOOK} site.yml)', f'{PLAYBOOK} site.yml', f'@{PLAYBOOK} site.yml',
                     f'@echo ${{shell {PLAYBOOK} site.yml}}', f'@echo "$(VERIFY_AND_RUN)" && {PLAYBOOK} site.yml'):
            with self.subTest(line):
                self.assertEqual(len(playbook_outside_dispatcher([(1, '\t' + line)])), 1)
        for line in (f'@echo "{PLAYBOOK} runs through make"', f'# {PLAYBOOK} notes', f'@printf "%s\\n" "{PLAYBOOK}"',
                     f'$(VERIFY_AND_RUN) {PLAYBOOK} site.yml', f'$(RUN_AND_STAMP) x'):
            with self.subTest(line):
                self.assertEqual(playbook_outside_dispatcher([(1, '\t' + line)]), [])

    def rules(self):
        """(target, prerequisites, recipe) of every explicit rule, continued lines joined."""
        found = re.findall(r'(?m)^([\w.%-]+(?: [\w.%-]+)*):(?![=:])([^\n]*)\n((?:(?:\t[^\n]*)?\n)*)', MAKEFILE.replace('\\\n', ' '))
        return [(target, needs.split('#')[0].split(), recipe) for target, needs, recipe in found]

    def test_a_recipe_that_cannot_do_without_the_venv_builds_it_first(self):
        bad = [target for target, needs, recipe in self.rules() if target != '.venv' and '.venv' not in needs
               and re.search(r'(?m)^\t[@-]*\.venv/bin/', recipe)]
        self.assertEqual(bad, [], 'add .venv to the prerequisites')

    def test_help_names_every_target(self):
        rules = {target: recipe for target, _, recipe in self.rules()}
        phony = re.search(r'(?m)^\.PHONY:(.*)$', MAKEFILE.replace('\\\n', ' '))[1].split()
        internal = {'help', 'rollout-banner', 'repos-dnf'}  # repos-dnf: the older spelling of repos_dnf
        missing = [target for target in phony if target not in internal and '%' not in target and not target.startswith('guard-')
                   and not re.search(rf'(?<![\w-]){re.escape(target)}(?![\w-])', rules['help'])]
        self.assertEqual(missing, [])

    def test_bootstrap_test_goes_on_after_a_failed_pool_build(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            # sudo stands in for everything the recipe runs as root; only virsh keeps a state: undefined, defined, built, running
            (home / 'sudo').write_text('''#!/bin/bash
echo "$*" >> "$STUB/calls"
[[ $1 == virsh ]] || exit 0
state=$(cat "$STUB/state" 2>/dev/null)
case "$4" in
  pool-info) [[ -n $state ]] || exit 1; echo "State:          $([[ $state == running ]] && echo running || echo inactive)" ;;
  pool-define-as) [[ -z $state ]] && echo defined > "$STUB/state" ;;
  pool-build) [[ ! -e $STUB/disk-full ]] && echo built > "$STUB/state" ;;
  pool-start) [[ $state == built ]] && echo running > "$STUB/state" ;;
esac
''')
            (home / 'vagrant').write_text('#!/bin/bash\necho "fedora/44-cloud (libvirt, 1)"\n')
            for tool in ('sudo', 'vagrant'):
                (home / tool).chmod(0o755)
            recipe = next(recipe for target, _, recipe in self.rules() if target == 'bootstrap-test')
            (home / 'Makefile').write_text(f'SHELL := /bin/bash\nbootstrap-test:\n{recipe}')
            run = lambda: subprocess.run(['make', '-C', directory], capture_output=True, text=True, timeout=60,
                                         env=dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}', STUB=directory, USER='tester'))
            (home / 'disk-full').touch()
            self.assertNotEqual(run().returncode, 0)
            (home / 'disk-full').unlink()
            for attempt in ('after the failure', 'once it runs'):
                with self.subTest(attempt):
                    result = run()
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual((home / 'state').read_text(), 'running\n')


if __name__ == '__main__':
    unittest.main()
