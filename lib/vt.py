"""A terminal without a window: a program in a pty, and what it writes as rows of coloured cells.

bin/arch-update-ui is a terminal program and stays one, so it runs in any terminal. In the app's own window
(lib/tray.py) it runs in this one: Screen understands what the program draws and what pacman, yay, sudo, less or an
editor write in its plain terminal (TERM=xterm-256color), Program starts it, reads it and types into it. Closing the
pty is what closing a terminal's window is, so an update goes on in the background as from any terminal.

Nothing here draws or knows about Qt. Only the standard library: a self-update brings no packages.
"""
import codecs
import collections
import errno
import fcntl
import os
import re
import signal
import struct
import subprocess
import termios
import time
import unicodedata

FG, BG = (201, 209, 227), (11, 14, 23)
# The colours of share/konsole/ArchUpdate.colorscheme: the plain terminal looks the same in both windows.
ANSI16 = ((27, 31, 46), (255, 92, 122), (61, 220, 132), (255, 196, 87), (79, 123, 255), (214, 92, 255), (0, 210, 255),
          (201, 209, 227), (74, 82, 110), (255, 128, 150), (124, 255, 178), (255, 214, 130), (120, 155, 255),
          (230, 140, 255), (110, 230, 255), (255, 255, 255))
LEVELS = (0, 95, 135, 175, 215, 255)
PALETTE = ANSI16 + tuple((r, g, b) for r in LEVELS for g in LEVELS for b in LEVELS) + \
    tuple((v, v, v) for v in range(8, 239, 10))
KEEP = 2000                 # lines of the plain terminal that can be scrolled back to
HELD = 1.0                  # seconds a program may hold a frame back (?2026h) before it is shown as it is

TOKEN = re.compile(
    r"(?P<text>[^\x00-\x1f\x7f\x80-\x9f]+)"
    r"|(?P<c0>[\x00-\x1a\x1c-\x1f\x7f-\x9f])"
    r"|\x1b\[(?P<mark>[<=>?]?)(?P<args>[0-9;:]*)(?P<mid>[ -/]*)(?P<final>[@-~])"
    r"|\x1b[\]PX^_].*?(?:\x07|\x1b\\)"                          # a title, a link, a device's string: nothing to show
    r"|\x1b(?P<set>[()*+])(?P<charset>.)"
    r"|\x1b[-./ #%].|\x1b(?P<esc>[0-9<=>A-OQ-WYZ\\a-z|}~])", re.S)
# The start of a sequence whose end has not been read yet
UNFINISHED = re.compile(r"\x1b(?:\[[<=>?]?[0-9;:]*[ -/]*|[\]PX^_](?:(?!\x07|\x1b\\).)*|[-()*+./ #%])?\Z", re.S)
LINES = dict(zip(map(ord, "`afgjklmnopqrstuvwxyz{|}~"), "◆▒°±┘┐┌└┼⎺⎻─⎼⎽├┤┴┬│≤≥π≠£·"))      # the line-drawing set, ESC ( 0
TABS = 8


class Widths(dict):
    """How many cells a character takes: 2 (Chinese, emoji), 1, or 0 for one that joins the character before it."""

    def __missing__(self, c):
        if unicodedata.category(c) in ("Mn", "Me", "Cf"):
            w = 0
        else:
            w = 2 if unicodedata.east_asian_width(c) in "WF" else 1
        self[c] = w
        return w


WIDTH = Widths()


class Row:
    """One line of cells: characters, text colours, backgrounds, bold. Never changed once it was shown (Screen.show
    says so by a new age): what is written later goes into a copy, so whoever draws the rows can compare them."""
    __slots__ = ("ch", "fg", "bg", "bd", "age")

    def __init__(self, w, age, bg=BG):
        self.ch, self.fg, self.bg, self.bd, self.age = [" "] * w, [FG] * w, [bg] * w, [False] * w, age

    def copy(self, age):
        new = Row.__new__(Row)
        new.ch, new.fg, new.bg, new.bd, new.age = self.ch[:], self.fg[:], self.bg[:], self.bd[:], age
        return new

    def fit(self, w, age):
        """The same line, w cells wide."""
        have = len(self.ch)
        if have == w:
            return self
        new = self.copy(age)
        for cells, blank in ((new.ch, " "), (new.fg, FG), (new.bg, BG), (new.bd, False)):
            if have > w:
                del cells[w:]
            else:
                cells.extend([blank] * (w - have))
        return new

    def text(self):
        return "".join(self.ch).rstrip()


