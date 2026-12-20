"""The bubblewrap box. Tests that start bwrap run only on Linux with bubblewrap."""

import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from crewdesk.adapters import box
from support import TempDirTestCase

HAVE_BWRAP = box.find_bwrap() is not None
SKIP_REASON = "needs Linux with bubblewrap (bwrap) installed; the box refuses to run elsewhere"
ON_LINUX = sys.platform.startswith("linux")


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    if mode:
        os.chmod(path, mode)
    return path


class BoxRefusalTests(unittest.TestCase):
    def test_refuses_off_linux(self):
        for platform in ("win32", "darwin"):
            with self.assertRaises(box.BoxUnavailable):
                box.wrap(["true"], box.BoxSpec(), platform=platform)
            self.assertIsNone(box.find_bwrap(platform))

    def test_refuses_without_bwrap(self):
        with mock.patch("shutil.which", return_value=None):
            with self.assertRaises(box.BoxUnavailable) as ctx:
                box.wrap(["true"], box.BoxSpec(), platform="linux")
        self.assertIn("bubblewrap", str(ctx.exception))

    def test_relative_paths_are_rejected(self):
        with self.assertRaises(ValueError):
            box.BoxSpec(writable=("project",))

    def test_command_line(self):
        bwrap = sys.executable  # any existing file stands in for bwrap here
        here = os.path.abspath(os.path.dirname(__file__))
        argv = box.wrap(["tool", "--flag"], box.BoxSpec(writable=(here,), readonly=(here,)),
                        bwrap=bwrap, platform="linux")
        self.assertEqual(argv[0], bwrap)
        self.assertEqual(argv[argv.index("--ro-bind"):argv.index("--ro-bind") + 3],
                         ["--ro-bind", "/", "/"])
        self.assertIn("--tmpfs", argv)
        self.assertNotIn("--unshare-net", argv)
        self.assertEqual(argv[-3:], ["--", "tool", "--flag"])
        # read-only binds come after writable ones, so they win
        self.assertLess(argv.index("--bind"), len(argv) - 1 - argv[::-1].index("--ro-bind"))

    def test_missing_path_is_an_error(self):
        with self.assertRaises(box.BoxUnavailable):
            box.wrap(["true"], box.BoxSpec(writable=("/no/such/crewdesk/path",)),
                     bwrap=sys.executable, platform="linux")
        with self.assertRaises(box.BoxUnavailable):
            box.wrap(["true"], box.BoxSpec(hidden=("/no/such/crewdesk/path",)),
                     bwrap=sys.executable, platform="linux")

    def test_hidden_folders_on_the_command_line(self):
        here = os.path.abspath(os.path.dirname(__file__))
        argv = box.wrap(["tool"], box.BoxSpec(hidden=(here,), writable=(here,)),
                        bwrap=sys.executable, platform="linux")
        tmpfs = argv.index("--tmpfs", argv.index("--tmpfs") + 1)
        self.assertEqual(argv[tmpfs + 1], here)
        self.assertLess(tmpfs, argv.index("--bind"))
        self.assertEqual(argv[-4:], ["--remount-ro", here, "--", "tool"])

    def test_user_data_paths_only_on_linux(self):
        self.assertEqual(box.user_data_paths("win32"), ())
        self.assertEqual(box.user_data_paths("darwin"), ())


