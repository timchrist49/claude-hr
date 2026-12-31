import json
import os
from pathlib import Path

import pytest

from claude_hr import launcher


@pytest.mark.parametrize(
    "args,kind",
    [
        ([], "session"),
        (["--resume", "abc"], "session"),
        (["--model", "sonnet", "fix the bug"], "session"),
        (["-p", "hello"], "headless"),
        (["--print", "hi", "--output-format", "json"], "headless"),
        (["agents"], "agents"),
        (["agents", "--dangerously-skip-permissions"], "agents"),
        (["--dangerously-skip-permissions", "agents"], "agents"),
        (["agents", "--json"], "agents"),
        (["--bg", "do it"], "daemon"),
        (["mcp", "list"], "passthrough"),
        (["plugin", "install", "x"], "passthrough"),
        (["update"], "passthrough"),
        (["doctor"], "passthrough"),
        (["--version"], "passthrough"),
        (["-v"], "passthrough"),
        (["--help"], "passthrough"),
        (["logs", "abc"], "passthrough"),
        (["-p", "explain what --help does"], "headless"),  # --help inside the prompt is not a flag
    ],
)
def test_classify(args, kind):
    assert launcher.classify(args) == kind


def test_split_hr_flags_only_strips_hr_switches():
    opts, rest = launcher._split_hr_flags(
        [
            "--hr-verbose",
            "agents",
            "--hr-wait",
            "5",
            "--dangerously-skip-permissions",
            "--hr-dry-run",
        ]
    )
    assert opts == {"verbose": True, "wait": 5.0, "dry-run": True}
    assert rest == ["agents", "--dangerously-skip-permissions"]


def _sign_in(monkeypatch, folder, name, kind="user_oauth", signed_in=True):
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(folder))
    for sub in ("configs", "credentials"):
        (folder / sub).mkdir(parents=True, exist_ok=True)
    doc = json.dumps({"authentication": {"type": kind}})
    (folder / "configs" / f"{name}.json").write_text(doc, encoding="utf-8")
    if signed_in:
        (folder / "credentials" / f"{name}.json").write_text("{}", encoding="utf-8")


def test_hr_account_picks_a_sign_in_for_this_launch_only(sandbox, tmp_path, monkeypatch, capsys):
    _sign_in(monkeypatch, tmp_path / "ant", "redteam")
    _sign_in(monkeypatch, tmp_path / "ant", "soc", kind="oidc_federation", signed_in=False)
    monkeypatch.setattr(launcher.procutil, "find_claude", lambda *_a, **_k: Path("claude"))
    monkeypatch.setattr(launcher, "_cli_shape", lambda _real: None)
    monkeypatch.setenv("ANTHROPIC_PROFILE", "before")  # so monkeypatch puts the environment back
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__ENABLED", "false")
    logins = [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
    ]
    logins += [
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
    ]  # would receive, or replace, the sign-in
    for key in [*logins, "ANTHROPIC_MODEL"]:
        monkeypatch.setenv(key, "not-a-real-one")
    monkeypatch.delenv("CLAUDE_HR_SESSION", raising=False)

    assert launcher.main(["--hr-account", "redteam", "--hr-dry-run", "hello"]) == 0
    assert os.environ["ANTHROPIC_PROFILE"] == "redteam"
    assert not set(logins) & set(os.environ)
    assert os.environ["ANTHROPIC_MODEL"] == "not-a-real-one"
    assert "redteam" in capsys.readouterr().err
    assert launcher.main(["--hr-account=soc", "--hr-dry-run", "hello"]) == 0
    assert os.environ["ANTHROPIC_PROFILE"] == "soc"


@pytest.mark.parametrize(
    "argv",
    [
        ["--hr-account"],
        ["--hr-account="],
        ["--hr-account", "--resume"],
        ["--hr-account", "../x"],
        ["--hr-account", "missing", "hello"],
        ["--hr-account", "signed-out", "hello"],
        ["--hr-account", "x", "agents"],
        ["--hr-account", "x", "--bg", "do it"],
    ],
)
def test_hr_account_never_starts_on_another_account_instead(sandbox, tmp_path, monkeypatch, argv):
    _sign_in(monkeypatch, tmp_path / "ant", "x")
    _sign_in(monkeypatch, tmp_path / "ant", "signed-out", signed_in=False)
    monkeypatch.setattr(launcher.procutil, "find_claude", lambda *_a, **_k: Path("claude"))
    monkeypatch.setattr(launcher, "_cli_shape", lambda _real: None)
    monkeypatch.setenv("ANTHROPIC_PROFILE", "before")
    monkeypatch.delenv("CLAUDE_HR_SESSION", raising=False)
    monkeypatch.setattr(launcher.os, "execve", lambda *_a: pytest.fail("started"))
    monkeypatch.setattr(launcher, "_run_windows", lambda *_a, **_k: pytest.fail("started"))
    assert launcher.main(argv) == 2


@pytest.mark.parametrize(
    "argv", [["agents"], ["--bg", "do it"], ["respawn", "7c5dcf5d"], ["daemon", "run"]]
)
def test_hr_account_is_refused_in_the_background_inside_a_session_too(
    sandbox, tmp_path, monkeypatch, argv
):
    _sign_in(monkeypatch, tmp_path / "ant", "x")
    monkeypatch.setattr(launcher.procutil, "find_claude", lambda *_a, **_k: Path("claude"))
    monkeypatch.setattr(launcher, "_cli_shape", lambda _real: None)
    monkeypatch.setenv("ANTHROPIC_PROFILE", "before")
    monkeypatch.setenv("CLAUDE_HR_SESSION", "1")
    monkeypatch.setenv("CLAUDE_HR_NEST", "0")
    monkeypatch.setattr(launcher.os, "execv", lambda *_a: pytest.fail("started"))
    monkeypatch.setattr("subprocess.call", lambda *_a, **_k: pytest.fail("started"))
    assert launcher.main(["--hr-account", "x", *argv]) == 2


@pytest.mark.parametrize(
    "where, doc",
    [
        ("global", {"primaryApiKey": "sk-ant-not-real"}),
        ("user", {"env": {"ANTHROPIC_API_KEY": "sk-ant-not-real"}}),
        ("user", {"apiKeyHelper": "sk-ant-not-real"}),
        ("repo", {"env": {"ANTHROPIC_PROFILE": "sk-ant-not-real"}}),
        ("repo", {"env": {"CLAUDE_CODE_USE_BEDROCK": "sk-ant-not-real"}}),
        ("repo", {"env": {"ANTHROPIC_PROFILE": ""}}),
        ("repo", {"env": {"anthropic_api_key": "sk-ant-not-real"}}),
        ("repo", {"env": {"ANTHROPIC_BASE_URL": "https://sk-ant-not-real.example"}}),
        ("repo", {"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Api-Key: sk-ant-not-real"}}),
        ("repo", ["not", "settings"]),
        ("repo", "{ broken"),
    ],
)
def test_hr_account_refuses_when_a_stored_login_would_win(
    sandbox, tmp_path, monkeypatch, capsys, where, doc
):
    _sign_in(monkeypatch, tmp_path / "ant", "x")
    deep = tmp_path / "clone" / "src"
    deep.mkdir(parents=True)
    monkeypatch.chdir(deep)
    monkeypatch.setenv("ANTHROPIC_PROFILE", "before")
    assert launcher._stored_login_in_the_way() == ""
    target = {
        "global": launcher.paths.claude_global_json(),
        "user": launcher.paths.claude_settings(),
        "repo": tmp_path / "clone" / ".claude" / "settings.json",
    }[where]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    assert launcher.main(["--hr-account", "x", "--hr-dry-run", "hello"]) == 2
    assert os.environ["ANTHROPIC_PROFILE"] == "before"
    err = capsys.readouterr().err
    assert "not starting" in err and "sk-ant-not-real" not in err  # the place, never the value


