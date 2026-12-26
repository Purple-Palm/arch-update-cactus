#!/usr/bin/env python3
"""Unit tests for the parts of the engine that differ between machines: how prompts are
answered (sudo asks for a password on the laptops, services are restarted or not), what the
post-update checks conclude on kernels, boot files and DKMS setups other than the main PC's,
what makes a verdict yellow and what only a grey note, the summary each update leaves next to
its journal (the menu's warning until a reboot or a fix), the fixes offered for each problem
with booting, and the look into a closed /boot that the update's own sudo session takes.

  python3 tests/test_engine.py
"""
import glob
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import time
import types
import unittest
import warnings

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
os.environ["HOME"] = tempfile.mkdtemp(prefix="arch-update-test-home-")   # logs go here, before the import
os.environ["ARCH_UPDATE_AUTO_NOTIFY"] = "0"
os.environ.pop("ARCH_UPDATE_AUTO_LOGDIR", None)
os.environ["ARCH_UPDATE_REPORT_URL"] = ""        # nothing here may ever reach the real relay
sys.path.insert(0, os.path.join(ROOT, "lib"))
import engine  # noqa: E402
import fixes  # noqa: E402

engine.live.FILE = os.path.join(os.environ["HOME"], "arch-update-live.json")    # not the one the tray's icon reads

KVER = "7.2.11-arch1-1"


def decide(*lines):
    """What the responder does when the program waits on the last of these lines."""
    r = engine.Responder(child=None, stop_on_news=True, manual=False)
    r.tail = "\n".join(lines)
    d = r.decide()
    return d and (d[0], d[1])


def services_tail(*units, head=True):
    """What arch-update's restart_services.sh prints, the question last (colour-stripped)."""
    text = "==> Services:\nThe following services require a post upgrade restart\n\n" if head else ""
    text += "".join(f"{i} - {u}\n" for i, u in enumerate(units, 1))
    return text + ('\n-> Select the service(s) to restart (e.g. 1 3 5), select 0 to restart them all or press '
                   '"enter" to continue without restarting the service(s): ')


def write(path, text, mode=0o755):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


def without_snapshots(test, tmp):
    """Nothing of the machine's own snapshots: its pacman hooks, snapper's configs and folder, Timeshift's settings
    (a CI container or a developer's machine may have them, and the space check would then look at its disk)."""
    for name in ("SNAPPER_CONF", "SNAPSHOTS_DIR", "TIMESHIFT_CONF", "SNAPPER_ROOT", "SNAP_PAC_INI"):
        test.addCleanup(setattr, engine, name, getattr(engine, name))
        setattr(engine, name, os.path.join(tmp, "no-" + name.lower()))
    test.addCleanup(setattr, engine, "HOOK_DIRS", engine.HOOK_DIRS)
    engine.HOOK_DIRS = (os.path.join(tmp, "no-hooks"),)


class Patching(unittest.TestCase):
    def patch(self, obj, name, value):
        self.addCleanup(setattr, obj, name, getattr(obj, name))
        setattr(obj, name, value)

    def env(self, **values):
        for k, v in values.items():
            self.addCleanup(lambda k=k, old=os.environ.get(k): os.environ.pop(k, None) if old is None
                            else os.environ.__setitem__(k, old))
            os.environ[k] = v


class Prompts(unittest.TestCase):
    def test_sudo_password_goes_to_the_user(self):
        self.assertEqual(decide("[sudo] password for user: "), ("запрос пароля", engine.HANDOVER))
        self.assertEqual(decide("Password: "), ("запрос пароля", engine.HANDOVER))
        self.assertEqual(decide("doas (user@cb) password: "), ("запрос пароля", engine.HANDOVER))

    def test_routine_questions_are_answered(self):
        self.assertEqual(decide("==> Proceed with update? [Y/n] "), ("proceed with update", engine.YES))
        self.assertEqual(decide(":: Proceed with installation? [Y/n] "), ("pacman proceed", engine.YES))
        self.assertEqual(decide(':: Import PGP key 1234, "Someone"? [Y/n] '), ("import PGP key", engine.YES))

    def test_risky_questions_are_not(self):
        self.assertEqual(decide(":: a and b are in conflict. Remove b? [y/N] "),
                         ("конфликт пакетов", engine.HANDOVER))
        self.assertEqual(decide(":: Do you want to remove these packages? [Y/n] "),
                         ("pacman хочет удалить пакеты", engine.HANDOVER))

    def test_unknown_question_is_not_guessed(self):
        self.assertIsNone(decide("Format the disk? [Y/n] "))

    def test_paru_and_flatpak_end_with_a_colon(self):
        self.assertEqual(decide(":: Proceed to review? [Y/n]: "), ("paru review", engine.YES))
        self.assertEqual(decide(":: Proceed with installation? [Y/n]: "), ("pacman proceed", engine.YES))
        self.assertEqual(decide(":: Remove make dependencies after install? [y/N]: "),
                         ("yay remove make deps", engine.YES))
        self.assertEqual(decide("Proceed with these changes to the system installation? [Y/n]: "),
                         ("flatpak proceed", engine.YES))

    def test_unknown_prompts_are_recognised_as_questions(self):
        for line in ("Which do you want to use (0 to abort)? [0-2]: ", "Delete everything? [y/N]: ",
                     "Continue? ", "Enter a selection: "):
            self.assertTrue(engine.UNKNOWN_PROMPT.search(line.strip()), line)
        self.assertFalse(engine.UNKNOWN_PROMPT.search("[1/100] Compiling foo.cpp"))

    def test_wrong_password_is_explained(self):
        label, action = decide("[sudo] password for user: ", "Sorry, try again.", "[sudo] password for user: ")
        self.assertEqual(action, engine.HANDOVER)
        self.assertIn("не подошёл", label)

    def test_stale_keyring_is_explained(self):
        label, _ = decide("error: linux: signature from \"Someone\" is unknown trust",
                          ":: File /var/cache/pacman/pkg/linux.pkg.tar.zst is corrupted "
                          "(invalid or corrupted package (PGP signature)).",
                          "Do you want to delete it? [Y/n] ")
        self.assertIn("keyring", label)

    def test_any_password_question_is_masked(self):
        r = engine.Responder(child=None, stop_on_news=True, manual=False)
        saved = engine.LOG, engine.VIEW
        self.addCleanup(lambda: setattr(engine, "LOG", saved[0]) or setattr(engine, "VIEW", saved[1]))
        engine.LOG = types.SimpleNamespace(event=lambda *a: None)
        engine.VIEW = types.SimpleNamespace(handover=lambda *a: None)
        for line, secret in (("Password for alice@chromebook: ", True), ("Пароль: ", True),
                             (":: a and b are in conflict. Remove b? [y/N] ", False)):
            r.tail = line
            r.hand_over("незнакомый вопрос")
            self.assertEqual(r.secret, secret, line)


class Services(Patching):
    """arch-update lists the services that still run replaced files (checkservices) and asks which to restart.
    The setting off: Enter, as always. On: the numbers of those safe to restart while the desktop runs."""

    def responder(self, *units, restart=True, head=True, dm="sddm.service", own=""):
        r = engine.Responder(child=None, stop_on_news=True, manual=False, restart_services=restart)
        r._dm, r._own = dm, own
        r.tail = services_tail(*units, head=head)
        return r

    def test_the_list_is_read_from_what_arch_update_printed(self):
        found, whole = engine.parse_services(services_tail("cups.service", "sshd.service"))
        self.assertEqual(found, [(1, "cups.service"), (2, "sshd.service")])
        self.assertTrue(whole)
        found, whole = engine.parse_services(services_tail("cups.service", head=False))   # the head cut off
        self.assertEqual(found, [(1, "cups.service")])
        self.assertFalse(whole)

    def test_setting_off_restarts_nothing(self):
        r = self.responder("cups.service", "sshd.service", restart=False)
        self.assertEqual(r.decide(), ("restart services", engine.ENTER, "services"))
        self.assertEqual(r.services["listed"], ["cups.service", "sshd.service"])
        self.assertEqual(r.services["asked"], [])

    def test_setting_on_restarts_only_the_safe_ones(self):
        units = ["cups.service", "dbus-broker.service", "sshd.service", "NetworkManager.service", "sddm.service",
                 "getty@tty1.service", "user@1000.service", "polkit.service", "kiosk.service",
                 "systemd-logind.service", "nvidia-persistenced.service", "bluetooth.service", "dbus.service",
                 "user-runtime-dir@1000.service", "iwd.service", "systemd-journald.service"]
        r = self.responder(*units, dm="sddm.service", own="kiosk.service")
        label, answer, note = r.decide()
        self.assertEqual((label, answer, note), ("restart safe services", "1 3 16\r", "services"))
        self.assertEqual(r.services["asked"], ["cups.service", "sshd.service", "systemd-journald.service"])

    def test_all_safe_is_zero(self):
        self.assertEqual(self.responder("cups.service", "sshd.service").decide()[1], "0\r")

    def test_a_list_not_seen_whole_restarts_nothing(self):
        # A number is a line of arch-update's list: without its header, a line could be from something else.
        r = self.responder("cups.service", "sshd.service", head=False)
        self.assertEqual(r.decide(), ("restart services", engine.ENTER, "services"))
        r = self.responder("cups.service", "sshd.service")
        r.tail = r.tail.replace("2 - sshd", "3 - sshd")                     # numbers that do not follow on
        self.assertEqual(r.decide()[1], engine.ENTER)

    def test_none_safe_is_enter(self):
        r = self.responder("dbus-broker.service", "systemd-logind.service")
        self.assertEqual(r.decide(), ("restart services", engine.ENTER, "services"))

    def test_an_unattended_manual_run_restarts_nothing(self):
        r = self.responder("cups.service")
        r.safe_only = True
        self.assertEqual(r.decide()[1], engine.ENTER)

    def test_the_display_manager_and_our_own_service_are_found(self):
        cgroup = os.path.join(tempfile.mkdtemp(), "cgroup")
        write(cgroup, "0::/system.slice/cage@tty1.service\n", 0o644)
        self.patch(engine, "CGROUP", cgroup)
        self.assertEqual(engine.own_service(), "cage@tty1.service")
        write(cgroup, "0::/user.slice/user-1000.slice/session-2.scope\n", 0o644)
        self.assertEqual(engine.own_service(), "")
        self.patch(engine, "run", lambda cmd, **k: "lemurs-ng.service\n" if cmd[:2] == ["systemctl", "show"] else "")
        self.assertEqual(engine.display_manager(), "lemurs-ng.service")
        self.assertTrue(engine.keeps_running("lemurs-ng.service"))
        self.assertFalse(engine.keeps_running("cups.service"))
        self.assertTrue(engine.keeps_running("odd name; rm -rf"))       # not a plain unit name: never touched

    def test_what_arch_update_said_about_the_restarts_is_recorded(self):
        r = self.responder("cups.service", "sshd.service", "dbus-broker.service", restart=False)
        r.watch_services(r.tail)
        r.watch_services("==> The cups.service service has been successfully restarted\n"
                         "==> ERROR: An error has occurred during the restart of the sshd.service service\n")
        rec = engine.services_record(r)
        self.assertEqual(rec["restarted"], ["cups.service"])
        self.assertEqual(rec["failed"], ["sshd.service"])
        self.assertEqual(rec["skipped"], ["dbus-broker.service"])
        self.assertEqual(rec["later"], ["dbus-broker.service"])
        self.assertEqual(rec["waiting"], [])

    def test_all_at_once_that_failed_is_told_by_the_failed_state(self):
        r = self.responder("cups.service", "sshd.service")
        r.decide()
        r.watch_services("==> ERROR: An error has occurred during the service(s) restart\n")
        rec = engine.services_record(r, failed_now=["sshd.service"])
        self.assertEqual((rec["restarted"], rec["failed"]), (["cups.service"], ["sshd.service"]))

    def test_the_way_to_the_network_and_package_daemons_keep_running(self):
        for unit in ("wpa_supplicant-nl80211@wlan0.service", "wpa_supplicant-wired@eth0.service",
                     "netctl-ifplugd@eth0.service", "systemd-resolved.service", "mullvad-daemon.service",
                     "nordvpnd.service", "warp-svc.service", "netbird.service", "virtlogd.service",
                     "virtlockd.service", "packagekit.service", "pamac-daemon.service"):
            self.assertTrue(engine.keeps_running(unit, "", ""), unit)
        self.assertFalse(engine.keeps_running("systemd-journald.service", "", ""))

    def test_the_restart_command_never_takes_an_unsafe_service(self):
        self.patch(engine, "display_manager", lambda: "sddm.service")
        self.patch(engine, "own_service", lambda: "")
        self.assertEqual(engine.services_command(["cups.service", "dbus.service", "sddm.service", "cups.service"]),
                         ["sudo", "systemctl", "restart", "--", "cups.service"])
        self.assertEqual(engine.services_command(["polkit.service"]), [])


