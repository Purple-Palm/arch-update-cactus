"""The window and the tray icon of a program, the same on every desktop: Qt paints the cells of a Canvas (draw.py) itself, so
neither a terminal nor KDE is needed. This file knows nothing about the program it shows; every program has a copy of it.

The program brings an object, here called `app`:
    draw(canvas, now)     fills the canvas, whose size may have changed since the last time
    key(name)             a key ("up", "enter", "space", "esc", "ctrl-c", "f5"), a letter as it was typed, "wheelup" and
                          "wheeldown", or what was clicked: the name given to canvas.hit(); "right:" + that name for the right
                          button, "drag" while the left one is held and moved, "drop" when it is let go
What it may have besides:
    fps                   pictures per second, 8 if there is nothing like that
    quit                  True closes the window
    paste(text)           text from the clipboard (Ctrl+V, Shift+Insert, the middle button)
    shown(yes)            the window has appeared or gone
    closing()             the window is about to be closed; an answer that is true only hides it in the tray (work goes on in it)
    pointer(what, x, y)   "press", "move", "release" at a cell; an answer that is true keeps the click from being looked up
The window writes app.mouse (a cell), app.hover (what lies under it) and app.front (is this the active window?).
"""

import glob, json, math, os, re, signal, socket, sys, time, traceback, unicodedata
from PyQt6.QtCore import QByteArray, QEvent, QMetaType, QObject, QPointF, QRectF, Qt, QTimer, pyqtClassInfo, pyqtSlot
from PyQt6.QtDBus import QDBusArgument, QDBusConnection, QDBusError, QDBusInterface, QDBusMessage
from PyQt6.QtGui import QColor, QFont, QFontMetricsF, QGuiApplication, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget
from draw import BAD, BG, DIM, FAINT, WHITE, Canvas

FAMILY, LETTERS = "Hack", 15  # the height of the letters in pixels, before any scaling of the screen
K = Qt.Key
KEYS = {
    K.Key_Up: "up", K.Key_Down: "down", K.Key_Left: "left", K.Key_Right: "right", K.Key_Home: "home", K.Key_End: "end",
    K.Key_PageUp: "pgup", K.Key_PageDown: "pgdn", K.Key_Insert: "insert", K.Key_Delete: "delete", K.Key_Backspace: "backspace",
    K.Key_Return: "enter", K.Key_Enter: "enter", K.Key_Space: "space", K.Key_Tab: "tab", K.Key_Backtab: "backtab", K.Key_Escape: "esc",
}  # fmt: skip
KEYS |= {getattr(K, f"Key_F{i}"): f"f{i}" for i in range(1, 13)}
# where the letters are on the keyboard, so that Ctrl+C is Ctrl+C in every layout
SPOTS = {a + i: ch for a, row in ((24, "qwertyuiop[]"), (38, "asdfghjkl;'"), (52, "zxcvbnm,./")) for i, ch in enumerate(row)}


# ── painting ──
QUARTERS = dict(zip("▘▝▀▖▌▞▛▗▚▐▜▄▙▟█", range(1, 16)))  # 1 and 2 above, 4 and 8 below
LINES = {}  # arms: up, right, down, left; 1 thin, 2 thick, 3 double
for chars, arms in (
    ("─━═", "0101"), ("│┃║", "1010"), ("┌┏╔", "0110"), ("┐┓╗", "0011"), ("└┗╚", "1100"), ("┘┛╝", "1001"),
    ("├┣╠", "1110"), ("┤┫╣", "1011"), ("┬┳╦", "0111"), ("┴┻╩", "1101"), ("┼╋╬", "1111"),
    ("╴╸ ", "0001"), ("╵╹ ", "1000"), ("╶╺ ", "0100"), ("╷╻ ", "0010"),
):  # fmt: skip
    LINES |= {ch: tuple(int(a) * k for a in arms) for k, ch in enumerate(chars, 1) if ch != " "}
