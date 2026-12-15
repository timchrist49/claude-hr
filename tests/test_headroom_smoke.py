"""The Headroom upgrade smoke test: the rule for a lossless proxy, the reason a failure carries, and what the upgrade and
its rollback say about it. No process is started and no network is touched: the proxy, uv and /v1/compress are stand-ins."""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request

import pytest

from claude_hr import config, ctl, paths, updater
from claude_hr.headroom import Headroom, Health, one_line

NEW, OLD = "0.44.0", "0.43.1"
FOREIGN = "C:\\Users\\somebody\\AppData\\Roaming\\uv\\tools\\headroom-ai\\Lib\\site-packages\\x.py"


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    """The machine's own switches must not decide a test, and no run may ask the machine's real claude or its processes
    (the guard of an upgrade does: the same stand-ins as tests/test_updater.py)."""
    from claude_hr import launcher

    monkeypatch.delenv("HEADROOM_LOSSLESS", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(updater.sysinfo, "process_table", lambda: {})
    monkeypatch.setattr(
        launcher,
        "_daemon_status",
        lambda claude: {"running": False, "pid": 0, "starter_pid": 0, "workers": 0},
    )


class _Resp:
    def __init__(self, status=200, body=None):
        self.status = status
        self._body = body if isinstance(body, bytes | str) else json.dumps(body)

    def read(self):
        return self._body if isinstance(self._body, bytes) else self._body.encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Proxy:
    """A stand-in for the proxy: what /health says (`version`, or a Health to hand back as it is) and how /v1/compress
    answers (`answer`: a response, or an exception to raise)."""

    def __init__(self, version=NEW, answer=None, health=None):
        self.version = version
        self.answer = _Resp(200, {"tokens_saved": 0}) if answer is None else answer
        self.health = health  # a Health that ensure() returns instead of a healthy proxy
        self.posted = []

    def ensure(self, hr, wait_s=0.0, announce=None):
        return self.health or Health(True, "healthy", self.version)

    def opener(self, *handlers):
        proxy = self

        class _Opener:
            def open(self, req, timeout=None):
                proxy.posted.append((req.full_url, json.loads(req.data)))
                if isinstance(proxy.answer, Exception):
                    raise proxy.answer
                return proxy.answer

        return _Opener()


def world(monkeypatch, proxy=None, installed=NEW, lossless=False):
    """An Updater whose Headroom is the stand-in `proxy`; `installed` is what `headroom --version` says."""
    proxy = proxy or Proxy()
    if lossless:
        monkeypatch.setenv("CLAUDE_HR_HEADROOM__EXTRA_PROXY_ARGS", '["--lossless"]')
    monkeypatch.setattr(Headroom, "version", lambda self: installed)
    monkeypatch.setattr(
        Headroom, "ensure", lambda self, wait_s=0.0, announce=None: proxy.ensure(self, wait_s)
    )
    monkeypatch.setattr(urllib.request, "build_opener", proxy.opener)
    return updater.Updater(config.load()), proxy


def saved(n):
    return _Resp(200, {"tokens_saved": n})


# ---- which rule applies: the arguments and environment the proxy is started with --------------------------------------
def hr():
    return Headroom(config.load())


def test_a_proxy_started_with_the_lossless_flag_is_lossless(monkeypatch):
    assert not hr().is_lossless()
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__EXTRA_PROXY_ARGS", '["--lossless"]')
    assert (
        hr().is_lossless() and "--lossless" in hr().proxy_args()
    )  # what start() passes to the proxy


def test_other_extra_arguments_do_not_make_it_lossless(monkeypatch):
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__EXTRA_PROXY_ARGS", '["--log-level", "debug"]')
    assert not hr().is_lossless()


@pytest.mark.parametrize(
    ("value", "lossless"),
    [
        ("1", True),
        ("true", True),
        ("YES", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("", False),
    ],
)
def test_the_lossless_environment_variable_is_read_like_the_proxy_reads_it(
    monkeypatch, value, lossless
):
    monkeypatch.setenv("HEADROOM_LOSSLESS", value)
    assert hr().is_lossless() is lossless


@pytest.mark.parametrize(
    "messages",
    [[], [{"role": "user", "content": "x"}], "gone", {"0": "x"}],
)
def test_a_lossless_proxy_that_loses_a_message_does_not_pass(sandbox, monkeypatch, messages):
    """HTTP 200, the right version and tokens_saved 0 are what a healthy lossless proxy says; a body that no longer holds
    the conversation is not healthy."""
    answer = _Resp(200, {"tokens_saved": 0, "messages": messages})
    u, _ = world(monkeypatch, Proxy(answer=answer), lossless=True)
    smoke = u.smoke_headroom(wait_s=1, expect=NEW)
    assert not smoke and smoke.stage == "compress" and "messages" in smoke.reason


def test_a_lossless_proxy_that_hands_the_messages_back_passes(sandbox, monkeypatch):
    sent = []

    class Echo(Proxy):
        def opener(self, *handlers):
            class _Opener:
                def open(self, req, timeout=None):
                    body = json.loads(req.data)
                    sent.append(body)
                    answer = {"tokens_saved": 0, "tokens_before": 9, "tokens_after": 9}
                    return _Resp(200, {**answer, "messages": body["messages"]})

            return _Opener()

    u, _ = world(monkeypatch, Echo(), lossless=True)
    assert u.smoke_headroom(wait_s=1, expect=NEW)
    assert (
        len(sent[0]["messages"]) == updater.SMOKE_MESSAGES
    )  # the number the check holds the answer to


def test_the_message_count_is_not_asked_of_a_proxy_that_compresses(sandbox, monkeypatch):
    answer = _Resp(200, {"tokens_saved": 500, "messages": []})
    u, _ = world(monkeypatch, Proxy(answer=answer), lossless=False)
    assert u.smoke_headroom(wait_s=1, expect=NEW)


# ---- the exact failure that rolled every upgrade back ------------------------------------------------------------------
def test_a_lossless_proxy_that_returns_the_payload_unchanged_passes(sandbox, monkeypatch):
    """tokens_saved 0 (router:noop), HTTP 200, the right version: the old rule failed this, always."""
    u, proxy = world(monkeypatch, lossless=True)
    smoke = u.smoke_headroom(expect=NEW)
    assert smoke and smoke.ok and smoke.lossless
    assert smoke.stage == "compress" and "tokens_saved 0" in smoke.reason and NEW in smoke.reason
    assert [url for url, _ in proxy.posted] == ["http://127.0.0.1:8787/v1/compress"]


def test_the_lossless_environment_variable_selects_the_same_rule(sandbox, monkeypatch):
    monkeypatch.setenv("HEADROOM_LOSSLESS", "1")
    u, _ = world(monkeypatch)
    assert u.smoke_headroom(expect=NEW)


def test_a_lossless_proxy_of_the_wrong_version_still_fails(sandbox, monkeypatch):
    u, proxy = world(monkeypatch, Proxy(version=OLD), lossless=True)
    smoke = u.smoke_headroom(expect=NEW)
    assert not smoke and smoke.stage == "health" and smoke.lossless
    assert OLD in smoke.reason and NEW in smoke.reason
    assert proxy.posted == []  # nothing is trusted from a proxy that is not the release under test


def test_a_proxy_that_reports_no_version_fails_the_version_check(sandbox, monkeypatch):
    u, _ = world(monkeypatch, Proxy(version=""), lossless=True)
    smoke = u.smoke_headroom(expect=NEW)
    assert not smoke and smoke.stage == "health" and "no version" in smoke.reason


def test_a_lossless_test_with_no_version_to_check_against_fails(sandbox, monkeypatch):
    u, proxy = world(
        monkeypatch, installed=None, lossless=True
    )  # `headroom --version` is unreadable
    smoke = u.smoke_headroom()
    assert not smoke and smoke.stage == "version" and proxy.posted == []


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (_Resp(200, {"messages": []}), "no tokens_saved"),
        (_Resp(200, {"tokens_saved": None}), "no tokens_saved"),
        (_Resp(200, {"tokens_saved": True}), "no tokens_saved"),
        (_Resp(200, {"tokens_saved": "lots"}), "not a number"),
        (_Resp(200, {"tokens_saved": -5}), "is -5"),
        (_Resp(200, ["tokens_saved"]), "no tokens_saved"),
        (_Resp(200, "<html>nope</html>"), "not JSON"),
        (urllib.error.HTTPError("u", 500, "boom", {}, None), "HTTP 500"),
        (urllib.error.HTTPError("u", 400, "bad", {}, None), "HTTP 400"),
        (_Resp(204, {}), "HTTP 204"),
        (ConnectionRefusedError("connection refused"), "the compress call failed"),
        (TimeoutError("timed out"), "the compress call failed"),
    ],
)
def test_a_lossless_proxy_must_still_answer_with_a_well_formed_body(
    sandbox, monkeypatch, answer, why
):
    u, _ = world(monkeypatch, Proxy(answer=answer), lossless=True)
    smoke = u.smoke_headroom(expect=NEW)
    assert not smoke and smoke.stage == "compress" and smoke.lossless
    assert why in smoke.reason


