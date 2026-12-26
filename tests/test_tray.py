#!/usr/bin/env python3
"""Tests of the app on the desktop: its window, its icon in the tray and what the icon knows.

Terminal: lib/vt.py, the terminal inside the window, shows what any terminal shows. The demo of arch-update-ui and
real pacman output are read by it and by pyte, cut anywhere, and every cell is compared: the letter, both colours,
bold. What pyte does otherwise than a terminal has expected screens of its own here. Program: what is typed reaches the
program as from any keyboard, and its end is seen though something it started still has its terminal.
Live: the file an update keeps for the icon (lib/live.py), a stale one, the updates arch-update's check left, the words.
Look, Inside, Whole need PyQt6 and are skipped without it; no screen is needed. Look: the icon and its menu in every
state. Inside: the program in the window (its cells, keys, text picked with the mouse, its end). Whole: the desk — a
window closed while an update runs in it only hides, one icon a user, a new version taken once the window is closed;
on a session bus of its own (dbus-run-session; skipped without it).

  python3 tests/test_tray.py
Needs python-pexpect and python-pyte.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
UI = os.path.join(ROOT, "bin", "arch-update-ui")
HOME = os.environ["HOME"] = tempfile.mkdtemp(prefix="arch-update-tray-test-")   # before the import: nothing of the
os.environ["XDG_RUNTIME_DIR"] = HOME                                            # machine's own is read or written
for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "ARCH_UPDATE_WINDOW", "WAYLAND_DISPLAY", "DISPLAY"):
    os.environ.pop(name, None)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, os.path.join(ROOT, "lib"))
import live  # noqa: E402
import vt  # noqa: E402

try:
    import PyQt6.QtDBus  # noqa: F401
    import PyQt6.QtWidgets
    import tray
    QT = PyQt6.QtWidgets.QApplication([])
except ImportError:
    tray = None


def tearDownModule():
    shutil.rmtree(HOME, ignore_errors=True)


def wait_for(what, seconds=10):
    """what() as soon as it is true, or its last answer."""
    end = time.monotonic() + seconds
    while not (got := what()) and time.monotonic() < end:
        time.sleep(0.02)
    return got


# ───────────────────────────── the terminal ─────────────────────────────

class Terminal(unittest.TestCase):

    def seen(self, data, w=12, h=4):
        s = vt.Screen(w, h)
        s.feed(data.encode() if isinstance(data, str) else data)
        return s

    def lines(self, data, w=12, h=4):
        return [r.text() for r in self.seen(data, w, h).rows()]

    def assertSame(self, screen, other, when):
        """Every cell of ours and of pyte's: the letter, the colours, bold."""
        for y, row in enumerate(screen.rows()):
            theirs = other.buffer[y]
            for x in range(screen.w):
                cell = theirs[x]
                fg, bg = (self.colour(cell.fg, vt.FG), self.colour(cell.bg, vt.BG))
                if cell.reverse:
                    fg, bg = bg, fg
                ours = (row.ch[x], row.bg[x]) + ((row.fg[x], row.bd[x]) if row.ch[x] != " " else ())
                want = (cell.data, bg) + ((fg, cell.bold) if cell.data != " " else ())
                self.assertEqual(ours, want, f"{when}: row {y}, column {x}: {row.text()!r}")

    @staticmethod
    def colour(name, default):
        import pyte.graphics
        if name == "default":
            return default
        names = ["black", "red", "green", "brown", "blue", "magenta", "cyan", "white"]
        bright = [v for v in pyte.graphics.FG_AIXTERM.values()]
        if name in names:
            return vt.ANSI16[names.index(name)]
        if name in bright:
            return vt.ANSI16[8 + bright.index(name)]
        return tuple(int(name[i:i + 2], 16) for i in (0, 2, 4))

    def test_the_whole_interface_looks_as_in_any_terminal(self):
        # the demo from its splash into the update: every frame drawn over the one before
        import pyte
        w, h = 100, 34
        other = pyte.Screen(w, h)
        stream = pyte.ByteStream(other)
        env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor", LANG="C.UTF-8", ARCH_UPDATE_UI_FPS="10")
        p = vt.Program([sys.executable, UI, "--demo"], w, h, env)
        self.addCleanup(p.end)
        ours = p.screen.feed

        def both(data):
            for at in range(0, len(data), 997):         # cut anywhere, inside a sequence or a letter too
                ours(data[at:at + 997])
                stream.feed(data[at:at + 997])
        p.screen.feed = both
        end, compared, stages = time.monotonic() + 60, 0, []
        steps = [("Обновить автоматически", "enter"), ("Скачиваю пакеты", None)]
        while steps and time.monotonic() < end:
            time.sleep(0.15)
            self.assertTrue(p.read(), "the demo ended")
            if p.screen.held is not None or p.screen.rest or p.screen.decode(b"") or stream.utf8_decoder.getstate()[0]:
                continue                                # in the middle of a frame
            self.assertSame(p.screen, other, stages[-1:] or "the splash")
            compared += 1
            if any(steps[0][0] in r.text() for r in p.screen.rows()):
                what, key = steps.pop(0)
                stages.append(what)
                if key:
                    p.key(key)
        self.assertEqual(steps, [], "\n".join(r.text() for r in p.screen.rows()))
        self.assertGreater(compared, 10)

    def test_pacmans_parallel_downloads_look_as_in_a_terminal(self):
        import pyte
        with open(os.path.join(ROOT, "tests", "data", "pacman-parallel-downloads.raw"), "rb") as f:
            raw = f.read()
        other = pyte.Screen(68, 24)
        stream = pyte.ByteStream(other)
        s = vt.Screen(68, 24)
        for at in range(0, len(raw), 701):
            s.feed(raw[at:at + 701])
            stream.feed(raw[at:at + 701])
            self.assertSame(s, other, f"after {at} bytes")

    def test_text_and_the_cursor(self):
        for data, want in (
                ("one\r\ntwo\ttab", ["one", "two     tab", "", ""]),
                ("abcdefghijklmno", ["abcdefghijkl", "mno", "", ""]),                # wraps at the edge
                ("\x1b[?7labcdefghijklmno", ["abcdefghijko", "", "", ""]),           # and does not when told so
                ("1\r\n2\r\n3\r\n4\r\n5", ["2", "3", "4", "5"]),                     # scrolls
                ("abc\rX\x1b[2CY", ["XbcY", "", "", ""]),
                ("\x1b[3;5Hhere\x1b[1;1Hthere", ["there", "", "    here", ""]),
                ("abcdef\x1b[3D\x1b[K", ["abc", "", "", ""]),
                ("abcdef\x1b[3D\x1b[1K", ["    ef", "", "", ""]),
                ("abcdef\x1b[4D\x1b[2P", ["abef", "", "", ""]),
                ("abcdef\x1b[4D\x1b[2@", ["ab  cdef", "", "", ""]),
                ("abcdef\x1b[4D\x1b[2X", ["ab  ef", "", "", ""]),
                ("a\r\nb\r\nc\x1b[2;1H\x1b[L", ["a", "", "b", "c"]),
                ("a\r\nb\r\nc\x1b[1;1H\x1b[M", ["b", "c", "", ""]),
                ("a\r\nb\r\nc\r\nd\x1b[2;3r\x1b[3;1H\n", ["a", "c", "", "d"]),       # only between the margins
                ("a\r\nb\x1b[1;1H\x1bM", ["", "a", "b", ""]),
                ("-\x1b[5b", ["------", "", "", ""]),                                # the letter before, again
                ("\x1b(0lqk\x1b(B x", ["┌─┐ x", "", "", ""]),                        # the line-drawing set
                ("\x1b]0;a title\x07shown", ["shown", "", "", ""]),
                ("\x1b]8;;https://example.org\x1b\\link\x1b]8;;\x1b\\", ["link", "", "", ""]),
                ("a\x1b[?1049hb\x1b[?1049lc", ["ac", "", "", ""]),                   # the other screen and back
                ("full\x1b[2J\x1b[Hnew", ["new", "", "", ""])):
            with self.subTest(data=data):
                self.assertEqual(self.lines(data), want)

    def test_letters_of_every_width(self):
        s = self.seen("日本e\u0301\u200b!")                           # two cells each; an accent joins its letter
        row = s.rows()[0]
        self.assertEqual(row.ch[:7], ["日", " ", "本", " ", "é", "!", " "])
        self.assertEqual(self.lines("abcdefghijk日"), ["abcdefghijk", "日", "", ""])        # no room for its other half
        self.assertEqual(self.lines("日本\x1b[1;2Hx"), [" x本", "", "", ""])              # half of it written over

    def test_a_letter_cut_in_two_is_read_whole(self):
        s = vt.Screen(12, 2)
        for byte in "Ё\x1b[1;31mж\x1b[0m".encode():
            s.feed(bytes([byte]))
        self.assertEqual(s.rows()[0].ch[:2], ["Ё", "ж"])
        self.assertEqual((s.rows()[0].fg[1], s.rows()[0].bd[1]), (vt.ANSI16[1], True))

    def test_colours(self):
        for codes, fg, bg in (("38;2;1;2;3", (1, 2, 3), vt.BG), ("48:2::4:5:6", vt.FG, (4, 5, 6)),
                              ("38;5;196;44", (255, 0, 0), vt.ANSI16[4]), ("93", vt.ANSI16[11], vt.BG),
                              ("31;7", vt.BG, vt.ANSI16[1]), ("8", vt.BG, vt.BG),
                              ("4:3;32", vt.ANSI16[2], vt.BG), ("31;39;42;49", vt.FG, vt.BG)):
            with self.subTest(codes=codes):
                row = self.seen(f"\x1b[{codes}mx").rows()[0]
                self.assertEqual((row.fg[0], row.bg[0]), (fg, bg))
        self.assertEqual(self.seen("\x1b[44m\x1b[K").rows()[0].bg, [vt.ANSI16[4]] * 12)      # erased in the colour set

    def test_nothing_it_does_not_know_is_shown_or_stops_it(self):
        self.assertEqual(self.lines("\x1b[>1u\x1b[?9999h\x1b[5 q\x1bP+q544e\x1b\\\x1b[<35;1;1M\x1b%Gok"), ["ok", "", "", ""])
        self.assertEqual(self.lines("\x1b\x01ok", 6, 1), ["ok"])

    def test_it_answers_what_programs_ask(self):
        said = []
        s = vt.Screen(20, 5, said.append)
        s.feed(b"\x1b[3;4H\x1b[6n\x1b[c\x1b[5n")
        self.assertEqual(said, [b"\x1b[3;4R", b"\x1b[?6c", b"\x1b[0n"])

    def test_a_frame_held_back_is_shown_whole(self):
        s = self.seen("before")
        s.feed(b"\x1b[?2026h\x1b[2J\x1b[Haf")
        self.assertEqual(s.rows()[0].text(), "before")
        s.feed(b"ter\x1b[?2026l")
        self.assertEqual(s.rows()[0].text(), "after")
        s.feed(b"\x1b[?2026h\rlost")                                    # a program killed in the middle of one
        self.assertEqual(s.rows()[0].text(), "after")
        s.held -= vt.HELD
        self.assertEqual(s.rows()[0].text(), "lostr")

    def test_what_scrolled_off_can_be_read(self):
        s = self.seen("".join(f"{i}\r\n" for i in range(10)))
        self.assertEqual([r.text() for r in s.rows()], ["7", "8", "9", ""])
        s.scroll_view(3)
        self.assertEqual([r.text() for r in s.rows()], ["4", "5", "6", "7"])
        s.feed(b"10\r\n11\r\n")                                         # it stays where the user reads
        self.assertEqual([r.text() for r in s.rows()], ["4", "5", "6", "7"])
        s.scroll_view(-99)
        self.assertEqual([r.text() for r in s.rows()], ["9", "10", "11", ""])
        s.feed(b"\x1b[?1049h")
        s.scroll_view(3)                                                # a full-screen program has nothing above
        self.assertEqual([r.text() for r in s.rows()], [""] * 4)

    def test_another_size(self):
        s = self.seen("one\r\ntwo\r\nthree\r\nfour")
        s.resize(4, 2)                                                  # the line with the cursor stays
        self.assertEqual([r.text() for r in s.rows()], ["thre", "four"])
        s.feed(b"!")
        s.resize(8, 5)
        self.assertEqual([r.text() for r in s.rows()], ["four", "!", "", "", ""])
        self.assertTrue(all(len(r.ch) == len(r.fg) == len(r.bg) == len(r.bd) == 8 for r in s.rows()))

    def test_a_line_that_did_not_change_is_the_same_object(self):
        s = self.seen("one\r\ntwo")                                     # the window draws only the others
        a = s.rows()[:]
        s.feed(b"!")
        b = s.rows()
        self.assertIs(a[0], b[0])
        self.assertIsNot(a[1], b[1])
        self.assertEqual((a[1].text(), b[1].text()), ("two", "two!"))


