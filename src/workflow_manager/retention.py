"""The opt-in retention section of `status --retention` and `doctor --retention`.

The section reports a managed repository's finished work items, their review
folders and their archives by running the installed release's
`scripts/workflow_retention.py report --json` (read-only) in a subprocess and
rendering its JSON. The Manager never imports the script and never runs any
other command of it (`archive`, `remove`): the commands it prints are for the
user to run. Nothing here changes an exit code or writes a file.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .child_env import child_env

PROGRAM = "workflow-manager"
SCRIPT = Path("scripts") / "workflow_retention.py"
#: The release's files that running the script executes: it imports the second.
EXECUTED = (SCRIPT, Path("scripts") / "workflow_forge.py")
TIMEOUT_SECONDS = 300
SCHEMA_VERSION = 1
KIND = "retention-report"

# What the report may carry before any of it is printed.
INT_MAX = 2**63 - 1  # the largest signed 64-bit value: bounds any size or count the engine reads
PATH_LIMIT = 4096  # Linux PATH_MAX
ERROR_LIMIT = 8192  # a PATH_MAX path plus the operating system's message
ID_LIMIT = 256  # a checked Workflow id is at most 64 characters; a reason is a short code
SHOWN_LIMIT = 40  # characters of a refused value echoed

# The first Workflow release whose script has each command.
ARCHIVE_FROM = (2, 21, 0)
REMOVE_FROM = (2, 22, 0)
PRUNE_FROM = (2, 24, 0)

_RELEASE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_REFUSAL = re.compile(r"^error: ([A-Za-z0-9_]+): (.*)$")
_NEXT_STEP = re.compile(r"^next step: (.*)$")

STEP_RUN_DIRECTLY = "run `python3 -I scripts/workflow_retention.py report` in the repository"
STEP_UPDATE_MANAGER = "update workflow-manager to the newest release"
STEP_REINSTALL = "reinstall workflow-manager (`pipx reinstall workflow-manager`)"
STEP_FORGE = "install gh and run `gh auth login`, then run the command again"
STEP_RATE_LIMITED = "wait for the forge's rate limit to reset, then run the command again"
STEP_INCOMPLETE = "fix what is named, then run the command again"


@dataclass(frozen=True)
class NotAvailable:
    cause: str
    step: str


@dataclass(frozen=True)
class Outcome:
    """What running the script gave: a validated report, or why there is none."""
    report: dict | None = None
    refusal: NotAvailable | None = None


def not_managed_note(target: Path) -> NotAvailable:
    return NotAvailable("the repository is not managed by workflow-manager",
                        f"{PROGRAM} bootstrap {shlex.quote(str(target))}")


def _update_step(target: Path) -> str:
    return f"{PROGRAM} update {shlex.quote(str(target))}"


def no_script_note(target: Path) -> NotAvailable:
    return NotAvailable(
        f"the repository has no {SCRIPT.as_posix()} (the Workflow release that ships it is "
        "2.20.0 or later)", _update_step(target))


def render_note(note: NotAvailable) -> list[str]:
    return [f"retention: not available: {note.cause}", f"  next: {note.step}"]


def release_key(version) -> tuple[int, int, int] | None:
    match = _RELEASE.match(version) if isinstance(version, str) else None
    return tuple(int(part) for part in match.groups()) if match else None


def _script_is_regular(script: Path) -> bool:
    try:
        return script.is_file() and not script.is_symlink() and not script.parent.is_symlink()
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Running the script
# ---------------------------------------------------------------------------

GRACE_SECONDS = 2


def _signal_group(proc: subprocess.Popen, sig) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _leader_exited(proc: subprocess.Popen) -> bool:
    """Whether the leader has exited, without reaping it (`WNOWAIT`): an
    unreaped leader keeps its pid, the group's id, from being reused."""
    try:
        return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def _stop_group(proc: subprocess.Popen) -> None:
    """End the script's whole process group and reap its leader: SIGTERM first,
    so the script can reap what it started, then, once the leader has exited or
    after a short grace, SIGKILL for whatever is left in the group (a child
    that ignores SIGTERM included), and only then the reap."""
    _signal_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + GRACE_SECONDS
    while time.monotonic() < deadline:
        if hasattr(os, "waitid") and _leader_exited(proc):
            break
        time.sleep(0.05)
    _signal_group(proc, signal.SIGKILL)
    try:
        proc.communicate(timeout=GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        # Something that left the group still holds the pipes: stop reading.
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        proc.wait()


class ScriptTimeout(Exception):
    """The script did not finish within its time; its group was ended and reaped."""


def launch_script(root: Path, *args: str, timeout: float, script: Path):
    """Run `script`, a verified release's copy, once, `python3 -I -B SCRIPT ARGS`, in its own
    process group, and return `(returncode, stdout bytes, stderr bytes)`. On a
    timeout (`ScriptTimeout`) or any interruption the whole process group is ended
    and the leader reaped, so nothing the script started outlives the call. An
    `OSError` from starting it propagates.

    It starts in its own folder and with `child_env`'s `PATH`, so nothing in the target
    is on a path that it, or the `git`, `gh` and `zstd` it starts, are searched on.
    `retention_alert.release_script` gives the copy; there is no default, so that no
    caller can start a file of the target by leaving it out."""
    argv = [sys.executable, "-I", "-B", str(script), *args]
    proc = subprocess.Popen(argv, cwd=str(script.parent), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=child_env(root), start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop_group(proc)
        raise ScriptTimeout from None
    except BaseException:
        _stop_group(proc)
        raise
    return proc.returncode, out, err


def _run(root: Path, script: Path):
    """`(returncode, stdout bytes, stderr bytes)` of `report --json`, or a
    `NotAvailable`."""
    try:
        return launch_script(root, "report", "--json", "--repo-root", str(root),
                             timeout=TIMEOUT_SECONDS, script=script)
    except OSError as error:
        return NotAvailable(f"the Python running workflow-manager cannot start: {error}",
                            STEP_REINSTALL)
    except ScriptTimeout:
        return NotAvailable(
            f"the report did not finish within {TIMEOUT_SECONDS} seconds", STEP_RUN_DIRECTLY)


class _Invalid(Exception):
    """A report that parsed but cannot be rendered; the text names the field."""


def _type_name(value) -> str:
    return type(value).__name__


def _need(obj, key, kinds, where, limit=None):
    if not isinstance(obj, dict):
        raise _Invalid(f"{where} is {_type_name(obj)}, not an object")
    if key not in obj:
        raise _Invalid(f"{where}.{key} is missing" if where else f"{key} is missing")
    value = obj[key]
    ok = isinstance(value, kinds) and not (kinds is int and isinstance(value, bool))
    if not ok:
        name = getattr(kinds, "__name__", "value")
        raise _Invalid(f"{where}.{key} is {_type_name(value)}, not {name}" if where
                       else f"{key} is {_type_name(value)}, not {name}")
    name = f"{where}.{key}" if where else key
    if kinds is str:
        _printable(value, name, limit)
    elif kinds is int and not 0 <= value <= INT_MAX:
        raise _Invalid(f"{name} is out of range (0 to 2**63 - 1)")
    return value


def _printable(text: str, name: str, limit: int | None) -> None:
    """A string the report carries must be valid text (no unpaired surrogate)
    and, with a `limit`, at most that long and free of control characters (Unicode
    category Cc, and the line and paragraph separators): it is printed as is."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise _Invalid(f"{name} is not valid text") from None
    if limit is None:
        return
    if len(text) > limit:
        raise _Invalid(f"{name} is longer than {limit} characters")
    if any(unicodedata.category(c) == "Cc" or c in "\u2028\u2029" for c in text):
        raise _Invalid(f"{name} contains a control character")


def shown(value) -> str:
    """A report value echoed in a refusal: its `repr` (which escapes every control
    character), cut to SHOWN_LIMIT characters and marked with the value's own length:
    a string counts its characters (not the quotes the display adds), any other value
    the characters of its printed form."""
    try:
        text = repr(value)
    except RecursionError:
        return "<value>"
    if len(text) <= SHOWN_LIMIT:
        return text
    length = len(value) if isinstance(value, str) else len(text)
    return f"{text[:SHOWN_LIMIT]}... ({length} characters)"


def _validate(report: dict) -> None:
    _need(report, "complete", bool, "")
    for entry in _need(report, "read_errors", list, ""):
        _need(entry, "path", str, "read_errors[]", PATH_LIMIT)
        _need(entry, "error", str, "read_errors[]", ERROR_LIMIT)
    _need(report, "repository", str, "", PATH_LIMIT)
    _need(report, "archive_dir", str, "", PATH_LIMIT)
    _need(report, "ttl_days", int, "")
    _need(report, "keep_recent", int, "")
    finished = _need(report, "finished", list, "")
    for entry in finished:
        _need(entry, "work_item_id", str, "finished[]", ID_LIMIT)
        folder = _need(entry, "review_folder", dict, "finished[]")
        _need(folder, "present", bool, "finished[].review_folder")
        _need(folder, "tracked_files", int, "finished[].review_folder")
        _need(folder, "bytes", int, "finished[].review_folder")
        archive = _need(entry, "archive", dict, "finished[]")
        _need(archive, "present", bool, "finished[].archive")
        _need(archive, "readable", bool, "finished[].archive")
    for entry in _need(report, "kept_recent", list, ""):
        _need(entry, "work_item_id", str, "kept_recent[]", ID_LIMIT)
    for entry in _need(report, "not_finished", list, ""):
        reason = _need(entry, "reason", str, "not_finished[]", ID_LIMIT)
        # The engine files a key that fails its id pattern under `invalid_id`, raw and
        # unbounded; the Manager never prints it, so only its encoding is checked.
        _need(entry, "work_item_id", str, "not_finished[]",
              None if reason == "invalid_id" else ID_LIMIT)
    totals = _need(report, "totals", dict, "")
    for key in ("finished", "finished_folder_bytes", "archives", "prunable"):
        _need(totals, key, int, "totals")
    if totals["finished"] != len(finished):
        raise _Invalid(f"totals.finished is {totals['finished']} but finished lists "
                       f"{len(finished)}")
    if "removing" in report:
        removing = report["removing"]
        if not isinstance(removing, list) or not all(isinstance(i, str) for i in removing):
            raise _Invalid(f"removing is {_type_name(removing)}, not a list of strings")
        for item in removing:
            _printable(item, "removing", ID_LIMIT)


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return "no message"


def _other_failure(cause: str) -> Outcome:
    return Outcome(refusal=NotAvailable(cause, STEP_RUN_DIRECTLY))


def _query_failed_note(report: dict) -> NotAvailable | None:
    """Case 7: the report is valid, complete, and the forge answered for no
    candidate. An incomplete report is shown as incomplete: its read errors
    are the first fact, the forge note would hide them."""
    if not report["complete"]:
        return None
    failed = [e for e in report["not_finished"] if e["reason"].startswith("query_failed:")]
    answered = [e for e in report["not_finished"]
                if e["reason"] == "no_pull_request" or e["reason"].startswith("pr_not_merged:")]
    if not failed or answered or report["finished"] or report["kept_recent"]:
        return None
    codes = [e["reason"].split(":", 1)[1] for e in failed]
    step = STEP_RATE_LIMITED if all(c == "rate_limited" for c in codes) else STEP_FORGE
    return NotAvailable(f"the forge could not be queried ({codes[0]}, {len(failed)} items)",
                        step)


def fetch(target: Path, script: Path) -> Outcome:
    """Run `script` for the target once and return its validated report, or the
    one reason there is none (the refusal order of `docs/retention.md`).
    `script` is as for `launch_script`; a target that has none gets no report."""
    root = Path(target).resolve()
    if not _script_is_regular(root / SCRIPT):
        return Outcome(refusal=no_script_note(target))
    result = _run(root, script)
    if isinstance(result, NotAvailable):
        return Outcome(refusal=result)
    code, out, err = result
    stderr = err.decode("utf-8", "replace")
    if code == 2:
        lines = stderr.splitlines()
        cause = next((m.groups() for m in map(_REFUSAL.match, lines) if m), None)
        step = next((m.group(1) for m in map(_NEXT_STEP.match, lines) if m), None)
        if cause is not None and step is not None:
            return Outcome(refusal=NotAvailable(f"{cause[0]}: {cause[1]}", step))
        return _other_failure(
            f"the script exited with status 2 without a refusal ({_first_line(stderr)})")
    if code != 0:
        return _other_failure(
            f"the script exited with status {code} ({_first_line(stderr)})")
    try:
        text = out.decode("utf-8")
    except UnicodeDecodeError:
        return _other_failure("the script's output is not UTF-8 text")
    try:
        report = json.loads(text)
    except (ValueError, RecursionError):  # RecursionError: JSON nested past the decoder's depth
        return _other_failure("the script's output is not one JSON object")
    if not isinstance(report, dict):
        return _other_failure("the script's output is not one JSON object")
    if report.get("kind") != KIND:
        return Outcome(refusal=NotAvailable(
            f"the script's report has kind {shown(report.get('kind'))}, not {KIND!r}",
            STEP_UPDATE_MANAGER))
    if report.get("schema_version") != SCHEMA_VERSION or isinstance(
            report.get("schema_version"), bool):
        return Outcome(refusal=NotAvailable(
            f"the script's report has schema_version {shown(report.get('schema_version'))}; "
            f"this workflow-manager reads {SCHEMA_VERSION}", STEP_UPDATE_MANAGER))
    try:
        _validate(report)
    except _Invalid as invalid:
        return _other_failure(f"the script's report is malformed: {invalid}")
    note = _query_failed_note(report)
    if note is not None:
        return Outcome(refusal=note)
    return Outcome(report=report)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _size(count: int) -> str:
    for unit, shift in (("B", 0), ("KiB", 10), ("MiB", 20)):
        if count < 1 << (shift + 10):
            return f"{count} B" if unit == "B" else f"{count / (1 << shift):.1f} {unit}"
    try:
        return f"{count / (1 << 30):.1f} GiB"
    except OverflowError:  # beyond float range: whole GiB, never a traceback
        return f"{count >> 30} GiB"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _listed(items: list[str], limit: int = 5) -> str:
    shown = ", ".join(items[:limit])
    return shown + (f" and {len(items) - limit} more" if len(items) > limit else "")


def _run_script(command: str, item: str) -> str:
    return (f"in the repository, run `python3 -I scripts/workflow_retention.py {command} "
            f"{shlex.quote(item)} --apply`")


def next_step(report: dict, version, target: Path) -> str:
    """The one thing for the user to do: the first of archive, remove, resume an
    interrupted removal. A command the installed Workflow release lacks is
    replaced by the update step."""
    removing = report.get("removing", [])
    finished = report["finished"]
    kind = item = None
    for entry in finished:
        folder, archive = entry["review_folder"], entry["archive"]
        if (not archive["present"] and archive["readable"] and folder["present"]
                and folder["tracked_files"] == 0):
            kind, item = "archive", entry["work_item_id"]
            break
    if kind is None:
        for entry in finished:
            folder, archive = entry["review_folder"], entry["archive"]
            if (archive["present"] and archive["readable"] and folder["present"]
                    and folder["tracked_files"] == 0 and entry["work_item_id"] not in removing):
                kind, item = "remove", entry["work_item_id"]
                break
    if kind is None:
        for entry in finished:
            folder, archive = entry["review_folder"], entry["archive"]
            if (entry["work_item_id"] in removing and archive["present"] and archive["readable"]
                    and folder["tracked_files"] == 0 and not folder["present"]):
                kind, item = "remove", entry["work_item_id"]
                break
    if kind is None:
        tracked = sum(1 for e in finished
                      if e["review_folder"]["present"] and e["review_folder"]["tracked_files"] > 0)
        if not tracked:
            return "nothing to archive"
        who = "1 finished work item has" if tracked == 1 else f"{tracked} finished work items have"
        return (f"nothing to archive: {who} tracked review files; the script archives and "
                "removes only untracked folders")
    needed = ARCHIVE_FROM if kind == "archive" else REMOVE_FROM
    key = release_key(version)
    if key is None or key < needed:
        return (f"this Workflow release has no `{kind}` command; "
                f"{PROGRAM} update {shlex.quote(str(target))}")
    text = _run_script(kind, item)
    if kind == "archive":
        text += " (run it without `--apply` first for a dry run)"
    return text


def render(report: dict, version, target: Path) -> list[str]:
    finished = report["finished"]
    totals = report["totals"]
    unknown = [e for e in finished if not e["archive"]["readable"]]
    archived = [e for e in finished if e["archive"]["present"] and e["archive"]["readable"]]
    removing = report.get("removing")
    failed = [e for e in report["not_finished"] if e["reason"].startswith("query_failed:")]
    errors = report["read_errors"]
    incomplete = (not report["complete"]) or bool(failed)

    lines = []
    if incomplete:
        lines.append("retention: INCOMPLETE (read-only); the numbers below are lower bounds")
        if errors:
            paths = [f"{e['path']} ({e['error']})" for e in errors]
            lines.append(f"  could not read: {_listed(paths)}")
        elif not report["complete"]:
            lines.append("  the script reports an incomplete read")
        if failed:
            tried = [f"{e['work_item_id']} ({e['reason'].split(':', 1)[1]})" for e in failed]
            lines.append(f"  not checked against the forge: {_listed(tried)}")
    elif totals["finished"] == 0:
        recent = len(report["kept_recent"])
        beyond = f" beyond the {recent} most recent" if recent else ""
        lines.append(f"retention (read-only; the Workflow script found no finished work "
                     f"item{beyond}):")
    else:
        lines.append("retention (read-only; the Workflow script made one forge query per "
                     "finished item):")
    lines.append(f"  repository {report['repository']}, archive directory "
                 f"{report['archive_dir']}, time to live {report['ttl_days']} days")
    unknown_text = f" ({len(unknown)} unknown)" if unknown else ""
    lines.append(f"  finished work items: {totals['finished']} (review folders "
                 f"{_size(totals['finished_folder_bytes'])}), kept as the most recent: "
                 f"{len(report['kept_recent'])}")
    lines.append(f"  with an archive: {len(archived)} of {totals['finished']}{unknown_text}; "
                 f"archive store: {_count(totals['archives'], 'archive')}, {totals['prunable']} "
                 f"prunable (older than {report['ttl_days']} days)")
    if totals["prunable"]:
        key = release_key(version)
        if key is not None and key >= PRUNE_FROM:
            lines.append("  prunable archives: python3 -I scripts/workflow_retention.py prune ID "
                         "--apply removes one (run `report` to list them)")
        else:
            lines.append("  prunable archives: this Workflow release has no prune command: "
                         f"{PROGRAM} update {shlex.quote(str(target))}")
    if removing is None:
        lines.append("  interrupted removals: not reported by this Workflow release")
    else:
        lines.append(f"  interrupted removals: {_listed(removing) if removing else 'none'}")
    step = STEP_INCOMPLETE if incomplete else next_step(report, version, target)
    lines.append(f"  next: {step}")
    return lines


def section(target: Path, version, outcome: Outcome | None = None) -> list[str]:
    """The lines to print under `--retention` for a managed repository. A caller
    that already ran the script passes its `outcome`, so it runs once."""
    if outcome is None:
        outcome = fetch(target)
    if outcome.report is None:
        return render_note(outcome.refusal)
    try:
        return render(outcome.report, version, target)
    except Exception as exc:  # one boundary: no report may change an exit code
        return render_note(NotAvailable(
            f"the script's report is malformed: {type(exc).__name__}", STEP_RUN_DIRECTLY))