# ---- the rule of a proxy that is not lossless is unchanged ------------------------------------------------------------
def test_a_proxy_that_is_not_lossless_must_save_tokens(sandbox, monkeypatch):
    u, _ = world(monkeypatch, Proxy(answer=saved(0)))
    smoke = u.smoke_headroom(expect=NEW)
    assert not smoke and smoke.stage == "compress" and not smoke.lossless
    assert "tokens_saved is 0" in smoke.reason and "lossless mode is not assumed" in smoke.reason


def test_a_proxy_that_is_not_lossless_passes_when_it_saves_tokens(sandbox, monkeypatch):
    u, _ = world(monkeypatch, Proxy(answer=saved(1234)))
    smoke = u.smoke_headroom(expect=NEW)
    assert smoke and not smoke.lossless and "tokens_saved 1234" in smoke.reason


def test_the_version_is_checked_when_the_proxy_is_not_lossless_too(sandbox, monkeypatch):
    u, _ = world(monkeypatch, Proxy(version=OLD, answer=saved(900)))
    smoke = u.smoke_headroom(expect=NEW)
    assert not smoke and smoke.stage == "health"


def test_without_a_version_given_the_installed_release_is_the_one_expected(sandbox, monkeypatch):
    u, _ = world(
        monkeypatch, Proxy(version=OLD, answer=saved(900)), installed=NEW
    )  # a stale proxy kept running
    smoke = u.smoke_headroom()
    assert not smoke and smoke.stage == "health" and NEW in smoke.reason
    u, _ = world(monkeypatch, Proxy(version=NEW, answer=saved(900)), installed=NEW)
    assert u.smoke_headroom()


