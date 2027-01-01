#!/usr/bin/env python3
"""agent-notes: signed, encrypted notes in a spool and a git checkout (roles/claude/files/agent-notes.py).

Real age and ssh-keygen, two machines sharing the store's age identity and signing key, and a local bare repository
standing in for the shared store.
"""
import atexit
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agent-notes.py'


def sh(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, **kw)


class Machine:
    """One machine's HOME with the shared signing key and identity and a clone of the bare store."""

    def __init__(self, base, name, identity, signer, recipient, bare):
        self.name = name
        self.home = base / f'home-{name}'
        self.config = self.home / '.config/agent-notes'
        self.config.mkdir(parents=True, mode=0o700)
        self.env = {'HOME': str(self.home), 'PATH': os.environ['PATH'], 'GIT_CONFIG_GLOBAL': '/dev/null',
                    'AGENT_NOTES_NO_AUTOSYNC': '1',
                    'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 'n', 'GIT_AUTHOR_EMAIL': 'n@example.invalid',
                    'GIT_COMMITTER_NAME': 'n', 'GIT_COMMITTER_EMAIL': 'n@example.invalid'}
        (self.config / 'machine').write_text(name + '\n')
        (self.config / 'pins.yml').write_text(f'repo_id: test-store\nage_recipient: {recipient}\n')
        shutil.copy(identity, self.config / 'identity.age')
        os.chmod(self.config / 'identity.age', 0o600)
        shutil.copy(signer, self.config / 'signer_ed25519')
        os.chmod(self.config / 'signer_ed25519', 0o600)
        self.repo = self.home / '.local/share/agent-notes/repo'
        self.repo.parent.mkdir(parents=True)
        sh(['git', 'clone', '-q', str(bare), str(self.repo)], env=self.env)
        self.spool = self.home / '.local/state/agent-notes/spool'

    def run(self, *args, stdin=''):
        return subprocess.run(['python3', '-BI', str(SCRIPT), *args], input=stdin, capture_output=True, text=True,
                              env=self.env, timeout=120)

    def append(self, area, item, event, payload, *extra):
        return self.run('append', '--area', area, '--id', item, '--event', event, *extra, stdin=json.dumps(payload))

    def read(self, area, *extra):
        done = self.run('read', '--area', area, '--json', *extra)
        rows = [json.loads(line) for line in done.stdout.splitlines()]
        return done, rows

    def git(self, *args):
        return sh(['git', '-C', str(self.repo), *args], env=self.env)

    def publish_spool(self):
        """What sync does: move spool files into the tree, commit, push."""
        for f in sorted(self.spool.rglob('*.note')):
            dest = self.repo / f.relative_to(self.spool)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), dest)
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'note')
        self.git('pull', '-q', '--no-rebase', '--no-edit', 'origin', 'main')
        self.git('push', '-q', 'origin', 'HEAD:main')


class NotesCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for tool in ('age', 'age-keygen', 'ssh-keygen', 'git'):
            if not shutil.which(tool):
                raise unittest.SkipTest(f'{tool} is not installed')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.identity = self.base / 'identity'
        out = sh(['age-keygen', '-o', str(self.identity)])
        recipient = (out.stderr + out.stdout).decode().split('Public key:')[1].split()[0]
        self.recipient = recipient
        self.bare = self.base / 'store.git'
        sh(['git', 'init', '-q', '--bare', '-b', 'main', str(self.bare)])
        seed = self.base / 'seed'
        sh(['git', 'clone', '-q', str(self.bare), str(seed)])
        (seed / 'store.yml').write_text(f'version: 1\nrepo_id: test-store\nage_recipient: {recipient}\n'
                                        'areas: [review, handoff, journal, steps, facts, memory, runs]\nmax_entry_bytes: 262144\n')
        env = {'HOME': str(self.base), 'PATH': os.environ['PATH'], 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_AUTHOR_NAME': 'n', 'GIT_AUTHOR_EMAIL': 'n@example.invalid', 'GIT_COMMITTER_NAME': 'n',
               'GIT_COMMITTER_EMAIL': 'n@example.invalid'}
        sh(['git', '-C', str(seed), 'checkout', '-q', '-b', 'main'], env=env)
        sh(['git', '-C', str(seed), 'add', 'store.yml'], env=env)
        sh(['git', '-C', str(seed), 'commit', '-q', '-m', 'store'], env=env)
        sh(['git', '-C', str(seed), 'push', '-q', 'origin', 'main'], env=env)
        signer = self.keygen('signer')
        self.signer_pub = Path(f'{signer}.pub').read_text().split()[1]
        self.m1 = Machine(self.base, 'm1', self.identity, signer, recipient, self.bare)
        self.m2 = Machine(self.base, 'm2', self.identity, signer, recipient, self.bare)
        self.trust(self.signer_pub)

    def tearDown(self):
        self.tmp.cleanup()

    def keygen(self, name):
        key = self.base / name
        sh(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', name, '-f', str(key)])
        return key

    def trust(self, pub):
        for m in (self.m1, self.m2):
            (m.config / 'allowed_signers').write_text(f'store namespaces="agent-notes" ssh-ed25519 {pub}\n')

    def rekey(self, m):
        """Give m a signing key the store does not list (an outsider who can write to the repository)."""
        shutil.copy(self.keygen(f'outsider-{m.name}'), m.config / 'signer_ed25519')
        os.chmod(m.config / 'signer_ed25519', 0o600)

    def notes(self, m):
        return sorted(m.spool.rglob('*.note'))

    def planted(self, relpath, blob, machine=None):
        m = machine or self.m2
        dest = m.repo / relpath
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)

    def module(self):
        """The tool imported in-process with HOME set to m1's."""
        import importlib.util
        # as in Machine's env: an append must not start a detached sync, which writes into HOME while tearDown deletes it
        autosync = mock.patch.dict(os.environ, AGENT_NOTES_NO_AUTOSYNC='1')
        autosync.start()
        self.addCleanup(autosync.stop)
        spec = importlib.util.spec_from_file_location('agent_notes_inproc', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # the tool flushes its verify cache at exit: after tearDown that would recreate this test's deleted HOME in $TMPDIR
        self.addCleanup(atexit.unregister, mod.flush_verified)
        old = os.environ['HOME']
        os.environ['HOME'] = str(self.m1.home)
        self.addCleanup(os.environ.__setitem__, 'HOME', old)
        return mod


class AppendAndRead(NotesCase):
    def test_round_trip_through_the_spool(self):
        done = self.m1.append('review', 'item-1', 'item', {'title': 'Ask', 'n': 3})
        self.assertEqual(done.returncode, 0, done.stderr)
        event_id = done.stdout.strip()
        self.assertRegex(event_id, r'^[0-9a-f]{32}$')
        read, rows = self.m1.read('review')
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row['event_id'], row['author'], row['counter'], row['area'], row['id'], row['event'],
                          row['payload'], row['sig']), (event_id, 'm1', 1, 'review', 'item-1', 'item',
                                                        {'title': 'Ask', 'n': 3}, 'ok'))
        self.assertAlmostEqual(row['ts'], time.time(), delta=60)

    def test_the_note_is_an_encrypted_private_file_with_a_signed_path(self):
        self.m1.append('review', 'item-1', 'item', {'title': 'plain words here'})
        (note,) = self.notes(self.m1)
        rel = note.relative_to(self.m1.spool).as_posix()
        self.assertRegex(rel, r'^review/\d{4}-\d{2}/m1-00000001-[0-9a-f]{12}\.note$')
        self.assertEqual(note.stat().st_mode & 0o777, 0o600)
        blob = note.read_bytes()
        self.assertTrue(blob.startswith(b'agent-notes 1\n'))
        for secret in (b'plain words here', b'item-1'):
            self.assertNotIn(secret, blob)
        self.assertEqual([p.name for p in self.m1.spool.rglob('*') if p.name.startswith('.')], [])

    def test_a_second_machine_reads_what_the_first_published_with_no_network(self):
        self.m1.append('review', 'item-1', 'item', {'title': 'from m1'})
        self.m1.publish_spool()
        self.m2.git('pull', '-q', 'origin', 'main')
        _, rows = self.m2.read('review')
        self.assertEqual([(r['author'], r['payload']['title'], r['sig']) for r in rows], [('m1', 'from m1', 'ok')])

    def test_reading_needs_no_signing_key(self):
        self.m1.append('review', 'item-1', 'item', {'title': 'x'})
        os.unlink(self.m1.config / 'signer_ed25519')
        _, rows = self.m1.read('review')
        self.assertEqual(len(rows), 1)

    def test_a_note_in_both_spool_and_checkout_is_read_once(self):
        self.m1.append('review', 'item-1', 'item', {'title': 'x'})
        (note,) = self.notes(self.m1)
        dest = self.m1.repo / note.relative_to(self.m1.spool)
        dest.parent.mkdir(parents=True)
        shutil.copy(note, dest)
        _, rows = self.m1.read('review')
        self.assertEqual(len(rows), 1)

    def test_a_sync_moving_a_note_while_read_lists_and_reads_does_not_hide_it(self):
        # read lists the spool and the checkout one after the other; a sync copies a note into the checkout and drops the spool copy
        self.m1.append('review', 'm1', 'update', {'title': 'mine'})
        (note,) = self.notes(self.m1)
        dest = self.m1.repo / note.relative_to(self.m1.spool)
        mod = self.module()
        real = mod.entry_files
        for own_latest in (False, True):
            for moved_after in (1, 2):      # the move lands after the first or after the second listing
                with self.subTest(own_latest=own_latest, moved_after=moved_after):
                    if dest.exists():
                        shutil.move(str(dest), note)
                    listed = []

                    def entry_files(root, area, **kwargs):
                        files = list(real(root, area, **kwargs))
                        listed.append(root)
                        if len(listed) == moved_after and note.exists():
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(note), dest)
                        return iter(files)

                    out, err = io.StringIO(), io.StringIO()
                    with mock.patch.object(mod, 'entry_files', entry_files):
                        mod.read_notes('review', own_latest=own_latest, out=out, err=err)
                    self.assertEqual(out.getvalue().count('mine'), 1, (out.getvalue(), err.getvalue()))
                    self.assertNotIn('not readable', err.getvalue())

    def test_filters_id_latest_and_since(self):
        self.m1.append('handoff', 'm1 sess one', 'item', {'text': 'a'})
        self.m1.append('handoff', 'm1 sess one', 'update', {'text': 'b'})
        self.m1.append('handoff', 'm1 sess two', 'item', {'text': 'c'})
        _, rows = self.m1.read('handoff', '--id', 'm1 sess one')
        self.assertEqual([r['payload']['text'] for r in rows], ['a', 'b'])
        _, rows = self.m1.read('handoff', '--latest')
        self.assertEqual(sorted(r['payload']['text'] for r in rows), ['b', 'c'])
        _, rows = self.m1.read('handoff', '--latest', '--id', 'm1 sess one')
        self.assertEqual([r['payload']['text'] for r in rows], ['b'])
        _, rows = self.m1.read('handoff', '--since', str(int(time.time()) + 3600))
        self.assertEqual(rows, [])
        _, rows = self.m1.read('handoff', '--since', str(int(time.time()) - 5))
        self.assertEqual(len(rows), 3)

    def test_append_has_no_ref_option(self):
        done = self.m1.append('review', 'item-1', 'verify', {'status': 'current'}, '--ref', 'x' * 32)
        self.assertEqual(done.returncode, 2)
        self.assertEqual(self.m1.read('review')[1], [])

    def test_counters_rise_and_survive_a_lost_counter_file(self):
        for n in range(3):
            self.m1.append('review', 'item-1', 'update', {'n': n})
        os.unlink(self.m1.home / '.local/state/agent-notes/counter-review')
        self.m1.append('review', 'item-1', 'update', {'n': 3})
        _, rows = self.m1.read('review')
        self.assertEqual([r['counter'] for r in rows], [1, 2, 3, 4])

    def test_concurrent_appends_get_distinct_counters(self):
        errors = []

        def work(n):
            done = self.m1.append('review', f'item-{n}', 'item', {'n': n})
            if done.returncode != 0:
                errors.append(done.stderr)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        done, rows = self.m1.read('review')
        self.assertEqual(sorted(r['counter'] for r in rows), list(range(1, 9)))
        self.assertEqual(done.stderr, '')

    def test_a_counter_gap_is_reported_but_not_fatal(self):
        for n in range(3):
            self.m1.append('review', 'item-1', 'update', {'n': n})
        middle = [f for f in self.notes(self.m1) if '-00000002-' in f.name][0]
        os.unlink(middle)
        done, rows = self.m1.read('review')
        self.assertEqual([r['counter'] for r in rows], [1, 3])
        self.assertIn('author m1: 1 counter(s) missing between 1 and 3', done.stderr)

    def test_links_and_odd_files_in_the_tree_are_not_followed(self):
        self.m1.append('review', 'item-1', 'item', {'title': 'x'})
        (note,) = self.notes(self.m1)
        month = note.parent.name
        outside = self.base / 'outside'
        outside.mkdir()
        shutil.copy(note, outside / note.name)
        area = self.m2.repo / 'review'
        area.mkdir()
        (area / month).symlink_to(outside)             # a linked month directory holding a valid note
        other = self.m2.repo / 'handoff' / month
        other.mkdir(parents=True)
        (other / note.name).symlink_to(outside / note.name)
        os.mkfifo(other / 'm1-00000002-abcdefabcdef.note')     # would block a plain open
        for where in (self.m2.repo / 'review', self.m2.repo / 'handoff'):
            done, rows = self.m2.read(where.name)
            self.assertEqual((done.returncode, rows), (0, []), done.stderr)
        os.unlink(area / month)
        shutil.copytree(outside, area / month)         # the same note as a real file is read
        _, rows = self.m2.read('review')
        self.assertEqual(len(rows), 1)


