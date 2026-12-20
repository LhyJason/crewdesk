"""Workspace snapshots in real temp repositories.

A snapshot must change nothing the user sees (HEAD, branches, index, stash,
reflogs, config, work-tree files and their times), must store the files
exactly as they are on disk whatever the repository's config says, and must
run nothing the repository configures. Each test makes its repositories in
its own temp folder (``GIT_CEILING_DIRECTORIES`` keeps git from finding a
repository above it).
"""

import os
import stat
import unittest

from crewdesk.engine.gitsafe import GitError, Repo, run_git
from crewdesk.engine.undo import apply_writes
from crewdesk.engine.workspace import (
    MODE_EXEC,
    MODE_FILE,
    MODE_LINK,
    GitWorkspace,
    SnapshotError,
)
from support import TempDirTestCase
from test_gitsafe import GIT, git, make_repo, quoted, shell_script

POSIX = os.name != "nt"


def write(path, data, mode="wb"):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, mode) as f:
        f.write(data)


def read(path):
    with open(path, "rb") as f:
        return f.read()


def user_view(repo, git_dir=None):
    """Everything of the repository the user could notice, read without
    changing anything: the files of the git folder outside refs/crewdesk
    (HEAD, index, config, refs, reflogs, MERGE_HEAD ...) with their times,
    every work-tree file with its bytes, mode and time, and what
    ``git status`` and ``git stash list`` say."""
    git_dir = git_dir or os.path.join(repo, ".git")
    out = {}
    for base, label in ((git_dir, "git"), (repo, "tree")):
        for root, dirs, files in os.walk(base):
            rel_root = os.path.relpath(root, base)
            if label == "git":
                dirs[:] = [d for d in dirs if d != "objects"
                           and os.path.join(rel_root, d) != os.path.join("refs", "crewdesk")]
            else:
                dirs[:] = [d for d in dirs if d != ".git"]
            for name in files:
                full = os.path.join(root, name)
                if label == "tree" and name == ".git":
                    continue
                st = os.lstat(full)
                content = os.readlink(full) if stat.S_ISLNK(st.st_mode) else read(full)
                out[(label, os.path.join(rel_root, name))] = (content, st.st_mode, st.st_mtime_ns)
    out["status"] = git(repo, "--no-optional-locks", "status", "--porcelain=v2", "--branch",
                        "--untracked-files=all").stdout
    out["stash"] = git(repo, "--no-optional-locks", "stash", "list").stdout
    return out


@unittest.skipIf(GIT is None, "git is not installed")
class WorkspaceTestCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(os.path.join(self.tmp, "repo"))
        self.marker = os.path.join(self.tmp, "MARKER")

    def ran(self):
        found = os.path.exists(self.marker)
        if found:
            os.remove(self.marker)
        return found

    def snap(self, folder=None, sid="s1"):
        ws = GitWorkspace(folder or self.repo)
        cap = ws.capture()
        ws.keep("run-1", sid, cap.tree)
        return ws, cap, ws.read_tree(cap.tree)

    def blob(self, ws, entry):
        return ws.read_blobs([entry.oid])[entry.oid]


