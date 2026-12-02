# Active Milestone

## Milestone

**In progress.** `backlog-declare` (`governing_workflow_version: "2.2"`, `process`, plan revision 3, base `9d057ab`, branch `milestone/backlog-declare`): this repository declares the structured backlog file of Workflow 2.17.0. `docs/backlog.yaml` holds every open item, `docs/ai-workflow/WORKFLOW_CONFIG.json` gains the `backlog` key, the prose roadmap page is replaced once by the generated one, and a test fails on a stale page. Docs, config and tests only: no `src/` change and no release.

Plan: `docs/ai-workflow/WORKFLOW_MANAGER_BACKLOG_DECLARE_PLAN.md`.

Pull request title: `docs: declare a structured backlog file and generate the roadmap page from it`.

### Checkpoints

- CP1 -- the backlog file, the generated page and the two roadmap pins: **complete**. `docs/backlog.yaml`, the config key, the generated `docs/ROADMAP.md`, and the two pins (`tests/test_docs.py`, `tests/test_retention_unattended.py`) changed; `check` exits 0 and `next` answers `backlog-declare`.
- CP2 -- the stale-page test: **complete**. `BacklogPageTest` (three tests) added to `tests/test_docs.py`; the three mutations fail on a scratch copy and the full gate is green.

## Next action

Run `/milestone-implement backlog-declare` to enter the self-review of the implementation.