class Journals(NotesCase):
    """docs/agent-notes.md "Journals": class-prefixed keys, a timed run and a long-running agent on one key."""

    KEY = 'open:cron:nightly-review'

    def entry(self, run, **extra):
        return {'run': run, 'day': '2026-12-25', 'summary': f'did {run}', 'next': 'more', **extra}

    def test_a_key_reads_back_only_its_own_entries_and_classes_do_not_mix(self):
        for key, run in ((self.KEY, 'r1'), ('personal:cron:nightly-review', 'r2'), ('open:burner:lapse', 'r3'), (self.KEY, 'r4')):
            self.assertEqual(self.m1.append('journal', key, 'update', self.entry(run)).returncode, 0)
        _, rows = self.m1.read('journal', '--id', self.KEY)
        self.assertEqual([r['payload']['run'] for r in rows], ['r1', 'r4'])
        _, rows = self.m1.read('journal', '--id', 'personal:cron:nightly-review')
        self.assertEqual([r['payload']['run'] for r in rows], ['r2'])
        _, rows = self.m1.read('journal', '--id', 'open:cron:nightly')  # a prefix of a key is not the key
        self.assertEqual(rows, [])

    def test_a_timed_run_and_a_long_running_agent_on_one_key_see_each_other(self):
        self.m1.append('journal', self.KEY, 'update', self.entry('timed-1'))
        self.m2.append('journal', self.KEY, 'update', self.entry('agent-1'))
        self.m1.publish_spool()
        self.m2.git('pull', '-q', 'origin', 'main')
        self.m2.publish_spool()
        self.m1.git('pull', '-q', 'origin', 'main')
        for m in (self.m1, self.m2):
            done, rows = m.read('journal', '--id', self.KEY)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(sorted((r['author'], r['payload']['run'], r['sig']) for r in rows),
                             [('m1', 'timed-1', 'ok'), ('m2', 'agent-1', 'ok')])

    def test_the_collector_pattern_is_idempotent_through_the_run_field(self):
        def collect(run):
            _, rows = self.m1.read('journal', '--id', self.KEY)
            if any(r['payload'].get('run') == run for r in rows):
                return 'skipped'
            return 'appended' if self.m1.append('journal', self.KEY, 'update', self.entry(run)).returncode == 0 else 'failed'
        self.assertEqual([collect('r1'), collect('r1'), collect('r2'), collect('r1')], ['appended', 'skipped', 'appended', 'skipped'])
        _, rows = self.m1.read('journal', '--id', self.KEY)
        self.assertEqual(len(rows), 2)

    def test_the_tail_a_prefetch_takes_is_the_newest_entries_in_order(self):
        for n in range(25):
            self.m1.append('journal', self.KEY, 'update', self.entry(f'r{n:02d}'))
        _, rows = self.m1.read('journal', '--id', self.KEY)
        self.assertEqual([r['payload']['run'] for r in rows[-20:]], [f'r{n:02d}' for n in range(5, 25)])
        _, latest = self.m1.read('journal', '--id', self.KEY, '--latest')
        self.assertEqual([r['payload']['run'] for r in latest], ['r24'])

    def test_latest_follows_the_counter_when_one_machines_clock_goes_back(self):
        mod = self.module()
        os.environ['AGENT_NOTES_NO_AUTOSYNC'] = '1'     # an in-process append must not start a sync in the deleted HOME
        self.addCleanup(os.environ.pop, 'AGENT_NOTES_NO_AUTOSYNC', None)
        real = time.time
        self.addCleanup(setattr, time, 'time', real)
        for run, shift in (('r1', 1000), ('r2', 0)):         # the second note carries the older timestamp
            time.time = lambda shift=shift: real() + shift
            mod.append('journal', self.KEY, 'update', json.dumps(self.entry(run)).encode())
        time.time = real
        _, latest = self.m1.read('journal', '--id', self.KEY, '--latest')
        self.assertEqual([r['payload']['run'] for r in latest], ['r2'])
        mod.last_counter = lambda *a: 1     # a machine that lost its counter reuses one: the later note wins
        for run in ('r3', 'r4'):
            time.time = lambda shift=int(run[1]) * 1000: real() + shift
            mod.append('journal', self.KEY, 'update', json.dumps(self.entry(run)).encode())
        time.time = real
        _, latest = self.m1.read('journal', '--id', self.KEY, '--latest')
        self.assertEqual([r['payload']['run'] for r in latest], ['r4'])

    def test_a_refused_entry_writes_nothing_and_a_missing_setup_is_exit_4(self):
        done = self.m1.append('journal', self.KEY, 'update', self.entry('r1', summary='token: ghp_' + 'a' * 36))
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertNotIn('ghp_', done.stderr)
        self.assertEqual(self.notes(self.m1), [])
        os.unlink(self.m1.config / 'machine')
        self.assertEqual(self.m1.append('journal', self.KEY, 'update', self.entry('r2')).returncode, 4)
        self.assertEqual(self.notes(self.m1), [])

    def test_the_key_shapes_the_scheduler_uses_are_accepted_and_free_text_is_not(self):
        for good in ('open:cron:TASK_1.x', 'personal:burner:lapse-subject', 'a' * 128):
            self.assertEqual(self.m1.append('journal', good, 'update', self.entry('r')).returncode, 0, good)
        for bad in ('a' * 129, 'open:cron:semi;colon', 'line\nbreak', '', 'open/cron/x'):
            self.assertEqual(self.m1.append('journal', bad, 'update', self.entry('r')).returncode, 3, repr(bad))

    def test_the_steps_and_facts_areas_take_a_note_and_an_unlisted_area_does_not(self):
        for area in ('steps', 'facts'):
            self.assertEqual(self.m1.append(area, 'key:id_rh_git', 'update', {'claim': 'x', 'checked': 'now'}).returncode, 0)
        self.assertEqual(self.m1.append('scratch', 'k', 'update', {}).returncode, 3)


