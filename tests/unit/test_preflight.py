"""Tests of preflight.sh, the gate run.sh runs first from the reviewed project's checkout."""

import hashlib
import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PREFLIGHT = REPO / "preflight.sh"

KEY1 = "sk-ant-test-primary-key-0001"
KEY2 = "sk-ant-test-secondary-key-0002"
KEY3 = "sk-ant-test-tertiary-key-0003"
TOKEN = "glpat-test-token-0004"
SERVER = "https://gitlab.example.test"
SECRETS = [KEY1, KEY2, KEY3, TOKEN]
FULL_ENV = {
    "ANTHROPIC_API_KEY": KEY1,
    "ANTHROPIC_API_KEY2": KEY2,
    "ANTHROPIC_API_KEY3": KEY3,
    "GITLAB_TOKEN": TOKEN,
    "CI_SERVER_URL": SERVER,
}
REQUIRED_ENV = {name: FULL_ENV[name] for name in ("ANTHROPIC_API_KEY", "GITLAB_TOKEN", "CI_SERVER_URL")}

# Georgian letters take three bytes each, so the size counts bytes, not characters.
TEXT = "# Review rules\n\nსახელები ქართულად.\n"
SIZE = len(TEXT.encode())
RULES = "# Rules kept under docs\n"
DEFAULT_CAP = 24000
# review.sh exports the text as PR_REVIEWER__EXTRA_INSTRUCTIONS, a newline
# first. Linux starts no program whose single environment string passes
# 131072 bytes: the name with its "=" (32 bytes), that newline and the
# terminating byte leave 131038 bytes for the text.
EXEC_LIMIT_CAP = 131038

# The real tools preflight.sh runs. Each is a stand-in that records its
# arguments and then runs the real tool, so a test can read every argument
# list the script built.
PASSED_THROUGH = ["sha256sum", "wc", "tr"]
# Tools the script must never call: a call to one fails the test.
NEVER_CALLED = ["curl", "git", "python3"]


@dataclass
class Project:
    path: Path
    fakebin: object  # the fakebin fixture of conftest.py


def make_project(fakebin, tmp_path, standins=None) -> Project:
    """A checkout holding REVIEW.md and the paths the refusal tests name, with the tools on PATH.

    standins maps a tool of PASSED_THROUGH to the script of its stand-in, in
    place of the one that runs the real tool, or to None to leave the tool
    off PATH altogether.
    """
    standins = standins or {}
    root = tmp_path / "project"
    root.mkdir()
    (root / "REVIEW.md").write_bytes(TEXT.encode())
    (root / "docs").mkdir()
    (root / "docs" / "rules.md").write_bytes(RULES.encode())
    (root / "adir").mkdir()
    (root / "link.md").symlink_to("REVIEW.md")
    (root / "real-docs").mkdir()
    (root / "real-docs" / "rules.md").write_bytes(RULES.encode())
    (root / "linked-docs").symlink_to("real-docs")
    (root / "dangling.md").symlink_to("nowhere.md")
    # Outside the checkout and present, so only the .. refuses it.
    (tmp_path / "outside.md").write_bytes(RULES.encode())
    for tool in PASSED_THROUGH:
        script = standins.get(tool, f'exec {shlex.quote(fakebin.real(tool))} "$@"')
        if script is not None:
            fakebin.add(tool, script)
    for tool in NEVER_CALLED:
        fakebin.add(tool)
    return Project(root, fakebin)


@pytest.fixture
def project(fakebin, tmp_path):
    """A checkout holding REVIEW.md and the paths the refusal tests name."""
    return make_project(fakebin, tmp_path)


def run_preflight(project, env, *, bash_options=()):
    """Runs bash preflight.sh in the checkout with only env and the fakebin PATH."""
    return subprocess.run(
        [project.fakebin.real("bash"), *bash_options, str(PREFLIGHT)],
        cwd=project.path, env={"PATH": project.fakebin.search_path(), **env},
        capture_output=True, text=True, timeout=60,
    )


