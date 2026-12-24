#!/usr/bin/env python3
"""`child_env`: a program of the target is never the `git`, `gh` or `zstd` that is run on it."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import NEWEST_RELEASE, REPO_ROOT, cli_env

import support
from workflow_manager import cli, compatibility, retention, retention_cleanup
from workflow_manager.child_env import child_env
from workflow_manager.fixture import init_git_repo
from workflow_manager.install import bootstrap

PROGRAMS = ("git", "gh", "zstd")
SCRIPT = """import json, os, shutil
print(json.dumps([os.environ.get("PATH"), [shutil.which(p) for p in ("git", "gh", "zstd")]]))
"""


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.target = self.base / "target"
        init_git_repo(self.target)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.target)

    def path(self, *entries):
        return mock.patch.dict(os.environ, {"PATH": os.pathsep.join(entries)})


class TestThePath(Case):
    def kept(self, *entries):
        with self.path(*entries):
            return child_env(self.target).get("PATH")

    def test_only_absolute_entries_outside_the_target_stay_and_keep_their_order(self):
        (self.target / "bin").mkdir()
        (self.base / "tools").mkdir()
        (self.base / "link").symlink_to(self.target / "bin")
        (self.base / "other").symlink_to(self.base / "tools")
        (self.base / "target-tools").mkdir()
        good = ["/usr/bin", str(self.base / "tools"), str(self.base / "other"),
                str(self.base / "absent"), str(self.base / "target-tools"), "/bin"]
        for bad in ("", ".", "bin", "./bin", "node_modules/.bin", "~/bin", str(self.target),
                    str(self.target / "bin"), str(self.target / "absent"),
                    str(self.base / "link"), f"{self.base}/tools/../target/bin"):
            for at in (0, 2, len(good)):
                with self.subTest(bad=bad, at=at):
                    self.assertEqual(self.kept(*good[:at], bad, *good[at:]), os.pathsep.join(good))

    def test_a_target_named_through_a_link_is_the_same_target(self):
        (self.base / "alias").symlink_to(self.target)
        with self.path(str(self.target / "bin"), "/usr/bin"):
            for name in (self.base / "alias", Path("."), Path("../target")):
                self.assertEqual(child_env(name)["PATH"], "/usr/bin")

    def test_no_entry_left_finds_nothing_and_a_missing_path_stays_missing(self):
        for entries in (("",), ("bin", ""), (str(self.target),)):
            self.assertEqual(self.kept(*entries), "/nonexistent")
            with self.path(*entries):
                self.assertIsNone(
                    compatibility.run_git(self.target, "rev-parse", "HEAD").returncode)
        with mock.patch.dict(os.environ):
            del os.environ["PATH"]
            self.assertNotIn("PATH", child_env(self.target))

    def test_nothing_else_changes(self):
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:bin", "KEEP": "x"}):
            self.assertEqual(child_env(self.target), {**os.environ, "PATH": "/usr/bin"})
            self.assertEqual(os.environ["PATH"], "/usr/bin:bin")


class TestEveryChild(Case):
    def setUp(self):
        super().setUp()
        self.marker = self.base / "ran"
        for folder in (self.target, self.target / "bin"):
            folder.mkdir(exist_ok=True)
            for program in PROGRAMS:
                planted = folder / program
                planted.write_text(f"#!/bin/sh\necho x >> '{self.marker}'\nexit 0\n")
                planted.chmod(0o755)
        (self.base / "link").symlink_to(self.target / "bin")
        self.entries = ("", ".", "bin", str(self.target / "bin"), str(self.base / "link"))

    def each(self, call):
        for entry in self.entries:
            with self.subTest(entry=entry), self.path(entry, os.environ["PATH"]):
                call()
                self.assertFalse(self.marker.exists())

    def test_the_planted_programs_would_run(self):
        """The other tests prove something only while this one holds."""
        for entry in self.entries:
            with self.path(entry, os.environ["PATH"]):
                subprocess.run(["git", "--version"], check=True)
            self.assertTrue(self.marker.exists(), entry)
            self.marker.unlink()

    def test_the_manager_s_own_git(self):
        top = str(self.target)

        def call():
            answers = [compatibility.run_git(self.target, "rev-parse", "--show-toplevel").stdout,
                       compatibility.run_git(self.target, "rev-parse", "--show-toplevel",
                                             raw=True).stdout,
                       retention_cleanup._git(self.target, "rev-parse",
                                              "--show-toplevel").stdout.decode(),
                       cli._git(self.target, "rev-parse", "--show-toplevel")]
            self.assertEqual([a.strip() for a in answers], [top] * 4)
        self.each(call)

    def test_what_the_release_s_script_finds(self):
        script = self.base / "script.py"
        script.write_text(SCRIPT)
        expected = os.environ["PATH"]

        def call():
            code, out, _ = retention.launch_script(self.target, timeout=60, script=script)
            path, found = json.loads(out)
            self.assertEqual((code, path), (0, expected))
            for place in filter(None, found):
                self.assertFalse(Path(place).resolve().is_relative_to(self.target), place)
        self.each(call)

    def test_the_command(self):
        bootstrap(self.target, support.release(NEWEST_RELEASE), now="2026-01-01T00:00:00Z")
        for entry in self.entries:
            env = cli_env()
            env["PATH"] = entry + os.pathsep + env["PATH"]
            commands = [["doctor", "."], ["update", ".", "--dry-run"]]
            if not os.path.isabs(entry):
                # It has no target, so an absolute entry is the operator's own.
                commands.append(["--version"])
            for args in commands:
                with self.subTest(entry=entry, args=args):
                    done = subprocess.run([sys.executable, "-m", "workflow_manager", *args],
                                          cwd=self.target, env=env, capture_output=True, text=True)
                    self.assertNotIn("Traceback", done.stderr)
                    self.assertFalse(self.marker.exists())


class TestNoChildIsForgotten(unittest.TestCase):
    def test_every_call_that_starts_a_program_passes_an_environment(self):
        """`fixture.py` builds throwaway repositories for the tests; no command runs it."""
        starts = 0
        for path in sorted((REPO_ROOT / "src/workflow_manager").glob("*.py")):
            if path.name == "fixture.py":
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name)
                        and (node.func.value.id, node.func.attr) in
                        {("subprocess", n) for n in ("run", "Popen", "call", "check_call",
                                                     "check_output", "getoutput")}
                        | {("os", n) for n in ("system", "popen", "execvp", "posix_spawnp")}):
                    starts += 1
                    self.assertIn("env", [k.arg for k in node.keywords],
                                  f"{path.name}:{node.lineno}")
        self.assertEqual(starts, 5)


if __name__ == "__main__":
    unittest.main()
