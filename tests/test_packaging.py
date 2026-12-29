"""Packaging: the version, pyproject.toml, the licence, the Windows launcher
files and ``crewdesk install-shortcut`` (with Windows stood in for)."""

import base64
import contextlib
import fnmatch
import glob
import hashlib
import inspect
import io
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import time
import unittest
from unittest import mock

import crewdesk
from crewdesk import cli, shortcut
from support import TempDirTestCase

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = os.path.join(ROOT, "crewdesk")
WINDOWS = os.path.join(PACKAGE, "windows")
LAUNCHER = os.path.join(WINDOWS, shortcut.LAUNCHER)
WSL_SCRIPT = os.path.join(WINDOWS, shortcut.WSL_SCRIPT)
CMD = os.path.join(ROOT, "scripts", "windows", "crewdesk-web.cmd")
WSL_RELEASE = "5.15.167.4-microsoft-standard-WSL2"
IN_WSL = {"WSL_DISTRO_NAME": "Ubuntu-24.04"}
REPO_URL = "https://github.com/LhyJason/crewdesk"


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def pyproject():
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
        return tomllib.load(f)


class VersionTest(unittest.TestCase):
    def test_version(self):
        self.assertEqual(crewdesk.__version__, "0.1.3")

    def test_version_option(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            cli.main(["--version"])
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(out.getvalue(), f"crewdesk {crewdesk.__version__}\n")

    def test_version_from_python_m(self):
        done = subprocess.run([sys.executable, "-m", "crewdesk", "--version"], cwd=ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.decode().strip(), "crewdesk 0.1.3")

    def test_main_works_as_an_entry_point(self):
        # A console script calls main() with no arguments.
        for parameter in inspect.signature(cli.main).parameters.values():
            self.assertIsNot(parameter.default, inspect.Parameter.empty, parameter.name)


@unittest.skipIf(tomllib is None, "tomllib is in Python 3.11 and later")
class PyprojectTest(unittest.TestCase):
    def setUp(self):
        self.data = pyproject()
        self.project = self.data["project"]

    def test_build_system(self):
        self.assertEqual(self.data["build-system"]["build-backend"], "setuptools.build_meta")
        self.assertTrue(all(r.startswith("setuptools") for r in self.data["build-system"]["requires"]))

    def test_project(self):
        self.assertEqual(self.project["name"], "crewdesk")
        self.assertEqual(self.project["requires-python"], ">=3.10")
        self.assertEqual(self.project["dependencies"], [])
        self.assertEqual(self.project["scripts"], {"crewdesk": "crewdesk.cli:main"})
        self.assertEqual(self.project["license"], "MIT")
        self.assertEqual(self.project["license-files"], ["LICENSE"])
        self.assertTrue(os.path.isfile(os.path.join(ROOT, self.project["readme"])))
        # A licence expression and a licence classifier may not be used together.
        self.assertFalse([c for c in self.project["classifiers"] if c.startswith("License ::")])

    def test_one_version(self):
        self.assertEqual(self.project["dynamic"], ["version"])
        self.assertNotIn("version", self.project)
        self.assertEqual(self.data["tool"]["setuptools"]["dynamic"]["version"],
                         {"attr": "crewdesk.__version__"})

    def test_package_data_covers_the_page_and_the_launcher(self):
        patterns = self.data["tool"]["setuptools"]["package-data"]["crewdesk"]
        matched = set()
        for pattern in patterns:
            matched.update(p for p in glob.glob(os.path.join(PACKAGE, pattern))
                           if os.path.isfile(p))
        for folder in ("web", "windows"):
            for name in os.listdir(os.path.join(PACKAGE, folder)):
                path = os.path.join(PACKAGE, folder, name)
                if os.path.isfile(path):
                    self.assertIn(path, matched)
        for name in shortcut.LAUNCHER_FILES:
            self.assertIn(os.path.join(WINDOWS, name), matched)
        self.assertIn(os.path.join(PACKAGE, "web", "index.html"), matched)

    def test_packages(self):
        self.assertEqual(self.data["tool"]["setuptools"]["packages"]["find"]["include"],
                         ["crewdesk", "crewdesk.*"])

    def test_project_urls_point_to_the_repository(self):
        self.assertEqual(self.project["urls"], {
            "Homepage": REPO_URL,
            "Repository": REPO_URL,
            "Documentation": REPO_URL + "/blob/main/docs/DESIGN.md",
            "Issues": REPO_URL + "/issues",
        })
        path = self.project["urls"]["Documentation"][len(REPO_URL + "/blob/main/"):]
        self.assertTrue(os.path.isfile(os.path.join(ROOT, path)))


class ReadmeLinkTest(unittest.TestCase):
    @staticmethod
    def link_targets(text):
        prose = re.sub(r"^[ \t]*```.*?^[ \t]*```[ \t]*$", "", text, flags=re.M | re.S)
        prose = re.sub(r"`[^`\n]*`", "", prose)
        return re.findall(r"\]\(([^)\s]*)", prose)

    def readme_targets(self):
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
            targets = self.link_targets(f.read())
        self.assertTrue(targets)
        return targets

    def test_readme_has_no_relative_links(self):
        # README.md is the PyPI page, where a relative link leads nowhere.
        for target in self.readme_targets():
            self.assertTrue(target.startswith(("http://", "https://", "#")), target)

    def test_links_into_the_repository_name_existing_files(self):
        prefix = REPO_URL + "/blob/main/"
        for target in self.readme_targets():
            if target.startswith(prefix):
                path = target[len(prefix):].split("#")[0]
                self.assertTrue(os.path.isfile(os.path.join(ROOT, path)), target)

    def test_code_is_not_read_as_a_link(self):
        text = "a [x](https://e.org) `[y](z)`\n```\n[y](z.md)\n```\n  ```text\n[y](z)\n  ```\n"
        self.assertEqual(self.link_targets(text), ["https://e.org"])


def manifest_files(root):
    """The files MANIFEST.in adds to the sdist, for the commands it uses
    (graft, include, global-exclude); any other command fails the test."""
    chosen = set()
    with open(os.path.join(root, "MANIFEST.in"), encoding="utf-8") as f:
        lines = [line.split("#", 1)[0].split() for line in f]
    for words in filter(None, lines):
        command, patterns = words[0], words[1:]
        if command == "graft":
            for folder in patterns:
                for top, dirs, files in os.walk(os.path.join(root, folder)):
                    chosen.update(os.path.relpath(os.path.join(top, n), root).replace(os.sep, "/")
                                  for n in files)
        elif command == "include":
            for pattern in patterns:
                chosen.update(os.path.relpath(p, root).replace(os.sep, "/")
                              for p in glob.glob(os.path.join(root, pattern)) if os.path.isfile(p))
        elif command == "global-exclude":
            chosen = {p for p in chosen
                      if not any(fnmatch.fnmatch(p.rsplit("/", 1)[-1], pat) for pat in patterns)}
        else:
            raise AssertionError(f"MANIFEST.in: {command} is not understood by this test")
    return chosen


class ManifestTest(unittest.TestCase):
    """The sdist carries the tests and every file they read (MANIFEST.in)."""

    def test_every_test_file_and_fixture_is_in_the_sdist(self):
        chosen = manifest_files(ROOT)
        wanted = set()
        for top, dirs, files in os.walk(os.path.join(ROOT, "tests")):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            wanted.update(os.path.relpath(os.path.join(top, n), ROOT).replace(os.sep, "/")
                          for n in files if not n.endswith((".pyc", ".pyo")))
        fake_clis = {p for p in wanted if p.startswith("tests/fake_clis/")}
        self.assertIn("tests/fake_clis/fake_cli.py", fake_clis)
        # Files the tests read outside tests/ (the package, README.md, LICENSE
        # and pyproject.toml go in by themselves), and the published scripts.
        wanted |= {".gitignore"} | set(PUBLIC_SCRIPTS)
        self.assertEqual(sorted(wanted - chosen), [])
        self.assertFalse([p for p in chosen if p.endswith(".pyc") or "__pycache__" in p])

    def test_a_new_fixture_of_any_kind_would_be_included(self):
        # graft takes every file, so a fixture that is not .py needs no new line.
        with open(os.path.join(ROOT, "MANIFEST.in"), encoding="utf-8") as f:
            lines = [line.split("#", 1)[0].split() for line in f]
        self.assertIn(["graft", "tests"], lines)

    def test_manifest_line_endings(self):
        self.assertNotIn(b"\r", read_bytes(os.path.join(ROOT, "MANIFEST.in")))


# The documents published with the code, besides README.md (which goes in by
# itself as the readme).
PUBLIC_DOCS = ("README-zh.md", "docs/DESIGN.md", "docs/DESIGN-zh.md", "docs/CLI-NOTES.md",
               "docs/CLI-NOTES-zh.md", "docs/TROUBLESHOOTING.md", "docs/TROUBLESHOOTING-zh.md")
# The scripts published with the code: the smoke scripts the documents
# describe, and the Windows launcher a test reads.
PUBLIC_SCRIPTS = ("scripts/smoke_real.py", "scripts/smoke_dispatch.py",
                  "scripts/windows/crewdesk-web.cmd")
# Everything MANIFEST.in may name besides the tests/ it grafts. Anything not
# listed here (any other document or note kept in the repository) stays out
# of the sdist, whether or not it exists in this checkout.
MANIFEST_NAMED = PUBLIC_DOCS + PUBLIC_SCRIPTS + (".gitignore",)
# Development demos (scripts/demo_*.py) are not published: they must never
# reach the sdist, whether or not they exist in this checkout.
DEV_DEMO_PATTERN = "scripts/demo_*.py"


def manifest_lines(root):
    with open(os.path.join(root, "MANIFEST.in"), encoding="utf-8") as f:
        return [words for words in (line.split("#", 1)[0].split() for line in f) if words]


class ManifestDocsTest(unittest.TestCase):
    """The public documents go into the sdist, each named on its own; the
    working notes never do."""

    def test_every_public_document_is_included_by_name(self):
        lines = manifest_lines(ROOT)
        chosen = manifest_files(ROOT)
        for doc in PUBLIC_DOCS:
            self.assertTrue(os.path.isfile(os.path.join(ROOT, doc)), doc)
            self.assertIn(["include", doc], lines)
            self.assertIn(doc, chosen)

    def test_no_graft_or_wildcard_can_reach_the_documents(self):
        for words in manifest_lines(ROOT):
            command, patterns = words[0], words[1:]
            if command == "graft":
                for folder in patterns:
                    self.assertNotIn(folder.strip("/"), ("", ".", "docs"))
            elif command == "include":
                for pattern in patterns:
                    if pattern.startswith("docs/") or "/" not in pattern:
                        self.assertFalse(set(pattern) & set("*?["),
                                         f"MANIFEST.in: include {pattern} is a wildcard")
            else:
                # global-exclude only takes files away; anything else
                # (recursive-include, global-include...) is not allowed here.
                self.assertEqual(command, "global-exclude", words)

    def test_only_listed_files_are_named(self):
        # The manifest is a list of names checked against MANIFEST_NAMED, so
        # no other document can be added to it, present in this checkout or not.
        for words in manifest_lines(ROOT):
            command, patterns = words[0], words[1:]
            if command == "graft":
                self.assertEqual(patterns, ["tests"], words)
            elif command == "include":
                for pattern in patterns:
                    self.assertIn(pattern, MANIFEST_NAMED, words)
            else:
                self.assertEqual(command, "global-exclude", words)

    def test_nothing_else_is_chosen(self):
        chosen = manifest_files(ROOT)
        # From docs/, exactly the public documents.
        self.assertEqual(sorted(p for p in chosen if p.startswith("docs/")),
                         sorted(d for d in PUBLIC_DOCS if d.startswith("docs/")))
        # At the top, the Chinese README and .gitignore only (README.md goes in
        # by itself as the readme), so the only Markdown there is the two READMEs.
        self.assertEqual(sorted(p for p in chosen if "/" not in p), [".gitignore", "README-zh.md"])
        # Outside tests/, nothing that is not listed.
        self.assertEqual(sorted(p for p in chosen
                                if not p.startswith("tests/") and p not in MANIFEST_NAMED), [])


class ManifestScriptsTest(unittest.TestCase):
    """The published scripts go into the sdist, each named on its own; the
    development demos never do."""

    def test_every_published_script_is_included_by_name(self):
        lines = manifest_lines(ROOT)
        chosen = manifest_files(ROOT)
        for script in PUBLIC_SCRIPTS:
            self.assertTrue(os.path.isfile(os.path.join(ROOT, script)), script)
            self.assertIn(["include", script], lines)
            self.assertIn(script, chosen)

    def test_development_demos_stay_out(self):
        samples = ("scripts/demo_example.py", "scripts/demo_another_one.py")
        for words in manifest_lines(ROOT):
            command, patterns = words[0], words[1:]
            for pattern in patterns:
                if command == "graft":
                    # Neither scripts/ nor anything above it is grafted.
                    self.assertNotIn(pattern.strip("/"), ("", ".", "scripts"), words)
                elif command == "include":
                    if pattern.startswith("scripts/"):
                        self.assertFalse(set(pattern) & set("*?["),
                                         f"MANIFEST.in: include {pattern} is a wildcard")
                    for sample in samples:
                        self.assertFalse(fnmatch.fnmatch(sample, pattern), (pattern, sample))
        # Whatever this checkout holds, only the published scripts are chosen.
        chosen = manifest_files(ROOT)
        self.assertFalse([p for p in chosen if fnmatch.fnmatch(p, DEV_DEMO_PATTERN)])
        self.assertEqual(sorted(p for p in chosen if p.startswith("scripts/")),
                         sorted(PUBLIC_SCRIPTS))


class FilesTest(unittest.TestCase):
    def test_licence(self):
        with open(os.path.join(ROOT, "LICENSE"), encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(text.startswith("MIT License\n\nCopyright (c) 2026 LhyJason\n"))
        self.assertIn('THE SOFTWARE IS PROVIDED "AS IS"', text)

    def test_gitignore(self):
        with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as f:
            lines = f.read().splitlines()
        for entry in ("build/", "dist/", "*.egg-info/"):
            self.assertIn(entry, lines)

    def test_launcher_encoding(self):
        data = read_bytes(LAUNCHER)
        # Windows PowerShell 5.1 reads a file without a BOM in the ANSI code
        # page, and the messages are partly Chinese.
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        data.decode("utf-8")
        self.assertNotIn(b"\r", data)
        script = read_bytes(WSL_SCRIPT)
        self.assertNotIn(b"\r", script)
        self.assertFalse(script.startswith(b"\xef\xbb\xbf"))
        script.decode("ascii")

    def test_launcher_parameters(self):
        text = read_bytes(LAUNCHER).decode("utf-8")
        params = text[text.index("param("):text.index("$ErrorActionPreference")]
        # The parameters of the launcher before 0.1.0 still work.
        for name in ("Distro", "Port", "CrewdeskHome", "NoBrowser", "WaitSeconds", "Source",
                     "UseSource", "Browser", "Stop"):
            self.assertRegex(params, r"\$" + name + r"\b")
        for mode in ("probe", "stop", "log"):
            self.assertIn(f'Invoke-Wsl "{mode}"', text)
        self.assertIn('New-WslStartInfo "start"', text)

    def test_message_for_a_crewdesk_the_launcher_did_not_start(self):
        # -Stop finds only the launcher's own server (through its pid file),
        # so for a server started elsewhere the message offers Ctrl-C only.
        text = read_bytes(LAUNCHER).decode("utf-8")
        start = text.index("if (Test-CrewdeskPage) {")
        block = text[start:text.index("}", start)]
        joined = re.sub(r'"\s*\+\s*"', "", block)
        self.assertIn("不是这个启动器起的", joined)
        self.assertIn("或者先在它的终端里按 Ctrl-C 停掉它，再双击。", joined)
        self.assertIn("this launcher did not start it", joined)
        self.assertIn("or stop it with Ctrl-C in its terminal and start again.", joined)
        self.assertNotIn("-Stop", block)

    def test_the_launcher_knows_the_page_by_its_title(self):
        # The launcher tells a CrewDesk page from another program by its
        # <title>; PowerShell's -match ignores letter case.
        with open(os.path.join(PACKAGE, "web", "index.html"), encoding="utf-8") as f:
            page = f.read()
        self.assertIn("<title>CrewDesk</title>", page)
        self.assertIn("<h1>CrewDesk</h1>", page)
        text = read_bytes(LAUNCHER).decode("utf-8")
        pattern = re.search(r'\$answer\.Content -match "([^"]+)"', text).group(1)
        self.assertRegex(page, re.compile(pattern, re.IGNORECASE))
        self.assertRegex("<title>crewdesk</title>", re.compile(pattern, re.IGNORECASE))

    def test_cmd_runs_the_packaged_launcher(self):
        text = read_bytes(CMD).decode("ascii")
        match = re.search(r'"%~dp0([^"]+)"', text)
        self.assertIsNotNone(match)
        target = os.path.normpath(os.path.join(os.path.dirname(CMD),
                                               match.group(1).replace("\\", os.sep)))
        self.assertEqual(target, os.path.normpath(LAUNCHER))
        # LF line endings are safe in a .cmd file without labels and goto.
        self.assertNotIn("\r", text)
        self.assertFalse([line for line in text.splitlines() if line.lstrip().startswith(":")])
        self.assertNotIn("goto", text.lower())


def powershell_for_tests():
    """powershell.exe and how to name a file for it, or None."""
    if os.name == "nt":
        exe = shutil.which("powershell.exe") or shutil.which("powershell")
        return (exe, lambda path: path) if exe else None
    if "microsoft" not in shortcut._read_osrelease().lower():
        return None
    exe = shutil.which("powershell.exe") or (
        shortcut.POWERSHELL_FALLBACK if os.path.exists(shortcut.POWERSHELL_FALLBACK) else None)
    if exe is None or shutil.which("wslpath") is None:
        return None

    def windows_path(path):
        return subprocess.run(["wslpath", "-w", path], stdout=subprocess.PIPE,
                              check=True, timeout=30).stdout.decode().strip()
    return exe, windows_path


class LauncherSyntaxTest(unittest.TestCase):
    def test_powershell_parses_the_launcher(self):
        found = powershell_for_tests()
        if found is None:
            self.skipTest("no Windows PowerShell here")
        exe, windows_path = found
        script = (
            "$tokens = $null; $errors = $null\n"
            "[void][System.Management.Automation.Language.Parser]::ParseFile("
            f"{shortcut.ps_quote(windows_path(LAUNCHER))}, [ref]$tokens, [ref]$errors)\n"
            "foreach ($e in $errors) { 'line ' + $e.Extent.StartLineNumber + ': ' + $e.Message }\n"
            "'errors: ' + $errors.Count\n")
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        done = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=120,
                              cwd="/mnt/c" if os.path.isdir("/mnt/c") else None)
        output = done.stdout.decode("utf-8", errors="replace")
        self.assertIn("errors: 0", output, output + done.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "needs bash")
    def test_shell_parses_the_wsl_script(self):
        for shell in ("bash", "sh"):
            if shutil.which(shell):
                done = subprocess.run([shell, "-n", WSL_SCRIPT], stderr=subprocess.PIPE,
                                      timeout=30)
                self.assertEqual(done.returncode, 0, done.stderr)


def ps_function(text, name):
    """The text of one function in a PowerShell script, braces counted."""
    start = text.index(f"function {name}")
    depth = 0
    for i in range(text.index("{", start), len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError(f"{name} does not end")


class LauncherKeyFileTest(TempDirTestCase):
    """The launcher removes only its own key file, after checking the path."""

    def setUp(self):
        super().setUp()
        self.text = read_bytes(LAUNCHER).decode("utf-8-sig")

    def test_every_removal_checks_the_path_first(self):
        remove = ps_function(self.text, "Remove-TokenFile")
        own = ps_function(self.text, "Test-OwnTokenFile")
        # The check comes first; a folder or a link is never removed.
        self.assertLess(remove.index("Test-OwnTokenFile $Path"), remove.index("Remove-Item"))
        self.assertLess(remove.index("PSIsContainer"), remove.index("Remove-Item"))
        self.assertLess(remove.index("ReparsePoint"), remove.index("Remove-Item"))
        # Only serve-NUMBER.token directly in %LOCALAPPDATA%\crewdesk.
        self.assertIn('Join-Path $env:LOCALAPPDATA "crewdesk"', own)
        self.assertIn("GetFullPath", own)
        self.assertIn("GetDirectoryName($full) -ne $dir", own)
        self.assertIn("'^serve-[0-9]+\\.token$'", own)
        # Nothing else in the launcher removes a file.
        rest = self.text.replace(remove, "")
        self.assertEqual(re.findall(r"Remove-Item\b[^\n]*", rest),
                         ["Remove-Item Env:CREWDESK_SERVE_TOKEN"])
        for other in ("::Delete(", "del ", "rm ", "Clear-Content"):
            self.assertNotIn(other, rest)
        # -Stop, a stale key and an empty file all go through it.
        self.assertEqual(self.text.count("Remove-TokenFile $TokenFile"), 3)
        self.assertIn('if ($state -eq "stale") { Remove-TokenFile $TokenFile }', self.text)
        # The WSL half is told which file to remove when the server stops.
        self.assertIn('Add-WslEnv "CREWDESK_LAUNCHER_TOKEN_FILE" $TokenFile', self.text)

    def test_powershell_removes_only_the_own_file(self):
        found = powershell_for_tests()
        if found is None:
            self.skipTest("no Windows PowerShell here")
        exe, windows_path = found
        local = os.path.join(self.tmp, "Local")  # stands in for %LOCALAPPDATA%
        app = os.path.join(local, "crewdesk")
        paths = {
            "own": os.path.join(app, "serve-8787.token"),
            "other port, also own": os.path.join(app, "serve-1.token"),
            "another name": os.path.join(app, "serve-8787.token.bak"),
            "not a key file": os.path.join(app, "notes.txt"),
            "outside": os.path.join(local, "serve-8787.token"),
            "another folder": os.path.join(local, "other", "serve-8787.token"),
            "deeper": os.path.join(app, "sub", "serve-8787.token"),
        }
        for path in paths.values():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="ascii") as f:
                f.write("key")
        folder = os.path.join(app, "serve-9.token")
        os.makedirs(folder)
        given = dict(paths, **{"a folder": folder,
                               "a .. part": os.path.join(app, "..", "serve-8787.token")})
        lines = [
            "$errors = $null",
            "$ast = [System.Management.Automation.Language.Parser]::ParseFile("
            f"{shortcut.ps_quote(windows_path(LAUNCHER))}, [ref]$null, [ref]$errors)",
            "foreach ($f in $ast.FindAll({ param($n) $n -is "
            "[System.Management.Automation.Language.FunctionDefinitionAst] }, $true)) {",
            "    if ($f.Name -in @('Test-OwnTokenFile', 'Remove-TokenFile')) "
            "{ Invoke-Expression $f.Extent.Text }",
            "}",
            # Only this PowerShell process sees the stand-in.
            f"$env:LOCALAPPDATA = {shortcut.ps_quote(windows_path(local))}",
        ]
        for name, path in given.items():
            lines.append(f"Remove-TokenFile {shortcut.ps_quote(windows_path(path))}")
        lines.append("$env:LOCALAPPDATA = ''")
        lines.append(f"'own without LOCALAPPDATA: ' + (Test-OwnTokenFile "
                     f"{shortcut.ps_quote(windows_path(paths['own']))})")
        lines.append("'done'")
        encoded = base64.b64encode("\n".join(lines).encode("utf-16-le")).decode("ascii")
        done = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=120,
                              cwd="/mnt/c" if os.path.isdir("/mnt/c") else None)
        output = done.stdout.decode("utf-8", errors="replace")
        self.assertIn("done", output, output + done.stderr.decode("utf-8", "replace"))
        self.assertIn("own without LOCALAPPDATA: False", output)
        self.assertFalse(os.path.exists(paths["own"]))
        self.assertFalse(os.path.exists(paths["other port, also own"]))
        for name in ("another name", "not a key file", "outside", "another folder", "deeper"):
            self.assertTrue(os.path.exists(paths[name]), name)
        self.assertTrue(os.path.isdir(folder))


