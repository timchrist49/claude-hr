"""verify.py, the recipe keys of the engineering workflow (docs/ENGINEERING.md section 2): kind, produces, paths, needs,
expect_stdout and the `{out}` placeholder, and what must not change for a recipe that uses none of them.

Every check runs through sys.executable in a folder under tmp_path; nothing here touches the real profile or the network.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest
from eng_helpers import commit_all, make_repo

from claude_hr import verify
from claude_hr.eng import model
from claude_hr.verify import Check, Recipe, VerifyConfigError

PY = sys.executable

# A recipe written before 0.4.0 (none of the new keys). Its parse result and digest are pinned: the extension must not
# change how an existing file is read, hashed or trusted.
OLD_RECIPE = (
    "# an existing recipe\n"
    "[[fast]]\n"
    'name = "lint"\n'
    'argv = ["ruff", "check", "{src}", "--format={x}"]\n'
    "timeout_s = 60\n"
    "\n"
    "[[full]]\n"
    'name = "lint"\n'
    'argv = ["ruff", "check", "{src}", "--format={x}"]\n'
    "timeout_s = 60\n"
    "\n"
    "[[full]]\n"
    'name = "unit"\n'
    'argv = ["pytest", "-q"]\n'
    'cwd = "."\n'
)
OLD_RECIPE_SHA256 = "b5dff9ba9ff1e608574a3a585c133a514df2c07cb411481886d19634ad543742"
TWENTY_ONE_GLOBS = "[" + ", ".join(['"a"'] * 21) + "]"

NEW_RECIPE = """\
[[full]]
name = "build"
argv = ["python", "-m", "build", "--outdir", "{out}/dist"]
kind = "build"
produces = "{out}/dist/app.zip"
paths = ["src/**", "pyproject.toml"]