class Machine(Patching):
    """A fake /usr/lib/modules, /etc/mkinitcpio.d, /usr/src and power supplies per test; pacman
    "owns" the module directories registered with kernel(). Each test has its own journal folder."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = engine.MODULES_DIR, engine.PRESET_DIR, engine.DKMS_SRC, engine.POWER_DIR, engine.run
        engine.MODULES_DIR = os.path.join(self.tmp, "modules")
        engine.PRESET_DIR = os.path.join(self.tmp, "presets")
        engine.DKMS_SRC = os.path.join(self.tmp, "src")
        engine.POWER_DIR = os.path.join(self.tmp, "power")
        os.makedirs(engine.PRESET_DIR)
        self.env(ARCH_UPDATE_AUTO_LOGDIR=os.path.join(self.tmp, "logs"))
        self.dkms = ""
        self.sbctl = ""
        self.probe = ""                 # what the probe prints now ("": sudo would ask, nothing was looked at)
        self.probed = []
        self.orphans = []
        self.pacdiff = []
        self.failed = []
        self.dm = "display-manager.service"
        self.owners = {}
        self.after = {}                 # pacman -Q after the update
        self.newer = {}                 # pacman -Qu: what the repository has newer
        self.sync = {}                  # pacman -Si: the version the repositories have
        self.foreign = []               # pacman -Qqm: packages from no repository (the AUR's)
        self.looks = {}                 # pacman -Qk / -Qkk <package>: what it prints (stdout and stderr)
        self.runs = 0
        real_run = engine.run

        def fake_run(cmd, *a, **k):
            if cmd[0] == "dkms":
                return self.dkms
            if cmd[:2] == ["pacman", "-Qo"]:
                return "".join(f"{f} is owned by {self.owners[f]} 1.0-1\n" for f in cmd[2:] if f in self.owners)
            if cmd[:2] == ["pacman", "-Qtdq"]:
                return "".join(f"{p}\n" for p in self.orphans)
            if cmd[:2] == ["pacman", "-Qu"]:
                return "".join(f"{p} {self.after.get(p, '1')} -> {self.newer[p]}\n" for p in cmd[2:] if p in self.newer)
            if cmd[:2] == ["pacman", "-Qqm"]:
                return "".join(f"{p}\n" for p in self.foreign)
            if cmd[:3] == ["pacman", "-Si", "--"]:
                return "".join(f"Repository      : extra\nName            : {p}\nVersion         : {self.sync[p]}\n"
                               for p in cmd[3:] if p in self.sync)
            if cmd[:2] in (["pacman", "-Qk"], ["pacman", "-Qkk"]) and cmd[2:3] == ["--"]:
                return self.looks.get((cmd[1], cmd[3]), f"error: package '{cmd[3]}' was not found\n")
            if cmd[:4] == ["sudo", "-n", "bash", "-c"] and cmd[5:6] == ["probe"]:
                self.probed.append(cmd[6:])
                return self.probe
            if cmd == ["sudo", "-n", "sbctl", "verify"]:
                return self.sbctl
            if cmd[:2] == ["systemctl", "show"]:
                return self.dm + "\n"
            if cmd[:2] == ["systemctl", "--failed"]:
                return "".join(f"{u} loaded failed failed Something\n" for u in self.failed)
            if cmd[0] == "pacdiff":
                return "".join(f"{p}\n" for p in self.pacdiff)
            if cmd[0] in ("sudo", "systemctl", "pgrep", "findmnt"):
                return ""
            return real_run(cmd, *a, **k)
        engine.run = fake_run
        self.patch(engine, "installed_versions", lambda: dict(self.after))
        self.patch(engine, "running_kernel", lambda: KVER)
        self.patch(engine, "is_chromebook", lambda: False)
        self.patch(engine, "PACMAN_CACHE", os.path.join(self.tmp, "pkg"))
        # an AUR helper's build cache and arch-update's settings of this test's own (AURHelper=yay); this machine's
        # sudo never asked (packages are looked at as this user)
        self.env(XDG_CACHE_HOME=os.path.join(self.tmp, "cache"), XDG_CONFIG_HOME=os.path.join(self.tmp, "config"))
        os.makedirs(os.path.join(self.tmp, "config", "arch-update"))
        write(os.path.join(self.tmp, "config", "arch-update", "arch-update.conf"), "AURHelper=yay\n", 0o644)
        self.patch(engine, "sudo_asks_password", lambda: True)
        self.patch(engine, "free_mib", lambda path="/": 50 * 1024)     # room on /, whatever this machine has
        self.patch(fixes.space, "free", lambda path="/": 50 * 2 ** 30)
        # lsinitcpio for the images the user may read: the kernel version written next to the image; as mkinitcpio
        # builds them, its folder always, its module list only when there are modules in it (not with .nomods)
        stub = os.path.join(self.tmp, "bin")
        os.makedirs(stub)
        write(os.path.join(stub, "lsinitcpio"), '#!/bin/bash\n[ -s "$1" ] || exit 1\nk=$(cat "$1.kver") || exit 1\n'
                                                'echo "usr/lib/modules/$k/kernel"\n'
                                                '[ -e "$1.nomods" ] || echo "usr/lib/modules/$k/modules.dep.bin"\n')
        self.env(PATH=stub + os.pathsep + os.environ["PATH"])
        self.pacman_log("")
        engine.LOG = engine.RunLog()

    def tearDown(self):
        engine.MODULES_DIR, engine.PRESET_DIR, engine.DKMS_SRC, engine.POWER_DIR, engine.run = self.saved
        engine.LOG.txt.close()
        engine.LOG.raw.close()
        getattr(engine, "UNSAVED", {}).clear()  # what a full disk kept back here is no later test's

    def new_run(self):
        """The journal of a later update (journals are named after the second they start in)."""
        engine.LOG.txt.close()
        engine.LOG.raw.close()
        engine.LOG = engine.RunLog()
        path = os.path.join(engine.LOG.dir, f"2099-01-01_00-00-{self.runs:02d}.log")
        self.runs += 1
        os.replace(engine.LOG.path, path)
        os.replace(engine.LOG.path[:-4] + ".raw", path[:-4] + ".raw")
        engine.LOG.path = path

    def kernel(self, pkg, kver, preset=None, owned=True, index=True):
        """A kernel as its package and pacman's depmod hook leave it: its modules listed (modules.order) and, unless
        depmod failed (index=False), their module list (modules.dep.bin)."""
        d = os.path.join(engine.MODULES_DIR, kver)
        os.makedirs(d)
        open(os.path.join(d, "modules.builtin"), "w").close()
        write(os.path.join(d, "modules.order"), "kernel/drivers/nvme/host/nvme.ko\n", 0o644)
        if index:
            write(os.path.join(d, "modules.dep.bin"), "index", 0o644)
        if owned:
            self.owners[os.path.join(d, "modules.builtin")] = pkg
        if preset is not None:
            with open(os.path.join(engine.PRESET_DIR, pkg + ".preset"), "w") as f:
                f.write(preset)

    def linux(self, kernel, image, **kw):
        self.kernel("linux", KVER, f'ALL_kver="{kernel}"\nPRESETS=(default)\ndefault_image="{image}"\n', **kw)

    def supply(self, name, **files):
        d = os.path.join(engine.POWER_DIR, name)
        os.makedirs(d)
        for k, v in files.items():
            with open(os.path.join(d, k), "w") as f:
                f.write(f"{v}\n")

    def vmlinuz(self, size, kver=KVER):
        """The kernel file the kernel package installs (/usr/lib/modules/<version>/vmlinuz): mkinitcpio's hook copies
        it to /boot."""
        write(os.path.join(engine.MODULES_DIR, kver, "vmlinuz"), "k" * size, 0o644)

    def boot_file(self, name, data=b"x" * 64, mode=0o644, kver=KVER, modules=True):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            f.write(data)
        with open(path + ".kver", "w") as f:
            f.write(kver)
        if not modules:                 # an image mkinitcpio put no module into
            open(path + ".nomods", "w").close()
        os.chmod(path, mode)
        return path

    def closed_boot(self, *names):
        """Boot files in a folder the user may not look into: archinstall mounts the ESP at /boot
        with fmask=0077,dmask=0077, so a stat by the user fails with EACCES, not ENOENT."""
        d = os.path.join(self.tmp, "boot")
        os.makedirs(d)
        paths = [self.boot_file(os.path.join("boot", n)) for n in names]
        os.chmod(d, 0o600)
        self.addCleanup(os.chmod, d, 0o700)
        if os.access(paths[0], os.F_OK):
            self.skipTest("running as root: every folder is open")
        return paths

    @staticmethod
    def probe_says(sizes=(), images=(), sbctl=None, without_modules=()):
        """What a probe as root prints: sizes [(path, bytes or None: no such file)], images [(path, status,
        [kernel versions])] (with their module lists, but for the images in without_modules), sbctl's output."""
        lines = ["sudo-ok"]
        for path, size in sizes:
            lines += [f"file {path}"] + ([f"size {size} {path}"] if size is not None else [])
        for path, rc, kvers in images:
            lines += [f"image {rc} {','.join(kvers) or '-'} {path}",
                      f"indexed {'-' if path in without_modules else ','.join(kvers) or '-'} {path}"]
        if sbctl is not None:
            lines += ["sbctl"] + [f"sbctl {line}" for line in sbctl.splitlines()]
        return "\n".join(lines) + "\n"

    def pacman_log(self, text):
        path = os.path.join(self.tmp, "pacman.log")
        with open(path, "w") as f:
            f.write(text)
        self.patch(engine, "PACMAN_LOG", path)

    def checks(self, before=None, notes=(), failures=(), carry=False, **kw):
        responder = types.SimpleNamespace(failures=set(failures), notes=set(notes))
        return engine.system_checks(dict(before or {}), kw.pop("exitstatus", 0), responder, 0, carry=carry, **kw)

    def summary(self, res):
        with open(engine.summary_path(res["log"]), encoding="utf-8") as f:
            return json.load(f)

    def fix_keys(self, res):
        return [f["key"] for f in res["fixes"]]

    def secure_boot_machine(self):
        """Secure Boot on, sbctl installed, one kernel file for sbctl to verify."""
        kernel = self.boot_file("vmlinuz-linux")
        self.kernel("linux", KVER, f'ALL_kver="{kernel}"\nPRESETS=(default)\n')
        self.patch(engine, "secure_boot_on", lambda: True)
        self.patch(engine.shutil, "which", lambda name: f"/usr/bin/{name}")
        return kernel

    # ── Secure Boot

    def test_signed_boot_files_pass(self):
        self.sbctl = f"✓ {self.secure_boot_machine()} is signed\n"
        self.assertIn("подпись Secure Boot в порядке", self.checks()["ok"])

    def test_an_unsigned_kernel_is_a_problem_with_a_fix(self):
        kernel = self.secure_boot_machine()
        self.sbctl = f"✗ {kernel} is not signed\n"
        r = self.checks()
        self.assertTrue(any("не подписан" in p for p in r["problems"]), r["problems"])
        self.assertEqual(r["fixes"][-1]["argv"], ["sudo", "sbctl", "sign", "-s", kernel])

    def test_signatures_that_could_not_be_checked_are_said_out_loud(self):
        # After the run on a machine whose sudo asks for a password, `sudo -n` finds no ticket (it went
        # to the update's own terminal), so sbctl prints nothing: that must not pass as "all clear".
        self.secure_boot_machine()
        r = self.checks()
        self.assertTrue(any("sbctl verify" in w for w in r["warnings"]), r["warnings"])

    def test_signatures_are_read_from_the_updates_own_probe(self):
        kernel = self.secure_boot_machine()
        r = self.checks(probe=engine.parse_probe(self.probe_says(sbctl=f"✓ {kernel} is signed")))
        self.assertIn("подпись Secure Boot в порядке", r["ok"])
        self.assertEqual(r["warnings"], [])
        self.assertEqual(self.probed, [])               # nothing left to look at now

    # ── boot files

    def test_dkms_status_formats(self):
        self.dkms = ("nvidia/615.78, 7.2.11-arch1-1, x86_64: installed\n"
                     "v4l2loopback, 0.13, 7.2.11-arch1-1, x86_64: installed\n"
                     "zfs/2.3: added\n")
        self.assertEqual(engine.dkms_built(), {"nvidia": {"7.2.11-arch1-1"}, "v4l2loopback": {"7.2.11-arch1-1"},
                                               "zfs": set()})

    def test_preset_files(self):
        self.kernel("linux-lts", "6.12.50-1-lts", 'ALL_kver="/boot/vmlinuz-linux-lts"\n'
                    "PRESETS=('default' 'fallback')\n"
                    'default_image="/boot/initramfs-linux-lts.img"\n'
                    'fallback_image="/boot/initramfs-linux-lts-fallback.img"\n')
        self.assertEqual(engine.preset_files("linux-lts"), [
            ("kernel", "/boot/vmlinuz-linux-lts"), ("image", "/boot/initramfs-linux-lts.img"),
            ("image", "/boot/initramfs-linux-lts-fallback.img")])

    def test_other_boot_setup_is_not_a_problem(self):
        self.kernel("linux-aarch64", "6.17.1-1-aarch64")            # no preset: booster/depthcharge/…
        r = self.checks()
        self.assertEqual(r["problems"], [])

    def test_a_readable_image_is_looked_into(self):
        kernel = self.boot_file("vmlinuz-linux")
        self.linux(kernel, self.boot_file("initramfs-linux.img"))
        r = self.checks()
        self.assertEqual(r["problems"], [])
        self.assertIn("ядро и initramfs на месте", r["ok"])
        self.assertEqual(r["verdict"], 0)

    def test_root_only_initramfs_is_not_a_problem(self):
        kernel = self.boot_file("vmlinuz-linux")
        image = self.boot_file("initramfs-linux.img", mode=0o000)
        self.linux(kernel, image)
        if os.access(image, os.R_OK):
            self.skipTest("running as root: every file is readable")
        r = self.checks()
        self.assertEqual(r["problems"], [])
        self.assertIn("ядро и initramfs на месте", r["ok"])

    def test_a_root_only_image_built_for_another_kernel_is_found_by_the_probe(self):
        kernel = self.boot_file("vmlinuz-linux")
        image = self.boot_file("initramfs-linux.img", mode=0o000)
        self.linux(kernel, image)
        if os.access(image, os.R_OK):
            self.skipTest("running as root: every file is readable")
        self.probe = self.probe_says(images=[(image, 0, ["7.2.10-arch1-1"])])    # sudo asks nothing here
        r = self.checks()
        self.assertTrue(any("собран не под ядро" in p and image in p for p in r["problems"]), r["problems"])
        self.assertEqual(self.fix_keys(r), ["initramfs"])
        self.assertEqual(r["fixes"][0]["argv"], ["sudo", "mkinitcpio", "-p", "linux"])

    def test_missing_kernel_file_is_a_problem_with_a_fix(self):
        image = self.boot_file("initramfs-linux.img", mode=0o000)
        self.linux(f"{self.tmp}/gone", image)
        r = self.checks()
        self.assertTrue(any("НЕ перезагружайся" in p and "/gone" in p for p in r["problems"]), r["problems"])
        self.assertEqual([(f["key"], f["argv"], f["label"]) for f in r["fixes"]],
                         [("kernel", ["sudo", "pacman", "-S", "linux"],
                           "переустановить ядро linux (вернёт файл ядра и initramfs)")])
        # the runner keeps the kernel's boot files and checks them after pacman (and reads pacman's log of it)
        self.assertEqual(r["fixes"][0]["args"], ["r:linux", f"g:{engine.PACMAN_LOG}", f"k:{self.tmp}/gone",
                                                 f"i:{KVER}:1:{image}"])

    def test_the_kernel_comes_back_as_it_was_installed(self):
        image = self.boot_file("initramfs-linux.img", mode=0o000)
        self.linux(f"{self.tmp}/gone", image)
        self.after = {"linux": "7.2.11.arch1-1"}
        # pacman's cache has the installed version: that very file, whatever the repository has meanwhile
        os.makedirs(engine.PACMAN_CACHE)
        for name in ("linux-7.2.11.arch1-1-x86_64.pkg.tar.zst", "linux-7.2.11.arch1-1-x86_64.pkg.tar.zst.sig",
                     "linux-7.2.10.arch1-1-x86_64.pkg.tar.zst", "linux-headers-7.2.11.arch1-1-x86_64.pkg.tar.zst"):
            write(os.path.join(engine.PACMAN_CACHE, name), "", 0o644)
        self.newer = {"linux": "7.2.12.arch1-1"}
        r = self.checks(before=dict(self.after))
        self.assertEqual(r["fixes"][0]["argv"], ["sudo", "pacman", "-U", os.path.join(
            engine.PACMAN_CACHE, "linux-7.2.11.arch1-1-x86_64.pkg.tar.zst")])
        # not in the cache: from the repository, unless that would update the kernel alone
        shutil.rmtree(engine.PACMAN_CACHE)
        self.assertEqual(self.checks(before=dict(self.after))["fixes"], [])
        self.newer = {}
        self.assertEqual(self.checks(before=dict(self.after))["fixes"][0]["argv"], ["sudo", "pacman", "-S", "linux"])

    def test_an_empty_image_is_rebuilt(self):
        self.linux(self.boot_file("vmlinuz-linux"), self.boot_file("initramfs-linux.img", data=b""))
        r = self.checks()
        self.assertEqual(r["verdict"], 2)
        self.assertEqual(self.fix_keys(r), ["initramfs"])

    def test_failed_mkinitcpio_in_the_output_is_rebuilt(self):
        self.linux(self.boot_file("vmlinuz-linux"), self.boot_file("initramfs-linux.img"))
        r = self.checks(failures={"Initcpio image generation FAILED"})
        self.assertIn("mkinitcpio не собрал initramfs: «Initcpio image generation FAILED» — НЕ перезагружайся "
                      "(сначала: sudo mkinitcpio -P)", r["problems"])
        self.assertEqual(self.fix_keys(r), ["initramfs"])
        # what mkinitcpio says when it went on after errors and wrote the image all the same
        for said in ("errors were encountered during the build", "No modules were added to the image"):
            r = self.checks(failures={said})
            self.assertEqual(r["verdict"], 2, said)
            self.assertTrue(any(said in p and "НЕ перезагружайся" in p for p in r["problems"]), r["problems"])
            self.assertEqual(self.fix_keys(r), ["initramfs"])

    def test_the_chromebook_that_did_not_boot(self):
        # 2026-11-02: the disk filled up during the update. depmod could not write the new kernel's module list,
        # mkinitcpio then found no modules and wrote an initramfs without any; pacman only said "command failed".
        # The look into the image (as root, after the update) saw the kernel's folder and called it fine. The
        # next update, in the same boot, said "reboot when convenient"; the machine did not boot.
        self.patch(engine, "running_kernel", lambda: "7.2.10-arch1-1")
        self.patch(fixes.space, "free", lambda path="/": 300 * 2 ** 20)
        image = self.boot_file("initramfs-linux.img", modules=False)
        self.linux(self.boot_file("vmlinuz-linux"), image, index=False)
        self.after = {"linux": "7.2.14.arch1-1"}
        failures = {"No space left on device", "error: command failed to execute correctly", "depmod: FATAL",
                    "No modules were added to the image", "errors were encountered during the build"}
        self.new_run()
        first = self.checks(before={"linux": "7.2.11.arch1-1"}, failures=failures, carry=True)
        self.assertEqual(first["verdict"], 2)
        self.assertIn(engine.DISK_FULL, first["problems"])
        kinds = [i["kind"] for i in first["boot"]]
        self.assertIn("depmod", kinds)
        self.assertIn("initcpio", kinds)
        self.assertTrue(any(i["kind"] == "image" and "нет модулей ядра" in i["text"] for i in first["boot"]))
        self.assertEqual(kinds.count("depmod"), 1)          # the module list missing says what depmod failed on
        self.assertEqual(self.fix_keys(first), ["space", "depmod", "initramfs"])
        self.assertEqual(first["fixes"][1]["argv"], ["sudo", "depmod", KVER])
        self.assertFalse(any(o.startswith("ядро и initramfs") for o in first["ok"]), first["ok"])
        self.assertFalse(any("перезагрузись" in n for n in first["notes"]), first["notes"])
        self.assertTrue(any("только когда проблемы выше будут исправлены" in n for n in first["notes"]))
        # opened again and updated again, in the same boot: nothing new to install, still red
        self.new_run()
        self.after = {"linux": "7.2.14.arch1-1"}
        second = self.checks(before=dict(self.after), carry=True)
        self.assertEqual(second["verdict"], 2)
        self.assertFalse(any("перезагрузись" in n for n in second["notes"]), second["notes"])
        self.assertEqual(engine.unresolved()["log"], second["log"])
        # depmod and mkinitcpio -P went through (F): the next look finds nothing more
        write(engine.module_index(KVER), "index", 0o644)
        os.remove(image + ".nomods")
        self.assertEqual(engine.recheck_boot(second["log"]), [])
        self.assertTrue(engine.mark_resolved(second["log"]))
        self.assertIsNone(engine.unresolved())

    def test_a_root_only_image_without_modules_is_found_by_the_probe(self):
        kernel, image = self.closed_boot("vmlinuz-linux", "initramfs-linux.img")
        self.linux(kernel, image)
        probe = self.probe_says(sizes=[(kernel, 64), (image, 64)], images=[(image, 0, [KVER])],
                                without_modules=[image])
        r = self.checks(probe=engine.parse_probe(probe))
        self.assertTrue(any(f"в {image} нет модулей ядра" in p for p in r["problems"]), r["problems"])
        self.assertEqual(self.fix_keys(r), ["initramfs"])
        # a kernel without loadable modules boots without them: nothing to miss there
        os.remove(os.path.join(engine.MODULES_DIR, KVER, "modules.order"))
        self.assertEqual(self.checks(probe=engine.parse_probe(probe))["problems"], [])

    def test_depmod_failing_on_lists_already_there_is_kept_until_they_are_written_again(self):
        self.linux(self.boot_file("vmlinuz-linux"), self.boot_file("initramfs-linux.img"))
        index = engine.module_index(KVER)
        os.utime(index, (1, 1))                           # from before the update
        self.new_run()
        first = self.checks(failures={"depmod: FATAL"}, carry=True)
        self.assertEqual(self.fix_keys(first), ["depmod", "initramfs"])
        self.assertTrue(any("depmod: FATAL" in p for p in first["problems"]), first["problems"])
        self.new_run()
        second = self.checks(carry=True)
        self.assertTrue(any(p.startswith("не исправлено после обновления") and "depmod" in p
                            for p in second["problems"]), second["problems"])
        os.utime(index)                                   # sudo depmod went through
        self.new_run()
        self.assertEqual(self.checks(carry=True)["problems"], [])

    def test_a_full_disk_is_a_problem(self):
        self.patch(fixes.space, "free", lambda path="/": 300 * 2 ** 20)
        r = self.checks(failures={"No space left on device"})
        self.assertEqual((r["verdict"], r["problems"]), (2, [engine.DISK_FULL]))
        self.assertEqual(self.fix_keys(r), ["space"])          # F frees room first; the update is to run again
        self.patch(fixes.space, "free", lambda path="/": 50 * 2 ** 30)
        self.assertEqual(self.fix_keys(self.checks(failures={"No space left on device"})), [])   # full elsewhere

    # What pacman 7.1 printed when the disk ran full while it put a package's files in place (btrfs, the snapshots
    # holding the old files; the end of the real output, in that order): one line per file, the errno nowhere.
    NOSPACE_FILES = ("101 015 084 029 012 003 078 096 065 002 045 028 148 137 021 132 116 008 034 047 064 140 013 "
                     "001 136 048 017 014 126 062 026 055 007 023 099 043 145 110 133 079 037 019 031 081 049 059 "
                     "113 060 150 039 104").split()
    NOSPACE = ("(1/1) upgrading bigpkg                             [###################---]  89%\r(1/1) upgrading "
               "bigpkg                             [######################] 100%\r\r\nwarning: directory permissions "
               "differ on /usr/\r\nfilesystem: 755  package: 777\r\n"
               + "".join(f"error: could not extract /usr/share/bigpkg/data-{n}.bin (Write failed)\r\n"
                         for n in NOSPACE_FILES)
               + "error: problem occurred while upgrading bigpkg\r\nerror: could not commit transaction\r\nerror: "
               "failed to commit transaction (transaction aborted)\r\nErrors occurred, no packages were upgraded.\r\n"
               "\x1b[?25h\x1b]3008;end=570edd3d878646d68eea34e552e23ee8\x1b\\")
    # and when a write failed otherwise (a file size limit here): a warning, pacman ends with 0, the file is cut short
    CUT_SHORT = ("installing bigpkg...\nwarning: warning given when extracting /usr/share/bigpkg/data-080.bin (Write "
                 "failed)\nwarning: warning given when extracting /usr/share/bigpkg/data-098.bin (Write failed)\n")

    @staticmethod
    def fed(text, chunk=4096):
        """A responder fed the output the way pump() reads the pty."""
        r = engine.Responder(child=None, stop_on_news=True, manual=False)
        data = text.encode()
        for i in range(0, len(data), chunk):
            r.feed(data[i:i + chunk])
        return r

    def test_a_disk_that_ran_full_while_pacman_wrote_the_files(self):
        could_not = engine.UNWRITTEN["could not extract"]
        for chunk in (4096, 61, 7):                     # lines cut across reads too
            r = self.fed(self.NOSPACE, chunk)
            self.assertEqual(r.failures, {could_not}, chunk)            # one marker, however many lines
            self.assertEqual(r.unfinished, ["bigpkg"], chunk)           # never a name cut off by a read
        files = r.unwritten[could_not]
        self.assertEqual((files[0], len(files)), ("/usr/share/bigpkg/data-101.bin", 20))
        # / left with next to no room: the disk ran full, F frees room first; the package it was putting in place
        # stays registered (as the new version), half written: updating again leaves it so, the reinstall mends it
        # (pacman 7.1; the repository has that version, no file of it is left: from the repository)
        self.after, self.sync = {"bigpkg": "2-1"}, {"bigpkg": "2-1"}
        self.patch(engine, "free_mib", lambda path="/": 3)
        self.patch(fixes.space, "free", lambda path="/": 3 * 2 ** 20)
        res = engine.system_checks({}, 1, r, 0, carry=False)
        mend = ("пакет bigpkg записан не целиком — когда освободишь место, поставь заново: sudo pacman -Sdd --dbonly "
                "bigpkg && sudo pacman -S bigpkg")
        self.assertEqual(res["problems"], ["arch-update завершился с кодом 1", engine.DISK_FULL, mend])
        self.assertEqual(res["unfinished"], ["bigpkg"])
        self.assertEqual(self.fix_keys(res), ["space"])
        self.assertNotIn("No space left on device", engine.DISK_FULL)   # it may come from either now
        # the output said "No space left on device" too (a hook): the same, once
        r.failures.add("No space left on device")
        again = engine.system_checks({}, 1, r, 0, carry=False)["problems"]
        self.assertEqual((again.count(engine.DISK_FULL), again.count(mend)), (1, 1))
        # room on /: another file system ran full (pacman puts the microcode into /boot), not this one
        self.patch(engine, "free_mib", lambda path="/": 50 * 1024)
        self.patch(fixes.space, "free", lambda path="/": 50 * 2 ** 30)
        res = engine.system_checks({}, 1, self.fed(self.NOSPACE), 0, carry=False)
        self.assertNotIn(engine.DISK_FULL, res["problems"])
        self.assertEqual(res["problems"][1:], ["pacman не смог записать часть файлов (например, "
                                               "/usr/share/bigpkg/data-101.bin): там кончилось место — освободи его "
                                               "(df -h покажет, где его мало)", mend])
        self.assertEqual(res["fixes"], [])
        self.assertFalse(any("Write failed" in p for p in res["problems"][2:]), res["problems"])
        # no word of which package: what to do all the same
        r = self.fed(self.NOSPACE.replace("error: problem occurred while upgrading bigpkg\r\n", ""))
        self.assertTrue(engine.system_checks({}, 1, r, 0, carry=False)["problems"][1].endswith(
            "освободи его (df -h покажет, где его мало), потом обнови ещё раз"))

    def test_a_write_that_failed_otherwise_is_no_full_disk(self):
        r = self.fed(self.CUT_SHORT)
        cut = engine.UNWRITTEN["warning given when extracting"]
        self.assertEqual(r.failures, {cut})
        self.patch(engine, "free_mib", lambda path="/": 3)              # even with / nearly full: pacman went on
        res = engine.system_checks({}, 0, r, 0, carry=False)
        self.assertEqual(res["problems"], ["pacman записал часть файлов не целиком (например, "
                                           "/usr/share/bigpkg/data-080.bin): ошибка записи на диск — проверь диск, "
                                           "потом поставь эти пакеты заново"])
        self.owners["/usr/share/bigpkg/data-080.bin"] = self.owners["/usr/share/bigpkg/data-098.bin"] = "bigpkg"
        self.after, self.sync = {"bigpkg": "2-1"}, {"bigpkg": "2-1"}
        res = engine.system_checks({}, 0, r, 0, carry=False)           # its files are its own: a plain reinstall
        self.assertEqual(res["problems"], ["pacman записал часть файлов не целиком (например, "
                                           "/usr/share/bigpkg/data-080.bin): ошибка записи на диск — проверь диск",
                                           "пакет bigpkg записан не целиком — поставь заново: sudo pacman -S bigpkg"])
        self.assertEqual(res["unfinished"], ["bigpkg"])                # looked at again by every later update

    # What pacman 7.1 printed when / ran out of inodes (or btrfs out of metadata) while it put growpkg in place: it
    # could not create files, then not write the package's database entry (the end of the real output, shortened).
    CANT_CREATE = ("upgrading growpkg...\r\n"
                   + "".join(f"error: could not extract /usr/share/growpkg/f-{n:04d}.bin (Can't create "
                             f"'/usr/share/growpkg/f-{n:04d}.bin')\r\n" for n in range(1201, 1260))
                   + "error: problem occurred while upgrading growpkg\r\nerror: could not open file "
                   "/var/lib/pacman/local/growpkg-2-1/desc: No space left on device\r\nerror: could not update "
                   "database entry growpkg-2-1\r\nerror: could not commit transaction\r\nerror: failed to commit "
                   "transaction (transaction aborted)\r\nErrors occurred, no packages were upgraded.\r\n")

    def test_a_package_whose_files_a_full_disk_did_not_let_be_created(self):
        """rvE-2: no "Write failed" here, so no package was named, and the reinstall the engine gave fails on an entry
        pacman cannot read ("invalid or corrupted package"): it is taken out first (pacman -Rdd --dbonly), then the
        two steps (verified on pacman 7.1, ext4 out of inodes)."""
        self.after, self.sync = {"growpkg": "2-1"}, {"growpkg": "2-1"}
        res = engine.system_checks({}, 1, self.fed(self.CANT_CREATE), 0, carry=False)
        mend = ("пакет growpkg записан не целиком — когда освободишь место, поставь заново: sudo pacman -Rdd --dbonly "
                "growpkg && sudo pacman -Sdd --dbonly growpkg && sudo pacman -S growpkg")
        self.assertEqual(res["problems"], ["arch-update завершился с кодом 1", engine.DISK_FULL, mend])
        self.assertEqual((res["unfinished"], self.summary(res)["unfinished"]), (["growpkg"], ["growpkg"]))
        for chunk in (4096, 61, 7):                     # the names whole, however the reads cut the lines
            r = self.fed(self.CANT_CREATE, chunk)
            self.assertEqual((r.unfinished, r.unwritten_entries), (["growpkg"], ["growpkg"]), chunk)
        # a database entry pacman could not write is a package it did not finish, whatever it said before
        r = self.fed("error: could not update database entry lib32-foo-bar-1:2.3-4\r\n")
        self.assertEqual(r.unwritten_entries, ["lib32-foo-bar"])
        self.after = {"lib32-foo-bar": "1:2.3-4"}
        self.assertEqual(engine.system_checks({}, 1, r, 0, carry=False)["unfinished"], ["lib32-foo-bar"])

    def test_the_reinstall_is_made_of_the_installed_versions_package_files(self):
        """rvE-4: the reinstall took the packages from the repositories: an AUR package (yay builds them, sudo pacman
        -U puts them in place) is not there ("target not found"), a list with one fails as a whole, and a repository
        a version further makes a partial upgrade of it. Now: the installed version's file (pacman's cache keeps it,
        yay and paru keep what they built), else the repository at that version, else that version with the whole
        update, else the AUR helper (it passes --dbonly on to pacman), one command for each way (all verified on
        pacman 7.1, yay 13, paru 2); -dd, so that the --dbonly step writes no dependency without its files."""
        home = os.path.expanduser("~")
        self.env(XDG_CACHE_HOME=os.path.join(home, f"c-{os.path.basename(self.tmp)}"))
        self.addCleanup(shutil.rmtree, os.environ["XDG_CACHE_HOME"], True)
        self.after = {"wine": "11.2-1", "yay-bin": "13.1.0-1", "foo": "1-1", "linux-firmware": "20261101-1",
                      "brave-bin": "1.2-1"}
        self.sync = {"wine": "11.3-1", "foo": "1-1", "linux-firmware": "20261201-1"}
        self.foreign = ["yay-bin", "brave-bin"]
        os.makedirs(engine.PACMAN_CACHE)
        wine = os.path.join(engine.PACMAN_CACHE, "wine-11.2-1-x86_64.pkg.tar.zst")
        for name in ("wine-11.2-1-x86_64.pkg.tar.zst", "wine-11.2-1-x86_64.pkg.tar.zst.sig",
                     "wine-11.1-1-x86_64.pkg.tar.zst"):
            write(os.path.join(engine.PACMAN_CACHE, name), "", 0o644)
        built = os.path.join(os.environ["XDG_CACHE_HOME"], "yay", "yay-bin")
        os.makedirs(built)
        for name in ("yay-bin-13.1.0-1-x86_64.pkg.tar.zst", "yay-bin-debug-13.1.0-1-x86_64.pkg.tar.zst",
                     "yay_13.1.0_x86_64.tar.gz"):
            write(os.path.join(built, name), "", 0o644)
        r = self.fed("".join(f"error: problem occurred while upgrading {p}\n" for p in
                             ("wine", "yay-bin", "foo", "linux-firmware", "brave-bin"))
                     + "error: could not update database entry foo-1-1\n")
        res = engine.system_checks({}, 1, r, 0, carry=False)
        c = f"~/c-{os.path.basename(self.tmp)}/yay/yay-bin/yay-bin-13.1.0-1-x86_64.pkg.tar.zst"
        self.assertEqual(res["problems"][1:], [
            f"пакеты wine, yay-bin записаны не целиком — поставь заново: sudo pacman -Udd --dbonly {wine} {c} && "
            f"sudo pacman -U {wine} {c}",
            "пакет foo записан не целиком — поставь заново: sudo pacman -Rdd --dbonly foo && sudo pacman -Sdd "
            "--dbonly foo && sudo pacman -S foo",
            "пакет linux-firmware записан не целиком — поставь заново: sudo pacman -Sdd --dbonly linux-firmware && "
            "sudo pacman -Syu linux-firmware",
            "пакет brave-bin записан не целиком — поставь заново: yay -Sdd --dbonly brave-bin && yay -S brave-bin"])
        self.assertTrue(all(engine.REINSTALL in p for p in res["problems"][1:]))
        self.assertEqual(res["unfinished"], ["wine", "yay-bin", "foo", "linux-firmware", "brave-bin"])
        # a write error that cut files short (pacman went on, its database whole): the plain reinstall, paru's way
        write(os.path.join(self.tmp, "config", "arch-update", "arch-update.conf"), "AURHelper=paru\n", 0o644)
        self.sync["bar"] = self.after["bar"] = "3-1"
        self.assertEqual(engine.reinstall_commands(["brave-bin", "foo", "bar", "not-installed"], dbonly=False),
                         [(["foo", "bar"], "sudo pacman -S foo bar"), (["brave-bin"], "paru -S brave-bin")])
        # one pacman could not even register (no entry made): the repository's, with the whole update
        self.sync["fresh"] = "1-1"
        self.assertEqual(engine.reinstall_commands(["fresh"]), [(["fresh"], "sudo pacman -Sdd --dbonly fresh && "
                                                                            "sudo pacman -Syu fresh")])

    def test_a_half_written_package_is_looked_at_again_until_it_is_whole(self):
        """rvE-1, rvC-2: the package pacman left half written was named by that update only. Updating again (what the
        full disk's text and F's said) leaves it so: pacman has nothing to do for it, the update was green, the menu
        stopped warning, the package stayed broken (the Chromebook's wine had 2410 files missing). Every later update
        now looks at it again with pacman (it only reads), from whatever boot, past an update that did not start: red
        with the reinstall, naming the update it came from, until pacman finds it whole."""
        self.after, self.sync = {"bigpkg": "2-1", "other": "1-1"}, {"bigpkg": "2-1"}
        os.makedirs(engine.PACMAN_CACHE)
        cached = os.path.join(engine.PACMAN_CACHE, "bigpkg-2-1-any.pkg.tar.zst")
        write(cached, "", 0o644)
        mend = f"поставь заново: sudo pacman -Udd --dbonly {cached} && sudo pacman -U {cached}"
        self.patch(engine, "free_mib", lambda path="/": 3)
        self.new_run()
        first = engine.system_checks({}, 1, self.fed(self.NOSPACE), 0, carry=True)
        self.assertIn(f"пакет bigpkg записан не целиком — когда освободишь место, {mend}", first["problems"])
        self.assertEqual(self.summary(first)["unfinished"], ["bigpkg"])
        when = engine._when(self.summary(first)["began"])
        saved = engine.read_json(engine.summary_path(first["log"]))         # rebooted since
        engine.write_json(engine.summary_path(first["log"]), dict(saved, boot_id="an-earlier-boot"))
        self.new_run()
        engine.not_started("обновление отменено — система не менялась", 1)    # one that did not start: passed over
        # room made, then "update again": pacman has nothing to do for it, and its file list is still lost
        self.patch(engine, "free_mib", lambda path="/": 50 * 1024)
        self.looks = {("-Qk", "bigpkg"): "bigpkg: 0 total files, 0 missing files\n",
                      ("-Qkk", "bigpkg"): "warning: bigpkg: /usr/share/bigpkg/data-101.bin (SHA256 checksum "
                                          "mismatch)\nbigpkg: 103 total files, 17 altered files\n"}
        again = f"не исправлено после обновления в {when}: пакет bigpkg записан не целиком — {mend}"
        self.new_run()
        second = self.checks(before={"other": "1-0"}, carry=True)
        self.assertEqual((second["verdict"], second["problems"], second["unfinished"]), (2, [again], ["bigpkg"]))
        self.assertEqual(engine.unresolved()["log"], second["log"])         # the menu goes on warning
        # only the --dbonly step was done: the file list is back, the files are still zeros at their full size
        self.looks[("-Qk", "bigpkg")] = "bigpkg: 103 total files, 0 missing files\n"
        self.new_run()
        third = self.checks(carry=True)
        self.assertEqual((third["problems"], third["unfinished"]), ([again], ["bigpkg"]))   # when it came from
        # put back whole
        self.looks[("-Qkk", "bigpkg")] = "bigpkg: 103 total files, 0 altered files\n"
        self.new_run()
        fourth = self.checks(carry=True)
        self.assertEqual((fourth["verdict"], fourth["problems"], fourth["unfinished"]), (0, [], []))
        self.assertIn("пакет bigpkg снова цел", fourth["ok"])
        self.assertIsNone(engine.unresolved())
        self.looks.clear()
        self.new_run()
        fifth = self.checks(carry=True)                 # nothing left to look at: pacman is not asked
        self.assertEqual((fifth["problems"], fifth["unfinished"]), ([], []))
        self.assertNotIn("пакет bigpkg снова цел", fifth["ok"])

    def test_what_pacman_says_of_a_sound_machine_is_no_half_written_package(self):
        """What pacman -Qk / -Qkk said of a stock Arch (179 packages, as a user) where nothing went wrong, and what a
        full disk leaves (pacman 7.1): only a lost file list, a missing file, or a file of another size or checksum
        counts; what a user may not read, a changed configuration file, permissions and times, and -Qkk's missing
        folders that NoExtract emptied do not. A package without files has none to lose; one removed is let go."""
        self.after = {"sudo": "1.9.17-1", "x": "2-1", "base": "3-3"}
        sound = ("warning: sudo: /etc/sudoers (failed to calculate SHA256 checksum)\n"
                 "backup file: sudo: /etc/pam.d/sudo (SHA256 checksum mismatch)\n"
                 "backup file: sudo: /etc/pam.d/sudo (Size mismatch)\n"
                 "warning: sudo: /usr/share/doc (No such file or directory)\n"
                 "warning: sudo: /boot/x (Permission denied)\n"
                 "warning: sudo: /var/db/sudo (Permissions mismatch)\nwarning: sudo: /usr/bin/sudo (GID mismatch)\n"
                 "warning: sudo: /etc/mtab (Modification time mismatch)\nsudo: 244 total files, 6 altered files\n")
        self.looks = {("-Qk", "sudo"): "warning: sudo: /boot/x (Permission denied)\nsudo: 244 total files, 1 missing "
                                       "file\n", ("-Qkk", "sudo"): sound,
                      ("-Qk", "base"): "base: 0 total files, 0 missing files\n",
                      ("-Qkk", "base"): "base: 0 total files, 0 altered files\n"}
        cases = {   # x: what -Qk said, what -Qkk said → whole, entry
            "file list lost": ("x: 0 total files, 0 missing files\n", "x: 12 total files, 3 altered files\n",
                               False, True),
            "no mtree to tell": ("x: 0 total files, 0 missing files\n", "x: no mtree file\n", False, True),
            "missing": ("warning: x: /usr/share/x/a (No such file or directory)\nx: 12 total files, 1 missing file\n",
                        "x: 12 total files, 0 altered files\n", False, True),
            "zeros": ("x: 12 total files, 0 missing files\n", "warning: x: /usr/share/x/a (SHA256 checksum mismatch)"
                      "\nx: 12 total files, 1 altered file\n", False, True),
            "cut": ("x: 12 total files, 0 missing files\n", "warning: x: /usr/share/x/a (Size mismatch)\nx: 12 total "
                    "files, 1 altered file\n", False, True),
            "entry": ("error: could not open file /var/lib/pacman/local/x-2-1/files: No such file or directory\n"
                      "x: 0 total files, 0 missing files\n", "error: could not open file /var/lib/pacman/local/x-2-1/"
                      "files: No such file or directory\nx: 203 total files, 131 altered files\n", False, False),
            "no answer": ("", "", False, True),
            "whole": ("x: 12 total files, 0 missing files\n", "x: 12 total files, 0 altered files\n", True, True)}
        # the update after one that left them half written: green, said whole again; one removed is let go
        self.new_run()
        engine.save_summary({"log": engine.LOG.path, "problems": [], "unfinished": ["sudo", "base", "removed"]})
        self.new_run()
        res = self.checks(carry=True)
        self.assertIn("пакеты sudo, base снова целы", res["ok"])
        self.assertEqual((res["problems"], res["unfinished"]), ([], []))
        for case, (quick, full, whole, entry) in cases.items():
            self.looks[("-Qk", "x")], self.looks[("-Qkk", "x")] = quick, full
            self.assertEqual(engine.package_state("x"), {"whole": whole, "entry": entry}, case)
        self.assertEqual(engine.package_state("sudo"), {"whole": True, "entry": True})
        self.assertEqual(engine.package_state("base"), {"whole": True, "entry": True})
        self.assertIsNone(engine.package_state("removed"))             # "error: package 'removed' was not found"
        # an entry pacman cannot read: taken out first in the reinstall
        self.looks[("-Qk", "x")], self.looks[("-Qkk", "x")] = cases["entry"][:2]
        self.sync = {"x": "2-1"}
        self.new_run()
        engine.save_summary({"log": engine.LOG.path, "problems": [], "unfinished": ["x"]})
        self.new_run()
        self.assertEqual(self.checks(carry=True)["problems"], [
            "не исправлено после обновления в 01.01 00:00: пакет x записан не целиком — поставь заново: sudo pacman "
            "-Rdd --dbonly x && sudo pacman -Sdd --dbonly x && sudo pacman -S x"])

    def test_a_failed_update_on_a_full_disk_says_so(self):
        self.patch(fixes.space, "free", lambda path="/": 3 * 2 ** 20)
        self.patch(engine, "free_mib", lambda path="/": 3)
        r = self.checks(exitstatus=5)                   # it failed, and / has next to no room: whatever it said
        self.assertEqual((r["problems"], self.fix_keys(r)), (["arch-update завершился с кодом 5", engine.DISK_FULL],
                                                             ["space"]))
        self.assertEqual(self.checks()["problems"], [])                 # it went through: not this check's business
        self.assertEqual(self.checks(exitstatus=11)["problems"], [])    # a service did not restart, the rest was done
        self.patch(engine, "free_mib", lambda path="/": None)           # no telling
        self.assertEqual(self.checks(exitstatus=5)["problems"], ["arch-update завершился с кодом 5"])

    def test_a_full_disk_as_the_previous_version_said_it(self):
        """A summary of 6201a1e's still gets F's space fix: it says the full disk in other words."""
        self.patch(fixes.space, "free", lambda path="/": 300 * 2 ** 20)
        self.new_run()
        r = self.checks(failures={"No space left on device"})
        path = engine.summary_path(r["log"])
        saved = engine.read_json(path)
        engine.write_json(path, dict(saved, problems=[engine.DISK_FULL_OLD]))          # as 6201a1e wrote it
        bad = engine.unresolved()
        self.assertEqual(bad["problems"], [engine.DISK_FULL])
        self.assertEqual(self.fix_keys(bad), ["space"])
        engine._update_summary(r["log"], lambda d: None)                # written again: in this version's words
        self.assertEqual(engine.read_json(path)["problems"], [engine.DISK_FULL])
        old = engine.normal_summary({"problems": [engine.DISK_FULL_OLD, "в выводе: «No space left on device»"]})
        self.assertEqual(old["problems"], [engine.DISK_FULL, "в выводе: «No space left on device»"])

    def test_a_full_disk_is_said_as_it_is_true_wherever_it_is_said(self):
        """rvE-5: a failed update on a / with next to no room got the full disk's text, "часть файлов не записалась",
        where pacman wrote everything it began (a file conflict, a keyring). Said now as it is true there, after a
        full disk during the update and after F made room; it still ends with what the UI knows it by, "обнови ещё
        раз". Summaries of the version on the machines (8f4397c) say it in their words: read as this one's."""
        self.patch(engine, "free_mib", lambda path="/": 40)
        self.patch(fixes.space, "free", lambda path="/": 40 * 2 ** 20)
        r = self.checks(exitstatus=5)
        self.assertEqual((r["problems"], self.fix_keys(r)), (["arch-update завершился с кодом 5", engine.DISK_FULL],
                                                             ["space"]))
        self.assertNotIn("не записал", engine.DISK_FULL)
        self.assertNotIn("кончилось", engine.DISK_FULL)
        self.assertTrue(engine.DISK_FULL.endswith("обнови ещё раз"))
        live = ("на диске кончилось место («No space left on device») — часть файлов не записалась: освободи место "
                "(например: sudo pacman -Sc) и обнови ещё раз")
        self.assertEqual(engine.normal_summary({"problems": [live]})["problems"], [engine.DISK_FULL])

    def test_lines_after_the_update_reach_a_journal_a_full_disk_cut_off(self):
        """rvC-2: on the Chromebook /home is on the full disk too: the update's journal stopped writing, and what F did
        later (its lines, ИСПРАВЛЕНО for a journal without a summary) was lost with it. Once there is room, they go
        into the file directly, each on a line of its own."""
        self.new_run()
        engine.LOG.event("СТАРТ", "arch-update")
        engine.LOG.txt.write("upgrading bigpkg...")                     # cut off in the middle of a line
        engine.LOG.txt.flush()
        engine.LOG.broken = True                                        # a write failed: logging stopped
        engine.LOG.event("ПАКЕТЫ", "lost: the disk was full then")
        engine.journal_event(engine.LOG.path, "ИСПРАВЛЕНИЕ", "по клавише F: освободить место — исправлено")
        self.assertTrue(engine.mark_resolved(engine.LOG.path))           # no summary: the journal says it
        with open(engine.LOG.path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("upgrading bigpkg...\n[", text)
        self.assertIn("ИСПРАВЛЕНИЕ] по клавише F: освободить место — исправлено\n", text)
        self.assertTrue(engine.RESOLVED_LINE.search(text))
        self.assertNotIn("lost:", text)

    def test_a_summary_a_full_disk_kept_back_is_written_once_there_is_room(self):
        """rvC-2: with the state folder on the full disk (the Chromebook), the summary of the update that ran out of
        room was never written: what it said (the packages left half written) reached no later update, and F's
        space_freed found no summary to change. It is kept, and written at the first chance there is room."""
        self.after, self.sync = {"bigpkg": "2-1"}, {"bigpkg": "2-1"}
        self.patch(engine, "free_mib", lambda path="/": 3)
        self.patch(fixes.space, "free", lambda path="/": 3 * 2 ** 20)
        self.new_run()
        real = engine.write_json

        def full(path, data):
            raise OSError(28, "No space left on device")
        engine.write_json = full
        try:
            first = engine.system_checks({}, 1, self.fed(self.NOSPACE), 0, carry=True)
            self.assertIsNone(engine.space_freed(first["log"]))       # still no room: nothing written
        finally:
            engine.write_json = real
        self.assertFalse(os.path.exists(engine.summary_path(first["log"])))
        self.patch(fixes.space, "free", lambda path="/": 50 * 2 ** 30)
        data = engine.space_freed(first["log"])                         # F made room: written, then changed
        self.assertTrue(os.path.exists(engine.summary_path(first["log"])))
        self.assertEqual((data["unfinished"], self.summary(first)["unfinished"]), (["bigpkg"], ["bigpkg"]))
        self.assertTrue(any(o.startswith("место освобождено") for o in data["ok"]))
        self.looks = {("-Qk", "bigpkg"): "bigpkg: 0 total files, 0 missing files\n",
                      ("-Qkk", "bigpkg"): "bigpkg: 103 total files, 9 altered files\n"}
        self.patch(engine, "free_mib", lambda path="/": 50 * 1024)
        self.new_run()
        self.assertEqual(self.checks(carry=True)["unfinished"], ["bigpkg"])     # the next update looks at it again

    def test_a_summary_a_full_disk_did_not_let_be_written_still_warns(self):
        self.linux(self.boot_file("vmlinuz-linux"), self.boot_file("initramfs-linux.img", data=b""))
        self.new_run()

        def full(path, data):
            raise OSError(28, "No space left on device")
        self.patch(engine, "write_json", full)
        r = self.checks(failures={"No space left on device"})
        self.assertFalse(os.path.exists(engine.summary_path(r["log"])))
        bad = engine.unresolved()
        self.assertEqual(bad["log"], r["log"])
        self.assertIn(engine.DISK_FULL, bad["problems"])
        self.assertTrue(any("пустой" in p for p in bad["problems"]), bad["problems"])

    def test_after_a_fix_that_failed_nothing_found_before_is_dropped(self):
        kernel, image = self.closed_boot("vmlinuz-linux", "initramfs-linux.img")
        self.linux(kernel, image)
        r = self.checks(failures={"errors were encountered during the build"})
        self.assertEqual(self.fix_keys(r), ["initramfs"])
        # mkinitcpio -P failed again (exit 1); the look right after it finds the image whole
        out = os.path.join(self.tmp, "probe.out")
        write(out, self.probe_says(sizes=[(kernel, 64), (image, 64)], images=[(image, 0, [KVER])]), 0o600)
        left = engine.recheck_boot(r["log"], probe=out, failed=True)
        self.assertTrue(any("errors were encountered" in p for p in left), left)
        self.assertFalse(engine.mark_resolved(r["log"]))
        self.assertEqual(engine.unresolved()["log"], r["log"])
        self.assertEqual([f["key"] for f in self.summary(r)["fixes"]], ["initramfs"])
        # it went through the second time
        self.assertEqual(engine.recheck_boot(r["log"], probe=out), [])
        self.assertTrue(engine.mark_resolved(r["log"]))

    def test_after_a_fix_that_failed_what_the_look_sees_exactly_counts(self):
        """flow-F8: depmod went through, the initramfs fix after it was put back. The module list is there now: not
        said to be missing any more, and depmod is not offered again. The image stays (cautious after a failed
        mkinitcpio, though the look finds it whole now)."""
        image = self.boot_file("initramfs-linux.img", modules=False)
        self.linux(self.boot_file("vmlinuz-linux"), image, index=False)
        r = self.checks()
        self.assertEqual(sorted(i["kind"] for i in r["boot"]), ["depmod", "image"])
        self.assertEqual(self.fix_keys(r), ["depmod", "initramfs"])
        write(engine.module_index(KVER), "index", 0o644)               # depmod: done and checked
        os.remove(image + ".nomods")                                    # whole, as far as the look can tell
        left = engine.recheck_boot(r["log"], failed=True)
        self.assertFalse(any("нет списка модулей" in t for t in left), left)
        self.assertTrue(any(f"в {image} нет модулей ядра" in t for t in left), left)
        self.assertEqual([f["key"] for f in self.summary(r)["fixes"]], ["initramfs"])
        self.assertEqual(engine.recheck_boot(r["log"]), [])             # a fix that went through: the look counts

    def test_after_a_fix_that_failed_a_mounted_boot_and_a_built_module_count(self):
        self.patch(engine, "unmounted_boot", lambda: ["/boot"])
        self.kernel("linux", KVER)
        self.dkms = "nvidia/615.78: added\n"
        r = self.checks()
        self.assertEqual(sorted(i["kind"] for i in r["boot"]), ["dkms", "unmounted"])
        self.patch(engine, "unmounted_boot", lambda: [])
        self.dkms = f"nvidia/615.78, {KVER}, x86_64: installed\n"
        self.assertEqual(engine.recheck_boot(r["log"], failed=True), [])

    def test_after_a_fix_that_failed_a_signature_is_still_not_trusted(self):
        kernel = self.secure_boot_machine()
        self.sbctl = f"✗ {kernel} is not signed\n"
        r = self.checks()
        self.assertEqual([i["kind"] for i in r["boot"]], ["unsigned"])
        self.sbctl = f"✓ {kernel} is signed\n"
        self.assertEqual(len(engine.recheck_boot(r["log"], failed=True)), 1)
        self.assertEqual(engine.recheck_boot(r["log"]), [])

    def test_a_kernel_reinstalled_whose_mkinitcpio_said_errors(self):
        """mkinitcpio-F4: F put the kernel file back (pacman -U, from the cache); its mkinitcpio hook said "errors
        were encountered" and pacman "command failed", and the fix rightly stayed. The file is there: not called
        missing any more; mkinitcpio's error is the problem now, as after an update."""
        kernel = os.path.join(self.tmp, "vmlinuz-linux")
        self.linux(kernel, self.boot_file("initramfs-linux.img"))      # the kernel file is gone
        r = self.checks()
        self.assertEqual([(i["kind"], i["how"]) for i in r["boot"]], [("kernel", "missing")])
        self.boot_file("vmlinuz-linux")                                 # back, 64 bytes
        seen = {"error: command failed to execute correctly", "errors were encountered during the build"}
        left = engine.recheck_boot(r["log"], failed=True, markers=seen)
        said = engine.initcpio_issue("errors were encountered during the build")["text"]
        self.assertEqual(left, [said])
        self.assertEqual(said, "mkinitcpio собрал initramfs с ошибками — он может быть неполным: «errors were "
                               "encountered during the build» — НЕ перезагружайся (сначала: sudo mkinitcpio -P)")
        s = self.summary(r)
        self.assertEqual((s["problems"], [f["key"] for f in s["fixes"]]), ([said], ["initramfs"]))
        with open(r["log"], encoding="utf-8") as f:
            self.assertIn("ПЕРЕПРОВЕРКА] после неудачного исправления: " + said, f.read())
        # the same error said by the update already, or twice in other case: once
        r = self.checks(failures={"errors were encountered during the build"})
        left = engine.recheck_boot(r["log"], failed=True, markers={"errors were encountered during the build",
                                                                   "ERRORS were encountered during the build"})
        self.assertEqual(sum("were encountered during the build" in t for t in left), 1, left)
        # without markers, nothing new: what the update found stays, the look finds the rest
        r = self.checks(failures={"Initcpio image generation FAILED"})
        left = engine.recheck_boot(r["log"], failed=True)
        self.assertEqual(left, [engine.initcpio_issue("Initcpio image generation FAILED")["text"]])
        self.assertIsNone(engine.initcpio_issue("depmod: FATAL"))

    def test_after_a_failed_fix_a_kernel_file_root_sees_again_counts(self):
        kernel, image = self.closed_boot("vmlinuz-linux", "initramfs-linux.img")
        self.linux(kernel, image)
        self.probe = self.probe_says(sizes=[(kernel, None), (image, 64)], images=[(image, 0, [KVER])])
        r = self.checks()
        self.assertEqual([(i["kind"], i["how"]) for i in r["boot"]], [("kernel", "missing")])
        out = os.path.join(self.tmp, "probe.out")                       # the fix's own probe: the file is back
        write(out, self.probe_says(sizes=[(kernel, 64), (image, 64)], images=[(image, 0, [KVER])]), 0o600)
        self.assertEqual(engine.recheck_boot(r["log"], probe=out, failed=True), [])
        self.probe = self.probe_says(sizes=[(kernel, 0), (image, 64)], images=[(image, 0, [KVER])])
        r = self.checks()                                               # empty now, and still empty after the fix
        write(out, self.probe_says(sizes=[(kernel, 0), (image, 64)], images=[(image, 0, [KVER])]), 0o600)
        self.assertEqual(len(engine.recheck_boot(r["log"], probe=out, failed=True)), 1)

    def test_a_kernel_file_cut_short_is_no_kernel_file(self):
        """rvE-3: a /boot that ran full while the kernel was copied there (install -Dm644 in mkinitcpio's hook, a
        first install of linux-lts, F's reinstall) leaves the file cut short: GNU install keeps what it wrote. It was
        counted as there; the machine does not boot with it. It is compared with the file its package installed
        (/usr/lib/modules/<version>/vmlinuz, which every user may read); one sbctl signed is larger, and fine."""
        kernel = self.boot_file("vmlinuz-linux", data=b"k" * 3000)
        self.linux(kernel, self.boot_file("initramfs-linux.img"))
        self.vmlinuz(8192)
        r = self.checks()
        self.assertEqual([(i["kind"], i["how"]) for i in r["boot"]], [("kernel", "short")])
        self.assertEqual(r["problems"], [f"{kernel} обрезан — НЕ перезагружайся, система с ним не загрузится "
                                         "(сначала: sudo pacman -S linux)"])
        self.assertEqual(self.fix_keys(r), ["kernel"])                 # F puts that version of the kernel back
        self.assertNotIn("ядро и initramfs на месте", r["ok"])
        for size in (8192, 8192 + 2104):                                # whole; signed by sbctl
            write(kernel, "k" * size, 0o644)
            r = self.checks()
            self.assertEqual((r["problems"], r["boot"]), ([], []), size)
            self.assertIn("ядро и initramfs на месте", r["ok"])
        # a kernel package that puts its file into /boot itself (no copy beside its modules): nothing to compare
        os.remove(os.path.join(engine.MODULES_DIR, KVER, "vmlinuz"))
        write(kernel, "k" * 10, 0o644)
        self.assertEqual(self.checks()["problems"], [])

    def test_a_root_only_kernel_file_cut_short_is_found_by_the_probe(self):
        kernel, image = self.closed_boot("vmlinuz-linux", "initramfs-linux.img")
        self.linux(kernel, image)
        self.vmlinuz(17248768)
        cut = self.probe_says(sizes=[(kernel, 8388608), (image, 64)], images=[(image, 0, [KVER])])
        r = self.checks(probe=engine.parse_probe(cut))
        self.assertEqual([(i["kind"], i["how"], i["path"]) for i in r["boot"]], [("kernel", "short", kernel)])
        self.assertEqual(self.fix_keys(r), ["kernel"])
        signed = self.probe_says(sizes=[(kernel, 17248768 + 2104), (image, 64)], images=[(image, 0, [KVER])])
        r = self.checks(probe=engine.parse_probe(signed))
        self.assertEqual(r["problems"], [])
        self.assertIn("ядро и initramfs на месте", r["ok"])
        # missing, then F (failed: "incomplete"): what its own probe saw as root decides, cut short or whole
        r = self.checks(probe=engine.parse_probe(self.probe_says(sizes=[(kernel, None), (image, 64)],
                                                                 images=[(image, 0, [KVER])])))
        self.assertEqual([(i["kind"], i["how"]) for i in r["boot"]], [("kernel", "missing")])
        out = os.path.join(self.tmp, "probe.out")
        write(out, cut, 0o600)
        self.assertEqual(len(engine.recheck_boot(r["log"], probe=out, failed=True)), 1)
        self.assertEqual([i["how"] for i in self.summary(r)["boot"]], ["short"])
        write(out, signed, 0o600)
        self.assertEqual(engine.recheck_boot(r["log"], probe=out, failed=True), [])

    def test_after_a_failed_fix_a_kernel_file_cut_short_is_not_back(self):
        """rvE-3 (a): the kernel file was missing; F reinstalled it onto a /boot without room for it, the copy was cut
        short and the fix ended "incomplete" (failed). The look right after it counted any size as back, the warning
        went. Now it is back only when whole; then it counts even after a fix that failed."""
        kernel = os.path.join(self.tmp, "vmlinuz-linux")
        self.linux(kernel, self.boot_file("initramfs-linux.img"))
        self.vmlinuz(4096)
        r = self.checks()
        self.assertEqual([(i["kind"], i["how"]) for i in r["boot"]], [("kernel", "missing")])
        write(kernel, "k" * 1024, 0o644)                                # back, cut short
        said = (f"{kernel} обрезан — НЕ перезагружайся, система с ним не загрузится (сначала: sudo pacman -S linux)")
        self.assertEqual(engine.recheck_boot(r["log"], failed=True), [said])
        self.assertEqual(([f["key"] for f in self.summary(r)["fixes"]], self.summary(r)["verdict"]), (["kernel"], 2))
        self.assertEqual(engine.unresolved()["log"], r["log"])
        write(kernel, "k" * 4096, 0o644)                                # whole: what the look sees exactly counts
        self.assertEqual(engine.recheck_boot(r["log"], failed=True), [])

    def test_after_a_mixed_fix_the_images_of_kernels_mended_count(self):
        """rvU-2: two kernels, both images without modules. F rebuilt linux's (done and checked) and put back
        linux-lts's (rolled back). The look right after it sees linux's whole: with the set of the kernels whose
        fixes were not done, that counts; lts's stays. True (the whole run failed, or a fix for the whole machine):
        both stay, as before."""
        lts = "6.18.60-1-lts"
        kernel, image, lts_kernel, lts_image = self.closed_boot("vmlinuz-linux", "initramfs-linux.img",
                                                                "vmlinuz-linux-lts", "initramfs-linux-lts.img")
        self.linux(kernel, image)
        self.kernel("linux-lts", lts, f'ALL_kver="{lts_kernel}"\nPRESETS=(default)\ndefault_image="{lts_image}"\n')
        sizes = [(kernel, 64), (image, 64), (lts_kernel, 64), (lts_image, 64)]
        images = [(image, 0, [KVER]), (lts_image, 0, [lts])]
        r = self.checks(probe=engine.parse_probe(self.probe_says(sizes=sizes, images=images,
                                                                 without_modules=[image, lts_image])))
        self.assertEqual(sorted(i["pkg"] for i in r["boot"]), ["linux", "linux-lts"])
        self.assertEqual([f["id"] for f in r["fixes"]], ["initramfs@linux", "initramfs@linux-lts"])
        out = os.path.join(self.tmp, "probe.out")                       # the fixes' own probe: linux's whole now
        write(out, self.probe_says(sizes=sizes, images=images, without_modules=[lts_image]), 0o600)
        lts_said = (f"в {lts_image} нет модулей ядра {lts} — НЕ перезагружайся, система с ним не загрузится "
                    "(сначала: sudo mkinitcpio -P)")
        self.assertEqual(len(engine.recheck_boot(r["log"], probe=out, failed=True)), 2)
        self.assertEqual(engine.recheck_boot(r["log"], probe=out, failed={"linux-lts"}), [lts_said])
        self.assertEqual([f["id"] for f in self.summary(r)["fixes"]], ["initramfs@linux-lts"])
        # mkinitcpio's own error says no kernel: it stays with any set
        r = self.checks(failures={"errors were encountered during the build"},
                        probe=engine.parse_probe(self.probe_says(sizes=sizes, images=images)))
        said = engine.initcpio_issue("errors were encountered during the build")["text"]
        self.assertCountEqual(engine.recheck_boot(r["log"], probe=out, failed={"linux-lts"}), [said, lts_said])
        self.assertEqual(engine.recheck_boot(r["log"], probe=out, failed=set()), [lts_said])   # nothing failed

    def test_a_kernel_partition_to_flash_has_no_fix_here(self):
        r = self.checks(failures={"You can do this later by running: # dd if=/boot/vmlinux.kpart of=/dev/mmcblk0p1"})
        self.assertTrue(any("dd if=/boot/vmlinux.kpart of=/dev/mmcblk0p1" in p for p in r["problems"]))
        self.assertEqual(r["fixes"], [])

    def test_a_stale_keyring_is_no_boot_problem(self):
        r = self.checks(failures={"invalid or corrupted package (PGP signature)"})
        self.assertTrue(any("keyring" in p for p in r["problems"]), r["problems"])
        self.assertEqual(r["fixes"], [])

    def test_an_unmounted_boot_is_mounted_first(self):
        self.patch(engine, "unmounted_boot", lambda: ["/boot"])
        self.kernel("linux", KVER)
        self.dkms = "nvidia/615.78: added\n"
        r = self.checks()
        self.assertEqual(self.fix_keys(r), ["mount", "dkms"])        # no preset here: no initramfs to rebuild
        self.assertEqual(r["fixes"][0]["argv"], ["sudo", "mount", "/boot"])
        self.assertEqual(r["fixes"][1]["argv"], ["sudo", "dkms", "autoinstall", "-k", KVER])
        self.assertIn("NVIDIA", r["fixes"][1]["label"])

    def test_a_dkms_build_is_followed_by_the_initramfs(self):
        self.linux(self.boot_file("vmlinuz-linux"), self.boot_file("initramfs-linux.img"))
        self.dkms = "nvidia/615.78: added\n"
        self.assertEqual(self.fix_keys(self.checks()), ["dkms", "initramfs"])

    def test_nothing_to_fix_no_fixes(self):
        self.linux(self.boot_file("vmlinuz-linux"), self.boot_file("initramfs-linux.img"))
        r = self.checks(exitstatus=5)                     # pacman failed: a problem, but none of booting
        self.assertEqual(r["verdict"], 2)
        self.assertEqual(r["fixes"], [])

    def test_a_boot_closed_to_users_is_not_called_missing(self):
        # A Chromebook updated gnupg and brave and was told its kernel was gone and not to reboot.
        self.linux(*self.closed_boot("vmlinuz-linux", "initramfs-linux.img"))
        self.pacman_log("[ALPM] upgraded gnupg (2.4.9-3 -> 2.4.9-4)\n")
        r = self.checks()
        self.assertEqual(r["problems"], [])
        self.assertIn("ядро и initramfs этим обновлением не менялись", r["ok"])
        self.assertNotIn("ядро и initramfs на месте", r["ok"])          # nothing was looked at

    def test_a_closed_boot_rebuilt_by_mkinitcpio_is_judged_by_its_output(self):
        self.linux(*self.closed_boot("vmlinuz-linux", "initramfs-linux.img"))
        for said in ("==> Initcpio image generation successful", "==> Image generation successful"):   # v38 on, v37
            self.pacman_log(f"[ALPM] running '90-mkinitcpio-install.hook'...\n[ALPM-SCRIPTLET] {said}\n")
            r = self.checks()
            self.assertEqual(r["problems"], [])
            self.assertIn("initramfs собран заново (по выводу mkinitcpio)", r["ok"])
        self.pacman_log("[ALPM] running '90-mkinitcpio-install.hook'...\n")   # no word on the result
        r = self.checks()
        self.assertEqual(r["problems"], [])
        self.assertTrue(any("sudo ls -l /boot" in w for w in r["warnings"]), r["warnings"])
        # one of two presets went wrong: not built whole
        self.pacman_log("[ALPM-SCRIPTLET] ==> Initcpio image generation successful\n"
                        "[ALPM-SCRIPTLET] ==> WARNING: errors were encountered during the build. The image may not "
                        "be complete.\n")
        self.assertNotIn("initramfs собран заново (по выводу mkinitcpio)", self.checks()["ok"])

    def test_a_closed_boot_is_looked_into_through_sudo_when_it_asks_nothing(self):
        kernel, image = self.closed_boot("vmlinuz-linux", "initramfs-linux.img")
        self.linux(kernel, image)
        self.probe = self.probe_says(sizes=[(kernel, 64), (image, None)])     # the image is really gone
        r = self.checks()
        self.assertTrue(any("НЕ перезагружайся" in p and image in p for p in r["problems"]), r["problems"])
        self.assertEqual(self.probed[0], ["0", "2", kernel, image, "1", image])
        self.probe = self.probe_says(sizes=[(kernel, 64), (image, 64)], images=[(image, 0, [KVER])])
        r = self.checks()
        self.assertEqual(r["problems"], [])
        self.assertIn("ядро и initramfs на месте", r["ok"])

    def test_a_closed_boot_is_looked_into_by_the_updates_own_probe(self):
        kernel, image = self.closed_boot("vmlinuz-linux", "initramfs-linux.img")
        self.linux(kernel, image)
        probe = engine.parse_probe(self.probe_says(sizes=[(kernel, 64), (image, 64)], images=[(image, 0, [KVER])]))
        r = self.checks(probe=probe)
        self.assertEqual(r["problems"], [])
        self.assertIn("ядро и initramfs на месте", r["ok"])
        self.assertEqual(self.probed, [])

    def test_dkms_module_missing_for_a_kernel(self):
        self.kernel("linux", "7.2.12-arch1-1")
        self.dkms = "nvidia/615.78, 7.2.11-arch1-1, x86_64: installed\n"
        r = self.checks()
        self.assertTrue(any("NVIDIA не собран под ядро 7.2.12-arch1-1" in p for p in r["problems"]), r["problems"])

    def test_failed_nvidia_build_on_the_only_kernel(self):
        # the dkms hook never fails pacman; the old kernel's build is gone, the new one didn't build
        self.kernel("linux", "7.2.12-arch1-1")
        self.dkms = "nvidia/615.78.08: added\n"
        r = self.checks()
        self.assertTrue(any("NVIDIA не собран под ядро 7.2.12-arch1-1" in p for p in r["problems"]), r["problems"])

    def test_module_limited_to_other_kernels_is_not_missing(self):
        self.kernel("linux", "7.2.12-arch1-1")
        self.kernel("linux-lts", "6.12.50-1-lts")
        self.dkms = "lts-only/1.0, 6.12.50-1-lts, x86_64: installed\n"
        os.makedirs(os.path.join(engine.DKMS_SRC, "lts-only-1.0"))
        with open(os.path.join(engine.DKMS_SRC, "lts-only-1.0", "dkms.conf"), "w") as f:
            f.write('PACKAGE_NAME="lts-only"\nBUILD_EXCLUSIVE_KERNEL="^6\\.12"\n')
        r = self.checks()
        self.assertFalse(any("lts-only" in p for p in r["problems"]), r["problems"])

    def test_kernels_are_found_by_owner_not_by_leftover_directories(self):
        self.kernel("linux", "7.2.12-arch1-1")
        self.kernel("linux", "7.2.11-arch1-1", owned=False)     # kernel-modules-hook's copy of the old one
        self.assertEqual(engine.kernel_packages(), {"linux": "7.2.12-arch1-1"})

    def test_only_the_machines_own_battery_counts(self):
        self.supply("hidpp_battery_0", type="Battery", scope="Device", capacity=18, status="Discharging")
        self.supply("AC", type="Mains", online=1)
        self.assertIsNone(engine.battery())
        self.supply("BAT0", type="Battery", capacity=64, status="Charging")
        self.assertEqual(engine.battery(), (64, False))

    def test_no_dkms_no_nvidia_lines(self):
        self.kernel("linux", KVER)
        r = self.checks()
        self.assertFalse(any("NVIDIA" in line or "DKMS" in line for line in r["problems"] + r["ok"]))

    # ── what makes the verdict yellow, and what is only a note

    def test_a_kernel_update_with_everything_in_place_stays_green(self):
        self.linux(self.boot_file("vmlinuz-linux"), self.boot_file("initramfs-linux.img"))
        self.patch(engine, "running_kernel", lambda: "7.2.10-arch1-1")
        self.after = {"linux": "7.2.11.arch1-1", "mesa": "1:26.0-1"}
        r = self.checks(before={"linux": "7.2.10.arch1-1", "mesa": "1:25.9-1"})
        self.assertEqual((r["verdict"], r["warnings"], r["problems"]), (0, [], []))
        self.assertIn("обновилось ядро — перезагрузись, когда будет удобно (обновились: linux, mesa)", r["notes"])
        self.assertTrue(r["reboot"])

    def test_running_kernel_replaced_is_a_note(self):
        self.kernel("linux", "0.0.1-not-the-running-one")
        r = self.checks()
        self.assertIn("обновилось ядро — перезагрузись, когда будет удобно", r["notes"])
        self.assertFalse(any("ядро" in w for w in r["warnings"]), r["warnings"])

    def test_without_known_kernels_arch_updates_reboot_note_counts(self):
        r = self.checks(notes={"reboot"})
        self.assertTrue(any("перезагруз" in n for n in r["notes"]), r["notes"])
        self.assertTrue(r["reboot"])
        self.assertEqual(r["verdict"], 0)

    def test_orphans_from_before_are_a_note_new_ones_a_warning(self):
        self.orphans = ["old-lib"]
        r = self.checks(notes={"orphans"}, orphans_before={"old-lib"})
        self.assertEqual((r["verdict"], r["notes"]), (0, ["сироты: 1 — посмотреть: pacman -Qdtq"]))
        self.orphans = ["old-lib", "python-gone"]
        r = self.checks(notes={"orphans"}, orphans_before={"old-lib"})
        self.assertEqual(r["warnings"], ["новый пакет-сирота после обновления: python-gone — не удалял, "
                                         "посмотреть: pacman -Qdtq"])
        self.orphans = ["old-lib", "python-gone", "lib32-gone"]
        r = self.checks(orphans_before={"old-lib"})
        self.assertTrue(r["warnings"][0].startswith("новые пакеты-сироты после обновления: lib32-gone, python-gone"))
        self.orphans = []
        self.assertEqual(self.checks(orphans_before={"old-lib"})["notes"], [])     # removed meanwhile

    def test_orphans_not_known_from_before_are_still_said(self):
        self.orphans = ["old-lib"]
        self.assertTrue(any("сироты" in w for w in self.checks()["warnings"]))

    def test_pacnew_files_from_before_are_a_note_new_ones_a_warning(self):
        self.pacdiff = ["/etc/pacman.conf.pacnew"]
        r = self.checks(notes={"pacnew"})
        self.assertEqual((r["verdict"], r["notes"]),
                         (0, [".pacnew от прошлых обновлений: 1 — посмотреть: pacdiff -o"]))
        made = self.boot_file("locale.gen.pacnew")
        self.pacman_log(f"[2026-11-03T10:00:00+0300] [ALPM] warning: {made[:-7]} installed as {made}\n")
        self.pacdiff = ["/etc/pacman.conf.pacnew", made]
        r = self.checks(notes={"pacnew"})
        self.assertEqual(len(r["warnings"]), 1)
        self.assertTrue(r["warnings"][0].startswith(f"новый .pacnew от этого обновления: {made} — "), r["warnings"])
        os.remove(made)                                   # merged meanwhile (by hand, in manual mode)
        self.pacdiff = ["/etc/pacman.conf.pacnew"]
        self.assertEqual(self.checks(notes={"pacnew"})["warnings"], [])

    def test_pacnew_files_are_a_warning_when_nobody_can_tell_which_update_made_them(self):
        self.patch(engine, "PACMAN_LOG", os.path.join(self.tmp, "gone.log"))
        self.pacdiff = ["/etc/pacman.conf.pacnew"]
        self.assertTrue(any(".pacnew" in w for w in self.checks()["warnings"]))

    def test_chromebook_audio_is_a_note(self):
        self.patch(engine, "is_chromebook", lambda: True)
        self.after = {"sof-firmware": "2"}
        r = self.checks(before={"sof-firmware": "1"})
        self.assertTrue(any("chromebook-linux-audio" in n for n in r["notes"]), r["notes"])
        self.assertEqual(r["warnings"], [])

    def test_services_waiting_and_services_left_for_the_reboot(self):
        responder = engine.Responder(child=None, stop_on_news=True, manual=False)
        responder._dm, responder._own = "", ""
        responder.tail = services_tail("cups.service", "dbus-broker.service", "sshd.service")
        responder.decide()                                # the setting is off: Enter
        r = engine.system_checks({}, 0, responder, 0, carry=False)
        self.assertEqual(r["warnings"], ["сервисы ждут перезапуска: cups, sshd"])
        self.assertEqual(r["notes"], ["dbus-broker перезапустится после перезагрузки — на ходу его не трогаю"])
        self.assertEqual(r["services"], {"listed": ["cups.service", "dbus-broker.service", "sshd.service"],
                                         "restarted": [], "skipped": ["cups.service", "dbus-broker.service",
                                                                      "sshd.service"],
                                         "waiting": ["cups.service", "sshd.service"],
                                         "later": ["dbus-broker.service"], "failed": []})
        # the UI's key restarts the waiting ones: the summary follows, the verdict turns green
        data = engine.services_restarted(r["log"], ["cups.service", "sshd.service"])
        self.assertEqual((data["verdict"], data["warnings"]), (0, []))
        self.assertIn("перезапущены сервисы: cups, sshd", data["ok"])
        self.assertEqual(self.summary(r)["services"]["waiting"], [])

    def test_a_service_that_did_not_restart_is_a_warning_not_a_problem(self):
        responder = engine.Responder(child=None, stop_on_news=True, manual=False, restart_services=True)
        responder._dm, responder._own = "", ""
        responder.tail = services_tail("cups.service")
        responder.decide()
        responder.watch_services("==> ERROR: An error has occurred during the service(s) restart\n")
        self.failed = ["cups.service"]
        r = engine.system_checks({}, 11, responder, 0, carry=False)      # arch-update's code for it
        self.assertEqual(r["problems"], [])
        self.assertEqual(r["warnings"], ["не перезапустился сервис: cups — посмотри: systemctl status cups.service"])

    def test_code_11_alone_is_a_warning(self):
        r = self.checks(exitstatus=11)
        self.assertEqual((r["verdict"], r["problems"]), (1, []))
        self.assertTrue(any("код 11" in w for w in r["warnings"]))

    # ── the summary next to the journal

    def test_every_result_leaves_a_summary(self):
        self.kernel("linux", KVER)
        self.dkms = "nvidia/615.78: added\n"
        r = self.checks()
        s = self.summary(r)
        for key in ("verdict", "changed", "added", "removed", "problems", "warnings", "notes", "ok", "exitstatus",
                    "started", "mode", "began", "ended", "boot_id", "services", "fixes"):
            self.assertIn(key, s)
        self.assertEqual((s["verdict"], s["mode"], s["started"], s["boot_id"]), (2, "auto", True, engine.boot_id()))
        self.assertEqual(s["problems"], r["problems"])
        self.assertEqual(s["fixes"], r["fixes"])
        self.assertEqual(set(s["services"]), {"listed", "restarted", "skipped", "waiting", "later", "failed"})
        self.assertEqual(engine.last_update()["log"], r["log"])
        self.assertEqual(engine.unresolved()["log"], r["log"])
        self.new_run()
        r = engine.not_started("обновление отменено — система не менялась", 1)
        s = self.summary(r)
        self.assertEqual((s["verdict"], s["started"], s["head"]), (1, False, "Обновление не начиналось"))

    def test_summaries_go_with_their_journals(self):
        logs = engine.LOG.dir
        engine.LOG.txt.close()
        engine.LOG.raw.close()
        # only these journals and the new one: the run's own journal of setUp counts as one more when the clock has
        # passed a second since (its name is that second), and a journal more takes one of these with it
        for f in glob.glob(os.path.join(logs, "20*")):
            os.remove(f)
        for i in range(engine.KEEP_LOGS + 2):
            for ext in (".log", ".raw", ".json"):
                write(os.path.join(logs, f"2000-01-01_00-00-{i:02d}{ext}"), "{}", 0o644)
        engine.LOG.txt.close()
        engine.LOG.raw.close()
        engine.LOG = engine.RunLog()
        self.assertFalse(os.path.exists(os.path.join(logs, "2000-01-01_00-00-00.json")))
        self.assertFalse(os.path.exists(os.path.join(logs, "2000-01-01_00-00-02.json")))
        self.assertTrue(os.path.exists(os.path.join(logs, "2000-01-01_00-00-03.json")))
        self.assertEqual(len(glob.glob(os.path.join(logs, "20*.log"))), engine.KEEP_LOGS)

    # ── after a red verdict: the fix, the second look, the warning that stays

    def test_a_fix_is_checked_again_and_the_summary_follows(self):
        image = self.boot_file("initramfs-linux.img", data=b"")
        self.linux(self.boot_file("vmlinuz-linux"), image)
        r = self.checks()
        self.assertEqual(engine.unresolved()["log"], r["log"])
        with open(image, "wb") as f:                     # sudo mkinitcpio -P went through
            f.write(b"x" * 64)
        self.assertEqual(engine.recheck_boot(r["log"]), [])
        s = self.summary(r)
        self.assertEqual((s["problems"], s["fixes"], s["boot"], s["verdict"]), ([], [], [], 0))
        self.assertIn("rechecked", s)
        self.assertIsNone(engine.unresolved())
        self.assertTrue(engine.mark_resolved(r["log"]))
        self.assertIn("resolved", self.summary(r))
        with open(r["log"], encoding="utf-8") as f:
            journal = f.read()
        self.assertIn("ПЕРЕПРОВЕРКА] проблем с загрузкой не нашёл", journal)

    def test_what_nobody_can_look_at_again_stays_until_a_probe_sees_it(self):
        kernel, image = self.closed_boot("vmlinuz-linux", "initramfs-linux.img")
        self.linux(kernel, image)
        self.probe = self.probe_says(sizes=[(kernel, 64), (image, 0)])     # sudo asked nothing then
        r = self.checks()
        empty = [p for p in r["problems"] if image in p]
        self.assertEqual(len(empty), 1)
        self.probe = ""                                   # and asks now: nobody can look
        self.assertEqual(engine.recheck_boot(r["log"]), empty)
        self.assertEqual(engine.unresolved()["log"], r["log"])
        out = os.path.join(self.tmp, "probe.out")         # what the fix's own probe saw, in its terminal
        write(out, self.probe_says(sizes=[(kernel, 64), (image, 64)], images=[(image, 0, [KVER])]), 0o600)
        self.assertEqual(engine.recheck_boot(r["log"], probe=out), [])
        self.assertIsNone(engine.unresolved())

    def test_a_problem_found_before_is_kept_by_the_next_update_until_ruled_out(self):
        # The Chromebook: told not to reboot, the updater was opened again and the next update said only
        # "something to read" — it could not look into the closed /boot. Rebooted, it did not boot.
        kernel, image = self.closed_boot("vmlinuz-linux", "initramfs-linux.img")
        self.linux(kernel, image)
        self.new_run()
        self.probe = self.probe_says(sizes=[(kernel, 64), (image, 0)])
        first = self.checks(carry=True)
        self.assertEqual(first["verdict"], 2)
        self.new_run()
        self.probe = ""                                   # now sudo asks for its password: nobody can look
        self.pacman_log("[ALPM] upgraded gnupg (2.4.9-3 -> 2.4.9-4)\n")
        second = self.checks(carry=True)
        kept = [p for p in second["problems"] if p.startswith("не исправлено после обновления в 01.01 00:00: ")]
        self.assertEqual(len(kept), 1, second["problems"])
        self.assertIn(image, kept[0])
        self.assertNotIn("ядро и initramfs этим обновлением не менялись", second["ok"])
        self.assertEqual(self.fix_keys(second), ["initramfs"])
        self.assertEqual(engine.unresolved()["log"], second["log"])
        self.new_run()
        self.probe = self.probe_says(sizes=[(kernel, 64), (image, 64)], images=[(image, 0, [KVER])])
        third = self.checks(carry=True)
        self.assertEqual(third["problems"], [])
        self.assertIsNone(engine.unresolved())

    def test_a_failed_mkinitcpio_is_kept_until_an_image_is_built_again(self):
        self.linux(*self.closed_boot("vmlinuz-linux", "initramfs-linux.img"))
        self.new_run()
        first = self.checks(failures={"Initcpio image generation FAILED"}, carry=True)
        self.assertEqual(first["verdict"], 2)
        self.new_run()
        second = self.checks(carry=True)
        self.assertTrue(any("не исправлено" in p and "Initcpio" in p for p in second["problems"]))
        self.new_run()
        self.pacman_log("[ALPM] running '90-mkinitcpio-install.hook'...\n"
                        "[ALPM-SCRIPTLET] ==> Initcpio image generation successful\n")
        third = self.checks(carry=True)
        self.assertEqual(third["problems"], [])

    def test_an_image_built_for_another_kernel_stays_until_somebody_looks_inside(self):
        kernel = self.boot_file("vmlinuz-linux")
        image = self.boot_file("initramfs-linux.img", mode=0o000)       # root-only: its size is all the user sees
        self.linux(kernel, image)
        if os.access(image, os.R_OK):
            self.skipTest("running as root: every file is readable")
        self.new_run()
        self.probe = self.probe_says(images=[(image, 0, ["7.2.10-arch1-1"])])
        self.assertEqual(self.checks(carry=True)["verdict"], 2)
        self.new_run()
        self.probe = ""
        second = self.checks(carry=True)
        self.assertTrue(any(p.startswith("не исправлено") and "собран не под ядро" in p for p in second["problems"]))
        self.assertFalse(any(o.startswith("ядро и initramfs") for o in second["ok"]), second["ok"])
        self.new_run()
        self.probe = self.probe_says(images=[(image, 0, [KVER])])
        third = self.checks(carry=True)
        self.assertEqual(third["problems"], [])
        self.assertIn("ядро и initramfs на месте", third["ok"])

    # ── F (arch-update-ui's fix_problems), the plain terminal it runs the fixes in stubbed: a fix that ended with an
    #    error fixed nothing and the warning stays, whatever the look right after it says; one that went through ends
    #    the warning only when no problem is left, one that is not about booting included.

    def fix_key(self, res, status, seen=()):
        if not hasattr(self, "ui"):
            path = os.path.join(ROOT, "bin", "arch-update-ui")
            self.patch(sys, "argv", [path])
            loader = importlib.machinery.SourceFileLoader("arch_update_ui", path)
            self.ui = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(self.ui)
            self.said = []
            self.patch(self.ui, "back_to_canvas", lambda app, lines: self.said.extend(text for text, _, _ in lines))
            self.patch(self.ui, "say_plain", lambda *a, **k: None)
        plan = engine.fix_commands(res)

        def terminal(app, argv, intro):
            # what the catalogue's runner writes: every fix done and checked, or the first one put back
            first = {0: "ok", fixes.ROLLED_BACK: "rolledback", fixes.NOT_ENOUGH: "notenough"}.get(status)
            if "arch-update-fix" in argv and first:
                with open(argv[argv.index("arch-update-fix") + 1], "w", encoding="utf-8") as f:
                    for i, fix in enumerate(plan):
                        f.write(f"{fix['key']} {'ok' if status == 0 else first if i == 0 else 'skipped'}\n")
            return status, set(seen)
        self.patch(self.ui, "run_in_terminal", terminal)
        self.said.clear()
        return self.ui.fix_problems(types.SimpleNamespace(s=None), res, plan)

    def test_a_fix_that_failed_fixed_nothing(self):
        self.linux(self.boot_file("vmlinuz-linux"), self.boot_file("initramfs-linux.img"))
        r = self.checks(failures={"errors were encountered during the build"})
        res = dict(r)
        # mkinitcpio -P exited 1 and wrote the image all the same: the look finds it whole, it is not fixed
        text, colour = self.fix_key(res, 1, {"errors were encountered during the build"})
        self.assertEqual(colour, self.ui.BAD)
        self.assertTrue(text.startswith("НЕ перезагружайся: всё ещё"), text)        # what is still wrong, first
        self.assertTrue(any(s.startswith("✗ Исправление не прошло") for s in self.said), self.said)
        self.assertTrue(any("НЕ перезагружайся" in s for s in self.said), self.said)
        self.assertEqual(engine.unresolved()["log"], r["log"])
        self.assertNotIn("resolved", self.summary(r))
        self.assertEqual([f["key"] for f in self.summary(r)["fixes"]], ["initramfs"])
        # a full disk: said so
        self.fix_key(res, 1, {"No space left on device"})
        self.assertTrue(any("нет места" in s for s in self.said), self.said)
        # it went through
        text, colour = self.fix_key(res, 0)
        self.assertEqual((colour, engine.unresolved()), (self.ui.GOOD, None))
        self.assertIn("resolved", self.summary(r))

    def test_too_little_room_even_for_the_fixes_still_says_do_not_reboot(self):
        """The space fix could not make room even for the boot fixes after it: they did not run, the machine still
        does not boot — the result says so in red, not "место освободил"."""
        self.patch(fixes.space, "free", lambda path="/": 100 * 2 ** 20)
        kernel, image = self.boot_file("vmlinuz-linux"), self.boot_file("initramfs-linux.img", data=b"")
        self.linux(kernel, image)
        r = self.checks(failures={"No space left on device"})
        self.assertEqual(self.fix_keys(r), ["space", "initramfs"])
        text, colour = self.fix_key(dict(r), fixes.NOT_ENOUGH)
        self.assertEqual(colour, self.ui.BAD)
        self.assertTrue(text.startswith("НЕ перезагружайся: всё ещё"), text)
        self.assertTrue(any(s.startswith("✗ Всё ещё") for s in self.said), self.said)
        self.assertTrue(any("Места не хватило даже для исправлений" in s for s in self.said), self.said)
        self.assertEqual(engine.unresolved()["log"], r["log"])

    def test_a_problem_not_about_booting_keeps_the_warning(self):
        lock = os.path.join(self.tmp, "db.lck")
        write(lock, "", 0o644)
        self.patch(engine, "PACMAN_LOCK", lock)           # pacman was cut off: its lock is left behind
        self.linux(self.boot_file("vmlinuz-linux"), self.boot_file("initramfs-linux.img", data=b""))
        r = self.checks()
        self.assertEqual(len(r["problems"]), 2)
        write(os.path.join(self.tmp, "initramfs-linux.img"), "x" * 64, 0o644)      # mkinitcpio -P went through
        text, colour = self.fix_key(dict(r), 0)
        self.assertEqual(colour, self.ui.WARN)
        self.assertIn("остался замок pacman", text)
        self.assertEqual(engine.unresolved()["log"], r["log"])
        self.assertNotIn("resolved", self.summary(r))

    def test_the_demo_carries_nothing(self):
        kernel, image = self.closed_boot("vmlinuz-linux", "initramfs-linux.img")
        self.linux(kernel, image)
        self.new_run()
        self.probe = self.probe_says(sizes=[(kernel, 64), (image, 0)])
        self.checks(carry=True)
        self.new_run()
        self.probe = ""                                   # nobody can look: only carrying would keep it
        self.assertEqual(engine.unresolved()["verdict"], 2)
        self.assertEqual(self.checks(carry=False)["problems"], [])


class Summaries(Patching):
    """The menu's warning: the newest update of this boot, if it ended red and nobody fixed it."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.env(ARCH_UPDATE_AUTO_LOGDIR=self.dir)
        self.boot = os.path.join(self.dir, "boot_id")
        write(self.boot, "boot-a\n", 0o644)
        self.patch(engine, "BOOT_ID", self.boot)
        self.stat = os.path.join(self.dir, "stat")       # this boot began on 2026-11-03 at 09:00, local time
        write(self.stat, f"cpu  1 2 3\nbtime {int(time.mktime((2026, 11, 3, 9, 0, 0, 0, 0, -1)))}\n", 0o644)
        self.patch(engine, "PROC_STAT", self.stat)

    def update(self, stamp, verdict, boot="boot-a", started=True, **more):
        data = dict(verdict=verdict, started=started, boot_id=boot, problems=["p"] if verdict == 2 else [], **more)
        write(os.path.join(self.dir, stamp + ".json"), json.dumps(data), 0o644)
        write(os.path.join(self.dir, stamp + ".log"), "", 0o644)
        return os.path.join(self.dir, stamp + ".log")

    def journal(self, stamp, text):
        """A journal without a summary: an older version's, or one whose summary a full disk did not let be written."""
        path = os.path.join(self.dir, stamp + ".log")
        write(path, text, 0o644)
        return path

    def test_boot_id(self):
        self.assertEqual(engine.boot_id(), "boot-a")
        self.patch(engine, "BOOT_ID", os.path.join(self.dir, "nope"))
        self.assertEqual(engine.boot_id(), "")

    def test_the_newest_red_update_of_this_boot_is_unresolved(self):
        self.assertIsNone(engine.last_update())
        self.assertIsNone(engine.unresolved())
        log = self.update("2026-11-03_10-00-00", 2)
        self.assertEqual(engine.last_update()["log"], log)
        self.assertEqual(engine.unresolved()["log"], log)
        write(self.boot, "boot-b\n", 0o644)               # rebooted since
        self.assertIsNone(engine.unresolved())

    def test_a_run_that_did_not_start_does_not_hide_it(self):
        log = self.update("2026-11-03_10-00-00", 2)
        self.update("2026-11-03_11-00-00", 1, started=False)          # declined: nothing changed
        self.assertEqual(engine.unresolved()["log"], log)
        red = self.update("2026-11-03_12-00-00", 2, started=False)    # /boot not mounted: red itself
        self.assertEqual(engine.unresolved()["log"], red)

    def test_a_later_update_that_went_well_ends_it(self):
        self.update("2026-11-03_10-00-00", 2)
        self.update("2026-11-03_11-00-00", 1)
        self.assertIsNone(engine.unresolved())

    def test_marked_resolved_it_is_not(self):
        log = self.update("2026-11-03_10-00-00", 2)
        # a problem still there (a pacman lock left behind, a failed hook): it stays a problem
        self.assertFalse(engine.mark_resolved(log))
        self.assertEqual(engine.unresolved()["log"], log)
        engine._update_summary(log, lambda d: d.update(problems=[]))      # recheck_boot found it gone
        self.assertTrue(engine.mark_resolved(log))
        self.assertIsNone(engine.unresolved())
        self.assertIn("resolved", engine.last_update())
        with open(log, encoding="utf-8") as f:
            self.assertIn("ИСПРАВЛЕНО]", f.read())
        self.assertFalse(engine.mark_resolved(os.path.join(self.dir, "2026-11-03_09-00-00.log")))

    def test_without_a_summary_the_journal_says_it(self):
        # The Chromebook's disk was full: the summary could not be written, the journal was (its file was open).
        log = self.journal("2026-11-03_12-50-12", "[12:50:12 СТАРТ] arch-update, режим: автоответы\n"
                                                  "[12:57:54 КОНЕЦ] arch-update завершился, код 0\n"
                                                  "[12:57:54 ПАКЕТЫ] обновлены: linux 7.2.11.arch1-1→7.2.14.arch1-1\n"
                                                  "[12:57:55 ПРОБЛЕМА] в выводе: «No space left on device»\n"
                                                  "[12:57:55 ВНИМАНИЕ] есть пакеты-сироты\n"
                                                  "\n══════ /var/log/pacman.log за это обновление ══════\n"
                                                  "[12:57:56 ПРОБЛЕМА] what a hook printed\n")
        bad = engine.unresolved()
        self.assertEqual((bad["log"], bad["verdict"], bad["problems"]), (log, 2, ["в выводе: «No space left on device»"]))
        self.assertEqual((bad["began"], bad["boot"], bad["services"]), ("2026-11-03T12:50:12", [], {}))
        # a run without a result (cut off, or still running) says nothing either way
        self.journal("2026-11-03_13-00-00", "[13:00:00 СТАРТ] arch-update, режим: автоответы\n")
        self.assertEqual(engine.unresolved()["log"], log)
        self.assertIsNone(engine.unresolved(exclude=log))
        # the old version's code 11 is no problem any more
        self.journal("2026-11-03_13-10-00", "[13:15:00 ПАКЕТЫ] обновлены: —\n"
                                            "[13:15:00 ПРОБЛЕМА] arch-update завершился с кодом 11\n")
        self.assertIsNone(engine.unresolved())
        os.remove(os.path.join(self.dir, "2026-11-03_13-10-00.log"))
        # fixed with F and looked at again: its journal says so
        self.assertTrue(engine.mark_resolved(log))
        self.assertIsNone(engine.unresolved())

    def test_a_journal_from_before_this_boot_is_no_warning(self):
        self.journal("2026-11-03_08-30-00", "[08:30:00 ПАКЕТЫ] обновлены: —\n[08:30:01 ПРОБЛЕМА] нет /boot/x\n")
        self.assertIsNone(engine.unresolved())
        write(self.stat, "cpu 1 2 3\n", 0o644)            # no telling when this boot began
        self.journal("2026-11-03_10-00-00", "[10:00:00 ПАКЕТЫ] обновлены: —\n[10:00:01 ПРОБЛЕМА] нет /boot/x\n")
        self.assertIsNone(engine.unresolved())

    def test_a_summary_of_another_shape_breaks_nothing(self):
        log = self.update("2026-11-03_10-00-00", 2)
        write(log[:-4] + ".json", json.dumps({"verdict": 2, "boot_id": "boot-a", "problems": ["p", 1],
                                              "boot": [{"kind": "dkms", "kvers": 5, "text": "t"}, "x"],
                                              "services": {"waiting": 7, "later": ["x", 2]}, "warnings": "x",
                                              "fixes": [{"argv": "sudo"}]}), 0o644)
        bad = engine.unresolved()
        self.assertEqual((bad["problems"], bad["warnings"], bad["fixes"]), (["p"], [], []))
        self.assertEqual((bad["boot"], bad["services"]), ([{"kind": "dkms", "text": "t"}], {"later": ["x"]}))
        self.assertEqual(engine.fix_commands(bad), [])
        self.patch(engine, "boot_state", lambda *a, **k: ([], [], [], {}))    # nothing of this machine's own
        self.assertEqual(engine.recheck_boot(log), [])
        s = engine.read_json(log[:-4] + ".json")
        self.assertEqual((s["verdict"], s["problems"], s["boot"], s["warnings"]), (2, ["p"], [], []))

    def test_settings(self):
        self.assertEqual(engine.read_settings(), {})
        os.makedirs(engine.STATE_DIR, exist_ok=True)
        write(engine.SETTINGS, '{"restart_services": true, "reports": false}', 0o600)
        self.addCleanup(os.remove, engine.SETTINGS)
        self.assertEqual(engine.read_settings()["restart_services"], True)


class AutoSummary(Patching):
    """arch-update-auto prints the notes (dim) and the commands for what is left to do."""

    def test_notes_fixes_and_services_are_printed(self):
        path = os.path.join(ROOT, "bin", "arch-update-auto")
        self.patch(sys, "argv", [path])
        loader = importlib.machinery.SourceFileLoader("arch_update_auto", path)
        auto = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(auto)
        out = []
        self.patch(engine, "VIEW", types.SimpleNamespace(message=lambda msg, color="": out.append((msg, color))))
        self.patch(engine, "display_manager", lambda: "")
        self.patch(engine, "own_service", lambda: "")
        auto.print_summary({"changed": ["linux"], "added": [], "removed": [], "problems": ["нет /boot/x"],
                            "warnings": ["сервисы ждут перезапуска: cups"], "notes": ["сироты: 3 — посмотреть"],
                            "ok": [], "verdict": 2, "log": "/x.log", "reboot": True,
                            "fixes": [{"key": "initramfs", "label": "собрать initramfs заново",
                                       "argv": ["sudo", "mkinitcpio", "-P"]}],
                            "services": {"waiting": ["cups.service", "dbus.service"]}})
        text = "".join(msg for msg, _ in out)
        self.assertIn(("· сироты: 3 — посмотреть\n", engine.C_DIM), out)
        self.assertIn("  sudo mkinitcpio -P   # собрать initramfs заново\n", text)
        self.assertIn("Перезапустить сервисы сейчас: sudo systemctl restart -- cups.service\n", text)
        out.clear()
        auto.print_summary({"changed": [], "added": [], "removed": [], "problems": [], "warnings": [],
                            "notes": ["обновилось ядро — перезагрузись, когда будет удобно"], "ok": [],
                            "verdict": 0, "log": "/x.log", "reboot": True})
        text = "".join(msg for msg, _ in out)
        self.assertIn("✓ Всё прошло чисто — перезагрузись, когда будет удобно.", text)
        self.assertNotIn("перезагрузка не нужна", text)
        # What to fix before the next try, not before a reboot: an update that never began, and one that stopped
        # before a part of it for want of room; F is not a key here.
        space_fix = [{"key": "space", "label": "освободить место на диске", "argv": ["sudo", "pacman", "-Sc"],
                      "how": "sudo pacman -Sc; sudo journalctl --vacuum-size=200M"}]
        stopped = "мало места на диске для части обновления (…) — её не ставил: освободи место (F) и обнови ещё раз"
        for res, again in (({"started": False}, True),
                           ({"started": True, "space": {"stopped": True}, "warnings": [stopped]}, True),
                           ({"started": True, "space": {"stopped": False}}, False)):
            out.clear()
            auto.print_summary(dict({"changed": [], "added": [], "removed": [], "problems": [], "warnings": [],
                                     "notes": [], "ok": [], "verdict": 1, "log": "/x.log", "fixes": space_fix}, **res))
            text = "".join(msg for msg, _ in out)
            self.assertEqual("Исправь, потом запусти обновление снова" in text, again, text)
            self.assertEqual("Исправить до перезагрузки" in text, not again, text)
            self.assertNotIn("(F)", text)


class Stubs(Patching):
    """A stub arch-update (and whatever else a test needs) in PATH, no keyboard, nothing of the machine's own."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.env(PATH=self.bin + os.pathsep + os.environ["PATH"], T=self.tmp,
                 ARCH_UPDATE_AUTO_LOGDIR=os.path.join(self.tmp, "logs"))
        saved_stdin = os.dup(0)
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)                      # no keyboard
        os.close(null)
        self.addCleanup(os.close, saved_stdin)
        self.addCleanup(os.dup2, saved_stdin, 0)
        for name, value in (("unmounted_boot", lambda: []), ("sudo_asks_password", lambda: False),
                            ("installed_versions", lambda: {}), ("failed_units", lambda: []),
                            ("orphans", lambda: set()), ("display_manager", lambda: ""),
                            ("own_service", lambda: ""), ("battery", lambda: None)):
            self.patch(engine, name, value)
        # nothing of the machine's own pacman: its log (CI's container has one, from installing the test's
        # dependencies), its hooks and snapshots (they would make the space check look at this machine's disk)
        self.patch(engine, "PACMAN_LOG", os.path.join(self.tmp, "no-pacman.log"))
        without_snapshots(self, self.tmp)

    def stub(self, name, text):
        write(os.path.join(self.bin, name), text)

    def run_update(self, view=None, **kw):
        class View(engine.TerminalView):
            def out(self, data):
                pass
        status, res, responder = engine.run_update(view or View(), cmd="fake-update", **kw)
        engine.LOG.txt.close()
        engine.LOG.raw.close()
        with open(engine.LOG.path, encoding="utf-8") as f:
            return status, res, f.read()


class SpaceBeforeTheUpdate(Stubs):
    """The Chromebook of 2026-11-02: btrfs with snap-pac, pacman counted 7 MiB ("Net Upgrade Size") but the
    snapshot kept every replaced file, and the transaction ran out of room halfway. Now the room is looked at when
    pacman asks, counted as the snapshot makes it: too little, and pacman gets "n" — nothing changes, and F frees
    room."""

    # pacman's last words before its question, as on that Chromebook
    UPDATE = r"""#!/bin/bash
echo ":: Starting full system upgrade..."
echo "resolving dependencies..."
echo
echo "Packages (3) linux-7.2.14.arch1-1  linux-firmware-20261101-1  wine-11.2-1"
echo
echo "Total Download Size:    673.20 MiB"
echo "Total Installed Size:  1293.45 MiB"
echo "Net Upgrade Size:         7.15 MiB"
echo
read -rp ":: Proceed with installation? [Y/n] " ans
echo "answer=$ans"
[ "$ans" = n ] && exit 1
echo "installing"
"""

    def setUp(self):
        super().setUp()
        self.free = 1200 * 2 ** 20
        self.patch(engine, "mount_of", lambda path: ("btrfs", "/dev/mmcblk0p3"))
        self.patch(engine, "root_snapshots", lambda: "snapper")
        self.patch(engine.shutil, "disk_usage", lambda path: types.SimpleNamespace(free=self.free, total=0, used=0))
        self.stub("fake-update", self.UPDATE)

    def test_too_little_room_with_a_snapshot_stops_before_anything_changes(self):
        status, res, log = self.run_update()
        self.assertIn("answer=n", log)
        self.assertNotIn("installing", log)
        self.assertEqual((res["started"], res["verdict"]), (False, 1))
        # what matters first, then the facts: 1200 MiB free, 1293 + 673 + 256 MiB needed
        self.assertEqual(res["warnings"][0], "мало места на диске — обновление не начинал, система не менялась: "
                                             "свободно 1,2 ГБ, а обновлению нужно около 2,2 ГБ (не хватает 1023 МБ; "
                                             "снимки snapper хранят старые версии файлов, пока ставятся новые)")
        self.assertEqual([f["key"] for f in res["fixes"]], ["space"])
        need = int(res["fixes"][0]["args"][0])
        self.assertGreater(need, (1293 + 673) * 2 ** 20)            # every new file and the downloads
        self.assertIn("МЕСТО]", log)
        saved = engine.read_json(engine.summary_path(res["log"]))
        self.assertEqual((saved["space"]["need"], saved["space"]["tool"]), (need, "snapper"))
        self.assertEqual(engine.last_update()["space"]["tool"], "snapper")      # kept when it is read back
        # F freed the room: the summary says so, F is gone, the update can run again
        self.free = 5 * 2 ** 30
        data = engine.space_freed(res["log"])
        self.assertEqual((data["warnings"], data.get("space")), ([], None))
        self.assertTrue(any(o.startswith("место освобождено") for o in data["ok"]))
        self.assertEqual(engine.fix_commands(data), [])

    def test_enough_room_or_no_snapshot_goes_on(self):
        self.free = 3 * 2 ** 30
        _, res, log = self.run_update()
        self.assertIn("answer=y", log)
        self.assertTrue(res["started"])
        self.free = 1200 * 2 ** 20
        # no snapshot of / at all, none there and none taken: pacman's own count holds
        self.patch(engine, "root_snapshots", lambda: None)
        _, res, log = self.run_update()
        self.assertIn("answer=y", log)

    def test_the_demo_never_checks(self):
        _, res, log = self.run_update(demo=True)
        self.assertIn("answer=y", log)

    def signs(self):
        """The real root_snapshots, with snapper's list of configs, its folder and Timeshift's settings in the temp
        folder (nothing there yet)."""
        self.patch(engine, "root_snapshots", self.REAL_ROOT_SNAPSHOTS)
        conf, snaps = os.path.join(self.tmp, "conf.d-snapper"), os.path.join(self.tmp, "dot-snapshots")
        timeshift = os.path.join(self.tmp, "timeshift.json")
        self.patch(engine, "SNAPPER_CONF", conf)
        self.patch(engine, "SNAPSHOTS_DIR", snaps)
        self.patch(engine, "TIMESHIFT_CONF", timeshift)
        return conf, snaps, timeshift

    def stopped(self):
        """Through a whole run (the stub's pacman question): (stopped, what it said first), (False, "") if it went
        on."""
        _, res, log = self.run_update()
        if "answer=n" not in log:
            return False, ""
        return not res["started"], res["warnings"][0]

    def test_snapshots_there_already_count_without_a_hook(self):
        """archinstall's "Snapper" (a root config with timeline snapshots, no snap-pac), snapshots in /.snapshots,
        Timeshift in BTRFS mode: every file the update replaces stays in them, a hook or not."""
        conf, snaps, timeshift = self.signs()
        self.assertEqual(self.stopped(), (False, ""))                   # nothing: pacman's own count holds
        write(conf, 'SNAPPER_CONFIGS="home"\n', 0o644)                 # /home only: no update replaces files there
        self.assertEqual(self.stopped(), (False, ""))
        write(conf, '## Path: System/Snapper\n# List of snapper configurations.\nSNAPPER_CONFIGS="root home"\n',
              0o644)
        went, said = self.stopped()
        self.assertTrue(went)
        self.assertIn("снимки snapper хранят старые версии файлов", said)
        write(conf, 'SNAPPER_CONFIGS=""\n', 0o644)                     # as the snapper package installs it
        os.makedirs(snaps)
        self.assertEqual(self.REAL_ROOT_SNAPSHOTS(), None)              # an empty folder holds nothing
        os.makedirs(os.path.join(snaps, "1"))
        went, said = self.stopped()
        self.assertTrue(went)
        self.assertIn("снимки системы хранят", said)                    # not snapper's for all we know
        shutil.rmtree(snaps)
        write(timeshift, '{\n  "backup_device_uuid" : "1c3f",\n  "btrfs_mode" : "true",\n  "count_daily" : "5"\n}\n',
              0o644)                                                     # Timeshift writes every value as text
        went, said = self.stopped()
        self.assertTrue(went)
        self.assertIn("снимки Timeshift хранят", said)
        write(timeshift, '{"btrfs_mode": "false"}', 0o644)               # RSYNC mode: copies, nothing shared
        self.assertEqual(self.stopped(), (False, ""))

    def test_which_signs_count(self):
        conf, snaps, timeshift = self.signs()
        real = self.REAL_ROOT_SNAPSHOTS
        for text, tool in (('SNAPPER_CONFIGS="home"\n', None), ("SNAPPER_CONFIGS='root'\n", "snapper"),
                           ('SNAPPER_CONFIGS="root" # one\n', "snapper"), ("SNAPPER_CONFIGS=root\n", "snapper"),
                           ('SNAPPER_CONFIGS="home root"\nSNAPPER_CONFIGS=""\n', None),     # the last one counts
                           ('#SNAPPER_CONFIGS="root"\n', None), ('SNAPPER_CONFIGS="root\n', "snapper")):
            write(conf, text, 0o644)
            self.assertEqual(real(), tool, text)
        write(conf, 'SNAPPER_CONFIGS="home"\n', 0o644)
        os.makedirs(os.path.join(snaps, "1"))
        self.assertEqual(real(), "snapper")                             # snapper's own folder of / (another name)
        os.chmod(snaps, 0o700)
        self.addCleanup(os.chmod, snaps, 0o755)
        os.rmdir(os.path.join(snaps, "1"))
        os.chmod(snaps, 0o000)                                          # root's only, as snapper makes it (0750)
        if not os.access(snaps, os.R_OK):
            self.assertEqual(real(), "snapper")                         # cannot look: there may be some
        os.chmod(snaps, 0o755)
        self.assertEqual(real(), None)
        for text in ('{"btrfs_mode": true}', '{"btrfs_mode": "True"}'):
            write(timeshift, text, 0o644)
            self.assertEqual(real(), "timeshift", text)
        for text in ('{"btrfs_mode": 1}', '["btrfs_mode"]', "{broken", '{"btrfs_mode": "false"}'):
            write(timeshift, text, 0o644)
            self.assertEqual(real(), None, text)
        # snap-pac installed, no snapper config for / and nothing else (space-space-4): no snapshot is taken
        hooks = os.path.join(self.tmp, "hooks")
        os.makedirs(hooks)
        self.patch(engine, "HOOK_DIRS", (hooks,))
        write(os.path.join(hooks, "05-snap-pac-pre.hook"),
              "[Action]\nWhen = PreTransaction\nExec = /usr/share/libalpm/scripts/snap-pac pre\n", 0o644)
        write(conf, 'SNAPPER_CONFIGS=""\n', 0o644)
        self.assertEqual(real(), None)
        self.assertEqual(self.stopped(), (False, ""))
        # timeshift-autosnap's own hook (0.10.0, as the AUR package ships it)
        write(os.path.join(hooks, "00-timeshift-autosnap.hook"),
              "[Trigger]\nOperation = Upgrade\nType = Package\nTarget = *\n\n[Action]\nDescription = Creating "
              "Timeshift snapshot before upgrade...\nDepends = timeshift\nWhen = PreTransaction\nExec = "
              "/usr/bin/timeshift-autosnap\nAbortOnFail\n", 0o644)
        self.assertEqual(real(), "timeshift")
        write(os.path.join(hooks, "00-timeshift-autosnap.hook"),
              "[Action]\nWhen = PreTransaction\nExec = /usr/bin/btrfs subvolume snapshot -r / /snaps/pre\n", 0o644)
        self.assertEqual(real(), "btrfs")
        # every sign at once, on a root that is not btrfs: never
        write(conf, 'SNAPPER_CONFIGS="root"\n', 0o644)
        write(timeshift, '{"btrfs_mode": "true"}', 0o644)
        self.patch(engine, "mount_of", lambda path: ("ext4", "/dev/sda2"))
        self.assertEqual(real(), None)
        self.assertEqual(self.stopped(), (False, ""))

    def test_the_texts_say_what_is_missing_and_who_keeps_the_files(self):
        gib, mib = 2 ** 30, 2 ** 20
        space = {"free": int(1.21 * gib), "need": int(1.24 * gib), "snapshots": True, "tool": "snapper"}
        # free and need round to the same: the shortfall says it all the same
        self.assertEqual(engine.space_text(space),
                         "мало места на диске — обновление не начинал, система не менялась: свободно 1,2 ГБ, а "
                         "обновлению нужно около 1,2 ГБ (не хватает 31 МБ; снимки snapper хранят старые версии "
                         "файлов, пока ставятся новые)")
        self.assertTrue(engine.space_text(space).startswith(engine.SPACE_HEAD))
        self.assertIn("снимки Timeshift хранят", engine.space_text(dict(space, tool="timeshift")))
        for tool in ("btrfs", None, 5, ["snapper"]):
            self.assertIn("снимки системы хранят", engine.space_text(dict(space, tool=tool)))
        self.assertIn("(не хватает 1 МБ)", engine.space_facts({"free": 10 * mib, "need": 10 * mib + 1}))
        self.assertIn("не хватает 1 МБ", engine.space_facts({"free": True, "need": "x"}))     # read back broken
        # a summary of another shape: the tool only as text
        d = engine.normal_summary({"space": {"need": 5, "tool": "timeshift", "free": "x", "stopped": True}})
        self.assertEqual(d["space"], {"need": 5, "tool": "timeshift", "stopped": True})
        self.assertNotIn("tool", engine.normal_summary({"space": {"need": 5, "tool": ["snapper"]}})["space"])

    def test_sizes_and_hooks(self):
        text = ("Packages (1) a-1\n\nTotal Installed Size:  1.50 GiB\n\n:: Proceed with installation? [Y/n] "
                "\nPackages (2) b-1 c-1\n\nTotal Download Size:  10.00 MiB\nTotal Installed Size:  20.00 MiB\n")
        self.assertEqual(engine.pacman_sizes(text), {"download": 10 * 2 ** 20, "installed": 20 * 2 ** 20})
        self.assertIsNone(engine.pacman_sizes("nothing here"))
        hooks = os.path.join(self.tmp, "hooks")
        etc = os.path.join(self.tmp, "etc-hooks")
        os.makedirs(hooks)
        # snap-pac 3's own hooks (their [Action] parts, as shipped)
        write(os.path.join(hooks, "05-snap-pac-pre.hook"),
              "[Trigger]\nOperation = Upgrade\nType = Package\nTarget = *\n\n[Action]\nDescription = Performing "
              "snapper pre snapshots for the following configurations...\nDepends = snap-pac\nWhen = PreTransaction\n"
              "Exec = /usr/share/libalpm/scripts/snap-pac pre\nNeedsTargets\nAbortOnFail\n", 0o644)
        write(os.path.join(hooks, "10-snap-pac-removal.hook"),
              "[Trigger]\nOperation = Remove\nType = Package\nTarget = snap-pac\n\n[Action]\nDepends = snap-pac\n"
              "When = PreTransaction\nExec = /usr/bin/bash -c \"rm -f /tmp/snap-pac-pre_*\"\n", 0o644)
        write(os.path.join(hooks, "zz-snap-pac-post.hook"),
              "[Action]\nWhen = PostTransaction\nExec = /usr/share/libalpm/scripts/snap-pac post\n", 0o644)
        write(os.path.join(hooks, "60-other.hook"), "[Action]\nWhen = PostTransaction\nExec = /bin/snapper\n",
              0o644)
        root_config = os.path.join(self.tmp, "snapper-root")
        ini = os.path.join(self.tmp, "snap-pac.ini")
        self.patch(engine, "HOOK_DIRS", (hooks, etc))
        self.patch(engine, "SNAPPER_ROOT", root_config)
        self.patch(engine, "SNAP_PAC_INI", ini)
        self.assertEqual(self.REAL_HOOKS(), [])               # snapper has no config for / : snap-pac snaps nothing
        write(root_config, 'SUBVOLUME="/"\n', 0o644)
        self.assertEqual(self.REAL_HOOKS(), ["05-snap-pac-pre.hook"])
        write(ini, "[root]\nsnapshot = no\n", 0o644)            # switched off in snap-pac.ini
        self.assertEqual(self.REAL_HOOKS(), [])
        os.remove(ini)
        os.makedirs(etc)
        os.symlink(os.devnull, os.path.join(etc, "05-snap-pac-pre.hook"))     # switched off by the user
        self.assertEqual(self.REAL_HOOKS(), [])               # and its removal hook takes no snapshot
        write(os.path.join(etc, "00-timeshift-autosnap.hook"),
              "[Action]\nWhen = PreTransaction\nExec = /usr/bin/timeshift-autosnap\nAbortOnFail\n", 0o644)
        self.assertEqual(self.REAL_HOOKS(), ["00-timeshift-autosnap.hook"])

    # pacman's own check (CheckSpace) on a / without snapshots, as pacman 7.1 refused on ext4: after the download
    # (DOWNLOADED: it checks the transaction then, its progress first), or the downloads themselves
    REFUSED = r"""#!/bin/bash
echo ":: Starting full system upgrade..."
echo
echo "Packages (1) bigpkg-2-1"
echo
echo "Total Download Size:   $DL"
echo "Total Installed Size:  3072.00 MiB"
echo "Net Upgrade Size:      3071.00 MiB"
echo
read -rp ":: Proceed with installation? [Y/n] " ans
echo "answer=$ans"
if [ -n "$DOWNLOADED" ]; then
    echo ":: Retrieving packages..."
    for i in $(seq 1 400); do printf ' bigpkg-2-1-any downloading...      %s%%\r' $((i / 4)); done
    echo
    echo "(0/1) checking available disk space                [----------------------]   0%"
    echo "(1/1) checking available disk space                [######################] 100%"
fi
echo "error: Partition $MOUNT too full: $NEEDED blocks needed, $FREE blocks free"
[ -n "$DOWNLOADED" ] && echo "error: not enough free disk space"
echo "error: failed to commit transaction (not enough free disk space)"
echo "==> ERROR: An error has occurred during the update process"
exit 5
"""

    def refused(self, mount="/", downloaded=True, needed=791297, free=655328, dl="0.10 MiB"):
        self.patch(engine, "root_snapshots", lambda: None)              # no snapshots: pacman's own count holds
        self.env(MOUNT=mount, DOWNLOADED="1" if downloaded else "", NEEDED=str(needed), FREE=str(free), DL=dl)
        self.stub("fake-update", self.REFUSED)
        _, res, log = self.run_update()
        self.assertIn("answer=y", log)
        return res

    def test_a_pacman_that_found_too_little_room_itself(self):
        """rvC-5: pacman refused the transaction itself ("Partition / too full: N blocks needed, M blocks free"), and
        the summary said the space fix needs 2 GiB whatever pacman said: with 2.5 GiB free and 3 GiB needed it said
        too little room and offered no F; with less, F stopped at 2 GiB and the next update was refused again. Now
        pacman's own count: its blocks (its cushion in them), the downloads again when it refused after them (F's
        pacman -Sc removes them, the next update downloads them again), or the update's own growth after its
        downloads when it refused those, and the hooks' margin. The text says the shortfall."""
        bsize, mib = os.statvfs("/").f_bsize, 2 ** 20
        res = self.refused()
        need, free = 791297 * bsize + int(0.10 * mib) + engine.SPACE_MARGIN, 655328 * bsize
        self.assertEqual((res["started"], res["verdict"], res["problems"]), (False, 1, []))
        self.assertEqual(res["space"], {"need": need, "free": free})
        self.assertEqual(res["warnings"], ["мало места на диске — pacman не начал обновление, система не менялась: "
                                           + engine.space_facts({"need": need, "free": free})])
        self.assertIn("не хватает", res["warnings"][0])
        self.assertEqual([(f["key"], f["args"][0]) for f in res["fixes"]], [("space", str(need))])
        self.assertTrue(engine.space_freed(res["log"])["warnings"] == [])   # F made room: the summary says so
        # after the download (1.5 GiB, as big as what it installs): the downloads come again
        res = self.refused(needed=398081, free=157170, dl="1536.04 MiB")
        self.assertEqual(res["space"]["need"], 398081 * bsize + int(1536.04 * mib) + engine.SPACE_MARGIN)
        # the downloads themselves did not fit: they, and what the update grows by after them
        res = self.refused(downloaded=False, needed=398347, free=307197, dl="1536.04 MiB")
        self.assertEqual(res["space"]["need"], 398347 * bsize + 3071 * mib + engine.SPACE_MARGIN)
        self.assertEqual(res["space"]["free"], 307197 * bsize)
        # another file system: said, and no space fix for / (it would not help)
        res = self.refused(mount=self.tmp, needed=300, free=44)
        self.assertEqual(res["warnings"], [f"мало места на диске на {self.tmp} — pacman не начал обновление, система "
                                           f"не менялась: не хватает {engine.size_text(-(-256 * bsize // mib) * mib)}"])
        self.assertNotIn("space", res)
        self.assertEqual(res["fixes"], [])
        # pacman said only that there was not enough room: the space fix's own amount
        self.stub("fake-update", "#!/bin/bash\necho 'error: not enough free disk space'\n"
                                 "echo 'error: failed to commit transaction (not enough free disk space)'\nexit 5\n")
        _, res, _ = self.run_update()
        self.assertEqual((res["started"], res["verdict"], res["warnings"]), (False, 1, [engine.FULL_BEFORE]))
        self.assertEqual((res["space"]["need"], [f["key"] for f in res["fixes"]]),
                         (fixes.space.AFTER_FULL, ["space"]))

    def test_a_manual_run_is_warned_and_answers_itself(self):
        class View(engine.TerminalView):
            said = []

            def out(self, data):
                pass

            def message(self, msg, color=None):
                View.said.append(msg)
                if "ВНИМАНИЕ" in msg:
                    engine.RESPONDER.user_input(b"n\r")       # the user reads it and says no
        status, res, log = self.run_update(View(), manual=True)
        warned = [m for m in View.said if "ВНИМАНИЕ: мало места на диске" in m]
        self.assertEqual(len(warned), 1, View.said)
        # the same facts as the stop says them: the shortfall, who keeps the old files
        self.assertIn("ВНИМАНИЕ: мало места на диске: свободно 1,2 ГБ, а обновлению нужно около 2,2 ГБ (не хватает "
                      "1023 МБ; снимки snapper хранят старые версии файлов, пока ставятся новые). Ответь n", warned[0])
        self.assertIn("ручной режим: предупредил", log)
        self.assertEqual((res["started"], [f["key"] for f in res["fixes"]]), (False, ["space"]))
        self.assertTrue(res["warnings"][0].startswith("мало места на диске — обновление не начинал"), res["warnings"])


SpaceBeforeTheUpdate.REAL_HOOKS = staticmethod(engine.snapshot_hooks)
SpaceBeforeTheUpdate.REAL_ROOT_SNAPSHOTS = staticmethod(engine.root_snapshots)


class ServicesRun(Stubs):
    """The whole question through a real pty: the setting decides what arch-update gets typed."""

    # arch-update 4.4's restart_services.sh, as it shows (colours and all), with what systemctl would say
    UPDATE = r"""#!/bin/bash
b="\e[1m" bl="\e[1;34m" g="\e[1;32m" y="\e[1;33m" o="\e[0m"
echo -e "${bl}==>${o}${b} Services:\nThe following services require a post upgrade restart\n${o}"
i=1
for s in $UNITS; do echo "$i - $s"; i=$((i + 1)); done
echo
q='Select the service(s) to restart (e.g. 1 3 5), select 0 to restart them all or press "enter" '
q+='to continue without restarting the service(s):'
read -rp $"$(echo -e "${bl}->${o}${b} ${q}${o} ")" -a ans
echo
echo "answer=${ans[*]}"
set -- $UNITS
if [ "${ans[0]}" = 0 ]; then
    echo -e "${g}==>${o}${b} Service(s) restarted successfully\n${o}"
elif [ -n "${ans[*]}" ]; then
    for n in "${ans[@]}"; do echo -e "${g}==>${o}${b} The ${!n} service has been successfully restarted${o}"; done
    echo -e "\n${g}==>${o}${b} Service(s) restarted successfully\n${o}"
else
    echo -e "${y}==> WARNING:${o}${b} The service(s) restart hasn't been performed\n${o}"
fi
"""

    def go(self, restart, units):
        os.makedirs(engine.STATE_DIR, exist_ok=True)
        write(engine.SETTINGS, json.dumps({"restart_services": restart}), 0o600)
        self.addCleanup(os.remove, engine.SETTINGS)
        self.env(UNITS=" ".join(units))
        self.stub("fake-update", self.UPDATE)
        return self.run_update()

    def test_setting_on(self):
        status, res, log = self.go(True, ["cups.service", "dbus-broker.service", "sshd.service"])
        self.assertIn("answer=1 3", log)
        self.assertEqual(res["services"]["restarted"], ["cups.service", "sshd.service"])
        self.assertEqual(res["services"]["later"], ["dbus-broker.service"])
        self.assertIn("перезапущены сервисы: cups, sshd", res["ok"])
        self.assertIn("dbus-broker перезапустится после перезагрузки — на ходу его не трогаю", res["notes"])
        self.assertFalse(any("сервисы" in w for w in res["warnings"]), res["warnings"])
        with open(engine.summary_path(res["log"]), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["services"]["restarted"], ["cups.service", "sshd.service"])

    def test_setting_on_all_safe(self):
        status, res, log = self.go(True, ["cups.service", "sshd.service"])
        self.assertIn("answer=0", log)
        self.assertEqual(res["services"]["restarted"], ["cups.service", "sshd.service"])

    def test_setting_off(self):
        status, res, log = self.go(False, ["cups.service", "sshd.service"])
        self.assertIn("answer=\n", log)
        self.assertEqual(res["services"]["waiting"], ["cups.service", "sshd.service"])
        self.assertIn("сервисы ждут перезапуска: cups, sshd", res["warnings"])
        self.assertEqual(res["verdict"], 1)

    def test_the_demo_never_restarts(self):
        os.makedirs(engine.STATE_DIR, exist_ok=True)
        write(engine.SETTINGS, json.dumps({"restart_services": True}), 0o600)
        self.addCleanup(os.remove, engine.SETTINGS)
        self.env(UNITS="cups.service")
        self.stub("fake-update", self.UPDATE)
        status, res, log = self.run_update(demo=True)
        self.assertIn("answer=\n", log)


class Probe(Stubs):
    """sudo asks for a password (the Chromebooks): only the update's own terminal session has a ticket, so the
    look as root into the closed /boot is taken there, by the wrapper, right after arch-update. arch-update's
    exit status comes through as it was; nothing of the look shows on the screen or in the journal."""

    def setUp(self):
        super().setUp()
        self.patch(engine, "sudo_asks_password", lambda: True)
        boot = os.path.join(self.tmp, "boot")
        os.makedirs(boot)
        self.kernel_file, self.image = os.path.join(boot, "vmlinuz-linux"), os.path.join(boot, "initramfs-linux.img")
        for f in (self.kernel_file, self.image):
            write(f, "x" * 64, 0o644)
        os.chmod(boot, 0o000)
        self.addCleanup(os.chmod, boot, 0o700)
        if os.access(self.kernel_file, os.F_OK):
            self.skipTest("running as root: every folder is open")
        # what root sees in the folder; the image comes with the update
        write(os.path.join(self.tmp, "root-sees"), f"64 {self.kernel_file}\n", 0o644)
        self.stub("sudo", '#!/bin/bash\ncase "$1" in\n'
                          '-n) shift; [ -f "$T/ticket" ] || exit 1\n    case "$1" in ""|-v|true) exit 0 ;; esac\n'
                          '    exec "$@" ;;\n'
                          '-v) [ -f "$T/ticket" ] && exit 0\n'
                          '    read -rsp "[sudo] password for tester: " pw; echo\n'
                          '    [ "$pw" = secret ] && touch "$T/ticket" || { echo "Sorry, try again."; exit 1; } ;;\n'
                          '*) if [ ! -f "$T/ticket" ]; then read -rsp "[sudo] password for tester: " pw; echo\n'
                          '    [ "$pw" = secret ] && touch "$T/ticket" || exit 1; fi\n    exec "$@" ;;\n'
                          'esac\n')
        # root's view of the closed folder, the image's kernel, and sbctl's verdict
        self.stub("stat", '#!/bin/bash\nf=${!#}\nwhile read -r size path; do\n'
                          '  [ "$path" = "$f" ] && { echo "size $size $f"; exit 0; }\ndone < "$T/root-sees"\nexit 1\n')
        self.stub("lsinitcpio", f'#!/bin/bash\ngrep -qxF "64 $1" "$T/root-sees" || exit 1\n'
                                f'echo "usr/lib/modules/{KVER}/modules.dep"\n')
        self.stub("sbctl", f'#!/bin/bash\n[ "$1" = verify ] && echo "✓ {self.kernel_file} is signed"\n')
        self.patch(engine, "kernel_packages", lambda: {"linux": KVER})
        self.patch(engine, "preset_files", lambda pkg: [("kernel", self.kernel_file), ("image", self.image)])
        self.patch(engine, "secure_boot_on", lambda: True)
        self.patch(engine, "running_kernel", lambda: KVER)
        self.patch(engine, "dkms_built", lambda: {})
        self.patch(tempfile, "tempdir", self.tmp)

    def view(self):
        class View(engine.TerminalView):
            shown = b""

            def out(self, data):
                View.shown += bytes(data)

            def handover(self, why, line):
                engine.RESPONDER.user_input(b"secret\r")
        return View()

    def test_the_closed_boot_is_looked_into_after_the_update(self):
        self.stub("fake-update", '#!/bin/bash\necho "==> Updating Packages..."\n'
                                 f'echo "64 {self.image}" >> "$T/root-sees"\necho "==> The update has been applied"\n')
        view = self.view()
        status, res, log = self.run_update(view)
        self.assertEqual(status, 0)
        self.assertEqual(res["problems"], [])
        self.assertIn("ядро и initramfs на месте", res["ok"])
        self.assertIn("подпись Secure Boot в порядке", res["ok"])
        self.assertEqual(res["warnings"], [])
        self.assertIn("ПРОВЕРКА] после обновления посмотрел с sudo: файлов загрузки 2, initramfs 1, подписи", log)
        for said in ("sudo-ok", "size 64", "is signed", "image 0"):
            self.assertNotIn(said, log)
            self.assertNotIn(said.encode(), type(view).shown)
        self.assertEqual(glob.glob(os.path.join(self.tmp, "arch-update-probe-*")), [])

    def test_the_exit_status_is_kept(self):
        self.stub("fake-update", '#!/bin/bash\necho "==> ERROR: An error has occurred during the update process"\n'
                                 'exit 5\n')
        status, res, _ = self.run_update(self.view())
        self.assertEqual(status, 5)
        self.assertTrue(any("кодом 5" in p for p in res["problems"]))

    def test_killed_by_a_signal_it_stays_killed_by_it(self):
        self.stub("fake-update", '#!/bin/bash\nkill -TERM $$\nsleep 5\n')
        status, _, _ = self.run_update(self.view(), summary=False)
        self.assertEqual(status, 15)

    def test_fixes_run_in_one_session_and_are_looked_at_right_after(self):
        """F: the catalogue's root shell asks for the password once, runs the fixes with their copies and checks,
        and the look as root comes right after it, in the same session."""
        import pexpect
        out, result = os.path.join(self.tmp, "fix.probe"), os.path.join(self.tmp, "fix.result")
        self.stub("mountpoint", '#!/bin/bash\ntest -e "$T/mounted"\n')
        self.stub("mount", f'#!/bin/bash\n: >"$T/mounted"\necho "64 {self.image}" >>"$T/root-sees"\n')
        plan = engine.fix_commands({"boot": [{"kind": "unmounted", "target": "/boot", "text": "t"}]})
        self.assertEqual([f["key"] for f in plan], ["mount"])
        write(result, "", 0o600)
        argv = engine.fixes_command(plan, out, result)
        child = pexpect.spawn(argv[0], argv[1:], env=engine.child_env(), timeout=20)
        child.expect("password for tester")
        child.sendline("secret")
        child.expect(pexpect.EOF)
        child.close()
        self.assertEqual(child.exitstatus, fixes.OK)
        self.assertEqual(fixes.read_results(result), [("mount", "ok")])
        probe = engine.read_probe(out)
        self.assertEqual(probe["sizes"], {self.kernel_file: 64, self.image: 64})
        self.assertEqual(probe["images"], {self.image: (0, {KVER})})
        self.assertIn("is signed", probe["sbctl"])
        log = os.path.join(self.tmp, "2026-11-03_10-00-00.log")
        write(log, "", 0o644)
        self.assertEqual(engine.recheck_boot(log, probe=out), [])
        # a fix that fails is put back and said so; the look still comes (the ticket from before still holds)
        os.remove(os.path.join(self.tmp, "mounted"))
        self.stub("mount", "#!/bin/bash\necho 'mount: /boot: special device does not exist.'\nexit 32\n")
        write(result, "", 0o600)
        argv = engine.fixes_command(plan, out, result)
        child = pexpect.spawn(argv[0], argv[1:], env=engine.child_env(), timeout=20)
        child.expect(pexpect.EOF)
        child.close()
        self.assertEqual(child.exitstatus, fixes.ROLLED_BACK)
        self.assertEqual(fixes.read_results(result), [("mount", "rolledback")])
        self.assertIsNotNone(engine.read_probe(out))

    def test_a_long_fix_keeps_its_password(self):
        """The space fix may wait minutes for an answer and for btrfs: F asks for the password once, first, and
        keeps the ticket fresh while the fixes run, so the look after them still sees the closed /boot."""
        argv = engine.fixes_command(engine.fix_commands({"boot": [{"kind": "unmounted", "target": "/boot",
                                                                    "text": "t"}]}), "/dev/null")
        self.assertIn("sudo -v || exit 125", argv[2])
        self.patch(engine, "sudo_asks_password", lambda: False)
        argv = engine.fixes_command(engine.fix_commands({"boot": [{"kind": "unmounted", "target": "/boot",
                                                                    "text": "t"}]}), "/dev/null")
        self.assertNotIn("sudo -v || exit 125", argv[2])

    def test_without_a_ticket_the_look_fails_silently(self):
        self.stub("fake-update", '#!/bin/bash\nrm -f "$T/ticket"\necho "==> The update has been applied"\n')
        view = self.view()
        status, res, log = self.run_update(view)
        self.assertEqual(status, 0)
        self.assertNotIn("ПРОВЕРКА]", log)
        self.assertEqual(log.count("ТЕБЕ] запрос пароля"), 1)          # asked once, at the start, never again
        self.assertTrue(any("sudo ls -l /boot" in w for w in res["warnings"]), res["warnings"])
        self.assertTrue(any("sbctl verify" in w for w in res["warnings"]), res["warnings"])
        # with a pacman.log that says this update changed no kernel and built no initramfs, that is enough
        write(engine.PACMAN_LOG, "[2026-11-03T06:31:05+0000] [ALPM] upgraded python (3.13.1-1 -> 3.13.2-1)\n",
              0o644)
        status, res, log = self.run_update(self.view())
        self.assertFalse(any("sudo ls -l /boot" in w for w in res["warnings"]), res["warnings"])
        self.assertIn("ядро и initramfs этим обновлением не менялись", res["ok"])


class SudoOnce(unittest.TestCase):
    """A machine whose sudo asks for a password (the laptops): asked once, at the start, through
    the handover; the run then continues with a fresh ticket and its exit status comes through,
    and the loop that kept the ticket fresh ends with it."""

    @staticmethod
    def running_with(tmp):
        """(pid, command name) of the live processes whose environment has T=tmp: what this test started."""
        found = []
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{pid}/environ", "rb") as f:
                    env = f.read().split(b"\0")
                with open(f"/proc/{pid}/stat", "rb") as f:
                    stat = f.read()
            except OSError:
                continue
            if os.fsencode("T=" + tmp) in env and stat[stat.rfind(b")") + 2:][:1] != b"Z":
                found.append((int(pid), stat[stat.find(b"(") + 1:stat.rfind(b")")].decode()))
        return found

    def tearDown(self):
        for pid, _ in self.running_with(getattr(self, "tmp", "/nonexistent")):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        shutil.rmtree(getattr(self, "tmp", "/nonexistent"), ignore_errors=True)

    def test_password_once_then_the_update_runs(self):
        tmp = self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "bin"))
        without_snapshots(self, tmp)
        scripts = {
            # fake sudo: "-n …" succeeds only with a ticket, "-v" asks for the password
            "sudo": '#!/bin/bash\ncase "$1" in\n-n) [ -f "$T/ticket" ] ;;\n'
                    '-v) read -rsp "[sudo] password for tester: " pw; echo\n'
                    '    [ "$pw" = secret ] && touch "$T/ticket" || { echo "Sorry, try again."; exit 1; } ;;\nesac\n',
            "fake-update": '#!/bin/bash\n[ -f "$T/ticket" ] && echo "ticket ok"\n'
                           'read -rp "==> Proceed with update? [Y/n] " a; echo "answer=$a"; exit 3\n',
        }
        for name, text in scripts.items():
            path = os.path.join(tmp, "bin", name)
            with open(path, "w") as f:
                f.write(text)
            os.chmod(path, 0o755)
        env = {"PATH": os.path.join(tmp, "bin") + ":" + os.environ["PATH"], "T": tmp}
        saved_env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        saved_stdin = os.dup(0)
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)                      # no keyboard: the handover below types for the user

        def restore():
            os.dup2(saved_stdin, 0)
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        self.assertTrue(engine.sudo_asks_password())

        class View(engine.TerminalView):
            asked = []

            def out(self, data):
                pass

            def handover(self, why, line):
                self.asked.append((why, line, engine.RESPONDER.secret))
                engine.RESPONDER.user_input(b"secret\r")
        real_unmounted = engine.unmounted_boot
        self.addCleanup(lambda: setattr(engine, "unmounted_boot", real_unmounted))
        engine.unmounted_boot = lambda: []    # whatever this test machine's fstab says
        view = View()
        # as in a second run in one process (the F fixes after an update): the work ignores SIGHUP (run_update does
        # once it started), so the end of the run's session does not end the loop that keeps the ticket fresh
        self.addCleanup(signal.signal, signal.SIGHUP, signal.signal(signal.SIGHUP, signal.SIG_IGN))
        status, _, _ = engine.run_update(view, cmd="fake-update", summary=False)
        engine.LOG.txt.close()
        engine.LOG.raw.close()
        with open(engine.LOG.path) as f:
            log = f.read()
        self.assertEqual(status, 3)
        # the loop that kept the ticket fresh is gone with the run: nothing renews it any more (with sudo's global
        # time stamp it would have kept sudo open without a password); a sleep of its may still end by itself
        time.sleep(0.5)
        self.assertEqual([comm for _, comm in self.running_with(tmp) if comm != "sleep"], [])
        self.assertEqual(len(View.asked), 1, View.asked)
        self.assertTrue(View.asked[0][2], "the password must be masked")
        self.assertIn("ticket ok", log)
        self.assertIn("answer=y", log)
        self.assertNotIn("secret", log)

        # a refused password: nothing has started, and the summary says exactly that
        View.asked.clear()
        os.remove(os.path.join(self.tmp, "ticket"))
        View.handover = lambda self, why, line: (View.asked.append(why), engine.RESPONDER.user_input(b"wrong\r"))
        status, res, _ = engine.run_update(View(), cmd="fake-update", summary=True)
        engine.LOG.txt.close()
        engine.LOG.raw.close()
        self.assertEqual(status, 125)
        self.assertFalse(res["started"])
        self.assertEqual(res["problems"], [])
        self.assertIn("не начиналось", res["warnings"][0])