class Program(unittest.TestCase):

    def start(self, code, w=60, h=8):
        """A Python program in a terminal of its own."""
        p = vt.Program([sys.executable, "-c", code], w, h, dict(os.environ, TERM="xterm-256color", LANG="C.UTF-8"))
        self.addCleanup(p.end)
        return p

    def shows(self, p, text, seconds=10):
        def there():
            p.read()
            return text in "\n".join(r.text() for r in p.screen.rows())
        self.assertTrue(wait_for(there, seconds), f"{text!r} not in {[r.text() for r in p.screen.rows()]}")

    # echoes what is typed, as Python shows bytes
    ECHO = ("import os, sys, tty\ntty.setraw(0)\nsys.stdout.write(sys.argv[1] if len(sys.argv) > 1 else '')\n"
            "print('ready', end='\\r\\n', flush=True)\n"
            "while (d := os.read(0, 99)) != b'\\x04':\n    print(d, end='\\r\\n', flush=True)\n")

    def test_what_is_typed(self):
        p = self.start(self.ECHO, h=30)
        self.shows(p, "ready")
        for key, sent in (("a", b"a"), ("ы", "ы".encode()), ("enter", b"\r"), ("space", b" "), ("backspace", b"\x7f"),
                          ("esc", b"\x1b"), ("up", b"\x1b[A"), ("end", b"\x1b[F"), ("pgdn", b"\x1b[6~"),
                          ("backtab", b"\x1b[Z"), ("f5", b"\x1b[15~"), ("ctrl-c", b"\x03"), ("ctrl-]", b"\x1d"),
                          ("ctrl]", b"\x1d")):
            with self.subTest(key=key):
                p.key(key)
                self.shows(p, repr(sent))
                p.screen.feed(b"\x1b[2J\x1b[H")
        p.paste("two\nlines")
        self.shows(p, repr(b"two\rlines"))

    def test_a_program_can_ask_for_other_keys_and_a_marked_paste(self):
        p = self.start("import sys\nsys.argv[1:] = ['\\x1b[?1h\\x1b[?2004h']\n" + self.ECHO)
        self.shows(p, "ready")
        p.key("up")
        self.shows(p, repr(b"\x1bOA"))
        p.paste("x\x1b[201~y")                                          # what is pasted cannot end the paste itself
        self.shows(p, repr(b"\x1b[200~x[201~y\x1b[201~"))

    def test_its_size_follows_the_window(self):
        p = self.start("import os, signal, time\n"
                       "signal.signal(signal.SIGWINCH, lambda *_: print(*os.get_terminal_size(), flush=True))\n"
                       "print('ready', flush=True)\nwhile True: time.sleep(1)")
        self.shows(p, "ready")
        p.resize(44, 9)
        self.shows(p, "44 9")

    def test_its_end_and_its_exit_status(self):
        p = self.start("print('bye'); raise SystemExit(3)")
        self.assertTrue(wait_for(lambda: not p.read()))
        self.assertEqual(p.screen.rows()[0].text(), "bye")
        self.assertEqual(p.end(), 3)
        p.resize(44, 9)                                                  # it can still be looked at, in any size
        self.assertEqual([len(r.ch) for r in p.screen.rows()], [44] * 9)
        self.assertEqual(p.screen.rows()[0].text(), "bye")

    def test_its_end_though_something_it_started_goes_on(self):
        # what an update started can keep the terminal it was given for as long as it runs
        p = self.start("import subprocess\nprint(subprocess.Popen(['sleep', '60'], start_new_session=True).pid)")
        self.assertTrue(wait_for(lambda: p.child.poll() is not None))
        self.assertFalse(p.read())
        os.kill(int(p.screen.rows()[0].text()), signal.SIGKILL)

    def test_closed_as_any_terminals_window(self):
        p = self.start("import signal, sys, time\nsignal.signal(signal.SIGHUP, lambda *_: sys.exit(7))\n"
                       "print('ready', flush=True)\nwhile True: time.sleep(1)")
        self.shows(p, "ready")
        self.assertEqual(p.end(), 7)

    def test_a_flood_does_not_keep_the_window_waiting(self):
        p = self.start("while True: print('x' * 50)")
        wait_for(lambda: p.read(1) and p.screen.rows()[0].text())
        began = time.monotonic()
        self.assertTrue(p.read(1 << 16))
        self.assertLess(time.monotonic() - began, 2)


