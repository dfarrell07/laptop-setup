#!/usr/bin/env python3
"""The drive-sync command's guards (roles/drive_sync, docs/drive-sync.md), with stub rclone and gitleaks."""
import hashlib
import json
import os
import runpy
import plistlib
import re
import shlex
from pathlib import Path
import shutil
import signal
import sys
import subprocess
import tempfile
import unicodedata
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
fixture_vault = runpy.run_path(str(ROOT / 'scripts/vault-test-fixture.py'))['fixture_vault']
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    _found = shutil.which('ansible-playbook')
    ANSIBLE = Path(_found) if _found else None

# Stub rclone: logs every call; behaviour comes from STUB_* variables.
RCLONE = r'''#!/bin/bash
echo "$*" >> "$STUB_LOG"
[[ -n $STUB_LOG_RCLONE_ENV ]] && { env | grep '^RCLONE_' >> "$STUB_LOG.env" || true; }
while [[ $1 == --config || $1 == --ask-password=false ]]; do [[ $1 == --config ]] && shift; shift; done
cmd=$1; shift
target=""; for a in "$@"; do [[ $a == -* || $a == *.partial* || $a == "*"* || $a == /* && ! -e $a ]] && continue; target=$a; done
case $cmd in
  listremotes) [[ -n $STUB_CONF_BROKEN ]] && { echo "CRITICAL: failed to load config" >&2; exit 1; }
               [[ -n $STUB_NO_REMOTE ]] || echo "drive-owner:" ;;
  about) [[ -n $STUB_NO_TOKEN ]] && exit 1; [[ " $* " == *" --json "* ]] && echo "{\"free\": ${STUB_FREE:-1000000}}" || echo "Free: 1 GiB" ;;
  lsf)
    for a in "$@"; do
      case $a in
        drive-*) [[ -n $STUB_REMOTE_ERR ]] && exit 5; [[ -n $STUB_REMOTE_MISSING ]] && exit 3
                 [[ -n $STUB_REMOTE_FILES ]] && echo "old.bin"
                 [[ -n $STUB_REMOTE_OWNER ]] && echo ".drive-sync-machine"
                 # files three levels down, which a depth-limited listing would not see
                 [[ -n $STUB_REMOTE_DEEP && " $* " != *" --max-depth "* ]] && echo "proj/run1/step.ckpt"
                 [[ -n $STUB_REMOTE_EMPTYDIR && " $* " != *" --files-only "* ]] && echo "kept/"
                 exit 0 ;;
        /*) [[ -d $a ]] || continue  # a filter such as /.pulled/**
            (cd "$a" && find . -type f ! -name .gitleaksignore | sed 's|^\./||'); exit 0 ;;  # BSD find: no -printf
      esac
    done ;;
  lsjson)
    if [[ " $* " == *" --stat "* ]]; then
      [[ -n $STUB_STAT_WAIT ]] && { touch "$STUB_STAT_WAIT"; sleep 30; }
      [[ -n $STUB_SRC_MISSING ]] && exit 3
      [[ " $* " == *.bin* ]] && echo '{"IsDir": false}' || echo '{"IsDir": true}'; exit 0
    fi
    target=${@: -1}
    if [[ $target == drive-* ]]; then
      [[ -n $STUB_LIST_ERR ]] && exit 5
      [[ -n $STUB_REMOTE_FILES ]] && echo '[{"Path": "old.bin", "Size": 1}]' || echo '[]'
    elif [[ -n $STUB_SRC_JSON ]]; then
      printf '%s\n' "$STUB_SRC_JSON"
    else
      python3 -I -c 'import json, os, sys
r = sys.argv[1]
print(json.dumps([{"Path": os.path.relpath(os.path.join(d, n), r), "Size": os.path.getsize(os.path.join(d, n))}
                  for d, _, fs in os.walk(r) for n in fs
                  if n != ".gitleaksignore" and not os.path.islink(os.path.join(d, n))]))' "$target"
    fi ;;
  cat) echo "$STUB_REMOTE_OWNER" ;;
  rcat) cat >"$STUB_LOG.rcat" ;;
  sync|copy|copyto) [[ -n $STUB_HOLD ]] && sleep "$STUB_HOLD"; [[ $cmd == copy && -n $STUB_COPY_FAIL ]] && exit 1; exit 0 ;;
esac
'''


