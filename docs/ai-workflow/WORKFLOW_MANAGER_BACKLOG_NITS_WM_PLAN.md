# Workflow Manager: Restore The Two Roadmap Links In The Backlog File And Pin Them (Revision 1)

`work_item_id: backlog-nits-wm` -- `governing_workflow_version: "2.2"`

Pull request title: `docs: link the Workflow and Controller roadmaps in the backlog file header`

**Deliverable:** the comment header of `docs/backlog.yaml` carries the two roadmap
URLs its sentence "linked, not copied" promises, and a test pins them. Follow-up
of #292 (the Optional findings of the backlog-declare item). **Docs and one test
pin only: no `src/` change and no release.**
`python3 tools/release/release.py check-title` on the title above reads "valid
title: docs, release impact none".

**Work item type:** `process`. **Base commit:**
`c9537cb49a8c560e8e81fc0c9586c753ca6a42ab` (tip of `main`; Workflow 2.29.14 is
this repository's own installation, automatic gates, default "2.2").
**Branch:** `milestone/backlog-nits-wm`, bound by the Controller.
**Manager only**: nothing under `.claude/`, `scripts/`, `.workflow-manager/` or
the managed documents of `docs/ai-workflow/` is edited.
**ROADMAP:** no row of its own is written by hand. The one the backlog file
requires (the item's own entry, so acceptance can mark it done) is the only
addition, and `docs/ROADMAP.md` is regenerated from the file, never edited.
Nothing in this item runs `retention-cleanup --unattended` or any archive,
remove or prune command against a real repository.

## 1. Verification on current main

Issue #292 (open, no comments) has two points.

**Point 1 -- TRUE-FIX-NEEDED.** `docs/backlog.yaml` lines 17-19 say "The
Workflow's own plans and defects are in the workflow repository's roadmap, and
the Controller's in the Controller repository's. They are linked, not copied."
Neither URL is anywhere: grep of `docs/backlog.yaml` and `docs/ROADMAP.md` for
`RodrigoFAbreu/workflow` finds nothing. The page cannot carry them either: the
generator writes a table from the items and drops comments, so the header of the
file is the only place a link can live. The two URLs are
https://github.com/RodrigoFAbreu/workflow/blob/main/docs/ROADMAP.md and
https://github.com/RodrigoFAbreu/workflow-controller/blob/main/docs/ROADMAP.md.
`docs/ai-workflow/BACKLOG_FILE.md` ("The accepted form") allows a comment line
anywhere, and a URL in a comment needs no quoting (a comment is skipped whole).

**Point 2 -- ALREADY FIXED, no change.** `tests/test_docs.py` lines 1-6 (the
module docstring on main) already read "The command rule must never run the
Manager or start a process: the tests forbid every subprocess while it runs.
The one exception is ``BacklogPageTest``, which runs only
``scripts/workflow_backlog.py check`` (waited for, no network) to prove the
generated roadmap page is not stale." The class is at line 471 and runs the
script as a subprocess (line 481), exactly as described. The docstring names the
exception, so neither option of the issue is needed: no docstring edit, and
`BacklogPageTest` is **not moved** (so no new file, and no question of
`tests/parallel/resources.json` or a selection record; the runner discovers
`tests/test_*.py` itself and this item adds none). The point is recorded here as
stale for the closing of #292.

## 2. Decisions

* **The wording** (the sentence of lines 17-19 gains its two links, nothing else
  in the header changes):
  "The Workflow's own plans and defects are in the workflow repository's roadmap
  (https://github.com/RodrigoFAbreu/workflow/blob/main/docs/ROADMAP.md), and the
  Controller's in the Controller repository's
  (https://github.com/RodrigoFAbreu/workflow-controller/blob/main/docs/ROADMAP.md).
  They are linked, not copied." The sentence "Controller releases are installed
  ..." that follows is kept. The links are not reworded away: the pages exist and
  the sentence is true with them.
* **The item's entry** in `docs/backlog.yaml` (acceptance of an item needs its id
  in the file, `BACKLOG_FILE.md` "Items in flight at adoption", as the
  backlog-declare item did): id `backlog-nits-wm`, status `in-progress`, order 6
  (orders are unique across the file and 1 to 5 are taken), size 2, title "Link
  the Workflow and Controller roadmaps in the backlog file header and pin the
  links". Acceptance sets it `done` and regenerates the page.
* **The page** `docs/ROADMAP.md` is regenerated with
  `python3 scripts/workflow_backlog.py generate`, then `check` (exit 0). Its only
  change is the new row. It is excluded by design and not a deliverable.
* **The pin** (one new test, `test_the_header_links_both_roadmaps`, in
  `BacklogPageTest` of `tests/test_docs.py`, no process started): it reads
  `docs/backlog.yaml`, keeps the comment lines (first non-space character `#`)
  and asserts each of the two URLs is on a comment line, once. `docs/backlog.yaml`
  cannot be a protected deliverable (acceptance edits its status after the
  approval, `BACKLOG_FILE.md` "Paths"), so this test is what stands in for the
  protection of the links, as the backlog-declare plan recorded for its own file.
  Every other test, and the docstring, stays unchanged.
* **No internal id** is named in the header or the page (no milestone id, no
  issue number).
* **Stop rule:** if either URL does not exist on `main` of its repository, the
  item stops and records a finding. Both were read at planning with
  `gh api repos/RodrigoFAbreu/<repo>/contents/docs/ROADMAP.md` (read-only, no
  clone) and answered with the path.

## 3. Tests and failure-only mutations

The pin is the only test change; it fails against the base header and passes
against the new one. Failure-only mutations (scratch copy of
`docs/backlog.yaml` under `$TMPDIR` only, never the repository; the test reads
the repository file, so each is run by pointing a copy of the test module's
`REPO_ROOT` at the scratch tree; each passes the unmutated control and fails as
stated):

| Mutation | Must fail |
| --- | --- |
| `docs/backlog.yaml` at the base (no URLs) | the new pin |
| the Controller URL removed, the Workflow one kept | the new pin |
| the same URL written twice | the new pin (once) |

Existing pins stay green: `python3 tests/run_all.py --select test_docs.py` (it
carries `BacklogPageTest`, which also proves `check` is fresh after the
regeneration), the same for `test_operator_ux_docs.py` and
`test_internal_references.py`, then the full gate `python3 tests/run_all.py` once
(list first with `--list` if the release cache may lack a version).

## 4. Checkpoints

| id | name | depends_on | complexity | session_target |
| --- | --- | --- | --- | --- |
| CP1 | The two links, the item's entry and the regenerated page | - | 1 | 1 |
| CP2 | The pin of the two links | CP1 | 1 | 1 |

<!-- CP1 -->
### CP1 -- the two links, the item's entry and the regenerated page

**Files:** `docs/backlog.yaml`.

Edit `docs/backlog.yaml` as section 2 says (the header sentence, then the new
item), then run `python3 scripts/workflow_backlog.py generate` and `check`; the
regenerated page changes by the one row. Verification: `check` exits 0 and
`python3 tests/run_all.py --select test_docs.py`.
<!-- /CP1 -->

<!-- CP2 -->
### CP2 -- the pin of the two links

**Files:** `tests/test_docs.py`.

The one new test of section 2 in `BacklogPageTest`. Verification: the mutations
of section 3, `python3 tests/run_all.py --select test_docs.py`, then the full
gate `python3 tests/run_all.py` once.
<!-- /CP2 -->

## 5. Functional review

Flows are offline greps and diffs. `<base>` is
`c9537cb49a8c560e8e81fc0c9586c753ca6a42ab`. Greps name `docs/backlog.yaml`
only, so this plan's own text never matches them.

| Flow | Do | Expect |
| --- | --- | --- |
| 1 | `git diff --name-only <base> -- . ':!docs/ai-workflow' ':!.ai-review' ':!docs/ACTIVE_MILESTONE.md'` | exactly three paths: `docs/ROADMAP.md`, `docs/backlog.yaml`, `tests/test_docs.py` |
| 2 | `grep -c 'github.com/RodrigoFAbreu/workflow/blob/main/docs/ROADMAP.md' docs/backlog.yaml` and the same for `workflow-controller` | each prints 1, and each match is a line whose first character is `#` |
| 3 | `grep -n 'linked, not copied' docs/backlog.yaml` | one line, the sentence kept |
| 4 | `python3 scripts/workflow_backlog.py generate` then `python3 scripts/workflow_backlog.py check`, then `git diff --stat` before and after the generate | `check` exits 0 and `generate` changes nothing (the page was already fresh) |
| 5 | `git diff <base> -- docs/ROADMAP.md` | one added row for `backlog-nits-wm`, no removed row; after acceptance its status reads Done |
| 6 | `git diff <base> -- tests/test_docs.py` | added lines only inside `BacklogPageTest`; no removed line, the module docstring (lines 1-6) untouched |
| 7 | `git diff --exit-code <base> -- src tools docs/exit-codes.md docs/retention.md docs/RELEASING.md docs/ARCHITECTURE.md .claude scripts` | exit 0: nothing outside the declared files was touched |
| 8 | `sed -n 1,6p tests/test_docs.py` at the base (`git show <base>:tests/test_docs.py`) | the docstring already names `BacklogPageTest` as the one subprocess exception (point 2 stale) |
| 9 | `python3 tests/run_all.py --select test_docs.py`, then the same run with the Workflow URL line deleted from a scratch copy of `docs/backlog.yaml` | green on the repository; the new test fails on the scratch copy |

## 6. Risks and open decisions

* The two URLs point at the default branch of two repositories; a rename would
  break the comment, never the build. The pin checks the text, not the network
  (hermetic).
* The item's entry is the only edit of the file besides the header, and it is
  needed for acceptance; the new row appears in the generated page for the
  window the item is in flight.
* No row of `docs/TECHNICAL_DECISIONS.md` is touched. No open decision is
  finalised here.
