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
from claude_hr.eng import cli, project, sync
from claude_hr.eng.errors import EngError
from claude_hr.eng.ledger import Ledger
from claude_hr.eng.model import AUTO_OBJECTIVE
from claude_hr.eng.remote import FixtureRemote, GhRemote
from claude_hr.eng.sync import MARKER, WORK_LABEL, MemoryStore, sync_work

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
            "works"  # works | lag (records made through the API are not indexed yet) | error | 429
        )
        self.calls: list[list[str]] = []
        self.prs: dict[int, dict] = {}  # number -> pull request row (see add_pr)
        self.labels: set[str] = set()  # the repository's labels
        self.label_create = "ok"  # ok | refuse (403: no right to create labels)
        self.list_fails_from_page = (
            0  # the plain issue list answers 403 from this page on (0: never)
        )
        self.post_budget: int | None = (
            None  # issues created before POST answers 503 (None: no limit)
        )

    def writes(self) -> list[list[str]]:
        return [c for c in self.calls if "-X" in c and c[c.index("-X") + 1] != "GET"]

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

    def add_pr(self, head: str, head_sha: str, *, base: str = "main", merge_sha: str = "") -> dict:
        number = 100 + len(self.prs) + 1
        self.prs[number] = {
            "number": number,
            "title": f"pr {number}",
            "body": "",
            "state": "closed" if merge_sha else "open",
            "draft": False,
            "head": {"ref": head, "sha": head_sha},
            "base": {"ref": base},
            "html_url": f"https://github.com/{REPO}/pull/{number}",
            "merged": bool(merge_sha),
            "merge_commit_sha": merge_sha or None,
            "author_association": "OWNER",
            "user": {"login": "me"},
        }
        return self.prs[number]

    # -- routing
    def __call__(self, cmd, timeout=None, env=None, cwd=None, input_text=None):
        self.calls.append(list(cmd))
        if "-X" not in cmd:  # `gh api user --jq .login`: the account lookup of a GitHub write
            return subprocess.CompletedProcess(cmd, 0, "me\n", "")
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
            if self.search == "429":
                raise _Http(429)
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
            if (
                "labels" not in p
                and self.list_fails_from_page
                and page >= self.list_fails_from_page
            ):
                raise _Http(403)
            return [self._public(r) for r in rows[(page - 1) * size : page * size]]
        if path == f"{API}/issues" and method == "POST":
            if self.post_budget is not None:
                if self.post_budget <= 0:
                    raise _Http(503)
                self.post_budget -= 1
            row = self.add_issue(
                body["body"], labels=body.get("labels", ()), indexed=self.search != "lag"
            )
            row["title"] = body["title"]
            return self._public(row)
        if path == f"{API}/labels" and method == "POST":
            if self.label_create == "refuse":
                raise _Http(403)
            if body["name"] in self.labels:
                raise _Http(422)
            self.labels.add(body["name"])
            return {"name": body["name"]}
        if path.startswith(f"{API}/issues/") and path.endswith("/labels") and method == "POST":
            row = self.issues[int(path.split("/")[-2]) - 1]
            row["labels"] += [{"name": x} for x in body["labels"]]
            return [dict(x) for x in row["labels"]]
        if path.startswith(f"{API}/issues/"):
            row = self.issues[int(path.rsplit("/", 1)[1]) - 1]
            if method == "PATCH":
                row["body"] = body["body"]
            return self._public(row)
        if path == f"{API}/pulls":
            head = p["head"].split(":", 1)[1]
            return [r for r in self.prs.values() if r["head"]["ref"] == head]
        if path.startswith(f"{API}/pulls/"):
            row = self.prs[int(path.rsplit("/", 1)[1])]
            if method == "PATCH":
                row["body"] = body["body"]
            return row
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


def delivered(tmp_path: Path, gh: FakeGh, *, tag: str | None = "v1.0.0") -> tuple[Path, str, str]:
    """A feature branch merged into main by a merge commit (tagged `tag`), its pull request merged on GitHub; the checkout is
    back on the branch (HEAD = the branch head) and work item A1 has the branch recorded, so `eng ci` finds the pull
    request through it. Returns (top, branch head, merge commit)."""
    top = enrolled(tmp_path, required=("build",), branch="feat/x")
    write(top, "a.txt", "work\n")
    feat = commit_all(top, "feature work")
    git(top, "checkout", "-q", "main")
    git(top, "merge", "--no-ff", "-q", "feat/x", "-m", "merge feat/x")
    merged = head(top)
    if tag:
        git(top, "tag", tag)
    git(top, "checkout", "-q", "feat/x")
    with Ledger.open(top) as led:
        led.link("A1", branch="feat/x")
    gh.add_pr("feat/x", feat, merge_sha=merged)
    gh.run_ok(feat, "build")
    return top, feat, merged


def test_a_tag_on_the_merge_commit_of_the_items_pull_request_is_a_release_and_a_github_release_publishes_it(
    eng, gh, tmp_path
):
    top, _feat, _merged = delivered(tmp_path, gh)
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


def test_a_tag_the_pull_requests_base_does_not_contain_is_not_a_release(eng, gh, tmp_path):
    top = enrolled(tmp_path, required=("build",), branch="feat/x")
    write(top, "a.txt", "work\n")
    sha = commit_all(top, "feature work")
    git(top, "tag", "v9.9.9")  # on a commit that main does not contain
    gh.run_ok(sha, "build")
    gh.add_pr("feat/x", sha)  # open: nothing merged yet
    with Ledger.open(top) as led:
        led.link("A1", branch="feat/x")
    facts = json.loads(eng(top, "ci", "--json").out)["delivery"]
    assert facts["merge"]["state"] == "open" and "release" not in facts
    assert "  release: -" in eng(top, "delivery", "show").out