def render(template, dest, extra=None):
    """Render one drive_sync template with the test variables (and extra) into dest."""
    variables = {'drive_sync_config': '/tmp/conf', 'drive_sync_root': '@ROOT@', 'drive_sync_host': 'lap1',
                 'drive_sync_accounts': ['owner'], 'ansible_managed': 'test', **(extra or {})}
    play = [{'hosts': 'localhost', 'gather_facts': False, 'vars': variables,
             'tasks': [{'name': 'Render', 'ansible.builtin.template': {
                 'src': str(ROOT / 'roles/drive_sync/templates' / template), 'dest': str(dest), 'mode': '0755'}}]}]
    (dest.parent / f'{dest.name}.play.yml').write_text(yaml.safe_dump(play))
    result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(dest.parent / f'{dest.name}.play.yml')],
                            capture_output=True, text=True, timeout=180,
                            env=dict(os.environ, ANSIBLE_NOCOLOR='1',
                                     ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')))
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return dest.read_text()


MACOS = os.uname().sysname == 'Darwin'
BREW = '/opt/homebrew' if os.uname().machine == 'arm64' else '/usr/local'


def this_machine():
    """The marker drive-sync writes for this machine: a hash of /etc/machine-id, or of the Mac's IOPlatformUUID."""
    if MACOS:
        out = subprocess.run(['/usr/sbin/ioreg', '-rd1', '-c', 'IOPlatformExpertDevice'], capture_output=True,
                             text=True, check=True).stdout
        ident = re.search(r'"IOPlatformUUID" = "([^"]+)"', out).group(1).replace('-', '').lower()
    else:
        ident = Path('/etc/machine-id').read_text().strip()
    return hashlib.sha256(ident.encode()).hexdigest()[:16]


# Stubs stand in for rclone, gitleaks and the network on both systems; the machine identity and flock are the real
# ones (Linux: /etc/machine-id and util-linux; macOS: ioreg and Homebrew's flock), so a Mac runs these tests too.
@unittest.skipUnless(os.uname().sysname in ('Linux', 'Darwin'), 'Linux or macOS')
class DriveSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        script = cls.dir / 'drive-sync'
        play = [{'hosts': 'localhost', 'gather_facts': False,
                 'vars': {'drive_sync_config': '/tmp/conf', 'drive_sync_root': '@ROOT@', 'drive_sync_host': 'lap1',
                          'drive_sync_accounts': ['owner'], 'ansible_managed': 'test',
                          'is_macos': MACOS, 'dotfiles_homebrew_prefix': BREW},  # macOS: Homebrew's bash
                 'tasks': [{'name': 'Render', 'ansible.builtin.template': {
                     'src': str(ROOT / 'roles/drive_sync/templates/drive-sync.sh.j2'), 'dest': str(script),
                     'mode': '0755'}}]}]
        (cls.dir / 'play.yml').write_text(yaml.safe_dump(play))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(cls.dir / 'play.yml')],
                                capture_output=True, text=True, timeout=180, env=dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')))
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        cls.template = script.read_text()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.case = tempfile.TemporaryDirectory()
        base = Path(self.case.name)
        self.root = base / 'drive'
        (self.root / 'owner').mkdir(parents=True)
        self.bin = base / 'bin'
        self.bin.mkdir()
        (self.bin / 'rclone').write_text(RCLONE)
        (self.bin / 'gitleaks').write_text('#!/bin/sh\necho "$*" >> "$STUB_LOG.gitleaks"\nexit ${STUB_GITLEAKS_RC:-0}\n')
        (self.bin / 'getent').write_text('#!/bin/sh\nexit 0\n')  # online
        # the default route and NetworkManager's metered flag (STUB_METERED), never the host's real network
        (self.bin / 'ip').write_text('#!/bin/sh\n[ "$*" = "route show default" ] && '
                                     'echo "default via 10.0.0.1 dev wlp1s0 proto dhcp metric 600"\nexit 0\n')
        (self.bin / 'nmcli').write_text('#!/bin/sh\necho "$*" >> "$STUB_LOG.nmcli"\n'
                                        '[ "$*" = "-t -g GENERAL.METERED dev show wlp1s0" ] && echo "${STUB_METERED:-no}"\n')
        for name in ('rclone', 'gitleaks', 'getent', 'ip', 'nmcli'):
            (self.bin / name).chmod(0o755)
        self.script = base / 'drive-sync'
        self.conf = base / 'drive-sync.conf'
        self.conf.write_text('[drive-owner]\ntype = drive\ntoken = present\n')
        self.install(self.template)
        self.log = base / 'rclone.log'
        path = f'{self.bin}:{BREW}/bin:/usr/bin:/bin:/usr/sbin' if MACOS else f'{self.bin}:/usr/bin:/bin'
        self.env = dict(os.environ, PATH=path, HOME=str(base), XDG_RUNTIME_DIR=str(base),
                        STUB_LOG=str(self.log))

    def install(self, template):
        self.script.write_text(template.replace("'@ROOT@'", str(self.root)).replace('@ROOT@', str(self.root))
                               .replace('CONF=/tmp/conf', f'CONF={self.conf}'))
        self.script.chmod(0o755)

    def tearDown(self):
        self.case.cleanup()

    def run_tty(self, *args, answer):
        """Run drive-sync with a terminal on stdin (adopt asks for confirmation) and type answer."""
        import pty
        master, slave = pty.openpty()
        proc = subprocess.Popen([str(self.script), *args], stdin=slave, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=self.env)
        os.close(slave)
        os.write(master, (answer + '\n').encode())
        out, err = proc.communicate(timeout=60)
        os.close(master)
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)

    def run_sync(self, *args, **stub):
        env = dict(self.env, **{f'STUB_{k.upper()}': str(v) for k, v in stub.items()})
        return subprocess.run([str(self.script), *args], capture_output=True, text=True, env=env, timeout=60)

    def calls(self, verb):
        if not self.log.exists():
            return []
        return [line for line in self.log.read_text().splitlines() if f' {verb} ' in f' {line} ']

    def test_push_uploads_with_the_filters_to_this_hosts_folder(self):
        (self.root / 'owner/model.bin').write_text('x')
        result = self.run_sync('push', 'owner')
        self.assertEqual(result.returncode, 0, result.stderr)
        sync = self.calls('sync')
        self.assertEqual(len(sync), 1)
        self.assertIn(f'{self.root}/owner drive-owner:laptop-drive/lap1', sync[0])
        for flag in ("/.pulled/**", "*.partial", "*.pem", "--drive-stop-on-upload-limit"):
            self.assertIn(flag, sync[0])

    def test_empty_tree_never_empties_a_non_empty_drive_copy(self):
        (self.root / 'owner/.gitleaksignore').write_text('')  # does not count as content
        result = self.run_sync('push', 'owner', remote_files=1, remote_owner=this_machine())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('refusing to push an empty', result.stderr)
        self.assertIn('drive-sync pull owner lap1', result.stderr)
        self.assertEqual(self.calls('sync'), [])

    def test_empty_tree_never_empties_a_drive_copy_with_deep_files_only(self):
        result = self.run_sync('push', 'owner', remote_deep=1, remote_owner=this_machine())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('refusing to push an empty', result.stderr)
        self.assertEqual(self.calls('sync'), [])

    def test_file_names_rclone_encodes_are_sized(self):
        (self.root / 'owner/tab\tname.bin').write_text('x' * 7)  # rclone shows the tab as a symbol
        result = self.run_sync('push', 'owner', free=3)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('needs 7', result.stderr)

    def test_file_names_with_spaces_are_sized(self):
        (self.root / 'owner/ notes.txt').write_text('x' * 10)
        result = self.run_sync('push', 'owner', free=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('needs 10', result.stderr)

    def test_timer_skips_an_account_not_set_up_yet_but_fails_on_a_refused_token(self):
        (self.root / 'owner/model.bin').write_text('x')
        self.conf.write_text('[drive-owner]\ntype = drive\n')  # no token yet
        result = self.run_sync('push', '--timer')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('skipping owner: not authorized yet', result.stdout)
        self.assertNotEqual(self.run_sync('push', 'owner').returncode, 0)  # a manual push still fails
        self.conf.write_text('[drive-owner]\ntype = drive\ntoken = present\n')  # a token Drive refuses
        result = self.run_sync('push', '--timer', no_token=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('revoked or expired', result.stderr)
        result = self.run_sync('push', '--timer', conf_broken=1)  # an unreadable config is not "not set up yet"
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cannot read', result.stderr)
        self.assertEqual(self.calls('sync'), [])

    def test_an_unfinished_drive_connect_is_not_pushed(self):
        (self.root / 'owner/model.bin').write_text('x')
        self.conf.write_text('[drive-owner]\ntype = drive\nclient_id = c\ntoken = present\n')
        self.conf.with_name(self.conf.name + '.drive-connect-before-owner').write_text('{}')
        result = self.run_sync('push', '--timer')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('skipping owner: make drive-connect has not finished', result.stdout)
        result = self.run_sync('push', 'owner')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('run it again', result.stderr)
        self.assertEqual(self.calls('sync'), [])

    def test_secret_finding_or_missing_gitleaks_stops_the_push(self):
        (self.root / 'owner/model.bin').write_text('x')
        result = self.run_sync('push', 'owner', gitleaks_rc=3)  # a finding
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('.gitleaksignore', result.stderr)
        self.assertIn('--exit-code 3', Path(f'{self.log}.gitleaks').read_text())
        result = self.run_sync('push', 'owner', gitleaks_rc=1)  # gitleaks' own error, such as a missing config
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('gitleaks failed (exit 1', result.stderr)
        self.assertNotIn('finding above', result.stderr)
        (self.bin / 'gitleaks').unlink()
        if MACOS:  # Homebrew's bin is on the test PATH: shadow it without its real gitleaks
            shadow = self.root.parent / 'brew-bin'
            shadow.mkdir()
            for tool in Path(BREW, 'bin').iterdir():
                if tool.name != 'gitleaks':
                    (shadow / tool.name).symlink_to(tool)
            self.env = dict(self.env, PATH=self.env['PATH'].replace(f'{BREW}/bin', str(shadow)))
        result = self.run_sync('push', 'owner')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('gitleaks not found', result.stderr)
        self.assertEqual(self.calls('sync'), [])

    def test_push_needing_more_than_the_free_space_is_refused(self):
        (self.root / 'owner/big.bin').write_bytes(b'x' * 5000)
        result = self.run_sync('push', 'owner', free=1000)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('bytes free but this push needs 5000', result.stderr)
        self.assertEqual(self.calls('sync'), [])

    def test_missing_rclone_is_named(self):
        empty = self.root.parent / 'nobin'
        empty.mkdir()
        result = subprocess.run(['/bin/bash', str(self.script), 'push', 'owner'], capture_output=True, text=True,
                                env=dict(self.env, PATH=str(empty)), timeout=60)
        self.assertEqual(result.returncode, 1)
        self.assertIn('rclone not found', result.stderr)

    def test_symlinked_account_root_is_scanned_through_the_link(self):
        real = self.root.parent / 'bigdisk'
        real.mkdir()
        (real / 'model.bin').write_text('x')
        (self.root / 'owner').rmdir()
        (self.root / 'owner').symlink_to(real)
        result = self.run_sync('push', 'owner')
        self.assertEqual(result.returncode, 0, result.stderr)
        scan = Path(f'{self.log}.gitleaks').read_text()
        self.assertIn(f'dir {self.root}/owner/ ', scan)  # the trailing slash makes gitleaks follow the link

    def test_symlinks_in_the_tree_are_refused_outside_skipped_paths(self):
        real = self.root.parent / 'elsewhere'
        real.mkdir()
        owner = self.root / 'owner'
        (owner / 'model.bin').write_text('x')
        (owner / '.pulled').mkdir()
        (owner / '.pulled/ok').symlink_to(real)  # pulled copies are never pushed
        (owner / 'run.partial').mkdir()
        (owner / 'run.partial/lib64').symlink_to('lib')  # an unfinished directory is skipped whole
        (owner / 'cache.tmp').symlink_to(real)
        result = self.run_sync('push', 'owner')
        self.assertEqual(result.returncode, 0, result.stderr)
        for name, target in (('run', real), ('a.txt', owner / 'model.bin'), ('disk', self.root.parent / 'unmounted')):
            (owner / name).symlink_to(target)
            result = self.run_sync('push', 'owner')
            self.assertNotEqual(result.returncode, 0, name)
            self.assertIn(f'{owner}/{name} is a symlink', result.stderr)
            (owner / name).unlink()
        self.assertEqual(len(self.calls('sync')), 1)

    def test_a_folder_another_machine_pushes_to_is_refused(self):
        (self.root / 'owner/model.bin').write_text('x')
        result = self.run_sync('push', 'owner', remote_owner='0123456789abcdef')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('belongs to another machine', result.stderr)
        self.assertEqual(self.calls('sync'), [])
        mine = this_machine()
        result = self.run_sync('push', 'owner', remote_owner=f'{mine} ')  # whitespace around the marker is ignored
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls('sync')), 1)
        self.assertEqual(self.calls('rcat'), [])  # already this machine's
        result = self.run_sync('push', 'owner')  # an unclaimed folder is claimed before the upload
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(f'{self.log}.rcat').read_text(), mine + '\n')
        self.assertFalse((self.root / 'owner/.drive-sync-machine').exists())
        Path(f'{self.log}.rcat').unlink()
        result = self.run_sync('push', 'owner', remote_owner='0123456789abcdef')
        self.assertIn('drive-sync adopt owner', result.stderr)  # a reinstall's way back in
        self.assertLess(result.stderr.index('drive_sync_host'), result.stderr.index('adopt'))  # the common case first
        # an empty or garbled marker is an error, never "unowned"
        result = self.run_sync('push', 'owner', remote_owner=' ')
        self.assertIn('empty or invalid', result.stderr)
        self.assertFalse(Path(f'{self.log}.rcat').exists())
        self.assertEqual(len(self.calls('sync')), 2)

    def test_adopt_confirms_then_restores_before_any_push(self):
        result = self.run_sync('adopt', 'owner')  # no terminal: never adopts unattended
        self.assertIn('run it in a terminal', result.stderr)
        result = self.run_tty('adopt', 'owner', answer='lap2')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not adopted', result.stderr)
        self.assertFalse(Path(f'{self.log}.rcat').exists())
        result = self.run_tty('adopt', 'owner', answer='lap1')
        self.assertEqual(result.returncode, 0, result.stderr)
        mine = this_machine()
        self.assertEqual(Path(f'{self.log}.rcat').read_text(), mine + '\n')
        self.assertEqual(len(self.calls('copy')), 1)  # the restore ran
        self.assertFalse((self.root / 'owner/.drive-sync-restoring').exists())
        Path(f'{self.log}.rcat').unlink()
        env_fail = dict(self.env, STUB_COPY_FAIL='1')
        self.env, saved = env_fail, self.env
        result = self.run_tty('adopt', 'owner', answer='lap1')  # a restore that fails keeps pushes refused
        self.env = saved
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.root / 'owner/.drive-sync-restoring').exists())
        (self.root / 'owner/model.bin').write_text('x')
        self.assertIn('a restore of', self.run_sync('push', 'owner').stderr)

    @unittest.skipUnless(shutil.which('rclone'), 'rclone required')
    def test_partial_restore_of_an_empty_account_blocks_push_until_full_restore(self):
        remote = self.root / 'remote'
        backup = remote / 'laptop-drive/lap1'
        backup.mkdir(parents=True)
        for filename in ('a', 'b'):
            (backup / filename).write_text(filename)
        self.conf.write_text(f'[drive-owner]\ntype = alias\nremote = {remote}\ntoken = present\n')
        (self.bin / 'rclone').unlink()
        (self.bin / 'rclone').symlink_to(shutil.which('rclone'))
        (self.root / 'owner').mkdir(exist_ok=True)
        (self.root / 'owner/new').write_text('written after the loss')  # one local file does not make the tree whole
        result = self.run_sync('pull', 'owner', 'lap1/a')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'owner/a').read_text(), 'a')
        self.env['RCLONE_DRY_RUN'] = 'true'
        self.assertIn('a restore of', self.run_sync('push', 'owner').stderr)
        del self.env['RCLONE_DRY_RUN']
        result = self.run_sync('pull', 'owner', 'lap1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'owner/b').read_text(), 'b')
        self.assertFalse((self.root / 'owner/.drive-sync-restoring').exists())
        (self.bin / 'sort').write_text('#!/bin/sh\nexit 2\n')  # a comparison that fails keeps the marker
        (self.bin / 'sort').chmod(0o755)
        (self.root / 'owner/b').unlink()
        self.assertNotEqual(self.run_sync('pull', 'owner', 'lap1/b').returncode, 0)
        self.assertTrue((self.root / 'owner/.drive-sync-restoring').exists())
        (self.bin / 'sort').unlink()
        self.assertEqual(self.run_sync('pull', 'owner', 'lap1').returncode, 0)
        (self.root / 'owner/b').unlink()  # one file restored into an otherwise whole tree: pushes go on
        result = self.run_sync('pull', 'owner', 'lap1/b')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / 'owner/.drive-sync-restoring').exists())

    def test_other_host_pull_refuses_linked_ancestors_and_nested_links(self):
        dest = self.root / 'owner/.pulled/lap2/d'
        dest.mkdir(parents=True)
        (dest / 'link').symlink_to(self.bin)
        for path in ('lap2/d/link/a.bin', 'lap2/d', 'lap2/d/link'):
            with self.subTest(path):
                self.assertIn('symlink', self.run_sync('pull', 'owner', path).stderr)
        self.assertFalse(self.calls('copy') or self.calls('copyto'))

    def test_a_subpath_pull_never_clears_a_failed_restore(self):
        self.run_sync('pull', 'owner', 'lap1', copy_fail=1)
        self.assertTrue((self.root / 'owner/.drive-sync-restoring').exists())
        self.assertEqual(self.run_sync('pull', 'owner', 'lap1/sub').returncode, 0)
        self.assertTrue((self.root / 'owner/.drive-sync-restoring').exists())  # only a full restore clears it
        self.assertEqual(self.run_sync('pull', 'owner', 'lap1').returncode, 0)
        self.assertFalse((self.root / 'owner/.drive-sync-restoring').exists())

    def test_pull_of_a_missing_source_leaves_no_restore_marker(self):
        result = self.run_sync('pull', 'owner', 'lap1', src_missing=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('nothing to pull', result.stderr)
        self.assertFalse((self.root / 'owner/.drive-sync-restoring').exists())

    def test_a_restore_that_did_not_finish_blocks_pushes(self):
        result = self.run_sync('pull', 'owner', 'lap1', copy_fail=1)
        self.assertNotEqual(result.returncode, 0)
        (self.root / 'owner/model.bin').write_text('x')  # restored before the failure
        result = self.run_sync('push', 'owner')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('a restore of', result.stderr)
        self.assertEqual(self.calls('sync'), [])
        result = self.run_sync('pull', 'owner', 'lap1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / 'owner/.drive-sync-restoring').exists())
        self.assertEqual(self.run_sync('push', 'owner').returncode, 0)
        result = self.run_sync('pull', 'owner', 'lap2/proj', copy_fail=1)  # another host's files: no marker
        self.assertFalse((self.root / 'owner/.drive-sync-restoring').exists())

    def test_pull_waits_for_a_running_push(self):
        (self.root / 'owner/model.bin').write_text('x')
        env = dict(self.env, STUB_HOLD='3')
        first = subprocess.Popen([str(self.script), 'push', 'owner'], env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(50):
                if self.calls('sync'):
                    break
                subprocess.run(['sleep', '0.1'], check=True)
            else:
                self.fail('first push never reached sync')
            self.assertEqual(self.calls('copy'), [])
            self.run_sync('pull', 'owner', 'lap2/proj')
            first.poll()
            self.assertIsNotNone(first.returncode, 'pull returned while the push still held the lock')
        finally:
            first.communicate(timeout=30)
        self.assertEqual(len(self.calls('copy')), 1)

    def test_unauthorized_account_is_refused(self):
        (self.root / 'owner/model.bin').write_text('x')
        result = self.run_sync('push', 'owner', no_token=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('drive-sync auth owner', result.stderr)

    def test_timer_skips_while_a_push_runs(self):
        (self.root / 'owner/model.bin').write_text('x')
        env = dict(self.env, STUB_HOLD='3')
        first = subprocess.Popen([str(self.script), 'push', 'owner'], env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(50):  # wait until the first push holds the lock and is uploading
                if self.calls('sync'):
                    break
                subprocess.run(['sleep', '0.1'], check=True)
            else:
                self.fail('first push never reached sync')
            result = self.run_sync('push', '--timer')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('already running', result.stdout)
        finally:
            first.communicate(timeout=30)
        self.assertEqual(len(self.calls('sync')), 1)

    def test_listing_or_sizing_errors_fail_closed(self):
        (self.root / 'owner/model.bin').write_text('x')
        result = self.run_sync('push', 'owner', remote_err=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cannot list drive-owner', result.stderr)
        result = self.run_sync('push', 'owner', list_err=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cannot list drive-owner', result.stderr)
        self.assertEqual(self.calls('sync'), [])

    def test_first_push_sizes_the_whole_tree(self):
        (self.root / 'owner/a.bin').write_text('x' * 600)
        (self.root / 'owner/sub').mkdir()
        (self.root / 'owner/sub/b.bin').write_text('x' * 600)
        result = self.run_sync('push', 'owner', remote_missing=1, free=1000)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('needs 1200', result.stderr)  # the whole tree

    def test_pull_goes_to_pulled_and_this_host_restores_into_the_root(self):
        result = self.run_sync('pull', 'owner', 'mac1/voice/run1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'drive-owner:laptop-drive/mac1/voice/run1 {self.root}/owner/.pulled/mac1/voice/run1',
                      self.calls('copy')[-1])
        result = self.run_sync('pull', 'owner', 'lap1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'drive-owner:laptop-drive/lap1 {self.root}/owner ', self.calls('copy')[-1] + ' ')
        self.assertIn('--ignore-existing', self.calls('copy')[-1])  # a restore never overwrites local files
        result = self.run_sync('pull', 'owner', 'mac1/voice/step-1.bin')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'drive-owner:laptop-drive/mac1/voice/step-1.bin {self.root}/owner/.pulled/mac1/voice/step-1.bin',
                      self.calls('copyto')[-1])
        for bad in ('../x', '/abs/y', 'mac1/../../etc'):
            self.assertNotEqual(self.run_sync('pull', 'owner', bad).returncode, 0, bad)

    def test_timer_skips_a_metered_network_but_a_manual_push_goes_ahead(self):
        (self.root / 'owner/model.bin').write_text('x')
        for flag in ('yes', 'yes (guessed)'):
            result = self.run_sync('push', '--timer', metered=flag)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('metered network', result.stdout)
        self.assertEqual(self.calls('sync'), [])
        for flag in ('no', 'no (guessed)', 'unknown'):
            self.assertEqual(self.run_sync('push', '--timer', metered=flag).returncode, 0)
        self.assertEqual(len(self.calls('sync')), 3)
        result = self.run_sync('push', 'owner', metered='yes')  # asked for: uploads anyway
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls('sync')), 4)
        (self.bin / 'nmcli').unlink()  # no NetworkManager: unmetered
        if shutil.which('nmcli', path=self.env['PATH']):  # the host's own would report the real network
            shadow = self.bin.parent / 'without-nmcli'
            shadow.mkdir()
            for entry in os.scandir('/usr/bin'):
                if entry.name != 'nmcli':
                    os.symlink(entry.path, shadow / entry.name)
            self.env = dict(self.env, PATH=f'{self.bin}:{shadow}')
        self.assertEqual(self.run_sync('push', '--timer').returncode, 0)
        self.assertEqual(len(self.calls('sync')), 5)

    def test_macos_machine_identity_is_the_hardware_uuid_in_the_same_marker_format(self):
        if MACOS:  # the real ioreg
            (self.root / 'owner/model.bin').write_text('x')
            result = self.run_sync('push', 'owner')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertRegex(this_machine(), '^[0-9a-f]{16}$')
            self.assertEqual(Path(f'{self.log}.rcat').read_text(), this_machine() + '\n')
            return
        (self.bin / 'uname').write_text('#!/bin/sh\necho Darwin\n')
        (self.bin / 'ioreg').write_text('#!/bin/sh\n[ "$*" = "-rd1 -c IOPlatformExpertDevice" ] || exit 1\n'
                                        'echo \'  "IOPlatformSerialNumber" = "C02XXXXXXXXX"\'\n'
                                        'printf \'  "IOPlatformUUID" = "%s"\\n\' '
                                        '"${STUB_UUID-0A1B2C3D-4E5F-6789-ABCD-EF0123456789}"\n')
        for name in ('uname', 'ioreg'):
            (self.bin / name).chmod(0o755)
        (self.root / 'owner/model.bin').write_text('x')
        result = self.run_sync('push', 'owner')
        self.assertEqual(result.returncode, 0, result.stderr)
        want = hashlib.sha256(b'0a1b2c3d4e5f6789abcdef0123456789').hexdigest()[:16]
        self.assertEqual(Path(f'{self.log}.rcat').read_text(), want + '\n')
        result = self.run_sync('push', 'owner', uuid='')  # no identity: refused, never a shared marker
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('IOPlatformUUID', result.stderr)
        self.assertEqual(len(self.calls('sync')), 1)

    def test_no_config_file_yet_is_skipped_without_asking_rclone(self):
        self.conf.unlink()  # before the first make apply CHUNK=drive_sync with the OAuth client
        (self.root / 'owner/model.bin').write_text('x')
        result = self.run_sync('push', '--timer')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('skipping owner: no remote yet', result.stdout)
        self.assertNotIn('NOTICE', result.stdout + result.stderr)
        self.assertEqual(self.calls('listremotes'), [])  # rclone would log "Config file ... not found"
        result = self.run_sync('push', 'owner')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('make apply CHUNK=drive_sync', result.stderr)

    def test_status_tells_not_set_up_from_not_authorized(self):
        self.conf.unlink()
        self.assertIn('owner: not set up (no remote drive-owner): make apply CHUNK=drive_sync',
                      self.run_sync('status').stdout)
        self.conf.write_text('[drive-owner]\ntype = drive\n')
        self.assertIn('owner: not set up', self.run_sync('status', no_remote=1).stdout)
        self.assertIn('owner: not authorized (drive-sync auth owner)', self.run_sync('status').stdout)
        self.conf.write_text('[drive-owner]\ntype = drive\ntoken = present\n')
        self.assertIn('owner: Free: 1 GiB', self.run_sync('status').stdout)
        self.assertIn('owner: Drive refused the token', self.run_sync('status', no_token=1).stdout)

    def test_status_local_reads_the_config_only_and_never_asks_drive(self):
        self.conf.write_text('[drive-owner]\ntype = drive\ntoken = present\n')
        self.log.unlink(missing_ok=True)
        result = self.run_sync('status', '--local')
        self.assertEqual((result.returncode, result.stdout.strip()), (0, 'owner: token present (not checked with Drive)'))
        self.assertEqual(self.calls('about'), [])
        self.conf.write_text('[drive-owner]\ntype = drive\n')
        self.assertIn('owner: not authorized (drive-sync auth owner)', self.run_sync('status', '--local').stdout)
        self.assertIn('owner: not set up', self.run_sync('status', '--local', no_remote=1).stdout)
        self.conf.unlink()
        self.assertIn('owner: not set up (no remote drive-owner)', self.run_sync('status', '--local').stdout)
        self.assertEqual(self.run_sync('status', '--bogus').returncode, 1)

    def test_restore_refuses_symlinks_inside_account_tree_but_allows_linked_root_and_pulled(self):
        outside = self.root.parent / 'outside'
        outside.mkdir()
        owner = self.root / 'owner'
        (owner / 'dir').mkdir()
        (owner / 'dir/link').symlink_to(outside)
        (owner / 'dangling.bin').symlink_to(outside / 'missing')
        for path in ('lap1', 'lap1/dir', 'lap1/dir/link', 'lap1/dir/link/a.bin', 'lap1/dangling.bin'):
            with self.subTest(path):
                result = self.run_sync('pull', 'owner', path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('symlink', result.stderr)
                self.assertFalse((owner / '.drive-sync-restoring').exists())
        self.assertFalse(self.calls('copy') or self.calls('copyto'))
        # A symlinked account root and symlinks inside .pulled/ stay allowed.
        shutil.rmtree(owner)
        real = self.root.parent / 'bigdisk'
        (real / '.pulled').mkdir(parents=True)
        (real / '.pulled/ok').symlink_to(outside)
        owner.symlink_to(real)
        self.assertEqual(self.run_sync('pull', 'owner', 'lap1').returncode, 0)
        self.assertEqual(self.run_sync('pull', 'owner', 'lap1/sub').returncode, 0)
        # A symlink inside a symlinked account root is still refused.
        (real / 'escape').symlink_to(outside)
        result = self.run_sync('pull', 'owner', 'lap1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)

    def test_restore_refuses_a_linked_marker_and_empty_or_dot_path_parts(self):
        outside = self.root.parent / 'outside-marker'
        (self.root / 'owner/.drive-sync-restoring').symlink_to(outside)
        result = self.run_sync('pull', 'owner', 'lap1/sub')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)
        result = self.run_tty('adopt', 'owner', answer='lap1')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(Path(f'{self.log}.rcat').exists())  # ownership unchanged
        self.assertFalse(outside.exists())
        for path in ('lap1//', 'lap1/.', 'lap1//sub', 'lap1/./sub'):
            with self.subTest(path):
                result = self.run_sync('pull', 'owner', path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('bad path', result.stderr)
        self.assertFalse(self.calls('copy') or self.calls('copyto'))

    def test_a_directory_listing_collides_without_any_file_in_one_of_the_pair(self):
        nfc = unicodedata.normalize('NFC', 'caf\u00e9')
        nfd = unicodedata.normalize('NFD', 'caf\u00e9')
        listing = json.dumps([{'Path': nfc, 'Size': -1, 'IsDir': True}, {'Path': f'{nfd}/data', 'Size': 1}])
        result = self.run_sync('push', 'owner', src_json=listing)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(nfd, result.stderr)
        self.assertEqual(self.calls('sync'), [])

    def test_push_refuses_non_empty_remote_without_machine_marker(self):
        (self.root / 'owner/model.bin').write_text('x')
        for flag in ({'remote_files': 1}, {'remote_deep': 1}, {'remote_emptydir': 1}):
            with self.subTest(flag):
                result = self.run_sync('push', 'owner', **flag)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('drive-sync adopt owner', result.stderr)
                self.assertFalse(Path(f'{self.log}.rcat').exists())
        self.assertEqual(self.calls('sync'), [])
        # A missing or empty folder is still claimed automatically.
        for flag in ({'remote_missing': 1}, {}):
            with self.subTest(claimed=flag):
                Path(f'{self.log}.rcat').unlink(missing_ok=True)
                result = self.run_sync('push', 'owner', **flag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(Path(f'{self.log}.rcat').read_text(), this_machine() + '\n')

    def test_inherited_rclone_env_vars_are_unset(self):
        (self.root / 'owner/model.bin').write_text('x')
        saved = self.env
        self.env = dict(self.env, RCLONE_DRY_RUN='true', RCLONE_MAX_DEPTH='1',
                        RCLONE_DELETE_EXCLUDED='true', STUB_LOG_RCLONE_ENV='1')
        try:
            self.assertEqual(self.run_sync('push', 'owner').returncode, 0)
            self.assertEqual(self.run_sync('pull', 'owner', 'lap2/proj').returncode, 0)
        finally:
            self.env = saved
        env_log = Path(f'{self.log}.env')
        self.assertFalse(env_log.exists() and env_log.read_text().strip(),
                         env_log.read_text() if env_log.exists() else '')

    def test_unicode_normalization_collisions_are_refused(self):
        owner = self.root / 'owner'
        nfc = unicodedata.normalize('NFC', 'caf\u00e9.txt')
        nfd = unicodedata.normalize('NFD', 'caf\u00e9.txt')
        (owner / nfc).write_text('a')
        (owner / nfd).write_text('bb')
        stub = {}
        if len(list(owner.iterdir())) < 2:  # normalization-insensitive filesystem (macOS APFS)
            stub['src_json'] = json.dumps([{'Path': nfc, 'Size': 1}, {'Path': nfd, 'Size': 2}])
        result = self.run_sync('push', 'owner', **stub)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(nfc, result.stderr)
        self.assertIn(nfd, result.stderr)
        self.assertEqual(self.calls('sync'), [])
        self.assertFalse(Path(f'{self.log}.rcat').exists())
        # Two directories differing only in normalization (even with distinct filenames inside) collide too.
        for p in list(owner.iterdir()):
            p.unlink()
        nfc_dir = unicodedata.normalize('NFC', 'caf\u00e9')
        nfd_dir = unicodedata.normalize('NFD', 'caf\u00e9')
        (owner / nfc_dir).mkdir()
        (owner / nfc_dir / 'a.txt').write_text('1')
        (owner / nfd_dir).mkdir(exist_ok=True)
        (owner / nfd_dir / 'b.txt').write_text('2')
        stub = {}
        if len(list(owner.iterdir())) < 2:
            stub['src_json'] = json.dumps([{'Path': f'{nfc_dir}/a.txt', 'Size': 1},
                                           {'Path': f'{nfd_dir}/b.txt', 'Size': 1}])
        result = self.run_sync('push', 'owner', **stub)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(nfc_dir, result.stderr)
        self.assertIn(nfd_dir, result.stderr)
        self.assertEqual(self.calls('sync'), [])

    def test_subpath_pull_does_not_apply_root_anchored_excludes(self):
        for target in ('lap1/proj/sub', 'mac1/proj/sub'):
            with self.subTest(subpath=target):
                self.assertEqual(self.run_sync('pull', 'owner', target).returncode, 0)
                copy_call = self.calls('copy')[-1]
                for anchored in ('/.pulled/**', '/.gitleaksignore', '/.drive-sync-machine', '/.drive-sync-restoring'):
                    self.assertNotIn(anchored, copy_call)
                self.assertIn('*.partial', copy_call)
                self.assertIn('*.pem', copy_call)
        for target in ('lap1', 'mac1'):
            with self.subTest(root=target):
                self.assertEqual(self.run_sync('pull', 'owner', target).returncode, 0)
                copy_call = self.calls('copy')[-1]
                self.assertIn('/.pulled/**', copy_call)
                self.assertIn('/.drive-sync-machine', copy_call)
        if shutil.which('rclone'):
            remote = self.root / 'remote'
            backup = remote / 'laptop-drive/lap1'
            for rel in ('proj/sub/.pulled/kept.bin', 'proj/sub/.gitleaksignore',
                        'proj/sub/secret.pem', '.pulled/ignored.bin'):
                (backup / rel).parent.mkdir(parents=True, exist_ok=True)
                (backup / rel).write_text(rel)
            self.conf.write_text(f'[drive-owner]\ntype = alias\nremote = {remote}\ntoken = present\n')
            (self.bin / 'rclone').unlink()
            (self.bin / 'rclone').symlink_to(shutil.which('rclone'))
            result = self.run_sync('pull', 'owner', 'lap1/proj/sub')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((self.root / 'owner/proj/sub/.pulled/kept.bin').exists())
            self.assertTrue((self.root / 'owner/proj/sub/.gitleaksignore').exists())
            self.assertFalse((self.root / 'owner/proj/sub/secret.pem').exists())
            result = self.run_sync('pull', 'owner', 'lap1')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((self.root / 'owner/.pulled/ignored.bin').exists())


class RenderTests(unittest.TestCase):
    """macOS rendering (Homebrew bash, the LaunchAgent) and the README; runs on any OS."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        mac = {'is_macos': True, 'dotfiles_homebrew_prefix': '/opt/homebrew',
               'ansible_facts': {'user_dir': '/Users/someone'}}
        cls.mac_script = render('drive-sync.sh.j2', cls.dir / 'mac-drive-sync', mac)
        cls.linux_script = render('drive-sync.sh.j2', cls.dir / 'linux-drive-sync', {'is_macos': False})
        cls.plist = render('drive-sync-push.plist.j2', cls.dir / 'push.plist', mac)
        cls.push_readme = render('README.md.j2', cls.dir / 'push-README.md', mac)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_macos_runs_homebrew_bash_not_the_system_bash_3(self):
        self.assertTrue(self.mac_script.startswith('#!/opt/homebrew/bin/bash\n'))
        self.assertTrue(self.linux_script.startswith('#!/bin/bash\n'))
        result = subprocess.run(['bash', '-n', str(self.dir / 'mac-drive-sync')], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_launch_agent_pushes_every_30_minutes_with_homebrew_tools(self):
        plist = plistlib.loads(self.plist.encode())
        self.assertEqual(plist['Label'], 'com.laptop-setup.drive-sync-push')
        self.assertEqual(plist['StartInterval'], 1800)
        args = plist['ProgramArguments']
        self.assertEqual(args[:2], ['/bin/sh', '-c'])
        self.assertIn('exec "$2" push --timer', args[2])  # the job's exit status is the push's
        self.assertEqual(args[4:], ['/Users/someone/.local/state/log/drive-sync-push.log',
                                    '/Users/someone/.local/bin/drive-sync'])
        path = plist['EnvironmentVariables']['PATH'].split(':')
        self.assertLess(path.index('/opt/homebrew/bin'), path.index('/usr/bin'))  # rclone, flock, gitleaks
        self.assertIn('/usr/sbin', path)  # ioreg

    def test_launch_agent_log_wrapper_keeps_the_exit_status(self):
        with tempfile.TemporaryDirectory() as name:
            fake = Path(name) / 'drive-sync'
            fake.write_text('#!/bin/sh\necho "$@"\nexit 7\n')
            fake.chmod(0o755)
            log = Path(name) / 'push.log'
            args = plistlib.loads(self.plist.encode())['ProgramArguments']
            result = subprocess.run(args[:4] + [str(log), str(fake)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 7)
            self.assertEqual(log.read_text(), 'push --timer\n')

    def test_launch_agent_log_wrapper_sets_private_umask_before_rotating(self):
        args = plistlib.loads(self.plist.encode())['ProgramArguments']
        self.assertTrue(args[2].startswith('umask 077;'))
        with tempfile.TemporaryDirectory() as name:
            fake = Path(name) / 'drive-sync'
            fake.write_text('#!/bin/sh\necho ok\n')
            fake.chmod(0o755)
            log = Path(name) / 'push.log'
            subprocess.run(args[:4] + [str(log), str(fake)], check=True, umask=0o022)
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            log.chmod(0o644)
            subprocess.run(args[:4] + [str(log), str(fake)], check=True, umask=0o022)
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_readme_names_the_log_where_the_push_runs(self):
        self.assertIn('every 30 minutes', self.push_readme)
        self.assertIn('drive-sync-push.log', self.push_readme)


class RoleTests(unittest.TestCase):
    """The role in a throwaway home: vault tokens seed; a work machine refuses accounts and loses an earlier setup."""

    def oauth_off_skip_tags(self):
        wrapper = runpy.run_path(str(ROOT / 'scripts/test-keyless.py'))['WrapperTests']()
        wrapper.setUp()
        self.addCleanup(wrapper.doCleanups)
        result = wrapper.run_wrapper(['--tags', 'common,drive_sync'], {
            'profile': 'personal', 'drive_sync_accounts': ['owner'], 'drive_sync_oauth_enabled': False}, fail_helper=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = json.loads(result.stdout)['args']
        skip = args[args.index('--skip-tags') + 1]
        self.assertIn('secret', skip.split(','))
        return skip

    def test_explicit_oauth_off_removes_existing_mac_job_even_without_vault(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            plist = home / '.local/share/laptop-setup/launchd/com.laptop-setup.drive-sync-push.plist'
            plist.parent.mkdir(parents=True)
            plist.touch()
            result = self.run_role(home, nokey=self.oauth_off_skip_tags(), drive_sync_oauth_enabled=False,
                                   is_linux=False, is_macos=True, dotfiles_homebrew_prefix=BREW)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(plist.exists())

    def run_role(self, home, nokey=False, post_tasks=None, **variables):
        import runpy
        fixture = runpy.run_path(str(ROOT / 'scripts/secret-test-fixture.py'))['secret_fixture']
        play = [{'hosts': 'localhost', 'gather_facts': False,
                 'vars': {'ansible_facts': {'user_dir': str(home), 'user_uid': 'none', 'system': 'Linux'},
                          'is_linux': True, 'is_macos': False, 'profile': 'personal',
                          'drive_sync_accounts': ['owner', 'partner'],
                          'drive_sync_host': 'lap1', 'drive_sync_client_id': 'id.apps.googleusercontent.com',
                          'drive_sync_client_secret': 'not-secret', **variables},
                 'roles': [{'role': str(ROOT / 'roles/drive_sync')}], 'post_tasks': post_tasks or []}]
        play[0]['vars'], play[0]['vars_files'] = fixture(home.parent, play[0]['vars'])
        if nokey:
            play[0]['vars_files'] = []
        (home.parent / 'role.yml').write_text(yaml.safe_dump(play))
        command = [str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(home.parent / 'role.yml')]
        env = dict(os.environ, ANSIBLE_NOCOLOR='1',
                   ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'))
        if nokey:
            command += ['--skip-tags', 'secret' if nokey is True else nokey]
            env.pop('ANSIBLE_VAULT_PASSWORD_FILE', None)
        return subprocess.run(command, capture_output=True, text=True, timeout=300, cwd=ROOT, env=env)

    def test_keyless_preserves_existing_rclone_remotes_without_vault_vars(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            config = home / '.config/rclone/drive-sync.conf'
            config.parent.mkdir(parents=True)
            before = '[drive-owner]\nclient_id = existing\nclient_secret = existing\ntoken = existing\n'
            config.write_text(before)
            result = self.run_role(home, nokey=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(config.read_text(), before)

    def test_keyless_turns_pushes_on_only_for_a_remote_set_up_locally_and_never_off(self):
        show = [{'name': 'Show', 'ansible.builtin.debug': {'msg': 'ON={{ _drive_sync_on }} KEYLESS={{ _drive_sync_keyless }}'}}]
        stubs_dir = tempfile.TemporaryDirectory()
        self.addCleanup(stubs_dir.cleanup)
        stubs = Path(stubs_dir.name)
        (stubs / 'rclone').write_text('#!/bin/sh\nexit 0\n')  # rclone present (the role only asks command -v)
        (stubs / 'rclone').chmod(0o755)
        cases = [('client and token', '[drive-owner]\ntype = drive\nclient_id = id.apps.googleusercontent.com\n'
                  'client_secret = s\nscope = drive.file\ntoken = {"refresh_token":"r"}\n', True),
                 ('client, no token', '[drive-owner]\ntype = drive\nclient_id = id.apps.googleusercontent.com\n', False),
                 ('token, empty client', '[drive-owner]\nclient_id =\ntoken = {"refresh_token":"r"}\n', False),
                 ('client, empty token', '[drive-owner]\nclient_id = c\ntoken =\n', False),
                 ('another remote', '[drive-x]\nclient_id = c\ntoken = t\n\n[drive-owner]\ntype = drive\n', False),
                 ('make drive-connect not finished', '[drive-owner]\nclient_id = c\ntoken = t\n', False),
                 ('no config', None, False)]
        for case, text, on in cases:
            with self.subTest(case), tempfile.TemporaryDirectory() as name:
                home = Path(name) / 'home'
                conf = home / '.config/rclone/drive-sync.conf'
                conf.parent.mkdir(parents=True)
                if text is not None:
                    conf.write_text(text)
                if case == 'make drive-connect not finished':
                    conf.with_name(conf.name + '.drive-connect-before-owner').write_text('')
                plist = home / '.local/share/laptop-setup/launchd/com.laptop-setup.drive-sync-push.plist'
                plist.parent.mkdir(parents=True)
                plist.write_text('<plist/>\n')  # from an earlier keyed run: a keyless run never removes it
                with mock.patch.dict(os.environ, {'PATH': f'{stubs}:{os.environ["PATH"]}'}):
                    result = self.run_role(home, nokey=True, post_tasks=show,
                                           **({} if on else {'is_linux': False, 'is_macos': True,
                                                             'dotfiles_homebrew_prefix': str(stubs)}))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f'ON={on} KEYLESS=True', result.stdout)
                self.assertNotIn('"r"', result.stdout)
                if not on:
                    self.assertTrue(plist.exists(), 'a keyless run must not stop the push agent')
                if text is not None:
                    self.assertEqual(conf.read_text(), text)  # only read

    def test_keyed_run_still_decides_from_the_vault(self):
        show = [{'name': 'Show', 'ansible.builtin.debug': {'msg': 'ON={{ _drive_sync_on }} KEYLESS={{ _drive_sync_keyless }}'}}]
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            home.mkdir()
            result = self.run_role(home, post_tasks=show, drive_sync_client_id='', drive_sync_client_secret='')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('ON=False KEYLESS=False', result.stdout)

    def test_push_mode_deploys_the_timer_and_seeds_vault_tokens(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            conf = home / '.config/rclone/drive-sync.conf'
            conf.parent.mkdir(parents=True)
            conf.write_text('[drive-partner]\ntype = drive\ntoken = {"refresh_token":"mine"}\n')
            vault_token = '{"access_token":"a","token_type":"Bearer","refresh_token":"refresh-secret-1","expiry":"2026-12-02T10:00:00Z"}'
            result = self.run_role(home, drive_sync_tokens={'owner': vault_token,
                                                            'partner': '{"refresh_token":"vault"}'})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((home / '.config/systemd/user/drive-sync-push.timer').exists())
            self.assertTrue((home / '.local/bin/drive-sync').exists())
            self.assertNotIn('refresh-secret-1', result.stdout)  # no_log
            text = conf.read_text()
            self.assertIn(f'token = {vault_token}', text)  # seeded where there was none
            self.assertIn('token = {"refresh_token":"mine"}', text)  # never replaces this machine's own
            self.assertNotIn('"vault"', text)
            self.assertEqual(oct(conf.stat().st_mode & 0o777), '0o600')

    def test_work_machine_removes_an_earlier_setup_then_refuses_accounts(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            home.mkdir()
            self.assertEqual(self.run_role(home).returncode, 0)  # an earlier personal-profile run
            self.assertTrue((home / '.config/systemd/user/drive-sync-push.timer').exists())
            (home / 'drive/owner/model.bin').write_text('x')
            conf = home / '.config/rclone/drive-sync.conf'
            conf.write_text(conf.read_text() + 'token = {"refresh_token":"t"}\n')
            # config.yml still lists the accounts: the run fails, but only after the push job and command are gone
            result = self.run_role(home, profile='work')
            self.assertNotEqual(result.returncode, 0)
            out = ' '.join(result.stdout.split())  # Ansible folds long messages, at times inside a sentence checked here
            self.assertIn('personal Drive sync is not allowed on work machines (owner decision 2026-12-02)', out)
            for gone in ('.config/systemd/user/drive-sync-push.timer', '.config/systemd/user/drive-sync-push.service',
                         '.local/bin/drive-sync'):
                self.assertFalse((home / gone).exists(), gone)
            self.assertEqual((home / 'drive/owner/model.bin').read_text(), 'x')  # data is never deleted
            self.assertIn('"refresh_token":"t"', conf.read_text())  # reported, not edited
            self.assertIn('2 drive-* remote(s)', out)
            self.assertIn(f'{home}/drive exists on this work machine', out)
            self.assertNotIn('"t"', result.stdout)
            result = self.run_role(home, profile='work', drive_sync_accounts=[])  # accounts removed: passes
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('still has', result.stdout)

    def test_work_machine_fails_on_a_config_it_cannot_inspect_but_not_on_a_missing_one(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            conf = home / '.config/rclone/drive-sync.conf'
            conf.parent.mkdir(parents=True)
            result = self.run_role(home, profile='work', drive_sync_accounts=[])  # no config at all: nothing to find
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for case, make in (('unreadable', lambda: (conf.write_text('[drive-owner]\ntype = drive\ntoken = t\n'), conf.chmod(0))),
                               ('a link to nowhere', lambda: conf.symlink_to(Path(name) / 'nowhere'))):
                with self.subTest(case):
                    conf.unlink(missing_ok=True)
                    make()
                    try:
                        result = self.run_role(home, profile='work', drive_sync_accounts=[])
                    finally:
                        conf.unlink(missing_ok=True)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn('Look for Drive remotes in the rclone config', result.stdout)

    @unittest.skipUnless(Path(f'/run/user/{os.getuid()}/systemd/private').exists(), 'needs a systemd user manager')
    def test_oauth_off_or_client_removed_stops_the_linux_timer(self):
        for case, variables in (('oauth off', {'drive_sync_oauth_enabled': False, 'nokey': self.oauth_off_skip_tags()}),
                                ('no client', {'drive_sync_client_id': '', 'drive_sync_client_secret': ''})):
            with self.subTest(case), tempfile.TemporaryDirectory() as name:
                home, stubs = Path(name) / 'home', Path(name) / 'stubs'
                log = Path(name) / 'systemctl.log'
                stubs.mkdir()
                # Stub systemctl (never the real user manager) reporting an enabled, running timer; rclone present
                (stubs / 'systemctl').write_text(
                    f'#!/bin/sh\necho "$*" >> {log}\ncase "$*" in *show*) printf "Id=drive-sync-push.timer\\n'
                    'LoadState=loaded\\nActiveState=active\\nSubState=waiting\\nUnitFileState=enabled\\n";; esac\n')
                (stubs / 'rclone').write_text('#!/bin/sh\nexit 0\n')
                for stub in stubs.iterdir():
                    stub.chmod(0o755)
                nowhere = {'PATH': f'{stubs}:{os.environ["PATH"]}', 'XDG_RUNTIME_DIR': str(Path(name) / 'no-runtime'),
                           'DBUS_SESSION_BUS_ADDRESS': 'unix:path=' + str(Path(name) / 'no-bus')}
                facts = {'user_dir': str(home), 'user_uid': str(os.getuid()), 'system': 'Linux'}
                with mock.patch.dict(os.environ, nowhere):
                    result = self.run_role(home, ansible_facts=facts, **variables)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                calls = log.read_text() if log.exists() else ''
                self.assertIn('stop drive-sync-push.timer', calls)
                self.assertIn('disable drive-sync-push.timer', calls)

    @unittest.skipUnless(Path(f'/run/user/{os.getuid()}/systemd/private').exists(), 'needs a systemd user manager')
    def test_work_machine_stops_the_push_units_by_name_without_files_and_fails_unless_both_are_inactive(self):
        # what `systemctl --user is-active` printed: only inactive and failed prove that nothing runs
        for answer, ok in (('inactive', True), ('failed', True), ('active', False), ('activating', False), ('reloading', False),
                           ('deactivating', False), ('', False), ('unknown', False)):
            with self.subTest(answer=answer), tempfile.TemporaryDirectory() as name:
                home, stubs = Path(name) / 'home', Path(name) / 'stubs'
                log = Path(name) / 'systemctl.log'
                stubs.mkdir()
                # a stub that knows nothing about the units (no files, "not loaded") and answers is-active as told
                (stubs / 'systemctl').write_text(
                    f'#!/bin/sh\necho "$*" >> {log}\ncase "$*" in *is-active*) printf "%s" "$ANSWER"; exit 3;; '
                    '*) echo "Unit not loaded." >&2; exit 5;; esac\n')
                (stubs / 'rclone').write_text('#!/bin/sh\nexit 0\n')
                for stub in stubs.iterdir():
                    stub.chmod(0o755)
                nowhere = {'PATH': f'{stubs}:{os.environ["PATH"]}', 'ANSWER': answer}
                facts = {'user_dir': str(home), 'user_uid': str(os.getuid()), 'system': 'Linux'}
                with mock.patch.dict(os.environ, nowhere):
                    result = self.run_role(home, ansible_facts=facts, profile='work', drive_sync_accounts=[],
                                           drive_sync_readonly_accounts=[])
                calls = log.read_text() if log.exists() else ''
                for verb, unit in (('stop', 'drive-sync-push.timer'), ('stop', 'drive-sync-push.service'),
                                   ('disable', 'drive-sync-push.timer'), ('disable', 'drive-sync-push.service')):
                    self.assertIn(f'--user {verb} {unit}', calls)  # with no unit file to be seen
                self.assertIn('--user is-active drive-sync-push.timer', calls)
                if ok:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('still running, or could not be checked', ' '.join(result.stdout.split()))

    def run_macos_off(self, name, print_rc, print_text, profile='work', bootout_rc=3, loaded_prints=0, check=False):
        """macos_off.yml against a stub launchctl; returns (result, the stub's calls)."""
        import runpy
        d = Path(name)
        home, log = d / 'home', d / 'launchctl.log'
        home.mkdir()
        stub = d / 'launchctl'
        # loaded_prints: that many prints still find the job (launchd tearing it down) before the print_rc answer
        stub.write_text(f'#!/bin/sh\necho "$*" >> {log}\n'
                        f'[ "$1" = print ] && [ "$(grep -c ^print {log})" -le {loaded_prints} ] && exit 0\ncase "$1" in\n'
                        f'  bootout) echo "Boot-out failed: 3: No such process" >&2; exit {bootout_rc} ;;\n'
                        f'  print) [ {print_rc} -eq 0 ] && echo "loaded"; [ {print_rc} -eq 0 ] || echo "{print_text}" >&2; exit {print_rc} ;;\n'
                        'esac\nexit 99\n')
        stub.chmod(0o755)
        tasks = yaml.safe_load((ROOT / 'roles/drive_sync/tasks/macos_off.yml').read_text().replace('/bin/launchctl', str(stub)))
        play = [{'hosts': 'localhost', 'gather_facts': False,
                 'vars': {'ansible_facts': {'user_dir': str(home), 'user_uid': '501'}, 'profile': profile,
                          'role_path': str(ROOT / 'roles/drive_sync')}, 'tasks': tasks}]
        (d / 'off.yml').write_text(yaml.safe_dump(play))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(d / 'off.yml'),
                                 *(['--check'] if check else [])], capture_output=True,
                                text=True, timeout=120, cwd=ROOT, env=dict(os.environ, ANSIBLE_NOCOLOR='1'))
        return result, (log.read_text().splitlines() if log.exists() else [])

    def test_work_mac_boots_the_agent_out_of_both_domains_and_needs_a_clear_not_loaded_answer(self):
        label = 'com.laptop-setup.drive-sync-push'
        cases = (('absent domain', 112, 'Could not find domain', True),
                 ('112 with another text is no proof', 112, 'something else', False),
                 ('not loaded in either domain', 113, 'Could not find service', True),
                 ('still loaded', 0, '', False),
                 ('another error is no proof', 5, 'Operation not permitted', False),
                 ('113 with another text is no proof', 113, 'something else', False))
        for case, rc, text, ok in cases:
            with self.subTest(case), tempfile.TemporaryDirectory() as name:
                result, calls = self.run_macos_off(name, rc, text)
                self.assertEqual(calls[:2], [f'bootout gui/501/{label}', f'bootout user/501/{label}'])
                tries = 5 if rc == 0 else 1  # a job still there is looked at again
                self.assertEqual(calls[2:], [f'print gui/501/{label}'] * tries + [f'print user/501/{label}'] * tries)
                if ok:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('no clear', ' '.join(result.stdout.split()))
        with tempfile.TemporaryDirectory() as name:  # launchd still tearing the job down at the first look
            result, calls = self.run_macos_off(name, 113, 'Could not find service', bootout_rc=0, loaded_prints=1)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(calls.count(f'print gui/501/{label}'), 2, calls)
        with tempfile.TemporaryDirectory() as name:  # a dry run with the job loaded: nothing booted out, no failure
            result, calls = self.run_macos_off(name, 0, '', check=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(calls, [f'print gui/501/{label}', f'print user/501/{label}'])
            self.assertIn('would be booted out', result.stdout)
        with tempfile.TemporaryDirectory() as name:  # check mode still stops on an answer that proves nothing
            result, _ = self.run_macos_off(name, 5, 'Operation not permitted', check=True)
            self.assertNotEqual(result.returncode, 0, result.stdout)
        with tempfile.TemporaryDirectory() as name:  # a personal machine boots it out and asks nothing more
            result, calls = self.run_macos_off(name, 5, 'Operation not permitted', profile='personal')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(calls, [f'bootout gui/501/{label}', f'bootout user/501/{label}'])

    def test_work_mac_removes_the_launch_agent_then_stops_without_a_clear_not_loaded_answer(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            plist = home / '.local/share/laptop-setup/launchd/com.laptop-setup.drive-sync-push.plist'
            plist.parent.mkdir(parents=True)
            plist.write_text('<plist/>\n')  # from an earlier personal run
            (home / '.local/bin').mkdir(parents=True)
            (home / '.local/bin/drive-sync').write_text('#!/bin/sh\n')
            # this host has no /bin/launchctl, so launchctl print fails with rc 2, which proves nothing: the run stops there
            # (the stub test below covers the 113 answer; the account refusal is covered on the Linux work machine)
            result = self.run_role(home, profile='work', is_linux=False, is_macos=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue('no clear' in result.stdout or 'not allowed on work machines' in result.stdout)  # a real Mac: 113
            self.assertFalse(plist.exists())

    def test_work_mac_boots_the_agent_out_and_checks_launchd_even_with_no_plist(self):
        source = (ROOT / 'roles/drive_sync/tasks/macos_off.yml').read_text()
        # the bootout does not depend on the plist (a loaded job outlives its file) and a work machine verifies with launchctl print
        bootout = source[source.index('Unload the push agent'):source.index('Look for the push agent in launchd')]
        self.assertNotIn('\n  when:', bootout)  # failed_when: is fine
        self.assertIn('launchctl, print', source)
        self.assertIn("profile == 'work'", source)


class ReadOnlyRoleTests(unittest.TestCase):
    """drive_sync_readonly_accounts: a drive.readonly remote and the drive-pull command on any profile, a work machine
    included, with no push job, no seeded token and nothing the work-machine cleanup removes."""

    run_role = RoleTests.run_role

    def run_ok(self, home, **variables):
        result = self.run_role(home, **{'drive_sync_accounts': [], 'drive_sync_readonly_accounts': ['owner'], **variables})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return ' '.join(result.stdout.split())

    def section(self, conf, name):
        """The key = value lines of one section of an rclone config."""
        found, lines = False, []
        for line in conf.read_text().splitlines():
            if line.startswith('['):
                found = line == f'[{name}]'
            elif found and line.strip():
                lines.append(line)
        return lines

    def test_work_machine_pulls_only_and_never_writes_a_token(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            home.mkdir()
            vault = {'owner': '{"refresh_token":"vault"}'}
            out = self.run_ok(home, profile='work', drive_sync_tokens=vault)
            conf = home / '.config/rclone/drive-sync.conf'
            self.assertEqual(sorted(self.section(conf, 'drive-owner-ro')),
                             sorted(['type = drive', 'client_id = id.apps.googleusercontent.com', 'client_secret = not-secret',
                                     'scope = drive.readonly']))
            self.assertNotIn('vault', conf.read_text())  # no vault token, whatever the vault holds
            self.assertNotIn('not-secret', out)  # no_log
            self.assertEqual(oct(conf.stat().st_mode & 0o777), '0o600')
            pull = home / '.local/bin/drive-pull'
            self.assertEqual(oct(pull.stat().st_mode & 0o777), '0o755')
            self.assertEqual(oct((home / 'drive/owner/.pulled').stat().st_mode & 0o777), '0o700')
            self.assertEqual(oct((home / 'drive/owner').stat().st_mode & 0o777), '0o700')
            # nothing that pushes, and no drive-sync command
            for absent in ('.local/bin/drive-sync', '.config/systemd/user/drive-sync-push.timer',
                           '.config/systemd/user/drive-sync-push.service', '.config/drive-sync'):
                self.assertFalse((home / absent).exists(), absent)
            self.assertIn('ACCOUNTS=(owner)', pull.read_text())
            # a second run keeps everything and warns about nothing: the -ro remote and ~/drive/owner are configured
            out = self.run_ok(home, profile='work', drive_sync_tokens=vault)
            self.assertTrue(pull.exists())
            self.assertNotIn('still has', out)
            self.assertNotIn('exists on this work machine', out)
            self.assertNotIn('besides the read-only', out)

    def test_work_machine_keeps_the_token_rclone_wrote_and_still_removes_pushing(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            home.mkdir()
            self.assertEqual(self.run_role(home).returncode, 0)  # an earlier personal run: push timer and drive-sync
            self.assertTrue((home / '.config/systemd/user/drive-sync-push.timer').exists())
            conf = home / '.config/rclone/drive-sync.conf'
            conf.write_text('[drive-owner]\ntoken = x\n[drive-partner]\ntoken = y\n'
                            '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = {"refresh_token":"mine"}\n')
            for _ in range(2):  # the second run: drive-pull stays through the cleanup
                out = self.run_ok(home, profile='work', drive_sync_readonly_accounts=['owner'])
                self.assertTrue((home / '.local/bin/drive-pull').exists())
                self.assertFalse((home / '.local/bin/drive-sync').exists())
                self.assertFalse((home / '.config/systemd/user/drive-sync-push.timer').exists())
                self.assertFalse((home / '.config/systemd/user/drive-sync-push.service').exists())
                self.assertIn('token = {"refresh_token":"mine"}', self.section(conf, 'drive-owner-ro'))
                self.assertIn('scope = drive.readonly', self.section(conf, 'drive-owner-ro'))
                # the personal run's [drive-owner] and [drive-partner] write remotes are still reported
                self.assertIn('2 drive-* remote(s) besides the read-only ones', out)
                self.assertNotIn('"mine"', out)
                (home / 'drive/stray').mkdir(exist_ok=True)
                out = self.run_ok(home, profile='work', drive_sync_readonly_accounts=['owner'])
                self.assertRegex(out, r'holds [^"]*stray[^"]* besides the read-only account folders \(owner\)')

    def test_work_machine_still_warns_about_a_write_remote_and_an_unconfigured_read_only_one(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            conf = home / '.config/rclone/drive-sync.conf'
            conf.parent.mkdir(parents=True)
            ro = '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\n'
            for text, count in (('[drive-owner]\ntoken = t\n', '1 drive-* remote(s)'),
                                ('[drive-other-ro]\ntoken = t\n', '1 drive-* remote(s)'),
                                (ro, None),
                                (ro + '[drive-owner]\ntoken = t\n[drive-x-ro]\n', '2 drive-* remote(s)'),
                                ('  [ drive-owner ]  \ntoken = t\n' + ro, '1 drive-* remote(s)')):
                with self.subTest(text=text):
                    conf.write_text(text)
                    out = self.run_ok(home, profile='work')
                    if count:
                        self.assertIn(count, out)
                    else:
                        self.assertNotIn('still has', out)

    def test_a_token_that_is_not_known_to_be_read_only_fails_the_run_and_nothing_is_written(self):
        cases = (('write scope', '[drive-owner-ro]\ntype = drive\nscope = drive\ntoken = t\n'),
                 ('file scope', '[drive-owner-ro]\nscope = drive.file\ntoken = t\n'),
                 ('no scope line', '[drive-owner-ro]\ntoken = t\n'),
                 ('no type line', '[drive-owner-ro]\nscope = drive.readonly\ntoken = t\n'),
                 ('another type', '[drive-owner-ro]\ntype = crypt\nscope = drive.readonly\ntoken = t\n'),
                 ('colon scope after the read-only one',
                  '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\nscope: drive\ntoken = t\n'),
                 ('colon scope before it', '[drive-owner-ro]\ntype = drive\nscope: drive\nscope = drive.readonly\ntoken = t\n'),
                 ('colon token and write scope', '[drive-owner-ro]\ntype = drive\nscope: drive\ntoken: t\n'),
                 ('repeated read-only scope', '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\nscope: drive.readonly\ntoken = t\n'),
                 ('two tokens', '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\ntoken: u\n'),
                 ('one scope line wrong', '[drive-owner-ro]\nscope = drive.readonly\nscope = drive\ntoken = t\n'),
                 ('indented', '  [drive-owner-ro]\n  scope = drive\n  token = t\n'),
                 ('twice', '[drive-owner-ro]\nscope = drive.readonly\n[drive-owner-ro]\nscope = drive.readonly\n'),
                 ('env_auth beside the token', '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\nenv_auth = true\n'),
                 ('service account file', '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\nservice_account_file = /k.json\n'),
                 ('service account credentials',
                  '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\nService_Account_Credentials: {}\n'),
                 ('token_url', '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\ntoken_url = https://x.example/t\n'),
                 ('auth_url', '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\nauth_url: https://x.example/a\n'))
        # one account per case in one config, and one read-only account that must not be reported: the role checks each
        accounts = [f'c{number}' for number in range(len(cases))]
        text = '[drive-fine-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\n' + ''.join(
            body.replace('drive-owner-ro', f'drive-{account}-ro') for account, (_, body) in zip(accounts, cases))
        for profile in ('work', 'personal'):
            with tempfile.TemporaryDirectory() as name:
                home = Path(name) / 'home'
                conf = home / '.config/rclone/drive-sync.conf'
                conf.parent.mkdir(parents=True)
                conf.write_text(text)
                result = self.run_role(home, profile=profile, drive_sync_accounts=[],
                                       drive_sync_readonly_accounts=[*accounts, 'fine'])
                self.assertNotEqual(result.returncode, 0, result.stdout)
                refused = dict(re.findall(r'(?ms)^failed: \[localhost\] \(item=drive-(\w+)-ro\)(.*?)(?=^\S)', result.stdout))
                for account, (case, _) in zip(accounts, cases):
                    with self.subTest(case, profile=profile):
                        out = refused.get(account, '')
                        self.assertRegex(out, r'present more than once|holding a token while it is not exactly one type = '
                                              r'drive and one scope = drive.readonly')
                        self.assertIn('Third-party access', out)
                        self.assertIn(f'drive-pull auth {account}', out)
                self.assertNotIn('fine', refused)
                self.assertEqual(conf.read_text(), text)  # not edited
                self.assertNotIn('"t"', result.stdout)

    def test_a_scope_without_a_token_is_simply_repaired_and_a_token_nobody_enrolled_warns_until_it_is_enrolled(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            conf = home / '.config/rclone/drive-sync.conf'
            conf.parent.mkdir(parents=True)
            conf.write_text('[drive-owner-ro]\nscope = drive\n')  # no token: nothing was granted
            self.run_ok(home)
            self.assertIn('scope = drive.readonly', self.section(conf, 'drive-owner-ro'))
            self.assertNotIn('scope = drive', self.section(conf, 'drive-owner-ro'))
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            conf = home / '.config/rclone/drive-sync.conf'
            conf.parent.mkdir(parents=True)
            conf.write_text('[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\n')  # from before this role
            marker = home / '.local/state/drive-pull/owner.enrolled'
            for _ in range(2):  # a visible read-only scope next to the token, even the vault's client id, changes nothing
                out = self.run_ok(home)
                self.assertIn('holds a token that drive-pull auth did not enrol', out)
                self.assertIn('token = t', self.section(conf, 'drive-owner-ro'))
                self.assertNotIn('token = t', out)
            marker.parent.mkdir(parents=True)
            marker.write_text('enrolled\n')
            self.assertNotIn('did not enrol', self.run_ok(home))

    def test_a_setting_outside_the_allowlist_fails_the_run_with_or_without_a_token(self):
        # env_auth, service_account_* take precedence over the token and token_url/auth_url redirect it: nothing but type,
        # client_id, client_secret, scope, token and team_drive may be in a read-only section
        for text in ('[drive-owner-ro]\nenv_auth = true\n', '[drive-owner-ro]\ntype = drive\nservice_account_file: /k.json\n',
                     '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\nroot_folder_id = abc\n'):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as name:
                home = Path(name) / 'home'
                conf = home / '.config/rclone/drive-sync.conf'
                conf.parent.mkdir(parents=True)
                conf.write_text(text)
                result = self.run_role(home, drive_sync_accounts=[], drive_sync_readonly_accounts=['owner'])
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn('is not exactly one section', ' '.join(result.stdout.split()))
                self.assertFalse((home / '.local/bin/drive-pull').exists())
        with tempfile.TemporaryDirectory() as name:  # what rclone writes itself and the role sets is fine
            home = Path(name) / 'home'
            conf = home / '.config/rclone/drive-sync.conf'
            conf.parent.mkdir(parents=True)
            conf.write_text('[drive-owner-ro]\nteam_drive = \n')
            self.run_ok(home)
            self.assertTrue((home / '.local/bin/drive-pull').exists())

    def test_a_scope_written_with_a_colon_is_never_left_next_to_the_roles_scope(self):
        # ini_file replaces only "scope = ..." lines: a "scope: drive" line would still be read by rclone, so the run fails
        for text in ('[drive-owner-ro]\nscope: drive\n', '[drive-owner-ro]\ntype: drive\nscope : drive.file\n',
                     '[drive-owner-ro]\nscope = drive.readonly\nscope: drive\n', '[drive-owner-ro]\ntype = drive\nTYPE: crypt\n'):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as name:
                home = Path(name) / 'home'
                conf = home / '.config/rclone/drive-sync.conf'
                conf.parent.mkdir(parents=True)
                conf.write_text(text)
                result = self.run_role(home, drive_sync_accounts=[], drive_sync_readonly_accounts=['owner'])
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn('is not exactly one section', ' '.join(result.stdout.split()))
                self.assertFalse((home / '.local/bin/drive-pull').exists())

    def test_malformed_read_only_lists_are_refused_and_never_reach_awk_or_the_remotes(self):
        bad = [['x],[drive-evil'], ['owner\n'], ['owner', {'a': 'b'}], {'owner': 'x'}, [1], [None], ['a b'], ['owner' + '\n[drive-x]']]
        for readonly in bad:
            for profile in ('work', 'personal'):
                with self.subTest(readonly=readonly, profile=profile), tempfile.TemporaryDirectory() as name:
                    home = Path(name) / 'home'
                    conf = home / '.config/rclone/drive-sync.conf'
                    conf.parent.mkdir(parents=True)
                    conf.write_text('[drive-owner-ro]\nscope = drive.readonly\n')
                    result = self.run_role(home, profile=profile, drive_sync_accounts=[], drive_sync_readonly_accounts=readonly)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn('drive_sync_readonly_accounts must be', ' '.join(result.stdout.split()))
                    self.assertFalse((home / '.local/bin/drive-pull').exists())
                    self.assertEqual(conf.read_text(), '[drive-owner-ro]\nscope = drive.readonly\n')

    def test_work_machine_refuses_write_accounts_and_points_at_the_read_only_variable(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            home.mkdir()
            result = self.run_role(home, profile='work', drive_sync_accounts=['owner'], drive_sync_readonly_accounts=['kid'])
            self.assertNotEqual(result.returncode, 0)
            out = ' '.join(result.stdout.split())
            self.assertIn('personal Drive sync is not allowed on work machines (owner decision 2026-12-02)', out)
            self.assertIn('drive_sync_readonly_accounts', out)
            self.assertFalse((home / '.config/systemd/user/drive-sync-push.timer').exists())
            self.assertFalse((home / '.local/bin/drive-sync').exists())

    def test_empty_list_removes_drive_pull_and_warns_about_what_stays(self):
        for profile in ('personal', 'work'):
            with self.subTest(profile), tempfile.TemporaryDirectory() as name:
                home = Path(name) / 'home'
                home.mkdir()
                self.run_ok(home, profile=profile)
                self.assertTrue((home / '.local/bin/drive-pull').exists())
                conf = home / '.config/rclone/drive-sync.conf'
                conf.write_text(conf.read_text() + 'token = {"refresh_token":"t"}\n')
                out = self.run_ok(home, profile=profile, drive_sync_readonly_accounts=[])
                self.assertFalse((home / '.local/bin/drive-pull').exists())
                self.assertIn('"refresh_token":"t"', conf.read_text())  # left alone
                self.assertIn('[drive-owner-ro]', conf.read_text())
                self.assertIn('1 drive-', out)
                self.assertIn('Third-party access', out)
                self.assertNotIn('"t"', out)
                self.assertTrue((home / 'drive/owner/.pulled').is_dir())  # data stays

    def test_keyless_run_deploys_the_command_and_leaves_the_config_alone(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            conf = home / '.config/rclone/drive-sync.conf'
            conf.parent.mkdir(parents=True)
            before = '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = existing\n'
            conf.write_text(before)
            result = self.run_role(home, nokey=True, profile='work', drive_sync_accounts=[],
                                   drive_sync_readonly_accounts=['owner'])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(conf.read_text(), before)
            self.assertTrue((home / '.local/bin/drive-pull').exists())

    def test_no_client_in_the_vault_warns_and_writes_no_remote(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / 'home'
            home.mkdir()
            out = self.run_ok(home, drive_sync_client_id='', drive_sync_client_secret='')
            self.assertIn('no read-only Drive remote was configured', out)
            self.assertFalse((home / '.config/rclone/drive-sync.conf').exists())
            self.assertTrue((home / '.local/bin/drive-pull').exists())

    def test_names_are_validated_distinct_and_unique(self):
        bad = [('a bad name', ['Owner'], []), ('underscore', ['a_b'], []), ('too long', ['a' * 17], []),
               ('a string', 'owner', []), ('duplicate', ['kid', 'kid'], []),
               ('also a write account', ['owner'], ['owner']),
               ('its -ro name is a write account', ['kid'], ['kid-ro'])]
        for case, readonly, write in bad:
            with self.subTest(case), tempfile.TemporaryDirectory() as name:
                home = Path(name) / 'home'
                home.mkdir()
                result = self.run_role(home, drive_sync_accounts=write, drive_sync_readonly_accounts=readonly)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn('drive_sync_readonly_accounts must be', ' '.join(result.stdout.split()))
                self.assertFalse((home / '.local/bin/drive-pull').exists())
                self.assertFalse((home / '.config/rclone/drive-sync.conf').exists())
        with tempfile.TemporaryDirectory() as name:  # distinct names, on both lists, are fine
            home = Path(name) / 'home'
            home.mkdir()
            self.run_ok(home, drive_sync_accounts=['owner'], drive_sync_readonly_accounts=['kid', 'other-kid'])
            conf = home / '.config/rclone/drive-sync.conf'
            self.assertIn('scope = drive.readonly', self.section(conf, 'drive-kid-ro'))
            self.assertIn('scope = drive.readonly', self.section(conf, 'drive-other-kid-ro'))
            self.assertIn('scope = drive.file', self.section(conf, 'drive-owner'))
            self.assertTrue((home / '.config/systemd/user/drive-sync-push.timer').exists())  # the write account still pushes


class DrivePullTests(unittest.TestCase):
    """drive-pull with a stub rclone that logs every call: read verbs only, the -ro remote only, .pulled only."""

    RCLONE_RO = r'''#!/bin/bash
. "$HOME/stub.vars"  # drive-pull runs rclone under env -i: the stub's settings come through a file, not the environment
echo "$*" >> "$STUB_LOG.raw"
env | grep -E '^(RCLONE_|SECRET_)' >> "$STUB_LOG.env"
env | sed 's/=.*//' | sort >> "$STUB_LOG.names"
while [[ $1 == --config || $1 == --ask-password=false || $1 == --drive-scope || $1 == --drive-env-auth=false ||
         $1 == --drive-service-account-file= || $1 == --drive-service-account-credentials= ]]; do
  [[ $1 == --config ]] && CONF_PATH=$2
  [[ $1 == --config || $1 == --drive-scope ]] && shift; shift
done
echo "$*" >> "$STUB_LOG"
cmd=$1; shift
case $cmd in
  listremotes) [[ -n $STUB_NO_REMOTE ]] || echo "${STUB_REMOTE:-drive-owner-ro:}" ;;
  about) [[ -n $STUB_NO_TOKEN ]] && exit 1; echo "Free: 1 GiB" ;;
  lsjson) [[ -n $STUB_SRC_MISSING ]] && exit 3; [[ " $* " == *.bin* ]] && echo '{"IsDir": false}' || echo '{"IsDir": true}' ;;
  copy) mkdir -p "$2"; echo "${STUB_PAYLOAD:-data}" > "$2/${STUB_NAME:-got.txt}" ;;
  copyto) mkdir -p "$(dirname "$2")"; echo data > "$2" ;;
  config) if [[ -z $STUB_TOKEN_KEEP ]]; then  # a consent: rclone writes a new token into the section (STUB_TOKEN_KEEP: n to "replace it?")
            { grep -v '^token' "$CONF_PATH"; echo "token = {\"refresh_token\":\"new$RANDOM$RANDOM\"}"; } > "$CONF_PATH.new" && mv "$CONF_PATH.new" "$CONF_PATH"
          fi ;;
  *) echo "$cmd" >> "$STUB_LOG.refused"; exit 9 ;;
esac
'''
    READONLY_CONF = '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = {"refresh_token":"r"}\n'

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.template = render('drive-pull.sh.j2', cls.dir / 'drive-pull', {
            'drive_sync_accounts': [], 'drive_sync_readonly_accounts': ['owner'], 'profile': 'work',
            'is_macos': MACOS, 'dotfiles_homebrew_prefix': BREW})

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.case = tempfile.TemporaryDirectory()
        self.base = Path(self.case.name).resolve()  # drive-pull uses pwd -P: /private/var on macOS, where /var is a link
        self.root = self.base / 'drive'
        (self.root / 'owner/.pulled').mkdir(parents=True)
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        (self.bin / 'rclone').write_text(self.RCLONE_RO)
        (self.bin / 'rclone').chmod(0o755)
        self.conf = self.base / 'drive-sync.conf'
        self.conf.write_text(self.READONLY_CONF)
        self.enrol('owner')
        self.script = self.base / 'drive-pull'
        self.script.write_text(self.template.replace("'@ROOT@'", str(self.root)).replace('@ROOT@', str(self.root))
                               .replace('CONF=/tmp/conf', f'CONF={self.conf}'))
        self.script.chmod(0o755)
        self.log = self.base / 'rclone.log'
        path = f'{self.bin}:{BREW}/bin:/usr/bin:/bin:/usr/sbin' if MACOS else f'{self.bin}:/usr/bin:/bin'
        self.env = dict(os.environ, PATH=path, HOME=str(self.base), XDG_RUNTIME_DIR=str(self.base), STUB_LOG=str(self.log))

    def tearDown(self):
        self.case.cleanup()

    def token_hash(self):
        """What drive-pull hashes: the refresh_token field of the token line (the whole value without one), with a newline."""
        value = re.search(r'^\s*token\s*[=:]\s*(.*?)\s*$', self.conf.read_text(), re.M).group(1)
        field = re.search(r'"refresh_token"\s*:\s*"[^"]*"', value)
        if value.count('"refresh_token"') > 1 or (field and '\\' in field.group(0)):
            raise ValueError('drive-pull gives no hash for this token line')
        return hashlib.sha256(((re.sub(r'\s+', '', field.group(0)) if field else value) + '\n').encode()).hexdigest()

    def enrol(self, account, present=True, digest=None):
        """The marker drive-pull auth writes after a consent that ran here: the hash of the token that came out of it."""
        marker = self.base / f'.local/state/drive-pull/{account}.enrolled'
        marker.parent.mkdir(parents=True, exist_ok=True)
        if present:
            marker.write_text(f'token-sha256 {digest or self.token_hash()} 2026-12-17T00:00:00Z\n')
        else:
            marker.unlink(missing_ok=True)

    def run_pull(self, *args, **stub):
        settings = {'STUB_LOG': str(self.log), **{f'STUB_{k.upper()}': str(v) for k, v in stub.items()}}
        (self.base / 'stub.vars').write_text(''.join(f'{k}={shlex.quote(v)}\n' for k, v in settings.items()))
        return subprocess.run([str(self.script), *args], capture_output=True, text=True, env=self.env, timeout=60)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def files(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob('*') if p.is_file() or p.is_symlink())

    def assert_read_only_calls(self):
        """Every rclone call was a read or local verb on the -ro remote, and nothing the stub refused was asked for."""
        self.assertFalse(Path(f'{self.log}.refused').exists())
        for call in self.calls():
            args = call.split()
            self.assertIn(args[0], {'lsjson', 'copy', 'copyto', 'about', 'listremotes', 'config'}, call)
            for arg in args[1:]:
                if re.match(r'^[A-Za-z0-9._-]+:', arg):
                    self.assertTrue(arg.startswith('drive-owner-ro:'), call)

    def test_rendered_script_has_no_way_to_write_to_drive(self):
        text = self.template
        self.assertNotIn('{{', text)
        # every rclone verb the script can run, and the one place it runs rclone
        self.assertEqual(set(re.findall(r'\brc (\w+)', text)) - {'lsjson', 'copy', 'copyto', 'about', 'listremotes', 'config'},
                         set())
        # rclone runs only here, under env -i with a short list of variables, and is never the start of another command
        self.assertEqual(re.findall(r'^\s*rclone .*$', text, re.M), [])
        self.assertEqual(re.findall(r'^\s*env .*$', text, re.M),
                         ['  env -i "${pass[@]}" rclone --config "$CONF" --ask-password=false --drive-scope drive.readonly \\'])
        self.assertNotIn('$(rclone', text)  # rclone runs nowhere else
        self.assertEqual(re.findall(r'\|\s*rclone|&&\s*rclone|;\s*rclone', text), [])
        words = ('push', 'sync', 'bisync', 'move', 'moveto', 'delete', 'deletefile', 'purge', 'cleanup', 'rmdir', 'rmdirs',
                 'rcat', 'copyurl', 'mount', 'serve', 'dedupe', 'backend', 'settier', 'setmodtime', 'touch', 'rm', 'mv', 'cp',
                 'dd', 'tee', 'curl', 'wget', 'ln')
        hits = re.findall(r'(?<![\w./-])(' + '|'.join(words) + r')(?![\w./-])', text)
        # the only local deletion and move: the private staging folder, and the move of a checked download into .pulled
        self.assertEqual(hits, ['rm', 'mv'])
        self.assertEqual(re.findall(r'^.*(?<![\w./-])rm .*$', text, re.M),
                         ['drop_stage() { [[ -z $STAGE ]] || rm -rf -- "$STAGE"; }'])
        self.assertEqual(re.findall(r'^.*(?<![\w./-])mv .*$', text, re.M),
                         ['    mv -f -- "$STAGE/item" "$dest"'])
        self.assertEqual(oct(self.script.stat().st_mode & 0o777), '0o755')
        self.assertEqual(subprocess.run(['/bin/bash', '-n', str(self.script)], capture_output=True, text=True).returncode, 0)

    def test_renders_for_two_accounts_and_an_empty_host(self):
        with tempfile.TemporaryDirectory() as name:
            text = render('drive-pull.sh.j2', Path(name) / 'drive-pull',
                          {'drive_sync_accounts': [], 'drive_sync_readonly_accounts': ['owner', 'kid'], 'drive_sync_host': '',
                           'profile': 'work', 'is_macos': False})
        self.assertIn('ACCOUNTS=(owner kid)', text)
        self.assertIn("HOST=''", text)

    def test_pull_of_a_folder_lands_in_pulled_only(self):
        result = self.run_pull('pull', 'owner', 'lap2/proj/run1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.files(), ['owner/.pulled/lap2/proj/run1/got.txt'])
        copies = [c for c in self.calls() if c.startswith('copy ')]
        self.assertEqual(len(copies), 1)
        # downloaded into a staging folder inside .pulled, then moved into place
        self.assertTrue(copies[0].startswith(f'copy drive-owner-ro:laptop-drive/lap2/proj/run1 {self.root}/owner/.pulled/.stage.'))
        self.assertIn('--drive-skip-shortcuts', copies[0])
        self.assert_read_only_calls()

    def test_pull_of_a_file_lands_in_pulled_only(self):
        result = self.run_pull('pull', 'owner', 'lap2/notes/model.bin')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.files(), ['owner/.pulled/lap2/notes/model.bin'])
        self.assertTrue(any(c.startswith(f'copyto drive-owner-ro:laptop-drive/lap2/notes/model.bin {self.root}/owner/.pulled/.stage.')
                            for c in self.calls()))
        self.assert_read_only_calls()

    def test_unsafe_or_restore_style_targets_are_refused_before_any_rclone_call(self):
        for target in ('/etc/passwd', '/lap2/x', 'lap2/../x', 'lap2/a/../b', '../x', '..', 'lap2/..', 'lap2', 'lap2/', '',
                       'lap2//x', 'lap2/./x', './lap2/x', 'LAP2/x', 'lap 2/x', 'lap2/x\\y', 'lap2/a\nb', 'lap2/x/..',
                       'lap1/x', 'lap1/proj'):
            with self.subTest(target=target):
                self.log.unlink(missing_ok=True)
                result = self.run_pull('pull', 'owner', target)  # this machine is lap1
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])
                self.assertEqual(self.files(), [])

    def test_unknown_accounts_and_wrong_usage_are_refused(self):
        for args in (('pull', 'nobody', 'lap2/x'), ('pull', 'owner'), ('pull', 'owner', 'lap2/x', 'more'), ('pull',),
                     ('auth',), ('auth', 'nobody'), ('auth', 'owner', 'more'), ('status', 'owner'), ('status', '--local', 'x'),
                     ()):
            with self.subTest(args=args):
                self.assertNotEqual(self.run_pull(*args).returncode, 0)
                self.assertEqual([c for c in self.calls() if not c.startswith(('listremotes', 'about'))], [])

    def test_there_is_no_push_like_command(self):
        for args in (('push', 'owner'), ('sync', 'owner'), ('adopt', 'owner'), ('delete', 'owner', 'lap2/x'),
                     ('move', 'owner', 'a', 'b'), ('push', 'owner', 'lap2/x'), ('restore', 'owner'), ('-h',), ('copy', 'a', 'b'),
                     ('config', 'delete', 'drive-owner-ro')):
            with self.subTest(args=args):
                result = self.run_pull(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn('drive-pull', result.stdout)  # the usage lines
                self.assertEqual(self.calls(), [])
                self.assertEqual(self.files(), [])

    def test_a_symlink_never_sends_a_pull_out_of_pulled(self):
        outside = self.base / 'outside'
        outside.mkdir()
        pulled = self.root / 'owner/.pulled'
        (pulled / 'lap2').symlink_to(outside)
        result = self.run_pull('pull', 'owner', 'lap2/proj')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual([c for c in self.calls() if c.startswith('copy')], [])
        (pulled / 'lap2').unlink()
        (pulled / 'lap2').mkdir()
        (pulled / 'lap2/proj').symlink_to(outside)  # the last part
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj/deeper').returncode, 0)
        (pulled / 'lap2/proj').unlink()
        (pulled / 'lap2/x.bin').symlink_to(outside / 'target')  # a file pull over a link
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/x.bin').returncode, 0)
        self.assertEqual(list(outside.iterdir()), [])
        (pulled / 'lap2/x.bin').unlink()
        (pulled / 'lap2/proj').mkdir()  # a link inside the folder being pulled into
        (pulled / 'lap2/proj/inner').symlink_to(outside)
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        self.assertEqual([c for c in self.calls() if c.startswith('copy')], [])
        self.assertEqual(list(outside.iterdir()), [])

    def test_pulled_itself_must_be_a_real_directory(self):
        outside = self.base / 'outside'
        outside.mkdir()
        shutil.rmtree(self.root / 'owner/.pulled')
        (self.root / 'owner/.pulled').symlink_to(outside)
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        (self.root / 'owner/.pulled').unlink()
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)  # missing
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual([c for c in self.calls() if c.startswith('copy')], [])

    def test_a_remote_that_is_not_read_only_is_never_used(self):
        for text in ('[drive-owner-ro]\ntype = drive\nscope = drive.file\ntoken = t\n',
                     '[drive-owner-ro]\ntype = drive\nscope = drive\ntoken = t\n',
                     '[drive-owner-ro]\ntype = drive\ntoken = t\n',
                     '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\nscope = drive\ntoken = t\n'):
            with self.subTest(text=text):
                self.conf.write_text(text)
                result = self.run_pull('pull', 'owner', 'lap2/proj')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('drive.readonly', result.stderr)
                self.assertEqual([c for c in self.calls() if c.startswith(('copy', 'lsjson', 'about'))], [])
        self.assertIn('not exactly one drive.readonly section', self.run_pull('status').stdout)

    def test_only_a_ro_remote_counts_never_the_write_remote(self):
        self.conf.write_text('[drive-owner]\ntype = drive\nscope = drive.file\ntoken = t\n')
        result = self.run_pull('pull', 'owner', 'lap2/proj', remote='drive-owner:')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([c for c in self.calls() if c.startswith(('copy', 'lsjson', 'about'))], [])
        status = self.run_pull('status', remote='drive-owner:').stdout
        self.assertIn('not set up', status)

    def test_no_token_or_a_refused_token_stops_before_any_download(self):
        self.conf.write_text('[drive-owner-ro]\ntype = drive\nscope = drive.readonly\n')
        result = self.run_pull('pull', 'owner', 'lap2/proj')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('drive-pull auth owner', result.stderr)
        self.conf.write_text(self.READONLY_CONF)
        result = self.run_pull('pull', 'owner', 'lap2/proj', no_token=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('drive-pull auth owner', result.stderr)
        self.assertEqual([c for c in self.calls() if c.startswith('copy')], [])
        self.assertEqual(self.files(), [])

    def test_nothing_at_the_source_leaves_nothing_behind(self):
        result = self.run_pull('pull', 'owner', 'lap2/proj', src_missing=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('nothing to pull', result.stderr)
        self.assertEqual(self.files(), [])
        self.assertFalse((self.root / 'owner/.pulled/lap2').exists())

    def test_no_config_yet_is_refused_without_asking_rclone(self):
        self.conf.unlink()
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        self.assertEqual(self.calls(), [])
        self.assertIn('not set up', self.run_pull('status').stdout)

    def test_auth_reconnects_only_the_ro_remote(self):
        result = self.run_pull('auth', 'owner')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ['listremotes', 'config reconnect drive-owner-ro:'])
        self.assertIn('--drive-scope drive.readonly', (Path(f'{self.log}.raw')).read_text())

    def test_auth_refuses_a_remote_that_is_not_exactly_one_read_only_section_without_calling_rclone_to_consent(self):
        for text in ('[drive-owner-ro]\ntype = drive\nscope = drive\n',
                     '[drive-owner-ro]\ntype = drive\n',
                     '[drive-owner-ro]\ntype = drive\nscope = drive.file\ntoken = t\n',
                     '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\n[drive-owner-ro]\ntype = drive\nscope = drive\n',
                     '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\n[ drive-owner-ro ]\nscope = drive\n',
                     '[drive-owner-ro]\ntype = s3\nscope = drive.readonly\n',
                     '[drive-other]\ntype = drive\n'):
            with self.subTest(text=text):
                self.conf.write_text(text)
                self.log.unlink(missing_ok=True)
                result = self.run_pull('auth', 'owner')
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('config', ' '.join(self.calls()))  # no config reconnect, no consent
        self.conf.unlink()
        self.log.unlink(missing_ok=True)
        self.assertNotEqual(self.run_pull('auth', 'owner').returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_a_section_with_indented_lines_and_header_is_read_the_way_rclone_reads_it(self):
        self.conf.write_text('  [drive-owner-ro]  \n  type = drive\n  scope = drive\n  token = t\n')
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        self.assertNotEqual(self.run_pull('auth', 'owner').returncode, 0)
        self.conf.write_text('  [drive-owner-ro]\n  type = drive\n  scope = drive.readonly\n  token = t\n')
        self.enrol('owner')
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)

    # Every variable drive-pull passes on to rclone (KEEP_ENV in the template), with a value of the test's own.
    PASSED_ENV = {'HOME': None, 'PATH': None, 'XDG_RUNTIME_DIR': None, 'TMPDIR': '/var/tmp', 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8',
                  'DISPLAY': ':9', 'WAYLAND_DISPLAY': 'wayland-9', 'XAUTHORITY': '/nonexistent/xauth',
                  'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/bus', 'BROWSER': 'true', 'XDG_SESSION_TYPE': 'wayland',
                  'XDG_CURRENT_DESKTOP': 'test', 'XDG_DATA_DIRS': '/usr/share', 'XDG_CONFIG_HOME': None,
                  'HTTP_PROXY': 'http://proxy.example:3128', 'HTTPS_PROXY': 'http://proxy.example:3128',
                  'NO_PROXY': 'localhost', 'http_proxy': 'http://proxy.example:3128',
                  'https_proxy': 'http://proxy.example:3128', 'no_proxy': 'localhost',
                  'SSL_CERT_FILE': '/nonexistent/ca.pem', 'SSL_CERT_DIR': '/nonexistent/certs'}

    def test_rclone_environment_variables_never_reach_rclone(self):
        # Hermetic: the caller's environment (an exported LC_ALL, a proxy, a stray RCLONE_*) is not the test's input. The script
        # runs with only the stub's own variables, every variable it may pass and the ones it must not.
        keep = {k: self.env[k] for k in ('PATH', 'HOME', 'XDG_RUNTIME_DIR', 'STUB_LOG')}
        passed = {k: (v if v is not None else keep.get(k, str(self.base / '.config') if k == 'XDG_CONFIG_HOME' else ''))
                  for k, v in self.PASSED_ENV.items()}
        env = {'RCLONE_CONFIG_DRIVE_OWNER_RO_SCOPE': 'drive', 'RCLONE_DRIVE_SCOPE': 'drive', 'RCLONE_DUMP': 'auth',
               'RCLONE_CONFIG': '/nonexistent', 'RCLONE_CONFIG_FOO-BAR_TYPE': 'local',  # a dash: bash cannot list it
               'rclone_config_x': 'y', 'SECRET_TOKEN': 'leak', 'LC_CTYPE': 'leak', 'LC_MESSAGES': 'leak'}
        self.env = {**keep, **passed, **env}
        for args in (('pull', 'owner', 'lap2/proj'), ('status',), ('auth', 'owner')):
            with self.subTest(args=args):
                self.assertEqual(self.run_pull(*args).returncode, 0)
        env_log = Path(f'{self.log}.env')
        self.assertFalse(env_log.exists() and env_log.read_text().strip(), env_log.read_text() if env_log.exists() else '')
        # rclone sees exactly the short list: what it needs to run and to reach Drive, nothing else
        names = set(Path(f'{self.log}.names').read_text().split()) - {'_', 'PWD', 'SHLVL', 'OLDPWD'}  # bash adds these
        self.assertEqual(names, set(self.PASSED_ENV), names)
        for call in Path(f'{self.log}.raw').read_text().splitlines():
            self.assertIn(f'--config {self.conf} ', call + ' ')
            self.assertIn('--drive-scope drive.readonly', call)
            # the drive options that would take precedence over the token are switched off on every call
            self.assertIn('--drive-env-auth=false --drive-service-account-file= --drive-service-account-credentials=', call)

    def test_secret_shaped_names_are_refused_for_single_files_and_folders_alike(self):
        for name in ('.env', '.env.local', 'key.pem', 'my.key', 'id_rsa', 'id_rsa.pub', 'id_ed25519', 'id_ecdsa_sk', 'x.tmp',
                     'y.partial', 'z.incomplete', '.~lock.f#', '.DS_Store', '.drive-sync-machine'):
            for target in (f'lap2/proj/{name}', f'lap2/{name}/inner'):
                with self.subTest(target=target):
                    self.log.unlink(missing_ok=True)
                    result = self.run_pull('pull', 'owner', target)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('never fetches', result.stderr)
                    self.assertEqual(self.calls(), [])
        self.assertEqual(self.files(), [])

    def test_every_local_check_comes_before_drive_is_asked(self):
        outside = self.base / 'outside'
        outside.mkdir()
        (self.root / 'owner/.pulled/lap2').symlink_to(outside)
        # a broken remote and a refused token cannot change the order: the symlink refusal comes first, with no rclone call
        self.conf.write_text('[drive-owner-ro]\ntype = drive\nscope = drive\n')
        result = self.run_pull('pull', 'owner', 'lap2/proj')
        self.assertIn('symlink', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_a_link_in_an_ancestor_of_pulled_is_refused(self):
        real = self.base / 'real'
        real.mkdir()
        shutil.move(str(self.root), str(real / 'drive'))
        (self.base / 'drive').symlink_to(real / 'drive')  # ~/drive itself is a link
        result = self.run_pull('pull', 'owner', 'lap2/proj')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)
        self.assertEqual(self.calls(), [])
        (self.base / 'drive').unlink()
        (self.base / 'drive').mkdir()
        (self.base / 'drive/owner').symlink_to(real / 'drive/owner')  # the account folder is a link
        result = self.run_pull('pull', 'owner', 'lap2/proj')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_the_download_goes_through_a_private_staging_folder_that_is_always_removed(self):
        result = self.run_pull('pull', 'owner', 'lap2/proj/run1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([p.name for p in (self.root / 'owner/.pulled').iterdir()], ['lap2'])  # no .stage.* left
        # a failing download leaves nothing either, and a symlink in the download is refused whole
        link_stub = self.RCLONE_RO.replace('copy) mkdir -p "$2"; echo "${STUB_PAYLOAD:-data}" > "$2/${STUB_NAME:-got.txt}" ;;',
                                           'copy) mkdir -p "$2"; echo data > "$2/got.txt"; ln -s /etc "$2/evil" ;;')
        (self.bin / 'rclone').write_text(link_stub)
        shutil.rmtree(self.root / 'owner/.pulled/lap2')
        result = self.run_pull('pull', 'owner', 'lap2/proj/run1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)
        self.assertEqual(list((self.root / 'owner/.pulled').iterdir()), [])
        self.assertEqual(self.files(), [])
        fail_stub = self.RCLONE_RO.replace('copy) mkdir -p "$2"; echo "${STUB_PAYLOAD:-data}" > "$2/${STUB_NAME:-got.txt}" ;;', 'copy) mkdir -p "$2"; exit 5 ;;')
        (self.bin / 'rclone').write_text(fail_stub)
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj/run1').returncode, 0)
        self.assertEqual(list((self.root / 'owner/.pulled').iterdir()), [])

    def test_a_second_pull_of_a_folder_adds_to_it_and_a_file_never_replaces_a_folder(self):
        folder = self.root / 'owner/.pulled/lap2/proj/run1'
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj/run1').returncode, 0)
        self.assertEqual((folder / 'got.txt').read_text(), 'data\n')
        (folder / 'mine.txt').write_text('keep')
        # a later pull brings a file that was not there before and updates one that was; nothing here is removed
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj/run1', name='new.txt', payload='second').returncode, 0)
        self.assertEqual((folder / 'new.txt').read_text(), 'second\n')
        self.assertEqual((folder / 'mine.txt').read_text(), 'keep')
        self.assertEqual((folder / 'got.txt').read_text(), 'data\n')
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj/run1', payload='updated').returncode, 0)
        self.assertEqual((folder / 'got.txt').read_text(), 'updated\n')
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ['got.txt', 'mine.txt', 'new.txt'])
        (self.root / 'owner/.pulled/lap2/dir.bin').mkdir()
        result = self.run_pull('pull', 'owner', 'lap2/dir.bin')  # a file at the source, a folder here
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list((self.root / 'owner/.pulled').glob('.stage.*')), [])

    def test_a_token_that_drive_pull_auth_did_not_enrol_is_never_used(self):
        # the section says drive.readonly and holds a token, but no consent ever ran here: its origin and scope are unknown
        self.enrol('owner', present=False)
        for args in (('pull', 'owner', 'lap2/proj'),):
            result = self.run_pull(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('did not enrol', result.stderr)
            self.assertIn('drive-pull auth owner', result.stderr)
        self.assertEqual([c for c in self.calls() if not c.startswith('listremotes')], [])
        self.assertEqual(self.files(), [])
        self.assertIn('did not enrol here', self.run_pull('status', '--local').stdout)
        self.assertIn('did not enrol here', self.run_pull('status').stdout)
        self.assertEqual([c for c in self.calls() if not c.startswith('listremotes')], [])
        # the consent that ran here enrols it: the marker appears only once rclone came back with a token
        result = self.run_pull('auth', 'owner')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.base / '.local/state/drive-pull/owner.enrolled').is_file())
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        # a consent that fails leaves the machine unenrolled
        self.enrol('owner', present=False)
        (self.bin / 'rclone').write_text(self.RCLONE_RO.replace('  config) if', '  config) exit 4; if'))
        self.assertNotEqual(self.run_pull('auth', 'owner').returncode, 0)
        self.assertFalse((self.base / '.local/state/drive-pull/owner.enrolled').exists())

    def test_auth_enrols_only_a_token_the_consent_changed(self):
        # an old token is in the section; rclone answers "replace it?" with n (or env_auth skips the consent) and exits 0
        self.enrol('owner', present=False)
        before = self.conf.read_text()
        result = self.run_pull('auth', 'owner', token_keep=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('still holds the token it had before', result.stderr)
        self.assertFalse((self.base / '.local/state/drive-pull/owner.enrolled').exists())
        self.assertEqual(self.conf.read_text(), before)
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        # a real consent changes it: the marker names the hash of the new token and never the token
        self.assertEqual(self.run_pull('auth', 'owner').returncode, 0)
        marker = (self.base / '.local/state/drive-pull/owner.enrolled').read_text()
        self.assertTrue(marker.startswith(f'token-sha256 {self.token_hash()} '), marker)
        self.assertNotIn('refresh_token', marker)
        self.assertNotEqual(self.token_hash(), hashlib.sha256(b'{"refresh_token":"r"}\n').hexdigest())
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        # a second consent that changes nothing (n to replacing the enrolled token) does not renew the marker
        self.assertNotEqual(self.run_pull('auth', 'owner', token_keep=1).returncode, 0)

    def test_a_token_that_changed_after_enrolment_is_refused(self):
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)  # enrolled in setUp
        text = self.conf.read_text()
        for swapped in (text.replace('"r"', '"pasted"'), text + 'token: {"refresh_token":"x"}\n',
                        text.replace('token = ', 'token = {"refresh_token":"r2"} ')):
            with self.subTest(swapped=swapped):
                self.conf.write_text(swapped)
                self.log.unlink(missing_ok=True)
                for args in (('pull', 'owner', 'lap2/proj2'),):
                    result = self.run_pull(*args)
                    self.assertNotEqual(result.returncode, 0)
                self.assertEqual([c for c in self.calls() if not c.startswith('listremotes')], [])
        self.conf.write_text(text.replace('"r"', '"pasted"'))
        self.assertIn('did not enrol here', self.run_pull('status', '--local').stdout)
        self.conf.write_text(text)  # the enrolled token back: usable again
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)

    def test_a_token_line_rclone_would_read_differently_is_refused(self):
        # Hand-written fixtures, not derived from the awk: a second "refresh_token" key (Go's JSON reader takes the last) and an
        # escaped quote inside the value. The enrolment is for "r"; each of these keeps that first value and is still refused.
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        for case, token in (('a second key', '{"refresh_token":"r","refresh_token":"other"}'),
                            ('a second key first', '{"refresh_token":"other","access_token":"a","refresh_token":"r"}'),
                            ('an escaped quote', '{"refresh_token":"r\\"x"}'),
                            ('an escaped character', '{"refresh_token":"r\\u0041"}')):
            with self.subTest(case):
                self.conf.write_text(self.READONLY_CONF.replace('{"refresh_token":"r"}', token))
                self.log.unlink(missing_ok=True)
                self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj2').returncode, 0)
                self.assertEqual([c for c in self.calls() if not c.startswith('listremotes')], [])
                self.assertIn('did not enrol here', self.run_pull('status', '--local').stdout)
        # the same token reordered and refreshed (access token, expiry, spaces) is still the enrolled one
        for token in ('{"token_type":"Bearer","expiry":"3","refresh_token":"r","access_token":"a9"}',
                      '{ "access_token" : "a" , "refresh_token" : "r" }'):
            with self.subTest(token):
                self.conf.write_text(self.READONLY_CONF.replace('{"refresh_token":"r"}', token))
                self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)

    def test_rc_allows_only_config_reconnect_of_the_config_verbs(self):
        # config show / dump / file / touch / update ... print tokens or change the config: only the consent is allowed
        text = self.script.read_text()
        function = text[text.index('rc() {'):text.index('\n}\n', text.index('rc() {')) + 3]
        (self.base / 'stub.vars').write_text(f'STUB_LOG={shlex.quote(str(self.log))}\n')
        for verb, expected in (('reconnect drive-owner-ro:', 0), ('show', 1), ('show drive-owner-ro:', 1), ('dump', 1),
                               ('file', 1), ('password drive-owner-ro: x y', 1), ('reconnect', 1), ('reconnect a: b', 1), ('', 1)):
            with self.subTest(verb=verb):
                self.log.unlink(missing_ok=True)
                result = subprocess.run(['bash', '-c', f'die() {{ echo "drive-pull: $*" >&2; exit 1; }}\nCONF={self.conf}\n'
                                         f'KEEP_ENV=(PATH HOME)\n{function}\nrc config {verb}'],
                                        capture_output=True, text=True, env=self.env, cwd=self.base)
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected:
                    self.assertIn('is not allowed here', result.stderr)
                    self.assertEqual(self.calls(), [])
                else:
                    self.assertEqual(self.calls(), ['config reconnect drive-owner-ro:'])

    def test_auth_says_why_when_the_token_line_cannot_be_hashed(self):
        for case, token in (('refresh_token twice', '{"refresh_token":"r","refresh_token":"other"}'),
                            ('an escaped quote', '{"refresh_token":"r\\"x"}')):
            with self.subTest(case):
                self.conf.write_text(self.READONLY_CONF.replace('{"refresh_token":"r"}', token))
                self.log.unlink(missing_ok=True)
                result = self.run_pull('auth', 'owner')
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('has a token line that cannot be checked', result.stderr)
                self.assertIn("take out the 'token =' line", result.stderr)
                self.assertEqual([c for c in self.calls() if c != 'listremotes'], [])  # refused before the consent, not after it

    def test_a_consent_that_gives_back_the_same_refresh_token_says_how_to_start_over(self):
        result = self.run_pull('auth', 'owner', token_keep='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("take out the 'token =' line", result.stderr)
        self.assertIn('drive-pull auth owner', result.stderr)

    def test_rclone_refreshing_the_access_token_keeps_the_enrolment(self):
        # rclone rewrites access_token and expiry in the token line about hourly; the refresh token is what the consent gave
        self.conf.write_text(self.READONLY_CONF.replace('{"refresh_token":"r"}', '{"access_token":"a1","refresh_token":"r","expiry":"1"}'))
        self.enrol('owner')
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        self.conf.write_text(self.READONLY_CONF.replace(
            '{"refresh_token":"r"}', '{"access_token":"a2","token_type":"Bearer","refresh_token": "r" ,"expiry":"2"}'))
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        self.assertIn('token present', self.run_pull('status', '--local').stdout)
        self.conf.write_text(self.READONLY_CONF.replace('{"refresh_token":"r"}', '{"access_token":"a2","refresh_token":"other"}'))
        self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)

    def test_a_marker_without_the_hash_enrols_nothing(self):
        marker = self.base / '.local/state/drive-pull/owner.enrolled'
        for content in ('enrolled\n', '', 'token-sha256\n', 'token-sha256 deadbeef t\n', f'sha256 {self.token_hash()} t\n'):
            with self.subTest(content=content):
                marker.write_text(content)
                self.assertNotEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)

    def test_sections_with_any_key_outside_the_allowlist_are_never_used(self):
        # the drive options that take precedence over the token (env_auth, service accounts) or redirect it (token_url, auth_url)
        base = '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\n'
        for extra in ('env_auth = true\n', 'ENV_AUTH: true\n', 'service_account_file = /x.json\n',
                      'service_account_credentials = {"type":"service_account"}\n', 'token_url = https://evil.example/t\n',
                      'auth_url = https://evil.example/a\n', 'root_folder_id = abc\n', 'impersonate = a@b.c\n', 'acknowledge_abuse = true\n'):
            with self.subTest(extra=extra):
                self.conf.write_text(base + extra)
                self.enrol('owner')
                self.log.unlink(missing_ok=True)
                for args in (('pull', 'owner', 'lap2/proj'), ('auth', 'owner')):
                    result = self.run_pull(*args)
                    self.assertNotEqual(result.returncode, 0, args)
                    self.assertIn('drive.readonly', result.stderr)
                self.assertIn('not exactly one drive.readonly section', self.run_pull('status', '--local').stdout)
                self.assertEqual([c for c in self.calls() if not c.startswith('listremotes')], [])
        # what rclone writes itself and the role sets stays allowed
        self.conf.write_text(base + 'client_id = i\nclient_secret = s\nteam_drive = \n')
        self.enrol('owner')
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)

    def test_the_three_section_readers_are_one_text(self):
        """drive-pull, smoke-test and the role read a section with the same awk: only blanks and the ; of the YAML fold differ."""
        def body(text):
            start = text.index('{ l = $0;')
            end = text.index('oth + 0 }', start) + len('oth + 0 }')
            return re.sub(r'[\s;]+', '', text[start:end])
        pull = body((ROOT / 'roles/drive_sync/templates/drive-pull.sh.j2').read_text())
        smoke = body((ROOT / 'scripts/smoke-test.sh').read_text())
        role = body((ROOT / 'roles/drive_sync/tasks/main.yml').read_text())
        self.assertEqual(pull, smoke)
        self.assertEqual(pull, role)
        self.assertIn('client_id', pull)

        def token_body(path, name):  # the awk of the token hash, up to its END
            text = (ROOT / path).read_text()
            start = text.index('{ l = $0;', text.index(name + '() {'))
            return re.sub(r'[\s;]+', '', text[start:text.index('exit 1 }', start) + len('exit 1 }')])
        pull_hash = token_body('roles/drive_sync/templates/drive-pull.sh.j2', 'token_hash')
        self.assertEqual(pull_hash, token_body('scripts/smoke-test.sh', '_drive_token_hash'))
        self.assertIn('refresh_token', pull_hash)
        self.assertIn('exit1', pull_hash)

    def test_rclone_key_value_lines_with_a_colon_are_read_like_rclone_reads_them(self):
        ok = '[drive-owner-ro]\ntype: drive\nscope : drive.readonly\ntoken:{"refresh_token":"r"}\n'
        self.conf.write_text(ok)
        self.assertEqual(self.run_pull('pull', 'owner', 'lap2/proj').returncode, 0)
        for text in ('[drive-owner-ro]\ntype = drive\nscope = drive.readonly\nscope: drive\ntoken = t\n',  # rclone would use drive
                     '[drive-owner-ro]\ntype = drive\nscope: drive\nscope = drive.readonly\ntoken = t\n',
                     '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\nscope = drive.readonly\ntoken = t\n',  # repeated
                     '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\nSCOPE: drive\ntoken = t\n',
                     '[drive-owner-ro]\nscope = drive.readonly\ntoken = t\n',  # no type
                     '[drive-owner-ro]\ntype = drive\ntype: s3\nscope = drive.readonly\ntoken = t\n',
                     '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = t\ntoken: u\n'):
            with self.subTest(text=text):
                self.conf.write_text(text)
                self.log.unlink(missing_ok=True)
                for args in (('pull', 'owner', 'lap2/proj2'), ('auth', 'owner')):
                    result = self.run_pull(*args)
                    self.assertNotEqual(result.returncode, 0, args)
                    self.assertIn('drive.readonly', result.stderr)
                self.assertEqual([c for c in self.calls() if not c.startswith('listremotes')], [])

    def test_the_folders_are_checked_again_after_the_download(self):
        # a link planted while the download ran (here: by the stub itself) is refused before anything is created
        outside = self.base / 'outside'
        outside.mkdir()
        plant = self.RCLONE_RO.replace('  copy) mkdir -p "$2";', f'  copy) ln -s {outside} "$HOME/drive/owner/.pulled/lap2"; mkdir -p "$2";')
        (self.bin / 'rclone').write_text(plant)
        result = self.run_pull('pull', 'owner', 'lap2/proj/run1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(list((self.root / 'owner/.pulled').glob('.stage.*')), [])

    def test_status_local_never_asks_drive(self):
        result = self.run_pull('status', '--local')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('owner: token present', result.stdout)  # enrolled by drive-pull auth
        self.assertEqual([c for c in self.calls() if c.startswith('about')], [])
        result = self.run_pull('status')
        self.assertIn('Free: 1 GiB', result.stdout)
        self.assert_read_only_calls()


@unittest.skipUnless((ROOT / '.venv/bin/ansible-vault').exists(), 'no dev venv (make bootstrap)')
class VaultDriveTokenTests(unittest.TestCase):
    """scripts/vault-set-drive-token.py (make vault-drive-token): a throwaway vault and a fake vault-pass.sh."""

    VAULT = 'group_vars/all/vault.yml'
    TOKEN = '{"access_token":"ya29.x","token_type":"Bearer","refresh_token":"1//0secret","expiry":"2026-12-02T10:00:00Z"}'

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / 'scripts').mkdir()
        for name in ('vault-set-drive-token.py', 'vault-set-signing-key.py'):
            shutil.copy(ROOT / 'scripts' / name, self.dir / 'scripts' / name)
        (self.dir / 'scripts/vault-pass.sh').write_text('#!/bin/sh\necho test-password\n')
        (self.dir / 'scripts/vault-pass.sh').chmod(0o700)
        self.vault = fixture_vault(self.dir, self.VAULT)
        self.vault.write_text("vault_ssh_auth_key: 'keep-me'\nvault_drive_tokens:\n  partner: '{\"refresh_token\":\"p\"}'\n")
        self.env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(self.dir / 'scripts/vault-pass.sh'))
        subprocess.run([str(ROOT / '.venv/bin/ansible-vault'), 'encrypt', str(self.vault)], env=self.env, check=True,
                       capture_output=True)
        self.conf = self.dir / 'drive-sync.conf'
        self.conf.write_text(f'[drive-owner]\ntype = drive\nclient_id = x\ntoken = {self.TOKEN}\n\n'
                             '[drive-empty]\ntype = drive\n')

    def run_script(self, account='owner', conf=None):
        return subprocess.run([sys.executable, '-I', str(self.dir / 'scripts/vault-set-drive-token.py'), account,
                               str(conf or self.conf), str(self.vault)], cwd=self.dir, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def decrypted(self):
        out = subprocess.run([str(ROOT / '.venv/bin/ansible-vault'), 'view', str(self.vault)], env=self.env,
                             check=True, capture_output=True, text=True)
        return yaml.safe_load(out.stdout)

    def test_copies_the_token_keeping_the_other_accounts_and_never_prints_it(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('secret', result.stdout + result.stderr)
        self.assertEqual(self.decrypted(), {'vault_ssh_auth_key': 'keep-me', 'vault_drive_tokens': {
            'owner': self.TOKEN, 'partner': '{"refresh_token":"p"}'}})
        self.assertEqual(json.loads(self.decrypted()['vault_drive_tokens']['owner'])['refresh_token'], '1//0secret')
        self.assertEqual(self.run_script().returncode, 3)  # already there: nothing changed

    def test_guards_leave_the_vault_untouched(self):
        before = self.vault.read_bytes()
        bad = self.dir / 'bad.conf'
        cases = [('Owner', None, 'not a drive_sync_accounts name'), ('../x', None, 'not a drive_sync_accounts name'),
                 ('empty', None, 'no token for drive-empty'), ('nobody', None, 'no token for drive-nobody'),
                 ('owner', self.dir / 'missing.conf', 'does not exist')]
        for text, message in [('token = {"access_token":"a"}', 'no refresh token'),
                              ('token = {{ lookup("pipe", "id") }}', 'not one line of token JSON'),
                              ('token = not-json', 'no refresh token')]:
            cases.append(('owner', bad, message))
            bad.write_text(f'[drive-owner]\ntype = drive\n{text}\n')
            account, conf, want = cases[-1]
            result = self.run_script(account, conf)
            self.assertEqual(result.returncode, 1, text)
            self.assertIn(want, result.stderr)
        for account, conf, want in cases[:5]:
            result = self.run_script(account, conf)
            self.assertEqual(result.returncode, 1, account)
            self.assertIn(want, result.stderr)
            self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)

    def test_make_target_needs_an_account(self):
        result = subprocess.run(['make', '--no-print-directory', 'vault-drive-token'], cwd=ROOT, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 2)
        self.assertIn('usage: make vault-drive-token ACCOUNT=<account>', result.stderr)
        result = subprocess.run(['make', '--no-print-directory', 'vault-drive-token', 'ACCOUNT='], cwd=ROOT,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 2)
        # make -n is refused in this repository: read the recipe instead
        recipe = re.search(r'(?ms)^vault-drive-token:.*?\n\n', (ROOT / 'Makefile').read_text()).group(0)
        self.assertIn('scripts/vault-set-drive-token.py $$WC "$$ACCOUNT" "$$CONF" "$$vault"', recipe)
        self.assertIn('vault-shared.sh drive-token "$$ACCOUNT" "$$CONF" $$WC', recipe)  # the shared vault: published
        self.assertIn('$(if $(filter 1,$(WITH_CLIENT)),WC=--with-client,WC=)', recipe)
        self.assertIn('[ $$rc -eq 3 ] && rc=0', recipe)  # already in the vault is not an error
        shared = (ROOT / 'scripts/vault-shared.sh').read_text()
        self.assertIn('scripts/vault-set-drive-token.py ${3:+"$3"} "$1" "$2" "$S/vault.yml"', shared)
        self.assertIn('$3 == --with-client', shared)  # nothing else reaches the script as a flag

    CLIENT = 'cid-1.apps.googleusercontent.com'
    SECRET = 'GOCSPX-clientsecretvalue'

    def run_with_client(self, conf_text=None):
        if conf_text is not None:
            self.conf.write_text(conf_text)
        return subprocess.run([sys.executable, '-I', str(self.dir / 'scripts/vault-set-drive-token.py'), '--with-client',
                               'owner', str(self.conf), str(self.vault)], cwd=self.dir, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def test_with_client_saves_client_and_token_in_one_edit(self):
        conf = (f'[drive-owner]\ntype = drive\nclient_id = {self.CLIENT}\nclient_secret = {self.SECRET}\n'
                f'scope = drive.file\ntoken = {self.TOKEN}\n')
        result = self.run_with_client(conf)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(self.SECRET, result.stdout + result.stderr)
        self.assertNotIn('1//0secret', result.stdout + result.stderr)
        self.assertIn('and the OAuth client', result.stderr)
        self.assertEqual(self.decrypted(), {'vault_ssh_auth_key': 'keep-me', 'vault_drive_tokens': {
            'owner': self.TOKEN, 'partner': '{"refresh_token":"p"}'},
            'vault_drive_oauth_client_id': self.CLIENT, 'vault_drive_oauth_client_secret': self.SECRET})
        self.assertEqual(self.run_with_client().returncode, 3)  # all there already: nothing changed

    def test_with_client_refuses_a_different_client_or_a_bad_one(self):
        good = f'[drive-owner]\nclient_id = {self.CLIENT}\nclient_secret = {self.SECRET}\ntoken = {self.TOKEN}\n'
        self.assertEqual(self.run_with_client(good).returncode, 0)
        before = self.vault.read_bytes()
        for text, want in [(good.replace('cid-1', 'cid-2'), 'holds a different Drive OAuth client'),
                           (good.replace(self.SECRET, "bad'quote"), 'no valid client_secret'),
                           (good.replace(self.CLIENT, '{{ lookup("pipe","id") }}'), 'no valid client_id'),
                           (f'[drive-owner]\ntoken = {self.TOKEN}\n', 'no valid client_id')]:
            result = self.run_with_client(text)
            self.assertEqual(result.returncode, 1, text)
            self.assertIn(want, result.stderr)
            self.assertNotIn(self.SECRET, result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)


class DriveConnectTests(unittest.TestCase):
    """scripts/drive-connect.py (make drive-connect) with stub make and drive-sync commands in a throwaway home."""

    CLIENT = 'cid-1.apps.googleusercontent.com'
    SECRET = 'GOCSPX-clientsecretvalue'

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.home = self.dir / 'home'
        (self.home / 'Downloads').mkdir(parents=True)
        self.conf = self.home / '.config/rclone/drive-sync.conf'
        self.config = self.dir / 'config.yml'
        self.config.write_text('profile: personal\ndrive_sync_accounts: [owner]\ndrive_sync_host: mini\n')
        self.log = self.dir / 'calls.log'
        self.make = self.dir / 'make'
        self.make.write_text(f'#!/bin/sh\necho "make $*" >> {self.log}\n')
        self.drive_sync = self.dir / 'drive-sync'
        # auth: what rclone does, a token line in the remote's section (the last one in these tests)
        self.drive_sync.write_text(f'#!/bin/sh\necho "drive-sync $*" >> {self.log}\n'
                                   f'[ "$1" = auth ] && echo \'token = {{"refresh_token":"r"}}\' >> {self.conf}\nexit 0\n')
        for stub in (self.make, self.drive_sync):
            stub.chmod(0o755)

    def client_json(self, name='client_secret_123-abc.apps.googleusercontent.com.json', kind='installed', **fields):
        path = self.home / 'Downloads' / name
        path.write_text(json.dumps({kind: dict({'client_id': self.CLIENT, 'client_secret': self.SECRET,
                                                'redirect_uris': ['http://localhost']}, **fields)}))
        return path

    def run_connect(self, *extra):
        return subprocess.run([str(ROOT / '.venv/bin/python3'), '-I', str(ROOT / 'scripts/drive-connect.py'),
                               '--config', str(self.config), '--make', str(self.make),
                               '--drive-sync', str(self.drive_sync), *extra],
                              env=dict(os.environ, HOME=str(self.home)), capture_output=True, text=True, timeout=60)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_disabled_oauth(self):
        self.config.write_text(self.config.read_text() + 'drive_sync_oauth_enabled: false\n')
        self.client_json()
        self.assertEqual(self.run_connect().returncode, 1)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.conf.exists())

    def test_replaced_download_survives_save(self):
        path = self.client_json()
        self.make.write_text(self.make.read_text() + f'if [ "$2" = vault-drive-token ]; then echo replacement > "{path}"; fi\n')
        self.assertEqual(self.run_connect().returncode, 0)
        self.assertEqual(path.read_text().strip(), 'replacement')

    def test_new_download_of_same_contents_survives_save(self):
        path = self.client_json()
        other = self.home / 'new.json'
        other.write_bytes(path.read_bytes())
        self.make.write_text(self.make.read_text() + f'if [ "$2" = vault-drive-token ]; then mv "{other}" "{path}"; fi\n')
        self.assertEqual(self.run_connect().returncode, 0)
        self.assertTrue(path.exists())

    def test_rotated_secret_rolls_back(self):
        self.conf.parent.mkdir(parents=True)
        old = f'[drive-owner]\ntype = drive\nclient_id = {self.CLIENT}\nclient_secret = old-secret\ntoken = token\n'
        self.conf.write_text(old)
        self.make.write_text(self.make.read_text() + 'if [ "$2" = vault-drive-token ]; then exit 2; fi\n')
        self.assertEqual(self.run_connect('--client-json', str(self.client_json())).returncode, 2)
        self.assertEqual(self.conf.read_text(), old)

    def test_whole_flow_from_the_downloaded_client(self):
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text('[other]\ntype = local\n')
        downloaded = self.client_json()
        result = self.run_connect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(self.SECRET, result.stdout + result.stderr)
        self.assertEqual(self.calls(), [
            'drive-sync auth owner',
            f'make --no-print-directory vault-drive-token ACCOUNT=owner WITH_CLIENT=1 CONF={self.conf}',
            'make --no-print-directory apply CHUNK=drive_sync NOKEY=1 NOSUDO=1',
            'drive-sync push owner', 'drive-sync status'])
        text = self.conf.read_text()
        self.assertTrue(text.startswith('[other]\ntype = local\n'))
        self.assertIn(f'[drive-owner]\ntype = drive\nclient_id = {self.CLIENT}\nclient_secret = {self.SECRET}\n'
                      'scope = drive.file\n', text)
        self.assertEqual(oct(self.conf.stat().st_mode & 0o777), '0o600')
        self.assertFalse(downloaded.exists())  # the vault and the rclone config hold it now
        self.log.unlink()
        result = self.run_connect()  # again: no consent, the client stays
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('drive-sync auth owner', self.calls())
        self.assertEqual(self.conf.read_text(), text)

    def test_new_client_removes_colon_token_before_consent(self):
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text('[drive-owner]\ntype: drive\nToken: old\n')
        self.client_json()
        result = self.run_connect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('drive-sync auth owner', self.calls())
        self.assertNotIn('old', self.conf.read_text())

    def test_a_new_client_drops_an_old_token_and_a_rerun_still_removes_the_download(self):
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text('[drive-owner]\ntype = drive\ntoken = {"refresh_token":"old"}\n')
        downloaded = self.client_json()
        (self.dir / 'make').write_text('#!/bin/sh\nexit 7\n')  # the vault save fails (no touch, say)
        before = self.conf.read_text()
        result = self.run_connect()
        self.assertEqual(result.returncode, 7)
        self.assertEqual(self.calls(), ['drive-sync auth owner'])  # the old token was dropped, so the consent ran
        # the vault did not take the client (refused or no touch): the remote is back as it was, so no keyless apply
        # pushes with a client the vault does not hold
        self.assertEqual(self.conf.read_text(), before)
        self.assertTrue(downloaded.exists())
        (self.dir / 'make').write_text(f'#!/bin/sh\necho "make $*" >> {self.log}\n')
        result = self.run_connect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('"old"', self.conf.read_text())  # issued to another client: dropped
        self.assertEqual(self.calls().count('drive-sync auth owner'), 2)
        self.assertFalse(downloaded.exists())

    def test_a_failed_sign_in_then_a_refused_save_is_undone(self):
        self.conf.parent.mkdir(parents=True)
        original = '[other]\ntype = local\n'
        self.conf.write_text(original)
        self.client_json()
        good = self.drive_sync.read_text()
        self.drive_sync.write_text('#!/bin/sh\nexit 1\n')  # the sign-in fails
        self.assertEqual(self.run_connect().returncode, 1)
        self.drive_sync.write_text(good)
        (self.dir / 'make').write_text('#!/bin/sh\nexit 2\n')  # the next run signs in, the vault refuses
        self.assertEqual(self.run_connect().returncode, 2)
        self.assertEqual(self.conf.read_text(), original)

    def test_an_interrupted_save_is_undone_by_the_next_run(self):
        self.conf.parent.mkdir(parents=True)
        original = '[other]\ntype = local\n'
        self.conf.write_text(original)
        self.client_json()
        (self.dir / 'make').write_text('#!/bin/sh\nkill -9 $PPID\n')  # the terminal closed at the touch: no cleanup
        self.run_connect()
        self.assertIn('client_id', self.conf.read_text())
        (self.dir / 'make').write_text('#!/bin/sh\nexit 2\n')  # the next run: the vault refuses
        result = self.run_connect()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.conf.read_text(), original)
        self.assertFalse(self.conf.with_name(self.conf.name + '.drive-connect-before-owner').exists())

    def test_a_refused_save_restores_only_its_own_remote(self):
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text('[drive-other]\ntype = drive\ntoken = old\n')
        self.client_json()
        # rclone refreshes another remote's token while this run waits on the vault, which then refuses
        (self.dir / 'make').write_text(f'#!/bin/sh\nperl -pi -e "s/token = old/token = new/" "{self.conf}"\nexit 2\n')
        self.assertEqual(self.run_connect().returncode, 2)
        text = self.conf.read_text()
        self.assertIn('token = new', text)
        self.assertNotIn('[drive-owner]', text)
        self.assertFalse(self.conf.with_name(self.conf.name + '.drive-connect-before-owner').exists())

    def test_a_client_written_since_is_not_undone(self):
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text('[other]\ntype = local\n')
        self.client_json()
        (self.dir / 'make').write_text('#!/bin/sh\nkill -9 $PPID\n')
        self.run_connect()
        # a keyed apply then writes the vault's client; a later run whose save fails must keep it
        self.conf.write_text('[drive-owner]\ntype = drive\nclient_id = 9-vault.apps.googleusercontent.com\n'
                             'client_secret = s\ntoken = {"refresh_token":"r"}\n')
        for f in (self.home / 'Downloads').glob('client_secret_*.json'):
            f.unlink()
        (self.dir / 'make').write_text('#!/bin/sh\nexit 2\n')
        self.assertEqual(self.run_connect().returncode, 2)
        self.assertIn('9-vault', self.conf.read_text())

    def test_a_failed_sign_in_takes_the_client_out_at_once(self):
        self.conf.parent.mkdir(parents=True)
        original = '[other]\ntype = local\n'
        self.conf.write_text(original)
        downloaded = self.client_json()
        self.drive_sync.write_text('#!/bin/sh\nexit 1\n')
        self.assertEqual(self.run_connect().returncode, 1)
        self.assertEqual(self.conf.read_text(), original)
        self.assertTrue(downloaded.exists())

    def test_a_closed_terminal_during_the_sign_in_undoes_at_once(self):
        self.conf.parent.mkdir(parents=True)
        original = '[other]\ntype = local\n'
        self.conf.write_text(original)
        self.client_json()
        for sig in ('HUP', 'TERM'):
            with self.subTest(sig):
                self.drive_sync.write_text(f'#!/bin/sh\nkill -{sig} $PPID\nsleep 5\n')
                self.assertNotEqual(self.run_connect().returncode, 0)
                self.assertEqual(self.conf.read_text(), original)
                self.assertFalse(self.conf.with_name(self.conf.name + '.drive-connect-before-owner').exists())

    def test_an_undo_file_left_for_another_client_is_replaced(self):
        self.conf.parent.mkdir(parents=True)
        original = '[other]\ntype = local\n'
        self.conf.write_text(original)
        self.conf.with_name(self.conf.name + '.drive-connect-before-owner').write_text(
            '{"client_id": "1-old.apps.googleusercontent.com", "section": ""}')
        self.client_json()
        (self.dir / 'make').write_text('#!/bin/sh\nexit 2\n')
        self.assertEqual(self.run_connect().returncode, 2)
        self.assertEqual(self.conf.read_text(), original)

    def test_an_unreadable_config_keeps_the_undo_file(self):
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text('no section header\n[drive-owner]\nclient_id = c\n')
        undo = self.conf.with_name(self.conf.name + '.drive-connect-before-owner')
        undo.write_text('{"client_id": "c", "section": ""}')
        self.assertNotEqual(self.run_connect().returncode, 0)
        self.assertTrue(undo.exists())  # pushes stay off until a run can read the config

    def test_a_rerun_keeps_a_download_with_another_secret(self):
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text(f'[drive-owner]\ntype = drive\nclient_id = {self.CLIENT}\nclient_secret = old-secret\n'
                             'token = {"refresh_token":"r"}\n')
        downloaded = self.client_json()
        self.assertEqual(self.run_connect().returncode, 0)
        self.assertTrue(downloaded.exists())

    def test_a_rerun_after_a_keyed_apply_removes_the_matching_download(self):
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text(f'[drive-owner]\ntype = drive\nclient_id = {self.CLIENT}\nclient_secret = {self.SECRET}\n'
                             'token = {"refresh_token":"r"}\n')
        downloaded = self.client_json()
        result = self.run_connect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('drive-sync auth owner', self.calls())
        self.assertFalse(downloaded.exists())

    def test_deploys_the_command_first_and_keeps_an_explicit_client_file(self):
        self.drive_sync.rename(self.dir / 'later')
        (self.dir / 'make').write_text(f'#!/bin/sh\necho "make $*" >> {self.log}\n'
                                       f'[ "$2" = apply ] && [ ! -e {self.drive_sync} ] && cp {self.dir / "later"} '
                                       f'{self.drive_sync}\nexit 0\n')
        given = self.client_json(name='mine.json')
        result = self.run_connect('--client-json', str(given))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[:2], ['make --no-print-directory apply CHUNK=drive_sync NOKEY=1 NOSUDO=1',
                                            'drive-sync auth owner'])
        self.assertTrue(given.exists())  # only the copy found in ~/Downloads is removed

    def test_refusals_change_nothing(self):
        result = self.run_connect()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Desktop app', result.stderr)
        self.assertIn('In production', result.stderr)
        self.client_json(kind='web')
        result = self.run_connect()
        self.assertIn('not a Desktop app client', result.stderr)
        self.client_json(name='client_secret_2.json')
        self.assertIn('2 client_secret_*.json files', self.run_connect().stderr)
        for path in (self.home / 'Downloads').iterdir():
            path.unlink()
        self.conf.parent.mkdir(parents=True)
        held = '[drive-owner]\ntype = drive\nclient_id = other.apps.googleusercontent.com\nclient_secret = s\n'
        self.conf.write_text(held)
        result = self.run_connect('--client-json', str(self.client_json()))
        self.assertIn('already has a different OAuth client', result.stderr)
        self.assertEqual(self.conf.read_text(), held)
        for config, want in [('profile: work\ndrive_sync_accounts: [owner]\n', 'personal-profile'),
                             ('profile: personal\n', 'needs drive_sync_accounts'),
                             ('profile: personal\ndrive_sync_accounts: [owner]\n', 'needs drive_sync_host'),
                             ('profile: personal\ndrive_sync_accounts: [a, b]\ndrive_sync_host: m\n', 'several accounts')]:
            self.config.write_text(config)
            result = self.run_connect()
            self.assertEqual(result.returncode, 1, config)
            self.assertIn(want, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertNotIn(self.SECRET, self.conf.read_text())

    def test_make_target_passes_only_given_values(self):
        recipe = re.search(r'(?ms)^drive-connect:.*?\n\n', (ROOT / 'Makefile').read_text()).group(0)
        self.assertIn('$(if $(filter command line,$(origin ACCOUNT)),--account "$$ACCOUNT")', recipe)
        self.assertIn('$(if $(filter command line,$(origin CLIENT_JSON)),--client-json "$$CLIENT_JSON")', recipe)


class FedoraDriveTests(unittest.TestCase):
    def test_personal_fixture_is_separate_from_the_work_smoke_test(self):
        fedora = ROOT / 'molecule/fedora'
        post = yaml.safe_load((fedora / 'converge.yml').read_text())[-1]['post_tasks']
        tasks = yaml.safe_load((fedora / 'verify.yml').read_text())[0]['tasks']
        role = next(t for t in post if t.get('ansible.builtin.include_role', {}).get('name') == 'drive_sync')
        verify = next(t for t in tasks if t.get('ansible.builtin.import_tasks') == '../shared/verify-drive-sync.yml')
        home = role['vars']['ansible_facts']['user_dir']
        self.assertIn('molecule', home)
        self.assertEqual(verify['vars']['ansible_facts']['user_dir'], home)
        self.assertFalse(any('drive' in t.get('loop', []) for t in tasks if t.get('ansible.builtin.file', {}).get('state') == 'absent'))


class RealToolTests(unittest.TestCase):
    """The push's rclone filters and its gitleaks rules, with the real tools (optional only outside CI)."""

    def render(self, template, dest, root):
        play = [{'hosts': 'localhost', 'gather_facts': False,
                 'vars': {'drive_sync_config': '/tmp/conf', 'drive_sync_root': str(root), 'drive_sync_host': 'lap1',
                          'drive_sync_accounts': ['owner'], 'ansible_managed': 'test',
                          'drive_sync_readonly_accounts': ['owner'], 'profile': 'work', 'is_macos': MACOS,
                          'dotfiles_homebrew_prefix': BREW},
                 'tasks': [{'name': 'Render', 'ansible.builtin.template': {
                     'src': str(ROOT / 'roles/drive_sync/templates' / template), 'dest': str(dest), 'mode': '0600'}}]}]
        (dest.parent / 'play.yml').write_text(yaml.safe_dump(play))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(dest.parent / 'play.yml')],
                                capture_output=True, text=True, timeout=180, env=dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def tree(self, base):
        files = {'proj/model.bin': 'x', '.pulled/mac1/a.bin': 'x', '.gitleaksignore': '', 'proj/ck.partial': 'x',
                 'proj/run.partial/a': 'x', 'proj/.env': 'x', 'proj/x.pem': 'x', 'proj/id_rsa': 'x',
                 'proj/id_mapping.csv': 'x', 'proj/.env.d/token': 'x', 'proj/ca.pem/inner': 'x', 'proj/id_rsa.d/inner': 'x',
                 'proj/sub/.pulled/kept.bin': 'x', 'proj/.DS_Store': 'x'}
        for name, text in files.items():
            (base / name).parent.mkdir(parents=True, exist_ok=True)
            (base / name).write_text(text)

    @unittest.skipUnless(os.environ.get('CI') or shutil.which('rclone'), 'rclone required')
    def test_filters_push_exactly_the_intended_files(self):
        with tempfile.TemporaryDirectory() as name:
            base = Path(name)
            self.render('drive-sync.sh.j2', base / 'drive-sync', base / 'drive')
            src = base / 'drive/owner'
            self.tree(src)
            filters = re.search(r'FILTERS=\((.*?)\)\n', (base / 'drive-sync').read_text(), re.S).group(1)
            result = subprocess.run(['bash', '-c', f'FILTERS=({filters}); rclone --config /dev/null lsf -R --files-only '
                                     f'"${{FILTERS[@]}}" "$1"', '_', str(src)], capture_output=True, text=True, check=True)
            self.assertEqual(sorted(result.stdout.split()),
                             ['proj/id_mapping.csv', 'proj/model.bin', 'proj/sub/.pulled/kept.bin'])

    @unittest.skipUnless(os.environ.get('CI') or shutil.which('rclone'), 'rclone required')
    def test_filters_pull_exactly_the_intended_files(self):
        with tempfile.TemporaryDirectory() as name:
            base = Path(name)
            self.render('drive-pull.sh.j2', base / 'drive-pull', base / 'drive')
            src = base / 'drive/owner'
            self.tree(src)
            filters = re.search(r'FILTERS=\((.*?)\)\n', (base / 'drive-pull').read_text(), re.S).group(1)
            result = subprocess.run(['bash', '-c', f'FILTERS=({filters}); rclone --config /dev/null lsf -R --files-only '
                                     f'"${{FILTERS[@]}}" "$1"', '_', str(src)], capture_output=True, text=True, check=True)
            # the pull has no /.pulled or /.gitleaksignore rule (those keep files off Drive, not off this machine)
            self.assertEqual(sorted(result.stdout.split()),
                             ['.gitleaksignore', '.pulled/mac1/a.bin', 'proj/id_mapping.csv', 'proj/model.bin', 'proj/sub/.pulled/kept.bin'])

    @unittest.skipUnless(os.environ.get('CI') or shutil.which('gitleaks'), 'gitleaks required')
    def test_gitleaks_rules_scan_what_is_pushed_and_skip_the_rest(self):
        token = 'ghp_' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8'
        with tempfile.TemporaryDirectory() as name:
            base = Path(name)
            root = base / 'drive'
            self.render('gitleaks.toml.j2', base / 'gitleaks.toml', root)
            src = root / 'owner'
            for skipped in ('.pulled/mac1/t.txt', 'proj/.env', 'proj/x.pem', 'proj/a.partial', 'proj/run.partial/t'):
                (src / skipped).parent.mkdir(parents=True, exist_ok=True)
                (src / skipped).write_text(f'token = "{token}"\n')
            scan = ['gitleaks', 'dir', str(src), '--config', str(base / 'gitleaks.toml'), '--no-banner', '--redact']
            self.assertEqual(subprocess.run(scan, capture_output=True, text=True).returncode, 0)
            (src / 'proj/sub/.pulled').mkdir(parents=True)  # nested .pulled is pushed, so it is scanned
            (src / 'proj/sub/.pulled/t.txt').write_text(f'token = "{token}"\n')
            self.assertEqual(subprocess.run(scan, capture_output=True, text=True).returncode, 1)


class VaultDriveTokenSecrets(VaultDriveTokenTests):
    VAULT = 'secrets/vault.yml'


if __name__ == '__main__':
    unittest.main()
