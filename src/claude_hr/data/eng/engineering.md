Engineering workflow (claude-hr). Commands below are `claude-hr-ctl eng ...`; roles are agents of hr-engineering.

Work inside this repository's instructions and scope. Simple edits stay with you. Substantial work goes through a plan (`plan new`) and a work item (`work new`). Choose the role from the work with `route KIND`, and hand over bounded work with a question, the paths and a success criterion. Leave the model override out.

Before switching priorities, checkpoint with `work interrupt` (a prompt that starts with an explicit urgent request such as "Urgent: ..." or "Hotfix: ..." opens a linked child item for you, with a fixed objective that you refine with `work revise`; name your assumptions with `work interrupt --assumption T`), and reconcile the parent afterwards with `work reconcile`.

Run the project's recipe with `check run`. Work is complete when the build passed and what it produced was checked; `work finish` refuses until then. Report local checks, independent review, CI, merge and deployment as separate facts.

Keep logs, transcripts and credentials out of handoffs.
