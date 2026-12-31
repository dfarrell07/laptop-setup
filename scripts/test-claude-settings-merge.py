#!/usr/bin/env python3
"""Unit tests for roles/claude/files/merge-claude-settings.py (temp dirs only)."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / 'roles/claude/files/merge-claude-settings.py'
POLICY = {
    'env': {'DISABLE_TELEMETRY': '1'},
    'sandbox': {'enabled': True, 'failIfUnavailable': True, 'allowUnsandboxedCommands': False},
    'cleanupPeriodDays': 30,
    'enableAllProjectMcpServers': False,
    'permissions': {'deny': ['Read(~/.ssh/**)', 'Edit(**/.githooks/**)']},
}


def run(path, policy=POLICY, *extra, raw=None):
    return subprocess.run([sys.executable, '-I', str(HELPER), str(path), *extra],
                          input=raw if raw is not None else json.dumps(policy),
                          capture_output=True, text=True, timeout=30)


class MergeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.path = self.dir / 'settings.json'
        self.addCleanup(self._tmp.cleanup)

    def load(self):
        return json.loads(self.path.read_text())

    def test_creates_missing_file_0600(self):
        result = run(self.path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'changed')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.load()['permissions']['deny'], POLICY['permissions']['deny'])

    def test_preserves_user_keys_and_applies_rules(self):
        self.path.write_text(json.dumps({
            'theme': 'dark', 'model': 'x', 'enabledPlugins': {'a@b': True},
            'env': {'FOO': '1', 'DISABLE_TELEMETRY': '0'},
            'sandbox': {'enabled': False, 'excludedCommands': ['docker'],
                        'allowUnsandboxedCommands': True, 'failIfUnavailable': False},
            'enableAllProjectMcpServers': True, 'cleanupPeriodDays': 999,
            'permissions': {'allow': ['Bash(ls)'], 'ask': ['Bash(rm:*)'],
                            'deny': ['Read(~/x)', 'Read(~/.ssh/**)'], 'defaultMode': 'plan'}}))
        self.path.chmod(0o600)
        self.assertEqual(run(self.path).returncode, 0)
        data = self.load()
        self.assertEqual((data['theme'], data['model']), ('dark', 'x'))
        self.assertEqual(data['enabledPlugins'], {'a@b': True})
        self.assertEqual(data['env'], {'FOO': '1', 'DISABLE_TELEMETRY': '1'})
        self.assertTrue(data['sandbox']['enabled'])
        self.assertFalse(data['sandbox']['allowUnsandboxedCommands'])
        self.assertTrue(data['sandbox']['failIfUnavailable'])
        self.assertEqual(data['sandbox']['excludedCommands'], ['docker'])
        self.assertFalse(data['enableAllProjectMcpServers'])
        self.assertEqual(data['cleanupPeriodDays'], 30)
        self.assertEqual(data['permissions']['deny'],
                         ['Read(~/.ssh/**)', 'Edit(**/.githooks/**)', 'Read(~/x)'])
        self.assertEqual(data['permissions']['allow'], ['Bash(ls)'])
        self.assertEqual(data['permissions']['ask'], ['Bash(rm:*)'])
        self.assertEqual(data['permissions']['defaultMode'], 'plan')
        self.assertEqual(len(list(self.dir.glob('settings.json.bak-*'))), 1)

    def test_drops_retired_proc_rules(self):
        self.path.write_text(json.dumps({'permissions': {'deny': ['Read(//proc/*/environ)', 'Edit(//proc/*/fd/**)', 'Read(~/x)']}}))
        self.path.chmod(0o600)
        self.assertEqual(run(self.path).returncode, 0)
        self.assertEqual(self.load()['permissions']['deny'], POLICY['permissions']['deny'] + ['Read(~/x)'])

    def test_idempotent(self):
        run(self.path)
        before = self.path.read_text()
        result = run(self.path)
        self.assertEqual(result.stdout.strip(), 'unchanged')
        self.assertEqual(self.path.read_text(), before)
        self.assertEqual(list(self.dir.glob('settings.json.bak-*')), [])

    def test_invalid_existing_json_fails_without_clobbering(self):
        for content in ['{not json', '[1, 2]', ' \n\t\n', '{"permissions": {"deny": "Read(foo)"}}',
                        '{"permissions": {"deny": [{"a": 1}]}}']:
            self.path.write_text(content)
            result = run(self.path)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('refusing to overwrite', result.stderr)
            self.assertEqual(self.path.read_text(), content)

    def test_empty_existing_file_is_replaced(self):
        self.path.write_text('')
        result = run(self.path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'changed')
        self.assertEqual(self.load()['cleanupPeriodDays'], 30)

    def test_back_to_back_changes_keep_every_backup(self):
        self.path.write_text(json.dumps({'theme': 'dark'}))
        for value in (1, 2):
            self.assertEqual(run(self.path).returncode, 0)
            self.path.write_text(json.dumps({'theme': 'dark', 'cleanupPeriodDays': value}))
        self.assertEqual(run(self.path).returncode, 0)
        self.assertEqual(len(list(self.dir.glob('settings.json.bak-*'))), 3)

    def test_symlinked_settings_are_written_through(self):
        target = self.dir / 'real.json'
        target.write_text(json.dumps({'theme': 'dark'}))
        self.path.symlink_to(target)
        self.assertEqual(run(self.path).returncode, 0)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(json.loads(target.read_text())['theme'], 'dark')
        self.assertEqual(json.loads(target.read_text())['cleanupPeriodDays'], 30)

    def test_invalid_policy_fails(self):
        result = run(self.path, raw='nope')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.path.exists())

    def test_check_mode_writes_nothing(self):
        result = run(self.path, POLICY, '--check')
        self.assertEqual(result.stdout.strip(), 'changed')
        self.assertFalse(self.path.exists())

    def test_legacy_local_settings_are_never_deleted_by_key_shape(self):
        legacy = self.dir / 'settings.local.json'
        custom = {'sandbox': {'excludedCommands': ['custom command']}, 'env': {'CUSTOM': 'keep'}}
        legacy.write_text(json.dumps(custom))
        self.assertEqual(run(self.path, POLICY).returncode, 0)
        self.assertTrue(legacy.exists())
        self.assertEqual(json.loads(legacy.read_text()), custom)
        self.assertNotEqual(run(self.path, POLICY, '--remove-legacy', str(legacy)).returncode, 0)

    def test_defaults_fill_only_missing_keys(self):
        defaults = {'extraKnownMarketplaces': {'m': {'source': {'source': 'github', 'repo': 'o/m'}}},
                    'enabledPlugins': {'p@m': True, 'q@m': True}}
        self.path.write_text(json.dumps({'enabledPlugins': {'p@m': False},
                                         'extraKnownMarketplaces': {'m': {'source': {'source': 'directory',
                                                                                      'path': '/src/m'}}}}))
        self.path.chmod(0o600)
        result = run(self.path, POLICY, '--defaults', json.dumps(defaults))
        self.assertEqual(result.returncode, 0, result.stderr)
        data = self.load()
        self.assertEqual(data['enabledPlugins'], {'p@m': False, 'q@m': True})
        self.assertEqual(data['extraKnownMarketplaces'], {'m': {'source': {'source': 'directory', 'path': '/src/m'}}})
        self.assertEqual(run(self.path, POLICY, '--defaults', json.dumps(defaults)).stdout.strip(), 'unchanged')

    def test_defaults_fill_an_existing_entrys_absent_keys_only(self):
        defaults = {'extraKnownMarketplaces': {'m': {'source': {'source': 'github', 'repo': 'o/m'}, 'autoUpdate': True},
                                               'n': {'source': {'source': 'github', 'repo': 'o/n'}, 'autoUpdate': True}}}
        self.path.write_text(json.dumps({'extraKnownMarketplaces': {
            'm': {'source': {'source': 'directory', 'path': '/src/m'}},
            'n': {'source': {'source': 'github', 'repo': 'o/n'}, 'autoUpdate': False}}}))
        self.path.chmod(0o600)
        result = run(self.path, POLICY, '--defaults', json.dumps(defaults))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.load()['extraKnownMarketplaces'], {
            'm': {'source': {'source': 'directory', 'path': '/src/m'}, 'autoUpdate': True},
            'n': {'source': {'source': 'github', 'repo': 'o/n'}, 'autoUpdate': False}})
        self.assertEqual(run(self.path, POLICY, '--defaults', json.dumps(defaults)).stdout.strip(), 'unchanged')

    def test_retire_drops_stale_user_rules_unless_policy_denies_them(self):
        self.path.write_text(json.dumps({'permissions': {'deny': ['Bash(rm -rf /*)', 'Bash(curl *)', 'Bash(sudo *)'],
                                                         'defaultMode': 'default'}}))
        policy = dict(POLICY, permissions={'defaultMode': 'bypassPermissions', 'deny': ['Bash(curl *)']})
        result = run(self.path, policy, '--retire', json.dumps(['Bash(rm -rf /*)', 'Bash(curl *)']))
        self.assertEqual(result.returncode, 0, result.stderr)
        perms = self.load()['permissions']
        self.assertEqual(perms['deny'], ['Bash(curl *)', 'Bash(sudo *)'])
        self.assertEqual(perms['defaultMode'], 'bypassPermissions')
        for bad in (['--retire', '{}'], ['--retire', 'not-json'], ['--retire', '["x", 1]'], ['--retire']):
            self.assertNotEqual(run(self.path, POLICY, *bad).returncode, 0, bad)

    def test_hooks_keep_user_entries_and_replace_earlier_managed_ones(self):
        guard = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/usr/bin/python3 -I /h/hooks/new.py'}]}
        mine = {'matcher': 'Edit', 'hooks': [{'type': 'command', 'command': 'my-lint "unbalanced'}]}
        neighbour = {'matcher': 'Edit', 'hooks': [{'type': 'command', 'command': '/h/hooks/my-own.sh'}]}  # same dir
        old = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': 'python3 /h/hooks/new.py'}]}  # earlier copy
        self.path.write_text(json.dumps({'hooks': {'PreToolUse': [mine, neighbour, old], 'Stop': [mine]}}))
        policy = dict(POLICY, hooks={'PreToolUse': [guard]})
        self.assertEqual(run(self.path, policy).returncode, 0)
        self.assertEqual(self.load()['hooks'], {'PreToolUse': [mine, neighbour, guard], 'Stop': [mine]})
        self.assertEqual(run(self.path, policy).stdout.strip(), 'unchanged')
        # a user hook sharing a group with an earlier copy stays; odd entries stay as they are
        shared = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/u/mine.sh'},
                                               {'type': 'command', 'command': 'python3 /h/hooks/new.py'}]}
        self.path.write_text(json.dumps({'hooks': {'PreToolUse': [shared, 'odd', {'matcher': 'x'}]}}))
        self.assertEqual(run(self.path, policy).returncode, 0)
        self.assertEqual(self.load()['hooks']['PreToolUse'], [
            {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/u/mine.sh'}]}, 'odd', {'matcher': 'x'}, guard])
        for value, kept in [('oops', []), (None, []), (mine, [mine])]:  # a lone group dict is kept as a list
            self.path.write_text(json.dumps({'hooks': {'PreToolUse': value}}))
            self.assertEqual(run(self.path, policy).returncode, 0)
            self.assertEqual(self.load()['hooks'], {'PreToolUse': kept + [guard]})

    def test_a_retired_hook_is_dropped_and_the_users_neighbour_stays(self):
        guard = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/usr/bin/python3 -I /h/hooks/bash-guard.py'}]}
        user = {'type': 'command', 'command': '/u/mine.sh'}
        old = [{'type': 'command', 'command': '/usr/bin/python3 -I /h/hooks/%s' % name}
               for name in ('file-heredoc-guard.py', 'background-guard.py')]
        # one group with only retired hooks goes; one shared with a user hook keeps the user's
        self.path.write_text(json.dumps({'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': old},
                                                                  {'matcher': 'Bash', 'hooks': old[:1] + [user]}]}}))
        self.assertEqual(run(self.path, dict(POLICY, hooks={'PreToolUse': [guard]})).stdout.strip(), 'changed')
        self.assertEqual(self.load()['hooks'], {'PreToolUse': [{'matcher': 'Bash', 'hooks': [user]}, guard]})

    def test_only_the_exact_retired_command_is_dropped(self):
        guard = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/usr/bin/python3 -I /h/hooks/bash-guard.py'}]}
        old = '/usr/bin/python3 -I /h/hooks/background-guard.py'
        mine = [{'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/u/bin/background-guard.py'}]},  # another folder
                {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/usr/bin/printf %s /h/hooks/background-guard.py'}]},
                {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/usr/bin/python3 /h/hooks/background-guard.py'}]},
                {'matcher': 'Bash', 'hooks': [{'type': 'prompt', 'command': old}]}]
        # in any group: a retired script that a later release stops deploying blocks every call its matcher matches
        gone = [{'matcher': matcher, 'hooks': [{'type': 'command', 'command': old}]} for matcher in ('Bash', 'Edit', 'Bash|Edit')]
        gone.append({'hooks': [{'type': 'command', 'command': old}]})  # no matcher: every tool
        self.path.write_text(json.dumps({'hooks': {'PreToolUse': mine + gone}}))
        run(self.path, dict(POLICY, hooks={'PreToolUse': [guard]}))
        self.assertEqual(self.load()['hooks'], {'PreToolUse': mine + [guard]})

    def test_a_policy_with_a_prompt_hook_still_merges_and_a_dotted_path_is_matched(self):
        guard = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/usr/bin/python3 -I /h/hooks/bash-guard.py'}]}
        prompt = {'matcher': 'Edit', 'hooks': [{'type': 'prompt', 'prompt': 'Check the edit.'}]}  # no command words
        mine = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/u/bin/background-guard.py'}]}  # one word, kept
        dotted = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '/usr/bin/python3 -I /h/hooks/./background-guard.py'}]}
        self.path.write_text(json.dumps({'hooks': {'PreToolUse': [mine, dotted]}}))
        run(self.path, dict(POLICY, hooks={'PreToolUse': [prompt, guard]}))
        self.assertEqual(self.load()['hooks'], {'PreToolUse': [mine, prompt, guard]})

    def test_defaults_must_be_an_object(self):
        self.assertNotEqual(run(self.path, POLICY, '--defaults', '[]').returncode, 0)
        self.assertNotEqual(run(self.path, POLICY, '--defaults').returncode, 0)
        self.assertFalse(self.path.exists())


class ConcurrentWriteTests(unittest.TestCase):
    """The helper in-process, with a write by another program (Claude Code) landing mid-merge."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location('merge_claude_settings', HELPER)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / 'settings.json'
        self.path.write_text(json.dumps({'theme': 'dark'}))
        self.edits = 0
        real = self.mod.tempfile.mkstemp

        def mkstemp_after_an_edit(*args, **kwargs):  # the edit lands after the read, before the replace
            if self.edits:
                self.edits -= 1
                data = json.loads(self.path.read_text())
                data['userKey'] = data.get('userKey', 0) + 1
                self.path.write_text(json.dumps(data))
            return real(*args, **kwargs)
        patcher = mock.patch.object(self.mod.tempfile, 'mkstemp', side_effect=mkstemp_after_an_edit)
        patcher.start()
        self.addCleanup(patcher.stop)

    def main(self):
        with mock.patch.object(self.mod.sys, 'stdin', io.StringIO(json.dumps(POLICY))), \
                mock.patch('builtins.print'):
            self.mod.main(['merge', str(self.path)])

    def leftovers(self):
        return sorted(p.name for p in self.dir.iterdir() if p.name.startswith('.settings-'))

    def test_an_edit_made_during_the_merge_is_kept(self):
        self.edits = 1
        self.main()
        data = json.loads(self.path.read_text())
        self.assertEqual((data['userKey'], data['theme'], data['cleanupPeriodDays']), (1, 'dark', 30))
        backups = list(self.dir.glob('settings.json.bak-*'))
        self.assertEqual([json.loads(b.read_text()) for b in backups], [{'theme': 'dark', 'userKey': 1}])
        self.assertEqual(self.leftovers(), [])

    def test_a_file_that_keeps_changing_is_left_alone(self):
        self.edits = 100
        with self.assertRaises(SystemExit) as ctx, mock.patch.object(self.mod.sys, 'stderr', io.StringIO()):
            self.main()
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertNotIn('cleanupPeriodDays', json.loads(self.path.read_text()))
        self.assertEqual(list(self.dir.glob('settings.json.bak-*')), [])
        self.assertEqual(self.leftovers(), [])

    def test_a_failed_replace_leaves_no_temporary_file(self):
        before = self.path.read_text()
        with mock.patch.object(self.mod.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.main()
        self.assertEqual(self.path.read_text(), before)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual([p.name for p in self.dir.glob('settings.json.bak-*')], [], 'the unchanged file needs no backup')

    def test_giving_up_on_backup_names_keeps_the_backups_that_were_there(self):
        stamp = '20261229T120000'
        names = [f'settings.json.bak-{stamp}'] + [f'settings.json.bak-{stamp}-{n}' for n in range(1, 100)]
        for name in names:
            (self.dir / name).write_text('older settings')
        with mock.patch.object(self.mod.time, 'strftime', return_value=stamp):
            with self.assertRaises(SystemExit):
                self.main()
        self.assertEqual(sorted(p.name for p in self.dir.glob('settings.json.bak-*')), sorted(names), 'an earlier backup was removed')
        self.assertEqual(self.leftovers(), [])


if __name__ == '__main__':
    unittest.main()