# ───────────────────────────── what the icon knows ─────────────────────────────

class Live(unittest.TestCase):

    def setUp(self):
        self.state = live.upstream_state()
        os.makedirs(self.state, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.state)

    def left(self, name, text):
        """What arch-update's check left in its state folder."""
        with open(os.path.join(self.state, name), "w") as f:
            f.write(text)

    def test_an_update_from_its_beginning_to_its_end(self):
        seen = []

        @live.shown
        def run(view, manual=False, demo=False):
            seen.append(live.running())
            live.LIVE.tell(state="question")
            seen.append(live.running())
            live.LIVE.tell(state="running")
            live.LIVE.wrote -= live.EVERY
            live.LIVE.progress(lambda: 0.4567)
            live.LIVE.progress(lambda: self.fail("asked more than once a second"))
            seen.append(live.running())
            raise KeyboardInterrupt

        self.assertIsNone(live.running())
        with self.assertRaises(KeyboardInterrupt):
            run(None, manual=True)
        self.assertIsNone(live.running())                               # however it ended
        self.assertEqual([(f["mode"], f["state"], f["done"]) for f in seen],
                         [("manual", "running", None), ("manual", "question", None), ("manual", "running", 0.46)])
        seen.clear()
        with self.assertRaises(KeyboardInterrupt):
            run(None, demo=True)
        self.assertEqual(seen, [None, None, None])                      # a demo is no update

    def test_a_file_left_by_a_killed_update_says_nothing(self):
        live.LIVE.begin("auto")
        self.addCleanup(live.LIVE.end)
        with open(live.FILE) as f:
            facts = json.load(f)
        for wrong in (dict(facts, born=facts["born"] - 1), dict(facts, pid=2 ** 22 + 1), {}, []):    # its pid is another's
            with self.subTest(wrong=wrong), open(live.FILE, "w") as f:
                json.dump(wrong, f)
                f.flush()
                self.assertIsNone(live.running())
        with open(live.FILE, "w") as f:
            f.write("{")
        self.assertIsNone(live.running())

    def test_the_updates_that_wait(self):
        self.assertEqual(live.waiting(), {"packages": [], "aur": [], "flatpak": [], "checked": None})
        self.left("last_updates_check", "mesa 1-1 -> 1-2\nlinux 7-1 -> 7-2\nyay 13-1 -> 13-2\norg.gimp.GIMP\n")
        self.left("last_updates_check_aur", "yay 13-1 -> 13-2\n")
        self.left("last_updates_check_flatpak", "org.gimp.GIMP\n")
        self.left("last_updates_check_time", "1798270000\n")
        self.assertEqual(live.waiting(), {"packages": ["mesa 1-1 -> 1-2", "linux 7-1 -> 7-2"],
                                          "aur": ["yay 13-1 -> 13-2"], "flatpak": ["org.gimp.GIMP"],
                                          "checked": 1798270000})
        self.left("last_updates_check_time", "")                        # its applet makes the files before any check
        self.assertIsNone(live.waiting()["checked"])
        os.remove(os.path.join(self.state, "last_updates_check_time"))   # arch-update before 4.5 has no such file
        self.assertAlmostEqual(live.waiting()["checked"], time.time(), delta=60)

    WAIT = {"packages": ["a 1 -> 2"], "aur": ["b 1 -> 2"], "flatpak": [], "checked": 1000}
    BAD = {"problems": ["нет /boot/initramfs-linux.img — НЕ перезагружайся, система не загрузится"]}

    def test_what_needs_the_user_comes_first(self):
        run = {"mode": "auto", "state": "running", "done": 0.5}
        for facts, want in (((dict(run, state="question"), self.WAIT, self.BAD), ("question", None)),
                            ((run, self.WAIT, self.BAD), ("running", 0.5)),
                            ((None, self.WAIT, self.BAD), ("trouble", None)),
                            ((None, self.WAIT, None), ("updates", 2)),
                            ((None, dict(self.WAIT, packages=[], aur=[]), None), ("fresh", None)),
                            ((None, dict(self.WAIT, checked=None), None), ("unknown", None))):
            self.assertEqual(live.look(*facts), want)

    def test_the_words(self):
        run = {"mode": "manual", "state": "running", "done": 0.07}
        for facts, want in (
                ((run, self.WAIT, None), ("Идёт обновление: 7 %", "Ручной режим, вопросы в окне программы")),
                ((dict(run, mode="auto", done=None), self.WAIT, None), ("Идёт обновление", "")),
                ((dict(run, state="question"), self.WAIT, None),
                 ("Обновление ждёт ответа", "Ответить можно в окне программы")),
                ((None, self.WAIT, self.BAD),
                 ("Последнее обновление: НЕ перезагружайся", "нет /boot/initramfs-linux.img")),
                ((None, self.WAIT, None), ("Доступны 2 обновления", "Проверено 5 минут назад")),
                ((None, dict(self.WAIT, packages=[], aur=[]), None), ("Система обновлена", "Проверено 5 минут назад")),
                ((None, dict(self.WAIT, checked=None), None), ("Обновления ещё не проверялись", ""))):
            self.assertEqual(live.words(*facts, now=1310), want)
        for n, said in ((1, "Доступно 1 обновление"), (4, "Доступны 4 обновления"), (11, "Доступно 11 обновлений"),
                        (21, "Доступно 21 обновление"), (112, "Доступно 112 обновлений")):
            self.assertEqual(live.words(None, dict(self.WAIT, packages=["x 1 -> 2"] * n, aur=[]), None, 1000)[0], said)
        for seconds, said in ((0, "только что"), (60, "1 минуту назад"), (7300, "2 часа назад"), (86400 * 5, "5 дней назад")):
            self.assertEqual(live.ago(seconds), said)

    def test_how_rarely_the_window_wants_a_frame(self):
        flag = os.path.join(HOME, "arch-update-window-1")
        self.addCleanup(setattr, live, "WINDOW", live.WINDOW)
        self.assertIsNone(live.pace())                                  # any other terminal
        live.WINDOW = flag
        self.assertIsNone(live.pace())                                  # the user looks at it
        for text, want in (("0.5", 0.5), ("60", 1.0), ("", None), ("x", None)):
            with open(flag, "w") as f:
                f.write(text)
            self.assertEqual(live.pace(), want)
        os.remove(flag)

    def test_arch_updates_own_setting_for_the_icon(self):
        self.assertFalse(live.only_when_relevant())
        conf = os.path.join(HOME, ".config", "arch-update")
        os.makedirs(conf)
        self.addCleanup(shutil.rmtree, conf)
        for text, want in (("#ShowTrayWhenRelevant\n", False), ("KeepOldPackages=2\nShowTrayWhenRelevant\n", True)):
            with open(os.path.join(conf, "arch-update.conf"), "w") as f:
                f.write(text)
            self.assertEqual(live.only_when_relevant(), want)


