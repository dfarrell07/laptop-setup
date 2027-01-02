#!/usr/bin/env python3
"""The desktop widgets on sway: collect.py gathers, scene.py draws it as an SVG, and this puts it on each
output as the background (swaybg), so it lies under every window and clicks pass through.

Usage: linux_widgets.py CONFIG.json OUT.json
"""
import contextlib
import fcntl
import importlib.util
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVERY = 60  # seconds between readings, as on the Mac
OUTPUT_NAME = re.compile(r'^[A-Za-z0-9_/-]{1,64}$')


def sway(kind):
    return json.loads(subprocess.run(['swaymsg', '-r', '-t', kind], capture_output=True, text=True, timeout=10,
                                     check=True).stdout)


def areas(outputs, workspaces):
    """[(output, width, height, scale, x, y, area width, area height)]: each lit output in logical pixels, and the part
    of it the bar leaves free, which is where its visible workspace lies."""
    found = []
    for out in outputs:
        name, rect = out.get('name', ''), out.get('rect') or {}
        ws = next((w['rect'] for w in workspaces if w.get('output') == name and w.get('visible')), None)
        if not out.get('active') or not ws or not OUTPUT_NAME.match(name):
            continue
        found.append((name, rect['width'], rect['height'], out.get('scale') or 1.0, ws['x'] - rect['x'],
                      ws['y'] - rect['y'], ws['width'], ws['height']))
    return found


def draw(svg, path, area, background):
    """The SVG as a PNG of the output's own pixels, the colour around it."""
    import cairo
    import gi
    gi.require_version('Rsvg', '2.0')
    from gi.repository import Rsvg
    _, width, height, scale, x, y, inner_width, inner_height = area
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, round(width * scale), round(height * scale))
    context = cairo.Context(surface)
    context.set_source_rgb(*(int(background[i:i + 2], 16) / 255 for i in (1, 3, 5)))
    context.paint()
    context.scale(scale, scale)
    view = Rsvg.Rectangle()
    view.x, view.y, view.width, view.height = x, y, inner_width, inner_height
    Rsvg.Handle.new_from_data(svg.encode()).render_document(context, view)
    temp = path.with_name(path.name + '.tmp')
    surface.write_to_png(str(temp))
    temp.replace(path)


def colour(config_path):
    value = str(json.loads(config_path.read_text()).get('background') or '')
    return value if re.match(r'^#[0-9A-Fa-f]{6}$', value) else '#000000'


def redraw(screens, config_path, out):
    """False when sway is gone; anything else that fails is left for the next minute."""
    try:
        found = areas(sway('get_outputs'), sway('get_workspaces'))
        screens.background = colour(config_path)
        screens.render = renderer()  # an apply's new drawing shows without a reload
        try:
            screens.board = json.loads(out.read_text())
        except (OSError, ValueError) as error:  # the last good one stays, and a new output still gets it
            print(f'not read: {error!r}', file=sys.stderr)
        screens.show(screens.board, found)  # none yet is drawn as "No data", not as nothing
    except subprocess.CalledProcessError as error:
        if path := os.environ.get('SWAYSOCK'):
            if not Path(path).exists():
                return False
            try:
                with socket.socket(socket.AF_UNIX) as probe:
                    probe.settimeout(1)
                    probe.connect(path)
            except (FileNotFoundError, ConnectionRefusedError):
                return False
            except OSError:
                pass  # other failures may be temporary
        print(f'swaymsg failed: {error!r}', file=sys.stderr)
    except Exception as error:  # one slow swaymsg or bad reading must not end the desktop's picture
        print(f'not drawn: {error!r}', file=sys.stderr)
    return True


def renderer():
    spec = importlib.util.spec_from_file_location('scene', HERE / 'scene.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.render


@contextlib.contextmanager
def exit_deferred():
    """Hold a SIGTERM back until the block ends. A handler, not a signal mask, which a child would inherit."""
    asked = []
    before = signal.signal(signal.SIGTERM, lambda *args: asked.append(args))
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)
        if asked:
            signal.raise_signal(signal.SIGTERM)


