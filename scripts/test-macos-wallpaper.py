#!/usr/bin/env python3
"""roles/desktop/files/macos_wallpaper.py: the PNG it writes, when it writes it, and what it reports; osascript stubbed."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest import mock
import zlib

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('macos_wallpaper', ROOT / 'roles/desktop/files/macos_wallpaper.py')
wallpaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wallpaper)


def pixels(data):
    """(width, height, set of RGB triples) of an 8-bit RGB PNG with filter 0 rows."""
    assert data[:8] == b'\x89PNG\r\n\x1a\n'
    pos, idat, size = 8, b'', None
    while pos < len(data):
        length, = struct.unpack('>I', data[pos:pos + 4])
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + length]
        assert struct.unpack('>I', data[pos + 8 + length:pos + 12 + length])[0] == zlib.crc32(kind + body) & 0xffffffff
        if kind == b'IHDR':
            size = struct.unpack('>II', body[:8])
        elif kind == b'IDAT':
            idat += body
        pos += 12 + length
    raw, (w, h) = zlib.decompress(idat), size
    rows = [raw[r * (w * 3 + 1):(r + 1) * (w * 3 + 1)] for r in range(h)]
    return w, h, {row[1 + i:4 + i] for row in rows for i in range(0, w * 3, 3)}


class WallpaperTests(unittest.TestCase):
    def run_main(self, argv, screens='[]'):
        calls = []

        def fake_run(cmd, **_):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=screens, stderr='')
        out = io.StringIO()
        with mock.patch.object(wallpaper.subprocess, 'run', fake_run), contextlib.redirect_stdout(out):
            wallpaper.main(argv)
        return json.loads(out.getvalue()), calls

    def test_png_is_one_solid_colour(self):
        self.assertEqual(pixels(wallpaper.png(bytes.fromhex('1e1e2e'))), (64, 64, {b'\x1e\x1e\x2e'}))

    def test_writes_once_then_only_sets_screens_that_differ(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = str(Path(tmp) / 'sub/wallpaper.png')
            first = str(Path(tmp) / 'sub/wallpaper-1e1e2e.png')
            result, calls = self.run_main(['#1E1E2E', base], screens='["screen 0"]')
            self.assertEqual(result, {'changed': [first, 'screen 0']})
            self.assertEqual(calls[0][-2:], [first, 'set'])
            self.assertEqual(pixels(Path(first).read_bytes())[2], {b'\x1e\x1e\x2e'})
            self.assertEqual(Path(first).stat().st_mode & 0o777, 0o644)
            result, _ = self.run_main(['#1e1e2e', base])  # file and screens already right: nothing to report
            self.assertEqual(result, {'changed': []})

    def test_a_new_colour_is_a_new_file_set_again_and_the_old_ones_go(self):
        """macOS caches a desktop picture by path, so rewriting the same file would leave the old colour showing."""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            base = str(d / 'wallpaper.png')
            self.run_main(['#1e1e2e', base])
            for name in ('wallpaper.png', 'wallpaper-123456.png', 'wallpaper-notes.png', 'other.png'):
                (d / name).write_bytes(b'x')
            result, calls = self.run_main(['#00000080', base], screens='["screen 0", "screen 1"]')
            new = str(d / 'wallpaper-000000.png')
            self.assertEqual(calls[0][-2:], [new, 'set'])
            self.assertEqual(result, {'changed': [new, 'screen 0', 'screen 1',
                                                  'removed ' + str(d / 'wallpaper-1e1e2e.png')]})
            self.assertEqual(pixels(Path(new).read_bytes())[2], {b'\x00\x00\x00'})
            self.assertEqual(sorted(p.name for p in d.iterdir()),
                             ['other.png', 'wallpaper-000000.png', 'wallpaper-123456.png', 'wallpaper-notes.png', 'wallpaper.png'])

    def test_matching_names_do_not_authorize_replacing_pictures(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'trip.png'
            picture = wallpaper.png(bytes.fromhex('bcda12'))
            target = base.with_name('trip-000000.png')
            old = base.with_name('trip-1e1e2e.png')
            for path in (base, old, target):
                path.write_bytes(picture)
            for flags in (['--check'], []):
                with self.assertRaises(SystemExit):
                    self.run_main(['#000000', str(base)] + flags)
                self.assertEqual(target.read_bytes(), picture)
            self.run_main(['#123456', str(base)])
            self.assertEqual((base.read_bytes(), old.read_bytes()), (picture, picture))

    def test_check_reports_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = str(Path(tmp) / 'wallpaper.png')
            Path(base).write_bytes(b'x')
            result, calls = self.run_main(['#1e1e2e', base, '--check'], screens='["screen 0"]')
            want = str(Path(tmp) / 'wallpaper-1e1e2e.png')
            self.assertEqual(result, {'changed': [want, 'screen 0']})
            self.assertEqual(calls[0][-2:], [want, 'list'])
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ['wallpaper.png'])

    def test_bad_arguments_are_refused_before_anything_runs(self):
        for argv in (['1e1e2e', '/a.png'], ['#1e1e2', '/a.png'], ['#1e1e2e', 'relative.png'], ['#1e1e2e', '/a.jpg'], ['#1e1e2e']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.run_main(argv)

    def test_a_failed_set_fails_the_run(self):
        def failing(cmd, **_):
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='Error: screen 0: cannot set')
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(wallpaper.subprocess, 'run', failing):
            with self.assertRaises(SystemExit) as caught:
                wallpaper.main(['#1e1e2e', str(Path(tmp) / 'w.png')])
            self.assertIn('cannot set', str(caught.exception))
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ['w-1e1e2e.png'])  # written; no temp file left

    def test_no_appleevents_to_other_apps(self):
        """Setting the picture through Finder or System Events would raise an Automation prompt."""
        self.assertNotIn('tell application', wallpaper.JXA)
        self.assertIn('NSWorkspace', wallpaper.JXA)


if __name__ == '__main__':
    unittest.main()
