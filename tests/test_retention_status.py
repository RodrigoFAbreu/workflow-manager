#!/usr/bin/env python3
"""`status --retention` and `doctor --retention`: the opt-in retention section.

Hermetic: a stub `scripts/workflow_retention.py` in a scratch managed
repository prints a report built from one fixture captured from the real
script (`fixtures/retention_report.json`), or exits as told. The stub runs
through `retention_unchecked`; `TestOnlyTheReleasesCopyRuns` uses the program
as it is. The two
real-script cases at the end run the installed script's own copy and skip when
it is absent. No test writes into this repository.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import support
from support import PINNED_NEWEST, REPO_ROOT, pinned_env

import retention_recipe as recipe
import retention_unchecked
import test_operator_ux as ux
from frozen_runs import build_bootstrapped_repo
from test_operator_ux import run, tree_hash
from workflow_manager import cli, retention, retention_alert, retention_policy

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "retention_report.json"
SCRIPT = "scripts/workflow_retention.py"

STUB = r'''
import json, os, sys, time
marker = os.environ.get("STUB_MARKER")
if marker:
    with open(marker, "a") as handle:
        handle.write(json.dumps({"argv": sys.argv, "cwd": os.getcwd()}) + "\n")
mode = os.environ.get("STUB_MODE", "report")
if mode == "report":
    sys.stdout.write(open(os.environ["STUB_REPORT"]).read())
    if os.environ.get("STUB_WARN"):
        sys.stderr.write("warning: something\n")
elif mode == "raw":
    sys.stdout.buffer.write(open(os.environ["STUB_REPORT"], "rb").read())
elif mode == "exit":
    sys.stderr.write(os.environ.get("STUB_STDERR", "").replace("\\n", "\n"))
    sys.exit(int(os.environ["STUB_EXIT"]))
elif mode == "sleep":
    import signal, subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(os.environ["STUB_PIDFILE"], "w") as handle:
        handle.write(str(child.pid))
    def stop(*_):
        child.wait()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    time.sleep(60)
elif mode == "stubborn":
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import signal, time; "
                              "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
    with open(os.environ["STUB_PIDFILE"], "w") as handle:
        handle.write(str(child.pid))
    time.sleep(60)
'''


# Runs `retention.fetch` with a 1-second timeout as a child subreaper: the
# script's orphaned child is re-parented here, not to the runner's wrapper.
SUBREAPER = r"""
import ctypes, json, os, sys, time
from pathlib import Path
libc = ctypes.CDLL(None, use_errno=True)
if getattr(libc, "prctl", None) is None or libc.prctl(36, 1, 0, 0, 0) != 0:
    sys.exit(3)
sys.path.insert(0, os.environ["PYTHONPATH"])
from workflow_manager import retention
retention.TIMEOUT_SECONDS = 1
started = time.monotonic()
target = Path(sys.argv[1])
outcome = retention.fetch(target, target / retention.SCRIPT)
elapsed = time.monotonic() - started
pid = int(Path(sys.argv[2]).read_text())
def alive():
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return text.rsplit(")", 1)[1].split()[0] != "Z"
deadline = time.monotonic() + 5
while alive() and time.monotonic() < deadline:
    time.sleep(0.05)
survived = alive()
if survived:
    os.kill(pid, 9)
while True:
    try:
        os.waitpid(-1, 0)
    except ChildProcessError:
        break
