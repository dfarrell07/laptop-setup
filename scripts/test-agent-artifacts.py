#!/usr/bin/env python3
"""Tests of roles/claude/files/agent_artifacts.py (docs/agent-artifacts.md)."""
import errno
import importlib.util
import os
import shutil
import pathlib
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location('agent_artifacts', ROOT / 'roles/claude/files/agent_artifacts.py')
art = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(art)


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = os.path.realpath(temp.name)
        self.jobs = os.path.join(self.tmp, 'catalog', 'jobs')
        self.drive = os.path.join(self.tmp, 'drive')
        for path in (os.path.dirname(self.jobs), self.drive, self.path('drive', 'owner'), self.path('drive', 'other')):
            os.mkdir(path, 0o700)

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)

    def folders(self, cls='personal', account='owner', name='job', kind='jobs'):
        return art.folders(self.jobs, kind, name, cls, account, self.drive)

    def put(self, *parts):
        path = os.path.join(*parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as handle:
            handle.write('x')
        return path


class FolderTests(Base):
    def test_personal_is_backed_up_with_a_link_beside_the_journal(self):
        kept, staging, note = self.folders()
        self.assertEqual(kept, self.path('drive', 'owner', 'agent-artifacts', 'jobs', 'job'))
        self.assertEqual(os.path.realpath(os.path.join(self.jobs, 'job', 'artifacts', 'personal')), kept)
        self.assertEqual(staging, os.path.join(self.jobs, 'job', 'staging', 'personal'))
        self.assertIsNone(note)
        self.assertEqual(self.folders()[0], kept)

    def test_every_other_class_is_local(self):
        for cls in ('open', 'internal', 'work', 'partner'):
            kept = self.folders(cls)[0]
            self.assertEqual(kept, os.path.join(self.jobs, 'job', 'artifacts', cls))
        self.assertEqual(os.listdir(self.path('drive', 'owner')), [])

    def test_without_an_account_personal_is_local(self):
        self.assertEqual(self.folders(account=None)[0], os.path.join(self.jobs, 'job', 'artifacts', 'personal'))

    def test_dropping_the_account_replaces_the_link_and_keeps_the_files(self):
        synced = self.folders()[0]
        self.put(synced, 'a')
        kept = self.folders(account=None)[0]
        self.assertEqual(kept, os.path.join(self.jobs, 'job', 'artifacts', 'personal'))
        self.assertEqual(os.listdir(kept), [])
        self.assertTrue(os.path.exists(os.path.join(synced, 'a')))

    def test_earlier_local_files_stay_local_and_are_reported(self):
        local = self.folders(account=None)[0]
        self.put(local, 'a')
        kept, _staging, note = self.folders()
        self.assertEqual(kept, local)
        self.assertIn('not backed up', note)

    def test_a_local_folder_inside_a_pushed_tree_is_refused(self):
        outside = self.path('elsewhere')
        os.mkdir(outside)
        os.symlink(outside, self.path('drive', 'linked'))
        with self.assertRaisesRegex(art.ArtifactsError, 'drive-sync pushes'):
            art.folders(os.path.join(outside, 'jobs'), 'jobs', 'job', 'work', 'owner', self.drive)

    def test_overlapping_account_folders_are_refused(self):
        os.rmdir(self.path('drive', 'other'))
        os.symlink(self.path('drive', 'owner'), self.path('drive', 'other'))
        with self.assertRaisesRegex(art.ArtifactsError, 'overlap'):
            self.folders()

    def test_a_link_below_the_account_folder_is_refused(self):
        outside = self.path('elsewhere')
        os.mkdir(outside)
        os.symlink(outside, self.path('drive', 'owner', 'agent-artifacts'))
        with self.assertRaisesRegex(art.ArtifactsError, 'symbolic link'):
            self.folders()

    def test_a_missing_account_folder_is_refused(self):
        with self.assertRaisesRegex(art.ArtifactsError, 'does not exist'):
            self.folders(account='nobody')

    def test_bad_names_and_settings_are_refused(self):
        for name in ('', '..', 'a/b', 'A', 'x' * 41):
            with self.assertRaises(art.ArtifactsError):
                self.folders(name=name)
        self.assertIsNone(art.settings_error(None, None))
        self.assertIsNone(art.settings_error('owner', '/home/x/drive'))
        for account, root in (('../x', '/d'), ('owner', None), ('owner', 'relative'), (['owner'], '/d')):
            self.assertIsNotNone(art.settings_error(account, root))


class RunTests(Base):
    def done(self, kept, staging):
        return art.publish(staging, kept)

    def test_a_staging_folder_reached_through_a_link_is_not_touched(self):
        kept, staging, _ = self.folders()
        elsewhere = self.path('elsewhere')
        os.mkdir(elsewhere)
        run = art.new_run(staging)
        self.put(run, 'a')
        os.rename(staging, os.path.join(elsewhere, 'personal'))
        os.symlink(os.path.join(elsewhere, 'personal'), staging)
        art.finish(run)
        self.assertTrue(os.path.isdir(run))  # not marked
        self.assertIn('symbolic link', self.done(kept, staging)[0])
        self.assertEqual(os.listdir(kept), [])

    def test_a_local_destination_or_ancestor_replaced_by_a_drive_link_is_refused(self):
        drive = self.path('drive', 'owner')
        for name, ancestor in (('leaf', False), ('parent', True)):
            with self.subTest(ancestor=ancestor):
                kept, staging, _ = self.folders(cls='internal', name=name)
                run = art.new_run(staging)
                self.put(run, 'a')
                art.finish(run)
                replaced = os.path.dirname(kept) if ancestor else kept
                os.rename(replaced, replaced + '-original')
                os.symlink(drive, replaced)
                if ancestor:
                    os.mkdir(os.path.join(drive, 'internal'))
                try:
                    warnings = self.done(kept, staging)
                    self.assertTrue(warnings)
                    self.assertEqual(os.listdir(run + art.DONE), ['a'])
                    self.assertEqual(os.listdir(os.path.join(drive, 'internal') if ancestor else drive), [])
                finally:
                    if ancestor:
                        shutil.rmtree(os.path.join(drive, 'internal'))

    def test_replacing_the_destination_during_rename_cannot_redirect_the_move(self):
        kept, staging, _ = self.folders(cls='internal')
        run = art.new_run(staging)
        self.put(run, 'a')
        art.finish(run)
        drive = self.path('drive', 'owner')
        original = kept + '-original'
        rename = os.rename

        def replace_then_rename(source, dest, **kwargs):
            rename(kept, original)
            os.symlink(drive, kept)
            rename(source, dest, **kwargs)

        with mock.patch.object(art.os, 'rename', replace_then_rename):
            self.assertEqual(self.done(kept, staging), [])
        self.assertEqual(os.listdir(drive), [])
        self.assertTrue(os.path.isfile(os.path.join(original, os.path.basename(run), 'a')))

    def test_a_folder_of_all_jobs_that_became_a_link_is_not_followed(self):
        base = self.path('jobs')
        kept, staging, _ = art.folders(base, 'jobs', 'job', 'personal')
        run = art.new_run(staging)
        self.put(run, 'a')
        os.rename(base, self.path('moved-jobs'))
        os.symlink(self.path('moved-jobs'), base)
        self.assertFalse(art.finish(run))
        self.assertTrue(os.path.isdir(run))  # not marked
        self.assertIn('symbolic link', art.publish(staging, kept)[0])

    def test_a_catalog_folder_that_became_a_link_is_not_followed(self):
        # a harvest runs before the catalog is read, so this is the only check it passes
        kept, staging, _ = self.folders(cls='work', account=None)
        run = art.new_run(staging)
        self.put(run, 'a')
        catalog = os.path.dirname(self.jobs)
        os.rename(catalog, self.path('moved-catalog'))
        os.symlink(self.path('moved-catalog'), catalog)
        self.assertFalse(art.finish(run))
        self.assertTrue(os.path.isdir(run))  # not marked
        self.assertIn('symbolic link', art.publish(staging, kept)[0])

    def test_nothing_is_made_through_a_catalog_folder_that_became_a_link(self):
        elsewhere = self.path('elsewhere')
        os.mkdir(elsewhere)
        catalog = os.path.dirname(self.jobs)
        os.rename(catalog, self.path('moved-catalog'))
        os.symlink(elsewhere, catalog)
        with self.assertRaises(art.ArtifactsError):
            art.folders(self.jobs, 'jobs', 'other-job', 'work')
        self.assertEqual(os.listdir(elsewhere), [])
        run = os.path.join(self.jobs, 'job', 'staging', 'work', 'r1')
        self.assertFalse(art.drop_empty(run))  # a run folder below a link is neither removed nor looked for

    def test_a_second_name_for_a_file_that_is_somewhere_else_is_removed(self):
        kept, staging, _ = self.folders()
        outside = self.path('secret')
        with open(outside, 'w') as handle:
            handle.write('x')
        run = art.new_run(staging)
        os.link(outside, os.path.join(run, 'looks-new'))
        self.put(run, 'own')
        art.finish(run)
        lines = self.done(kept, staging)
        self.assertNotIn('looks-new', os.listdir(kept))
        self.assertTrue(any('hard link' in line for line in lines), lines)
        self.assertEqual(os.stat(outside).st_nlink, 1)

    def test_a_folder_is_inside_another_however_it_is_spelled(self):
        os.symlink(self.drive, self.path('other-spelling'))
        self.assertTrue(art._inside(self.path('other-spelling', 'owner'), self.drive))
        self.assertFalse(art._inside(self.jobs, self.drive))

    def test_a_copy_that_went_wrong_keeps_the_source(self):
        kept, staging, _ = self.folders()
        run = art.new_run(staging)
        self.put(run, 'a')
        art.finish(run)
        real = os.rename

        def rename(source, dest, **kwargs):
            if source.endswith(art.DONE):
                raise OSError(errno.EXDEV, 'cross-device')
            real(source, dest, **kwargs)

        with mock.patch.object(art.os, 'rename', rename), mock.patch.object(art.shutil, 'copyfileobj'):
            self.assertIn('copied wrong', self.done(kept, staging)[0])
        self.assertTrue(os.path.isfile(os.path.join(run + art.DONE, 'a')))
        self.assertNotIn(os.path.basename(run), os.listdir(kept))
        with mock.patch.object(art.os, 'rename', rename):
            self.assertEqual(self.done(kept, staging), [])
        self.assertEqual(os.listdir(kept), [os.path.basename(run)])
        self.assertEqual(os.listdir(staging), [])

    def test_a_finished_run_is_moved_into_the_kept_folder(self):
        kept, staging, _ = self.folders()
        run = art.new_run(staging)
        self.put(run, 'sub', 'a')
        self.assertEqual(self.done(kept, staging), [])  # not marked done: left alone
        self.assertTrue(os.path.isdir(run))
        art.finish(run)
        self.assertEqual(self.done(kept, staging), [])
        self.assertTrue(os.path.isfile(os.path.join(kept, os.path.basename(run), 'sub', 'a')))
        self.assertEqual(os.listdir(staging), [])
        art.finish(run)  # a second harvest of the same run
        self.assertEqual(self.done(kept, staging), [])

    def test_links_and_special_files_are_removed_and_empty_runs_dropped(self):
        kept, staging, _ = self.folders()
        run = art.new_run(staging)
        os.symlink('/etc/passwd', os.path.join(run, 'link'))
        os.symlink(self.tmp, os.path.join(run, 'folder-link'))
        os.mkfifo(os.path.join(run, 'fifo'))
        os.mkdir(os.path.join(run, 'empty'))
        art.finish(run)
        lines = self.done(kept, staging)
        self.assertEqual(len(lines), 3, lines)
        self.assertEqual(os.listdir(staging), [])
        self.assertEqual(os.listdir(kept), [])
        self.assertTrue(os.path.isdir(self.drive))

    def test_another_filesystem_is_copied_through_a_partial_folder(self):
        kept, staging, _ = self.folders()
        run = art.new_run(staging)
        self.put(run, 'a')
        art.finish(run)
        real = os.rename

        def rename(source, dest, **kwargs):
            if source.endswith(art.DONE):
                raise OSError(errno.EXDEV, 'cross-device')
            real(source, dest, **kwargs)

        with mock.patch.object(art.os, 'rename', rename):
            self.assertEqual(self.done(kept, staging), [])
        self.assertEqual(os.listdir(kept), [os.path.basename(run)])
        self.assertEqual(os.listdir(staging), [])

    def test_a_copy_that_finished_before_a_crash_is_cleared_and_a_different_one_is_kept(self):
        kept, staging, _ = self.folders()
        run = art.new_run(staging)
        self.put(run, 'sub', 'a')
        self.put(run, 'b')
        art.finish(run)
        dest = os.path.join(kept, os.path.basename(run))
        shutil.copytree(run + art.DONE, dest)  # copied and renamed into place; the source was not yet removed
        os.unlink(os.path.join(run + art.DONE, 'b'))  # or only part of it was
        self.assertEqual(self.done(kept, staging), [])
        self.assertEqual(os.listdir(staging), [])
        self.assertEqual(sorted(os.listdir(dest)), ['b', 'sub'])
        other = art.new_run(staging)
        self.put(other, 'b')
        art.finish(other)
        os.mkdir(os.path.join(kept, os.path.basename(other)))
        self.assertEqual(len(self.done(kept, staging)), 1)
        self.assertEqual(os.listdir(other + art.DONE), ['b'])

    def test_a_kept_folder_that_links_back_to_the_source_is_never_taken_for_a_copy(self):
        kept, staging, _ = self.folders()
        run = art.new_run(staging)
        self.put(run, 'sub', 'a')
        art.finish(run)
        dest = os.path.join(kept, os.path.basename(run))
        os.mkdir(dest)
        os.symlink(os.path.join(run + art.DONE, 'sub'), os.path.join(dest, 'sub'))
        self.assertEqual(len(self.done(kept, staging)), 1)
        self.assertEqual(os.listdir(os.path.join(run + art.DONE, 'sub')), ['a'])

    def test_every_retry_reads_the_kept_copy_again(self):
        kept, staging, _ = self.folders()
        run = art.new_run(staging)
        self.put(run, 'b')
        art.finish(run)
        dest = os.path.join(kept, os.path.basename(run))
        shutil.copytree(run + art.DONE, dest)
        with mock.patch.object(art.shutil, 'rmtree', side_effect=OSError(errno.EBUSY, 'busy')):
            self.assertEqual(len(self.done(kept, staging)), 1)
        other = os.path.join(dest, 'b')
        before = os.stat(other)
        with open(other, 'rb+') as handle:
            data = handle.read()
            handle.seek(0)
            handle.write(bytes(byte ^ 1 for byte in data))  # same size
        os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))  # and time
        self.assertEqual(len(self.done(kept, staging)), 1)
        self.assertEqual(os.listdir(run + art.DONE), ['b'])

    def test_a_failed_move_is_tried_again(self):
        kept, staging, _ = self.folders()
        run = art.new_run(staging)
        self.put(run, 'a')
        art.finish(run)
        with mock.patch.object(art.os, 'rename', side_effect=OSError(errno.EIO, 'broken')):
            self.assertIn('left in', self.done(kept, staging)[0])
        self.assertEqual(self.done(kept, staging), [])
        self.assertEqual(os.listdir(kept), [os.path.basename(run)])

    def test_drop_empty_keeps_what_holds_something(self):
        staging = self.folders()[1]
        run = art.new_run(staging)
        self.put(run, 'a')
        self.assertFalse(art.drop_empty(run))
        os.unlink(os.path.join(run, 'a'))
        self.assertTrue(art.drop_empty(run))
        self.assertTrue(art.drop_empty(run))


if __name__ == '__main__':
    unittest.main()
