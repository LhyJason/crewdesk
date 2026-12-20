"""Shared test helpers."""

import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

from crewdesk.protocol import Billing, Level, Member, Turn


def remove_tree(path: str) -> None:
    """Remove a temp folder, read-only files included (git makes its object
    files read-only, and Windows will not delete those as they are)."""
    def retry(func, name, _exc):
        try:
            os.chmod(name, stat.S_IWRITE | stat.S_IREAD)
            func(name)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


class TempDirTestCase(unittest.TestCase):
    """Gives each test its own temporary folder, removed afterwards."""

    def setUp(self) -> None:
        super().setUp()
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="crewdesk-test-"))
        self.addCleanup(remove_tree, self.tmp)
        # A run looks for the project's git repository upwards from its
        # folder; never let a test reach a repository above its temp folder.
        patcher = mock.patch.dict(os.environ,
                                  {"GIT_CEILING_DIRECTORIES": os.path.dirname(self.tmp)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.runs_dir = os.path.join(self.tmp, "runs")
        self.workdir = os.path.join(self.tmp, "project")
        os.makedirs(self.workdir)


def make_member(member_id: str = "worker", ceiling: Level = Level.EDIT,
                adapter: str = "fake-cli") -> Member:
    return Member(id=member_id, name=member_id.title(), adapter=adapter, ceiling=ceiling,
                  billing=Billing.API)


def make_turn(workdir: str, member_id: str = "worker", level: Level = Level.READ,
              brief: str = "统计 README 的行数", **kwargs) -> Turn:
    return Turn(member=member_id, brief=brief, level=level, workdir=workdir, **kwargs)


FAKE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_clis")


def fake_command(name: str):
    """argv prefix that runs tests/fake_clis/<name>.py with this interpreter."""
    import sys
    return [sys.executable, os.path.join(FAKE_DIR, name + ".py")]


def all_levels_here(adapter_class):
    """A subclass of a CLI adapter that declares every level on this platform,
    so the offline tests can drive it on Windows as well as on Linux."""
    from crewdesk.adapters.cli import platform_key

    return type("Test" + adapter_class.__name__, (adapter_class,),
                {"VERIFIED_LEVELS": {platform_key(): tuple(Level)}})


def read_json(path: str):
    import json
    with open(path, encoding="utf-8") as f:
        return json.load(f)