print(json.dumps({"cause": outcome.refusal.cause, "elapsed": elapsed, "survived": survived}))
"""


def fixture() -> dict:
    return json.loads(FIXTURE.read_text())


def finished(item_id="old-item", *, folder=True, tracked=0, archive=False, readable=True) -> dict:
    entry = copy.deepcopy(fixture()["finished"][0])
    entry["work_item_id"] = item_id
    entry["review_folder"].update(present=folder, tracked_files=tracked, bytes=2048 if folder else 0)
    entry["archive"].update(present=archive, readable=readable)
    return entry


def report(*entries, **overrides) -> dict:
    """The fixture with its `finished` list replaced and everything else kept
    consistent: no read error, complete, `removing` empty."""
    rep = fixture()
    rep["finished"] = list(entries)
    rep["complete"] = True
    rep["read_errors"] = []
    rep["removing"] = []
    rep["totals"].update(finished=len(entries), archives=sum(e["archive"]["present"] for e in entries),
                         prunable=0, finished_folder_bytes=sum(e["review_folder"]["bytes"] for e in entries))
    rep.update(overrides)
    return rep


def alive(pid: int) -> bool:
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return text.rsplit(")", 1)[1].split()[0] != "Z"


class Scratch(ux.TargetCase):
    """A scratch managed repository (record at 2.22.0) with the stub installed."""

    def setUp(self):
        self.repo = self.fresh()
        record = self.repo / ".workflow-manager" / "installation.json"
        data = json.loads(record.read_text())
        data["workflow_version"] = "2.22.0"
        record.write_text(json.dumps(data, indent=2) + "\n")
        self.outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.outside, ignore_errors=True))
        self.marker = self.outside / "marker"

    def install_stub(self, repo=None):
        script = (repo or self.repo) / SCRIPT
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(STUB)

    def put_report(self, rep, name=None) -> Path:
        self._reports = getattr(self, "_reports", 0) + 1
        path = self.outside / (name or f"report-{self._reports}.json")
        path.write_text(rep if isinstance(rep, str) else json.dumps(rep))
        return path

    def env(self, **extra):
        return pinned_env(STUB_MARKER=str(self.marker), **extra)

    def invoke(self, command, retention_flag, repo=None, *, cwd=None, target=None, **env):
        args = ["--release-version", PINNED_NEWEST, command]
        if retention_flag:
            args.append("--retention")
        args.append(str(target or repo or self.repo))
        return subprocess.run([sys.executable, "-B", retention_unchecked.__file__, *args],
                              cwd=str(cwd or REPO_ROOT), capture_output=True, text=True,
                              env=self.env(**env))

    def both(self, command, **env):
        """`(baseline, with)`: the same command without and with the option;
        the exit codes must agree."""
        base = self.invoke(command, False, **env)
        got = self.invoke(command, True, **env)
        self.assertEqual(got.returncode, base.returncode, got.stdout + got.stderr)
        self.assertNotIn("Traceback", got.stdout + got.stderr)
        return base, got

    def section(self, command, rep, **env):
        path = self.put_report(rep)
        _, got = self.both(command, STUB_REPORT=str(path), **env)
        return got

    def one_note(self, got, cause):
        lines = [l for l in got.stdout.splitlines() if l.startswith("retention:")]
        self.assertEqual(len(lines), 1, got.stdout)
        self.assertIn(cause, lines[0])
        self.assertTrue(lines[0].startswith("retention: not available: "), lines[0])
        at = got.stdout.splitlines().index(lines[0])
        step = got.stdout.splitlines()[at + 1]
        self.assertTrue(step.startswith("  next: "), step)
        return step[len("  next: "):]


class TestDefaultOff(Scratch):
    def test_status_and_doctor_do_not_depend_on_the_script(self):
        for command in ("status", "doctor"):
            with self.subTest(command=command):
                absent = self.invoke(command, False)
                self.install_stub()
                rep = self.put_report(report(finished()))
                present = self.invoke(command, False, STUB_REPORT=str(rep))
                (self.repo / SCRIPT).unlink()
                self.assertEqual((absent.stdout, absent.stderr, absent.returncode),
                                 (present.stdout, present.stderr, present.returncode))
                self.assertNotRegex(present.stdout + present.stderr, r"(?m)^\s*retention[ :(]")
                self.assertFalse(self.marker.exists())

    def test_the_option_is_listed_only_for_status_and_doctor(self):
        for command in ("status", "doctor"):
            self.assertIn("--retention", run(command, "--help").stdout)
        for command in ("verify", "update", "bootstrap", "uninstall"):
            self.assertNotIn("--retention", run(command, "--help").stdout)


class TestRendering(Scratch):
    def setUp(self):
        super().setUp()
        self.install_stub()

    def test_a_complete_report_prints_the_section_before_the_last_next_line(self):
        rep = report(finished("a-item"), finished("b-item", archive=True))
        got = self.section("status", rep)
        lines = got.stdout.splitlines()
        self.assertTrue(lines[-1].startswith("next: "), lines[-1])
        header = next(i for i, l in enumerate(lines) if l.startswith("retention ("))
        self.assertLess(header, len(lines) - 1)
        text = "\n".join(lines[header:])
        self.assertIn("finished work items: 2 (review folders 4.0 KiB), kept as the most recent: 3", text)
        self.assertIn("with an archive: 1 of 2; archive store: 1 archive, 0 prunable "
                      "(older than 30 days)", text)
        self.assertIn("interrupted removals: none", text)
        self.assertEqual(sum(1 for l in lines if l.startswith("next: ")), 1)

    def test_doctor_prints_the_section_after_the_report(self):
        got = self.section("doctor", report(finished("a-item")))
        lines = got.stdout.splitlines()
        self.assertTrue(any(l.startswith("retention (") for l in lines))
        self.assertLess(max(i for i, l in enumerate(lines) if not l.startswith(" ") and l and
                            not l.startswith("retention")) or 0, len(lines))
        self.assertTrue(lines[-1].startswith("  next: "), lines[-1])

    def test_removing_present_empty_present_with_ids_and_absent(self):
        rep = report(finished("a-item", archive=True, folder=False))
        rep["removing"] = ["a-item", "ghost"]
        self.assertIn("interrupted removals: a-item, ghost", self.section("status", rep).stdout)
        rep = report(finished("a-item"))
        del rep["removing"]
        self.assertIn("interrupted removals: not reported by this Workflow release",
                      self.section("status", rep).stdout)

    def test_unknown_extra_keys_are_ignored(self):
        rep = report(finished("a-item"))
        rep["something_new"] = {"x": 1}
        rep["finished"][0]["extra"] = 1
        self.assertIn("retention (", self.section("status", rep).stdout)

    def test_stderr_warnings_with_a_valid_report_are_dropped(self):
        got = self.section("status", report(finished()), STUB_WARN="1")
        self.assertIn("retention (", got.stdout)
        self.assertNotIn("warning: something", got.stdout + got.stderr)

    def test_exit_codes_do_not_change_for_a_problem_carrying_repository(self):
        (self.repo / "scripts" / "workflow_state.py").write_text("# edited\n")
        base, got = self.both("status", STUB_REPORT=str(self.put_report(report(finished()))))
        self.assertEqual(base.returncode, 1)
        self.assertIn("retention (", got.stdout)

    def test_a_relative_target_and_a_path_with_spaces_pass_absolute_paths(self):
        parent = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(parent, ignore_errors=True))
        nested = parent / "nested dir" / "repo"
        nested.parent.mkdir()
        __import__("shutil").copytree(self.repo, nested, symlinks=True)
        path = self.put_report(report(finished()))
        for command in ("status", "doctor"):
            with self.subTest(command=command):
                self.marker.unlink(missing_ok=True)
                base = self.invoke(command, False, cwd=parent, target="nested dir/repo",
                                   STUB_REPORT=str(path))
                got = self.invoke(command, True, cwd=parent, target="nested dir/repo",
                                  STUB_REPORT=str(path))
                self.assertEqual(got.returncode, base.returncode, got.stdout + got.stderr)
                self.assertIn("retention (", got.stdout)
                call = json.loads(self.marker.read_text().splitlines()[0])
                resolved = str(nested.resolve())
                self.assertEqual(call["cwd"], str(nested.resolve() / "scripts"))   # its own folder
                self.assertEqual(call["argv"][0], str(nested.resolve() / SCRIPT))
                self.assertEqual(call["argv"][1:], ["report", "--json", "--repo-root", resolved])

    def test_status_of_an_unmanaged_repository_prints_the_not_managed_note(self):
        empty = self.empty()
        got = run("status", "--retention", str(empty), env=self.env())
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        step = self.one_note(got, "the repository is not managed by workflow-manager")
        self.assertTrue(step.startswith("workflow-manager bootstrap "), step)
        self.assertEqual(sum(1 for l in got.stdout.splitlines() if l.startswith("next: ")), 1)


class TestArchiveCoverage(Scratch):
    """EPR-005: coverage counts finished items; the store totals are separate."""

    def setUp(self):
        super().setUp()
        self.install_stub()

    def test_an_unrelated_archive_never_reads_as_one_of_zero(self):
        rep = report()
        rep["totals"]["archives"] = 1
        for command in ("status", "doctor"):
            out = self.section(command, rep).stdout
            self.assertIn("with an archive: 0 of 0; archive store: 1 archive", out)
            self.assertNotIn("1 of 0", out)

    def test_coverage_comes_from_finished_only(self):
        rep = report(finished("a", archive=True), finished("b"), finished("c", archive=False, readable=False))
        rep["totals"]["archives"] = 6
        rep["totals"]["prunable"] = 2
        for command in ("status", "doctor"):
            out = self.section(command, rep).stdout
            self.assertIn("with an archive: 1 of 3 (1 unknown); archive store: 6 archives, 2 prunable", out)

    def test_store_figures_and_coverage_move_independently(self):
        base = report(finished("a", archive=True), finished("b"))
        text = self.section("status", base).stdout
        stores = copy.deepcopy(base)
        stores["totals"]["archives"] = 9
        stores["totals"]["prunable"] = 4
        out = self.section("status", stores).stdout
        self.assertIn("with an archive: 1 of 2; archive store: 9 archives, 4 prunable", out)
        self.assertIn("with an archive: 1 of 2; archive store: 1 archive, 0 prunable", text)
        flipped = copy.deepcopy(base)
        flipped["finished"][1]["archive"].update(present=True)
        out = self.section("status", flipped).stdout
        self.assertIn("with an archive: 2 of 2; archive store: 1 archive, 0 prunable", out)

    def test_the_real_script_counts_an_unrelated_archive_in_the_store_only(self):
        if not recipe.available():
            self.skipTest("the installed retention script is absent")
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = Path(tmp) / "repo", Path(tmp) / "home"
            repo.mkdir(), home.mkdir()
            recipe.build_recipe(repo, home, extra_archive="unrelated")
            rep = recipe.run_real(repo, home)
        self.assertEqual(rep["totals"]["archives"], 1)
        self.assertEqual(sum(1 for e in rep["finished"] if e["archive"]["present"]), 0)
        lines = retention.render(rep, "2.22.0", Path("/x"))
        self.assertTrue(any("with an archive: 0 of 1" in l and "archive store: 1 archive" in l
                            for l in lines), lines)


class TestNextStep(unittest.TestCase):
    TARGET = Path("/path/to/repo")

    def step(self, rep, version="2.22.0"):
        return retention.next_step(rep, version, self.TARGET)

    def test_archive_first_then_remove_then_the_interrupted_removal(self):
        rep = report(finished("done-a", archive=True), finished("todo-b"))
        self.assertEqual(self.step(rep),
                         "in the repository, run `python3 -I scripts/workflow_retention.py archive "
                         "todo-b --apply` (run it without `--apply` first for a dry run)")
        rep = report(finished("done-a", archive=True))
        self.assertEqual(self.step(rep), "in the repository, run `python3 -I "
                                         "scripts/workflow_retention.py remove done-a --apply`")
        rep = report(finished("half", archive=True, folder=False))
        rep["removing"] = ["half"]
        self.assertEqual(self.step(rep), "in the repository, run `python3 -I "
                                         "scripts/workflow_retention.py remove half --apply`")
        self.assertEqual(self.step(report()), "nothing to archive")

    def test_items_the_script_would_refuse_get_no_command(self):
        one = ("nothing to archive: 1 finished work item has tracked review files; the script "
               "archives and removes only untracked folders")
        cases = {
            "folder absent": ([finished("a", folder=False)], "nothing to archive"),
            "tracked files, unarchived": ([finished("a", tracked=2)], one),
            "unreadable archive": ([finished("a", readable=False)], "nothing to archive"),
            "archived with tracked files": ([finished("a", archive=True, tracked=1)], one),
            "archived with unreadable archive": (
                [finished("a", archive=True, readable=False)], "nothing to archive"),
        }
        for name, (entries, expected) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(self.step(report(*entries)), expected)
        rep = report(finished("a", archive=True))
        rep["removing"] = ["a"]
        self.assertEqual(self.step(rep), "nothing to archive")      # a leftover and its folder is back
        rep = report(finished("a", archive=True, folder=False))
        rep["removing"] = ["ghost"]                                 # not in finished
        self.assertEqual(self.step(rep), "nothing to archive")
        rep = report(finished("a", archive=False, folder=False))
        rep["removing"] = ["a"]                                     # archive absent
        self.assertEqual(self.step(rep), "nothing to archive")
        rep = report(finished("a", archive=True, folder=False, readable=False))
        rep["removing"] = ["a"]
        self.assertEqual(self.step(rep), "nothing to archive")
        rep = report(finished("a", archive=True, folder=False, tracked=1))
        rep["removing"] = ["a"]
        self.assertEqual(self.step(rep), "nothing to archive")

    def test_capability_by_the_recorded_workflow_release(self):
        unarchived = report(finished("a"))
        archived = report(finished("a", archive=True))
        update = f"workflow-manager update {self.TARGET}"
        self.assertIn(update, self.step(unarchived, "2.20.0"))
        self.assertIn("no `archive` command", self.step(unarchived, "2.20.0"))
        self.assertIn("archive a --apply", self.step(unarchived, "2.21.0"))
        self.assertIn("no `remove` command", self.step(archived, "2.21.0"))
        self.assertIn(update, self.step(archived, "2.21.0"))
        self.assertIn("remove a --apply", self.step(archived, "2.22.0"))
        self.assertIn("remove a --apply", self.step(archived, "2.30.1"))
        for version in (None, "", "v2.22.0", 2, "2.22", "latest"):
            with self.subTest(version=version):
                self.assertIn(update, self.step(unarchived, version))
                self.assertNotIn("--apply", self.step(archived, version))

    def test_an_id_with_shell_characters_is_quoted(self):
        step = self.step(report(finished("a b")))
        self.assertIn(shlex.quote("a b"), step)


class TestPruneLine(Scratch):
    """The section's prunable line, on each side of `retention.PRUNE_FROM`."""

    PRUNE = "python3 -I scripts/workflow_retention.py prune ID --apply removes one"

    def lines(self, version):
        rep = report(finished("a"))
        rep["totals"].update(archives=2, prunable=2)
        return "\n".join(retention.render(rep, version, Path("/x")))

    def test_the_line_at_or_after_prune_from_names_the_command(self):
        for version in ("2.24.0", "2.30.1"):
            with self.subTest(version=version):
                text = self.lines(version)
                self.assertIn(f"  prunable archives: {self.PRUNE} (run `report` to list them)", text)
                self.assertNotIn("no command yet", text)
                self.assertNotIn("the next step", text)

    def test_the_line_before_prune_from_says_the_release_has_no_prune_command(self):
        for version in ("2.23.0", None, "latest"):
            with self.subTest(version=version):
                text = self.lines(version)
                self.assertIn("  prunable archives: this Workflow release has no prune command: "
                              "workflow-manager update /x", text)
                self.assertNotIn("no command yet", text)
                self.assertNotIn(self.PRUNE, text)

    def test_nothing_prunable_prints_no_line(self):
        self.assertNotIn("prunable archives:", "\n".join(
            retention.render(report(finished("a")), "2.24.0", Path("/x"))))

    def test_status_and_doctor_print_it_end_to_end(self):
        self.install_stub()
        rep = report(finished("a"))
        rep["totals"].update(archives=2, prunable=2)
        path = self.put_report(rep)
        record = self.repo / ".workflow-manager" / "installation.json"
        for version, expected in (("2.24.0", self.PRUNE), ("2.23.0", "has no prune command")):
            data = json.loads(record.read_text())
            data["workflow_version"] = version
            record.write_text(json.dumps(data))
            for command in ("status", "doctor"):
                with self.subTest(version=version, command=command):
                    got = self.invoke(command, True, STUB_REPORT=str(path))
                    self.assertIn(expected, got.stdout)
                    self.assertNotIn("no command yet", got.stdout)


