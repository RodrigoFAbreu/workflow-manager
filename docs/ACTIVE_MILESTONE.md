# Active Milestone

## Milestone

**In progress.** `backlog-nits-wm` (`governing_workflow_version: "2.2"`, `process`, plan revision 1, base `c9537cb`, branch `milestone/backlog-nits-wm`): the comment header of `docs/backlog.yaml` links the Workflow and Controller roadmaps its sentence "linked, not copied" promises, and a test pins the links. Docs and one test pin only: no `src/` change and no release. Plan: `docs/ai-workflow/WORKFLOW_MANAGER_BACKLOG_NITS_WM_PLAN.md`.

- CP1 (the two links, the item's entry, the regenerated page): done, `python3 scripts/workflow_backlog.py check` exits 0 and `python3 tests/run_all.py --select test_docs.py` is green.
- CP2 (the pin of the two links): done, `test_the_header_links_both_roadmaps` in `BacklogPageTest`; the three plan mutations (base header, Controller URL removed, Workflow URL twice) each fail it and the control passes; `python3 tests/run_all.py --select test_docs.py` and the full `python3 tests/run_all.py` (16803 tests) are green.

Pull request title: `docs: link the Workflow and Controller roadmaps in the backlog file header`.
