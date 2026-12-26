#!/usr/bin/env python3
"""Tests of the self-update (bin/arch-update-cactus-sync) against a local stand-in for GitHub.

Each test builds "main" with the tag "stable" (moved by CI once the tests pass) from this working
tree in a bare repository, installs it into an empty HOME the way install.sh does, then pushes new
versions and runs the sync: a good one is taken, a broken one is rolled back, one CI has not
passed is left alone, a check cut short is redone, a launch never opens a version that is still
being checked, edits in the installed copy are saved and undone, a development clone is never
touched, an unreachable GitHub is reported once, a machine installed from the former "stable"
branch follows the tag, and one that tries the branch "dev" follows that for as long as it is there.

  python3 tests/test_sync.py
Promote runs CI's promote step, cut out of .github/workflows/test.yml, against the same kind of
stand-in: it creates the tag, only ever moves it forward, and never overwrites a tag it cannot read.
Install does a first install on a clean HOME the way the README does (install.sh piped into bash,
cloning the tag from the stand-in), with stubs for pacman, sudo, arch-update and the rest; it is
skipped as root, which install.sh refuses. Without a terminal its output is plain text that fits
80 columns and the question about update reports is not asked; in a terminal (a pty) the question
comes once, only a yes turns reports on, and --sync, --check and an install whose stdin is not the
keyboard never ask. The tray icon is claimed only when it is there, and a narrow terminal gets
lines that fit it, with commands left whole. On a terminal of 80x24 the install runs in the app's window
(arch-update-ui --install, rendered with pyte): the question about reports is a switch there, a password goes
through its modal unseen, Ctrl+] goes to the console and back (half an answer typed there gives the question back
to the window), a failed step is told in the window and once in the terminal after it, with its output above (and
the final report once, after the console too), a window killed leaves the terminal as it was, one closed as it
opens starts nothing, an Enter pressed as the install ends answers nothing, the tray never gets the window's
terminal and comes up in the user's own language, the window installs only the python packages it lacks (and a no
stops the install), a retry that worked is no warning afterwards, and when the window cannot start (the terminal too
small, NO_COLOR) the install is text. All of that on a machine without PyQt6, whose window is a terminal's and whose
icon is arch-update's own. OwnIcon is the same machine with PyQt6: the install and a self-update give it the app's own
icon (lib/tray.py) under the name of arch-update's autostart entry, one the user switched off stays off, one that
runs is told to become the new version, and an uninstall gives arch-update's own one back.
InstallerFrame: the window's output frame shows real pacman output as a terminal would, and Ctrl+C waiting for pacman
is told without the update's way round it.
Needs git; the UI self-test inside and the terminal runs need python-pexpect, the window's runs python-pyte, OwnIcon
python-pyqt6 (skipped without it).
"""
import fcntl
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
GIT_ID = ["-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "init.defaultBranch=main"]


def git(cwd, *args):
    return subprocess.run(["git", *GIT_ID, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def stand_in_for_github(tmp):
    """A bare repository with this working tree as main and the tag stable on it (CI passed).
    Returns (a checkout to push new versions from, the bare repository)."""
    src, remote = os.path.join(tmp, "src"), os.path.join(tmp, "remote.git")
    for f in git(ROOT, "ls-files", "-co", "--exclude-standard").splitlines():
        if os.path.isfile(os.path.join(ROOT, f)):
            os.makedirs(os.path.dirname(os.path.join(src, f)) or src, exist_ok=True)
            shutil.copy2(os.path.join(ROOT, f), os.path.join(src, f))
    git(src, "init", "-q")
    git(src, "add", "-A")
    git(src, "commit", "-qm", "v1")
    git(tmp, "clone", "-q", "--bare", src, remote)
    git(src, "remote", "add", "origin", remote)
    git(src, "push", "-q", "origin", "HEAD:refs/tags/stable")
    return src, remote


def promote_step():
    """The script of CI's promote step, cut out of the workflow file as GitHub runs it."""
    with open(os.path.join(ROOT, ".github", "workflows", "test.yml")) as f:
        lines = f.read().split("\n")
    start = lines.index("      - name: Move the stable tag to the tested commit")
    assert lines[start + 1] == "        run: |", lines[start + 1]
    body = []
    for line in lines[start + 2:]:
        if line.strip() and not line.startswith(" " * 10):
            break
        body.append(line[10:])
    return "\n".join(body)


class Sync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arch-update-sync-test-")
        self.home = os.path.join(self.tmp, "home")
        self.dest = os.path.join(self.home, ".local/share/arch-update-cactus")
        self.state = os.path.join(self.home, ".local/state/arch-update-auto")
        # no user systemd and no desktop: install.sh skips the timer, nothing reaches the real session
        self.env = {"HOME": self.home, "PATH": "/usr/bin:/bin", "TERM": "dumb", "LANG": "C.UTF-8",
                    "GIT_CONFIG_NOSYSTEM": "1"}
        os.makedirs(self.home)
        # version 1 = this working tree as it is now
        self.src, self.remote = stand_in_for_github(self.tmp)
        # installed the way install.sh does it: a clone of the tag, its files linked, marked as checked
        git(self.tmp, "-c", "advice.detachedHead=false", "clone", "-q", "--branch", "stable",
            self.remote, self.dest)
        r = self.run_cmd([os.path.join(self.dest, "install.sh"), "--sync"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "sync.ok"), "w") as f:
            f.write(self.head() + "\n")
        self.v1 = self.head()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cmd(self, cmd):
        return subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=120)

    def sync(self):
        return self.run_cmd([os.path.join(self.home, ".local/bin/arch-update-cactus-sync")]).returncode

    def head(self):
        return git(self.dest, "rev-parse", "HEAD")

    def push(self, path, text, message, mode="a", ci_passed=True):
        """A new commit on main; ci_passed: CI's promote job then moves the tag to it."""
        with open(os.path.join(self.src, path), mode) as f:
            f.write(text)
        git(self.src, "commit", "-qam", message)
        git(self.src, "push", "-q", "origin", "HEAD:refs/heads/main")
        if ci_passed:
            git(self.src, "push", "-q", "--force", "origin", "HEAD:refs/tags/stable")
        return git(self.src, "rev-parse", "HEAD")

    def read_state(self, name):
        try:
            with open(os.path.join(self.state, name)) as f:
                return f.read().strip()
        except OSError:
            return ""

    def test_nothing_new(self):
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.head(), self.v1)

    def test_good_version_is_taken(self):
        v2 = self.push("README.md", "\nновая строка\n", "v2")
        self.assertEqual(self.sync(), 10)
        self.assertEqual(self.head(), v2)
        self.assertEqual(self.read_state("sync.ok"), v2)
        self.assertEqual(os.path.realpath(os.path.join(self.home, ".local/bin/arch-update-ui")),
                         os.path.realpath(os.path.join(self.dest, "bin/arch-update-ui")))

    def test_a_version_ci_has_not_passed_is_left_alone(self):
        self.push("README.md", "\nновая строка\n", "red or still running", ci_passed=False)
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.head(), self.v1)

    def test_broken_version_is_rolled_back_and_skipped(self):
        bad = self.push("lib/engine.py", "\ndef broken(:\n", "broken")
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.head(), self.v1)
        self.assertEqual(self.read_state("sync.rejected"), bad)
        self.assertEqual(self.sync(), 0)                      # not retried right away
        self.assertEqual(self.head(), self.v1)
        with open(os.path.join(ROOT, "lib/engine.py")) as f:
            fixed = self.push("lib/engine.py", f.read() + "\n# fixed\n", "fixed", mode="w")
        self.assertEqual(self.sync(), 10)
        self.assertEqual(self.head(), fixed)

    def test_check_cut_short_is_redone(self):
        bad = self.push("lib/engine.py", "\ndef broken(:\n", "broken")
        git(self.dest, "fetch", "-q", "origin", "stable")      # as if a sync died right after switching
        git(self.dest, "reset", "-q", "--hard", "FETCH_HEAD")
        self.assertEqual(self.head(), bad)
        self.sync()
        self.assertEqual(self.head(), self.v1)
        self.assertEqual(self.read_state("sync.rejected"), bad)

    def test_a_launch_never_opens_a_version_still_being_checked(self):
        # The launcher's sync waits 20 s for one already running (the timer's), then lets the
        # window open on a version that passed here, but waits on while one is being checked.
        v2 = self.push("README.md", "\nновая строка\n", "v2")
        fetching = os.path.join(self.tmp, "home2")             # a second machine, its sync still fetching
        shutil.copytree(self.home, fetching, symlinks=True)
        git(self.dest, "fetch", "-q", "origin", "stable")      # this one: switched to v2, check running
        git(self.dest, "reset", "-q", "--hard", "FETCH_HEAD")
        locks, runs = [], {}
        for home in (self.home, fetching):
            f = open(os.path.join(home, ".local/state/arch-update-auto/sync.lock"), "w")
            fcntl.flock(f, fcntl.LOCK_EX)                     # the other sync holds the lock
            locks.append(f)
            runs[home] = subprocess.Popen([os.path.join(home, ".local/share/arch-update-cactus/bin/arch-update-cactus-sync"),
                                           "--quick"], env=dict(self.env, HOME=home))
            self.addCleanup(runs[home].wait)
            self.addCleanup(runs[home].kill)                    # only matters when the test fails
        t0 = time.time()
        self.assertEqual(runs[fetching].wait(timeout=60), 0)
        self.assertGreater(time.time() - t0, 19)
        time.sleep(2)
        self.assertIsNone(runs[self.home].poll())               # v2 has not passed yet: still waiting
        with open(os.path.join(self.state, "sync.ok"), "w") as f:
            f.write(v2 + "\n")                                  # the other sync's check passed
        locks[0].close()
        self.assertEqual(runs[self.home].wait(timeout=60), 0)
        self.assertEqual(self.head(), v2)
        locks[1].close()

    def test_an_install_from_the_stable_branch_follows_the_tag(self):
        # Machines installed before CI moved a tag cloned the branch "stable". Their sync runs the
        # same `git fetch origin stable`, so once the branch makes way for the tag they follow it.
        git(self.remote, "tag", "-d", "stable")
        git(self.remote, "branch", "stable", self.v1)
        shutil.rmtree(self.dest)
        git(self.tmp, "clone", "-q", "--branch", "stable", self.remote, self.dest)
        self.assertEqual(git(self.dest, "branch", "--show-current"), "stable")
        r = self.run_cmd([os.path.join(self.dest, "install.sh"), "--sync"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        v2 = self.push("README.md", "\nновая строка\n", "v2", ci_passed=False)
        git(self.remote, "branch", "-D", "stable")
        git(self.remote, "tag", "stable", v2)
        self.assertEqual(self.sync(), 10)
        self.assertEqual(self.head(), v2)
        self.assertEqual(self.read_state("sync.ok"), v2)

    def test_an_annotated_tag_is_followed_once(self):
        # CI pushes a plain tag; one made by hand with `git tag -a` must not "update" on every run
        v2 = self.push("README.md", "\nновая строка\n", "v2", ci_passed=False)
        git(self.src, "tag", "-a", "-f", "-m", "by hand", "stable", v2)
        git(self.src, "push", "-q", "--force", "origin", "refs/tags/stable")
        self.assertEqual(self.sync(), 10)
        self.assertEqual(self.head(), v2)
        self.assertEqual(self.read_state("sync.ok"), v2)
        self.assertEqual(self.sync(), 0)

    def test_a_machine_that_tries_dev_follows_that_branch(self):
        with open(os.path.join(self.state, "channel"), "w") as f:
            f.write("dev\n")                                    # as install.sh leaves it (ARCH_UPDATE_CHANNEL=dev)
        git(self.src, "push", "-q", "origin", "HEAD:refs/heads/dev")
        self.assertEqual(self.sync(), 0)
        v2 = self.push("README.md", "\nновая строка\n", "v2")   # main and the tag: not for this machine
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.head(), self.v1)
        git(self.src, "push", "-q", "origin", "HEAD:refs/heads/dev")
        self.assertEqual(self.sync(), 10)
        self.assertEqual(self.head(), v2)
        with open(os.path.join(self.src, "lib/engine.py"), "a") as f:
            f.write("\ndef broken(:\n")
        git(self.src, "commit", "-qam", "broken")
        git(self.src, "push", "-q", "origin", "HEAD:refs/heads/dev")
        self.assertEqual(self.sync(), 1)                         # checked on the machine like any other
        self.assertEqual(self.head(), v2)
        # the branch is gone: back to the tag, never stuck on what it had
        git(self.src, "reset", "-q", "--hard", v2)
        v3 = self.push("README.md", "\nещё строка\n", "v3")
        git(self.src, "push", "-q", "origin", ":refs/heads/dev")
        self.assertEqual(self.sync(), 10)
        self.assertEqual(self.head(), v3)

    def test_edits_in_the_installed_copy_are_saved_and_undone(self):
        with open(os.path.join(self.dest, "README.md"), "a") as f:
            f.write("\nправка руками\n")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(git(self.dest, "status", "--porcelain", "--untracked-files=no"), "")
        patches = [p for p in os.listdir(self.state) if p.startswith("local-changes-")]
        self.assertEqual(len(patches), 1)
        with open(os.path.join(self.state, patches[0])) as f:
            self.assertIn("правка руками", f.read())

    def test_development_clone_is_left_alone(self):
        dev = os.path.join(self.tmp, "dev")
        git(self.tmp, "clone", "-q", self.remote, dev)
        mine = self.push("README.md", "\nчужая версия\n", "remote moves on")
        with open(os.path.join(dev, "README.md"), "a") as f:
            f.write("\nмоя незакоммиченная правка\n")
        before = git(dev, "rev-parse", "HEAD")
        r = self.run_cmd([os.path.join(dev, "bin/arch-update-cactus-sync")])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(git(dev, "rev-parse", "HEAD"), before)
        self.assertNotEqual(before, mine)
        with open(os.path.join(dev, "README.md")) as f:
            self.assertIn("моя незакоммиченная правка", f.read())
        r = self.run_cmd([os.path.join(dev, "install.sh"), "--sync"])
        self.assertNotEqual(r.returncode, 0)                   # never points the machine at a clone
        self.assertEqual(os.path.realpath(os.path.join(self.home, ".local/bin/arch-update-ui")),
                         os.path.realpath(os.path.join(self.dest, "bin/arch-update-ui")))

    def test_unreachable_github_is_logged_once(self):
        git(self.dest, "remote", "set-url", "origin", os.path.join(self.tmp, "gone.git"))
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.sync(), 0)
        with open(os.path.join(self.state, "sync.log")) as f:
            self.assertEqual(f.read().count("не удалось получить обновления"), 1)