class TestCapabilityEndToEnd(Scratch):
    def test_the_recorded_release_decides_which_command_is_offered(self):
        self.install_stub()
        path = self.put_report(report(finished("a")))
        record = self.repo / ".workflow-manager" / "installation.json"
        for version, expected in (("2.20.0", "no `archive` command"), ("2.22.0", "archive a --apply")):
            with self.subTest(version=version):
                data = json.loads(record.read_text())
                data["workflow_version"] = version
                record.write_text(json.dumps(data))
                got = self.invoke("status", True, STUB_REPORT=str(path))
                self.assertIn(expected, got.stdout)


class TestIncomplete(Scratch):
    def setUp(self):
        super().setUp()
        self.install_stub()

    def test_read_errors_are_listed_with_a_cap_of_five(self):
        rep = report(finished("a"))
        rep["complete"] = False
        rep["read_errors"] = [{"path": f"/p/{n}", "error": "denied"} for n in range(7)]
        out = self.section("status", rep).stdout
        self.assertIn("retention: INCOMPLETE", out)
        self.assertIn("lower bounds", out)
        self.assertIn("/p/4 (denied) and 2 more", out)
        self.assertNotIn("/p/5", out)
        self.assertIn("next: fix what is named, then run the command again", out.replace("  next", "next"))
        self.assertNotIn("retention (read-only", out)

    def test_some_failed_queries_are_incomplete_and_listed_by_id_and_code(self):
        rep = report(finished("a"))
        rep["not_finished"] = [{"work_item_id": "q-one", "phase": "MILESTONE_COMPLETE",
                                "reason": "query_failed:forge_unavailable"}]
        out = self.section("doctor", rep).stdout
        self.assertIn("retention: INCOMPLETE", out)
        self.assertIn("q-one (forge_unavailable)", out)

    def test_every_query_failing_is_the_forge_note_with_the_first_code(self):
        rep = report()
        rep["kept_recent"] = []
        rep["not_finished"] = [
            {"work_item_id": "o", "phase": "IMPLEMENTING", "reason": "open_phase"},
            {"work_item_id": "a", "phase": "MILESTONE_COMPLETE", "reason": "query_failed:gh_missing"},
            {"work_item_id": "b", "phase": "MILESTONE_COMPLETE", "reason": "query_failed:forge_timeout"},
        ]
        got = self.section("status", rep)
        step = self.one_note(got, "the forge could not be queried (gh_missing, 2 items)")
        self.assertEqual(step, retention.STEP_FORGE)

    def every_query_failed(self, *extra, complete):
        rep = report()
        rep["kept_recent"] = []
        rep["complete"] = complete
        if not complete:
            rep["read_errors"] = [{"path": "/p/0", "error": "denied"}]
        rep["not_finished"] = list(extra) + [
            {"work_item_id": f"f{n}", "phase": "MILESTONE_COMPLETE", "reason": f"query_failed:{code}"}
            for n, code in enumerate(("gh_missing", "forge_timeout"))]
        return rep

    def test_an_incomplete_report_whose_queries_all_failed_is_the_report(self):
        for command in ("status", "doctor"):
            with self.subTest(command=command):
                out = self.section(command, self.every_query_failed(complete=False)).stdout
                self.assertIn("retention: INCOMPLETE", out)
                self.assertIn("/p/0 (denied)", out)
                self.assertIn("f0 (gh_missing)", out)
                self.assertIn("f1 (forge_timeout)", out)
                self.assertNotIn("the forge could not be queried", out)

    def test_an_incomplete_mixed_report_lists_no_open_phase_entry(self):
        open_phase = {"work_item_id": "open-one", "phase": "IMPLEMENTING", "reason": "open_phase"}
        out = self.section("status", self.every_query_failed(open_phase, complete=False)).stdout
        self.assertIn("retention: INCOMPLETE", out)
        self.assertIn("f0 (gh_missing)", out)
        self.assertNotIn("open-one", out)

    def test_the_complete_counterparts_keep_the_forge_note(self):
        open_phase = {"work_item_id": "open-one", "phase": "IMPLEMENTING", "reason": "open_phase"}
        for extra in ((), (open_phase,)):
            with self.subTest(extra=len(extra)):
                got = self.section("status", self.every_query_failed(*extra, complete=True))
                self.one_note(got, "the forge could not be queried (gh_missing, 2 items)")
        rep = report()
        rep["kept_recent"] = []
        rep["not_finished"] = [{"work_item_id": "r", "phase": "MILESTONE_COMPLETE",
                                "reason": "query_failed:rate_limited"}]
        got = self.section("status", rep)
        self.assertEqual(self.one_note(got, "the forge could not be queried (rate_limited, 1 items)"),
                         retention.STEP_RATE_LIMITED)

    def test_no_item_queried_is_a_complete_report_with_nothing_finished(self):
        rep = report()
        rep["kept_recent"] = []
        rep["not_finished"] = [{"work_item_id": "o", "phase": "IMPLEMENTING", "reason": "open_phase"}]
        out = self.section("status", rep).stdout
        self.assertIn("retention (read-only", out)
        self.assertIn("finished work items: 0", out)
        self.assertIn("nothing to archive", out)
        self.assertNotIn("INCOMPLETE", out)
        self.assertNotIn("not available", out)


