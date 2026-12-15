"""Linux lingering (schedule.ensure_linger, doctor `linger`) and the doctor line for plain `claude` outside claude-hr.

No test starts a real loginctl: every call goes through a fake runner or a monkeypatched procutil.run. The platform is
monkeypatched, so the tests behave the same on Windows, Linux and macOS."""

import os
import subprocess
import sys
import types

import pytest

from claude_hr import config, doctor, paths, procutil, schedule


def cp(cmd, rc=0, out="", err=""):
    return subprocess.CompletedProcess(cmd, rc, out, err)


class Loginctl:
    """A fake runner: records every call, answers show-user from `linger`, enable-linger by `enable_rc`."""

    def __init__(self, linger="no", show_rc=0, enable_rc=0):
        self.linger, self.show_rc, self.enable_rc = linger, show_rc, enable_rc
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd, **kw):
        self.calls.append((list(cmd), kw))
        if "show-user" in cmd:
            return cp(cmd, self.show_rc, self.linger + "\n" if self.show_rc == 0 else "")
        return cp(cmd, self.enable_rc, "", "Access denied" if self.enable_rc else "")

    @property
    def verbs(self):
        return [c[2] for c, _ in self.calls]


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(paths, "IS_LINUX", True)
    monkeypatch.setattr(paths, "IS_WINDOWS", False)
    monkeypatch.setattr(paths, "IS_MAC", False)
    monkeypatch.setattr(schedule, "login_name", lambda: "alice")


# ---- the user name ------------------------------------------------------------------------------------------------
def _fake_pwd(monkeypatch, name):
    mod = types.SimpleNamespace(getpwuid=lambda uid: types.SimpleNamespace(pw_name=name))
    monkeypatch.setitem(sys.modules, "pwd", mod)
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)


@pytest.mark.parametrize("name", ["alice", "a.b-c_1", "_svc", "x" * 32])
def test_login_name_accepts_plain_names(monkeypatch, name):
    _fake_pwd(monkeypatch, name)
    assert schedule.login_name() == name


@pytest.mark.parametrize(
    "name", ["", "-rf", "--version", "a b", "a;b", "a$(b)", "a\nb", "x" * 33, "tim/../x", "a`b`"]
)
def test_login_name_refuses_anything_else(monkeypatch, name):
    _fake_pwd(monkeypatch, name)
    assert schedule.login_name() is None


def test_login_name_ignores_the_environment_when_the_password_database_answers(monkeypatch):
    _fake_pwd(monkeypatch, "alice")
    monkeypatch.setenv("USER", "mallory")
    monkeypatch.setenv("LOGNAME", "mallory")
    assert schedule.login_name() == "alice"


# ---- linger_state -------------------------------------------------------------------------------------------------
def test_linger_state_asks_loginctl_without_a_shell_or_a_prompt(linux):
    run = Loginctl("yes")
    assert schedule.linger_state(run=run) == "yes"
    ((cmd, kw),) = run.calls
    assert cmd == [
        "loginctl",
        "--no-ask-password",
        "show-user",
        "alice",
        "--property=Linger",
        "--value",
    ]
    assert kw == {"timeout": 8, "input_text": ""}  # stdin is closed: nothing can be asked


@pytest.mark.parametrize("value", ["yes", "no"])
def test_linger_state_values(linux, value):
    assert schedule.linger_state(run=Loginctl(value)) == value


@pytest.mark.parametrize("value", ["", "maybe", "yes please", "Linger=yes\nLinger=no"])
def test_linger_state_odd_output_is_unknown(linux, value):
    assert schedule.linger_state(run=Loginctl(value)) is None


def test_linger_state_failures_are_unknown(linux):
    assert schedule.linger_state(run=Loginctl("no", show_rc=1)) is None  # non-zero
    assert schedule.linger_state(run=Loginctl("no", show_rc=127)) is None  # loginctl missing
    assert schedule.linger_state(run=Loginctl("no", show_rc=124)) is None  # timeout

    def boom(cmd, **kw):
        raise RuntimeError("anything")

    assert schedule.linger_state(run=boom) is None


def test_linger_state_is_unknown_off_linux_or_without_a_safe_name(monkeypatch):
    run = Loginctl("no")
    monkeypatch.setattr(paths, "IS_LINUX", False)
    monkeypatch.setattr(schedule, "login_name", lambda: "alice")
    assert schedule.linger_state(run=run) is None
    monkeypatch.setattr(paths, "IS_LINUX", True)
    monkeypatch.setattr(schedule, "login_name", lambda: None)
    assert schedule.linger_state(run=run) is None
    assert run.calls == []


