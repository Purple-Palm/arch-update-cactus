"""What the icon in the tray tells (lib/tray.py): the update that runs right now, and the updates that wait.

Whatever runs an update (arch-update-ui, arch-update-auto) keeps a small file about it in the runtime folder for as
long as it runs, so the icon follows it with the window hidden or closed too. The waiting updates are the ones
arch-update's own check left in its state folder, the same its own applet reads.

Nothing here raises: an icon is no reason to fail an update.
"""
import functools
import json
import os
import re
import time

RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
FILE = os.path.join(RUNTIME, "arch-update-live.json")
EVERY = 1.0                 # seconds between two writes of the part done
# In the app's own window (lib/tray.py): a file that says how rarely it is enough to draw, while there is one.
WINDOW = os.environ.get("ARCH_UPDATE_WINDOW")


def pace():
    """The seconds between two frames that are enough now, the window being hidden or not the active one; None for as
    many frames as the UI likes."""
    if not WINDOW:
        return None
    try:
        with open(WINDOW) as f:
            return min(1.0, max(0.03, float(f.read())))
    except (OSError, ValueError):
        return None


def born(pid):
    """When a process started (in the kernel's own count): a number given to another one later is not taken for it."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read()
        return int(stat[stat.rfind(b")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


class Live:
    """Written by the process that runs the update."""

    def __init__(self):
        self.facts, self.wrote = None, 0.0

    def begin(self, mode):
        self.facts = {"pid": os.getpid(), "born": born(os.getpid()), "mode": mode, "state": "running", "done": None,
                      "window": WINDOW}
        self._write()

    def tell(self, **facts):
        """Something about it changed. Outside an update (a fix from the menu asks too) there is nothing to tell."""
        if self.facts is None or all(self.facts.get(k) == v for k, v in facts.items()):
            return
        self.facts.update(facts)
        self._write()

    def progress(self, part):
        """How much is done, part() giving 0…1: asked and said once a second at most, in whole percents."""
        if self.facts is not None and time.monotonic() - self.wrote >= EVERY:
            self.tell(done=round(max(0.0, min(1.0, part())), 2))

    def end(self):
        if self.facts is None:
            return
        self.facts = None
        try:
            os.remove(FILE)
        except OSError:
            pass

    def _write(self):
        self.wrote = time.monotonic()
        new = f"{FILE}.{os.getpid()}"
        try:
            with open(new, "w", encoding="utf-8") as f:
                json.dump(self.facts, f, ensure_ascii=False)
            os.replace(new, FILE)
        except (OSError, ValueError):
            pass


LIVE = Live()


def shown(run):
    """An update shown by the icon from its beginning to its end. A demo never is."""
    @functools.wraps(run)
    def wrapped(view, *args, **kw):
        if not kw.get("demo"):
            LIVE.begin("manual" if kw.get("manual") else "auto")
        try:
            return run(view, *args, **kw)
        finally:
            LIVE.end()
    return wrapped


# ───────────────────────────── read by the icon ─────────────────────────────

def running():
    """The update running now: {"mode", "state": "running" | "question", "done": the part or None, "window": the app's
    own window it runs in or None}, None without one (a file left by a program that was killed says nothing)."""
    try:
        with open(FILE, encoding="utf-8") as f:
            facts = json.load(f)
        if facts["born"] is not None and born(int(facts["pid"])) == facts["born"]:
            return facts
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def upstream_state():
    return os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "arch-update")


def lines(name):
    try:
        with open(os.path.join(upstream_state(), name), encoding="utf-8", errors="replace") as f:
            return [line.strip() for line in f if line.strip()]
    except OSError:
        return []


def waiting():
    """The updates the last check found: {"packages", "aur", "flatpak"}: "name old -> new" lines, and "checked":
    when it looked, in seconds since the epoch, None when it never did."""
    every = lines("last_updates_check")                 # written once the check is over: never half a list
    aur, flatpak = set(lines("last_updates_check_aur")), set(lines("last_updates_check_flatpak"))
    checked, stamp = None, lines("last_updates_check_time")     # empty until the first check (its applet makes the files)
    if stamp and stamp[0].isdigit():
        checked = int(stamp[0])
    elif not os.path.exists(os.path.join(upstream_state(), "last_updates_check_time")):     # before arch-update 4.5
        try:
            checked = int(os.stat(os.path.join(upstream_state(), "last_updates_check")).st_mtime)
        except OSError:
            pass
    return {"packages": [v for v in every if v not in aur and v not in flatpak], "aur": [v for v in every if v in aur],
            "flatpak": [v for v in every if v in flatpak and v not in aur], "checked": checked}


def only_when_relevant():
    """arch-update's own setting ShowTrayWhenRelevant: no icon while there is nothing to update."""
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    try:
        with open(os.path.join(config, "arch-update", "arch-update.conf"), encoding="utf-8", errors="replace") as f:
            return bool(re.search(r"(?m)^\s*ShowTrayWhenRelevant\s*$", f.read()))
    except OSError:
        return False


# ───────────────────────────── what the icon shows and says ─────────────────────────────

NOT_REBOOT = re.compile(r"(?:\s+—\s+|,\s*)НЕ перезагружайся\b.*$")


def look(run, wait, bad):
    """(what the icon is, its number): run from running(), wait from waiting(), bad the last update while it says not
    to reboot (engine.unresolved). What needs the user comes first."""
    if run:
        return ("question", None) if run["state"] == "question" else ("running", run["done"])
    if bad:
        return "trouble", None
    if wait["checked"] is None:
        return "unknown", None
    count = sum(len(wait[k]) for k in ("packages", "aur", "flatpak"))
    return ("updates", count) if count else ("fresh", None)


def words(run, wait, bad, now):
    """The same in words: (the first line of the tooltip and the menu, the quieter second one or "")."""
    kind, n = look(run, wait, bad)
    if kind == "question":
        return "Обновление ждёт ответа", "Ответить можно в окне программы"
    if kind == "running":
        more = "Ручной режим, вопросы в окне программы" if run["mode"] == "manual" else ""
        return "Идёт обновление" + (f": {n * 100:.0f} %" if n is not None else ""), more
    checked = "" if wait["checked"] is None else f"Проверено {ago(now - wait['checked'])}"
    if kind == "trouble":
        problems = [p for p in bad.get("problems") or [] if isinstance(p, str)]
        worst = ([p for p in problems if "НЕ перезагружайся" in p] + problems + [""])[0]
        return "Последнее обновление: НЕ перезагружайся", NOT_REBOOT.sub("", worst)
    if kind == "unknown":
        return "Обновления ещё не проверялись", ""
    if kind == "fresh":
        return "Система обновлена", checked
    return f"{plural(n, 'Доступно', 'Доступны', 'Доступно')} {n} " \
           f"{plural(n, 'обновление', 'обновления', 'обновлений')}", checked


def plural(n, one, few, many):
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return one
    return few if 2 <= n10 <= 4 and not 12 <= n100 <= 14 else many


def span(seconds):
    """"5 минут", "3 часа", "2 дня": in the largest whole unit."""
    for size, names in ((86400, ("день", "дня", "дней")), (3600, ("час", "часа", "часов")),
                        (60, ("минуту", "минуты", "минут"))):
        if seconds >= size:
            n = int(seconds // size)
            return f"{n} {plural(n, *names)}"
    return ""


def ago(seconds):
    return f"{span(seconds)} назад" if seconds >= 60 else "только что"