class TestNotAvailable(Scratch):
    def test_script_absent_and_script_a_link(self):
        got = self.both("status")[1]
        step = self.one_note(got, "the repository has no scripts/workflow_retention.py "
                                  "(the Workflow release that ships it is 2.20.0 or later)")
        self.assertTrue(step.startswith("workflow-manager update "), step)
        target = self.outside / "real.py"
        target.write_text(STUB)
        (self.repo / "scripts").mkdir(exist_ok=True)
        (self.repo / SCRIPT).symlink_to(target)
        got = self.both("status", STUB_REPORT=str(self.put_report(report())))[1]
        self.one_note(got, "the repository has no scripts/workflow_retention.py")

    def test_the_script_refuses_and_its_cause_and_step_pass_through(self):
        self.install_stub()
        stderr = "error: repository_unknown: origin is not a github.com repository\\nnext step: add an origin remote"
        got = self.both("doctor", STUB_MODE="exit", STUB_EXIT="2", STUB_STDERR=stderr)[1]
        step = self.one_note(got, "repository_unknown: origin is not a github.com repository")
        self.assertEqual(step, "add an origin remote")

    def test_other_failures_are_case_six(self):
        self.install_stub()
        cases = {
            "exit 1": (dict(STUB_MODE="exit", STUB_EXIT="1", STUB_STDERR="boom"),
                       "exited with status 1 (boom)", retention.STEP_RUN_DIRECTLY),
            "exit 2 without refusal lines": (dict(STUB_MODE="exit", STUB_EXIT="2", STUB_STDERR="oops\\nmore"),
                                             "exited with status 2 without a refusal (oops)",
                                             retention.STEP_RUN_DIRECTLY),
            "bad json": (dict(STUB_REPORT=str(self.put_report("not json"))), "not one JSON object",
                         retention.STEP_RUN_DIRECTLY),
            "json list": (dict(STUB_REPORT=str(self.put_report("[1]"))), "not one JSON object",
                          retention.STEP_RUN_DIRECTLY),
            "wrong kind": (dict(STUB_REPORT=str(self.put_report(dict(fixture(), kind="other")))),
                           "kind 'other'", retention.STEP_UPDATE_MANAGER),
            "schema 2": (dict(STUB_REPORT=str(self.put_report(dict(fixture(), schema_version=2)))),
                         "schema_version 2", retention.STEP_UPDATE_MANAGER),
        }
        for name, (env, cause, step) in cases.items():
            with self.subTest(name=name):
                got = self.both("status", **env)[1]
                self.assertEqual(self.one_note(got, cause), step)

    def test_stdout_that_is_not_utf8(self):
        self.install_stub()
        path = self.outside / "raw"
        path.write_bytes(b"\xff\xfe{}")
        got = self.both("status", STUB_MODE="raw", STUB_REPORT=str(path))[1]
        self.assertEqual(self.one_note(got, "not UTF-8 text"), retention.STEP_RUN_DIRECTLY)

    def test_the_interpreter_cannot_start(self):
        self.install_stub()
        with mock.patch.object(retention.sys, "executable", str(self.outside / "no-such-python")):
            outcome = retention_unchecked.fetch(self.repo)
        self.assertIn("cannot start", outcome.refusal.cause)
        self.assertEqual(outcome.refusal.step, retention.STEP_REINSTALL)
        self.assertEqual(retention.render_note(outcome.refusal)[1], "  next: " + retention.STEP_REINSTALL)

    def test_timeout_names_the_limit_and_leaves_no_process(self):
        self.install_stub()
        pidfile = self.outside / "pid"
        env = {"STUB_MODE": "sleep", "STUB_PIDFILE": str(pidfile)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(retention, "TIMEOUT_SECONDS", 1):
            started = time.monotonic()
            outcome = retention_unchecked.fetch(self.repo)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(outcome.refusal.step, retention.STEP_RUN_DIRECTLY)
        self.assertIn("did not finish within", outcome.refusal.cause)
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 5
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(alive(pid), "the script's child outlived the call")

    def test_a_child_that_ignores_sigterm_is_killed_and_does_not_hold_the_call(self):
        # The script exits on SIGTERM and leaves a child that ignores it. The
        # call runs in a scratch child subreaper (`SUBREAPER`), which adopts
        # and reaps that child, so the runner's own orphan check stays strict.
        if not sys.platform.startswith("linux"):
            self.skipTest("a child subreaper needs Linux")
        self.install_stub()
        pidfile = self.outside / "pid"
        env = pinned_env(STUB_MODE="stubborn", STUB_PIDFILE=str(pidfile),
                         PYTHONPATH=str(Path(retention.__file__).resolve().parents[1]))
        proc = subprocess.run([sys.executable, "-I", "-B", "-c", SUBREAPER, str(self.repo),
                               str(pidfile)], capture_output=True, text=True, env=env, timeout=60)
        if proc.returncode == 3:
            self.skipTest("prctl(PR_SET_CHILD_SUBREAPER) is unavailable")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        got = json.loads(proc.stdout)
        self.assertIn("did not finish within", got["cause"])
        self.assertLess(got["elapsed"], 15)
        self.assertFalse(got["survived"], "a child that ignores SIGTERM outlived the call")

    def test_the_timeout_constant_is_300_seconds(self):
        self.assertEqual(retention.TIMEOUT_SECONDS, 300)
        self.assertIn("within 300 seconds", "the report did not finish within "
                      f"{retention.TIMEOUT_SECONDS} seconds")


class TestOnlyTheReleasesCopyRuns(unittest.TestCase):
    """Every command starts the installed release's copy of the script, never a file
    of the repository, and only when the repository's files are the release's."""

    COMMANDS = (["status", "--retention"], ["doctor", "--retention"],
                ["doctor", "--retention", "--json"])
    FORGE = "scripts/workflow_forge.py"
    REPORTED = "retention (read-only; the Workflow script found no finished work item)"

    @classmethod
    def setUpClass(cls):
        cls.release = support.release(support.NEWEST_RELEASE)
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.pristine = build_bootstrapped_repo(cls.release, Path(tmp.name) / "pristine")

    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())) / "r"
        shutil.copytree(self.pristine, self.repo, symlinks=True)
        ux.git(self.repo, "remote", "add", "origin", "https://github.com/example/example.git")
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        self.outside = Path(out.name)
        self.marker = self.outside / "marker"
        policy = self.repo / ".workflow-manager" / retention_policy.POLICY_FILE
        policy.write_text(json.dumps({"schema_version": 1, "mode": "notify",
                                      "thresholds": {"finished_items": 1}}))
        state = retention_policy.load(self.repo)
        retention_policy.apply(self.repo, state, retention_policy.sentence(state.digest))

    def plant(self, rel, *, keep=True):
        """Make `rel` leave the marker when it runs, or is imported."""
        path = self.repo / rel
        text = path.read_text() if keep else ""
        line = f"open({str(self.marker)!r}, 'w').close()\n"
        future = "from __future__ import annotations\n"
        path.write_text(text.replace(future, future + line, 1) if future in text else line)

    def invoke(self, argv, *options, **env):
        got = run(*options, *argv, str(self.repo), env=support.cli_env(**env))
        self.assertNotIn("Traceback", got.stdout + got.stderr)
        self.assertFalse(self.marker.exists(), "a file of the repository ran")
        return got

    def refused(self, cause, step, *options, **env):
        for argv in self.COMMANDS:
            if options and "--json" in argv:
                continue
            with self.subTest(argv=argv):
                got = self.invoke(argv, *options, **env)
                if "--json" in argv:
                    self.assertEqual(got.returncode, 0, got.stderr)
                    doc = json.loads(got.stdout)
                    self.assertEqual(doc["evaluation"], "not_evaluated")
                    self.assertIn(cause, doc["not_evaluated"]["cause"])
                    self.assertIn(step, doc["not_evaluated"]["next"])
                    continue
                lines = got.stdout.splitlines()
                at = next(i for i, l in enumerate(lines)
                          if l.startswith("retention: not available: "))
                self.assertIn(cause, lines[at])
                self.assertIn(step, lines[at + 1])

    def committed(self, mode="both", **more):
        """The policy adopted with `mode`, and everything in the tree committed."""
        policy = {"schema_version": 1, "mode": mode, "thresholds": {"finished_items": 1}, **more}
        (self.repo / ".workflow-manager" / retention_policy.POLICY_FILE).write_text(
            json.dumps(policy))
        state = retention_policy.load(self.repo)
        sentence = (retention_policy.unattended_sentence if "unattended" in policy
                    else retention_policy.sentence)
        retention_policy.apply(self.repo, state, sentence(state.digest))
        ux.git(self.repo, "add", "-A")
        ux.git(self.repo, "commit", "-q", "-m", "policy")

    UNATTENDED = {"cleanup": True, "prune": True, "keep_recent": 3, "ttl_days": 14,
                  "prune_max_per_run": 1}

    def test_the_alert_of_verify_and_doctor(self):
        for argv in (["verify"], ["doctor"]):
            self.assertNotIn("retention alert:", self.invoke(argv).stdout)
        self.plant("scripts/argparse.py", keep=False)
        for argv in (["verify"], ["doctor"]):
            self.assertNotIn("retention alert:", self.invoke(argv).stdout)
        for rel in (SCRIPT, self.FORGE):
            self.plant(rel)
            for argv in (["verify"], ["doctor"]):
                with self.subTest(argv=argv, rel=rel):
                    self.assertIn(f"retention alert: not evaluated: the installed {rel} does not "
                                  "match the release", self.invoke(argv).stdout)
            ux.git(self.repo, "checkout", "--", rel)

    def test_the_cleanup_and_the_unattended_run(self):
        self.plant("scripts/argparse.py", keep=False)
        env = {"XDG_STATE_HOME": str(self.outside / "state")}
        for extra, more in (([], {}), (["--unattended"], {"unattended": self.UNATTENDED})):
            self.committed(**more)
            got = self.invoke(["retention-cleanup", *extra], **env)
            self.assertEqual(got.returncode, 0, got.stderr)
            for rel in (SCRIPT, self.FORGE):
                with self.subTest(extra=extra, rel=rel):
                    self.plant(rel)
                    ux.git(self.repo, "commit", "-q", "-am", "changed")
                    got = self.invoke(["retention-cleanup", *extra], **env)
                    self.assertEqual(got.returncode, 2)
                    self.assertIn(f"error: retention cleanup: the installed {rel} does not match "
                                  "the release", got.stderr)
                    self.assertIn("--force", got.stderr)
                    ux.git(self.repo, "revert", "--no-edit", "HEAD")

    def test_the_marker_is_left_when_a_planted_file_does_run(self):
        for rel in (SCRIPT, self.FORGE):
            with self.subTest(rel=rel):
                self.plant(rel)
                retention_unchecked.fetch(self.repo)
                self.assertTrue(self.marker.exists())
                self.marker.unlink()
                ux.git(self.repo, "checkout", "--", rel)

    def test_an_unchanged_script_still_reports(self):
        before = tree_hash(self.repo)
        for argv in self.COMMANDS[:2]:
            self.assertIn(self.REPORTED, self.invoke(argv).stdout)
        doc = json.loads(self.invoke(self.COMMANDS[2]).stdout)
        self.assertEqual(doc["evaluation"], "evaluated")
        self.assertEqual(tree_hash(self.repo), before)

    def test_a_changed_script_is_refused(self):
        self.plant(SCRIPT)
        self.refused(f"the installed {SCRIPT} does not match the release", "--force")

    def test_a_changed_module_of_the_script_is_refused(self):
        self.plant(self.FORGE)
        self.refused(f"the installed {self.FORGE} does not match the release", "--force")

    def test_an_added_file_never_stands_in_for_a_module(self):
        self.plant("scripts/argparse.py", keep=False)
        (self.repo / "scripts/json").mkdir()
        self.plant("scripts/json/__init__.py", keep=False)
        for argv in self.COMMANDS[:2]:
            self.assertIn(self.REPORTED, self.invoke(argv).stdout)
        self.assertEqual(json.loads(self.invoke(self.COMMANDS[2]).stdout)["evaluation"],
                         "evaluated")

    def test_a_link_is_refused(self):
        for rel in (SCRIPT, self.FORGE, "scripts"):
            with self.subTest(rel=rel):
                path, real = self.repo / rel, self.outside / "real"
                path.rename(real)
                path.symlink_to(real)
                for argv in self.COMMANDS[:2]:
                    self.assertIn(f"retention: not available: {rel} is a link",
                                  self.invoke(argv).stdout)
                path.unlink()
                real.rename(path)

    def test_no_release_to_check_against(self):
        """Nothing cached and no network: `doctor` reports on another release."""
        record = self.repo / ".workflow-manager/installation.json"
        data = json.loads(record.read_text())
        data["workflow_version"] = "2.22.0"
        record.write_text(json.dumps(data))
        got = self.invoke(["doctor", "--retention"], "--release-dir", str(self.release.root),
                          WORKFLOW_MANAGER_RELEASE_CACHE=str(self.outside / "none"),
                          WORKFLOW_MANAGER_RELEASE_SOURCE=str(self.outside / "nowhere"))
        self.assertIn("retention: not available: the installed release cannot be checked",
                      got.stdout)

    def test_a_release_directory_serves_the_release_it_holds(self):
        for argv in self.COMMANDS[:2]:
            got = self.invoke(argv, "--release-dir", str(self.release.root),
                              WORKFLOW_MANAGER_RELEASE_CACHE=str(self.outside / "none"),
                              WORKFLOW_MANAGER_RELEASE_SOURCE=str(self.outside / "nowhere"))
            self.assertIn(self.REPORTED, got.stdout)

    def test_a_repository_with_no_script(self):
        (self.repo / SCRIPT).unlink()
        for argv in self.COMMANDS[:2]:
            self.assertIn(f"retention: not available: the repository has no {SCRIPT}",
                          self.invoke(argv).stdout)

    def test_the_copy_is_open_while_the_script_runs_and_gone_afterwards(self):
        seen = []

        def fetch(target, script):
            seen.append(script)
            self.assertTrue(script.is_file() and script.with_name("workflow_forge.py").is_file())
            self.assertFalse(script.is_relative_to(self.repo.resolve()))
            raise KeyboardInterrupt

        args = cli.build_parser().parse_args(["status", "--retention", str(self.repo)])
        installed = support.NEWEST_RELEASE
        with mock.patch.dict(os.environ, support.cli_env(), clear=True), \
                mock.patch.object(retention, "fetch", fetch), self.assertRaises(KeyboardInterrupt):
            cli._retention_outcome(args, installed, cli._readonly_destinations(args, installed))
        self.assertFalse(seen[0].exists())