# ---- ensure_linger ------------------------------------------------------------------------------------------------
def test_ensure_linger_turns_it_on_for_its_own_user(linux, headless):
    run = Loginctl("no")
    assert schedule.ensure_linger(run) == "linger: enabled"
    assert run.verbs == ["show-user", "enable-linger"]
    enable, kw = run.calls[1]
    assert enable == ["loginctl", "--no-ask-password", "enable-linger", "alice"]
    assert kw == {"timeout": 8, "input_text": ""}


def test_ensure_linger_refused_falls_back_to_the_hint(linux, headless):
    run = Loginctl("no", enable_rc=1)
    assert (
        schedule.ensure_linger(run)
        == "linger: still off, needs root once (run: loginctl enable-linger alice)"
    )
    assert run.verbs.count("enable-linger") == 1  # tried once, no retry, no sudo


def test_ensure_linger_leaves_it_alone_when_already_on(linux):
    run = Loginctl("yes")
    assert schedule.ensure_linger(run) == "linger: on"
    assert run.verbs == ["show-user"]


@pytest.mark.parametrize("var", ["DISPLAY", "WAYLAND_DISPLAY"])
def test_ensure_linger_leaves_a_desktop_alone(linux, headless, monkeypatch, var):
    """Linger is a system setting: setup changes it only on a machine nobody sits at, where the jobs would otherwise stop."""
    monkeypatch.setenv(var, ":0")
    run = Loginctl("no")
    assert schedule.ensure_linger(run) is None
    assert run.verbs == ["show-user"], "no enable-linger on a desktop"
    on = Loginctl("yes")
    assert schedule.ensure_linger(on) == "linger: on"


@pytest.mark.parametrize("show_rc", [1, 124, 127])
def test_ensure_linger_says_nothing_and_changes_nothing_when_unknown(linux, show_rc):
    run = Loginctl("no", show_rc=show_rc)
    assert schedule.ensure_linger(run) is None
    assert run.verbs == ["show-user"]


def test_ensure_linger_never_raises(linux, headless):
    def boom(cmd, **kw):
        raise OSError("gone")

    assert schedule.ensure_linger(boom) is None


