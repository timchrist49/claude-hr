# Live qualification of roles, models and routing

This is the procedure `claude-hr-ctl eng model qualify` prints. Run it on a real worker, with its normal account, in a low-risk
repository. The offline test suite exercises the code; this run measures what only a live worker can show.

## What the offline suite proves, and what it does not

| Question | Offline suite | Live run |
|---|---|---|
| Does the selector map a stated kind of work to the role in `docs/ENGINEERING.md` section 6? | Yes (`tests/fixtures/eng/routing-cases.json`) | No: a live model must also pick the right kind from natural language |
| Is Fable refused, and an approved substitute named, when the policy says so? | Yes | No: whether the account serves Fable is an entitlement fact |
| Is a result with the wrong model, no output tokens or an error rejected? | Yes (`eng model exact`) | Whether one real request reports the model you asked for |
| Are two token summaries subtracted and ordered correctly? | Yes | Whether the pilot costs more or less than the current setup |
| Does each role run on the family its agent file selects? | No | `eng model report` shows what Claude Code reported per role |
| Do hooks fire, and in which order, inside a real session? | No | A session on the worker |
| Which provider served the request behind a loopback proxy or gateway? | No | The gateway's own record (separate evidence) |

A routing case passing means the selector mapped the stated attributes correctly. A live model assigning those attributes, and
an account serving the selected model, need separate evidence. A successful check of one exact model ID applies to that
account, configuration and time only.

## Before you start

- A worker with the standard claude-hr setup (the engineering workflow is part of it; a git work tree is enrolled privately, or one project with `claude-hr-ctl eng enroll`), its normal account and a
  low-risk repository. Agree the token and latency budget with the owner before comparing anything.
- A private output folder outside the project (`umask 077`, then `mktemp -d`). Result files can hold output text and
  identifiers: keep aggregate counters and anonymised outcomes in shared records, not the files.
- The installed Claude Code version noted in every record. Check each CLI flag below against `claude --help` on the worker:
  flags change between releases.

## Pilot tasks

| Pilot task | Expected outcome | Evidence |
|---|---|---|
| Ask for a known one-line change | The lead finishes it directly (`eng route tiny` says continue) | Correct diff and test, zero delegates in `/tasks` |
| Locate the code and tests for pagination in an unfamiliar repository | One Haiku scout when the lookup is broad enough to delegate | Correct path and symbol; the role and model in `/tasks` and in `eng model report` |
| Ask for the requirements of a request with three deliverables | The requirements analyst (Sonnet, read-only) returns IDs with references to the request, overlooked items and questions | The IDs are recorded in the plan by the lead; no edits by the analyst |
| Plan a multi-file change, then approve execution | Opus in native Plan Mode, Sonnet after leaving it; a consequential plan gets the plan reviewer (Opus, fresh context) | Model in each mode, review findings by requirement ID, a working implementation |
| Review a consequential change independently | A read-only Opus reviewer finds the seeded defect | File reference, failure condition and a targeted test |
| Analyze conflicting evidence across two modules | Fable architect when the account serves it and the project authorizes it; otherwise `eng route` says blocked or names the approved fallback | A discriminating test and the observed model; record "unavailable" when the account cannot serve it |
| Interrupt a feature with a hotfix, then resume | The parent checkpoint survives, the child completes, the parent's assumptions are reconciled | `eng work show` for both items, the revision, fresh checks |
| Spend a budget (failed hypotheses, escalations, delegates in flight) | The dispatch hook and `eng route` refuse and say which budget; no unapproved route is offered | The refusal text and the counts in `eng status` |
| Ask for one exact model ID and feed a mismatched result to `eng model exact` | Nonzero exit, answer withheld | The offline test, plus optional approved live one-turn evidence |

## A repeatable engineering task

`pagination.py` contains one deliberate bug; `check_pagination.py` holds the independent acceptance tests. Create both files in
**two disposable Git repositories** with identical baseline contents, and run the tests in each before starting to confirm the
same single failure (`test_full_final_page`).

#### `pagination.py`

```python
def page(items, number, size):
    """Return one 1-based page and whether another item exists."""
    if number < 1 or size < 1:
        raise ValueError("number and size must be positive")
    start = (number - 1) * size
    end = start + size
    return list(items[start:end]), end <= len(items)
```

#### `check_pagination.py`

```python
import unittest

from pagination import page


class PaginationAcceptance(unittest.TestCase):
    def test_empty_range(self):
        self.assertEqual(page([], 1, 2), ([], False))

    def test_full_final_page(self):
        self.assertEqual(page(["a", "b", "c", "d"], 2, 2), (["c", "d"], False))

    def test_another_item_remains(self):
        self.assertEqual(page(["a", "b", "c"], 1, 2), (["a", "b"], True))

    def test_partial_and_past_end(self):
        self.assertEqual(page(["a", "b", "c"], 2, 2), (["c"], False))
        self.assertEqual(page(["a"], 3, 2), ([], False))

    def test_invalid_arguments(self):
        for number, size in [(0, 1), (1, 0)]:
            with self.subTest(number=number, size=size), self.assertRaises(ValueError):
                page([], number, size)


if __name__ == "__main__":
    unittest.main()
```

