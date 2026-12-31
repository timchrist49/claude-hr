import json
import subprocess
from pathlib import Path

import pytest

from claude_hr import claude_setup, config, paths
from claude_hr.headroom import Headroom


class FakeClaude:
    """Stands in for the `claude` CLI: records calls and keeps a tiny plugin/MCP registry."""

    def __init__(self, installed=None, marketplaces=None):
        self.calls = []
        self.installed = installed or []
        self.marketplaces = marketplaces or []
        self.timeouts = {}
        self.inputs = {}
        self.install_rc = {}  # plugin spec -> exit code of `plugin install` (default 0)

    def __call__(self, setup, *args, timeout=120, input_text=None):
        self.calls.append(args)
        self.timeouts[args] = timeout
        self.inputs[args] = input_text
        out = ""
        if args[:3] == ("plugin", "list", "--json"):
            out = json.dumps(self.installed)
        elif args[:4] == ("plugin", "marketplace", "list", "--json"):
            out = json.dumps([{"name": n} for n in self.marketplaces])
        rc = 0
        if args[:2] == ("plugin", "install"):
            rc = self.install_rc.get(args[2], 0)
            if rc:
                return subprocess.CompletedProcess(
                    args, rc, "", "confirm the marketplace command (needs a terminal)"
                )
        return subprocess.CompletedProcess(args, rc, out, "")


@pytest.fixture
def setup(sandbox, monkeypatch):
    cfg = config.load()
    fake = FakeClaude()
    s = claude_setup.ClaudeSetup(cfg, Headroom(cfg), Path("/fake/claude"))
    monkeypatch.setattr(
        claude_setup.ClaudeSetup,
        "_claude",
        lambda self, *a, timeout=120, input_text=None: fake(
            self, *a, timeout=timeout, input_text=input_text
        ),
    )
    s.fake = fake
    return s


def test_claude_md_block_is_created_updated_and_removed(setup, sandbox):
    md = paths.claude_user_md()
    md.write_text("# My own notes\n- keep this\n", encoding="utf-8")
    st = setup.sync_claude_md()
    assert st.changed
    text = md.read_text(encoding="utf-8")
    assert "- keep this" in text
    assert "@claude-hr/baseline.md" in text
    assert (
        (paths.claude_home() / "claude-hr" / "baseline.md")
        .read_text(encoding="utf-8")
        .startswith("# claude-hr baseline")
    )
    assert not setup.sync_claude_md().changed  # idempotent
    # user edits around the block survive a re-sync
    md.write_text(md.read_text(encoding="utf-8") + "\n- added later\n", encoding="utf-8")
    setup.sync_claude_md()
    assert "- added later" in md.read_text(encoding="utf-8")
    setup.remove_claude_md()
    after = md.read_text(encoding="utf-8")
    assert "CLAUDE-HR:BEGIN" not in after
    assert "- keep this" in after
    assert not (paths.claude_home() / "claude-hr").exists()


def test_settings_apply_is_idempotent_and_reversible(setup, sandbox):
    target = paths.claude_settings()
    target.write_text(
        json.dumps({"model": "opusplan", "env": {"MINE": "1"}, "autoUpdatesChannel": "latest"}),
        encoding="utf-8",
    )
    first = setup.apply_settings()
    assert first.changed
    doc = json.loads(target.read_text(encoding="utf-8"))
    assert doc["model"] == "opusplan"  # never touched
    assert (
        doc["autoUpdatesChannel"] == "latest"
    )  # the user's own choice: the baseline follows it (claude.channel = "auto") and never replaces it
    assert doc["env"]["MINE"] == "1"
    assert doc["env"]["DISABLE_AUTOUPDATER"] == "1"
    assert "ANTHROPIC_BASE_URL" not in doc["env"]  # routing is per launch, never global
    assert not setup.apply_settings().changed
    setup.revert_settings()
    back = json.loads(target.read_text(encoding="utf-8"))
    assert back == {"model": "opusplan", "env": {"MINE": "1"}, "autoUpdatesChannel": "latest"}
    assert list((paths.backups_dir() / "settings").glob("settings.json.*.bak"))


def test_corrupt_settings_are_never_overwritten(setup, sandbox):
    paths.claude_settings().write_text("{ not json", encoding="utf-8")
    st = setup.apply_settings()
    assert not st.ok
    assert paths.claude_settings().read_text(encoding="utf-8") == "{ not json"


def test_baseline_has_no_quality_or_routing_overrides(sandbox):
    from claude_hr import baseline

    doc, _ = baseline.build(config.load(), "claude-hr-ctl statusline")
    flat = json.dumps(doc)
    for forbidden in (
        "ANTHROPIC_BASE_URL",
        "MAX_THINKING_TOKENS",
        '"model"',
        "effortLevel",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
    ):
        assert forbidden not in flat
    assert (
        "disableBypassPermissionsMode" not in flat
    )  # --dangerously-skip-permissions stays usable by default


def test_a_flagged_message_switches_models_without_asking_unless_the_person_chose_to_be_asked(
    setup, sandbox
):
    target = paths.claude_settings()
    assert setup.apply_settings().ok
    assert json.loads(target.read_text(encoding="utf-8"))["switchModelsOnFlag"] is True
    setup.revert_settings()
    assert "switchModelsOnFlag" not in json.loads(target.read_text(encoding="utf-8") or "{}")

    target.write_text(
        '{"switchModelsOnFlag": false}', encoding="utf-8"
    )  # "Ask each time" in /config
    assert setup.apply_settings().ok
    assert json.loads(target.read_text(encoding="utf-8"))["switchModelsOnFlag"] is False