# ───────────────────────────── the icon and the window ─────────────────────────────

def turn(until=lambda: False, seconds=10):
    """Qt's events, until something is so."""
    end = time.monotonic() + seconds
    while not (got := until()) and time.monotonic() < end:
        QT.processEvents()
        time.sleep(0.01)
    return got


@unittest.skipIf(tray is None, "no python-pyqt6")
class Look(unittest.TestCase):

    def pixels(self, what, n=None, size=22):
        return tray.picture(what, n).pixmap(size, size).toImage()

    def test_every_state_has_a_picture_of_its_own(self):
        states = [("fresh", None), ("question", None), ("trouble", None), ("unknown", None), ("running", None),
                  ("running", 0.0), ("running", 0.5), ("running", 1.0)] + [("updates", n) for n in (1, 7, 10, 42, 128, 999)]
        for size in (22, 24, 32, 44, 48, 66):
            seen = [self.pixels(*s, size=size) for s in states]
            self.assertTrue(all((p.width(), p.height()) == (size, size) for p in seen))
            for i, a in enumerate(seen):
                self.assertFalse(any(a == b for b in seen[i + 1:]), (states[i], size))
        self.assertEqual(self.pixels("updates", 999), self.pixels("updates", 5000))      # no room for a fourth digit

    def test_the_sign_stands_in_the_arch(self):
        for what, n in [(k, None) for k in tray.SIGNS] + [("updates", n) for n in range(1000)]:
            w, h, cells = tray.art(what, n)
            self.assertEqual((len(cells), w % 2), (w * h, 0), (what, n))
            grid = tray.points(what, n)
            logo, sign = ({cell for cell, own in grid.items() if own is which} for which in (True, False))
            self.assertEqual(len(sign), cells.count("#"), (what, n))
            self.assertTrue(all(1 <= v <= 20 for cell in grid for v in cell), (what, n))
            self.assertEqual(logo, {(21 - x, y) for x, y in logo}, (what, n))
            # its feet and its top are always there, and nothing touches the sign
            self.assertLessEqual({(1, 20), (20, 20), (10, 1), (11, 1), (10, 10), (11, 10)}, logo, (what, n))
            for x, y in sign:
                self.assertFalse(logo & {(x + i, y + j) for i in (-1, 0, 1) for j in (-1, 0, 1)}, (what, n))

    def test_the_level_rises_with_the_update(self):
        def filled(n):
            p = self.pixels("running", n)
            return sum(p.pixelColor(x, y).alpha() == 255 for x in range(22) for y in range(22))
        full = [filled(n) for n in (0, 0.25, 0.5, 0.75, 1)]
        self.assertEqual(full, sorted(set(full)))
        self.assertEqual((full[0], full[-1]), (0, len(tray.points("unknown"))))

    def test_the_pictures_in_files_are_the_same_drawing(self):
        # the app's icon, and the two of arch-update's own applet
        def cells(path):
            """The cells an outline of level and upright steps goes round."""
            out = set()
            for loop in path.split("z")[:-1]:
                x, y = top = tuple(map(int, re.match(r"M(\d+) (\d+)", loop).groups()))
                for way, by in re.findall(r"([hv])(-?\d+)", loop) + [("v", None)]:
                    if way == "h":
                        x += int(by)
                        continue
                    to = top[1] if by is None else y + int(by)
                    for row in range(min(y, to), max(y, to)):
                        out ^= {(i, row) for i in range(x, 22)}
                    y = to
                self.assertEqual((x, y), top)
            return out

        for name, what in (("archupdate", "unknown"), ("arch-update-blue", "fresh"),
                           ("arch-update_updates-available-blue", "running")):
            with open(os.path.join(ROOT, "share", "icons", name + ".svg"), encoding="utf-8") as f:
                logo, *sign = re.findall(r' d="([^"]+)"', f.read())
            grid = tray.points(what)
            self.assertEqual(cells(logo), {c for c, own in grid.items() if own}, name)
            self.assertEqual(cells("".join(sign)), {c for c, own in grid.items() if not own}, name)

    WAIT = {"packages": [f"p{i} 1-1 -> 1-2" for i in range(45)], "aur": ["yay 1 -> 2"], "flatpak": [], "checked": 1000}

    def test_the_menu(self):
        lines = tray.menu(None, self.WAIT, None, 1300, 1000 + 3 * 3600)
        self.assertEqual(lines[:3], [("Доступно 46 обновлений", None),
                                     ("Проверено 5 минут назад, следующая проверка через 2 часа", None), ""])
        packages, aur = lines[3], lines[4]
        self.assertEqual((packages[0], len(packages[1]), packages[1][0], packages[1][-1]),
                         ("Пакеты (45)", 41, ("p0 1-1 → 1-2", "about p0"), ("и ещё 5", None)))
        self.assertEqual(aur, ("AUR (1)", [("yay 1 → 2", "about yay")]))
        self.assertEqual(lines[5:], ["", ("Открыть", "show"), ("Проверить обновления", "check"), "", ("Выход", "quit")])
        nothing = dict(self.WAIT, packages=[], aur=[])
        self.assertEqual(tray.menu(None, nothing, None, 1000),
                         [("Система обновлена", None), ("Проверено только что", None), "", ("Открыть", "show"),
                          ("Проверить обновления", "check"), "", ("Выход", "quit")])
        # while an update runs the icon stays: with the window hidden there is no other way back to its questions
        run = {"mode": "auto", "state": "running", "done": 0.5}
        self.assertEqual(tray.menu(run, self.WAIT, None, 1000),
                         [("Идёт обновление: 50 %", None), "", ("Открыть", "show"), ("Проверить обновления", None), "",
                          ("Выход", None)])