class LauncherProbeTest(unittest.TestCase):
    """The launcher bypasses system proxies, tries localhost then 127.0.0.1,
    and reports the last probe error without leaking the token."""

    def setUp(self):
        self.text = read_bytes(LAUNCHER).decode("utf-8-sig")

    def test_probe_helpers_bypass_proxy_and_fallback(self):
        self.assertIn("[System.Net.WebRequest]::DefaultWebProxy = New-Object System.Net.WebProxy",
                      self.text)
        self.assertIn('$ProbeHosts = @("localhost", "127.0.0.1")', self.text)
        session = ps_function(self.text, "New-DirectWebSession")
        self.assertIn("System.Net.WebProxy", session)
        fmt = ps_function(self.text, "Format-ProbeError")
        self.assertIn("[redacted]", fmt)
        self.assertIn("$Secret", fmt)
        for name in ("Test-Token", "Get-TokenState", "Test-CrewdeskPage"):
            fn = ps_function(self.text, name)
            self.assertIn("-WebSession (New-DirectWebSession)", fn, name)
        for name in ("Test-Token", "Get-TokenState", "Test-PortInUse"):
            fn = ps_function(self.text, name)
            self.assertIn("foreach ($h in $ProbeHosts)", fn, name)
        self.assertIn("最后一次探测错误 / Last probe error:", self.text)

    def test_powershell_probe_success_unauthorized_and_closed(self):
        found = powershell_for_tests()
        if found is None:
            self.skipTest("no Windows PowerShell here")
        import http.server
        import threading

        exe, windows_path = found
        good_token = "secret-probe-token-1234567890abcd"
        bad_token = "wrong-probe-token-1234567890abcde"

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/session" and self.headers.get("X-Crewdesk-Token") == good_token:
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                else:
                    self.send_response(401)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def run_probe(token):
            lines = [
                "$ErrorActionPreference = 'Stop'",
                "$ProgressPreference = 'SilentlyContinue'",
                "[System.Net.WebRequest]::DefaultWebProxy = New-Object System.Net.WebProxy",
                f"$Port = {port}",
                '$ProbeHosts = @("localhost", "127.0.0.1")',
                f'$script:Base = "http://localhost:{port}"',
                '$script:LastProbeError = ""',
                "$errors = $null",
                "$ast = [System.Management.Automation.Language.Parser]::ParseFile("
                f"{shortcut.ps_quote(windows_path(LAUNCHER))}, [ref]$null, [ref]$errors)",
                "foreach ($f in $ast.FindAll({ param($n) $n -is "
                "[System.Management.Automation.Language.FunctionDefinitionAst] }, $true)) {",
                "    if ($f.Name -in @('New-DirectWebSession', 'Format-ProbeError', 'Test-Token')) "
                "{ Invoke-Expression $f.Extent.Text }",
                "}",
                f"$ok = Test-Token {shortcut.ps_quote(token)}",
                "'OK=' + $ok",
                "'BASE=' + $script:Base",
                "'ERR=' + $script:LastProbeError",
            ]
            encoded = base64.b64encode("\n".join(lines).encode("utf-16-le")).decode("ascii")
            done = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=120,
                                  cwd="/mnt/c" if os.path.isdir("/mnt/c") else None)
            output = done.stdout.decode("utf-8", errors="replace")
            self.assertEqual(done.returncode, 0, output + done.stderr.decode("utf-8", "replace"))
            result = {}
            for line in output.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    result[k.strip()] = v.strip()
            return result

        try:
            ok_res = run_probe(good_token)
            self.assertEqual(ok_res.get("OK"), "True", ok_res)
            self.assertIn(ok_res.get("BASE"), (f"http://localhost:{port}", f"http://127.0.0.1:{port}"))
            self.assertEqual(ok_res.get("ERR"), "", ok_res)

            bad_res = run_probe(bad_token)
            self.assertEqual(bad_res.get("OK"), "False", bad_res)
            self.assertIn("401", bad_res.get("ERR", ""), bad_res)
            self.assertNotIn(bad_token, bad_res.get("ERR", ""), bad_res)
        finally:
            server.shutdown()
            server.server_close()

        closed_res = run_probe(good_token)
        self.assertEqual(closed_res.get("OK"), "False", closed_res)
        self.assertIn("localhost:", closed_res.get("ERR", ""), closed_res)
        self.assertIn("127.0.0.1:", closed_res.get("ERR", ""), closed_res)
        self.assertNotIn(good_token, closed_res.get("ERR", ""), closed_res)