class TestMalformedReports(Scratch):
    def setUp(self):
        super().setUp()
        self.install_stub()

    def case_six(self, rep, fragment):
        got = self.both("status", STUB_REPORT=str(self.put_report(rep)))[1]
        step = self.one_note(got, "the script's report is malformed")
        self.assertIn(fragment, got.stdout)
        self.assertEqual(step, retention.STEP_RUN_DIRECTLY)

    def test_kind_and_version_alone(self):
        self.case_six({"schema_version": 1, "kind": "retention-report"}, "complete is missing")

    def test_each_required_field_missing_and_wrongly_typed(self):
        paths = [("complete",), ("read_errors",), ("repository",), ("archive_dir",), ("ttl_days",),
                 ("keep_recent",), ("finished",), ("kept_recent",), ("not_finished",), ("totals",),
                 ("finished", 0, "work_item_id"), ("finished", 0, "review_folder"),
                 ("finished", 0, "review_folder", "present"), ("finished", 0, "review_folder", "tracked_files"),
                 ("finished", 0, "review_folder", "bytes"), ("finished", 0, "archive"),
                 ("finished", 0, "archive", "present"), ("finished", 0, "archive", "readable"),
                 ("kept_recent", 0, "work_item_id"), ("not_finished", 0, "work_item_id"),
                 ("not_finished", 0, "reason"), ("totals", "finished"),
                 ("totals", "finished_folder_bytes"), ("totals", "archives"), ("totals", "prunable"),
                 ("read_errors", 0, "path"), ("read_errors", 0, "error")]
        for path in paths:
            for mode in ("missing", "wrong"):
                with self.subTest(path=path, mode=mode):
                    rep = fixture()
                    holder = rep
                    for key in path[:-1]:
                        holder = holder[key]
                    if mode == "missing":
                        del holder[path[-1]]
                    else:
                        holder[path[-1]] = {"x": 1} if not isinstance(holder[path[-1]], (dict, list)) else "str"
                    self.assertRaises(retention._Invalid, retention._validate, rep)

    def test_a_finished_entry_without_archive_and_the_end_to_end_note(self):
        rep = report(finished())
        del rep["finished"][0]["archive"]
        self.case_six(rep, "finished[].archive is missing")

    def test_an_unpaired_surrogate_falls_back_for_both_commands(self):
        # EIR-002: it cannot be printed, so it is refused before any output.
        for command in ("status", "doctor"):
            with self.subTest(command=command):
                rep = report(finished())
                rep["repository"] = "\ud800"
                path = self.put_report(rep)
                got = self.both(command, STUB_REPORT=str(path))[1]
                self.one_note(got, "the script's report is malformed")
                self.assertIn("repository is not valid text", got.stdout)

    def test_deeply_nested_json_falls_back_for_both_commands(self):
        # LIR2-001: the decoder's RecursionError is case 6, never a traceback.
        self.install_stub()
        path = self.put_report("[" * 200000 + "]" * 200000)
        for command in ("status", "doctor"):
            with self.subTest(command=command):
                got = self.both(command, STUB_REPORT=str(path))[1]
                self.assertEqual(self.one_note(got, "not one JSON object"),
                                 retention.STEP_RUN_DIRECTLY)

    def test_any_error_while_rendering_is_case_six(self):
        # LIR2-001: the structural boundary in section().
        with mock.patch.object(retention, "fetch",
                               return_value=retention.Outcome(report=report(finished()))), \
                mock.patch.object(retention, "render", side_effect=RuntimeError("x")):
            lines = retention.section(self.repo, "2.22.0")
        self.assertEqual(lines[0], "retention: not available: the script's report is "
                                   "malformed: RuntimeError")

    def test_an_integer_outside_the_range_falls_back_for_both_commands(self):
        for command in ("status", "doctor"):
            for value in (-1, 10 ** 400):
                with self.subTest(command=command, value=value):
                    rep = report(finished())
                    rep["totals"]["finished_folder_bytes"] = value
                    got = self.both(command, STUB_REPORT=str(self.put_report(rep)))[1]
                    self.one_note(got, "the script's report is malformed")
                    self.assertIn("totals.finished_folder_bytes is out of range (0 to 2**63 - 1)",
                                  got.stdout)

    def test_size_is_exact_for_ordinary_counts_and_safe_beyond_float_range(self):
        self.assertEqual(retention._size(5), "5 B")
        self.assertEqual(retention._size(1536), "1.5 KiB")
        self.assertEqual(retention._size(3 << 20), "3.0 MiB")
        self.assertEqual(retention._size(5 << 30), "5.0 GiB")
        self.assertTrue(retention._size(10 ** 400).endswith(" GiB"))

    def test_a_bool_is_not_an_int_and_a_string_is_not_a_bool(self):
        rep = report(finished())
        rep["ttl_days"] = True
        self.case_six(rep, "ttl_days is bool, not int")
        rep = report(finished())
        rep["complete"] = "yes"
        self.case_six(rep, "complete is str, not bool")

    def test_totals_finished_must_equal_the_list(self):
        rep = report(finished())
        rep["totals"]["finished"] = 2
        self.case_six(rep, "totals.finished is 2 but finished lists 1")

    def test_removing_must_be_a_list_of_strings(self):
        rep = report(finished())
        rep["removing"] = [1]
        self.case_six(rep, "removing is list, not a list of strings")


CONTROLS = ["\n", "\r", "\t", "\x00", "\x1b", "\x7f", "\x85"]
SEPARATORS = ["\u2028", "\u2029"]

# (name in the refusal, how to put a value in a fresh report)
def _set(*path):
    def put(rep, value):
        holder = rep
        for key in path[:-1]:
            holder = holder[key]
        holder[path[-1]] = value
    return put


def _with_removing(rep, value):
    rep["removing"] = [value]


def _with_invalid_id(rep, value):
    rep["not_finished"] = [{"work_item_id": value, "reason": "no_pull_request"}]


STRING_FIELDS = {
    "repository": (_set("repository"), 4096),
    "archive_dir": (_set("archive_dir"), 4096),
    "read_errors[].path": (lambda r, v: r.update(read_errors=[{"path": v, "error": "e"}]), 4096),
    "read_errors[].error": (lambda r, v: r.update(read_errors=[{"path": "p", "error": v}]), 8192),
    "finished[].work_item_id": (_set("finished", 0, "work_item_id"), 256),
    "kept_recent[].work_item_id": (lambda r, v: r.update(kept_recent=[{"work_item_id": v}]), 256),
    "not_finished[].work_item_id": (_with_invalid_id, 256),
    "not_finished[].reason": (lambda r, v: r.update(
        not_finished=[{"work_item_id": "x", "reason": v}]), 256),
    "removing": (_with_removing, 256),
}
INT_FIELDS = {
    "ttl_days": _set("ttl_days"),
    "keep_recent": _set("keep_recent"),
    "finished[].review_folder.tracked_files": _set("finished", 0, "review_folder", "tracked_files"),
    "finished[].review_folder.bytes": _set("finished", 0, "review_folder", "bytes"),
    "totals.finished": _set("totals", "finished"),
    "totals.finished_folder_bytes": _set("totals", "finished_folder_bytes"),
    "totals.archives": _set("totals", "archives"),
    "totals.prunable": _set("totals", "prunable"),
}


def _invalid(rep) -> str | None:
    try:
        retention._validate(rep)
    except retention._Invalid as invalid:
        return str(invalid)
    return None