@unittest.skipIf(tray is None, "no python-pyqt6")
class Inside(unittest.TestCase):
    """tray.App: a program in the window, drawn on the window's canvas."""

    def app(self, code, w=84, h=25):
        app = tray.App([], None)
        app.COMMAND = [sys.executable, "-c", code]
        self.canvas = tray.window.Canvas(w, h)
        self.addCleanup(app.close)
        self.app_ = app
        return app

    def shows(self, text, times=1):
        def there():
            self.app_.draw(self.canvas, time.time())
            return "\n".join("".join(row) for row in self.canvas.ch).count(text) >= times
        self.assertTrue(turn(there), "\n".join("".join(row).rstrip() for row in self.canvas.ch))

    def row(self, y):
        return "".join(self.canvas.ch[y]).rstrip()

    SHOW = ("import sys, tty, os\ntty.setraw(0)\n"
            "print('\\x1b[?25l\\x1b[1;34mfirst\\x1b[0m line\\r\\n  second one\\r\\nthird', end='\\r\\n', flush=True)\n"
            "while (d := os.read(0, 99)) != b'q':\n    print(d, end='\\r\\n', flush=True)\n")

    def test_the_first_row_stays_free_for_the_windows_buttons(self):
        self.app(self.SHOW)
        self.shows("third")
        self.assertEqual([self.row(y) for y in range(4)], ["", "first line", "  second one", "third"])
        self.assertEqual((self.canvas.fg[1][0], self.canvas.bd[1][0], self.canvas.bd[1][6]), (vt.ANSI16[4], True, False))
        # a window of 84 by 24, the smallest: the program needs all of its rows
        small = tray.window.Canvas(84, 24)
        self.app_.draw(small, time.time())
        self.assertEqual("".join(small.ch[0]).rstrip(), "first line")
        self.assertEqual(self.app_.prog.size, (84, 24))

    def test_keys_text_and_the_end(self):
        app = self.app(self.SHOW)
        self.shows("third")
        for key, sent, times in (("ы", "ы".encode(), 1), ("enter", b"\r", 1), ("wheelup", b"\x1b[A", 3),
                                 ("ctrl-]", b"\x1d", 1)):
            self.app_.prog.screen.other = object() if key == "wheelup" else None       # as in a full-screen program
            app.key(key)
            self.app_.prog.screen.other = None
            self.shows(repr(sent)[2:-1], times)                          # read one by one or all at once
        app.paste("pasted")
        self.shows(repr(b"pasted"))
        for key in ("drag", "drop", "right:x"):                          # the window's own words are no text
            app.key(key)
        app.key("q")
        self.assertTrue(turn(lambda: app.quit))
        self.assertNotIn("drag", "".join("".join(r) for r in self.canvas.ch))

    def test_text_picked_with_the_mouse(self):
        app = self.app(self.SHOW)
        self.shows("third")
        self.assertFalse(app.pointer("press", 3, 2))                     # the rows the window is moved by
        self.app("import sys, os, tty\ntty.setraw(0)\nprint('\\r\\n' * 4 + 'one two\\r\\nthree four', flush=True)\n"
                 "while (d := os.read(0, 99)) != b'q':\n    print('\\r\\n', d, end='\\r\\n', flush=True)\n")
        app = self.app_
        self.shows("three four")
        y = next(y for y in range(25) if self.row(y) == "one two")
        clipboard = tray.QGuiApplication.clipboard()
        self.assertTrue(app.pointer("press", 4, y))
        app.pointer("move", 4, y + 1)
        app.pointer("release", 4, y + 1)
        app.draw(self.canvas, time.time())
        self.assertEqual(self.canvas.bg[y][3:7], [vt.BG] + [tray.PICKED] * 3)
        app.key("ctrl-c")                                                # copies, and is no Ctrl+C for the program
        self.assertEqual(clipboard.text(), "two\nthree")
        app.key("ctrl-c")                                                # nothing is picked: the program gets it
        self.shows(repr(b"\x03"))
        app.pointer("press", 6, y + 1)
        app.pointer("release", 6, y + 1)                                 # a double click: the word
        app.pointer("press", 6, y + 1)
        app.pointer("release", 6, y + 1)
        app.key("ctrl-c")
        self.assertEqual(clipboard.text(), "four")

    def test_a_program_that_broke_says_why_until_a_key_is_pressed(self):
        app = self.app("raise SystemExit('it broke')")
        self.shows("it broke")
        self.assertTrue(turn(lambda: app.ended))
        turn(seconds=0.2)
        self.assertFalse(app.quit)
        larger = tray.window.Canvas(100, 40)                             # the window can be made larger meanwhile
        app.draw(larger, time.time())
        self.assertEqual([len(row) for row in larger.ch], [100] * 40)
        app.key("enter")
        self.assertTrue(app.quit)

    def test_the_end_is_seen_though_something_goes_on_with_the_terminal(self):
        # a notification that waits for its answer had the window's terminal: the hidden window stayed, empty
        self.app("import subprocess\nprint(subprocess.Popen(['sleep', '30'], start_new_session=True).pid, flush=True)")
        self.app_.draw(self.canvas, time.time())
        self.assertTrue(turn(lambda: self.app_.quit, 8))
        os.kill(int(self.app_.prog.screen.rows()[0].text()), signal.SIGKILL)

    def test_a_window_nobody_looks_at_asks_for_few_frames(self):
        flag = os.path.join(live.RUNTIME, f"arch-update-window-{os.getpid()}")
        with open(flag, "w") as f:                                       # left by a killed program of the same number
            f.write("0.5")
        app = self.app(self.SHOW)
        self.shows("third")
        self.assertFalse(os.path.exists(flag))
        app.front = False                                                # not the active window
        app.draw(self.canvas, time.time())
        with open(flag) as f:
            self.assertEqual(f.read(), "0.2")
        app.drew -= 5                                                    # not drawn at all: hidden, minimised
        app.check()
        with open(flag) as f:
            self.assertEqual(f.read(), "0.5")
        app.front = True
        app.draw(self.canvas, time.time())
        self.assertFalse(os.path.exists(flag))


