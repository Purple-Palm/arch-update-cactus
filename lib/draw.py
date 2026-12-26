"""The look the programs share: colours, a canvas of cells, and the parts every screen is made of (docs/style.md).
Each program has a copy of this file. What only one of them draws, such as charts, belongs in a file of its own.

A cell is about twice as tall as wide, so '▀' with two colours gives two nearly square pixels.
"""

import math, random, textwrap


# ── colours ──
def rgb(h):
    return tuple(int(h[i : i + 2], 16) for i in (1, 3, 5))


def pal(*c):
    return [rgb(x) for x in c]


BG, PANEL, PANEL2, TRACK, POPUP = pal("#0b0e17", "#121829", "#1a2238", "#1a2034", "#121726")
FAINT, MUTED, DIM, TEXT, WHITE = pal("#2a3147", "#56617f", "#7c87a6", "#c9d1e3", "#ffffff")  # FAINT is for lines, never for text
GOOD, WARN, BAD, PINK = pal("#3ddc84", "#ffc457", "#ff5c7a", "#ff5ca8")


def lerp(a, b, t):
    if t <= 0:
        return a
    if t >= 1:
        return b
    return (int(a[0] + (b[0] - a[0]) * t), int(a[1] + (b[1] - a[1]) * t), int(a[2] + (b[2] - a[2]) * t))


def shade(c, k):
    return (int(c[0] * k), int(c[1] * k), int(c[2] * k))


def ease(t):
    return 1 - (1 - min(1, max(0, t))) ** 3


class Ramp:
    """A closed ring of colours, looked up instead of computed: ramp(0.37)."""

    N = 192

    def __init__(self, *c):
        p, n = pal(*c), len(c)
        self.c = [lerp(p[int(i * n / self.N)], p[(int(i * n / self.N) + 1) % n], i * n / self.N % 1) for i in range(self.N)]
        self.main, self.bright = p[0], p[1 % n]

    def __call__(self, x):
        return self.c[int(x * self.N) % self.N]


ARCH = Ramp("#1793d1", "#4f7bff", "#8b5cff", "#d65cff", "#ff5ca8", "#8b5cff", "#4f7bff")  # headings, whatever is chosen
RUN = Ramp("#00f5c4", "#00d2ff", "#3d8bff", "#00d2ff")  # work under way
FINE = Ramp("#3ddc84", "#00f5c4", "#7cffb2", "#00f5c4")
CARE = Ramp("#ffb347", "#ffd166", "#ff9f43", "#ffd166")
WRONG = Ramp("#ff5c7a", "#ff8f5c", "#ff3d6e", "#ff8f5c")


