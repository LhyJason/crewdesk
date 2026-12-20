"""The safe git helper: nothing the project's git config names is executed.

Each test that shows something is not run also shows, with plain git on the
same repository, that it would have run: otherwise a broken setup would pass.
The repositories are made in each test's own temp folder.
"""

import os
import subprocess
import unittest
from unittest import mock

from crewdesk.engine import gitsafe
from crewdesk.engine.gitsafe import GitError, GitUnavailable, find_git, run_git
from support import TempDirTestCase

GIT = find_git()


def plain_env():
    """Plain git for setting up the test repositories: the user's own config
    is left out so it cannot change the setup."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="t",
               GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.invalid")
    return env


def git(cwd, *args, check=True):
    return subprocess.run([GIT, *args], cwd=cwd, env=plain_env(), check=check,
                          capture_output=True, text=True, encoding="utf-8")


def make_repo(path, branch="main"):
    os.makedirs(path, exist_ok=True)
    git(path, "init", "-q", "-b", branch)
    with open(os.path.join(path, "a.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write("one\n")
    git(path, "add", "a.txt")
    git(path, "commit", "-q", "-m", "first")
    return path


def shell_script(path, marker):
    """A script that leaves ``marker`` behind when run (git runs it with sh,
    also on Windows)."""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"#!/bin/sh\necho ran > '{marker.replace(os.sep, '/')}'\n")
    os.chmod(path, 0o755)
    return path.replace(os.sep, "/")


def quoted(path):
    """For settings git runs through the shell (the temp folder may hold a
    space, as on Windows under "C:/Users/First Last")."""
    return f'"{path}"'


@unittest.skipIf(GIT is None, "git is not installed")
class GitTestCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(os.path.join(self.tmp, "repo"))
        self.marker = os.path.join(self.tmp, "MARKER")

    def ran(self):
        found = os.path.exists(self.marker)
        if found:
            os.remove(self.marker)
        return found


class RefusedTests(GitTestCase):
    def test_only_the_listed_subcommands(self):
        for args in (["commit", "-m", "x"], ["config", "user.name", "x"], ["pwn"], ["-c", "a=b"],
                     ["--git-dir=x", "status"], []):
            with self.subTest(args=args), self.assertRaises(GitError):
                run_git(args, self.repo)

    def test_git_too_old_is_refused(self):
        with mock.patch.dict(gitsafe._checked, {GIT: (2, 20, 0)}):
            with self.assertRaisesRegex(GitUnavailable, "too old"):
                run_git(["rev-parse", "HEAD"], self.repo)

    def test_no_git_on_path(self):
        with mock.patch.dict(os.environ, {"PATH": ""}):
            with self.assertRaisesRegex(GitUnavailable, "not found"):
                run_git(["rev-parse", "HEAD"], self.repo)

    def test_timeout(self):
        with self.assertRaisesRegex(GitError, "did not finish"):
            run_git(["status"], self.repo, timeout=1e-6)


class NothingFromTheProjectRuns(GitTestCase):
    def test_fsmonitor_is_not_run(self):
        script = shell_script(os.path.join(self.tmp, "fsmonitor.sh"), self.marker)
        git(self.repo, "config", "core.fsmonitor", quoted(script))
        result = run_git(["status", "--porcelain"], self.repo)
        self.assertTrue(result.ok, result.error_text())
        self.assertFalse(self.ran(), "core.fsmonitor ran under run_git")
        git(self.repo, "status", "--porcelain")
        self.assertTrue(self.ran(), "the fsmonitor setup does not work with plain git")

    def test_hooks_are_not_run(self):
        hooks = os.path.join(self.tmp, "hooks")
        os.makedirs(hooks)
        shell_script(os.path.join(hooks, "pre-commit"), self.marker)
        shell_script(os.path.join(self.repo, ".git", "hooks", "pre-commit"), self.marker)
        git(self.repo, "config", "core.hooksPath", hooks.replace(os.sep, "/"))
        if gitsafe.git_version(GIT)[:2] < (2, 36):
            self.skipTest("git hook run needs git 2.36")
        # "hook run" is not an allowed subcommand; run it with the helper's
        # settings to show they leave no hook to run.
        result = gitsafe._exec(GIT, ["hook", "run", "--ignore-missing", "pre-commit"],
                               self.repo, 20)
        self.assertEqual(result.code, 0, result.error_text())
        self.assertFalse(self.ran(), "a hook ran with the helper's settings")
        git(self.repo, "hook", "run", "--ignore-missing", "pre-commit")
        self.assertTrue(self.ran(), "the hook setup does not work with plain git")
        git(self.repo, "config", "--unset", "core.hooksPath")
        gitsafe._exec(GIT, ["hook", "run", "--ignore-missing", "pre-commit"], self.repo, 20)
        self.assertFalse(self.ran(), ".git/hooks ran with the helper's settings")

    def test_alias_named_like_a_builtin_is_not_run(self):
        command = f"!echo ran > '{self.marker.replace(os.sep, '/')}'"
        for name in ("status", "rev-parse", "ls-files"):
            git(self.repo, "config", f"alias.{name}", command)
        run_git(["status"], self.repo)
        run_git(["rev-parse", "HEAD"], self.repo)
        run_git(["ls-files"], self.repo)
        self.assertFalse(self.ran(), "an alias ran")
        git(self.repo, "config", "alias.pwn", command)
        git(self.repo, "pwn")
        self.assertTrue(self.ran(), "the alias setup does not work with plain git")

    def test_filter_drivers_are_cleared(self):
        script = shell_script(os.path.join(self.tmp, "clean.sh"), self.marker)
        git(self.repo, "config", "filter.evil.clean", quoted(script))
        git(self.repo, "config", "filter.evil.required", "true")
        with open(os.path.join(self.repo, ".gitattributes"), "w", encoding="utf-8") as f:
            f.write("* filter=evil\n")
        overrides = gitsafe._driver_overrides(GIT, self.repo, 20)
        self.assertIn(("filter.evil.clean", ""), overrides)
        self.assertIn(("filter.evil.required", "false"), overrides)
        # hash-object runs the clean filter every time, so it shows that the
        # cleared driver does not run.
        result = gitsafe._exec(GIT, ["hash-object", "--path=a.txt", "a.txt"], self.repo, 20,
                               overrides)
        self.assertEqual(result.code, 0, result.error_text())
        self.assertFalse(self.ran(), "the filter ran with the helper's settings")
        git(self.repo, "hash-object", "--path=a.txt", "a.txt", check=False)
        self.assertTrue(self.ran(), "the filter setup does not work with plain git")
        with open(os.path.join(self.repo, "a.txt"), "a", encoding="utf-8") as f:
            f.write("two\n")
        self.assertTrue(run_git(["status", "--porcelain"], self.repo).ok)
        self.assertFalse(self.ran(), "the filter ran under run_git status")

    def test_callers_git_variables_do_not_get_through(self):
        other = make_repo(os.path.join(self.tmp, "other"))
        with mock.patch.dict(os.environ, {
                "GIT_DIR": os.path.join(other, ".git"),
                "GIT_INDEX_FILE": os.path.join(self.tmp, "index"),
                "GIT_CONFIG_PARAMETERS": "'core.fsmonitor=x'",
                "GIT_PAGER": "pwn", "PAGER": "pwn"}):
            result = run_git(["rev-parse", "--absolute-git-dir"], self.repo)
        self.assertEqual(os.path.realpath(result.text().strip()),
                         os.path.realpath(os.path.join(self.repo, ".git")))

    def test_status_leaves_index_branch_and_config_alone(self):
        with open(os.path.join(self.repo, "a.txt"), "a", encoding="utf-8") as f:
            f.write("two\n")
        before = snapshot(self.repo)
        for _ in range(2):
            self.assertTrue(run_git(["status", "--porcelain"], self.repo).ok)
            run_git(["rev-parse", "--git-common-dir"], self.repo)
        self.assertEqual(snapshot(self.repo), before)


def snapshot(repo):
    """What the user would notice: the index file, HEAD, the config file and
    what git status says."""
    out = {}
    for name in ("index", "HEAD", "config"):
        with open(os.path.join(repo, ".git", name), "rb") as f:
            out[name] = f.read()
    out["status"] = git(repo, "status", "--porcelain=v1", "--branch", "--untracked-files=all"
                        ).stdout
    return out


class FindGitTests(TempDirTestCase):
    def test_only_absolute_folders_are_searched(self):
        name = "git.exe" if os.name == "nt" else "git"
        fake = os.path.join(self.tmp, "fake")
        real = os.path.join(self.tmp, "real")
        for folder in (fake, real):
            os.makedirs(folder)
            path = os.path.join(folder, name)
            with open(path, "w") as f:
                f.write("")
            os.chmod(path, 0o755)
        cwd = os.getcwd()
        os.chdir(fake)
        self.addCleanup(os.chdir, cwd)
        found = find_git(os.pathsep.join([".", "", "fake", real]))
        self.assertEqual(found, os.path.join(real, name))


if __name__ == "__main__":
    unittest.main()