[[full]]
name = "smoke"
argv = ["python", "{out}/dist/app.zip", "--version"]
kind = "smoke"
needs = ["build"]
expect_stdout = "app 1.0"
"""


def write_raw(root: Path, text: str | bytes) -> Path:
    p = verify.config_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    return p


def load_text(tmp_path: Path, text: str) -> Recipe:
    write_raw(tmp_path, text)
    recipe = verify.load(tmp_path)
    assert recipe is not None
    return recipe


def one(extra: str, name: str = "pkg") -> str:
    return f'[[full]]\nname = "{name}"\nargv = ["make", "dist"]\n{extra}'


def py_check(name: str, code: str, *args: str, **keys) -> Check:
    return Check(name, [PY, "-c", code, *args], 60, ".", **keys)


# =================================================================================================================
# vocabulary and backwards compatibility
# =================================================================================================================
def test_recipe_kinds_are_the_shared_check_kinds():
    assert verify.RECIPE_KINDS == model.CHECK_KINDS


def test_old_recipe_parses_hashes_and_trusts_exactly_as_before(tmp_path, sandbox):
    data = OLD_RECIPE.encode("utf-8")
    # the pinned digest is of the fixture text itself: the trust hash is still the sha256 of the whole file
    assert hashlib.sha256(data).hexdigest() == OLD_RECIPE_SHA256
    write_raw(tmp_path, OLD_RECIPE)
    loaded = verify.load_checked(tmp_path)
    assert loaded.sha256 == OLD_RECIPE_SHA256
    lint = Check("lint", ["ruff", "check", "{src}", "--format={x}"], 60, ".")
    assert loaded.recipe.fast == [lint]
    assert loaded.recipe.full == [lint, Check("unit", ["pytest", "-q"], 120, ".")]
    for chk in loaded.recipe.full:
        assert (chk.kind, chk.produces, chk.paths, chk.needs, chk.expect_stdout) == (
            "",
            "",
            (),
            (),
            None,
        )
        assert not verify.uses_out(chk)
    state = tmp_path / "state"
    assert verify.trust(tmp_path, state) == OLD_RECIPE_SHA256
    assert verify.trust_state(tmp_path, state) == "trusted"


def test_old_checks_render_without_any_new_key():
    recipe = Recipe([Check("lint", ["ruff", "check"], 60, ".")], [], "test")
    assert verify.render_toml(recipe, header="# h\n") == (
        "# h\n#\n# Proposed from: test\n\n"
        '[[fast]]\nname = "lint"\nargv = ["ruff", "check"]\ntimeout_s = 60\ncwd = "."\n\n'
        "# No [[full]] checks.\n"
    )


def test_check_constructor_and_dict_form_stay_compatible():
    chk = Check("unit", ["pytest"], 30, "sub")
    assert (chk.name, chk.argv, chk.timeout_s, chk.cwd) == ("unit", ["pytest"], 30, "sub")
    assert chk == Check("unit", ["pytest"], 30, "sub")
    as_dict = dataclasses.asdict(chk)
    assert {k: as_dict[k] for k in ("name", "argv", "timeout_s", "cwd")} == {
        "name": "unit",
        "argv": ["pytest"],
        "timeout_s": 30,
        "cwd": "sub",
    }
    assert as_dict["expect_stdout"] is None and as_dict["paths"] == ()


# =================================================================================================================
# the new keys: accepted forms
# =================================================================================================================
def test_new_keys_are_accepted_in_the_documented_form(tmp_path):
    recipe = load_text(tmp_path, NEW_RECIPE)
    build, smoke = recipe.full
    assert build.kind == "build"
    assert build.produces == "{out}/dist/app.zip"
    assert build.paths == ("src/**", "pyproject.toml")
    assert build.argv[-1] == "{out}/dist", "argv is kept as written; expansion happens at run time"
    assert smoke.needs == ("build",) and smoke.expect_stdout == "app 1.0" and smoke.kind == "smoke"
    assert verify.uses_out(build) and verify.uses_out(smoke)


@pytest.mark.parametrize("kind", verify.RECIPE_KINDS)
def test_every_kind_is_accepted(tmp_path, kind):
    assert load_text(tmp_path, one(f'kind = "{kind}"\n')).full[0].kind == kind


@pytest.mark.parametrize("produces", ["{out}", "{out}/a.zip", "dist/app.zip", "dist/{x}.zip", "a"])
def test_produces_forms_that_are_accepted(tmp_path, produces):
    assert load_text(tmp_path, one(f'produces = "{produces}"\n')).full[0].produces == produces


def test_empty_needs_and_empty_expect_stdout_are_accepted(tmp_path):
    chk = load_text(tmp_path, one('needs = []\nexpect_stdout = ""\n')).full[0]
    assert chk.needs == () and chk.expect_stdout == ""


def test_needs_may_name_any_earlier_check_of_the_same_tier(tmp_path):
    text = (
        '[[full]]\nname = "a"\nargv = ["x"]\n'
        '[[full]]\nname = "b"\nargv = ["x"]\nneeds = ["a"]\n'
        '[[full]]\nname = "c"\nargv = ["x"]\nneeds = ["a", "b"]\n'
    )
    assert load_text(tmp_path, text).full[2].needs == ("a", "b")


# =================================================================================================================
# the new keys: refused forms (fail closed, the message names the key and the check)
# =================================================================================================================
@pytest.mark.parametrize(
    ("extra", "fragment"),
    [
        ('kind = "deploy"\n', "kind must be one of"),
        ("kind = 3\n", "kind must be one of"),
        ('kind = "Build"\n', "kind must be one of"),
        ("produces = 5\n", "produces must be a string"),
        ('produces = ""\n', "produces must be a non-empty string"),
        ('produces = "../x.zip"\n', "'..'"),
        ('produces = "dist/../../x.zip"\n', "'..'"),
        ('produces = "{out}/../x.zip"\n', "'..'"),
        ('produces = "/etc/passwd"\n', "relative"),
        ('produces = "C:/x.zip"\n', "relative"),
        ('produces = "C:x.zip"\n', "relative"),
        ('produces = "dist\\\\x.zip"\n', "forward slashes"),
        ('produces = "{out}x.zip"\n', "only as its first component"),
        ('produces = "dist/{out}/x"\n', "only as its first component"),
        ('produces = "{out}/"\n', "non-empty"),
        ('produces = "."\n', "repository root"),
        ('produces = " a.zip"\n', "whitespace"),
        ('produces = "a\\nb"\n', "control characters"),
        (f'produces = "{"a" * 1025}"\n', "longer than"),
        ('paths = "src/**"\n', "paths must be a list of 1 to 20"),
        ("paths = []\n", "paths must be a list of 1 to 20"),
        (f"paths = {TWENTY_ONE_GLOBS}\n", "paths must be a list of 1 to 20"),
        ('paths = [""]\n', "paths[0] must be a non-empty string"),
        ('paths = ["src/**", 5]\n', "paths[1] must be a non-empty string"),
        ('paths = ["../**"]\n', "'..'"),
        ('paths = ["/src/**"]\n', "relative"),
        ('paths = ["{out}/x"]\n', "allowed only in argv and produces"),
        ('needs = "build"\n', "needs must be a list"),
        ("needs = [5]\n", "needs[0] must be the name"),
        ('needs = [""]\n', "needs[0] must be the name"),
        ('needs = ["ghost"]\n', "unknown name"),
        ('needs = ["pkg"]\n', "cannot need itself"),
        ("expect_stdout = 5\n", "expect_stdout must be a string"),
        (f'expect_stdout = "{"x" * 2001}"\n', "at most 2000"),
        ('expect_stdout = "{out}/a"\n', "never expanded there"),
        ('artifact = "a.zip"\n', "unknown key(s) ['artifact']"),
    ],
)
def test_new_keys_refuse_bad_forms(tmp_path, extra, fragment):
    write_raw(tmp_path, one(extra))
    with pytest.raises(VerifyConfigError) as exc:
        verify.load(tmp_path)
    message = str(exc.value)
    assert fragment in message
    assert "[[full]] #1" in message and "'pkg'" in message, "the error must name the check"


@pytest.mark.parametrize(
    ("extra", "key"),
    [
        ('kind = "x"\n', "kind"),
        ('produces = "../x"\n', "produces"),
        ("paths = []\n", "paths"),
        ('needs = ["ghost"]\n', "needs"),
        ("expect_stdout = 1\n", "expect_stdout"),
    ],
)
def test_refusals_name_the_key(tmp_path, extra, key):
    write_raw(tmp_path, one(extra))
    with pytest.raises(VerifyConfigError, match=key):
        verify.load(tmp_path)


def test_exactly_two_thousand_characters_of_expect_stdout_are_fine(tmp_path):
    assert (
        len(load_text(tmp_path, one(f'expect_stdout = "{"x" * 2000}"\n')).full[0].expect_stdout)
        == 2000
    )


def test_twenty_globs_are_fine(tmp_path):
    globs = ", ".join(f'"d{i}/**"' for i in range(20))
    assert len(load_text(tmp_path, one(f"paths = [{globs}]\n")).full[0].paths) == 20


def test_forward_reference_is_refused(tmp_path):
    text = (
        '[[full]]\nname = "smoke"\nargv = ["x"]\nneeds = ["build"]\n'
        '[[full]]\nname = "build"\nargv = ["x"]\n'
    )
    write_raw(tmp_path, text)
    with pytest.raises(VerifyConfigError, match="listed after it") as exc:
        verify.load(tmp_path)
    assert "'smoke'" in str(exc.value) and "'build'" in str(exc.value)


def test_cycle_is_refused(tmp_path):
    text = (
        '[[full]]\nname = "a"\nargv = ["x"]\nneeds = ["b"]\n'
        '[[full]]\nname = "b"\nargv = ["x"]\nneeds = ["a"]\n'
    )
    write_raw(tmp_path, text)
    with pytest.raises(VerifyConfigError, match="forward reference or a cycle"):
        verify.load(tmp_path)


def test_needs_do_not_cross_tiers(tmp_path):
    text = '[[fast]]\nname = "build"\nargv = ["x"]\n[[full]]\nname = "smoke"\nargv = ["x"]\nneeds = ["build"]\n'
    write_raw(tmp_path, text)
    with pytest.raises(VerifyConfigError, match=r"not a check of \[\[full\]\]"):
        verify.load(tmp_path)


def test_duplicate_need_is_refused(tmp_path):
    text = '[[full]]\nname = "a"\nargv = ["x"]\n[[full]]\nname = "b"\nargv = ["x"]\nneeds = ["a", "a"]\n'
    write_raw(tmp_path, text)
    with pytest.raises(VerifyConfigError, match="names a check twice"):
        verify.load(tmp_path)


def test_a_recipe_with_new_keys_is_never_trusted_when_invalid(tmp_path, sandbox):
    write_raw(tmp_path, one('produces = "../outside.zip"\n'))
    assert verify.trust_state(tmp_path, tmp_path / "state") == "invalid"
    with pytest.raises(VerifyConfigError):
        verify.trust(tmp_path, tmp_path / "state")


# =================================================================================================================
# writing: render_toml round-trips the new keys
# =================================================================================================================
def test_render_parse_render_round_trips_every_new_key(tmp_path):
    original = load_text(tmp_path, NEW_RECIPE)
    tricky = Check(
        "odd",
        ["x", "{outer}", "{out}x"],
        30,
        ".",
        kind="acceptance",
        produces="dist/{x}.zip",
        paths=("a b/**", "ü/*.py"),
        needs=("build", "smoke"),
        expect_stdout='line "one"\n\tline two \\ ü',
    )
    recipe = Recipe(original.full[:1], [*original.full, tricky], "round trip")
    text = verify.render_toml(recipe)
    again = load_text(tmp_path, text)
    assert again.fast == recipe.fast and again.full == recipe.full
    assert verify.render_toml(Recipe(again.fast, again.full, "round trip")) == text
    # the documented key order after cwd
    block = text.split('name = "build"', 1)[1].split("[[", 1)[0]
    keys = [ln.split(" =", 1)[0] for ln in block.strip().splitlines()]
    assert keys == ["argv", "timeout_s", "cwd", "kind", "produces", "paths"]


def test_write_config_keeps_the_new_keys(tmp_path):
    recipe = load_text(tmp_path, NEW_RECIPE)
    verify.write_config(tmp_path, verify.render_toml(recipe), force=True)
    reread = verify.load(tmp_path)
    assert reread.full == recipe.full
    assert reread.full[1].expect_stdout == "app 1.0" and reread.full[1].needs == ("build",)


def test_editing_a_new_key_changes_the_hash_and_needs_trust_again(tmp_path, sandbox):
    state = tmp_path / "state"
    write_raw(tmp_path, NEW_RECIPE)
    first = verify.trust(tmp_path, state)
    assert verify.trust_state(tmp_path, state) == "trusted"
    for old, new in [
        ('expect_stdout = "app 1.0"', 'expect_stdout = "app 1.1"'),
        ('produces = "{out}/dist/app.zip"', 'produces = "{out}/dist/other.zip"'),
        ('kind = "smoke"', 'kind = "test"'),
        ('paths = ["src/**", "pyproject.toml"]', 'paths = ["src/**"]'),
    ]:
        assert old in NEW_RECIPE
        write_raw(tmp_path, NEW_RECIPE.replace(old, new))
        loaded = verify.load_checked(tmp_path)
        assert loaded.sha256 != first
        assert verify.trust_state(tmp_path, state) == "modified", f"edit of {old!r} kept the trust"


# =================================================================================================================
# {out}
# =================================================================================================================
def test_expand_out_replaces_only_the_exact_token():
    argv = [
        "{out}",
        "--dest={out}/a.zip",
        "{out}x",
        "{outer}",
        "{ out }",
        "{0}",
        "{{x}}",
        "{OUT}",
        "{out",
    ]
    got = verify.expand_out(argv, "D")
    assert got == [
        "D",
        "--dest=D/a.zip",
        "Dx",
        "{outer}",
        "{ out }",
        "{0}",
        "{{x}}",
        "{OUT}",
        "{out",
    ]
    assert argv[0] == "{out}", "the input list is not changed"
    assert verify.expand_out("a {out} b {out}", Path("p")) == "a p b p"


def test_expand_out_is_a_plain_replacement_not_format():
    # an output folder whose name looks like a format field stays exactly that text
    assert verify.expand_out(["{out}/x"], "C:/a {0} {out} %s") == ["C:/a {0} {out} %s/x"]
    assert verify.expand_out(["{x}{y}"], "z") == ["{x}{y}"]


ECHO = "import json, sys; print(json.dumps(sys.argv[1:]))"


def test_run_keeps_literal_braces_and_creates_no_folder_without_the_token(tmp_path, monkeypatch):
    import tempfile

    def no_temp(*a, **k):
        raise AssertionError("a run without {out} must not create a folder")

    monkeypatch.setattr(tempfile, "mkdtemp", no_temp)
    chk = Check("echo", [PY, "-c", ECHO, "{src}", "{outer}", "--x={y}"], 60)
    res = verify.run(tmp_path, [chk])
    assert res.ok, res.results[0].output
    assert json.loads(res.results[0].output) == ["{src}", "{outer}", "--x={y}"]


WRITE_ARTIFACT = (
    "import json, os, stat, sys\n"
    "d = sys.argv[1]\n"
    "os.makedirs(os.path.join(d, 'dist'), exist_ok=True)\n"
    "open(os.path.join(d, 'dist', 'app.zip'), 'wb').write(b'zip')\n"
    "print(json.dumps([d, stat.S_IMODE(os.stat(d).st_mode)]))\n"
)


def test_run_with_out_and_no_out_dir_uses_a_private_folder_and_removes_it(tmp_path):
    chk = py_check("build", WRITE_ARTIFACT, "{out}", produces="{out}/dist/app.zip")
    res = verify.run(tmp_path, [chk])
    assert res.ok, res.results[0].output
    folder, mode = json.loads(res.results[0].output)
    assert "{out}" not in folder and Path(folder).is_absolute()
    if os.name != "nt":
        assert mode == 0o700
    assert not Path(folder).exists(), "the temporary output folder must be removed after the run"
    assert res.results[0].argv == chk.argv, "the result keeps the argv as the recipe wrote it"


def test_run_removes_the_temporary_folder_when_a_check_fails(tmp_path):
    chk = py_check("build", WRITE_ARTIFACT + "sys.exit(3)\n", "{out}")
    res = verify.run(tmp_path, [chk])
    assert res.results[0].rc == 3
    folder = json.loads(res.results[0].output.splitlines()[0])[0]
    assert not Path(folder).exists()


def test_run_with_an_out_dir_uses_it_and_keeps_it(tmp_path):
    out = tmp_path / "runs" / "run 1"
    build = py_check("build", WRITE_ARTIFACT, "{out}", kind="build", produces="{out}/dist/app.zip")
    smoke = py_check(
        "smoke",
        "import sys; print(open(sys.argv[1], 'rb').read().decode())",
        "{out}/dist/app.zip",
        kind="smoke",
        needs=("build",),
        expect_stdout="zip",
    )
    res = verify.run(tmp_path, [build, smoke], out_dir=out)
    assert res.ok, [r.output for r in res.results]
    assert json.loads(res.results[0].output)[0] == str(out)
    artifact = verify.artifact_path(tmp_path, build.produces, out)
    assert artifact == out / "dist" / "app.zip" and artifact.is_file()
    assert verify.artifact_sha256(artifact) == hashlib.sha256(b"zip").hexdigest()
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(out).st_mode) == 0o700


def test_run_refuses_out_checks_when_no_folder_can_be_made(tmp_path, monkeypatch):
    import tempfile

    def broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(tempfile, "mkdtemp", broken)
    plain = py_check("plain", "print('ok')")
    needs_out = py_check("build", WRITE_ARTIFACT, "{out}")
    res = verify.run(tmp_path, [needs_out, plain], stop_on_fail=True)
    first, second = res.results
    assert first.rc == 126 and first.launch_failed and "disk full" in first.output
    assert second.ok, "a check without {out} still runs"


def test_run_with_an_out_dir_that_is_a_file_refuses_without_raising(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    res = verify.run(tmp_path, [py_check("build", WRITE_ARTIFACT, "{out}")], out_dir=blocker)
    assert res.results[0].rc == 126 and res.results[0].launch_failed


# =================================================================================================================
# expect_stdout
# =================================================================================================================
def test_expect_stdout_passes_on_trimmed_equal_output_and_ignores_stderr(tmp_path):
    code = "import sys; sys.stderr.write('warning: noise\\n'); sys.stdout.write('\\n  app 1.0  \\r\\n\\n')"
    res = verify.run(tmp_path, [py_check("smoke", code, expect_stdout="app 1.0")])
    result = res.results[0]
    assert res.ok and result.note == "", result.output
    assert "warning: noise" in result.output, "stderr is still shown in the output tail"


def test_expect_stdout_multiline(tmp_path):
    code = "print('a'); print('b')"
    assert verify.run(tmp_path, [py_check("m", code, expect_stdout="a\nb\n")]).ok


def test_expect_stdout_mismatch_is_a_failure_with_a_note(tmp_path):
    code = "print('a' * 300)"
    res = verify.run(tmp_path, [py_check("smoke", code, expect_stdout="b" * 300)])
    result = res.results[0]
    assert not res.ok and result.rc == 1 and not result.launch_failed
    assert result.note.startswith("stdout did not match")
    assert "a" * 120 in result.note and "a" * 121 not in result.note
    assert "b" * 120 in result.note and "b" * 121 not in result.note
    assert result.output.startswith(result.note)
    assert (
        verify._failure_summary(result)
        == "claude-hr verify: smoke failed (exit 0, stdout did not match)"
    )


def test_expect_stdout_empty_expects_no_output(tmp_path):
    assert verify.run(tmp_path, [py_check("q", "pass", expect_stdout="")]).ok
    res = verify.run(tmp_path, [py_check("q", "print('x')", expect_stdout="")])
    assert res.results[0].note.startswith("stdout did not match")


def test_expect_stdout_is_not_compared_when_the_check_failed(tmp_path):
    res = verify.run(
        tmp_path, [py_check("s", "import sys; print('nope'); sys.exit(4)", expect_stdout="x")]
    )
    assert res.results[0].rc == 4 and res.results[0].note == ""


def test_expect_stdout_refuses_output_beyond_the_cap(tmp_path):
    code = "import sys; sys.stdout.write('x' * (70 * 1024))"
    res = verify.run(tmp_path, [py_check("big", code, expect_stdout="x" * 10)])
    assert res.results[0].rc == 1 and "more than 64 KB" in res.results[0].note


def test_without_expect_stdout_output_is_merged_as_before(tmp_path):
    code = "import sys; print('out'); sys.stdout.flush(); sys.stderr.write('err\\n')"
    result = verify.run(tmp_path, [py_check("plain", code)]).results[0]
    assert result.ok and result.note == ""
    assert result.output.splitlines() == ["out", "err"]


def test_gate_blocks_on_a_stdout_mismatch_and_passes_with_out(tmp_path, sandbox, monkeypatch):
    monkeypatch.delenv(verify.ACTIVE_ENV, raising=False)  # the suite itself may run under a gate
    repo = make_repo(tmp_path / "repo with space", {"code.txt": "1\n"})
    state = tmp_path / "state"
    good = py_check("build", WRITE_ARTIFACT, "{out}", produces="{out}/dist/app.zip")
    bad = py_check("smoke", "print('v2')", expect_stdout="v1")
    verify.write_config(repo, verify.render_toml(Recipe([good], [good], "t")))
    commit_all(repo)
    verify.trust(repo, state)
    out = verify.gate(repo, state)
    assert out.action == "pass", out.reason
    verify.write_config(repo, verify.render_toml(Recipe([good, bad], [good, bad], "t")), force=True)
    commit_all(repo)
    verify.trust(repo, state)
    out = verify.gate(repo, state)
    assert out.action == "block"
    assert "smoke failed (exit 0, stdout did not match)" in out.reason
    assert "expected 'v1', got 'v2'" in out.reason


# =================================================================================================================
# applies
# =================================================================================================================
def test_applies_without_paths_is_always_true():
    assert verify.applies(Check("a", ["x"]), [])
    assert verify.applies(Check("a", ["x"]), ["anything/at/all.txt"])


@pytest.mark.parametrize(
    ("globs", "changed", "expected"),
    [
        (("src/**",), ["src/a.py"], True),
        (("src/**",), ["src/deep/er/a.py"], True),
        (("src/**",), ["srcx/a.py"], False),
        (("src/**",), ["docs/src/a.py"], False),
        (("**/*.py",), ["a.py"], True),
        (("**/*.py",), ["x/y/a.py"], True),
        (("**/*.py",), ["x/y/a.pyc"], False),
        (("*.py",), ["a.py"], True),
        (("*.py",), ["x/a.py"], False),
        (("src/*.py",), ["src/x/a.py"], False),
        (("a?c.txt",), ["abc.txt"], True),
        (("a?c.txt",), ["a/c.txt"], False),
        (("pyproject.toml",), ["pyproject.toml"], True),
        (("pyproject.toml",), ["sub/pyproject.toml"], False),
        (("a+b(1).txt",), ["a+b(1).txt"], True),
        (("docs/**", "src/**"), ["README.md", "src/x"], True),
        (("src/**",), ["src\\win\\a.py"], True),
        (("src/**",), ["./src/a.py"], True),
        (("src/**",), [], False),
    ],
)
def test_applies_with_paths(globs, changed, expected):
    assert verify.applies(Check("c", ["x"], paths=globs), changed) is expected


GLOB_CASES = [
    ("src/**", ["src", "src/a", "src/a/b.py", "srcx/a", "x/src/a"]),
    ("**/*.py", ["a.py", "a/b.py", "a/b.pyc", "a.py/x"]),
    ("*.py", ["a.py", "a/b.py"]),
    ("a?c", ["abc", "a/c", "ac"]),
    ("[ab].txt", ["a.txt", "c.txt", "[ab].txt"]),
    ("[!ab].txt", ["a.txt", "c.txt", "/.txt"]),
    ("[a", ["[a", "a"]),
    ("docs/", ["docs", "docs/x"]),
    ("a+b(1).txt", ["a+b(1).txt", "ab1.txt"]),
    ("**", ["a", "a/b/c"]),
]


@pytest.mark.parametrize(("glob", "paths"), GLOB_CASES)
def test_glob_rules_equal_the_core_fingerprint_module(glob, paths):
    fingerprint = pytest.importorskip("claude_hr.eng.fingerprint")
    for path in paths:
        ours = verify.applies(Check("c", ["x"], paths=(glob,)), [path])
        assert ours == fingerprint.matches(path, [glob]), (glob, path)


# =================================================================================================================
# artifact_path and artifact_sha256
# =================================================================================================================
def test_artifact_sha256_of_a_regular_file_streams_the_whole_file(tmp_path):
    data = os.urandom(3 * 1024 * 1024 + 7)
    f = tmp_path / "a b.bin"
    f.write_bytes(data)
    assert verify.artifact_sha256(f) == hashlib.sha256(data).hexdigest()
    assert verify.artifact_sha256(str(f)) == hashlib.sha256(data).hexdigest()


def test_artifact_sha256_missing_and_directory_are_none(tmp_path):
    assert verify.artifact_sha256(tmp_path / "missing.zip") is None
    assert verify.artifact_sha256(tmp_path) is None
    assert verify.artifact_sha256(tmp_path / "missing" / "deeper") is None


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("this OS refuses to create a symbolic link")


def test_artifact_sha256_symlinks(tmp_path):
    folder = tmp_path / "out"
    (folder / "sub").mkdir(parents=True)
    inside = folder / "sub" / "real.zip"
    inside.write_bytes(b"inside")
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"outside")
    _symlink_or_skip(folder / "leaves.zip", outside)
    (folder / "stays.zip").symlink_to(inside)
    assert verify.artifact_sha256(folder / "leaves.zip") is None
    assert verify.artifact_sha256(folder / "stays.zip") == hashlib.sha256(b"inside").hexdigest()
    (folder / "dangling.zip").symlink_to(folder / "nothing")
    assert verify.artifact_sha256(folder / "dangling.zip") is None


def test_artifact_path_resolves_inside_its_base_only(tmp_path):
    root, out = tmp_path / "repo", tmp_path / "out"
    root.mkdir()
    out.mkdir()
    assert verify.artifact_path(root, "{out}/d/a.zip", out) == out / "d" / "a.zip"
    assert verify.artifact_path(root, "{out}", out) == out
    assert verify.artifact_path(root, "{out}/a.zip", None) is None
    assert verify.artifact_path(root, "dist/a.zip", None) == root / "dist" / "a.zip"
    for bad in ("../x", "/etc/passwd", "C:/x", "dist/{out}/x", "", "a\\b"):
        assert verify.artifact_path(root, bad, out) is None, bad


def test_artifact_path_refuses_a_link_that_leaves_the_repository(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _symlink_or_skip(root / "dist", elsewhere)
    assert verify.artifact_path(root, "dist/a.zip", None) is None


# ---- hostile globs: no catastrophic backtracking, no crash (security review F6) -----------------------------------------


@pytest.mark.parametrize(
    ("glob", "needle"),
    [
        ("**/**/**/z", "more than 2 '**'"),
        ("*a*a*a*a*a*a*a*a*b", "more than 8 wildcards"),
        ("src/[z-a].py", "not a valid glob"),
    ],
)
def test_a_glob_that_is_too_wild_or_does_not_compile_is_refused(tmp_path, glob, needle):
    import re

    with pytest.raises(VerifyConfigError, match=re.escape(needle)):
        load_text(tmp_path, one(f'paths = ["{glob}"]\n'))


def test_matching_a_pathological_glob_is_fast_and_an_invalid_one_matches_nothing():
    import time

    from claude_hr.eng import fingerprint

    long_name = "a" * 300
    started = time.perf_counter()
    for glob in ("*a*a*a*a*a*a*a*b", "**/**/**/**/**/z", "*a*a*a*a*a*a*a*a*a*a*a*a*b"):
        assert not verify.path_matches(long_name, glob)
        assert not fingerprint.matches(long_name, [glob])
        assert not verify.path_matches("a/" * 150, glob)
    assert time.perf_counter() - started < 1.0
    # a class the regex engine refuses neither raises nor matches (a recipe that never went through validation)
    assert not verify.applies(Check("c", ["x"], paths=("src/[z-a].py",)), ["src/b.py"])
    assert not fingerprint.matches("src/b.py", ["src/[z-a].py"])


@pytest.mark.parametrize(
    "glob", ["*a*b*c", "**/x*y*z", "a/**/b/**/c*d", "[ab]*?*[!c]*", "**a*b*/c"]
)
def test_the_backtracking_free_matcher_agrees_with_the_regex(glob):
    from claude_hr.eng import fingerprint

    names = [
        "",
        "a",
        "abc",
        "aXbYc",
        "a/b/c",
        "x/y/xyz",
        "a/q/b/r/cd",
        "ab/c",
        "aab/c",
        "a/b",
        "q/xayz",
        "zzz",
    ]
    regex = verify._glob_regex(glob)
    for name in names:
        expected = regex.fullmatch(name) is not None
        assert verify.path_matches(name, glob) == expected, (glob, name)
        assert fingerprint.matches(name, [glob]) == expected, (glob, name)
