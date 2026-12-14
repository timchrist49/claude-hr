---
status: draft
date: YYYY-MM-DD
owner: your-github-handle
initiative: short-stable-slug
objective: one line, or a link to the project objective
brief: docs/plans/briefs/YYYY-MM-DD-slug.md@sha256:0000000000000000000000000000000000000000000000000000000000000000
plan_revision: 1
---
# Plan: short title

<!--
The master plan of one initiative (claude-hr engineering workflow, docs/ENGINEERING.md section 3 of claude-hr).
Copy this file to YYYY-MM-DD-slug.md, or let `claude-hr-ctl eng plan new` write it: that command also captures the
deliverables with their checksum and writes scope_sha256. Files starting with an underscore are not plans.
Status is draft, approved, in-progress, done or abandoned. IDs are one to three capitals and a number (D1, R4) and are
never deleted: a revision adds, supersedes (naming the successor) or defers (naming who authorized it).
Evidence, Disposition, Owner, Work items, Blockers, Latest evidence and Next action are state and change freely; a
change to a requirement's text, deliverable mapping or acceptance is a revision (`claude-hr-ctl eng plan revise`).
Check the plan with `claude-hr-ctl eng plan check`.
-->

## Objective
What this initiative delivers and why, in two or three sentences.

## Scope
- In: what this plan changes.
- Out: what it deliberately leaves alone (the accepted exclusions).

## Original deliverables
<!-- eng:capture sha256=09f93237f4d0532ea43324116e4c3d1f52292047bc66e9d00bc87af3f4ab45ac -->
| ID | Original deliverable | Source |
|---|---|---|
| D1 | The first deliverable, in the words of the request | request, paragraph 1 |
<!-- /eng:capture -->

## Requirements
| ID | Requirement | Deliverable | Owner | Acceptance | Disposition | Evidence |
|---|---|---|---|---|---|---|
| R1 | What must be true when D1 is delivered, in one sentence | D1 | your-github-handle | the command or test that proves it | open | |

## Work items
| Work ID | Objective | State | Parent | Next action |
|---|---|---|---|---|
| W1 | the first bounded piece of work | active | | the first step |

## Blockers
- None yet.

## Decisions
- None yet: lasting decisions get one file each in the decisions folder.

## Latest evidence
- None yet.

## Next action
The single next step, specific enough that a new session can start it without asking.

## Open questions
- [material] A question whose answer changes what gets delivered blocks until it is answered; remove the marker or the
  question once it is resolved.

## Revision log
| Rev | Date | Change | Reason | Added | Superseded | Deferred |
|---|---|---|---|---|---|---|
| 1 | YYYY-MM-DD | initial capture of the request | start of the initiative | D1 R1 | | |
