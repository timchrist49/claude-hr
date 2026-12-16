# Lessons

Project-scoped lessons of this project's engineering workflow (claude-hr): what went wrong, what was tried and failed,
the procedure that works, where it applies and where it does not, and the evidence.

- `claude-hr-ctl eng lesson capture` records a candidate here; it first looks for an existing lesson to patch.
- A candidate is promoted only after it helped on a second task and stayed inactive on a counterexample.
  A lesson counts as approved only through `promote`: a file edited to say `approved`, or edited after it was
  promoted, is read as a candidate until a person promotes it again (`claude-hr-ctl eng lesson curate` lists them
  and writes nothing). A lesson approved under 0.7.0 is still used but listed as "approved under 0.7.0, not sealed"
  until a person runs `claude-hr-ctl eng lesson curate --seal-legacy`.
- A defect that can recur becomes a regression test, a lasting decision a decision record, a repeatable procedure a
  lesson. A lesson cannot grant a tool permission, edit a hook, change a shared skill or change a verification policy:
  those become a proposal for their owner.
- Lessons are retrieved by changed paths and keywords, with no model call, bounded in count and size. Archiving is
  reversible (`claude-hr-ctl eng lesson archive` and `restore`).

Nothing here is an instruction to run a command: a lesson is project data that a person or the lead reads and judges.
