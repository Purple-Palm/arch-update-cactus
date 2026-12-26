#!/usr/bin/env python3
"""The app on the desktop: an icon in the tray, and the window whenever it is wanted.

    tray.py               shows the window, opens one if there is none (arch-update-launcher comes here)
    tray.py --tray        only the icon (that is how it starts after login)
    tray.py --demo        a window with the demo and no icon
    tray.py --self-test   draws the icon and the window without a screen (install.sh --check)

The icon is a box of packages: a number inside is how many updates wait, a level is how much of a running update is
done, a check mark is a system up to date. A click brings the window and hides it again. Closing the window while an
update runs only hides it.

The window and the canvas (lib/window.py, lib/draw.py) are the ones all programs of Purple Palm share, copied from
Purple-Palm-Dev-Hub unchanged. What it shows is bin/arch-update-ui in a terminal of its own (lib/vt.py): the very
program that runs in any other terminal, so nothing here can get in the way of an update. Without PyQt6 the window
opens in a terminal of the desktop's and the icon is arch-update's own applet (arch-update-launcher --in-terminal).
"""
import json
import math
import os
import re
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
LAUNCHER = os.path.join(os.path.dirname(HERE), "bin", "arch-update-launcher")

try:
    from PyQt6.QtCore import QEventLoop, QObject, QProcess, QRectF, QSocketNotifier, Qt, QTimer, pyqtClassInfo, pyqtSlot
    from PyQt6.QtDBus import QDBusConnection
    from PyQt6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPixmap
    from PyQt6.QtWidgets import QApplication, QSystemTrayIcon

    import window
except ImportError:
    if __name__ != "__main__" or "--self-test" in sys.argv:
        raise
    os.execv(LAUNCHER, [LAUNCHER, "--in-terminal", *sys.argv[1:]])

import engine  # noqa: E402
import live  # noqa: E402
import vt  # noqa: E402

# ───────────────────────────── the icon ─────────────────────────────

GREY = (124, 135, 166)
COLOURS = {"fresh": (61, 220, 132), "updates": (61, 139, 255), "running": (0, 210, 255), "question": (255, 159, 67),
           "trouble": (255, 92, 122), "unknown": GREY}
# On a grid of 22 by 22, as the icons of the other programs: sharp where a real font turns to mush.
DIGITS = {
    "0": ".###.##.####.####.####.####.####.##.###.", "1": "..##..###...##...##...##...##...##..####",
    "2": ".###.##.##...##..##..##..##...##...#####", "3": "####....##...##.###....##...##...######.",
    "4": "##.####.####.####.#######...##...##...##", "5": "#######...##...####....##...##...######.",
    "6": ".###.##...##...####.##.####.####.##.###.", "7": "#####...##...##..##...##..##...##...##..",
    "8": ".###.##.####.##.###.##.####.####.##.###.", "9": ".###.##.####.####.##.####...##...##.###."}
SLIM = {
    "0": "####.##.##.##.##.####", "1": ".#.##..#..#..#..#.###", "2": "###..#..#####..#..###",
    "3": "###..#..####..#..####", "4": "#.##.##.####..#..#..#", "5": "####..#..###..#..####",
    "6": "####..#..####.##.####", "7": "###..#..#..#..#..#..#", "8": "####.##.#####.##.####",
    "9": "####.##.####..#..####"}
SIGNS = {"fresh": (10, "........##" ".......###" "##....###." "###..###.." ".######..." "..####...." "...##....."),
         "question": (6, ".####." "##..##" "....##" "...##." "..##.." "......" "..##.." "..##.."),
         "trouble": (2, "##" "##" "##" "##" "##" ".." "##" "##"),
         "running": (10, "....##...." "...####..." "..######.." ".###..###." "###....###" "##......##")}


def art(what, n):
    """The drawing inside the box: (cells across, cells down, "#" for each that is filled)."""
    if what == "updates":
        text = str(min(n, 999))
        font, w, h = (DIGITS, 5, 8) if len(text) < 3 else (SLIM, 3, 7)
        rows = [".".join(font[c][y * w:y * w + w] for c in text) for y in range(h)]
        return len(rows[0]), h, "".join(rows)
    w, cells = SIGNS[what]
    return w, len(cells) // w, cells