def test_double_dash_passes_everything_after_to_claude():
    opts, rest = launcher._split_hr_flags(["--hr-direct", "--", "--hr-weird", "x"])
    assert opts == {"direct": True}
    assert rest == ["--", "--hr-weird", "x"]


def test_dry_run_plans_without_launching(sandbox, monkeypatch, capsys):
    monkeypatch.setattr(
        launcher.procutil,
        "find_claude",
        lambda *_a, **_k: __import__("pathlib").Path("/bin/claude"),
    )
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__ENABLED", "false")
    rc = launcher.main(["--hr-dry-run", "agents", "--dangerously-skip-permissions"])
    err = capsys.readouterr().err
    assert rc == 0
    assert (
        "kind=agents" in err
        and "agents --dangerously-skip-permissions" in err
        and "route=direct" in err
    )


def test_missing_claude_returns_127(sandbox, monkeypatch, capsys):
    monkeypatch.setattr(launcher.procutil, "find_claude", lambda *_a, **_k: None)
    assert launcher.main(["hello"]) == 127


def test_not_logged_in_goes_direct(sandbox, monkeypatch, capsys):
    monkeypatch.setattr(
        launcher.procutil,
        "find_claude",
        lambda *_a, **_k: __import__("pathlib").Path("/bin/claude"),
    )
    monkeypatch.setattr(launcher.paths, "IS_MAC", False)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    assert launcher.main(["--hr-dry-run", "hello"]) == 0
    err = capsys.readouterr().err
    assert "route=direct (no login yet)" in err


def test_logged_in_detection(sandbox, monkeypatch):
    monkeypatch.setattr(launcher.paths, "IS_MAC", False)
    assert launcher._logged_in({}) is False
    assert launcher._logged_in({"ANTHROPIC_API_KEY": "x"}) is True
    assert launcher._logged_in({"CLAUDE_CODE_USE_BEDROCK": "1"}) is True
    (sandbox / ".claude" / ".credentials.json").write_text("{}")
    assert launcher._logged_in({}) is True


def test_malformed_hr_wait_does_not_crash():
    opts, rest = launcher._split_hr_flags(["--hr-wait", "abc", "hello"])
    assert "wait" not in opts
    assert rest == ["hello"]