def sha12(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()[:12]


def validated_line(shown: str, data: bytes, env: dict) -> str:
    line = (f"preflight.sh: validated instructions={shown} instructions_bytes={len(data)} "
            f"instructions_sha256={sha12(data)}... anthropic_key_sha256={sha12(env['ANTHROPIC_API_KEY'])}... "
            f"gitlab_token_sha256={sha12(env['GITLAB_TOKEN'])}...")
    if env.get("ANTHROPIC_API_KEY2"):
        line += f" anthropic_key2_sha256={sha12(env['ANTHROPIC_API_KEY2'])}..."
    if env.get("ANTHROPIC_API_KEY3"):
        line += f" anthropic_key3_sha256={sha12(env['ANTHROPIC_API_KEY3'])}..."
    return line + "\n"


def error_line(result) -> str:
    """The one stderr line of a refused run, after checking that it is the only output."""
    assert result.returncode == 1, result.stderr
    assert result.stdout == ""
    lines = result.stderr.split("\n")
    assert len(lines) == 2 and lines[1] == "", result.stderr
    assert lines[0].startswith("preflight.sh: ERROR "), result.stderr
    return lines[0]


def assert_passes(result, expected_line: str) -> None:
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout == expected_line


def test_prints_the_exact_validated_line(project):
    result = run_preflight(project, env=FULL_ENV)          # all three keys set
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout == (f"preflight.sh: validated instructions=REVIEW.md instructions_bytes={SIZE} "
        f"instructions_sha256={sha12(TEXT)}... anthropic_key_sha256={sha12(KEY1)}... "
        f"gitlab_token_sha256={sha12(TOKEN)}... anthropic_key2_sha256={sha12(KEY2)}... anthropic_key3_sha256={sha12(KEY3)}...\n")


@pytest.mark.parametrize("key2", [None, "", KEY2], ids=["key2-unset", "key2-empty", "key2-set"])
@pytest.mark.parametrize("key3", [None, "", KEY3], ids=["key3-unset", "key3-empty", "key3-set"])
def test_omits_the_field_of_an_overflow_key_that_is_unset_or_empty(project, key2, key3):
    env = dict(REQUIRED_ENV)
    if key2 is not None:
        env["ANTHROPIC_API_KEY2"] = key2
    if key3 is not None:
        env["ANTHROPIC_API_KEY3"] = key3
    result = run_preflight(project, env)
    assert_passes(result, validated_line("REVIEW.md", TEXT.encode(), env))
    assert ("anthropic_key2_sha256=" in result.stdout) == bool(key2)
    assert ("anthropic_key3_sha256=" in result.stdout) == bool(key3)


# Every path out of the script, the refusals included.
SCENARIOS = {
    "validated": ({}, ()),
    "secondary equals primary": ({"ANTHROPIC_API_KEY2": KEY1}, ()),
    "tertiary equals secondary": ({"ANTHROPIC_API_KEY3": KEY2}, ()),
    "tertiary equals primary": ({"ANTHROPIC_API_KEY3": KEY1}, ()),
    "missing token": ({"GITLAB_TOKEN": ""}, ()),
    "missing server": ({"CI_SERVER_URL": ""}, ()),
    "missing instruction file": ({"REVIEW_INSTRUCTIONS": "missing.md"}, ()),
    "symbolic link": ({"REVIEW_INSTRUCTIONS": "link.md"}, ()),
    "bad cap": ({"REVIEW_INSTRUCTIONS_MAX_BYTES": "abc"}, ()),
    "cap above the exec limit": ({"REVIEW_INSTRUCTIONS_MAX_BYTES": "131039"}, ()),
    "over the cap": ({"REVIEW_INSTRUCTIONS_MAX_BYTES": "1"}, ()),
    "bash -x": ({}, ("-x",)),
    "SHELLOPTS=xtrace": ({"SHELLOPTS": "xtrace"}, ()),
}


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_no_output_contains_a_secret_value(project, scenario):
    change, bash_options = SCENARIOS[scenario]
    result = run_preflight(project, {**FULL_ENV, **change}, bash_options=bash_options)
    # The run must reach the outcome the scenario names, or the check below proves nothing.
    if scenario == "validated":
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("preflight.sh: validated ")
    else:
        assert result.returncode == 1, result.stderr
        assert any(line.startswith("preflight.sh: ERROR ") for line in result.stderr.splitlines())
    for secret in SECRETS:
        assert secret not in result.stdout
        assert secret not in result.stderr
        for tool in PASSED_THROUGH + NEVER_CALLED:
            for call in project.fakebin.calls(tool):
                assert not any(secret in arg for arg in call["argv"]), (tool, call["argv"])


@pytest.mark.parametrize("missing", ["ANTHROPIC_API_KEY", "GITLAB_TOKEN", "CI_SERVER_URL"])
@pytest.mark.parametrize("how", ["unset", "empty"])
def test_fails_on_a_missing_required_variable(project, missing, how):
    env = dict(FULL_ENV)
    if how == "unset":
        del env[missing]
    else:
        env[missing] = ""
    assert error_line(run_preflight(project, env)) == f"preflight.sh: ERROR required env var {missing} is empty or unset"


@pytest.mark.parametrize("pair", [("ANTHROPIC_API_KEY2", "ANTHROPIC_API_KEY"),
                                  ("ANTHROPIC_API_KEY3", "ANTHROPIC_API_KEY2"),
                                  ("ANTHROPIC_API_KEY3", "ANTHROPIC_API_KEY")])
def test_fails_when_two_configured_keys_are_equal(project, pair):
    later, earlier = pair
    env = dict(FULL_ENV)
    env[later] = env[earlier]
    result = run_preflight(project, env)
    line = error_line(result)
    assert f"ERROR {later} equals {earlier};" in line
    assert env[earlier] not in result.stderr


@pytest.mark.parametrize("secondary", [None, ""], ids=["unset", "empty"])
def test_primary_equal_to_tertiary_fails_with_the_secondary_unset(project, secondary):
    env = {**REQUIRED_ENV, "ANTHROPIC_API_KEY3": KEY1}
    if secondary is not None:
        env["ANTHROPIC_API_KEY2"] = secondary
    result = run_preflight(project, env)
    assert "ERROR ANTHROPIC_API_KEY3 equals ANTHROPIC_API_KEY;" in error_line(result)
    assert KEY1 not in result.stderr


def test_names_the_first_equal_pair_in_chain_order(project):
    env = {**REQUIRED_ENV, "ANTHROPIC_API_KEY2": KEY1, "ANTHROPIC_API_KEY3": KEY1}
    assert "ERROR ANTHROPIC_API_KEY2 equals ANTHROPIC_API_KEY;" in error_line(run_preflight(project, env))


@pytest.mark.parametrize("path, reason", [
    ("missing.md", "not found"), ("/etc/hostname", "absolute"), ("../outside.md", ".."),
    ("docs/../REVIEW.md", ".."), ("link.md", "symbolic link"), ("adir", "regular file"),
    # A symbolic link anywhere along the path, not only at its end.
    ("linked-docs/rules.md", "symbolic link"), ("dangling.md", "symbolic link")])
def test_refuses_an_instruction_path(project, path, reason):
    line = error_line(run_preflight(project, {**FULL_ENV, "REVIEW_INSTRUCTIONS": path}))
    # The reason must be the script's words, not a part of the path it repeats.
    assert reason in line.replace(path, "")


def test_refuses_an_absolute_path_even_inside_the_checkout(project):
    path = str(project.path / "REVIEW.md")
    line = error_line(run_preflight(project, {**FULL_ENV, "REVIEW_INSTRUCTIONS": path}))
    assert "absolute" in line.replace(path, "")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
def test_refuses_an_unreadable_file(project):
    (project.path / "REVIEW.md").chmod(0)
    try:
        line = error_line(run_preflight(project, FULL_ENV))
    finally:
        (project.path / "REVIEW.md").chmod(0o644)
    assert "not readable" in line


def test_accepts_a_leading_dot_slash_and_reports_the_path_without_it(project):
    result = run_preflight(project, {**FULL_ENV, "REVIEW_INSTRUCTIONS": "./docs/rules.md"})
    assert_passes(result, validated_line("docs/rules.md", RULES.encode(), FULL_ENV))


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_an_unset_or_empty_instruction_variable_means_review_md(project, value):
    env = dict(FULL_ENV)
    if value is not None:
        env["REVIEW_INSTRUCTIONS"] = value
    assert_passes(run_preflight(project, env), validated_line("REVIEW.md", TEXT.encode(), FULL_ENV))


@pytest.mark.parametrize("name, shown", [
    ("rules..v2.md", "rules..v2.md"),      # two dots inside a name are no .. component
    ("-dash.md", "-dash.md"),              # read as a file, never as an option
    ("with space.md", r"with\ space.md"),  # quoted, so the line keeps one field per value
])
def test_accepts_an_unusual_name_and_quotes_it_in_the_line(project, name, shown):
    (project.path / name).write_bytes(RULES.encode())
    result = run_preflight(project, {**FULL_ENV, "REVIEW_INSTRUCTIONS": name})
    assert_passes(result, validated_line(shown, RULES.encode(), FULL_ENV))


def test_a_path_holding_a_newline_stays_on_one_line(project):
    name = "two\nlines.md"
    (project.path / name).write_bytes(RULES.encode())
    result = run_preflight(project, {**FULL_ENV, "REVIEW_INSTRUCTIONS": name})
    assert_passes(result, validated_line("$'two\\nlines.md'", RULES.encode(), FULL_ENV))
    missing = run_preflight(project, {**FULL_ENV, "REVIEW_INSTRUCTIONS": "no\nsuch.md"})
    assert "not found" in error_line(missing)


@pytest.mark.parametrize("data", [b"\0rules", b"ru\0les", b"rules\0"], ids=["first", "middle", "last"])
def test_refuses_a_file_holding_a_nul_byte(project, data):
    (project.path / "REVIEW.md").write_bytes(data)
    assert "NUL byte" in error_line(run_preflight(project, FULL_ENV))


def sized(size: int) -> bytes:
    """size bytes of text that has fewer characters than bytes."""
    letters, rest = divmod(size, 3)
    return ("ა" * letters + "x" * rest).encode()


@pytest.mark.parametrize("cap", [None, "100"], ids=["default", "set"])
def test_a_file_of_exactly_the_cap_passes_and_one_byte_more_fails(project, cap):
    limit = DEFAULT_CAP if cap is None else int(cap)
    # In a UTF-8 locale a count of characters would let the larger file pass.
    env = {**FULL_ENV, "LC_ALL": "C.UTF-8"}
    if cap is not None:
        env["REVIEW_INSTRUCTIONS_MAX_BYTES"] = cap
    review = project.path / "REVIEW.md"
    review.write_bytes(sized(limit))
    assert_passes(run_preflight(project, env), validated_line("REVIEW.md", sized(limit), env))
    review.write_bytes(sized(limit + 1))
    line = error_line(run_preflight(project, env))
    assert f"is {limit + 1} bytes, over the cap of {limit} bytes" in line


@pytest.mark.parametrize("cap", ["0", "-1", "abc", "24000.5", "08", "1e4", "1234567890",
                                 " 24000", "24000\n", "+24000"])
def test_refuses_a_cap_that_is_not_a_plain_positive_integer(project, cap):   # digits only, no leading zero, at most 9 digits
    line = error_line(run_preflight(project, {**FULL_ENV, "REVIEW_INSTRUCTIONS_MAX_BYTES": cap}))
    assert "REVIEW_INSTRUCTIONS_MAX_BYTES must be" in line


def test_never_evaluates_the_cap_as_arithmetic(project):
    # Bash arithmetic runs a command substitution inside an array index.
    cap = "x[$(:>evaluated)]"
    error_line(run_preflight(project, {**FULL_ENV, "REVIEW_INSTRUCTIONS_MAX_BYTES": cap}))
    assert not (project.path / "evaluated").exists()


def test_accepts_a_cap_of_the_exec_limit_and_a_file_that_size(project):
    env = {**FULL_ENV, "REVIEW_INSTRUCTIONS_MAX_BYTES": str(EXEC_LIMIT_CAP), "LC_ALL": "C.UTF-8"}
    (project.path / "REVIEW.md").write_bytes(sized(EXEC_LIMIT_CAP))
    assert_passes(run_preflight(project, env), validated_line("REVIEW.md", sized(EXEC_LIMIT_CAP), env))


# 999999999 is the largest cap the form check lets through, so the bound refuses it.
@pytest.mark.parametrize("cap", [str(EXEC_LIMIT_CAP + 1), "999999999"])
def test_refuses_a_cap_above_the_exec_limit(project, cap):
    result = run_preflight(project, {**FULL_ENV, "REVIEW_INSTRUCTIONS_MAX_BYTES": cap})
    assert error_line(result) == (
        f"preflight.sh: ERROR REVIEW_INSTRUCTIONS_MAX_BYTES is {cap}, above the bound of {EXEC_LIMIT_CAP} bytes: "
        "the instruction text reaches pr-agent in one environment variable, and Linux refuses to start a program "
        "whose single environment string, name and terminating byte included, passes 131072 bytes")


def test_an_empty_cap_variable_means_the_default(project):
    env = {**FULL_ENV, "REVIEW_INSTRUCTIONS_MAX_BYTES": "", "LC_ALL": "C.UTF-8"}
    review = project.path / "REVIEW.md"
    review.write_bytes(sized(DEFAULT_CAP))
    assert_passes(run_preflight(project, env), validated_line("REVIEW.md", sized(DEFAULT_CAP), env))
    review.write_bytes(sized(DEFAULT_CAP + 1))
    assert f"over the cap of {DEFAULT_CAP} bytes" in error_line(run_preflight(project, env))


@pytest.mark.parametrize("how", ["bash -x", "SHELLOPTS=xtrace"])
def test_refuses_xtrace(project, how):
    env = dict(FULL_ENV)
    options = []
    if how == "bash -x":
        options = ["-x"]
    else:
        env["SHELLOPTS"] = "xtrace"
    result = run_preflight(project, env, bash_options=options)
    assert result.returncode == 1
    assert result.stdout == ""
    # The shell's own trace lines come first; the refusal is the one error line.
    [line] = [line for line in result.stderr.splitlines() if line.startswith("preflight.sh: ERROR")]
    assert "xtrace" in line
    for tool in PASSED_THROUGH:
        assert project.fakebin.calls(tool) == []


def test_checks_in_the_order_of_the_gate(project):
    # Every check fails at the start; each step mends the one that fired.
    (project.path / "REVIEW.md").unlink()
    (project.path / "docs" / "nul.md").write_bytes(b"abc\0defgh")
    env = {"ANTHROPIC_API_KEY2": KEY2, "ANTHROPIC_API_KEY3": KEY2, "REVIEW_INSTRUCTIONS_MAX_BYTES": "abc"}
    steps = [
        ({}, "preflight.sh: ERROR required env var ANTHROPIC_API_KEY is empty or unset"),
        ({"ANTHROPIC_API_KEY": KEY1}, "preflight.sh: ERROR required env var GITLAB_TOKEN is empty or unset"),
        ({"GITLAB_TOKEN": TOKEN}, "preflight.sh: ERROR required env var CI_SERVER_URL is empty or unset"),
        ({"CI_SERVER_URL": SERVER}, "ANTHROPIC_API_KEY3 equals ANTHROPIC_API_KEY2;"),
        ({"ANTHROPIC_API_KEY3": KEY3}, "not found"),
        ({"REVIEW_INSTRUCTIONS": "docs/nul.md"}, "REVIEW_INSTRUCTIONS_MAX_BYTES must be"),
        # The bound refuses the cap itself, so it fires on a file far below it.
        ({"REVIEW_INSTRUCTIONS_MAX_BYTES": "131039"}, "above the bound of 131038 bytes"),
        # The size is checked before the NUL scan, so the scan reads at most the cap.
        ({"REVIEW_INSTRUCTIONS_MAX_BYTES": "5"}, "over the cap of 5 bytes"),
        ({"REVIEW_INSTRUCTIONS_MAX_BYTES": "24000"}, "NUL byte"),
    ]
    for change, expected in steps:
        env.update(change)
        line = error_line(run_preflight(project, env))
        if expected.startswith("preflight.sh:"):
            assert line == expected
        else:
            assert expected in line
    env["REVIEW_INSTRUCTIONS"] = "docs/rules.md"
    assert_passes(run_preflight(project, env), validated_line("docs/rules.md", RULES.encode(), env))


# ---- a tool that fails -------------------------------------------------------

NUL_SCAN = "preflight.sh: ERROR could not scan instruction file REVIEW.md for NUL bytes with tr -d and wc -c"
BYTE_COUNT = "preflight.sh: ERROR could not count the bytes of instruction file REVIEW.md with wc -c"
FILE_PREFIX = "preflight.sh: ERROR could not take the sha256 prefix of instruction file REVIEW.md with sha256sum"


def secret_prefix(name: str) -> str:
    return f"preflight.sh: ERROR could not take the sha256 prefix of {name} with sha256sum"


# (tool, the call of it that goes wrong, how, the one error line). With
# FULL_ENV the script calls wc for the size check and then in the NUL scan,
# tr once in the NUL scan, and sha256sum for the instruction file, then
# ANTHROPIC_API_KEY, GITLAB_TOKEN, ANTHROPIC_API_KEY2 and ANTHROPIC_API_KEY3.
# A call of None leaves the tool off PATH.
FAILING_TOOLS = {
    "tr fails in the NUL scan": ("tr", 1, "fails", NUL_SCAN),
    "tr is missing": ("tr", None, None, NUL_SCAN),
    "wc fails in the size check": ("wc", 1, "fails", BYTE_COUNT),
    "wc prints no count in the size check": ("wc", 1, "garbage", BYTE_COUNT),
    "wc fails in the NUL scan": ("wc", 2, "fails", NUL_SCAN),
    "sha256sum fails on the instruction file": ("sha256sum", 1, "fails", FILE_PREFIX),
    "sha256sum fails on ANTHROPIC_API_KEY": ("sha256sum", 2, "fails", secret_prefix("ANTHROPIC_API_KEY")),
    "sha256sum fails on GITLAB_TOKEN": ("sha256sum", 3, "fails", secret_prefix("GITLAB_TOKEN")),
    "sha256sum prints no digest on GITLAB_TOKEN": ("sha256sum", 3, "garbage", secret_prefix("GITLAB_TOKEN")),
    "sha256sum fails on ANTHROPIC_API_KEY2": ("sha256sum", 4, "fails", secret_prefix("ANTHROPIC_API_KEY2")),
    "sha256sum fails on ANTHROPIC_API_KEY3": ("sha256sum", 5, "fails", secret_prefix("ANTHROPIC_API_KEY3")),
}


def failing_standin(fakebin, counter: Path, tool: str, call: int, how: str) -> str:
    """The script of a stand-in that runs the real tool, except on its call-th call.

    That call reads its whole input, then either writes a line on stderr and
    exits 1 (how "fails") or prints a line that is no answer of the tool and
    exits 0 (how "garbage"). counter is the file that counts the calls.
    """
    quoted = shlex.quote(str(counter))
    if how == "fails":
        answer = f"printf '%s: failing on purpose\\n' {shlex.quote(tool)} >&2\n    exit 1"
    else:
        answer = "printf 'not an answer\\n'\n    exit 0"
    return f"""\
count=0
if [ -f {quoted} ]; then
    read -r count < {quoted}
fi
count=$((count + 1))
printf '%s\\n' "$count" > {quoted}
if [ "$count" -eq {call} ]; then
    {shlex.quote(fakebin.real("cat"))} > /dev/null
    {answer}
fi
exec {shlex.quote(fakebin.real(tool))} "$@"
"""


@pytest.mark.parametrize("case", FAILING_TOOLS)
def test_a_failing_tool_ends_the_run_with_one_error_line_naming_the_step(fakebin, tmp_path, case):
    tool, call, how, expected = FAILING_TOOLS[case]
    script = None if call is None else failing_standin(fakebin, tmp_path / f"{tool}-calls", tool, call, how)
    project = make_project(fakebin, tmp_path, {tool: script})
    result = run_preflight(project, FULL_ENV)
    assert result.returncode == 1, result.stderr
    assert result.stdout == ""
    # The tool's own complaint may come first; the refusal is the one error line, and the last line.
    lines = result.stderr.splitlines()
    assert [line for line in lines if line.startswith("preflight.sh: ERROR")] == [expected], result.stderr
    assert lines[-1] == expected
    if call is not None:
        # The run stopped at the call that went wrong, so the step named is the one the case plans.
        assert len(project.fakebin.calls(tool)) == call
    for secret in SECRETS:
        assert secret not in result.stdout
        assert secret not in result.stderr
        for name in PASSED_THROUGH + NEVER_CALLED:
            if name in project.fakebin:
                for recorded in project.fakebin.calls(name):
                    assert not any(secret in arg for arg in recorded["argv"]), (name, recorded["argv"])