class LauncherUpgradeAndFocusTest(unittest.TestCase):
    """The launcher checks /api/session for stale/mismatched servers and uses
    dedicated browser profiles with window-focusing helpers."""

    def setUp(self):
        self.text = read_bytes(LAUNCHER).decode("utf-8-sig")

    def test_launcher_version_matches_package_version(self):
        match = re.search(r'^\$LauncherVersion\s*=\s*"([^"]+)"', self.text, re.M)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), crewdesk.__version__)

    def test_powershell_stale_message_profile_dir_and_focus_helper(self):
        found = powershell_for_tests()
        if found is None:
            self.skipTest("no Windows PowerShell here")
        exe, windows_path = found
        lines = [
            "$ErrorActionPreference = 'Stop'",
            f'$LauncherVersion = "{crewdesk.__version__}"',
            "$Port = 8787",
            '$AppDir = "C:\\Users\\Test\\AppData\\Local\\crewdesk"',
            "$errors = $null",
            "$ast = [System.Management.Automation.Language.Parser]::ParseFile("
            f"{shortcut.ps_quote(windows_path(LAUNCHER))}, [ref]$null, [ref]$errors)",
            "foreach ($f in $ast.FindAll({ param($n) $n -is "
            "[System.Management.Automation.Language.FunctionDefinitionAst] }, $true)) {",
            "    if ($f.Name -in @('Get-StaleServerMessage', 'Get-BrowserProfileDir', "
            "'Focus-ExistingWindow')) { Invoke-Expression $f.Extent.Text }",
            "}",
            "'PROFILE_8787=' + (Get-BrowserProfileDir 'chrome')",
            "$Port = 8799",
            "'PROFILE_8799=' + (Get-BrowserProfileDir 'edge')",
            "$Port = 8787",
            "'OK_MSG=' + (Get-StaleServerMessage ([pscustomobject]@{version=$LauncherVersion; assets_ok=$true; stale=$false}))",
            "'ASSETS_MSG=' + ((Get-StaleServerMessage ([pscustomobject]@{version=$LauncherVersion; assets_ok=$false; stale=$true})) -replace \"`r?`n\", ' ')",
            "'STALE_MSG=' + ((Get-StaleServerMessage ([pscustomobject]@{version=$LauncherVersion; assets_ok=$true; stale=$true})) -replace \"`r?`n\", ' ')",
            "'VER_MSG=' + ((Get-StaleServerMessage ([pscustomobject]@{version='9.9.9'; assets_ok=$true; stale=$false})) -replace \"`r?`n\", ' ')",
            "'FOCUS_MISS=' + (Focus-ExistingWindow 'chrome' 'C:\\no-such-crewdesk-profile-dir-xyz')",
        ]
        encoded = base64.b64encode("\n".join(lines).encode("utf-16-le")).decode("ascii")
        done = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=120,
                              cwd="/mnt/c" if os.path.isdir("/mnt/c") else None)
        output = done.stdout.decode("utf-8", "replace")
        self.assertEqual(done.returncode, 0, output + done.stderr.decode("utf-8", "replace"))
        result = {}
        for line in output.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                result[k.strip()] = v.strip()
        self.assertEqual(result.get("PROFILE_8787"),
                         r"C:\Users\Test\AppData\Local\crewdesk\browser-profile\chrome")
        self.assertEqual(result.get("PROFILE_8799"),
                         r"C:\Users\Test\AppData\Local\crewdesk\browser-profile\edge-8799")
        self.assertEqual(result.get("OK_MSG"), "")
        self.assertIn("Stop CrewDesk", result.get("ASSETS_MSG", ""))
        self.assertIn("Stop CrewDesk", result.get("STALE_MSG", ""))
        self.assertIn("9.9.9", result.get("VER_MSG", ""))
        self.assertIn(crewdesk.__version__, result.get("VER_MSG", ""))
        self.assertEqual(result.get("FOCUS_MISS"), "False")


