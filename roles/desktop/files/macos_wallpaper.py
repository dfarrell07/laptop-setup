"""Give every screen a solid-colour desktop picture (macOS), as sway's `output * bg <colour> solid_color` does.

Usage: macos_wallpaper.py '#rrggbb[aa]' /path/to/wallpaper.png [--check]

Writes a small PNG of that colour (alpha ignored) as <stem>-<rrggbb>.png beside the given path, so a new colour is a
new file: macOS caches a desktop picture by path and would keep showing the old one. Sets it on each screen whose
picture is something else, then removes only exact matches for older generated colours. It sets the picture
through NSWorkspace from JavaScript for Automation: AppKit, not AppleEvents to Finder or System Events, so no
Automation or Accessibility prompt. NSWorkspace sets the current Space of each screen only; another Space still
showing a removed file falls back to the default picture. Prints JSON {"changed": [...]}; --check reports and
writes nothing.
"""
import glob
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import zlib

SIZE = 64

JXA = r'''
ObjC.import('AppKit');
function run(argv) {
  const want = argv[0], set = argv[1] === 'set';
  const ws = $.NSWorkspace.sharedWorkspace, url = $.NSURL.fileURLWithPath(want);
  const screens = $.NSScreen.screens, changed = [];
  for (let i = 0; i < screens.count; i++) {
    const s = screens.objectAtIndex(i), cur = ws.desktopImageURLForScreen(s);
    if (!cur.isNil() && cur.path.js === want) continue;
    changed.push('screen ' + i);
    if (set) {
      const err = Ref();
      if (!ws.setDesktopImageURLForScreenOptionsError(url, s, $(), err)) {
        throw new Error('screen ' + i + ': ' + ((!err[0] || err[0].isNil()) ? 'cannot set' : err[0].localizedDescription.js));
      }
    }
  }
  return JSON.stringify(changed);
}
'''


def png(rgb):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)
    rows = b''.join(b'\x00' + bytes(rgb) * SIZE for _ in range(SIZE))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', SIZE, SIZE, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows, 9)) + chunk(b'IEND', b''))


def target(colour, path):
    """The file for this colour: /dir/wallpaper.png and #1E1E2E give /dir/wallpaper-1e1e2e.png."""
    stem, ext = os.path.splitext(path)
    return f'{stem}-{colour[1:7].lower()}{ext}'


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.wallpaper-')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.link(tmp, path)  # publish atomically without replacing a file that appeared meanwhile
    finally:
        os.unlink(tmp)


def matches(path, data):
    if os.path.islink(path) or not os.path.isfile(path):
        return False
    with open(path, 'rb') as f:
        return f.read(len(data) + 1) == data


def main(argv):
    check = '--check' in argv
    args = [a for a in argv if a != '--check']
    if (len(args) != 2 or not re.fullmatch(r'#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?', args[0])
            or not os.path.isabs(args[1]) or not args[1].endswith('.png')):
        sys.exit("usage: macos_wallpaper.py '#rrggbb[aa]' /absolute/path.png [--check]")
    colour, base = args
    path = target(colour, base)
    data = png(bytes.fromhex(colour[1:7]))
    changed = []
    if os.path.lexists(path):
        if not matches(path, data):
            sys.exit(f'Refusing to replace an existing picture: {path}')
    else:
        changed.append(path)
        if not check:
            write(path, data)
    proc = subprocess.run(['/usr/bin/osascript', '-l', 'JavaScript', '-e', JXA, path,
                           'list' if check else 'set'], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        sys.exit('setting the desktop picture failed: ' + proc.stderr.strip()[-300:])
    changed += json.loads(proc.stdout or '[]')
    stem = os.path.splitext(base)[0]
    for old in sorted(glob.glob(glob.escape(stem) + '-*.png')):
        rgb = re.fullmatch(re.escape(stem) + r'-([0-9a-f]{6})\.png', old)
        if old != path and rgb and matches(old, png(bytes.fromhex(rgb[1]))):
            changed.append('removed ' + old)
            if not check:
                os.unlink(old)
    print(json.dumps({'changed': changed}))


if __name__ == '__main__':
    main(sys.argv[1:])