def test_a_truth_test_of_the_result_is_the_old_boolean():
    assert updater.Smoke(True) and not updater.Smoke(False)
    assert (
        updater._smoke_of(True).ok and not updater._smoke_of(False).ok
    )  # a stand-in that returns a bool


# ---- the reason of each stage ----------------------------------------------------------------------------------------
def write_log(*lines):
    paths.ensure_dirs()
    with open(paths.logs_dir() / "headroom-proxy.log", "a", encoding="utf-8", newline="") as fh:
        for ln in lines:
            fh.write(ln + "\n")


def test_a_proxy_that_never_gets_ready_says_how_long_it_waited_and_what_it_logged(
    sandbox, monkeypatch
):
    write_log("an older start: this line was there before the test began")
    proxy = Proxy(health=Health(False, "starting"))
    u, _ = world(monkeypatch, proxy)

    def ensure(self, wait_s=0.0, announce=None):  # the start writes to the log while the test waits
        write_log(
            "2026-12-14 03:22:59,525 - headroom.proxy - INFO - preloading models",
            '\x1b[31mFile "C:\\Users\\somebody\\x.py", line 3\x1b[0m\x07',
            "retrying with token=abc123secret",
            "ModuleNotFoundError: torch",
        )
        return proxy.health

    monkeypatch.setattr(Headroom, "ensure", ensure)
    smoke = u.smoke_headroom(wait_s=150.0, expect=NEW)
    assert not smoke and smoke.stage == "start"
    text = smoke.text()
    assert "within 150 s" in text and "starting" in text
    assert "ModuleNotFoundError: torch" in text  # the last lines: the reason is at the end of a log
    assert "token=<redacted>" in text
    assert (
        "an older start" not in text and "preloading" not in text
    )  # not the older lines, not more than 3
    assert "\n" not in text and "\x1b" not in text and "\x07" not in text
    assert "abc123secret" not in text and "somebody" not in text and "AppData" not in text
    assert len(text) <= updater.SMOKE_REASON_MAX


