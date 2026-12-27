"""Command-line entry point.

    workflow-manager status    <target> [--retention]
    workflow-manager bootstrap <target> [--profile full|runtime] [--force]
    workflow-manager update    <target> [--profile ...] [--force] [--dry-run]
    workflow-manager doctor    <target> [--retention]
    workflow-manager verify    <target>
    workflow-manager adopt-retention-policy <target> [--confirm TEXT]
    workflow-manager retention-cleanup <target> [--confirm TEXT]
    workflow-manager uninstall <target>
    workflow-manager releases
    workflow-manager package build <release-dir> --out <dir>
    workflow-manager package verify <archive> [--sha256 H]
    workflow-manager --version

Releases are published packages fetched through a verified cache
(`--release-source`, `--release-cache`). The Manager's `published_releases.json`
pins the releases it shipped with; a release published later is found by
listing the source and verified by its own `SHA256SUMS` and manifest digest
(`--pinned-only` turns that off). `--release-dir` installs an unpackaged
release directory instead. `--release-version` picks the release.
Without it, the two commands that *change* which release a repository is on
-- `bootstrap` and `update` -- mean the newest published release, and the two
that *report on* an installation -- `status` and `verify` -- mean the release
the target says it has, so they never quietly grade a repository against
something it was never installed from.

`doctor` and `update --dry-run` read a repository and report what an update
would do and which Workflow guarantees it would cross; they never write the
repository (they write the release cache and one temporary snapshot, both
outside it). `doctor` measures against the newest pinned release, or
`--release-version`.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from importlib import metadata
from pathlib import Path

from . import advice, retention, retention_alert, retention_alert_json, retention_cleanup
from . import retention_policy, retention_run, retention_unattended
from . import source as release_source
from .child_env import git_start
from .compatibility import (
    ContainmentError,
    MALFORMED_BLOCK,
    NEWER_BLOCK,
    UNREADABLE,
    explicit_latest,
    has_builtin_data,
    is_comparable,
    Destinations,
    data_files,
    data_findings,
    holds_data,
    missing_templates,
    plan_destinations,
    read_repository,
    recorded_release,
    read_work_items,
    render_report,
    render_work_in_flight,
    build_report,
)
from .install import (
    AlreadyManagedError,
    CollisionError,
    DriftError,
    InstallError,
    NotManagedError,
    bootstrap,
    plan_update,
    record_head,
    status,
    uninstall,
    update,
    verify,
)
from .installation import CorruptInstallationError, Installation, is_managed, not_managed_text
from .coverage import gather_metadata
from .package import build_package, extract_package, file_sha256
from .release import (
    INSTALL_PROFILE_FULL,
    INSTALL_PROFILES,
    Release,
    ReleaseIntegrityError,
    _version_key,
    manager_version_ok,
    parse_manifest_manager,
)
from .source import (
    AVAILABILITY_KINDS,
    Chooser,
    Deadline,
    DiscoveryFailure,
    ReleaseCache,
    ReleaseFloorError,
    ReleaseIncompatibleError,
    ReleaseNotPublishedError,
    ReleaseSource,
    ReleaseUnavailableError,
    cache_root,
    incompatible,
    is_strict_version,
    local_release,
    not_a_version,
    pinned_only,
    reset_logged_once,
)

MANAGER_ROOT = Path(__file__).resolve().parent.parent.parent

DISTRIBUTION_NAME = "workflow-manager"
#: Only strict `vX.Y.Z` tags name a release (`tools/release/release.py`'s `TAG_RE`).
_STRICT_TAG_RE = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_GIT_TIMEOUT_SECONDS = 10


def _installed_version() -> str | None:
    try:
        return metadata.version(DISTRIBUTION_NAME)
    except metadata.PackageNotFoundError:
        return None


def _git(root: Path, *args: str) -> str | None:
    """`git -C root ...`'s stripped stdout, or None on any failure: `--version`
    is never an error, so every Git problem falls through to the next line."""
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                              timeout=_GIT_TIMEOUT_SECONDS, **git_start(root))
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _is_work_tree_top(root: Path) -> bool:
    """True only when `root` is itself the top of a Git work tree. A wheel
    installed into a `.venv` inside some *other* repository resolves
    MANAGER_ROOT below that repository's top, whose tags are not ours."""
    top = _git(root, "rev-parse", "--show-toplevel")
    if not top:
        return False
    try:
        return Path(top).resolve() == Path(root).resolve()
    except OSError:
        return False


def _exact_release_tag(root: Path) -> str | None:
    """The highest strict tag on HEAD, when the tracked tree is clean."""
    tags = _git(root, "tag", "--points-at", "HEAD", "--list", "v[0-9]*")
    if tags is None:
        return None
    strict = [t for t in tags.splitlines() if _STRICT_TAG_RE.match(t)]
    if not strict:
        return None
    if _git(root, "status", "--porcelain", "--untracked-files=no") != "":
        return None
    return max(strict, key=lambda t: tuple(int(n) for n in _STRICT_TAG_RE.match(t).groups()))


def version_text(root: Path = MANAGER_ROOT, installed_version=_installed_version) -> str:
    """`--version`'s output (`D-Version-Report`), the first that applies:

    1. the installed distribution's metadata version, when it is a release
       version (not `.dev`, not missing);
    2. a clean checkout whose HEAD is a strict release tag is that release;
    3. a development build, described by `git describe` when `root` is the
       top of a Git work tree.
    """
    version = installed_version()
    if version and ".dev" not in version:
        return f"{DISTRIBUTION_NAME} {version}"
    if not _is_work_tree_top(root):
        return f"{DISTRIBUTION_NAME} development build"
    tag = _exact_release_tag(root)
    if tag is not None:
        return f"{DISTRIBUTION_NAME} {tag[1:]} (checkout at {tag})"
    described = _git(root, "describe", "--tags", "--always", "--dirty")
    if described:
        return f"{DISTRIBUTION_NAME} development build ({described})"
    return f"{DISTRIBUTION_NAME} development build"


class _VersionAction(argparse.Action):
    """`action="version"`, computed only when asked for: no Git call runs on
    an ordinary command."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS,
                 help="print the Manager's own version and exit"):
        super().__init__(option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        print(version_text())
        parser.exit()


# ---------------------------------------------------------------------------
# Resolving a release (`D-CLI`)
# ---------------------------------------------------------------------------

#: The errors that mean "no usable release": exit 1, with actionable text.
RELEASE_ERRORS = (ReleaseNotPublishedError, ReleaseUnavailableError, ReleaseIntegrityError,
                  ReleaseFloorError, ReleaseIncompatibleError)

MANAGER_ROOT_DEPRECATION = (
    "workflow-manager: --manager-root is deprecated and will be removed in a later release. "
    "Published releases need no option; use --release-dir <dir> for an unpackaged release."
)


def _pins():
    """The pin file, read at call time (tests point `source.PINS_PATH` elsewhere)."""
    return release_source.load_pins(release_source.PINS_PATH)


def _discovering(args) -> bool:
    """Whether a release with no pin may be installed (`--pinned-only` says not)."""
    return not pinned_only(getattr(args, "pinned_only", False))


def _cache(args, pins, admit=None) -> ReleaseCache:
    return ReleaseCache(cache_root(args.release_cache),
                        ReleaseSource.select(args.release_source), pins,
                        discover=_discovering(args), admit=admit)


def _checkout_releases(checkout: Path) -> dict[str, Path]:
    """`<checkout>/distribution/workflow/<v>/` for every `v` present -- the
    deprecated `--manager-root` alias's layout, a plain path join."""
    base = Path(checkout) / "distribution" / "workflow"
    if not base.is_dir():
        return {}
    return {p.name: p for p in sorted(base.iterdir(), key=lambda p: _version_key(p.name))
            if (p / "manifest.json").is_file()}