class NothingDone(unittest.TestCase):
    """arch-update stops before it touches anything when "Proceed with update?" is answered no (exit 4)
    or another instance holds its lock (exit 17): the summary says the update did not start instead
    of sounding the alarm. Any other failure still counts as a problem."""

    def run_fake(self, script):
        path = os.path.join(tempfile.mkdtemp(), "fake-update")
        with open(path, "w") as f:
            f.write("#!/bin/bash\n" + script)
        os.chmod(path, 0o755)
        saved_stdin = os.dup(0)
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)                      # no keyboard
        os.close(null)
        self.addCleanup(os.close, saved_stdin)
        self.addCleanup(os.dup2, saved_stdin, 0)
        for name, value in (("unmounted_boot", lambda: []), ("sudo_asks_password", lambda: False)):
            self.addCleanup(setattr, engine, name, getattr(engine, name))
            setattr(engine, name, value)
        without_snapshots(self, os.path.dirname(path))

        class View(engine.TerminalView):
            def out(self, data):
                pass
        status, res, _ = engine.run_update(View(), cmd=path, summary=True)
        engine.LOG.txt.close()
        engine.LOG.raw.close()
        return status, res

    def test_another_instance_is_running(self):
        # what arch-update 4.4 prints (full_upgrade.sh); the engine has to answer "n"
        status, res = self.run_fake("echo \"==> WARNING: There's already a running instance of Arch-Update\"\n"
                                    "read -rp '-> Proceed anyway? [y/N] ' a\n"
                                    "[ \"$a\" = n ] || exit 99\n"
                                    "exit 17\n")
        self.assertEqual(status, 17)
        self.assertFalse(res["started"])
        self.assertEqual(res["problems"], [])
        self.assertIn("другое обновление", res["warnings"][0])
        self.assertIn("не перезагружайся", res["warnings"][0])     # it may be our own run, in pacman

    def test_the_update_was_declined(self):
        status, res = self.run_fake("exit 4\n")
        self.assertEqual(status, 4)
        self.assertFalse(res["started"])
        self.assertEqual(res["problems"], [])
        self.assertIn("отменено", res["warnings"][0])

    def test_a_failed_update_is_still_a_problem(self):
        status, res = self.run_fake("exit 5\n")          # pacman failed
        self.assertEqual(status, 5)
        self.assertTrue(res.get("started", True))
        self.assertTrue(any("кодом 5" in p for p in res["problems"]), res["problems"])