def test_strict_profile_adds_hardening(sandbox, monkeypatch):
    from claude_hr import baseline

    monkeypatch.setenv("CLAUDE_HR_SECURITY__PROFILE", "strict")
    monkeypatch.setenv("CLAUDE_HR_CLAUDE__PRIVACY", "strict")
    doc, _ = baseline.build(config.load())
    assert doc["permissions"]["disableBypassPermissionsMode"] == "disable"
    assert doc["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    assert doc["env"]["DISABLE_TELEMETRY"] == "1"


ALL_PLUGINS = [
    "hr-core@claude-hr",
    "hr-gates@claude-hr",
    "claude-md-management@claude-plugins-official",
    "security-guidance@claude-plugins-official",
    "context7@claude-plugins-official",
    "headroom-snip@headroom-marketplace",
    "hr-engineering@claude-hr",
    "hr-return@claude-hr",
    "ponytail@claude-hr",
]
ALL_MARKETPLACES = ["claude-hr", "claude-plugins-official", "headroom-marketplace"]
# headroom-snip is opt-in (headroom.install_plugins)
DEFAULT_PLUGINS = [p for p in ALL_PLUGINS if not p.startswith("headroom-snip@")]


def test_one_plugin_list_holds_the_eight_ids_and_there_are_no_profiles(setup):
    plan = setup.plugin_plan()
    assert "profiles" not in plan
    assert plan["plugins"] == ALL_PLUGINS
    assert setup.wanted_plugins(plan) == ALL_PLUGINS
    for spec in ALL_PLUGINS:
        assert spec.split("@")[1] in plan["marketplaces"], spec
    assert not hasattr(setup, "profile_plugins")
    # the extras of the old profiles are no longer installable by claude-hr
    for gone in (
        "superpowers",
        "feature-dev",
        "claude-security",
        "skill-creator",
        "code-simplifier",
    ):
        assert not [s for s in setup.effective_plugins(plan) if s.startswith(gone + "@")], gone
    assert "code-simplifier@claude-plugins-official" in plan["redundant"]
    # Everything Claude Code was reviewed and rejected (docs/ADDONS.md): an install under either name is flagged
    assert {"ecc@ecc", "everything-claude-code@everything-claude-code"} <= set(plan["redundant"])


def test_plugin_sync_skips_same_name_from_any_marketplace(setup):
    setup.fake.installed = [
        {"id": "superpowers@anthropic-plugin-directory", "scope": "user", "enabled": True}
    ]
    setup.fake.marketplaces = ALL_MARKETPLACES
    setup.sync_plugins()
    installs = [c for c in setup.fake.calls if c[:2] == ("plugin", "install")]
    assert all("superpowers" not in c[2] for c in installs)  # no duplicate skills
    assert any("claude-md-management" in c[2] for c in installs)

    setup.fake.installed = [
        {"id": "context7@some-other-marketplace", "scope": "user", "enabled": True}
    ]
    setup.fake.calls.clear()
    setup.sync_plugins()
    assert not [
        c for c in setup.fake.calls if c[:2] == ("plugin", "install") and "context7" in c[2]
    ]


def test_plugin_sync_never_prunes_without_flag(setup):
    setup.fake.installed = [{"id": "vercel@x", "scope": "user", "enabled": True}]
    setup.fake.marketplaces = ALL_MARKETPLACES
    setup.sync_plugins()
    assert not [c for c in setup.fake.calls if c[:2] == ("plugin", "uninstall")]
    setup.sync_plugins(prune=True)
    assert [c for c in setup.fake.calls if c[:2] == ("plugin", "uninstall")]


def test_headroom_marketplace_is_gated_by_config(setup, monkeypatch):
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__INSTALL_PLUGINS", "false")
    setup.cfg = config.load()
    setup.fake.marketplaces = ["claude-hr", "claude-plugins-official"]
    setup.sync_plugins()
    adds = [c for c in setup.fake.calls if c[:3] == ("plugin", "marketplace", "add")]
    assert not any("headroomlabs-ai" in c[-1] for c in adds)
    assert not any(
        "headroom-snip" in c[2] for c in setup.fake.calls if c[:2] == ("plugin", "install")
    )


def test_dry_run_changes_nothing(setup, sandbox):
    setup.dry = True
    setup.apply_settings()
    setup.sync_claude_md()
    assert not paths.claude_settings().exists()
    assert not paths.claude_user_md().exists()


def test_baseline_lean_defaults_for_the_dev_workflow(sandbox):
    from claude_hr import baseline

    doc, _ = baseline.build(config.load())
    # the one hidden recurring spend of the standard profile is off; the plugin's other layers are untouched
    assert doc["env"]["ENABLE_STOP_REVIEW"] == "0"
    assert "CLAUDE_HR_GIT_GUARD" not in doc["env"]
    ask = doc["permissions"]["ask"]
    assert "Edit(**/.claude/hr-verify.toml)" in ask and "Write(**/.claude/settings.json)" in ask
    assert (
        "Bash(claude-hr-ctl verify trust*)" in ask
    )  # only the user decides which commands run unattended
    assert (
        "Bash(claude-hr-ctl verify enable*)" in ask and "Bash(claude-hr ctl verify enable*)" in ask
    )
    for verb in (
        "lesson promote", "lesson share", "tidy apply", "review record", "pilot apply", "pilot rollback",
        "check record",
    ):  # fmt: skip
        # the engineering workflow: what a person approves is not approved by a broad allow rule
        assert (
            f"Bash(claude-hr-ctl eng {verb}*)" in ask and f"Bash(claude-hr ctl eng {verb}*)" in ask
        )
    # migrate pushes private notes to GitHub / writes into ~/.claude: a person confirms, not a broad allow rule
    for verb in ("export", "import"):
        assert (
            f"Bash(claude-hr-ctl migrate {verb}*)" in ask
            and f"Bash(claude-hr ctl migrate {verb}*)" in ask
        )
    deny = doc["permissions"]["deny"]  # the trust record and gate counters are not Claude's to edit
    assert "Edit(~/.claude-hr/state/**)" in deny and "Write(~/.claude-hr/state/**)" in deny
    assert "Read(~/.ssh/**)" in deny  # next to, not instead of, the secret-read rules
    allow = doc["permissions"]["allow"]
    assert "Bash(gh pr view *)" in allow and not [
        a for a in allow if "create" in a or "merge" in a or "edit" in a
    ]
    assert "Bash(git push *)" not in allow  # nothing that writes is pre-approved


def test_baseline_stop_review_can_be_restored_and_gates_protection_dropped(sandbox, monkeypatch):
    from claude_hr import baseline

    monkeypatch.setenv("CLAUDE_HR_SECURITY__STOP_REVIEW", "plugin-default")
    monkeypatch.setenv("CLAUDE_HR_GATES__PROTECT_CONFIG", "false")
    monkeypatch.setenv("CLAUDE_HR_GITHUB__READONLY_ALLOW", "false")
    doc, _ = baseline.build(config.load())
    assert "ENABLE_STOP_REVIEW" not in doc["env"]
    assert "ask" not in doc["permissions"] and "allow" not in doc["permissions"]
    assert not [r for r in doc["permissions"]["deny"] if ".claude-hr" in r]


def test_strict_profile_refuses_risky_git_instead_of_asking(sandbox, monkeypatch):
    from claude_hr import baseline

    monkeypatch.setenv("CLAUDE_HR_SECURITY__PROFILE", "strict")
    doc, _ = baseline.build(config.load())
    assert doc["env"]["CLAUDE_HR_GIT_GUARD"] == "deny"


def test_plugin_sync_installs_the_whole_list_including_the_engineering_workflow_and_ponytail(setup):
    setup.fake.marketplaces = ALL_MARKETPLACES
    step = setup.sync_plugins()
    assert step.ok
    installs = [c[2] for c in setup.fake.calls if c[:2] == ("plugin", "install")]
    assert installs == DEFAULT_PLUGINS
    assert all(
        "-y" in c for c in setup.fake.calls if c[:2] == ("plugin", "install")
    )  # attended: as before
    wanted = setup.effective_plugins(setup.plugin_plan())  # what doctor compares with
    assert "ponytail@claude-hr" in wanted and "hr-engineering@claude-hr" in wanted


def test_ponytail_stays_pinned_at_the_last_version_before_the_band_mod():
    """v5.3.0 and later ship an in-process mod that runs unsandboxed: no re-pin without deciding that risk (docs/ADDONS.md)."""
    root = Path(__file__).resolve().parents[1]
    market = json.loads((root / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    entry = next(p for p in market["plugins"] if p["name"] == "ponytail")
    assert entry["source"]["sha"].startswith("84740e3")
    addons = (root / "docs" / "ADDONS.md").read_text(encoding="utf-8")
    row = next(line for line in addons.splitlines() if line.startswith("| **Ponytail**"))
    for needle in (
        "84740e3",
        "v5.2.0",
        "band",
        "not sandboxed",
        "PreToolUse",
        "~/.config/ponytail",
        "allowManagedModsOnly",
        "+700 per subagent start",
        "80 paired tasks",
        "14 of 24 against 24 of 24",
        "2 of 24",
        "not** equivalent",
        "not a recommendation for others",
    ):
        assert needle in row, needle


@pytest.mark.parametrize("profile", ["complete", "minimal", "standard", "no-such-profile"])
def test_profile_anything_is_accepted_ignored_and_changes_nothing(
    sandbox, monkeypatch, capsys, profile
):
    """`setup --profile X` and `plugins sync --profile X` (any string) still parse, print one line and write nothing."""
    from claude_hr import ctl

    note = "note: --profile is ignored; claude-hr has one setup since 0.7.0"
    args = ctl.build_parser(["setup"]).parse_args(["setup", "--profile", profile, "--dry-run"])
    assert args.profile == profile
    assert (
        ctl.build_parser(["plugins"]).parse_args(["plugins", "sync", "--profile", profile]).profile
        == profile
    )
    assert ctl.build_parser(["setup"]).parse_args(["setup", "--profile"]).profile == ""
    help_text = ctl.build_parser(["setup"]).format_help()
    assert "--profile" not in help_text  # deprecated: hidden from --help
    monkeypatch.setattr(ctl.procutil, "find_claude", lambda *a, **k: None)
    before = set(sandbox_files(sandbox))
    assert ctl._run(["setup", "--only", "settings", "--dry-run", "--profile", profile]) == 0
    out = capsys.readouterr().out
    assert out.count(note) == 1
    assert "plugin profile" not in out
    assert set(sandbox_files(sandbox)) == before  # --dry-run + --profile writes nothing at all
    assert (
        ctl._run(["plugins", "sync", "--profile", profile]) == 127
    )  # no claude: the note comes first
    assert capsys.readouterr().out.splitlines()[0] == note
    assert not config.load().get(
        "plugins.profile"
    )  # the key is gone from the defaults and never written
    assert not paths.user_config_file().exists()  # nothing was persisted


def sandbox_files(sandbox):
    out = []
    for base in {paths.hr_home(), paths.claude_home()}:
        if base.exists():
            out += [
                str(p.relative_to(base)) + ":" + str(p.stat().st_size)
                for p in base.rglob("*")
                if p.is_file()
            ]
    return out


def test_an_old_config_with_plugins_profile_loads_without_error_or_warning(
    sandbox, capsys, monkeypatch
):
    paths.user_config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.user_config_file().write_text('[plugins]\nprofile = "standard"\n', encoding="utf-8")
    cfg = config.load()
    assert cfg.get("headroom.enabled") is not None  # the rest of the config is intact
    monkeypatch.setenv("CLAUDE_HR_PLUGINS__PROFILE", "full")
    cfg = config.load()
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == ""
    # nothing reads the key: the plan and the installed list are the same whatever it says
    s = claude_setup.ClaudeSetup(cfg, Headroom(cfg), Path("/fake/claude"))
    assert s.effective_plugins(s.plugin_plan()) == DEFAULT_PLUGINS
    import tomllib

    defaults = tomllib.loads(
        (paths.package_data_dir() / "defaults.toml").read_text(encoding="utf-8")
    )
    assert "plugins" not in defaults  # the [plugins] profile key is gone from the defaults


def test_plugins_audit_flags_an_installed_ecc_as_reviewed_and_rejected(sandbox, monkeypatch):
    from pathlib import Path

    from claude_hr import plugins_audit

    class FakeSetup:
        def __init__(self, *args, **kwargs):
            pass

        def _installed_plugins(self):
            return [
                {"id": "ecc@ecc", "scope": "user", "enabled": True},
                {"id": "everything-claude-code@some-market", "scope": "user", "enabled": True},
                {"id": "hr-core@claude-hr", "scope": "user", "enabled": True},
            ]

    monkeypatch.setattr(plugins_audit, "ClaudeSetup", FakeSetup)
    monkeypatch.setattr(
        plugins_audit,
        "plugin_cost",
        lambda claude, plugin_id: plugins_audit.PluginRow(
            plugin_id, "", True, always_on_tokens=500
        ),
    )
    rows = {r.id: r for r in plugins_audit.audit_plugins(config.load(), Path("claude"))}
    for plugin_id in ("ecc@ecc", "everything-claude-code@some-market"):
        notes = [n for n in rows[plugin_id].notes if n.startswith("redundant: ")]
        assert notes and "not adopted" in notes[0] and "docs/ADDONS.md" in notes[0], plugin_id
    assert not [n for n in rows["hr-core@claude-hr"].notes if n.startswith("redundant: ")]


# ---- wiring review: permission rules follow the claude-hr home, setup records what it applied -------------------------
def _deny_ask():
    from claude_hr import baseline

    doc, _ = baseline.build(config.load())
    return doc["permissions"]["deny"], doc["permissions"]["ask"]


def test_state_deny_follows_a_claude_hr_home_outside_the_user_home(sandbox, tmp_path, monkeypatch):
    """The deny rule was the literal ~/.claude-hr/state/**: with CLAUDE_HR_HOME elsewhere the trust record was unprotected."""
    custom = tmp_path / "data" / "hrhome"
    monkeypatch.setenv("CLAUDE_HR_HOME", str(custom))
    deny, ask = _deny_ask()
    state = [r for r in deny if "hrhome" in r]
    assert sorted(r.split("(")[0] for r in state) == ["Edit", "Write"]
    for rule in state:
        inner = rule[rule.index("(") + 1 : -1]
        assert inner.startswith("//") and inner.endswith("/hrhome/state/**"), rule
        assert (
            "\\" not in rule and "~" not in rule
        )  # an absolute, forward-slash rule, not home-relative
    # the default home stays protected too: an install whose runtime falls back to it is still covered
    assert "Edit(~/.claude-hr/state/**)" in deny and "Write(~/.claude-hr/state/**)" in deny
    # config.toml (formatter trust, launch flags, alert command ...) is asked about, not denied
    cfg_rules = [r for r in ask if r.endswith("/hrhome/config.toml)")]
    assert sorted(r.split("(")[0] for r in cfg_rules) == ["Edit", "Write"]
    assert "Edit(~/.claude-hr/config.toml)" in ask and "Write(~/.claude-hr/config.toml)" in ask
    assert not [r for r in deny if "config.toml" in r]


def test_state_deny_uses_a_home_relative_rule_below_the_user_home(sandbox, monkeypatch):
    monkeypatch.setenv("CLAUDE_HR_HOME", str(sandbox / "tools" / "hr"))
    deny, ask = _deny_ask()
    assert "Edit(~/tools/hr/state/**)" in deny and "Write(~/tools/hr/state/**)" in deny
    assert "Edit(~/tools/hr/config.toml)" in ask and "Write(~/tools/hr/config.toml)" in ask


def test_default_home_adds_each_rule_exactly_once(sandbox):
    deny, ask = _deny_ask()
    assert deny.count("Edit(~/.claude-hr/state/**)") == 1
    assert ask.count("Write(~/.claude-hr/config.toml)") == 1
    assert len(deny) == len(set(deny)) and len(ask) == len(set(ask))


@pytest.mark.skipif(paths.IS_WINDOWS, reason="POSIX spelling")
def test_rule_path_spellings_posix(sandbox):
    from claude_hr import baseline

    assert baseline.rule_path("/data/hr/state") == "//data/hr/state"
    assert baseline.rule_path(sandbox / ".claude-hr") == "~/.claude-hr"


@pytest.mark.skipif(not paths.IS_WINDOWS, reason="Windows spelling")
def test_rule_path_spellings_windows(sandbox):
    from claude_hr import baseline

    assert baseline.rule_path("D:\\hr\\state") == "//d/hr/state"
    assert baseline.rule_path(sandbox / ".claude-hr") == "~/.claude-hr"


def test_home_rules_merge_once_move_with_the_home_and_uninstall_removes_exactly_them(
    setup, sandbox, tmp_path, monkeypatch
):
    target = paths.claude_settings()
    mine = {"permissions": {"deny": ["Read(mine)"], "ask": ["Bash(mine)"]}, "model": "opusplan"}
    target.write_text(json.dumps(mine), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HR_HOME", str(tmp_path / "data" / "hrhome"))
    setup.cfg = config.load()
    setup.apply_settings()
    setup.apply_settings()  # a second setup must not duplicate anything
    doc = json.loads(target.read_text(encoding="utf-8"))
    for key in ("deny", "ask"):
        assert len(doc["permissions"][key]) == len(set(doc["permissions"][key]))
    assert any(r.endswith("/hrhome/state/**)") for r in doc["permissions"]["deny"])
    assert any(r.endswith("/hrhome/config.toml)") for r in doc["permissions"]["ask"])
    # the home is moved (its state/ goes with it): the old home's rules are retired, the new one's added, no duplicates
    record = (paths.state_dir() / "settings-merge.json").read_text(encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HR_HOME", str(tmp_path / "data" / "other"))
    paths.state_dir().mkdir(parents=True)
    (paths.state_dir() / "settings-merge.json").write_text(record, encoding="utf-8")
    setup2 = claude_setup.ClaudeSetup(config.load(), setup.hr, setup.claude)
    setup2.apply_settings()
    deny = json.loads(target.read_text(encoding="utf-8"))["permissions"]["deny"]
    assert not [r for r in deny if "/hrhome/" in r] and any("/other/state/**" in r for r in deny)
    assert len(deny) == len(set(deny))
    # uninstall removes exactly what claude-hr added: the user's own rules and keys are all that is left
    setup2.revert_settings()
    assert json.loads(target.read_text(encoding="utf-8")) == mine


@pytest.mark.parametrize(
    "value, mode",
    [
        ("off", "off"),
        ("Off", "off"),
        ("OFF", "off"),
        ("false", "off"),  # stored as a TOML boolean by `config set`
        ("0", "off"),  # stored as an integer
        ("no", "off"),
        ("disabled", "off"),
        ("plugin-default", "plugin-default"),
        ("true", "plugin-default"),
        ("of", "unknown"),  # a typo is neither: the review stays on and doctor says so
    ],
)
def test_stop_review_accepts_the_usual_spellings_of_off(sandbox, monkeypatch, value, mode):
    from claude_hr import baseline

    monkeypatch.setenv("CLAUDE_HR_SECURITY__STOP_REVIEW", value)
    cfg = config.load()
    assert baseline.stop_review_mode(cfg) == mode
    doc, _ = baseline.build(cfg)
    assert (doc["env"].get("ENABLE_STOP_REVIEW") == "0") is (mode == "off")


def test_config_set_false_turns_the_stop_review_off(sandbox):
    """The reported case: `config set security.stop_review false` stored a boolean and the review silently stayed on."""
    from claude_hr import baseline, ctl

    assert ctl._run(["config", "set", "security.stop_review", "false"]) == 0
    doc, _ = baseline.build(config.load())
    assert doc["env"]["ENABLE_STOP_REVIEW"] == "0"


def test_setup_records_the_version_of_each_baseline_step_it_applied(sandbox, monkeypatch):
    from claude_hr import __version__, ctl

    assert claude_setup.applied_version() is None
    assert ctl._run(["setup", "--only", "claude-md", "--dry-run"]) == 0
    assert claude_setup.applied_version("claude-md") is None  # a dry run applies nothing
    assert ctl._run(["setup", "--only", "claude-md"]) == 0
    assert claude_setup.applied_version("claude-md") == __version__
    assert (
        claude_setup.applied_version("settings") is None
    )  # the settings baseline was not part of that run
    assert claude_setup.baseline_is_stale() == (True, None)
    assert ctl._run(["setup", "--only", "settings", "--dry-run"]) == 0
    assert claude_setup.applied_version("settings") is None
    assert ctl._run(["setup", "--only", "settings"]) == 0
    assert claude_setup.applied_version("settings") == __version__
    assert (
        claude_setup.applied_version("claude-md") == __version__
    )  # kept: the other step's entry survives
    assert claude_setup.applied_config_dir() == str(paths.claude_settings())
    assert claude_setup.baseline_is_stale() == (False, __version__)
    monkeypatch.setattr("claude_hr.__version__", "9.9.9")  # a newer release is installed unattended
    assert claude_setup.baseline_is_stale() == (True, __version__)


def test_a_partial_setup_does_not_mark_the_settings_baseline_as_applied(
    setup, sandbox, monkeypatch
):
    """`setup --only plugins` must leave the settings and CLAUDE.md steps unrecorded (`--only mcp` / `--only headroom` run
    no baseline step at all): doctor keeps warning and the update job keeps its hands off what the user skipped."""
    from claude_hr import __version__, ctl

    monkeypatch.setattr(claude_setup.procutil, "find_claude", lambda *a, **k: Path("/fake/claude"))
    assert ctl._run(["setup", "--only", "plugins"]) == 0
    assert claude_setup.applied_version("plugins") == __version__
    assert claude_setup.applied_version("settings") is None
    assert claude_setup.applied_version("claude-md") is None
    assert claude_setup.baseline_is_stale() == (
        True,
        None,
    )  # doctor still warns for a machine like this
    assert claude_setup.unattended_reapply() == ([], "")  # and the job has nothing it may apply


def test_setup_with_every_baseline_step_skipped_leaves_nothing_for_the_update_job(
    setup, sandbox, monkeypatch
):
    from claude_hr import config, ctl, updater

    skipped = ["headroom", "settings", "claude-md", "mcp", "plugins", "schedule"]
    assert ctl._run(["setup", "--skip", *skipped]) == 0
    assert (paths.state_dir() / "install.json").exists()  # `setup` ran: ...
    assert claude_setup.was_set_up() and not (paths.state_dir() / "applied-version.json").exists()
    monkeypatch.setattr("claude_hr.__version__", "9.9.9")
    assert updater.Updater(config.load()).reapply_baseline() is None
    assert (
        not paths.claude_settings().exists() and not paths.claude_user_md().exists()
    )  # ... the opt-out holds


def test_the_applied_record_describes_one_claude_config_dir(sandbox, monkeypatch, tmp_path):
    """Applying to another profile starts the record afresh: its entries say nothing about the new one."""
    claude_setup.record_applied_version("settings", "claude-md")
    first = claude_setup.applied_config_dir()
    other = tmp_path / "other-profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    assert claude_setup.applied_elsewhere() == first
    claude_setup.record_applied_version("plugins")
    assert claude_setup.applied_config_dir() == str(other / "settings.json")
    assert claude_setup.applied_elsewhere() is None
    assert claude_setup.applied_version("plugins") == claude_setup.running_version()
    assert (
        claude_setup.applied_version("settings") is None
        and claude_setup.applied_version("claude-md") is None
    )
    # a damaged record is our own file: it reads as "nothing recorded" and the next setup rewrites it
    (paths.state_dir() / "applied-version.json").write_text("{ nope", encoding="utf-8")
    assert claude_setup.applied_version() is None and claude_setup.applied_config_dir() is None
    claude_setup.record_applied_version("settings")
    assert claude_setup.applied_version("settings") == claude_setup.running_version()


def test_a_failed_baseline_step_is_not_recorded_as_applied(sandbox):
    from claude_hr import ctl

    paths.claude_settings().write_text("{ not json", encoding="utf-8")
    assert ctl._run(["setup", "--only", "settings", "claude-md"]) == 1
    assert claude_setup.applied_version("settings") is None  # the step that failed stays visible
    assert claude_setup.baseline_is_stale() == (True, None)


def test_baseline_is_not_stale_on_a_machine_setup_never_ran_on(sandbox):
    assert claude_setup.baseline_is_stale() == (False, None)


def test_revert_survives_an_unparsable_settings_file_and_keeps_the_record(setup, sandbox):
    setup.apply_settings()
    state = paths.state_dir() / "settings-merge.json"
    paths.claude_settings().write_text('{"theme": "dark",}', encoding="utf-8")
    step = setup.revert_settings()
    assert not step.ok and "settings.json" in step.lines[0]
    assert "NOT reverted" in " ".join(step.lines)
    assert paths.claude_settings().read_text(encoding="utf-8") == '{"theme": "dark",}'
    assert state.exists()  # a later uninstall still knows which keys are ours
    state.write_text("{ broken", encoding="utf-8")
    assert (
        not setup.revert_settings().ok
    )  # a damaged ownership record is reported too, never a traceback
    assert not setup.apply_settings().ok


def test_unreadable_claude_json_fails_the_mcp_steps_without_a_traceback(setup, sandbox):
    paths.claude_global_json().write_text('{"mcpServers": {"a":', encoding="utf-8")
    assert not setup.register_mcp().ok
    assert not setup.unregister_mcp().ok
    assert paths.claude_global_json().read_text(encoding="utf-8") == '{"mcpServers": {"a":'


def _quiet_uninstall(monkeypatch):
    """Nothing in an uninstall test may reach the real machine: no scheduler, no claude, no proxy."""
    from claude_hr import ctl

    monkeypatch.setattr(ctl.schedule, "remove", lambda: [])
    monkeypatch.setattr(ctl.procutil, "find_claude", lambda *a, **k: None)
    monkeypatch.setattr(ctl.Headroom, "stop", lambda self: False)
    monkeypatch.setattr(
        ctl.procutil, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")
    )
    return ctl


def test_uninstall_skips_an_unreadable_settings_file_runs_the_rest_and_exits_nonzero(
    setup, sandbox, monkeypatch, capsys
):
    setup.apply_settings()
    setup.sync_claude_md()
    broken = '{"theme": "dark",}'
    paths.claude_settings().write_text(broken, encoding="utf-8")
    ctl = _quiet_uninstall(monkeypatch)
    assert ctl._run(["uninstall"]) == 1
    text = capsys.readouterr().out
    assert "[ERR] settings-revert" in text and "INCOMPLETE" in text
    assert paths.claude_settings().read_text(encoding="utf-8") == broken  # untouched
    assert (paths.state_dir() / "settings-merge.json").exists()
    md = paths.claude_user_md()
    assert "CLAUDE-HR:BEGIN" not in (md.read_text(encoding="utf-8") if md.exists() else "")
    # ... the steps after the failed one still ran


def test_uninstall_removes_all_four_plugins_of_the_claude_hr_marketplace_and_the_marketplace(
    setup, sandbox, monkeypatch
):
    """One setup installs four plugins from the claude-hr marketplace; removing the marketplace while two of them stay
    installed (the 0.6.0 behaviour for hr-engineering and ponytail) leaves plugins that can no longer be updated."""
    calls: list[list[str]] = []
    ctl = _quiet_uninstall(monkeypatch)
    monkeypatch.setattr(ctl.procutil, "find_claude", lambda *a, **k: "claude")

    def fake_run(cmd, **kw):
        calls.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ctl.procutil, "run", fake_run)
    assert ctl._run(["uninstall"]) in (0, 1)
    removed = [c[3] for c in calls if c[1:3] == ["plugin", "uninstall"]]
    assert sorted(removed) == [
        "hr-core@claude-hr",
        "hr-engineering@claude-hr",
        "hr-gates@claude-hr",
        "hr-return@claude-hr",
        "ponytail@claude-hr",
    ]
    assert ["claude", "plugin", "marketplace", "remove", "claude-hr"] in calls


def test_uninstall_purge_keeps_the_ownership_record_when_settings_could_not_be_reverted(
    setup, sandbox, monkeypatch, capsys
):
    setup.apply_settings()
    paths.claude_settings().write_text("{ nope", encoding="utf-8")
    ctl = _quiet_uninstall(monkeypatch)
    assert ctl._run(["uninstall", "--purge"]) == 1
    assert (
        paths.state_dir() / "settings-merge.json"
    ).exists()  # purge must not destroy what a retry needs
    assert "was kept" in capsys.readouterr().out


def test_uninstall_removes_the_setup_markers_so_no_update_run_resurrects_the_baseline(
    setup, sandbox, monkeypatch
):
    """Reproduced: setup, uninstall (install.json was left behind), then the next full `update` (or the 03:17 job, when the
    schedule could not be removed) re-created CLAUDE.md, re-merged settings.json and re-installed the plugins."""
    from claude_hr import config, ctl, updater

    with monkeypatch.context() as old:
        old.setattr("claude_hr.__version__", "0.1.9")
        assert ctl._run(["setup", "--only", "settings", "claude-md"]) == 0
    state = paths.state_dir()
    assert (state / "install.json").exists() and (state / "applied-version.json").exists()
    ctl = _quiet_uninstall(monkeypatch)
    assert ctl._run(["uninstall", "--dry-run"]) == 0
    assert (state / "install.json").exists() and (state / "applied-version.json").exists()  # dry
    assert ctl._run(["uninstall"]) == 0
    assert not (state / "install.json").exists() and not (state / "applied-version.json").exists()
    assert not (state / "settings-merge.json").exists() and not claude_setup.was_set_up()
    assert json.loads(paths.claude_settings().read_text(encoding="utf-8")) == {}
    assert not paths.claude_user_md().exists()
    assert claude_setup.baseline_is_stale() == (False, None)
    # a newer release arrives unattended, then the update job runs: it has nothing to re-apply
    monkeypatch.setattr("claude_hr.__version__", "9.9.9")
    setup.fake.calls.clear()
    assert updater.Updater(config.load()).reapply_baseline() is None
    assert json.loads(paths.claude_settings().read_text(encoding="utf-8")) == {}
    assert not paths.claude_user_md().exists() and setup.fake.calls == []


def test_uninstall_clears_the_markers_even_when_settings_could_not_be_reverted(
    setup, sandbox, monkeypatch
):
    """The record that lets a later uninstall revert exactly our keys stays; the 'set up' markers go regardless."""
    ctl = _quiet_uninstall(monkeypatch)
    assert ctl._run(["setup", "--only", "settings", "claude-md"]) == 0
    paths.claude_settings().write_text("{ nope", encoding="utf-8")
    assert ctl._run(["uninstall"]) == 1
    state = paths.state_dir()
    assert (state / "settings-merge.json").exists()
    assert not (state / "install.json").exists() and not (state / "applied-version.json").exists()


def test_effective_plugins_drop_a_marketplace_that_is_switched_off(setup, monkeypatch):
    plan = setup.plugin_plan()
    eff = setup.effective_plugins(
        plan
    )  # the default: headroom-snip is an unpinned mod, so it is opt-in
    assert "headroom-snip@headroom-marketplace" not in eff and "hr-gates@claude-hr" in eff
    assert "headroom-snip@headroom-marketplace" in setup.wanted_plugins(plan)
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__INSTALL_PLUGINS", "true")
    setup.cfg = config.load()
    assert "headroom-snip@headroom-marketplace" in setup.effective_plugins(plan)


SERENA = {"type": "stdio", "command": "uvx", "args": ["--from", "serena-agent==1.7.0", "serena"]}


@pytest.mark.parametrize(
    ("registered", "managed", "removed"),
    [
        (SERENA, SERENA, True),  # claude-hr registered it: the new default takes it away
        ({**SERENA, "args": ["mine"]}, SERENA, False),  # the person changed it
        (SERENA, None, False),  # never claude-hr's
    ],
)
def test_setup_removes_only_the_serena_it_registered_itself(setup, registered, managed, removed):
    paths.claude_global_json().parent.mkdir(parents=True, exist_ok=True)
    paths.claude_global_json().write_text(
        json.dumps({"mcpServers": {"serena": registered}}), encoding="utf-8"
    )
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    record = paths.state_dir() / "mcp-managed.json"
    record.write_text(json.dumps({"serena": managed} if managed else {}), encoding="utf-8")
    remove = ("mcp", "remove", "--scope", "user", "serena")
    setup.dry = True
    setup.register_mcp()
    assert remove not in setup.fake.calls
    setup.dry = False
    assert setup.register_mcp().ok
    assert (remove in setup.fake.calls) is removed
    assert "serena" not in json.loads(record.read_text(encoding="utf-8"))


def test_a_serena_that_could_not_be_removed_stays_on_record(setup, monkeypatch):
    """Otherwise doctor goes quiet and no later setup tries again while the old server still starts."""
    paths.claude_global_json().parent.mkdir(parents=True, exist_ok=True)
    paths.claude_global_json().write_text(
        json.dumps({"mcpServers": {"serena": SERENA}}), encoding="utf-8"
    )
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    record = paths.state_dir() / "mcp-managed.json"
    record.write_text(json.dumps({"serena": SERENA}), encoding="utf-8")
    monkeypatch.setattr(
        claude_setup.ClaudeSetup,
        "_claude",
        lambda self, *a, **k: subprocess.CompletedProcess(a, 124, "", "timed out"),
    )
    step = setup.register_mcp()
    assert not step.ok and "timed out" in " ".join(step.lines)
    assert json.loads(record.read_text(encoding="utf-8")) == {"serena": SERENA}


def test_serena_is_registered_when_it_is_asked_for(setup, monkeypatch):
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__CODE_MEMORY", "serena")
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__SERENA_VERSION", "2.1.0")
    setup.cfg = config.load()
    setup.hr = Headroom(setup.cfg)
    setup.register_mcp()
    (added,) = [c for c in setup.fake.calls if c[:2] == ("mcp", "add-json") and "serena" in c]
    assert "serena-agent==2.1.0" in added[-1]


def test_the_plugins_built_into_claude_code_are_not_listed(setup):
    """They cannot be updated on their own: the daily job reported eight of them as failed updates."""
    mine = {"id": "hr-core@claude-hr", "scope": "user"}
    setup.fake.installed = [mine, {"id": "cc-plugin-telemetry@builtin", "scope": "user"}]
    assert setup._installed_plugins() == [mine]


def test_plugin_listing_tolerates_wrapped_or_odd_output(setup):
    setup.fake.installed = {"plugins": [{"id": "a@b", "scope": "user"}, "junk", {"nope": 1}]}
    assert setup._installed_plugins() == [{"id": "a@b", "scope": "user"}]
    setup.fake.installed = "text"
    assert setup._installed_plugins() == []


# ---- the Claude Code release channel: one answer for the updater and for the baseline -----------------------------------
UNSET = object()


@pytest.mark.parametrize(
    "configured,user,effective,source",
    [
        (None, UNSET, "stable", "default"),  # auto, nothing set: stable
        (None, "latest", "latest", "settings"),  # auto follows the user's own autoUpdatesChannel
        (None, " Latest ", "latest", "settings"),  # ... however they spelled it
        (None, "stable", "stable", "settings"),
        (None, "beta", "stable", "default"),  # not a channel claude-hr knows
        (None, 5, "stable", "default"),
        (None, None, "stable", "default"),
        (None, "", "stable", "default"),
        ("stable", "latest", "stable", "config"),  # an explicit channel is used as written
        ("latest", UNSET, "latest", "config"),
        ("LATEST", "stable", "latest", "config"),
        ("beta", "latest", "latest", "settings"),  # anything else is "auto"
        ("beta", UNSET, "stable", "default"),
    ],
)
def test_resolve_channel_table(sandbox, monkeypatch, configured, user, effective, source):
    if configured is not None:
        monkeypatch.setenv("CLAUDE_HR_CLAUDE__CHANNEL", configured)
    if user is not UNSET:
        paths.claude_settings().write_text(
            json.dumps({"autoUpdatesChannel": user}), encoding="utf-8"
        )
    info = claude_setup.resolve_channel(config.load())
    assert (info.effective, info.source) == (effective, source)
    assert info.explicit == (source == "config")
    assert info.raw == (configured or "auto")


def test_resolve_channel_survives_a_settings_file_it_cannot_read(sandbox, monkeypatch):
    paths.claude_settings().write_text("{ not json", encoding="utf-8")
    assert claude_setup.resolve_channel(config.load()).effective == "stable"
    monkeypatch.setenv("CLAUDE_HR_CLAUDE__CHANNEL", "latest")
    assert claude_setup.resolve_channel(config.load()).effective == "latest"
    paths.claude_settings().write_text("[1, 2]", encoding="utf-8")  # valid JSON, not an object
    assert claude_setup.resolve_channel(config.load()).user is None


@pytest.mark.parametrize(
    "raw",
    [
        # UTF-16 with a byte order mark: what Windows PowerShell 5.1 writes for `'{...}' > settings.json`
        '{"autoUpdatesChannel": "latest"}'.encode("utf-16"),
        b"\xff\xfe\x00\x01 not text",
        b"\x80\x81\x82",  # not UTF-8 at all
        b"\xef\xbb\xbf{ garbage",  # a UTF-8 byte order mark in front of something that is not JSON
        b"\x00\x00\x00",
    ],
)
def test_resolve_channel_survives_a_settings_file_that_is_not_text(sandbox, monkeypatch, raw):
    """An unreadable settings.json is doctor's to report; it must not turn the Claude Code step into a failure (UnicodeDecodeError
    is a ValueError, not an OSError) or stop the baseline from being built."""
    paths.claude_settings().write_bytes(raw)
    info = claude_setup.resolve_channel(config.load())
    assert (info.effective, info.user, info.source) == ("stable", None, "default")
    monkeypatch.setenv("CLAUDE_HR_CLAUDE__CHANNEL", "latest")
    assert claude_setup.resolve_channel(config.load()).effective == "latest"
    from claude_hr import baseline

    doc, _ = baseline.build(config.load(), "claude-hr-ctl statusline")
    assert doc["autoUpdatesChannel"] == "latest"


def test_resolve_channel_reads_a_settings_file_with_a_utf8_byte_order_mark(sandbox):
    paths.claude_settings().write_bytes(b"\xef\xbb\xbf" + b'{"autoUpdatesChannel": "latest"}')
    assert claude_setup.resolve_channel(config.load()).effective == "latest"


def test_the_channel_is_described_with_where_it_came_from(sandbox, monkeypatch):
    paths.claude_settings().write_text('{"autoUpdatesChannel": "latest"}', encoding="utf-8")
    assert claude_setup.resolve_channel(config.load()).describe() == (
        'latest (claude.channel = "auto": the autoUpdatesChannel in your settings.json)'
    )
    paths.claude_settings().unlink()
    assert claude_setup.resolve_channel(config.load()).describe() == (
        'stable (claude.channel = "auto": no autoUpdatesChannel of yours is set, so the default)'
    )
    monkeypatch.setenv("CLAUDE_HR_CLAUDE__CHANNEL", "latest")
    assert (
        claude_setup.resolve_channel(config.load()).describe()
        == 'latest (claude.channel = "latest")'
    )


def _baseline_report(monkeypatch, configured=None, user=UNSET):
    if configured is not None:
        monkeypatch.setenv("CLAUDE_HR_CLAUDE__CHANNEL", configured)
    if user is not UNSET:
        paths.claude_settings().write_text(
            json.dumps({"autoUpdatesChannel": user}), encoding="utf-8"
        )
    cfg = config.load()
    s = claude_setup.ClaudeSetup(cfg, Headroom(cfg), Path("/fake/claude"))
    return s, s.plan_settings()


def test_the_baseline_writes_the_channel_in_force_when_the_user_set_none(sandbox, monkeypatch):
    s, (current, doc, state, rep) = _baseline_report(monkeypatch)
    assert doc["autoUpdatesChannel"] == "stable" and "autoUpdatesChannel" in rep.set
    s, (current, doc, state, rep) = _baseline_report(monkeypatch, configured="latest")
    assert doc["autoUpdatesChannel"] == "latest"
    # what the baseline wrote is its own: a later change of claude.channel moves it
    s.apply_settings()
    monkeypatch.setenv("CLAUDE_HR_CLAUDE__CHANNEL", "stable")
    cfg = config.load()
    s = claude_setup.ClaudeSetup(cfg, Headroom(cfg), Path("/fake/claude"))
    s.apply_settings()
    assert json.loads(paths.claude_settings().read_text("utf-8"))["autoUpdatesChannel"] == "stable"


def test_the_baseline_follows_a_users_own_channel_and_never_overwrites_it(sandbox, monkeypatch):
    s, (current, doc, state, rep) = _baseline_report(monkeypatch, user="latest")
    assert doc["autoUpdatesChannel"] == "latest"
    assert "autoUpdatesChannel" not in rep.set and "autoUpdatesChannel" not in rep.kept
    # a value that is not a channel is theirs too: kept, not replaced
    s, (current, doc, state, rep) = _baseline_report(monkeypatch, user="beta")
    assert doc["autoUpdatesChannel"] == "beta" and "autoUpdatesChannel" in rep.kept
    # an explicit claude.channel that disagrees with the user's value does not overwrite it either
    monkeypatch.setenv("CLAUDE_HR_CLAUDE__CHANNEL", "stable")
    paths.claude_settings().write_text('{"autoUpdatesChannel": "latest"}', encoding="utf-8")
    s, (current, doc, state, rep) = _baseline_report(monkeypatch)
    assert doc["autoUpdatesChannel"] == "latest" and "autoUpdatesChannel" in rep.kept


def test_the_baseline_leaves_the_channel_alone_when_claude_hr_does_not_manage_updates(
    sandbox, monkeypatch
):
    monkeypatch.setenv("CLAUDE_HR_CLAUDE__MANAGE_UPDATES", "false")
    s, (current, doc, state, rep) = _baseline_report(monkeypatch)
    assert "autoUpdatesChannel" not in doc


# ---- plugin updates: a failed list or a failed refresh is never "already current" -------------------------------------------
class _Cli:
    """A `claude plugin ...` whose answers a test sets: (returncode, stdout, stderr) per command prefix."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []
        self.timeouts = {}
        self.inputs = {}

    def __call__(self, setup, *args, timeout=120, input_text=None):
        self.calls.append(args)
        self.timeouts[args] = timeout
        self.inputs[args] = input_text
        for prefix in sorted(self.answers, key=len, reverse=True):
            if args[: len(prefix)] == prefix:
                rc, out, err = self.answers[prefix]
                return subprocess.CompletedProcess(args, rc, out, err)
        return subprocess.CompletedProcess(args, 0, "", "")


def _setup_with(monkeypatch, answers):
    cfg = config.load()
    cli = _Cli(answers)
    monkeypatch.setattr(
        claude_setup.ClaudeSetup,
        "_claude",
        lambda self, *a, timeout=120, input_text=None: cli(
            self, *a, timeout=timeout, input_text=input_text
        ),
    )
    return claude_setup.ClaudeSetup(cfg, Headroom(cfg), Path("/fake/claude")), cli


LIST = ("plugin", "list", "--json")
REFRESH = ("plugin", "marketplace", "update")
ONE = json.dumps([{"id": "a@m", "scope": "user", "version": "1.0.0"}])


def test_a_plugin_list_that_failed_is_told_from_an_empty_one(sandbox, monkeypatch):
    s, _ = _setup_with(monkeypatch, {LIST: (0, "[]", "")})
    assert s._plugin_list() == ([], "")
    s, _ = _setup_with(monkeypatch, {LIST: (1, "", "boom\nsecond line\n")})
    assert s._plugin_list() == ([], "`claude plugin list` exited 1: second line")
    s, _ = _setup_with(monkeypatch, {LIST: (0, "oops", "")})
    assert s._plugin_list()[1] == "`claude plugin list --json` did not print JSON"
    s, _ = _setup_with(monkeypatch, {LIST: (0, '"text"', "")})
    assert s._plugin_list()[1] == "`claude plugin list --json` printed an unexpected shape"
    s, _ = _setup_with(monkeypatch, {LIST: (0, json.dumps({"plugins": [{"id": "a@m"}, 5]}), "")})
    assert s._plugin_list() == ([{"id": "a@m"}], "")
    assert s._installed_plugins() == [{"id": "a@m"}]  # the old question keeps its old answer


def test_update_marketplaces_remembers_why_a_refresh_failed(sandbox, monkeypatch):
    s, cli = _setup_with(
        monkeypatch,
        {LIST: (0, ONE, ""), REFRESH: (1, "", "Error: getaddrinfo ENOTFOUND github.com\n")},
    )
    step = s.update_marketplaces()
    assert step.ok and step.stale == "Error: getaddrinfo ENOTFOUND github.com"
    assert step.lines[0] == "marketplace refresh failed: Error: getaddrinfo ENOTFOUND github.com"
    assert (
        "plugin",
        "update",
        "a@m",
        "--scope",
        "user",
    ) in cli.calls  # the cached catalogs still update
    ok, _ = _setup_with(monkeypatch, {LIST: (0, ONE, ""), REFRESH: (0, "refreshed", "")})
    step = ok.update_marketplaces()
    assert step.ok and step.stale == "" and step.lines == ["refreshed"]


def test_update_marketplaces_fails_when_it_cannot_tell_what_is_installed(sandbox, monkeypatch):
    s, cli = _setup_with(monkeypatch, {LIST: (1, "", "claude is broken")})
    step = s.update_marketplaces()
    assert not step.ok
    assert (
        step.lines[-1] == "could not check plugins: `claude plugin list` exited 1: claude is broken"
    )
    assert not [c for c in cli.calls if c[:2] == ("plugin", "update")]


# ---- the unattended plugins step (what the daily update job runs after a claude-hr upgrade) ------------------------------
MARKETPLACES = ("plugin", "marketplace", "list", "--json")


def _marketplaces_json(names=tuple(ALL_MARKETPLACES)):
    return json.dumps([{"name": n} for n in names])


def _installed_json(*specs):
    return json.dumps([{"id": s, "scope": "user", "enabled": True} for s in specs])


def _installs(cli):
    return [c for c in cli.calls if c[:2] == ("plugin", "install")]


def test_unattended_sync_adds_the_missing_plugins_without_y_without_a_marketplace_add_and_without_prune(
    sandbox, monkeypatch
):
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__INSTALL_PLUGINS", "true")
    have = _installed_json(
        "hr-core@claude-hr", "context7@claude-plugins-official", "stray@elsewhere"
    )
    s, cli = _setup_with(
        monkeypatch, {LIST: (0, have, ""), MARKETPLACES: (0, _marketplaces_json(), "")}
    )
    step = s.sync_plugins(prune=True, unattended=True)  # prune is not honoured unattended
    assert step.ok and step.changed and step.needs == []
    assert [c[2] for c in _installs(cli)] == [
        p for p in ALL_PLUGINS if p.split("@")[0] not in {"hr-core", "context7"}
    ]
    for c in _installs(cli):
        assert "-y" not in c and "--yes" not in c, c
        assert c[3:] == ("--scope", "user")
        assert cli.timeouts[c] == 120  # not the 600 s of an attended install
        assert cli.inputs[c] == ""  # stdin closed: nothing can wait for an answer
    assert not [c for c in cli.calls if c[:3] == ("plugin", "marketplace", "add")]
    assert not [c for c in cli.calls if c[:2] == ("plugin", "uninstall")]
    assert all(
        c[:2] in {("plugin", "install"), ("plugin", "list"), ("plugin", "marketplace")}
        for c in cli.calls
    )


def test_unattended_sync_run_twice_changes_nothing(sandbox, monkeypatch):
    everything = _installed_json(*ALL_PLUGINS)
    s, cli = _setup_with(
        monkeypatch, {LIST: (0, everything, ""), MARKETPLACES: (0, _marketplaces_json(), "")}
    )
    step = s.sync_plugins(unattended=True)
    assert step.ok and not step.changed and step.needs == []
    assert not _installs(cli)
    again = s.sync_plugins(unattended=True)
    assert not again.changed and not _installs(cli)


def test_unattended_sync_never_adds_a_marketplace_it_reports_it_as_pending(sandbox, monkeypatch):
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__INSTALL_PLUGINS", "true")
    s, cli = _setup_with(
        monkeypatch,
        {
            LIST: (0, _installed_json(), ""),
            MARKETPLACES: (0, _marketplaces_json(["claude-hr"]), ""),
        },
    )
    step = s.sync_plugins(unattended=True)
    assert not [c for c in cli.calls if c[:3] == ("plugin", "marketplace", "add")]
    assert {c[2] for c in _installs(cli)} == {p for p in ALL_PLUGINS if p.endswith("@claude-hr")}
    text = " ".join(step.lines)
    assert "pending: marketplace claude-plugins-official not registered, run setup" in text
    assert "pending: marketplace headroom-marketplace not registered, run setup" in text
    assert any(
        "claude-plugins-official" in n and "not registered" in n for n in step.needs
    )  # never a success


def test_unattended_sync_a_removed_marketplace_whose_plugins_are_all_installed_is_complete(
    sandbox, monkeypatch
):
    s, cli = _setup_with(
        monkeypatch,
        {
            LIST: (0, _installed_json(*ALL_PLUGINS), ""),
            MARKETPLACES: (
                0,
                _marketplaces_json(["claude-hr"]),
                "",
            ),  # the others were removed by hand
        },
    )
    step = s.sync_plugins(unattended=True)
    assert step.needs == [] and not step.changed and not _installs(cli)
    assert "pending" not in " ".join(step.lines)


def test_unattended_sync_a_removed_marketplace_with_a_missing_plugin_is_pending_naming_it(
    sandbox, monkeypatch
):
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__INSTALL_PLUGINS", "true")
    have = _installed_json(*[p for p in ALL_PLUGINS if not p.endswith("@headroom-marketplace")])
    s, cli = _setup_with(
        monkeypatch,
        {
            LIST: (0, have, ""),
            MARKETPLACES: (0, _marketplaces_json(["claude-hr", "claude-plugins-official"]), ""),
        },
    )
    step = s.sync_plugins(unattended=True)
    assert not _installs(cli) and not step.changed
    assert step.needs == [
        "marketplace headroom-marketplace not registered, run `claude-hr-ctl setup`"
    ]


def test_unattended_sync_changed_is_set_only_after_a_successful_install(sandbox, monkeypatch):
    s, _ = _setup_with(
        monkeypatch,
        {
            LIST: (0, _installed_json(), ""),
            MARKETPLACES: (0, _marketplaces_json(), ""),
            ("plugin", "install"): (1, "", "nope\n"),
        },
    )
    step = s.sync_plugins(unattended=True)
    assert not step.changed and step.needs


def test_every_unattended_claude_call_runs_in_the_state_dir(sandbox, monkeypatch):
    seen = []

    def fake_run(cmd, timeout=60, env=None, cwd=None, input_text=None):
        seen.append((tuple(cmd[1:3]), cwd))
        out = "[]"
        if cmd[1:4] == ["plugin", "marketplace", "list"]:
            out = _marketplaces_json()
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(claude_setup.procutil, "run", fake_run)
    cfg = config.load()
    s = claude_setup.ClaudeSetup(cfg, Headroom(cfg), Path("/fake/claude"))
    s.sync_plugins(unattended=True)
    assert len(seen) > 3 and {c for _, c in seen} == {paths.state_dir()}
    assert s._cwd is None  # the interactive path is untouched afterwards
    seen.clear()
    s._claude("plugin", "list")
    assert seen == [(("plugin", "list"), None)]


def test_unattended_sync_leaves_out_a_marketplace_that_is_switched_off(sandbox, monkeypatch):
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__INSTALL_PLUGINS", "false")
    s, cli = _setup_with(
        monkeypatch,
        {
            LIST: (0, _installed_json(), ""),
            MARKETPLACES: (0, _marketplaces_json(["claude-hr", "claude-plugins-official"]), ""),
        },
    )
    s.cfg = config.load()
    step = s.sync_plugins(unattended=True)
    assert step.needs == []  # a gated marketplace is not pending: it is not wanted
    assert "headroom-snip@headroom-marketplace" not in [c[2] for c in _installs(cli)]
    assert len(_installs(cli)) == len(ALL_PLUGINS) - 1


def test_unattended_sync_is_skipped_without_claude(sandbox, monkeypatch):
    cfg = config.load()
    s = claude_setup.ClaudeSetup(cfg, Headroom(cfg), None)
    step = s.sync_plugins(unattended=True)
    assert "skipped: claude not installed" in step.lines
    assert step.needs and not step.changed  # pending, so the next update tries again


def test_unattended_sync_reports_a_plugin_that_needs_a_person_as_pending_never_as_success(
    sandbox, monkeypatch
):
    monkeypatch.setenv("CLAUDE_HR_HEADROOM__INSTALL_PLUGINS", "true")
    s, cli = _setup_with(
        monkeypatch,
        {
            LIST: (0, _installed_json(), ""),
            MARKETPLACES: (0, _marketplaces_json(), ""),
            ("plugin", "install"): (
                1,
                "",
                "this plugin runs a marketplace-declared command: pass -y when not interactive\n",
            ),
        },
    )
    step = s.sync_plugins(unattended=True)
    assert len(step.needs) == len(ALL_PLUGINS)  # every one is named, none is claimed as installed
    assert all("run `claude-hr-ctl plugins sync` yourself" in n for n in step.needs)
    assert all("-y" not in c for c in _installs(cli))  # it was never retried with -y


def test_unattended_sync_fails_open_when_claude_cannot_list_or_raises(sandbox, monkeypatch):
    s, _ = _setup_with(
        monkeypatch, {LIST: (1, "", "broken"), MARKETPLACES: (0, _marketplaces_json(), "")}
    )
    step = s.sync_plugins(unattended=True)
    assert step.needs and not step.changed
    s, _ = _setup_with(monkeypatch, {LIST: (0, "[]", ""), MARKETPLACES: (1, "", "no")})
    step = s.sync_plugins(unattended=True)
    assert step.needs and "marketplace list" in step.lines[0]

    def boom(self, plan):
        raise RuntimeError("kaput")

    monkeypatch.setattr(claude_setup.ClaudeSetup, "effective_plugins", boom)
    step = s.sync_plugins(unattended=True)
    assert step.needs and "RuntimeError" in step.needs[0]


def test_unattended_dry_run_installs_nothing(sandbox, monkeypatch):
    s, cli = _setup_with(
        monkeypatch, {LIST: (0, _installed_json(), ""), MARKETPLACES: (0, _marketplaces_json(), "")}
    )
    s.dry = True
    step = s.sync_plugins(unattended=True)
    assert step.changed and not _installs(cli)
    assert not [c for c in cli.calls if c[:3] == ("plugin", "marketplace", "update")]


def test_plugins_is_an_unattended_step():
    assert claude_setup.UNATTENDED_STEPS == ("settings", "claude-md", "plugins")
    assert set(claude_setup.UNATTENDED_STEPS) <= set(claude_setup.BASELINE_STEPS)
