"""The platform sandbox box (bubblewrap on Linux, Seatbelt on macOS)."""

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
HAVE_SEATBELT = box.find_sandbox_exec() is not None
SKIP_REASON = "needs Linux with bubblewrap (bwrap) installed; the box refuses to run elsewhere"
SEATBELT_SKIP_REASON = "needs macOS with sandbox-exec installed"
ON_LINUX = sys.platform.startswith("linux")
ON_DARWIN = sys.platform == "darwin"


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    if mode:
        os.chmod(path, mode)
    return path


class BoxRefusalTests(unittest.TestCase):
    def test_refuses_off_linux(self):
        with self.assertRaises(box.BoxUnavailable):
            box.wrap(["true"], box.BoxSpec(), platform="win32")
        self.assertIsNone(box.find_bwrap("win32"))
        self.assertIsNone(box.find_bwrap("darwin"))
        with mock.patch("shutil.which", return_value=None), \
                mock.patch("os.path.isfile", return_value=False):
            with self.assertRaises(box.BoxUnavailable) as ctx:
                box.wrap(["true"], box.BoxSpec(), platform="darwin")
            self.assertIn("sandbox-exec", str(ctx.exception))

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

    def test_hidden_ancestors_terminates_at_root(self):
        here = os.path.abspath(__file__)
        parent = os.path.dirname(here)
        ancestors = box._hidden_ancestors((here,), (parent,))
        if ON_LINUX or ON_DARWIN:
            self.assertIn(parent, ancestors)
        else:
            self.assertIsInstance(ancestors, tuple)

    def test_user_data_paths_by_platform(self):
        self.assertEqual(box.user_data_paths("win32"), ())
        if ON_DARWIN and os.path.isdir("/Users"):
            paths = box.user_data_paths("darwin")
            self.assertIn("/Users", paths)
            if os.path.isdir("/Volumes"):
                self.assertIn("/Volumes", paths)


@unittest.skipUnless(ON_LINUX or ON_DARWIN, "path handling is for POSIX sandbox boxes")
class PrepareProgramTests(TempDirTestCase):
    def test_user_data_paths(self):
        paths = box.user_data_paths()
        home = os.path.expanduser("~")
        self.assertTrue(any(home == p or home.startswith(p + "/") for p in paths))
        for path in paths:
            self.assertTrue(os.path.isdir(path))
            self.assertNotEqual(path, "/")

    def test_separate_prefix_node_modules(self):
        hid = os.path.join(self.tmp, "hid")
        node = write(os.path.join(hid, "tools", "node", "bin", "node"), "binary", 0o755)
        nm = os.path.join(hid, "tools", "dsh", "node_modules")
        pkg = os.path.join(nm, "@deepseek-ai", "dsh")
        write(os.path.join(pkg, "package.json"), "{}")
        script = write(os.path.join(pkg, "lib", "bin.js"), "#!/usr/bin/env node\n", 0o755)
        bindir = os.path.join(hid, "bin")
        os.makedirs(bindir)
        os.symlink(script, os.path.join(bindir, "dsh"))
        os.symlink(node, os.path.join(bindir, "node"))
        argv, roots = box.prepare_program(["dsh", "--version"], (hid,), path_env=bindir)
        self.assertEqual(argv, [os.path.realpath(node), os.path.realpath(script), "--version"])
        self.assertIn(os.path.realpath(nm), roots)
        self.assertIn(os.path.realpath(os.path.join(hid, "tools", "node")), roots)
        self.assertNotIn(os.path.realpath(hid), roots)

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


@unittest.skipUnless(ON_LINUX or ON_DARWIN, "Seatbelt profiles use POSIX paths")
class DarwinSeatbeltUnitTests(TempDirTestCase):
    def test_seatbelt_profile_rule_order(self):
        hid = os.path.join(self.tmp, "hid")
        proj = os.path.join(hid, "proj")
        git = os.path.join(proj, ".git")
        os.makedirs(git)
        profile = box.seatbelt_profile(box.BoxSpec(writable=(proj,), readonly=(git,), hidden=(hid,)))
        lines = profile.splitlines()
        self.assertEqual(lines[0], "(version 1)")
        self.assertEqual(lines[1], "(allow default)")
        self.assertEqual(lines[2], "(deny file-write*)")
        deny_read = next(i for i, l in enumerate(lines) if l.startswith("(deny file-read*"))
        meta = next(i for i, l in enumerate(lines) if l.startswith("(allow file-read-metadata"))
        allow_read = next(i for i, l in enumerate(lines) if l.startswith("(allow file-read*"))
        allow_write = next(i for i, l in enumerate(lines) if l.startswith("(allow file-write* (subpath"))
        deny_git = max(i for i, l in enumerate(lines) if l.startswith("(deny file-write* (subpath"))
        self.assertLess(deny_read, meta)
        self.assertLess(meta, allow_read)
        self.assertLess(allow_write, deny_git)
        self.assertIn(os.path.realpath(hid), lines[meta])
        self.assertIn(os.path.realpath(git), lines[deny_git])

    def test_wrap_darwin_command_line(self):
        argv = box.wrap(["tool", "--flag"], box.BoxSpec(writable=(self.workdir,)),
                        sandbox_exec=sys.executable, platform="darwin")
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1], "-p")
        self.assertEqual(argv[-2:], ["tool", "--flag"])