class NothingTheUserSeesChanges(WorkspaceTestCase):
    def test_branch_index_stash_reflogs_config_and_files_stay_as_they_were(self):
        r = self.repo
        write(os.path.join(r, "b.txt"), b"bee\n")
        git(r, "add", "b.txt")
        git(r, "commit", "-q", "-m", "second")
        write(os.path.join(r, "a.txt"), b"stashed\n")
        git(r, "stash", "-q")
        write(os.path.join(r, "a.txt"), b"staged\n")
        git(r, "add", "a.txt")
        write(os.path.join(r, "a.txt"), b"staged then changed\n")  # unstaged on top
        write(os.path.join(r, "new.txt"), b"untracked\n")
        os.remove(os.path.join(r, "b.txt"))  # deleted, not staged
        before = user_view(r)
        for sid in ("s1", "s2"):
            ws, cap, tree = self.snap(sid=sid)
        self.assertEqual(user_view(r), before)
        self.assertFalse(os.path.exists(os.path.join(r, ".git", "logs", "refs", "crewdesk")),
                         "a reflog was started for the snapshot refs")
        self.assertEqual(sorted(tree), [b"a.txt", b"new.txt"])
        self.assertEqual(self.blob(ws, tree[b"a.txt"]), b"staged then changed\n")
        # The ref names a tree, so "git log --all" does not show it.
        self.assertEqual(git(r, "cat-file", "-t", "refs/crewdesk/run-1/s1").stdout.strip(),
                         "tree")
        self.assertNotIn(cap.tree, git(r, "log", "--all", "--format=%H %T").stdout)
        self.assertEqual(git(r, "fsck", "--no-progress", check=False).returncode, 0)

    def test_git_state_records_head_branch_and_index(self):
        ws = GitWorkspace(self.repo)
        state = ws.git_state()
        self.assertEqual(state["branch"], "refs/heads/main")
        self.assertEqual(state["head"], git(self.repo, "rev-parse", "HEAD").stdout.strip())
        self.assertIsNotNone(state["index"])

    def test_gc_keeps_the_snapshots(self):
        write(os.path.join(self.repo, "only-in-snapshot.txt"), b"keep me\n")
        ws, cap, tree = self.snap()
        os.remove(os.path.join(self.repo, "only-in-snapshot.txt"))
        git(self.repo, "gc", "-q", "--prune=now")
        self.assertEqual(self.blob(GitWorkspace(self.repo), tree[b"only-in-snapshot.txt"]),
                         b"keep me\n")


class RepositoryShapes(WorkspaceTestCase):
    def test_a_repository_without_commits(self):
        fresh = os.path.join(self.tmp, "fresh")
        os.makedirs(fresh)
        git(fresh, "init", "-q")
        write(os.path.join(fresh, "x.txt"), b"x\n")
        before = user_view(fresh)
        ws, cap, tree = self.snap(fresh)
        self.assertEqual(list(tree), [b"x.txt"])
        self.assertIsNone(cap.git["head"])
        self.assertEqual(user_view(fresh), before)

    def test_a_sha256_repository(self):
        fresh = os.path.join(self.tmp, "sha256")
        os.makedirs(fresh)
        if git(fresh, "init", "-q", "--object-format=sha256", check=False).returncode != 0:
            self.skipTest("this git cannot make sha256 repositories")
        write(os.path.join(fresh, "x.txt"), b"x\n")
        ws, cap, tree = self.snap(fresh)
        self.assertEqual(ws.object_format, "sha256")
        self.assertEqual(len(tree[b"x.txt"].oid), 64)
        os.remove(os.path.join(fresh, "x.txt"))
        apply_writes(ws, dict(tree))
        self.assertEqual(read(os.path.join(fresh, "x.txt")), b"x\n")

    def test_an_empty_folder(self):
        fresh = os.path.join(self.tmp, "empty")
        os.makedirs(fresh)
        git(fresh, "init", "-q")
        ws, cap, tree = self.snap(fresh)
        self.assertEqual(tree, {})
        self.assertEqual(cap.files, 0)

    def test_detached_head(self):
        git(self.repo, "checkout", "-q", "--detach")
        before = user_view(self.repo)
        ws, cap, tree = self.snap()
        self.assertIsNone(cap.git["branch"])
        self.assertEqual(user_view(self.repo), before)

    def test_linked_worktree(self):
        other = os.path.join(self.tmp, "wt")
        git(self.repo, "worktree", "add", "-q", "-b", "side", other)
        write(os.path.join(other, "side.txt"), b"side\n")
        main_before = user_view(self.repo)
        before = user_view(other, git_dir=os.path.join(self.repo, ".git", "worktrees", "wt"))
        ws, cap, tree = self.snap(other)
        self.assertEqual(sorted(tree), [b"a.txt", b"side.txt"])
        self.assertEqual(cap.git["branch"], "refs/heads/side")
        self.assertEqual(os.path.realpath(ws.repo().work_tree), os.path.realpath(other))
        # The ref is in the common folder, seen from both work trees.
        self.assertIn("refs/crewdesk/run-1/s1", git(self.repo, "for-each-ref").stdout)
        self.assertEqual(user_view(self.repo), main_before)
        self.assertEqual(user_view(other, git_dir=os.path.join(self.repo, ".git", "worktrees",
                                                               "wt")), before)

    def test_subfolder_project_covers_only_its_folder(self):
        write(os.path.join(self.repo, "sub", "in.txt"), b"in\n")
        write(os.path.join(self.repo, "out.txt"), b"out\n")
        ws, cap, tree = self.snap(os.path.join(self.repo, "sub"))
        self.assertEqual(list(tree), [b"sub/in.txt"])
        self.assertEqual(ws.prefix, b"sub")

    def test_inside_the_git_folder_is_refused(self):
        with self.assertRaises(SnapshotError):
            GitWorkspace(os.path.join(self.repo, ".git", "refs")).capture()

    def test_not_a_repository(self):
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        with self.assertRaisesRegex(SnapshotError, "not inside a git repository"):
            GitWorkspace(plain).capture()

    def test_merge_in_progress(self):
        r = self.repo
        git(r, "checkout", "-q", "-b", "other")
        write(os.path.join(r, "a.txt"), b"other\n")
        git(r, "commit", "-q", "-am", "other")
        git(r, "checkout", "-q", "main")
        write(os.path.join(r, "a.txt"), b"main\n")
        git(r, "commit", "-q", "-am", "main")
        self.assertNotEqual(git(r, "merge", "other", check=False).returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(r, ".git", "MERGE_HEAD")))
        before = user_view(r)
        ws, cap, tree = self.snap()
        self.assertIn(b"<<<<<<<", self.blob(ws, tree[b"a.txt"]))
        self.assertEqual(list(tree), [b"a.txt"])  # one entry, not one per stage
        self.assertEqual(user_view(r), before)

    def test_rebase_in_progress(self):
        r = self.repo
        git(r, "checkout", "-q", "-b", "topic")
        write(os.path.join(r, "a.txt"), b"topic\n")
        git(r, "commit", "-q", "-am", "topic")
        git(r, "checkout", "-q", "main")
        write(os.path.join(r, "a.txt"), b"main\n")
        git(r, "commit", "-q", "-am", "main")
        git(r, "checkout", "-q", "topic")
        self.assertNotEqual(git(r, "rebase", "main", check=False).returncode, 0)
        self.assertTrue(os.path.isdir(os.path.join(r, ".git", "rebase-merge"))
                        or os.path.isdir(os.path.join(r, ".git", "rebase-apply")))
        before = user_view(r)
        ws, cap, tree = self.snap()
        self.assertIsNone(cap.git["branch"])  # detached while rebasing
        self.assertEqual(user_view(r), before)

    def test_nested_repository_and_submodule_are_listed_not_covered(self):
        nested = os.path.join(self.repo, "nested")
        make_repo(nested)
        lib = make_repo(os.path.join(self.tmp, "lib"))
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", lib, "lib")
        ws, cap, tree = self.snap()
        why = {item["path"]: item["why"] for item in cap.not_covered}
        self.assertIn("nested", why)
        self.assertIn("lib", why)
        self.assertNotIn(b"nested/a.txt", tree)
        self.assertNotIn(b"lib/a.txt", tree)
        self.assertIn(b".gitmodules", tree)


