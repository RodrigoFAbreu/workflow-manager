# Architecture

Workflow Manager installs a published Workflow release into other
repositories. Two things must never blur together, and the whole design is
arranged around keeping them apart:

- **Canonical release content** — immutable, versioned, byte-identical to a
  published package whose digest the Manager pins, or, for a release published
  after the Manager, verifies by the package's own `SHA256SUMS`. It reaches a machine as a
  download, lives in a verified per-user cache, and is never edited.
- **Target-repository state** — mutable, repository-local, owned by whoever
  runs the Workflow. Work items, approvals, bundles, checkpoints. Workflow
  Manager creates it once and afterwards never overwrites it.

An update replaces the first and preserves the second. That single sentence is
the reason for most of the structure below.

## Packages, pins, source and cache

Since M2 (`docs/ai-workflow/WORKFLOW_MANAGER_PACKAGED_DISTRIBUTION_PLAN.md`)
this repository holds no Workflow release. The release boundary is four
pieces, each with one job:

- **The package** (`src/workflow_manager/package.py`, `D-Package-Format`).
  Version `V` is three assets: `workflow-V.tar.gz`, whose single top-level
  `workflow-V/` directory holds exactly the release directory
  (`manifest.json`, `payload/`, `fixtures/`, `templates/`);
  `workflow-V.manifest.json`, a byte copy of that manifest; and
  `SHA256SUMS`. The archive is deterministic: members come from the manifest,
  never from a directory walk, sorted, with `mtime 0`, `0:0`, and modes
  `0755`/`0644` from the manifest's `executable` flag. Extraction accepts
  only regular files and directories under `workflow-V/`, requires the file
  set, digests, sizes and modes to equal the manifest's, stages the tree in a
  temporary sibling and publishes it by `rename`. Anything else is
  `ReleaseIntegrityError`, and nothing is left behind.
- **The pins** (`src/workflow_manager/published_releases.json`, `D-Pins`),
  shipped in the wheel. They are authoritative for the releases they name
  (2.3.1 to 2.12.0; no pin is added for a later release): for each, the
  archive name, its sha256 and the sha256 of its `manifest.json`. A download
  of a pinned version is accepted only when the archive matches the pin
  **and** the published `SHA256SUMS`, and the manifest asset matches
  `manifest_sha256`, so a re-published asset is detected even when it agrees
  with a re-published `SHA256SUMS`. A published `2.12.0` with different bytes
  is refused whatever the source says.
