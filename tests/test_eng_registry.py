"""The registry of privately enrolled work trees (eng/enroll.py): what `migrate export` reads to find the private plans.

Every enrollment path records the work tree (path, time first seen, origin URL without credentials); `eng unenroll --apply`
removes it; an entry whose folder is gone disappears on the next read; the file is capped; and nothing that goes wrong with
it (a file that cannot be written, a damaged one) ever stops an enrollment, because the SessionStart hook calls it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from eng_helpers import ctl, git, make_repo

from claude_hr import jsonio, paths
from claude_hr.eng import enroll as E
from claude_hr.eng import project as PR

PASSWORD = "S3cret" + "Pass"
ISO = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"


def repo_with_origin(tmp_path: Path, name: str, origin: str | None = None) -> Path:
    top = make_repo(tmp_path / name)
    if origin:
        git(top, "remote", "add", "origin", origin)
    return top


def rows() -> list[dict]:
    return json.loads(E.registry_path().read_text(encoding="utf-8"))["worktrees"]


def test_a_private_enrollment_registers_the_work_tree_without_credentials(tmp_path):
    import re

    top = repo_with_origin(tmp_path, "app", f"https://alice:{PASSWORD}@github.com/acme/app.git")
    assert E.enroll_private(top, apply=True).ok
    (row,) = rows()
    assert Path(row["path"]) == top
    assert re.fullmatch(ISO, row["first_seen"])
    assert row["origin"] == "https://github.com/acme/app.git"
    assert PASSWORD not in E.registry_path().read_text(encoding="utf-8")


def test_a_work_tree_without_an_origin_is_registered_with_null(tmp_path):
    top = repo_with_origin(tmp_path, "solo")
    assert E.enroll_private(top, apply=True).ok
    assert [r["origin"] for r in rows()] == [None]


def test_a_dry_run_registers_nothing(tmp_path):
    top = repo_with_origin(tmp_path, "app", "https://github.com/acme/app.git")
    assert E.enroll_private(top, apply=False).ok
    assert not E.registry_path().exists()


def test_a_refused_enrollment_registers_nothing(tmp_path):
    top = repo_with_origin(tmp_path, "app")
    (top / ".claude").mkdir()
    (top / ".claude" / "hr-eng.toml").write_text("x", encoding="utf-8")
    git(top, "add", "-f", ".claude/hr-eng.toml")
    git(top, "commit", "-qm", "tracked")
    out = E.enroll_private(top, apply=True)
    assert not out.ok and out.code == "tracked"
    assert not E.registry_path().exists()


def test_the_session_hook_enrollment_registers_too(tmp_path):
    top = repo_with_origin(tmp_path, "client", "git@github.com:acme/client.git")
    result = E.auto_enroll(top)
    assert result.status == "enrolled"
    (row,) = rows()
    assert Path(row["path"]) == top and row["origin"] == "github.com:acme/client.git"


def test_repair_registers_a_work_tree_enrolled_before_the_registry_existed(tmp_path):
    top = repo_with_origin(tmp_path, "old", "https://github.com/acme/old.git")
    assert E.enroll_private(top, apply=True).ok
    E.registry_path().unlink()
    assert E.repair_private(top).ok
    assert [Path(r["path"]) for r in rows()] == [top]


def test_enrolling_again_keeps_the_time_first_seen_and_one_entry(tmp_path):
    top = repo_with_origin(tmp_path, "app", "https://github.com/acme/app.git")
    assert E.enroll_private(top, apply=True).ok
    data = json.loads(E.registry_path().read_text(encoding="utf-8"))
    data["worktrees"][0]["first_seen"] = "2020-01-02T03:04:05Z"
    E.registry_path().write_text(json.dumps(data), encoding="utf-8")
    assert E.enroll_private(top, apply=True).ok
    (row,) = rows()
    assert row["first_seen"] == "2020-01-02T03:04:05Z"


def test_an_entry_whose_folder_is_gone_is_pruned_on_read_and_on_the_next_write(tmp_path):
    gone = repo_with_origin(tmp_path, "gone")
    kept = repo_with_origin(tmp_path, "kept")
    assert E.enroll_private(gone, apply=True).ok and E.enroll_private(kept, apply=True).ok
    import shutil

    shutil.rmtree(gone, onerror=lambda f, p, e: (os.chmod(p, 0o700), f(p)))
    assert [Path(r["path"]) for r in E.registry_read()] == [kept]
    assert len(rows()) == 2, "reading alone does not rewrite the file"
    third = repo_with_origin(tmp_path, "third")
    assert E.enroll_private(third, apply=True).ok
    assert sorted(Path(r["path"]).name for r in rows()) == ["kept", "third"]


def test_the_registry_is_capped_and_the_oldest_entries_go_first(tmp_path):
    folders = []
    for n in range(E.REGISTRY_CAP + 5):
        folder = tmp_path / f"w{n}"
        folder.mkdir()
        folders.append(folder)
        assert E.registry_add(folder)
    kept = [Path(r["path"]) for r in rows()]
    assert len(kept) == E.REGISTRY_CAP
    assert kept[0] == folders[5] and kept[-1] == folders[-1]


def test_unenroll_apply_removes_the_entry_and_a_dry_run_does_not(tmp_path):
    top = repo_with_origin(tmp_path, "app", "https://github.com/acme/app.git")
    other = repo_with_origin(tmp_path, "other")
    assert E.enroll_private(top, apply=True).ok and E.enroll_private(other, apply=True).ok
    dry = ctl("eng", "unenroll", cwd=top)
    assert dry.returncode == 0, dry.stderr
    assert len(rows()) == 2
    done = ctl("eng", "unenroll", "--apply", cwd=top)
    assert done.returncode == 0, done.stderr
    assert [Path(r["path"]) for r in rows()] == [other]


def test_a_registry_that_cannot_be_written_never_breaks_the_enrollment(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(jsonio, "atomic_write_text", boom)
    top = repo_with_origin(tmp_path, "app")
    out = E.enroll_private(top, apply=True)
    assert out.ok and not out.result.errors
    assert (top / PR.CONFIG_REL).is_file() and (top / ".claude/hr/handoff/CURRENT.md").is_file()
    assert E.registry_add(top) is False
    assert E.registry_remove(top) is False


def test_a_state_folder_that_is_a_file_never_breaks_the_enrollment(tmp_path):
    state = paths.state_dir()
    state.parent.mkdir(parents=True, exist_ok=True)
    if state.exists():
        import shutil

        shutil.rmtree(state)
    state.write_text("in the way", encoding="utf-8")
    top = repo_with_origin(tmp_path, "app")
    assert E.auto_enroll(top).status == "enrolled"
    assert (top / PR.CONFIG_REL).is_file()


@pytest.mark.parametrize(
    "text", ["not json", "[]", '{"worktrees": 5}', '{"worktrees": [1, "x", {"path": 3}]}', ""]
)
def test_a_damaged_registry_reads_as_empty_and_is_replaced_by_the_next_enrollment(tmp_path, text):
    E.registry_path().parent.mkdir(parents=True, exist_ok=True)
    E.registry_path().write_text(text, encoding="utf-8")
    assert E.registry_read() == []
    top = repo_with_origin(tmp_path, "app")
    assert E.enroll_private(top, apply=True).ok
    assert [Path(r["path"]) for r in rows()] == [top]


@pytest.mark.parametrize(
    "url, want",
    [
        (f"https://alice:{PASSWORD}@github.com/acme/app.git", "https://github.com/acme/app.git"),
        ("https://" + "x" * 3 + ":p@ss@github.com/a/b.git", "https://github.com/a/b.git"),
        ("https://" + "ghp_" + "A" * 36 + "@github.com/a/b.git", "https://github.com/a/b.git"),
        ("ssh://git@github.com/a/b.git", "ssh://github.com/a/b.git"),
        ("git@github.com:acme/app.git", "github.com:acme/app.git"),
        ("https://github.com/a/b.git?token=abc#frag", "https://github.com/a/b.git"),
        ("/srv/git/app.git", "/srv/git/app.git"),
        ("", None),
        ("   ", None),
        ("https://github.com/a/b c.git", None),
        ("https://github.com/" + "a" * 600, None),
    ],
)
def test_clean_origin_removes_credentials_and_refuses_odd_text(url, want):
    assert E.clean_origin(url) == want


def test_the_origin_is_read_from_the_config_file_without_starting_git(tmp_path, monkeypatch):
    import subprocess

    top = repo_with_origin(tmp_path, "app", "https://github.com/acme/app.git")
    git(top, "remote", "add", "upstream", "https://github.com/other/app.git")

    def no_process(*args, **kwargs):
        raise AssertionError("the registry must not start a process")

    monkeypatch.setattr(subprocess.Popen, "__init__", no_process)
    assert E.origin_of(top / ".git") == "https://github.com/acme/app.git"
    assert E.registry_add(top, top / ".git")
    assert E.origin_of(tmp_path / "nowhere") is None


def test_the_enrollment_texts_say_what_migrate_now_does(tmp_path):
    top = repo_with_origin(tmp_path, "app")
    _actions, notes = E.plan_enrollment(top, private=True)
    note = next(n for n in notes if n.startswith("eng: private: nothing to commit"))
    assert (
        "migrate export" in note and "migrate import" in note and "claude-migrate skill" not in note
    )
    readme = E._PRIVATE_HANDOFF_README
    assert (
        "migrate export" in readme
        and "migrate import" in readme
        and "claude-migrate skill" not in readme
    )
    assert "no review path" in readme and "untracked local files" in readme


def test_the_texts_name_the_real_promote_command(tmp_path):
    """A5: `eng promote` does not exist; the command is `eng lesson promote`."""
    skill = Path(__file__).resolve().parents[1] / "plugins/hr-core/skills/claude-migrate/SKILL.md"
    for text in (E._PRIVATE_HANDOFF_README, skill.read_text(encoding="utf-8")):
        assert "claude-hr-ctl eng lesson promote" in text and "eng promote" not in text
    assert ctl("eng", "lesson", "promote", "--help", cwd=tmp_path).returncode == 0
    assert ctl("eng", "promote", "--help", cwd=tmp_path).returncode != 0


# ---- 0.7.1 fixes: the membership test starts no stat, the hook registers once, every row has a stable id ----------------


def test_registry_has_stats_no_registered_path(tmp_path, monkeypatch):
    """A registered path on a dead share or a WSL distro must not stall every SessionStart (A4)."""
    top = repo_with_origin(tmp_path, "app")
    assert E.registry_add(top)
    data = json.loads(E.registry_path().read_text(encoding="utf-8"))
    data["worktrees"] += [
        {
            "path": f"\\\\unreachable-host\\share\\w{n}",
            "first_seen": "2020-01-01T00:00:00Z",
            "origin": None,
        }
        for n in range(499)
    ]
    E.registry_path().write_text(json.dumps(data), encoding="utf-8")

    def boom(*_a, **_k):
        raise AssertionError("registry_has statted a registered path")

    monkeypatch.setattr(os.path, "isdir", boom)
    monkeypatch.setattr(os.path, "exists", boom)
    assert E.registry_has(top)
    assert E.registry_has("\\\\unreachable-host\\share\\w7")
    assert not E.registry_has(tmp_path / "unknown")


def test_session_start_registers_an_already_private_tree_once(tmp_path):
    """The upgrade path from 0.7.0: a private tree that is not in the registry is put there by SessionStart, and the second
    SessionStart does not rewrite the file (A6)."""
    from eng_helpers import hook

    top = repo_with_origin(tmp_path, "app", f"https://alice:{PASSWORD}@github.com/acme/app.git")
    assert E.enroll_private(top, apply=True).ok
    E.registry_path().unlink()
    first = hook("start", {"session_id": "s1", "source": "startup"}, cwd=top)
    assert first.returncode == 0, first.stderr
    (row,) = rows()
    assert Path(row["path"]) == top and row["origin"] == "https://github.com/acme/app.git"
    before = (E.registry_path().stat().st_mtime_ns, E.registry_path().read_bytes())
    second = hook("start", {"session_id": "s2", "source": "resume"}, cwd=top)
    assert second.returncode == 0, second.stderr
    assert (E.registry_path().stat().st_mtime_ns, E.registry_path().read_bytes()) == before


def test_a_row_keeps_its_id_when_it_moves_and_a_row_of_0_7_0_gets_one(tmp_path):
    a, b = repo_with_origin(tmp_path, "a"), repo_with_origin(tmp_path, "b")
    assert E.registry_add(a) and E.registry_add(b)
    ids = {Path(r["path"]).name: r["id"] for r in rows()}
    assert len(set(ids.values())) == 2
    assert E.registry_add(a)  # moves to the end, keeps its id
    assert {Path(r["path"]).name: r["id"] for r in rows()} == ids
    data = json.loads(E.registry_path().read_text(encoding="utf-8"))
    for r in data["worktrees"]:
        del r["id"]  # what 0.7.0 wrote
    E.registry_path().write_text(json.dumps(data), encoding="utf-8")
    E.registry_ensure_ids()
    again = {Path(r["path"]).name: r["id"] for r in rows()}
    assert len(set(again.values())) == 2 and all(
        isinstance(v, int) and v > 0 for v in again.values()
    )
    E.registry_ensure_ids()
    assert {Path(r["path"]).name: r["id"] for r in rows()} == again