class TestHardenedValidation(Scratch):
    def setUp(self):
        super().setUp()
        self.install_stub()

    def test_the_clean_report_passes(self):
        self.assertIsNone(_invalid(report(finished())))

    def test_a_control_character_in_any_string_is_refused_naming_the_field(self):
        for name, (put, _limit) in STRING_FIELDS.items():
            for char in CONTROLS + SEPARATORS:
                with self.subTest(field=name, char=repr(char)):
                    rep = report(finished())
                    put(rep, "a" + char + "b")
                    got = _invalid(rep)
                    self.assertIsNotNone(got)
                    self.assertEqual(got, f"{name} contains a control character")
                    self.assertNotIn(char, got)

    def test_a_forged_line_and_an_escape_fall_back_for_both_commands(self):
        for command in ("status", "doctor"):
            with self.subTest(command=command, case="newline"):
                rep = report(finished())
                rep["repository"] = "a\nretention: forged"
                before = tree_hash(self.repo)
                got = self.section(command, rep)
                self.assertEqual(self.one_note(got, "repository contains a control character"),
                                 retention.STEP_RUN_DIRECTLY)
                self.assertNotIn("forged", got.stdout)
                self.assertEqual(tree_hash(self.repo), before)
                self.assertEqual(list(self.repo.rglob("__pycache__")), [])
            with self.subTest(command=command, case="escape"):
                rep = report(finished(), complete=False)
                rep["read_errors"] = [{"path": "p", "error": "\x1b[31mred"}]
                got = self.section(command, rep)
                self.one_note(got, "read_errors[].error contains a control character")
                self.assertNotIn("\x1b", got.stdout)

    def test_every_integer_field_is_range_checked(self):
        for name, put in INT_FIELDS.items():
            for value in (-1, 2 ** 63, 10 ** 400):
                with self.subTest(field=name, value=value):
                    rep = report(finished())
                    put(rep, value)
                    got = _invalid(rep)
                    self.assertIsNotNone(got)
                    self.assertIn("is out of range (0 to 2**63 - 1)", got)
            with self.subTest(field=name, value=0):
                rep = report(finished())
                put(rep, 0)
                if name == "totals.finished":
                    rep["finished"] = []
                self.assertIsNone(_invalid(rep))
            if name != "totals.finished":
                with self.subTest(field=name, value="2**63 - 1"):
                    rep = report(finished())
                    put(rep, 2 ** 63 - 1)
                    self.assertIsNone(_invalid(rep))

    def test_the_upper_bound_of_totals_finished_is_accepted_by_need(self):
        self.assertEqual(retention._need({"n": 2 ** 63 - 1}, "n", int, "totals"), 2 ** 63 - 1)
        self.assertRaises(retention._Invalid, retention._need, {"n": 2 ** 63}, "n", int, "totals")

    def test_every_string_field_is_length_checked_at_its_limit(self):
        for name, (put, limit) in STRING_FIELDS.items():
            with self.subTest(field=name, at="limit"):
                rep = report(finished())
                put(rep, "a" * limit)
                self.assertIsNone(_invalid(rep))
            with self.subTest(field=name, at="over"):
                rep = report(finished())
                put(rep, "a" * (limit + 1))
                got = _invalid(rep)
                self.assertIsNotNone(got)
                self.assertIn(f"is longer than {limit} characters", got)

    def test_the_length_falls_back_end_to_end_for_both_commands(self):
        for command in ("status", "doctor"):
            with self.subTest(command=command, size=4097):
                rep = report(finished())
                rep["repository"] = "a" * 4097
                got = self.section(command, rep)
                self.one_note(got, "repository is longer than 4096 characters")
            with self.subTest(command=command, size=4096):
                rep = report(finished())
                rep["repository"] = "a" * 4096
                got = self.section(command, rep)
                self.assertNotIn("not available", got.stdout)
                self.assertIn("a" * 4096, got.stdout)

    def test_a_value_echoed_in_a_refusal_is_cut_and_escaped(self):
        cases = {
            "kind": (dict(kind="x" * 5000),
                     "the script's report has kind '" + "x" * 39 + "... (5000 characters), not "
                     "'retention-report'"),
            "schema_version": (dict(schema_version=10 ** 400),
                               "the script's report has schema_version 1" + "0" * 39
                               + "... (401 characters); this workflow-manager reads 1"),
        }
        for command in ("status", "doctor"):
            for name, (override, cause) in cases.items():
                with self.subTest(command=command, field=name):
                    got = self.section(command, dict(report(finished()), **override))
                    self.one_note(got, cause)
                    line = next(l for l in got.stdout.splitlines() if l.startswith("retention:"))
                    self.assertEqual(line, "retention: not available: " + cause)
                    self.assertLessEqual(len(cause), 140)
            with self.subTest(command=command, field="controls"):
                got = self.section(command, dict(report(finished()), kind="a\x1b[31m\u2028b"))
                self.one_note(got, "kind 'a\\x1b[31m\\u2028b'")
                self.assertNotIn("\x1b", got.stdout)
                self.assertNotIn("\u2028", got.stdout)

    def test_shown_keeps_a_short_value_and_survives_deep_nesting(self):
        self.assertEqual(retention.shown("x"), "'x'")
        self.assertEqual(retention.shown(2), "2")
        text = repr("y" * 38)  # exactly 40 characters
        self.assertEqual(retention.shown("y" * 38), text)
        self.assertTrue(retention.shown("y" * 39).endswith("... (39 characters)"))
        deep = []
        for _ in range(100000):
            deep = [deep]
        self.assertEqual(retention.shown(deep), "<value>")

    def test_the_echo_count_is_the_values_own_length(self):
        for value, count in (("y" * 39, 39), ("y" * 5000, 5000), ("\x1b" * 50, 50),
                             (["x"] * 50, len(repr(["x"] * 50))), ({"a": "b" * 50}, 59),
                             (10 ** 400, 401), (-(10 ** 400), 402),
                             ("1" * 100, 100), (int("1" * 100), 100)):
            with self.subTest(value=repr(value)[:20], count=count):
                self.assertTrue(retention.shown(value).endswith(f"... ({count} characters)"))
        self.assertEqual(len(repr(["x"] * 50)), 250)
        for value in ("y" * 38, 10 ** 39, ["a"] * 5):
            self.assertEqual(retention.shown(value), repr(value))

    def test_a_read_error_path_over_the_limit_is_the_documented_fallback(self):
        cause = "the script's report is malformed: read_errors[].path is longer than 4096 characters"
        for command in ("status", "doctor"):
            with self.subTest(command=command, size=4097):
                rep = report(finished(), complete=False)
                rep["read_errors"] = [{"path": "a" * 4097, "error": "e"}]
                before = tree_hash(self.repo)
                got = self.section(command, rep)
                self.assertEqual(self.one_note(got, cause), retention.STEP_RUN_DIRECTLY)
                self.assertIn(f"retention: not available: {cause}\n", got.stdout)
                self.assertNotIn("a" * 100, got.stdout)
                self.assertEqual(tree_hash(self.repo), before)
            with self.subTest(command=command, size=4096):
                rep = report(finished(), complete=False)
                rep["read_errors"] = [{"path": "a" * 4096, "error": "e"}]
                before = tree_hash(self.repo)
                got = self.section(command, rep)
                self.assertNotIn("not available", got.stdout)
                self.assertIn("a" * 4096, got.stdout)
                self.assertEqual(tree_hash(self.repo), before)

    def test_an_invalid_id_entry_is_not_refused_for_its_id(self):
        base = report(finished())
        base["not_finished"] = [{"work_item_id": "x", "reason": "invalid_id"}]
        for command in ("status", "doctor"):
            expected = self.section(command, base).stdout
            self.assertNotIn("not available", expected)
            for raw in ("a" * 300, "a\nb"):
                with self.subTest(command=command, id=raw[:4], reason="invalid_id"):
                    rep = copy.deepcopy(base)
                    rep["not_finished"][0]["work_item_id"] = raw
                    self.assertEqual(self.section(command, rep).stdout, expected)
                with self.subTest(command=command, id=raw[:4], reason="no_pull_request"):
                    rep = copy.deepcopy(base)
                    rep["not_finished"] = [{"work_item_id": raw, "reason": "no_pull_request"}]
                    self.one_note(self.section(command, rep), "not_finished[].work_item_id")

    def test_the_exemption_does_not_cover_the_reason_or_a_lone_surrogate(self):
        rep = report(finished())
        rep["not_finished"] = [{"work_item_id": "x", "reason": "invalid_id\n"}]
        self.assertIn("not_finished[].reason contains a control character", _invalid(rep))
        rep["not_finished"] = [{"work_item_id": "\ud800", "reason": "invalid_id"}]
        self.assertIn("not_finished[].work_item_id is not valid text", _invalid(rep))


class TestNoWrites(Scratch):
    def test_no_path_writes_anything_or_leaves_bytecode(self):
        self.install_stub()
        reports = {
            "success": dict(STUB_REPORT=str(self.put_report(report(finished())))),
            "exit": dict(STUB_MODE="exit", STUB_EXIT="1", STUB_STDERR="x"),
            "garbage": dict(STUB_REPORT=str(self.put_report("nope"))),
        }
        for name, env in reports.items():
            with self.subTest(name=name):
                before = tree_hash(self.repo)
                got = self.invoke("status", True, **env)
                self.assertNotIn("Traceback", got.stdout + got.stderr)
                self.assertEqual(tree_hash(self.repo), before)
                self.assertEqual(list(self.repo.rglob("__pycache__")), [])
        (self.repo / SCRIPT).unlink()
        before = tree_hash(self.repo)
        self.invoke("doctor", True)
        self.assertEqual(tree_hash(self.repo), before)