class Screen:
    """The screen of the terminal, w by h cells. feed() takes what the program wrote; rows() gives the lines to show.
    reply(bytes) is called with what the terminal answers when the program asks it something."""

    def __init__(self, w, h, reply=lambda data: None):
        self.w, self.h, self.reply = w, h, reply
        self.decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        self.rest = ""
        self.age = 0
        self.history = collections.deque(maxlen=KEEP)
        self.back = 0                       # how many lines the view is scrolled back
        self.held = None                    # since when the program holds its frame back
        self.reset()
        self.shown = self.lines[:]

    def reset(self):
        self.lines = [Row(self.w, self.age) for _ in range(self.h)]
        self.other = None                   # the plain screen (its lines, its saved cursor) while the alternate one shows
        self.x = self.y = 0
        self.top, self.bottom = 0, self.h - 1
        self.wrap, self.insert, self.origin = True, False, False
        self.cursor, self.app_keys, self.paste = True, False, False
        self.sets, self.active = ["B", "B"], 0
        self.tabs = None                    # None: every eighth column
        self.last = " "
        self.pen(reset=True)
        self.saved = None

    # ── what is shown ──
    @property
    def alternate(self):
        return self.other is not None

    def rows(self):
        """The lines to show now. The same Row object as last time: the line has not changed."""
        if self.held is not None and time.monotonic() - self.held < HELD:
            lines = self.shown
        else:
            self.held = None
            lines = self.shown = self.lines[:]
            self.age += 1
        if self.back and not self.alternate:
            past = [r.fit(self.w, self.age) for r in list(self.history)[-self.back:]]
            return (past + lines)[:self.h]
        return lines

    def scroll_view(self, n):
        """The view n lines back into what has scrolled off (negative: forward again)."""
        self.back = 0 if self.alternate else max(0, min(len(self.history), self.back + n))

    def resize(self, w, h):
        if (w, h) == (self.w, self.h):
            return
        self.w = w
        self.lines = self._fit(self.lines, h, True)
        if self.other:
            self.other = (self._fit(self.other[0], h, False), self.other[1])
        self.h, self.back, self.held = h, 0, None
        self.top, self.bottom = 0, h - 1
        self.x, self.y = min(self.x, w), min(self.y, h - 1)
        self.shown = self.lines[:]

    def _fit(self, lines, h, current):
        lines = [r.fit(self.w, self.age) for r in lines]
        if current and self.y >= h:         # the line with the cursor stays: what is above it scrolls off
            gone = self.y - h + 1
            if not self.alternate:
                self.history.extend(lines[:gone])
            lines = lines[gone:]
            self.y -= gone
        return lines[:h] + [Row(self.w, self.age) for _ in range(h - len(lines))]

    # ── reading what the program wrote ──
    def feed(self, data):
        s = self.rest + self.decode(data)
        self.rest = ""
        pos, end, match = 0, len(s), TOKEN.match
        while pos < end:
            m = match(s, pos)
            if m is None:
                if UNFINISHED.match(s, pos) and end - pos < 65536:
                    self.rest = s[pos:]
                    return
                pos += 1                    # not a sequence: its ESC is dropped, the rest is text
                continue
            pos = m.end()
            if m["text"]:
                self.write(m["text"])
            elif m["final"]:
                self.sequence(m["mark"], m["args"], m["mid"], m["final"])
            elif m["c0"]:
                self.control(m["c0"])
            elif m["esc"]:
                self.escape(m["esc"])
            elif m["set"] and m["set"] in "()":
                self.sets["()".index(m["set"])] = m["charset"]

    def row(self, y):
        """The line to write into: a copy once it was shown."""
        r = self.lines[y]
        if r.age != self.age:
            r = self.lines[y] = r.copy(self.age)
        return r

    def blank(self):
        return Row(self.w, self.age, self.back_colour)

    def write(self, s):
        if self.sets[self.active] == "0":
            s = s.translate(LINES)
        if not s.isascii():
            widths = [WIDTH[c] for c in s]
            if min(widths) != 1 or max(widths) != 1:
                for c, w in zip(s, widths):
                    self.write_char(c, w)
                return
        self.last = s[-1]
        i, n = 0, len(s)
        while i < n:
            if self.x >= self.w:
                if self.wrap:
                    self.x = 0
                    self.index()
                else:                       # nothing wraps: the last column takes each of them in turn
                    self.x, i = self.w - 1, n - 1
            k = min(self.w - self.x, n - i)
            r, x, e = self.row(self.y), self.x, self.x + k
            self.halves(r, x, e)
            if self.insert:
                for cells, blank in ((r.ch, " "), (r.fg, FG), (r.bg, BG), (r.bd, False)):
                    cells[x:x] = [blank] * k
                    del cells[self.w:]
            r.ch[x:e] = s[i:i + k]
            r.fg[x:e] = [self.fore] * k
            r.bg[x:e] = [self.behind] * k
            r.bd[x:e] = [self.bold] * k
            self.x, i = e, i + k

    def write_char(self, c, w):
        if w == 1:
            self.write(c)
        elif w == 2 and self.w > 1:
            if self.x >= self.w - 1:
                if not self.wrap:
                    self.x = self.w - 2
                else:
                    self.x = 0
                    self.index()
            r, x = self.row(self.y), self.x
            self.halves(r, x, x + 2)
            r.ch[x:x + 2] = (c, " ")
            r.fg[x:x + 2] = [self.fore] * 2
            r.bg[x:x + 2] = [self.behind] * 2
            r.bd[x:x + 2] = [self.bold] * 2
            self.x, self.last = x + 2, c
        elif w == 0 and 0 < self.x <= self.w:   # it joins the character before it, where there is one for both
            r = self.row(self.y)
            joined = unicodedata.normalize("NFC", r.ch[self.x - 1] + c)
            if len(joined) == 1:
                r.ch[self.x - 1] = joined

    def halves(self, r, x, e):
        """Half of a wide character is about to be written over in x..e: its other half goes too."""
        if x > 0 and WIDTH[r.ch[x - 1]] == 2:
            r.ch[x - 1] = " "
        if e < self.w and WIDTH[r.ch[e - 1]] == 2:
            r.ch[e - 1] = " "

    # ── moving and scrolling ──
    def index(self):
        if self.y == self.bottom:
            self.scroll(1)
        elif self.y < self.h - 1:
            self.y += 1

    def scroll(self, n, top=None):
        """The lines between the margins n up (negative: down)."""
        top = self.top if top is None else top
        if top > self.bottom:
            return
        for _ in range(min(abs(n), self.bottom - top + 1)):
            if n > 0:
                gone = self.lines.pop(top)
                self.lines.insert(self.bottom, self.blank())
                if top == 0 and not self.alternate:
                    self.history.append(gone)
                    if self.back:           # the user reads something further up: it stays where it is
                        self.back = min(self.back + 1, len(self.history))
            else:
                self.lines.pop(self.bottom)
                self.lines.insert(top, self.blank())

    def go(self, x=None, y=None):
        if x is not None:
            self.x = max(0, min(self.w - 1, x))
        if y is not None:
            lo, hi = (self.top, self.bottom) if self.origin else (0, self.h - 1)
            self.y = max(lo, min(hi, y))

    def control(self, c):
        if c == "\r":
            self.x = 0
        elif c in "\n\x0b\x0c\x84":
            self.index()
        elif c == "\b":
            self.x = max(0, min(self.x, self.w) - 1)
        elif c == "\t":
            self.tab(1)
        elif c == "\x0e":
            self.active = 1
        elif c == "\x0f":
            self.active = 0
        elif c == "\x85":
            self.x = 0
            self.index()
        elif c == "\x8d":
            self.escape("M")

    def tab(self, n):
        stops = self.tabs if self.tabs is not None else set(range(0, self.w, TABS))
        for _ in range(min(abs(n), self.w)):
            if n > 0:
                self.x = min([s for s in stops if s > self.x] + [self.w - 1])
            else:
                self.x = max([s for s in stops if s < self.x] + [0])

    def escape(self, c):
        if c == "7":
            self.save()
        elif c == "8":
            self.restore()
        elif c == "D":
            self.index()
        elif c == "E":
            self.x = 0
            self.index()
        elif c == "M":
            if self.y == self.top:
                self.scroll(-1)
            elif self.y:
                self.y -= 1
        elif c == "H":
            if self.tabs is None:
                self.tabs = set(range(0, self.w, TABS))
            self.tabs.add(min(self.x, self.w - 1))
        elif c == "c":
            self.reset()

    def save(self):
        self.saved = (self.x, self.y, self.look[:], self.sets[:], self.active, self.origin)

    def restore(self):
        if self.saved is None:
            self.go(0, 0)
            return
        self.x, self.y, look, sets, self.active, self.origin = self.saved
        self.x, self.y = min(self.x, self.w), min(self.y, self.h - 1)
        self.look, self.sets = look[:], sets[:]
        self.mix()

    def sequence(self, mark, args, mid, final):
        if final == "m" and not mark and not mid:
            self.pen(args)
            return
        p = [int(a.split(":")[0] or 0) if a else 0 for a in args.split(";")]
        n = max(1, p[0])
        if mid:                             # the cursor's shape and other rarities
            if (mark, mid, final) == ("?", "$", "p"):
                self.reply(b"\x1b[?%d;0$y" % p[0])          # that mode is not known here
            return
        if mark:
            if mark == "?" and final in "hl":
                for v in p:
                    self.mode(v, final == "h")
            elif mark == "?" and final in "JK":
                self.sequence("", args, "", final)
            elif mark == ">" and final == "c":
                self.reply(b"\x1b[>0;0;0c")
            return
        if final == "H" or final == "f":
            self.go(max(1, p[1]) - 1 if len(p) > 1 else 0, n - 1 + (self.top if self.origin else 0))
        elif final == "A":
            lo = self.top if self.y >= self.top else 0
            self.y = max(lo, self.y - n)
        elif final == "B" or final == "e":
            hi = self.bottom if self.y <= self.bottom else self.h - 1
            self.y = min(hi, self.y + n)
        elif final == "C" or final == "a":
            self.x = min(self.w - 1, self.x + n)
        elif final == "D":
            self.x = max(0, min(self.x, self.w - 1) - n)
        elif final == "E":
            self.sequence("", args, "", "B")
            self.x = 0
        elif final == "F":
            self.sequence("", args, "", "A")
            self.x = 0
        elif final == "G" or final == "`":
            self.go(n - 1)
        elif final == "d":
            self.go(None, n - 1 + (self.top if self.origin else 0))
        elif final == "J":
            self.erase_screen(p[0])
        elif final == "K":
            self.erase(self.y, *{0: (self.x, self.w), 1: (0, min(self.x + 1, self.w)), 2: (0, self.w)}.get(p[0], (0, 0)))
        elif final == "X":
            x = min(self.x, self.w - 1)
            self.erase(self.y, x, min(self.w, x + n))
        elif final == "L" or final == "M":
            if self.top <= self.y <= self.bottom:
                self.scroll(n if final == "M" else -n, self.y)
                self.x = 0
        elif final == "P" or final == "@":
            self.shift(n if final == "P" else -n)
        elif final == "S":
            self.scroll(n)
        elif final == "T" and len(p) < 2:
            self.scroll(-n)
        elif final == "r":
            top, bottom = n - 1, (p[1] if len(p) > 1 and p[1] else self.h) - 1
            if 0 <= top < min(bottom, self.h - 1):
                self.top, self.bottom = top, min(bottom, self.h - 1)
                self.go(0, self.top if self.origin else 0)
        elif final == "b":
            self.write(self.last * min(n, self.w * self.h))
        elif final == "I" or final == "Z":
            self.tab(n if final == "I" else -n)
        elif final == "g":
            if self.tabs is None:
                self.tabs = set(range(0, self.w, TABS))
            if p[0] == 3:
                self.tabs = set()
            else:
                self.tabs.discard(self.x)
        elif final == "h" or final == "l":
            if 4 in p:
                self.insert = final == "h"
        elif final == "s":
            self.save()
        elif final == "u":
            self.restore()
        elif final == "n":
            if p[0] == 5:
                self.reply(b"\x1b[0n")
            elif p[0] == 6:
                self.reply(b"\x1b[%d;%dR" % (self.y + 1 - (self.top if self.origin else 0), min(self.x, self.w - 1) + 1))
        elif final == "c" and p[0] == 0:
            self.reply(b"\x1b[?6c")

    def mode(self, v, on):
        if v == 1:
            self.app_keys = on
        elif v == 6:
            self.origin = on
            self.go(0, self.top if on else 0)
        elif v == 7:
            self.wrap = on
        elif v == 25:
            self.cursor = on
        elif v == 2004:
            self.paste = on
        elif v == 2026:
            if on and self.held is None:
                self.rows()                 # what was drawn before the frame stays on the screen until it is whole
                self.held = time.monotonic()
            elif not on:
                self.held = None
        elif v in (47, 1047, 1049):
            if on:
                if v == 1049:
                    self.save()
                if self.other is None:
                    self.other, self.saved = (self.lines, self.saved), None
                    self.lines = [Row(self.w, self.age) for _ in range(self.h)]
                    self.back = 0
            else:
                if self.other is not None:
                    (self.lines, self.saved), self.other = self.other, None
                if v == 1049:
                    self.restore()

    def erase_screen(self, how):
        if how == 0:
            self.erase(self.y, self.x, self.w)      # nothing of a line written to its very end (x == w)
            span = range(self.y + 1, self.h)
        elif how == 1:
            self.erase(self.y, 0, min(self.x + 1, self.w))
            span = range(self.y)
        elif how == 2:
            span = range(self.h)
        else:
            if how == 3:
                self.history.clear()
                self.back = 0
            return
        for y in span:
            self.lines[y] = self.blank()

    def erase(self, y, x, e):
        if x < e:
            r, k = self.row(y), e - x
            self.halves(r, x, e)
            r.ch[x:e] = [" "] * k
            r.fg[x:e] = [FG] * k
            r.bg[x:e] = [self.back_colour] * k
            r.bd[x:e] = [False] * k

    def shift(self, n):
        """n cells gone at the cursor, the rest of the line closing up (negative: that many blank ones put in)."""
        x = min(self.x, self.w - 1)
        k = min(abs(n), self.w - x)
        r = self.row(self.y)
        for cells, blank in ((r.ch, " "), (r.fg, FG), (r.bg, self.back_colour), (r.bd, False)):
            if n > 0:
                del cells[x:x + k]
                cells.extend([blank] * k)
            else:
                cells[x:x] = [blank] * k
                del cells[self.w:]

    # ── colours ──
    def pen(self, args="", reset=False):
        """SGR: how the text that follows looks. look: text and background colour (None: the default ones), bold,
        reversed, faint, hidden."""
        if reset or args in ("", "0"):
            self.look = [None, None, False, False, False, False]
            self.mix()
            return
        look, codes = self.look, args.replace(":", ";").split(";") if ":" not in args else self.colons(args)
        i, n = 0, len(codes)
        while i < n:
            v = int(codes[i] or 0)
            i += 1
            if v in (38, 48):
                colour = None
                if i < n and codes[i] == "2" and i + 3 < n:
                    colour = tuple(min(255, int(c or 0)) for c in codes[i + 1:i + 4])
                    i += 4
                elif i < n and codes[i] == "5" and i + 1 < n:
                    colour = PALETTE[min(255, int(codes[i + 1] or 0))]
                    i += 2
                else:
                    break
                look[0 if v == 38 else 1] = colour
            elif v == 0:
                look[:] = [None, None, False, False, False, False]
            elif v == 1:
                look[2] = True
            elif v == 2:
                look[4] = True
            elif v == 22:
                look[2] = look[4] = False
            elif v == 7 or v == 27:
                look[3] = v == 7
            elif v == 8 or v == 28:
                look[5] = v == 8
            elif 30 <= v <= 37:
                look[0] = ANSI16[v - 30]
            elif 90 <= v <= 97:
                look[0] = ANSI16[v - 82]
            elif v == 39:
                look[0] = None
            elif 40 <= v <= 47:
                look[1] = ANSI16[v - 40]
            elif 100 <= v <= 107:
                look[1] = ANSI16[v - 92]
            elif v == 49:
                look[1] = None
        self.mix()

    @staticmethod
    def colons(args):
        """Colours written with colons (38:2::r:g:b, 48:5:n) as the plain form; an underline's shape (4:3) as 4."""
        out = []
        for part in args.split(";"):
            sub = part.split(":")
            if sub[0] in ("38", "48") and len(sub) > 2:
                out += [sub[0], sub[1]] + (sub[-3:] if sub[1] == "2" else sub[2:3])
            else:
                out.append(sub[0])
        return out

    def mix(self):
        fg, bg, self.bold, turned, faint, hidden = self.look
        fg, bg = fg or FG, bg or BG
        self.back_colour = bg
        if faint:
            fg = tuple((a + b) // 2 for a, b in zip(fg, bg))
        if turned:
            fg, bg = bg, fg
        self.fore, self.behind = bg if hidden else fg, bg


# ───────────────────────────── the program in its pty ─────────────────────────────

NAMED = {"up": "A", "down": "B", "right": "C", "left": "D", "home": "H", "end": "F"}
KEYS = {"enter": b"\r", "esc": b"\x1b", "backspace": b"\x7f", "tab": b"\t", "backtab": b"\x1b[Z", "space": b" ",
        "insert": b"\x1b[2~", "delete": b"\x1b[3~", "pgup": b"\x1b[5~", "pgdn": b"\x1b[6~",
        "f1": b"\x1bOP", "f2": b"\x1bOQ", "f3": b"\x1bOR", "f4": b"\x1bOS", "f5": b"\x1b[15~", "f6": b"\x1b[17~",
        "f7": b"\x1b[18~", "f8": b"\x1b[19~", "f9": b"\x1b[20~", "f10": b"\x1b[21~", "f11": b"\x1b[23~",
        "f12": b"\x1b[24~"}


class Program:
    """argv in a pty of its own, w by h cells: its screen, its keyboard."""

    def __init__(self, argv, w, h, env=None):
        self.master, slave = os.openpty()
        self.size = None
        try:
            self.resize(w, h)
            # setsid gives it a session of its own with this pty as its terminal: closing the pty hangs up on it,
            # as closing a terminal's window does. (Not pty.fork(): a window's process has threads.)
            self.child = subprocess.Popen(["setsid", "--ctty", *argv], stdin=slave, stdout=slave, stderr=slave,
                                          env=env, cwd=os.path.expanduser("~"), restore_signals=True)
        except BaseException:
            os.close(self.master)
            raise
        finally:
            os.close(slave)
        os.set_blocking(self.master, False)
        self.screen = Screen(w, h, self.send)
        self.unsent = b""

    def fileno(self):
        return self.master

    def resize(self, w, h):
        """The screen follows after the program's end too: what it wrote last may still be looked at."""
        if (w, h) == self.size:
            return
        self.size = (w, h)
        if self.master is not None:
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", h, w, 0, 0))
        if hasattr(self, "screen"):
            self.screen.resize(w, h)

    def read(self, most=1 << 18):
        """Takes in what the program wrote, most bytes at a time (a flood must not stop the window from answering).
        False once it has ended and everything is read."""
        got = 0
        while self.master is not None and got < most:
            try:
                data = os.read(self.master, 65536)
            except BlockingIOError:
                # a daemon it started can keep the pty open after it: then its own end counts, not the pty's
                return self.child.poll() is None
            except OSError as e:
                if e.errno == errno.EINTR:
                    continue
                data = b""                  # EIO: nobody has the other end any more
            if not data:
                return False
            got += len(data)
            self.screen.feed(data)
        return self.master is not None

    def send(self, data):
        """Types data. What does not fit now (the program does not read) goes with the next flush()."""
        self.unsent += data
        self.flush()

    def flush(self):
        while self.unsent and self.master is not None:
            try:
                self.unsent = self.unsent[os.write(self.master, self.unsent):]
            except BlockingIOError:
                return
            except OSError:
                self.unsent = b""

    def key(self, name):
        """A key by its name ("up", "enter", "ctrl-c", "ctrl]"), or the text it typed."""
        s = self.screen
        s.back = 0
        if name in NAMED:
            self.send((b"\x1bO" if s.app_keys else b"\x1b[") + NAMED[name].encode())
        elif name in KEYS:
            self.send(KEYS[name])
        elif re.fullmatch(r"ctrl-?.", name):
            c = ord(name[-1].upper())
            if 63 < c < 96:
                self.send(bytes([c & 31]))
        elif name:
            self.send(name.encode())

    def paste(self, text):
        """Text from the clipboard: a program that asked to be told apart what is pasted gets it marked."""
        data = text.replace("\r\n", "\r").replace("\n", "\r").encode()
        self.screen.back = 0
        self.send(b"\x1b[200~" + data.replace(b"\x1b", b"") + b"\x1b[201~" if self.screen.paste else data)

    def hang_up(self):
        """Closes its terminal, as closing the window of one does."""
        if self.master is not None:
            os.close(self.master)
            self.master = None

    def end(self, timeout=3):
        """Its exit status; one that does not end by itself is stopped (never an update: that has left this session,
        see engine.shield_from_window_close)."""
        self.hang_up()
        try:
            return self.child.wait(timeout)
        except subprocess.TimeoutExpired:
            self.child.send_signal(signal.SIGTERM)
        try:
            return self.child.wait(timeout)
        except subprocess.TimeoutExpired:
            self.child.kill()
            return self.child.wait()
