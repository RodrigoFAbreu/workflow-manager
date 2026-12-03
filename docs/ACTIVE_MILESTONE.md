# Active Milestone

## Milestone

**Complete.** `backlog-nits-wm` (`governing_workflow_version: "2.2"`, `process`, plan revision 1, base `c9537cb`, branch `milestone/backlog-nits-wm`): the comment header of `docs/backlog.yaml` links the Workflow and Controller roadmaps its sentence "linked, not copied" promises, and a test pins the links. Docs and one test pin only: no `src/` change and no release. Plan: `docs/ai-workflow/WORKFLOW_MANAGER_BACKLOG_NITS_WM_PLAN.md` (archived copy in `docs/milestones/completed/`).

- CP1 (the two links, the item's entry, the regenerated page): done.
- CP2 (the pin of the two links): done, `test_the_header_links_both_roadmaps` in `BacklogPageTest`; the full `python3 tests/run_all.py` (16803 tests) is green.
- Functional review: flows 1 to 10 passed. Accepted by policy (`policy:bae758b4f4ce`); the findings record is `docs/milestones/completed/backlog-nits-wm-findings.md`.

Pull request title: `docs: link the Workflow and Controller roadmaps in the backlog file header`.

## Next action

No item is ready: `python3 scripts/workflow_backlog.py next` reports `no_ready_item` (no item is `next` or `in-progress`). Set an item to `next` in `docs/backlog.yaml`, then run `/milestone-plan`.