class Promote(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arch-update-promote-test-")
        self.remote = os.path.join(self.tmp, "remote.git")
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        git(src, "init", "-q")
        self.commits = []
        for i in range(3):
            with open(os.path.join(src, "f"), "w") as f:
                f.write(f"{i}\n")
            git(src, "add", "f")
            git(src, "commit", "-qm", f"c{i}")
            self.commits.append(git(src, "rev-parse", "HEAD"))
        git(src, "checkout", "-q", "--orphan", "other")      # a main force-pushed onto other history
        git(src, "commit", "-qm", "unrelated")
        self.unrelated = git(src, "rev-parse", "HEAD")
        git(self.tmp, "clone", "-q", "--bare", src, self.remote)
        self.script = promote_step()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def promote(self, sha, readable=True):
        """Run the step for commit sha in a fresh checkout, as CI does: (exit status, output)."""
        ci = os.path.join(self.tmp, "ci")
        shutil.rmtree(ci, ignore_errors=True)
        git(self.tmp, "clone", "-q", self.remote, ci)
        if not readable:                  # GitHub does not answer reads; a push would still go through
            git(ci, "remote", "set-url", "origin", os.path.join(self.tmp, "gone.git"))
            git(ci, "remote", "set-url", "--push", "origin", self.remote)
        r = subprocess.run(["bash", "-eo", "pipefail", "-c", self.script], cwd=ci, capture_output=True,
                           text=True, env=dict(os.environ, GITHUB_SHA=sha), timeout=60)
        return r.returncode, r.stdout + r.stderr

    def tag(self):
        return subprocess.run(["git", "rev-parse", "-q", "--verify", "refs/tags/stable"], cwd=self.remote,
                              capture_output=True, text=True).stdout.strip() or None

    def test_the_first_run_creates_a_plain_tag(self):
        self.assertEqual(self.promote(self.commits[0])[0], 0)
        self.assertEqual(self.tag(), self.commits[0])
        self.assertEqual(git(self.remote, "cat-file", "-t", "refs/tags/stable"), "commit")

    def test_the_tag_moves_forward(self):
        self.promote(self.commits[0])
        self.assertEqual(self.promote(self.commits[2])[0], 0)
        self.assertEqual(self.tag(), self.commits[2])

    def test_a_late_rerun_for_an_older_commit_changes_nothing(self):
        self.promote(self.commits[2])
        status, out = self.promote(self.commits[1])
        self.assertEqual(status, 0, out)
        self.assertIn("already contains", out)
        self.assertEqual(self.tag(), self.commits[2])

    def test_a_diverged_main_is_refused(self):
        self.promote(self.commits[2])
        self.assertEqual(self.promote(self.unrelated)[0], 1)
        self.assertEqual(self.tag(), self.commits[2])

    def test_a_tag_it_cannot_read_is_never_overwritten(self):
        self.promote(self.commits[2])
        status, out = self.promote(self.commits[0], readable=False)
        self.assertEqual(status, 1, out)
        self.assertEqual(self.tag(), self.commits[2])


class InstallerFrame(unittest.TestCase):
    """The installer window's output frame (arch-update-ui's OutputTail) shows what a terminal would: real pacman 7.1
    output, parallel downloads with their bars (tests/data, recorded at the frame's width at 80 columns), compared with
    pyte line for line as it comes. And what the window says when Ctrl+C has to wait for pacman."""

    @classmethod
    def setUpClass(cls):
        import importlib.machinery
        import importlib.util
        path = os.path.join(ROOT, "bin", "arch-update-ui")
        saved = sys.argv
        sys.argv = [path]
        try:
            loader = importlib.machinery.SourceFileLoader("arch_update_ui", path)
            cls.ui = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(cls.ui)
        finally:
            sys.argv = saved

    def test_parallel_downloads_look_as_in_a_terminal(self):
        import pyte
        with open(os.path.join(ROOT, "tests", "data", "pacman-parallel-downloads.raw"), "rb") as f:
            raw = f.read()
        screen = pyte.Screen(68, 24)
        stream = pyte.ByteStream(screen)
        tail = self.ui.OutputTail()
        for at in range(0, len(raw), 701):                  # cut anywhere, inside an escape sequence too
            part = raw[at:at + 701]
            stream.feed(part)
            tail.push(part)
            shown = [line.rstrip() for line in screen.display]
            while shown and not shown[-1]:
                shown.pop()
            self.assertEqual(tail.last(8), shown[-8:], f"after {at + len(part)} bytes")

    def test_ctrl_c_waiting_for_pacman_sends_nowhere_else(self):
        # the update's advice (Ctrl+], then Ctrl+C) cannot work here: Ctrl+] is the console
        view = self.ui.InstallView.__new__(self.ui.InstallView)
        view.console = view.broken = False
        view.note = None
        view.held_ctrl_c()
        self.assertEqual(view.note[1], "Ctrl+C не передан, пока pacman ставит пакеты")
        written = []
        view.console, view.out = True, written.append
        saved, self.ui.engine.LOG = self.ui.engine.LOG, None
        try:
            view.held_ctrl_c()
        finally:
            self.ui.engine.LOG = saved
        said = b"".join(written).decode()
        self.assertIn("Прервать установку можно, когда pacman закончит", said)
        self.assertNotIn("Ctrl+], затем Ctrl+C", said)
        plain = self.ui.engine.TerminalView()
        plain.out = written.append
        plain.held_ctrl_c()                                       # the update keeps its way out
        self.assertIn("Ctrl+], затем Ctrl+C", b"".join(written).decode())


# An Arch machine where everything install.sh would install is already there; nothing is started.
STUBS = {
    "pacman": "exit 0", "sudo": "exit 0", "yay": "exit 0", "kitty": "exit 0", "setsid": "exit 0",
    "fc-list": "echo 'Noto Sans'",
    "systemctl": "exit 1",                  # no user systemd: no timers, nothing reaches a real session
    "pgrep": "exit 1", "pkill": "exit 0", "busctl": "exit 1",
    # like the real one: its files under XDG_CONFIG_HOME, and it refuses to overwrite either of them
    "arch-update": 'config=${XDG_CONFIG_HOME:-$HOME/.config}\n'
                   'echo "$*" >>"$HOME/arch-update.calls"\n'
                   'case "$*" in\n'
                   '--gen-config)\n'
                   '\t[[ -f $config/arch-update/arch-update.conf ]] && { echo "ERROR: config already exists" >&2; exit 8; }\n'
                   '\tmkdir -p "$config/arch-update"\n'
                   '\tprintf "#KeepOldPackages=3\\n#AURHelper=paru\\n" >"$config/arch-update/arch-update.conf" ;;\n'
                   '"--tray --enable")\n'
                   '\t[[ -f $config/autostart/arch-update-tray.desktop ]] && { echo "ERROR: autostart already exists" >&2; exit 10; }\n'
                   '\tmkdir -p "$config/autostart" && : >"$config/autostart/arch-update-tray.desktop" ;;\n'
                   'esac',
}
QUESTION = "Отправлять отчёты?"                  # the installer's question about update reports
RIGHT, ENTER, CTRL_BRACKET = "\x1b[C", "\r", "\x1d"
# sudo asks for the password (unseen, as the real one) and keeps what it was given
SUDO_ASKS = ('read -r -s -p "[sudo] password for tester: " pw </dev/tty\necho >/dev/tty\n'
             'echo "$pw" >"$HOME/sudo.typed"\n[[ $pw == secret ]] || exit 1\nexec "$@"')
BANNER_ROW = "▄▀█ █▀█ █▀▀ █ █"                    # "ARCH" in the installer's banner
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
WINDOW_OPENS = "\x1b[?1049h"                     # the installer's window takes the terminal's alternate screen


def normal_screen(raw, cols):
    """What the terminal's own screen keeps once the installer's window has closed: the output outside the window's
    alternate screen (\x1b[?1049h … \x1b[?1049l), as a terminal tall enough for all of it shows it."""
    import pyte
    screen = pyte.Screen(cols, 400)
    stream = pyte.ByteStream(screen)
    window = False
    for part in re.split(rb"(\x1b\[\?1049[hl])", raw):
        if part in (b"\x1b[?1049h", b"\x1b[?1049l"):
            window = part.endswith(b"h")
        elif not window:
            stream.feed(part)
    lines = [line.rstrip() for line in screen.display]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def window_processes(home):
    """The pids of the arch-update-ui --install of the install into home (its checkout's path is in the command line)
    that work in a session of their own (the shield's child), from /proc. Another run's windows are not these."""
    def cmdline(pid):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return f.read()
        except OSError:
            return b""
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        mine = cmdline(pid)
        if b"arch-update-ui\x00--install" in mine and os.fsencode(home + "/") in mine:
            try:
                with open(f"/proc/{pid}/stat", "rb") as f:
                    ppid = f.read().rsplit(b")", 1)[1].split()[1].decode()
            except (OSError, IndexError):
                continue
            if b"arch-update-ui\x00--install" in cmdline(ppid):
                found.append(int(pid))
    return found


def calm(keys, secs=1.2):
    """keys for a screen where keys count only after a moment (the question about reports, the end of the install:
    an Enter pressed as the install ended is no answer): typed once it has waited."""
    def typed(w):
        w.read(secs)
        w.send(keys)
    return typed


class Window:
    """The README one-liner in a terminal (a pty) where the installer's window opens, as the terminal shows it (pyte:
    one screen, no alternate one). after: shell run once the installer has ended, in the same terminal."""

    def __init__(self, env, size, after=""):
        import pexpect
        import pyte
        self.pexpect = pexpect
        rows, cols = size
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        self.child = pexpect.spawn("bash", ["-c", 'cat "$0" | bash' + (f"; {after}" if after else ""),
                                            os.path.join(ROOT, "install.sh")], env=env, dimensions=size, timeout=120)
        self.raw, self.done = b"", False

    def read(self, secs=0.2):
        """What comes for secs (less if it ends); returns the screen's text."""
        end = time.time() + secs
        while not self.done and time.time() < end:
            try:
                data = self.child.read_nonblocking(65536, timeout=max(0.01, end - time.time()))
            except self.pexpect.TIMEOUT:
                break
            except self.pexpect.EOF:
                self.done = True
                break
            self.raw += data
            self.stream.feed(data)
        return "\n".join(self.screen.display)

    def send(self, keys):
        self.child.send(keys)


class Machine(unittest.TestCase):
    """An Arch machine to install on: an empty HOME, stubs in front of everything install.sh would reach for."""

    def setUp(self):
        if os.geteuid() == 0:
            self.skipTest("install.sh refuses to run as root")
        self.tmp = tempfile.mkdtemp(prefix="arch-update-install-test-")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        _, remote = stand_in_for_github(self.tmp)
        self.tag = git(remote, "rev-parse", "refs/tags/stable")
        stubs = self.stubs = os.path.join(self.tmp, "stubs")
        os.makedirs(stubs)
        for name, body in STUBS.items():
            self.stub(name, body)
        gitconfig = os.path.join(self.tmp, "gitconfig")          # GitHub is the stand-in
        with open(gitconfig, "w") as f:
            f.write(f'[url "{remote}"]\n\tinsteadOf = https://github.com/Purple-Palm/arch-update-cactus.git\n')
        # only the stand-in: a URL it does not cover fails instead of reaching the real GitHub
        self.tmpdir = os.path.join(self.tmp, "tmp")                # what install.sh leaves behind shows up here
        os.makedirs(self.tmpdir)
        self.env = {"HOME": self.home, "USER": "tester", "PATH": stubs + ":/usr/bin:/bin", "TERM": "dumb",
                    "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": gitconfig,
                    "GIT_ALLOW_PROTOCOL": "file", "TMPDIR": self.tmpdir}
        self.without_pyqt6()

    def without_pyqt6(self):
        """Whatever the machine that runs the tests has: here `import PyQt6` fails."""
        fake = os.path.join(self.tmp, "without", "PyQt6")
        os.makedirs(fake, exist_ok=True)
        with open(os.path.join(fake, "__init__.py"), "w") as f:
            f.write('raise ImportError("no PyQt6 on this machine")\n')
        self.env["PYTHONPATH"] = os.path.dirname(fake)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def stub(self, name, body):
        with open(os.path.join(self.stubs, name), "w") as f:
            f.write("#!/bin/bash\n" + body + "\n")
        os.chmod(os.path.join(self.stubs, name), 0o755)

    def install(self, **env):
        """The README one-liner without a terminal: install.sh piped into bash, in a session of its own,
        so it has no /dev/tty either (as in CI, whoever runs the tests). Returns (exit status, output)."""
        with open(os.path.join(ROOT, "install.sh"), "rb") as f:
            r = subprocess.run(["bash"], stdin=f, env=dict(self.env, **env), capture_output=True, timeout=300,
                               start_new_session=True)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")

    def in_a_terminal(self, *cmd, answer=None, typed_ahead="", size=(24, 80), **env):
        """cmd in a terminal that shows colours (a pty of size rows x columns); typed_ahead is typed
        right away, and the question about update reports, if it comes, gets answer and Enter. Returns
        (exit status, the output as the screen shows it: no colours, each line as its last carriage
        return left it, whether it asked)."""
        import pexpect
        # the text install (the window has tests of its own: in_the_window); a window that opens fails at once
        child = pexpect.spawn(cmd[0], list(cmd[1:]), encoding="utf-8", dimensions=size, timeout=120,
                              env={**self.env, "TERM": "xterm-256color", "ARCH_UPDATE_INSTALL_UI": "0", **env})
        child.send(typed_ahead)
        out, asked = "", False
        while (seen := child.expect_exact([QUESTION, pexpect.EOF, WINDOW_OPENS])) == 0:
            out += child.before + QUESTION
            child.expect_exact("[y/N]")
            out += child.before + child.after
            asked = True
            child.sendline(answer or "")
        out += child.before
        child.close(force=True)
        self.raw = out                                  # as written, the colours and the rest in it
        self.assertNotEqual(seen, 2, "the installer's window opened here:\n" + ANSI.sub("", out))
        screen = [line.rstrip("\r").rsplit("\r", 1)[-1] for line in ANSI.sub("", out).split("\n")]
        return child.exitstatus, "\n".join(screen), asked

    def in_the_window(self, *steps, size=(24, 80), after="", deadline=180, **env):
        """The README one-liner in a terminal of size rows x columns where the installer's window opens. steps:
        (text, keys): once the screen shows text, keys are typed (keys a function: it is called with the Window).
        Returns (exit status, the screen at the end, all that was written without colours); self.raw keeps what was
        written as it was, self.shots the screen as each step's text came."""
        w = Window({**self.env, "TERM": "xterm-256color", "COLORTERM": "truecolor", **env}, size, after)
        steps, self.shots = list(steps), {}
        end = time.time() + deadline
        try:
            while time.time() < end and not w.done:
                text = w.read(0.1)
                if steps and steps[0][0] in text:
                    what, keys = steps.pop(0)
                    self.shots[what] = text
                    keys(w) if callable(keys) else w.send(keys)
        finally:
            w.child.close(force=True)                   # never left running, whatever a step did
        self.raw = w.raw
        self.assertEqual(steps, [], "the screen never showed this:\n" + "\n".join(w.screen.display))
        text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", w.raw.decode("utf-8", "replace"))
        return w.child.exitstatus, "\n".join(w.screen.display), text

    def one_liner_in_a_terminal(self, **kw):
        return self.in_a_terminal("bash", "-c", 'cat "$0" | bash', os.path.join(ROOT, "install.sh"), **kw)

    def reports(self):
        """The user's choice about update reports, as the installer reads it: "включены", "выключены",
        or None while there is none."""
        cli = [sys.executable, os.path.join(self.home, ".local/share/arch-update-cactus/lib/report.py")]
        if subprocess.run(cli + ["--decided"], env=self.env).returncode:
            return None
        return subprocess.run(cli + ["--status"], env=self.env, capture_output=True, text=True).stdout.strip()

    def assertPlainAndNarrow(self, out):
        """Output for a pipe or a log: no colour codes, and no line wider than a Chromebook's 80 columns."""
        self.assertNotIn("\x1b", out)
        self.assertEqual([line for line in out.splitlines() if len(line) > 80], [])


class Install(Machine):
    def test_first_install_on_a_clean_machine(self):
        status, out = self.install(TERM="xterm-256color")       # a desktop terminal's TERM, the output to a pipe
        self.assertEqual(status, 0, out)
        dest = os.path.join(self.home, ".local/share/arch-update-cactus")
        self.assertEqual(git(dest, "rev-parse", "HEAD"), self.tag)
        with open(os.path.join(self.home, ".local/state/arch-update-auto/sync.ok")) as f:
            self.assertEqual(f.read().strip(), self.tag)
        self.assertEqual(os.path.realpath(os.path.join(self.home, ".local/bin/arch-update-launcher")),
                         os.path.realpath(os.path.join(dest, "bin/arch-update-launcher")))
        self.assertTrue(os.path.isfile(os.path.join(self.home, ".local/share/applications/arch-update.desktop")))
        with open(os.path.join(self.home, ".config/arch-update/arch-update.conf")) as f:
            self.assertEqual(f.read(), "KeepOldPackages=2\nAURHelper=yay\n")
        self.assertTrue(os.path.isfile(os.path.join(self.home, ".config/autostart/arch-update-tray.desktop")))
        # no graphical session to show it in: the icon is promised for the next login, not claimed
        self.assertIn("✓ arch-update · настроен, значок появится при входе", out)
        self.assertIn("Готово — Arch Update by Cactus", out)
        self.assertIn("терминал: kitty", out)                    # no PyQt6: the window is a terminal's
        # no user systemd here, so no timers: the report must not promise hourly updates
        self.assertNotIn("раз в час", out)
        self.assertIn("фоновые проверки не включились", out)
        # no terminal to answer from: nobody is asked about reports, and the choice stays open
        self.assertNotIn(QUESTION, out)
        self.assertIsNone(self.reports())
        self.assertRegex(out, r"отчёты +выключены")
        # the banner shows once, not again in the copy the bootstrap starts
        self.assertEqual(out.count(BANNER_ROW), 1, out)
        self.assertPlainAndNarrow(out)

    def test_a_machine_can_try_the_branch_dev(self):
        src = os.path.join(self.tmp, "src")
        git(src, "commit", "-q", "--allow-empty", "-m", "for dev")
        git(src, "push", "-q", "origin", "HEAD:refs/heads/dev")
        dest = os.path.join(self.home, ".local/share/arch-update-cactus")
        channel = os.path.join(self.home, ".local/state/arch-update-auto/channel")
        status, out = self.install(ARCH_UPDATE_CHANNEL="dev")
        self.assertEqual(status, 0, out)
        self.assertEqual(git(dest, "rev-parse", "HEAD"), git(src, "rev-parse", "HEAD"))
        with open(channel) as f:
            self.assertEqual(f.read(), "dev\n")
        self.assertRegex(out, r"версия +проверочная, из ветки dev")
        self.assertPlainAndNarrow(out)
        # the same command without the variable brings the tested version back
        status, out = self.install()
        self.assertEqual(status, 0, out)
        self.assertEqual(git(dest, "rev-parse", "HEAD"), self.tag)
        self.assertFalse(os.path.exists(channel))
        self.assertNotIn("проверочная", out)
        # nothing else goes by that name
        status, out = self.install(ARCH_UPDATE_CHANNEL="main")
        self.assertNotEqual(status, 0, out)
        self.assertIn("есть только stable и dev", out)

    def test_with_user_systemd_the_report_promises_the_timer(self):
        self.stub("systemctl", "exit 0")                    # a desktop session: user systemd, the timers enable
        status, out = self.install()
        self.assertEqual(status, 0, out)
        self.assertIn("новые версии приезжают сами: раз в час, при входе и при запуске", out)    # on one line
        self.assertNotIn("фоновые проверки не включились", out)
        self.assertPlainAndNarrow(out)

    def test_the_tray_icon_is_claimed_only_when_it_is_there(self):
        # arch-update cannot set up the tray's autostart: no icon is promised, the command to try is given
        self.stub("arch-update", '[[ "$*" == "--tray --enable" ]] && { echo "ERROR: no tray" >&2; exit 5; }\n'
                  + STUBS["arch-update"])
        status, out = self.install()
        self.assertEqual(status, 0, out)
        self.assertRegex(out, r"(?m)^  ✓ arch-update · настроен$")
        self.assertIn("  ! автозапуск значка в трее не включился:\n      arch-update --tray --enable\n", out)
        # in a graphical session (a rerun, which sets the autostart up): an applet that never comes up...
        self.stub("arch-update", STUBS["arch-update"])
        status, out = self.install(DISPLAY=":0")
        self.assertEqual(status, 0, out)
        self.assertRegex(out, r"(?m)^  ✓ arch-update · настроен$")
        self.assertIn("  ! значок в трее не запустился:\n      arch-update --tray\n", out)
        # ...and one that runs
        self.stub("pgrep", "exit 0")
        status, out = self.install(DISPLAY=":0")
        self.assertEqual(status, 0, out)
        self.assertIn("  ✓ arch-update · настроен, значок в трее\n", out)
        self.assertNotIn("не запустился", out)
        self.assertNotIn("автозапуск значка", out)

    # ── the AUR not answering (2026-11-21: "fatal: unable to access 'https://aur.archlinux.org/arch-update-bin.git/':
    # Recv failure: Connection reset by peer" on the Chromebook, and the install stopped)

    RESET = ("echo \":: (0/1) Failed to download PKGBUILD: arch-update-bin\"\n"
             "echo \" -> error fetching arch-update-bin: Cloning into 'arch-update-bin'...\"\n"
             "echo \"fatal: unable to access 'https://aur.archlinux.org/arch-update-bin.git/': Recv failure: "
             "Connection reset by peer\" >&2\nexit 1")

    def installs_arch_update(self):
        """Shell lines that put the arch-update stand-in in place, as a package install would."""
        return (f"cat >{shlex.quote(os.path.join(self.stubs, 'arch-update'))} <<'EOF'\n#!/bin/bash\n"
                f"{STUBS['arch-update']}\nEOF\nchmod +x {shlex.quote(os.path.join(self.stubs, 'arch-update'))}")

    def no_arch_update(self):
        os.remove(os.path.join(self.stubs, "arch-update"))
        self.calls = os.path.join(self.tmp, "yay.calls")

    def mirror(self, *branches):
        """A stand-in for the AUR's mirror on GitHub (github.com/archlinux/aur): one branch per package."""
        work, bare = os.path.join(self.tmp, "mirror-work"), os.path.join(self.tmp, "aur-mirror.git")
        os.makedirs(work)
        git(work, "init", "-q")
        for b in branches:
            git(work, "checkout", "-q", "--orphan", b)
            with open(os.path.join(work, "PKGBUILD"), "w") as f:
                f.write(f"pkgname={b}\n")
            git(work, "add", "PKGBUILD")
            git(work, "commit", "-qm", b)
        git(self.tmp, "clone", "-q", "--bare", work, bare)
        with open(self.env["GIT_CONFIG_GLOBAL"], "a") as f:
            f.write(f'[url "{bare}"]\n\tinsteadOf = https://github.com/archlinux/aur.git\n')
        # makepkg -si in a clone: installs what its PKGBUILD names
        self.stub("makepkg", 'echo "makepkg $(sed -n s/^pkgname=//p PKGBUILD)" >>' + shlex.quote(self.calls) + "\n"
                  'case $(sed -n s/^pkgname=//p PKGBUILD) in\n'
                  f'arch-update*) {self.installs_arch_update()} ;;\n'
                  f'yay-bin) printf "#!/bin/bash\\nexit 0\\n" >{shlex.quote(os.path.join(self.stubs, "yay"))}; '
                  f'chmod +x {shlex.quote(os.path.join(self.stubs, "yay"))} ;;\n'
                  'esac')

    def calls_of(self):
        with open(self.calls) as f:
            return f.read().splitlines()

    def assertOursPlainAndNarrow(self, out):
        """assertPlainAndNarrow for the installer's own lines: what yay printed is passed through as it came."""
        self.assertPlainAndNarrow("\n".join(line for line in out.splitlines()
                                            if not line.startswith(("fatal:", " -> ", ":: "))))

    def test_the_aur_not_answering_is_tried_again(self):
        self.no_arch_update()
        # the AUR resets the connection twice, then answers
        self.stub("yay", f'echo "yay $*" >>{shlex.quote(self.calls)}\n'
                         f'(( $(grep -c ^yay {shlex.quote(self.calls)}) < 3 )) && {{ {self.RESET}\n}}\n'
                         f'{self.installs_arch_update()}')
        status, out = self.install(ARCH_UPDATE_RETRY_PAUSE="0")
        self.assertEqual(status, 0, out)
        self.assertEqual(len([c for c in self.calls_of() if c.startswith("yay -S --needed arch-update")]), 3)
        self.assertEqual(out.count("сервер не ответил — пробую ещё раз"), 2, out)
        self.assertIn("✓ arch-update · поставлен", out)
        self.assertIn("Готово", out)
        self.assertOursPlainAndNarrow(out)

    def test_the_aur_down_falls_back_to_its_mirror_on_github(self):
        self.no_arch_update()
        self.mirror("arch-update-bin", "arch-update")
        self.stub("yay", f'echo "yay $*" >>{shlex.quote(self.calls)}\n{self.RESET}')
        status, out = self.install(ARCH_UPDATE_RETRY_PAUSE="0")
        self.assertEqual(status, 0, out)
        self.assertEqual(len([c for c in self.calls_of() if c.startswith("yay ")]), 3)
        self.assertRegex(self.calls_of()[-1], r"^makepkg arch-update(-bin)?$")
        self.assertIn("AUR недоступен — беру arch-update", out)
        self.assertIn("из официального зеркала AUR на GitHub", out)
        self.assertIn("✓ arch-update · поставлен", out)
        self.assertOursPlainAndNarrow(out)

    def test_a_mirror_that_answered_and_a_build_that_failed_are_told_apart(self):
        self.no_arch_update()
        self.mirror("arch-update-bin", "arch-update")
        self.stub("makepkg", "echo '==> ERROR: Failure while downloading https://github.com/x/archive/v1.tar.gz' >&2\n"
                             "exit 1")
        self.stub("yay", f'echo "yay $*" >>{shlex.quote(self.calls)}\n{self.RESET}')
        status, out = self.install(ARCH_UPDATE_RETRY_PAUSE="0")
        self.assertEqual(status, 1, out)
        said = re.sub(r"\s+", " ", out)                                   # lines broken to fit 80 columns
        self.assertIn("с зеркала AUR не собрался или не поставился (вывод makepkg выше)", said)
        self.assertNotIn("не ответили", said)

    def test_both_down_names_the_network(self):
        self.no_arch_update()
        self.stub("yay", f'echo "yay $*" >>{shlex.quote(self.calls)}\n{self.RESET}')
        status, out = self.install(ARCH_UPDATE_RETRY_PAUSE="0")      # no mirror stand-in: GitHub's is not reached
        self.assertEqual(status, 1, out)
        self.assertIn("ни AUR, ни его зеркало на GitHub не ответили", out)
        self.assertIn("Проверь интернет", out)
        self.assertOursPlainAndNarrow(out)

    def test_a_failure_not_of_the_network_is_not_tried_again(self):
        self.no_arch_update()
        self.stub("yay", f'echo "yay $*" >>{shlex.quote(self.calls)}\n'
                         'echo "error: failed to commit transaction (conflicting files)" >&2\nexit 1')
        status, out = self.install(ARCH_UPDATE_RETRY_PAUSE="0")
        self.assertEqual(status, 1, out)
        self.assertEqual(len(self.calls_of()), 1)
        self.assertNotIn("пробую ещё раз", out)
        self.assertNotIn("зеркала", out)
        self.assertIn("не поставился из AUR (вывод yay выше)", out)

    def test_yay_itself_comes_from_the_mirror_when_the_aur_is_down(self):
        self.no_arch_update()
        os.remove(os.path.join(self.stubs, "yay"))
        self.mirror("yay-bin")
        with open(self.env["GIT_CONFIG_GLOBAL"], "a") as f:        # the AUR: nobody listens there
            f.write('[url "http://127.0.0.1:9/"]\n\tinsteadOf = https://aur.archlinux.org/\n')
        self.stub("pacman", "exit 0")
        # the yay that makepkg puts in place then installs arch-update
        self.stub("makepkg", 'echo "makepkg $(sed -n s/^pkgname=//p PKGBUILD)" >>' + shlex.quote(self.calls) + "\n"
                  f'printf "#!/bin/bash\\n%s\\n" {shlex.quote(self.installs_arch_update())} '
                  f'>{shlex.quote(os.path.join(self.stubs, "yay"))}\n'
                  f'chmod +x {shlex.quote(os.path.join(self.stubs, "yay"))}')
        status, out = self.install(ARCH_UPDATE_RETRY_PAUSE="0", GIT_ALLOW_PROTOCOL="file:http")
        self.assertEqual(status, 0, out)
        self.assertEqual(self.calls_of(), ["makepkg yay-bin"])
        self.assertEqual(out.count("yay-bin: сервер не ответил — пробую ещё раз"), 2, out)
        self.assertIn("AUR недоступен — беру yay-bin из официального зеркала AUR на GitHub", out)
        self.assertIn("✓ AUR · yay поставлен", out)
        self.assertIn("✓ arch-update · поставлен", out)

    def test_a_refused_sudo_is_named_and_a_rerun_finishes(self):
        self.stub("pacman", '[[ "$*" == "-Q libnotify" ]] && exit 1\nexit 0')    # one package to install
        self.stub("sudo", 'echo "tester is not in the sudoers file." >&2\nexit 1')
        status, out = self.install()
        self.assertEqual(status, 1, out)
        self.assertIn("sudo -v", out)
        self.assertPlainAndNarrow(out)
        self.stub("sudo", "exit 0")                                            # fixed: the same one-liner
        status, out = self.install()
        self.assertEqual(status, 0, out)
        self.assertIn("Готово", out)

    def test_in_a_terminal_the_one_liner_asks_about_reports_once(self):
        status, out, asked = self.one_liner_in_a_terminal(answer="y")
        self.assertEqual(status, 0, out)
        self.assertTrue(asked, out)
        card = re.sub(r"\s+", " ", out.replace("┃", " "))                     # lines of the card joined
        for said in ("модель устройства и железо", "как подключена сеть (Wi-Fi или кабель, без её названия)",
                     "журнал обновления",
                     "имя пользователя и компьютера, пароли, IP- и MAC-адреса, почта, название Wi-Fi",
                     "в закрытый репозиторий разработчика на GitHub, через сервер для отчётов на Cloudflare "
                     "(он видит IP-адрес, как любой сайт, но не хранит его)",
                     "в любой момент: Arch-Update → Настройки"):
            self.assertIn(said, card)
        self.assertEqual(self.reports(), "включены")
        self.assertRegex(out, r"отчёты +включены")
        self.assertEqual(out.count(BANNER_ROW), 1, out)
        # the user has chosen: the same one-liner again keeps the choice and does not ask
        status, out, asked = self.one_liner_in_a_terminal()
        self.assertEqual(status, 0, out)
        self.assertFalse(asked, out)
        self.assertEqual(self.reports(), "включены")

    def test_only_a_yes_turns_reports_on(self):
        settings = os.path.join(self.home, ".local/state/arch-update-auto/settings.json")
        # Enter, "н" (where "нет" starts) and anything else is a no
        for answer, chosen in (("", "выключены"), ("н", "выключены"), ("нет", "выключены"), ("n", "выключены"),
                               ("y", "включены"), ("YES", "включены"), ("д", "включены"), ("Да", "включены")):
            with self.subTest(answer=answer):
                if os.path.exists(settings):
                    os.remove(settings)                                         # not chosen yet
                status, out, asked = self.one_liner_in_a_terminal(answer=answer)
                self.assertEqual(status, 0, out)
                self.assertTrue(asked, out)
                self.assertEqual(self.reports(), chosen)

    def test_keys_pressed_during_the_install_are_no_answer(self):
        # an Enter pressed while pacman worked must not answer a question that was not on the screen yet
        status, out, asked = self.one_liner_in_a_terminal(typed_ahead="\r\r", answer="y")
        self.assertEqual(status, 0, out)
        self.assertTrue(asked, out)
        self.assertEqual(self.reports(), "включены")

    def test_sync_and_check_never_ask(self):
        status, out = self.install()                                           # no terminal: still open
        self.assertEqual(status, 0, out)
        installed = os.path.join(self.home, ".local/share/arch-update-cactus/install.sh")
        for mode in ("--sync", "--check"):
            with self.subTest(mode=mode):
                status, out, asked = self.in_a_terminal(installed, mode)
                self.assertEqual(status, 0, out)
                self.assertFalse(asked, out)
        self.assertIsNone(self.reports())

    def test_an_install_without_a_keyboard_does_not_ask(self):
        # the output on a terminal, but stdin not one (a script started it): there is nobody to answer
        status, out = self.install()
        self.assertEqual(status, 0, out)
        installed = os.path.join(self.home, ".local/share/arch-update-cactus/install.sh")
        status, out, asked = self.in_a_terminal("bash", "-c", '"$0" </dev/null', installed)
        self.assertEqual(status, 0, out)
        self.assertIn("Готово", out)
        self.assertFalse(asked, out)
        self.assertIsNone(self.reports())

    def test_the_width_follows_the_terminal(self):
        # 40 columns: every line fits, but for commands, which stay whole so that a copy of one runs
        self.stub("pacman", '[[ "$*" == "-Q gnome-shell-extension-appindicator" ]] && exit 1\nexit 0')
        status, out, asked = self.one_liner_in_a_terminal(size=(24, 40), XDG_CURRENT_DESKTOP="GNOME")
        self.assertEqual(status, 0, out)
        self.assertTrue(asked, out)
        self.assertEqual([line.strip() for line in out.splitlines() if len(line) > 40],
                         ["~/.local/bin/arch-update-launcher --demo",
                          "sudo pacman -S gnome-shell-extension-appindicator"], out)
        # a terminal that does not know its size (0x0: a serial console, ssh -tt) is not a narrow one
        status, out, asked = self.one_liner_in_a_terminal(size=(0, 0))
        self.assertEqual(status, 0, out)
        self.assertEqual(out.count(BANNER_ROW), 1, out)

    def test_a_session_without_user_set_installs(self):
        # docker exec, some su and cron sessions have no USER: the name comes from id then
        env = {k: v for k, v in self.env.items() if k != "USER"}
        with open(os.path.join(ROOT, "install.sh"), "rb") as f:
            r = subprocess.run(["bash"], stdin=f, env=env, capture_output=True, timeout=300, start_new_session=True)
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("Готово", out)

    # ── the window (arch-update-ui --install)

    def test_on_a_terminal_the_install_runs_in_the_window(self):
        status, screen, out = self.in_the_window(("Отправлять отчёты?", calm(RIGHT)), ("▌ да", ENTER),
                                                 ("Установлено", calm(ENTER)))
        self.assertEqual(status, 0, out)
        self.assertEqual(self.reports(), "включены")              # the switch moved to "да", then Enter
        self.assertNotIn("[y/N]", out)                            # not asked a second time, as text
        for step in ("Пакеты", "Помощник AUR", "Самопроверка", "Значок и таймеры"):
            self.assertIn(step, out)
        # what the window showed stays in the terminal once it closed: the final report, as text
        self.assertIn("Готово — Arch Update by Cactus", screen)
        self.assertRegex(screen, r"отчёты +включены")
        state = os.path.join(self.home, ".local/state/arch-update-auto")
        with open(os.path.join(state, "sync.ok")) as f:
            self.assertEqual(f.read().strip(), self.tag)
        self.assertEqual(os.listdir(self.tmpdir), [])                # its events file is gone
        # a second run: the choice is kept, the window does not ask again
        status, screen, out = self.in_the_window(("Установлено", calm(ENTER)))
        self.assertEqual(status, 0, out)
        self.assertNotIn("Отправлять отчёты?", out)
        self.assertEqual(self.reports(), "включены")

    def test_a_password_goes_through_the_window_unseen(self):
        self.stub("pacman", '[[ "$*" == "-Q libnotify" ]] && exit 1\nexit 0')     # one package to install
        self.stub("sudo", SUDO_ASKS)
        status, screen, out = self.in_the_window(("Нужен твой ответ", "sec"), ("•••", "ret\r"),
                                                 ("Отправлять отчёты?", calm(ENTER)), ("Установлено", calm(ENTER)))
        self.assertEqual(status, 0, out)
        with open(os.path.join(self.home, "sudo.typed")) as f:
            self.assertEqual(f.read().strip(), "secret")
        self.assertIn("Нужен твой ответ", out)
        self.assertNotIn("secret", out)
        self.assertEqual(self.reports(), "выключены")             # Enter on the switch as it came: no

    def test_ctrl_bracket_goes_to_the_console_and_back(self):
        self.stub("pacman", '[[ "$*" == "-Q libnotify" ]] && exit 1\nexit 0')
        self.stub("sudo", SUDO_ASKS)
        status, screen, out = self.in_the_window(
            ("Нужен твой ответ", CTRL_BRACKET), ("[Arch-Update] консоль", "secret\r"),
            ("установка закончилась", ENTER), ("Отправлять отчёты?", calm(ENTER)), ("Установлено", calm(CTRL_BRACKET)),
            ("весь вывод установки выше", CTRL_BRACKET), ("Установлено", calm(ENTER)))
        self.assertEqual(status, 0, out)
        with open(os.path.join(self.home, "sudo.typed")) as f:
            self.assertEqual(f.read().strip(), "secret")              # answered in the console, by the user
        self.assertNotIn("secret", out)
        self.assertIn("✓ пакеты · поставлены", out)                    # the console shows the text install
        self.assertEqual(self.reports(), "выключены")
        left = normal_screen(self.raw, 80)
        self.assertEqual(left.count("Готово — Arch Update by Cactus"), 1, left)  # the final report once, at the end
        self.assertRegex(left, r"отчёты +выключены")

    def test_a_failed_step_is_told_in_the_window_and_after_it(self):
        self.stub("pacman", '[[ "$*" == "-Q libnotify" ]] && exit 1\nexit 0')
        self.stub("sudo", 'echo "tester is not in the sudoers file." >&2\nexit 1')
        status, screen, out = self.in_the_window(("Установка остановлена", calm(ENTER)))
        self.assertEqual(status, 1, out)
        self.assertIn("на шаге «Пакеты»", out)
        left = normal_screen(self.raw, 80)                                   # the terminal once the window closed
        self.assertEqual(left.count("✗ пакеты не поставились."), 1, left)    # told once
        self.assertIn("sudo -v", left)
        said = left.index("tester is not in the sudoers file.")              # what failed: its output, above
        self.assertLess(left.index("● ставлю пакеты: libnotify"), said)
        self.assertLess(said, left.index("✗ пакеты не поставились."))
        self.assertNotIn("Готово", left)
        self.assertNotIn("установка не закончена", left)
        self.assertNotIn("[Arch-Update]", left)                       # the window's own output ends it: no note
        self.assertIsNone(self.reports())

    def test_a_failure_seen_in_the_console_is_told_once_too(self):
        self.stub("pacman", '[[ "$*" == "-Q libnotify" ]] && exit 1\nexit 0')
        self.stub("sudo", 'sleep 2\necho "tester is not in the sudoers file." >&2\nexit 1')
        status, screen, out = self.in_the_window(("ставлю пакеты", CTRL_BRACKET), ("установка закончилась", ENTER),
                                                 ("Установка остановлена", calm(ENTER)))
        self.assertEqual(status, 1, out)
        left = normal_screen(self.raw, 80)
        self.assertEqual(left.count("✗ пакеты не поставились."), 1, left)
        self.assertLess(left.index("tester is not in the sudoers file."), left.index("✗ пакеты не поставились."))
        # the console's own note came after it: the terminal's last word is the stop again, not "Enter — …"
        self.assertEqual(left.splitlines()[-1],
                         "[Arch-Update] установка остановлена на шаге «Пакеты» — почему, написано выше")

    def test_after_the_whole_output_at_the_end_the_last_word_is_the_stop(self):
        # Ctrl+] on the end screen to read it all, then back and Enter: no "Enter или Ctrl+] — обратно" left last
        self.stub("pacman", '[[ "$*" == "-Q libnotify" ]] && exit 1\nexit 0')
        self.stub("sudo", 'echo "tester is not in the sudoers file." >&2\nexit 1')
        status, screen, out = self.in_the_window(("Установка остановлена", calm(CTRL_BRACKET)),
                                                 ("весь вывод установки выше", ENTER),
                                                 ("Установка остановлена", calm(ENTER)))
        self.assertEqual(status, 1, out)
        left = normal_screen(self.raw, 80)
        self.assertEqual(left.count("✗ пакеты не поставились."), 1, left)
        self.assertEqual(left.splitlines()[-1],
                         "[Arch-Update] установка остановлена на шаге «Пакеты» — почему, написано выше")

    def test_a_warning_the_console_showed_stays_once(self):
        # DISPLAY set, the tray not coming up: "значок в трее не запустился"
        for steps, how in (((("Пакеты", CTRL_BRACKET), ("установка закончилась", ENTER)), "seen in the console"),
                           ((("Пакеты", CTRL_BRACKET), ("[Arch-Update] консоль", CTRL_BRACKET)), "said after it")):
            with self.subTest(how):
                settings = os.path.join(self.home, ".local/state/arch-update-auto/settings.json")
                asks = [] if os.path.exists(settings) else [(QUESTION, calm(ENTER))]
                status, screen, out = self.in_the_window(*steps, *asks, ("Установлено", calm(ENTER)), DISPLAY=":0")
                self.assertEqual(status, 0, out)
                left = normal_screen(self.raw, 80)
                self.assertEqual(left.count("значок в трее не запустился:"), 1, left)
                self.assertLess(left.index("значок в трее не запустился:"), left.index("Готово — Arch Update"))

    def test_half_an_answer_to_a_question_under_sudo_never_leads_the_next(self):
        # sudo runs pacman in a pty of its own (use_pty, Arch's default; script stands in for it): a "y" typed in the
        # console and left there must not become the answer to the conflict question the modal gives back
        self.stub("sudo", 'exec script -qec "$(printf "%q " "$@")" /dev/null')
        self.stub("pacman", '[[ "$*" == "-Q libnotify" ]] && exit 1\n'
                            '[[ $1 == -S ]] && { read -r -p ":: libnotify-0.8.9-1 and fake-notify-1-1 are in conflict. '
                            'Remove fake-notify? [y/N] " a; printf "%s" "$a" >"$HOME/answer"; exit 1; }\nexit 0')

        def half(w):
            w.send("y")
            w.read(0.6)
            w.send(CTRL_BRACKET)
            w.read(0.6)
        status, screen, out = self.in_the_window(("Нужен твой ответ", CTRL_BRACKET), ("[Arch-Update] консоль", half),
                                                 ("Нужен твой ответ", ENTER), ("Установка остановлена", calm(ENTER)),
                                                 deadline=90)
        with open(os.path.join(self.home, "answer")) as f:
            self.assertEqual(f.read(), "")                              # Enter: the default, N — nothing removed

    def test_an_enter_as_a_rerun_ends_does_not_close_its_report(self):
        # reports decided already: no question, the end screen comes first, and it stays
        status, screen, out = self.in_the_window((QUESTION, calm(ENTER)), ("Установлено", calm(ENTER)))
        self.assertEqual(status, 0, out)

        def pester(w):
            end = time.time() + 60
            while "Установлено" not in w.read(0.02) and time.time() < end:
                w.send(ENTER)
            calm_end = time.time() + 0.3
            while time.time() < calm_end:
                w.send(ENTER)
                w.read(0.02)
            w.read(1.0)
            self.assertFalse(w.done, "an Enter pressed as the install ended closed its report")
        status, screen, out = self.in_the_window(("настроен", pester), ("Установлено", calm(ENTER)))
        self.assertEqual(status, 0, out)

    def test_a_killed_window_leaves_the_terminal_as_it_was(self):
        # the OOM killer on a Chromebook, a kill: the window's own cleanup never runs, its parent's does
        self.stub("pacman", '[[ "$*" == "-Q libnotify" ]] && exit 1\n[[ $1 == -S ]] && sleep 20\nexit 0')
        self.stub("sudo", 'exec "$@"')

        def kill(w):
            for pid in window_processes(self.home):
                try:
                    os.kill(pid, 9)
                except ProcessLookupError:
                    pass
        status, screen, out = self.in_the_window(("ставлю пакеты", kill), ("установка не закончена", ""),
                                                 after="stty -a")
        killed = self.raw[self.raw.rindex(WINDOW_OPENS.encode()):]
        self.assertIn(b"\x1b[?1049l", killed)                       # its own screen back, the cursor shown
        self.assertIn(b"\x1b[?25h", killed)
        settings = out[out.rindex("speed"):]
        for flag in ("icanon", "echo", "opost", "isig"):
            self.assertRegex(settings, rf"(?<![-\w]){flag}\b", settings)    # not raw any more

    def test_closed_as_it_opens_the_window_starts_nothing(self):
        # the terminal closed during the splash: no install runs on unseen (the text install died with it too)
        w = Window({**self.env, "TERM": "xterm-256color", "COLORTERM": "truecolor"}, (24, 80))
        end = time.time() + 60
        while WINDOW_OPENS.encode() not in w.raw and time.time() < end:
            w.read(0.05)
        self.assertIn(WINDOW_OPENS.encode(), w.raw)
        w.child.close(force=True)                                   # the window closed: its terminal is gone
        time.sleep(8)
        self.assertFalse(os.path.exists(os.path.join(self.home, "arch-update.calls")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local/state/arch-update-auto/sync.ok")))
        self.assertEqual(window_processes(self.home), [])

    def test_half_an_answer_in_the_console_gives_the_question_back_to_the_window(self):
        self.stub("pacman", '[[ "$*" == "-Q libnotify" ]] && exit 1\nexit 0')
        self.stub("sudo", SUDO_ASKS)

        def half(w):                                               # "sec" typed in the console, then back
            w.send("sec")
            w.read(0.6)
            w.send(CTRL_BRACKET)
            w.read(0.6)
        status, screen, out = self.in_the_window(("Нужен твой ответ", CTRL_BRACKET), ("[Arch-Update] консоль", half),
                                                 ("Нужен твой ответ", "secret\r"), ("Отправлять отчёты?", calm(ENTER)),
                                                 ("Установлено", calm(ENTER)), deadline=90)
        self.assertEqual(status, 0, out)
        with open(os.path.join(self.home, "sudo.typed")) as f:
            self.assertEqual(f.read().strip(), "secret")               # the half-typed "sec" never reached it

    def test_an_enter_pressed_as_the_install_ends_is_no_answer(self):
        # the window looks done, Enter after Enter: none of them answers the question about reports before it shows
        def pester(w):
            end = time.time() + 60
            while QUESTION not in w.read(0.02) and time.time() < end:
                w.send(ENTER)
            calm = time.time() + 0.4
            while time.time() < calm:
                w.send(ENTER)
                w.read(0.02)
            w.read(1.0)
        status, screen, out = self.in_the_window(("настроен", pester), (QUESTION, calm(RIGHT)), ("▌ да", ENTER),
                                                 ("Установлено", calm(ENTER)))
        self.assertEqual(status, 0, out)
        self.assertEqual(self.reports(), "включены")              # the user's own choice, not a stray Enter

    def test_a_retry_that_worked_is_no_warning_after_it(self):
        self.no_arch_update()
        self.stub("yay", f'echo "yay $*" >>{shlex.quote(self.calls)}\n'
                         f'(( $(grep -c ^yay {shlex.quote(self.calls)}) < 2 )) && {{ {self.RESET}\n}}\n'
                         f'{self.installs_arch_update()}')
        status, screen, out = self.in_the_window(("Отправлять отчёты?", calm(ENTER)), ("Установлено", calm(ENTER)),
                                                 ARCH_UPDATE_RETRY_PAUSE="0")
        self.assertEqual(status, 0, out)
        self.assertIn("сервер не ответил", out)                       # it was said, while it tried again
        self.assertNotIn("сервер не ответил", self.shots["Установлено"])
        self.assertNotIn("сервер не ответил", normal_screen(self.raw, 80))

    def test_the_tray_never_gets_the_installers_terminal(self):
        # arch-update --tray --enable starts the applet too, which keeps the stderr it is given: never the window's
        # pty (the window would wait for it to close, the whole session long)
        self.stub("arch-update", 'echo "$* $(readlink /proc/$$/fd/0) $(readlink /proc/$$/fd/2)" >>"$HOME/tray.fds"\n'
                  '[[ "$*" == "--tray --enable" ]] && { /usr/bin/setsid sleep 30 & echo $! >>"$HOME/tray.pids"; }\n'
                  + STUBS["arch-update"])
        try:
            status, screen, out = self.in_the_window(("Отправлять отчёты?", calm(ENTER)), ("Установлено", calm(ENTER)),
                                                     deadline=60)
        finally:
            pids = os.path.join(self.home, "tray.pids")
            if os.path.exists(pids):
                with open(pids) as f:
                    started = f.read().split()
                for pid in started:
                    try:
                        os.kill(int(pid), 9)
                    except OSError:
                        pass
        self.assertEqual(status, 0, out)
        with open(os.path.join(self.home, "tray.fds")) as f:
            enable = [line.split() for line in f if line.startswith("--tray --enable")]
        self.assertEqual(enable, [["--tray", "--enable", os.devnull, os.devnull]])

    def test_the_tray_comes_up_in_the_users_own_language(self):
        # the window gives install.sh English for the questions it answers; the tray goes on running in the user's
        record = 'env | grep -E "^(LANG|LANGUAGE|LC_[A-Z]+|GIT_TERMINAL_PROMPT|PARU_PAGER)=" | sort | tr "\\n" " "'
        self.stub("setsid", f'echo "setsid $* | $({record})" >>"$HOME/tray.env"')
        self.stub("arch-update", f'[[ "$*" == --tray* ]] && echo "arch-update $* | $({record})" >>"$HOME/tray.env"\n'
                  + STUBS["arch-update"])
        for user, kept in (({"LANG": "C.UTF-8"}, "LANG=C.UTF-8"), ({"LC_ALL": "C.UTF-8"}, "LC_ALL=C.UTF-8")):
            with self.subTest(user=user):
                for f in ("tray.env", ".config/autostart/arch-update-tray.desktop"):
                    if os.path.exists(os.path.join(self.home, f)):
                        os.remove(os.path.join(self.home, f))
                self.env.pop("LANG", None)
                self.env.update(user)
                decided = os.path.exists(os.path.join(self.home, ".local/state/arch-update-auto/settings.json"))
                asks = [] if decided else [("Отправлять отчёты?", calm(ENTER))]
                status, screen, out = self.in_the_window(*asks, ("Установлено", calm(ENTER)))
                self.assertEqual(status, 0, out)
                with open(os.path.join(self.home, "tray.env")) as f:
                    said = [line.rstrip("\n").split(" | ") for line in f]
                self.assertEqual([who for who, _ in said],
                                 ["arch-update --tray --enable", "setsid -f arch-update --tray"])
                self.assertEqual([env.strip() for _, env in said], [kept, kept])

    def test_the_window_installs_only_what_it_lacks(self):
        # python is there, python-pexpect is not: only that, never another python (a partial upgrade) beside it
        real = shutil.which("python3")
        self.stub("python3", f'[[ "$*" == "-c import pexpect" && ! -f $HOME/pexpect.in ]] && exit 1\nexec {real} "$@"')
        self.stub("pacman", '[[ "$*" == "-Q python-pexpect" && ! -f $HOME/pexpect.in ]] && exit 1\n'
                            '[[ $1 == -S ]] && { echo "$*" >>"$HOME/pacman.calls"; touch "$HOME/pexpect.in"; }\nexit 0')
        self.stub("sudo", 'exec "$@"')
        status, screen, out = self.in_the_window(("Отправлять отчёты?", calm(ENTER)), ("Установлено", calm(ENTER)))
        self.assertEqual(status, 0, out)
        with open(os.path.join(self.home, "pacman.calls")) as f:
            self.assertEqual(f.read().splitlines(), ["-S --needed python-pexpect"])
        self.assertIn("✓ python-pexpect · поставлен", normal_screen(self.raw, 80))

    def test_a_no_to_pacman_for_the_window_stops_the_install(self):
        import pexpect
        real = shutil.which("python3")
        self.stub("python3", f'[[ "$*" == "-c import pexpect" ]] && exit 1\nexec {real} "$@"')
        self.stub("pacman", '[[ "$*" == -Q\\ python* ]] && exit 1\n'
                            '[[ $1 == -S ]] && { read -r -p ":: Proceed with installation? [Y/n] " a; [[ $a != n ]]; '
                            'exit; }\nexit 0')
        self.stub("sudo", 'exec "$@"')
        child = pexpect.spawn("bash", ["-c", 'cat "$0" | bash', os.path.join(ROOT, "install.sh")], encoding="utf-8",
                              env={**self.env, "TERM": "xterm-256color", "ARCH_UPDATE_INSTALL_UI": "1"},
                              dimensions=(24, 80), timeout=60)
        child.expect_exact("Proceed with installation? [Y/n]")
        before = child.before
        child.sendline("n")
        again = child.expect([pexpect.EOF, "Proceed with installation"])
        child.close(force=True)
        self.assertEqual(again, 0, "asked a second time")             # not again by the text install
        after = ANSI.sub("", child.before)
        out = ANSI.sub("", before) + after
        self.assertEqual(child.exitstatus, 1, out)
        self.assertIn("ставлю python и python-pexpect — на них работает окно установщика", out)
        self.assertIn("✗ пакеты не поставились.", after)

    def test_when_the_window_cannot_start_the_install_is_text(self):
        real = shutil.which("python3")
        self.stub("python3", f'[[ "$*" == *"arch-update-ui --install" ]] && exit 3\nexec {real} "$@"')
        status, out, asked = self.one_liner_in_a_terminal(answer="y", ARCH_UPDATE_INSTALL_UI="1")
        self.assertEqual(status, 0, out)
        self.assertTrue(asked, out)                                    # the question in text
        self.assertIn("Готово", out)
        self.assertEqual(self.reports(), "включены")

    def test_a_terminal_smaller_than_80x24_gets_the_text_install(self):
        settings = os.path.join(self.home, ".local/state/arch-update-auto/settings.json")
        for size in ((23, 80), (24, 79)):
            with self.subTest(size=size):
                if os.path.exists(settings):
                    os.remove(settings)                                         # not chosen yet: it asks
                status, out, asked = self.one_liner_in_a_terminal(answer="n", size=size, ARCH_UPDATE_INSTALL_UI="1")
                self.assertEqual(status, 0, out)
                self.assertTrue(asked, out)

    def test_no_color_gets_the_text_install(self):
        # https://no-color.org: the window is colour through and through, the text install has none
        status, out, asked = self.one_liner_in_a_terminal(answer="n", ARCH_UPDATE_INSTALL_UI="1", NO_COLOR="1")
        self.assertEqual(status, 0, out)
        self.assertTrue(asked, out)                     # a window would have failed it already (in_a_terminal)
        self.assertNotIn("\x1b[38;2;", self.raw)

    def test_the_window_needs_install_sh(self):
        # started by hand, without install.sh's events file: it cannot show anything, and says so with its code
        r = subprocess.run([sys.executable, os.path.join(ROOT, "bin", "arch-update-ui"), "--install"],
                           env=self.env, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 3, r)
        r = subprocess.run(["bash", os.path.join(ROOT, "install.sh"), "--steps"], env=self.env, capture_output=True,
                           timeout=60)
        self.assertEqual(r.returncode, 1, r)

    def test_arch_update_config_is_found_under_xdg_config_home(self):
        config = os.path.join(self.tmp, "xdg-config")
        status, out = self.install(XDG_CONFIG_HOME=config)
        self.assertEqual(status, 0, out)
        with open(os.path.join(config, "arch-update/arch-update.conf")) as f:
            self.assertEqual(f.read(), "KeepOldPackages=2\nAURHelper=yay\n")
        self.assertTrue(os.path.isfile(os.path.join(config, "autostart/arch-update-tray.desktop")))
        # installing again (a repair) finds both files and asks arch-update for neither
        r = subprocess.run(["bash", os.path.join(self.home, ".local/share/arch-update-cactus/install.sh")],
                           env=dict(self.env, XDG_CONFIG_HOME=config), stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=300)
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
        self.assertEqual(r.returncode, 0, out)
        self.assertNotIn("already exists", out)
        with open(os.path.join(self.home, "arch-update.calls")) as f:
            calls = f.read().splitlines()
        self.assertEqual(calls.count("--gen-config"), 1, calls)
        self.assertEqual(calls.count("--tray --enable"), 1, calls)


class OwnIcon(Machine):
    """A machine with PyQt6: the app's own icon and window. What install.sh starts and asks of the running icon goes
    to stubs that write it down (HOME/started, HOME/asked)."""

    AUTOSTART = ".config/autostart/arch-update-tray.desktop"
    ICONS = ("archupdate", "arch-update-blue", "arch-update_updates-available-blue",
             "arch-update_updates-available-blue-cb")

    def setUp(self):
        super().setUp()
        del self.env["PYTHONPATH"]
        if subprocess.run([sys.executable, "-c", "import PyQt6.QtWidgets, PyQt6.QtDBus"], capture_output=True).returncode:
            self.skipTest("no python-pyqt6")
        self.stub("python3", f'exec {shlex.quote(sys.executable)} "$@"')
        self.stub("setsid", '[[ $1 == --ctty ]] && exec /usr/bin/setsid "$@"\necho "$*" >>"$HOME/started"')  # lib/vt.py's
        self.icon_runs(False)

    def icon_runs(self, yes, shown=True):
        """The session bus as install.sh sees it: whether our icon has its name there, and shows in a tray."""
        self.stub("busctl", 'echo "$*" >>"$HOME/asked"\n' + (
            f'[[ "$*" == *" shown" ]] && echo "b {str(shown).lower()}"\nexit 0' if yes else "exit 1"))

    def said(self, name):
        try:
            with open(os.path.join(self.home, name)) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def entry(self):
        with open(os.path.join(self.home, self.AUTOSTART)) as f:
            return f.read()

    def installed(self, *args, **env):
        """The installed copy's install.sh with args."""
        r = subprocess.run([os.path.join(self.home, ".local/share/arch-update-cactus/install.sh"), *args],
                           env=dict(self.env, **env), stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")

    def test_a_clean_machine_gets_the_apps_own_icon_and_window(self):
        launcher = os.path.join(self.home, ".local/bin/arch-update-launcher")
        status, out = self.install()
        self.assertEqual(status, 0, out)
        self.assertIn("окно: своё", out)
        self.assertIn("✓ arch-update · настроен, значок появится при входе", out)
        self.assertRegex(self.entry(), rf'(?m)^Exec="{re.escape(launcher)}" --tray$')
        self.assertEqual(self.said("started"), [f"-f {launcher} --tray"])
        for name in self.ICONS:                                       # ours, and in our style arch-update's own
            self.assertTrue(os.path.isfile(os.path.join(
                self.home, ".local/share/icons/hicolor/scalable/apps", name + ".svg")), name)
        with open(os.path.join(self.home, "arch-update.calls")) as f:
            self.assertNotIn("--tray --enable", f.read())             # arch-update's applet is not set up beside it
        self.assertPlainAndNarrow(out)

    def test_the_icon_is_claimed_only_when_it_shows_in_a_tray(self):
        status, out = self.install(DISPLAY=":0", XDG_CURRENT_DESKTOP="KDE")
        self.assertEqual(status, 0, out)
        self.assertIn("  ! значок в трее не запустился:\n      ~/.local/bin/arch-update-launcher --tray\n", out)
        self.icon_runs(True, shown=False)                             # it runs, but this desktop has no tray
        status, out = self.install(DISPLAY=":0", XDG_CURRENT_DESKTOP="KDE")
        self.assertIn("значок в трее не запустился", out)
        self.icon_runs(True)
        started = self.said("started")
        status, out = self.install(DISPLAY=":0", XDG_CURRENT_DESKTOP="KDE")
        self.assertEqual(status, 0, out)
        self.assertIn("  ✓ arch-update · настроен, значок в трее\n", out)
        self.assertNotIn("не запустился", out)
        self.assertEqual(self.said("started"), started)               # the one that runs takes the new version itself
        self.assertTrue(any(line.endswith(" renew") for line in self.said("asked")), self.said("asked"))

    def test_a_bare_window_manager_is_told_what_to_start(self):
        status, out = self.install(XDG_CURRENT_DESKTOP="sway")
        self.assertEqual(status, 0, out)
        self.assertIn("окружение без автозапуска? Добавь в автозапуск своего WM:\n"
                      "      ~/.local/bin/arch-update-launcher --tray\n", out)
        status, out = self.install(XDG_CURRENT_DESKTOP="KDE")
        self.assertNotIn("окружение без автозапуска", out)

    def test_a_self_update_puts_our_icon_in_the_place_of_arch_updates(self):
        self.without_pyqt6()                                          # as every machine was: the applet, its entry
        status, out = self.install()
        self.assertEqual(status, 0, out)
        self.assertEqual(self.entry(), "")                            # the stub's own (arch-update --tray --enable)
        del self.env["PYTHONPATH"]
        self.stub("pgrep", '[[ -e $HOME/applet.gone ]] && exit 1\nexit 0')
        self.stub("pkill", 'echo "$*" >>"$HOME/ended"; touch "$HOME/applet.gone"')
        before = self.said("started")
        status, out = self.installed("--sync")
        self.assertEqual(status, 0, out)
        launcher = os.path.join(self.home, ".local/bin/arch-update-launcher")
        self.assertIn(f'Exec="{launcher}" --tray', self.entry())
        self.assertEqual(self.said("ended"), ["-xu tester arch-update-tra"])
        self.assertEqual(self.said("started")[len(before):], [f"-f {launcher} --tray"])
        # the next one finds our entry: nothing is started or ended again
        status, out = self.installed("--sync")
        self.assertEqual(status, 0, out)
        self.assertEqual(len(self.said("started")), len(before) + 1)

    def test_what_dev_set_up_goes_before_the_tested_version_comes_back(self):
        git(os.path.join(self.tmp, "src"), "push", "-q", "origin", "HEAD:refs/heads/dev")
        status, out = self.install(ARCH_UPDATE_CHANNEL="dev")
        self.assertEqual(status, 0, out)
        self.icon_runs(True)
        status, out = self.install()                                  # it may be older than our icon: arch-update's first
        self.assertEqual(status, 0, out)
        self.assertIn("--user --quiet call org.cactus.ArchUpdate /app org.cactus.ArchUpdate quit", self.said("asked"))
        self.assertIn("--tray --enable", self.said("arch-update.calls"))
        self.assertNotIn("удалено", out)

    def test_a_self_update_starts_no_icon_the_user_does_not_want(self):
        status, out = self.install()
        self.assertEqual(status, 0, out)
        path = os.path.join(self.home, self.AUTOSTART)
        off = "[Desktop Entry]\nType=Application\nExec=arch-update --tray\nHidden=true\n"
        started = self.said("started")
        for left in (None, off, off.replace("Hidden=true", "X-GNOME-Autostart-enabled=false")):
            with self.subTest(left=left):
                os.remove(path)
                if left:
                    with open(path, "w") as f:
                        f.write(left)
                status, out = self.installed("--sync")
                self.assertEqual(status, 0, out)
                if left:
                    self.assertEqual(self.entry(), left)
                else:
                    self.assertFalse(os.path.exists(path))
                    open(path, "w").close()
        self.assertEqual(self.said("started"), started)

    def test_a_self_update_renews_the_icon_that_runs(self):
        status, out = self.install()
        self.assertEqual(status, 0, out)
        self.icon_runs(True)
        started = self.said("started")
        status, out = self.installed("--sync")
        self.assertEqual(status, 0, out)
        self.assertEqual(self.said("started"), started)
        self.assertEqual(self.said("asked")[-1],
                         "--user --quiet call org.cactus.ArchUpdate /icon org.cactus.ArchUpdate renew")

    def test_an_uninstall_gives_arch_updates_own_icon_back(self):
        status, out = self.install()
        self.assertEqual(status, 0, out)
        self.icon_runs(True)
        status, out = self.installed("--uninstall")
        self.assertEqual(status, 0, out)
        self.assertEqual(self.said("asked")[-1],
                         "--user --quiet call org.cactus.ArchUpdate /app org.cactus.ArchUpdate quit")
        self.assertEqual(self.entry(), "")                            # arch-update's own entry (the stub's) again
        left = [os.path.join(d, f) for d, _, files in os.walk(self.home) for f in files + os.listdir(d)
                if ".local/share/arch-update-cactus" not in d and re.search("launcher|archupdate|arch-update.*svg", f)]
        self.assertEqual(left, [])

    def test_the_new_versions_window_is_checked_before_it_is_taken(self):
        status, out = self.installed_check_with("raise RuntimeError('a window that cannot be drawn')")
        self.assertNotEqual(status, 0, out)
        self.assertIn("a window that cannot be drawn", out)

    def installed_check_with(self, broken):
        status, out = self.install()
        self.assertEqual(status, 0, out)
        path = os.path.join(self.home, ".local/share/arch-update-cactus/lib/tray.py")
        with open(path) as f:
            text = f.read()
        at = text.index("    now = time.time()\n", text.index("def self_test("))
        with open(path, "w") as f:
            f.write(text[:at] + f"    {broken}\n" + text[at:])
        return self.installed("--check")


if __name__ == "__main__":
    unittest.main(verbosity=2)