class CtrlC(Patching):
    """While pacman is in its transaction a Ctrl+C is not passed on (it would cut pacman off before its hooks): the
    view says so (held_ctrl_c: the installer's window has words of its own for it); after Ctrl+] it goes through."""

    def test_ctrl_c_waits_for_pacman(self):
        sent, held = [], []

        class View(engine.TerminalView):
            def out(self, data):
                pass

            def held_ctrl_c(self):
                held.append(True)
        self.patch(engine, "VIEW", View())
        self.patch(engine, "LOG", types.SimpleNamespace(event=lambda *a: None, text=lambda *a: None))
        self.patch(engine, "pacman_busy", lambda: True)
        r = engine.Responder(types.SimpleNamespace(send=sent.append, pid=0), stop_on_news=False, manual=False)
        r.user_input(b"\x03")
        self.assertEqual((sent, held), ([], [True]))
        r.user_input(b"\x1d")                  # Ctrl+]: the user takes over, and Ctrl+C goes through from now on
        r.user_input(b"\x03")
        self.assertEqual(sent, [b"\x03"])


class HalfAnswer(Patching):
    """Half an answer the user left in the installer's console: flushing our pty cannot drop it when sudo relays the
    keys through a pty of its own (use_pty), so the next answer kills that line first (^U), once. Never after the
    update's window closed on half an answer (detach): arch-update's "press enter" prompts read one key, ^U would
    be that key and the Enter after it would answer the next question; pacman asks again after "yn" instead."""

    def responder(self, sent):
        class View(engine.TerminalView):
            def out(self, data):
                pass
        self.patch(engine, "VIEW", View())
        self.patch(engine, "LOG", types.SimpleNamespace(event=lambda *a: None, text=lambda *a: None))
        self.patch(engine, "notify", lambda *a, **k: None)
        r = engine.Responder(types.SimpleNamespace(send=sent.append, pid=0), stop_on_news=False, manual=False)
        r.tail = ":: a-1-1 and b-1-1 are in conflict. Remove b? [y/N] "
        r.hand_over("конфликт пакетов")
        r.heard = True
        r.user_input(b"y")                      # typed, no Enter
        return r

    def test_the_next_answer_kills_the_line_first(self):
        sent = []
        r = self.responder(sent)
        r.stale_input = True                    # as the installer's window does, back from its console
        r.answer("конфликт пакетов", engine.NO, None)
        r.answer("pacman proceed", engine.YES, None)
        self.assertEqual(sent, [b"y", engine.KILL_LINE + engine.NO, engine.YES])

    def test_not_after_the_update_window_closed(self):
        sent = []
        r = self.responder(sent)
        r.detach()                              # the window closed on it
        r.answer("press enter to continue", engine.ENTER, None)
        self.assertEqual(sent, [b"y", engine.ENTER])