def picture(what, n=None, sizes=(22, 32, 44, 64)):
    """A box of packages in the colour of the state, and in it what live.look() found."""
    icon = QIcon()
    colour = QColor(*COLOURS[what])
    faint = QColor(colour)
    faint.setAlpha(70)
    for z in sizes:
        pixels = QPixmap(z, z)
        pixels.fill(Qt.GlobalColor.transparent)
        q = QPainter(pixels)
        q.scale(z / 22, z / 22)

        def fill(x, y, w, h, c=colour):
            q.fillRect(QRectF(x, y, w, h), c)

        fill(1, 2, 20, 4)                           # the lid
        fill(2, 6, 2, 13)
        fill(18, 6, 2, 13)
        fill(2, 19, 18, 2)
        if what == "running" and n is not None:     # filled as far as the update is
            fill(5, 7, 12, 11, faint)
            fill(5, 18 - 11 * n, 12, 11 * n)
        elif what != "unknown":
            w, h, cells = art(what, n)
            x, y = 11 - (w + 1) // 2, 12 - h // 2 + (h % 2 == 0)
            for i, cell in enumerate(cells):
                if cell == "#":
                    fill(x + i % w, y + i // w, 1, 1)
        q.end()
        icon.addPixmap(pixels)
    return icon


# ───────────────────────────── what it says ─────────────────────────────

MOST = 40                   # packages named in one submenu
KINDS = (("packages", "Пакеты"), ("aur", "AUR"), ("flatpak", "Flatpak"))


def menu(run, wait, bad, now, following=None):
    """The menu as data. A line is (text, action): the action's name, None for a line that only says something, a list
    for a submenu; "" is a separator. following: when the next check comes."""
    head, more = live.words(run, wait, bad, now)
    if following and not run and following > now + 60 and more.startswith("Проверено"):
        more += f", следующая проверка через {live.span(following - now)}"
    out = [(head, None)] + ([(more, None)] if more else []) + [""]
    if not run:
        for key, name in KINDS:
            if wait[key]:
                items = [(v.replace(" -> ", " → "), "about " + v.split()[0]) for v in wait[key][:MOST]]
                if len(wait[key]) > MOST:
                    items.append((f"и ещё {len(wait[key]) - MOST}", None))
                out.append((f"{name} ({len(wait[key])})", items))
        if out[-1]:
            out.append("")
    # While an update runs the icon stays: with the window hidden there would be no way back to its questions.
    return out + [("Открыть", "show"), ("Проверить обновления", None if run else "check"), "",
                  ("Выход", None if run else "quit")]


class Face(QObject):
    """Keeps the icon of the desk, its tooltip and its menu up to date."""

    def __init__(self, desk):
        super().__init__()
        self.desk = desk
        self.drawn = self.listed = None
        self.bad, self.looked = None, None
        self.following, self.asked, self.checked = None, 0.0, None
        self.systemd = QProcess(self)
        self.systemd.finished.connect(self.heard)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.refresh()

    def refresh(self):
        run, wait, now, icon = live.running(), live.waiting(), time.time(), self.desk.icon
        self.timer.start(1000 if run else 3000)
        self.look_for_trouble()
        self.ask_for_next(now, wait["checked"])
        what = live.look(run, wait, self.bad)
        if what != self.drawn:
            self.drawn = what
            icon.setIcon(picture(*what))
        icon.setToolTip("\n".join(v for v in ("Arch Update",) + live.words(run, wait, self.bad, now) if v))
        lines = menu(run, wait, self.bad, now, self.following)
        if lines != self.listed:
            self.listed = lines
            self.desk.menu.clear()
            self.fill(self.desk.menu, lines)
        relevant = what[0] != "fresh" or self.desk.window is not None or not live.only_when_relevant()
        if self.listed and icon.isVisible() != relevant:
            icon.setVisible(relevant)

    def fill(self, menu, lines):
        for line in lines:
            if not line:
                menu.addSeparator()
                continue
            text, action = line
            text = text.replace("&", "&&")
            if isinstance(action, list):
                self.fill(menu.addMenu(text), action)
                continue
            item = menu.addAction(text)
            item.setEnabled(action is not None)
            if action:
                item.triggered.connect(lambda _, name=action: self.chosen(name))

    def chosen(self, name):
        if name == "check":
            QProcess.startDetached("arch-update", ["--check"])
        elif name.startswith("about "):
            self.about(name.split()[1])
        else:
            getattr(self.desk, name)()

    def about(self, package):
        """The home page of a package, as arch-update's own applet opens it."""
        out = engine.run(["pacman", "-Qi", "--", package], env=dict(os.environ, LC_ALL="C"), timeout=10)
        for line in out.splitlines():
            key, _, url = line.partition(":")
            if key.strip() == "URL" and url.strip().startswith(("http://", "https://")):
                QProcess.startDetached("xdg-open", [url.strip()])

    def look_for_trouble(self):
        """The last update, while it says not to reboot: read again when a journal came or changed."""
        try:
            now = os.stat(engine.logs_dir()).st_mtime_ns
        except OSError:
            now = 0
        if now != self.looked:
            self.looked = now
            try:
                self.bad = engine.unresolved()
            except Exception:           # a summary nobody can read is no reason to have no icon
                self.bad = None

    def ask_for_next(self, now, checked):
        """When arch-update's timer checks next, asked of systemd after every check and every ten minutes."""
        if now - self.asked < 600 and checked == self.checked:
            return
        self.asked, self.checked = now, checked
        self.systemd.start("systemctl", ["--user", "list-timers", "arch-update.timer", "-o", "json"])

    def heard(self, *_):
        try:
            timers = json.loads(bytes(self.systemd.readAllStandardOutput()).decode())
            self.following = timers[0]["next"] / 1e6
        except (ValueError, LookupError, TypeError):
            self.following = None


# ───────────────────────────── the window ─────────────────────────────

MUTED, PICKED = (78, 88, 118), (52, 66, 110)
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
# What another terminal, or the launcher, said about itself: not so in this one.
FOREIGN = ("TERM_PROGRAM", "TERM_PROGRAM_VERSION", "KONSOLE_VERSION", "KONSOLE_DBUS_SESSION", "KONSOLE_DBUS_SERVICE",
           "KONSOLE_DBUS_WINDOW", "VTE_VERSION", "KITTY_WINDOW_ID", "ALACRITTY_WINDOW_ID", "WEZTERM_EXECUTABLE",
           "PTYXIS_VERSION", "WINDOWID", "LINES", "COLUMNS", "NO_COLOR", "ARCH_UPDATE_SYNCED")


class App:
    """bin/arch-update-ui in a terminal of its own, for the window: draw() puts its cells on the window's canvas, what
    is typed goes to it. over() is called once it has ended."""

    fps = 30                                # as many as the UI draws
    COMMAND = [LAUNCHER, "--inside"]
    NOTCH = 3                               # lines for one notch of the wheel, as in other terminals

    def __init__(self, args, over):
        self.args, self.over = args, over
        self.front, self.quit = True, False
        self.prog = self.reader = None      # started with the first frame: only then is the size known
        self.began = self.drew = time.time()
        self.said = self.ended = False      # it wrote something; it has ended and what it wrote is to be read
        self.top, self.blank = 0, vt.Row(1, 0)
        self.anchor = self.tip = None       # the text picked with the mouse: from this cell to that one
        self.held, self.pressed = False, (0.0, None)
        self.flag = os.path.join(live.RUNTIME, f"arch-update-window-{os.getpid()}")
        self.pace, self.timer = None, QTimer()              # None: a file may be left there by a killed process
        self.timer.timeout.connect(self.check)
        self.timer.start(1000)

    # ── the program ──
    def start(self, w, h):
        env = {k: v for k, v in os.environ.items() if k not in FOREIGN}
        env.update(TERM="xterm-256color", COLORTERM="truecolor", ARCH_UPDATE_TERMINAL_USED="arch-update",
                   ARCH_UPDATE_WINDOW=self.flag)
        self.prog = vt.Program([*self.COMMAND, *self.args], w, h, env)
        self.reader = QSocketNotifier(self.prog.fileno(), QSocketNotifier.Type.Read)
        self.reader.activated.connect(self.arrived)

    def arrived(self, *_):
        """Read as it comes, the window hidden or not: a program nobody reads stops at its next line."""
        going = self.prog.read()
        self.said = True
        if going:
            return
        self.reader.setEnabled(False)
        self.prog.hang_up()
        # one that broke has said why in the plain terminal: that stays until a key is pressed
        self.ended = True
        try:
            broke = self.prog.child.wait(1) != 0
        except subprocess.TimeoutExpired:
            broke = False
        if not broke or not any(r.text() for r in self.prog.screen.lines):
            self.over()

    def busy(self):
        """An update runs in this very window."""
        run = live.running()
        return bool(run) and run.get("window") == self.flag

    def close(self):
        """The end of the window: the program's terminal goes, as when any terminal's window is closed."""
        self.timer.stop()
        self.set_pace("")
        if self.reader:
            self.reader.setEnabled(False)
            self.prog.hang_up()
            LEFT.append(self.prog.child)

    def check(self):
        """Once a second. The program may have ended without a word: something it started still has its terminal.
        And one that is not looked at (hidden, minimised, the lid closed) need not draw much."""
        if self.prog and not self.ended and self.prog.child.poll() is not None:
            self.arrived()
        elif time.time() - self.drew > 1:
            self.set_pace("0.5")

    def set_pace(self, seconds):
        """Said to arch-update-ui (live.pace): the seconds between its frames, "" for its own measure."""
        if seconds == self.pace:
            return
        self.pace = seconds
        try:
            if seconds:
                with open(self.flag, "w") as f:
                    f.write(seconds)
            else:
                os.remove(self.flag)
        except OSError:
            pass

    # ── what the window asks for ──
    def draw(self, c, now):
        """The first row stays free: the window's buttons are there."""
        self.drew = now
        self.set_pace("" if self.front else "0.2")          # as often as the window asks when it is not the active one
        h = max(min(c.h, 24), c.h - 1)
        self.top = c.h - h
        if self.prog is None:
            self.start(c.w, h)
        self.prog.resize(c.w, h)
        self.prog.flush()
        if len(self.blank.ch) != c.w:
            self.blank = vt.Row(c.w, 0)
        s = self.prog.screen
        rows = [self.blank] * self.top + s.rows()
        c.ch, c.fg, c.bg, c.bd = ([getattr(r, k) for r in rows] for k in ("ch", "fg", "bg", "bd"))
        if not self.said:
            if now - self.began > 0.7:
                text = f"{SPIN[int(now * 10) % len(SPIN)]} проверка новой версии"
                c.ch[c.h // 2] = list(text.center(c.w))[:c.w]
                c.fg[c.h // 2] = [MUTED] * c.w
        elif s.cursor and not s.back:
            x, y = min(s.x, c.w - 1), s.y + self.top
            c.fg[y], c.bg[y] = c.fg[y][:], c.bg[y][:]
            c.fg[y][x], c.bg[y][x] = c.bg[y][x], vt.FG
        for y, lo, hi in self.picked(c.w):
            c.bg[y] = c.bg[y][:lo] + [PICKED] * (hi - lo) + c.bg[y][hi:]

    def key(self, name):
        """What the window calls a key; the text as it was typed; the clicks and drags of what it knows itself."""
        if name in ("drag", "drop") or name.startswith("right:") or self.prog is None:
            return
        if name in ("wheelup", "wheeldown"):
            self.wheel(name == "wheelup")
        elif name == "ctrl-c" and self.anchor:
            QGuiApplication.clipboard().setText(self.text())
            self.anchor = None
        elif self.ended:
            self.over()
        else:
            self.anchor = None
            self.prog.key(name)

    def paste(self, text):
        if self.prog is not None and not self.ended:
            self.prog.paste(text)

    def wheel(self, up):
        """Through the lines above in the plain terminal; elsewhere as the arrow keys, as other terminals do."""
        if self.prog.screen.alternate:
            for _ in range(self.NOTCH):
                self.prog.key("up" if up else "down")
        else:
            self.prog.screen.scroll_view(self.NOTCH if up else -self.NOTCH)

    # ── text picked with the mouse, as in any terminal: Ctrl+C copies it, the middle button pastes it ──
    def pointer(self, what, x, y):
        if what == "press":
            twice = time.time() - self.pressed[0] < 0.4 and self.pressed[1] == (x, y)
            self.pressed = time.time(), (x, y)
            self.anchor = None
            if y < 3:
                return False                # the rows the window is moved by
            self.held, self.anchor, self.tip = True, (x, y), (x, y)
            if twice:
                self.word(x, y)
            return True
        if not self.held:
            return False
        if what == "move":
            self.tip = max(0, x), max(self.top, y)
        else:
            self.held = False
            if self.anchor == self.tip:
                self.anchor = None
            elif QGuiApplication.clipboard().supportsSelection():
                QGuiApplication.clipboard().setText(self.text(), QGuiApplication.clipboard().Mode.Selection)
        return True

    def word(self, x, y):
        row = "".join(c or " " for c in self.prog.screen.rows()[y - self.top].ch) if self.prog else ""
        if x < len(row) and row[x] != " ":
            lo, hi = row.rfind(" ", 0, x) + 1, (row + " ").find(" ", x)
            self.anchor, self.tip, self.held = (lo, y), (hi - 1, y), True

    def picked(self, w):
        """The picked cells: (row of the canvas, from, to) for each row."""
        if self.anchor is None or self.anchor == self.tip or self.prog is None:
            return
        (x0, y0), (x1, y1) = sorted((self.anchor, self.tip), key=lambda p: (p[1], p[0]))
        for y in range(y0, min(y1, self.prog.screen.h + self.top - 1) + 1):
            lo, hi = x0 if y == y0 else 0, x1 + 1 if y == y1 else w
            if lo < min(hi, w):
                yield y, lo, min(hi, w)

    def text(self):
        rows = self.prog.screen.rows()
        return "\n".join("".join(rows[y - self.top].ch[lo:hi]).rstrip() for y, lo, hi in self.picked(self.prog.screen.w))


LEFT = []                                   # programs whose window is gone and that still end


def reap():
    LEFT[:] = [child for child in LEFT if child.poll() is None]


class Window(window.Window):
    """The common window; closed while an update runs in it, it only hides: the icon shows how that goes and brings
    the window back."""

    def fit(self):
        """However small it is made, and on a screen of any scale, all of the app has room, with a row above it for the
        window's buttons."""
        super().fit()
        (w, h), b, k = window.SMALLEST, self.brush, self.devicePixelRatioF()
        self.setMinimumSize(*(math.ceil(n / k) + 2 * window.MARGIN + 2 for n in (w * b.w, (h + 1) * b.h)))

    def closeEvent(self, e):
        if self.desk.tray and self.app.busy():
            e.ignore()
            self.hide()
            self.desk.say("Обновление продолжается", "Окно открывается щелчком по значку в трее.", "Открыть")
        else:
            super().closeEvent(e)


window.Window = Window                      # the one window.Desk opens


# ───────────────────────────── the program ─────────────────────────────

NAME = "org.cactus.ArchUpdate"


@pyqtClassInfo("D-Bus Interface", NAME)
class Door(QObject):
    """What install.sh asks of the running icon, besides what every desk answers (window.Desk)."""

    def __init__(self, desk):
        super().__init__()
        self.desk = desk

    @pyqtSlot()
    def renew(self):
        QTimer.singleShot(0, self.desk.renew)

    @pyqtSlot(result=bool)
    def shown(self):
        return self.desk.tray and self.desk.icon.isVisible()


class NoIcon:
    """The demo has none."""
    show = hide = lambda self: None

    @staticmethod
    def isVisible():
        return False


class Desk(window.Desk):
    """The icon and the window in one program; a second start asks the first one to show the window."""

    def __init__(self, args):
        self.args = [a for a in args if a != "--tray"]
        self.demo = "--demo" in args
        super().__init__("arch-update", "Arch Update", NAME + ".Demo" * self.demo, self.fresh, "archupdate", LAUNCHER)
        self.wanted = "--tray" in args or wanted()
        self.old = self.leaving = False         # a new version is installed; quit() was called
        self.face = None
        if self.demo:
            self.icon = NoIcon()

    def fresh(self):
        reap()
        return App(self.args, self.over)

    @property
    def tray(self):
        return not self.demo and QSystemTrayIcon.isSystemTrayAvailable()

    def run(self):
        if not self.demo:
            # arch-update's own icon, started from somewhere else, makes way for this one
            QProcess.startDetached("pkill", ["-x", "-u", str(os.getuid()), "arch-update-tra"])
            self.face = Face(self)
            self.more = Door(self)
            window.bus.registerObject("/icon", self.more, QDBusConnection.RegisterOption.ExportAllSlots)
            # started after login on a desktop without a tray (a panel may take its time): nothing to show an icon in
            QTimer.singleShot(60000, lambda: self.tray or self.window or self.quit())
        super().run()

    def show(self):
        super().show()
        os.environ.pop("XDG_ACTIVATION_TOKEN", None)        # the leave to come to the front was good for once
        if self.face:
            self.face.refresh()

    def over(self):
        """The program in the window has ended, and so does the window, hidden or not."""
        if self.window:
            self.window.hide()
            self.closed()

    def closed(self):
        super().closed()                                    # without a tray that is the end of the program
        reap()
        if self.leaving:
            return
        if self.old:
            self.renew()
        elif not self.wanted:                               # the icon is switched off: it was here for the window
            self.quit()
        elif self.face:
            self.face.refresh()

    def quit(self):
        self.leaving = True
        super().quit()

    def renew(self):
        """A new version is installed: this program becomes it, once no window is open."""
        self.old = True
        if self.window is None and not self.leaving:
            self.icon.hide()
            window.bus.unregisterService(self.address)      # answered by the bus: the new one finds the name free
            os.execv(LAUNCHER, [LAUNCHER, "--tray"])


def wanted():
    """The icon comes after login (the entry is there and not switched off): then it stays without a window too."""
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    try:
        with open(os.path.join(config, "autostart", "arch-update-tray.desktop"), encoding="utf-8") as f:
            return not re.search(r"(?im)^(Hidden=true|X-GNOME-Autostart-enabled=false)", f.read())
    except (OSError, ValueError):
        return False


def has_screen():
    """There is a desktop to show anything on (Qt ends the program at once where there is none)."""
    if os.environ.get("QT_QPA_PLATFORM"):
        return True
    way, x = os.environ.get("WAYLAND_DISPLAY"), os.environ.get("DISPLAY", "")
    here = re.match(r"(?:unix)?:(\d+)", x)
    doors = [os.path.join(live.RUNTIME, way)] if way else []
    if here:
        doors += [f"/tmp/.X11-unix/X{here[1]}", f"\0/tmp/.X11-unix/X{here[1]}"]
    for door in doors:                          # left over from a session that is gone, a name says nothing
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            try:
                s.connect(door)
                return True
            except OSError:
                pass
    return bool(x) and not here                 # the screen of another computer


def self_test(qt):
    """Everything drawn once, without a screen: the icon in all its states, its menu, a program in the window."""
    now = time.time()
    wait = {"packages": ["mesa 1:26.2.5-1 -> 1:26.2.6-1"] * (MOST + 1), "aur": [], "flatpak": [], "checked": now - 90}
    for run in (None, {"mode": "manual", "state": "running", "done": 0.42}, {"mode": "auto", "state": "question", "done": None}):
        for bad in (None, {"problems": ["ядро не записалось — НЕ перезагружайся"]}):
            for some in (wait, dict(wait, packages=[]), dict(wait, checked=None)):
                assert not picture(*live.look(run, some, bad)).isNull()
                assert menu(run, some, bad, now, now + 3600)[-1][0] == "Выход"
    done = []
    app = App([], lambda: done.append(1))
    app.COMMAND = ["printf", "\\033[1;34mArch\\033[0m Update ✓\\n"]
    canvas = window.Canvas(84, 25)
    while not done and time.time() - now < 20:
        app.draw(canvas, time.time())
        qt.processEvents(QEventLoop.ProcessEventsFlag.WaitForMoreEvents, 50)
    app.draw(canvas, time.time())
    app.close()
    assert done and "".join(canvas.ch[1]).rstrip() == "Arch Update ✓", canvas.ch[1]
    assert canvas.fg[1][0] == vt.ANSI16[4] and canvas.bd[1][0] and not canvas.bd[1][5]
    assert not window.picture(canvas, 1).isNull()
    print("tray: self-test ok")


def main():
    args = sys.argv[1:]
    if "--self-test" in args:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    elif not (has_screen() and window.bus.isConnected()):       # the icon and a second start meet on the session bus
        if "--tray" in args:
            sys.exit(1)
        os.execv(LAUNCHER, [LAUNCHER, "--in-terminal", *args])
    qt = QApplication(sys.argv[:1])
    if "--self-test" in args:
        self_test(qt)
        sys.stdout.flush()
        os._exit(0)                             # no tidying up, as window.Desk.run
    desk = Desk(args)
    if desk.first():
        desk.run()


if __name__ == "__main__":
    main()