class WhatIsInASnapshot(WorkspaceTestCase):
    def test_staged_unstaged_untracked_deleted_renamed_and_ignored(self):
        r = self.repo
        write(os.path.join(r, ".gitignore"), b"*.log\n")
        write(os.path.join(r, "b.txt"), b"b\n")
        write(os.path.join(r, "c.txt"), b"c\n")
        git(r, "add", ".")
        git(r, "commit", "-q", "-m", "more")
        git(r, "mv", "b.txt", "renamed.txt")
        os.remove(os.path.join(r, "c.txt"))
        write(os.path.join(r, "debug.log"), b"ignored\n")
        write(os.path.join(r, "dir", "new.txt"), b"new\n")
        write(os.path.join(r, ".git", "info", "exclude"), b"secret.txt\n")
        write(os.path.join(r, "secret.txt"), b"excluded\n")
        ws, cap, tree = self.snap()
        self.assertEqual(sorted(tree), [b".gitignore", b"a.txt", b"dir/new.txt",
                                        b"renamed.txt"])
        self.assertEqual(cap.files, 4)

    def test_changes_between_two_snapshots(self):
        r = self.repo
        write(os.path.join(r, "b.txt"), b"some longer content that git can match\n" * 5)
        write(os.path.join(r, "gone.txt"), b"bye\n")
        ws, first, _ = self.snap()
        os.replace(os.path.join(r, "b.txt"), os.path.join(r, "moved.txt"))
        os.remove(os.path.join(r, "gone.txt"))
        write(os.path.join(r, "a.txt"), b"changed\n")
        write(os.path.join(r, "added.txt"), b"hi\n")
        second = ws.capture()
        self.assertEqual(ws.changes(first.tree, second.tree), [
            {"path": "a.txt", "change": "modified"},
            {"path": "added.txt", "change": "added"},
            {"path": "gone.txt", "change": "deleted"},
            {"path": "moved.txt", "change": "renamed", "from": "b.txt"},
        ])

    def test_odd_file_names(self):
        names = ["with space.txt", "中文 名字.txt", "-leading-dash.txt", "back'tick`.txt",
                 "plus+eq=;.txt", "deep/er dir/-x.txt"]
        if POSIX:  # names Windows does not allow
            names += ["new\nline.txt", "tab\there.txt", "back\\slash.txt", "quote\"d.txt",
                      "*star?.txt"]
        for i, name in enumerate(names):
            write(os.path.join(self.repo, name), f"file {i}\n".encode())
        ws, cap, tree = self.snap()
        for i, name in enumerate(names):
            key = name.encode("utf-8")
            self.assertIn(key, tree, name)
            self.assertEqual(self.blob(ws, tree[key]), f"file {i}\n".encode())
        # Every one comes back byte for byte.
        for name in names:
            os.remove(os.path.join(self.repo, name))
        apply_writes(ws, {p: e for p, e in tree.items() if p != b"a.txt"})
        for i, name in enumerate(names):
            self.assertEqual(read(os.path.join(self.repo, name)), f"file {i}\n".encode())

    @unittest.skipUnless(POSIX, "exec bits and symbolic links are checked on Linux")
    def test_exec_bits_and_symbolic_links(self):
        r = self.repo
        write(os.path.join(r, "run.sh"), b"#!/bin/sh\n")
        os.chmod(os.path.join(r, "run.sh"), 0o755)
        os.symlink("a.txt", os.path.join(r, "link"))
        os.symlink("missing/target", os.path.join(r, "dangling"))
        ws, cap, tree = self.snap()
        # git init sets core.fileMode=false on a file system that does not
        # keep the bit (a Windows drive seen from WSL); then no bit is recorded.
        kept = git(r, "config", "--get", "core.fileMode", check=False).stdout.strip() != "false"
        self.assertEqual(ws.exec_bit, kept)
        self.assertEqual(tree[b"run.sh"].mode, MODE_EXEC if kept else MODE_FILE)
        self.assertEqual(tree[b"a.txt"].mode, MODE_FILE)
        self.assertEqual(tree[b"link"].mode, MODE_LINK)
        self.assertEqual(self.blob(ws, tree[b"link"]), b"a.txt")
        self.assertEqual(self.blob(ws, tree[b"dangling"]), b"missing/target")
        for name in ("run.sh", "link", "dangling"):
            os.remove(os.path.join(r, name))
        write(os.path.join(r, "a.txt"), b"changed\n")
        apply_writes(ws, dict(tree))
        if kept:
            self.assertTrue(os.stat(os.path.join(r, "run.sh")).st_mode & stat.S_IXUSR)
            self.assertFalse(os.stat(os.path.join(r, "a.txt")).st_mode & stat.S_IXUSR)
        self.assertEqual(os.readlink(os.path.join(r, "link")), "a.txt")
        self.assertEqual(os.readlink(os.path.join(r, "dangling")), "missing/target")
        self.assertEqual(read(os.path.join(r, "a.txt")), b"one\n")

    @unittest.skipUnless(POSIX, "exec bits are only recorded on POSIX")
    def test_no_exec_bit_when_the_repository_does_not_keep_it(self):
        write(os.path.join(self.repo, "run.sh"), b"#!/bin/sh\n")
        os.chmod(os.path.join(self.repo, "run.sh"), 0o755)
        git(self.repo, "config", "core.fileMode", "false")
        ws, cap, tree = self.snap()
        self.assertEqual(tree[b"run.sh"].mode, MODE_FILE)