ROUND = dict(zip("╭╮╯╰", ((1, 1), (-1, 1), (-1, -1), (1, -1))))
DASHES = {"┈": (4, 1), "┄": (3, 1), "╌": (2, 1), "┉": (4, 2), "┅": (3, 2), "╍": (2, 2), "┊": (-4, 1), "┆": (-3, 1), "╎": (-2, 1)}
BRAILLE = (0, 0), (0, 1), (0, 2), (1, 0), (1, 1), (1, 2), (0, 3), (1, 3)
SHADES = {"░": 64, "▒": 128, "▓": 191}
# signs that Hack does not have; without this every laptop would take them from another font. -1..1 is the width of a cell
STAR = [(math.sin(i * math.pi / 5) * (0.42 if i % 2 else 1), -math.cos(i * math.pi / 5) * (0.42 if i % 2 else 1)) for i in range(10)]
FILLED = {
    "✦": [[(0, -1.1), (0.24, -0.24), (1, 0), (0.24, 0.24), (0, 1.1), (-0.24, 0.24), (-1, 0), (-0.24, -0.24)]],
    "★": [STAR],
    "⚠": [
        [(0, -1), (1.05, 0.9), (-1.05, 0.9)], [(-0.13, -0.35), (0.13, -0.35), (0.13, 0.3), (-0.13, 0.3)],
        [(-0.13, 0.48), (0.13, 0.48), (0.13, 0.72), (-0.13, 0.72)],
    ],
    "∙": [[(-0.2, -0.2), (0.2, -0.2), (0.2, 0.2), (-0.2, 0.2)]],
}  # fmt: skip
POWER = [(0.85 * math.sin(a * math.pi / 12), 0.05 - 0.85 * math.cos(a * math.pi / 12)) for a in range(3, 22)]
STROKES = {"✓": [[(-0.85, 0.15), (-0.25, 0.8), (0.9, -0.8)]], "✗": [[(-0.75, -0.8), (0.75, 0.8)], [(0.75, -0.8), (-0.75, 0.8)]], "⏻": [POWER, [(0, -1), (0, -0.1)]]}
STROKES |= {"✔": STROKES["✓"], "✖": STROKES["✗"], "✘": STROKES["✗"]}
DRAWN = {*QUARTERS, *LINES, *ROUND, *DASHES, *SHADES, *FILLED, *STROKES, *"▔▕"}
DRAWN |= {chr(i) for i in (*range(0x2581, 0x2588), *range(0x2589, 0x2590), *range(0x2801, 0x2900))}