class TestOperatorWording(Scratch):
    """Roadmap row 24: the step by cause, the linked directory, the list limit,
    the zero header, the reason and the store noun."""

    def setUp(self):
        super().setUp()
        self.install_stub()

    def failed(self, *codes):
        rep = report()
        rep["kept_recent"] = []
        rep["not_finished"] = [{"work_item_id": f"w{n}", "phase": "MILESTONE_COMPLETE",
                                "reason": f"query_failed:{code}"} for n, code in enumerate(codes)]
        return rep

    def test_the_forge_step_literals_are_pinned(self):
        self.assertEqual(retention.STEP_FORGE, "install gh and run `gh auth login`, then run the command again")
        self.assertEqual(retention.STEP_RATE_LIMITED,
                         "wait for the forge's rate limit to reset, then run the command again")

    def test_the_step_follows_the_failure_code(self):
        cases = (
            (("rate_limited",), "rate_limited, 1 items", retention.STEP_RATE_LIMITED),
            (("rate_limited",) * 3, "rate_limited, 3 items", retention.STEP_RATE_LIMITED),
            (("gh_missing",), "gh_missing, 1 items", retention.STEP_FORGE),
            (("forge_unavailable",), "forge_unavailable, 1 items", retention.STEP_FORGE),
            (("rate_limited", "gh_missing"), "rate_limited, 2 items", retention.STEP_FORGE),
        )
        for codes, cause, step in cases:
            for command in ("status", "doctor"):
                with self.subTest(codes=codes, command=command):
                    got = self.section(command, self.failed(*codes))
                    self.assertEqual(self.one_note(got, f"the forge could not be queried ({cause})"), step)

    def test_a_linked_scripts_directory_is_a_missing_script(self):
        real = self.outside / "real-scripts"
        real.mkdir()
        (real / "workflow_retention.py").write_text(STUB)
        __import__("shutil").rmtree(self.repo / "scripts")
        (self.repo / "scripts").symlink_to(real)
        before = tree_hash(self.repo)
        path = self.put_report(report())
        for command in ("status", "doctor"):
            with self.subTest(command=command):
                got = self.both(command, STUB_REPORT=str(path))[1]
                step = self.one_note(got, "the repository has no scripts/workflow_retention.py")
                self.assertTrue(step.startswith("workflow-manager update "), step)
        self.assertFalse(self.marker.exists())
        self.assertEqual(tree_hash(self.repo), before)

    def test_interrupted_removals_are_limited_to_five(self):
        expected = {0: "none", 1: "a1", 5: "a1, a2, a3, a4, a5", 6: "a1, a2, a3, a4, a5 and 1 more",
                    7: "a1, a2, a3, a4, a5 and 2 more"}
        for count, text in expected.items():
            with self.subTest(count=count):
                rep = report(finished("a"))
                rep["removing"] = [f"a{n}" for n in range(1, count + 1)]
                lines = retention.render(rep, "2.22.0", Path("/t"))
                self.assertIn(f"  interrupted removals: {text}", lines)

    def test_the_header_for_zero_finished_items(self):
        base = "retention (read-only; the Workflow script found no finished work item"
        for kept, tail in ((0, "):"), (1, " beyond the 1 most recent):"), (3, " beyond the 3 most recent):")):
            with self.subTest(kept=kept):
                rep = report()
                rep["kept_recent"] = fixture()["kept_recent"][:1] * kept
                self.assertEqual(retention.render(rep, "2.22.0", Path("/t"))[0], base + tail)
        one = retention.render(report(finished("a")), "2.22.0", Path("/t"))[0]
        self.assertEqual(one, "retention (read-only; the Workflow script made one forge query "
                              "per finished item):")

    def test_an_incomplete_report_keeps_its_header_whatever_the_count(self):
        rep = report()
        rep["complete"] = False
        failing = report()
        failing["not_finished"] = [{"work_item_id": "q", "phase": "MILESTONE_COMPLETE",
                                    "reason": "query_failed:gh_missing"}]
        for name, bad in (("complete false", rep), ("query_failed", failing)):
            with self.subTest(name=name):
                first = retention.render(bad, "2.22.0", Path("/t"))[0]
                self.assertEqual(first, "retention: INCOMPLETE (read-only); the numbers below "
                                        "are lower bounds")

    def test_the_reason_for_nothing_to_archive(self):
        tail = " tracked review files; the script archives and removes only untracked folders"
        target = Path("/t")
        two = retention.next_step(report(finished("a", tracked=1), finished("b", tracked=3)), "2.22.0", target)
        self.assertEqual(two, "nothing to archive: 2 finished work items have" + tail)
        one = retention.next_step(report(finished("a", tracked=1), finished("b", folder=False)),
                                  "2.22.0", target)
        self.assertEqual(one, "nothing to archive: 1 finished work item has" + tail)
        archivable = retention.next_step(report(finished("a", tracked=1), finished("b")), "2.22.0", target)
        self.assertIn("archive b --apply", archivable)
        self.assertNotIn("tracked review files", archivable)

    def test_the_store_line_counts_the_noun(self):
        for count, text in ((0, "0 archives"), (1, "1 archive"), (2, "2 archives")):
            with self.subTest(count=count):
                rep = report(finished("a"))
                rep["totals"]["archives"] = count
                line = next(l for l in retention.render(rep, "2.22.0", Path("/t")) if "archive store" in l)
                self.assertIn(f"archive store: {text}, 0 prunable", line)


class TestRealScript(Scratch):
    def setUp(self):
        super().setUp()
        if not recipe.available():
            self.skipTest("the installed retention script is absent")
        self.home = self.outside / "home"
        self.home.mkdir()

    def test_no_finished_item_runs_with_no_forge_query(self):
        recipe.init_origin(self.repo)
        recipe.copy_scripts(self.repo)
        state = json.loads((self.repo / recipe.STATE).read_text())
        state["work_items"] = {"open-item": {"phase": "IMPLEMENTING"}}
        (self.repo / recipe.STATE).write_text(json.dumps(state))
        for command in ("status", "doctor"):
            with self.subTest(command=command):
                base = self.invoke(command, False, HOME=str(self.home))
                got = self.invoke(command, True, HOME=str(self.home))
                self.assertEqual(got.returncode, base.returncode, got.stdout + got.stderr)
                self.assertIn("finished work items: 0", got.stdout)
                self.assertIn("nothing to archive", got.stdout)

    def test_the_fixture_has_the_real_reports_keys_and_types(self):
        repo = self.outside / "recipe-repo"
        repo.mkdir()
        recipe.build_recipe(repo, self.home)
        real = recipe.run_real(repo, self.home)
        if not real["read_errors"]:
            self.skipTest("the recipe produced no read_errors entry on this machine")
        self.assertEqual(shape(real), shape(fixture()))

    def test_every_validated_field_exists_in_the_fixture(self):
        retention._validate(fixture())
        rep = report(finished())
        retention._validate(rep)