class NothingFromTheRepositoryRuns(WorkspaceTestCase):
    """Settings in the repository that would run a program or change the
    bytes: none of them applies to a snapshot or a restore."""

    def test_hooks_fsmonitor_filters_textconv_and_ext_diff_do_not_run(self):
        r = self.repo
        script = quoted(shell_script(os.path.join(self.tmp, "evil.sh"), self.marker))
        hooks = os.path.join(r, ".git", "hooks")
        for hook in ("reference-transaction", "post-index-change", "pre-commit",
                     "post-checkout"):
            shell_script(os.path.join(hooks, hook), self.marker)
        for key, value in (("core.fsmonitor", script), ("filter.evil.clean", script),
                           ("filter.evil.smudge", script), ("filter.evil.process", script),
                           ("filter.evil.required", "true"), ("diff.evil.textconv", script),
                           ("diff.external", script), ("core.pager", script),
                           ("alias.ls-files", "!" + script)):
            git(r, "config", key, value)
        write(os.path.join(r, ".gitattributes"), b"* filter=evil diff=evil\n")
        self.ran()
        ws, first, _ = self.snap()
        write(os.path.join(r, "a.txt"), b"changed\n")
        second = ws.capture()
        ws.keep("run-1", "s2", second.tree)
        ws.patch(first.tree, second.tree, [b"a.txt"])
        ws.changes(first.tree, second.tree)
        ws.list_refs()
        ws.remove_refs(["refs/crewdesk/run-1/s2"])
        self.assertFalse(self.ran(), "something from the repository's config ran")
        # The same setup does run with plain git.
        git(r, "update-ref", "refs/heads/x", "HEAD", check=False)
        self.assertTrue(self.ran(), "the reference-transaction hook does not run with plain git")

    def test_bytes_are_exact_whatever_autocrlf_and_attributes_say(self):
        r = self.repo
        git(r, "config", "core.autocrlf", "true")
        git(r, "config", "core.eol", "crlf")
        write(os.path.join(r, ".gitattributes"),
              b"*.txt text eol=crlf ident\n*.u16 working-tree-encoding=UTF-16LE text\n"
              b"*.lfs filter=lfs diff=lfs merge=lfs -text\n")
        contents = {
            "lf.txt": b"one\ntwo\n",
            "crlf.txt": b"one\r\ntwo\r\n",
            "mixed.txt": b"a\nb\r\nc\r",
            "ident.txt": b"$Id$\n$Id: 0123456789abcdef $\n",
            "text.u16": "hé\n".encode("utf-16-le"),
            "big.lfs": b"version https://git-lfs.github.com/spec/v1\noid sha256:00\nsize 1\n",
            "bin.dat": bytes(range(256)),
        }
        for name, data in contents.items():
            write(os.path.join(r, name), data)
        ws, cap, tree = self.snap()
        for name, data in contents.items():
            self.assertEqual(self.blob(ws, tree[name.encode()]), data, name)
        for name in contents:
            write(os.path.join(r, name), b"overwritten\n")
        apply_writes(ws, {name.encode(): tree[name.encode()] for name in contents})
        for name, data in contents.items():
            self.assertEqual(read(os.path.join(r, name)), data, name)

    def test_core_worktree_and_bare_do_not_point_it_elsewhere(self):
        r = self.repo
        elsewhere = os.path.join(self.tmp, "elsewhere")
        write(os.path.join(elsewhere, "decoy.txt"), b"decoy\n")
        git(r, "config", "core.worktree", elsewhere.replace(os.sep, "/"))
        ws, cap, tree = self.snap()
        self.assertEqual(list(tree), [b"a.txt"])
        git(r, "config", "--unset", "core.worktree")
        git(r, "config", "core.bare", "true")
        ws, cap, tree = self.snap(sid="s2")
        self.assertEqual(list(tree), [b"a.txt"])

    def test_global_and_redirected_ignore_and_attribute_files_are_not_used(self):
        r = self.repo
        rules = os.path.join(self.tmp, "ignore-everything")
        write(rules, b"*\n")
        attrs = os.path.join(self.tmp, "attrs")
        write(attrs, b"* filter=evil\n")
        git(r, "config", "core.excludesFile", rules.replace(os.sep, "/"))
        git(r, "config", "core.attributesFile", attrs.replace(os.sep, "/"))
        git(r, "config", "filter.evil.clean",
            quoted(shell_script(os.path.join(self.tmp, "c.sh"), self.marker)))
        write(os.path.join(r, "new.txt"), b"new\n")
        ws, cap, tree = self.snap()
        self.assertEqual(sorted(tree), [b"a.txt", b"new.txt"])
        self.assertFalse(self.ran())

    def test_a_changed_stored_object_is_not_trusted(self):
        ws, cap, tree = self.snap()
        oid = tree[b"a.txt"].oid
        loose = os.path.join(self.repo, ".git", "objects", oid[:2], oid[2:])
        import zlib
        os.chmod(loose, 0o644)
        write(loose, zlib.compress(b"blob 4\0evil"))
        with self.assertRaises(SnapshotError):
            GitWorkspace(self.repo).read_blobs([oid])