class Asking(Stubs):
    """The notification about a question is urgent: desktops keep such a one on the screen, over those that come
    later, until somebody closes it. So it goes with the question, however that ends."""

    def setUp(self):
        super().setUp()
        self.enterContext(warnings.catch_warnings())
        warnings.simplefilter("ignore", ResourceWarning)        # notify() does not wait for what it starts
        self.env(ARCH_UPDATE_AUTO_NOTIFY="1")
        self.stub("notify-send", """#!/bin/sh
echo "shown: $*" | head -n 1 >>"$T/desktop"
[ "$1" != -p ] || echo 7
""")
        self.stub("busctl", '#!/bin/sh\necho "$*" >>"$T/desktop"\n')

    def desktop(self, lines):
        """What the desktop was told so far; waits for that many lines."""
        end, told = time.time() + 10, []
        while len(told) < lines and time.time() < end:
            time.sleep(0.02)
            if os.path.exists(os.path.join(self.tmp, "desktop")):
                with open(os.path.join(self.tmp, "desktop"), encoding="utf-8") as f:
                    told = f.read().splitlines()
        self.assertEqual(len(told), lines, told)
        return told

    def test_it_goes_when_the_question_ends(self):
        self.patch(engine, "VIEW", types.SimpleNamespace(handover=lambda *a: None, handover_done=lambda: None,
                                                         message=lambda *a: None))
        self.patch(engine, "LOG", types.SimpleNamespace(event=lambda *a: None))
        for name, end in (("answered", lambda r: r.user_input(b"\r")),
                          ("taken over by hand", lambda r: r.user_input(b"\x1d")),
                          ("the program went on by itself", lambda r: r.feed(b"\r\nnext\r\n")),
                          ("the window closed", lambda r: r.detach())):
            with self.subTest(name):
                r = engine.Responder(types.SimpleNamespace(send=lambda data: None, pid=0), stop_on_news=False,
                                     manual=False)
                r.tail = "Remove b? [y/N] "
                r.hand_over("конфликт пакетов")
                self.assertIn("ждёт твоего ответа", self.desktop(1)[0])
                time.sleep(0.2)
                self.desktop(1)                                 # still there
                end(r)
                self.assertTrue(self.desktop(2)[1].endswith(" CloseNotification u 7"))
                os.remove(os.path.join(self.tmp, "desktop"))

    def test_it_goes_when_the_program_ends_on_the_question(self):
        self.stub("fake-update", """#!/bin/sh
(until [ -e "$T/desktop" ]; do sleep 0.05; done; kill $$) &
printf ':: a-1-1 and b-1-1 are in conflict. Remove b? [y/N] '
read -r answer
""")
        self.run_update(summary=False)
        self.assertTrue(self.desktop(2)[1].endswith(" CloseNotification u 7"))

    def test_other_notifications_stay(self):
        engine.notify("Обновление завершено", "всё хорошо")
        time.sleep(0.2)
        self.assertEqual(self.desktop(1), ["shown: -a Arch-Update -i archupdate Обновление завершено всё хорошо"])