def test_a_start_that_wrote_nothing_new_does_not_blame_the_old_log(sandbox, monkeypatch):
    write_log("2026-12-01 03:22:59 - an old failure that has nothing to do with this start")
    u, _ = world(monkeypatch, Proxy(health=Health(False, "down", detail="no listener")))
    smoke = u.smoke_headroom(wait_s=60, expect=NEW)
    assert smoke.stage == "start" and "within 60 s" in smoke.reason and "log:" not in smoke.reason


@pytest.mark.parametrize(
    ("health", "says"),
    [
        (
            Health(False, "crashed", detail="proxy exited with code 1 (see headroom-proxy.log)"),
            "exited with code 1",
        ),
        (Health(False, "port-busy", detail="port 8787 is held by another process"), "port 8787"),
        (Health(False, "not-installed", detail="headroom is not installed"), "not installed"),
    ],
)
def test_a_proxy_that_cannot_start_says_so_instead_of_naming_a_wait(
    sandbox, monkeypatch, health, says
):
    u, _ = world(monkeypatch, Proxy(health=health))
    smoke = u.smoke_headroom(wait_s=150, expect=NEW)
    assert smoke.stage == "start" and says in smoke.reason and "within" not in smoke.reason


def test_one_line_removes_what_must_not_reach_a_report(sandbox):
    mine = str(paths.hr_home() / "logs" / "headroom-proxy.log")
    raw = (
        f"\x1b[1mfailed\x1b[0m\r\nerror reading {FOREIGN} and /home/somebody/.cache/x and {mine}; "
        "fetching https://user:hunter2@example.org/simple/ with Bearer abcdef123456 "
        "api_key=sk-abcdefghijkl1234 password: hunter3 key sk-zzzzzzzzzzzz9999\x00"
    )
    line = one_line(raw, 400)
    assert "\n" not in line and "\r" not in line and "\x1b" not in line and "\x00" not in line
    for secret in (
        "somebody",
        "hunter2",
        "hunter3",
        "abcdef123456",
        "abcdefghijkl1234",
        "zzzzzzzzzzzz9999",
    ):
        assert secret not in line
    assert mine in line  # a path inside the claude-hr home is kept
    assert "https://example.org/simple/" in line  # the URL without its credentials