@unittest.skipIf(tray is None, "no python-pyqt6")
class Closing(unittest.TestCase):
    """The desk with a tray, as far as it goes without a screen and a bus."""

    def setUp(self):
        class Desk(tray.Desk):
            tray = True
            said = 0

            def say(self, *words):
                self.words = words
        self.patches = [(tray.App, "COMMAND", tray.App.COMMAND), (live, "running", live.running)]
        tray.App.COMMAND = [sys.executable, "-c", "import time\nprint('ready', flush=True)\ntime.sleep(60)"]
        self.desk = Desk(["--tray"])
        self.desk.wanted = True
        self.desk.show()
        self.window = self.desk.window
        self.assertTrue(turn(lambda: self.window.app.said))

    def tearDown(self):
        for where, name, was in self.patches:
            setattr(where, name, was)
        if self.desk.window:
            self.desk.window.app.busy = lambda: False
            self.desk.window.close()

    def test_a_window_with_an_update_in_it_only_hides(self):
        app = self.window.app
        live.running = lambda: {"mode": "auto", "state": "running", "done": 0.5, "window": app.flag}
        self.window.close()
        self.assertIs(self.desk.window, self.window)
        self.assertFalse(self.window.isVisible())
        self.assertIsNone(app.prog.child.poll())
        self.assertIn("Обновление продолжается", self.desk.words)
        self.desk.show()                                                 # and comes back as it was
        self.assertTrue(self.window.isVisible())
        self.assertIs(self.desk.window.app, app)
        self.window.close()
        app.prog.child.kill()                                            # its program ends while it is hidden
        app.prog.child.wait()
        app.prog.screen.reset()
        self.assertTrue(turn(lambda: self.desk.wake() or self.desk.window is None))

    def test_the_smallest_window_has_a_free_row_for_its_buttons(self):
        app = self.window.app
        for letters in (15, 11, 24):
            with self.subTest(letters=letters):
                self.window.letters(letters)
                self.window.resize(self.window.minimumSize())
                self.window.frame()
                self.assertEqual((self.window.canvas.h, app.top, app.prog.screen.h), (25, 1, 24))
                self.assertGreaterEqual(app.prog.screen.w, 80)

    def test_any_other_window_closes(self):
        app = self.window.app
        live.running = lambda: {"mode": "auto", "state": "running", "done": 0.5, "window": None}     # in a terminal
        self.window.close()
        self.assertTrue(turn(lambda: self.desk.window is None))
        self.assertIsNone(app.prog.master)                               # its terminal is gone, as any terminal's
        self.assertTrue(wait_for(lambda: app.prog.child.poll() is not None))