# ── the canvas ──
class Canvas:
    """A frame of cells: a letter, two colours and boldness each; window.py paints it."""

    def __init__(self, w, h):
        self.w, self.h = w, h
        self.clear()

    def clear(self):
        w = self.w
        self.ch = [[" "] * w for _ in range(self.h)]
        self.fg = [[TEXT] * w for _ in range(self.h)]
        self.bg = [[BG] * w for _ in range(self.h)]
        self.bd = [[False] * w for _ in range(self.h)]
        self.hits = []
        self.art = []

    def snap(self):
        return [(a[:], b[:], c[:], d[:]) for a, b, c, d in zip(self.ch, self.fg, self.bg, self.bd)], self.hits[:], [a[:] for a in self.art]

    def restore(self, k):
        self.ch, self.fg, self.bg, self.bd = ([r[i][:] for r in k[0]] for i in range(4))
        self.hits = k[1][:]
        self.art = [a[:] for a in k[2]]

    def paint(self, x, y, w, h, draw, key=None, fps=0):
        """A smooth picture between the background and the letters of these cells: draw(painter, width, height, now), in real pixels. It
        is painted again when `key` is another one than in the frame before. With `fps` it moves by itself, that many times a second,
        while the letters stay as they are."""
        self.art.append([x, y, w, h, draw, key, fps, 1.0])

    def put(self, x, y, text, fg=TEXT, bg=None, bold=False):
        """Without `bg` the text keeps whatever lies under it."""
        if not 0 <= y < self.h:
            return
        ch, f, b, d = self.ch[y], self.fg[y], self.bg[y], self.bd[y]
        for i, c in enumerate(text, x):
            if 0 <= i < self.w:
                ch[i] = c
                f[i] = fg
                d[i] = bold
                if bg:
                    b[i] = bg

    def center(self, y, text, fg=TEXT, x=0, w=None, **k):
        self.put(x + ((w or self.w) - len(text)) // 2, y, text, fg, **k)

    def right(self, x, y, text, fg=TEXT, **k):
        self.put(x - len(text), y, text, fg, **k)

    def sweep(self, x, y, text, ramp, t=0, span=60, bold=True, k=1):
        """Text in the colours of a ramp."""
        for i, c in enumerate(text):
            self.put(x + i, y, c, lerp(BG, ramp(i / span - t), k), bold=bold)

    def fill(self, x, y, w, h, col):
        for j in range(max(0, y), min(self.h, y + h)):
            for i in range(max(0, x), min(self.w, x + w)):
                self.ch[j][i] = " "
                self.bg[j][i] = col

    def panel(self, x, y, w, h, col=PANEL):
        """A filled rounded plate; its first and last rows are half a cell high."""
        self.put(x, y, "▗" + "▄" * (w - 2) + "▖", col)
        self.fill(x, y + 1, w, h - 2, col)
        self.put(x, y + h - 1, "▝" + "▀" * (w - 2) + "▘", col)

    def frame(self, x, y, w, h, col, bg=None):
        self.put(x, y, "╭" + "─" * (w - 2) + "╮", col, bg)
        self.put(x, y + h - 1, "╰" + "─" * (w - 2) + "╯", col, bg)
        for j in range(1, h - 1):
            self.put(x, y + j, "│", col, bg)
            self.put(x + w - 1, y + j, "│", col, bg)

    def badge(self, x, y, text, col, bg=None, k=0.24):
        """A label on a tint of its own colour; returns the column after it."""
        tint = bg or lerp(BG, col, k)
        self.put(x, y, "▐", tint)
        self.put(x + 1, y, text, col, tint, True)
        self.put(x + 1 + len(text), y, "▌", tint)
        return x + len(text) + 2

    def hit(self, x, y, w, key, h=1):
        """A click here is `key`; what stands behind '#' only tells places with the same answer apart."""
        self.hits.append((x, y, w, h, key))

    def pixels(self, x, y, img):
        """img: rows of colours or None (transparent), two rows per cell."""
        for j in range(0, len(img) - 1, 2):
            yy = y + j // 2
            if not 0 <= yy < self.h:
                continue
            ch, f, b = self.ch[yy], self.fg[yy], self.bg[yy]
            for i, (p, q) in enumerate(zip(img[j], img[j + 1]), x):
                if p is None and q is None or not 0 <= i < self.w:
                    continue
                if p == q:
                    ch[i] = " "
                    b[i] = p
                elif p is None:
                    ch[i] = "▄"
                    f[i] = q
                elif q is None:
                    ch[i] = "▀"
                    f[i] = p
                else:
                    ch[i] = "▀"
                    f[i] = p
                    b[i] = q

    def dim(self, k, y0=0, y1=None):
        """Fades rows towards the background: screens appear this way, and lie under a popup."""
        for j in range(y0, self.h if y1 is None else y1):
            self.fg[j] = [lerp(BG, c, k) for c in self.fg[j]]
            self.bg[j] = [c if c is BG else lerp(BG, c, k) for c in self.bg[j]]
        for a in self.art:
            if y0 <= a[1] < (self.h if y1 is None else y1):
                a[7] *= k


# ── the parts of a screen ──
def section(c, x, y, w, text, t=0, note="", ramp=ARCH):
    """A heading in capitals with a line to the edge; `note` stands at the end of the line."""
    c.sweep(x, y, text, ramp, t * 0.1)
    a, b = x + len(text) + 1, x + w - (len(note) + 1 if note else 0)
    c.put(a, y, "─" * (b - a), FAINT)
    c.right(x + w, y, note, DIM)


def pill(c, x, y, w, t=0, ramp=ARCH):
    """The chosen line: a bright edge and a gradient that melts away over its last ten cells. The text goes over it: ' ▸ …'."""
    for i in range(w):
        k = 0.15 + 0.85 * min(1, (w - i) / 10) ** 1.5
        c.put(x + i, y, " ", bg=lerp(BG, shade(ramp(i / w * 0.5 - t * 0.1), 0.45), k))
    c.put(x, y, "▌", ramp(-t * 0.1))


def switch(c, x, y, on):
    """A slider with two ends, four cells wide; what it means stands beside it in words."""
    c.put(x, y, "━━━━", GOOD if on else MUTED)
    c.put(x + 3 * on, y, "●", WHITE if on else DIM)


def slider(c, x, y, w, at, n):
    """Place `at` of `n` on a line."""
    knob = round(at / (n - 1) * (w - 1))
    for i in range(w):
        c.put(x + i, y, "●" if i == knob else "━", WHITE if i == knob else ARCH(i / 40) if i < knob else FAINT)


def options(c, x, y, w, groups, row, hover=None):
    """A page of settings from row y to the hints. groups: [(heading, [(name, value, the value in words, explanation), ...]), ...];
    a value is True or False for a switch, (at, n) for a slider with n places, "" for a line that opens something, None if it is not
    known. `row` counts the lines of all groups. The explanation of the chosen line stands on a plate beside it, or below everything
    in a narrow window. Clicks: "row 2", "flip 2", "less 2", "more 2", and "pick 2 5" for place 5 of the slider in line 2."""
    n, side = sum(len(lines) for _, lines in groups), w >= 112
    room = c.h - 3 - y - 3 * (not side)
    loose = room >= n * 2 + len(groups) * 2 - 1
    gap = room >= (n * 2 + len(groups) * 3 - 2 if loose else n + len(groups) * 2 - 1)
    wide, at, i = 76 if side else w, x + 37, 0
    over = hover.split()[1] if hover and hover.split()[0] in ("row", "flip", "less", "more", "pick") else ""
    for heading, lines in groups:
        c.sweep(x, y, heading, ARCH, 0, 50)
        y += 1 + loose
        for name, value, words, why in lines:
            here = i == row
            if here or over == str(i):
                for q in range(wide):
                    k = 0.26 * (1 if side else min(1, (wide - q) / 24)) if here else 0.35 * min(1, (wide - q) / 24)
                    c.put(x + q, y, " ", bg=lerp(BG, ARCH(q / 130 + 0.02) if here else FAINT, k))
            if here:
                c.put(x, y, "▌", PINK)
                chosen = y, why
            c.put(x + 3, y, name, WHITE if here else TEXT, bold=here)
            c.hit(x, y, wide, f"row {i}")
            if type(value) is tuple:
                c.put(at - 2, y, "◂", PINK if here else MUTED)
                slider(c, at + 1, y, 14, *value)
                c.put(at + 16, y, "▸", PINK if here else MUTED)
                c.hit(at - 3, y, 3, f"less {i}")
                c.hit(at + 15, y, 4, f"more {i}")
                for q in range(14):
                    c.hit(at + 1 + q, y, 1, f"pick {i} {round(q / 13 * (value[1] - 1))}")
            elif value is not None:
                if value != "":
                    switch(c, at + 1, y, value)
                c.hit(at, y, x + wide - at, f"flip {i}")
            c.put(at + 21, y, words, WHITE if here else DIM if not value else TEXT, bold=here)
            y += 1 + loose
            i += 1
        y += gap
    top, why = chosen
    if side:
        text = wrap(why, w - wide - 6)
        high = len(text) + 2
        top = max(3, min(top - 1, c.h - 3 - high))
        c.panel(x + wide, top, w - wide, high, PANEL2)
        for q, s in enumerate(text):
            c.put(x + wide + 3, top + 1 + q, s, TEXT)
    else:
        for q, s in enumerate(wrap(why, w)[:2]):
            c.put(x, c.h - 5 + q, s, DIM)


def bar(c, x, y, w, part, t=0, ramp=RUN):
    """How far something is, exact to an eighth of a cell."""
    full = min(1, max(0, part)) * w
    for i in range(w):
        k = full - i
        sign = "█" if k >= 1 else " ▏▎▍▌▋▊▉"[int(k * 8)] if k > 0 else " "
        c.put(x + i, y, sign, ramp(i / w * 0.8 - t * 0.25), TRACK)


def steps(c, x, y, w, names, now, t=0, ramp=RUN):
    """●━━◉──○ and the names below; `now` is the number of the step under way (len(names) when all of them are done)."""
    room = w // len(names)
    for i, name in enumerate(names):
        at = x + i * room + room // 2
        done, here = i < now, i == now
        if i < len(names) - 1:
            c.put(at + 2, y, ("━" if done else "─") * (room - 3), ramp(i * 0.15) if done else FAINT)
        col = ramp(i * 0.15) if done else lerp(DIM, ramp(i * 0.15 - t * 0.2), 0.55 + 0.45 * math.sin(t * 5)) if here else MUTED
        c.put(at, y, "●" if done else "◉" if here else "○", col, bold=True)
        c.put(at - len(name) // 2, y + 1, name, TEXT if here else DIM if done else MUTED, bold=here)


def hints(c, y, keys, hover=None):
    """What the keys do, in the middle of a row: [("Enter", "открыть", "enter"), ...]; a click does the third."""
    wide = lambda: sum(len(k) + len(s) + 4 for k, s, _ in keys) - 3
    while wide() > c.w - 2 and any(not act for *_, act in keys):
        keys = [k for k in keys if k[2]]  # a narrow window: what cannot be clicked goes first
    x = (c.w - wide()) // 2
    for k, s, act in keys:
        n = len(k) + len(s) + 1
        hot = act and hover == act + "#hint"
        c.put(x, y, k, WHITE if hot else TEXT)
        c.put(x + len(k) + 1, y, s, TEXT if hot else DIM)
        if act:
            c.hit(x - 1, y, n + 2, act + "#hint")
        x += n + 3


def popup(c, w, h, name, t=0, ramp=ARCH):
    """A box in the middle, over the faded rest; returns its upper left corner."""
    c.dim(0.35)
    c.hits.clear()
    x, y = (c.w - w) // 2, (c.h - h) // 2
    c.fill(x, y, w, h, POPUP)
    c.frame(x, y, w, h, ramp(-t * 0.1), POPUP)
    c.put(x + 2, y, f" {name} ", WHITE, POPUP, True)
    return x, y


def wrap(text, w):
    return [line for part in text.split("\n") for line in textwrap.wrap(part, max(8, w)) or [""]]


# ── the sky ──
_r = random.Random(7)
STARS = [
    (_r.random(), _r.random(), 0.004 + _r.random() * 0.018, _r.random() * 6.3, _r.choice("···∙∙•✦") if _r.random() < 0.97 else "✦")
    for _ in range(110)
]


def sky(c, t, ramp=ARCH, k=1.0):
    """Stars that drift, and two thin waves near the bottom. Drawn last: it keeps two cells away from everything else, the
    buttons of the window included."""
    t = math.floor(t * 6) / 6  # six steps a second look the same as thirty, and nearly every row stays as it was
    cells = []
    for sx, sy, speed, phase, ch in STARS[: max(1, c.w * c.h // 36)]:
        glow = (0.10 if ch in "·∙" else 0.18) * (0.675 + 0.325 * math.sin(t * 1.7 + phase))
        cells.append((int((sx - t * speed) % 1 * c.w) % c.w, int(sy * (c.h - 1)), ch, lerp(BG, ramp(sx + t * 0.02), glow * k)))
    for j, (high, often, fast) in enumerate(((1.3, 0.045, 0.55), (0.9, 0.07, -0.4))):
        hue = math.floor(t * 1.44) / 48 + j * 0.3
        for x in range(c.w):
            v = math.sin(x * often + t * fast + j * 2) * high + math.sin(x * often * 0.37 - t * 0.3) * 0.6
            at = c.h - 4.5 - j - v
            y = math.floor(at)
            glow = math.floor((0.16 + 0.07 * math.sin(x * 0.05 + t)) * k * 64) / 64
            cells.append((x, y, "▔─▁"[min(2, int((at - y) * 3))], lerp(BG, ramp(math.floor(x / c.w * 19.2) / 24 + hue), glow)))
    free = {}
    for x, y, _, _ in cells:
        if 0 <= y < c.h and y not in free:
            ch, bg = c.ch[y], c.bg[y]
            free[y] = [ch[i] == " " and bg[i] is BG for i in range(c.w - 12 * (not y))]
    for x, y, ch, col in cells:
        if y in free and x < len(free[y]) and all(free[y][max(0, x - 2) : x + 3]):
            c.ch[y][x], c.fg[y][x], c.bd[y][x] = ch, col, False
