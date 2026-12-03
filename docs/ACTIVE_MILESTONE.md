# Active Milestone

## Milestone

**In progress.** `backlog-nits-wm` (`governing_workflow_version: "2.2"`, `process`, plan revision 1, base `c9537cb`, branch `milestone/backlog-nits-wm`): the comment header of `docs/backlog.yaml` links the Workflow and Controller roadmaps its sentence "linked, not copied" promises, and a test pins the links. Docs and one test pin only: no `src/` change and no release. Plan: `docs/ai-workflow/WORKFLOW_MANAGER_BACKLOG_NITS_WM_PLAN.md`.

- CP1 (the two links, the item's entry, the regenerated page): done, `python3 scripts/workflow_backlog.py check` exits 0 and `python3 tests/run_all.py --select test_docs.py` is green.
- CP2 (the pin of the two links): done, `test_the_header_links_both_roadmaps` in `BacklogPageTest`; the three plan mutations (base header, Controller URL removed, Workflow URL twice) each fail it and the control passes; `python3 tests/run_all.py --select test_docs.py` and the full `python3 tests/run_all.py` (16803 tests) are green.

Pull request title: `docs: link the Workflow and Controller roadmaps in the backlog file header`.

## Functional review checklist

Item `backlog-nits-wm`, plan revision 1, implementation revision 1, reviewed implementation head `3664fc7` (the code and test commit). The commits after it change only `docs/ai-workflow/WORKFLOW_STATE.json`, so the automated verification in `.ai-review/backlog-nits-wm/current/TEST_RESULTS.md` (full gate green, 16803 tests) is current and needs no rerun.

### Setup

- Run from the repository root, on branch `milestone/backlog-nits-wm`. Needed: `git` and Python 3 (standard library). No install, no network, no `gh`, `claude`, `codex` or `ssh`.
- `<base>` is `c9537cb49a8c560e8e81fc0c9586c753ca6a42ab`. Type that hash literally in every command. In zsh a shell variable followed by `:` is read as a path modifier (`$B:tests/...` breaks), so do not use a variable for it.
- Scratch copies go in a `mktemp -d` directory outside the repository, and are deleted afterwards. Flows 1 to 9 write nothing into the repository.
- Flow 10 is the only flow that needs the release cache.

### Test data

None. The flows read the working tree and the base commit.

### Flows

1. **Scope.** `git diff --name-only c9537cb49a8c560e8e81fc0c9586c753ca6a42ab -- . ':!docs/ai-workflow' ':!.ai-review' ':!docs/ACTIVE_MILESTONE.md'`. Expect exactly three paths: `docs/ROADMAP.md`, `docs/backlog.yaml`, `tests/test_docs.py`.

2. **Both links sit in the header comment.** `grep -n 'RodrigoFAbreu/workflow/blob/main/docs/ROADMAP.md' docs/backlog.yaml`, then the same with `RodrigoFAbreu/workflow-controller/blob/main/docs/ROADMAP.md`. Expect each to print exactly one line, and that line to start with `#` (it sits in the comment block above `version: 1`).

3. **The sentence is kept.** `grep -n 'linked, not copied' docs/backlog.yaml`. Expect one line, a comment, continuing with "Controller releases are installed". (Read it by its text, not its line number; the plan's line numbers are stale, optional finding F-c5323138ccea.)

4. **The generated page is fresh.** In the clone: `python3 scripts/workflow_backlog.py check`. Expect exit 0 and `{"declared": true, "fresh": true, "roadmap": "docs/ROADMAP.md"}`. Then generate in a scratch export and compare:

   ```
   S=$(mktemp -d)
   git archive --format=tar HEAD | tar -x -C "$S"
   (cd "$S" && python3 -I scripts/workflow_backlog.py --repo-root "$S" generate)
   cmp "$S/docs/ROADMAP.md" "$PWD/docs/ROADMAP.md"
   rm -rf "$S"
   ```

   Expect `generate` to exit 0 and `cmp` to print nothing (the page is unchanged).

5. **The roadmap changes by one row.** `git diff c9537cb49a8c560e8e81fc0c9586c753ca6a42ab -- docs/ROADMAP.md`. Expect one added row for `backlog-nits-wm` (status `In progress`, size 2), no removed row, and no issue number (`#` followed by digits) in the diff. After acceptance the row reads `Done`; that is checked at acceptance, not here.

6. **The pin test is additions only.** `git diff c9537cb49a8c560e8e81fc0c9586c753ca6a42ab -- tests/test_docs.py`. Expect ten added lines, all inside `BacklogPageTest` (the method `test_the_header_links_both_roadmaps`), no removed line, and the module docstring (lines 1 to 6) unchanged.

7. **Nothing outside the declared files moved.** `git diff --exit-code c9537cb49a8c560e8e81fc0c9586c753ca6a42ab -- src tools docs/exit-codes.md docs/retention.md docs/RELEASING.md docs/ARCHITECTURE.md .claude scripts`. Expect exit 0.

8. **The docstring already names the exception.** `git show c9537cb49a8c560e8e81fc0c9586c753ca6a42ab:tests/test_docs.py | sed -n 1,6p`. Expect the base docstring to say that the one exception is ``BacklogPageTest``, so plan point 2 needed no edit.

9. **The pin passes on the repository and fails on each mutation.** Test derives `REPO_ROOT` from its own file, so each mutation runs in its own scratch export holding the mutated file:

   ```
   S=$(mktemp -d)
   git archive --format=tar HEAD | tar -x -C "$S"
   cd "$S"
   # apply one mutation here, or none for the control
   python3 -m unittest tests.test_docs.BacklogPageTest.test_the_header_links_both_roadmaps
   cd - && rm -rf "$S"
   ```

   - In the clone, the same unittest command. Expect `OK`, exit 0.
   - Control (no mutation) in a scratch export. Expect exit 0.
   - M1, base header with no URLs: `git show c9537cb49a8c560e8e81fc0c9586c753ca6a42ab:docs/backlog.yaml > docs/backlog.yaml`. Expect exit 1, the assertion names a roadmap URL.
   - M2, Controller URL removed, Workflow URL kept: `sed -i '/workflow-controller\/blob\/main\/docs\/ROADMAP.md/d' docs/backlog.yaml`. Expect exit 1.
   - M3, Workflow URL written twice: `sed -i '1a # https://github.com/RodrigoFAbreu/workflow/blob/main/docs/ROADMAP.md' docs/backlog.yaml`. Expect exit 1 (the count is 2, not 1).
   - M4, Workflow URL removed, Controller URL kept (the plan's flow 9): `sed -i '/RodrigoFAbreu\/workflow\/blob\/main\/docs\/ROADMAP.md/d' docs/backlog.yaml`. Expect exit 1.

10. **Targeted run (full environment).** `python3 tests/run_all.py --select test_docs.py`. Expect exit 0. This is a targeted run, not a gate: the full gate already passed at `3664fc7`. It needs a primed release cache (first run needs the network or `WORKFLOW_MANAGER_RELEASE_SOURCE`). If the sandbox cannot prime it, record flow 10 as `failed` with reason `environment` and quote the `PrimingError` text.

### Known limitations and out of scope

- No `src/` change, no release, no pin change. `docs/ROADMAP.md` is generated, never hand-edited.
- The URLs are checked as text only, so the pin is hermetic. Both pages were confirmed to exist at planning with read-only `gh api`; the flows do not repeat that check, since `gh` is refused in the sandbox.
- The generated row carries the item id `backlog-nits-wm`, because the generator writes it. The plan's "no internal id" sentence applies to the header text (optional finding F-777c0eefdc16), not to this row.
- The row reads `In progress` until acceptance sets it `Done`.
- The plan's optional findings (F-c5323138ccea: line numbers; F-777c0eefdc16: id wording) are dispositioned at acceptance. They are not flows here.