class OwnLatest(NotesCase):
    def test_each_machines_newest_note_about_itself_without_reading_older_ones(self):
        for number in range(3):
            self.assertEqual(self.m1.append('handoff', 'm1', 'update', {'n': number}).returncode, 0)
        self.assertEqual(self.m1.append('handoff', 'another item', 'update', {'n': 9}).returncode, 0)
        self.assertEqual(self.m1.append('handoff', 'm1', 'item', {'n': 'not an update'}).returncode, 0)
        newest = min(self.m1.spool.rglob('m1-00000003-*.note'))
        newest.with_name(newest.name.replace('-00000003-', '-00000099-')).write_bytes(newest.read_bytes())
        oldest = min(self.m1.spool.rglob('m1-00000001-*.note'))
        oldest.write_bytes(oldest.read_bytes() + b'x')
        everything, _ = self.m1.read('handoff')
        self.assertIn('failed verification', everything.stderr)
        done, rows = self.m1.read('handoff', '--own-latest')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([(row['author'], row['id'], row['payload']) for row in rows], [('m1', 'm1', {'n': 2})])
        self.assertIn('1 note(s) in handoff failed verification', done.stderr)  # the planted name, not the old note

    def test_since_is_applied_before_the_newest_is_chosen_when_a_clock_was_set_back(self):
        for n, ts in enumerate((2_000_000, 1_000_000)):
            code = ('import runpy, sys, time; time.time = lambda: %d; sys.argv = [%r, "append", "--area", "handoff",'
                    ' "--id", "m1", "--event", "update"]; runpy.run_path(sys.argv[0], run_name="__main__")') % (ts, str(SCRIPT))
            done = subprocess.run(['python3', '-BI', '-c', code], input=json.dumps({'n': n}), capture_output=True, text=True,
                                  env=self.m1.env, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
        done, rows = self.m1.read('handoff', '--own-latest', '--since', '2000000')
        self.assertEqual([row['payload'] for row in rows], [{'n': 0}], done.stderr)


class Policy(NotesCase):
    def refused(self, *args, payload=None, stdin=None):
        before = self.notes(self.m1)
        done = self.m1.run('append', *args, stdin=stdin if stdin is not None else json.dumps(payload or {'a': 1}))
        self.assertEqual(done.returncode, 3, (done.stdout, done.stderr))
        self.assertEqual(self.notes(self.m1), before)
        self.assertFalse(list(self.m1.spool.rglob('*')) and any(p.is_file() for p in self.m1.spool.rglob('*')))
        return done.stderr

    def test_secrets_are_refused_with_nothing_written(self):
        for text in ('-----BEGIN OPENSSH PRIVATE KEY-----', 'ghp_' + 'a' * 30, 'AKIA' + 'A' * 16, 'password: hunter2hunter2',
                     'AGE-SECRET-KEY-1ABCDEF', 'github_pat_' + 'a1' * 15, 'sk-proj-' + 'a1_' * 10, 'sk-ant-' + 'a1-' * 10, 'xapp-1-' + 'a' * 12,
                     'Authorization: Bearer ' + 'a1.' * 10, 'Bearer Zm9v/YmFyYmF6cXV4MTIzNDU2Nzg5MA=='):
            err = self.refused('--area', 'review', '--id', 'i', '--event', 'item', payload={'x': text})
            self.assertIn('secret', err)
            self.assertNotIn(text, err)

    def test_names_that_only_look_like_tokens_are_not_refused(self):
        for text in ('sk-ssh-ed25519-cert-v01@openssh.com', 'fix-sk-learn-compatibility-in-the-notebook', 'xapp-config-for-slack',
                     'Bearer roles/claude/files/agent-notes.py', 'forbearer roles/claude/files/agent-notes.py',
                     'Bearer /roles/claude/files/agent-notes-v2.py is next'):
            with self.subTest(text=text):
                done = self.m1.append('review', 'i', 'item', {'x': text})
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_secret_under_a_camel_case_key_is_refused_and_prose_is_not(self):
        value = 'y' * 12
        for key in ('accessToken', 'apiKey', 'clientSecret', 'privateKey', 'dbPassword', 'ACCESSToken', 'AWSSecretKey'):
            with self.subTest(key=key):
                self.assertIn('secret', self.refused('--area', 'review', '--id', 'i', '--event', 'item', payload={key: value}))
        for key in ('tokenizer', 'passwordless', 'keyboard'):      # the word must stand alone
            with self.subTest(key=key):
                done = self.m1.append('review', 'i', 'item', {key: value})
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_secret_nested_under_a_sensitive_key_is_refused(self):
        for payload in ({'token': ['y' * 12]}, {'credentials': {'value': 'y' * 12}}, {'a': {'secretKey': [{'b': 'y' * 12}]}}):
            with self.subTest(payload=payload):
                self.assertIn('secret', self.refused('--area', 'review', '--id', 'i', '--event', 'item', payload=payload))
        done = self.m1.append('review', 'i', 'item', {'token': ['short'], 'tokenizer': {'v': 'y' * 12},
                                               'token_usage': {'cache_read': 12}})
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_payload_nested_too_deep_is_refused_for_that_and_not_as_a_secret(self):
        deep = {'a': 1}
        for _ in range(21):
            deep = {'a': deep}
        err = self.refused('--area', 'review', '--id', 'i', '--event', 'item', payload=deep)
        self.assertIn('nested more than 20 levels', err)
        self.assertNotIn('secret', err)

    def test_unknown_area_event_and_id_are_refused(self):
        self.assertIn('unknown area', self.refused('--area', 'nope', '--id', 'i', '--event', 'item'))
        self.assertIn('not allowed', self.refused('--area', 'handoff', '--id', 'i', '--event', 'verify'))
        self.assertIn('not allowed', self.refused('--area', 'review', '--id', 'i', '--event', 'bogus'))
        self.refused('--area', 'review', '--id', '../x', '--event', 'item')
        self.refused('--area', 'review', '--id', 'x' * 129, '--event', 'item')
        self.refused('--area', '../review', '--id', 'i', '--event', 'item')

    def test_payload_must_be_one_small_utf8_json_object(self):
        self.refused('--area', 'review', '--id', 'i', '--event', 'item', stdin='[1, 2]')
        self.refused('--area', 'review', '--id', 'i', '--event', 'item', stdin='not json')
        self.refused('--area', 'review', '--id', 'i', '--event', 'item', stdin='')
        self.refused('--area', 'review', '--id', 'i', '--event', 'item', payload={'big': 'x' * 70000})
        self.refused('--area', 'review', '--id', 'i', '--event', 'item', payload={'nul': 'a\u0000b'})
        done = subprocess.run(['python3', '-BI', str(SCRIPT), 'append', '--area', 'review', '--id', 'i', '--event', 'item'],
                              input=b'\xff\xfe{}', capture_output=True, env=self.m1.env)
        self.assertEqual(done.returncode, 3)

    def test_the_store_size_cap_applies(self):
        text = (self.m1.repo / 'store.yml').read_text().replace('262144', '600')
        (self.m1.repo / 'store.yml').write_text(text)
        self.assertIn('store size cap', self.refused('--area', 'review', '--id', 'i', '--event', 'item',
                                                         payload={'x': 'y' * 400}))

    def test_structured_and_escaped_secrets_are_refused_and_not_echoed(self):
        value = 'x' * 4 + 'y' * 8                 # built at run time: a literal here looks like a real key to the secret scanner
        for payload in ({'tok' + 'en': value}, {'nested': [{'api' + '_key': value}]}, {'pass' + 'word': value}):
            self.assertIn('secret', self.refused('--area', 'review', '--id', 'i', '--event', 'item', payload=payload))
        self.assertIn('secret', self.refused('--area', 'review', '--id', 'i', '--event', 'item',
                                             stdin='{"x": "\\u0041GE-SECRET-KEY-1ABCDEFGH"}'))
        err = self.refused('--area', 'topsecretarea', '--id', 'i', '--event', 'item')
        self.assertNotIn('topsecretarea', err)
        err = self.refused('--area', 'review', '--id', 'i', '--event', 'eventsecretname')
        self.assertNotIn('eventsecretname', err)
        self.assertEqual(self.m1.append('review', 'i', 'item', {'passed': 'yes it did', 'token_count': 12}).returncode, 0)

    def test_not_a_number_trailing_newline_and_lone_surrogates_are_refused(self):
        self.refused('--area', 'review', '--id', 'i', '--event', 'item', stdin='{"x": NaN}')
        self.refused('--area', 'review', '--id', 'i', '--event', 'item', stdin='{"x": Infinity}')
        self.refused('--area', 'review', '--id', 'i', '--event', 'item', stdin='{"x": "\\ud800"}')
        self.refused('--area', 'review', '--id', 'i\n', '--event', 'item')

    def test_handoff_area_takes_item_and_update(self):
        for event in ('item', 'update'):
            self.assertEqual(self.m1.append('handoff', 'm1 notes', event, {'text': 'page'}).returncode, 0)

    def test_an_unconfigured_machine_writes_nothing_and_says_so(self):
        shutil.rmtree(self.m1.repo)
        done = self.m1.append('review', 'i', 'item', {'a': 1})
        self.assertEqual(done.returncode, 4)
        self.assertIn('not set up', done.stderr)
        self.assertEqual(self.notes(self.m1), [])
        self.assertEqual(self.m1.run('read', '--area', 'review').returncode, 4)

    def test_a_full_spool_refuses_loudly_and_writes_nothing(self):
        mod = self.module()
        mod.SPOOL_CAP = 100
        with self.assertRaises(mod.NotConfigured) as caught:
            mod.append('review', 'i', 'item', b'{"a": 1}')
        self.assertIn('spool is over', str(caught.exception))
        self.assertEqual(self.notes(self.m1), [])


class Tampering(NotesCase):
    def publish_one(self):
        self.m1.append('review', 'item-1', 'item', {'title': 'real'})
        (note,) = self.notes(self.m1)
        return note

    def test_a_note_moved_to_another_path_or_area_is_refused(self):
        note = self.publish_one()
        rel = note.relative_to(self.m1.spool).as_posix()
        blob = note.read_bytes()
        self.planted(rel.replace('review/', 'handoff/'), blob)
        self.planted(rel.replace('00000001', '00000009'), blob)
        self.planted(rel.replace('review/20', 'review/19'), blob)
        done, rows = self.m2.read('review')
        self.assertEqual(rows, [])
        self.assertIn('failed verification', done.stderr)
        done, rows = self.m2.read('handoff')
        self.assertEqual(rows, [])
        self.assertIn('failed verification', done.stderr)

    def test_a_changed_header_or_ciphertext_is_refused(self):
        note = self.publish_one()
        rel = note.relative_to(self.m1.spool).as_posix()
        blob = note.read_bytes()
        lines = blob.split(b'\n', 3)
        header = json.loads(lines[1])
        header['ts'] += 1
        forged = b'\n'.join([lines[0], json.dumps(header, sort_keys=True, separators=(',', ':')).encode(), lines[2], lines[3]])
        self.planted(rel, forged)
        _, rows = self.m2.read('review')
        self.assertEqual(rows, [])
        flipped = bytearray(blob)
        flipped[-5] ^= 0xFF
        self.planted(rel, bytes(flipped))
        done, rows = self.m2.read('review')
        self.assertEqual(rows, [])
        self.assertIn('failed verification', done.stderr)

    def test_a_note_from_an_unknown_signer_is_refused(self):
        self.publish_one()
        self.m1.publish_spool()
        self.rekey(self.m2)                        # m2 no longer signs with the store's key
        self.m2.append('review', 'item-2', 'item', {'title': 'from the untrusted'})
        self.m2.publish_spool()
        self.m1.git('pull', '-q', '--no-rebase', '--no-edit', 'origin', 'main')
        done, rows = self.m1.read('review')
        self.assertEqual([r['id'] for r in rows], ['item-1'])
        self.assertIn('1 note(s) in review failed verification', done.stderr)

    def test_a_note_planted_in_another_area_is_counted_and_left_out(self):
        note = self.publish_one()
        rel = note.relative_to(self.m1.spool).as_posix()
        self.planted(rel.replace('review/', 'handoff/'), note.read_bytes())
        done, rows = self.m2.read('handoff')
        self.assertEqual(rows, [])
        self.assertIn('1 note(s) in handoff failed verification and were left out', done.stderr)
        self.assertNotEqual(self.m2.read('handoff', '--include-bad')[0].returncode, 0, 'the option is gone')

    def test_a_properly_framed_note_signed_by_another_key_is_refused_by_the_signature_alone(self):
        (self.m2.config / 'machine').write_text('m1\n')           # perfect framing, as author m1
        self.rekey(self.m2)
        self.m2.append('review', 'item-2', 'item', {'title': 'forged'})
        (forged,) = self.notes(self.m2)
        self.assertTrue(forged.name.startswith('m1-'))
        self.planted(forged.relative_to(self.m2.spool).as_posix(), forged.read_bytes(), self.m1)
        done, rows = self.m1.read('review')
        self.assertEqual(rows, [])
        self.assertIn('1 note(s) in review failed verification', done.stderr)

    def test_a_machine_that_joins_later_is_readable_with_no_change_on_the_others(self):
        late = Machine(self.base, 'm3', self.identity, self.base / 'signer', self.recipient, self.bare)
        (late.config / 'allowed_signers').write_text((self.m1.config / 'allowed_signers').read_text())
        self.assertEqual(late.append('review', 'item-3', 'item', {'title': 'hello'}).returncode, 0)
        late.publish_spool()
        self.m1.git('pull', '-q', '--no-rebase', '--no-edit', 'origin', 'main')
        done, rows = self.m1.read('review')
        self.assertEqual([(r['author'], r['sig']) for r in rows], [('m3', 'ok')], done.stderr)

    def test_nothing_is_decrypted_before_the_signature_is_checked(self):
        import io
        mod = self.module()
        note = self.publish_one()
        header_line, sig_line, ciphertext = note.read_bytes().split(b'\n', 3)[1:]
        ciphertext = bytearray(ciphertext)
        ciphertext[-3] ^= 0x01                      # the name below is right for these bytes, so only the signature can refuse it
        header = header_line
        eid = hashlib.sha256(header + b'\0' + bytes(ciphertext)).hexdigest()[:32]
        rel = note.relative_to(self.m1.spool).as_posix()
        rel = rel.rsplit('-', 1)[0] + f'-{eid[:12]}.note'
        self.planted(rel, b'agent-notes 1\n' + header + b'\n' + sig_line + b'\n' + bytes(ciphertext), self.m1)
        os.unlink(note)
        mod.decrypt = lambda *a: self.fail('decrypt was called')
        out, err = io.StringIO(), io.StringIO()
        mod.read_notes('review', out=out, err=err)
        self.assertEqual(out.getvalue(), '')
        self.assertIn('1 note(s) in review failed verification', err.getvalue())

    def test_the_size_cap_is_exact(self):
        note = self.publish_one()
        size = len(note.read_bytes())
        store = self.m1.repo / 'store.yml'
        text = store.read_text()
        for cap, expect in ((size, 1), (size - 1, 0)):
            store.write_text(text.replace('262144', str(cap)))
            done, rows = self.m1.read('review')
            self.assertEqual((done.returncode, len(rows)), (0, expect), (cap, done.stderr))

    def test_a_linked_or_malformed_checkout_store_yml_is_refused_without_echo(self):
        store = self.m1.repo / 'store.yml'
        good = store.read_text()
        secret_file = self.base / 'private.txt'
        secret_file.write_text('version: 1\nTOPSECRETWORD here\n')
        os.unlink(store)
        store.symlink_to(secret_file)
        done = self.m1.run('check')
        self.assertEqual(done.returncode, 2)
        self.assertNotIn('TOPSECRETWORD', done.stdout + done.stderr)
        os.unlink(store)
        store.write_text('version: 1\nTOPSECRETWORD here\n')
        done = self.m1.run('check')
        self.assertEqual(done.returncode, 2)
        self.assertNotIn('TOPSECRETWORD', done.stdout + done.stderr)
        for bad in (good.replace('262144', '\u00b2'), good + '  - extra\n', good.replace('262144', '1e3')):
            store.write_text(bad)
            done = self.m1.run('check')
            self.assertEqual(done.returncode, 2, bad[-30:])
            self.assertNotIn('Traceback', done.stdout + done.stderr)

    def test_infinite_floats_and_bech32_look_alikes_are_refused(self):
        self.assertEqual(self.m1.run('append', '--area', 'review', '--id', 'i', '--event', 'item', stdin='{"x": 1e309}').returncode, 3)
        self.assertEqual(self.m1.run('append', '--area', 'review', '--id', 'i', '--event', 'item', stdin='{"x": -1e999}').returncode, 3)
        mod = self.module()
        self.assertTrue(mod.RECIPIENT.fullmatch(self.recipient))
        for bad in ('age1' + 'q' * 57 + 'b', 'age1' + 'q' * 57 + '1', 'age1' + 'q' * 57 + 'i', 'age1' + 'q' * 57 + 'o'):
            self.assertFalse(mod.RECIPIENT.fullmatch(bad), bad)

    def test_the_signature_covers_the_path_on_its_own(self):
        mod = self.module()
        p = mod.paths()
        sig = mod.sign(p, mod.signed_bytes('test-store', 'review/2026-01/a.note', b'{}', b'ct'))
        self.assertTrue(mod.verify(p, sig, mod.signed_bytes('test-store', 'review/2026-01/a.note', b'{}', b'ct')))
        for other in (('other-store', 'review/2026-01/a.note', b'{}', b'ct'), ('test-store', 'handoff/2026-01/a.note', b'{}', b'ct'),
                      ('test-store', 'review/2026-01/a.note', b'{ }', b'ct'), ('test-store', 'review/2026-01/a.note', b'{}', b'cu')):
            self.assertFalse(mod.verify(p, sig, mod.signed_bytes(*other)), other)

    def test_an_absurd_timestamp_or_counter_in_a_header_is_skipped_not_fatal(self):
        note = self.publish_one()
        lines = note.read_bytes().split(b'\n', 3)
        for key, value in (('ts', 10 ** 15), ('counter', 10 ** 12), ('ts', -1), ('counter', True)):
            header = json.loads(lines[1])
            header[key] = value
            blob = b'\n'.join([lines[0], json.dumps(header, sort_keys=True, separators=(',', ':')).encode(), lines[2], lines[3]])
            self.planted('review/2026-01/m1-00000001-abcdefabcdef.note', blob)
            done, rows = self.m2.read('review')
            self.assertEqual((done.returncode, rows), (0, []), (key, value, done.stderr))
            self.assertIn('not readable notes', done.stderr)

    def test_garbage_and_oversize_files_are_skipped_not_fatal(self):
        note = self.publish_one()
        self.planted('review/2026-01/m1-00000007-abcdefabcdef.note', b'not a note at all')
        self.planted('review/2026-01/m1-00000008-abcdefabcdef.note', b'agent-notes 1\n' + b'x' * 400000)
        self.planted('review/2026-01/m1-00000009-abcdefabcdef.note', b'agent-notes 1\n{"v":1}\nsig\nct')
        self.planted(note.relative_to(self.m1.spool).as_posix(), note.read_bytes())
        done, rows = self.m2.read('review')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(rows), 1)
        self.assertIn('3 file(s) in review were not readable notes', done.stderr)

    def test_an_undecryptable_note_with_a_valid_signature_is_skipped(self):
        self.publish_one()
        other = self.base / 'other-identity'
        sh(['age-keygen', '-o', str(other)])
        shutil.copy(other, self.m2.config / 'identity.age')
        os.chmod(self.m2.config / 'identity.age', 0o600)
        self.m1.publish_spool()
        self.m2.git('pull', '-q', 'origin', 'main')
        done, rows = self.m2.read('review')
        self.assertEqual((done.returncode, rows), (0, []))
        self.assertIn('not readable notes', done.stderr)


