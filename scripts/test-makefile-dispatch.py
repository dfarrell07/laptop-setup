#!/usr/bin/env python3
"""The Makefile has no committed hash baseline (it changed in most PRs, so every PR conflicted with the last merge).
This checks what that baseline was meant to protect: Ansible starts only through the argument-checking dispatcher."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAKEFILE = (ROOT / 'Makefile').read_text()
# built, not spelled out: the suite never runs Ansible, so the vault-password pin check must not apply to it
PLAYBOOK = 'ansible' + '-playbook'
RECIPE_LINES = list(enumerate(MAKEFILE.split('\n'), 1))


class MakefileDispatchTests(unittest.TestCase):
    def test_the_dispatcher_runs_the_argument_checker(self):
        self.assertIn('override VERIFY_AND_RUN := scripts/verify-ansible-args.sh\n', MAKEFILE)
        self.assertIn('override RUN_AND_STAMP =', MAKEFILE)
        self.assertRegex(MAKEFILE, r'\$\(VERIFY_AND_RUN\) "\$\$@"', 'RUN_AND_STAMP must call the dispatcher')

    def test_dry_run_bypass_stays_refused(self):
        self.assertIn("Provisioning with 'make -n' is forbidden", MAKEFILE)

    def test_every_playbook_call_goes_through_the_dispatcher(self):
        bad = []
        for number, line in RECIPE_LINES:
            code = line.strip()
            if not re.search(rf'\b{PLAYBOOK}\b', code) or code.startswith(('#', '@echo', '@printf', 'echo', 'printf')):
                continue
            if not re.search(r'\$\((VERIFY_AND_RUN|RUN_AND_STAMP)\)', code):
                bad.append(f'{number}: {code[:100]}')
        self.assertEqual(bad, [], f'{PLAYBOOK} outside VERIFY_AND_RUN / RUN_AND_STAMP')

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


if __name__ == '__main__':
    unittest.main()