def _alias_releases(args) -> dict[str, Path]:
    """The `--manager-root` alias's checkout releases; none without the alias."""
    return {} if args.manager_root is None else _checkout_releases(args.manager_root)


def _default_version(args, pins) -> str:
    """The newest pinned version, else the newest alias checkout version."""
    versions = pins.versions() or list(_alias_releases(args))
    if not versions:
        raise ReleaseNotPublishedError(
            "no Workflow release is published: this Manager pins none", kind="none-pinned")
    return versions[-1]


def _resolve(args, version: str | None, destinations: Destinations | None = None,
             admit=None):
    """The release `version` (default: the newest) as a verified private
    snapshot. Precedence: `--release-dir`, the `--manager-root` alias when its
    checkout holds the version, then the pins through the cache, which refuse
    an unpinned version.

    `destinations` is the read-only commands' (`doctor`, `update --dry-run`):
    the validated snapshot parent and the no-follow lock leaf, threaded down so
    no hop falls back to the default temporary directory. `admit` is the
    cache's check of a fetched release before it is stored (`ReleaseCache`)."""
    pins = _pins()
    parent = destinations.snapshot_parent if destinations else None
    if args.release_dir is not None:
        release = local_release(args.release_dir, version, pins, parent)
        args.resolved_release_dir_version = release.version
        return release
    if version is None:
        version = _default_version(args, pins)
    candidates = _alias_releases(args)
    if version in candidates:
        return local_release(candidates[version], version, pins, parent)
    return _cache(args, pins, admit).resolve(version, snapshot_parent=parent,
                                             read_only=destinations is not None)


def _needs_newer_manager(release) -> str | None:
    """The `min_manager_version` of `release` when this Manager is older than it
    (3.4), else None. A release whose data is built in ignores its block. A bad
    block is `ReleaseIntegrityError(kind="manifest-shape")`."""
    if has_builtin_data(release.version):
        return None
    block = release.manager
    minimum = block.min_manager_version if block is not None else None
    return None if manager_version_ok(minimum, _installed_version()) else minimum


def _close(release) -> None:
    close = getattr(release, "close", None)
    if close is not None:
        close()


def _require_compatible(release):
    """`release`, or `ReleaseIncompatibleError` (the release is closed first)
    when it needs a newer Manager: an explicit choice is refused (3.4). A bad
    `manager` block is `ReleaseIntegrityError`, naming the release."""
    try:
        needs = _needs_newer_manager(release)
    except ReleaseIntegrityError as exc:
        _close(release)
        exc.version = getattr(exc, "version", None) or release.version
        raise
    if needs is not None:
        _close(release)
        raise incompatible(release.version, needs, _installed_version())
    return release


def _resolve_compatible(args, version: str | None, destinations: Destinations | None = None):
    """`_resolve` for a command that refuses a release needing a newer Manager
    or carrying a bad `manager` block: the same check runs on a fetched
    release before the cache stores it, so a refusal leaves the cache as it was."""
    return _require_compatible(_resolve(args, version, destinations, admit=_require_compatible))


def _note_incompatible(error: ReleaseIncompatibleError) -> None:
    print(f"workflow-manager: {error}; to install it, upgrade the Manager first "
          f"({advice.page(*advice.PAGE_UPDATE_MANAGER)})", file=sys.stderr)


def _note_release_needs(release) -> None:
    """`status` and `verify` only read, so a release that needs a newer Manager
    is a note, never a refusal (3.4)."""
    try:
        needs = _needs_newer_manager(release)
    except ReleaseIntegrityError:
        return
    if needs is not None:
        print(f"workflow-manager: note: {incompatible(release.version, needs, _installed_version())}",
              file=sys.stderr)


def _refuse_unparseable_record(installed) -> None:
    """Refuse an installation record whose `workflow_version` is not one `X.Y.Z`
    (`not-a-version`, origin `record`): a damaged record is never a floor of none,
    and never a name that reaches the cache."""
    if not is_strict_version(installed):
        raise not_a_version(installed, origin="record")


_UNREAD = object()


def _record_version(args):
    """The managed target's recorded version as the record names it (any value,
    `None` for a `null`), or `_UNREAD` when the target is not managed or its record
    cannot be read (the command reports that itself)."""
    target = getattr(args, "target", None)
    if target is None or not is_managed(target):
        return _UNREAD
    try:
        return Installation.read(target).workflow_version
    except Exception:  # noqa: BLE001 -- the command itself reports a damaged record
        return _UNREAD


def _floor(args) -> str | None:
    """The installed release, a floor for a bare `update` (3.2): the record's
    version when it is one parseable `X.Y.Z`; a record that reads and names
    anything else, `null` included, is refused (`not-a-version`)."""
    version = _record_version(args)
    if version is _UNREAD:
        return None
    _refuse_unparseable_record(version)
    return version


def _floor_error(installed: str, chooser: Chooser, blocked: list[str]) -> ReleaseFloorError:
    if blocked:
        kind, reason = "archive", f"the archive of {blocked[0]} could not be fetched"
    elif not chooser.cache.discover:
        newest = chooser.cache.pins.versions()[-1:]
        kind = "pinned-only"
        reason = ("--pinned-only offers only the releases this Manager pins, and the newest "
                  f"of them is {newest[0] if newest else 'none'}")
    elif chooser.offline is not None:
        kind, reason = "offline", "could not look for newer releases (offline)"
    else:
        kind, reason = "none-at-floor", "the release source offers no release at or above it"
    return ReleaseFloorError(
        f"no usable release at or above the installed Workflow {installed}: {reason}",
        kind=kind, installed=installed, version=blocked[0] if blocked else None)


def _choose_and_resolve(args, *, floor: str | None = None, installed: str | None = None,
                        readonly: bool = False):
    """Choose the newest usable release and acquire it, `(release, destinations)`.

    Candidates are walked newest first (`source.Chooser`). For each, the
    read-only commands plan their destinations on that candidate's cache leaves
    (the containment checks are redone whenever the chosen version changes),
    then the package is fetched and verified. An *availability* failure skips
    the candidate with one stderr line; an integrity failure refuses (3.2)."""
    pins = _pins()
    chooser = Chooser(_cache(args, pins), local=_alias_releases(args), floor=floor)
    first_error, blocked, skipped_for_manager = None, [], []
    for version in chooser.candidates():
        destinations = None
        if readonly:
            leaves = [version] + ([installed] if installed and isinstance(installed, str) else [])
            destinations = plan_destinations(args, os.environ, args.target, leaves)
        try:
            try:
                release = _resolve_compatible(args, version, destinations)
            except ReleaseIncompatibleError as exc:
                skipped_for_manager.append(exc)
                continue
            if skipped_for_manager:
                _note_incompatible(skipped_for_manager[0])
            return release, destinations
        except ReleaseUnavailableError as exc:
            if exc.kind not in AVAILABILITY_KINDS:
                raise
            first_error = first_error or exc
            blocked.append(version)
            print(f"workflow-manager: could not fetch release {version}: {exc}; "
                  f"trying an older one", file=sys.stderr)
    if skipped_for_manager:
        newest = skipped_for_manager[0]
        if floor is not None:
            raise ReleaseFloorError(
                f"no usable release at or above the installed Workflow {floor}: {newest}",
                kind="manager", installed=floor, version=newest.version, needs=newest.needs)
        raise newest
    if chooser.cut_by_floor and floor is not None:
        raise _floor_error(floor, chooser, blocked)
    if first_error is not None:
        raise first_error
    raise ReleaseNotPublishedError(
        "no Workflow release is published: this Manager pins none", kind="none-pinned")