def test_deploy_is_the_latest_github_deployment_status_of_the_commit(eng, gh, tmp_path):
    top, _feat, merged = delivered(tmp_path, gh, tag=None)
    gh.deployments[merged] = [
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
    top, _feat, merged = delivered(tmp_path, gh, tag=None)
    gh.deployments[merged] = [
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


def _work(work_id: str = "W1") -> dict:
    return {
        "id": work_id,
        "objective": "Ship the greeting CLI",
        "state": "active",
        "next_step": "build",
    }


def _sync(remote, store, work_id: str = "W1"):
    return sync_work(
        remote,
        store,
        _work(work_id),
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
    assert not [c for c in fake.writes() if f"{API}/issues" in c]  # no issue was created
    assert len([r for r in fake.issues if MARKER.format(id="W1") in r["body"]]) == 1
    # a record made before the label existed (0.7.0) gets the label with this update, nothing else is written
    assert [x["name"] for x in fake.issues[1500]["labels"]] == [WORK_LABEL]
    assert result.actions == ["issue:update #1501", "issue:label #1501"]


def test_a_lost_create_response_is_retried_onto_the_record_even_when_search_lags():
    """The create succeeded but its response was lost; the retry runs with an empty store, in a repository of 1500
    issues, where search has not indexed the new record yet: the label `claude-hr-work` finds it."""
    fake = FakeGh()
    fake.search = "lag"
    _busy_repo(fake)
    remote = GhRemote(REPO, runner=fake)
    first = _sync(remote, MemoryStore())
    assert first.actions == ["issue:create #1501"]
    created = fake.issues[-1]
    assert [x["name"] for x in created["labels"]] == [WORK_LABEL] == ["claude-hr-work"]
    again = _sync(
        GhRemote(REPO, runner=fake), MemoryStore()
    )  # retry: a fresh store, the first run's state is lost
    assert again.actions[0].startswith("issue:") and "create" not in again.actions[0]
    assert len(fake.issues) == 1501  # still one record for W1


def test_when_search_fails_the_label_still_finds_the_record():
    fake = FakeGh()
    fake.search = "error"
    _busy_repo(fake)
    fake.add_issue(f"{MARKER.format(id='W1')}", labels=[WORK_LABEL])
    found = GhRemote(REPO, runner=fake).find_issue(MARKER.format(id="W1"), WORK_LABEL)
    assert found is not None and found.number == 1501


def test_a_strangers_search_hit_is_reported_not_adopted():
    fake = FakeGh()
    stranger = fake.add_issue(f"{MARKER.format(id='W1')}")
    stranger["author_association"], stranger["user"] = "NONE", {"login": "mallory"}
    remote = GhRemote(REPO, runner=fake)
    assert remote.find_issue(MARKER.format(id="W1"), WORK_LABEL) is None
    assert remote.untrusted == [1]


def test_the_fixture_remote_accepts_the_label_argument():
    remote = FixtureRemote(REPO)
    record = remote.create_issue("t", f"x {MARKER.format(id='W1')}", [WORK_LABEL])
    assert remote.find_issue(MARKER.format(id="W1"), WORK_LABEL).number == record.number


def test_one_constant_label_serves_every_work_id_and_is_made_once_per_run():
    """E3: the label is `claude-hr-work` whatever the work ID (no label per work item on the repository); it is created
    once per command run, `already_exists` counts as made, and the work ID lives in the body marker only."""
    fake = FakeGh()
    remote = GhRemote(REPO, runner=fake)
    for work_id in ("W1", "fix_login", "W" + "x" * 60):
        assert _sync(remote, MemoryStore(), work_id).actions[0].startswith("issue:create")
    assert {x["name"] for r in fake.issues for x in r["labels"]} == {WORK_LABEL}
    assert fake.labels == {WORK_LABEL}
    label_posts = [c for c in fake.writes() if f"{API}/labels" in c]
    assert len(label_posts) == 1  # once for the run, not once per record
    again = FakeGh()
    again.labels.add(WORK_LABEL)  # an earlier run made it: the 422 is success
    _sync(GhRemote(REPO, runner=again), MemoryStore())
    assert [x["name"] for x in again.issues[0]["labels"]] == [WORK_LABEL]


def test_a_refused_label_creation_carries_on_without_the_label():
    fake = FakeGh()
    fake.label_create = "refuse"
    first = _sync(GhRemote(REPO, runner=fake), MemoryStore())
    assert first.actions == ["issue:create #1"] and fake.issues[0]["labels"] == []
    # without a label the record is still found (search, then the list) and not duplicated
    again = _sync(GhRemote(REPO, runner=fake), MemoryStore())
    assert "create" not in again.actions[0] and len(fake.issues) == 1


def test_a_work_id_with_an_underscore_is_found_by_the_label_when_search_lags():
    """S4: the label lookup used to be skipped for an ID with `_` (the label regex lacked it), so in a repository of more
    than 1000 issues a retry after a lost create response opened a second record."""
    fake = FakeGh()
    fake.search = "lag"
    _busy_repo(fake)
    _sync(GhRemote(REPO, runner=fake), MemoryStore(), "fix_login")
    assert len(fake.issues) == 1501
    again = _sync(GhRemote(REPO, runner=fake), MemoryStore(), "fix_login")
    assert "create" not in again.actions[0] and len(fake.issues) == 1501


def test_a_labelled_record_beyond_the_first_1000_issues_is_found_with_search_down():
    fake = FakeGh()
    fake.search = "error"
    _busy_repo(fake, 2500)
    fake.add_issue(MARKER.format(id="W1"), labels=[WORK_LABEL])
    result = _sync(GhRemote(REPO, runner=fake), MemoryStore())
    assert result.actions[0].startswith("issue:update #2501") and len(fake.issues) == 2501


def test_a_record_of_0_7_0_has_no_label_is_found_by_search_and_gets_the_label_once():
    fake = FakeGh()
    _busy_repo(fake)
    fake.add_issue(MARKER.format(id="W1"))  # made by 0.7.0: no label
    first = _sync(GhRemote(REPO, runner=fake), MemoryStore())
    assert first.actions == ["issue:update #1501", "issue:label #1501"]
    again = _sync(GhRemote(REPO, runner=fake), MemoryStore())
    assert "label" not in " ".join(again.actions) and len(fake.issues) == 1501
    assert [x["name"] for x in fake.issues[-1]["labels"]] == [WORK_LABEL]


def test_a_search_that_answers_429_goes_on_to_the_label_and_the_list_instead_of_queuing():
    """E5: HTTP 429 or 5xx of the search is Offline in the transport; find_issue must try the other ways."""
    fake = FakeGh()
    fake.search = "429"
    fake.add_issue(MARKER.format(id="W1"), labels=[WORK_LABEL])
    remote = GhRemote(REPO, runner=fake)
    assert remote.find_issue(MARKER.format(id="W1"), WORK_LABEL).number == 1
    unlabelled = FakeGh()
    unlabelled.search = "429"
    unlabelled.add_issue(MARKER.format(id="W1"))  # 0.7.0: only the list has it
    found = GhRemote(REPO, runner=unlabelled).find_issue(MARKER.format(id="W1"), WORK_LABEL)
    assert found is not None and found.number == 1
    result = _sync(GhRemote(REPO, runner=unlabelled), MemoryStore())
    assert not result.queued and result.actions[0].startswith("issue:update #1")


def test_a_search_that_times_out_still_stops_the_lookup():
    """A transport failure (nothing came back) is not a refusal: the write is queued, never a second record made."""

    def timed_out(cmd, timeout=None, env=None, cwd=None, input_text=None):
        return subprocess.CompletedProcess(cmd, 124, "", "")

    from claude_hr.eng.remote import Offline

    with pytest.raises(Offline):
        GhRemote(REPO, runner=timed_out).find_issue(MARKER.format(id="W1"), WORK_LABEL)


def test_a_failure_deep_in_the_plain_list_queues_the_write_and_opens_no_second_record():
    """Missed: a 4xx on page 2 of the plain list raised a RemoteError (the push failed); now the write waits (Offline)."""
    fake = FakeGh()
    fake.search = "lag"
    _busy_repo(fake)
    fake.list_fails_from_page = 2
    result = _sync(GhRemote(REPO, runner=fake), MemoryStore())
    assert result.queued and not result.errors
    assert len(fake.issues) == 1500  # nothing was created on a half-read list


# ---- E1: release and deploy belong to the item's own pull request ------------------------------------------------------------


def test_a_tagged_head_of_main_is_no_release_of_an_item_that_did_not_change_it(eng, gh, tmp_path):
    """E1: right after a release HEAD is the tagged merge commit. Two open items that never touched it must not get a
    `published` release, and a later `sync push` on a fresh branch must not add one."""
    top = enrolled(tmp_path, required=("build",))
    with Ledger.open(top) as led:
        led.new_work("A2", "Second item", ["more"])
    sha = head(top)
    git(top, "tag", "v0.7.0")
    gh.run_ok(sha, "build")
    gh.releases["v0.7.0"] = {
        "html_url": f"https://github.com/{REPO}/releases/tag/v0.7.0",
        "draft": False,
    }
    gh.deployments[sha] = [
        {"id": 7, "environment": "production", "created_at": "2026-12-01T00:00:00Z"}
    ]
    gh.statuses[7] = ["success"]
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    assert {"release", "deploy"}.isdisjoint(json.loads(run.out)["delivery"])
    with Ledger.open(top) as led:
        for item in ("A1", "A2"):
            assert {"release", "deploy"}.isdisjoint(led.delivery(item)), item
    git(top, "checkout", "-q", "-b", "feat/new")  # a feature branch with no commit yet
    assert eng(top, "sync", "push").code == 0
    with Ledger.open(top) as led:
        for item in ("A1", "A2"):
            assert {"release", "deploy"}.isdisjoint(led.delivery(item)), item


def test_an_items_pull_request_is_not_applied_to_another_item(eng, gh, tmp_path):
    """E1 / missed: items A1 and A2 are open and only A1 has a pull request: A2 gets nothing stored (no merge, release or deploy)."""
    top, _feat, _merged = delivered(tmp_path, gh)
    with Ledger.open(top) as led:
        led.new_work("A2", "Second item", ["more"])
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    with Ledger.open(top) as led:
        one, two = led.delivery("A1"), led.delivery("A2")
    assert one["merge"]["state"] == "merged" and one["release"]["state"] == "tagged"
    assert (
        two == {}
    )  # round 5 (R4-FG3-3): not chosen, so not even `none`: nothing of the branch's is stored for it


def test_a_release_is_judged_against_the_pull_requests_base_branch(tmp_path):
    from claude_hr.eng.sync import git_release_tags

    top = enrolled(tmp_path)
    git(top, "checkout", "-q", "-b", "release/x")
    write(top, "r.txt", "r\n")
    on_release = commit_all(top, "release work")
    git(top, "tag", "v2.0.0")
    git(top, "checkout", "-q", "main")
    assert git_release_tags(top, on_release, "release/x") == [
        "v2.0.0"
    ]  # the item's base contains it
    assert git_release_tags(top, on_release) == []  # the default branch (main) does not
    assert (
        git_release_tags(top, on_release, "no/such") == []
    )  # a base this clone lacks: not main by default
    assert git_release_tags(top, on_release, "bad..name") == []
    on_main = head(top)
    git(top, "tag", "v3.0.0")
    assert git_release_tags(top, on_main) == ["v3.0.0"]
    assert git_release_tags(top, on_main, "main") == ["v3.0.0"]
    assert git_release_tags(top, on_main, "no/such") == []  # not even a tag that main does contain


def test_the_pull_request_head_wins_over_a_candidate_stored_earlier(eng, gh, tmp_path):
    """Missed: after `eng ci` on one commit, `sync pull` read CI, release and deploy for that old commit although the
    pull request had moved on."""
    top = enrolled(tmp_path, required=("build",), branch="feat/x")
    old = head(top)
    write(top, "a.txt", "more\n")
    new = commit_all(top, "more work")
    gh.run_ok(old, "build", "failure")
    gh.run_ok(new, "build")
    assert (
        eng(top, "ci").code == 0
    )  # HEAD is `new`; then the item is linked to a pull request whose head is `new`
    with Ledger.open(top) as led:
        led.set_delivery("A1", "candidate", "recorded", ref=old, source="github")
        led.link("A1", branch="feat/x")
    gh.add_pr("feat/x", new)
    assert eng(top, "sync", "push").code == 0
    assert stored(top, "candidate")["ref"] == new and stored(top, "ci")["state"] == "success"


# ---- E4 / S5: one github-write event per item, with that item's own actions -------------------------------------------------


def test_a_replay_that_stops_offline_records_a_write_only_for_the_item_that_wrote(
    eng, gh, tmp_path
):
    top = enrolled(tmp_path)
    with Ledger.open(top) as led:
        led.new_work("A2", "Second item", ["more"])
    gh.post_budget = 0  # every issue create answers 503: both writes are queued
    first = eng(top, "sync", "push")
    assert gh.issues == [] and "queued" in first.out
    gh.post_budget = 1  # the next create works, the one after it is Offline again
    run = eng(top, "sync", "replay")
    assert len(gh.issues) == 1, run.out + run.err
    written = "A1" if "[A1]" in gh.issues[0]["title"] else "A2"
    other = "A2" if written == "A1" else "A1"
    with Ledger.open(top) as led:
        mine = [e for e in led.events(written, 50) if e["kind"] == "github-write"]
        theirs = [e for e in led.events(other, 50) if e["kind"] == "github-write"]
    assert len(mine) == 1 and "issue:create #1" in mine[0]["note"]
    assert theirs == []  # nothing was written for it, so no event claims a write


# ---- E6: an unknown CI of another commit replaces a known one of an older commit --------------------------------------------


def test_an_unknown_ci_of_a_new_commit_replaces_the_success_of_the_old_one(eng, gh, tmp_path):
    top = enrolled(tmp_path)  # no required list, protection unreadable
    x = head(top)
    gh.run_ok(x, "build")
    assert eng(top, "ci").code == 0 and stored(top, "ci")["state"] == "success"
    write(top, "a.txt", "y\n")
    y = commit_all(top, "y")
    gh.run_ok(y, "build")
    gh.run_ok(y, "docs", "skipped")
    run = eng(top, "ci")
    assert run.code == 0 and "ci: unknown (no required checks configured" in run.out
    assert "[github] required_checks" in run.out and "protect the branch" in run.out  # the hint
    assert stored(top, "ci")["state"] == "unknown" and stored(top, "ci")["ref"] == y
    # offline for the SAME commit still keeps what is known
    with Ledger.open(top) as led:
        led.set_delivery("A1", "ci", "success", ref=y, source="github")

    def unreachable(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 1, "", "could not resolve host")

    gh_runs = procutil.run
    procutil.run = unreachable
    try:
        assert eng(top, "ci").code == 0
    finally:
        procutil.run = gh_runs
    assert stored(top, "ci")["state"] == "success"


# ---- fix round 3: the item's own pull request, and nothing about another commit ------------------------------------------------


def test_the_only_item_finds_the_pull_request_of_the_checked_out_branch_without_a_link(
    eng, gh, tmp_path
):
    """R3-FEF-2: a pull request opened with `gh pr create` is found when this is the only open item here; the checks are
    those of the pull request's base."""
    top = enrolled(tmp_path, branch="feat/x")
    sha = head(top)
    gh.add_pr("feat/x", sha, base="develop")
    gh.protection = ["build"]
    gh.run_ok(sha, "build")
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    merge = stored(top, "merge")
    assert merge["state"] == "open" and merge["ref"] == "#101"
    assert json.loads(run.out)["required_checks"] == ["build"]
    assert any("branches/develop/protection" in " ".join(c) for c in gh.calls)


def test_a_second_open_item_does_not_take_the_pull_request_of_the_branch(eng, gh, tmp_path):
    top = enrolled(tmp_path, branch="feat/x")
    gh.add_pr("feat/x", head(top))
    with Ledger.open(top) as led:
        led.new_work("A2", "Second item", ["more"])
    assert eng(top, "ci").code == 0
    with Ledger.open(top) as led:
        assert "merge" not in led.delivery("A1")  # no recorded branch, two items: nothing stored


def test_ci_of_this_commit_is_not_stored_for_an_item_whose_pull_request_is_at_another_commit(
    eng, gh, tmp_path
):
    """R3-FEF-3: item B's own pull request is at another commit: its candidate and ci are kept, not replaced by HEAD's."""
    top = enrolled(tmp_path, required=("build",), branch="feat/x")
    sha = head(top)
    other = "b" * 40
    pr_b = gh.add_pr("other-branch", other)["number"]
    with Ledger.open(top) as led:
        led.link("A1", branch="feat/x")
        led.new_work("B1", "Other item", ["done"])
        led.save_sync_link("B1", pr=pr_b)
        led.set_delivery("B1", "ci", "success", ref=other, source="github")
        led.set_delivery("B1", "candidate", "recorded", ref=other, source="github")
    gh.add_pr("feat/x", sha)
    gh.run_ok(sha, "build", "failure")
    run = eng(top, "ci")
    assert run.code == 1 and "B1: not this commit" in run.out, run.out
    with Ledger.open(top) as led:
        b, a = led.delivery("B1"), led.delivery("A1")
    assert b["ci"]["state"] == "success" and b["ci"]["ref"] == other
    assert b["candidate"]["ref"] == other
    assert b["merge"]["state"] == "open" and b["merge"]["ref"] == f"#{pr_b}"  # round 4: its own PR
    assert a["ci"]["state"] == "failure" and a["ci"]["ref"] == sha


def test_an_offline_ci_keeps_the_merge_state_of_an_item_whose_pull_request_it_cannot_read(
    eng, gh, tmp_path
):
    """Missed (r2-aef 1): GitHub unreachable is not `no pull request`."""
    top, feat, _merged = delivered(tmp_path, gh, tag=None)
    pr_number = next(iter(gh.prs))
    with Ledger.open(top) as led:
        led.save_sync_link("A1", pr=pr_number)
    assert eng(top, "ci").code == 0 and stored(top, "merge")["state"] == "merged"

    def unreachable(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 1, "", "could not resolve host")

    gh_runs = procutil.run
    procutil.run = unreachable
    try:
        run = eng(top, "ci")
    finally:
        procutil.run = gh_runs
    assert run.code == 0 and "A1: not this commit" in run.out, run.out
    assert (
        stored(top, "merge")["state"] == "merged" and stored(top, "merge")["ref"] == f"#{pr_number}"
    )


# ---- fix round 4 (g3): which pull request an item takes in `eng ci` --------------------------------------------------------------


def _finished_item(top, work_id: str = "A0") -> None:
    with Ledger.open(top) as led:
        led.new_work(work_id, "Earlier item", ["done"])
        led.mark_locally_checked(work_id, "fp")


def test_a_finished_item_does_not_stop_the_new_item_finding_its_pull_request(eng, gh, tmp_path):
    """R3-FF3-3: finished items stay locally_checked and are not open items; the new unlinked item is the only open one."""
    top = enrolled(tmp_path, branch="feat/x")
    gh.add_pr("feat/x", head(top), base="develop")
    gh.protection = ["build"]
    gh.run_ok(head(top), "build")
    _finished_item(top)
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    assert stored(top, "merge")["state"] == "open" and stored(top, "merge")["ref"] == "#101"
    assert json.loads(run.out)["required_checks"] == ["build"]


def test_ci_with_work_id_takes_the_branch_pull_request_whatever_else_is_open(eng, gh, tmp_path):
    """R3-FF3-3 (missed #5): naming the item is the person's say that the branch is its own."""
    top = enrolled(tmp_path, branch="feat/x")
    gh.add_pr("feat/x", head(top))
    _finished_item(top)
    with Ledger.open(top) as led:
        led.new_work("A2", "Second open item", ["more"])
    run = eng(top, "ci")
    assert run.code == 0 and "name one with --work ID" in run.out, run.out
    assert stored(top, "merge") == {}  # two open items: nothing is stored, not even `none`
    assert eng(top, "ci", "--work", "A1").code == 0
    assert stored(top, "merge")["state"] == "open"
    with Ledger.open(top) as led:
        assert "merge" not in led.delivery("A2") and "candidate" not in led.delivery("A2")


def test_the_only_open_item_recorded_on_another_branch_takes_nothing_from_the_checked_out_one(
    eng, gh, tmp_path
):
    """R3-FF3-3 b / R4-SEC-4: its recorded branch is checked before the only-item rule."""
    top = enrolled(tmp_path, branch="feat/b", required=("build",))
    gh.add_pr("feat/b", head(top))
    gh.run_ok(head(top), "build")
    with Ledger.open(top) as led:
        led.link("A1", branch="feat/a")
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    assert stored(top, "ci") == {} and stored(top, "merge") == {}
    assert "its branch is feat/a, not feat/b" in json.loads(run.out)["not_this_commit"]["A1"]
    assert (
        json.loads(run.out)["branch_only"] is True
    )  # the report says the ci shown is the branch's, not the item's
    assert "checked-out branch only" in eng(top, "ci").out


def test_the_one_just_finished_item_finds_the_pull_request_of_the_branch_with_a_plain_ci(
    eng, gh, tmp_path
):
    """R4-FG3-1: `eng work finish` then `gh pr create` then plain `eng ci` (the line finish prints suggests it): with no
    active or paused item, the one locally_checked item without a link and a branch is the sole candidate."""
    top = enrolled(tmp_path, branch="feat/x")
    sha = head(top)
    with Ledger.open(top) as led:
        led.mark_locally_checked("A1", "fp")
    gh.add_pr("feat/x", sha, base="develop")
    gh.protection = ["build"]
    gh.run_ok(sha, "build")
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    merge = stored(top, "merge")
    assert merge["state"] == "open" and merge["ref"] == "#101"
    assert json.loads(run.out)["required_checks"] == ["build"]
    assert any("branches/develop/protection" in " ".join(c) for c in gh.calls)


def _set_updated(top, work_id: str, when: int) -> None:
    with Ledger.open(top) as led, led.tx():
        led._x("UPDATE work SET updated=? WHERE id=?", (when, work_id))


def test_the_newest_finished_root_item_takes_a_plain_ci_and_older_ones_are_left_out(
    eng, gh, tmp_path
):
    """R5-H3-1 / S5-7 (the old test pinned the defect: with several finished items none took the pull request): the
    just-finished item is the newest-updated finished root, not 'the only one in the whole history'; the older finished
    item is not listed (R5-H3-3) and nothing says that several items are open."""
    top = enrolled(tmp_path, branch="feat/x")
    gh.add_pr("feat/x", head(top))
    _finished_item(top)  # A0, finished
    with Ledger.open(top) as led:
        led.mark_locally_checked("A1", "fp")
    _set_updated(top, "A0", 1_000_000)
    _set_updated(top, "A1", 2_000_000)
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    assert stored(top, "merge")["state"] == "open" and stored(top, "merge")["ref"] == "#101"
    with Ledger.open(top) as led:
        assert led.delivery("A0") == {}
    report = json.loads(run.out)
    assert report["not_this_commit"] == {} and report["stored"].keys() == {"A1"}
    assert "several open items" not in run.out and "A0" not in run.out
    with Ledger.open(top) as led, led.tx():  # the other way round: the newest one is A0
        led._x("UPDATE work SET branch='' WHERE id='A1'")
    _set_updated(top, "A1", 2_000_000)
    _set_updated(top, "A0", 3_000_000)
    other = eng(top, "ci", "--json")
    assert other.code == 0 and set(json.loads(other.out)["stored"]) == {"A0"}, other.out


def test_an_item_hydrated_from_a_committed_state_json_never_takes_a_plain_ci(eng, gh, tmp_path):
    """The security review of 0.7.1: state.json is data. A finished item it plants (any `updated`) is not this clone's work:
    the newest LOCAL finished item takes the pull request, and an imported item that names the branch takes nothing from
    the open one."""
    top = enrolled(tmp_path, branch="feat/x")
    gh.add_pr("feat/x", head(top))
    _finished_item(top)  # A0, finished here
    with Ledger.open(top) as led:
        led.mark_locally_checked("A1", "fp")
    _set_updated(top, "A0", 1_000_000)
    _set_updated(top, "A1", 9_000_000_000)
    with Ledger.open(top) as led, led.tx():
        led._x("UPDATE work SET origin='imported' WHERE id='A1'")
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    assert set(json.loads(run.out)["stored"]) == {"A0"}, run.out
    with Ledger.open(top) as led:
        assert led.delivery("A1") == {}


def test_a_finished_auto_child_does_not_hide_the_finished_root_from_a_plain_ci(eng, gh, tmp_path):
    """R5-H3-1 (missed: children counted): W with an AUTO child; both finished; `gh pr create`; plain `eng ci` stores the
    pull request for W, nothing for the child, whatever the order they were finished in."""
    top = enrolled(tmp_path, branch="feat/x")
    gh.add_pr("feat/x", head(top), base="develop")
    with Ledger.open(top) as led:
        led.interrupt("A1", "AUTO-1", AUTO_OBJECTIVE, ["fix"], next_step="back to it")
        led.mark_locally_checked("AUTO-1", "fp")  # W resumes
        led.mark_locally_checked("A1", "fp")
    _set_updated(top, "AUTO-1", 3_000_000)  # the child is the newest-updated one
    _set_updated(top, "A1", 2_000_000)
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    assert stored(top, "merge")["state"] == "open" and stored(top, "merge")["ref"] == "#101"
    with Ledger.open(top) as led:
        assert led.delivery("AUTO-1") == {}
    assert "AUTO-1" not in run.out


def test_a_second_finished_item_is_served_after_the_first_was_served_by_a_plain_ci(
    eng, gh, tmp_path
):
    """S5-7: A1 was finished and served; A2 is finished later: the plain ci stores for A2 too (the first item no longer
    blocks every later one), and a new open item does not take the pull request recorded for A1 (R5-H3 #1)."""
    top = enrolled(tmp_path, branch="feat/x")
    gh.add_pr("feat/x", head(top))
    with Ledger.open(top) as led:
        led.mark_locally_checked("A1", "fp")
    assert eng(top, "ci").code == 0 and stored(top, "merge")["ref"] == "#101"
    with Ledger.open(top) as led:
        assert led.get("A1")["branch"] == "feat/x"  # what the plain ci found is now recorded for it
        led.new_work("N1", "A new item", ["more"])
    run = eng(top, "ci", "--json")  # N1 is the only open item, but feat/x is A1's branch
    assert run.code == 0, run.out + run.err
    with Ledger.open(top) as led:
        assert led.delivery("N1") == {}
    assert "--work ID" in json.loads(run.out)["not_this_commit"]["N1"]
    with Ledger.open(top) as led:
        led.mark_locally_checked("N1", "fp")
    _set_updated(top, "N1", 9_000_000)
    assert eng(top, "ci").code == 0
    with Ledger.open(top) as led:
        assert led.delivery("N1")["merge"]["ref"] == "#101"


def test_ci_work_names_only_an_active_paused_or_finished_item_of_this_work_tree(eng, gh, tmp_path):
    """R5-H3 #3: `--work ID` for a cancelled item or one of another work tree is refused in one line, nothing stored."""
    top = enrolled(tmp_path, branch="feat/x")
    gh.add_pr("feat/x", head(top))
    with Ledger.open(top) as led:
        led.new_work("C1", "Dropped", ["x"])
        led.cancel("C1", note="not needed")
        led.new_work("F1", "Elsewhere", ["x"], tree="other-tree")
    for bad, why in (("C1", "cancelled"), ("F1", "another work tree")):
        run = eng(top, "ci", "--work", bad)
        assert run.code != 0 and why in run.err and len((run.err or "").strip().splitlines()) <= 3
        with Ledger.open(top) as led:
            assert led.delivery(bad) == {}
    with Ledger.open(top) as led:
        led.mark_locally_checked("A1", "fp")
    assert eng(top, "ci", "--work", "A1").code == 0 and stored(top, "merge")["state"] == "open"


def test_a_finished_item_that_is_not_chosen_is_not_listed_and_the_hint_needs_two_open_items(
    eng, gh, tmp_path
):
    """R5-H3-3: W is the one open item on feat/x with 20 older finished ones: W stores, the output has no line for them
    and never the 'several open items' text; with two open items that text stays."""
    top = enrolled(tmp_path, branch="feat/x")
    gh.add_pr("feat/x", head(top))
    for n in range(20):
        _finished_item(top, f"OLD{n}")
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    assert stored(top, "merge")["ref"] == "#101"
    report = json.loads(run.out)
    assert report["not_this_commit"] == {} and "OLD" not in run.out
    with Ledger.open(top) as led:
        led.new_work("A2", "Second", ["more"])
        led.link("A1", branch="")  # nothing recorded: two open items, none chosen
    two = eng(top, "ci", "--json")
    assert (
        "several open items here: name one with --work ID"
        in json.loads(two.out)["not_this_commit"]["A2"]
    )
    assert "OLD" not in two.out


def test_a_chosen_item_on_a_detached_head_keeps_its_stored_merge(eng, gh, tmp_path):
    """R5-H3-6: no branch to look a pull request up by is not proof that there is none: merge stays open #101."""
    top = enrolled(tmp_path, branch="feat/x")
    sha = head(top)
    gh.add_pr("feat/x", sha)
    assert eng(top, "ci").code == 0 and stored(top, "merge")["ref"] == "#101"
    git(top, "checkout", "-q", "--detach", sha)
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    assert stored(top, "merge")["state"] == "open" and stored(top, "merge")["ref"] == "#101"
    assert "detached HEAD: no pull request lookup" in json.loads(run.out)["not_this_commit"]["A1"]


def test_work_id_does_not_lift_the_recorded_branch_of_an_item(eng, gh, tmp_path):
    """R4-FG3-2: an item recorded on feat/a (no link, as after a recover or an import) is kept even when named while
    another branch is checked out; its merged fact survives."""
    top = enrolled(tmp_path, branch="feat/b", required=("build",))
    gh.run_ok(head(top), "build")
    with Ledger.open(top) as led:
        led.link("A1", branch="feat/a")
        led.set_delivery("A1", "merge", "merged", ref="#7", source="github")
    run = eng(top, "ci", "--work", "A1", "--json")
    assert run.code == 0, run.out + run.err
    assert "its branch is feat/a, not feat/b" in json.loads(run.out)["not_this_commit"]["A1"]
    assert stored(top, "merge")["state"] == "merged" and stored(top, "candidate") == {}


def test_an_item_that_is_not_chosen_keeps_its_stored_merge_when_several_items_are_open(
    eng, gh, tmp_path
):
    """R4-FG3-3: W has an open pull request recorded; an urgent child opens (two open items): a plain `eng ci` stores
    nothing for either, instead of merge `none` and HEAD's candidate and ci."""
    top = enrolled(tmp_path, branch="feat/x")
    gh.add_pr("feat/x", head(top))
    with Ledger.open(top) as led:
        led.set_delivery("A1", "merge", "open", ref="#101", source="github")
        led.new_work("AUTO-1", "Urgent child", ["fix"])
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    report = json.loads(run.out)
    assert "name one with --work ID" in report["not_this_commit"]["A1"]
    with Ledger.open(top) as led:
        assert led.delivery("A1")["merge"]["state"] == "open"
        assert "candidate" not in led.delivery("A1") and led.delivery("AUTO-1") == {}


def test_ci_of_a_merged_linked_item_on_main_reads_no_checks_for_its_pull_request_head(
    eng, gh, tmp_path
):
    """R4-FG3-5: the ci of another commit is thrown away, so its checks are not asked for (one gh call per item)."""
    top, feat, _merged = delivered(tmp_path, gh, tag="v1.0.0")
    with Ledger.open(top) as led:
        led.save_sync_link("A1", pr=next(iter(gh.prs)))
    git(top, "checkout", "-q", "main")
    run = eng(top, "ci")
    assert run.code == 0 and "A1: not this commit" in run.out, run.out + run.err
    assert stored(top, "merge")["state"] == "merged"
    assert not any(f"commits/{feat}/check-runs" in " ".join(c) for c in gh.calls)


@pytest.mark.parametrize("name", ["issue#12", "feat+x", "feature/größe"])
def test_a_branch_name_the_remote_refuses_is_no_pull_request_not_a_traceback(
    eng, gh, tmp_path, name
):
    """R3-FF3-5: GhRemote.find_pr raises ValueError for such a name; `eng ci` treats it as no pull request."""
    top = enrolled(tmp_path, branch=name)
    run = eng(top, "ci", "--json")
    assert run.code == 0, run.out + run.err
    assert "Traceback" not in run.err and stored(top, "merge")["state"] == "none"


def test_a_merged_pull_request_on_another_commit_still_gives_merge_and_release(eng, gh, tmp_path):
    """R3-FF3-4: after the merge, on main, `eng ci` reads merge and release from the item's own pull request; its candidate
    and ci stay what they were (HEAD's checks are not about the feature head)."""
    top, feat, merged = delivered(tmp_path, gh, tag="v1.0.0")
    number = next(iter(gh.prs))
    with Ledger.open(top) as led:
        led.save_sync_link("A1", pr=number)
        led.set_delivery("A1", "ci", "success", ref=feat, source="github")
        led.set_delivery("A1", "candidate", "recorded", ref=feat, source="github")
    git(top, "checkout", "-q", "main")
    run = eng(top, "ci")
    assert run.code == 0 and "A1: not this commit" in run.out, run.out + run.err
    assert stored(top, "merge")["state"] == "merged"
    assert stored(top, "release")["state"] == "tagged" and stored(top, "release")["ref"] == "v1.0.0"
    assert stored(top, "ci")["ref"] == feat and stored(top, "candidate")["ref"] == feat


# ---- S6: required-check names are plain text ---------------------------------------------------------------------------------


def test_required_check_names_from_protection_are_all_judged_and_only_the_display_is_made_safe(
    eng, gh, tmp_path
):
    """R3-FEF-1 / SEC-R6: no name is dropped, so a name that is not plain ASCII cannot hide a failing or missing check."""
    top = enrolled(tmp_path)
    gh.protection = [
        "build (ubuntu-latest, 3.12)",
        "x\x1b[2J",
        "evil" + chr(0x202E) + "name",
        "ok_name",
    ]
    gh.run_ok(head(top), "ok_name")
    gh.run_ok(head(top), "build (ubuntu-latest, 3.12)")
    run = eng(top, "ci", "--json")
    report = json.loads(run.out)
    assert report["required_checks"] == [  # printed escaped, judged exactly
        "build (ubuntu-latest, 3.12)",
        "evilname",  # the bidi override is dropped from what is shown
        "ok_name",
        "x [2J",
    ]
    assert report["required_dropped"] == 0
    assert report["delivery"]["ci"]["state"] == "pending"  # the two unusual names have not reported
    assert "\x1b" not in run.out and chr(0x202E) not in run.out
    text = eng(top, "ci")
    assert "\x1b" not in text.out and chr(0x202E) not in text.out and "ignored" not in text.out


@pytest.mark.parametrize(
    "bad_name", ["Build & test", "Build \U0001f680 test", "build – linux", "m" + "x" * 120]
)
def test_a_required_check_with_an_unusual_name_that_fails_or_is_missing_never_gives_success(
    eng, gh, tmp_path, bad_name
):
    top = enrolled(tmp_path)
    gh.protection = ["lint", bad_name]
    gh.run_ok(head(top), "lint")
    missing = json.loads(eng(top, "ci", "--json").out)
    assert missing["delivery"]["ci"]["state"] == "pending"
    assert missing["required_checks"] == [
        sync._safe_name(n, 200) for n in sorted(["lint", bad_name])
    ]
    gh.run_ok(head(top), bad_name, "failure")
    run = eng(top, "ci", "--json")
    ci = json.loads(run.out)["delivery"]["ci"]
    assert run.code == 1 and ci["state"] == "failure", ci
    assert "\x1b" not in run.out and all(ord(c) < 128 for c in ci["detail"])
    assert stored(top, "ci")["state"] == "failure"
    gh.check_runs[head(top)][-1].update(conclusion="success")
    assert json.loads(eng(top, "ci", "--json").out)["delivery"]["ci"]["state"] == "success"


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


def test_a_configuration_that_0_7_0_accepted_still_loads():
    """SEC-R7: '&', '#', '=', an en dash and a long matrix name are valid check names (compared exactly)."""
    names = ["Lint & Test", "a#b=c", "build – linux", "m" + "x" * 150]
    cfg = project.project_from_dict(
        __import__("tomllib").loads(
            f'[github]\nrepo = "{REPO}"\nrequired_checks = {json.dumps(names)}\n'
        )
    )
    assert cfg.github_required_checks == tuple(names)


@pytest.mark.parametrize(
    "table",
    [
        'required_checks = "build"',
        "required_checks = [1]",
        'required_checks = [""]',
        'required_checks = ["a\\nb"]',
        'required_checks = ["a\\u009b2J"]',  # a C1 control (8-bit CSI)
        'required_checks = ["a\\u202eb"]',  # a bidi override
        'required_checks = ["\\u00e9-check"]',  # not plain ASCII
        'required_checks = ["' + "x" * 201 + '"]',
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