FAKE_CREWDESK = """\
#!{python}
import hashlib, os, sys, time
print("fake crewdesk", " ".join(sys.argv[1:]), flush=True)
# Whether the key arrived, without writing the key itself to the log.
key = os.environ.get("CREWDESK_SERVE_TOKEN")
print("token-sha256=" + (hashlib.sha256(key.encode()).hexdigest() if key else "None"),
      flush=True)
print("launcher-env=" + str(sorted(k for k in os.environ if k.startswith("CREWDESK_LAUNCHER_"))),
      flush=True)
print("cwd=" + os.getcwd(), flush=True)
if os.environ.get("FAKE_STAY"):
    time.sleep(60)
"""


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"),
                     "the WSL half runs in Linux bash (/proc)")
class WslScriptTest(TempDirTestCase):
    """crewdesk-wsl.sh, with a fake crewdesk command."""

    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "home")
        self.bin = os.path.join(self.home, ".local", "bin")
        os.makedirs(self.bin)
        self.env = {"HOME": self.home, "PATH": "/usr/bin:/bin", "CREWDESK_LAUNCHER_PORT": "8799",
                    "LANG": "C.UTF-8"}
        self.data = os.path.join(self.home, ".crewdesk")
        self.log = os.path.join(self.data, "serve.log")
        self.pidfile = os.path.join(self.data, "serve-8799.pid")

    def install_fake(self):
        path = os.path.join(self.bin, "crewdesk")
        with open(path, "w", encoding="utf-8") as f:
            f.write(FAKE_CREWDESK.format(python=sys.executable))
        os.chmod(path, 0o755)
        return path

    def make_source(self):
        source = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(source, "crewdesk"))
        for name in ("server.py", "__init__.py"):
            open(os.path.join(source, "crewdesk", name), "w").close()
        with open(os.path.join(source, "crewdesk", "__main__.py"), "w", encoding="utf-8") as f:
            f.write(FAKE_CREWDESK.format(python=sys.executable).split("\n", 1)[1])
        return source

    def run_script(self, mode, **extra):
        env = dict(self.env, **extra)
        done = subprocess.run(["bash", WSL_SCRIPT, mode], env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=120)
        return done.returncode, done.stdout.decode("utf-8", errors="replace")

    def read_log(self, path=None):
        with open(path or self.log, encoding="utf-8") as f:
            return f.read()

    def test_probe_installed(self):
        command = self.install_fake()
        code, out = self.run_script("probe", WSL_DISTRO_NAME="Test-1")
        self.assertEqual(code, 0)
        self.assertIn("crewdesk-launcher: distro Test-1\n", out)
        self.assertIn(f"crewdesk-launcher: log {self.log}\n", out)
        self.assertIn(f"crewdesk-launcher: run installed {command}\n", out)
        self.assertNotIn("running", out)
        self.assertFalse(os.path.exists(self.data))  # a probe writes nothing

    def test_probe_missing_and_source(self):
        code, out = self.run_script("probe")
        self.assertIn("crewdesk-launcher: missing\n", out)
        source = self.make_source()
        code, out = self.run_script("probe", CREWDESK_LAUNCHER_SOURCE=source)
        self.assertIn(f"crewdesk-launcher: run source {source}\n", out)
        # An installed command comes first, unless the source is asked for.
        command = self.install_fake()
        code, out = self.run_script("probe", CREWDESK_LAUNCHER_SOURCE=source)
        self.assertIn(f"crewdesk-launcher: run installed {command}\n", out)
        code, out = self.run_script("probe", CREWDESK_LAUNCHER_SOURCE=source,
                                    CREWDESK_LAUNCHER_USE_SOURCE="1")
        self.assertIn(f"crewdesk-launcher: run source {source}\n", out)
        # A folder that is not a crewdesk source tree is not used.
        os.remove(os.path.join(source, "crewdesk", "server.py"))
        code, out = self.run_script("probe", CREWDESK_LAUNCHER_SOURCE=source,
                                    CREWDESK_LAUNCHER_USE_SOURCE="1")
        self.assertIn("crewdesk-launcher: missing\n", out)

    def test_data_folder(self):
        code, out = self.run_script("probe", CREWDESK_HOME=os.path.join(self.tmp, "env-home"))
        self.assertIn(f"log {self.tmp}/env-home/serve.log\n", out)
        code, out = self.run_script("probe", CREWDESK_HOME=os.path.join(self.tmp, "env-home"),
                                    CREWDESK_LAUNCHER_HOME=os.path.join(self.tmp, "given"))
        self.assertIn(f"log {self.tmp}/given/serve.log\n", out)

    def test_start_installed(self):
        self.install_fake()
        key = "k" * 43
        code, _ = self.run_script("start", CREWDESK_SERVE_TOKEN=key)
        self.assertEqual(code, 0)
        log = self.read_log()
        self.assertIn("crewdesk-launcher: ", log)
        self.assertIn("fake crewdesk serve --port 8799 --no-browser\n", log)
        # The key reached the server, and the log does not hold it.
        self.assertIn("token-sha256=" + hashlib.sha256(key.encode()).hexdigest() + "\n", log)
        self.assertNotIn(key, log)
        self.assertIn("launcher-env=[]\n", log)
        self.assertIn(f"cwd={self.home}\n", log)
        self.assertIn("server stopped (exit code 0)", log)
        self.assertEqual(stat.S_IMODE(os.stat(self.log).st_mode), 0o600)
        # The server has exited: its pid file is gone.
        self.assertFalse(os.path.exists(self.pidfile))
        # The log before is kept once.
        self.run_script("start")
        self.assertIn("token-sha256=None\n", self.read_log())
        self.assertIn("token-sha256=" + hashlib.sha256(key.encode()).hexdigest(),
                      self.read_log(self.log + ".1"))

    def test_start_with_home_and_source(self):
        source = self.make_source()
        given = os.path.join(self.tmp, "given")
        code, _ = self.run_script("start", CREWDESK_LAUNCHER_SOURCE=source,
                                  CREWDESK_LAUNCHER_HOME=given)
        self.assertEqual(code, 0)
        log = self.read_log(os.path.join(given, "serve.log"))
        self.assertIn(f"fake crewdesk --home {given} serve --port 8799 --no-browser\n", log)
        self.assertIn(f"cwd={source}\n", log)

    def test_start_missing(self):
        code, _ = self.run_script("start")
        self.assertEqual(code, 127)
        self.assertIn("crewdesk-launcher: crewdesk not found", self.read_log())

    def start_staying(self, **extra):
        """Start mode with a fake server that stays; returns the shell and
        the server's pid (the pid file names the server, a child)."""
        shell = subprocess.Popen(["bash", WSL_SCRIPT, "start"],
                                 env=dict(self.env, FAKE_STAY="1", **extra))
        self.addCleanup(lambda: shell.poll() is None and shell.kill())
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            # The log is started afresh before the pid file is written.
            if os.path.exists(self.pidfile) and "cwd=" in self.read_log():
                break
            time.sleep(0.05)
        with open(self.pidfile, encoding="ascii") as f:
            pid = int(f.read())
        self.addCleanup(self.kill_quietly, pid)
        return shell, pid

    @staticmethod
    def kill_quietly(pid):
        try:
            os.kill(pid, 9)
        except OSError:
            pass

    def key_file(self, *parts):
        path = os.path.join(self.tmp, "appdata", *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="ascii") as f:
            f.write("k" * 43)
        return path

    def test_running_server_stop_and_stale_pid(self):
        self.install_fake()
        key_file = self.key_file("crewdesk", "serve-8799.token")
        shell, pid = self.start_staying(CREWDESK_LAUNCHER_TOKEN_FILE=key_file)
        code, out = self.run_script("probe")
        self.assertIn(f"crewdesk-launcher: running {pid}\n", out)
        # A second start does not start another, and leaves the key file alone.
        code, _ = self.run_script("start", CREWDESK_LAUNCHER_TOKEN_FILE=key_file)
        self.assertEqual(code, 3)
        self.assertIn(f"already running (pid {pid})", self.read_log())
        self.assertTrue(os.path.exists(key_file))
        code, out = self.run_script("stop")
        self.assertEqual(code, 0, out)
        self.assertIn(f"crewdesk-launcher: stopped {pid}\n", out)
        # The fake server dies of the SIGTERM; the shell exits the same way.
        self.assertEqual(shell.wait(timeout=30), 128 + 15)
        self.assertFalse(os.path.exists(self.pidfile))
        self.assertFalse(os.path.exists(key_file))  # removed once the server stopped
        code, out = self.run_script("stop")
        self.assertIn("crewdesk-launcher: not-running\n", out)
        # A pid file naming some other process is not trusted.
        with open(self.pidfile, "w", encoding="ascii") as f:
            f.write(f"{os.getpid()}\n")
        code, out = self.run_script("probe")
        self.assertNotIn("running", out)
        code, out = self.run_script("stop")
        self.assertIn("crewdesk-launcher: not-running\n", out)
        self.assertFalse(os.path.exists(self.pidfile))

    def test_the_key_file_is_removed_when_the_server_stops(self):
        self.install_fake()
        key = "Key_" + "x" * 40
        key_file = self.key_file("crewdesk", "serve-8799.token")
        code, _ = self.run_script("start", CREWDESK_SERVE_TOKEN=key,
                                  CREWDESK_LAUNCHER_TOKEN_FILE=key_file)
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(key_file))
        log = self.read_log()
        self.assertNotIn(key, log)
        self.assertNotIn("left alone", log)
        # A signal sent to the shell reaches the server, and the file still goes.
        key_file = self.key_file("crewdesk", "serve-8799.token")
        shell, pid = self.start_staying(CREWDESK_LAUNCHER_TOKEN_FILE=key_file)
        shell.terminate()
        self.assertEqual(shell.wait(timeout=30), 128 + 15)
        self.assertFalse(os.path.exists(f"/proc/{pid}/cmdline") and
                         "serve" in open(f"/proc/{pid}/cmdline").read())
        self.assertFalse(os.path.exists(key_file))
        self.assertFalse(os.path.exists(self.pidfile))

    def test_only_the_launchers_own_key_file_is_removed(self):
        self.install_fake()
        appdata = os.path.join(self.tmp, "appdata")
        outside = self.key_file("precious.txt")
        cases = {
            "another port": self.key_file("crewdesk", "serve-8787.token"),
            "another name": self.key_file("crewdesk", "serve-8799.token.bak"),
            "not a key file": self.key_file("crewdesk", "notes.txt"),
            "not in a crewdesk folder": self.key_file("other", "serve-8799.token"),
            "deeper": self.key_file("crewdesk", "sub", "serve-8799.token"),
        }
        given = dict((name, path) for name, path in cases.items())
        given["a .. part"] = os.path.join(appdata, "other", "..", "crewdesk", "serve-8799.token")
        given["a . part"] = os.path.join(appdata, "crewdesk", ".", "serve-8799.token")
        given["relative"] = os.path.join("crewdesk", "serve-8799.token")
        own = os.path.join(appdata, "crewdesk", "serve-8799.token")
        for name, path in given.items():
            with self.subTest(name):
                self.key_file("crewdesk", "serve-8799.token")
                code, _ = self.run_script("start", CREWDESK_LAUNCHER_TOKEN_FILE=path)
                self.assertEqual(code, 0)
                self.assertIn("is not one crewdesk removes; it is left alone", self.read_log())
                self.assertTrue(os.path.exists(own))
                for kept in cases.values():
                    self.assertTrue(os.path.exists(kept), kept)
        # A link named like the key file is not followed or removed, nor is a folder.
        os.remove(own)
        os.symlink(outside, own)
        self.run_script("start", CREWDESK_LAUNCHER_TOKEN_FILE=own)
        self.assertTrue(os.path.islink(own))
        self.assertTrue(os.path.exists(outside))
        os.remove(own)
        os.mkdir(own)
        self.run_script("start", CREWDESK_LAUNCHER_TOKEN_FILE=own)
        self.assertTrue(os.path.isdir(own))

    def test_a_windows_key_file_path_is_turned_into_a_linux_one(self):
        self.install_fake()
        # A stand-in for wslpath, first on PATH: C:\X -> <tmp>/mnt/c/X.
        fake = os.path.join(self.bin, "wslpath")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\n[ \"$1\" = -u ] || exit 1\n"
                    f"printf '%s\\n' \"$2\" | sed -e 's|^C:|{self.tmp}/mnt/c|' "
                    "-e 's|\\\\|/|g'\n")
        os.chmod(fake, 0o755)
        key_file = os.path.join(self.tmp, "mnt", "c", "Users", "O'Neil Test", "AppData", "Local",
                                "crewdesk", "serve-8799.token")
        os.makedirs(os.path.dirname(key_file))
        open(key_file, "w").close()
        windows = "C:\\Users\\O'Neil Test\\AppData\\Local\\crewdesk\\serve-8799.token"
        code, _ = self.run_script("start", PATH=self.bin + ":/usr/bin:/bin",
                                  CREWDESK_LAUNCHER_TOKEN_FILE=windows)
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(key_file), self.read_log())

    def test_log_and_bad_input(self):
        self.install_fake()
        self.run_script("start")
        code, out = self.run_script("log")
        self.assertEqual(code, 0)
        self.assertIn(f"crewdesk-launcher: log {self.log}\n", out)
        self.assertIn("fake crewdesk serve", out)
        self.assertEqual(self.run_script("dance")[0], 2)
        self.assertEqual(self.run_script("probe", CREWDESK_LAUNCHER_PORT="80; rm -rf /")[0], 2)


