"""Delivery states and the GitHub side of CI through the REAL production wiring (docs/ENGINEERING.md section 5).

Everything here runs the real `eng ci`, `eng sync` and `eng delivery` commands (in-process) with the real `GhRemote`; only
the `gh` program is replaced by `FakeGh`, a small fake of the GitHub REST API behind `claude_hr.procutil.run`. So these
tests see what a person sees: the required-check list that reaches the CI state (the project's, else the branch's
protection), the release and deploy stages read from a tag and from GitHub, the record found among 1500 issues, the
milestone and the `[github] write` switch. No test starts `gh` or reaches the network.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from eng_helpers import commit_all, git, make_repo, write

from claude_hr import procutil
from claude_hr.eng import cli, project
from claude_hr.eng.errors import EngError
from claude_hr.eng.ledger import Ledger
from claude_hr.eng.remote import FixtureRemote, GhRemote
from claude_hr.eng.sync import MARKER, MemoryStore, sync_work, work_label

REPO = "acme/widgets"
API = f"repos/{REPO}"


# ---- a fake GitHub behind `gh api` ----------------------------------------------------------------------------------------


class _Http(Exception):
    def __init__(self, status: int):
        self.status = status


class FakeGh:
    """The part of the GitHub REST API the tool reads and writes, behind the argv of `gh api` (see GhRemote._api)."""

    def __init__(self) -> None:
        self.issues: list[dict] = []
        self.check_runs: dict[str, list[dict]] = {}
        self.protection: list[str] | None = (
            None  # None: 404 (not protected, or no right to read it)
        )
        self.rules: list[dict] = []
        self.deployments: dict[str, list[dict]] = {}  # sha -> [deployment, ...]
        self.statuses: dict[int, list[str]] = {}  # deployment id -> states, newest first
        self.releases: dict[str, dict] = {}
        self.search = (
            "works"  # works | lag (records made through the API are not indexed yet) | error
        )
        self.calls: list[list[str]] = []

    def writes(self) -> list[list[str]]:
        return [c for c in self.calls if c[c.index("-X") + 1] != "GET"]

    # -- issues
    def add_issue(self, body: str = "", *, labels=(), indexed: bool = True) -> dict:
        number = len(self.issues) + 1
        row = {
            "number": number,
            "title": f"issue {number}",
            "body": body,
            "state": "open",
            "html_url": f"https://github.com/{REPO}/issues/{number}",
            "labels": [{"name": x} for x in labels],
            "author_association": "OWNER",
            "user": {"login": "me"},
            "_indexed": indexed,
        }
        self.issues.append(row)
        return row

    def _public(self, row: dict) -> dict:
        return {k: v for k, v in row.items() if not k.startswith("_")}

    # -- routing
    def __call__(self, cmd, timeout=None, env=None, cwd=None, input_text=None):
        self.calls.append(list(cmd))
        method = cmd[cmd.index("-X") + 1]
        path = cmd[cmd.index("--hostname") + 2]
        params: dict[str, str] = {}
        for i, word in enumerate(cmd):
            if word == "-f":
                key, _, value = cmd[i + 1].partition("=")
                params[key] = value
        body = json.loads(input_text) if input_text else None
        try:
            data = self._route(method, path, params, body)
        except _Http as exc:
            return subprocess.CompletedProcess(cmd, 1, "", f"gh: failed (HTTP {exc.status})")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")

    def _route(self, method: str, path: str, p: dict[str, str], body):
        if path == "user":
            return {"login": "me"}
        if path == "search/issues":
            if self.search == "error":
                raise _Http(422)
            phrase = p["q"].split('"')[1]
            hits = [
                self._public(r)
                for r in self.issues
                if self.search == "works" and r["_indexed"] and phrase in r["body"]
            ]
            return {"total_count": len(hits), "items": hits}
        if path == API:
            return {"default_branch": "main"}
        if path == f"{API}/issues" and method == "GET":
            rows = self.issues
            if "labels" in p:
                rows = [r for r in rows if any(x["name"] == p["labels"] for x in r["labels"])]
            page, size = int(p.get("page", "1")), int(p.get("per_page", "30"))
            return [self._public(r) for r in rows[(page - 1) * size : page * size]]
        if path == f"{API}/issues" and method == "POST":
            row = self.add_issue(
                body["body"], labels=body.get("labels", ()), indexed=self.search != "lag"
            )
            row["title"] = body["title"]
            return self._public(row)
        if path.startswith(f"{API}/issues/"):
            row = self.issues[int(path.rsplit("/", 1)[1]) - 1]
            if method == "PATCH":
                row["body"] = body["body"]
            return self._public(row)
        if path == f"{API}/pulls":
            return []
        if path.endswith("/check-runs"):
            return {"check_runs": self.check_runs.get(path.split("/")[-2], [])}
        if path.endswith("/status"):
            return {"statuses": []}
        if path.endswith("/protection/required_status_checks"):
            if self.protection is None:
                raise _Http(404)
            return {"contexts": list(self.protection), "checks": []}
        if path.startswith(f"{API}/rules/branches/"):
            return self.rules
        if path == f"{API}/deployments":
            return self.deployments.get(p["sha"], [])
        if path.startswith(f"{API}/deployments/") and path.endswith("/statuses"):
            number = int(path.split("/")[-2])
            return [
                {"state": s, "log_url": "https://deploy.example/log"} for s in self.statuses[number]
            ]
        if path.startswith(f"{API}/releases/tags/"):
            found = self.releases.get(path.rsplit("/", 1)[1])
            if found is None:
                raise _Http(404)
            return found
        raise AssertionError(f"the fake gh has no route for {method} {path}")

    def run_ok(self, sha: str, name: str, conclusion: str = "success", status: str = "completed"):
        runs = self.check_runs.setdefault(sha, [])
        runs.append(
            {
                "id": len(runs) + 1,
                "name": name,
                "status": status,
                "conclusion": conclusion if status == "completed" else None,
                "html_url": f"https://github.com/{REPO}/runs/{len(runs) + 1}",
            }
        )


@pytest.fixture
def gh(monkeypatch) -> FakeGh:
    fake = FakeGh()
    monkeypatch.delenv("CLAUDE_HR_ENG_FIXTURE_REMOTE", raising=False)
    monkeypatch.setattr(procutil, "run", fake)
    return fake


@dataclass
class Run:
    code: int
    out: str
    err: str


@pytest.fixture
def eng(monkeypatch):
    def run(top, *argv) -> Run:
        monkeypatch.chdir(top)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return Run(code, out.getvalue(), err.getvalue())

    return run


def enrolled(tmp_path: Path, *, required=(), write=True, branch="main") -> Path:
    """A committed repository bound to acme/widgets, origin on github.com (so the real transport accepts it)."""
    top = make_repo(tmp_path / "proj", {".gitignore": "__pycache__/\n"}, branch="main")
    cfg = dataclasses.replace(
        project.default_project(top, client="acme", github_repo=REPO),
        github_required_checks=tuple(required),
        github_write=write,
    )
    write_cfg = project.render_project(cfg)
    write_file = Path(top) / project.CONFIG_REL
    write_file.parent.mkdir(parents=True, exist_ok=True)
    with open(write_file, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(write_cfg)
    commit_all(top, "enroll")
    git(top, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    if branch != "main":
        git(top, "checkout", "-q", "-b", branch)
    with Ledger.open(top, create=True) as led:
        led.new_work("A1", "Add greeting", ["greets"])
    return top


def head(top) -> str:
    return git(top, "rev-parse", "HEAD")


def stored(top, stage: str) -> dict:
    with Ledger.open(top) as led:
        return led.delivery("A1").get(stage, {})


# ---- A29 / C20 / A26 / A44: the required checks reach `eng ci` -------------------------------------------------------------


def test_eng_ci_waits_for_a_required_check_that_has_not_reported(eng, gh, tmp_path):
    """The whole command, real GhRemote, fake gh: a required build that never reported keeps CI pending, so the release
    stays open; before this fix the state was `success` as soon as the checks that HAD reported passed."""
    top = enrolled(tmp_path, required=("build", "test"))
    sha = head(top)
    gh.run_ok(sha, "test")
    run = eng(top, "ci", "--json")
    report = json.loads(run.out)
    assert run.code == 0
    assert report["delivery"]["ci"]["state"] == "pending"
    assert "not reported yet: build" in report["delivery"]["ci"]["detail"]
    assert (
        report["required_checks"] == ["build", "test"] and report["required_source"] == "configured"
    )
    assert stored(top, "ci")["state"] == "pending"
    gh.run_ok(sha, "build", status="in_progress")
    assert json.loads(eng(top, "ci", "--json").out)["delivery"]["ci"]["state"] == "pending"
    gh.check_runs[sha][-1].update(status="completed", conclusion="success")
    done = eng(top, "ci")
    assert (
        done.code == 0
        and "ci: success" in done.out
        and "required checks: build, test (configured)" in done.out
    )
    assert stored(top, "ci")["state"] == "success"


@pytest.mark.parametrize("conclusion", ["skipped", "neutral", "failure", "cancelled", "timed_out"])
def test_eng_ci_a_required_check_that_did_not_pass_is_a_failure(eng, gh, tmp_path, conclusion):
    top = enrolled(tmp_path, required=("build",))
    gh.run_ok(head(top), "build", conclusion)
    run = eng(top, "ci", "--json")
    ci = json.loads(run.out)["delivery"]["ci"]
    assert run.code == 1 and ci["state"] == "failure", ci
    assert "build" in ci["detail"]
    assert stored(top, "ci")["state"] == "failure"


def test_eng_ci_takes_the_required_checks_from_branch_protection_when_none_are_configured(
    eng, gh, tmp_path
):
    top = enrolled(tmp_path)
    gh.protection = ["build"]
    gh.run_ok(head(top), "lint")
    ci = json.loads(eng(top, "ci", "--json").out)
    assert ci["delivery"]["ci"]["state"] == "pending" and ci["required_source"] == "protection"
    assert "not reported yet: build" in ci["delivery"]["ci"]["detail"]
    gh.rules = [
        {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": [{"context": "lint"}]},
        }
    ]
    ci = json.loads(eng(top, "ci", "--json").out)
    assert ci["required_checks"] == ["build", "lint"]  # protection and rulesets are added together


def test_the_configured_list_wins_over_branch_protection(eng, gh, tmp_path):
    top = enrolled(tmp_path, required=("lint",))
    gh.protection = ["build"]
    gh.run_ok(head(top), "lint")
    ci = json.loads(eng(top, "ci", "--json").out)
    assert ci["delivery"]["ci"]["state"] == "success" and ci["required_checks"] == ["lint"]
    assert not any(
        "protection" in " ".join(c) for c in gh.calls
    )  # configured: protection is not even read


def test_without_any_required_list_ci_is_never_plain_success_over_a_check_that_is_not_one(
    eng, gh, tmp_path
):
    top = enrolled(
        tmp_path
    )  # no list configured, protection unreadable (404): fail open, nothing known
    sha = head(top)
    gh.run_ok(sha, "build")
    gh.run_ok(sha, "docs", "skipped")
    run = eng(top, "ci", "--json")
    report = json.loads(run.out)
    assert report["required_source"] == "none" and report["required_checks"] == []
    ci = report["delivery"]["ci"]
    assert ci["state"] == "unknown" and "no required checks configured" in ci["detail"], ci
    assert "docs (skipped)" in ci["detail"]
    gh.check_runs[sha][-1].update(conclusion="success")
    ci = json.loads(eng(top, "ci", "--json").out)["delivery"]["ci"]
    assert (
        ci["state"] == "success" and "no required checks configured" in ci["detail"]
    )  # said, not hidden
    gh.run_ok(sha, "slow", status="in_progress")
    assert json.loads(eng(top, "ci", "--json").out)["delivery"]["ci"]["state"] == "pending"
    gh.run_ok(sha, "broken", "failure")
    assert json.loads(eng(top, "ci", "--json").out)["delivery"]["ci"]["state"] == "failure"


def test_an_unreadable_protection_fails_open_and_never_blocks_ci(eng, gh, tmp_path, monkeypatch):
    top = enrolled(tmp_path)
    gh.run_ok(head(top), "build")
    real = gh._route

    def broken(method, path, p, body):
        if "protection" in path or "/rules/" in path or path == API:
            raise _Http(403)
        return real(method, path, p, body)

    monkeypatch.setattr(gh, "_route", broken)
    run = eng(top, "ci", "--json")
    assert run.code == 0 and json.loads(run.out)["delivery"]["ci"]["state"] == "success"


def test_sync_push_reports_the_ci_of_the_required_checks_too(eng, gh, tmp_path):
    """`sync push` (the other caller of the delivery facts) is wired the same way as `ci`."""
    top = enrolled(tmp_path, required=("build",))
    gh.run_ok(head(top), "test")
    # the candidate commit is the PR head; with no PR the facts come from `eng ci`, which records the candidate
    assert eng(top, "ci").code == 0
    run = eng(top, "sync", "push", "--json")
    assert run.code == 0, run.out + run.err
    assert json.loads(run.out)["work"][0]["delivery"]["ci"]["state"] == "pending"
    assert stored(top, "ci")["state"] == "pending"


def test_sync_pull_reads_ci_with_the_required_list(eng, gh, tmp_path):
    top = enrolled(tmp_path, required=("build",))
    assert eng(top, "ci").code == 0
    assert eng(top, "sync", "push").code == 0
    gh.run_ok(head(top), "test")
    pull = eng(top, "sync", "pull", "--json")
    assert (
        pull.code == 0 and json.loads(pull.out)["work"][0]["delivery"]["ci"]["state"] == "pending"
    )


# ---- C24: release and deploy, each distinct and absent when unknown ---------------------------------------------------------


def test_release_and_deploy_are_absent_until_something_says_so(eng, gh, tmp_path):
    top = enrolled(tmp_path, required=("build",))
    gh.run_ok(head(top), "build")
    report = json.loads(eng(top, "ci", "--json").out)["delivery"]
    assert set(report) == {"candidate", "ci", "merge"}
    shown = eng(top, "delivery", "show")
    assert shown.code == 0
    for stage in ("candidate", "ci", "merge"):
        assert f"  {stage}: " in shown.out and f"  {stage}: -" not in shown.out
    assert "  release: -" in shown.out and "  deploy: -" in shown.out


def test_a_tag_on_the_candidate_that_main_contains_is_a_release_and_a_github_release_publishes_it(
    eng, gh, tmp_path
):
    top = enrolled(tmp_path, required=("build",))
    sha = head(top)
    git(top, "tag", "v1.0.0")
    gh.run_ok(sha, "build")
    tagged = json.loads(eng(top, "ci", "--json").out)["delivery"]
    assert tagged["release"]["state"] == "tagged" and tagged["release"]["ref"] == "v1.0.0"
    assert "no GitHub release" in tagged["release"]["detail"]
    assert "deploy" not in tagged  # the stages stay apart
    gh.releases["v1.0.0"] = {
        "html_url": f"https://github.com/{REPO}/releases/tag/v1.0.0",
        "draft": False,
    }
    published = json.loads(eng(top, "ci", "--json").out)["delivery"]
    assert published["release"]["state"] == "published" and published["release"]["ref"].endswith(
        "v1.0.0"
    )
    assert stored(top, "release")["state"] == "published"
    assert stored(top, "release")["source"] == "github"
    gh.releases["v1.0.0"]["draft"] = True
    assert json.loads(eng(top, "ci", "--json").out)["delivery"]["release"]["state"] == "draft"


def test_a_tag_the_default_branch_does_not_contain_is_not_a_release(eng, gh, tmp_path):
    top = enrolled(tmp_path, required=("build",), branch="feat/x")
    write(top, "a.txt", "work\n")
    sha = commit_all(top, "feature work")
    git(top, "tag", "v9.9.9")  # on a commit that main does not contain
    gh.run_ok(sha, "build")
    facts = json.loads(eng(top, "ci", "--json").out)["delivery"]
    assert "release" not in facts
    assert "  release: -" in eng(top, "delivery", "show").out


def test_deploy_is_the_latest_github_deployment_status_of_the_commit(eng, gh, tmp_path):
    top = enrolled(tmp_path, required=("build",))
    sha = head(top)
    gh.run_ok(sha, "build")
    gh.deployments[sha] = [
        {"id": 5, "environment": "production", "created_at": "2026-12-01T00:00:00Z"}
    ]
    gh.statuses[5] = ["in_progress", "queued"]
    facts = json.loads(eng(top, "ci", "--json").out)["delivery"]
    assert facts["deploy"]["state"] == "in_progress" and facts["deploy"]["ref"] == "production"
    gh.statuses[5] = ["success", "in_progress", "queued"]
    facts = json.loads(eng(top, "ci", "--json").out)["delivery"]
    assert facts["deploy"]["state"] == "success" and facts["ci"]["state"] == "success"
    assert stored(top, "deploy")["state"] == "success"
    shown = eng(top, "delivery", "show", "--json")
    row = json.loads(shown.out)["work"][0]
    assert set(row["delivery"]) == {"candidate", "ci", "merge", "deploy"}  # release stays absent


def test_a_deploy_that_cannot_be_read_keeps_what_was_recorded(eng, gh, tmp_path, monkeypatch):
    top = enrolled(tmp_path, required=("build",))
    sha = head(top)
    gh.run_ok(sha, "build")
    gh.deployments[sha] = [
        {"id": 5, "environment": "staging", "created_at": "2026-12-01T00:00:00Z"}
    ]
    gh.statuses[5] = ["success"]
    assert eng(top, "ci").code == 0
    real = gh._route

    def no_deployments(method, path, p, body):
        if "deployments" in path:
            raise _Http(500)
        return real(method, path, p, body)

    monkeypatch.setattr(gh, "_route", no_deployments)
    facts = json.loads(eng(top, "ci", "--json").out)["delivery"]
    assert "deploy" not in facts  # unknown now: absent from this reading ...
    assert stored(top, "deploy")["state"] == "success"  # ... and the earlier fact is not erased


def test_delivery_show_reads_the_ledger_only_and_refuses_without_one(eng, gh, tmp_path):
    top = enrolled(tmp_path)
    before = len(gh.calls)
    assert eng(top, "delivery", "show").code == 0
    assert len(gh.calls) == before  # no GitHub call
    bare = make_repo(tmp_path / "bare", {"README.md": "x\n"})
    cfg = project.default_project(bare, client="acme", github_repo=REPO)
    write(bare, project.CONFIG_REL, project.render_project(cfg))
    commit_all(bare, "enroll")
    assert eng(bare, "delivery", "show").code == 2
    assert eng(top, "delivery", "show", "--work", "NOPE").code == 2


# ---- C28: the record is found however many issues there are ---------------------------------------------------------------


def _busy_repo(gh: FakeGh, n: int = 1500) -> None:
    for _ in range(n):
        gh.add_issue("an unrelated issue")


def _work() -> dict:
    return {
        "id": "W1",
        "objective": "Ship the greeting CLI",
        "state": "active",
        "next_step": "build",
    }


def _sync(remote, store):
    return sync_work(
        remote,
        store,
        _work(),
        plan=None,
        checks=[],
        delivery={},
        revision=1,
        binding_repo=REPO,
        origin_repo=REPO,
    )


def test_an_old_record_in_a_repository_of_1500_issues_is_found_by_search_not_duplicated():
    """The list-scan covered the oldest 1000 issues only: a record beyond them was invisible, so a clone with an empty
    sync link (or a retry) opened a second issue."""
    fake = FakeGh()
    _busy_repo(fake)
    record = fake.add_issue(
        f"hello\n{MARKER.format(id='W1')}\nstuff"
    )  # number 1501: beyond 10 pages of 100
    assert record["number"] > 1000
    remote = GhRemote(REPO, runner=fake)
    result = _sync(remote, MemoryStore())  # an empty store: this clone has never synchronized
    assert result.actions[0].startswith("issue:update #1501"), result.actions
    assert not [c for c in fake.writes() if "POST" in c]  # nothing was created
    assert len([r for r in fake.issues if MARKER.format(id="W1") in r["body"]]) == 1


def test_a_lost_create_response_is_retried_onto_the_record_even_when_search_lags():
    """The create succeeded but its response was lost; the retry runs with an empty store, in a repository of 1500
    issues, where search has not indexed the new record yet: the label `claude-hr-work:<id>` finds it."""
    fake = FakeGh()
    fake.search = "lag"
    _busy_repo(fake)
    remote = GhRemote(REPO, runner=fake)
    first = _sync(remote, MemoryStore())
    assert first.actions == ["issue:create #1501"]
    created = fake.issues[-1]
    assert [x["name"] for x in created["labels"]] == [work_label("W1")] == ["claude-hr-work:W1"]
    again = _sync(
        GhRemote(REPO, runner=fake), MemoryStore()
    )  # retry: a fresh store, the first run's state is lost
    assert again.actions[0].startswith("issue:") and "create" not in again.actions[0]
    assert len(fake.issues) == 1501  # still one record for W1


def test_when_search_fails_the_label_still_finds_the_record():
    fake = FakeGh()
    fake.search = "error"
    _busy_repo(fake)
    fake.add_issue(f"{MARKER.format(id='W1')}", labels=[work_label("W1")])
    found = GhRemote(REPO, runner=fake).find_issue(MARKER.format(id="W1"), work_label("W1"))
    assert found is not None and found.number == 1501


def test_a_strangers_search_hit_is_reported_not_adopted():
    fake = FakeGh()
    stranger = fake.add_issue(f"{MARKER.format(id='W1')}")
    stranger["author_association"], stranger["user"] = "NONE", {"login": "mallory"}
    remote = GhRemote(REPO, runner=fake)
    assert remote.find_issue(MARKER.format(id="W1"), work_label("W1")) is None
    assert remote.untrusted == [1]


def test_a_work_id_too_long_for_a_github_label_gets_a_digest_label():
    long_id = "W" + "x" * 60
    label = work_label(long_id)
    assert (
        len(label) <= 50
        and label.startswith("claude-hr-work:")
        and label != f"claude-hr-work:{long_id}"
    )
    assert work_label(long_id) == label  # deterministic
    assert work_label("W1") == "claude-hr-work:W1"


def test_the_fixture_remote_accepts_the_label_argument():
    remote = FixtureRemote(REPO)
    record = remote.create_issue("t", f"x {MARKER.format(id='W1')}", [work_label("W1")])
    assert remote.find_issue(MARKER.format(id="W1"), work_label("W1")).number == record.number


# ---- C-M2: milestone and the write switch ------------------------------------------------------------------------------------


def test_milestone_is_recorded_on_the_write_event_and_shown_in_the_record(eng, gh, tmp_path):
    top = enrolled(tmp_path)
    run = eng(top, "sync", "push", "--milestone", "pr-ready")
    assert run.code == 0, run.out + run.err
    assert "- Milestone: pr-ready" in gh.issues[0]["body"]
    with Ledger.open(top) as led:
        events = [e for e in led.events("A1", 50) if e["kind"] == "github-write"]
    assert len(events) == 1
    assert events[0]["data"]["milestone"] == "pr-ready" and "pr-ready" in events[0]["note"]
    plain = eng(
        top, "sync", "push"
    )  # a later write without a milestone records none (and the line goes)
    assert plain.code == 0
    with Ledger.open(top) as led:
        events = [e for e in led.events("A1", 50) if e["kind"] == "github-write"]
    assert [e["data"]["milestone"] for e in events] == ["pr-ready", ""]
    assert "Milestone" not in gh.issues[0]["body"]
    quiet = eng(
        top, "sync", "push", "--milestone", "again"
    )  # nothing changed in the record but the milestone line
    assert quiet.code == 0 and "- Milestone: again" in gh.issues[0]["body"]


@pytest.mark.parametrize("name", ["bad;name", "x" * 61, "-lead", "a`b"])
def test_a_bad_milestone_is_refused_before_anything_is_written(eng, gh, tmp_path, name):
    top = enrolled(tmp_path)
    run = eng(top, "sync", "push", "--milestone", name)
    assert run.code == 2 and "milestone" in run.err
    assert gh.writes() == []


def test_a_secret_in_a_milestone_is_refused(eng, gh, tmp_path):
    top = enrolled(tmp_path)
    run = eng(top, "sync", "push", "--milestone", "ghp_" + "a1B2c3D4e5" * 4)
    assert run.code == 2 and gh.writes() == []


@pytest.mark.parametrize(
    "argv",
    [
        ("sync", "push"),
        ("sync", "replay"),
        ("sync", "resolve", "A1", "--take", "remote"),
        ("sync", "discover", "A1", "--title", "found something"),
    ],
)
def test_write_false_refuses_every_github_writing_command_and_reads_still_work(
    eng, gh, tmp_path, argv
):
    top = enrolled(tmp_path, write=False)
    run = eng(top, *argv)
    assert run.code == 2 and "[github] write = false" in run.err, (run.out, run.err)
    assert gh.writes() == []
    for read in (("sync", "status"), ("sync", "pull"), ("ci",), ("delivery", "show")):
        assert eng(top, *read).code == 0, read


# ---- the [github] keys --------------------------------------------------------------------------------------------------------


def test_github_keys_round_trip_and_default_to_the_old_behaviour():
    plain = project.default_project("x", client="acme", github_repo=REPO)
    assert plain.github_required_checks == () and plain.github_write is True
    text = project.render_project(plain)
    assert (
        "required_checks" not in text and "write" not in text
    )  # a file without them stays as it was
    cfg = dataclasses.replace(
        plain, github_required_checks=("build (ubuntu-latest, 3.12)", "test"), github_write=False
    )
    again = project.project_from_dict(__import__("tomllib").loads(project.render_project(cfg)))
    assert again.github_required_checks == ("build (ubuntu-latest, 3.12)", "test")
    assert again.github_write is False


@pytest.mark.parametrize(
    "table",
    [
        'required_checks = "build"',
        "required_checks = [1]",
        'required_checks = [""]',
        'required_checks = ["a\\nb"]',
        "required_checks = [" + ", ".join(f'"c{i}"' for i in range(65)) + "]",
        'write = "yes"',
        "write = 1",
    ],
)
def test_bad_github_keys_are_refused(table):
    with pytest.raises(EngError) as err:
        project.project_from_dict(
            __import__("tomllib").loads(f'[github]\nrepo = "{REPO}"\n{table}\n')
        )
    assert err.value.code == "bad-config"