def test_setup_reports_the_linger_outcome_in_its_messages(linux, headless, monkeypatch):
    """install() on a systemd machine: the timers are installed, then lingering; the old 'headless VM?' hint is gone."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        if cmd[0] == "loginctl":
            return Loginctl("no")(cmd, **kw)
        return cp(cmd)

    monkeypatch.setattr(procutil, "run", fake_run)
    monkeypatch.setattr(schedule, "_systemd_user_ok", lambda: True)
    msgs = schedule.install(config.load())
    assert msgs[-1] == "linger: enabled"
    assert not any("headless VM" in m for m in msgs)
    assert ["loginctl", "--no-ask-password", "enable-linger", "alice"] in calls
    assert all(c[0] in ("systemctl", "loginctl") for c in calls)  # nothing else, no sudo


def test_setup_does_not_fail_when_loginctl_is_missing(linux, monkeypatch):
    def fake_run(cmd, **kw):
        return cp(cmd, 127, "", "not found") if cmd[0] == "loginctl" else cp(cmd)

    monkeypatch.setattr(procutil, "run", fake_run)
    monkeypatch.setattr(schedule, "_systemd_user_ok", lambda: True)
    msgs = schedule.install(config.load())
    assert all(m.startswith("systemd timer ") and m.endswith(": ok") for m in msgs)


# ---- doctor: linger -----------------------------------------------------------------------------------------------
@pytest.fixture
def timers(sandbox):
    d = paths.home() / ".config" / "systemd" / "user"
    d.mkdir(parents=True)
    (d / "claude-hr-update.timer").write_text("[Timer]\n", encoding="utf-8")


@pytest.fixture
def headless(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)


def test_doctor_linger_off_on_a_headless_machine_is_a_warning_with_the_fix(linux, timers, headless):
    c = doctor._linger_check(run=Loginctl("no"))
    assert c.name == "linger" and c.status == "warn"
    assert c.fix == "run once as root: loginctl enable-linger alice"


@pytest.mark.parametrize("var", ["DISPLAY", "WAYLAND_DISPLAY"])
def test_doctor_linger_off_on_a_desktop_is_info(linux, timers, headless, monkeypatch, var):
    monkeypatch.setenv(var, ":0")
    c = doctor._linger_check(run=Loginctl("no"))
    assert (
        c.status == "info" and "loginctl enable-linger alice" in c.detail
    )  # INFO prints no fix line


def test_doctor_linger_on_is_ok(linux, timers, headless):
    assert doctor._linger_check(run=Loginctl("yes")).status == "ok"


def test_doctor_linger_is_silent_when_it_cannot_matter(linux, timers, headless, monkeypatch):
    assert doctor._linger_check(run=Loginctl("no", show_rc=127)) is None  # no loginctl
    assert doctor._linger_check(run=Loginctl("no", show_rc=124)) is None  # timeout
    monkeypatch.setattr(paths, "IS_LINUX", False)  # Windows / macOS
    run = Loginctl("no")
    assert doctor._linger_check(run=run) is None and run.calls == []


def test_doctor_linger_is_silent_without_systemd_timers(linux, sandbox, headless):
    run = Loginctl("no")
    assert doctor._linger_check(run=run) is None
    assert run.calls == []  # not even asked


def test_doctor_run_includes_the_linger_line(sandbox, fake_claude, monkeypatch):
    monkeypatch.setattr(
        doctor, "_linger_check", lambda: doctor.Check("linger", doctor.WARN, "off", "fix it")
    )
    got = {c.name: c for c in doctor.run(config.load(), sandbox)}
    assert got["linger"].fix == "fix it"


# ---- doctor: plain claude -----------------------------------------------------------------------------------------
def _exe(folder, text):
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / ("claude.exe" if paths.IS_WINDOWS else "claude")
    f.write_text(text, encoding="utf-8")
    f.chmod(0o755)
    return f


def test_plain_claude_on_path_is_an_info_line(sandbox, tmp_path, monkeypatch):
    real = _exe(tmp_path / "realbin", "x" * 4000)  # a big file: the real Claude Code, not a shim
    monkeypatch.setenv("PATH", str(real.parent))
    c = doctor._plain_claude_check()
    assert c.name == "plain claude" and c.status == "info"
    assert "plain claude does not go through claude-hr" in c.detail
    assert "start claude-hr" in c.detail and "claude-hr-ctl shim install" in c.detail


def test_plain_claude_is_silent_when_the_shim_comes_first(sandbox, tmp_path, monkeypatch):
    shim = _exe(paths.bin_dir(), '#!/bin/sh\nexec "/x/claude-hr" --hr-shim "$@"\n')
    real = _exe(tmp_path / "realbin", "x" * 4000)
    monkeypatch.setenv("PATH", os.pathsep.join([str(shim.parent), str(real.parent)]))
    assert doctor._plain_claude_check() is None
    monkeypatch.setenv("PATH", os.pathsep.join([str(real.parent), str(shim.parent)]))
    assert doctor._plain_claude_check().status == "info"  # the real one wins: plain claude bypasses


def test_plain_claude_is_silent_without_a_claude_on_path(sandbox, tmp_path, monkeypatch):
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert doctor._plain_claude_check() is None


def test_doctor_run_includes_the_plain_claude_line(sandbox, fake_claude, tmp_path, monkeypatch):
    real = _exe(tmp_path / "realbin", "x" * 4000)
    monkeypatch.setenv("PATH", os.pathsep.join([str(real.parent), os.environ.get("PATH", "")]))
    got = {c.name: c for c in doctor.run(config.load(), sandbox)}
    assert got["plain claude"].status == "info"


def test_a_refused_linger_does_not_make_setup_fail(linux, headless, monkeypatch):
    """schedule messages go through ctl._schedule_line, which counts "FAILED" and "could not" as errors: a refusal by loginctl is
    advice, and setup (and install.sh behind it, under set -e) must still succeed."""
    from claude_hr import ctl

    def fake_run(cmd, **kw):
        if cmd[0] == "loginctl":
            return Loginctl("no", enable_rc=1)(cmd, **kw)
        return cp(cmd)

    monkeypatch.setattr(procutil, "run", fake_run)
    monkeypatch.setattr(schedule, "_systemd_user_ok", lambda: True)
    msgs = schedule.install(config.load())
    assert any(m.startswith("linger: still off") for m in msgs), msgs
    assert not any(ctl._schedule_line(m)[1] for m in msgs), msgs


def test_doctor_linger_survives_an_unreadable_timer_folder(linux, timers, headless, monkeypatch):
    """pathlib.is_file re-raises EACCES on Python 3.11/3.12: doctor must not print a traceback for an optional line."""

    def boom():
        raise PermissionError(13, "denied")

    monkeypatch.setattr(schedule, "timers_installed", boom)
    assert doctor._linger_check(run=Loginctl("no")) is None