@unittest.skipUnless(HAVE_SEATBELT, SEATBELT_SKIP_REASON)
class DarwinRealSeatbeltTests(TempDirTestCase):
    def sh(self, script, spec, cwd=None):
        argv = box.wrap(["sh", "-c", script], spec, platform="darwin")
        return subprocess.run(argv, cwd=cwd or self.workdir, capture_output=True, text=True,
                              timeout=60)

    def test_writable_project_and_readonly_git(self):
        git = os.path.join(self.workdir, ".git")
        os.makedirs(git)
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        shared_tmp = os.path.join("/tmp", f"crewdesk-sb-shared-{secrets.token_hex(4)}")
        try:
            spec = box.BoxSpec(writable=(self.workdir,), readonly=(git,))
            done = self.sh(f"echo ok > inside.txt; echo x > .git/config; "
                           f"touch {other}/x; touch {shared_tmp}; echo done", spec)
            self.assertIn("done", done.stdout)
            self.assertTrue(os.path.exists(os.path.join(self.workdir, "inside.txt")))
            self.assertFalse(os.path.exists(os.path.join(git, "config")))
            self.assertFalse(os.path.exists(os.path.join(other, "x")))
            self.assertFalse(os.path.exists(shared_tmp))
        finally:
            if os.path.exists(shared_tmp):
                os.remove(shared_tmp)

    def test_hidden_folder_only_shows_what_is_listed(self):
        hid = os.path.join(self.tmp, "hid")
        write(os.path.join(hid, "secret.txt"), "SECRET-ELSEWHERE")
        write(os.path.join(hid, "keep", "a.txt"), "kept")
        state = os.path.join(hid, "state")
        os.makedirs(state)
        spec = box.BoxSpec(hidden=(hid,), readonly=(os.path.join(hid, "keep"), self.workdir),
                           writable=(state,))
        done = self.sh(f"cat {hid}/secret.txt; ls {hid}; cat {hid}/keep/a.txt; "
                       f"echo s > {state}/s.txt; touch {hid}/new; echo x > {hid}/keep/b.txt; echo done",
                       spec)
        self.assertIn("done", done.stdout)
        self.assertNotIn("SECRET-ELSEWHERE", done.stdout)
        self.assertIn("kept", done.stdout)
        self.assertTrue(os.path.exists(os.path.join(state, "s.txt")))
        self.assertFalse(os.path.exists(os.path.join(hid, "new")))
        self.assertFalse(os.path.exists(os.path.join(hid, "keep", "b.txt")))

    def test_separate_prefix_node_modules_from_hidden_folder(self):
        hid = os.path.join(self.tmp, "hid")
        write(os.path.join(hid, "secret.txt"), "SECRET-ELSEWHERE")
        nm = os.path.join(hid, "tools", "dsh", "node_modules")
        pkg = os.path.join(nm, "@scope", "tool")
        write(os.path.join(nm, "sibling.txt"), "SIBLING-OK")
        write(os.path.join(pkg, "package.json"), "PKG-DATA")
        script = write(os.path.join(pkg, "lib", "tool.py"),
                       "#!/usr/bin/env python3\nimport os, sys\n"
                       "here = os.path.dirname(os.path.abspath(__file__))\n"
                       "print(open(os.path.join(here, '..', 'package.json')).read())\n"
                       "print(open(os.path.join(here, '..', '..', '..', 'sibling.txt')).read())\n"
                       "try:\n    print(open(sys.argv[1]).read())\n"
                       "except OSError as exc:\n    print('blocked', exc.strerror)\n", 0o755)
        bindir = os.path.join(hid, "bin")
        os.makedirs(bindir)
        os.symlink(script, os.path.join(bindir, "tool"))
        path_env = bindir + os.pathsep + os.environ.get("PATH", "")
        argv, roots = box.prepare_program(["tool"], (hid,), path_env=path_env)
        spec = box.BoxSpec(hidden=(hid,), readonly=roots + (self.workdir,))
        done = subprocess.run(box.wrap(argv + [os.path.join(hid, "secret.txt")], spec,
                                       platform="darwin"),
                              cwd=self.workdir, capture_output=True, text=True, timeout=60)
        self.assertIn("PKG-DATA", done.stdout, done.stderr)
        self.assertIn("SIBLING-OK", done.stdout, done.stderr)
        self.assertIn("blocked", done.stdout)
        self.assertNotIn("SECRET-ELSEWHERE", done.stdout)

    def test_home_is_hidden(self):
        marker = os.path.join(os.path.expanduser("~"),
                              f"crewdesk-box-hidden-{secrets.token_hex(4)}")
        write(marker, "HOME-MARKER")
        write(os.path.join(self.workdir, "a.txt"), "PROJECT-FILE")
        try:
            spec = box.BoxSpec(hidden=box.user_data_paths("darwin"), readonly=(self.workdir,))
            done = self.sh(f"cat {marker}; cat a.txt; ls /usr/bin/env >/dev/null && echo system-ok",
                           spec)
        finally:
            os.remove(marker)
        self.assertNotIn("HOME-MARKER", done.stdout)
        self.assertIn("PROJECT-FILE", done.stdout)
        self.assertIn("system-ok", done.stdout)

    def test_tmp_symlink_project_path(self):
        name = f"crewdesk-sb-tmp-{secrets.token_hex(4)}"
        symlink_proj = os.path.join("/tmp", name)
        os.makedirs(os.path.join(symlink_proj, ".git"))
        try:
            spec = box.BoxSpec(writable=(symlink_proj,),
                               readonly=(os.path.join(symlink_proj, ".git"),))
            done = self.sh("echo ok > inside.txt && echo x > .git/probe; echo done",
                           spec, cwd=symlink_proj)
            self.assertIn("done", done.stdout)
            self.assertTrue(os.path.exists(os.path.join(symlink_proj, "inside.txt")))
            self.assertFalse(os.path.exists(os.path.join(symlink_proj, ".git", "probe")))
        finally:
            import shutil
            shutil.rmtree(symlink_proj, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