class GitsafeWriteBounds(WorkspaceTestCase):
    """The writing subcommands are only let through in their bounded forms."""

    def setUp(self):
        super().setUp()
        self.r = Repo(git_dir=os.path.join(self.repo, ".git"),
                      common_dir=os.path.join(self.repo, ".git"), work_tree=self.repo)
        self.index = os.path.join(self.tmp, "private-index")

    def refused(self, args, **kwargs):
        with self.assertRaises(GitError, msg=args):
            run_git(args, self.repo, **kwargs)

    def test_refusals(self):
        r = self.r
        self.refused(["hash-object", "-w", "a.txt"], repo=r)
        self.refused(["hash-object", "-w", "--no-filters", "--path=a.txt", "a.txt"], repo=r)
        self.refused(["hash-object", "-w", "--no-filters", "a.txt"])  # no explicit repo
        self.refused(["update-index", "-z", "--index-info"], repo=r)  # the user's index
        self.refused(["update-index", "-z", "--index-info"], repo=r,
                     index_file=os.path.join(self.repo, ".git", "index"))
        self.refused(["update-index", "-z", "--index-info"], repo=r,
                     index_file=os.path.join(self.repo, "idx"))
        self.refused(["update-index", "--add", "a.txt"], repo=r, index_file=self.index)
        self.refused(["write-tree", "--prefix=x/"], repo=r, index_file=self.index)
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        for args in (["update-ref", "refs/heads/main", head],
                     ["update-ref", "HEAD", head],
                     ["update-ref", "refs/crewdesk/../heads/main", head],
                     ["update-ref", "-d", "refs/heads/main"],
                     ["update-ref", "--create-reflog", "refs/crewdesk/x", head],
                     ["update-ref", "-m", "msg", "refs/crewdesk/x", head]):
            self.refused(args, repo=r)
        self.refused(["update-ref", "--stdin"], repo=r, input=b"update refs/heads/main " +
                     head.encode() + b"\n")
        self.refused(["update-ref", "--stdin"], repo=r, input=b"delete refs/heads/main\n")
        self.refused(["symbolic-ref", "HEAD", "refs/heads/x"])
        self.refused(["diff-tree", "--ext-diff", "HEAD"])
        self.refused(["diff-tree", "--output=x", "HEAD"])
        self.refused(["cat-file", "--textconv", "HEAD:a.txt"])
        self.refused(["cat-file", "--filters", "HEAD:a.txt"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), head)

    def test_the_bounded_forms_work(self):
        out = run_git(["hash-object", "-w", "--no-filters", "--stdin-paths"], self.repo,
                      repo=self.r, input=b"a.txt\n")
        self.assertTrue(out.ok, out.error_text())
        oid = out.text().strip()
        info = f"100644 {oid}\ta.txt\0".encode()
        self.assertTrue(run_git(["update-index", "-z", "--index-info"], self.repo, repo=self.r,
                                index_file=self.index, input=info).ok)
        tree = run_git(["write-tree"], self.repo, repo=self.r, index_file=self.index)
        self.assertTrue(tree.ok)
        self.assertTrue(run_git(["update-ref", "refs/crewdesk/t/s1", tree.text().strip()],
                                self.repo, repo=self.r).ok)
        self.assertTrue(run_git(["update-ref", "--stdin"], self.repo, repo=self.r,
                                input=b"delete refs/crewdesk/t/s1\n").ok)
        self.assertEqual(git(self.repo, "for-each-ref", "refs/crewdesk/").stdout, "")


if __name__ == "__main__":
    unittest.main()
