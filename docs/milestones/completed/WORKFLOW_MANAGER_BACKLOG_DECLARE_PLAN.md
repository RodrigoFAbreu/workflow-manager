# Workflow Manager: Declare The Structured Backlog File In This Repository (Revision 3)

`work_item_id: backlog-declare` -- `governing_workflow_version: "2.2"`

Pull request title: `docs: declare a structured backlog file and generate the roadmap page from it`

**Deliverable:** this repository declares the backlog file of Workflow 2.17.0.
A new `docs/backlog.yaml` holds every open item; `docs/ai-workflow/WORKFLOW_CONFIG.json`
gains the `backlog` key naming it; the prose roadmap page is replaced, once, by
the page the built-in generator writes from the file
(`python3 scripts/workflow_backlog.py generate --replace`); and the repository's
own test selection gains a test that fails on a stale page. A Controller or a
lane then picks the next item with `python3 scripts/workflow_backlog.py next`
instead of reading prose. **Docs, config and tests only: no `src/` change and no
release.** `python3 tools/release/release.py check-title` on the title above
reads "valid title: docs, release impact none".

**Work item type:** `process`. **Base commit:**
`9d057abe1373f809c00522ad87d6b4244f87215a` (tip of `main`; Workflow 2.29.16 is
this repository's own installation, automatic gates, default "2.2").
**Branch:** `milestone/backlog-declare`, bound by the Controller.
**Manager only**: nothing under `.claude/`, `scripts/`, `.workflow-manager/` or
the managed documents of `docs/ai-workflow/` is edited. The one file edited
under `docs/ai-workflow/` is `WORKFLOW_CONFIG.json`, which is **not** an
installed or managed file: `.workflow-manager/installation.json` lists it as
`generated` (source `template`), `docs/ARCHITECTURE.md` ("What the installer
owns") puts it under "Created once, then never touched", and `docs/update.md`
says an update never changes it. The repository owns it and `BACKLOG_FILE.md`
("Setup", step 1) tells the owner to add the key there, so editing it is the
supported way to declare. The Controller repository does the same
(`docs/ai-workflow/WORKFLOW_CONFIG.json` of `workflow-controller` carries the
key). **ROADMAP:** no row is added by hand; the generated page holds exactly
what its generator writes. Nothing in this item runs `retention-cleanup
--unattended` or any archive, remove or prune command against a real
repository.

## 1. Verification on current main

* `python3 scripts/workflow_backlog.py next` prints `{"declared": false}`: the
  config has no `backlog` key.
* How the Controller repository does it (read-only): `docs/backlog.yaml` (799
  lines, an item per roadmap row, each with a `detail` page under `docs/items/`),
  a `docs/ROADMAP.md` that is the **built-in generator's page** (heading, the
  `<!-- Generated from ... -->` line, a table), and a `backlog` key with `file`
  and `roadmap` only (no `generator`). A leading comment block in the file says
  what the file is. None of its `.github` files runs `check`; its
  `tests/test_backlog.py` is where the script is exercised.
* The current page `docs/ROADMAP.md` (146 lines): a header whose stamp says
  "Last checked with: Workflow Manager 1.14.6, Workflow 2.25.5" (the Manager is
  1.23.x), a "How to read this roadmap" section, a table "What's next" of 53
  rows, a "Done" list, a "Later (open items)" list, a "Review follow-ups" note
  and eight "Principles".
  * **Done**: rows 1 to 4 and 7 to 53 of the table (every row but 5 and 6) and the
    whole "Done" list. Their full text is in the page's git history.
  * **Open**: row 5 (Controller C10, waiting on the Controller), row 6 (M3,
    waiting on the Controller's kanban runner C11), and the two "Later" items
    (a Controller policy file for this repository; retire the `--manager-root`
    alias). The "Review follow-ups" note is a pointer to closed rows and is not an
    item. There is no Current or Next item: the queue is empty, as the issue
    sweep decides.
* What the docs checker pins about the page: `tools/check_docs.py` lists
  `docs/ROADMAP.md` in `LINK_EXCLUDED` (its links are not checked) and does
  **not** list it in `USER_PAGES`, so the header stamp is not required by the
  checker. The stamp therefore does not need "fixing": the generated page has
  none, and a stamp on a generated page would be overwritten by the next
  `generate`. Two tests read the live page and this item changes both:
  `tests/test_docs.py` (line 440, a page-linking test, asserts the page contains
  `release-metadata.md`; the generated page does not, and `docs/README.md` and
  `CLAUDE.md`, asserted on the next two lines, still link it) and
  `tests/test_retention_unattended.py` (line 760,
  `test_the_roadmap_row_names_the_issue_and_the_step_and_is_done`, asserts the
  text of the prose row 50, which the generated page does not carry). A third,
  `tests/test_docs.py` line 114, writes a synthetic tree and is unaffected.
  `tests/test_internal_references.py` lists the page as a host-supplied path;
  that is a path list and is unaffected.
* Where the roadmap is referenced: `docs/README.md` (an index row, unchanged),
  `docs/RELEASING.md` (a mention of the Later item "Controller repository policy
  for this repository", kept: the `controller-policy` title below starts with
  exactly that name, so the reference resolves and the file stays untouched), `docs/ACTIVE_MILESTONE.md`
  (implementation-excluded by design), and the plan files of finished items.
* `python3 scripts/workflow_backlog.py generate --replace` on a scratch copy of
  the page with the file of section 2 prints `{"declared": true, "generated":
  "docs/ROADMAP.md", "generator": "built-in"}`; `check` then exits 0, `next`
  answers `backlog-declare`, and `preflight-accept backlog-declare` answers ok
  (scratch only, under `$TMPDIR`).

## 2. Decisions

* **What the file holds.** Every open item, and nothing done. The four open
  items are `idea` items (waiting on something outside this repository or not
  scheduled), with titles of at most 200 characters (the format's limit, `scripts/workflow_backlog.py:523`; the longest, `controller-policy`, is 179); none has a `detail` page
  (the format makes it optional, and a new `docs/items/` tree is more than this
  item needs; for the same reason the prefix `docs/items/` that `BACKLOG_FILE.md`,
  "Items in flight at adoption", lists is **not** classified at either stage: no
  path under it exists, and the first item that adds a `detail` page adds the
  prefix to its own declaration). The 51 done rows are **not** carried: the format does not require
  them (a done item is needed only as the target of a `depends_on`, and none is),
  the page's git history carries the full text, and 51 titles without their
  context would be a worse record than the history. The file's own comment
  header says where the earlier page is.
* **This item is in the file.** Acceptance runs `preflight-accept <id>`, which
  refuses an id that is not an item (`item_unknown`), so the file holds one
  item, `backlog-declare`, `in-progress`, size 2. Acceptance then sets it `done`
  and regenerates the page in the completion commit; no row is written by hand.
* **The items** (the file's `items:` block, exactly; ids are work item ids):

  ```yaml
  - id: backlog-declare
    title: Declare this repository's backlog in docs/backlog.yaml and generate the roadmap page from it
    status: in-progress
    order: 1
    size: 2
  - id: controller-c10
    title: "Controller C10 (gate policy and automatic acceptance): the Controller uses Workflow 2.8's gate policy; waiting on the Controller"
    status: idea
    order: 2
  - id: m3-controller-loop
    title: "M3: this repository and the workflow repository driven by the Controller's loop; waiting on the Controller's kanban runner (C11)"
    status: idea
    order: 3
  - id: controller-policy
    title: "Controller repository policy for this repository: a policy file with milestone branches on and the release section off (it releases through build-and-publish.yml); belongs with M3"
    status: idea
    order: 4
  - id: retire-manager-root-alias
    title: "Retire the --manager-root alias: a breaking feat! change and a Manager major release, so keep it until a breaking release has another reason"
    status: idea
    order: 5
  ```

  The file's first lines are comments, then `version: 1` and `items:`.
* **The orientation text.** The built-in generator writes a heading, one
  generated-marker line and a table, and has no slot for prose: a page with a
  "How to read" section or "Principles" is not something it can produce, and
  the page is compared byte for byte by `check`. A declared generator
  (`tools/roadmap.py`) could keep the prose, but it is a new script with its own
  tests and a stamping contract, which is a second mechanism; the Controller
  repository uses the built-in one. So the orientation moves into the **leading
  comment block of `docs/backlog.yaml`** (comments are allowed anywhere and
  `accept` keeps them byte for byte): what the file is and where its format is
  documented, the status words as the format defines them (`idea`, `next`,
  `in-progress`, `done`), that the Workflow's and the Controller's plans live in
  their own repositories, that Controller releases are installed only between
  milestones, that the earlier prose page is in git history, and **the eight
  Principles verbatim** (principle 8, the size rule, is cited by the lane).
  Nothing is lost; the page that readers open shows the table and its marker.
* **The stamp.** The page is not a user page for the checker, and the generated
  page carries no stamp, so nothing is moved: the "1.14.6" stamp disappears with
  the prose page it belonged to. No other page's stamp is touched, and no other
  page is re-checked.
* **The config key** (added after `supported_versions`, the same shape as the
  Controller's, `roadmap` spelled out):

  ```json
  "backlog": {
    "file": "docs/backlog.yaml",
    "roadmap": "docs/ROADMAP.md"
  }
  ```

  No `generator`. Nothing else in the file changes; its other keys, order and
  indent are kept (a `git diff` of the file shows the added lines only).
* **The generated page** replaces the prose page with `generate --replace`
  (the one-time, deliberate replacement the format names; the old page stays in
  git history). The generator is the built-in one, so `check` compares the page
  byte for byte with what `generate` writes, and `accept` regenerates it at
  acceptance.
* **The tests.**
  1. `tests/test_docs.py` (its module docstring is updated in the same edit: it
     says the file tests `tools/check_docs.py` and that no test starts a
     process; it will say the new class is the one exception, running only
     `scripts/workflow_backlog.py`): a new class `BacklogPageTest` with three tests that
     run `scripts/workflow_backlog.py` as a subprocess (no network, waited for,
     nothing left behind): (a) on this repository, `check` exits 0 and prints
     `fresh: true` with `declared: true`; (b) on a scratch copy (the script, the
     config, the file and the page under a temporary directory) whose page has
     one line changed, `check` exits 1, its stderr names `roadmap_stale`, and
     the three files are byte-for-byte unchanged afterwards (the no-write proof
     of the failure path); (c) on a scratch copy whose file has an unknown key,
     `check` exits 2, its stderr names `backlog_invalid`, and the files are
     unchanged. The first is the stale-page check the item asks for: it runs in
     the existing `test_docs.py` selection, which every gate and every CI run
     already executes, so no workflow file changes.
  2. `tests/test_docs.py` line 440: the assertion that the page contains
     `release-metadata.md` is removed (the generated page cannot carry it), and
     the other two assertions of that test stay.
  3. `tests/test_retention_unattended.py`:
     `test_the_roadmap_row_names_the_issue_and_the_step_and_is_done` is removed:
     it pinned the prose of a row the generated page no longer has, and the
     roadmap's record of a finished item is now git history. No other test of
     that file changes.
* **CI.** `python3 scripts/workflow_backlog.py check` is run by the new test,
  which is in the gate and in CI; no workflow file is edited.
* **No internal id** of a milestone is added to a docs page. The file and the
  generated page carry the item ids the format requires (work item ids by
  definition), and three titles name M3, C10 and C11, as the prose page did;
  `docs/ROADMAP.md` is not in `USER_PAGES`, so the internal-id rule does not read
  it, and `docs/backlog.yaml` is not a docs page.
* **Stop rule:** if `generate --replace`, `check` or the new tests behave
  differently from section 1 on the real tree, the item stops and records a
  finding instead of editing the script, the format or the config further.

## 3. Declaration and protection (findings)

`generate_artifacts_declarations` was run for this item before the key exists,
so it names none of the backlog paths. The declaration this item commits is
that output plus these entries, and `assert_plan_artifact_declaration_coverage`
must pass at both stages:

* plan stage, excluded (deliverables, not plan design content):
  `docs/backlog.yaml`, `tests/test_docs.py`, `tests/test_retention_unattended.py`;
  `docs/ai-workflow/WORKFLOW_CONFIG.json` and `docs/ROADMAP.md` are already
  excluded by the template.
* implementation stage: `tests/test_docs.py` and
  `tests/test_retention_unattended.py` are **protected** (the item's test
  deliverables). `docs/backlog.yaml` is **excluded, not protected**: acceptance
  edits it (the item's status line) after the technical approval, and
  `preflight-accept` refuses a protected backlog file (`declaration_conflict`,
  `BACKLOG_FILE.md`, "Paths"). `docs/ROADMAP.md` is excluded by design and not
  declared a deliverable. `WORKFLOW_CONFIG.json` stays excluded as the template
  has it (runtime-mutable configuration).
* **Finding (accepted risk).** Two deliverables, `docs/backlog.yaml` and the
  config key, are therefore not protected by the approval's digest. What stands
  in for the protection: the new test (a changed file with an unregenerated
  page fails it, and a removed key makes `declared` false and fails it), the
  generated page (a changed file changes it), and the functional-review flows
  below, which diff both files against the base.

## 4. Tests and failure-only mutations

Each mutation is made on a scratch copy of the tree under `$TMPDIR`, never in
the repository; each passes its unmutated control and fails as stated:

| Mutation | Must fail |
| --- | --- |
| one character of the page changed, the file untouched | the repository check test (a) |
| a title of the file changed, the page not regenerated | the repository check test (a) |
| the `backlog` key removed from the config | the repository check test (a) (`declared` false) |
| in the scratch tree of (b), the page restored to the fresh one | test (b) (it would then exit 0, not 1) |
| in the scratch tree of (c), the unknown key removed | test (c) (it would then exit 0, not 2) |
| in (b), the script made to write the page (a regenerated page) | test (b)'s unchanged-files assertion |

Existing pins stay green: `python3 tests/run_all.py --select test_docs.py`,
the same for `test_retention_unattended.py`, `test_operator_ux_docs.py` and
`test_internal_references.py`, then the full gate `python3 tests/run_all.py`
once (list first with `--list` if the release cache may lack a version).

## 5. Checkpoints

| id | name | depends_on | complexity | session_target |
| --- | --- | --- | --- | --- |
| CP1 | The backlog file, the generated page and the two roadmap pins | - | 2 | 1 |
| CP2 | The stale-page test | CP1 | 2 | 1 |

CP1 replaces the prose page, so the two tests that pin it change in CP1 itself:
every checkpoint gate runs the full selection, and the first gate that sees the
generated page (CP1's) must be green. CP2 adds the new test on top of that green
tree.

<!-- CP1 -->
### CP1 -- the backlog file, the generated page and the two roadmap pins

**Files:** `docs/backlog.yaml`, `docs/ai-workflow/WORKFLOW_CONFIG.json`,
`tests/test_docs.py` (only its assertion that the roadmap page names the
release-metadata page), `tests/test_retention_unattended.py` (the prose-row test
removed).

Create the file of section 2 (comment header with the orientation and the
Principles, `version: 1`, the five items), add the `backlog` key to the config,
then run `python3 scripts/workflow_backlog.py generate --replace` so the
generated roadmap page replaces the prose page, and `python3
scripts/workflow_backlog.py check` (exit 0), `next` (answers `backlog-declare`)
and `preflight-accept backlog-declare` (ok). The generated page is the
implementation-excluded roadmap page and is not a deliverable of its own. Then
the two pin edits of section 2 (items 2 and 3), so the full gate is green at the
end of CP1.
<!-- /CP1 -->

<!-- CP2 -->
### CP2 -- the stale-page test

**Files:** `tests/test_docs.py`.

Add `BacklogPageTest` (three tests, section 2) to `tests/test_docs.py` and
update its module docstring. Verification: the
targeted selections of section 4, the mutations of section 4, then the full
gate once.
<!-- /CP2 -->

## 6. Functional review

Flows are offline greps and diffs, listed in the checklist the Controller
prepares, one table headed `| Flow | Do | Expect |` with numbered rows: the diff
touches only the declared files (`git diff --name-only <base> HEAD`, the item's
own plan, registry, mapping, declaration, state and narrative aside); the
config differs from the base by the added `backlog` key only; the file holds the
five items and the Principles; the page is the generated one (`check` exits 0, a
changed page line makes it exit 1 on a scratch copy); `next` names this item;
no user page stamp moved and the pages not re-checked are untouched
(`git diff --exit-code <base> -- README.md docs/README.md docs/install.md
docs/update.md docs/verify.md docs/retention.md docs/common-problems.md
docs/exit-codes.md docs/glossary.md docs/development.md docs/release-history.md
docs/RELEASING.md CLAUDE.md src/ tools/ scripts/ .claude/ .workflow-manager/`);
and the new tests pass and fail on the mutations.

## 7. Risks and open decisions

* The 51 done rows leave the page. This is the plan's decision (git history
  carries them) and is the one visible loss; the Principles and orientation are
  kept in the file's comments.
* With no `next` item the queue answers `no_ready_item` once this item is
  accepted; that is the true state, not a defect.
* The two unprotected deliverables are an accepted finding (section 3).
* No row of `docs/TECHNICAL_DECISIONS.md` is touched. No open decision is
  finalised here.