def _release(args):
    """What `bootstrap` and `update` install: the version named, else the newest
    usable release. A bare `update` never goes below the installed one."""
    if args.release_version is not None or args.release_dir is not None:
        return _resolve_compatible(args, args.release_version)
    floor = _floor(args) if args.command == "update" else None
    return _choose_and_resolve(args, floor=floor)[0]


def _release_for_target(args):
    """The release a *report* about `args.target` should be measured against.

    An installed repository is graded against the release it records, not
    against whatever happens to be newest -- otherwise every target would look
    broken the moment a new release was published.
    """
    if args.release_version is not None:
        return _resolve(args, args.release_version)
    if not is_managed(args.target):
        return None
    installed = Installation.read(args.target).workflow_version
    if args.release_dir is None:    # a named release directory is the release asked for
        _refuse_unparseable_record(installed)
    return _resolve(args, installed)


def _describe_source(record: dict | None) -> str:
    if record is None:
        return "not recorded"
    if record.get("kind") == "local":
        return "(local, unpublished)"
    described = (f"package {record.get('archive')} from {record.get('repository')} "
                 f"(sha256 {record.get('sha256')})")
    if record.get("trust") == "discovered":
        described += f" (discovered from {record.get('from')}; no pin, verified by its SHA256SUMS)"
    return described


def _print_record(target: Path) -> None:
    """What `status` knows about a managed target without its release."""
    installation = Installation.read(target)
    print(record_head(installation.workflow_version, installation.profile))
    print(f"  source: {_describe_source(installation.source)}")
    print(f"  installed at {installation.installed_at}, updated at {installation.updated_at}")


def _context(args, *, with_data: bool = False) -> advice.Context:
    """The facts a `next:` line needs that the error and `args` do not hold.

    The installed version and source come from the record, best effort. The
    Workflow data facts are cheap `lexists()` checks, except the full findings
    list (it costs Git), which is computed only when `with_data` and the target
    holds Workflow data."""
    target = getattr(args, "target", None)
    try:
        cache = str(cache_root(getattr(args, "release_cache", None)))
    except RuntimeError:    # no home directory: the cache path is only named in a step
        cache = None
    base = dict(args=args, release_dir_version=getattr(args, "resolved_release_dir_version", None),
                cache_dir=cache)
    if target is None:
        return advice.Context(**base)
    installed, local, recorded = None, False, False
    try:
        if is_managed(target):
            record = Installation.read(target)
            installed = record.workflow_version
            recorded = True
            local = bool(record.source) and record.source.get("kind") == "local"
    except Exception:  # noqa: BLE001 -- best effort: a damaged record is the error itself
        pass
    holds, missing = holds_data(target), missing_templates(target)
    findings, files = (), ()
    if with_data and holds:
        findings = data_findings(target)
        files = data_files(target, missing, findings)
    return advice.Context(installed_version=installed, installed_recorded=recorded,
                          installed_local=local, holds_data=holds,
                          missing_templates=missing, data_findings=findings, data_files=files,
                          **base)


def cmd_releases(args) -> int:
    pins = _pins()
    cache = ReleaseCache(cache_root(args.release_cache), None, pins)
    for version in pins.versions():
        pin = pins.get(version)
        state = "cached" if cache.cached(version) else "not cached"
        print(f"{version}  {pin.archive}  sha256 {pin.sha256}  [{state}]")
    candidates = _alias_releases(args)
    for version in candidates:
        if pins.get(version) is not None:
            continue
        release = Release(candidates[version])
        print(f"{release.version}  (--manager-root, unpublished)  from {release.upstream['tag']} "
              f"({release.upstream['commit'][:12]})  "
              f"[{release.provenance['origin']}]  "
              f"{len(release.installable(INSTALL_PROFILE_FULL))} files")
    discovered = _discovered_releases(args, pins, cache)
    if not pins.versions() and not candidates and not discovered:
        print("workflow-manager: no Workflow release is published",
              file=sys.stderr)
    return 0


def _discovered_releases(args, pins, cache) -> int:
    """Print the published releases this Manager has no pin for, when it may
    install them: the source's listing, each candidate inspected (3.2). A
    failure is one stderr line; the pinned lines above stand on their own."""
    if not _discovering(args) or args.release_dir is not None:
        return 0
    cache = ReleaseCache(cache.root, ReleaseSource.select(args.release_source), pins,
                         discover=True)
    deadline = Deadline()
    try:
        listing = cache.source.listing(pins.repository, deadline)
    except (DiscoveryFailure, ReleaseUnavailableError, OSError) as exc:
        print(f"workflow-manager: could not look for newer releases: "
              f"{getattr(exc, 'reason', None) or exc}", file=sys.stderr)
        listing = None
    versions = {v for v in cache.known_local() if pins.get(v) is None}
    if listing is not None:
        versions |= {v for v in listing.versions if pins.get(v) is None}
        for version, why in listing.rejected.items():
            if pins.get(version) is None:
                print(f"workflow-manager: skipping release {version}: {why}", file=sys.stderr)
    printed = 0
    for version in sorted(versions, key=_version_key):
        try:
            if cache.cached(version):
                pin, state = cache._local_pin(version), "cached"
            else:
                pin, state = cache.source.inspect(version, deadline).pin, "not cached"
        except (DiscoveryFailure, ReleaseUnavailableError, ReleaseIntegrityError, OSError) as exc:
            print(f"workflow-manager: could not use release {version}: "
                  f"{getattr(exc, 'reason', None) or exc}; skipping it", file=sys.stderr)
            continue
        print(f"{version}  {pin.archive}  sha256 {pin.sha256}  [discovered, {state}; "
              f"no pin: verified by {cache.identity()}]")
        printed += 1
    return printed


def _print_error(args, error, text=None) -> None:
    """The cause on stderr, then the error's `next:` line when the table has one."""
    print(text if text is not None else f"error: {error}", file=sys.stderr)
    context = _context(args, with_data=advice.needs_data(error, args))
    step = advice.next_step(error, context)
    if step is not None:
        print(f"next: {step}", file=sys.stderr)


def _print_in_flight(args) -> None:
    options, _ = advice._options(_context(args), None)
    for line in render_work_in_flight(read_work_items(args.target), str(args.target), options):
        print(line)


def _print_lines(lines) -> None:
    for line in lines:
        print(line)