class CheckAndStatus(NotesCase):
    def test_check_is_ok_for_a_working_setup(self):
        done = self.m1.run('check')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('ok (machine m1)', done.stdout)

    def test_check_says_not_configured_with_nothing_set_up(self):
        shutil.rmtree(self.m1.config)
        shutil.rmtree(self.m1.repo)
        self.assertEqual(self.m1.run('check').returncode, 1)

    def test_check_says_not_configured_without_a_store(self):
        shutil.rmtree(self.m1.repo)
        done = self.m1.run('check')
        self.assertEqual(done.returncode, 1, done.stdout)

    def test_check_notices_each_breakage(self):
        cases = []
        os.chmod(self.m1.config / 'signer_ed25519', 0o644)
        cases.append(('mode', self.m1.run('check')))
        os.chmod(self.m1.config / 'signer_ed25519', 0o600)
        (self.m1.config / 'allowed_signers').write_text('')
        cases.append(('unknown signer', self.m1.run('check')))
        self.trust(self.signer_pub)
        other = self.base / 'other'
        sh(['age-keygen', '-o', str(other)])
        shutil.copy(other, self.m1.config / 'identity.age')
        cases.append(('wrong identity', self.m1.run('check')))
        os.unlink(self.m1.config / 'identity.age')
        cases.append(('no identity', self.m1.run('check')))
        for name, done in cases:
            self.assertEqual(done.returncode, 2, (name, done.stdout, done.stderr))
            self.assertIn('broken', done.stdout, name)

    def test_check_refuses_an_unknown_store_version(self):
        path = self.m1.repo / 'store.yml'
        path.write_text(path.read_text().replace('version: 1', 'version: 2'))
        done = self.m1.run('check')
        self.assertEqual(done.returncode, 2)
        self.assertIn('version', done.stdout)

    def test_store_yml_takes_dash_lists_and_the_config_copy(self):
        recipient = [l for l in (self.m1.repo / 'store.yml').read_text().splitlines() if l.startswith('age_recipient')][0]
        shutil.rmtree(self.m1.repo)
        (self.m1.config / 'store.yml').write_text(f'# store\nversion: 1\nrepo_id: "test-store"\n{recipient}\nareas:\n  - review\n  - handoff\n')
        self.assertEqual(self.m1.run('check').returncode, 0)
        self.assertEqual(self.m1.append('handoff', 'm1 s', 'item', {'a': 1}).returncode, 0)
        self.assertEqual(self.m1.append('runs', 'm1 s', 'item', {'a': 1}).returncode, 3)

    def test_a_changed_store_yml_in_the_checkout_is_refused_against_the_pins(self):
        path = self.m1.repo / 'store.yml'
        good = path.read_text()
        other = self.base / 'attacker'
        out = sh(['age-keygen', '-o', str(other)])
        stolen = (out.stderr + out.stdout).decode().split('Public key:')[1].split()[0]
        for bad in (good.replace(self.recipient, stolen), good.replace('repo_id: test-store', 'repo_id: other-store'),
                    good.replace(self.recipient, 'age1' + 'q' * 58), good.replace(self.recipient, 'age1plugin1foo')):
            path.write_text(bad)
            done = self.m1.append('review', 'i', 'item', {'a': 1})
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertEqual(self.notes(self.m1), [])
        path.write_text(good)
        self.assertEqual(self.m1.append('review', 'i', 'item', {'a': 1}).returncode, 0)

    def test_a_checkout_store_yml_without_pins_is_refused(self):
        os.unlink(self.m1.config / 'pins.yml')
        done = self.m1.append('review', 'i', 'item', {'a': 1})
        self.assertEqual(done.returncode, 2)
        self.assertIn('pins.yml is missing', done.stderr)
        self.assertEqual(self.m1.run('check').returncode, 2)

    def test_store_yml_limits_that_would_fail_open_are_refused(self):
        path = self.m1.repo / 'store.yml'
        good = path.read_text()
        for bad in (good.replace('262144', '-5'), good.replace('262144', '[1, 2]'), good.replace('262144', '0'),
                    good.replace('262144', '99999999999'), good.replace('[review, handoff, journal, steps, facts, memory, runs]', '[../etc]'),
                    good.replace('[review, handoff, journal, steps, facts, memory, runs]', '[/abs]'), good + 'x' * 70000):
            path.write_text(bad)
            done = self.m1.run('check')
            self.assertEqual(done.returncode, 2, (bad[-40:], done.stdout, done.stderr))
            self.assertNotIn('Traceback', done.stdout + done.stderr)

    def test_allowed_signers_must_be_the_one_store_key(self):
        key = self.signer_pub
        line = f'store namespaces="agent-notes" ssh-ed25519 {key}'
        for text in (f'* namespaces="agent-notes" ssh-ed25519 {key}\n', f'store namespaces="*" ssh-ed25519 {key}\n',
                     f'm1 namespaces="agent-notes" ssh-ed25519 {key}\n', f'store,m1 namespaces="agent-notes" ssh-ed25519 {key}\n',
                     f'{line}\n{line}\n', f'@cert-authority store ssh-ed25519 {key}\n',
                     f'store cert-authority,namespaces="agent-notes" ssh-ed25519 {key}\n', ''):
            (self.m1.config / 'allowed_signers').write_text(text)
            done = self.m1.run('check')
            self.assertEqual(done.returncode, 2, (text, done.stdout))
            self.assertEqual(self.m1.read('review')[0].returncode, 2)

    def test_counters_are_kept_per_area_so_no_false_gaps(self):
        for area, item in (('review', 'a'), ('handoff', 'm1 s'), ('review', 'b'), ('handoff', 'm1 s'), ('review', 'c')):
            self.assertEqual(self.m1.append(area, item, 'item' if area == 'review' else 'update', {'n': 1}).returncode, 0)
        done, rows = self.m1.read('review')
        self.assertEqual(([r['counter'] for r in rows], done.stderr), ([1, 2, 3], ''))
        done, rows = self.m1.read('handoff')
        self.assertEqual(([r['counter'] for r in rows], done.stderr), ([1, 2], ''))

    def test_a_planted_high_counter_filename_cannot_poison_the_writer(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        planted = self.m1.repo / 'review/2026-01/m1-99999999-abcdefabcdef.note'
        planted.parent.mkdir(parents=True)
        planted.write_bytes(b'x')
        done = self.m1.append('review', 'b', 'item', {'n': 2})
        self.assertEqual(done.returncode, 0, done.stderr)
        _, rows = self.m1.read('review')
        self.assertEqual([r['counter'] for r in rows], [1, 2])
        os.unlink(self.m1.home / '.local/state/agent-notes/counter-review')       # recovery ignores a name no signature backs
        self.assertEqual(self.m1.append('review', 'c', 'item', {'n': 3}).returncode, 0)
        _, rows = self.m1.read('review')
        self.assertEqual([r['counter'] for r in rows], [1, 2, 3])

    def test_a_lost_counter_file_recovers_from_signed_notes_in_the_checkout(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.m1.append('review', 'b', 'item', {'n': 2})
        self.m1.publish_spool()
        for f in self.notes(self.m1):
            os.unlink(f)
        os.unlink(self.m1.home / '.local/state/agent-notes/counter-review')
        self.assertEqual(self.m1.append('review', 'c', 'item', {'n': 3}).returncode, 0)
        _, rows = self.m1.read('review')
        self.assertEqual([r['counter'] for r in rows], [1, 2, 3])

    def test_a_signed_note_with_a_bad_inner_schema_is_skipped_not_fatal(self):
        mod = self.module()
        p = mod.paths()
        store = mod.load_store(p)
        good = {'id': 'x', 'event': 'item', 'payload': {}}
        cases = [('review', dict(good, event='x')), ('review', dict(good, event=[1])), ('review', dict(good, event={'a': 1})),
                 ('handoff', dict(good, event='drop')), ('review', dict(good, payload=[])),
                 ('review', dict(good, id='')), ('review', [1]),
                 ('review', dict(good, payload={'x': '\ud800'}))]
        cases += [('review', good), ('review', dict(good, ref='zz'))]     # an unknown key (an old `ref`) is ignored, not refused
        for n, (area, inner) in enumerate(cases, 1):
            header = json.dumps({'v': 1, 'author': 'm1', 'counter': n, 'ts': 1797000000, 'area': area}, sort_keys=True,
                                separators=(',', ':')).encode()
            ct = mod.encrypt(store['age_recipient'], json.dumps(inner).encode())
            eid = hashlib.sha256(header + b'\0' + ct).hexdigest()[:32]
            rel = f'{area}/{time.strftime("%Y-%m", time.gmtime(1797000000))}/m1-{n:08d}-{eid[:12]}.note'
            sig = mod.sign(p, mod.signed_bytes(store['repo_id'], rel, header, ct))
            self.planted(rel, b'agent-notes 1\n' + header + b'\n' + sig.encode() + b'\n' + ct, self.m1)
        done, rows = self.m1.read('handoff')
        self.assertEqual((done.returncode, rows), (0, []), done.stderr)
        done, rows = self.m1.read('review')       # only the two well-formed notes are readable
        self.assertEqual((done.returncode, [r['id'] for r in rows], [r['counter'] for r in rows]),
                         (0, ['x', 'x'], [len(cases) - 1, len(cases)]), done.stderr)
        self.assertNotIn('Traceback', done.stderr)
        self.assertIn('not readable notes', self.m1.read('review')[0].stderr)

    def test_a_deeply_nested_header_is_skipped_not_fatal(self):
        for n, deep in enumerate((b'[' * 100000 + b']' * 100000, b'[' * 1020 + b']' * 1020), 1):    # over the 1 KB cap; under it
            self.planted(f'review/2026-01/m1-0000000{n}-abcdefabcdef.note', b'agent-notes 1\n' + deep + b'\nc2ln\nct', self.m2)
        done, rows = self.m2.read('review')
        self.assertEqual((done.returncode, rows), (0, []), done.stderr[-200:])
        self.assertIn('2 file(s) in review were not readable notes', done.stderr)
        self.assertNotIn('Traceback', done.stderr)

    def test_read_file_refuses_links_and_fifos(self):
        mod = self.module()
        real = self.base / 'real'
        real.write_bytes(b'abc')
        (self.base / 'link').symlink_to(real)
        os.mkfifo(self.base / 'fifo')
        self.assertEqual(mod.read_file(real, 10), b'abc')
        self.assertEqual(mod.read_file(real, 1), b'ab')
        with self.assertRaises(OSError):
            mod.read_file(self.base / 'link', 10)
        self.assertIsNone(mod.read_file(self.base / 'fifo', 10))

    def test_a_failed_note_write_burns_its_counter_and_reports(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        month_dir = self.notes(self.m1)[0].parent
        os.chmod(month_dir, 0o500)
        try:
            done = self.m1.append('review', 'b', 'item', {'n': 2})
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertNotIn('Traceback', done.stderr)
        finally:
            os.chmod(month_dir, 0o700)
        self.assertEqual(self.m1.append('review', 'c', 'item', {'n': 3}).returncode, 0)
        done, rows = self.m1.read('review')
        self.assertEqual([r['counter'] for r in rows], [1, 3])
        self.assertIn('1 counter(s) missing between 1 and 3', done.stderr)

    def test_status_counts_the_spool_and_the_checkout(self):
        self.m1.append('review', 'item-1', 'item', {'a': 1})
        info = json.loads(self.m1.run('status', '--json').stdout)
        self.assertEqual((info['configured'], info['machine'], info['spooled'], info['notes']), (True, 'm1', 1, 0))
        self.m1.publish_spool()
        info = json.loads(self.m1.run('status', '--json').stdout)
        self.assertEqual((info['spooled'], info['notes']), (0, 1))
        self.assertIn('1 note(s) in the checkout', self.m1.run('status').stdout)


class Memory(NotesCase):
    def setUp(self):
        super().setUp()
        self.projects = self.m1.home / '.claude/projects'
        self.folder = self.projects / '-demo/memory'
        self.folder.mkdir(parents=True)
        self.file = self.folder / 'MEMORY.md'
        self.file.write_bytes(b'first\r\n')
        self.allow = self.m1.config / 'memory-projects.json'
        self.allow.write_text('["-demo"]')

    def collect(self):
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stderr

    def test_changes_removal_and_restore_on_another_machine(self):
        self.collect()
        self.collect()
        self.file.write_text('second')
        self.collect()
        self.assertEqual(self.m2.run('sync').returncode, 0)
        done = self.m2.run('restore', '--area', 'memory')
        self.assertEqual(done.returncode, 0, done.stderr)
        stage = Path(done.stdout.strip())
        self.assertEqual(stage.parent, self.m2.home)
        self.assertEqual(stage.stat().st_mode & 0o777, 0o700)
        restored = stage / 'claude:m1:-demo:MEMORY.md'
        self.assertEqual(restored.read_text(), 'second')
        self.assertEqual(restored.stat().st_mode & 0o777, 0o600)
        self.file.unlink()
        self.collect()
        self.collect()
        rows = self.m1.read('memory')[1]
        self.assertEqual([r['payload'] for r in rows], [{'text': 'first\r\n'}, {'text': 'second'}, {'text': '', 'removed': True}])
        self.assertTrue(all(r['id'] == restored.name for r in rows))
        again = self.m1.run('restore', '--area', 'memory')
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(list(Path(again.stdout.strip()).iterdir()), [])

    def test_a_bad_memory_note_keeps_the_rest_collecting_and_restoring(self):
        (self.folder / 'other.md').write_text('other')
        self.collect()
        notes = [f for f in self.m1.repo.rglob('*.note') if 'memory' in f.parts]
        notes[0].write_text('junk')
        (self.folder / 'new.md').write_text('new')
        (self.folder / 'other.md').unlink()
        self.collect()
        done = self.m1.run('restore', '--area', 'memory')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('were skipped', done.stderr)
        self.assertIn('claude:m1:-demo:new.md', [f.name for f in Path(done.stdout.strip()).iterdir()])
        removed = [r for r in self.m1.read('memory')[1] if r['payload'].get('removed')]
        self.assertEqual(removed, [], 'no deletion is reported while history is incomplete')

    def test_a_full_spool_ends_collection_and_not_the_sync(self):
        mod = self.module()
        with mock.patch.object(mod, 'append', side_effect=mod.NotConfigured('the spool is full')), \
                mock.patch.object(mod.sys, 'stderr', new_callable=io.StringIO) as err:
            mod.collect_memory(mod.paths(), 'm1')
        self.assertIn('the spool is full', err.getvalue())

    def test_an_unlistable_history_directory_prevents_tombstones(self):
        self.collect()
        self.file.write_text('second')
        self.assertEqual(self.m1.append('memory', 'claude:m1:-demo:MEMORY.md', 'update',
                                        {'text': 'second'}).returncode, 0)
        (newer,) = self.notes(self.m1)
        self.file.unlink()
        mod = self.module()
        scandir = os.scandir
        for blocked in (newer.parent.parent, newer.parent):
            with self.subTest(blocked=blocked.name):
                def denied(path):
                    if path == blocked:
                        raise PermissionError('cannot list history directory')
                    return scandir(path)

                with mock.patch.object(mod.os, 'scandir', denied), mock.patch.object(mod, 'save_memory') as save, \
                        mock.patch.object(mod.sys, 'stderr', new_callable=io.StringIO) as err:
                    mod.collect_memory(mod.paths(), 'm1')
                save.assert_not_called()
                self.assertIn('cannot list history directory', err.getvalue())

    def test_a_folder_that_differs_only_in_case_is_not_the_listed_one(self):
        mod = self.module()
        self.folder.parent.rename(self.projects / '-Demo')
        with mod.memory_directory('-demo') as (_, names):
            self.assertEqual(names, {})

    def test_a_case_only_rename_during_open_skips_the_old_name(self):
        mod = self.module()
        opened = os.open
        for original in (self.file, self.folder.parent):
            with self.subTest(name=original.name):
                renamed = original.with_name(original.name.swapcase())

                def folding(path, flags, *, dir_fd=None):
                    if path == original.name and dir_fd is not None:
                        original.rename(renamed)
                        path = renamed.name  # a case-insensitive lookup still opens the same inode
                    return opened(path, flags, dir_fd=dir_fd)

                with mock.patch.object(mod.os, 'open', folding), mock.patch.object(mod, 'save_memory') as save, \
                        mock.patch.object(mod.sys, 'stderr', new_callable=io.StringIO):
                    mod.collect_projects('m1', ['-demo'], {'claude:m1:-demo:MEMORY.md': {'text': 'old'}}, True)
                renamed.rename(original)
                save.assert_not_called()

    def test_a_mount_point_in_the_memory_path_is_accepted(self):
        mod = self.module()
        mount = self.folder.parent.stat()
        real_stat, real_fstat = os.stat, os.fstat

        def mounted(info):
            # The parent listing still gives the covered directory's inode.
            if os.path.samestat(info, mount):
                return os.stat_result((info.st_mode, info.st_ino + 1, info.st_dev + 1, *info[3:]))
            return info

        with mock.patch.object(mod.os, 'stat', lambda *a, **kw: mounted(real_stat(*a, **kw))), \
                mock.patch.object(mod.os, 'fstat', lambda fd: mounted(real_fstat(fd))), \
                mock.patch.object(mod, 'save_memory') as save:
            mod.collect_projects('m1', ['-demo'], {}, True)
        save.assert_called_once_with('claude:m1:-demo:MEMORY.md', {'text': 'first\r\n'}, None)

    def test_memory_ignores_a_different_object_opened_for_a_listed_name(self):
        mod = self.module()
        replacement = self.base / '-Demo'
        (replacement / 'memory').mkdir(parents=True)
        other_file = replacement / 'memory.md'
        other_file.write_text('replacement')
        (replacement / 'memory' / self.file.name).write_text('replacement folder')
        opened = os.open
        for name, other in (('-demo', replacement), (self.file.name, other_file)):
            with self.subTest(name=name):
                def replaced(path, flags, *, dir_fd=None):
                    if path == name and dir_fd is not None:
                        return opened(other, flags)
                    return opened(path, flags, dir_fd=dir_fd)

                with mock.patch.object(mod.os, 'open', replaced), mock.patch.object(mod, 'save_memory') as save, \
                        mock.patch.object(mod.sys, 'stderr', new_callable=io.StringIO):
                    mod.collect_memory(mod.paths(), 'm1')
                save.assert_not_called()

    def test_an_id_under_another_author_does_not_hide_the_file(self):
        self.collect()
        self.assertEqual(self.m2.append('memory', 'claude:m1:-demo:MEMORY.md', 'update', {'text': 'not m1'}).returncode, 0)
        self.assertEqual(self.m2.run('sync').returncode, 0)
        done = self.m2.run('restore', '--area', 'memory')
        self.assertEqual((Path(done.stdout.strip()) / 'claude:m1:-demo:MEMORY.md').read_bytes(), b'first\r\n')

    def test_restore_keeps_both_names_on_a_case_folding_volume(self):
        mod = self.module()
        rows = [{'id': f'claude:m1:-demo:{name}', 'payload': {'text': name}} for name in ('a.md', 'A.md')]
        opened = os.open

        def folding(path, flags, *args, **kwargs):
            return opened(path.lower() if flags & os.O_CREAT else path, flags, *args, **kwargs)

        with mock.patch.object(mod, 'latest_memory', return_value=(rows, True)), mock.patch.object(mod.os, 'open', folding), \
                mock.patch.object(mod.sys, 'stdout', new_callable=io.StringIO) as out:
            mod.restore_memory()
        self.assertEqual(sorted(f.read_text() for f in Path(out.getvalue().strip()).iterdir()), ['A.md', 'a.md'])

    def test_opt_in_only_no_links_or_profile_overrides(self):
        self.allow.unlink()
        self.collect()
        for value in ('[]', 'bad', '"-demo"', '["-demo", "../other"]'):
            self.allow.write_text(value)
            self.collect()
        self.assertEqual(self.m1.read('memory')[1], [])
        work = self.m1.home / '.claude-work'
        other = work / 'projects/-demo/memory'
        other.mkdir(parents=True)
        (other / 'work.md').write_text('private')
        self.m1.env['CLAUDE_CONFIG_DIR'] = str(work)
        (self.projects / '-link').symlink_to(other.parent)
        (self.folder / 'linked.md').symlink_to(other / 'work.md')
        (self.folder / 'extra.txt').write_text('ignored')
        unlisted = self.projects / '-other/memory'
        unlisted.mkdir(parents=True)
        (unlisted / 'file.md').write_text('private')
        self.allow.write_text('["-demo", "-link"]')
        self.collect()
        self.allow.write_text('[]')
        self.file.unlink()
        self.collect()
        self.assertEqual([r['payload'] for r in self.m1.read('memory')[1]], [{'text': 'first\r\n'}])

    def test_quick_sync_skips_memory_and_a_linked_personal_home_is_never_opened(self):
        self.assertEqual(self.m1.run('sync', '--quick').returncode, 0)
        personal = self.m1.home / '.claude'
        work = self.m1.home / '.claude-work'
        personal.rename(work)
        personal.symlink_to(work)
        self.collect()
        self.assertEqual(self.m1.read('memory')[1], [])

    def test_refused_by_name_only_and_no_false_deletion(self):
        self.collect()
        self.file.write_text('password: private-value')
        (self.folder / 'good.md').write_text('safe')
        err = self.collect()
        self.assertIn('MEMORY.md', err)
        self.assertNotIn('private-value', err)
        self.assertEqual(len(self.m1.read('memory')[1]), 2)

    def test_restore_checks_every_component_and_author(self):
        for item in ('claude:m1:..:bad.md', 'claude:m1:demo:..', 'claude:m2:demo:other.md', 'claude:m1:demo:name:bad.md'):
            self.assertEqual(self.m1.append('memory', item, 'update', {'text': 'bad'}).returncode, 0)
        self.assertEqual(self.m1.append('memory', 'claude:m1:demo:ok.md', 'update', {'text': 'good'}).returncode, 0)
        done = self.m1.run('restore', '--area', 'memory')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([f.name for f in Path(done.stdout.strip()).iterdir()], ['claude:m1:demo:ok.md'])
        self.assertEqual(self.file.read_bytes(), b'first\r\n')


class Sync(NotesCase):
    def head(self, repo):
        return sh(['git', '--git-dir' if repo == self.bare else '-C', str(repo), 'rev-parse', 'main']).stdout.decode().strip()

    def sync(self, m, *extra):
        return m.run('sync', *extra)

    def test_a_note_travels_from_one_machine_to_the_other(self):
        self.m1.append('review', 'item-1', 'item', {'title': 'hello'})
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.notes(self.m1), [])
        self.assertEqual(self.head(self.bare), self.head(self.m1.repo))
        self.assertEqual(self.sync(self.m2).returncode, 0)
        _, rows = self.m2.read('review')
        self.assertEqual([r['payload'] for r in rows], [{'title': 'hello'}])
        log = sh(['git', '--git-dir', str(self.bare), 'log', '-1', '--format=%s%n%b', 'main']).stdout.decode()
        self.assertTrue(log.startswith('note: review'), log)
        self.assertIn('Signed-off-by:', log)

    def test_sync_commits_only_notes_and_leaves_unrelated_staging_local(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        (self.m1.repo / 'staged.txt').write_text('unrelated')
        self.m1.git('add', 'staged.txt')
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 0, done.stderr)
        tree = sh(['git', '--git-dir', str(self.bare), 'ls-tree', '-r', '--name-only', 'main']).stdout
        self.assertNotIn(b'staged.txt', tree)
        self.assertEqual(self.m1.git('diff', '--cached', '--name-only').stdout, b'staged.txt\n')
        self.assertIn(b'.note', tree)

    def test_rollback_immediately_after_a_push_is_refused(self):
        old = self.head(self.bare)
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.assertEqual(self.sync(self.m1).returncode, 0)
        sh(['git', '--git-dir', str(self.bare), 'update-ref', 'refs/heads/main', old])
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn('rollback suspected', done.stderr)
        self.assertEqual(self.head(self.bare), old)

    def test_both_machines_write_and_converge(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.m2.append('review', 'b', 'item', {'n': 2})
        self.m2.append('handoff', 'm2 s', 'item', {'n': 3})
        for m in (self.m1, self.m2, self.m1):
            self.assertEqual(self.sync(m).returncode, 0)
        for m in (self.m1, self.m2):
            _, rows = m.read('review')
            self.assertEqual(sorted(r['id'] for r in rows), ['a', 'b'])
            self.assertEqual(len(m.read('handoff')[1]), 1)
        self.assertEqual(self.head(self.m1.repo), self.head(self.m2.repo))

    def test_a_push_that_loses_the_race_is_fetched_and_tried_again(self):
        hook = self.bare / 'hooks' / 'pre-receive'
        flag = self.base / 'rejected-once'
        hook.write_text(f'#!/bin/sh\nif [ ! -e {flag} ]; then : > {flag}; echo "rejected: fetch first" >&2; exit 1; fi\nexit 0\n')
        os.chmod(hook, 0o755)
        self.m1.append('review', 'a', 'item', {'n': 1})
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(flag.exists())
        self.assertEqual(self.head(self.bare), self.head(self.m1.repo))

    def test_two_syncs_at_once_do_not_clash(self):
        for n in range(3):
            self.m1.append('review', f'a{n}', 'item', {'n': n})
        procs = [subprocess.Popen(['python3', '-BI', str(SCRIPT), 'sync'], env=self.m1.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) for _ in range(2)]
        for proc in procs:
            _, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self.sync(self.m2).returncode, 0)
        self.assertEqual(len(self.m2.read('review')[1]), 3)
        self.assertEqual(self.m1.read('review')[0].stderr, '')

    def test_a_stray_temporary_file_from_a_killed_run_blocks_nothing(self):
        state = self.m1.home / '.local/state/agent-notes'
        state.mkdir(parents=True, mode=0o700, exist_ok=True)
        (state / '.accepted.tmp').write_text('left behind by a killed run')
        self.m1.append('review', 'a', 'item', {'n': 1})
        spool_dir = next(self.m1.spool.rglob('*.note')).parent
        for number in range(1, 4):
            (spool_dir / f'.m1-{number:08d}-aaaaaaaaaaaa.note.tmp').write_text('stray')
        self.m1.append('review', 'b', 'item', {'n': 2})
        for number in range(2):
            self.assertEqual(self.sync(self.m1).returncode, 0)
            self.m1.append('review', f'c{number}', 'item', {'n': 3})
        self.assertEqual(self.sync(self.m1).returncode, 0)
        self.assertEqual(sorted(r['id'] for r in self.m1.read('review')[1]), ['a', 'b', 'c0', 'c1'])

    def test_a_rolled_back_remote_is_refused_and_nothing_is_lost(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.sync(self.m1)
        old = self.head(self.bare)
        self.m2.append('review', 'b', 'item', {'n': 2})
        self.sync(self.m2)
        self.assertEqual(self.sync(self.m1).returncode, 0)          # m1 accepts the newer commit
        sh(['git', '--git-dir', str(self.bare), 'update-ref', 'refs/heads/main', old])
        self.m1.append('review', 'c', 'item', {'n': 3})
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn('rollback suspected', done.stderr)
        self.assertEqual(sorted(r['id'] for r in self.m1.read('review')[1]), ['a', 'b', 'c'])
        self.assertIn('refused', self.m1.run('status', '--json').stdout)
        self.assertEqual(self.head(self.bare), old)

    def test_a_changed_store_yml_upstream_is_refused(self):
        self.sync(self.m1)
        store = self.m2.repo / 'store.yml'
        store.write_text(store.read_text().replace(self.recipient, 'age1' + 'q' * 58))
        self.m2.git('commit', '-q', '-a', '-m', 'swap the key')
        self.m2.git('push', '-q', 'origin', 'HEAD:main')
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn('differs', done.stderr)
        self.assertIn(self.recipient, (self.m1.repo / 'store.yml').read_text())

    def test_a_note_changed_or_removed_upstream_is_refused(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.sync(self.m1)
        self.sync(self.m2)
        (note,) = list((self.m2.repo / 'review').rglob('*.note'))
        note.write_bytes(note.read_bytes() + b'x')
        self.m2.git('commit', '-q', '-a', '-m', 'edit')
        self.m2.git('push', '-q', 'origin', 'HEAD:main')
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn('changed or removed an existing note', done.stderr)
        self.assertEqual(self.m1.read('review')[1][0]['payload'], {'n': 1})

    def test_attribute_and_module_files_from_the_remote_are_refused(self):
        self.sync(self.m1)
        (self.m2.repo / '.gitattributes').write_text('* filter=x\n')
        self.m2.git('add', '.gitattributes')
        self.m2.git('commit', '-q', '-m', 'attrs')
        self.m2.git('push', '-q', 'origin', 'HEAD:main')
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertFalse((self.m1.repo / '.gitattributes').exists())

    def push_from_m2(self, relpath, data=None, link=None, message='x'):
        dest = self.m2.repo / relpath
        dest.parent.mkdir(parents=True, exist_ok=True)
        if link:
            os.symlink(link, dest)
        else:
            dest.write_bytes(data)
        self.m2.git('add', '-A')
        self.m2.git('commit', '-q', '-m', message)
        self.m2.git('push', '-q', 'origin', 'HEAD:main')

    def test_only_new_notes_in_the_right_place_may_arrive(self):
        self.sync(self.m1)
        shutil.rmtree(self.m2.repo / '.git' / 'refs' / 'remotes', ignore_errors=True)
        for rel, kw in (('review/.gitattributes', {'data': b'*.note text eol=crlf\n'}),
                        ('review/2027-01', {'link': str(self.base)}),
                        ('review/2027-02/readme.txt', {'data': b'hi'}),
                        ('elsewhere/2027-02/m2-00000001-0123456789ab.note', {'data': b'x'}),
                        ('review/2027-13/m2-00000001-0123456789ab.note', {'data': b'x'}),
                        ('review/2027-02/m2-00000001-0123456789ab.note', {'link': 'store.yml'})):
            with self.subTest(rel=rel):
                self.m2.git('reset', '-q', '--hard', 'origin/main')
                self.push_from_m2(rel, **kw)
                done = self.sync(self.m1)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn('other than a new note', done.stderr)
                self.assertFalse(os.path.lexists(self.m1.repo / rel))
                sh(['git', '--git-dir', str(self.bare), 'update-ref', 'refs/heads/main', self.head(self.m1.repo)])
                self.m2.git('fetch', '-q', 'origin')
                self.m2.git('reset', '-q', '--hard', 'origin/main')

    def test_a_good_note_arrives_even_when_it_is_the_only_change(self):
        self.m2.append('review', 'b', 'item', {'n': 2})
        self.assertEqual(self.sync(self.m2).returncode, 0)
        self.assertEqual(self.sync(self.m1).returncode, 0)
        self.assertEqual(len(self.m1.read('review')[1]), 1)

    def test_a_malformed_remote_store_yml_is_a_refusal_not_a_crash(self):
        self.sync(self.m1)
        self.push_from_m2('store.yml', data=b'not: [valid\n')
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'refused')

    def test_a_note_never_leaves_the_spool_before_it_is_committed(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        (self.m1.repo / '.git' / 'index.lock').write_text('')
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(len(self.notes(self.m1)), 1, 'the spool copy stays')
        os.unlink(self.m1.repo / '.git' / 'index.lock')
        self.assertEqual(self.sync(self.m1).returncode, 0)
        self.assertEqual(self.notes(self.m1), [])
        self.assertEqual(self.head(self.bare), self.head(self.m1.repo))

    def test_a_crash_between_commit_and_spool_cleanup_is_repaired(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        (note,) = self.notes(self.m1)
        rel = note.relative_to(self.m1.spool)
        (self.m1.repo / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(note, self.m1.repo / rel)                       # as if a run died after the copy and the commit
        self.m1.git('add', '-A')
        self.m1.git('commit', '-q', '-m', 'note: review')
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.notes(self.m1), [])
        self.assertEqual(self.head(self.bare), self.head(self.m1.repo))

    def test_a_link_where_a_month_directory_belongs_keeps_the_note_in_the_spool(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        (note,) = self.notes(self.m1)
        month = self.m1.repo / note.relative_to(self.m1.spool).parent
        month.parent.mkdir(parents=True, exist_ok=True)
        outside = self.base / 'outside'
        outside.mkdir()
        os.symlink(outside, month)
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 2, done.stderr)     # the sync reports it: the note is stranded
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.notes(self.m1), [note])

    def fake_ssh(self, message):
        bindir = self.base / 'bin'
        bindir.mkdir(exist_ok=True)
        calls = self.base / 'ssh-calls'
        script = bindir / 'ssh'
        script.write_text(f'#!/bin/sh\necho x >> {calls}\necho "{message}" >&2\nexit 255\n')
        os.chmod(script, 0o755)
        self.m1.env['PATH'] = f'{bindir}:{self.m1.env["PATH"]}'
        self.m1.git('remote', 'set-url', 'origin', 'ssh://git@example.invalid/store.git')
        return calls

    def test_a_refused_login_keeps_the_notes_and_backs_off(self):
        calls = self.fake_ssh('git@example.invalid: Permission denied (publickey).')
        self.m1.append('review', 'a', 'item', {'n': 1})
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 5, done.stderr)
        self.assertEqual(self.notes(self.m1), [])                               # the note is in the checkout, committed
        self.assertEqual(len(self.m1.read('review')[1]), 1)
        status = json.loads(self.m1.run('status', '--json').stdout)
        self.assertEqual(status['remote'], 'auth')
        tried = calls.read_text().count('x')
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 5)
        self.assertEqual(calls.read_text().count('x'), tried, 'the hourly back-off must not call the remote again')

    def test_an_unreachable_remote_is_offline_and_retried_next_time(self):
        calls = self.fake_ssh('ssh: Could not resolve hostname example.invalid')
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.assertEqual(self.sync(self.m1).returncode, 5)
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'offline')
        tried = calls.read_text().count('x')
        self.assertEqual(self.sync(self.m1).returncode, 5)
        self.assertGreater(calls.read_text().count('x'), tried)
        self.m1.git('remote', 'set-url', 'origin', str(self.bare))                 # back online: the pending note goes out
        self.assertEqual(self.sync(self.m1).returncode, 0)
        self.assertEqual(self.head(self.bare), self.head(self.m1.repo))
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'ok')

    def test_no_checkout_is_not_configured(self):
        shutil.rmtree(self.m1.repo / '.git')
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 4)
        self.assertIn('no checkout', done.stderr)

    def test_other_authors_spool_files_stay_and_users_git_config_and_hooks_are_ignored(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.m2.append('review', 'b', 'item', {'n': 2})
        (other,) = self.notes(self.m2)
        stray = self.m1.spool / other.relative_to(self.m2.spool)
        stray.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(other, stray)
        marker = self.base / 'hook-ran'
        hook = self.m1.repo / '.git' / 'hooks' / 'pre-commit'
        hook.write_text(f'#!/bin/sh\n: > {marker}\nexit 1\n')
        os.chmod(hook, 0o755)
        (self.m1.home / '.gitconfig').write_text('[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /bin/false\n')
        done = self.sync(self.m1)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual([f for f in self.notes(self.m1)], [stray])

    def test_an_append_starts_one_quick_sync_and_a_second_inside_the_window_waits(self):
        env = dict(self.m1.env)
        del env['AGENT_NOTES_NO_AUTOSYNC']
        self.m1.env = env
        self.m1.append('review', 'a', 'item', {'n': 1})
        end = time.time() + 60
        while time.time() < end and self.head(self.bare) == self.head(self.m2.repo):
            time.sleep(0.5)
        self.assertNotEqual(self.head(self.bare), self.head(self.m2.repo))
        self.assertEqual(self.notes(self.m1), [])
        self.m1.append('review', 'b', 'item', {'n': 2})
        time.sleep(2)
        self.assertEqual(len(self.notes(self.m1)), 1, 'inside the debounce window the note waits for the timer')
        self.assertEqual(self.sync(self.m1, '--quick').returncode, 0)
        self.assertEqual(len(self.notes(self.m1)), 1)
        self.assertEqual(self.sync(self.m1).returncode, 0)
        self.assertEqual(self.notes(self.m1), [])


class CrashAndJunk(NotesCase):
    """What a second reviewer's attack found: stale git locks, stranded notes, a wrong counter file, planted junk, controls."""

    def counter_file(self, m, area='review'):
        return m.home / '.local/state/agent-notes' / f'counter-{area}'

    def test_a_stale_git_lock_is_cleared_and_the_sync_goes_through(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        for rel in ('index.lock', 'refs/heads/main.lock'):
            lock = self.m1.repo / '.git' / rel
            lock.write_text('')
            os.utime(lock, (time.time() - 3600, time.time() - 3600))
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.notes(self.m1), [])
        self.assertFalse((self.m1.repo / '.git' / 'index.lock').exists())

    def test_a_fresh_git_lock_is_left_alone_and_the_failure_shows_in_status(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        (self.m1.repo / '.git' / 'index.lock').write_text('')
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertTrue((self.m1.repo / '.git' / 'index.lock').exists())
        self.assertEqual(len(self.notes(self.m1)), 1, 'the note stays in the spool')
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'broken')

    def test_a_note_stranded_by_a_linked_month_directory_is_reported_not_ok(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        month = self.notes(self.m1)[0].parent.name
        (self.m1.repo / 'review').mkdir(exist_ok=True)
        (self.m1.repo / 'review' / month).symlink_to(self.base)
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn('stay in the spool', done.stderr)
        self.assertEqual(len(self.notes(self.m1)), 1)
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'stuck')

    def test_a_rolled_back_counter_file_does_not_reuse_a_number(self):
        for n in range(3):
            self.m1.append('review', f'a{n}', 'item', {'n': n})
        self.assertEqual(self.m1.run('sync').returncode, 0)
        self.counter_file(self.m1).write_text('1\n')     # restored from an old backup
        self.m1.append('review', 'late', 'item', {'n': 9})
        done, rows = self.m1.read('review')
        self.assertEqual(sorted(r['counter'] for r in rows), [1, 2, 3, 4], done.stderr)
        self.assertEqual(self.counter_file(self.m1).read_text().strip(), '4')

    def test_a_rolled_back_counter_file_beside_spooled_notes_does_not_reuse_a_number(self):
        for n in range(3):
            self.m1.append('review', f'a{n}', 'item', {'n': n})
        self.counter_file(self.m1).write_text('1\n')
        self.m1.append('review', 'late', 'item', {'n': 9})
        _, rows = self.m1.read('review')
        self.assertEqual(sorted(r['counter'] for r in rows), [1, 2, 3, 4])

    def test_a_damaged_counter_file_is_rebuilt_from_the_notes(self):
        for n in range(2):
            self.m1.append('review', f'a{n}', 'item', {'n': n})
        for bad in ('-5\n', '', 'x\n', '99999999999999999999\n'):
            self.counter_file(self.m1).write_text(bad)
            self.m1.append('review', 'again', 'item', {'bad': bad.strip() or 'empty'})
        _, rows = self.m1.read('review')
        self.assertEqual(sorted(r['counter'] for r in rows), [1, 2, 3, 4, 5, 6])
        self.assertEqual(len(self.notes(self.m1)), 6)

    def test_counter_recovery_refuses_unreadable_directories_and_notes(self):
        self.assertEqual(self.m1.append('review', 'a', 'item', {'n': 1}).returncode, 0)
        (note,) = self.notes(self.m1)
        (self.m1.spool.parent / 'counter-review').unlink()
        mod = self.module()
        for function, blocked in (('scandir', note.parent.parent), ('scandir', note.parent), ('read_file', note)):
            with self.subTest(function=function, blocked=blocked):
                owner = mod.os if function == 'scandir' else mod
                original = getattr(owner, function)

                def denied(path, *args, **kwargs):
                    if path == blocked:
                        raise PermissionError(13, 'permission denied', str(path))
                    return original(path, *args, **kwargs)

                with mock.patch.object(owner, function, denied):
                    with self.assertRaisesRegex(mod.Broken, 'counter recovery.*permission denied'):
                        mod.last_counter(mod.paths(), self.m1.name, 'review', mod.load_store(mod.paths()))

    def test_a_planted_spool_name_does_not_move_the_counter(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        real = self.notes(self.m1)[0]
        (real.parent / 'm1-00000092-aaaaaaaaaaaa.note').write_bytes(b'junk')
        self.counter_file(self.m1).unlink()
        self.m1.append('review', 'b', 'item', {'n': 2})
        _, rows = self.m1.read('review')
        self.assertEqual(sorted(r['counter'] for r in rows), [1, 2])

    def test_junk_with_valid_names_costs_one_signature_check_each_ever(self):
        mod = self.module()
        p = mod.paths()
        calls = []
        real_run = mod.run

        def counting(cmd, data=b''):
            if cmd[0] == 'ssh-keygen' and cmd[2] == 'verify' and data != mod.CONTROL_DATA:   # the known-good check is not a note
                calls.append(1)
            return real_run(cmd, data)
        mod.run = counting
        sig = mod.sign(p, b'something else')
        for _ in range(2):
            for n in range(20):
                self.assertFalse(mod.verify(p, sig, f'other {n}'.encode()))
        self.assertEqual(len(calls), 20, 'the second pass is answered from the cache')
        mod.flush_verified()
        cache = self.m1.home / '.local/state/agent-notes/verified.json'
        self.assertEqual(oct(cache.stat().st_mode & 0o777), '0o600')
        mod._verified.clear()                      # a new process reads the file
        self.assertFalse(mod.verify(p, sig, b'other 3'))
        self.assertEqual(len(calls), 20)
        self.assertTrue(mod.verify(p, sig, b'something else'))
        self.assertEqual(len(calls), 21)

    def test_a_changed_signer_file_does_not_reuse_cached_answers(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.assertEqual(len(self.m1.read('review')[1]), 1)
        self.trust(Path(f'{self.keygen("other")}.pub').read_text().split()[1])
        done, rows = self.m1.read('review')
        self.assertEqual(rows, [], 'with another signer key the note no longer verifies')
        self.assertIn('failed verification', done.stderr)

    def test_control_and_direction_characters_are_refused(self):
        for text in ('a\u009bb', 'a\u202eb', 'a\x1bb', 'a\u2066b', 'a\x7fb', 'a\u200fb', 'a\u061cb', 'a\u2028b'):
            done = self.m1.append('review', 'c', 'item', {'t': text})
            self.assertEqual(done.returncode, 3, (text, done.stderr))
            done = self.m1.append('review', 'c', 'item', {text: 1})
            self.assertEqual(done.returncode, 3, (text, done.stderr))
        self.assertEqual(self.m1.append('review', 'ok', 'item', {'t': 'tab\tand\nnewline and \u00e9'}).returncode, 0)
        _, rows = self.m1.read('review')
        self.assertEqual(rows[0]['payload']['t'], 'tab\tand\nnewline and \u00e9')

    def test_read_prints_ascii_only(self):
        self.m1.append('review', 'u', 'item', {'t': 'caf\u00e9 \u2713'})
        raw = self.m1.run('read', '--area', 'review', '--json').stdout
        raw.encode('ascii')
        self.assertEqual(json.loads(raw)['payload']['t'], 'caf\u00e9 \u2713')

    def test_check_refuses_keys_others_can_read(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        for name in ('identity.age', 'signer_ed25519'):
            path = self.m1.config / name
            os.chmod(path, 0o644)
            done = self.m1.run('check')
            self.assertEqual(done.returncode, 2, (name, done.stdout))
            self.assertIn(name, done.stdout)
            os.chmod(path, 0o600)
        (self.m1.config / 'deploy_key').write_text('key')
        os.chmod(self.m1.config / 'deploy_key', 0o644)
        self.assertEqual(self.m1.run('check').returncode, 2)


    # ---- round 1 review of the fixes: counter recovery, cache, locks, health, batches

    def forged(self, m, counter):
        """A parseable note of m with its header counter changed: the name and header agree, the signature does not."""
        real = self.notes(m)[0]
        blob = real.read_bytes()
        magic = b'agent-notes 1\n'
        header, rest = blob[len(magic):].split(b'\n', 1)
        fields = json.loads(header)
        fields['counter'] = counter
        return magic + json.dumps(fields, sort_keys=True).encode() + b'\n' + rest

    def test_a_counter_file_that_is_too_big_or_not_text_is_not_trusted(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        for bad in (b'100000000\n', b'\xff\xfe\x00', b'\xc3\x28'):
            self.counter_file(self.m1).write_bytes(bad)
            done = self.m1.append('review', 'again', 'item', {'bad': bad.hex()})
            self.assertEqual(done.returncode, 0, (bad, done.stderr))
        _, rows = self.m1.read('review')
        self.assertEqual(sorted(r['counter'] for r in rows), [1, 2, 3, 4])

    def test_future_month_folders_do_not_hide_a_rolled_back_counter(self):
        for n in range(3):
            self.m1.append('review', f'a{n}', 'item', {'n': n})
        self.assertEqual(self.m1.run('sync').returncode, 0)
        blob = b'junk'
        for month in ('9999-11', '9999-12'):
            self.planted(f'review/{month}/m2-00000001-aaaaaaaaaaaa.note', blob, self.m1)
        self.counter_file(self.m1).write_text('1\n')
        self.m1.append('review', 'late', 'item', {'n': 9})
        _, rows = self.m1.read('review')
        self.assertEqual(sorted(r['counter'] for r in rows if r['author'] == 'm1'), [1, 2, 3, 4])

    def test_junk_with_high_counters_does_not_defeat_counter_recovery(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        month = self.notes(self.m1)[0].parent.name
        for n in range(40):
            self.planted(f'review/{month}/m1-{99999000 + n:08d}-{n:012x}.note', b'junk', self.m1)
        self.counter_file(self.m1).unlink()
        self.assertEqual(self.m1.append('review', 'b', 'item', {'n': 2}).returncode, 0)
        _, rows = self.m1.read('review')
        self.assertEqual(sorted(r['counter'] for r in rows), [1, 2])

    def test_counter_recovery_that_runs_out_of_checks_says_so_and_goes_on_next_time(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        month = self.notes(self.m1)[0].parent.name
        for n in range(5):
            self.planted(f'review/{month}/m1-{1000 + n:08d}-{n:012x}.note', self.forged(self.m1, 1000 + n), self.m1)
        mod = self.module()
        mod.RECOVERY_VERIFIES = 3
        p = mod.paths()
        store, mid = mod.need_setup(p)
        self.counter_file(self.m1).unlink()
        with self.assertRaises(mod.Broken) as raised:
            mod.last_counter(p, mid, 'review', store)
        self.assertIn('counter recovery', str(raised.exception))
        self.assertEqual(mod.last_counter(p, mid, 'review', store), 1, 'the three answers are kept, so the next run finishes')

    def test_notes_signed_by_another_key_are_remembered_so_recovery_goes_on(self):
        self.rekey(self.m1)
        for n in range(5):
            self.m1.append('review', f'o{n}', 'item', {'n': n})
        mod = self.module()
        mod.RECOVERY_VERIFIES = 3
        p = mod.paths()
        store, mid = mod.need_setup(p)
        self.counter_file(self.m1).unlink()
        with self.assertRaises(mod.Broken):
            mod.last_counter(p, mid, 'review', store)
        self.assertEqual(mod.last_counter(p, mid, 'review', store), 0, 'none of them verifies; the first three were remembered')

    def test_a_forged_signature_naming_a_tool_error_is_still_a_remembered_no(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        mod = self.module()
        p = mod.paths()
        store, mid = mod.need_setup(p)
        self.counter_file(self.m1).unlink()
        real_run = mod.run

        def forged(cmd, data=b''):       # the signature's own text chooses what ssh-keygen prints on stderr
            if cmd[0] == 'ssh-keygen' and cmd[2] == 'verify' and data != mod.CONTROL_DATA:
                return subprocess.CompletedProcess(
                    cmd, 255, b'Could not verify signature.\n', b'sshsig_check_hashalg: unsupported hash algorithm "Out of memory"\n')
            return real_run(cmd, data)
        mod.run = forged
        self.assertEqual(mod.last_counter(p, mid, 'review', store), 0, 'the known-good check passes, so this is a plain no')
        self.assertTrue(mod.tool_is_healthy())

    def test_a_health_record_never_follows_a_planted_link(self):
        mod = self.module()
        p = mod.paths()
        p['state'].mkdir(parents=True, mode=0o700)
        target = self.base / 'elsewhere'
        target.write_text('keep')
        (p['state'] / 'remote-health.json').symlink_to(target)
        mod.write_health(p, 'ok')
        self.assertEqual(target.read_text(), 'keep')
        self.assertEqual(json.loads((p['state'] / 'remote-health.json').read_text())['state'], 'ok')
        self.assertFalse((p['state'] / 'remote-health.json').is_symlink())

    def test_a_machine_file_that_is_not_utf8_is_named_not_a_traceback(self):
        (self.m1.config / 'machine').write_bytes(b'\xff\n')
        done = self.m1.run('check')
        self.assertNotIn('Traceback', done.stderr)
        self.assertNotEqual(done.returncode, 1, done.stderr)    # 1 means "not configured" for check

    def test_recovery_stops_when_ssh_keygen_gives_no_clear_answer(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        mod = self.module()
        p = mod.paths()
        store, mid = mod.need_setup(p)
        self.counter_file(self.m1).unlink()
        real_run = mod.run

        def failing(cmd, data=b''):
            if cmd[0] == 'ssh-keygen' and cmd[2] == 'verify':
                return subprocess.CompletedProcess(cmd, 255, b'', b'Out of memory\n')
            return real_run(cmd, data)
        mod.run = failing
        with self.assertRaises(mod.Broken) as raised:
            mod.last_counter(p, mid, 'review', store)
        self.assertIn('no clear answer', str(raised.exception))
        mod.run = real_run
        self.assertEqual(mod.last_counter(p, mid, 'review', store), 1)

    def test_the_check_runs_against_a_copy_of_the_signer_bytes_the_hash_covers(self):
        mod = self.module()
        p = mod.paths()
        sig = mod.sign(p, b'data')
        seen = []
        real_run = mod.run

        def spy(cmd, data=b''):
            if cmd[0] == 'ssh-keygen' and cmd[2] == 'verify':
                seen.append(cmd[cmd.index('-f') + 1])
            return real_run(cmd, data)
        mod.run = spy
        self.assertTrue(mod.verify(p, sig, b'data'))
        self.assertNotEqual(seen[0], str(p['config'] / 'allowed_signers'))

    def test_the_cache_drops_its_older_half_past_the_cap_not_everything(self):
        mod = self.module()
        p = mod.paths()
        mod.VERIFIED_CAP = 10
        path, cache = mod.verify_cache(p)
        for n in range(15):
            cache[f'{n:064x}'] = False
        mod._verified_dirty.add(path)
        mod.flush_verified()
        saved = json.loads(path.read_text())
        self.assertEqual(sorted(saved), [f'{n:064x}' for n in range(10, 15)])

    def test_a_tool_failure_is_not_remembered_as_a_bad_signature(self):
        mod = self.module()
        p = mod.paths()
        sig = mod.sign(p, b'data')
        real_run = mod.run

        def failing(cmd, data=b''):
            if cmd[0] == 'ssh-keygen' and cmd[2] == 'verify':
                return subprocess.CompletedProcess(cmd, 255, b'', b'Unable to open allowed keys file\nCould not verify signature.\n')
            return real_run(cmd, data)
        mod.run = failing
        self.assertFalse(mod.verify(p, sig, b'data'))
        mod.run = real_run
        self.assertTrue(mod.verify(p, sig, b'data'), 'the failed run left no "no" behind')

    def test_the_cache_is_ignored_when_others_can_write_it_and_only_true_counts(self):
        mod = self.module()
        p = mod.paths()
        sig = mod.sign(p, b'data')
        self.assertFalse(mod.verify(p, sig, b'forged'))
        mod.flush_verified()
        cache = self.m1.home / '.local/state/agent-notes/verified.json'
        forged = {k: True for k in json.loads(cache.read_text())}
        cache.write_text(json.dumps(forged))
        os.chmod(cache, 0o666)
        mod._verified.clear()
        self.assertFalse(mod.verify(p, sig, b'forged'), 'a world-writable cache is not believed')
        os.chmod(cache, 0o600)
        os.chmod(cache.parent, 0o777)
        mod._verified.clear()
        self.assertFalse(mod.verify(p, sig, b'forged'), 'a cache in a folder others can write is not believed')
        os.chmod(cache.parent, 0o700)
        mod._verified.clear()
        self.assertTrue(mod.verify(p, sig, b'forged'), 'a private cache is (the user can already change allowed_signers)')
        cache.write_text(json.dumps({k: 'false' for k in forged}))
        mod._verified.clear()
        self.assertFalse(mod.verify(p, sig, b'forged'), 'only the value true counts')

    def test_flushes_from_two_processes_are_merged(self):
        mod = self.module()
        p = mod.paths()
        sig = mod.sign(p, b'data')
        self.assertFalse(mod.verify(p, sig, b'one'))
        mod.flush_verified()
        mod._verified.clear()
        self.assertFalse(mod.verify(p, sig, b'two'))     # loads the saved file, adds a key
        cache = self.m1.home / '.local/state/agent-notes/verified.json'
        other = json.loads(cache.read_text())
        other['0' * 64] = True                           # another process saved meanwhile
        cache.write_text(json.dumps(other))
        mod.flush_verified()
        saved = json.loads(cache.read_text())
        self.assertEqual(len(saved), 3)
        self.assertEqual([x for x in os.listdir(cache.parent) if x.endswith('.tmp')], [])

    def test_the_signer_change_test_sees_a_cache_hit_first(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.assertEqual(len(self.m1.read('review')[1]), 1)
        cache = self.m1.home / '.local/state/agent-notes/verified.json'
        self.assertTrue(json.loads(cache.read_text()), 'the first read saved its answer')
        mod = self.module()
        calls = []
        real_run = mod.run
        mod.run = lambda cmd, data=b'': (calls.append(cmd[2]), real_run(cmd, data))[1]
        p = mod.paths()
        store, mid = mod.need_setup(p)
        note = self.notes(self.m1)[0]
        header, header_bytes, sig, ciphertext = mod.parse_note(note.read_bytes())
        signed = mod.signed_bytes(store['repo_id'], note.relative_to(p['spool']).as_posix(), header_bytes, ciphertext)
        self.assertTrue(mod.verify(p, sig, signed))
        self.assertNotIn('verify', calls, 'answered from the cache')
        self.trust(Path(f'{self.keygen("other2")}.pub').read_text().split()[1])
        self.assertFalse(mod.verify(p, sig, signed))
        self.assertIn('verify', calls, 'another signer file is another question')

    def test_a_stale_orig_head_lock_is_cleared(self):
        self.m2.append('review', 'b', 'item', {'n': 2})
        self.assertEqual(self.m2.run('sync').returncode, 0)
        self.m1.append('review', 'a', 'item', {'n': 1})
        lock = self.m1.repo / '.git' / 'ORIG_HEAD.lock'
        lock.write_text('')
        os.utime(lock, (time.time() - 3600, time.time() - 3600))
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(lock.exists())
        self.assertEqual(len(self.m1.read('review')[1]), 2)

    def test_a_stale_lock_is_cleared_before_a_merge_is_aborted(self):
        self.m2.append('review', 'b', 'item', {'n': 2})
        self.assertEqual(self.m2.run('sync').returncode, 0)
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.assertEqual(self.m1.run('sync').returncode, 0)
        self.m2.append('review', 'c', 'item', {'n': 3})
        self.assertEqual(self.m2.run('sync').returncode, 0)
        self.m1.git('fetch', '-q', 'origin', 'main')
        self.m1.git('-c', 'user.name=n', '-c', 'user.email=n@example.invalid', 'merge', '--no-commit', '--no-ff', 'FETCH_HEAD')
        self.assertTrue((self.m1.repo / '.git' / 'MERGE_HEAD').exists())
        lock = self.m1.repo / '.git' / 'refs/heads/main.lock'
        lock.write_text('')
        os.utime(lock, (time.time() - 3600, time.time() - 3600))
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.m1.repo / '.git' / 'MERGE_HEAD').exists())
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'ok')

    def test_a_checkout_not_on_main_shows_broken_in_status(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        self.m1.git('checkout', '-q', '-b', 'other')
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'broken')

    def test_a_write_error_while_moving_notes_shows_broken_in_status(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        month = self.notes(self.m1)[0].parent.name
        (self.m1.repo / 'review' / month).mkdir(parents=True)
        os.chmod(self.m1.repo / 'review' / month, 0o500)
        try:
            if os.access(self.m1.repo / 'review' / month, os.W_OK):
                self.skipTest('the directory stays writable (root)')
            done = self.m1.run('sync')
        finally:
            os.chmod(self.m1.repo / 'review' / month, 0o700)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'broken')

    def test_an_unreadable_checkout_copy_leaves_only_that_note_queued(self):
        for item in ('blocked', 'good'):
            self.assertEqual(self.m1.append('review', item, 'item', {'title': item}).returncode, 0)
        blocked, _ = self.notes(self.m1)
        dest = self.m1.repo / blocked.relative_to(self.m1.spool)
        dest.parent.mkdir(parents=True)
        shutil.copyfile(blocked, dest)
        mod = self.module()
        read_file = mod.read_file

        def denied(path, cap):
            if path == dest:
                raise PermissionError('cannot read checkout copy')
            return read_file(path, cap)

        with mock.patch.object(mod, 'read_file', denied), mock.patch.object(mod.sys, 'stderr', new_callable=io.StringIO):
            self.assertEqual(mod.main(['sync']), 2)
        self.assertEqual(self.notes(self.m1), [blocked])
        self.assertEqual(self.m2.run('sync').returncode, 0)
        self.assertEqual([r['id'] for r in self.m2.read('review')[1]], ['good'])
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'stuck')

    def test_retry_refuses_an_obstructed_note_even_when_staged(self):
        self.m2.append('review', 'remote', 'item', {})
        (note,) = self.notes(self.m2)
        rel = note.relative_to(self.m2.spool)
        self.planted(rel, note.read_bytes(), self.m1)
        self.m1.git('add', '--', str(rel))
        self.m2.publish_spool()
        dest = self.m1.repo / rel
        dest.unlink()
        for path in (dest, dest.parent):
            path.symlink_to(self.base / 'missing')
            done = self.m1.run('sync')
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertTrue(path.is_symlink())
            path.unlink()
            if path == dest:
                dest.parent.rmdir()
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([r['id'] for r in self.m1.read('review')[1]], ['remote'])

    def test_retry_preserves_readable_notes_when_a_later_note_differs(self):
        for item in ('first', 'second'):
            self.m2.append('review', item, 'item', {})
        first, second = self.notes(self.m2)
        rel = first.relative_to(self.m2.spool)
        blob = first.read_bytes()
        self.planted(rel, blob, self.m1)
        conflict = second.relative_to(self.m2.spool)
        self.planted(conflict, b'local edit', self.m1)
        self.m2.publish_spool()
        for _ in range(2):  # first untracked, then staged by the retry
            done = self.m1.run('sync')
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertEqual([r['id'] for r in self.m1.read('review')[1]], ['first'])
            self.assertEqual(self.m1.git('show', f':{rel}').stdout, blob)
            self.assertEqual((self.m1.repo / conflict).read_bytes(), b'local edit')
        (self.m1.repo / conflict).unlink()
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertCountEqual([r['id'] for r in self.m1.read('review')[1]], ['first', 'second'])

    def test_retry_after_a_partial_fast_forward_preserves_local_files(self):
        self.m1.append('facts', 'local', 'item', {})
        (note,) = self.notes(self.m1)
        rel = note.relative_to(self.m1.spool)
        local = self.m1.repo / rel
        local.parent.mkdir(parents=True)
        note.rename(local)
        self.m1.git('add', '--', str(rel))
        staged = self.m1.git('diff', '--cached').stdout
        for area in ('handoff', 'review'):
            self.m2.append(area, 'remote', 'item', {})
        first, second = [f.relative_to(self.m2.spool) for f in self.notes(self.m2)]
        self.m2.publish_spool()
        copy = self.m1.repo / first
        blocked = (self.m1.repo / second).parent
        blocked.mkdir(parents=True, mode=0o500)
        local.chmod(0)
        try:
            if os.access(local, os.R_OK) or os.access(blocked, os.W_OK):
                self.skipTest('permissions do not block access (root)')
            done = self.m1.run('sync')
            self.assertEqual(done.returncode, 2, done.stderr)
            blocked.chmod(0o700)
            blob = (self.m2.repo / first).read_bytes()
            self.assertEqual(copy.read_bytes(), blob)
            self.assertFalse((self.m1.repo / second).exists())
            self.assertEqual(self.m1.git('ls-files', '--', str(first)).stdout, b'')

            copy.write_bytes(blob + b'local edit')
            done = self.m1.run('sync')
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertEqual(copy.read_bytes(), blob + b'local edit')
            copy.write_bytes(blob)
            blocked.chmod(0o500)
            done = self.m1.run('sync')
            self.assertEqual(done.returncode, 2, done.stderr)
            blocked.chmod(0o700)
            self.assertEqual(copy.read_bytes(), blob)

            self.m1.git('add', '--', str(first))  # an earlier retry could leave this staged
            copy.write_bytes(blob + b'local edit')
            done = self.m1.run('sync')
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertEqual(copy.read_bytes(), blob + b'local edit')
            self.assertEqual(self.m1.git('show', f':{first}').stdout, blob)

            self.m1.git('add', '--', str(first))
            copy.write_bytes(blob)
            done = self.m1.run('sync')
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertEqual(self.m1.git('show', f':{first}').stdout, blob + b'local edit')
            self.assertEqual(copy.read_bytes(), blob)

            self.m1.git('add', '--', str(first))
            copy.unlink()
            done = self.m1.run('sync')
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(copy.read_bytes(), blob)
            self.assertEqual(self.m1.git('diff', '--cached').stdout, staged)
            self.assertEqual((self.m1.repo / second).read_bytes(), (self.m2.repo / second).read_bytes())
        finally:
            blocked.chmod(0o700)
            local.chmod(0o600)

    def test_an_unreadable_staged_copy_does_not_block_a_merge(self):
        self.merge_with_unreadable_copy(committed=False)

    def test_an_unreadable_committed_copy_does_not_block_a_merge(self):
        self.merge_with_unreadable_copy(committed=True)

    def merge_with_unreadable_copy(self, committed):
        for item in ('blocked', 'good'):
            self.assertEqual(self.m1.append('review', item, 'item', {'title': item}).returncode, 0)
        blocked, _ = self.notes(self.m1)
        blob = blocked.read_bytes()
        rel = blocked.relative_to(self.m1.spool)
        dest = self.m1.repo / rel
        dest.parent.mkdir(parents=True)
        dest.write_bytes(blob)
        self.m1.git('add', '--', str(rel))
        if committed:
            self.m1.git('commit', '-q', '-m', 'note: review')
        self.assertEqual(self.m2.append('review', 'remote', 'item', {}).returncode, 0)
        self.assertEqual(self.m2.run('sync').returncode, 0)
        dest.chmod(0)
        try:
            if os.access(dest, os.R_OK):
                self.skipTest('the file stays readable (root)')
            done = self.m1.run('sync')
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertIn('stay in the spool', done.stderr)
            self.assertEqual(dest.stat().st_mode & 0o777, 0)
        finally:
            dest.chmod(0o600)
        self.assertEqual(self.notes(self.m1), [blocked])
        self.assertEqual(blocked.read_bytes(), blob)
        self.assertEqual(dest.read_bytes(), blob)
        self.assertEqual(self.m1.git('show', f':{rel}').stdout, blob)
        self.assertIn('remote', [r['id'] for r in self.m1.read('review')[1]])
        self.assertEqual(self.m2.run('sync').returncode, 0)
        expected = ['blocked', 'good', 'remote'] if committed else ['good', 'remote']
        self.assertEqual(sorted(r['id'] for r in self.m2.read('review')[1]), expected)

    def test_a_git_timeout_while_moving_notes_is_offline_not_a_traceback(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        mod = self.module()

        def slow(*args, **kwargs):
            raise mod.Offline('offline', 'git add did not finish')
        mod.move_spool = slow
        self.assertEqual(mod.sync(), 5)
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'offline')

    def test_a_spool_note_that_does_not_verify_stays_and_is_reported(self):
        self.rekey(self.m1)
        self.m1.append('review', 'a', 'item', {'n': 1})
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(len(self.notes(self.m1)), 1)
        self.assertEqual(list((self.m1.repo / 'review').rglob('*.note')) if (self.m1.repo / 'review').exists() else [], [])
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'stuck')

    def test_a_truncated_spool_note_stays_and_is_reported(self):
        self.m1.append('review', 'a', 'item', {'n': 1})
        (note,) = self.notes(self.m1)
        note.write_bytes(b'AGENT')
        done = self.m1.run('sync')
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(note.read_bytes(), b'AGENT')
        self.assertIn(note.name, (self.m1.spool.parent / 'sync.log').read_text())
        self.assertEqual(json.loads(self.m1.run('status', '--json').stdout)['remote'], 'stuck')

    def test_many_notes_go_into_the_checkout_in_batches_as_one_commit(self):
        for n in range(5):
            self.m1.append('review', f'a{n}', 'item', {'n': n})
        mod = self.module()
        mod.GIT_BATCH = 2
        calls = []
        real_git = mod.git
        mod.git = lambda p, mid, *a, **k: (calls.append(a[0]), real_git(p, mid, *a, **k))[1]
        self.assertEqual(mod.sync(), 0)
        self.assertEqual(calls.count('add'), 3)
        self.assertEqual(len(self.notes(self.m1)), 0)
        self.assertEqual(len(list((self.m1.repo / 'review').rglob('*.note'))), 5)
        self.assertEqual(self.m1.git('log', '--oneline', '--grep=^note:').stdout.decode().count('\n'), 1)

    def test_git_runs_with_full_fsync(self):
        mod = self.module()
        seen = []
        real = mod.subprocess.Popen

        def spy(cmd, *a, **k):
            seen.append(cmd)
            return real(cmd, *a, **k)
        mod.subprocess.Popen = spy
        self.addCleanup(setattr, mod.subprocess, 'Popen', real)
        mod.git(mod.paths(), 'm1', 'status', '--short')
        self.assertIn('core.fsync=all', seen[0])
        self.assertIn('core.fsyncMethod=fsync', seen[0])


class SmokeCheckTests(unittest.TestCase):
    """scripts/smoke-test.sh's agent-notes and agent-review checks, run alone against fake commands."""

    def block(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# agent-notes and agent-review (agents chunk')
        end = source.index('    unset _an_msg', start)
        end = source.index('\nfi\n', end) + len('\nfi\n')
        return source[start:end]

    def test_rollout_verifies_both_and_smoke_test_reports_them(self):
        rollout = yaml.safe_load((ROOT / 'group_vars/all/rollout.yml').read_text())
        for name in ('agent-notes', 'agent-review'):
            self.assertIn(name, rollout['rollout_catalog']['agents']['verify'])
            self.assertIn(f'record "{name}"', self.block())

    def test_checks_follow_the_commands_the_timer_and_the_store(self):
        block = self.block().replace('"$EUID"', '"${FAKE_EUID:-$EUID}"')  # EUID is read-only
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            tools = home / 'bin'
            bash = '/bin/bash'
            tools.mkdir()
            for name in ('sed', 'id', 'printf'):
                if shutil.which(name):
                    (tools / name).symlink_to(shutil.which(name))
            log = home / 'timeout.log'
            seen = home / 'review.log'
            for name, body in {'systemctl': 'exit "$TIMER_RC"', 'launchctl': 'exit "$LAUNCH_RC"',
                               'timeout': f'echo "$1 $2 $3" >> "{log}"; shift 3; exec "$@"'}.items():
                (tools / name).write_text('#!/bin/sh\n' + body + '\n')
                (tools / name).chmod(0o755)

            def run(linux=True, uid0=False, container='', system_only='false', script=block, **env):
                values = {'TIMER_RC': '0', 'LAUNCH_RC': '0', 'NOTES_RC': '0', 'REVIEW_RC': '0', **env}
                prelude = (f'record() {{ printf "%s %s %s\\n" "$1" "$2" "${{3:-}}"; }}; IS_LINUX={str(linux).lower()}; '
                           f'CONTAINER={container}; SYSTEM_ONLY={system_only}; ' + ('FAKE_EUID=0; ' if uid0 else ''))
                result = subprocess.run([bash, '-eu', '-o', 'pipefail', '-c', prelude + '\n' + script],
                                        env=dict(os.environ, HOME=directory, PATH=str(tools), **values),
                                        capture_output=True, text=True, input='stdin sentinel\n')
                self.assertEqual(result.returncode, 0, result.stderr)
                return dict((line.split(' ', 1)[0], line.split(' ', 1)[1]) for line in result.stdout.splitlines())

            gone = run()
            self.assertIn('FAIL %s/.local/bin/agent-notes is missing' % directory, gone['agent-notes'])
            self.assertIn('FAIL %s/.local/bin/agent-review is missing' % directory, gone['agent-review'])
            (home / '.local/bin').mkdir(parents=True)
            for name, rc in (('agent-notes', 'NOTES_RC'), ('agent-review', 'REVIEW_RC')):
                trace = f'echo "${{AGENT_NOTES:-}}" >> "{seen}"\n' if name == 'agent-review' else ''
                verb = 'list' if name == 'agent-review' else 'check'
                # the wrong subcommand or stdin left open would show here, as exit 99
                (home / '.local/bin' / name).write_text(
                    f'#!/bin/sh\n[ "$1" = {verb} ] || exit 99\nif IFS= read -r sentinel; then exit 99; fi\n{trace}exit "${rc}"\n')
                (home / '.local/bin' / name).chmod(0o755)
            self.assertEqual(run(), {'agent-notes': 'PASS ', 'agent-review': 'PASS '})
            self.assertEqual(log.read_text().split(), ['-k', '10', '60'] * 2)  # both commands run under timeout, whatever _timeout_bin is
            self.assertEqual(seen.read_text().split(), [f'{directory}/.local/bin/agent-notes'])  # pinned, not inherited
            for name, invocation in (('agent-notes', 'check &>/dev/null'), ('agent-review', 'list &>/dev/null')):
                with self.subTest(missing_redirect=name):
                    broken = block.replace(invocation + ' </dev/null', invocation, 1)
                    self.assertIn('FAIL', run(script=broken)[name])
            seen.write_text('')
            self.assertEqual(run(AGENT_NOTES='/elsewhere/agent-notes')['agent-review'], 'PASS ')
            self.assertEqual(seen.read_text().split(), [f'{directory}/.local/bin/agent-notes'])
            seen.write_text('')
            # exit 1: the store is not set up (the owner's touch); agent-review then waits for it, without running
            unset = run(NOTES_RC='1', REVIEW_RC='9')
            self.assertTrue(unset['agent-notes'].startswith('WARN '), unset)
            self.assertTrue(unset['agent-notes'].endswith(' (owner step)'), unset)  # the suffix the auto-apply status reads
            self.assertIn('make agent-notes-init', unset['agent-notes'])
            self.assertTrue(unset['agent-review'].startswith('WARN '), unset)
            self.assertTrue(unset['agent-review'].endswith(' (owner step)'), unset)
            self.assertNotIn('exit 9', unset['agent-review'])
            self.assertTrue(run(NOTES_RC='2')['agent-notes'].startswith('FAIL '))  # broken keys
            failing = run(NOTES_RC='3')  # a store that exists but whose check fails: broken, not the owner's step
            self.assertTrue(failing['agent-notes'].startswith('FAIL '), failing)
            self.assertNotIn('owner step', failing['agent-notes'] + failing['agent-review'])
            timed = run(NOTES_RC='124')
            self.assertTrue(timed['agent-notes'].startswith('WARN '), timed)
            self.assertIn('timed out', timed['agent-notes'])
            bad = run(REVIEW_RC='1')
            self.assertEqual(bad['agent-notes'], 'PASS ')
            self.assertTrue(bad['agent-review'].startswith('FAIL '), bad)
            self.assertIn('agent-review list failed (exit 1)', bad['agent-review'])
            seen.write_text('')
            inactive = run(TIMER_RC='3')
            self.assertTrue(inactive['agent-notes'].startswith('FAIL '), inactive)  # a stale timer is broken, not the owner's step
            self.assertIn('agent-notes-sync.timer is not active', inactive['agent-notes'])
            self.assertNotIn('owner step', inactive['agent-review'])
            self.assertTrue(inactive['agent-review'].startswith('WARN '), inactive)  # waits for the timer too, without running
            self.assertEqual(seen.read_text(), '')
            self.assertEqual(run(linux=False, TIMER_RC='3')['agent-notes'], 'PASS ')  # macOS: no systemd timer
            both = run(NOTES_RC='1', TIMER_RC='3')  # not set up and a stale timer: the broken part wins, no owner-step marker
            self.assertTrue(both['agent-notes'].startswith('FAIL '), both)
            self.assertIn('agent-notes-sync.timer is not active', both['agent-notes'])
            self.assertTrue(both['agent-review'].startswith('WARN '), both)
            self.assertNotIn('owner step', both['agent-review'])
            unloaded = run(linux=False, LAUNCH_RC='113')['agent-notes']
            self.assertTrue(unloaded.startswith('FAIL '), unloaded)
            self.assertIn('com.laptop-setup.agent-notes-sync not loaded', unloaded)
            skipped = run(uid0=True)
            self.assertEqual({v.split()[0] for v in skipped.values()}, {'SKIP'})
            self.assertEqual(run(container='dev'), {})
            self.assertEqual(run(system_only='true'), {})


if __name__ == '__main__':
    unittest.main()