class Screens:
    """One swaybg per output. A new one is laid over the old before that goes, so the desktop never flashes."""

    def __init__(self, directory, background, render):
        self.directory, self.background, self.render = directory, background, render
        self.shown = {}  # output -> ((svg, area, background), swaybg)
        self.pending = {}  # also closed if sway reloads during startup
        self.retiring = []  # reachable by close() until reaped
        self.board = None  # the last one read

    def show(self, board, found):
        for area in found:
            name = area[0]
            try:
                picture = (self.render(board, area[6], area[7], area[3]), area, self.background)
                old = self.shown.get(name)
                if old and old[0] == picture and old[1].poll() is None:
                    continue
                path = self.directory / f'{name.replace("/", "_")}.png'
                draw(picture[0], path, area, self.background)
                with exit_deferred():  # never a swaybg that close() does not know of
                    bg = subprocess.Popen(['swaybg', '-o', name, '-i', str(path), '-m', 'fill'],
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self.pending[name] = (picture, bg)
            except Exception as error:
                print(f'{name} not drawn: {error!r}', file=sys.stderr)
        if self.pending:
            time.sleep(1)  # let all replacements start before retiring any old picture
        lit = {area[0] for area in found}
        for name in self.shown.keys() - lit:
            self.retiring.append(self.shown[name][1])
            del self.shown[name]
        for name, (picture, bg) in self.pending.items():
            if bg.poll() is not None:
                print(f'{name}: swaybg exited during startup', file=sys.stderr)
                continue
            if name in self.shown:
                self.retiring.append(self.shown[name][1])
            self.shown[name] = (picture, bg)
        self.pending.clear()
        stop(self.retiring)
        self.retiring.clear()

    def close(self):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second reload must not cut the clean-up short
        for screens in (self.shown, self.pending):
            stop([bg for _, bg in screens.values()])
            screens.clear()
        stop(self.retiring)
        self.retiring.clear()


def stop(processes):
    for process in processes:
        process.terminate()
    for process in processes:
        process.wait(10)


def only_one(path):
    """The lock of the one that draws. A newer one (a reload of sway) ends the older and takes over."""
    lock = open(path, 'a+')  # noqa: SIM115 - held for the life of the process
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.seek(0)
        holder = lock.read().strip()
        if holder.isdigit():  # the lock is held, so this is who holds it
            os.kill(int(holder), signal.SIGTERM)
        fcntl.flock(lock, fcntl.LOCK_EX)
    lock.truncate(0)
    lock.write(str(os.getpid()))
    lock.flush()
    return lock


def main(argv):
    os.umask(0o077)  # what it writes can name events and agents
    config_path, out = Path(argv[1]), Path(argv[2])
    if not config_path.exists():
        return 0  # a reload of the old sway config during disable
    out.parent.mkdir(parents=True, exist_ok=True)
    # not beside the board: turning the widgets off removes that directory while this may still be running
    lock = only_one(Path(os.environ.get('XDG_RUNTIME_DIR') or out.parent) / 'laptop-setup-widgets.lock')
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    # sway's session has no ~/.local/bin, where delegate finds claude and the other tools the cards ask
    os.environ['PATH'] = f"{Path.home() / '.local/bin'}{os.pathsep}{os.environ.get('PATH', os.defpath)}"
    screens = Screens(out.parent, '#000000', None)
    try:
        redraw(screens, config_path, out)  # the last reading, while the first one is gathered
        while config_path.exists():  # an apply that turns the widgets off removes it
            try:
                subprocess.run([sys.executable, '-I', str(HERE / 'collect.py'), str(config_path), str(out)],
                               timeout=90, check=False)
            except subprocess.TimeoutExpired:
                print('collect.py hung: the next minute starts anew', file=sys.stderr)
            if not redraw(screens, config_path, out):
                break
            time.sleep(EVERY)
    finally:
        screens.close()
        lock.close()
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
