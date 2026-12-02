# Active Milestone

## Milestone

**Complete.** `backlog-declare` (`governing_workflow_version: "2.2"`, `process`, plan revision 3, base `9d057ab`, branch `milestone/backlog-declare`): this repository declares the structured backlog file of Workflow 2.17.0. `docs/backlog.yaml` holds every open item, `docs/ai-workflow/WORKFLOW_CONFIG.json` carries the `backlog` key, the prose roadmap page was replaced once by the generated one, and `BacklogPageTest` fails on a stale page. Docs, config and tests only: no `src/` change and no release.

Accepted by policy (`policy:bae758b4f4ce`) from evidence: both checkpoints complete, 13 functional flows passed, pull request #291 current with green checks. Plan archive: `docs/milestones/completed/WORKFLOW_MANAGER_BACKLOG_DECLARE_PLAN.md`; Optional findings and their dispositions: `docs/milestones/completed/backlog-declare-findings.md` (two follow-ups: RodrigoFAbreu/workflow-manager#292).

Pull request title: `docs: declare a structured backlog file and generate the roadmap page from it`.

## Next action

No item is ready: `no_ready_item`, no item is `next` or `in-progress` in `docs/backlog.yaml`. Set an item to `next` (or finish what it waits for), then run `/milestone-plan`.