def _retention_lines(target: Path, version, outcome=None) -> list[str]:
    """The retention policy block (none without a policy file or record), then the
    retention section; the block changes nothing the section or an exit code does."""
    state = retention_policy.load(target)
    return retention_policy.block(state, target) + retention.section(target, version, outcome)


def cmd_status(args) -> int:
    if not is_managed(args.target):
        # Unchanged: nothing is resolved without --release-version, and no
        # destination check or Git runs (3.5a, 3.6).
        release = _release_for_target(args)
        with release if release is not None else nullcontext():
            result = status(args.target, release)
        print(result)
        if args.retention:
            _print_lines(retention.render_note(retention.not_managed_note(args.target)))
        print(f"next: {advice.unmanaged_status_step(_context(args, with_data=True))}")
        return 0
    # A managed target: the record and the work in flight are read first, then the
    # destinations are validated before anything is resolved, so `status` writes
    # nothing in the repository or its `.git` directory (3.5a).
    installed = Installation.read(args.target).workflow_version
    try:
        if args.release_version is None and args.release_dir is None:
            _refuse_unparseable_record(installed)
        destinations = _readonly_destinations(args, installed)
        release = _resolve(args, args.release_version or installed, destinations)
    except ContainmentError as error:
        _print_record(args.target)
        _print_in_flight(args)
        _print_error(args, error)
        return 1
    except RELEASE_ERRORS as error:
        if (isinstance(error, ReleaseNotPublishedError) and error.kind == "not-a-version"
                and error.origin == "option"):
            # A typed name that is no version: no report can be measured against it.
            raise
        _print_record(args.target)
        _print_in_flight(args)
        raise
    with release:
        result = status(args.target, release)
        _note_release_needs(release)
    print(result)
    print(f"  source: {_describe_source(Installation.read(args.target).source)}")
    _print_in_flight(args)
    if args.retention:
        _print_lines(_retention_lines(
            args.target, installed, _retention_outcome(args, installed, destinations)))
    context = _context(args, with_data=bool(result.problems))
    step = advice.problem_step(context, result.problems)
    doctor = advice.doctor_step(context)
    print(f"next: {step + '; ' + doctor if step is not None else doctor}")
    return 0 if (result.verified and not result.problems) else 1


def _note_missing_metadata(release) -> None:
    """A release after the built-in data whose `manager` block is absent or
    incomplete installs, but `doctor` will report an incomplete inspection (3.4)."""
    if has_builtin_data(release.version) or not is_comparable(release.version):
        return
    try:
        block = release.manager
    except ReleaseIntegrityError:
        return
    if block is None or block.missing_items():
        print(f"workflow-manager: note: workflow {release.version} carries no complete `manager` "
              "block, so its downgrade guarantees and notes are not assessed; `doctor` reports "
              "an incomplete inspection", file=sys.stderr)


def cmd_bootstrap(args) -> int:
    with _release(args) as release:
        installation = bootstrap(args.target, release, args.profile, force=args.force)
        _note_missing_metadata(release)
    print(f"bootstrapped workflow {installation.workflow_version} "
          f"({installation.profile}) into {args.target}")
    print(f"  {len(installation.managed)} managed files, "
          f"{len(installation.generated)} state files, "
          f"{len(installation.merged)} merged files")
    print(f"next: {advice.success_step(_context(args))}")
    return 0


def _chooses(args) -> bool:
    """Whether the command means "the newest usable release": no version, no directory."""
    return args.release_version is None and args.release_dir is None


def _readonly_destinations(args, installed: str | None) -> Destinations:
    """Decide, before anything is written, where the cache and the snapshot go
    (plan 3.6). The versions are the releases the resolver will open."""
    pins = _pins()
    versions = []
    if args.release_dir is None:
        try:
            versions.append(args.release_version or _default_version(args, pins))
        except ReleaseNotPublishedError:
            pass
    if installed and isinstance(installed, str):    # a number names no cache entry
        versions.append(installed)
    return plan_destinations(args, os.environ, args.target, versions)


_DRY_VERBS = {"removed": "would remove", "added": "would add", "updated": "would update",
              "fixed": "would fix", "created": "would create", "appended": "would append",
              "replaced": "would replace", "prepended": "would prepend"}


def _would(change: str) -> str:
    verb, _, rest = change.partition(" ")
    if verb not in _DRY_VERBS:
        raise ValueError(f"no dry-run verb for the change {change!r}; add {verb!r} to _DRY_VERBS")
    return f"{_DRY_VERBS[verb]} {rest}"


def _print_dry_run(args, plan, release) -> None:
    recorded = plan.current.workflow_version
    if recorded is None:
        current = "a record with no workflow_version"
    elif is_strict_version(recorded):
        current = f"workflow {recorded}"
    else:
        current = f"a record whose workflow_version {recorded!r} is not a version"
    print(f"would update {args.target} from {current} to "
          f"workflow {release.version}     (dry run: nothing written)")
    overwrites = set(plan.overwrites)
    for change in plan.changes:
        note = ""
        if change.split(" ", 1)[-1] in overwrites:
            note = "     (discards your local edit; --force)"
        print(f"  {_would(change)}{note}")
    if not plan.changes:
        if is_strict_version(recorded):
            print("  (no change)")
        else:
            print("  (no file changes; the installation record would be rewritten to "
                  f"workflow {release.version})")
    print("left alone:")
    for kept in plan.left_alone:
        print(f"  {kept.path}   {kept.reason}")


def _latest_filter(cache, metadata, pins, default):
    """`explicit_latest`'s `needs`: what keeps a release this Manager cannot use out
    of the explicit run's latest. A built-in release ignores its block; else the
    block the run read, else the cache's trusted manifest. A pin and the default
    version are never dropped for lack of a readable minimum, nor a manifest with
    no `manager` block; a damaged discovered entry is."""
    def needs(version):
        if has_builtin_data(version):
            return None
        if version in metadata.blocks:
            block = metadata.blocks[version]
        else:
            manifest = cache.cached_manifest(version)
            if manifest is None:
                return None if version in pins or version == default else UNREADABLE
            try:
                block = parse_manifest_manager(manifest)
            except ReleaseIntegrityError as exc:
                return NEWER_BLOCK if exc.newer_manager else MALFORMED_BLOCK
        minimum = block.min_manager_version if block is not None else None
        return None if manager_version_ok(minimum, _installed_version()) else minimum
    return needs


def _compatibility_report(args, plan, refusal, release, installed_resolved: bool):
    """The report for `release` as the target, with the facts read from `args.target`."""
    pins = _pins()
    versions = pins.versions()
    try:
        latest = _default_version(args, pins)
    except ReleaseNotPublishedError:
        latest = None
    if _chooses(args) and (latest is None or _version_key(release.version) > _version_key(latest)):
        latest = release.version
    facts = read_repository(args.target)
    context = _context(args)
    facts.options_for = lambda version: advice._options(context, version)[0]
    installed = recorded_release(facts)
    cache = _cache(args, pins)
    metadata = gather_metadata(cache, installed, release)
    latest_note = ""
    if not _chooses(args) and _discovering(args):
        # An explicit run still shows the newest release this run knows to be usable.
        known = list(versions) + list(cache.known_local()) + ([latest] if latest else [])
        latest, latest_note = explicit_latest(
            known, metadata, _latest_filter(cache, metadata, versions, latest),
            advice.page(*advice.PAGE_UPDATE_MANAGER))
    return build_report(
        facts, plan, target_version=release.version, latest_version=latest,
        pinned_versions=versions, refusal=refusal, installed_resolved=installed_resolved,
        target_arg=str(args.target), metadata=metadata, latest_note=latest_note)