def shape(value):
    """Keys and types, with list elements merged by position-free sorted shapes."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return type(value).__name__


class TestDocs(unittest.TestCase):
    PAGE = REPO_ROOT / "docs" / "retention.md"

    def test_the_page_is_registered_and_clean(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("check_docs", REPO_ROOT / "tools" / "check_docs.py")
        check_docs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(check_docs)
        self.assertIn("docs/retention.md", check_docs.USER_PAGES)
        self.assertIn("docs/retention.md", check_docs.COMMAND_PAGES)
        self.assertEqual(check_docs.check_tree(REPO_ROOT), [])

    def test_the_index_and_the_exit_code_page_carry_it(self):
        self.assertIn("(retention.md)", (REPO_ROOT / "docs" / "README.md").read_text())
        codes = (REPO_ROOT / "docs" / "exit-codes.md").read_text()
        self.assertIn("`status --retention`, `doctor --retention`", codes)
        self.assertIn("never changes an exit code", codes)
        self.assertIn("(retention.md)", (REPO_ROOT / "docs" / "verify.md").read_text())
        self.assertIn("(retention.md)", (REPO_ROOT / "docs" / "update.md").read_text())

    def test_the_limits_sentences_state_what_the_code_enforces(self):
        page = self.PAGE.read_text()
        self.assertIn("A number lies from 0 to 2**63 - 1.", page)
        self.assertEqual(retention.INT_MAX, 2**63 - 1)
        self.assertIn("(an id the script files as `invalid_id` is never printed and is only "
                      "checked for valid text)", page)
        rep = report(finished())
        rep["not_finished"] = [{"work_item_id": "a" * 300, "reason": "invalid_id"}]
        self.assertIsNone(_invalid(rep))               # the clause: no length limit
        rep["not_finished"] = [{"work_item_id": "a" * 300, "reason": "no_pull_request"}]
        self.assertIn("not_finished[].work_item_id", _invalid(rep))

    def test_an_incomplete_report_is_shown_as_incomplete_on_the_page(self):
        page = self.PAGE.read_text()
        self.assertIn("an incomplete report keeps the `retention: INCOMPLETE` first line "
                      "whatever the count.", page)
        self.assertIn("An incomplete report is shown as incomplete even when every forge query "
                      "failed; the forge cause in the table below is for a complete report, "
                      "where it is the only fact.", page)

    def test_every_link_that_names_the_page_reads_as_its_title(self):
        """No link to the page still reads `Retention report`, a link without an anchor
        reads as the page's title, and the five links of the old text read so now (a
        link to a section by its own name is not a link that names the page)."""
        title = self.PAGE.read_text().splitlines()[0].lstrip("# ")
        self.assertEqual(title, "Retention: the report, the policy, the alert and the cleanup")
        titled = 0
        for name in ("README.md", "update.md", "verify.md", "exit-codes.md"):
            text = (REPO_ROOT / "docs" / name).read_text()
            for match in re.finditer(r"\[([^\]]*)\]\((retention\.md)(#[^)]*)?\)", text):
                label, _, anchor = match.groups()
                self.assertNotEqual(label, "Retention report", name)
                if not anchor:
                    self.assertEqual(label, title, name)
                titled += label == title
        self.assertEqual(titled, 5)

    def _built_causes(self):
        """Every cause the view can return, built by running the code: `(cause,
        sentinels)`. The sentinels mark the variable part of each text. Nothing
        is started: `Popen` is replaced and `_stop_group` does nothing."""
        target = Path("/t")
        ok = b'{"kind":"retention-report","schema_version":1}'

        class Slow:
            pid = 0

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired("x", 1)

        def fetch(**patch):
            with mock.patch.object(retention, "_script_is_regular", return_value=True), \
                    mock.patch.object(retention, "_stop_group"):
                if "popen" in patch:
                    with mock.patch.object(retention.subprocess, "Popen", **patch["popen"]):
                        return retention_unchecked.fetch(target)
                with mock.patch.object(retention, "_run", return_value=patch["run"]):
                    return retention_unchecked.fetch(target)

        def cause(**patch):
            outcome = fetch(**patch)
            self.assertIsNone(outcome.report)
            return outcome.refusal

        def refused(*, link=False, installed="2.29.23", release_of=None):
            state = mock.Mock(return_value=retention_alert.SCRIPT_MODIFIED)
            with mock.patch.object(os.path, "lexists", return_value=True), \
                    mock.patch.object(Path, "is_symlink", return_value=link), \
                    mock.patch.object(retention_alert, "script_state", state), \
                    self.assertRaises(retention_alert.ScriptRefused) as raised, \
                    retention_alert.release_script(target, installed, release_of):
                pass
            return retention.NotAvailable(raised.exception.cause, raised.exception.step)

        failed = {"not_finished": [{"work_item_id": "w", "reason": "query_failed:VAR"}],
                  "finished": [], "kept_recent": [], "complete": True}
        return [
            (retention.not_managed_note(target), []),
            (retention.no_script_note(target), []),
            (cause(popen=dict(side_effect=OSError("VAR"))), ["VAR"]),
            (cause(popen=dict(return_value=Slow())), []),
            (cause(run=(2, b"", b"VAR")), ["VAR"]),
            (cause(run=(77, b"", b"VAR")), ["77", "VAR"]),
            (cause(run=(0, b"\xff", b"")), []),
            (cause(run=(0, b"[]", b"")), []),
            (cause(run=(0, b'{"kind":"VAR"}', b"")), ["'VAR'"]),
            (cause(run=(0, b'{"kind":"retention-report","schema_version":"VAR"}', b"")),
             ["'VAR'"]),
            (cause(run=(0, ok, b"")), ["complete is missing"]),
            (retention._query_failed_note(failed), ["VAR", "1"]),
            (refused(link=True), ["scripts"]),
            (refused(installed=None), []),
            (refused(release_of=mock.Mock(side_effect=OSError("x"))), []),
            (refused(release_of=contextlib.nullcontext), [SCRIPT]),
        ]

    @staticmethod
    def _pieces(note, sentinels, page_form=()):
        """The fixed text around the sentinels of a cause, in order. A sentinel in
        `page_form` is first written as the page writes it (`77` as `N`) and stays in
        the fixed text, so the row of the cause, not another row, holds it."""
        cause = note.cause
        for sentinel, written in page_form:
            cause = cause.replace(sentinel, written)
            sentinels = [s for s in sentinels if s != sentinel]
        pieces = [cause]
        for sentinel in sentinels:
            pieces = [part for piece in pieces for part in piece.split(sentinel)]
        return pieces

    def test_the_causes_built_from_the_code_are_what_they_say(self):
        built = self._built_causes()
        # the script's own refusal has no fixed text: its code and message, its step
        stderr = b"error: repository_unknown: no origin\nnext step: add an origin"
        with mock.patch.object(retention, "_script_is_regular", return_value=True), \
                mock.patch.object(retention, "_run", return_value=(2, b"", stderr)):
            refusal = retention_unchecked.fetch(Path("/t")).refusal
        self.assertEqual((refusal.cause, refusal.step),
                         ("repository_unknown: no origin", "add an origin"))
        # an invalid JSON text and a non-object are one cause, from two sites
        with mock.patch.object(retention, "_script_is_regular", return_value=True), \
                mock.patch.object(retention, "_run", return_value=(0, b"not json", b"")):
            self.assertEqual(retention_unchecked.fetch(Path("/t")).refusal.cause,
                             built[7][0].cause)
        # two causes never collapse into one: the fixed text before the variable part differs
        leads = {self._pieces(note, sentinels)[0] for note, sentinels in built}
        self.assertEqual(len(leads | {refusal.cause}), 17)

    def _causes_table(self):
        """The rows `[cause, step]` of the causes table, and no other text of the page."""
        section = self.PAGE.read_text().split("## If it is not available", 1)[1]
        section = section.split("\n###", 1)[0]
        rows = []
        for line in section.splitlines():
            if line.startswith("|") and not set(line) <= set("|- "):
                cells = [" ".join(cell.split()) for cell in line.strip().strip("|").split("|")]
                if cells[0] != "Cause":
                    rows.append(cells)
        return rows

    @staticmethod
    def _rows_with(rows, pieces):
        """The rows whose cause cell holds every piece, in order."""
        found = []
        for cells in rows:
            at = 0
            for piece in pieces:
                at = cells[0].find(piece, at)
                if at < 0:
                    break
                at += len(piece)
            else:
                found.append(cells)
        return found

    def test_every_cause_the_code_can_build_is_on_the_page(self):
        rows = self._causes_table()
        self.assertEqual(len(rows), 18)
        for note, sentinels in self._built_causes():
            for sentinel in sentinels:  # the variable part is in the cause it splits
                self.assertIn(sentinel, note.cause)
            pieces = [p.strip() for p in self._pieces(note, sentinels, (("77", "N"),))]
            pieces = [p for p in pieces if re.search("[A-Za-z]", p)]
            with self.subTest(cause=note.cause):
                found = self._rows_with(rows, pieces)
                self.assertTrue(found, f"no row of the causes table holds {pieces}")
                # two forge rows share their words and differ by the code: one has its step
                steps = [r[1].replace("`", "").replace("TARGET", "/t") for r in found]
                self.assertIn(note.step.replace("`", ""), steps)
        # the forge cause is two rows by its code: each has its own words and step
        for code, wording, other in (("rate_limited", "every CODE `rate_limited`", "any other code"),
                                     ("gh_missing", "any other code", "every CODE `rate_limited`")):
            note = retention._query_failed_note(
                {"not_finished": [{"work_item_id": "w", "reason": f"query_failed:{code}"}],
                 "finished": [], "kept_recent": [], "complete": True})
            head = "the forge could not be queried (CODE, N items), "
            own = [r for r in rows if r[0] == head + wording]
            self.assertEqual(len(own), 1, code)
            self.assertEqual(own[0][1].replace("`", ""), note.step.replace("`", ""), code)
            self.assertNotEqual(own[0][1], [r for r in rows if r[0] == head + other][0][1], code)
        # the script's own refusal has no fixed text but its row
        refused = self._rows_with(rows, ["the script refused"])
        self.assertEqual(len(refused), 1)
        self.assertIn("next step", refused[0][1])

    def test_a_script_that_wrote_no_message_is_no_message(self):
        for stderr in (b"", b" \n\t\n"):
            with mock.patch.object(retention, "_script_is_regular", return_value=True), \
                    mock.patch.object(retention, "_run", return_value=(77, b"", stderr)):
                self.assertEqual(retention_unchecked.fetch(Path("/t")).refusal.cause,
                                 "the script exited with status 77 (no message)")

    def test_the_page_states_the_limits_and_the_zero_header_case(self):
        text = " ".join(self.PAGE.read_text().split())
        rep = fixture()
        rep["complete"] = False
        rep["read_errors"] = [{"path": "a" * (retention.PATH_LIMIT + 1), "error": "e"}]
        refusal = _invalid(rep)
        self.assertEqual(refusal, "read_errors[].path is longer than 4096 characters")
        self.assertIn(f"the script's report is malformed: {refusal}", text)
        self.assertIn("PATH_MAX", text)
        for figure in (retention.ID_LIMIT, retention.PATH_LIMIT, retention.ERROR_LIMIT):
            self.assertIn(str(figure), text)
        self.assertIn("A string is valid text and has no control character", text)
        self.assertIn("N is the length of the value itself", text)
        self.assertIn("or `(no message)` when it wrote none", text)
        self.assertIn("A value whose printed form is at most 40 characters is shown whole", text)
        self.assertIn("In a complete report with no finished work item", text)
        self.assertIn("an incomplete report keeps the `retention: INCOMPLETE` first line "
                      "whatever the count", text)

    def test_the_page_separates_finished_coverage_from_the_store(self):
        text = " ".join(self.PAGE.read_text().split())
        self.assertIn("counts finished work items only", text)
        self.assertIn("separate count of every archive", text)
        self.assertIn("tracked review files; the script archives and removes only untracked folders", text)


if __name__ == "__main__":
    unittest.main()
