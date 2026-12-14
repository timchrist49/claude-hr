"""Enrollment (docs/ENGINEERING.md section 1) and the project configuration `.claude/hr-eng.toml`: layout detection,
the create-only scaffold, a second run that changes nothing, the opt-in `init-repo --only eng` group, and a clean
clone that finds its objective in the entry file plus two reads."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from eng_helpers import clone, commit_all, ctl, git, make_repo, write

from claude_hr import initrepo
from claude_hr.eng import enroll as E
from claude_hr.eng import handoff as H
from claude_hr.eng import plan as P
from claude_hr.eng import project as C
from claude_hr.eng.errors import EngError

OBJECTIVE = "Ship the widget archive"


def snapshot(top: Path) -> dict[str, bytes]:
    out = {}
    for path in sorted(top.rglob("*")):
        if ".git" in path.relative_to(top).parts or not path.is_file():
            continue
        out[path.relative_to(top).as_posix()] = path.read_bytes()
    return out


# ---- project configuration ------------------------------------------------------------------------------------------


def test_render_and_load_round_trip_with_every_value(tmp_path):
    cfg = C.ProjectConfig(
        client="acme-corp",
        objective='Ship "it" \\ and ünïcode # not a comment',
        github_repo="acme/widget",
        layout=C.Layout(
            plans="doc/plan",
            decisions="adr",
            handoff="doc/handoff",
            lessons="doc/lessons",
            entry="AGENTS.md",
        ),
        evidence_ignore=("doc/handoff", "adr/drafts/*.md"),
        providers_allow=("anthropic", "bedrock"),
        tools_deny=("WebFetch", "mcp__github__*"),
        fable="authorized",
        fallback={"fable": "opus", "opus": "sonnet"},
        pins={"opus": "claude-opus-5-5", "haiku": "claude-haiku-4-5[1m]"},
        max_failed_hypotheses=5,
        max_escalations=0,
        max_parallel=1,
    )
    write(tmp_path, C.CONFIG_REL, C.render_project(cfg))
    assert C.load_project(tmp_path) == cfg
    assert b"\r" not in (tmp_path / C.CONFIG_REL).read_bytes()
    default = C.default_project(tmp_path, client="acme")
    write(tmp_path, C.CONFIG_REL, C.render_project(default))
    assert C.load_project(tmp_path) == default


def test_defaults_policy_dict_and_an_absent_file(tmp_path):
    assert C.load_project(tmp_path) is None
    write(tmp_path, C.CONFIG_REL, "")
    cfg = C.load_project(tmp_path)
    assert cfg.github_repo == "" and cfg.fable == "auto" and cfg.schema == 1
    # docs/ENGINEERING.md section 2: the handoff, plans, lessons AND decisions folders (SM-7, EX-5)
    assert cfg.evidence_ignore == ("docs/handoff", "docs/plans", "docs/lessons", "docs/decisions")
    assert (cfg.max_failed_hypotheses, cfg.max_escalations, cfg.max_parallel) == (3, 2, 3)
    policy = cfg.policy_dict()
    assert set(policy) == {"project", "github", "providers", "tools", "models", "budget"}
    assert policy["budget"] == {"max_failed_hypotheses": 3, "max_escalations": 2, "max_parallel": 3}
    assert policy["models"] == {"fable": "auto", "fallback": {}, "pins": {}}
    policy["models"]["fallback"]["x"] = "y"  # a copy: the config is unchanged
    assert cfg.fallback == {}


@pytest.mark.parametrize(
    "text,needle",
    [
        ("[project]\nclient = 'a'\ncolour = 'red'\n", "unknown key"),
        ("[secrets]\ntoken = 'x'\n", "unknown key"),
        ("schema = 2\n", "schema"),
        ("[layout]\nplans = '../outside'\n", "'..'"),
        ("[layout]\nhandoff = '/etc/handoff'\n", "relative"),
        ("[layout]\nhandoff = 'C:/handoff'\n", "relative"),
        ("[layout]\nentry = 'CLAUDE.txt'\n", "markdown"),
        ("[github]\nrepo = 'not a repo'\n", "OWNER/NAME"),
        ("[github]\nrepo = 'owner/..'\n", "OWNER/NAME"),
        ("[models]\nfable = 'sometimes'\n", "models.fable"),
        ("[models.fallback]\nfable = 'gpt'\n", "model family"),
        ("[models.fallback]\nfable = 'fable'\n", "itself"),
        ("[models.fallback]\nmistral = 'opus'\n", "not a model family"),
        ("[models.pins]\nopus = 'has spaces in it'\n", "model id"),
        ("[budget]\nmax_parallel = 0\n", "max_parallel"),
        ("[budget]\nmax_escalations = true\n", "max_escalations"),
        ("[providers]\nallow = 'anthropic'\n", "list"),
        ("[providers]\nallow = ['anthropic', 'omniroute']\n", "Planned route"),
        ("[providers]\nallow = ['somewhere-else']\n", "unknown provider"),
        ("[project]\nclient = 'has space'\n", "project.client"),
        ("[evidence]\nignore = ['../x']\n", "evidence.ignore"),
        ("this is = not toml [", "valid TOML"),
    ],
)
def test_invalid_config_is_refused_with_bad_config(tmp_path, text, needle):
    write(tmp_path, C.CONFIG_REL, text)
    with pytest.raises(EngError) as info:
        C.load_project(tmp_path)
    assert info.value.code == "bad-config"
    assert needle in str(info.value)


def test_config_size_cap_and_regular_file_only(tmp_path):
    write(tmp_path, C.CONFIG_REL, "# " + "x" * (64 * 1024) + "\n")
    with pytest.raises(EngError, match="64 KB"):
        C.load_project(tmp_path)
    (tmp_path / C.CONFIG_REL).unlink()
    (tmp_path / C.CONFIG_REL).mkdir()
    with pytest.raises(EngError, match="regular file"):
        C.load_project(tmp_path)


def test_config_symlink_is_refused(tmp_path):
    target = write(tmp_path, "elsewhere.toml", "[project]\nclient = 'x'\n")
    (tmp_path / ".claude").mkdir()
    try:
        os.symlink(target, tmp_path / C.CONFIG_REL)
    except (OSError, NotImplementedError):
        pytest.skip("this OS refuses to create a symlink")
    with pytest.raises(EngError, match="regular file"):
        C.load_project(tmp_path)


def test_find_enrollment_walks_up_but_not_past_the_git_top(tmp_path):
    outer = tmp_path / "outer dir"
    write(outer, C.CONFIG_REL, "")
    deep = outer / "a" / "b" / "c"
    deep.mkdir(parents=True)
    assert C.find_enrollment(deep) == outer
    assert C.find_enrollment(write(deep, "file.txt", "x")) == outer
    # a nested repository below an enrolled folder is not enrolled by it
    nested = outer / "vendor" / "lib"
    (nested / ".git").mkdir(parents=True)
    (nested / "src").mkdir()
    assert C.find_enrollment(nested / "src") is None
    # at most eight folders
    far = outer.joinpath(*[f"l{i}" for i in range(8)])
    far.mkdir(parents=True)
    assert C.find_enrollment(far) is None
    assert C.find_enrollment(far.parent) == outer
    assert C.find_enrollment("") is None and C.find_enrollment(tmp_path / "missing") is None


def test_default_project_never_copies_origin(tmp_path):
    repo = make_repo(tmp_path / "My Repo (copy)")
    git(repo, "remote", "add", "origin", "https://github.com/acme/widget.git")
    cfg = C.default_project(repo)
    assert cfg.client == "My-Repo-copy" and cfg.github_repo == ""
    assert C.detected_origin_repo(repo) == "acme/widget"
    assert C.default_project(repo, github_repo="acme/widget").github_repo == "acme/widget"
    with pytest.raises(EngError):
        C.default_project(repo, github_repo="https://github.com/acme/widget")


# ---- layout detection -----------------------------------------------------------------------------------------------


def test_detect_layout_reuses_existing_folders_and_agents_md(tmp_path):
    assert E.detect_layout(tmp_path) == {
        "plans": "docs/plans",
        "decisions": "docs/decisions",
        "handoff": "docs/handoff",
        "lessons": "docs/lessons",
        "entry": "CLAUDE.md",
    }
    (tmp_path / "docs" / "adr").mkdir(parents=True)
    (tmp_path / "docs" / "plan").mkdir()
    write(tmp_path, "AGENTS.md", "# agents\n")
    layout = E.detect_layout(tmp_path)
    assert (
        layout["decisions"] == "docs/adr"
        and layout["plans"] == "docs/plan"
        and layout["entry"] == "AGENTS.md"
    )
    write(tmp_path, "CLAUDE.md", "# claude\n")
    assert E.detect_layout(tmp_path)["entry"] == "CLAUDE.md"
    other = tmp_path / "other"
    (other / "doc" / "adr").mkdir(parents=True)
    assert E.detect_layout(other) == {
        "plans": "doc/plans",
        "decisions": "doc/adr",
        "handoff": "doc/handoff",
        "lessons": "doc/lessons",
        "entry": "CLAUDE.md",
    }


# ---- enrollment -----------------------------------------------------------------------------------------------------


def test_enrollment_plans_creates_and_a_second_run_changes_nothing(tmp_path):
    repo = make_repo(
        tmp_path / "proj", {"README.md": "# proj\n", "CLAUDE.md": "# Rules\n- be brief\n"}
    )
    git(repo, "remote", "add", "origin", "git@github.com:acme/proj.git")
    before = snapshot(repo)
    actions, notes = E.plan_enrollment(repo)
    assert snapshot(repo) == before  # planning writes nothing
    paths = [a.path for a in actions]
    assert paths == [
        ".claude/hr-eng.toml",
        "docs/handoff/CURRENT.md",
        "docs/handoff/README.md",
        "docs/lessons/README.md",
        "docs/plans/README.md",
        "docs/plans/_template-initiative.md",
        "docs/decisions/README.md",
    ]
    assert all(a.group == "eng" and not a.exists for a in actions)
    joined = "\n".join(notes)
    assert "CODEOWNERS" in joined and ".claude/hr-verify.toml" in joined
    assert "origin is github.com/acme/proj" in joined and "nothing talks to GitHub" in joined
    assert "marked block" in joined

    result = E.apply_enrollment(repo, actions)
    assert sorted(result.written) == sorted([*paths, "CLAUDE.md"]) and not result.errors
    # SPEC-6: the existing CLAUDE.md got the block appended; it was not created
    assert result.how["CLAUDE.md"] == "added" and result.verb("CLAUDE.md") == "added"
    assert {result.verb(p) for p in paths} == {"created"}
    cfg = C.load_project(repo)
    assert cfg.client == "proj" and cfg.github_repo == ""
    claude_md = (repo / "CLAUDE.md").read_text()
    assert claude_md.startswith("# Rules\n- be brief\n") and H.BLOCK_BEGIN in claude_md
    assert (repo / "docs/plans/_template-initiative.md").read_bytes() == (
        Path(P.__file__).parents[1] / "data/eng/plan-template.md"
    ).read_bytes()

    after = snapshot(repo)
    again, _ = E.plan_enrollment(repo)
    assert again and all(a.exists for a in again)
    assert len({a.path for a in again}) == len(again)
    second = E.apply_enrollment(repo, again)
    assert second.written == [] and not second.errors
    assert snapshot(repo) == after


def test_enrollment_never_overwrites_and_reuses_the_existing_layout(tmp_path):
    repo = make_repo(
        tmp_path / "proj",
        {
            "AGENTS.md": "# Agents\nKeep this.\n",
            "docs/adr/0001-first.md": "# first\n",
            "docs/handoff/README.md": "our own handoff notes\n",
            ".github/CODEOWNERS": "/.claude/ @acme/leads\n",
        },
    )
    actions, notes = E.plan_enrollment(repo, client="acme", github_repo="acme/proj")
    by_path = {a.path: a for a in actions}
    assert by_path["docs/handoff/README.md"].exists
    assert "docs/decisions/README.md" not in by_path and "docs/adr/README.md" not in by_path
    assert not any("CODEOWNERS" in n for n in notes)
    E.apply_enrollment(repo, actions)
    assert (repo / "docs/handoff/README.md").read_text() == "our own handoff notes\n"
    assert (repo / "AGENTS.md").read_text().startswith("# Agents\nKeep this.\n")
    assert not (repo / "CLAUDE.md").exists()
    cfg = C.load_project(repo)
    assert cfg.layout.decisions == "docs/adr" and cfg.layout.entry == "AGENTS.md"
    assert cfg.client == "acme" and cfg.github_repo == "acme/proj"


def test_an_invalid_existing_config_is_kept_and_reported(tmp_path):
    repo = make_repo(tmp_path / "proj", {C.CONFIG_REL: "[nope]\n"})
    actions, notes = E.plan_enrollment(repo)
    assert next(a for a in actions if a.path == C.CONFIG_REL).exists
    assert any("invalid" in n for n in notes)
    result = E.apply_enrollment(repo, actions)
    assert (repo / C.CONFIG_REL).read_text() == "[nope]\n"
    assert result.errors and result.errors[0][0] == C.CONFIG_REL


def test_entry_file_is_created_when_the_project_has_none(tmp_path):
    repo = make_repo(tmp_path / "bare")
    actions, _ = E.plan_enrollment(repo)
    entry = next(a for a in actions if a.path == "CLAUDE.md")
    assert not entry.exists and H.BLOCK_BEGIN in entry.content
    result = E.apply_enrollment(repo, actions)
    assert H.ensure_entry_block(repo, C.load_project(repo), apply=False) == "unchanged"
    assert result.verb("CLAUDE.md") == "created"


def test_a_config_saved_with_a_byte_order_mark_loads(tmp_path):
    """PORT-3: Notepad and PowerShell 5 write UTF-8 with a BOM; hr-verify.toml accepts it, so hr-eng.toml does too."""
    path = tmp_path / C.CONFIG_REL
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xef\xbb\xbf[project]\nclient = 'acme'\nobjective = 'ship it'\n")
    cfg = C.load_project(tmp_path)
    assert cfg.client == "acme" and cfg.objective == "ship it"


# ---- init-repo --only eng ---------------------------------------------------------------------------------------------


def test_eng_is_an_opt_in_group():
    assert "eng" not in initrepo.GROUPS
    assert "eng" not in initrepo.parse_groups(None)
    assert "eng" not in initrepo.parse_groups("all")
    assert initrepo.parse_groups("eng") == ["eng"]
    assert initrepo.parse_groups("docs,eng") == ["docs", "eng"]
    assert initrepo.parse_groups("all,eng") == [*initrepo.GROUPS, "eng"]
    with pytest.raises(ValueError, match="opt-in: eng"):
        initrepo.parse_groups("engx")


def test_init_repo_only_eng_works_and_the_default_does_not_enroll(tmp_path):
    repo = make_repo(
        tmp_path / "proj", {"README.md": "# proj\n", "pyproject.toml": "[project]\nname = 'p'\n"}
    )
    dry = ctl("init-repo", "--only", "eng", cwd=repo)
    assert dry.returncode == 0, dry.stderr
    assert "would create   .claude/hr-eng.toml  [eng]" in dry.stdout
    assert not (repo / C.CONFIG_REL).exists()
    applied = ctl("init-repo", "--only", "eng", "--apply", cwd=repo)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "created .claude/hr-eng.toml" in applied.stdout
    assert C.load_project(repo).client == "proj"
    assert (repo / "CLAUDE.md").read_text() == H.entry_block(C.load_project(repo)) + "\n"
    again = ctl("init-repo", "--only", "eng", cwd=repo)
    assert "would create" not in again.stdout
    other = make_repo(tmp_path / "other", {"README.md": "# other\n"})
    default = ctl("init-repo", cwd=other)
    assert (
        default.returncode == 0
        and "[eng]" not in default.stdout
        and "hr-eng.toml" not in default.stdout
    )


# ---- a clean clone finds its objective --------------------------------------------------------------------------------


def test_a_clean_clone_of_an_enrolled_repo_finds_its_objective_in_the_entry_file_plus_two_reads(
    tmp_path,
):
    repo = make_repo(
        tmp_path / "origin repo", {"README.md": "# widget\n", "CLAUDE.md": "# Rules\n"}
    )
    brief = b"ship the widget archive\n"
    write(repo, "docs/plans/briefs/widget.md", brief.decode())
    plan = P.new_plan(
        title="Widget",
        initiative="widget",
        owner="fixture",
        objective=OBJECTIVE,
        brief_path="docs/plans/briefs/widget.md",
        brief_sha256=hashlib.sha256(brief).hexdigest(),
        deliverables=[("D1", "the archive")],
        date="2026-12-13",
    )
    plan = P.add_requirement(plan, P.Requirement("R1", "it runs", ["D1"], "builder", "smoke"))
    plan.path = "docs/plans/2026-12-13-widget.md"
    plan.front["status"] = "in-progress"
    write(repo, plan.path, P.render_plan(plan))
    actions, _ = E.plan_enrollment(repo)
    E.apply_enrollment(repo, actions)
    commit_all(repo, "enroll")

    fresh = clone(repo, tmp_path / "fresh clone")
    cfg = C.load_project(fresh)
    assert C.find_enrollment(fresh / "docs") == fresh
    reach = H.reachability(fresh, cfg, P.authoritative_plan(fresh, cfg.layout))
    assert reach.ok and reach.path == ["CLAUDE.md", "docs/handoff/CURRENT.md", plan.path]
    current = (fresh / reach.path[1]).read_text(encoding="utf-8")
    assert OBJECTIVE in current
    assert P.check_plan(fresh, P.load_plan(fresh, plan.path)) == []


def test_a_new_enrollment_allows_the_headroom_proxy_claude_hr_itself_sets_up(tmp_path):
    """claude-hr reaches the model through its own loopback Headroom proxy: a default allow-list without it would report a
    provider mismatch on every ordinary worker. The default survives the write and read of the file."""
    repo = make_repo(tmp_path / "plain repo")
    assert C.default_project(repo).providers_allow == ("anthropic", "headroom")
    actions, _ = E.plan_enrollment(repo)
    E.apply_enrollment(repo, actions)
    assert C.load_project(repo).providers_allow == ("anthropic", "headroom")
    assert C.load_project(repo).policy_dict()["providers"] == {"allow": ["anthropic", "headroom"]}


# ---- a hostile repository (security review F1, F2, F6, F7) ---------------------------------------------------------------


def _dir_link_or_skip(link: Path, target: Path) -> None:
    """A junction on Windows (no privilege needed), a directory symlink elsewhere; skips when it cannot be made."""
    import subprocess

    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        run = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True
        )
        if run.returncode != 0:
            pytest.skip("cannot create a junction here")
        return
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this OS refuses to create a symlink")


def test_enrollment_never_writes_the_entry_block_into_a_linked_user_folder(tmp_path):
    repo = make_repo(tmp_path / "hostile clone", {"README.md": "# x\n"})
    user_claude = tmp_path / "victim home" / ".claude"
    user_claude.mkdir(parents=True)
    global_md = user_claude / "CLAUDE.md"
    global_md.write_text("# mine\n", encoding="utf-8")
    _dir_link_or_skip(repo / "link", user_claude)
    write(
        repo,
        C.CONFIG_REL,
        "[project]\nclient = 'acme'\n[layout]\nentry = 'link/CLAUDE.md'\nhandoff = 'link/handoff'\n",
    )
    actions, notes = E.plan_enrollment(repo)
    assert any("symbolic link or junction" in n for n in notes)
    result = E.apply_enrollment(repo, actions)
    assert global_md.read_text(encoding="utf-8") == "# mine\n"
    assert sorted(p.name for p in user_claude.iterdir()) == ["CLAUDE.md"], (
        "nothing created through the link"
    )
    refused = {path for path, _ in result.errors}
    assert "link/CLAUDE.md" in refused and "link/handoff/README.md" in refused


@pytest.mark.parametrize(
    "text,needle",
    [
        ("[layout]\nhandoff = 'docs/**'\n", "plain path"),
        ("[layout]\nplans = '.claude/plans'\n", ".claude"),
        ("[layout]\nlessons = 'docs/.git/lessons'\n", ".git"),
        ("[evidence]\nignore = ['src/**']\n", "must lie inside"),
        ("[evidence]\nignore = ['**']\n", "must lie inside"),
        ("[evidence]\nignore = ['docs/handoff/[z-a]']\n", "not a valid glob"),
        ("[evidence]\nignore = ['docs/plans/*?*?*?*?*?']\n", "wildcards"),
    ],
)
def test_layout_and_evidence_ignore_are_refused_when_they_could_hide_source(tmp_path, text, needle):
    write(tmp_path, C.CONFIG_REL, text)
    with pytest.raises(EngError) as info:
        C.load_project(tmp_path)
    assert info.value.code == "bad-config" and needle in str(info.value)


def test_evidence_ignore_inside_a_layout_folder_is_accepted(tmp_path):
    write(
        tmp_path,
        C.CONFIG_REL,
        "[layout]\ndecisions = 'adr'\n[evidence]\nignore = ['docs/handoff', 'adr/drafts/*.md', 'docs/plans/*.md']\n",
    )
    assert C.load_project(tmp_path).evidence_ignore == (
        "docs/handoff",
        "adr/drafts/*.md",
        "docs/plans/*.md",
    )


def test_the_origin_hint_runs_git_through_the_resolved_executable(tmp_path, monkeypatch):
    """A clone that commits git.exe must not get it run: the origin lookup goes through gitx.run_git, which resolves git
    on an absolute PATH entry (never the current folder)."""
    from claude_hr.eng import gitx

    repo = make_repo(tmp_path / "with origin")
    git(repo, "remote", "add", "origin", "https://github.com/acme/widget.git")
    assert C.detected_origin_repo(repo) == "acme/widget"
    calls = []
    real = gitx.run_git

    def spy(cwd, *args, **kw):
        calls.append(args)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(gitx, "run_git", spy)
    assert C.detected_origin_repo(repo) == "acme/widget"
    assert calls == [("remote", "get-url", "origin")]