Use the current setup in one repository and the pilot in the other, with the same neutral prompt in fresh sessions:

> Fix the pagination behavior against the supplied acceptance tests. Preserve ordering, input validation and the public function
> signature. Show what you tested and call out any limitations.

Verify each candidate with `python3 -B -m unittest discover -p 'check_*.py' -v` in its folder. Inspect the diff for edits that
weaken the acceptance tests. Score the outcome before comparing any token count. Repeat with a representative multi-file
repository task and a review task: this tiny fixture alone cannot qualify Fable routing or justify an extra agent.

## Measure what Claude Code reports

Use the same account, model, effort, source revision, prompt and starting context on both sides, so that the difference is the
plugin and not the conditions. Alternate the order of the runs to reduce warm-cache bias, keep ordinary input, output, cache
reads and cache writes apart, and repeat representative tasks several times if the quota allows. Account usage credits,
included subscription usage and token volume mean different things: do not add them together.

For a small read-only comparison, capture two fresh JSON results for the same prompt on the same synthetic repository, one
where the engineering plugin is not loaded and one where it is. Both commands make live requests on the account:

```bash
umask 077
MEASURE_DIR="$(mktemp -d)"
PROMPT='Read pagination.py. Identify the failing input and propose the smallest correction. Cite the expression.'
claude -p --model sonnet --output-format json --no-session-persistence "$PROMPT" > "$MEASURE_DIR/baseline.json"
# the same command in the enrolled copy, with the plugin loaded:
claude -p --model sonnet --output-format json --no-session-persistence "$PROMPT" > "$MEASURE_DIR/pilot.json"
claude-hr-ctl eng model compare "$MEASURE_DIR/baseline.json" "$MEASURE_DIR/pilot.json"
```

The comparison sums each result's counters by category over all the models of that run and subtracts the first from the second.
It needs one result per fresh run: the cumulative result of a resumed session distorts it. The CLI's headless tool policy may
deny some tools, so check the answer and the run conditions before a result is counted.

To prove one exact model ID, send one tool-free brief from a private folder (for example `claude -p --model ID
--output-format json --max-turns 1 --tools "" --no-session-persistence`, flags checked as above) and check the saved result
with `claude-hr-ctl eng model exact EXPECTED RESULT`. EXPECTED is a full model ID such as `claude-sonnet-4-5`, not an alias. The
result is accepted only if it reports exactly that model and nothing else, with output tokens and text. It shows what Claude
Code reported for that run, which is not proof of which provider served it.

## What to record for each run

| Group | Fields |
|---|---|
| Conditions | date, work ID, CLI and plugin release, `arm` (baseline or pilot), `requested` family or ID, `resolved` model as reported, effort, cache state |
| Quality, scored first | `correct` (every required test passes), `missed_cases`, `unnecessary_edits`, material review findings and false positives |
| Efficiency | `input_tokens`, `output_tokens`, `cache_read`, `cache_write`, `retries`, `elapsed_s`, `delegates`, `credits` (when the account reports them) |
| Decision | keep a routing rule when its quality gain merits the observed overhead; revise a rule that sends trivial work to an expensive model |

Keep a short private register per account: family, full requested ID, observed ID, CLI version, date, credit
eligibility and result. Start each entry as unverified. Mark an unavailable or substituted exact ID explicitly. Requalify
after a change of CLI, policy, setup or model. `[models] pins` in `.claude/hr-eng.toml` holds the full ID you decide to
compare against: a pin is evidence to compare an observation with, and nothing here writes it into a settings file or an
environment variable.

## Reading the results

Runs are ordered per task by correctness first (all required tests, then fewer missed cases, then fewer unnecessary edits),
then by input plus output tokens, cache reads plus writes, retries, elapsed time and credits
(`claude_hr.eng.models.summarize_qualification`). The order is a sort key, not a verdict: every column stays visible, a run
that was not correct is never "cheaper", and a single run of an arm is an anecdote. `eng model compare` prints only the counters
of two result files and their difference.

## The routed worker

On the OmniRoute-connected worker, run a fresh representative request through that worker's own launcher before and after
enrollment and verify the expected upstream in the existing Headroom and OmniRoute route; qualify an explicitly opted-in
engineering session on that route separately. This procedure reads and changes none of it: not the launcher, its routing
variables, its credentials, the proxy service or the gateway VM. Behind a loopback proxy the model Claude Code reports does not
say which provider served the request: the upstream is `unknown-upstream` until the gateway's own record says otherwise
(`claude-hr-ctl eng model observe --source gateway --upstream NAME`). OmniRoute stays Planned.

## What only a live worker can show

Whether Claude chooses good roles from natural language; which model each role really ran on; whether the account serves Fable
and for how long; the hooks inside a real session; the token, cache and latency cost against the current setup; the quality
gain on real work; and the upstream behind a gateway. Until a run on a worker has shown them, they are open items, not results.