@pytest.mark.parametrize(
    "raw,secret",
    [
        ("Authorization: Bearer abc123opaque", "abc123opaque"),
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("authorization=Bearer abc123opaque trailing", "abc123opaque"),
        ("OPENAI_API_KEY=opaque0value", "opaque0value"),
        ("HEADROOM_TOKEN=opaque0value", "opaque0value"),
        ("AWS_SECRET_ACCESS_KEY=opaque0value", "opaque0value"),
        ("GET https://x.example/y?access_token=opaque0value HTTP/1.1", "opaque0value"),
        ('{"api_key": "opaque0value"}', "opaque0value"),
        ("{'password':'opaque0value'}", "opaque0value"),
        ("password: opaque0value", "opaque0value"),
        ("bearer opaque0value", "opaque0value"),
        ("client credential: opaque0value", "opaque0value"),
    ],
)
def test_one_line_hides_the_value_behind_a_secret_name_however_it_is_written(sandbox, raw, secret):
    line = one_line(raw, 400)
    assert secret not in line and "<redacted>" in line


def test_one_line_keeps_the_numbers_a_failure_report_needs(sandbox):
    raw = "the compress call answered HTTP 200 with tokens_saved=0 and tokens_before=120"
    assert one_line(raw, 400) == raw  # tokens_saved is a count, not a secret


def test_one_line_takes_time_in_step_with_the_text(sandbox):
    started = time.perf_counter()
    for raw in ("a" * 200_000, "token_" * 40_000, "x=" * 100_000, ("Authorization: " * 20_000)):
        one_line(raw, 160)
    assert time.perf_counter() - started < 10  # about a second on a slow machine


def test_one_line_is_bounded_and_keeps_the_end_when_asked(sandbox):
    text = "a" * 500 + " END"
    assert len(one_line(text, 100)) == 100 and one_line(text, 100).endswith("...")
    tail = one_line(text, 100, "tail")
    assert len(tail) == 100 and tail.startswith("...") and tail.endswith("END")
    assert one_line(None, 10) == "None" and one_line("", 10) == ""


def test_the_log_tail_never_raises(sandbox):
    assert hr().log_tail() == "" and hr().log_size() == 0  # no log yet
    write_log("one", "", "two", "three", "four")
    assert hr().log_tail() == "two / three / four"
    assert (
        hr().log_tail(since=10**6) == "two / three / four"
    )  # a log that was cut short: read it from its start


def test_the_log_tail_does_not_follow_a_link_to_another_file(sandbox, tmp_path):
    """The writer refuses a link in the log's place; the reader must not follow one to a key file either."""
    key = tmp_path / "id_key"
    key.write_text("-----BEGIN KEY-----\nSECRETKEYMATERIAL0123456789\n-----END KEY-----\n")
    log = hr().log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(key, log)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test create a symbolic link")
    assert hr().log_tail() == ""


def test_the_log_tail_does_not_read_what_is_not_a_plain_file(sandbox):
    """(a pipe would block the update; a directory stands in for 'not a plain file' on every system)"""
    log = hr().log_path()
    log.mkdir(parents=True)
    assert hr().log_tail() == ""


# ---- the upgrade and its rollback ------------------------------------------------------------------------------------
class Install:
    """Stands in for `uv tool install`: what is installed afterwards, and how it went (a result per version)."""

    def __init__(self, state, fail=None, noop=None):
        self.state, self.fail, self.noop, self.calls = state, fail or {}, noop or (), []

    def __call__(self, version=None):
        self.calls.append(version)
        if version in self.fail:
            return subprocess.CompletedProcess([], 1, "", self.fail[version])
        if version not in self.noop:
            self.state["v"] = version
        return subprocess.CompletedProcess([], 0, "", "Installed 1 executable: headroom")