class Brush:
    """Paints rows of cells. Letters come from the font; blocks, lines and dots are drawn, so that they meet without gaps."""

    def __init__(self, letters):
        self.font = QFont(FAMILY)
        self.font.setStyleHint(QFont.StyleHint.Monospace)
        self.font.setPixelSize(letters)
        m = QFontMetricsF(self.font)
        self.w, self.h = max(4, round(m.horizontalAdvance("0"))), max(8, round(letters * 19 / 15))
        self.base = round((self.h - m.height()) / 2 + m.ascent())
        self.font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, self.w - m.horizontalAdvance("0"))
        self.fonts = self.font, QFont(self.font)
        self.fonts[1].setBold(True)
        self.sizes = [QFontMetricsF(f) for f in self.fonts]
        self.thin = max(1, round(letters / 13))
        self.widths, self.colors = {}, {}

    def color(self, v):
        c = self.colors.get(v)
        if not c:
            if len(self.colors) > 30000:
                self.colors.clear()
            c = self.colors[v] = QColor(*v)
        return c

    def fits(self, ch, bold):
        """The width of a letter that does not come from our font; 0 if it has the usual one."""
        k = ch, bold
        if k not in self.widths:
            v = self.sizes[bold].horizontalAdvance(ch)
            self.widths[k] = 0 if abs(v - self.w) < 0.01 else v - self.font.letterSpacing()
        return self.widths[k]

    def row(self, q, x0, y0, ch, fg, bg, bd, lo, hi, art=()):
        """Columns lo..hi of one row, whose left upper corner is at x0, y0. art: what the program has painted itself, as (picture, column,
        first line of it in this row, how much of it is there); it lies on the plain background, below everything else."""
        W, H = self.w, self.h
        for plain in (True, False) if art else (None,):
            x = lo
            while x < hi:
                e = x + 1
                while e < hi and bg[e] == bg[x]:
                    e += 1
                if plain is None or plain == (bg[x] == BG):
                    q.fillRect(x0 + x * W, y0, (e - x) * W, H, self.color(bg[x]))
                x = e
            for px, at, top, k in art if plain else ():
                q.setOpacity(k)
                q.drawPixmap(x0 + at * W, y0, px, 0, top, px.width(), H)
                q.setOpacity(1)
        x = lo
        while x < hi:
            s = ch[x]
            e = x + 1
            if s == " " or not s:
                x = e
                continue
            X, col = x0 + x * W, self.color(fg[x])
            if s in DRAWN:
                if s in "█▀▄━─▔" or "▁" <= s <= "▇":  # these just go on: one piece for all of them
                    while e < hi and ch[e] == s and fg[e] == fg[x]:
                        e += 1
                self.shape(q, s, X, y0, (e - x) * W, col, bd[x])
            else:
                bold = bool(bd[x])
                q.setFont(self.fonts[bold])
                q.setPen(col)
                wide = self.fits(s, bold)
                if wide:
                    self.stranger(q, s, X, y0, wide)
                else:
                    while e < hi and ch[e] and fg[e] == fg[x] and bool(bd[e]) == bold and ch[e] not in DRAWN and not self.fits(ch[e], bold):
                        e += 1
                    q.drawText(QPointF(X, y0 + self.base), "".join(ch[x:e]).rstrip())
            x = e

    def stranger(self, q, s, x, y, wide):
        """A sign the font does not have comes from another one; it still gets exactly its cell."""
        room = self.w * (2 if unicodedata.east_asian_width(s) in "WF" else 1)
        k = min(1, room / wide)
        q.save()
        q.translate(x + (room - wide * k) / 2, y + self.base)
        q.scale(k, 1)
        q.drawText(QPointF(0, 0), s)
        q.restore()

    def shape(self, q, s, x, y, w, col, bold=False):
        """Blocks, lines, dots and signs. `w` may be many cells wide for those that just go on."""
        W, H, t = self.w, self.h, self.thin
        cx, cy = x + W / 2, y + H / 2
        rect = lambda a, b, c, d: q.fillRect(QRectF(a, b, c, d), col)
        if s in QUARTERS:
            m = QUARTERS[s]
            half = round(H / 2)
            if m in (3, 12, 15):
                rect(x, y if m & 1 else y + half, w, H if m == 15 else half if m == 3 else H - half)
            else:
                for i, (a, b, d) in enumerate(((x, y, half), (cx, y, half), (x, y + half, H - half), (cx, y + half, H - half))):
                    if m >> i & 1:
                        rect(a, b, W / 2, d)
        elif "▁" <= s <= "▇":
            h = round((ord(s) - 0x2580) / 8 * H)
            rect(x, y + H - h, w, h)
        elif "▉" <= s <= "▏":
            rect(x, y, W * (0x2590 - ord(s)) / 8, H)
        elif s == "▔":
            rect(x, y, w, round(H / 8))
        elif s == "▕":
            rect(x + W * 7 / 8, y, W / 8, H)
        elif s in SHADES:
            q.fillRect(QRectF(x, y, w, H), QColor(col.red(), col.green(), col.blue(), SHADES[s]))
        elif 0x2800 < ord(s) < 0x2900:
            r = max(2, round(W * 0.22))
            for k, (i, j) in enumerate(BRAILLE):
                if ord(s) >> k & 1:
                    rect(round(x + W * (0.25 + 0.5 * i) - r / 2), round(y + H * (0.125 + 0.25 * j) - r / 2), r, r)
        elif s in LINES:
            up, right, down, left = LINES[s]
            if max(up, right, down, left) == 3:
                self.double(rect, x, y, up, right, down, left)
                return
            v = t * max(up, down, right, left)
            a, b = round(cx - v / 2), round(cy - v / 2)
            if left and right:
                rect(x, b, w, v)
            elif left or right:
                rect(x if left else a, b, a + v - x if left else x + W - a, v)
            if up:
                rect(a, y, v, b + v - y)
            if down:
                rect(a, b, v, y + H - b)
        elif s in ROUND:
            i, j = ROUND[s]
            r = W / 2 - 0.5
            p = QPainterPath(QPointF(cx + i * W / 2, round(cy - t / 2) + t / 2))
            p.quadTo(QPointF(round(cx - t / 2) + t / 2, round(cy - t / 2) + t / 2), QPointF(round(cx - t / 2) + t / 2, cy + j * r))
            p.lineTo(QPointF(round(cx - t / 2) + t / 2, cy + j * H / 2))
            self.smooth(q, p, QPen(col, t))
        elif s in FILLED or s in STROKES:
            p = QPainterPath()
            for points in FILLED.get(s) or STROKES[s]:
                points = [QPointF(cx + a * W / 2, cy + H / 20 + b * W / 2) for a, b in points]
                p.moveTo(points[0])
                for a in points[1:]:
                    p.lineTo(a)
                if s in FILLED:
                    p.closeSubpath()
            if s in FILLED:
                self.smooth(q, p, None, col)
            else:
                S = Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin
                self.smooth(q, p, QPen(col, H / 19 * (2.2 if bold or s in "✔✖✘" else 1.5), *S))
        else:
            n, k = DASHES[s]
            v = t * k
            for i in range(abs(n)):
                if n > 0:
                    rect(x + W * (i + 0.25) / n, round(cy - v / 2), W / n / 2, v)
                else:
                    rect(round(cx - v / 2), y + H * (i + 0.25) / -n, v, H / -n / 2)

    def smooth(self, q, path, pen, brush=None):
        q.save()
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        q.setPen(pen or Qt.PenStyle.NoPen)
        q.setBrush(brush or Qt.BrushStyle.NoBrush)
        q.drawPath(path)
        q.restore()

    def double(self, rect, x, y, up, right, down, left):
        """Two lines instead of one: the outer goes round the corner, the inner stays inside."""
        W, H, t = self.w, self.h, self.thin
        d = max(t + 1, round(W / 6))
        cx, cy = round(x + W / 2 - t / 2), round(y + H / 2 - t / 2)
        for side in (-1, 1):
            b = cy + side * d  # a level line
            if left or right:
                near = cx + (d if (down if side > 0 else up) else -d)
                far = cx - (d if (down if side > 0 else up) else -d)
                a0 = x if left else near if not left and right else far
                a1 = x + W if right else (far if left else near) + t
                if left and right and (down if side > 0 else up):
                    rect(x, b, cx - d + t - x, t)
                    rect(cx + d, b, x + W - cx - d, t)
                else:
                    rect(min(a0, a1), b, abs(a1 - a0), t)
            a = cx + side * d  # an upright one
            if up or down:
                near = cy + (d if (right if side > 0 else left) else -d)
                far = cy - (d if (right if side > 0 else left) else -d)
                b0 = y if up else near if not up and down else far
                b1 = y + H if down else (far if up else near) + t
                if up and down and (right if side > 0 else left):
                    rect(a, y, t, cy - d + t - y)
                    rect(a, cy + d, t, y + H - cy - d)
                else:
                    rect(a, min(b0, b1), t, abs(b1 - b0))