def _plan_or_refusal(args, release):
    try:
        return plan_update(args.target, release, args.profile, force=args.force), None
    except (DriftError, CollisionError) as refusal:
        return None, refusal


def cmd_dry_run(args) -> int:
    """`update --dry-run`: the plan `update` would apply, printed; the same
    refusals (exit 2) as the real update, with the report printed first."""
    if not is_managed(args.target):
        raise NotManagedError(not_managed_text(args.target))
    recorded = Installation.read(args.target).workflow_version
    # A named release is the repair the real update accepts for a null or damaged
    # record, and a run that must choose refuses it (`_floor`, below): the dry run
    # decides alike. The recorded name reaches no path, cache or source: only a
    # strict `X.Y.Z` is passed on, anything else is "unknown".
    installed = recorded if is_strict_version(recorded) else None
    if _chooses(args):
        release, destinations = _choose_and_resolve(
            args, floor=_floor(args), installed=installed, readonly=True)
    else:
        destinations = _readonly_destinations(args, installed)
        release = _resolve_compatible(args, args.release_version, destinations)
    with release:
        plan, refusal = _plan_or_refusal(args, release)
        installed_resolved = _installed_resolves(args, installed, destinations)
        if plan is not None:
            _print_dry_run(args, plan, release)
            print()
        report = _compatibility_report(args, plan, refusal, release, installed_resolved)
        print(render_report(report), end="")
    if refusal is not None:
        raise refusal
    return 0


def _installed_resolves(args, installed: str, destinations: Destinations) -> bool:
    """Whether the installed release can be resolved (`not-verified` when not).

    Always through the cache: `--release-dir` and `--manager-root` are not
    consulted, so an offline run with them may add a `not-verified` note.
    """
    if not isinstance(installed, str):
        return False        # a number or a boolean names no cache entry
    try:
        _cache(args, _pins()).resolve(
            installed, snapshot_parent=destinations.snapshot_parent, read_only=True).close()
    except RELEASE_ERRORS:
        return False
    return True


def _installed_script_state(args, installed, destinations) -> str:
    """Whether the installed `scripts/workflow_retention.py` is the *installed*
    release's (never the update candidate's), resolved read-only like
    `_installed_resolves`, and checked before the resolution closes."""
    if installed is None:
        return retention_alert.SCRIPT_NO_RELEASE
    if not isinstance(installed, str):
        return retention_alert.SCRIPT_UNCHECKED
    try:
        with _cache(args, _pins()).resolve(
                installed, snapshot_parent=destinations.snapshot_parent,
                read_only=True) as installed_release:
            return retention_alert.script_state(args.target, installed_release)
    except RELEASE_ERRORS:
        return retention_alert.SCRIPT_UNCHECKED


def _installed_release(args, installed, destinations):
    """The installed release as a verified private snapshot. `--release-dir` counts
    when it holds that release: an unpublished one has no other source."""
    if not isinstance(installed, str):
        raise not_a_version(installed, origin="record")
    if getattr(args, "release_dir", None) is not None:
        try:
            return local_release(args.release_dir, installed, _pins(), destinations.snapshot_parent)
        except RELEASE_ERRORS:
            pass            # another release's directory
    return _cache(args, _pins()).resolve(
        installed, snapshot_parent=destinations.snapshot_parent, read_only=True)


def _release_script(args, installed, release_of):
    """The one way every command gets the retention script (`release_script`)."""
    return retention_alert.release_script(args.target, installed, release_of)


def _retention_outcome(args, installed, destinations) -> retention.Outcome:
    """The retention report of the installed release's own script."""
    return retention_alert.checked_fetch(args.target, lambda: _release_script(
        args, installed, lambda: _installed_release(args, installed, destinations)))


_JSON_REFUSED_OPTIONS = (("release_version", "--release-version"),
                         ("release_dir", "--release-dir"),
                         ("manager_root", "--manager-root"))


def _refuse_release_resolution(args, error) -> int:
    """Print the release-resolution refusal and its next step; exit 2."""
    print(f"error: could not resolve the target release: {error}", file=sys.stderr)
    step = advice.next_step(error, _context(args))
    if step is not None:
        print(f"next: {step}", file=sys.stderr)
    return 2


def _doctor_json(args) -> int:
    """`doctor --retention --json`: exactly the retention alert as one JSON
    document, exit 0 whenever it is printed. The release options choose a target
    release and nothing here uses one, so they are refused before anything is
    read; the compatibility report is not computed."""
    for attribute, option in _JSON_REFUSED_OPTIONS:
        if getattr(args, attribute, None) is not None:
            print(f"error: {option} cannot be used with --json: the alert reads the "
                  "installed release only", file=sys.stderr)
            return 2
    if not is_managed(args.target):
        raise NotManagedError(not_managed_text(args.target))
    installed = Installation.read(args.target).workflow_version
    try:
        _refuse_unparseable_record(installed)
        destinations = plan_destinations(args, os.environ, args.target, [installed])
    except RELEASE_ERRORS as error:
        return _refuse_release_resolution(args, error)
    print(retention_alert_json.render(retention_alert_json.document(
        args.target, installed, lambda: _installed_script_state(args, installed, destinations),
        lambda: _retention_outcome(args, installed, destinations))),
        end="")
    return 0


def cmd_doctor(args) -> int:
    """Report what an update would meet. Exit 0 with no blocked or warning
    finding, 1 with one, 2 when it could not check. With `--json` the retention
    alert alone, exit 0 whenever it is printed."""
    if getattr(args, "json", False):
        return _doctor_json(args)
    if not is_managed(args.target):
        raise NotManagedError(not_managed_text(args.target))
    installed = Installation.read(args.target).workflow_version
    try:
        _refuse_unparseable_record(installed)
        if _chooses(args):
            release, destinations = _choose_and_resolve(
                args, floor=_floor(args), installed=installed, readonly=True)
        else:
            destinations = _readonly_destinations(args, installed)
            release = _resolve_compatible(args, args.release_version, destinations)
    except RELEASE_ERRORS as error:
        return _refuse_release_resolution(args, error)
    with release:
        plan, refusal = _plan_or_refusal(args, release)
        installed_resolved = _installed_resolves(args, installed, destinations)
        report = _compatibility_report(args, plan, refusal, release, installed_resolved)
    print(render_report(report), end="")
    outcome = _retention_outcome(args, installed, destinations) if args.retention else None
    if args.retention:
        _print_lines(_retention_lines(args.target, installed, outcome))
    _print_lines(retention_alert.alert_lines(
        args.target, installed,
        lambda: _installed_script_state(args, installed, destinations),
        outcome or (lambda: _retention_outcome(args, installed, destinations))))
    return report.doctor_exit_code