- **Discovered releases** (`source.ReleaseSource`, `ReleaseCache._trust`,
  `D-Discover`/`D-Coexist` of
  `docs/ai-workflow/WORKFLOW_MANAGER_RELEASE_AGNOSTIC_PLAN.md`). A version no
  pin names is *discovered*: a `Pin` is derived from the source's
  `SHA256SUMS`, which must list exactly the archive and the manifest asset
  with well-formed digests, and the downloads, the extraction rules, the
  manifest-equals-asset check and `Release.verify()` apply exactly as for a
  pin. Everything else about the cache (lock, private snapshot, "nothing is
  read from a shared path") is unchanged.
- **The source** (`D-Release-Source`): `--release-source`, else
  `WORKFLOW_MANAGER_RELEASE_SOURCE`, else
  `https://github.com/RodrigoFAbreu/workflow/releases/download/v{version}/`.
  A URL template (`https://`; `file://`; `http://` only to a loopback host)
  or a local directory of `<version>/` subdirectories. Redirects never
  downgrade the scheme. Integrity of a pinned release never rests on the
  transport; the pin carries it. Discovery lists a source only where a
  command *chooses* a release: the default source's GitHub releases listing
  (a release counts when it is not a draft or prerelease, has a
  `vMAJOR.MINOR.PATCH` tag, the three assets and `immutable: true`), or a
  directory mirror's `<version>/` folders. A URL template has no listing.
  The choosing walk is in memory, size-capped and under one 20-second
  deadline; any failure is one stderr line and the choice falls back to the
  newest release known locally, so a primed cache behaves offline as before.
  Every read and write on the connection, a proxy's `CONNECT` exchange
  included, is clamped to the time left, the TLS handshake gets the time left
  as of just before it, and the socket is closed at the deadline, so no thread
  is used and nothing is abandoned. The one residual: a resolver that stalls in
  `getaddrinfo` delays the failure until it returns.
- **The cache** (`D-Release-Cache`): `--release-cache`, else
  `WORKFLOW_MANAGER_RELEASE_CACHE`, else
  `$XDG_CACHE_HOME/workflow-manager/releases`, else
  `~/.cache/workflow-manager/releases`. An entry `<cache>/<V>/` holds the three
  assets, the extracted `tree/` and a `complete` marker written last. Under an
  `fcntl` lock on `<cache>/<V>.lock`, an entry is a hit only when `complete`
  names the pinned digest (for a discovered release: the digest derived from
  the entry's own `SHA256SUMS`, and the entry's `SOURCE` file names the
  current source), the archive hashes to it, `tree/manifest.json`
  hashes to the pin's `manifest_sha256`, the manifest's version is `V`, and
  `Release(tree).verify()` passes. A hit does no network I/O. A miss or a
  broken entry is discarded (`discarding cache entry …` on stderr) and
  refetched; a broken entry is never used.

`ReleaseCache.resolve(V)` then copies the manifest-enumerated files into a
private snapshot (`mkdtemp`, `0700`), verifies **the snapshot** against the
pin, and returns a `Release` over it. Nothing after that reads the shared
cache, and every installed byte is read through `read_verified` against the
snapshot's manifest, so a writer that changes the cache after the lock is
released cannot reach a target. `ReleaseCache.ensure(V)` is the same without
the snapshot; the test runner's priming uses it.

A local, unpackaged directory (`--release-dir`, or the deprecated
`--manager-root` alias pointing at an old checkout's
`distribution/workflow/<V>/`) goes through `source.local_release`: a
directory claiming a **pinned** version must hash to that pin's
`manifest_sha256` or is refused, so an altered `2.6.0` is never installed as
`2.6.0`; a directory claiming an **unpinned** version is a release in
development, checked by `Release.verify()` only and recorded as
`source.kind: "local"`. Either way it is snapshotted first.

The installation record carries an optional `source` object, `{"kind":
"package", "repository", "archive", "sha256"}` or `{"kind": "local"}`.
Records written before M2 lack it and still read; `SCHEMA_VERSION` stays `1`.
For a release installed by discovery the object gains two fields, `trust:
"discovered"` and `from` (the source that served the bytes:
`github:<repository>`, `dir:<path>` or `template:<url>`). The change is
additive: an older Manager reads `source` as a free object, and `status`
prints both.

### Trust

Before discovery, an attacker had to publish the assets, get a pin merged
here and a Manager released and upgraded to. Now **the release source is a
trust root** for every version that is not pinned: whoever publishes a
release in `RodrigoFAbreu/workflow`, or controls the directory, URL or
environment variable of `--release-source`/`WORKFLOW_MANAGER_RELEASE_SOURCE`,
can supply a release. `SHA256SUMS` and the manifest asset come from the same
release, so they detect corruption, truncation and a partial re-publish, not a
malicious or mistaken publisher. Immutability is checked only on the default
source's listing path (`immutable: true` is required there); the explicit
`--release-version` path, the cache-hit path and every mirror rely on
`SHA256SUMS` alone. A discovered cache entry is checked against its own
recorded `SHA256SUMS`, so a local writer who changes both archive and sums is
not detected; that writer can already change the Manager. The decision was the
owner's: both repositories have one owner, and a pin pull request added a review
step, not an independent root.

What stays: pins for every release they name, the extraction and manifest
rules, and a **source binding** of the cache (a discovered entry is a hit only
under the source recorded in its `SOURCE` file, and is neither reused,
offered nor counted as "newest known locally" under another). `--pinned-only`
(or `WORKFLOW_MANAGER_PINNED_ONLY=1`) restores "a pin is the only door": no
discovery, an unpinned version is `ReleaseNotPublishedError` as before. Stderr
names a discovered release whenever it is used.

A name that is not `X.Y.Z` (`v2.12.0`, `2.12`, a path) is a different refusal,
`ReleaseNotPublishedError` of kind `not-a-version`, raised before any pin or
discovery question wherever the source or the cache first sees it, so it never
becomes a path. Its `origin` is `option` (a name the operator typed) or
`record` (the target's installation record, refused by `cli.py`'s
`_refuse_unparseable_record` in `status`, `verify`, `doctor` and a bare
`update`; `update --dry-run` refuses a damaged record only when it must choose
the release, as `_floor` does for the real `update`; a bare `update` therefore
never installs over a damaged record). The recorded name reaches no cache,
source or destination planner: only a strict `X.Y.Z` is passed on, anything
else is "unknown" (`compatibility.recorded_release`). `advice` reads `origin` and the command for the step.

### Release metadata

A release's manifest may carry an optional `manager` block with what the
Manager used to hard-code per release: the downgrade boundary, the new-work-only
fixes, the gate-default change, the frozen suite counts and portability
exceptions, and `min_manager_version`. The contract is
`docs/release-metadata.md`. Releases up to 2.12.0 use the built-in tables in
`compatibility.py` always (a block in their manifest is ignored with a note); a
later release uses its block, and for an item it lacks the neutral value plus
an `incomplete-inspection` warning, so a missing assessment is never reported
as success and `doctor` exits 1. That finding is about the release's metadata,
not the repository, so it is in `RELEASE_COVERAGE_TITLES` and never withholds a
write. A malformed block refuses that release (`manifest-shape`).
`min_manager_version` refuses an explicit `--release-version` newer than this
Manager (`ReleaseIncompatibleError`, exit 1); a bare command skips such a
candidate with one note, and never below the installed release.

## Repository layout

```
src/workflow_manager/
  release.py                   read and verify a release from its own manifest
  package.py                   build, verify and safely extract a release package
  source.py                    pins, release source, verified release cache, local directories
  published_releases.json      the pins: the trust root, shipped in the wheel
  fixture.py                   build disposable repositories from a release
  install.py                   bootstrap, update, drift
  installation.py              the installed-version record in a target
  cli.py                       command-line entry point
tools/
  workflow_packages.py         build and prove packages from a committed release tree
  release/                     the Manager's own releases: titles, versions, packaging
tests/                         stdlib unittest, no third-party dependencies
  portability_exceptions.json  frozen tests a clean target cannot pass, per pinned version
docs/
  MIGRATION.md                 the Phase-A record, each authored release's record,
                               and the M2 packaging and removal record
  ARCHITECTURE.md              this file
  defects/                     upstream defects found, documented, not repaired
  RELEASING.md                 how the Manager is released, and how a new Workflow release is tested (the lock)
.github/
  workflows/                   CI (ci.yml) calling Tests (tests.yml) and Build and publish (build-and-publish.yml), PR title, and the managed conformance check
  repository/                  merge settings and the `main` ruleset, as reviewed data
```

A release directory, inside a package or a cache entry's `tree/`, is:

```
manifest.json                  every path's disposition, with digests
payload/                       Workflow files, byte-identical, target-relative paths
fixtures/                      host documents the frozen suite asserts on
templates/                     clean repository-local initial state, and the
                               release-owned files rendered rather than copied
```

## Why payload paths are target-relative

A release's `payload/scripts/workflow_state.py` installs to
`<target>/scripts/workflow_state.py`. No rewriting, no path mapping.

That is not laziness. Frozen v2.3.1 has two hard layout dependencies:

- `docs/ai-workflow/dry-run/verify_372h_lock_primitive_predicate.py` resolves
  the repository root as `Path(__file__).resolve().parents[3]`.
- `workflow_state.py` imports `workflow_fingerprint` by bare name.

An installer that rewrote paths would be a place for both to break silently.
A copy cannot.

## Install profiles

| Profile | Categories | Use |
|---|---|---|
| `runtime` | `distribution` | The Workflow operates. 34 files. |
| `full` | `distribution` + `conformance` | The Workflow operates *and* its own conformance suite runs. 59 files — 58 payload files plus the conformance CI workflow. |

`full` is the default. A repository that installs `runtime` only gets the
tests without the documents several of them lint, so its suite would be red
for reasons that are not regressions — which is why the CI workflow that runs
them is a `conformance` file too, and is not installed under `runtime`.

`host-evidence` is in neither profile. Those two files are the upstream
repository's own documents, kept solely so the frozen suite can be run
unchanged as migration evidence.

## What the installer owns and what it does not

The question that decides every row below is **who writes to this file after
it is installed**. If the answer is the Workflow or the operator, the release
must never overwrite it. If the answer is nobody, it belongs to the release.

Release-owned — replaced wholesale on update, drift-checked against the
manifest, refused rather than overwritten when edited locally:

- `scripts/` (the payload's files only)
- `.claude/commands/`
- `docs/ai-workflow/` (the payload's files only)
- `.github/workflows/workflow-conformance.yml` — rendered from a template
  rather than copied byte-for-byte, but owned by the release all the same:
  nothing writes to it at run time and it exists to run *that release's*
  suites, so freezing it at install time would leave a repository running an
  older release's conformance gate forever. `full` profile only; under
  `runtime` the documents several of those suites lint are absent, so shipping
  the CI that runs them would hand a repository a red pipeline it cannot fix.

Created once, then never touched:

- `docs/ai-workflow/WORKFLOW_STATE.json`
- `docs/ai-workflow/WORKFLOW_CONFIG.json`
- `docs/ACTIVE_MILESTONE.md`
- `.ai-review/` (created by the Workflow itself at run time)

Merged, never replaced:

- `.gitignore` — the Workflow fragment is appended if absent
- `CLAUDE.md` — a managed section up to `<!-- workflow-manager:end -->`;
  anything below it is the repository's own

Neither merged file is owned, so neither is compared whole — but the
installer's *contribution* to each is checked, because losing it is silent and
expensive. A `.gitignore` that no longer ignores `.ai-review/` means the
repository has started tracking the Workflow's live runtime workspace.
`verify` reports both; the next `update` repairs both, leaving everything the
repository wrote where it was.

Nothing else in a target is touched. A repository that already keeps its own
file at a release path — `.claude/commands/` and `scripts/` are ordinary
names — stops the bootstrap with the list of collisions rather than losing
them; `--force` overwrites.

## The installation record

`.workflow-manager/installation.json` in the target records which release is
installed and the digest of every file installed from it. It is what makes
three things possible without guessing:

- **recognition** — an already-managed repository is one that has this file;
- **drift** — compare each recorded file's current digest against the manifest;
- **safe update** — a file that drifted is a local modification, and an update
  reports it rather than silently discarding it.

It is replaced by `os.replace`, never written in place. A record is the one
thing a target cannot reconstruct, and a reader must see either the previous
one or the complete new one — never half of either.

## Update planning

`update` is `plan_update` (decide, write nothing) followed by `apply_update`
(write). `UpdatePlan` carries the changes, removals, writes (including a
repaired executable bit), what is left alone, the locally modified files a
forced update would overwrite, and the record that would be written.
`bootstrap` and `update` share one merge planner. `apply_update` takes the
release only to refuse a plan made for another one, and writes in the old
order (removals, release files, state templates, merges, record last), so the
interruption contract below is unchanged.

`workflow-manager doctor` and `update --dry-run` (`src/workflow_manager/
compatibility.py`) use the plan to report what an update would do and which
Workflow guarantees it would cross. They never write the repository: Git is
run with a hermetic environment and flags, the work tree and Git directories
are protected by path arithmetic before anything is resolved, and a partial
clone skips the commands that would fetch. A configured Git clean/process
filter is arbitrary code that `git status` could run on a tracked file whose
`filter` attribute selects it, so when a configured driver is selected by a
tracked path anywhere in the repository (decided read-only, by `config`,
`ls-files -- :/` and `check-attr` run from the target, the `:/` pathspec
covering the whole repository as `git status` scans the whole work tree even
for a target below its root, and no root path is read back; none runs a
filter), or that cannot be ruled out, the tree-state check is
skipped and reported as an incomplete inspection. A driver that no tracked path
selects (Git LFS installed system-wide, say) never runs, and the check goes
ahead. The path lists cross `run_git(..., raw=True)`, which keeps every byte
(a non-UTF-8 name, a `\r` in a name) intact; on a very large index the pipe can
exceed `GIT_TIMEOUT_SECONDS` and fails closed with the same warning. A
filter configured in a submodule cannot run either: the status call passes
`--ignore-submodules=dirty`, which compares only a submodule's HEAD with the
recorded commit: a moved gitlink, staged or not, still reads as modified, and
edits inside a submodule's work tree do not (an update never writes there). The
package disables bytecode writing as it loads, so a checkout that is both the
Manager's source and the target gains no `.pyc` except the package's own
`__init__`, which Python compiles before any code of it can run. Any link
inside the release cache is refused, whether or not it resolves into the
target (broader than the path arithmetic needs). What they do write is the release
cache (a missing release is fetched, under the cache's lock) and one
temporary copy of the release, in a directory outside the repository. The
release knowledge the report needs is three tables in `compatibility.py`
(`DOWNGRADE_BOUNDARIES`, `NEW_WORK_ONLY`, `GATE_DEFAULT_CHANGES`), each with an
entry for every release up to 2.12.0 (`GATE_DEFAULT_CHANGES` uses `""` for
none), enforced by a test; a later release's data comes from its manifest's
`manager` block (`ReleaseMetadata.data`). The report reads the releases it
crosses: for an update, those in (installed, target]; for a downgrade, those in
(target, installed], the installed one included. Above 2.12.0 it builds a
catalog of the range from the pins, the cache and the source's listing, and a
catalog that could not be read in full (a URL-template mirror, an unreachable
or truncated listing) adds one `incomplete-inspection` warning. A bare `update`
never downgrades: the installed release is a floor on every rule of the
choosing path, and a run with nothing usable at or above it stops with
`ReleaseFloorError` (exit 1, nothing written). Its kinds are `offline`, `archive`,
`manager`, `none-at-floor` and `pinned-only`; the last is a `--pinned-only` run
(or `WORKFLOW_MANAGER_PINNED_ONLY`) whose newest pin is below the installed
release, so the floor wins and the one step is to run again without it.
`archive` is chosen before `pinned-only`, and `pinned-only` before `offline`
and `none-at-floor`, since a run that never reads the source cannot be offline.
`doctor` chooses the release the way `update --dry-run` does, so the same
refusal makes it exit 2 ("could not check") with the `next:` line; it never
exits 0 or 1 for a release it did not measure. When the installed release is
itself usable (a pin, or a cache entry for this source) it is the candidate at
the floor and `doctor` reports on it normally.

## Interruption

Neither `bootstrap` nor `update` is atomic. A repository is not a database,
and a rollback path that has itself never been interrupted is a worse promise
than none. What both operations are instead is **re-runnable**: every write
is idempotent, and the contract is that running the same command again
finishes the job.

| Interrupted | What is left | What repairs it |
|---|---|---|
| `bootstrap` | Some release files present, no installation record. `status` says *not a managed repository* — the half-install is never mistaken for a real one. | Run `bootstrap` again. The files already written hold the release's own bytes, so they are not collisions and not rewritten; state templates already written are recognised as this installer's, not as the repository's own. |
| `update` | A mix of the two releases on disk, the record still naming the old one. | Run `update` again. A file already holding the *incoming* release's bytes is not counted as a local edit, so the update resumes without `--force` — which would have discarded real edits along with the half-applied ones. |
| the record write | Nothing: the rename is atomic. | — |
| a hand-damaged record | `.workflow-manager/installation.json` unreadable. Every command refuses with the reason and the remedy. | Delete `.workflow-manager/` and run `bootstrap`. Repository-local state does not live there and is untouched. |

A genuine local edit still blocks a resumed update. Resumability is not a way
to lose an edit: the exemption is narrowly "this file already *is* what we are
about to write", nothing wider. It follows that *rolling back* after an
interrupted update is not resumption — the half-applied files match neither the
record nor the release being returned to, which is indistinguishable from a
local edit — so it refuses until `--force`. Finishing forward is the cheap
path; going back is the one that asks first.

## Release integrity

Installing is the moment a release asserts its identity to a repository, so
nothing is installed that was not checked first, at every hop: the downloaded
archive against its pin and `SHA256SUMS`, the extracted tree against its
manifest, the cache entry against the pin on every hit, the private snapshot
against the pin again, and each file against the snapshot's manifest digest as
it is copied. A package that was re-published, corrupted in transit, damaged
in the cache or edited fails the install (`ReleaseIntegrityError`, exit `1`)
before anything is written to the target, rather than handing it
non-canonical bytes under a canonical version label — which would also leave
the record describing files that are not there.

A release that cannot be obtained fails as loudly. An unpinned version with no
`--release-dir` is `ReleaseNotPublishedError`; a pinned version that is not
cached and cannot be fetched is `ReleaseUnavailableError`, naming the version,
the source URL and the cache directory. Both exit `1`. With the cache primed,
every command works offline.

## Which release a command means

Several releases are available at once, and the two kinds of command mean
different things by "the release":

| Command | Default | Why |
|---|---|---|
| `bootstrap`, `update`, `doctor`, `update --dry-run` | the newest release this Manager can use, among the pins, the source-bound cache and (unless `--pinned-only`) the source's listing | These *choose* which release a repository is on; "the current one" is the only sensible default, and `--release-version` pins. A candidate that needs a newer Manager is skipped; a bare `update` never goes below the installed release. |
| `status`, `verify` | the release the target's own record names (they never discover) | These *report on* an installation. Grading a repository against a release it was never installed from would make every target look broken the moment a newer one landed. |

`status` never reports an installation it did not check. If no release is
available to compare against it says so; it cannot say "clean" without having
looked. A target recording a discovered version resolves it from the cache or the
source; under `--pinned-only` that is refused as unpinned, and `doctor` adds a
`not-verified` note. A target recording any other unpinned version needs
`--release-dir` for `status` and `verify`; `status` still prints what it knows without it (the
recorded version, profile, `source` and install time).

## Operator messages

`src/workflow_manager/advice.py` computes the step an operator takes after an error. `cli.main` prints the error's cause on stderr as `error: CAUSE`, then at most one `next: STEP` line. A raise site keeps only the cause; the step depends on the invocation (the command, the target, the global options), so it comes from a table in `advice.py` keyed by exception class and, where one class has several causes, by its `kind`. `next_step` never reads the filesystem or asks Git; the caller passes the facts it needs in a `Context`. A step names a command in backticks, a flag or a page (a full URL, since an installed wheel has no `docs/` folder), with upper-case placeholders instead of angle brackets so a pasted command parses. A command that writes Workflow data is withheld while the target holds Workflow data that is missing or could not be inspected (`writes_withheld`).

The exit codes are the contract (`docs/exit-codes.md`); the message text is not. `tests/test_operator_ux_docs.py` checks that every message the user pages quote appears in the real output of the case that raises it.

## Boundaries this design keeps

- Nothing in a release reads outside its own tree.
- Nothing in a release names the upstream checkout, except the manifest's
  provenance record and two lines of frozen design prose.
- Nothing in this repository composes a Workflow release. Releases are built
  and published from the `workflow` repository; this repository pins them.
- The bootstrapper is verified against disposable repositories only. It has no
  notion of a "real" consumer, and nothing here touches one.
- Controller orchestration is deliberately absent. The installation record and
  the drift report are the surfaces a controller would later build on.

## Verification strategy

Nothing here treats a successful copy as evidence. Each claim has a check that
would fail if the claim were false:

| Claim | What would catch it being false |
|---|---|
| A package is deterministic | `test_release_source.py`'s `TestDeterministicBuild`: two builds are byte-identical, members are manifest-enumerated, and bytecode or debris in the release directory changes nothing. |
| A package reproduces its release | `TestRoundTrip` extracts a build and compares file set, bytes and modes. For the five published releases this was proved once, when they were built, against the committed trees at `ec38979`; `docs/MIGRATION.md` records it. |
| Extraction cannot escape or smuggle | `TestSafeExtraction`: links, devices, absolute paths, `..`, duplicates, extra or missing files, wrong digests, sizes or modes, and oversize archives are each refused, with nothing left behind. |
| A published package is the pinned one | `TestPinChecks`: an archive that differs from its pin or from `SHA256SUMS`, or a manifest asset that differs from `manifest_sha256`, is refused, including a re-published pair that agree with each other. `test_published_packages.py`'s `TestPinnedPackagesVerify` re-verifies every pinned package, through the cache, on every run. |
| A cache entry is never trusted | `TestCache`, `TestSnapshots`, `TestLocking`: a damaged, foreign or half-written entry is discarded and refetched; a tree altered during the snapshot is caught; a change after the snapshot reaches nothing; offline with nothing cached is a named `ReleaseUnavailableError`. |
| A local directory cannot impersonate a published release | `TestLocalRelease`: a directory claiming a pinned version must hash to the pin; an unpinned one installs as `source.kind: "local"`. |
| Semantics of the newest release are intact | The newest tested release's frozen suites run unchanged in four fixtures (conformance, clean target, bootstrapped, and updated from the release below it), and the test *counts* are asserted against `tests/support.py`'s `CI_SUITES` (or the lock's entry) — a vanished or silently skipped test fails. |
| A clean target behaves like the release | The bootstrapper's own output runs the frozen suite; its failure set must *equal* `tests/portability_exceptions.json`'s entry for that version — a new unportable test fails the build rather than being absorbed. |
| Every tested version carries its records | `TestPinnedVersionsCarryTheirRecords`: the exceptions' `by_version` keys are the pins, and `CI_SUITES`' keys are the tested set (pins plus the lock), whose lock-only entries carry their counts and exceptions in the lock or the manifest, so a release cannot be tested without them. |
| The real update path works | `test_update_path.py` bootstraps the release below the newest, updates it through the CLI, and runs the newest frozen suites in the result (the `updated` fixture). |
| Updates preserve local work | A second release is synthesized so the release-to-release path is exercised for real: added, changed and dropped files, with live work-item state written through the installed module and compared byte-for-byte afterwards. |
| A damaged release cannot be installed | A release copy is tampered with and every install path is asserted to refuse it, with the target left untouched. |
| A bootstrap does not overwrite the repository's own files | A target is given its own file at a release path; the bootstrap must refuse and leave it byte-identical. |
| An interrupted operation is repairable by re-running it | `_write` is made to fail at each point in a bootstrap and at the first write of an update; the re-run must converge to a clean, verified installation with repository-local state intact. |
| A report is never given without a check | `status` on an unverified installation must not contain the word "clean"; with several releases pinned, `status` and `verify` must still grade a target against its own recorded version. |
| A merged file that lost the installer's section is not "clean" | The Workflow's ignore lines and the managed `CLAUDE.md` section are each deleted; `verify` must report both, an update must restore both, and the repository's own content in either file must survive and never be reported as drift. |
| No test reaches a release around the pins | `test_internal_references.py`'s `TestNoTestResolvesAReleaseThroughTheLayout` fails any test that names the old release-directory layout or imports the retired discovery API, and `TestNoLiteralCliEnvironment` any subprocess environment that would drop the primed cache. |

The dependency closure of `2.3.1` was derived by ablation rather than by
reading: each candidate file was removed from a disposable repository and the
frozen suites re-run. `docs/MIGRATION.md` records what that found, and the
migration-era checks (inventory closure, byte identity with the upstream tag,
reproducible extraction and authored-overlay composition) that ran until M2
retired them with the trees they checked.

## Verification execution

`python3 tests/run_all.py` is a thin shim over `tests/parallel/cli.py`. It
runs the full selection in parallel and is the one gate command. `--select`
narrows a run for development, but a targeted run is never a gate. There is
no other selection: pull requests, `main` pushes, the nightly run and every
Workflow gate run the same full one. The design record is
`docs/ai-workflow/WORKFLOW_MANAGER_ADAPTIVE_TEST_SHARDING_PLAN.md`; the
trunk model's changes are recorded in
`docs/ai-workflow/WORKFLOW_MANAGER_TRUNK_MODEL_PLAN.md`, and M2's (priming,
the tested releases, one selection) in
`docs/ai-workflow/WORKFLOW_MANAGER_PACKAGED_DISTRIBUTION_PLAN.md`, 7.

- **Priming.** Every mode but `--restore-barrier` first resolves **every
  tested version** (the pins plus `tests/tested_releases.json`) of the checkout under test into the release cache
  (`tests/parallel/priming.py`, `ReleaseCache.ensure`), in a subprocess that
  imports the checkout's own `src/` and reads its own pins, then exports the
  resolved directory as `WORKFLOW_MANAGER_RELEASE_CACHE` to discovery and to
  every unit. A version that cannot be put in the cache is `PrimingError`
  (exit `2`), naming the cache directory and the source; one primed but not
  served back by the cache (the read `support` makes) is the same error, naming
  the version, the cache and one next step. Before priming, a run that starts
  units (the local run, `--run-shard`, `--aggregate`) checks the free space of
  the filesystem its run directory is created on (`--results` when given, else
  the effective `TMPDIR`) against 4 GiB, about twice a full run's peak, and
  refuses with the path and the numbers (`TmpSpaceError`, exit `2`); a runner
  started inside a unit of an enclosing run does not repeat the check.
  `--results` moves the run directory only: frozen discovery still creates its
  release snapshot (`support.release()`) under the effective `TMPDIR`, a
  filesystem the check does not cover when `--results` is on another
  filesystem. After priming, a run needs no network, and no test fetches a
  release from a remote host: a test that runs the CLI against a release the
  cache does not hold gives it a
  `--release-source` mirror or a `--release-dir`. `support.cli_env()` carries
  the cache (and `WORKFLOW_MANAGER_RELEASE_SOURCE`, when set) into every from-scratch
  subprocess environment, so a test that moves `HOME` still reads the primed
  cache; a scratch checkout passes its own private source and cache the same
  way and never touches the real one. A unit that imports `tests/support.py`
  on a cache that lacks a lock-only release's manifest (and whose lock entry
  carries no suite counts) fails with a `LockError` naming the release, the
  cache directory and `python3 tests/run_all.py --list`, which fills it.
- **Tested releases.** The tested set is the pins plus the releases in
  `tests/tested_releases.json` (the lock: published after the last pin, with
  digests and, until the manifest carries a `conformance` block, the frozen
  suite counts and portability exceptions; maintained by
  `tools/release_lock.py`, never read by the CLI or shipped in the wheel).
  `WORKFLOW_MANAGER_TESTED_RELEASES` overrides the lock file: the nightly's
  plan job writes a lock with the newest published release added and the
  other jobs read it, so the nightly tests a release the night it appears,
  with no commit. `tests/support.py` derives `NEWEST_RELEASE` (the
  highest tested version) and `UPGRADE_FROM` (the one below it, or `None`
  with one) from that set, and `support.release(v)` returns a verified snapshot through
  the cache, memoized per process. Only `NEWEST_RELEASE`'s frozen suites run,
  in four fixtures: `conformance`, `target`, `bootstrapped`, and `updated`
  (bootstrap `UPGRADE_FROM`, commit, `update` to the newest, commit). Every
  older pinned release is immutable and was tested once, when it was built;
  its `CI_SUITES` counts and portability exceptions stay as frozen records.
  A new lock entry moves the matrix to the new release with no renamed class.
Test runs and the wheel proof default to `WORKFLOW_MANAGER_PINNED_ONLY=1`, so
no test discovers by accident, and the runner fails a run that adds a
discovered entry to the primed cache. The one exception is this checkout's
own `verify` (the wheel proof's and `TestManagedWorkflowUntouched`'s) when
its installation records a tested release that has no pin:
`tested_releases.self_verify_env` turns discovery on with a local directory
holding only that release's assets, copied from an entry the release cache
already holds complete under the lock's digests, and a private cache, so the
proof is still the tested set, offline, and a release outside it is refused as
unpinned (#56). It never fetches: it needs the tested set primed first (the
runner's priming; `tools/release/package.py` primes before its proof), and a
missing or invalid entry fails, naming `python3 tests/run_all.py --list`.
- **Inventory.** The atomic units are host test classes
  (`test_x.py::Class`) and, for the frozen conformance matrix, frozen
  classes (`frozen:<version>/<fixture>/<suite>.py::Class`; a unit id keeps its version,
but a *timing key* does not, see below). Discovery is
  deterministic and imports without running anything. A frozen suite whose
  class total differs from its pin is a hard error, so a vanished test
  cannot shrink the inventory quietly.
- **Plan.** The planner assigns units to `n` shards by longest processing
  time first, using `tests/parallel/timings.json`. It chunks an oversized
  frozen suite at class granularity, and never splits one class. Every
  chunk of a frozen suite builds its own fresh fixture repository. The
  plan must partition the selection exactly (no unit missing, none twice),
  and the partition is checked when the plan is written, when a shard
  runs, and when results are aggregated.
- **Phases.** Phase A runs every shard's chunks. It starts with A0: each
  declared exclusive unit alone, one at a time. Phase B then runs the four
  matrix host classes (one per fixture) in merged mode. They assert over the frozen chunks'
  records, merged against a context built from the plan and never from the
  records. A merge that is incomplete, duplicated or foreign is refused.
  One implicit check does not carry over. In direct mode,
  `test_the_fixture_state_file_is_the_clean_template` and
  `test_the_target_carries_no_upstream_host_document` read the fixture
  after all seven suites ran in it, so they also caught a suite writing
  into its state file or host documents. In merged mode they read a fresh
  repository, and per-chunk residue is measured only for `bootstrapped` and
  `updated`.
  The plan's E-MRG-3 measured every suite's full residue at CP2 and found
  none unclassified, but nothing re-checks it on later runs.
- **Resources.** `tests/parallel/resources.json` declares the units that
  must not overlap anything and the guarded trees each one may write. Today
  it declares none (`resources: {}`, `exclusive: {}`); its `orphan_sources`
  are described below.
- **A stray ancestor `.git` cannot turn a change red.** The runner gives
  every chunk a Git discovery ceiling (`GIT_CEILING_DIRECTORIES`) at its
  private `TMPDIR`, so Git never ascends into the shared `/tmp` from a
  test's scratch; `support.pinned_env` forwards it to the `workflow_manager`
  CLI subprocesses host tests start. The product's own `.git` walk
  (`compatibility._has_dot_git_above`) is path-based, asks no Git, and stays
  fail-closed; a test that needs a plain directory bounds it with
  `support.no_repository_above`. One limit remains: a CLI subprocess run
  against a plain directory still meets the unbounded walk, so such a test
  creates its directory where no ancestor can hold a `.git`.
- **A chunk runs with `gh` telemetry off.** `isolation.chunk_env` sets
  `GH_TELEMETRY=false` and `DO_NOT_TRACK=1`, overriding anything inherited
  from the parent shell or CI runner. A real `gh` otherwise starts a detached
  `gh send-telemetry` that outlives the chunk, and the orphan check rejects
  it. A caller's explicit `extra` environment may still override them. An
  orphan exception in `orphan_sources` is not the remedy for it.
- **Timing data is not Workflow state.** `timings.json` only orders and
  balances work. It never selects, adds or drops a test. Observed timings
  go to a per-user cache outside the checkout.
  `--update-timings --profile local|ci` folds them into the committed
  file, which is the only working-tree file the tooling writes.
- **Exit codes.** `0` is all green. `1` means a test failed. `2` is an
  infrastructure fault: incomplete or foreign results, a digest mismatch, a
  refused merge, a killed or recordless chunk, a repository-integrity
  violation, a held run lock, a refused root run, a usage error, an
  undeclared orphaned process (`OrphanProcessError`), a Linux chunk whose
  orphan check was unavailable (`OrphanCheckUnavailableError`), a declared
  frozen unit sharing a chunk (`OrphanDeclarationError`), a missing or
  invalid orphan report (`bad_orphan_report`), or a refused Git config
  environment (`GitConfigEnvError`); see "Orphaned processes" below. When a
  run has both, `2` wins, and every observed failure is still listed. Each
  failure in the report carries a one-line reproduction command.

**CI.** `.github/workflows/ci.yml` runs on every pull request, every push
to `main`, a nightly `schedule` (`17 3 * * *`, the default branch) and on
dispatch, and calls the reusable `.github/workflows/tests.yml` (`Tests`; see
"GitHub Actions layout" below), which holds the test jobs. Its `plan` job
writes the plan, and the
plan's shard list becomes the `shard` matrix; nothing in the file names a
shard. Each shard job runs one shard (`--run-shard`) and uploads its
results. A shard runs its exclusive chunks first and alone (A0), then its
shared chunks on every CPU of its runner (4 on a public-repository Linux
runner), as worker threads pulling from one shared queue ordered longest
estimate first, so the shard balances itself whatever the estimates. It
reuses the local pool's per-chunk machinery (`Engine.run_one`: timeout, leak
check, Git isolation, barrier and snapshot). Each chunk runs exactly once.
The worker count is every CPU, or `WM_SHARD_WORKERS`, and is recorded in the
shard's summary (`workers`) and report. The planner caps CI at 6 shards
(`ci_max_shards`; the account's free plan allows 20 concurrent jobs across all
repositories), and the `shard` job `needs: [plan, package]` with
`if: !cancelled() && needs.plan.result == 'success'`, so shards start after
the 20-second `package` job and at most 6 jobs run at once (the matrix's
`max-parallel: 6` holds a larger `shards` dispatch to six at a time); a failed
`package` does not stop the shards, and `aggregate` still fails on it. The
`aggregate` job verifies every result against the plan, runs
phase B and reports. Every file the tooling writes lives under
`$RUNNER_TEMP`. In every job that runs tests, and in the `package` job, the
step that runs them sets `WORKFLOW_MANAGER_RELEASE_CACHE` to
`${{ runner.temp }}/workflow-manager-releases` (a step-level `env`: GitHub has
no `runner` context in a job-level one, and rejects the whole workflow for
it), and the job restores that directory with `actions/cache`, keyed on the hash of
`src/workflow_manager/published_releases.json`, before priming; a normal run
downloads nothing. The dispatch input
`shards` overrides the count, so `shards=1` is the single-shard reference,
which the policy below restricts. The managed `workflow-conformance.yml` is
a separate, installed file, and it is not a required check: `workflow-manager
update` owns it and may rename its job.

- **One selection.** Every event plans the full selection; the `plan` job's
  only output is the shard list.
- **One required test check.** `aggregate` keeps its name whatever the shard
  count. tests.yml's `aggregate` job needs `plan`, every `shard` and the
  `package` job, runs `if: always()`, and its first step fails, naming the
  job, when `plan` or `package` did not succeed. Its exit code is the
  verdict; called from ci.yml it reports as `tests / aggregate`. The
  required check is ci.yml's own `aggregate` job: no `name:`, `needs:
  [tests]`, `if: always()`, and one step that fails unless the
  `tests` call succeeded. The repository's required checks are `aggregate` and `PR title`'s
  `Conventional Commit title`, both from the GitHub Actions app
  (`.github/repository/ruleset-main.json`).
- **Packaging on every run.** The `package` job builds and verifies the
  wheel and sdist exactly as a release does (`tools/release/package.py
  --version 0.0.0+ci`), so a packaging break fails the pull request, not the
  release.
- **Concurrency.** The group, on ci.yml only, is
  `ci-<event>-<ref for a pull request, else sha>`, and
  only pull requests cancel in progress. A newer push to a pull request
  cancels its stale run; a `main` push, a nightly or a dispatch run gets its
  own per-commit group and is never cancelled.
- **Nightly.** The `schedule` run is the full selection of the default
  branch. A red nightly shows on the README's badge and in the Actions tab;
  nothing opens an issue. Its release-cache key is the pull-request key plus
  a suffix from `tools/lock_digest.py`: nothing while the nightly's lock
  equals `tests/tested_releases.json` (parsed, so formatting is irrelevant),
  so it hits the entry the `main` push run saved and saves nothing, and `-`
  with the first 16 hex digits of the lock's canonical SHA-256 once a release
  is new, so that night saves one entry and later nights hit it. `plan`,
  `shard` and `aggregate` compute the suffix; `package` primes only the
  committed set and keeps the unsuffixed key.
- **Release.** ci.yml's `build-and-publish` job calls
  `.github/workflows/build-and-publish.yml` on a push to `main` or a dispatch
  of `CI` on `main`, after `aggregate` succeeded in the same run, so the
  revision is validated once and released from that validation; see
  "GitHub Actions layout" below and `docs/RELEASING.md`.

**GitHub Actions layout.** `.github/workflows/` holds three workflows of
this repository's own, each runnable by hand, plus the managed one:

| file | `name` | role |
| --- | --- | --- |
| `ci.yml` | `CI` | The entry point: `pull_request`, `push` to `main`, the nightly `schedule` and `workflow_dispatch` (`shards`, `dry-run`). It holds the run's concurrency group and three jobs: `tests` (calls `tests.yml`), `aggregate` (the required check) and `build-and-publish` (calls `build-and-publish.yml` with `validated: true` and the dispatch's `dry-run`, only on a push to `main` or a dispatch on `main`, `needs: [aggregate]`). Tests run first; the release only after them. |
| `tests.yml` | `Tests` | Tests and checks only. Reusable (`workflow_call`) and dispatchable (`workflow_dispatch`), both with the `shards` input: the `plan`, `shard`, `package` and `aggregate` jobs described above. Its `schedule` guards see the caller's event, so a nightly call runs the nightly wiring. It has no concurrency group: a called workflow whose group equals its caller's deadlocks. |
| `build-and-publish.yml` | `Build and publish` | Building and publishing only. Reusable and dispatchable, with the boolean inputs `dry-run` and `validated`: the one `release` job and every release gate. |
| `pr-title.yml` | `PR title` | The `Conventional Commit title` check. |
| `workflow-conformance.yml` | | Managed: installed by `workflow-manager` from the Workflow release, never edited here. |

- **Why `aggregate` is a job of ci.yml.** A job reached through `uses:`
  reports as `<caller job> / <called job>`, so tests.yml's own
  aggregation reports as `tests / aggregate` (and the release job as
  `build-and-publish / release`). The ruleset requires the exact context
  `aggregate` (`.github/repository/ruleset-main.json`), so ci.yml keeps a
  job with that id and no `name:` that fails unless the `tests` call
  succeeded. Moving it into a called workflow would change the context and
  lock every pull request out. No required check names a called job, so
  renaming the caller jobs (`validate` to `tests`, `publish` to
  `build-and-publish`) changes no required context.
- **Permissions.** Every workflow's own permissions are `contents: read`.
  Only build-and-publish.yml's `release` job holds `contents: write` (and
  `actions: read`, to download the target run's plan), and ci.yml's
  `build-and-publish` job grants the same two, because a called workflow
  cannot exceed its caller job's permissions.
- **Validated and unvalidated releases.** A called workflow's `github`
  context is its caller's, so `github.event_name` alone cannot tell a
  dispatch of `CI` (which ran the tests) from a dispatch of `Build and
  publish` by hand (which did not). The `validated` input does: the release
  counts its trigger as validated when `github.event_name !=
  'workflow_dispatch' || inputs.validated == true`. ci.yml always passes
  `validated: true`, because its `aggregate` succeeded in the same run. Then
  the trigger is the CI run itself, validated by `needs`, and
  `resolve-target --trigger-validated` counts it as a green push run (the
  run is still in progress, so the completed-run list cannot hold it). A
  direct dispatch keeps `validated` false: nothing validated the run, the
  target must be a completed, successful push run of `ci.yml`
  (`release.py`'s `VERIFY_WORKFLOW`), and a guard step, run exactly when
  the trigger is not validated, fails the job when `resolve-target` fell
  back to the dispatch's own run. `validated` is ci.yml's alone: a direct
  dispatch that sets it fails its first step, which admits it only when
  `github.workflow_ref` (the caller's) is this repository's `ci.yml`. Every
  release runs only on `refs/heads/main`. `dry-run` runs every gate and the
  build and skips only `gh release create`; `CI`'s own `dry-run` input
  passes through, so a dispatch of `CI` can prove the whole path after the
  tests.
- **Six runners at most per run.** One `CI` run holds at most six jobs at
  once: `plan` and `package` (two), then the shards, which need both (the
  planner's `ci_max_shards` is 6, and the matrix's `max-parallel: 6` caps
  a larger `shards` dispatch), then tests.yml's `aggregate`, ci.yml's
  `aggregate` and the release, one at a time. The cap counts CI's own jobs;
  a pull request's `PR title` and `Workflow conformance` runs are separate
  workflows. `tests/test_parallel_runner.py`'s `TestCiConcurrentJobs`
  computes the peak from the `needs` graph.
- **Shared workflows considered.** `RodrigoFAbreu/action-workflows`
  publishes reusable workflows; none does exactly what this repository's
  do, so none is used. Its `python-tests.yml` runs `python -m unittest
  discover` in one job; this repository's suite runs through its own
  sharded runner (`tests/run_all.py`: the plan, the shard matrix, the
  frozen-matrix merge and the release cache). Its `pr-title.yml` checks the
  title's form only, and its job would report as `<caller job> / Validate PR
  title`, not the required `Conventional Commit title`; this repository's
  `pr-title.yml` runs `tools/release/release.py check-title`, the grammar
  and release-impact table the release computes versions from, so it stays
  repository-owned. Its own `pr-check.yml` and `validate.yml` are that
  repository's callers (a title check of its pull requests, an
  `actionlint` of its own workflows), not reusable. The rest build or test
  Java, JavaScript, npm packages, GitOps resources or container images.

**Measured before M2 (the sharding milestone's CP7, and at its post-review
head `2b4c0fd`, 2026-09-27),** when the full selection re-ran the frozen
suites of all five releases (about 25,700 tests). 16 CPUs locally,
`ubuntu-latest` with Python 3.12 in CI. After M2's removal the full
selection is 1,409 units and 8,737 tests, 259 s locally at 8 workers (M2's
CP6 gate); the table below is kept as the sharding milestone's record.

| run | wall |
| --- | --- |
| local serial (`--jobs 1`) | 2421 s (CP7); 2374 s (`2b4c0fd`) |
| local default (8 workers) | median 411 s (CP7); 389 s (`2b4c0fd`) |
| local `--jobs 16` (10/10 green in a row) | median 308 s |
| CI single shard | 110.8 min |
| CI 16 shards | 8.0 min median without GitHub's queueing, 9.3 min with it (CP7); 7.6 / 8.2 min (`2b4c0fd`) |
| CI 19 shards | 6.9 min median without GitHub's queueing, 9.7 min with it |

Plans balance perfectly on paper, so wall time is bound by total work (about
3,400 s locally at 8-way contention, about 6,200 s in CI). In CI it is also
bound by hosted-runner speed variance of about 0.7-1.1x between shards of
equal predicted load. The 5-minute CI target needs about 24 shards, above
the Free plan's 20 concurrent jobs, which cap this account at 19. The
timing sources are recorded in `tests/parallel/timings.json`, keyed without
the Workflow version (`timing_key` strips it from a frozen unit id), so a new
release's classes inherit the estimates of the same class in the previous one
and a lock bump does not orphan the history. Refresh them
from new runs with `--update-timings` when reports keep listing `timing
drifted` or `timing defaulted` units, or after adding or reshaping tests
enough to move the plan. A refresh is a large, reviewable diff, so fold one
batch of runs at a time, not every run. A multi-class chunk yields only its
group overhead, so per-class numbers come from a run planned one class per
chunk.

A fold counts a unit's stored estimate as its oldest samples, so folding a
fresh run into numbers that are stale by many releases pulls the result back
toward them. For a refresh, fold in a scratch checkout whose
`profiles.ci.units` is emptied first, from the runs of at least three
one-class-per-chunk dispatches (a throwaway branch with
`target_shard_seconds` set to 0.01 in `tests/parallel/config.json`, run with
`workflow_dispatch`), downloading each run's `results-*` artifacts, then
check that the planner lists no unit under `timing defaulted` except the
matrix host classes. The fold reads the shards' timing histories and frozen
records; the aggregate job's phase B writes no timing history, so those
classes keep the `other_profile` estimate, which only the aggregate job's own
packing uses, never a shard's.

*Note, 2026-10-11:* the CI rows above, and the 16- and 19-shard figures, were
measured with one worker per shard. Since then a shard runs on every runner
CPU and CI plans 6 shards (see **CI** above); the table is the record of the
earlier design and is not re-measured.

Against the plan's section 7, P-3 (CI under 5.5 min) is documented as
unreachable under the 20-job cap, per its own clause. Two misses are
recorded as **accepted deviations, pending the user's confirmation**:
- P-2: serial 1.120x the pre-sharding baseline at CP7, and 1.098x at
  `2b4c0fd`. Like-for-like, excluding the runner's own new test module, it
  is 1.086x and 1.063x.
- P-5 CI: prediction is within +/-25 % in 2 of 5 runs, or 5 of 5 excluding
  GitHub's queueing. Shard balance is within 1.15 in 3 of 5 runs.

`docs/ACTIVE_MILESTONE.md`'s CP7 has the numbers.

**CI cost (`D-CI-Cost`).** GitHub bills nothing for these runs, because the
repository is public. On a private repository, a full run would bill about
113-121 runner-minutes at 16-19 shards (each job rounded up to whole
minutes), against 112 for the single-shard reference.

**Serial and single-shard runs are exceptional evidence.** Normal
full-suite verification, every gate included, uses the default sharded path:
`python3 tests/run_all.py` locally, and the `ci.yml` pipeline (its
`tests.yml` call) at its configured shard count in CI. Forcing one worker or one
shard for the full suite, with `--jobs 1`, `--plan-only --shards 1`, the CI
dispatch input `shards=1` or anything equivalent, adds no coverage. It runs
the same selection under the same exit contract, only slower (about 40 min
locally and 110 min in CI). It is therefore never a routine confidence
rerun, and never a quiet substitute for the sharded path. Run it only when:

1. the active approved plan or an acceptance criterion explicitly requires
   serial or reference evidence (the sharding milestone's P-0/P-2, for
   instance); or
2. there is a concrete debugging need to compare serial and sharded
   behaviour, such as a failure that appears in only one of them.

A targeted `--jobs 1 --select ...` run for a narrow check is ordinary
development and is not covered by this rule.

**Reuse equivalent evidence rather than re-running it.** When a plan asks
for serial evidence and an equivalent serial run already exists, cite that
run. The two are equivalent when all of these hold:

- both runs are `evidence: full selection` with the same `selection_digest`
  and `tests_digest`;
- the cited run's own `verdict:` line was the one the gate needs (`exit 0`
  for a green gate). Neither digest records a verdict: a red run and a
  green run of the same selection carry identical digests;
- nothing that affects what the suite tests or how it runs has changed
  between the two `head` commits. That means `src/` (the pins included,
  which fix the releases tested), `tools/`, `scripts/`, the test modules and
  their data (`tests/portability_exceptions.json`), and the
  runner itself (`tests/run_all.py`, `tests/parallel/`, `tests/support.py`,
  `tests/frozen_runs.py`), plus, for CI evidence,
  `.github/workflows/ci.yml` and `.github/workflows/tests.yml`. Check with
  `git diff --stat <evidence head>..HEAD`. One narrow exception: a change
  confined to `tests/parallel/timings.json` still counts as no change when
  the evidence run's plan is unchanged by it -- the same profile and worker
  or shard count give the same `n` and the same chunks (ids and members) in
  the same shards at both heads. Check it by diffing those fields of
  `--plan-only` output at the two heads, and record that you did. Estimates
  only order and balance work, so an unchanged plan runs the same chunks
  the same way; a changed one does not qualify, even if only the chunking
  moved;
- the criterion does not explicitly demand a fresh measurement.

`tree_digest` is deliberately *not* on that list. It moves with any change
to the tree, so workflow-state bookkeeping, review records, documentation
or unrelated metadata would invalidate it, and by themselves those changes
never force another serial run. The evidence becomes stale, and a fresh run
is required, when any of the following changes:

- implementation code that affects tested behaviour;
- the inventory or the selection (a digest moves);
- the test execution semantics, or the serial runner itself;
- the criterion, which now demands a fresh number;
- anything else that concretely makes the old run no longer equivalent.

When you reuse a run, record the original run's identifier (its results
directory, or its CI run URL), its `head` and its verdict. Record its
`selection_digest`, `tests_digest` and test count, taken from the report's
`evidence:` line or `results.json`'s `identity`. Also record why it is still equivalent for the
current gate: the diff between the two heads and why it does not matter.
Every run prints that `evidence:` line and stores the same fields in
`results.json` (a CI shard stores them in its `shard-<k>.json`), so a later
gate can cite a run instead of repeating it.

This policy only removes redundant execution. It never weakens an explicit
acceptance criterion. It never hides a discrepancy between serial and
sharded results, which is itself a finding to investigate. It never reuses
evidence across materially different implementation or test states. A
required fresh serial run that exceeds a controller's drain or detach limit
is declared as an explicitly long-running operation, under the
Controller/Workflow protocol. It is never silently swapped for the sharded
path, nor the sharded path for it.

**The guarded trees are read-only while a run is live.** Every mode takes a
per-worktree run lock (`<git dir>/wm-verify/run.lock`). A run that
executes tests also removes write permission from every directory under
`src/` and `tools/`. File modes are never
touched. This makes an undeclared test that creates, deletes or renames
something there fail by name. It also makes those trees read-only to you
until the run ends. Saving a new file there fails with `EACCES`, and so
does an editor's atomic-rename save, or a `git checkout`/`switch`/`stash`/
`pull` that touches them. A branch switch can be left half-applied. The
run restores the original modes when it ends, including on `SIGINT` and
`SIGTERM`, and also when the run was started with `SIGINT` ignored (a `&` job
of a non-interactive shell): the run installs its own handler for both.
The same handler covers all three modes (a local run, `--run-shard` and
`--aggregate`): each installs it through the one shared
`_install_signal_handlers`.
After a `SIGKILL`, the next run restores them first. Or run
`python3 tests/run_all.py --restore-barrier`, which refuses while any
process of the killed run is still alive. A failure to remove the run's
temporary directory after the report is a warning on stderr, never the exit
code.

The release cache lives outside the checkout, is shared by every checkout on
the machine and must stay writable for priming, so the barrier does not cover
it. Its integrity does not rest on the barrier: no test writes the shared
cache (the cache tests each use a temporary one), every hit re-verifies
against the pins, and every use goes through a verified snapshot. The worst
case of a mutated entry is a discarded entry and a refetch, or offline a loud
`ReleaseUnavailableError`, never a run on wrong bytes.

A before/after snapshot of the tree, ignored files under the guarded trees
and `tests/` included, catches persistent changes. A static lint over
`tests/*.py` catches the writer patterns that neither the barrier nor the
snapshot sees. One gap remains: a transient in-place overwrite by code the
lint cannot see.

**Limitation: the barrier propagates into copies.** `shutil.copytree`
copies directory modes. So a copy of a guarded tree made during a run
arrives with read-only directories. Overwriting an existing file in the
copy works. Creating, deleting or renaming inside it fails with `EACCES`,
which is a false failure caused by the barrier. No test does this today. A
future test that needs to must restore `u+w` on its own copy first.

**Orphaned processes.** Git 2.55 detaches automatic maintenance
(`gc --auto`, `maintenance run --auto`) after commits, and the detached
process leaves the chunk's process group, so the runner's group kill misses
it. It is re-parented to the nearest subreaper, which under a Workflow
Controller is the Controller. A full run with the default Git config handed
42,158 orphans to an outer probe, and under Controller `1.3.0` they became
zombies until they filled the per-user process limit. The design record is
`docs/ai-workflow/WORKFLOW_MANAGER_TEST_CLEANUP_PLAN.md`. Two layers switch
the maintenance off at the source, and a leak check fails any run that still
orphans something.

- **The settings.** `THROWAWAY_GIT_CONFIG` in
  `src/workflow_manager/fixture.py` holds `maintenance.auto=false`,
  `gc.auto=0`, `maintenance.autoDetach=false` and `gc.autoDetach=false`.
  Nothing writes them outside a throwaway repository, a chunk's environment
  or the run's own directory. The global and system Git config are
  never touched.
- **The environment layer** (`isolation.chunk_env`). Every chunk's
  environment appends the four pairs to the `GIT_CONFIG_COUNT` series. The
  parent's entries are kept, and a pair is appended only when the key's last
  inherited value differs (keys compare case-insensitively) or an include
  in the series comes after it. A malformed
  series, or a `GIT_CONFIG_PARAMETERS` that sets one of the keys, includes
  a file (`include.path`, `includeIf.<condition>.path`) or cannot be
  parsed, is refused as `GitConfigEnvError` (exit `2`), because
  `GIT_CONFIG_PARAMETERS` outranks the series. An include in the series
  itself is kept. Git expands it where it stands, so all four pairs are
  appended after the last one and win. The executor also builds
  `<run_dir>/git-template/` once per run, from Git's default template plus
  a `config` holding the four keys, and sets `GIT_TEMPLATE_DIR` to it, so
  every repository a chunk initialises or clones carries them in its own
  local config. This layer reaches the frozen suites'
  own repositories, and it also reaches the frozen engine's scratch evidence
  clone, whose named test runs Git with a `PATH`-only environment. A suite
  that starts Git without any `GIT_*` variable gets neither the series nor the
  template. For it the executor writes the four keys into
  `<run_dir>/git-config-home/git/config` too, and `XDG_CONFIG_HOME` names
  that folder.
- **The per-repository layer.** `configure_throwaway_repo(root)` writes the
  keys into one repository, and `init_git_repo` calls it. Every host
  `git init` is an `init_git_repo` call, and every clone is followed by
  `configure_throwaway_repo` on its destination, so a direct run outside the
  runner is covered too. `test_orphan_processes.py`'s `TestRoutingCheck`
  statically checks every `init`/`clone` site in the host test modules, the
  runner and `src/workflow_manager/`, bound to the repository the site
  creates. A new site that bypasses the
  helpers fails the suite, unless it is in the check's reasoned exemption
  list.
- **The leak check.** Each chunk runs under `tests/parallel/reaper.py`, a
  stdlib-only wrapper (`python3 -I -S -B`) that makes itself a child
  subreaper and starts the chunk as its only child. Every orphan the chunk
  leaves is re-parented to the wrapper, which records it (its command line,
  or `[<comm>]` when that reads empty, as it does for Git's detached
  maintenance) and reaps it. After the chunk exits it waits for at most
  5 s, stopping at once when nothing is left, then kills and reaps the rest
  in a loop until none remains. It writes
  `<run_dir>/orphans/<chunk>.json` and exits with the chunk's own status,
  so the chunk's outcome is classified as before. Reaping lives in the
  wrapper, never in the runner, because the runner waits for its own
  children by pid and a reaper there would steal their exit statuses.
- **The verdict.** An undeclared orphan is an `OrphanProcessError` naming
  the chunk and the orphans' labels. A report that is missing, unreadable,
  another chunk's or inconsistent with the wrapper's exit is
  `bad_orphan_report`, never "no orphans". On Linux, a chunk whose wrapper
  could not run the check is `OrphanCheckUnavailableError`, decided on the
  report's own `platform`. On other platforms the report prints `orphan
  check: unavailable on this platform` and the run can still pass. All
  three apply in local, `--run-shard` and `--aggregate` modes, since a
  chunk's orphans travel in its `ChunkResult`. The report prints `orphan
  check: on`, and it lists every tolerated orphan by chunk.
- **Declared sources.** `tests/parallel/resources.json`'s optional
  `orphan_sources` maps an exact unit id, host or frozen, to a non-empty
  `reason`. An unknown unit is a schema error. A frozen key may write the
  release as `*` (`frozen:*/<fixture>/<suite>::<Class>`): it expands to that
  class in whichever release the run selects, so a lock that moves the
  matrix needs no edit here, and a key that matches no unit is as much a
  schema error as an unknown one, unless the key carries `"optional": true`, which declares a class a later release introduced and is simply unused in an older inventory. Only a chunk that contains a
  declared unit has its orphans tolerated. A declared frozen class
  therefore runs in a chunk of its own (`<group>#<Class>`), and a chunk
  that mixes one with another unit is `OrphanDeclarationError`. The policy
  is to fix an orphan from this repository's own code at the source, and to
  declare it only when orphaning is the test's subject. An orphan from
  frozen code is declared with its class named. A declaration that
  tolerated nothing in a run is listed as unused. Today there are thirteen
  declarations: five host classes that kill chunk groups on purpose, and
  two frozen classes in the selected release's four fixtures:
  `TestStateLock`, whose `multiprocessing` forkserver (the default on
  Python 3.14) outlives its chunk, and `TestProgramTable` (since 2.29.24),
  whose short `bash` runs can end before their own process substitution
  has.
- **Whole-run use.** The same wrapper measures a whole run:

  ```bash
  python3 -I -S -B tests/parallel/reaper.py --report <file> --chunk-id whole-run -- python3 tests/run_all.py
  ```

  Its report lists every orphan that escaped the per-chunk wrappers. At
  the test-cleanup milestone's CP3, a full run under it, with no
  `GIT_CONFIG_*` exported, listed none, against 42,158 at the milestone's
  base. None of the orphans the per-chunk wrappers reaped was Git
  (`docs/ACTIVE_MILESTONE.md`, CP3).
- **Residuals.** On timeout, interrupt or `SIGKILL`, a chunk's wrapper
  dies with it, as does a wrapper whose own fault path cannot finish its
  kill loop. Orphans adopted after that go to the next subreaper up. The
  runner's own Git calls, the plan step and `prepare_merge` run outside
  any wrapper; they start no detached work. The check is off on non-Linux
  hosts, and says so. Code that runs `git init` or `git clone` under an
  environment it builds from scratch gets neither layer. No such site
  exists in this repository's code, and the leak check fails the run if a
  frozen one ever orphans. The managed `workflow-conformance.yml` runs the
  installed suites outside the runner, in CI only.

## Squash merges and the installed Workflow

`main` takes only squash merges, so once a milestone's pull request merges,
its branch commits (plan approval, checkpoints, bundle-generation records,
technical approval) become unreachable after the branch is deleted and
garbage-collected. That is safe for the installed Workflow `2.6.0`,
established by `workflow-manager-trunk-model`'s CP6 (its record is in
`docs/ACTIVE_MILESTONE.md`):

- **Static audit.** Every git history or object read in
  `scripts/workflow_state.py` and `scripts/workflow_fingerprint.py` is
  branch-local (it runs on the active item's own branch, before the merge),
  reads state *content* (reachable commits only, never a recorded SHA), or
  is legacy/cross-worktree only. None resolves a SHA a completed item
  records. The one loop over every work item that touches git
  (`validate_state(repo_root=)`) reads each item's registry in the working
  tree, which the squash keeps. `workflow-manager verify` reads no history.
- **Tested.** `tests/test_squash_merge_compat.py` drives an item to
  `MILESTONE_COMPLETE` in a disposable repository, squashes its branch onto
  `main` with a blank body, deletes the branch, expires the reflog and
  prunes, then, in the repository and in a fresh clone, requires the state
  to validate, the item's id to be refused for reuse, a new item to be
  planned, approved and implemented, and `workflow-manager verify` to be
  clean.
- **Checked once on this repository.** A scratch clone with
  `workflow-manager-adaptive-test-sharding`'s branch squashed and pruned
  passed the same assertions under `2.5.1` and after an update to `2.6.0`.

Two limits, neither a problem today. Calling `implementing_entry_reachable`
or `complete_work_item` on an already-completed item fails closed; no
command does. And the dormant `D-Legacy` import path
(`verify_legacy_branch_reconciliation`) needs a `LEGACY_READY` item's
reviewed commit to be an ancestor of `HEAD`, so a legacy branch integrated
by squash could never be promoted; this repository has no such item.

## Extension points

The bootstrapper is deliberately small. These are the seams later Workflow
Manager functionality and Controller integration are meant to build on, rather
than reaching into the internals:

| Seam | What it gives a caller |
|---|---|
| `Release` | A release tree, verifiable from its own manifest. Every `Release` a command installs from is a private, pin-verified snapshot. |
| `Release.installable(profile)` | The install set — payload plus release-owned templates. `bootstrap`, `update` and `drift()` all read it, so they cannot disagree about what the release owns. A new profile is one entry in `_PROFILE_CATEGORIES`. |
| `load_pins()` / `ReleaseSource` / `ReleaseCache.resolve()` / `local_release()` | Which releases are published (pinned, or discovered from the source), and a verified `Release` for one of them, from the cache or from a local directory. Adding a release is publishing it. |
| `build_package()` / `extract_package()` | The package format, for any producer of releases; `workflow-manager package build`/`verify` expose it to the `workflow` repository's own release job. |
| `Installation` | What a repository has, as data. A Controller asking "which of my repositories are on which release" reads these files; it does not need to inspect trees. |
| `drift()` / `verify()` | A structured answer (`Drift(path, kind, detail)`), not a printed report, covering release-owned, generated and merged content alike. Fleet-wide health is a loop over targets. |
| `Status.verified` | Whether a report was actually measured against a release. A fleet view that treats "unverified" as "healthy" is the bug this field exists to prevent. |
| `update()` | Returns the new record and the list of changes. Safe by default: it refuses rather than discarding local edits, so an orchestrator does not need its own guard. |
| `build_target_repo()` / `build_conformance_repo()` | Disposable repositories from a release. Any new operation can be proven against one before it touches a real consumer. |

Deliberately absent: orchestration across repositories, scheduling, rollback
history beyond `update()`'s symmetry, and any notion of a "real" consumer.
Those are Controller concerns, and building them here would fix decisions that
should stay open.

### What a new Workflow release needs

A Workflow release is built, tested and published in the `workflow`
repository (`RodrigoFAbreu/workflow`), as three release assets per version
(see "Packages, pins, source and cache" above). The Manager needs **nothing
here** to install it: discovery finds it, its `SHA256SUMS` verifies it, and
its manifest's `manager` block (`docs/release-metadata.md`) supplies what the
Manager used to hard-code per release. `bootstrap`, `update`, `doctor` and
`update --dry-run` already mean the newest usable release, and `status` and
`verify` already resolve a target's own version, so a new release changes no
code and no command line.

To have the Manager's own tests cover it, a non-releasing `chore:` pull
request adds it to `tests/tested_releases.json` (`python3
tools/release_lock.py add V`); the nightly run tests the newest published
release without it. A Manager release is needed only when the release changes
what the manifest cannot carry: the package format, the detector vocabulary,
the metadata schema, the CLI, or the logic kept in code outside the three
tables (`RETIRED_DEFAULT_FROM`, the `2.6.0` worktree finding,
`gate_modes(governing)`). `docs/RELEASING.md` has the operator steps.

`update()` already handles files added, changed, and dropped between releases;
`tests/test_bootstrap.py::TestReleaseToReleaseUpdate` proves that against a
synthesized second release, and `TestReleaseResolution` proves the
resolution rules against a set of packaged releases.

## Authored releases (history)

`2.3.1` was extracted from a frozen upstream tag; `2.4.0`, `2.5.0`, `2.5.1`
and `2.6.0` were authored in this repository, each as a base release plus a
hand-written overlay composed by `tools/build_release.py`, with every
replaced file recording an `overlay_delta` (the base file's sha256 plus the
sha256 of a unified diff against it) and `manifest.json` recording a
`provenance` of `{"origin": "authored", "base_release", "overlay_commit"}`
next to the base's `upstream` triple. Those manifests are part of the
published packages and are unchanged, and `Installation` still copies
`provenance` into a target's record.

The composition tooling (`migration/`, `tools/migrate.py`,
`tools/build_release.py`) and the `distribution/` trees it produced were
retired by M2 (`OD-M2-4`). They remain in Git history at `ec38979`, the last
commit that carries them, and `docs/MIGRATION.md` records each release's
evidence. From `2.7` on, a release is authored in the `workflow` repository,
whose tree is the release: there is no overlay mechanism.

The downgrade posture an authored release that widens closed state vocabulary
creates is unchanged; `CLAUDE.md`'s "Adding a Workflow release" states it as an
operator instruction.