def upgrade_world(monkeypatch, proxy_for, answer, lossless=True, fail=None, noop=None):
    """update_headroom() with the real smoke test against a stand-in proxy. `proxy_for(installed)` is the version the
    proxy that then starts reports."""
    state = {"v": OLD}
    monkeypatch.setattr(Headroom, "version", lambda self: state["v"])
    monkeypatch.setattr(Headroom, "health", lambda self, timeout=0.6: Health(False))
    monkeypatch.setattr(Headroom, "stop", lambda self: True)
    monkeypatch.setattr(
        Headroom, "latest_version", lambda self, timeout=15.0, cooldown_days=0.0: NEW
    )
    inst = Install(state, fail, noop)
    monkeypatch.setattr(
        Headroom,
        "install",
        lambda self, version=None, upgrade=True, exclude_newer=None: inst(version),
    )
    if lossless:
        monkeypatch.setenv("CLAUDE_HR_HEADROOM__EXTRA_PROXY_ARGS", '["--lossless"]')
    proxy = Proxy(answer=answer)

    def ensure(self, wait_s=0.0, announce=None):
        if wait_s == 0.0:  # the proxy that is started again after the upgrade
            return Health(True)
        proxy.version = proxy_for(state["v"])
        return proxy.ensure(self, wait_s)

    monkeypatch.setattr(Headroom, "ensure", ensure)
    monkeypatch.setattr(urllib.request, "build_opener", proxy.opener)
    return state, inst, proxy


def test_an_upgrade_of_a_lossless_proxy_is_kept(sandbox, monkeypatch):
    _, inst, _ = upgrade_world(monkeypatch, lambda v: v, _Resp(200, {"tokens_saved": 0}))
    res = updater.Updater(config.load()).update_headroom()
    assert res.action == "updated" and res.detail == "" and inst.calls == [NEW]


def test_a_failed_upgrade_says_why_and_a_verified_restore_adds_no_warning(sandbox, monkeypatch):
    # the new release's proxy answers as the OLD one: the version check fails; the restored one is the old one and passes
    state, inst, _ = upgrade_world(
        monkeypatch, lambda v: OLD, _Resp(200, {"tokens_saved": 0}), lossless=True
    )
    res = updater.Updater(config.load()).update_headroom()
    assert res.action == "rolled-back" and inst.calls == [NEW, OLD] and state["v"] == OLD
    assert res.detail == f"health: the proxy reports {OLD}, expected {NEW}"
    assert "could not be verified" not in res.detail and "WARNING" not in res.detail


def test_a_restore_whose_smoke_passes_is_not_called_unverified_even_when_nothing_is_compressed(
    sandbox, monkeypatch
):
    """The exact old failure: upgrade fails for a real reason, and the restored (known good) version is lossless and
    returns the payload unchanged."""
    answers = {
        NEW: urllib.error.HTTPError("u", 500, "boom", {}, None),
        OLD: _Resp(200, {"tokens_saved": 0}),
    }
    state, inst, proxy = upgrade_world(monkeypatch, lambda v: v, None, lossless=True)
    monkeypatch.setattr(
        proxy,
        "ensure",
        lambda hr, wait_s=0.0, announce=None: (
            setattr(proxy, "answer", answers[state["v"]]) or Health(True, "healthy", state["v"])
        ),
    )
    res = updater.Updater(config.load()).update_headroom()
    assert res.action == "rolled-back" and inst.calls == [NEW, OLD]
    assert res.detail == "compress: the compress call answered HTTP 500"


def test_a_restore_that_cannot_be_verified_says_what_failed(sandbox, monkeypatch):
    state, inst, _ = upgrade_world(monkeypatch, lambda v: v, _Resp(200, {"tokens_saved": 0}))
    monkeypatch.setattr(
        Headroom,
        "ensure",
        lambda self, wait_s=0.0, announce=None: (
            Health(True) if wait_s == 0.0 else Health(False, "starting")
        ),
    )
    res = updater.Updater(config.load()).update_headroom()
    assert res.action == "rolled-back" and inst.calls == [NEW, OLD]
    assert res.detail == (
        "start: proxy not ready within 150 s (starting)"
        " | WARNING: rollback could not be verified (start: proxy not ready within 150 s (starting)),"
        " run `claude-hr-ctl headroom bench`"
    )
    assert "\n" not in res.detail and len(res.detail) <= 320


