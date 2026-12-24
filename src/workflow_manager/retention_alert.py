"""The retention alert of `verify` and `doctor`.

For a policy that is adopted with mode `notify` or `both`, the thresholds it sets
are evaluated against the retention report the Manager already measures
(`checked_fetch`) and a `retention alert:` block is printed when one is
reached. Nothing is sent, nothing is cleaned, and no exit code changes: the
steps the block names are for the owner to run.

`evaluate` is pure. `alert_lines` is the one gate: it reads the policy first
(locally) and starts nothing, and never asks about the script, unless the
policy is alerting. The script that runs is the release's own copy, and only when the
repository's is the same (`release_script`); one boundary turns any exception into a `not evaluated` line.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import install, retention, retention_policy
from .installation import Installation

REACHED, WITHIN, UNKNOWN = "reached", "within", "unknown"
SCRIPT_OK, SCRIPT_MODIFIED, SCRIPT_UNCHECKED = "ok", "modified", "unchecked"
SCRIPT_NO_RELEASE = "no_release"
ALERT_MODES = ("notify", "both")

CAUSE_INCOMPLETE = "the retention report is incomplete (the numbers are lower bounds)"
CAUSE_MODIFIED = "the installed scripts/workflow_retention.py does not match the release"
CAUSE_UNCHECKED = "the installed release cannot be checked"
CAUSE_NO_RELEASE = "the installation record names no release"
STEP_UNCHECKED = ("run the command again with the network, or with "
                  "WORKFLOW_MANAGER_RELEASE_SOURCE set to a mirror")


@dataclass(frozen=True)
class Result:
    key: str            # a retention_policy.THRESHOLDS key
    status: str         # REACHED, WITHIN or UNKNOWN
    value: int | None   # the measured number (bytes for finished_folder_mib); None without a report
    limit: int          # the policy's number (MiB for finished_folder_mib)
    lower_bound: bool   # the report was incomplete
    unknown_age: int = 0  # finished_max_age_days only: examined items with no usable age


def alerting(state) -> bool:
    return state.state == retention_policy.ADOPTED and state.mode in ALERT_MODES


def incomplete(report: dict) -> bool:
    failed = any(e["reason"].startswith("query_failed:") for e in report["not_finished"])
    return (not report["complete"]) or bool(report["read_errors"]) or failed


AGE_KEY = "finished_max_age_days"
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
DAY = 86400
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")  # the engine's pattern, applied with fullmatch
RESERVED_IDS = ("runtime", "archive")


def _moment(value) -> datetime | None:
    """A report timestamp as a UTC moment, or None when it is not of the exact
    form `YYYY-MM-DDTHH:MM:SSZ` naming a date and time that exist."""
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def aged(report: dict, days: int) -> tuple[list[str], int]:
    """`(old, unknown)` for the age threshold. The entries examined are those of
    `finished` with a review folder present whose id is not in `kept_recent` (the
    3 newest are never counted). An entry is old when the report's own
    `generated_at` minus its `last_transition` is strictly more than `days` days;
    one whose `last_transition` is not usable is never old and is counted in
    `unknown`, and when `generated_at` is not usable every examined entry is.
    `old` holds entry ids in report order."""
    newest = {e["work_item_id"] for e in report.get("kept_recent", [])}
    examined = [e for e in report["finished"]
                if e["review_folder"]["present"] and e["work_item_id"] not in newest]
    now = _moment(report.get("generated_at"))
    old, unknown = [], 0
    for entry in examined:
        then = _moment(entry.get("last_transition"))
        if now is None or then is None:
            unknown += 1
        elif (now - then).total_seconds() > days * DAY:
            old.append(entry["work_item_id"])
    return old, unknown


def plannable_id(identifier: str) -> bool:
    """Whether the engine accepts the id; the alert's step and the cleanup's plan
    share this one rule, so they cannot disagree on it."""
    return _ID.fullmatch(identifier) is not None and identifier not in RESERVED_IDS


def _measured(key: str, report: dict) -> int:
    totals = report["totals"]
    if key == "finished_items":
        return sum(1 for e in report["finished"] if e["review_folder"]["present"])
    if key == "finished_folder_mib":
        return totals["finished_folder_bytes"]
    if key == "archives":
        return totals["archives"]
    return totals["prunable"]


def evaluate(state, report) -> list[Result]:
    """One `Result` per threshold the adopted policy sets, in THRESHOLDS order;
    `[]` unless `alerting(state)`. An incomplete report gives lower bounds: at or
    above the limit is still reached, below it is unknown, never within."""
    if not alerting(state):
        return []
    thresholds = state.policy.get("thresholds", {})
    lower_bound = report is None or incomplete(report)
    results = []
    for key in retention_policy.THRESHOLDS:
        if key not in thresholds:
            continue
        limit = thresholds[key]
        if report is None:
            results.append(Result(key, UNKNOWN, None, limit, True))
            continue
        unknown_age = 0
        if key == AGE_KEY:  # a count of old items, reached at one; the limit is a duration
            old, unknown_age = aged(report, limit)
            value, bound = len(old), 1
        else:
            value = _measured(key, report)
            bound = limit * 2**20 if key == "finished_folder_mib" else limit
        if value >= bound:
            status = REACHED
        else:
            status = UNKNOWN if lower_bound else WITHIN
        results.append(Result(key, status, value, limit, lower_bound, unknown_age))
    return results


# ---------------------------------------------------------------------------
# Is the installed script the release's?
# ---------------------------------------------------------------------------

def script_state(target: Path, release, script: Path = retention.SCRIPT) -> str:
    """`SCRIPT_OK` only when the release's manifest lists the script, the
    installation record lists it as managed and `install.drift` reports nothing
    for it. A release with no script and no such file in the tree is `SCRIPT_OK`
    too (`retention.fetch` then says there is no script); a file there is not."""
    path = script.as_posix()
    target = Path(target)
    installation = Installation.read(target)
    in_manifest = any(a.target_path == path for a in release.installable(installation.profile))
    listed = path in installation.managed
    present = os.path.lexists(target / script)
    if not in_manifest and not listed and not present:
        return SCRIPT_OK
    if not (in_manifest and listed):
        return SCRIPT_MODIFIED
    if any(d.path == path for d in install.drift(target, release)):
        return SCRIPT_MODIFIED
    return SCRIPT_OK


def _refusal(flag: str, target: Path) -> tuple[str, str] | None:
    """The `(cause, step)` of a script state that keeps the script from running."""
    quoted = shlex.quote(str(target))
    if flag == SCRIPT_NO_RELEASE:
        return (CAUSE_NO_RELEASE, f"{retention.PROGRAM} --release-version X.Y.Z update {quoted} "
                                  f"({retention.PROGRAM} releases lists them)")
    if flag == SCRIPT_UNCHECKED:
        return CAUSE_UNCHECKED, STEP_UNCHECKED
    if flag != SCRIPT_OK:
        return CAUSE_MODIFIED, f"{retention.PROGRAM} update {quoted} --force"
    return None


class ScriptRefused(Exception):
    """No script may run for this repository: the cause and the one step to take."""

    def __init__(self, cause: str, step: str):
        super().__init__(cause)
        self.cause, self.step = cause, step


@contextlib.contextmanager
def release_script(target: Path, installed, release_of):
    """The installed release's own copy of the retention script, for as long as the
    block runs, or `ScriptRefused`. It is given only when the repository's files
    are that release's (`retention.EXECUTED`).

    The script puts its own folder first on Python's search path, so whatever
    lies in the repository's `scripts/` could run in its place: no file of the
    repository is ever started. `release_of` is a zero-argument callable that gives
    the installed release as a context manager; the block must hold every run of the
    script, because the copy is gone afterwards."""
    with contextlib.ExitStack() as held:
        try:
            script = _checked_copy(Path(target), installed, release_of, held)
        except ScriptRefused:
            raise
        except Exception:  # noqa: BLE001 - what cannot be checked does not run
            raise ScriptRefused(*_refusal(SCRIPT_UNCHECKED, target)) from None
        yield script


def _checked_copy(target: Path, installed, release_of, held) -> Path:
    if not os.path.lexists(target / retention.SCRIPT):
        note = retention.no_script_note(target)
        raise ScriptRefused(note.cause, note.step)
    for path in (retention.SCRIPT.parent, *retention.EXECUTED):
        if (target / path).is_symlink():
            raise ScriptRefused(f"{path.as_posix()} is a link, not the release's own",
                                "put the release's file or folder in its place, then run the "
                                "command again")
    if installed is None:
        raise ScriptRefused(*_refusal(SCRIPT_NO_RELEASE, target))
    release = held.enter_context(release_of())
    for path in retention.EXECUTED:
        if script_state(target, release, path) != SCRIPT_OK:
            cause, step = _refusal(SCRIPT_MODIFIED, target)
            raise ScriptRefused(cause.replace(retention.SCRIPT.as_posix(), path.as_posix()), step)
    location = next(a.location for a in release.artifacts
                    if a.target_path == retention.SCRIPT.as_posix())
    return (release.root / location).resolve()


def checked_fetch(target: Path, open_script) -> retention.Outcome:
    """The report, from the script `open_script()` gives (`release_script`)."""
    try:
        with open_script() as script:
            return retention.fetch(target, script)
    except ScriptRefused as refused:
        return retention.Outcome(refusal=retention.NotAvailable(refused.cause, refused.step))


# ---------------------------------------------------------------------------
# What is printed
# ---------------------------------------------------------------------------

def _not_evaluated(cause: str, step: str) -> list[str]:
    return [f"retention alert: not evaluated: {cause}", f"  next: {step}"]


def _prune_step(version, target: Path) -> str:
    key = retention.release_key(version)
    if key is None or key < retention.PRUNE_FROM:
        return (f"this Workflow release has no `prune` command; "
                f"{retention.PROGRAM} update {shlex.quote(str(target))}")
    return ("in the repository, run `python3 -I scripts/workflow_retention.py report` to list "
            "the prunable archives, then `python3 -I scripts/workflow_retention.py prune ID "
            "--apply` for each")


def _age_step(report: dict, days: int, version, target: Path) -> str:
    """The step for the age threshold: the oldest old item (the 3 newest never
    count) with a plannable id for which the script has a command, as the cleanup
    plan's first item would be. An item `retention.next_step` names no command for
    (tracked, unreadable archive, in `removing`) is passed over; when none is left
    the answer is `nothing to archive`, never a young item."""
    old, _ = aged(report, days)
    candidates = [e for e in reversed(report["finished"])
                  if e["work_item_id"] in old and plannable_id(e["work_item_id"])]
    for entry in candidates:
        step = retention.next_step({**report, "finished": [entry]}, version, target)
        if not step.startswith("nothing to archive"):
            return step
    return retention.next_step({**report, "finished": candidates}, version, target)


def _step(result: Result, report: dict, version, target: Path) -> str:
    if result.key == AGE_KEY:
        return _age_step(report, result.limit, version, target)
    if result.key in ("finished_items", "finished_folder_mib"):
        return retention.next_step(report, version, target)
    if result.key == "prunable_archives" or report["totals"]["prunable"] > 0:
        return _prune_step(version, target)
    observed = ("no prunable archive was observed (the report is incomplete)"
                if incomplete(report) else "none can be pruned")
    return (f"no archive is past the time to live yet, so {observed}: raise "
            "thresholds.archives in the policy if the store is meant to be this large, "
            f"then adopt it again ({retention_policy.adopt_command(target)})")


def _shown(result: Result) -> tuple[str, str]:
    """The measured number and the limit, as printed."""
    if result.key == AGE_KEY:
        prefix = "at least " if result.lower_bound else ""
        return f"{prefix}{result.value} items", f"{result.limit} days"
    mib = result.key == "finished_folder_mib"
    value = result.value // 2**20 if mib else result.value
    unit = " MiB" if mib else ""
    prefix = "at least " if result.lower_bound else ""
    return f"{prefix}{value}{unit}", f"{result.limit}{unit}"


def render(state, results: list[Result], report: dict, version, target: Path) -> list[str]:
    reached = [r for r in results if r.status == REACHED]
    unknown = [r for r in results if r.status == UNKNOWN]
    if not reached:
        if unknown:
            return _not_evaluated(CAUSE_INCOMPLETE, retention.STEP_INCOMPLETE)
        return []
    lines = [f"retention alert: {len(reached)} of {len(results)} thresholds reached "
             f"(mode {state.mode}, policy {state.digest[:retention_policy.DIGEST_SHOWN]})"]
    for result in results:
        if result.status == WITHIN:
            continue
        text = "reached" if result.status == REACHED else "not known (the report is incomplete)"
        if result.key == AGE_KEY:
            label = f"finished older than {result.limit} days"
            if result.status != REACHED:
                lines.append(f"  {label}: {text}")
                continue
            value = _shown(result)[0]
            if result.unknown_age:
                value += (f", {result.unknown_age} more with no usable last transition "
                          "(not counted)")
            lines.append(f"  {label}: {value}: {text}")
            continue
        label = retention_policy.THRESHOLDS[result.key][1]
        value, limit = _shown(result)
        lines.append(f"  {label}: {value}, limit {limit}: {text}")
    steps = []
    for result in reached:
        step = _step(result, report, version, target)
        if step not in steps:
            steps.append(step)
    if incomplete(report) and retention.STEP_INCOMPLETE not in steps:
        steps.append(retention.STEP_INCOMPLETE)
    lines.append(f"  next: {'; '.join(steps)}")
    return lines


@dataclass(frozen=True)
class Assessment:
    """What the alert decided: the policy state, why nothing was evaluated
    (`(cause, step)`, else `None`), the results and the report they came from.
    An unalerting policy has neither a cause nor results."""
    state: retention_policy.PolicyState
    not_evaluated: tuple[str, str] | None = None
    results: tuple = ()
    report: dict | None = None


def assess(target: Path, script_state, outcome) -> Assessment:
    """The one assessment the text and the JSON alert both render: the policy
    gate (read locally; nothing is started unless `alerting`), the script check,
    the fetch, `evaluate`, and one exception boundary. `script_state` is a
    zero-argument callable, called only for an alerting policy. `outcome` is a
    report the caller already fetched, or a callable that fetches it."""
    state = retention_policy.load(target)
    if not alerting(state):
        return Assessment(state)
    try:
        refusal = _refusal(script_state(), target)
        if refusal is not None:
            return Assessment(state, refusal)
        if callable(outcome):
            outcome = outcome()
        if outcome.report is None:
            return Assessment(state, (outcome.refusal.cause, outcome.refusal.step))
        return Assessment(state, None, tuple(evaluate(state, outcome.report)), outcome.report)
    except Exception as exc:  # one boundary: the alert never changes an exit code
        return Assessment(state, (type(exc).__name__, retention.STEP_RUN_DIRECTLY))


def alert_lines(target: Path, version, script_state, outcome) -> list[str]:
    """The alert's lines (none unless the policy is adopted with mode `notify` or
    `both`, and then none when every threshold is within)."""
    found = assess(target, script_state, outcome)
    if not alerting(found.state):
        return []
    if found.not_evaluated is not None:
        return _not_evaluated(*found.not_evaluated)
    try:
        return render(found.state, list(found.results), found.report, version, target)
    except Exception as exc:  # the same boundary: an exception is a `not evaluated` line
        return _not_evaluated(type(exc).__name__, retention.STEP_RUN_DIRECTLY)