class FakeWindows:
    """Stands in for powershell.exe and wslpath."""

    def __init__(self, root, user="O'Neil Test"):
        self.root = root
        self.local = f"C:\\Users\\{user}\\AppData\\Local"
        self.desktop = f"C:\\Users\\{user}\\Desktop"
        self.scripts = []

    def powershell(self, script):
        if script == shortcut.FOLDERS_SCRIPT:
            return f"\ufeff{self.local}\r\n{self.desktop}\r\n"
        self.scripts.append(script)
        return ""

    def wslpath(self, path):
        drive, rest = path.split(":", 1)
        return self.root + "/mnt/" + drive.lower() + rest.replace("\\", "/")


class ShortcutTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.windows = FakeWindows(self.tmp)
        self.app_dir_wsl = self.tmp + "/mnt/c/Users/O'Neil Test/AppData/Local/crewdesk"

    def install(self, dry_run=False, port=8787, have=None, **kwargs):
        out = io.StringIO()
        shortcut.install_shortcut(out, port=port, dry_run=dry_run, system=self.windows,
                                  environ=kwargs.pop("environ", IN_WSL),
                                  osrelease=kwargs.pop("osrelease", WSL_RELEASE),
                                  have_command=lambda name: have, **kwargs)
        return out.getvalue()

    def test_dry_run(self):
        out = self.install(dry_run=True, have="/home/u/.local/bin/crewdesk")
        app = "C:\\Users\\O'Neil Test\\AppData\\Local\\crewdesk"
        launcher = app + "\\crewdesk-launcher.ps1"
        self.assertIn("WSL distribution Ubuntu-24.04, port 8787", out)
        self.assertIn(f"-> {launcher}\n", out)
        self.assertIn(f"-> {app}\\crewdesk-wsl.sh\n", out)
        self.assertIn(f"icon      {app}\\crewdesk.ico\n", out)
        self.assertIn("shortcut  C:\\Users\\O'Neil Test\\Desktop\\CrewDesk.lnk\n", out)
        self.assertIn(f"shortcut  {app}\\Stop CrewDesk.lnk\n", out)
        self.assertIn("powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden "
                      f"-File \"{launcher}\" -Distro Ubuntu-24.04\n", out)
        self.assertIn(f"-File \"{launcher}\" -Distro Ubuntu-24.04 -Stop\n", out)
        self.assertIn("Dry run: nothing was written.", out)
        self.assertNotIn("-Source", out)
        self.assertEqual(os.listdir(self.tmp), ["project"])  # nothing written
        self.assertEqual(self.windows.scripts, [])  # no shortcut made

    def test_install(self):
        out = self.install(port=8790, have="/usr/bin/crewdesk")
        for name in shortcut.LAUNCHER_FILES:
            self.assertEqual(read_bytes(os.path.join(self.app_dir_wsl, name)),
                             read_bytes(os.path.join(WINDOWS, name)))
        self.assertEqual(read_bytes(os.path.join(self.app_dir_wsl, shortcut.ICON)),
                         shortcut.icon_bytes())
        self.assertEqual(len(self.windows.scripts), 1)
        script = self.windows.scripts[0]
        app = "C:\\Users\\O''Neil Test\\AppData\\Local\\crewdesk"  # quoted for PowerShell
        self.assertIn("$link = $shell.CreateShortcut('C:\\Users\\O''Neil Test\\Desktop\\"
                      "CrewDesk.lnk')", script)
        self.assertIn(f"$link = $shell.CreateShortcut('{app}\\Stop CrewDesk.lnk')", script)
        self.assertIn("$link.Description = 'CrewDesk'", script)
        self.assertIn("$link.Description = 'Stop CrewDesk'", script)
        # A shortcut of the same name in other letter case (crewdesk.lnk from
        # an older version) is removed before each one is written, and only
        # that: the name must differ in case alone.
        self.assertIn("Get-ChildItem -LiteralPath 'C:\\Users\\O''Neil Test\\Desktop' -Force "
                      "-ErrorAction SilentlyContinue | Where-Object { $_.Name -ieq 'CrewDesk.lnk' "
                      "-and $_.Name -cne 'CrewDesk.lnk' } | Remove-Item -Force\n"
                      "$link = $shell.CreateShortcut(", script)
        self.assertIn(f"Get-ChildItem -LiteralPath '{app}' -Force -ErrorAction SilentlyContinue | "
                      "Where-Object { $_.Name -ieq 'Stop CrewDesk.lnk' -and $_.Name -cne "
                      "'Stop CrewDesk.lnk' } | Remove-Item -Force\n", script)
        self.assertEqual(script.count("Remove-Item"), 2)
        self.assertIn(f"$link.Arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden "
                      f"-File \"{app}\\crewdesk-launcher.ps1\" -Distro Ubuntu-24.04 -Port 8790'",
                      script)
        self.assertIn("-Distro Ubuntu-24.04 -Port 8790 -Stop'", script)
        self.assertIn(f"$link.IconLocation = '{app}\\crewdesk.ico,0'", script)
        self.assertIn(f"$link.WorkingDirectory = '{app}'", script)
        self.assertEqual(script.count("$link.WindowStyle = 7"), 2)
        self.assertEqual(script.count("$link.Save()"), 2)
        self.assertIn("System32\\WindowsPowerShell\\v1.0\\powershell.exe", script)
        self.assertIn("Done.", out)

    def test_source_folder_when_no_command(self):
        out = self.install(dry_run=True, have=None)
        self.assertIn(f"-Source {ROOT}" if " " not in ROOT else f'-Source "{ROOT}"', out)
        # An installed package (no pyproject.toml beside it) gives no source.
        installed = os.path.join(self.tmp, "site-packages", "crewdesk")
        shutil.copytree(WINDOWS, os.path.join(installed, "windows"))
        open(os.path.join(installed, "server.py"), "w").close()
        out = self.install(dry_run=True, have=None, package_dir=installed)
        self.assertNotIn("-Source", out)

    def test_not_in_wsl(self):
        for environ, release in (({}, WSL_RELEASE), (IN_WSL, ""), (IN_WSL, "6.8.0-generic")):
            with self.assertRaises(shortcut.ShortcutError) as caught:
                self.install(dry_run=True, environ=environ, osrelease=release)
            self.assertIn("runs inside WSL", str(caught.exception))
        with self.assertRaises(shortcut.ShortcutError):
            self.install(dry_run=True, environ={"WSL_DISTRO_NAME": "bad name"})
        with self.assertRaises(shortcut.ShortcutError):
            self.install(dry_run=True, port=0)

    def test_folders_must_look_like_windows_paths(self):
        self.windows.local = "/not/windows"
        with self.assertRaises(shortcut.ShortcutError):
            self.install(dry_run=True)

    def test_command_line(self):
        out = io.StringIO()
        with mock.patch.object(shortcut, "_read_osrelease", return_value=""):
            code = cli.main(["install-shortcut", "--dry-run"], out=out)
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("crewdesk: install-shortcut runs inside WSL", out.getvalue())
        out = io.StringIO()
        with mock.patch.object(shortcut, "_read_osrelease", return_value=WSL_RELEASE), \
                mock.patch.dict(os.environ, IN_WSL), \
                mock.patch.object(shortcut, "System", lambda: self.windows):
            code = cli.main(["install-shortcut", "--dry-run", "--port", "8791"], out=out)
        self.assertEqual(code, cli.EXIT_OK, out.getvalue())
        self.assertIn("-Distro Ubuntu-24.04 -Port 8791", out.getvalue())
        self.assertEqual(os.listdir(self.tmp), ["project"])

    def test_ps_quote(self):
        self.assertEqual(shortcut.ps_quote("a'b\u2019c"), "'a''b\u2019\u2019c'")

    def test_icon(self):
        data = shortcut.icon_bytes()
        reserved, kind, count = struct.unpack_from("<HHH", data, 0)
        self.assertEqual((reserved, kind, count), (0, 1, len(shortcut.ICON_SIZES)))
        end = 6 + 16 * count
        for i, size in enumerate(shortcut.ICON_SIZES):
            width, height, _, _, planes, bits, length, offset = struct.unpack_from(
                "<BBBBHHII", data, 6 + 16 * i)
            self.assertEqual((width, height, planes, bits), (size % 256, size % 256, 1, 32))
            self.assertEqual(offset, end)
            image = data[offset:offset + length]
            if size > 48:
                self.assertTrue(image.startswith(b"\x89PNG\r\n\x1a\n"))
            else:
                self.assertEqual(struct.unpack_from("<Iii", image, 0), (40, size, 2 * size))
                self.assertEqual(length, 40 + size * size * 4 + ((size + 31) // 32) * 4 * size)
            end = offset + length
        self.assertEqual(end, len(data))
        self.assertTrue(os.path.isfile(shortcut.ICON_FILE))
        self.assertEqual(data, read_bytes(shortcut.ICON_FILE))
        pixels = shortcut.icon_pixels(16)
        self.assertEqual(pixels[0][0][3], 0)  # the rounded corner is clear
        self.assertEqual(pixels[8][8], (0xF6, 0xA3, 0x2B, 255))  # orange center
        self.assertEqual(pixels[3][8], (0x8B, 0x5E, 0xEC, 255))  # purple top arc
        self.assertEqual(pixels[8][3], (0x48, 0x5B, 0xE6, 255))  # blue left arc
        self.assertEqual(pixels[12][8], (0x6E, 0x82, 0xF5, 255))  # light blue bottom arc


if __name__ == "__main__":
    unittest.main()