def cmd_update(args) -> int:
    if args.dry_run:
        return cmd_dry_run(args)
    with _release(args) as release:
        installation, changes = update(args.target, release, args.profile, force=args.force)
    print(f"updated {args.target} to workflow {installation.workflow_version}")
    for change in changes:
        print(f"  {change}")
    if not changes:
        print("  (no change)")
    print(f"next: {advice.success_step(_context(args))}")
    return 0


def cmd_verify(args) -> int:
    release = _release_for_target(args)
    if release is None:
        raise NotManagedError(not_managed_text(args.target))
    with release:
        problems = verify(args.target, release)
        _note_release_needs(release)
        # Inside the `with`: the script check reads the release's files, and its copy runs.
        installed = Installation.read(args.target).workflow_version
        alert = retention_alert.alert_lines(
            args.target, installed, lambda: retention_alert.script_state(args.target, release),
            lambda: retention_alert.checked_fetch(args.target, lambda: _release_script(
                args, installed, lambda: contextlib.nullcontext(release))))
    if not problems:
        print(f"{args.target}: installation matches workflow {release.version}")
        _print_lines(alert)
        return 0
    print(f"{args.target}: {len(problems)} problem(s)")
    for problem in problems:
        print(f"  {problem}")
    _print_lines(alert)
    print(f"next: {advice.problem_step(_context(args, with_data=True), problems)}")
    return 1


def cmd_uninstall(args) -> int:
    removed = uninstall(args.target)
    print(f"removed {len(removed)} managed files from {args.target}")
    print("repository-local state (WORKFLOW_STATE.json, ACTIVE_MILESTONE.md) was kept")
    return 0


def cmd_adopt_retention_policy(args) -> int:
    if not is_managed(args.target):
        raise NotManagedError(not_managed_text(args.target))
    try:
        state = retention_policy.usable_policy(args.target)
        if args.confirm is None:
            print(f"retention policy file: {retention_policy.policy_path(args.target)}")
            print(f"digest: {state.digest} ({state.digest[:retention_policy.DIGEST_SHOWN]})")
            print(f"mode: {state.policy['mode']}")
            print(f"thresholds: {retention_policy.describe(state.policy)}")
            print(f"state: {state.state}; mode {state.mode} is in force")
            _print_lines(retention_policy.unattended_lines(state, args.target, adopting=True))
            print("nothing was written. Only the repository's owner adopts a policy: to adopt "
                  "this file, --confirm must contain the sentence")
            if "unattended" in state.policy:
                print(f"  {retention_policy.unattended_sentence(state.digest)}")
                print("this file has an unattended key: only the unattended sentence adopts it, "
                      "and the ordinary sentence is refused")
            else:
                print(f"  {retention_policy.sentence(state.digest)}")
            return 0
        record = retention_policy.apply(args.target, state, args.confirm)
    except retention_policy.Refusal as refusal:
        print(f"error: {refusal.cause}", file=sys.stderr)
        print(f"next: {refusal.step}", file=sys.stderr)
        return 2
    print(f"adopted the retention policy {record['sha256']}: mode {record['policy']['mode']}")
    print(f"wrote {retention_policy.record_path(args.target)}; commit it with "
          f"{retention_policy.policy_path(args.target).name} (both files are the owner's)")
    print("this Manager release reads the policy and, for notify and both, evaluates its "
          "thresholds in verify and doctor: nothing is archived, removed, pruned or sent")
    return 0


def cmd_retention_cleanup(args) -> int:
    """Preview what an adopted `cleanup` or `both` policy would archive and remove or,
    with `--confirm` holding the plan's sentence, run it. The preview writes nothing
    and starts no script but `report`, after every cheap check. With `--unattended` the
    adopted unattended policy replaces `--confirm` (`retention_unattended.run_command`)."""
    refused = retention_unattended.argument_refusal(args)
    if refused is not None:
        print(f"error: {refused[0]}", file=sys.stderr)
        print(f"next: {refused[1]}", file=sys.stderr)
        return 2
    if not is_managed(args.target):
        raise NotManagedError(not_managed_text(args.target))
    installed = Installation.read(args.target).workflow_version

    def record_refusal():
        error = not_a_version(installed, origin="record")
        step = advice.next_step(error, _context(args))
        return f"could not resolve the target release: {error}", step or ""

    def script_state():
        return _installed_script_state(args, installed, _readonly_destinations(args, installed))

    # Holds the release's copy of the script from the report to the last step's end.
    with contextlib.ExitStack() as held:
        def open_script():
            return held.enter_context(_release_script(
                args, installed, lambda: _installed_release(
                    args, installed, _readonly_destinations(args, installed))))

        def preflight(**kw):
            return retention_cleanup.preflight(
                args.target, installed, script_state, open_script, record_refusal, **kw)

        if args.unattended:
            return retention_unattended.run_command(args, preflight)
        return _confirmed_cleanup(args, preflight)


def _confirmed_cleanup(args, preflight) -> int:
    """The preview, or the run that `--confirm` holds the sentence of."""
    try:
        cleared = preflight()
    except retention_cleanup.Refusal as refusal:
        print(f"error: {refusal.cause}", file=sys.stderr)
        print(f"next: {refusal.step}", file=sys.stderr)
        return 2
    plan = retention_cleanup.select(cleared.state, cleared.report)
    if args.confirm is None or not plan.items:
        _print_lines(retention_cleanup.preview_lines(
            plan, args.target, retention_policy.unattended_lines(cleared.state, args.target)))
        return 0
    if not retention_cleanup.confirmation_holds(args.confirm, retention_cleanup.plan_digest(plan)):
        print("error: retention cleanup: --confirm does not hold the sentence for the current "
              "plan (the plan, the policy or the repository changed, or the sentence is wrong)",
              file=sys.stderr)
        print(f"next: run {retention.PROGRAM} retention-cleanup {shlex.quote(str(args.target))} "
              "to see the current plan and its sentence", file=sys.stderr)
        return 2
    result = retention_run.run(args.target, plan, script=cleared.script)
    if result.exit_code != 0:
        print(f"error: {result.error}", file=sys.stderr)
        print(f"next: {result.next_step}", file=sys.stderr)
    return result.exit_code


def cmd_package(args) -> int:
    if args.package_command == "build":
        built = build_package(args.release_dir, args.out)
        for path in (built.archive, built.manifest, built.sums):
            print(path)
        return 0
    if args.sha256 is not None:
        actual = file_sha256(args.archive)
        if actual != args.sha256.lower():
            raise ReleaseIntegrityError(f"{args.archive} has digest {actual}, not {args.sha256}",
                                        kind="package")
    with tempfile.TemporaryDirectory(prefix="workflow-package-") as tmp:
        release = extract_package(args.archive, Path(tmp) / "tree")
        print(f"{args.archive}: release {release.version}, "
              f"{len(release.artifacts) + len(release.templates())} files, verified")
    return 0


COMMANDS = {
    "releases": cmd_releases,
    "status": cmd_status,
    "bootstrap": cmd_bootstrap,
    "update": cmd_update,
    "doctor": cmd_doctor,
    "verify": cmd_verify,
    "uninstall": cmd_uninstall,
    "adopt-retention-policy": cmd_adopt_retention_policy,
    "retention-cleanup": cmd_retention_cleanup,
    "package": cmd_package,
}