def painted(draw, w, h, now, px=None):
    """What a program paints itself (Canvas.paint), as a picture; a mistake in it must not take the window down."""
    px = px or QPixmap(w, h)
    px.fill(Qt.GlobalColor.transparent)
    q = QPainter(px)
    q.setRenderHint(QPainter.RenderHint.Antialiasing)
    try:
        draw(q, w, h, now)
    except Exception:
        traceback.print_exc()
    q.end()
    return px


def picture(c, scale=2, margin=8):
    """A finished canvas as a picture (tests, the README)."""
    b = Brush(LETTERS * scale)
    m = margin * scale
    px = QPixmap(c.w * b.w + 2 * m, c.h * b.h + 2 * m)
    px.fill(QColor(*BG))
    q = QPainter(px)
    art = [(painted(draw, w * b.w, h * b.h, time.time()), x, y, h, k) for x, y, w, h, draw, _, _, k in c.art]
    for y in range(c.h):
        strips = [(p, x, (y - top) * b.h, k) for p, x, top, h, k in art if top <= y < top + h]
        b.row(q, m, m + y * b.h, c.ch[y], c.fg[y], c.bg[y], c.bd[y], 0, c.w, strips)
    q.end()
    return px


# ── the window ──
SCREENS = "/sys/class/drm/card*-*/dpms"
MARGIN, CORNER, EDGE = 8, 10, 6
SMALLEST, USUAL = (84, 24), (135, 38)  # in cells; a program that needs more changes window.SMALLEST
BUTTONS = "close", "full", "hide"  # from the right


def dark():
    """Is every screen off (the lid is closed)? Then drawing would only warm the laptop."""
    states = []
    for path in glob.glob(SCREENS):
        try:
            with open(path) as f:
                states.append(f.read().strip())
        except OSError:
            pass
    return bool(states) and "On" not in states