@unittest.skipUnless(ON_LINUX, "the box and its path handling are Linux only")
class PrepareProgramTests(TempDirTestCase):
    def test_user_data_paths(self):
        paths = box.user_data_paths()
        home = os.path.expanduser("~")
        self.assertTrue(any(home == p or home.startswith(p + "/") for p in paths))
        for path in paths:
            self.assertTrue(os.path.isdir(path))
            self.assertNotEqual(path, "/")

    def test_node_style_install(self):
        hid = os.path.join(self.tmp, "hid")
        prefix = os.path.join(hid, "prefix")
        node = write(os.path.join(prefix, "bin", "node"), "binary", 0o755)
        pkg = os.path.join(prefix, "lib", "node_modules", "tool")
        write(os.path.join(pkg, "package.json"), "{}")
        script = write(os.path.join(pkg, "lib", "bin.js"), "#!/usr/bin/env node\n", 0o755)
        bindir = os.path.join(hid, "bin")
        os.makedirs(bindir)
        os.symlink(script, os.path.join(bindir, "tool"))
        os.symlink(node, os.path.join(bindir, "node"))
        argv, roots = box.prepare_program(["tool", "--x"], (hid,), path_env=bindir)
        self.assertEqual(argv, [os.path.realpath(node), os.path.realpath(script), "--x"])
        self.assertEqual(roots, (os.path.realpath(prefix),))

    def test_nothing_to_do_without_hidden_folders(self):
        self.assertEqual(box.prepare_program(["sh", "-c", "x"], ()), (["sh", "-c", "x"], ()))

    def test_visible_programs_are_not_bound(self):
        argv, roots = box.prepare_program([sys.executable, "-c", "pass"], (self.tmp,))
        self.assertEqual(argv[0], os.path.realpath(sys.executable))
        self.assertEqual(roots, ())


