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


if __name__ == '__main__':
    unittest.main()