def test_a_failed_install_keeps_the_end_of_uvs_message_without_a_path(sandbox, monkeypatch):
    uv = (
        "x " * 400
        + f"error: failed to build wheel in {FOREIGN}: No matching distribution for torch"
    )
    state, inst, _ = upgrade_world(
        monkeypatch, lambda v: v, _Resp(200, {"tokens_saved": 0}), fail={NEW: uv}
    )
    res = updater.Updater(config.load()).update_headroom()
    assert res.action == "rolled-back" and inst.calls == [NEW, OLD]
    assert (
        res.detail.startswith("install: uv exited 1: ...")
        and "No matching distribution for torch" in res.detail
    )
    assert "somebody" not in res.detail and "AppData" not in res.detail and len(res.detail) <= 320


def test_an_install_that_leaves_the_wrong_release_is_a_version_failure(sandbox, monkeypatch):
    state, inst, _ = upgrade_world(
        monkeypatch, lambda v: v, _Resp(200, {"tokens_saved": 0}), noop={NEW}
    )
    res = updater.Updater(config.load()).update_headroom()
    assert res.action == "rolled-back"
    assert res.detail == f"version: installed {OLD}, wanted {NEW}"


def test_a_first_install_that_fails_is_a_failure_with_its_reason(sandbox, monkeypatch):
    state, inst, _ = upgrade_world(
        monkeypatch, lambda v: v, _Resp(200, {"tokens_saved": 0}), fail={NEW: "no network"}
    )
    state["v"] = None  # nothing installed before
    res = updater.Updater(config.load()).update_headroom()
    assert res.action == "failed" and res.detail == "install: uv exited 1: no network"
    assert inst.calls == [NEW]  # no earlier release to put back


def test_the_reason_reaches_update_jsonl(sandbox, monkeypatch):
    upgrade_world(monkeypatch, lambda v: OLD, _Resp(200, {"tokens_saved": 0}))
    u = updater.Updater(config.load(), record=True)
    u._step(updater.Report(), "headroom")
    rows = [
        json.loads(ln)
        for ln in (paths.logs_dir() / "update.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    row = next(r for r in rows if r["component"] == "headroom")
    assert row["action"] == "rolled-back"
    assert row["detail"] == f"health: the proxy reports {OLD}, expected {NEW}"
    assert "\n" not in row["detail"]


# ---- `claude-hr-ctl headroom bench` ----------------------------------------------------------------------------------
def test_bench_prints_the_stage_the_reason_and_the_rule_for_a_lossless_proxy(
    sandbox, monkeypatch, capsys
):
    world(monkeypatch, lossless=True)
    assert ctl.main(["headroom", "bench"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "compression smoke test: PASS"
    assert "  stage: compress" in out and "tokens_saved 0" in out
    assert "rule: lossless" in out and "no tokens need to be saved" in out


def test_bench_prints_why_it_failed_and_that_savings_were_required(sandbox, monkeypatch, capsys):
    world(monkeypatch, Proxy(answer=saved(0)))
    assert ctl.main(["headroom", "bench"]) == 1
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "compression smoke test: FAIL"
    assert "  stage: compress" in out and "tokens_saved is 0" in out
    assert "rule: not lossless" in out and "tokens_saved > 0" in out


def test_bench_reports_a_proxy_that_is_not_ready_without_a_traceback(sandbox, monkeypatch, capsys):
    world(monkeypatch, Proxy(health=Health(False, "down")))
    assert ctl.main(["headroom", "bench", "--wait", "5"]) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "  stage: start" in out and "within 5 s" in out


def test_bench_survives_a_smoke_test_that_raises(sandbox, monkeypatch, capsys):
    def boom(self, wait_s=150.0, expect=""):
        raise OSError("spawn failed")

    monkeypatch.setattr(updater.Updater, "smoke_headroom", boom)
    assert ctl.main(["headroom", "bench"]) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "OSError: spawn failed" in out and "Traceback" not in out