@unittest.skipUnless(HAVE_BWRAP, SKIP_REASON)
class RealBoxTests(TempDirTestCase):
    def sh(self, script, spec, cwd=None):
        argv = box.wrap(["sh", "-c", script], spec)
        return subprocess.run(argv, cwd=cwd or self.workdir, capture_output=True, text=True,
                              timeout=60)

    def test_writable_folder_is_writable(self):
        done = self.sh("echo hi > inside.txt", box.BoxSpec(writable=(self.workdir,)))
        self.assertEqual(done.returncode, 0, done.stderr)
        with open(os.path.join(self.workdir, "inside.txt")) as f:
            self.assertEqual(f.read(), "hi\n")

    def test_everything_else_is_read_only(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        home_marker = os.path.join(os.path.expanduser("~"),
                                   f"crewdesk-box-test-{os.getpid()}")
        spec = box.BoxSpec(writable=(self.workdir,), private_tmp=False)
        done = self.sh(f"touch {other}/x; touch {home_marker}; echo done", spec)
        self.assertIn("done", done.stdout)
        self.assertIn("Read-only file system", done.stderr)
        self.assertFalse(os.path.exists(os.path.join(other, "x")))
        self.assertFalse(os.path.exists(home_marker))

    def test_private_tmp_is_discarded(self):
        name = f"crewdesk-box-tmp-{os.getpid()}"
        done = self.sh(f"echo x > /tmp/{name} && cat /tmp/{name}",
                       box.BoxSpec(writable=(self.workdir,)))
        self.assertEqual(done.stdout.strip(), "x", done.stderr)
        self.assertFalse(os.path.exists(os.path.join(tempfile.gettempdir(), name)))

    def test_readonly_overlay_inside_a_writable_folder(self):
        git = os.path.join(self.workdir, ".git")
        os.makedirs(git)
        spec = box.BoxSpec(writable=(self.workdir,), readonly=(git,))
        done = self.sh("echo a > ok.txt; echo b > .git/config; echo done", spec)
        self.assertIn("done", done.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.workdir, "ok.txt")))
        self.assertFalse(os.path.exists(os.path.join(git, "config")))

    def test_hidden_folder_only_shows_what_is_listed(self):
        hid = os.path.join(self.tmp, "hid")
        write(os.path.join(hid, "secret.txt"), "SECRET-ELSEWHERE")
        write(os.path.join(hid, "keep", "a.txt"), "kept")
        state = os.path.join(hid, "state")
        os.makedirs(state)
        # private_tmp off, so only the hiding keeps secret.txt (under /tmp) unreadable
        spec = box.BoxSpec(hidden=(hid,), readonly=(os.path.join(hid, "keep"), self.workdir),
                           writable=(state,), private_tmp=False)
        done = self.sh(f"cat {hid}/secret.txt; cat {hid}/keep/a.txt; echo s > {state}/s.txt; "
                       f"touch {hid}/new; echo x > {hid}/keep/b.txt; echo done", spec)
        self.assertIn("done", done.stdout)
        self.assertNotIn("SECRET-ELSEWHERE", done.stdout)
        self.assertIn("kept", done.stdout)
        self.assertTrue(os.path.exists(os.path.join(state, "s.txt")))
        self.assertIn("Read-only file system", done.stderr)
        self.assertFalse(os.path.exists(os.path.join(hid, "new")))
        self.assertFalse(os.path.exists(os.path.join(hid, "keep", "b.txt")))

    def test_program_from_a_hidden_folder(self):
        hid = os.path.join(self.tmp, "hid")
        write(os.path.join(hid, "secret.txt"), "SECRET-ELSEWHERE")
        pkg = os.path.join(hid, "pkg")
        write(os.path.join(pkg, "package.json"), "PKG-DATA")
        script = write(os.path.join(pkg, "lib", "tool.py"),
                       "#!/usr/bin/env python3\nimport os, sys\n"
                       "here = os.path.dirname(os.path.abspath(__file__))\n"
                       "print(open(os.path.join(here, '..', 'package.json')).read())\n"
                       "try:\n    print(open(sys.argv[1]).read())\n"
                       "except OSError as exc:\n    print('blocked', exc.strerror)\n", 0o755)
        bindir = os.path.join(hid, "bin")
        os.makedirs(bindir)
        os.symlink(script, os.path.join(bindir, "tool"))
        path_env = bindir + os.pathsep + os.environ.get("PATH", "")
        argv, roots = box.prepare_program(["tool"], (hid,), path_env=path_env)
        self.assertEqual(roots, (os.path.realpath(pkg),))
        spec = box.BoxSpec(hidden=(hid,), readonly=roots + (self.workdir,), private_tmp=False)
        done = subprocess.run(box.wrap(argv + [os.path.join(hid, "secret.txt")], spec),
                              cwd=self.workdir, capture_output=True, text=True, timeout=60)
        self.assertIn("PKG-DATA", done.stdout, done.stderr)
        self.assertIn("blocked", done.stdout)
        self.assertNotIn("SECRET-ELSEWHERE", done.stdout)

    def test_home_is_hidden(self):
        marker = os.path.join(os.path.expanduser("~"),
                              f"crewdesk-box-hidden-{secrets.token_hex(4)}")
        write(marker, "HOME-MARKER")
        write(os.path.join(self.workdir, "a.txt"), "PROJECT-FILE")
        try:
            spec = box.BoxSpec(hidden=box.user_data_paths(), readonly=(self.workdir,))
            done = self.sh(f"cat {marker}; cat a.txt; test -r /etc/resolv.conf && echo dns-ok; "
                           "ls /usr/bin/env >/dev/null && echo system-ok", spec)
        finally:
            os.remove(marker)
        self.assertNotIn("HOME-MARKER", done.stdout)
        self.assertIn("PROJECT-FILE", done.stdout)
        self.assertIn("system-ok", done.stdout)
        if os.path.exists("/etc/resolv.conf"):
            self.assertIn("dns-ok", done.stdout)

    def test_project_under_tmp_stays_visible_when_bound(self):
        spec = box.BoxSpec(readonly=(self.workdir,))
        with open(os.path.join(self.workdir, "a.txt"), "w") as f:
            f.write("visible")
        done = self.sh("cat a.txt; echo x > b.txt", spec)
        self.assertEqual(done.stdout.strip(), "visible")
        self.assertFalse(os.path.exists(os.path.join(self.workdir, "b.txt")))


if __name__ == "__main__":
    unittest.main()
