# Active Milestone

## Milestone

**In progress.** `backlog-declare` (`governing_workflow_version: "2.2"`, `process`, plan revision 3, base `9d057ab`, branch `milestone/backlog-declare`): this repository declares the structured backlog file of Workflow 2.17.0. `docs/backlog.yaml` holds every open item, `docs/ai-workflow/WORKFLOW_CONFIG.json` gains the `backlog` key, the prose roadmap page is replaced once by the generated one, and a test fails on a stale page. Docs, config and tests only: no `src/` change and no release.

Plan: `docs/ai-workflow/WORKFLOW_MANAGER_BACKLOG_DECLARE_PLAN.md`.

Pull request title: `docs: declare a structured backlog file and generate the roadmap page from it`.

### Checkpoints

- CP1 -- the backlog file, the generated page and the two roadmap pins: **complete**. `docs/backlog.yaml`, the config key, the generated `docs/ROADMAP.md`, and the two pins (`tests/test_docs.py`, `tests/test_retention_unattended.py`) changed; `check` exits 0 and `next` answers `backlog-declare`.
- CP2 -- the stale-page test: **complete**. `BacklogPageTest` (three tests) added to `tests/test_docs.py`; the three mutations fail on a scratch copy and the full gate is green.

## Functional review checklist

Scope: implementation revision 1, reviewed against base `9d057ab` (the tip of `main`). The implementation was approved by the local and external implementation reviews at `edbd891` (CP2) and the approval commit `a5ce8eb`. Automated verification: the full gate was green at CP2 (see Checkpoints); the tree has not changed since, and `python3 scripts/workflow_backlog.py check` exits 0 on it.

Findings go to `.ai-review/backlog-declare/feedback/FUNCTIONAL_REVIEW.md`.

### Setup

- Work from a clone at branch `milestone/backlog-declare`, at the commit that carries this checklist. Python 3 and `git` are on `PATH`.
- No flow needs the network, `gh`, `claude`, `codex`, `ssh`, a namespace launcher or a release cache. Every flow is offline.
- Flows 5, 6 and 7 mutate a scratch copy and never the clone. Make it with `S=$(mktemp -d) && git archive HEAD docs scripts | tar -x -C "$S"`, and remove `$S` afterwards.
- Run commands from the repository root unless a flow says otherwise.

### Test data

Nothing to seed. The inputs are the committed files: `docs/backlog.yaml`, `docs/ai-workflow/WORKFLOW_CONFIG.json`, `docs/ROADMAP.md` (generated), and `tests/test_docs.py` and `tests/test_retention_unattended.py`.

### Flows