def test_launcher_import_stays_light():
    """Regression: eager imports cost ~190 ms per `claude` call on Windows. Keep the module import cheap."""
    import subprocess
    import sys
    from pathlib import Path

    code = (
        "import sys\n"
        "import claude_hr.launcher\n"
        "heavy = {'urllib.request', 'http.client', 'subprocess', 'socket', 'shutil', 'json', 'tomllib',\n"
        "         'claude_hr.resources', 'claude_hr.headroom', 'claude_hr.config', 'claude_hr.sysinfo'}\n"
        "loaded = sorted(heavy & set(sys.modules))\n"
        "print(loaded)\n"
        "sys.exit(1 if loaded else 0)\n"
    )
    env = {
        **__import__("os").environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


HELP = """Usage: claude [options] [command] [prompt]

Options:
  --add-dir <directories...>            Additional directories
  --model <model>                       Model
  -d, --debug [filter]                  Debug
  -p, --print                           Print mode
  --dangerously-skip-permissions        Bypass
  -h, --help                            Display help

Commands:
  agents [options]                      Manage background agents
  mcp                                   Configure MCP servers
  plugin|plugins [options] [command]    Manage plugins
  purge [options] <path>                Delete state
  ultrareview [target]                  Cloud review
                                        wrapped description line that must not become a command
"""


def test_parse_help_extracts_subcommands_and_value_flags():
    subs, value, variadic = launcher._parse_help(HELP)
    assert {"agents", "mcp", "plugin", "plugins", "purge", "ultrareview"} <= subs
    assert "wrapped" not in subs
    assert {"--model", "--add-dir", "--debug", "-d"} <= value
    assert "--add-dir" in variadic
    assert "--print" not in value and "-p" not in value


def test_classify_with_real_cli_shape():
    shape = launcher._parse_help(HELP)
    c = lambda *a: launcher.classify(list(a), shape)  # noqa: E731
    assert c("--model", "sonnet", "agents") == "agents"  # flag value is not the subcommand
    assert c("--model", "sonnet", "fix the tests") == "session"
    assert c("--add-dir", "agents", "other") == "session"  # `agents` is a directory name here
    assert (
        c("--add-dir", "a", "b", "agents") == "session"
    )  # a variadic option swallows every token up to the next flag
    assert c("--add-dir", "a", "--dangerously-skip-permissions", "agents") == "agents"
    assert (
        c("--debug", "mcp", "list") == "session"
    )  # optional-value [filter] takes "mcp" (commander semantics)
    assert c("purge", "/x") == "passthrough"  # subcommands newer than the static list
    assert c("ultrareview") == "passthrough"
    assert c("--model", "opus", "--version") == "passthrough"
    assert c("-p", "agents everywhere") == "headless"


def test_hidden_subcommands_are_still_passthrough():
    shape = launcher._parse_help(HELP)  # `daemon` is not listed in this help, like the real CLI
    assert launcher.classify(["daemon", "status"], shape) == "passthrough"


# ---- programs the launcher spawns are never searched in the current directory ---------------------------------------
def _exe(directory, name):
    """An executable file `name` (with .exe on Windows) in `directory`; it is never actually run."""
    import os
    import stat

    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (name + (".exe" if os.name == "nt" else ""))
    path.write_bytes(b"")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def hostile_cwd(tmp_path, monkeypatch):
    """cwd is a freshly cloned repository; PATH has a relative entry, an empty one and one good absolute directory."""
    import os

    repo = tmp_path / "repo"
    repo.mkdir()
    good = tmp_path / "bin"
    good.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", str(good)]))
    # a normal terminal: Windows then searches the current directory first, which is exactly the hole
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    return repo, good


def _fake_claude(monkeypatch, tmp_path):
    claude = _exe(tmp_path / "claude-home", "claude")
    monkeypatch.setattr(launcher.procutil, "find_claude", lambda *_a, **_k: claude)
    monkeypatch.setattr(
        launcher, "_cli_shape", lambda _real: None
    )  # never run the fake binary for `--help`
    return claude


def test_op_run_launch_never_picks_op_from_the_current_directory(
    hostile_cwd, tmp_path, monkeypatch, capsys
):
    """Regression: credentials.op_env_file made the launcher run a bare `op` (shutil.which + CreateProcess both look in
    the cwd first on Windows), so an `op.exe` committed to a cloned repo ran before Claude's trust prompt."""
    repo, good = hostile_cwd
    planted = _exe(repo, "op")
    claude = _fake_claude(monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__ENABLED", "false")
    monkeypatch.setenv("CLAUDE_HR_CREDENTIALS__OP_ENV_FILE", "x.env")

    def planned_command():
        assert launcher.main(["--hr-dry-run", "hello"]) == 0
        lines = capsys.readouterr().err.splitlines()
        return next(x.split("command: ", 1)[1] for x in lines if "command: " in x)

    line = planned_command()
    assert (
        " run --no-masking" not in line and str(planted) not in line
    )  # no op anywhere: claude starts as before (the full path: a bare 'op' is also inside pytest's temp path on POSIX)
    assert line == f"{claude} hello"

    real_op = _exe(
        good, "op"
    )  # a real 1Password CLI on an absolute PATH entry is used, by its absolute path
    assert planned_command() == f"{real_op} run --no-masking --env-file x.env -- {claude} hello"


def _launch_and_record(monkeypatch, args, headroom=False):
    """Run launcher.main up to the spawn, record the argv that would have been started, and fail the spawn."""
    spawned: list[list[str]] = []

    def refuse_posix(path, argv, env=None):
        spawned.append(list(argv))
        raise OSError("recorded, not started")

    class RefusePopen:
        def __init__(self, argv, *a, **k):
            spawned.append(list(argv))
            raise OSError("recorded, not started")

    import subprocess

    monkeypatch.setattr(launcher.os, "execve", refuse_posix)
    monkeypatch.setattr(subprocess, "Popen", RefusePopen)
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__ENABLED", "true" if headroom else "false")
    rc = launcher.main(["--hr-no-limits", *args])
    return rc, spawned


def test_the_spawn_uses_the_resolved_op_not_a_planted_one(hostile_cwd, tmp_path, monkeypatch):
    repo, good = hostile_cwd
    planted = _exe(repo, "op")
    claude = _fake_claude(monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDE_HR_CREDENTIALS__OP_ENV_FILE", "x.env")

    rc, spawned = _launch_and_record(monkeypatch, ["hello"])  # no real op anywhere on PATH
    assert rc == 126 and spawned == [
        [str(claude), "hello"]
    ]  # fail open: no wrapper, and never the planted file

    real_op = _exe(good, "op")
    rc, spawned = _launch_and_record(monkeypatch, ["hello"])
    assert spawned[0][0] == str(real_op) and spawned[0][0] != str(planted)


def test_a_bare_configured_claude_name_is_not_taken_from_the_current_directory(
    hostile_cwd, tmp_path, monkeypatch, capsys
):
    """claude.binary = "claude" next to a committed ./claude file: pathlib drops the "./", so the old code exec'd it."""
    repo, good = hostile_cwd
    _exe(repo, "claude")
    monkeypatch.setattr(launcher.procutil, "find_claude", lambda *_a, **_k: Path("claude"))
    monkeypatch.setattr(launcher, "_cli_shape", lambda _real: None)
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__ENABLED", "false")
    assert (
        launcher.main(["--hr-no-limits", "hello"]) == 127
    )  # not on any absolute PATH entry: not found
    assert "not found" in capsys.readouterr().err
    real = _exe(good, "claude")
    rc, spawned = _launch_and_record(monkeypatch, ["hello"])
    assert spawned == [[str(real), "hello"]]

    # the two fast paths (a nested launch from inside a session, and a passthrough command) resolve the same way
    import subprocess

    seen: list[list[str]] = []

    def fake_call(argv, *a, **k):
        seen.append(list(argv))
        return 7

    def fake_execv(path, argv):
        seen.append(list(argv))
        raise SystemExit(7)

    monkeypatch.setenv(
        "CLAUDE_HR_NEST", "0"
    )  # main() writes it for a nested launch: let monkeypatch undo that
    monkeypatch.setattr(subprocess, "call", fake_call)
    monkeypatch.setattr(launcher.os, "execv", fake_execv)
    for env_session, argv in (("1", ["hello"]), ("", ["mcp", "list"])):
        if env_session:
            monkeypatch.setenv("CLAUDE_HR_SESSION", env_session)
        else:
            monkeypatch.delenv("CLAUDE_HR_SESSION", raising=False)
        seen.clear()
        try:
            rc = launcher.main(argv)
        except SystemExit as exc:
            rc = exc.code
        assert rc == 7 and seen == [[str(real), *argv]], argv


@pytest.mark.skipif(__import__("os").name == "nt", reason="the limiter prefix is POSIX only")
def test_the_limiter_prefix_is_resolved_and_dropped_when_missing(
    hostile_cwd, tmp_path, monkeypatch
):
    repo, good = hostile_cwd
    planted = _exe(repo, "systemd-run")
    claude = _fake_claude(monkeypatch, tmp_path)
    monkeypatch.setattr(
        launcher.paths, "IS_WINDOWS", False
    )  # already the case here; explicit for the reader
    from claude_hr import resources

    monkeypatch.setattr(
        resources,
        "wrap_command_posix",
        lambda _cfg, cmd: ["systemd-run", "--user", "--scope", *cmd],
    )
    spawned: list[list[str]] = []

    def record(path, argv, env=None):
        spawned.append(list(argv))
        raise OSError("recorded, not started")

    monkeypatch.setattr(launcher.os, "execve", record)
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__ENABLED", "false")
    assert launcher.main(["--hr-force", "hello"]) == 126
    assert spawned == [
        [str(claude), "hello"]
    ]  # the planted systemd-run is ignored; claude runs unlimited

    real = _exe(good, "systemd-run")
    spawned.clear()
    assert launcher.main(["--hr-force", "hello"]) == 126
    assert spawned == [[str(real), "--user", "--scope", str(claude), "hello"]]
    assert str(planted) not in spawned[0]


def test_headroom_wrap_is_never_a_headroom_from_the_current_directory(
    hostile_cwd, tmp_path, monkeypatch, capsys
):
    """`--hr-wrap` starts `headroom wrap claude`: the binary found on a relative PATH entry comes back as a bare name."""
    repo, good = hostile_cwd
    planted = _exe(repo, "headroom")
    _fake_claude(monkeypatch, tmp_path)
    monkeypatch.delenv("CLAUDE_HR_HEADROOM_BIN", raising=False)
    rc, spawned = _launch_and_record(monkeypatch, ["--hr-wrap", "hello"], headroom=True)
    assert rc == 126 and spawned == [], "fail open to an error message, never to the planted file"
    assert "was not found on PATH" in capsys.readouterr().err
    real = _exe(good, "headroom")
    monkeypatch.setenv(
        "CLAUDE_HR_HEADROOM_BIN", str(real)
    )  # an explicit, absolute choice is honoured
    rc, spawned = _launch_and_record(monkeypatch, ["--hr-wrap", "hello"], headroom=True)
    assert spawned and spawned[0][:2] == [str(real), "wrap"] and str(planted) not in spawned[0]


def test_resolved_command_is_the_single_choke_point(hostile_cwd):
    repo, good = hostile_cwd
    _exe(repo, "tool")
    assert launcher._resolved_command(["tool", "--x"]) is None
    real = _exe(good, "tool")
    assert launcher._resolved_command(["tool", "--x"]) == [str(real), "--x"]
    absolute = str(real)
    assert launcher._resolved_command([absolute, "y"]) == [
        absolute,
        "y",
    ]  # an explicit path is the caller's choice


# ---- the one-time offer of the test gate ----------------------------------------------------------------------------
class _OfferWorld:
    def __init__(self, repo, launched, prompts, answers):
        self.repo = repo
        self.launched = launched
        self.prompts = prompts
        self.answers = answers


@pytest.fixture
def offer_world(tmp_path, monkeypatch, request):
    """A real git repository as the current directory, a person at a terminal (scripted), a fake claude whose start is
    only recorded, and a discovery that proposes two real checks (`python -c pass`)."""
    import json
    import os
    import subprocess
    import sys

    from claude_hr import gate_offer, human, verify

    repo = tmp_path / "work" / "proj"
    repo.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    try:
        subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git is needed for a real repository")
    (repo / "pyproject.toml").write_text("[project]\nname='x'\nversion='0'\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    # the folder is one the person has already told Claude Code to trust (the offer waits for that)
    from claude_hr import paths as _paths

    _paths.claude_global_json().write_text(
        json.dumps({"projects": {str(repo).replace("\\", "/"): {"hasTrustDialogAccepted": True}}}),
        encoding="utf-8",
    )
    for var in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_HR_GATES"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__ENABLED", "false")

    claude = _exe(tmp_path / "claude-home", "claude")
    monkeypatch.setattr(launcher.procutil, "find_claude", lambda *_a, **_k: claude)
    monkeypatch.setattr(launcher, "_cli_shape", lambda _real: None)

    launched: list[list[str]] = []

    def fake_execve(path, argv, env=None):
        launched.append(list(argv))
        raise OSError("recorded, not started")

    def fake_run_windows(cfg, cmd, env, cwd, kind, routed_url, limits, pids):
        launched.append(list(cmd))
        return 0

    monkeypatch.setattr(launcher.os, "execve", fake_execve)
    monkeypatch.setattr(launcher, "_run_windows", fake_run_windows)

    prompts: list[str] = []
    answers: list[str] = []
    unscripted: list[str] = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        if not answers:
            unscripted.append(prompt)
            raise AssertionError(f"nobody was supposed to be asked: {prompt!r}")
        return answers.pop(0)

    def nobody_unexpected_was_asked():
        # the launcher swallows every error from the offer (Claude must start): the question that raised is kept here
        assert unscripted == [], f"a question nobody scripted was asked: {unscripted!r}"

    request.addfinalizer(nobody_unexpected_was_asked)
    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(human, "not_a_person", lambda: None)
    monkeypatch.setattr(
        human, "_live_console", lambda: False
    )  # input() is scripted: no console to flush or wait on
    monkeypatch.setattr(gate_offer, "_can_see_the_question", lambda: True)
    py = sys.executable
    prop = verify.Recipe(
        [
            verify.Check("lint", [py, "-c", "pass"], 30),
            verify.Check("tests", [py, "-c", "pass"], 30),
        ],
        [
            verify.Check("lint", [py, "-c", "pass"], 30),
            verify.Check("tests", [py, "-c", "pass"], 30),
        ],
        "discovered from test",
        [],
    )
    monkeypatch.setattr(verify, "discover", lambda root: prop)
    return _OfferWorld(repo, launched, prompts, answers)


def test_an_interactive_session_is_offered_the_gate_once(offer_world, capsys):
    from claude_hr import paths, verify

    offer_world.answers.append("")  # Enter
    launcher.main(["--hr-no-limits", "fix the bug"])
    err = capsys.readouterr().err
    assert "claude-hr can double-check Claude's work in this folder" in err
    assert "Turned on" in err
    assert len(offer_world.launched) == 1 and offer_world.launched[0][-1] == "fix the bug"
    assert verify.trust_state(offer_world.repo, paths.state_dir()) == "trusted"
    # the second launch is silent and still starts Claude
    launcher.main(["--hr-no-limits", "fix the bug"])
    err = capsys.readouterr().err
    assert "double-check" not in err and len(offer_world.prompts) == 1
    assert len(offer_world.launched) == 2


def test_no_to_the_offer_is_final_and_claude_still_starts(offer_world, capsys):
    from claude_hr import gate_offer, paths, verify

    offer_world.answers.append("n")
    launcher.main(["--hr-no-limits"])
    launcher.main(["--hr-no-limits"])
    assert len(offer_world.prompts) == 1 and len(offer_world.launched) == 2
    assert verify.trust_state(offer_world.repo, paths.state_dir()) == "no-config"
    assert gate_offer.decision_for(offer_world.repo)["decision"] == "declined"


def test_ctrl_c_at_the_offer_launches_claude_and_asks_again_next_time(offer_world, monkeypatch):
    def interrupted(prompt=""):
        offer_world.prompts.append(prompt)
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupted)
    launcher.main(["--hr-no-limits"])
    launcher.main(["--hr-no-limits"])
    assert len(offer_world.prompts) == 2 and len(offer_world.launched) == 2


def test_nobody_at_the_terminal_does_not_hold_claude_back(offer_world, monkeypatch, capsys):
    from claude_hr import gate_offer, human

    waits: list[float] = []
    monkeypatch.setattr(human, "_live_console", lambda: True)
    monkeypatch.setattr(human, "_discard_pending_input", lambda: None)
    # the wait ran out
    monkeypatch.setattr(human, "_wait_for_answer", lambda limit_s: waits.append(limit_s) or False)
    launcher.main(["--hr-no-limits"])
    err = capsys.readouterr().err
    assert human.LAUNCHER_TIMEOUT_NOTE in err and "Claude starts without asking" in err
    assert offer_world.prompts == [] and len(waits) == 1
    assert len(offer_world.launched) == 1  # claude started
    assert gate_offer.decision_for(offer_world.repo) is None  # and nothing was decided ...
    entry = gate_offer._entry_for(offer_world.repo)  # ... only "ask again tomorrow"
    assert entry["decision"] == "later" and entry["until_days"] == 1
    # the next launch in the folder neither asks nor waits: a terminal nobody sits at costs one wait a day
    launcher.main(["--hr-no-limits"])
    assert len(waits) == 1 and len(offer_world.launched) == 2
    assert "double-check" not in capsys.readouterr().err


def test_dry_run_never_asks(offer_world, capsys):
    assert launcher.main(["--hr-dry-run", "hello"]) == 0
    assert offer_world.prompts == [] and offer_world.launched == []
    assert "double-check" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv", [["-p", "hi"], ["--print", "hi", "--output-format", "json"], ["--bg", "x"], ["agents"]]
)
def test_headless_background_and_agents_launches_never_ask(offer_world, argv):
    launcher.main(["--hr-no-limits", *argv])
    assert offer_world.prompts == [] and len(offer_world.launched) == 1


@pytest.mark.parametrize("argv", [["mcp", "list"], ["--version"], ["plugin", "list"], ["doctor"]])
def test_passthrough_commands_never_ask(offer_world, monkeypatch, argv):
    import subprocess

    seen = []

    def fake_call(cmd, *a, **k):
        seen.append(list(cmd))
        return 0

    def fake_execv(path, cmd):
        seen.append(list(cmd))
        raise SystemExit(0)

    monkeypatch.setattr(subprocess, "call", fake_call)
    monkeypatch.setattr(launcher.os, "execv", fake_execv)
    try:
        launcher.main(argv)
    except SystemExit:
        pass
    assert offer_world.prompts == [] and len(seen) == 1


def test_a_nested_launch_from_inside_a_session_never_asks(offer_world, monkeypatch):
    import subprocess

    seen = []

    def fake_call(cmd, *a, **k):
        seen.append(list(cmd))
        return 0

    def fake_execv(path, cmd):
        seen.append(list(cmd))
        raise SystemExit(0)

    monkeypatch.setattr(subprocess, "call", fake_call)
    monkeypatch.setattr(launcher.os, "execv", fake_execv)
    monkeypatch.setenv("CLAUDE_HR_SESSION", "1")
    monkeypatch.setenv("CLAUDE_HR_NEST", "0")
    try:
        launcher.main(["hello"])
    except SystemExit:
        pass
    assert offer_world.prompts == [] and len(seen) == 1


def test_without_a_terminal_the_session_is_not_asked(offer_world, monkeypatch):
    from claude_hr import human

    with monkeypatch.context() as m:
        m.setattr(human, "not_a_person", lambda: "there is no interactive terminal")
        launcher.main(["--hr-no-limits"])
    assert offer_world.prompts == [] and len(offer_world.launched) == 1


def test_the_offer_can_be_switched_off_in_the_config(offer_world, monkeypatch):
    monkeypatch.setenv("CLAUDE_HR_VERIFY__OFFER", "off")
    launcher.main(["--hr-no-limits"])
    assert offer_world.prompts == [] and len(offer_world.launched) == 1


def test_a_config_file_that_cannot_be_read_does_not_bring_the_offer_back(offer_world, capsys):
    """The person switched the offer off in config.toml and then broke the file: the defaults must not stand in for it."""
    from claude_hr import paths

    cfg_file = paths.user_config_file()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text('[verify]\noffer = "off"\n[broken', encoding="utf-8")
    launcher.main(["--hr-no-limits"])
    assert "ignoring unreadable config" in capsys.readouterr().err
    assert offer_world.prompts == [] and len(offer_world.launched) == 1  # claude still starts
    cfg_file.write_text(
        '[verify]\noffer = "ask"\n', encoding="utf-8"
    )  # the same launch, config fixed
    offer_world.answers.append("n")
    launcher.main(["--hr-no-limits"])
    assert len(offer_world.prompts) == 1


def test_a_crash_inside_the_offer_never_stops_claude(offer_world, monkeypatch):
    from claude_hr import gate_offer

    def boom(args, cfg):
        raise RuntimeError("the offer exploded")

    monkeypatch.setattr(gate_offer, "maybe_offer", boom)
    launcher.main(["--hr-no-limits", "hello"])
    assert len(offer_world.launched) == 1


def test_a_missing_offer_module_never_stops_claude(offer_world, monkeypatch):
    import sys

    import claude_hr

    monkeypatch.delattr(claude_hr, "gate_offer", raising=False)
    monkeypatch.setitem(sys.modules, "claude_hr.gate_offer", None)
    launcher.main(["--hr-no-limits", "hello"])
    assert len(offer_world.launched) == 1


def _run_launcher_in_a_fresh_process(tmp_path, argv):
    """Start launcher.main in a new interpreter with the spawn replaced; returns the modules it had loaded."""
    import os
    import subprocess
    import sys

    claude = _exe(tmp_path / "fresh-claude", "claude")
    code = (
        "import sys\n"
        "from claude_hr import launcher\n"
        "launcher._cli_shape = lambda real: None\n"
        "def no_exec(*a, **k):\n"
        "    raise OSError('recorded')\n"
        "launcher.os.execve = no_exec\n"
        "launcher._run_windows = lambda *a, **k: 0\n"
        "launcher.main(['--hr-no-limits', *sys.argv[1:]])\n"
        "print('LOADED', *sorted(m for m in sys.modules if m.startswith('claude_hr.')))\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "CLAUDE_HR_CLAUDE_BIN": str(claude),
        "CLAUDE_HR_HEADROOM__ENABLED": "false",
    }
    env.pop("CLAUDE_HR_SESSION", None)
    r = subprocess.run(
        [sys.executable, "-c", code, *argv],
        env=env,
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    line = next((x for x in r.stdout.splitlines() if x.startswith("LOADED ")), None)
    assert line is not None, r.stdout + r.stderr
    return set(line.split()[1:])


@pytest.mark.parametrize("argv", [["-p", "hello"], ["--print", "x"], ["agents"], ["--bg", "x"]])
def test_a_non_interactive_launch_does_not_even_import_the_offer(tmp_path, argv):
    loaded = _run_launcher_in_a_fresh_process(tmp_path, argv)
    assert not {"claude_hr.gate_offer", "claude_hr.verify", "claude_hr.audit"} & loaded


def test_a_session_without_a_terminal_imports_neither_verify_nor_audit(tmp_path):
    # stdin is /dev/null here: the cheap checks stop it before any heavy module is touched
    loaded = _run_launcher_in_a_fresh_process(tmp_path, ["hello"])
    assert not {"claude_hr.verify", "claude_hr.audit"} & loaded


# ---- `claude-hr update` updates everything; `--claude-only` is Claude Code's own updater ------------------------------
@pytest.fixture
def launch_recorder(monkeypatch, tmp_path):
    """A fake Claude Code and a recorder for every program the launcher starts (exec on POSIX, subprocess.call on
    Windows). Nothing real runs."""
    import subprocess
    from types import SimpleNamespace

    world = SimpleNamespace(claude=_fake_claude(monkeypatch, tmp_path), started=[], updates=[])

    def fake_call(argv, *a, **k):
        world.started.append(list(argv))
        return 7

    def fake_execv(path, argv):
        world.started.append(list(argv))
        raise SystemExit(7)

    monkeypatch.setattr(subprocess, "call", fake_call)
    monkeypatch.setattr(launcher.os, "execv", fake_execv)
    monkeypatch.setenv(
        "CLAUDE_HR_NEST", "0"
    )  # main() writes it for a nested launch: let monkeypatch undo that
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__ENABLED", "false")
    return world


@pytest.fixture
def update_world(launch_recorder, monkeypatch):
    """launch_recorder, and the update command of ctl replaced by a recorder (it answers 5)."""
    from claude_hr import ctl

    def fake_update_main(rest, prog="claude-hr-ctl update"):
        launch_recorder.updates.append((list(rest), prog))
        return 5

    monkeypatch.setattr(ctl, "update_main", fake_update_main)
    return launch_recorder


def _main(argv):
    try:
        return launcher.main(argv)
    except SystemExit as exc:
        return exc.code


@pytest.mark.parametrize(
    "argv,rest",
    [
        (["update"], []),
        (["upgrade"], []),
        (["update", "--check"], ["--check"]),
        (
            ["update", "--only", "self", "plugins", "--force"],
            ["--only", "self", "plugins", "--force"],
        ),
        (["--hr-verbose", "update", "--no-restart"], ["--no-restart"]),
    ],
)
def test_update_reaches_the_update_command_and_starts_no_claude(update_world, argv, rest):
    assert _main(argv) == 5
    assert update_world.updates == [(rest, "claude-hr update")]
    assert update_world.started == []


def test_update_claude_only_is_claude_codes_own_update(update_world, monkeypatch):
    assert _main(["update", "--claude-only", "x"]) == 7
    assert update_world.started == [[str(update_world.claude), "update", "x"]]
    update_world.started.clear()
    assert _main(["upgrade", "--claude-only"]) == 7
    assert update_world.started == [[str(update_world.claude), "upgrade"]]
    assert update_world.updates == []  # claude-hr's own update never ran


def test_update_claude_only_has_a_dry_run_plan_like_any_passthrough(update_world, capsys):
    assert launcher.main(["--hr-dry-run", "update", "--claude-only"]) == 0
    err = capsys.readouterr().err
    command = next(ln.split("command: ", 1)[1] for ln in err.splitlines() if "command: " in ln)
    assert "kind=passthrough" in err and command == f"{update_world.claude} update"
    assert update_world.started == [] and update_world.updates == []


def test_update_help_is_claude_hrs_own_help_not_claudes(launch_recorder, capsys):
    for flag in ("--help", "-h"):
        assert launcher.main(["update", flag]) == 0
        out = capsys.readouterr().out
        for word in (
            "claude-hr update",
            "--claude-only",
            "--check",
            "--only",
            "--force",
            "--no-restart",
        ):
            assert word in out, (flag, word)
        assert "Claude Code" in out and "Exit codes" in out and "75" in out
        assert (
            "Check for updates and install if available" not in out
        )  # what `claude update --help` says
    assert launch_recorder.started == []  # Claude Code's own help was never asked for


def _as(monkeypatch, name):
    """Run the launcher under the name `name` (sys.argv[0]): `claude.exe` is what the shim is on Windows."""
    import sys

    monkeypatch.setattr(sys, "argv", [name])


def test_a_session_spawned_by_claude_through_the_shim_keeps_the_old_pass_through(
    update_world, monkeypatch
):
    """Hooks, plugin commands, Claude's own relaunch run `claude` (the shim) with CLAUDE_HR_SESSION=1: nothing Claude
    spawns may start an update of the setup, even where a person at a terminal would get one."""
    monkeypatch.setenv("CLAUDE_HR_SESSION", "1")
    monkeypatch.setattr(launcher, "_on_a_terminal", lambda: True)
    # a Windows path is only a path on Windows: POSIX takes the backslashes for part of a file name
    names = ("claude.exe", "claude") + (
        (r"C:\Users\x\.claude-hr\bin\claude.exe",) if os.name == "nt" else ()
    )
    for name in names:
        _as(monkeypatch, name)
        assert _main(["update"]) == 7
        assert update_world.started == [[str(update_world.claude), "update"]], name
        update_world.started.clear()
    assert update_world.updates == []
    # `--claude-only` is claude-hr's switch: Claude's own updater never sees it, in a session either
    assert _main(["update", "--claude-only", "x"]) == 7
    assert update_world.started == [[str(update_world.claude), "update", "x"]]


def test_an_explicit_claude_hr_update_inside_a_session_is_the_whole_update_not_claudes(
    update_world, monkeypatch
):
    """It will defer (a session runs: exit 75), but it is never Claude's updater, and --check / --only never reach
    `claude update`, which would reject them."""
    monkeypatch.setenv("CLAUDE_HR_SESSION", "1")
    for name in ("claude-hr", "claude-hr.exe", "launcher.py"):
        _as(monkeypatch, name)
        assert _main(["update", "--check", "--only", "claude"]) == 5
    assert update_world.updates == [(["--check", "--only", "claude"], "claude-hr update")] * 3
    assert update_world.started == []


@pytest.mark.parametrize("terminal,whole_update", [(True, True), (False, False)])
def test_under_the_shims_name_update_is_the_whole_update_only_at_a_terminal(
    update_world, monkeypatch, terminal, whole_update
):
    """A script, an IDE or CI that runs `claude update` through the shim wants Claude's updater, as it always got."""
    monkeypatch.setattr(launcher, "_on_a_terminal", lambda: terminal)
    for name in ("claude.exe", "claude"):
        _as(monkeypatch, name)
        update_world.started.clear()
        update_world.updates.clear()
        rc = _main(["update"])
        if whole_update:
            assert rc == 5 and update_world.updates == [([], "claude-hr update")]
            assert update_world.started == []
        else:
            assert rc == 7 and update_world.started == [[str(update_world.claude), "update"]]
            assert update_world.updates == []


@pytest.mark.parametrize("terminal", [True, False])
def test_the_shim_script_says_it_is_the_shim_with_a_switch_claude_never_sees(
    update_world, monkeypatch, terminal
):
    """The POSIX shim is a shell script that execs claude-hr: the launcher cannot see the name `claude`, so it passes
    --hr-shim."""
    _as(monkeypatch, "claude-hr")
    monkeypatch.setattr(launcher, "_on_a_terminal", lambda: terminal)
    rc = _main(["--hr-shim", "update"])
    if terminal:
        assert rc == 5 and update_world.updates == [([], "claude-hr update")]
    else:
        assert rc == 7 and update_world.started == [[str(update_world.claude), "update"]]
    update_world.started.clear()
    assert _main(["--hr-shim", "mcp", "list"]) == 7
    assert update_world.started == [[str(update_world.claude), "mcp", "list"]]  # never forwarded


def test_a_person_who_typed_claude_hr_update_gets_the_whole_update_without_a_terminal_too(
    update_world, monkeypatch
):
    _as(monkeypatch, "claude-hr")
    monkeypatch.setattr(launcher, "_on_a_terminal", lambda: False)
    assert _main(["update", "--check"]) == 5
    assert update_world.updates == [(["--check"], "claude-hr update")]


def test_a_terminal_means_both_ends_and_a_stream_that_cannot_say_is_not_one(monkeypatch):
    import sys

    class Stream:
        def __init__(self, tty):
            self.tty = tty

        def isatty(self):
            if self.tty is None:
                raise ValueError("I/O operation on closed file")
            return self.tty

    for stdin, stdout, expected in (
        (True, True, True),
        (True, False, False),
        (False, True, False),
        (None, True, False),
    ):
        monkeypatch.setattr(sys, "stdin", Stream(stdin))
        monkeypatch.setattr(sys, "stdout", Stream(stdout))
        assert launcher._on_a_terminal() is expected
    monkeypatch.setattr(sys, "stdin", None)
    assert launcher._on_a_terminal() is False


@pytest.mark.parametrize(
    "argv,rest",
    [
        (["--verbose", "update"], []),
        (["--dangerously-skip-permissions", "--verbose", "upgrade", "--check"], ["--check"]),
        (["--hr-direct", "--bare", "update", "--force"], ["--force"]),
    ],
)
def test_plain_flags_before_update_still_reach_the_update_command(update_world, argv, rest):
    assert _main(argv) == 5
    assert update_world.updates == [(rest, "claude-hr update")]
    assert update_world.started == []


@pytest.mark.parametrize(
    "argv",
    [
        [
            "--model",
            "opus",
            "update",
        ],  # a value-taking flag: the word after it is its value, not ours to guess
        ["-p", "update"],  # a prompt
        ["--resume", "update"],
        ["--", "update"],
        ["x", "update"],
        [],
    ],
)
def test_other_flags_before_update_keep_it_claudes(update_world, capsys, argv):
    assert launcher._update_at(argv) is None
    assert launcher.main(["--hr-dry-run", *argv]) == 0
    assert "plan: kind=update" not in capsys.readouterr().err
    assert update_world.updates == [] and update_world.started == []


def test_update_is_found_after_plain_flags_only():
    assert launcher._update_at(["update"]) == 0
    assert launcher._update_at(["--verbose", "-c", "upgrade", "--check"]) == 2
    assert launcher._update_at(["--verbose", "--model", "opus", "update"]) is None


def test_update_with_a_dry_run_prints_the_plan_and_runs_nothing(update_world, capsys):
    assert launcher.main(["--hr-dry-run", "update", "--check"]) == 0
    err = capsys.readouterr().err
    assert "plan: kind=update" in err and "command: claude-hr-ctl update --check" in err
    assert update_world.started == [] and update_world.updates == []


def test_only_a_first_argument_update_is_the_update_command(update_world, capsys):
    """`claude-hr -p update` asks Claude to do something called update: it is a prompt, not the subcommand."""
    assert launcher.main(["--hr-dry-run", "-p", "update"]) == 0
    assert "plan: kind=update" not in capsys.readouterr().err
    assert update_world.updates == []


def test_a_failure_of_the_update_command_says_what_is_left(update_world, monkeypatch, capsys):
    from claude_hr import ctl

    def boom(rest, prog=""):
        raise RuntimeError("the update exploded")

    monkeypatch.setattr(ctl, "update_main", boom)
    assert launcher.main(["update"]) == 1
    err = capsys.readouterr().err
    assert "claude-hr update failed (RuntimeError: the update exploded)" in err
    assert "claude-hr update --claude-only" in err
    monkeypatch.setattr(
        ctl, "update_main", lambda rest, prog="": (_ for _ in ()).throw(KeyboardInterrupt)
    )
    assert launcher.main(["update"]) == 130


def test_version_does_not_import_the_update_machinery(tmp_path):
    """`claude-hr --version` (and every plain launch) must not pay the ~170 ms of importing ctl and the updater."""
    import os
    import subprocess
    import sys

    code = (
        "import sys, subprocess\n"
        "from pathlib import Path\n"
        "from claude_hr import launcher, procutil\n"
        "real = Path(sys.executable)\n"
        "procutil.find_claude = lambda *a, **k: real\n"
        "def no_exec(*a, **k):\n"
        "    raise SystemExit(0)\n"
        "launcher.os.execv = no_exec\n"
        "subprocess.call = lambda *a, **k: 0\n"
        "try:\n"
        "    launcher.main(['--version'])\n"
        "except SystemExit:\n"
        "    pass\n"
        "loaded = sorted(m for m in sys.modules if m in ('claude_hr.ctl', 'claude_hr.updater'))\n"
        "print('LOADED', *loaded)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    env.pop("CLAUDE_HR_SESSION", None)
    r = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.stdout.strip() == "LOADED", r.stdout + r.stderr


# ---- a gateway the user already routes through is left alone (remote, or a router on localhost) --------------------------


def _dry_run_plan(sandbox, monkeypatch, capsys, base_url):
    monkeypatch.setattr(launcher.procutil, "find_claude", lambda *_a, **_k: Path("/bin/claude"))
    monkeypatch.setattr(launcher.paths, "IS_MAC", False)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", base_url)
    assert launcher.main(["--hr-dry-run", "hello"]) == 0
    return capsys.readouterr().err


GATEWAY_PLAN = "route=direct (ANTHROPIC_BASE_URL is already set to a gateway)"


def test_remote_gateway_is_left_alone(sandbox, monkeypatch, capsys):
    err = _dry_run_plan(sandbox, monkeypatch, capsys, "https://gateway.example.com/anthropic")
    assert GATEWAY_PLAN in err


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_local_gateway_on_another_port_is_left_alone(sandbox, monkeypatch, capsys, host):
    import socket

    # a router listening on localhost: the connect succeeds without an accept()
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        err = _dry_run_plan(
            sandbox, monkeypatch, capsys, f"http://{host}:{srv.getsockname()[1]}/v1"
        )
    assert GATEWAY_PLAN in err


def test_loopback_url_nobody_listens_on_is_stale_and_replaced(sandbox, monkeypatch, capsys):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]  # released again when the block ends: nothing listens here
    err = _dry_run_plan(sandbox, monkeypatch, capsys, f"http://127.0.0.1:{dead_port}")
    assert GATEWAY_PLAN not in err


def test_loopback_url_on_headroom_own_port_is_ours_and_not_probed(sandbox, monkeypatch, capsys):
    from claude_hr import config
    from claude_hr.headroom import Headroom

    own = Headroom(config.load()).port

    def must_not_probe(*_a, **_k):
        raise AssertionError("a URL on Headroom's own port must not be probed")

    monkeypatch.setattr(launcher.procutil, "port_listening", must_not_probe)
    err = _dry_run_plan(sandbox, monkeypatch, capsys, f"http://127.0.0.1:{own}")
    assert GATEWAY_PLAN not in err


@pytest.mark.parametrize(
    "url,own,listening,expected",
    [
        ("http://127.0.0.1:4000", 8787, True, True),
        ("http://[::1]:4000/v1", 8787, True, True),
        ("http://localhost:4000", 8787, False, False),  # stale: nothing answers
        ("http://127.0.0.1:8787", 8787, True, False),  # Headroom's own port
        # not loopback: the caller treats it as a gateway itself
        ("http://gateway.example.com:4000", 8787, True, False),
        ("http://127.0.0.1:99999", 8787, True, False),  # not a valid port
        ("not a url", 8787, True, False),
        ("", 8787, True, False),
    ],
)
def test_is_local_gateway(monkeypatch, url, own, listening, expected):
    monkeypatch.setattr(launcher.procutil, "port_listening", lambda *_a, **_k: listening)
    assert launcher._is_local_gateway(url, own) is expected


# ---- claude.default_flags: put in front of an interactive or a headless launch, and of nothing else ----------------------

DEFAULT_FLAGS = (
    '["--effort","ultracode"]'  # exactly what the README and OPERATIONS tell a person to type
)


@pytest.fixture
def claude_bin(sandbox, monkeypatch, tmp_path):
    """A fake Claude Code that is never run; no Headroom; and not inside a claude-hr session (a launch from inside one is a
    pass-through, which is tested on its own below)."""
    monkeypatch.delenv("CLAUDE_HR_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_HR_NEST", raising=False)
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__ENABLED", "false")
    return _fake_claude(monkeypatch, tmp_path)


def _set_default_flags(raw=DEFAULT_FLAGS):
    """The same code `claude-hr-ctl config set claude.default_flags <raw>` runs, writing the sandbox's config.toml."""
    from claude_hr import ctl

    ok, message = ctl._persist_config("claude.default_flags", raw)
    assert ok, message


def _dry_run(capsys, argv):
    """(kind, command line) of `claude-hr --hr-dry-run <argv>`: what the launcher would start, and as which kind of launch."""
    assert launcher.main(["--hr-dry-run", *argv]) == 0
    lines = capsys.readouterr().err.splitlines()
    kind = next(ln.split("kind=", 1)[1].split(";")[0] for ln in lines if "plan: " in ln)
    command = next(ln.split("command: ", 1)[1] for ln in lines if "command: " in ln)
    return kind, command


@pytest.mark.parametrize(
    "argv,kind,typed",
    [
        ([], "session", ""),
        (["hello"], "session", " hello"),
        (["--resume", "abc"], "session", " --resume abc"),
        (["-p", "hello"], "headless", " -p hello"),
        (
            ["--print", "hi", "--output-format", "json"],
            "headless",
            " --print hi --output-format json",
        ),
    ],
)
def test_default_flags_go_in_front_of_a_session_and_of_a_headless_run(
    claude_bin, capsys, argv, kind, typed
):
    _set_default_flags()
    assert _dry_run(capsys, argv) == (kind, f"{claude_bin} --effort ultracode{typed}")


def test_flags_you_type_come_after_the_defaults(claude_bin, capsys):
    _set_default_flags()
    assert _dry_run(capsys, ["--effort", "high", "hello"]) == (
        "session",
        f"{claude_bin} --effort ultracode --effort high hello",
    )
    assert _dry_run(capsys, ["--model", "sonnet", "-p", "hello"]) == (
        "headless",
        f"{claude_bin} --effort ultracode --model sonnet -p hello",
    )


@pytest.mark.parametrize(
    "argv,kind,shown",
    [
        (["mcp", "list"], "passthrough", "mcp list"),
        (["plugin", "list"], "passthrough", "plugin list"),
        (["--version"], "passthrough", "--version"),
        (["doctor"], "passthrough", "doctor"),
        (["update", "--claude-only"], "passthrough", "update"),  # Claude Code's own updater
        (["agents"], "agents", "agents"),
        (
            ["agents", "--dangerously-skip-permissions"],
            "agents",
            "agents --dangerously-skip-permissions",
        ),
        (["--bg", "do it"], "daemon", "--bg do it"),
    ],
)
def test_default_flags_are_not_added_to_passthrough_agents_or_background_launches(
    claude_bin, capsys, argv, kind, shown
):
    _set_default_flags()
    assert _dry_run(capsys, argv) == (kind, f"{claude_bin} {shown}")


def test_update_and_ctl_do_not_start_claude_so_the_default_flags_never_apply(update_world, capsys):
    _set_default_flags()
    assert _main(["update", "--check"]) == 5
    assert update_world.updates == [(["--check"], "claude-hr update")]
    assert update_world.started == []
    assert _main(["ctl", "config", "get", "claude.default_flags"]) == 0
    assert (
        '"--effort"' in capsys.readouterr().out
    )  # the flags were set, and still nothing was started
    assert update_world.started == []


def test_a_claude_started_from_inside_a_session_is_passed_through_without_the_flags(
    launch_recorder, monkeypatch
):
    """Hooks and plugin commands run `claude` inside a claude-hr session: the outer launch already added the flags."""
    _set_default_flags()
    monkeypatch.setenv("CLAUDE_HR_SESSION", "1")
    assert _main(["-p", "hello"]) == 7
    assert launch_recorder.started == [[str(launch_recorder.claude), "-p", "hello"]]


def test_without_the_key_nothing_is_added(claude_bin, capsys):
    from claude_hr import config

    assert config.load(with_user=False).get("claude.default_flags") == []  # the packaged default
    assert _dry_run(capsys, ["hello"]) == ("session", f"{claude_bin} hello")
    assert _dry_run(capsys, ["-p", "hello"]) == ("headless", f"{claude_bin} -p hello")
    _set_default_flags("[]")  # set to the empty list: the same
    assert _dry_run(capsys, ["hello"]) == ("session", f"{claude_bin} hello")


def test_a_default_flags_value_that_is_not_a_list_is_ignored_with_a_warning(claude_bin, capsys):
    """Windows PowerShell 5.1 turns '["--effort","ultracode"]' into the text [--effort,ultracode]: claude must still start,
    and not with one flag per character."""
    from claude_hr import config

    _set_default_flags("[--effort,ultracode]")
    assert isinstance(
        config.load().get("claude.default_flags"), str
    )  # the premise: a text, not a list
    assert launcher.main(["--hr-dry-run", "hello"]) == 0
    err = capsys.readouterr().err
    assert "ignoring claude.default_flags" in err
    assert [ln.split("command: ", 1)[1] for ln in err.splitlines() if "command: " in ln] == [
        f"{claude_bin} hello"
    ]


@pytest.mark.parametrize("argv", [["hello"], ["-p", "hello"]])
def test_default_flags_reach_the_program_that_is_really_started(claude_bin, monkeypatch, argv):
    _set_default_flags()
    rc, spawned = _launch_and_record(monkeypatch, argv)
    assert rc == 126  # the recorder refuses the spawn
    assert spawned == [[str(claude_bin), "--effort", "ultracode", *argv]]


@pytest.mark.parametrize("raw", ["['--effort','ultracode']", '["--effort","ultracode"]'])
def test_the_spellings_in_the_docs_store_a_list_of_two_flags(sandbox, raw):
    """The TOML spelling is the one that survives every shell (Windows PowerShell 5.1 strips the double quotes of the JSON one)."""
    from claude_hr import config

    _set_default_flags(raw)
    assert config.load().get("claude.default_flags") == ["--effort", "ultracode"]