@unittest.skipIf(tray is None or not shutil.which("dbus-run-session"), "no python-pyqt6 or dbus-run-session")
class Whole(unittest.TestCase):
    """The program itself on a session bus of its own, without a screen."""

    def session(self, script):
        """script in bash, on a bus of its own: $L is the launcher, call NAME… calls a method of the icon."""
        env = dict(os.environ, L=os.path.join(ROOT, "bin", "arch-update-launcher"), QT_QPA_PLATFORM="offscreen",
                   PATH=os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
        env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        r = subprocess.run(["dbus-run-session", "--", "bash", "-c", '''
N=org.cactus.ArchUpdate
call() { dbus-send --session --print-reply=literal --dest=$N "$1" "$N.$2" 2>&1 | tr -d " "; }
owner() { dbus-send --session --print-reply=literal --dest=org.freedesktop.DBus / org.freedesktop.DBus.GetNameOwner \\
	string:$N 2>/dev/null | tr -d " "; }
up() { for i in {1..100}; do [ -n "$(owner)" ] && return; sleep 0.1; done; echo "no icon"; exit 1; }
''' + script], env=env, capture_output=True, text=True, timeout=60)
        return r.stdout.split(), r.stderr

    def test_one_icon_that_becomes_the_new_version(self):
        out, err = self.session('''
"$L" --tray & icon=$!; up; first=$(owner)
"$L" --tray; echo "second:$?"
call /icon shown
call /icon renew
for i in {1..100}; do now=$(owner); [ -n "$now" ] && [ "$now" != "$first" ] && break; sleep 0.1; done
[ "$now" != "$first" ] && kill -0 $icon && echo renewed
call /app quit
wait $icon; echo "ended:$?"
''')
        self.assertEqual([v for v in out if v], ["second:0", "booleanfalse", "renewed", "ended:0"], err)

    def test_without_a_session_bus(self):
        # nobody would find the icon there, so there is none; the window opens all the same and goes with its program
        code = ("import os, sys\nsys.path.insert(0, sys.argv.pop(1))\nimport tray\n"
                "os.execv = lambda *a: os._exit(3)\n"
                "tray.App.COMMAND = [sys.executable, '-c', 'print(1, flush=True)']\ntray.main()\n")
        env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=f"unix:path={HOME}/no-bus", QT_QPA_PLATFORM="offscreen")
        for args, status in ((["--tray"], 1), ([], 0)):
            with self.subTest(args=args):
                r = subprocess.run([sys.executable, "-c", code, os.path.join(ROOT, "lib"), *args], env=env,
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual((r.returncode, "Traceback" in r.stderr), (status, False), r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