| Flow | Do | Expect |
| --- | --- | --- |
| 1 | `git diff --name-only 9d057ab HEAD` | Exactly 11 paths: `docs/ACTIVE_MILESTONE.md`, `docs/ROADMAP.md`, `docs/ai-workflow/WORKFLOW_CONFIG.json`, `docs/ai-workflow/WORKFLOW_MANAGER_BACKLOG_DECLARE_PLAN.md`, `docs/ai-workflow/WORKFLOW_STATE.json`, the three `docs/ai-workflow/registry/backlog-declare-*.json` and `docs/ai-workflow/requirements/backlog-declare-mapping.json` files, `docs/backlog.yaml`, `tests/test_docs.py`, `tests/test_retention_unattended.py`. The plan, registry, mapping, declaration, state and narrative are the item's own files; the rest are the deliverables. |
| 2 | `git diff --numstat 9d057ab HEAD -- docs/ai-workflow/WORKFLOW_CONFIG.json`, then `git diff 9d057ab HEAD -- docs/ai-workflow/WORKFLOW_CONFIG.json` | `5	1`. The only change is the `]` after `supported_versions` gaining a comma and a new `"backlog"` object with exactly `"file": "docs/backlog.yaml"` and `"roadmap": "docs/ROADMAP.md"`. No `generator` key. Every other key, order and indent is unchanged. |
| 3 | `python3 scripts/workflow_backlog.py next` | Exit 0. `"declared": true`, `"file": "docs/backlog.yaml"`, the item `backlog-declare` with `"status": "in-progress"`, `"also_in_progress": []`, `"warnings": []`. |
| 4 | `grep -n '^  - id:' docs/backlog.yaml`, then `grep -c '^# [1-8]\. \*\*' docs/backlog.yaml` | Five ids in this order: `backlog-declare`, `controller-c10`, `m3-controller-loop`, `controller-policy`, `retire-manager-root-alias`. The count is `8`: the eight Principles are verbatim in the leading comment block, and the file begins with comments, then `version: 1`, then `items:`. |
| 5 | `python3 scripts/workflow_backlog.py check`, then `cat docs/ROADMAP.md`, then `grep -c 'How to read\|Principles' docs/ROADMAP.md` | `check` exits 0 with `{"declared": true, "fresh": true, ...}`. The page is 11 lines: a `# Roadmap` heading, one `<!-- Generated from docs/backlog.yaml ... -->` marker line, and a table of five rows (orders 1 to 5). The grep prints `0`: no orientation prose or Principles is on the page. |
| 6 | Stale page, on a scratch copy `$S` as above: `sed -i '0,/\| Idea \|/s//\| Idea! \|/' "$S/docs/ROADMAP.md"`, then `python3 scripts/workflow_backlog.py --repo-root "$S" check` | Exit 1. Stderr names `roadmap_stale` and `docs/ROADMAP.md` (line 8). `docs/backlog.yaml`, `docs/ROADMAP.md` and `WORKFLOW_CONFIG.json` in `$S` are byte-identical before and after (compare `sha256sum`). Control: the same steps on an unmutated `$S` exit 0 with `"fresh": true`. |
| 7 | Unknown key, on a scratch copy `$S`: `sed -i 's/^    size: 2$/    size: 2\n    bogus: 1/' "$S/docs/backlog.yaml"`, then `python3 scripts/workflow_backlog.py --repo-root "$S" check` | Exit 2. Stderr names `backlog_invalid` and `docs/backlog.yaml:38` (`unknown item key \`bogus\``). The three scratch files are byte-identical before and after. |
| 8 | Missing key, on a scratch copy `$S`: remove the `backlog` object from `$S/docs/ai-workflow/WORKFLOW_CONFIG.json` (any JSON-aware edit), then `python3 scripts/workflow_backlog.py --repo-root "$S" next` | Exit 0 and `{"declared": false}`. The item is not named. Nothing in the clone changed. |
| 9 | `cd tests && python3 -m unittest -v test_docs.BacklogPageTest` (run through `unittest`: `tests/test_docs.py` has no `__main__` block) | `Ran 3 tests ... OK`: `test_the_repository_page_is_fresh`, `test_a_changed_page_line_is_stale_and_nothing_is_written`, `test_an_unknown_key_is_invalid_and_nothing_is_written`. Offline; each test runs `scripts/workflow_backlog.py` as a subprocess and waits for it. |
| 10 | `git diff --numstat 9d057ab HEAD -- tests/test_docs.py tests/test_retention_unattended.py` | `66	2` for `tests/test_docs.py` (the new `BacklogPageTest` class, the module docstring sentence, and the removed `release-metadata.md` assertion) and `0	8` for `tests/test_retention_unattended.py` (only the removed method `test_the_roadmap_row_names_the_issue_and_the_step_and_is_done`). No other lines of either file are removed. |
| 11 | `python3 tools/release/release.py check-title "docs: declare a structured backlog file and generate the roadmap page from it"` | Exit 0 and `valid title: docs, release impact none`. |
| 12 | `python3 scripts/workflow_backlog.py preflight-accept backlog-declare` | Exit 0 and `"ok": true`, `"paths": ["docs/backlog.yaml", "docs/ROADMAP.md"]`, status `in-progress`. It is read-only: `git status --short` is empty afterwards. |
| 13 | Unchanged paths: `git diff --exit-code 9d057ab -- README.md docs/README.md docs/install.md docs/update.md docs/verify.md docs/retention.md docs/common-problems.md docs/exit-codes.md docs/glossary.md docs/development.md docs/release-history.md docs/RELEASING.md CLAUDE.md src/ tools/ scripts/ .claude/ .workflow-manager/` | Exit 0: none of these paths changed. The item edits no user page, no stamp, no release file, no source, no tool. |

### Known limitations and out of scope

- No release and no `src/` change. The Manager's version is not touched.
- The 51 done rows of the prose page are not carried into `docs/backlog.yaml`; the page's git history (before the commit that declared the file) carries them. This is the one visible loss and it is the plan's decision.
- `docs/backlog.yaml` and the config key are not protected by the technical approval's digest; the accepted finding in the plan (section 3) names the new test, the generated page and flows 2, 5 and 10 as what stands in for that protection.
- `generate --replace` and `accept` write files and are not flows here. The page is regenerated and the item set to `done` at acceptance, so `docs/ROADMAP.md` will then show `backlog-declare` as done and drop its row. That is expected.
- Once accepted the queue is empty and `next` answers `no_ready_item`. That is the true state, not a defect.
- The full gate `python3 tests/run_all.py` is not repeated for this round: its release-cache priming needs the network. The CP2 record above is the evidence for it.

## Next action

Functional review is the gate now. Perform flows 1 to 13 above on the committed checklist, record any finding at `.ai-review/backlog-declare/feedback/FUNCTIONAL_REVIEW.md`, then run `/apply-functional-review` for each finding. When testing is clean, `/accept-milestone backlog-declare` is the only acceptance command. Its registry requires both checkpoints `COMPLETE` (they are, per Checkpoints above), so no `/milestone-implement` is outstanding.