class _Parser(argparse.ArgumentParser):
    """Names the program `workflow-manager` in every message and, when a global
    option was written after the command (A1), ends the error with the pattern
    that puts it first. Subcommand parsers are instances of it too."""

    def parse_args(self, args=None, namespace=None):
        self._argv = list(sys.argv[1:] if args is None else args)
        return super().parse_args(args, namespace)

    def _command_word(self) -> str | None:
        """The first word of the arguments that is a subcommand: not an option,
        and not the value of one of the global options before it."""
        valued = {option for option, _ in advice.GLOBAL_OPTIONS} | {"--manager-root"}
        skip = False
        for token in getattr(self, "_argv", []):
            if skip:
                skip = False
            elif token in valued:
                skip = True
            elif not token.startswith("-"):
                return token if token in COMMANDS else None
        return None

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n" + self._hint(message))

    def _hint(self, message: str) -> str:
        if message.startswith(("argument COMMAND: invalid choice:",
                               "the following arguments are required: COMMAND")):
            return f"next: {advice.command_step()}\n"
        prefix = "unrecognized arguments: "
        if not message.startswith(prefix):
            return ""
        misplaced = advice.misplaced_global_options(message[len(prefix):].split())
        if not misplaced:
            return ""
        return f"next: {advice.global_option_step(misplaced, self._command_word())}\n"


_GLOBAL_OPTIONS_NOTE = "Global options go before the command."

_EXIT_CODES = (
    "Exit codes: 0 succeeded; 1 a problem was found, or no usable release; 2 the command "
    "line did not parse, or the command refused to run. The table per command is at "
    + advice.page("exit-codes.md") + ".")


