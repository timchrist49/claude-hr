"""The pilot package (claude_hr.eng.pilot, docs/ENGINEERING.md section 10): a deterministic build from a clean commit, a
preview that changes nothing, apply with a snapshot and an automatic restore, health, rollback, recovery after a crash at
every step, the sandbox guard, and the same output from the standalone pilot.py.

No real installer and no real uv run here: the "installer" is a fake runner injected through `installer_runner`, and the
commands it installs (claude-hr, claude-hr-ctl, claude-hr-hook, claude) are tiny Python stand-ins in sandbox folders whose
names contain spaces. tests/pilot/sandbox-install.sh and .ps1 run the real installer; they are only syntax-checked here.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest
from eng_helpers import REPO_ROOT, child_env, commit_all, git, make_repo, write

from claude_hr.eng import pilot

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is needed")

FAKETOOL = """import sys
kind, version, args = sys.argv[1], sys.argv[2], sys.argv[3:]
if kind == "hook":
    sys.stdin.read()
    sys.exit(0 if args[:1] == ["bash-guard"] else 2)
if args[:1] == ["--version"]:
    print("2.1.300 (Claude Code)" if kind == "claude" else "claude-hr " + version)
sys.exit(0)
"""
OLD, NEW = "0.3.7", "0.4.0"
INSTALLER = "install.ps1" if os.name == "nt" else "install.sh"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree(root: Path) -> dict[str, str]:
    """Relative name -> sha256 of every file below `root` (the test's own view, independent of pilot.py)."""
    out = {}
    for base, _dirs, files in os.walk(root):
        for name in files:
            p = Path(base, name)
            out[p.relative_to(root).as_posix()] = sha(p.read_bytes())
    return out


def rm(path: Path) -> None:
    def retry(func, p, _exc):  # git objects are read-only on Windows
        os.chmod(p, 0o700)
        func(p)

    shutil.rmtree(path, **({"onexc": retry} if sys.version_info >= (3, 12) else {"onerror": retry}))


def code_of(excinfo) -> str:
    return getattr(excinfo.value, "code", "")


class Sandbox:
    """A worker with claude-hr 0.3.7 installed from a git checkout, every folder redirected into tmp_path."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = root / "home"
        self.hr = self.home / ".claude-hr"
        self.repo = self.hr / "repo"
        self.config = self.hr / "config.toml"
        self.claude = self.home / ".claude"
        self.tooldir = root / "tool dir"
        self.toolbin = root / "tool bin"
        self.claudebin = root / "claude bin"
        self.faketool = root / "faketool.py"
        self.omni = self.toolbin / "claudehr-omni"
        for d in (self.claude, self.tooldir, self.toolbin, self.claudebin):
            d.mkdir(parents=True, exist_ok=True)
        self.faketool.write_text(FAKETOOL, encoding="utf-8")
        env = child_env()
        for key in list(env):
            if key.startswith("CLAUDE_HR_"):
                env.pop(key)
        env.update(
            CLAUDE_HR_USER_HOME=str(self.home),
            CLAUDE_HR_HOME=str(self.hr),
            CLAUDE_CONFIG_DIR=str(self.claude),
            UV_TOOL_DIR=str(self.tooldir),
            UV_TOOL_BIN_DIR=str(self.toolbin),
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            PATH=str(self.claudebin),
            CLAUDE_HR_PILOT_SANDBOX="1",
        )
        self.env = env

    def tool(self, bindir: Path, name: str, kind: str, version: str) -> None:
        if os.name == "nt":
            line = f'@"{sys.executable}" "{self.faketool}" {kind} {version} %*\r\n'
            (bindir / f"{name}.cmd").write_text(line, encoding="utf-8")
        else:
            p = bindir / name
            p.write_text(
                f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(self.faketool))}"
                f' {kind} {version} "$@"\n',
                encoding="utf-8",
            )
            p.chmod(0o755)

    def install_tools(self, version: str) -> None:
        for name, kind in (
            ("claude-hr", "hr"),
            ("claude-hr-ctl", "hr"),
            ("claude-hr-hook", "hook"),
        ):
            self.tool(self.toolbin, name, kind, version)
        (self.tooldir / "claude-hr").mkdir(exist_ok=True)
        (self.tooldir / "claude-hr" / "marker.txt").write_text(version, encoding="utf-8")

    def remove_tools(self) -> None:
        for p in self.toolbin.glob("claude-hr*"):
            p.unlink()
        shutil.rmtree(self.tooldir / "claude-hr", ignore_errors=True)

    def drop(self, name: str) -> None:
        for p in self.toolbin.glob(name + "*"):
            p.unlink()

    def version(self) -> str:
        return pilot._installed_version(pilot._Paths(self.env))[0]

    def settings(self) -> dict:
        try:
            return json.loads((self.claude / "settings.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def enable_eng(self, on: bool) -> None:
        data = self.settings()
        plugins = data.setdefault("enabledPlugins", {})
        if on:
            plugins[pilot.ENG_PLUGIN] = True
        else:
            plugins.pop(pilot.ENG_PLUGIN, None)
        write(self.claude, "settings.json", json.dumps(data, indent=2))


@pytest.fixture
def sb(tmp_path) -> Sandbox:
    s = Sandbox(tmp_path / "sb x")
    make_repo(
        s.repo,
        {
            "src/claude_hr/__init__.py": f'__version__ = "{OLD}"\n',
            "install.sh": "#!/usr/bin/env bash\n",
            "install.ps1": "Write-Host old\n",
        },
    )
    write(s.hr, "config.toml", "# my own comment\n[plugins]\nextra = []\n")
    write(
        s.claude,
        "settings.json",
        json.dumps({"enabledPlugins": {"hr-core@claude-hr": True, pilot.ENG_PLUGIN: True}}),
    )
    s.install_tools(OLD)
    s.tool(s.claudebin, "claude", "claude", "x")
    s.tool(
        s.claudebin, "uv", "uv", "x"
    )  # the fake runner does the installing; a rollback needs uv to be found (no bare names)
    s.omni.write_text("#!/bin/sh\n# stand-in for the routed launcher\n", encoding="utf-8")
    return s


def source_repo(path: Path) -> Path:
    repo = make_repo(
        path,
        {
            "src/claude_hr/__init__.py": f'__version__ = "{NEW}"\n',
            "install.sh": "#!/usr/bin/env bash\necho fake installer\n",
            "install.ps1": "Write-Host fake installer\n",
            "README.md": "# fixture claude-hr\n",
            "dir with space/file name.txt": "spaces survive\n",
            "tools/run.sh": "#!/bin/sh\necho run\n",
            # the package carries the COMMITTED copies of these two (a build refuses a commit without them)
            "src/claude_hr/eng/pilot.py": Path(pilot.__file__).read_text(encoding="utf-8"),
            "src/claude_hr/data/eng/PILOT.md": (
                Path(pilot.__file__).parents[1] / "data" / "eng" / "PILOT.md"
            ).read_text(encoding="utf-8"),
        },
    )
    (repo / "tools" / "run.sh").chmod(
        0o755
    )  # where the file system has modes, `git add -A` takes this one
    git(repo, "update-index", "--chmod=+x", "tools/run.sh")
    commit_all(repo, "make run.sh executable")
    return repo


@pytest.fixture
def pkg(tmp_path) -> pilot.BuildResult:
    return pilot.build(source_repo(tmp_path / "source repo"), tmp_path / "out dir")


class FakeRunner:
    """Stands in for install.sh / install.ps1, uv, claude and claude-hr-ctl, doing what each would do to the sandbox."""

    def __init__(
        self, s: Sandbox, *, install_rc: int = 0, version: str = "", kill: bool = False
    ) -> None:
        self.s, self.install_rc, self.version, self.kill = s, install_rc, version, kill
        self.calls: list[list[str]] = []

    def __call__(self, argv: list, env: dict, cwd: str) -> int:
        a = [str(x) for x in argv]
        self.calls.append(a)
        assert pilot.CRASH_ENV not in env, "the crash switch must not reach the installer"
        assert env["UV_TOOL_DIR"] == str(self.s.tooldir) and env["CLAUDE_HR_HOME"] == str(self.s.hr)
        flag = "-Local" if os.name == "nt" else "--local"
        if flag in a:
            src = Path(a[a.index(flag) + 1])
            assert Path(a[a.index(flag) - 1]) == src / INSTALLER
            rm(self.s.repo)
            if self.kill:
                raise SystemExit(99)
            if self.install_rc:
                write(self.s.repo, "half.txt", "half copied\n")
                return self.install_rc
            shutil.copytree(src, self.s.repo, ignore=shutil.ignore_patterns(".git"))
            self.s.install_tools(self.version or NEW)
            return 0
        if a[1:4] == ["tool", "install", "--force"]:
            text = (Path(a[-1]) / "src" / "claude_hr" / "__init__.py").read_text(encoding="utf-8")
            self.s.install_tools(text.split('"')[1])
            return 0
        if a[1:3] == ["tool", "uninstall"]:
            self.s.remove_tools()
            return 0
        raise AssertionError(f"unexpected command: {a}")


def old_state(s: Sandbox, repo_before: dict) -> None:
    assert tree(s.repo) == repo_before, (
        "the repo folder (with .git) must be byte-identical to the snapshot"
    )
    assert s.version() == OLD
    assert not (s.hr / "pilot" / "installed.json").exists()


def new_state(s: Sandbox, b: pilot.BuildResult) -> None:
    assert s.version() == NEW
    assert (
        not (s.repo / ".git").exists() and (s.repo / "dir with space" / "file name.txt").is_file()
    )
    assert (
        json.loads((s.hr / "pilot" / "installed.json").read_text(encoding="utf-8"))["digest"]
        == b.sha256
    )
    assert pilot.health(s.env).ok


# ---- build --------------------------------------------------------------------------------------------------------------
def test_build_is_deterministic_whatever_the_checkout_mtimes(tmp_path, capsys):
    repo = source_repo(tmp_path / "src")
    first = pilot.build(repo, tmp_path / "a")
    later = time.time() + 3600
    for base, _dirs, files in os.walk(repo):
        if ".git" not in Path(base).parts:
            for name in files:
                os.utime(Path(base, name), (later, later))
    second = pilot.build(repo, tmp_path / "b")
    assert first.sha256 == second.sha256
    assert first.path.read_bytes() == second.path.read_bytes()
    assert first.sha256 == sha(first.path.read_bytes())
    assert first.path.name == "claude-hr-worker-v9-pilot-1.tar.gz"
    assert first.sha256_path.read_text(encoding="utf-8") == f"{first.sha256}  {first.path.name}\n"
    assert (first.version, first.commit) == (NEW, git(repo, "rev-parse", "HEAD"))
    assert pilot.main(["build", str(repo), "--out", str(tmp_path / "c"), "--number", "3"]) == 0
    printed = capsys.readouterr().out.splitlines()[0]
    third = tmp_path / "c" / "claude-hr-worker-v9-pilot-3.tar.gz"
    assert printed == f"{sha(third.read_bytes())}  {third.name}"
    assert sha(third.read_bytes()) != first.sha256  # the number is part of the content


def test_build_refuses_a_dirty_tree_an_unborn_head_and_a_bad_number(tmp_path):
    repo = source_repo(tmp_path / "src")
    write(repo, "README.md", "edited, not committed\n")
    with pytest.raises(pilot.PilotError) as e:
        pilot.build(repo, tmp_path / "out")
    assert code_of(e) == "dirty-tree" and "README.md" in str(e.value)
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    with pytest.raises(pilot.PilotError) as e:
        pilot.build(empty, tmp_path / "out")
    assert code_of(e) == "unborn-head"
    outside = tmp_path / "out-of-git"
    outside.mkdir()
    with pytest.raises(pilot.PilotError) as e:
        pilot.build(outside, tmp_path / "out")
    assert code_of(e) == "not-a-repo"
    git(repo, "checkout", "--", "README.md")
    with pytest.raises(pilot.PilotError) as e:
        pilot.build(repo, tmp_path / "out", number=0)
    assert code_of(e) == "bad-number"
    assert not (tmp_path / "out").exists()


def test_the_archive_is_normalised_and_holds_only_the_commit(tmp_path):
    repo = source_repo(tmp_path / "src")
    write(repo, "build-inputs/x.zip", "untracked input archive\n")
    write(repo, ".serena/cache.txt", "untracked tool state\n")
    b = pilot.build(repo, tmp_path / "out")
    blob = b.path.read_bytes()
    assert blob[4:8] == b"\0\0\0\0", "gzip header mtime must be 0"
    ctime = int(git(repo, "show", "-s", "--format=%ct", "HEAD"))
    top = "claude-hr-worker-v9-pilot-1/"
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        members = tf.getmembers()
        body = {m.name[len(top) :]: tf.extractfile(m).read() for m in members}
    names = [m.name for m in members]
    assert names == sorted(names) and all(n.startswith(top) for n in names)
    assert not any("build-inputs" in n or ".serena" in n for n in names)
    for m in members:
        assert m.isreg() and (m.uid, m.gid, m.uname, m.gname, m.mtime) == (0, 0, "", "", ctime)
        assert m.mode == (0o755 if m.name.endswith("source/tools/run.sh") else 0o644), m.name
    assert body["source/dir with space/file name.txt"] == b"spaces survive\n"
    assert body["pilot.py"] == Path(pilot.__file__).read_bytes()
    assert (
        body["PILOT.md"]
        == (Path(pilot.__file__).parents[1] / "data" / "eng" / "PILOT.md").read_bytes()
    )
    info = json.loads(body["BUILD.json"])
    assert info["commit"] == b.commit and info["version"] == NEW and info["branch"] == "main"
    assert info["commit_time"] == ctime and info["package"] == top.rstrip("/")
    manifest = body["MANIFEST.sha256"].decode()
    assert "\r" not in manifest
    expected = "".join(f"{sha(body[n])}  {n}\n" for n in sorted(body) if n != "MANIFEST.sha256")
    assert manifest == expected


# ---- digest, manifest and the safe extractor ----------------------------------------------------------------------------
def test_the_digest_must_come_out_of_band_and_match(sb, pkg, capsys):
    with pytest.raises(pilot.PilotError) as e:
        pilot.preview(pkg.path, expected_sha256="", env=sb.env)
    assert code_of(e) == "digest-required"
    with pytest.raises(pilot.PilotError) as e:
        pilot.apply(pkg.path, expected_sha256=None, env=sb.env, installer_runner=FakeRunner(sb))
    assert code_of(e) == "digest-required"
    runner = FakeRunner(sb)
    for call in (pilot.preview, pilot.apply):
        kwargs = {"installer_runner": runner} if call is pilot.apply else {}
        with pytest.raises(pilot.PilotError) as e:
            call(pkg.path, expected_sha256="0" * 64, env=sb.env, **kwargs)
        assert code_of(e) == "digest-mismatch" and pkg.sha256 in str(e.value)
    assert runner.calls == [] and not (sb.hr / "pilot").exists()
    with pytest.raises(SystemExit) as e:  # --sha256 is required on the command line too
        pilot.main(["apply", str(pkg.path)])
    assert e.value.code == 2 and "--sha256" in capsys.readouterr().err


def repack(src: Path, dest: Path, change) -> str:
    """Rewrite a package with `change(members)` applied to its [(TarInfo, bytes)] list; returns the new digest."""
    with tarfile.open(src, mode="r:gz") as tf:
        members = [(m, tf.extractfile(m).read()) for m in tf.getmembers()]
    members = change(members)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for ti, data in members:
            if ti.isreg():
                ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data) if ti.isreg() else None)
    dest.write_bytes(gzip.compress(raw.getvalue()))
    return sha(dest.read_bytes())


def entry(name: str, data: bytes = b"x", kind: bytes = tarfile.REGTYPE, link: str = ""):
    ti = tarfile.TarInfo(name)
    ti.type, ti.linkname, ti.mode = kind, link, 0o644
    return ti, data if kind == tarfile.REGTYPE else b""


def test_a_tampered_or_added_member_is_refused_by_the_manifest(sb, pkg, tmp_path):
    def edit(members):
        return [
            (m, b"# altered\n" if m.name.endswith("source/README.md") else d) for m, d in members
        ]

    def add(members):
        return [*members, entry("claude-hr-worker-v9-pilot-1/source/extra.py", b"print('x')\n")]

    for change in (edit, add):
        bad = tmp_path / f"{change.__name__}.tar.gz"
        digest = repack(pkg.path, bad, change)
        with pytest.raises(pilot.PilotError) as e:
            pilot.preview(bad, expected_sha256=digest, env=sb.env)
        assert code_of(e) == "manifest-mismatch"
        with pytest.raises(pilot.PilotError) as e:
            pilot.apply(bad, expected_sha256=digest, env=sb.env, installer_runner=FakeRunner(sb))
        assert code_of(e) == "manifest-mismatch"
    assert sb.version() == OLD and not list((sb.hr / "pilot").glob("snapshots/*"))
    assert (
        json.loads((sb.hr / "pilot" / "journal.json").read_text(encoding="utf-8"))["state"]
        == "refused"
    )


TOP = "claude-hr-worker-v9-pilot-1"


@pytest.mark.parametrize(
    "members",
    [
        [entry("/etc/evil")],
        [entry(f"{TOP}/ok.txt"), entry(f"{TOP}/../evil")],
        [
            entry(f"{TOP}/ok.txt"),
            entry(f"{TOP}/source/link", kind=tarfile.SYMTYPE, link="/etc/passwd"),
        ],
        [entry(f"{TOP}/ok.txt"), entry(f"{TOP}/hard", kind=tarfile.LNKTYPE, link=f"{TOP}/ok.txt")],
        [entry(f"{TOP}/ok.txt"), entry(f"{TOP}/dev", kind=tarfile.CHRTYPE)],
        [entry(f"{TOP}/fifo", kind=tarfile.FIFOTYPE)],
        [entry(f"{TOP}/a.txt"), entry(f"{TOP}/A.txt")],
        [entry(f"{TOP}/ok.txt"), entry("other-top/x.txt")],
        [entry(f"{TOP}\\..\\evil")],
        [entry(f"{TOP}/c:evil")],
        [entry(f"{TOP}/aux.txt")],
        [entry(f"{TOP}/CONIN$")],
        [entry(f"{TOP}/COM\u00b9.txt")],
    ],
    ids=[
        "absolute",
        "dotdot",
        "symlink",
        "hardlink",
        "device",
        "fifo",
        "case-twins",
        "two-tops",
        "backslash",
        "drive",
        "reserved",
        "console-device",
        "superscript-com",
    ],
)
def test_unsafe_members_are_refused(sb, tmp_path, members):
    bad = tmp_path / "pkg" / "bad.tar.gz"
    bad.parent.mkdir()
    digest = repack_from(members, bad)
    with pytest.raises(pilot.PilotError) as e:
        pilot.preview(bad, expected_sha256=digest, env=sb.env)
    assert code_of(e) in ("unsafe-member", "not-a-package")
    assert not (tmp_path / "evil").exists() and not (tmp_path / "pkg" / "evil").exists()


def repack_from(members, dest: Path) -> str:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for ti, data in members:
            ti.size = len(data) if ti.isreg() else 0
            tf.addfile(ti, io.BytesIO(data) if ti.isreg() else None)
    dest.write_bytes(gzip.compress(raw.getvalue()))
    return sha(dest.read_bytes())


def test_the_extractor_refuses_a_package_that_is_not_one(sb, tmp_path):
    bad = tmp_path / "not.tar.gz"
    bad.write_bytes(b"not gzip at all")
    with pytest.raises(pilot.PilotError) as e:
        pilot.preview(bad, expected_sha256=sha(bad.read_bytes()), env=sb.env)
    assert code_of(e) == "bad-archive"
    digest = repack_from([entry("some-other-name/x.txt")], bad)
    with pytest.raises(pilot.PilotError) as e:
        pilot.preview(bad, expected_sha256=digest, env=sb.env)
    assert code_of(e) == "not-a-package"


# ---- preview ------------------------------------------------------------------------------------------------------------
def state_of(root: Path) -> dict[str, tuple[str, int]]:
    out = {}
    for base, dirs, files in os.walk(root):
        for name in files + dirs:
            p = Path(base, name)
            st = p.stat()
            out[p.relative_to(root).as_posix()] = (
                sha(p.read_bytes()) if p.is_file() else "dir",
                st.st_mtime_ns,
            )
    return out


def test_preview_changes_nothing_and_says_what_apply_would_do(sb, pkg):
    before = state_of(sb.root)
    r = pilot.preview(pkg.path, expected_sha256=pkg.sha256.upper(), env=sb.env)
    assert state_of(sb.root) == before, "preview must not change the sandbox"
    assert not (sb.hr / "pilot").exists()
    assert (r.installed_version, r.version, r.relation) == (OLD, NEW, "an upgrade")
    assert r.commit == pkg.commit and r.package_name == TOP and not r.already_installed
    assert str(sb.repo) in r.replaces[0] and ".git goes into the snapshot" in r.replaces[0]
    assert str(sb.tooldir) in r.replaces[1] and len(r.replaces) == 2
    assert "profile" not in r.render()
    # the normal installer runs setup: what it re-applies and what it never touches are two separate, true statements
    assert len(r.reapplies) == 2 and str(sb.claude) in r.reapplies[0]
    for word in (
        "managed settings.json keys",
        "CLAUDE.md block",
        "plugins",
        "Headroom",
        "scheduled jobs",
    ):
        assert word in r.reapplies[0], word
    assert "rollback does not undo them" in r.reapplies[0]
    assert "your project folders, memory, transcripts and credentials" in r.leaves[0]
    assert "claudehr-omni" in r.leaves[1]
    # F4: config.toml is NOT under "never touches": setup may rewrite it (comments lost) when a lite footprint is chosen
    assert str(sb.config) not in " ".join(r.leaves) and "adds a line" not in r.render()
    assert str(sb.config) in r.reapplies[1] and "comments in it are lost" in r.reapplies[1]
    assert "snapshot keeps a copy" in r.reapplies[1]
    text = r.render()
    assert "apply leaves untouched" not in text and "Claude Code's settings" not in text
    assert text.index("apply re-applies") < text.index("apply never touches:")
    assert r.omni == {str(sb.omni): sha(sb.omni.read_bytes())}
    assert "Nothing was changed." in text


# ---- apply, health, rollback --------------------------------------------------------------------------------------------
def test_apply_health_second_apply_and_rollback(sb, pkg):
    repo_before, config_before = tree(sb.repo), sb.config.read_bytes()
    omni_before = (sb.omni.read_bytes(), sb.omni.stat().st_mtime_ns)
    runner = FakeRunner(sb)
    r = pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner)
    assert (r.status, r.exit_code, r.snapshot, r.version) == ("installed", 0, 1, NEW)
    assert r.health is not None and r.health.ok
    new_state(sb, pkg)
    (install,) = runner.calls
    sandbox_flags = (
        ["-SkipSchedule", "-NoHeadroomInstall"]
        if os.name == "nt"
        else ["--skip-schedule", "--no-headroom-install"]
    )
    assert install[-2:] == sandbox_flags and (
        "--profile" not in install and "-Profile" not in install
    )
    assert not [c for c in runner.calls if c[1:3] in (["plugin", "uninstall"], ["config", "set"])]
    snap = sb.hr / "pilot" / "snapshots" / "1"
    assert tree(snap / "repo") == repo_before and (snap / "repo" / ".git").is_dir()
    assert (snap / "config.toml").read_bytes() == config_before
    meta = json.loads((snap / "meta.json").read_text(encoding="utf-8"))
    assert (meta["installed_version"], meta["repo_git"]) == (OLD, True)
    assert "profile" not in meta, "the profile is no longer recorded"
    assert meta["launcher_hashes"] == {str(sb.omni): sha(omni_before[0])}
    h = pilot.health(sb.env)
    assert [i.name for i in h.items] == [
        "version",
        "hook",
        "launchers",
        "engineering plugin",
        "claude",
        "claudehr-omni",
        "routing",
        "installed copy",
    ]
    assert h.ok and h.exit_code == 0
    assert "unchanged since snapshot 1" in {i.name: i for i in h.items}["claudehr-omni"].reason

    again = pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner)
    assert again.status == "already installed" and again.exit_code == 0 and len(runner.calls) == 1

    rb = pilot.rollback(env=sb.env, installer_runner=runner)
    assert rb.ok and rb.snapshot == 1 and rb.exit_code == 0
    assert runner.calls[-1][1:] == ["tool", "install", "--force", "--reinstall", str(sb.repo)]
    old_state(sb, repo_before)
    assert sb.config.read_bytes() == config_before, "user config.toml must be byte-identical"
    assert (sb.omni.read_bytes(), sb.omni.stat().st_mtime_ns) == omni_before
    again = pilot.rollback(env=sb.env, installer_runner=runner)
    assert again.ok
    old_state(sb, repo_before)
    assert sb.config.read_bytes() == config_before


@pytest.mark.parametrize("recover_with", ["apply", "rollback"])
@pytest.mark.parametrize("step", pilot.STEPS)
def test_a_crash_at_any_step_is_finished_or_undone(sb, pkg, step, recover_with):
    repo_before = tree(sb.repo)
    runner = FakeRunner(sb)
    with pytest.raises(SystemExit) as e:
        pilot.apply(
            pkg.path,
            expected_sha256=pkg.sha256,
            env={**sb.env, pilot.CRASH_ENV: step},
            installer_runner=runner,
        )
    assert e.value.code == 99
    journal = json.loads((sb.hr / "pilot" / "journal.json").read_text(encoding="utf-8"))
    assert journal["state"] == "running" and journal["steps"][-1]["step"] == step
    assert not (sb.hr / "pilot" / "lock").exists()
    if recover_with == "apply":
        r = pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner)
        assert r.ok and r.recovered, r.render()
        new_state(sb, pkg)
    else:
        rb = pilot.rollback(env=sb.env, installer_runner=runner)
        assert rb.ok and rb.recovered, rb.render()
        undone = step in ("verified", "extracted", "snapshot", "installing")
        assert ("interrupted apply was undone" in rb.message) == undone, rb.render()
        old_state(sb, repo_before)
        if undone:  # the undone apply's snapshot is dropped: nothing older is left to roll back to
            with pytest.raises(pilot.PilotError) as e:
                pilot.rollback(env=sb.env, installer_runner=runner)
            assert code_of(e) == "no-snapshot"
        else:  # the apply was finished, then rolled back from its snapshot: repeating it is safe
            assert pilot.rollback(env=sb.env, installer_runner=runner).ok
        old_state(sb, repo_before)
    assert json.loads((sb.hr / "pilot" / "journal.json").read_text(encoding="utf-8"))[
        "state"
    ] not in (
        "running",
        "restoring",
    )
    assert not list((sb.hr / "pilot" / "snapshots").glob("*.partial"))


# ---- data written by claude-hr 0.4 to 0.6 (a plugin profile in the snapshot and in the journal) -------------------------
def _journal_path(sb) -> Path:
    return sb.hr / "pilot" / "journal.json"


def _edit_json(path: Path, change) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def _no_plugin_or_config_command(runner: FakeRunner) -> bool:
    return not [c for c in runner.calls if c[1:3] in (["plugin", "uninstall"], ["config", "set"])]


@pytest.mark.parametrize("previous", ["standard", "engineering", "complete", "minimal"])
def test_a_snapshot_of_an_older_claude_hr_with_a_profile_rolls_back_code_only(sb, pkg, previous):
    repo_before = tree(sb.repo)
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    _edit_json(
        sb.hr / "pilot" / "snapshots" / "1" / "meta.json", lambda m: m.update(profile=previous)
    )
    runner = FakeRunner(sb)
    rb = pilot.rollback(env=sb.env, installer_runner=runner)
    assert rb.ok, rb.render()
    old_state(sb, repo_before)
    assert _no_plugin_or_config_command(runner), runner.calls
    assert pilot.ENG_PLUGIN in sb.settings()["enabledPlugins"]


def test_an_apply_interrupted_at_the_old_profile_step_is_undone(sb, pkg):
    repo_before = tree(sb.repo)
    runner = FakeRunner(sb)
    with pytest.raises(SystemExit):
        pilot.apply(
            pkg.path,
            expected_sha256=pkg.sha256,
            env={**sb.env, pilot.CRASH_ENV: "installing"},
            installer_runner=runner,
        )
    # what 0.4 to 0.6 left when they died inside a restore, at their 'profile' step
    _edit_json(
        _journal_path(sb),
        lambda j: j["steps"].extend(
            [
                {"step": "restoring", "at": 1},
                {"step": "reinstalling", "at": 2},
                {"step": "profile", "at": 3},
            ]
        ),
    )
    _edit_json(
        sb.hr / "pilot" / "snapshots" / "1" / "meta.json", lambda m: m.update(profile="engineering")
    )
    again = FakeRunner(sb)
    rb = pilot.rollback(env=sb.env, installer_runner=again)
    assert rb.ok and rb.recovered, rb.render()
    old_state(sb, repo_before)
    assert _no_plugin_or_config_command(again), again.calls


def test_an_old_profile_only_rollback_journal_is_closed_without_error(sb, pkg):
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    _journal_path(sb).write_text(
        json.dumps(
            {
                "op": "rollback",
                "profile_only": True,
                "snapshot": 1,
                "state": "running",
                "steps": [{"step": "profile", "at": 1}],
            }
        ),
        encoding="utf-8",
    )
    runner = FakeRunner(sb)
    second = pilot.build(pkg.path.parent.parent / "source repo", pkg.path.parent / "o2", number=2)
    r = pilot.apply(second.path, expected_sha256=second.sha256, env=sb.env, installer_runner=runner)
    assert r.ok and any("profile-only rollback" in x for x in r.recovered), r.render()
    assert sb.version() == NEW and _no_plugin_or_config_command(runner)


def test_an_old_full_rollback_journal_at_the_profile_step_is_finished(sb, pkg):
    repo_before = tree(sb.repo)
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    _journal_path(sb).write_text(
        json.dumps(
            {
                "op": "rollback",
                "profile_only": False,
                "snapshot": 1,
                "state": "running",
                "steps": [{"step": "restoring", "at": 1}, {"step": "profile", "at": 2}],
            }
        ),
        encoding="utf-8",
    )
    _edit_json(
        sb.hr / "pilot" / "snapshots" / "1" / "meta.json", lambda m: m.update(profile="complete")
    )
    runner = FakeRunner(sb)
    r = pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner)
    assert r.ok and any("finished the interrupted rollback" in x for x in r.recovered), r.render()
    assert _no_plugin_or_config_command(runner)
    assert repo_before  # the rolled-back code was then replaced again by this apply
    new_state(sb, pkg)


def test_an_installer_killed_halfway_is_undone_by_the_next_apply(sb, pkg):
    repo_before = tree(sb.repo)
    with pytest.raises(SystemExit):
        pilot.apply(
            pkg.path,
            expected_sha256=pkg.sha256,
            env=sb.env,
            installer_runner=FakeRunner(sb, kill=True),
        )
    assert not sb.repo.exists(), "the fake installer had deleted the repo folder when it was killed"
    rb = pilot.rollback(env=sb.env, installer_runner=FakeRunner(sb))
    assert rb.ok and "undid the apply interrupted at 'installing'" in rb.recovered[0]
    old_state(sb, repo_before)
    r = pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    )
    assert r.status == "installed"
    new_state(sb, pkg)


@pytest.mark.parametrize("failure", ["installer-exit", "unhealthy"])
def test_a_failed_install_restores_the_snapshot_automatically(sb, pkg, failure, capsys):
    repo_before, config_before = tree(sb.repo), sb.config.read_bytes()
    runner = (
        FakeRunner(sb, install_rc=3)
        if failure == "installer-exit"
        else FakeRunner(sb, version="9.9.9")
    )
    r = pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner)
    assert (r.status, r.exit_code) == ("restored", 1)
    assert "restored from snapshot 1" in r.message
    assert (
        ("exited with 3" in r.message)
        if failure == "installer-exit"
        else ("claude-hr-ctl says 9.9.9" in r.message)
    )
    old_state(sb, repo_before)
    assert sb.config.read_bytes() == config_before
    assert (
        json.loads((sb.hr / "pilot" / "journal.json").read_text(encoding="utf-8"))["state"]
        == "restored"
    )


def test_a_rollback_after_a_failed_apply_returns_to_before_the_last_good_one(sb, pkg, tmp_path):
    repo_before = tree(sb.repo)
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    second = pilot.build(tmp_path / "source repo", tmp_path / "out 2", number=2)
    failed = pilot.apply(
        second.path,
        expected_sha256=second.sha256,
        env=sb.env,
        installer_runner=FakeRunner(sb, install_rc=1),
    )
    assert failed.status == "restored" and failed.snapshot == 2
    new_state(sb, pkg)  # the first package is back, recorded as installed
    assert not (sb.hr / "pilot" / "snapshots" / "2").exists()
    rb = pilot.rollback(env=sb.env, installer_runner=FakeRunner(sb))
    assert rb.ok and rb.snapshot == 1
    old_state(sb, repo_before)


def test_profile_arguments_are_accepted_and_ignored(sb, pkg, capsys):
    runner = FakeRunner(sb)
    r = pilot.apply(
        pkg.path,
        expected_sha256=pkg.sha256,
        profile="engineering",  # any string, even one that was never a profile
        env=sb.env,
        installer_runner=runner,
    )
    assert r.status == "installed" and r.health.ok
    (install,) = runner.calls
    assert "--profile" not in install and "-Profile" not in install and "engineering" not in install
    # a second apply of the same digest still does nothing, whatever profile the old command line names
    again = pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, profile="minimal", env=sb.env, installer_runner=runner
    )
    assert again.status == "already installed" and len(runner.calls) == 1

    # --profile-only is a true no-op: it must not roll the worker back (it used to only remove the engineering plugin)
    snaps = sorted(p.name for p in (sb.hr / "pilot" / "snapshots").glob("*"))
    journal = (
        (sb.hr / "pilot" / "journal.json").read_bytes()
        if (sb.hr / "pilot" / "journal.json").exists()
        else None
    )
    calls = len(runner.calls)
    rb = pilot.rollback(profile_only=True, env=sb.env, installer_runner=runner)
    assert rb.ok and rb.snapshot is None and rb.exit_code == 0, rb.render()
    assert rb.message == "nothing to do: --profile-only is ignored since 0.7.0"
    assert rb.render() == rb.message + "\n"
    assert sb.version() == NEW, "the installed version is unchanged"
    assert len(runner.calls) == calls, "nothing was reinstalled"
    assert sorted(p.name for p in (sb.hr / "pilot" / "snapshots").glob("*")) == snaps
    jp = sb.hr / "pilot" / "journal.json"
    assert (jp.read_bytes() if jp.exists() else None) == journal
    assert pilot.ENG_PLUGIN in sb.settings()["enabledPlugins"], (
        "a rollback leaves the plugins alone"
    )

    assert pilot.PROFILE_NOTE == "note: --profile is ignored; claude-hr has one setup since 0.7.0"


def test_the_command_line_accepts_the_old_flags_and_prints_the_note(monkeypatch, capsys):
    seen = {}

    class Done:
        exit_code = 0

        def render(self):
            return "done\n"

    # stubbed: the real apply and rollback would act on whatever environment this process has
    monkeypatch.setattr(pilot, "apply", lambda package, **kw: seen.update(apply=kw) or Done())
    monkeypatch.setattr(pilot, "rollback", lambda **kw: seen.update(rollback=kw) or Done())
    digest = "0" * 64
    assert pilot.main(["apply", "p.tar.gz", "--sha256", digest, "--profile", "complete"]) == 0
    assert pilot.PROFILE_NOTE in capsys.readouterr().err
    assert pilot.main(["rollback", "--profile-only"]) == 0
    assert pilot.PROFILE_NOTE in capsys.readouterr().err
    assert seen["rollback"] == {"profile_only": True}
    assert pilot.main(["apply", "p.tar.gz", "--sha256", digest]) == 0
    assert pilot.PROFILE_NOTE not in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["UV_TOOL_DIR", "UV_TOOL_BIN_DIR"])
def test_the_sandbox_guard_refuses_without_the_tool_folders(sb, pkg, missing):
    env = {k: v for k, v in sb.env.items() if k != missing}
    runner = FakeRunner(sb)
    with pytest.raises(pilot.PilotError) as e:
        pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=env, installer_runner=runner)
    assert code_of(e) == "sandbox-unsafe" and missing in str(e.value)
    with pytest.raises(pilot.PilotError) as e:
        pilot.rollback(env=env, installer_runner=runner)
    assert code_of(e) == "sandbox-unsafe"
    assert runner.calls == [] and not (sb.hr / "pilot").exists()


def test_a_live_lock_refuses_and_a_dead_owner_is_taken_over(sb, pkg):
    lock = sb.hr / "pilot" / "lock"
    lock.parent.mkdir(parents=True)
    owner = {"pid": os.getpid(), "host": pilot._host(), "started": int(time.time())}
    lock.write_text(json.dumps(owner), encoding="utf-8")
    runner = FakeRunner(sb)
    with pytest.raises(pilot.PilotError) as e:
        pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner)
    assert code_of(e) == "locked" and runner.calls == []
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    lock.write_text(json.dumps({**owner, "pid": gone.pid}), encoding="utf-8")
    assert pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner).ok
    assert not lock.exists()


def test_the_engineering_plugin_is_always_wanted_by_health(sb):
    item = {i.name: i for i in pilot.health(sb.env).items}["engineering plugin"]
    assert item.ok and "is enabled" in item.reason, item
    sb.enable_eng(False)
    item = {i.name: i for i in pilot.health(sb.env).items}["engineering plugin"]
    assert (
        not item.ok
        and f"{pilot.ENG_PLUGIN} is wanted, settings.json does not enable it" in item.reason
    )
    (sb.claude / "settings.json").unlink()
    assert not {i.name: i for i in pilot.health(sb.env).items}["engineering plugin"].ok


def test_health_names_every_failing_item(sb, pkg):
    h = pilot.health(sb.env)
    assert not h.ok and "no pilot package is recorded" in h.items[0].reason and h.exit_code == 1
    pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb))
    sb.drop("claude-hr-hook")
    (sb.claudebin / ("claude.cmd" if os.name == "nt" else "claude")).unlink()
    sb.omni.write_text("#!/bin/sh\n# changed by somebody\n", encoding="utf-8")
    items = {i.name: i for i in pilot.health(sb.env).items}
    assert items["version"].ok
    assert not items["hook"].ok and not items["claude"].ok
    assert not items["launchers"].ok and "claude-hr-hook" in items["launchers"].reason
    assert not items["claudehr-omni"].ok and str(sb.omni) in items["claudehr-omni"].reason


# ---- the standalone copy ------------------------------------------------------------------------------------------------
def test_the_packaged_pilot_py_runs_standalone_and_matches_the_module(sb, pkg, tmp_path):
    unpacked = pilot._extract(pkg.path, tmp_path / "un packed")
    script = unpacked / "pilot.py"
    assert script.read_bytes() == Path(pilot.__file__).read_bytes()

    def both(*args: str) -> tuple[subprocess.CompletedProcess, subprocess.CompletedProcess]:
        common = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "env": sb.env,
            "cwd": str(tmp_path),
        }
        alone = subprocess.run([sys.executable, "-I", str(script), *args], **common)
        module = subprocess.run([sys.executable, "-m", "claude_hr.eng.pilot", *args], **common)
        return alone, module

    alone, module = both("preview", str(pkg.path), "--sha256", pkg.sha256, "--json")
    assert alone.returncode == module.returncode == 0, alone.stderr + module.stderr
    assert alone.stdout == module.stdout and json.loads(alone.stdout)["version"] == NEW
    alone, module = both("health")
    assert (
        (alone.returncode, alone.stdout) == (module.returncode, module.stdout) == (1, module.stdout)
    )
    alone, module = both("preview", str(pkg.path), "--sha256", "f" * 64)
    assert alone.returncode == module.returncode == 2 and alone.stderr == module.stderr
    assert alone.stderr.startswith("pilot: digest-mismatch:")
    isolated = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import pilot; print(pilot.__package__)",
            str(unpacked),
        ],
        capture_output=True,
        text=True,
        env=sb.env,
    )
    assert isolated.returncode == 0 and isolated.stdout.strip() in ("", "None")


# ---- the real-installer scripts (run by a person, only parsed here) -----------------------------------------------------
def test_the_sandbox_install_scripts_parse():
    sh_script = REPO_ROOT / "tests" / "pilot" / "sandbox-install.sh"
    ps_script = REPO_ROOT / "tests" / "pilot" / "sandbox-install.ps1"
    assert sh_script.read_bytes().startswith(b"#!/usr/bin/env bash\n")
    for p in (sh_script, ps_script):
        text = p.read_text(encoding="utf-8")
        assert (
            "CLAUDE_HR_PILOT_SANDBOX" in text and "UV_TOOL_BIN_DIR" in text and "rollback" in text
        )
    bash = shutil.which("bash")
    if bash and "system32" not in bash.lower():  # WSL's bash.exe cannot read a Windows path
        run = subprocess.run([bash, "-n", str(sh_script)], capture_output=True, text=True)
        assert run.returncode == 0, run.stderr
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell:
        check = (
            "$e = $null; [void][System.Management.Automation.Language.Parser]::ParseFile("
            f"'{str(ps_script).replace(chr(39), chr(39) * 2)}', [ref]$null, [ref]$e); "
            "if ($e.Count) { $e | ForEach-Object { $_.ToString() }; exit 1 }"
        )
        run = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", check],
            capture_output=True,
            text=True,
        )
        assert run.returncode == 0, run.stdout + run.stderr


def test_ci_runs_the_real_pilot_package_through_the_sandbox_script():
    """The release is the artifact: a CI job builds the pilot package from the checked-out commit and drives the real installer
    through every pilot command (the pytest tests above use stand-ins)."""
    import re

    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    job = ci.split("  pilot-e2e:", 1)[1]
    assert "bash tests/pilot/sandbox-install.sh" in job and "fetch-depth: 0" in job
    assert (
        "@anthropic-ai/claude-code" in job
    )  # the health check and the installer need a real claude
    for use in re.findall(r"uses:\s*(\S+)", job):
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", use), (
            f"pin {use} to a commit like the other jobs"
        )
    script = (REPO_ROOT / "tests" / "pilot" / "sandbox-install.sh").read_text(encoding="utf-8")
    for step in (
        'pilot.py" build',
        'cmp -s "$PKG"',
        "sha256sum -c",
        '"$PILOT" preview',
        '"$PILOT" apply',
        '"$PILOT" health',
        '"$PILOT" rollback',
        "--force-replace",
        "installed-modified",
    ):
        assert step in script, step


# ---- findings of the security review ------------------------------------------------------------------------------------
def test_a_build_needs_the_committed_pilot_py_and_notes(tmp_path):
    repo = make_repo(
        tmp_path / "bare repo", {"src/claude_hr/__init__.py": f'__version__ = "{NEW}"\n'}
    )
    with pytest.raises(pilot.PilotError) as e:
        pilot.build(repo, tmp_path / "out")
    assert code_of(e) == "not-committed" and not (tmp_path / "out").exists()


def test_the_package_carries_the_committed_pilot_py_not_the_running_one(tmp_path):
    repo = source_repo(tmp_path / "src")
    write(repo, "src/claude_hr/eng/pilot.py", "# the committed copy\n")
    commit_all(repo, "a different pilot.py")
    b = pilot.build(repo, tmp_path / "out")
    top = "claude-hr-worker-v9-pilot-1/"
    with tarfile.open(b.path, mode="r:gz") as tf:
        body = {m.name[len(top) :]: tf.extractfile(m).read() for m in tf.getmembers()}
    assert body["pilot.py"] == b"# the committed copy\n"
    assert body["source/src/claude_hr/eng/pilot.py"] == b"# the committed copy\n"
    assert body["pilot.py"] != Path(pilot.__file__).read_bytes()


def test_the_source_is_the_committed_bytes_whatever_this_machines_git_attributes_say(tmp_path):
    repo = source_repo(tmp_path / "src")
    write(repo, "stamp.txt", "$Format:%H$\n")
    commit_all(repo, "a file that export-subst would rewrite")
    # a local, uncommitted rule: `git archive` would expand it, the package must not
    attrs = repo / ".git" / "info" / "attributes"
    attrs.parent.mkdir(exist_ok=True)
    attrs.write_text("stamp.txt export-subst\n", encoding="utf-8", newline="\n")
    b = pilot.build(repo, tmp_path / "out")
    top = "claude-hr-worker-v9-pilot-1/"
    with tarfile.open(b.path, mode="r:gz") as tf:
        body = {m.name[len(top) :]: tf.extractfile(m).read() for m in tf.getmembers()}
    assert body["source/stamp.txt"] == b"$Format:%H$\n"


def test_a_header_that_claims_gigabytes_ends_in_a_refusal_not_in_memory(sb, tmp_path, monkeypatch):
    ti = tarfile.TarInfo(f"{TOP}/big.txt")
    ti.pax_headers = {"comment": "x" * 200_000}
    bad = tmp_path / "pkg" / "bomb.tar.gz"
    bad.parent.mkdir()
    digest = repack_from([(ti, b"x")], bad)
    monkeypatch.setattr(pilot, "MAX_TOTAL_BYTES", 5_000)
    monkeypatch.setattr(pilot, "_STREAM_SLACK", 0)
    with pytest.raises(pilot.PilotError) as e:
        pilot.preview(bad, expected_sha256=digest, env=sb.env)
    assert code_of(e) == "archive-too-large"


def test_a_capped_reader_never_reads_unbounded():
    reader = pilot._CappedReader(io.BytesIO(b"x" * 100), 10)
    assert reader.read(5) == b"xxxxx" and reader.read(5) == b"xxxxx"
    with pytest.raises(pilot.PilotError) as e:
        reader.read(-1)
    assert code_of(e) == "archive-too-large"


def test_a_lock_that_changed_hands_after_the_stale_judgement_is_left_alone(tmp_path):
    path = tmp_path / "lock"
    old = {"pid": 0, "host": pilot._host(), "started": 1, "token": "old owner"}
    path.write_text(json.dumps(old), encoding="utf-8")
    calls = []

    class Racy(pilot._Lock):
        def _stale(self, owner):
            calls.append(owner.get("token"))
            if (
                len(calls) == 1
            ):  # another run takes the lock over between the judgement and the unlink
                path.write_text(
                    json.dumps({**old, "pid": os.getpid(), "token": "new owner"}), encoding="utf-8"
                )
                return True
            return super()._stale(owner)

    with pytest.raises(pilot.PilotError) as e:
        with Racy(path):
            pass
    assert code_of(e) == "locked" and calls == ["old owner", "new owner"]
    assert json.loads(path.read_text(encoding="utf-8"))["token"] == "new owner"


def test_a_snapshot_folder_named_with_other_digits_is_ignored_not_a_crash(sb, pkg):
    odd = sb.hr / "pilot" / "snapshots" / "\u00b2"
    odd.mkdir(parents=True)
    (odd / "meta.json").write_text("{}", encoding="utf-8")
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    assert pilot.rollback(env=sb.env, installer_runner=FakeRunner(sb)).ok


def test_the_default_runner_refuses_a_bare_command_name(tmp_path):
    assert pilot._default_runner(["uv", "tool", "list"], dict(os.environ), str(tmp_path)) == 127


def test_a_rollback_without_uv_refuses_and_can_be_run_again(sb, pkg):
    runner = FakeRunner(sb)
    pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner)
    uv = sb.claudebin / ("uv.cmd" if os.name == "nt" else "uv")
    stand_in = uv.read_bytes()
    uv.unlink()
    rb = pilot.rollback(env=sb.env, installer_runner=runner)
    assert not rb.ok and "uv was not found" in rb.message
    uv.write_bytes(stand_in)
    if os.name != "nt":
        uv.chmod(0o755)
    assert pilot.rollback(env=sb.env, installer_runner=runner).ok


# ---- a worker whose python3 is older than 3.11 (Ubuntu 22.04 has 3.10) ----------------------------------------------------------
def test_pilot_needs_no_tomllib_and_health_runs_without_it(sb, monkeypatch):
    """pilot.py must run on Python 3.10, which has no tomllib: it reads no TOML at all any more."""
    assert "tomllib" not in Path(pilot.__file__).read_text(encoding="utf-8")
    monkeypatch.setitem(
        sys.modules, "tomllib", None
    )  # `import tomllib` raises ImportError, as on 3.10
    items = {i.name: i for i in pilot.health(sb.env).items}
    assert items["engineering plugin"].ok


def test_a_folder_swap_survives_a_rename_that_windows_refuses_for_a_moment(tmp_path, monkeypatch):
    """The Windows sandbox run: renaming a freshly copied folder failed with 'Access is denied' once (a scanner holding a
    handle). The swap tries again; a refusal that never ends is raised."""
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "f.txt").write_text("new", encoding="utf-8")
    target = tmp_path / "repo"
    target.mkdir()
    (target / "old.txt").write_text("old", encoding="utf-8")
    real = os.replace
    refused = {"left": 3}

    def flaky(a, b):
        if str(b).endswith("repo") and refused["left"] > 0:
            refused["left"] -= 1
            raise PermissionError(5, "Access is denied")
        return real(a, b)

    monkeypatch.setattr(os, "replace", flaky)
    monkeypatch.setattr(pilot.time, "sleep", lambda _s: None)
    pilot._swap_in(src, target)
    assert (target / "sub" / "f.txt").read_text(encoding="utf-8") == "new" and not (
        target / "old.txt"
    ).exists()
    assert refused["left"] == 0

    refused["left"] = 10**6
    (src / "again.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PermissionError):
        pilot._swap_in(src, target)


def test_a_profile_only_rollback_from_the_command_line_is_a_clean_noop_in_json_mode(capsys):
    assert (
        pilot.main(["rollback", "--profile-only", "--json"]) == 0
    )  # no sandbox env: it must not even look at it
    cap = capsys.readouterr()
    assert pilot.PROFILE_NOTE in cap.err
    data = json.loads(cap.out)
    assert data["ok"] and data["snapshot"] is None and "nothing to do" in data["message"]


# ---- the routed worker: names and hashes of what it depends on, never a value ---------------------------------------------
SECRET_URL = "https://gateway.example.invalid/sk-never-print-this-1234"
SECRET_KEY = "sk-omni-secret-value-5678"


def routed_worker(sb: Sandbox) -> dict[str, Path]:
    """A worker that routes through a gateway: routing-looking env keys (with secret values), a user unit and a launcher with
    'omni' in the name, a proxy unit."""
    data = sb.settings()
    data["env"] = {
        "ANTHROPIC_BASE_URL": SECRET_URL,
        "OMNI_API_KEY": SECRET_KEY,
        "HTTPS_PROXY": SECRET_URL,
        "UNRELATED": "plain",
    }
    write(sb.claude, "settings.json", json.dumps(data))
    units = sb.home / ".config" / "systemd" / "user"
    return {
        "omni_unit": write(units, "omniroute-gateway.service", "[Service]\nExecStart=/bin/true\n"),
        "proxy_unit": write(units, "headroom-proxy.service", "[Service]\nExecStart=/bin/true\n"),
        "plain_unit": write(units, "something-else.service", "[Service]\n"),
        "launcher": write(sb.toolbin, "omniroute-launch", "#!/bin/sh\n# routed\n"),
    }


def _items(sb: Sandbox) -> dict[str, pilot.HealthItem]:
    return {i.name: i for i in pilot.health(sb.env).items}


def test_the_snapshot_records_routing_names_and_hashes_and_never_a_value(sb, pkg):
    files = routed_worker(sb)
    before = {k: (p.read_bytes(), p.stat().st_mtime_ns) for k, p in files.items()}
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    meta_text = (sb.hr / "pilot" / "snapshots" / "1" / "meta.json").read_text(encoding="utf-8")
    routing = json.loads(meta_text)["routing"]
    assert routing["env_keys"] == ["ANTHROPIC_BASE_URL", "HTTPS_PROXY", "OMNI_API_KEY"]
    assert routing["units"] == ["headroom-proxy.service", "omniroute-gateway.service"]
    assert routing["files"] == {
        str(files["omni_unit"]): sha(files["omni_unit"].read_bytes()),
        str(files["launcher"]): sha(files["launcher"].read_bytes()),
    }
    assert SECRET_URL not in meta_text and SECRET_KEY not in meta_text
    assert SECRET_URL not in pilot.health(sb.env).render()
    # apply leaves every one of them as it was
    assert before == {k: (p.read_bytes(), p.stat().st_mtime_ns) for k, p in files.items()}
    item = _items(sb)["routing"]
    assert item.ok and "unchanged since snapshot 1" in item.reason


def _add_key(sb, files):
    data = sb.settings()
    data["env"]["GATEWAY_TOKEN"] = SECRET_KEY
    write(sb.claude, "settings.json", json.dumps(data))


def _drop_key(sb, files):
    data = sb.settings()
    del data["env"]["OMNI_API_KEY"]
    write(sb.claude, "settings.json", json.dumps(data))


def _edit_unit(sb, files):
    files["omni_unit"].write_text("[Service]\nExecStart=/bin/false\n", encoding="utf-8")


def _new_proxy_unit(sb, files):
    write(files["proxy_unit"].parent, "my-proxy.service", "x")


@pytest.mark.parametrize(
    "change, expect",
    [
        (_add_key, "settings.json env key GATEWAY_TOKEN is new"),
        (_drop_key, "settings.json env key OMNI_API_KEY is gone"),
        (_edit_unit, "omniroute-gateway.service is changed"),
        (lambda sb, f: f["launcher"].unlink(), "omniroute-launch is gone"),
        (lambda sb, f: f["proxy_unit"].unlink(), "unit headroom-proxy.service is gone"),
        (_new_proxy_unit, "unit my-proxy.service is new"),
    ],
    ids=[
        "key-added",
        "key-removed",
        "unit-edited",
        "launcher-gone",
        "proxy-unit-gone",
        "proxy-unit-new",
    ],
)
def test_health_fails_when_the_routing_differs_from_the_snapshot(sb, pkg, change, expect):
    files = routed_worker(sb)
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    assert pilot.health(sb.env).ok
    change(sb, files)
    h = pilot.health(sb.env)
    item = {i.name: i for i in h.items}["routing"]
    assert not h.ok and not item.ok and expect in item.reason.replace(os.sep, "/"), item.reason
    assert SECRET_URL not in h.render() and SECRET_KEY not in h.render()


def test_an_installer_that_changes_the_routing_is_undone(sb, pkg):
    routed_worker(sb)

    class Drifting(FakeRunner):
        def __call__(self, argv, env, cwd):
            rc = super().__call__(argv, env, cwd)
            if rc == 0 and ("-Local" in argv or "--local" in argv):
                data = self.s.settings()
                data["env"]["ANTHROPIC_BASE_URL"] = "https://elsewhere.example.invalid"
                data["env"]["OMNI_NEW"] = "1"
                write(self.s.claude, "settings.json", json.dumps(data))
            return rc

    r = pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=Drifting(sb))
    assert r.status == "restored" and "routing: changed since snapshot 1" in r.message
    assert "OMNI_NEW is new" in r.message and "elsewhere" not in r.message


def test_the_routing_record_does_not_depend_on_the_path_of_the_process(sb, pkg):
    """F3: a login shell's PATH holds ~/.npm-global/bin with `omniroute` and an unrelated OmniSharp. Health from another
    PATH (cron, a non-login ssh) or after OmniSharp was updated must stay green: only the fixed folders are looked in."""
    npm = sb.root / "npm bin"
    write(npm, "omniroute", "#!/bin/sh\n")
    write(npm, "OmniSharp", "v1")
    login = dict(sb.env, PATH=os.pathsep.join([str(sb.claudebin), str(npm)]))
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=login, installer_runner=FakeRunner(sb)
    ).ok
    meta = json.loads((sb.hr / "pilot" / "snapshots" / "1" / "meta.json").read_text("utf-8"))
    assert meta["routing"]["files"] == {} and str(npm) not in json.dumps(meta["routing"])
    write(npm, "OmniSharp", "v2 (updated)")
    assert _items(sb)["routing"].ok  # health from a process whose PATH lacks the folder
    assert {i.name: i for i in pilot.health(login).items}["routing"].ok
    # a launcher in a FIXED folder is still watched
    write(sb.home / ".local" / "bin", "omniroute", "#!/bin/sh\n")
    assert not _items(sb)["routing"].ok


def test_a_folder_only_one_run_looked_in_cannot_make_a_file_gone_or_new():
    before = {"files": {os.path.abspath("x/a/omni1"): "h1"}, "dirs": [os.path.abspath("x/a")]}
    now = {"files": {os.path.abspath("x/b/omni2"): "h2"}, "dirs": [os.path.abspath("x/b")]}
    assert pilot._routing_changes(before, now) == []
    both = {"files": {os.path.abspath("x/a/omni1"): "h3"}, "dirs": [os.path.abspath("x/a")]}
    before["files"] = {os.path.abspath("x/a/omni1"): "h1"}
    assert pilot._routing_changes(before, both) == [f"{os.path.abspath('x/a/omni1')} is changed"]


def test_a_proxy_unit_is_recorded_by_name_and_never_read(sb, pkg, monkeypatch):
    units = sb.home / ".config" / "systemd" / "user"
    write(units, "headroom-proxy.service", "[Service]\nEnvironment=TOKEN=sk-unit-secret-9\n")
    hashed: list[str] = []
    real = pilot._sha256_file
    monkeypatch.setattr(
        pilot, "_sha256_file", lambda p, *a: (hashed.append(Path(p).name), real(p, *a))[1]
    )
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    meta_text = (sb.hr / "pilot" / "snapshots" / "1" / "meta.json").read_text(encoding="utf-8")
    assert '"headroom-proxy.service"' in meta_text and "sk-unit-secret-9" not in meta_text
    assert "headroom-proxy.service" not in hashed


def test_a_snapshot_without_a_routing_record_is_not_a_failure(sb, pkg):
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    _edit_json(sb.hr / "pilot" / "snapshots" / "1" / "meta.json", lambda d: d.pop("routing"))
    item = _items(sb)["routing"]
    assert item.ok and "no routing record" in item.reason


# ---- the installed copy against the package manifest (v8's tamper test) ----------------------------------------------------
def test_health_reports_a_modified_or_missing_file_of_the_installed_copy(sb, pkg):
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    assert _items(sb)["installed copy"].ok
    readme = sb.repo / "README.md"
    original = readme.read_bytes()
    readme.write_text("# edited by the owner\n", encoding="utf-8")
    spaced = sb.repo / "dir with space" / "file name.txt"
    spaced.unlink()
    h = pilot.health(sb.env)
    item = {i.name: i for i in h.items}["installed copy"]
    assert not h.ok and not item.ok
    assert item.reason == "installed copy was modified: README.md, dir with space/file name.txt"
    # a file the package never had is not a change; the two put back make it healthy again
    readme.write_bytes(original)
    spaced.write_bytes(b"spaces survive\n")
    (sb.repo / "extra.txt").write_text("not in the package\n", encoding="utf-8")
    assert pilot.health(sb.env).ok


def test_a_link_in_place_of_an_installed_file_counts_as_modified(sb, pkg, tmp_path):
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    outside = tmp_path / "outside.md"
    outside.write_bytes(
        (sb.repo / "README.md").read_bytes()
    )  # same bytes: only the link gives it away
    (sb.repo / "README.md").unlink()
    try:
        (sb.repo / "README.md").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not available here")
    reason = _items(sb)["installed copy"].reason
    assert "installed copy was modified: README.md" in reason


def test_a_recorded_name_that_could_leave_the_folder_is_never_opened(sb, pkg, tmp_path):
    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    (sb.hr / "secret.txt").write_text("x", encoding="utf-8")  # what "../secret.txt" would name
    record = sb.hr / "pilot" / "installed.json"
    _edit_json(record, lambda d: d["manifest"].update({"../secret.txt": sha(b"x")}))
    reason = _items(sb)["installed copy"].reason
    assert "installed copy was modified:" in reason and "../secret.txt" in reason


def test_apply_over_an_edited_installed_copy_refuses_unless_forced(sb, pkg, tmp_path):
    runner = FakeRunner(sb)
    assert pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner).ok
    second = pilot.build(tmp_path / "source repo", tmp_path / "out 2", number=2)
    readme = sb.repo / "README.md"
    readme.write_text("# edited by the owner\n", encoding="utf-8")
    calls = len(runner.calls)
    for package in (pkg, second):  # the same digest and another one
        with pytest.raises(pilot.PilotError) as e:
            pilot.apply(
                package.path, expected_sha256=package.sha256, env=sb.env, installer_runner=runner
            )
        assert code_of(e) == "installed-modified" and "README.md" in str(e.value)
        assert "--force-replace" in str(e.value)
    assert len(runner.calls) == calls, "nothing ran"
    assert readme.read_text(encoding="utf-8") == "# edited by the owner\n", "the edit was kept"
    assert not (sb.hr / "pilot" / "snapshots" / "2").exists(), "no snapshot was taken either"
    shown = pilot.preview(second.path, expected_sha256=second.sha256, env=sb.env)
    assert "README.md" in shown.replaces[-1] and "--force-replace" in shown.replaces[-1]

    forced = pilot.apply(
        second.path,
        expected_sha256=second.sha256,
        env=sb.env,
        installer_runner=runner,
        force_replace=True,
    )
    assert forced.status == "installed" and forced.snapshot == 2, forced.render()
    snap_readme = sb.hr / "pilot" / "snapshots" / "2" / "repo" / "README.md"
    assert snap_readme.read_text(encoding="utf-8") == "# edited by the owner\n"
    assert readme.read_text(encoding="utf-8") == "# fixture claude-hr\n"
    assert pilot.health(sb.env).ok


def test_force_replace_repairs_an_edited_copy_of_the_same_digest(sb, pkg):
    runner = FakeRunner(sb)
    assert pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner).ok
    (sb.repo / "README.md").write_text("# edited\n", encoding="utf-8")
    again = pilot.apply(
        pkg.path,
        expected_sha256=pkg.sha256,
        env=sb.env,
        installer_runner=runner,
        force_replace=True,
    )
    assert again.status == "installed" and len(runner.calls) == 2, again.render()
    assert (sb.repo / "README.md").read_text(encoding="utf-8") == "# fixture claude-hr\n"
    assert pilot.health(sb.env).ok


def test_the_apply_command_line_and_the_cli_pass_force_replace(monkeypatch, tmp_path):
    from claude_hr.eng import cli, cli_ext

    seen: list[dict] = []

    class Done:
        exit_code = 0

        def render(self):
            return "done\n"

        def to_dict(self):
            return {}

    monkeypatch.setattr(pilot, "apply", lambda package, **kw: seen.append(kw) or Done())
    monkeypatch.setattr(cli_ext, "_refuse_from_tool_env", lambda standalone: None)
    digest = "0" * 64
    assert pilot.main(["apply", "p.tar.gz", "--sha256", digest]) == 0
    assert pilot.main(["apply", "p.tar.gz", "--sha256", digest, "--force-replace"]) == 0
    monkeypatch.chdir(tmp_path)
    assert cli.main(["pilot", "apply", "p.tar.gz", "--sha256", digest]) == 0
    assert cli.main(["pilot", "apply", "p.tar.gz", "--sha256", digest, "--force-replace"]) == 0
    assert [kw["force_replace"] for kw in seen] == [False, True, False, True]


# ---- what a rollback leaves as it is ------------------------------------------------------------------------------------------
def test_a_rollback_says_what_it_leaves_and_how_to_undo_each_by_hand(sb, pkg):
    class AddsAPlugin(FakeRunner):
        def __call__(self, argv, env, cwd):
            rc = super().__call__(argv, env, cwd)
            if rc == 0 and ("-Local" in argv or "--local" in argv):
                data = self.s.settings()
                data["enabledPlugins"]["ponytail@claude-hr"] = True
                write(self.s.claude, "settings.json", json.dumps(data))
            return rc

    runner = AddsAPlugin(sb)
    assert pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner).ok
    settings_before = (sb.claude / "settings.json").read_bytes()
    calls = len(runner.calls)
    rb = pilot.rollback(env=sb.env, installer_runner=runner)
    assert rb.ok
    lines = rb.render().splitlines()
    head = lines[-8]
    assert head.startswith(
        "left as it is (rollback restores the code only): managed settings and CLAUDE.md block, plugins"
    )
    assert "plugins enabled since the snapshot (ponytail@claude-hr)" in head
    assert head.endswith("Headroom version, scheduled jobs")
    # F1: no claim that a later setup "leaves them alone" (it does not: setup and the update job apply them again)
    assert lines[-7].startswith("a later `claude-hr-ctl setup`, or the update job, applies")
    assert lines[-6] == "to undo by hand:"
    assert lines[-5] == "  claude plugin uninstall ponytail@claude-hr --scope user"
    assert "claude-hr-ctl headroom install --version VERSION" in lines[-4]
    assert "claude-hr-ctl schedule remove" in lines[-3]
    assert lines[-2].startswith(
        "or, to remove everything claude-hr set up"
    )  # uninstall is an alternative
    assert "claude-hr-ctl uninstall" in lines[-1]
    assert "--skip" not in "\n".join(lines) and "alone" not in "\n".join(lines)
    assert rb.to_dict()["left"] == lines[-8:]
    # it only says so: no plugin or setting is touched
    assert (sb.claude / "settings.json").read_bytes() == settings_before
    assert [c[1:3] for c in runner.calls[calls:]] == [["tool", "install"]]


def test_a_rollback_of_an_old_snapshot_does_not_guess_plugin_names(sb, pkg):
    runner = FakeRunner(sb)
    assert pilot.apply(pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=runner).ok
    _edit_json(
        sb.hr / "pilot" / "snapshots" / "1" / "meta.json", lambda d: d.pop("enabled_plugins")
    )
    text = pilot.rollback(env=sb.env, installer_runner=runner).render()
    assert "names not recorded: see `claude plugin list`" in text
    assert "claude plugin uninstall NAME --scope user" in text


def test_a_failed_rollback_prints_no_left_as_it_is_block():
    rb = pilot.RollbackReport(False, 1, "boom", left=["left as it is (x)"])
    assert "left as it is" not in rb.render()


# ---- a pilot worker has no .git, so the real updater leaves claude-hr itself alone ------------------------------------------------
def test_the_real_updater_skips_self_update_on_a_pilot_worker(sb, pkg, monkeypatch):
    from claude_hr import config, updater

    assert pilot.apply(
        pkg.path, expected_sha256=pkg.sha256, env=sb.env, installer_runner=FakeRunner(sb)
    ).ok
    assert not (sb.repo / ".git").exists()  # what the installer leaves of a --local copy
    monkeypatch.setenv("CLAUDE_HR_HOME", str(sb.hr))
    monkeypatch.setenv("CLAUDE_HR_USER_HOME", str(sb.home))
    commands: list[list[str]] = []

    def fake_run(argv, *a, **kw):  # the only door to git, the network and uv
        commands.append(list(map(str, argv)))
        return subprocess.CompletedProcess(argv, 1, "", "no network in this test")

    monkeypatch.setattr(updater.procutil, "run", fake_run)
    res = updater.Updater(config.load(), force=True).update_self()
    assert res.state == "skipped" and res.detail == "not a managed checkout (dev install?)"
    assert commands == [], "no fetch, no tag listing, no reinstall"
    assert res.target == ""