class ProgramOver(Patching):
    """pump (and read_to_end, its last resort) read a program's pty until it closes, or until the program is over while
    a daemon it started in a session of its own holds the pty: arch-update's tray applet, started by
    "arch-update --tray --enable", kept the installer's stderr, and the installer's window never closed. Something of
    the program's own session still running is waited for (pacman, when the program was killed under it), and so is
    everything while pacman holds its lock."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.patch(engine, "PACMAN_LOCK", os.path.join(tmp, "db.lck"))
        self.pids = []
        self.addCleanup(self.kill_daemons)

    def kill_daemons(self):
        for pid in self.pids:
            try:
                os.kill(pid, 9)
            except OSError:
                pass

    def pump(self, script, with_pump=True):
        """script in bash on a pty of its own, read by pump (or read_to_end); returns (seconds, output). A line
        "pid=N" in the output names a daemon to kill afterwards."""
        import pexpect
        child = pexpect.spawn("bash", ["-c", script])
        seen = []

        class View(engine.TerminalView):
            def output(self, data):
                seen.append(data)
        self.patch(engine, "VIEW", View())
        self.patch(engine, "LOG", types.SimpleNamespace(output=lambda d: None, event=lambda *a: None))
        self.patch(engine, "TERM_OK", False)               # no keyboard here
        t = time.time()
        if with_pump:
            engine.pump(child, None, auto=False)
        else:
            engine.read_to_end(child, seen.append)
        took = time.time() - t
        out = b"".join(seen).decode("utf-8", "replace")
        self.pids += [int(pid) for pid in re.findall(r"pid=(\d+)", out)]
        child.close()
        return took, out

    def test_a_daemon_holding_the_pty_does_not_keep_the_reading_on(self):
        for with_pump in (True, False):
            with self.subTest(pump=with_pump):
                took, out = self.pump('echo start; setsid sleep 60 & echo "pid=$!"; sleep 0.3; echo end', with_pump)
                self.assertIn("end", out)                       # what it wrote before it ended: all of it
                self.assertLess(took, 10)

    def test_the_reading_looks_at_the_processes_four_times_a_second_at_most(self):
        # a session-mate writing on after the program ended: /proc is not scanned for every line it writes
        looks = []
        real = engine.program_over
        self.patch(engine, "program_over", lambda child: looks.append(1) or real(child))
        for with_pump in (True, False):
            with self.subTest(pump=with_pump):
                looks.clear()
                took, out = self.pump("trap '' HUP; (for i in $(seq 1 400); do echo line $i; sleep 0.005; done) & "
                                      "exit 0", with_pump)
                self.assertIn("line 400", out)
                self.assertLess(len(looks), 4 * took + 4, (len(looks), took))

    def test_its_own_session_still_running_is_waited_for(self):
        # pacman, when the program was killed under it: the pty must stay read (and open) until it ends
        took, out = self.pump("trap '' HUP; (sleep 2; echo late) & echo early")
        self.assertIn("late", out)
        self.assertGreater(took, 1.5)

    def test_nothing_ends_early_while_pacman_holds_its_lock(self):
        with open(engine.PACMAN_LOCK, "w"):
            pass
        took, out = self.pump('setsid bash -c "sleep 3; echo done-late" & echo "pid=$!"; sleep 0.3')
        self.assertIn("done-late", out)                      # the pty was read until the daemon closed it
        self.assertGreater(took, 2.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