_RETENTION_HELP = ("also report the repository's finished work items and their archives, by "
                   "running the installed release's scripts/workflow_retention.py report "
                   "(read-only; one forge query per finished item, so it can take a minute); "
                   "not available when the repository's copy is changed or a link, or cannot be "
                   "checked against the release; never changes an exit code")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=advice.PROGRAM, description=__doc__,
        epilog=_GLOBAL_OPTIONS_NOTE + " " + _EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--manager-root", type=Path, default=None,
                        help="deprecated: a workflow-manager checkout holding "
                             "distribution/workflow/<version>/")
    parser.add_argument("--version", action=_VersionAction)
    parser.add_argument("--release-version", default=None,
                        help="the Workflow release to use; goes before the command "
                             "(default: bootstrap and update use the newest usable published "
                             "release, status and verify the release the target records)")
    parser.add_argument("--release-source", default=None,
                        help="where packages come from: a URL template with {version}, "
                             f"or a directory of <version>/ (default: ${release_source.SOURCE_ENV}, "
                             "else the published releases); goes before the command")
    parser.add_argument("--release-cache", default=None,
                        help=f"the release cache directory (default: ${release_source.CACHE_ENV}, "
                             "else the user cache directory); goes before the command")
    parser.add_argument("--pinned-only", action="store_true",
                        help="install only releases this Manager pins; never look for newer ones "
                             f"(also ${release_source.PINNED_ONLY_ENV}=1); goes before the command")
    parser.add_argument("--release-dir", type=Path, default=None,
                        help="install an unpackaged release directory instead of a package; "
                             "goes before the command")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, summary, description):
        return sub.add_parser(name, help=summary, description=description + " " + _EXIT_CODES,
                              epilog=_GLOBAL_OPTIONS_NOTE)

    p = command("releases", "list published releases",
                "List the Workflow releases this Manager pins and whether each is in the "
                "release cache, then the published releases it has no pin for (unless "
                "--pinned-only). Reads the pin file, the cache and the source's listing; "
                "writes nothing. Exit 0 when it lists.")

    p = command("package", "build or verify a Workflow release package",
                "`package build DIR --out OUT` writes a release directory's package, its "
                "manifest asset and SHA256SUMS to OUT. `package verify ARCHIVE [--sha256 H]` "
                "checks an archive against its manifest, and against H when given, in a "
                "temporary directory. Neither touches a repository. Exit 0 when it finishes, "
                "1 when the directory or archive is not a valid release.")
    package_sub = p.add_subparsers(dest="package_command", required=True, metavar="ACTION")
    q = package_sub.add_parser("build", help="build a package from a release directory",
                               description="Build the package, its manifest asset and "
                                           "SHA256SUMS from a release directory (the one "
                                           "holding manifest.json) into --out.")
    q.add_argument("release_dir", type=Path, help="the release directory holding manifest.json")
    q.add_argument("--out", type=Path, required=True, help="where to write the three files")
    q = package_sub.add_parser("verify", help="check a package archive",
                               description="Extract the archive into a temporary directory and "
                                           "check every file against its manifest.")
    q.add_argument("archive", type=Path, help="the package archive to check")
    q.add_argument("--sha256", default=None, help="also require the archive to have this digest")

    p = command("doctor", "report what an update would meet in a repository",
                "Read a repository and report what an update would do and which Workflow "
                "guarantees it would cross. Writes the release cache and a temporary snapshot "
                "outside the repository, never the repository. Exit 0: no blocked or warning "
                "finding (notes alone still exit 0); 1: a blocked or warning finding, an "
                "incomplete inspection included; 2: could not check. For a retention policy adopted "
                "with mode notify or both it also runs the retention report and prints a "
                "retention alert when a threshold is reached; that never changes the exit code. "
                "With --retention --json it prints only the alert as one JSON document and "
                "exits 0 whenever it is printed (2 for the refusals before it).")
    p.add_argument("target", type=Path, help="the managed repository to inspect")
    p.add_argument("--retention", action="store_true", help=_RETENTION_HELP)
    p.add_argument("--json", action="store_true",
                   help="with --retention: print only the retention alert, as one JSON document "
                        "(docs/retention.md); skips the compatibility report, refuses "
                        "--release-version, --release-dir and --manager-root, and exits 0 "
                        "whenever the document is printed")
    p.set_defaults(profile=None, force=False)

    p = command("status", "show a repository's installation and whether it is intact",
                "Print the release a managed repository records, its source, and whether its "
                "files match that release. Writes nothing in the repository. Exit 0: intact, "
                "or not managed; 1: problems found or no usable release; 2: the record is "
                "unreadable.")
    p.add_argument("target", type=Path, help="the repository to look at")
    p.add_argument("--retention", action="store_true", help=_RETENTION_HELP)

    p = command("verify", "check that a repository matches its installed release",
                "Compare a managed repository's installed files with its release and list "
                "every difference. Writes nothing. Exit 0: matches; 1: problems found or no "
                "usable release; 2: the repository is not managed or its record is unreadable. For a "
                "retention policy adopted with mode notify or both it also runs the retention "
                "report and prints a retention alert when a threshold is reached; that never "
                "changes the exit code.")
    p.add_argument("target", type=Path, help="the managed repository to check")

    p = command("uninstall", "remove the files the Manager installed",
                "Remove the files the installation record lists and the record itself. "
                "Repository-local state (WORKFLOW_STATE.json, ACTIVE_MILESTONE.md and the like) "
                "is kept. Exit 0: removed; 2: the repository is not managed or its record is "
                "unreadable.")
    p.add_argument("target", type=Path, help="the managed repository to uninstall")

    p = command("adopt-retention-policy", "adopt the repository's retention policy file",
                "Read .workflow-manager/retention-policy.json and print its digest, mode, "
                "thresholds and the sentence that adopts it; writes nothing. With --confirm "
                "holding that sentence it writes .workflow-manager/retention-adoption.json, "
                "where a file with the unattended key is adopted only by 'Adopt the "
                "unattended retention policy DIGEST12.' and any other file only by 'Adopt "
                "the retention policy DIGEST12.'; "
                "which you then commit. The mode in force stays off unless the file is "
                "adopted unchanged. This release reads the policy and, for notify and both, "
                "evaluates its thresholds in verify and doctor; adopting archives, removes, "
                "prunes and sends nothing, and only retention-cleanup cleans up "
                "(for cleanup and both), with --confirm, or with --unattended when the file "
                "carries the unattended key and is adopted with the unattended sentence "
                "(which prunes too only when the file's unattended.prune is true). "
                "Only the repository's owner runs it with --confirm; "
                "an agent must not. Exit 0: previewed or adopted; 2: refused, nothing written "
                "(not managed, no valid file, the sentence does not match, .workflow-manager "
                "is a link, the record path is not a regular file).")
    p.add_argument("target", type=Path, help="the managed repository whose policy to adopt")
    p.add_argument("--confirm", default=None, metavar="TEXT",
                   help="adopt the file: text containing 'Adopt the retention policy "
                        "DIGEST12.' (or, for a file with the unattended key, 'Adopt the "
                        "unattended retention policy DIGEST12.') for the digest the "
                        "preview prints")

    p = command("retention-cleanup", "preview or run the cleanup an adopted retention policy allows",
                "For a retention policy adopted with mode cleanup or both, check that every "
                "precondition of a cleanup holds (both policy files are committed and unchanged, "
                "no tracked file is changed, the installed Workflow release is 2.25.5 or later and "
                "its scripts/workflow_retention.py is the release's own, the retention report is "
                "complete and no removal is interrupted) and print which finished work items it "
                "would archive and then remove, oldest first, at most 5 per run, with the plan's "
                "digest and the sentence that confirms it. Without --confirm that is a preview: "
                "it writes nothing and runs the retention report once (one forge query per "
                "finished item, so gh must be signed in). With --confirm holding the sentence "
                "'Run the retention cleanup DIGEST12.' for the plan's digest, it runs the "
                "plan: per item, in order, the Workflow's own `archive ID --apply`, then its "
                "verification (the dry run of `remove`), then `remove ID --apply`, each as the "
                "target's own scripts/workflow_retention.py. The first failure stops the run and "
                "the report says what was done and what was not. Nothing is committed (the "
                "review folders are untracked). Prune is never run by the confirmed run; with "
                "--unattended it runs only when the adopted policy's unattended.prune is true "
                "(see --unattended). Exit 0: the preview was "
                "printed, there is nothing to do, or every item was archived and removed (and, "
                "with --unattended, pruned); 1: "
                "the run stopped after its first per-item call (archive, the verification or "
                "remove) or a prune --apply was attempted, even if its script could not be "
                "started (the closing "
                "'retention cleanup: stopped' line says where); 2: refused, or stopped before "
                "that first call (the policy changed or the run was interrupted while item 1's "
                "policy was read), nothing written "
                "(not managed, the policy is not adopted with that mode, a policy file is not "
                "committed, a tracked file is changed, the release is older than 2.25.5, the "
                "script is modified, the report "
                "is incomplete or unavailable, a removal was interrupted, the sentence does not "
                "name the current plan).")
    p.add_argument("target", type=Path, help="the managed repository to clean up")
    p.add_argument("--confirm", default=None, metavar="TEXT",
                   help="run the plan: text containing 'Run the retention cleanup DIGEST12.' "
                        "for the plan digest the preview prints")
    p.add_argument("--unattended", action="store_true",
                   help="run the plan under the adopted unattended policy, without --confirm: "
                        "the adopted file must carry the unattended key (cleanup true) and be "
                        "adopted with the unattended sentence; every safeguard of the confirmed "
                        "run applies, the policy's keep_recent newest finished items stay, and "
                        "one audit line per action or refusal is appended to "
                        "$XDG_STATE_HOME/workflow-manager/retention-audit.jsonl (default "
                        "~/.local/state). After the archive-and-remove phase, a policy with "
                        "unattended.prune true also prunes: archives of finished items whose "
                        "review folder is already gone, older than unattended.ttl_days, never one "
                        "under an interrupted removal, at most unattended.prune_max_per_run per "
                        "run, oldest first, only after the engine's own dry run lists exactly "
                        "that set. Deleting an archive cannot be undone, and the archive store "
                        "(~/.local/share/workflow-archive) is not backed up by the Manager")
    p.add_argument("--json", action="store_true",
                   help="with --unattended, print the result as one JSON document on stdout "
                        "(progress goes to stderr; a refusal prints nothing on stdout)")

    p = command("bootstrap", "install the Workflow into a Git repository",
                "Install a Workflow release into a Git repository that is not yet managed: the "
                "release's files, blank state templates where none exist, the merged "
                "CLAUDE.md and .gitignore entries, and the installation record. Writes the "
                "repository. Exit 0: installed; 2: refused (not a repository, already "
                "managed, files in the way).")
    p.add_argument("target", type=Path, help="the Git repository to install into")
    p.add_argument("--profile", choices=INSTALL_PROFILES, default=INSTALL_PROFILE_FULL,
                   help="which files to install (default: %(default)s)")
    p.add_argument("--force", action="store_true",
                   help="overwrite files the repository already keeps at release paths")

    p = command("update", "move a managed repository to another release",
                "Move a managed repository to the newest published release, or to "
                "--release-version (which goes before the command). Writes the repository "
                "unless --dry-run. Exit 0: updated; 2: refused (not managed, files edited "
                "locally, paths in use).")
    p.add_argument("target", type=Path, help="the managed repository to update")
    p.add_argument("--profile", choices=INSTALL_PROFILES, default=None,
                   help="which files to install (default: the one the record names)")
    p.add_argument("--force", action="store_true",
                   help="overwrite managed files that were modified locally")
    p.add_argument("--dry-run", action="store_true",
                   help="print what the update would do and the compatibility report; writes the "
                        "release cache and a temporary snapshot outside the repository, never "
                        "the repository")
    return parser


def main(argv: list[str] | None = None) -> int:
    if signal.getsignal(signal.SIGCHLD) is signal.SIG_IGN:
        # Inherited from the caller. The exit code of a child would be lost.
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "doctor" and args.json and not args.retention:
        parser.error("--json is only valid with --retention")
    reset_logged_once()
    if args.manager_root is not None:
        print(MANAGER_ROOT_DEPRECATION, file=sys.stderr)

    def fail(error, code, text=None):
        _print_error(args, error, text)
        return code

    try:
        return COMMANDS[args.command](args)
    except RELEASE_ERRORS as error:
        return fail(error, 1)
    except (DriftError, CollisionError) as error:
        # These two print without the `error:` prefix: their first words are
        # quoted by the documentation.
        return fail(error, 2, text=str(error))
    except (AlreadyManagedError, NotManagedError, InstallError, CorruptInstallationError,
            FileNotFoundError, ValueError) as error:
        return fail(error, 2)
    except OSError as error:
        return fail(error, 1)


if __name__ == "__main__":
    raise SystemExit(main())
