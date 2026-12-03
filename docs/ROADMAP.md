# Roadmap

<!-- Generated from docs/backlog.yaml by scripts/workflow_backlog.py. Do not edit by hand: edit the backlog file and run `python3 scripts/workflow_backlog.py generate`. -->

| Order | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| 1 | Declare this repository's backlog in docs/backlog.yaml and generate the roadmap page from it `backlog-declare` | Done | 2 | - |
| 2 | Controller C10 (gate policy and automatic acceptance): the Controller uses Workflow 2.8's gate policy; waiting on the Controller `controller-c10` | Idea | - | - |
| 3 | M3: this repository and the workflow repository driven by the Controller's loop; waiting on the Controller's kanban runner (C11) `m3-controller-loop` | Idea | - | - |
| 4 | Controller repository policy for this repository: a policy file with milestone branches on and the release section off (it releases through build-and-publish.yml); belongs with M3 `controller-policy` | Idea | - | - |
| 5 | Retire the --manager-root alias: a breaking feat! change and a Manager major release, so keep it until a breaking release has another reason `retire-manager-root-alias` | Idea | - | - |
| 6 | Link the Workflow and Controller roadmaps in the backlog file header and pin the links `backlog-nits-wm` | In progress | 2 | - |