class Window(QWidget):
    """Without the frame of the desktop: the first rows of the canvas are the title bar, the buttons are painted above them."""

    def __init__(self, desk, app):
        super().__init__(None, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.desk, self.app = desk, app
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.canvas = self.back = self.brush = None
        self.rows, self.art = [], {}
        self.button = None  # the one under the mouse
        self.grip = None  # where the title bar was taken hold of
        self.wheel = 0
        self.drawn = self.looked = 0
        self.off = False
        app.mouse, app.hover, app.front = (-1, -1), None, True
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.frame)
        self.motion = QTimer(self)
        self.motion.timeout.connect(self.move_on)
        size = desk.remember().get("letters")
        self.letters(size if isinstance(size, int) else LETTERS)

    # ── size ──
    def letters(self, n):
        self.size_ = max(10, min(30, n))
        self.fit()

    def place(self):
        """The size and, where the desktop allows it, the place of the last time."""
        old = self.desk.remember().get("window")  # an older version of the program may have kept something else under that name
        if not (isinstance(old, str) and self.restoreGeometry(QByteArray.fromBase64(old.encode()))):
            b, room = Brush(self.size_), QGuiApplication.primaryScreen().availableGeometry()
            self.resize(
                min(USUAL[0] * b.w + 2 * MARGIN, round(room.width() * 0.96)), min(USUAL[1] * b.h + 2 * MARGIN, round(room.height() * 0.94))
            )

    def fit(self):
        """A canvas and a picture of it for the size the window has now, in the real pixels of the screen."""
        k = self.devicePixelRatioF()
        n, m = round(self.size_ * k), round(MARGIN * k)
        b = Brush(n)
        self.setMinimumSize(math.ceil((SMALLEST[0] * b.w + 2 * m) / k), math.ceil((SMALLEST[1] * b.h + 2 * m) / k))
        w, h = round(self.width() * k), round(self.height() * k)
        while n > 8 and ((w - 2 * m) // b.w < SMALLEST[0] or (h - 2 * m) // b.h < SMALLEST[1]):
            n -= 1  # a desktop with tiles makes windows as small as it likes
            b = Brush(n)
        self.brush = b
        self.canvas = Canvas(max(1, (w - 2 * m) // b.w), max(1, (h - 2 * m) // b.h))
        self.x0, self.y0 = (w - self.canvas.w * b.w) // 2, m
        self.rows, self.art = [None] * self.canvas.h, {}
        self.back = QPixmap(w, h)
        self.back.fill(Qt.GlobalColor.transparent)
        q = QPainter(self.back)
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        q.setBrush(QColor(*BG))
        if self.isMaximized() or self.isFullScreen():
            q.fillRect(0, 0, w, h, QColor(*BG))
        else:
            q.setPen(QPen(QColor(*FAINT), max(1, round(k))))
            q.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), CORNER * k, CORNER * k)
        q.end()
        for name in ("key_", "cache"):  # what the programs keep of a frame of another size
            if name == "cache" and hasattr(self.app, name):
                self.app.cache.clear()
            elif hasattr(self.app, name):
                self.app.key_ = None

    def resizeEvent(self, e):
        self.fit()
        self.frame()

    def changeEvent(self, e):
        if e.type() == QEvent.Type.WindowStateChange:
            self.fit()
            self.soon()
        elif e.type() == QEvent.Type.ActivationChange:
            self.app.front = self.isActiveWindow()
            if not self.app.front:
                self.leave()

    # ── frames ──
    def showEvent(self, e):
        self.tell("shown", True)
        self.soon()

    def hideEvent(self, e):
        self.timer.stop()
        self.motion.stop()
        self.desk.remember(window=bytes(self.saveGeometry().toBase64()).decode())
        self.tell("shown", False)

    def soon(self):
        """After a key or a click the answer is there at once, but never more than 25 pictures a second."""
        if self.isVisible():
            self.timer.start(max(0, round(40 - (time.time() - self.drawn) * 1000)))

    def frame(self):
        now = time.time()
        if now - self.looked > 1:
            self.looked, self.off = now, dark()
        seen = not self.off and not self.isMinimized() and self.windowHandle() and self.windowHandle().isExposed()
        if seen:
            self.drawn = now
            try:
                self.app.draw(self.canvas, now)
            except Exception as e:
                traceback.print_exc()
                c = self.canvas
                c.clear()
                self.app.key_ = None
                c.center(c.h // 2, f"Ошибка отображения. {type(e).__name__}: {e}"[: c.w - 4], BAD)
            self.paint()
        fps = getattr(self.app, "fps", 8) if seen else 2
        self.timer.start(round(1000 / (fps if self.app.front else min(5, fps))))
        fast = max((a["fps"] for a in self.art.values()), default=0) if seen and self.app.front else 0
        if fast <= fps:
            self.motion.stop()
        elif not self.motion.isActive() or self.motion.interval() != 1000 // fast:
            self.motion.start(1000 // fast)
        self.over()

    def over(self):
        """Has the program had enough?"""
        if getattr(self.app, "quit", False):
            self.app.quit = False
            self.close()

    def paint(self):
        """Only what differs from the frame before."""
        c, b, k = self.canvas, self.brush, self.devicePixelRatioF()
        q = None
        before, self.art = self.art, {}
        for x, y, w, h, draw, key, fps, part in c.art:
            a = before.pop((x, y, w, h), None)
            same = a and (a["key"], a["part"]) == (key, part) and not fps
            px = a["px"] if same else painted(draw, w * b.w, h * b.h, time.time(), a and a["px"])
            self.art[x, y, w, h] = dict(key=key, part=part, fps=fps, draw=draw, px=px, new=not same)
        spots = [p for p, a in self.art.items() if a["new"]] + [*before]
        for y, now in enumerate(zip(c.ch, c.fg, c.bg, c.bd)):
            old = self.rows[y]
            here = [(x, x + w) for x, top, w, h in spots if top <= y < top + h]
            if now == old and not here:
                continue
            lo, hi = 0, c.w
            if old:
                lo, hi = hi, 0
                for new, was in zip(now, old):
                    if new != was:
                        lo = min(lo, next(i for i in range(c.w) if new[i] != was[i]))
                        hi = max(hi, next(i for i in range(c.w, 0, -1) if new[i - 1] != was[i - 1]))
                lo, hi = max(0, min([lo] + [a for a, _ in here])), min(c.w, max([hi] + [a for _, a in here]))
            self.rows[y] = now
            q = q or QPainter(self.back)
            top = self.y0 + y * b.h
            q.setClipRect(self.x0 + lo * b.w, top, (hi - lo) * b.w, b.h)
            b.row(q, self.x0, top, *now, lo, hi, self.strips(y))
            self.update(int((self.x0 + lo * b.w) / k) - 1, int(top / k) - 1, int((hi - lo) * b.w / k) + 3, int(b.h / k) + 3)
        if q:
            q.end()

    def strips(self, y):
        """The part of every painted picture that belongs into this row."""
        return [(a["px"], x, (y - top) * self.brush.h, a["part"]) for (x, top, w, h), a in self.art.items() if top <= y < top + h]

    def move_on(self):
        """Between two frames: only the pictures that move by themselves."""
        b, k = self.brush, self.devicePixelRatioF()
        q = QPainter(self.back)
        for (x, y, w, h), a in self.art.items():
            if a["fps"] and y + h <= len(self.rows) and None not in self.rows[y : y + h]:
                painted(a["draw"], w * b.w, h * b.h, time.time(), a["px"])
                q.setClipRect(self.x0 + x * b.w, self.y0 + y * b.h, w * b.w, h * b.h)
                for j in range(y, y + h):
                    b.row(q, self.x0, self.y0 + j * b.h, *self.rows[j], max(0, x), min(self.canvas.w, x + w), self.strips(j))
                self.update(int((self.x0 + x * b.w) / k) - 1, int((self.y0 + y * b.h) / k) - 1, int(w * b.w / k) + 3, int(h * b.h / k) + 3)
        q.end()

    def paintEvent(self, e):
        q, k, r = QPainter(self), self.devicePixelRatioF(), e.rect()
        q.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        q.drawPixmap(QRectF(r), self.back, QRectF(r.x() * k, r.y() * k, r.width() * k, r.height() * k))
        if r.top() < 28:
            q.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            q.setRenderHint(QPainter.RenderHint.Antialiasing)
            for name in BUTTONS:
                hot = name == self.button
                x, y = self.spot(name)
                q.setPen(QPen(QColor(*((BAD if name == "close" else WHITE) if hot else DIM)), 1.4))
                if name == "close":
                    q.drawLine(QPointF(x - 4, y - 4), QPointF(x + 4, y + 4))
                    q.drawLine(QPointF(x + 4, y - 4), QPointF(x - 4, y + 4))
                elif name == "full":
                    q.drawRoundedRect(QRectF(x - 4, y - 4, 8, 8), 1.5, 1.5)
                else:
                    q.drawLine(QPointF(x - 4, y + 1), QPointF(x + 4, y + 1))
        q.end()

    # ── the title bar: three buttons, moving, resizing ──
    def spot(self, name):
        return self.width() - 22 - 28 * BUTTONS.index(name), 15

    def edges(self, p):
        """Which edges of the window are under the mouse."""
        none = Qt.Edge(0)
        if self.isMaximized() or self.isFullScreen():
            return none
        a = Qt.Edge.LeftEdge if p.x() < EDGE else Qt.Edge.RightEdge if p.x() >= self.width() - EDGE else none
        b = Qt.Edge.TopEdge if p.y() < EDGE else Qt.Edge.BottomEdge if p.y() >= self.height() - EDGE else none
        return a | b

    def press(self, name):
        if name == "close":
            self.close()
        elif name == "full":
            if self.isMaximized() or self.isFullScreen():
                self.showNormal()
            else:
                self.showMaximized()
                QTimer.singleShot(300, lambda: self.isMaximized() or self.showFullScreen())  # Sway and i3 know only this
        elif self.desk.tray:
            self.hide()
        else:
            self.showMinimized()

    # ── the mouse ──
    def tell(self, what, *a):
        """Something the program may want to know; a mistake in it must not take the window down."""
        f = getattr(self.app, what, None)
        try:
            return f(*a) if callable(f) else None
        except Exception:
            traceback.print_exc()
            self.app.key_ = None

    def key(self, name):
        if name:
            self.tell("key", name)
            self.soon()

    def look(self, p):
        """What is under the mouse; returns the cell."""
        k, b, c = self.devicePixelRatioF(), self.brush, self.canvas
        x, y = int((p.x() * k - self.x0) // b.w), int((p.y() * k - self.y0) // b.h)
        if (x, y) != self.app.mouse:
            self.app.mouse = x, y
            self.soon()
        name = next((n for hx, hy, w, h, n in reversed(c.hits) if hx <= x < hx + w and hy <= y < hy + h), None)
        button = next((n for n in BUTTONS if abs(p.x() - self.spot(n)[0]) < 14 and p.y() < 28), None)
        if button != self.button:
            self.button = button
            self.update(self.width() - 100, 0, 100, 28)
        self.app.hover = name
        e = self.edges(p)
        S = Qt.CursorShape
        self.setCursor({
            1: S.SizeVerCursor, 8: S.SizeVerCursor, 2: S.SizeHorCursor, 4: S.SizeHorCursor,
            3: S.SizeFDiagCursor, 12: S.SizeFDiagCursor, 5: S.SizeBDiagCursor, 10: S.SizeBDiagCursor,
        }.get(e.value, S.PointingHandCursor if name or button else S.ArrowCursor))  # fmt: skip
        return x, y

    def leave(self):
        self.app.mouse, self.app.hover = (-1, -1), None
        if self.button:
            self.button = None
            self.update(self.width() - 100, 0, 100, 28)
        self.soon()

    def leaveEvent(self, e):
        self.leave()

    def mousePressEvent(self, e):
        p = e.position()
        x, y = self.look(p)
        B = Qt.MouseButton
        if e.button() == B.LeftButton:
            if self.button:
                self.press(self.button)
            elif self.edges(p):
                self.windowHandle().startSystemResize(self.edges(p))
            elif self.tell("pointer", "press", x, y):
                self.soon()
            elif self.app.hover:
                self.key(self.app.hover.split("#")[0])
            elif y < 3:
                self.grip = p  # the desktop takes over once the mouse moves: a double click stays possible
        elif e.button() == B.RightButton and self.app.hover:
            self.key("right:" + self.app.hover)
        elif e.button() == B.MiddleButton:
            self.paste(QGuiApplication.clipboard().text(QGuiApplication.clipboard().Mode.Selection))

    def mouseDoubleClickEvent(self, e):
        x, y = self.look(e.position())
        if e.button() == Qt.MouseButton.LeftButton and y < 3 and not self.app.hover and not self.button:
            self.press("full")
        else:
            self.mousePressEvent(e)

    def mouseMoveEvent(self, e):
        x, y = self.look(e.position())
        if self.grip:
            if (e.position() - self.grip).manhattanLength() > 5:
                self.grip = None
                self.windowHandle().startSystemMove()
        elif not self.tell("pointer", "move", x, y) and e.buttons() & Qt.MouseButton.LeftButton:
            self.key("drag")

    def mouseReleaseEvent(self, e):
        if self.grip:
            self.grip = None
        elif e.button() == Qt.MouseButton.LeftButton and not self.tell("pointer", "release", *self.look(e.position())):
            self.key("drop")

    def wheelEvent(self, e):
        self.wheel += e.angleDelta().y()
        while abs(self.wheel) >= 120:
            up = self.wheel > 0
            self.wheel -= 120 if up else -120
            self.key("wheelup" if up else "wheeldown")

    # ── the keyboard ──
    def event(self, e):
        if e.type() == QEvent.Type.KeyPress and e.key() in (K.Key_Tab, K.Key_Backtab):
            self.keyPressEvent(e)  # otherwise Qt would look for something else to give the focus to
            return True
        if e.type() == QEvent.Type.DevicePixelRatioChange:  # another screen, or another scaling of this one
            self.fit()
            self.soon()
        return super().event(e)

    def keyPressEvent(self, e):
        M = Qt.KeyboardModifier
        ctrl, shift = bool(e.modifiers() & M.ControlModifier), bool(e.modifiers() & M.ShiftModifier)
        letter = SPOTS.get(e.nativeScanCode()) or (chr(e.key()).lower() if e.key() < 0x110000 else "")
        if ctrl and letter == "v" or shift and e.key() == K.Key_Insert:
            self.paste(QGuiApplication.clipboard().text())
        elif ctrl and e.key() in (K.Key_Plus, K.Key_Equal, K.Key_Minus, K.Key_0):
            n = LETTERS if e.key() == K.Key_0 else self.size_ + (-1 if e.key() == K.Key_Minus else 1)
            self.letters(n)
            self.desk.remember(letters=self.size_)
            self.soon()
        elif e.key() in KEYS:
            self.key(KEYS[e.key()])
        elif ctrl and letter:
            self.key("ctrl-" + letter)
        else:
            self.key(e.text())

    def inputMethodEvent(self, e):
        self.key(e.commitString())
        e.accept()

    def paste(self, text):
        if text:
            self.tell("paste", text)
            self.soon()

    def closeEvent(self, e):
        if self.desk.tray and self.tell("closing"):
            e.ignore()
            return self.hide()
        self.timer.stop()
        e.accept()
        QTimer.singleShot(0, self.desk.closed)


# ── the process ──
def screen():
    """Is there a desktop to show anything on? Without one Qt would end the program at once, so this has to be asked before there is a
    QApplication. A name alone says nothing: it may be left over from a session that is gone."""
    if os.environ.get("QT_QPA_PLATFORM", "").split(":")[0] in ("offscreen", "minimal", "vnc"):
        return True
    way, x = os.environ.get("WAYLAND_DISPLAY"), os.environ.get("DISPLAY", "")
    here = re.match(r"(?:unix)?:(\d+)", x)
    doors = [os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), way)] if way else []
    doors += [f"/tmp/.X11-unix/X{here[1]}", f"\0/tmp/.X11-unix/X{here[1]}"] if here else []
    for door in doors:
        with socket.socket(socket.AF_UNIX) as s:
            if not s.connect_ex(door):
                return True
    return bool(x) and not here  # the screen of another computer


bus = QDBusConnection.sessionBus()
NOTES = "org.freedesktop.Notifications"


class Desk(QObject):
    """One process: the icon in the tray (`icon`, `menu` belong to the program), and the window whenever it is wanted.

    name       of the .desktop file, without the ending
    address    on the session bus, where a second start and the installer find this one
    make()     builds the app for a new window; if it has close(), that is called when the window is closed
    art        the name of the picture of the program
    command    starts the program; "--tray" is added for the start after login
    stay       True: without a tray the process goes on after the window is closed (it still has notifications to send)
    """

    def __init__(self, name, title, address, make, art, command, stay=False):
        super().__init__()
        self.name, self.title, self.address, self.make, self.art = name, title, address, make, art
        self.command, self.stay = command, stay
        self.memory = os.path.expanduser(f"~/.local/state/{name}.json")
        self.window = None
        self.said, self.wish = 0, ""  # the number of the last notification, and the key that shows what it is about
        q = QApplication.instance()
        q.setApplicationName(name)
        q.setApplicationDisplayName(title)
        q.setDesktopFileName(name)
        q.setQuitOnLastWindowClosed(False)
        self.icon, self.menu = QSystemTrayIcon(), QMenu()
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(lambda why: why == QSystemTrayIcon.ActivationReason.Trigger and self.toggle())

        @pyqtClassInfo("D-Bus Interface", address)
        class Door(QObject):
            """What a second start of the program and the installer may ask for."""

            @pyqtSlot(str)
            def present(_, token):
                if token:  # Wayland: the right to come to the front, from whoever was clicked
                    os.environ["XDG_ACTIVATION_TOKEN"] = token
                self.show()

            @pyqtSlot()
            def quit(_):
                QTimer.singleShot(0, self.quit)

        self.door = Door()
        for signal_ in ("ActivationToken", "ActionInvoked"):
            bus.connect("", "/org/freedesktop/Notifications", NOTES, signal_, self.heard)

    @property
    def tray(self):
        return QSystemTrayIcon.isSystemTrayAvailable()

    def first(self):
        """True for the first process of this user; a later one only asks the first to show its window. Without a session bus they cannot
        find each other, so every one is the first."""
        bus.registerObject("/app", self.door, QDBusConnection.RegisterOption.ExportAllSlots)
        if bus.registerService(self.address) or not bus.isConnected():
            return True
        if "--tray" not in sys.argv:
            token = os.environ.get("XDG_ACTIVATION_TOKEN", "")
            QDBusInterface(self.address, "/app", self.address, bus).call("present", token)
        return False

    def run(self):
        """Until quit(). A mistake in a slot must not end the program, and signals have to reach Python."""
        sys.excepthook = lambda *e: traceback.print_exception(*e)
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, lambda *_: self.quit())
        wake = QTimer()
        wake.timeout.connect(self.wake)
        wake.start(500)
        self.icon.show()
        if "--tray" not in sys.argv:
            self.show()
        QApplication.instance().exec()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)  # no tidying up: Qt and Python would do it in an order that ends in a crash

    def wake(self):
        """Twice a second: signals come through, and a program that ends while its window is hidden is noticed."""
        if self.window and not self.window.isVisible():
            self.window.over()

    # ── the window ──
    def show(self):
        if not self.window:
            self.window = Window(self, self.make())
            self.window.setWindowTitle(self.title)
            self.window.setWindowIcon(QIcon.fromTheme(self.art))
            self.window.place()
        w = self.window
        if w.isVisible() and (w.isMinimized() or not w.windowHandle().isExposed()):
            w.hide()  # minimized, covered or on another desktop: on Wayland only a new window may come forward by itself
            w.setWindowState(w.windowState() & ~Qt.WindowState.WindowMinimized)
        w.show()
        w.raise_()
        w.activateWindow()

    def toggle(self):
        w = self.window
        if w and w.isVisible() and not w.isMinimized() and w.isActiveWindow():
            w.hide()  # the icon has just been clicked, so there is a tray
        else:
            self.show()

    def closed(self):
        w, self.window = self.window, None
        if w:
            w.tell("close")
            w.deleteLater()
        if not self.tray and not self.stay:
            self.quit()

    def quit(self):
        self.stay = True
        if self.window:
            self.window.hide()
            self.closed()
        self.icon.hide()
        QTimer.singleShot(50, QApplication.instance().quit)

    # ── around the window ──
    def say(self, title, text, button="", key=""):
        """A silent notification in place of the one before; with a button a click on it opens the window, and then the program
        gets `key` as if it had been pressed: the way to the screen the notification is about."""
        self.wish = key
        number = QDBusArgument()
        number.add(self.said, QMetaType.Type.UInt.value)
        buttons = QDBusArgument()
        buttons.add(["default", button, "open", button] if button else [], QMetaType.Type.QStringList.value)
        m = QDBusMessage.createMethodCall(NOTES, "/org/freedesktop/Notifications", NOTES, "Notify")
        m.setArguments([self.title, number, self.art, title, text, buttons, {"suppress-sound": True, "desktop-entry": self.name}, -1])
        bus.callWithCallback(m, self.noted, self.unheard)

    @pyqtSlot(QDBusMessage)
    def noted(self, m):
        self.said = m.arguments()[0]

    @pyqtSlot(QDBusError, QDBusMessage)
    def unheard(self, e, m):
        """No program shows notifications here."""

    @pyqtSlot(QDBusMessage)
    def heard(self, m):
        """ActivationToken: the right to come to the front; ActionInvoked, right after it: the click itself."""
        n, what = m.arguments()
        if n == self.said:
            if m.member() == "ActivationToken":
                os.environ["XDG_ACTIVATION_TOKEN"] = what
            else:
                self.show()
                self.window.key(self.wish)

    def autostart(self, on):
        """The icon right after login, on every desktop that follows the XDG rules."""
        path = os.path.expanduser(f"~/.config/autostart/{self.name}.desktop")
        text = f"[Desktop Entry]\nType=Application\nName={self.title}\nIcon={self.art}\nExec={self.command} --tray\n"
        old = ""
        if os.path.exists(path):
            with open(path) as f:
                old = f.read()
        if on and old != text:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)
        elif not on and old:
            os.remove(path)

    def remember(self, **new):
        """Reads and changes what is kept between runs: the size of the window and of the letters."""
        try:
            with open(self.memory) as f:
                d = json.load(f)
            assert isinstance(d, dict)
        except (OSError, ValueError, AssertionError):
            d = {}
        if any(d.get(k) != v for k, v in new.items()):
            d.update(new)
            os.makedirs(os.path.dirname(self.memory), exist_ok=True)
            with open(self.memory + ".new", "w") as f:
                json.dump(d, f)
            os.replace(self.memory + ".new", self.memory)
        return d
