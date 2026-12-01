"""Tests of review.sh, which runs one pr-agent review on the chosen reviewer key.

review.sh is run as run.sh runs it, `bash <home>/review.sh <python>`, from a
checkout that holds the instruction file. <python> is the interpreter of a
virtual environment whose site-packages hold the fake pr-agent of
tests/fake_pr_agent (the reviewer_python fixture); the fake appends one JSON
line per run to a log the test reads (its module docstring).

<home> is this test's copy of PR_AGENT_CI_HOME: the shipped review.sh and
base.toml, and as keychain/ the copy the keychain_copy fixture (conftest.py)
makes, whose probe sends to the loopback stand-in (tests/standin.py). No test
runs the shipped keychain/. A case that needs choose_key.py to answer
something it never would replaces choose_key.py in that copy.

Every child environment is built from nothing but what the test sets: PATH
from the fakebin fixture, holding python3, git, curl and touch stand-ins that
expect no call and no real tool at all; the CI variables; synthetic keys and token;
the fake's log. So no developer key, token or proxy reaches a child. Every
run is checked: no secret value reaches stdout, stderr, the stand-in's record
or the fake's log, and no command was looked up on PATH in vain.
"""

import hashlib
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
REVIEW_SH = REPO / "review.sh"
FAKE_PR_AGENT = REPO / "tests" / "fake_pr_agent"

K1, K2, K3 = "ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY2", "ANTHROPIC_API_KEY3"
KEY1 = "test-review-primary-key-5c1a90"
KEY2 = "test-review-secondary-key-82e4d7"
KEY3 = "test-review-tertiary-key-0f9b36"
KEYS = {K1: KEY1, K2: KEY2, K3: KEY3}
TOKEN = "test-review-gitlab-token-a47c21"
SECRETS = [KEY1, KEY2, KEY3, TOKEN]

SERVER = "https://gitlab.example"
PROJECT_URL = "https://gitlab.example/g/p"
PROJECT_ID = "42"
IID = "7"
PR_URL = "https://gitlab.example/g/p/-/merge_requests/7"

# Georgian letters take three bytes each in UTF-8.
TEXT = "# Review rules\n\nსახელები ქართულად.\n"
RULES = "# Rules kept under docs\n"
VERSION_LINE = "review.sh: pr-agent version 0.51.0"
NOT_A_KEY_LINE = ("review.sh: choose_key.py named none of the three reviewer key variables (exit status {}); "
                  "running on the primary key")
EMPTY_KEY_LINE = "review.sh: choose_key.py named {}, which is empty or unset; running on the primary key"

# How long a test waits for one run: up to three probes, each with the copy's
# 60 s timeout (the keychain_copy default), so no delay of a process can fail
# a case whose stand-in answers.
RUN_WAIT_SECONDS = 400

# Stand-in answers to the probe, by the class the probe reads from each
# (tests/unit/test_choose_key.py holds the full set).
CREDIT_BALANCE_MESSAGE = (
    "Your credit balance is too low to access the Anthropic API. Please go to Plans and Billing to purchase credits."
)
ANSWERS = {
    "usable": {"status": 200},
    "exhausted credits": {"status": 400, "body": {"type": "error", "error": {
        "type": "invalid_request_error", "message": CREDIT_BALANCE_MESSAGE}}},
    "rejected": {"status": 403, "body": {"type": "error", "error": {
        "type": "permission_error", "message": "The test key may not call the Messages API."}}},
}


def sha12(value: str | bytes) -> str:
    if isinstance(value, str):
        value = value.encode()
    return hashlib.sha256(value).hexdigest()[:12]


@dataclass(frozen=True)
class Reviewer:
    venv: Path
    python: Path


@pytest.fixture(scope="session")
def reviewer_python(tmp_path_factory):
    """A virtual environment made without pip whose site-packages hold the fake pr-agent.

    Its pr_agent package and pr_agent-0.51.0.dist-info are copies of
    tests/fake_pr_agent, so `<python> -I -m pr_agent.cli` runs the fake and
    importlib.metadata reports pr-agent 0.51.0.
    """
    venv = tmp_path_factory.mktemp("reviewer") / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True)
    python = venv / "bin" / "python"
    purelib = subprocess.run(
        [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    for name in ("pr_agent", "pr_agent-0.51.0.dist-info"):
        shutil.copytree(FAKE_PR_AGENT / name, Path(purelib) / name, ignore=shutil.ignore_patterns("__pycache__"))
    return Reviewer(venv, python)


def write_shadow(directory: Path) -> None:
    """Writes a second pr_agent package and a pr-agent 9.9.9 distribution into directory."""
    shutil.copytree(FAKE_PR_AGENT / "pr_agent", directory / "pr_agent", ignore=shutil.ignore_patterns("__pycache__"))
    dist_info = directory / "pr_agent-9.9.9.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: pr-agent\nVersion: 9.9.9\n")


def make_shadow_pr_agent(tmp_path: Path) -> Path:
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    write_shadow(shadow)
    return shadow


def write_choose_key(keychain: Path, stdout: str, status: int) -> None:
    """Replaces the copy's choose_key.py with one that prints stdout and exits with status."""
    (keychain / "choose_key.py").write_text(
        "import sys\n"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.exit({status})\n"
    )


@dataclass
class Review:
    returncode: int
    stdout: str
    stderr: str
    events: list
    requests: list

    @property
    def anthropic_requests(self) -> list:
        return [entry for entry in self.requests if entry["path"] == "/v1/messages"]

    def probed(self) -> list:
        """The keys the probe sent, oldest first, as their variable names."""
        names = {sha12(value): name for name, value in KEYS.items()}
        return [names.get(entry["key_sha256"], entry["key_sha256"]) for entry in self.anthropic_requests]

    def stderr_lines(self) -> list:
        return self.stderr.splitlines()


@pytest.fixture
def review(tmp_path, fakebin, standin, keychain_copy, reviewer_python):
    """A factory: review(**case) runs this test's copy of review.sh once and returns a Review.

    The case: primary, secondary and tertiary name the class the stand-in
    gives each key ("usable", "exhausted credits", "rejected"), None leaving
    its variable unset; instructions is the text of REVIEW.md, None for no
    file; env adds variables, None removing one; cwd_has_shadow writes a
    second pr_agent into the checkout; choose_key=(stdout, status) replaces
    the copy's choose_key.py; python is the argument list after review.sh,
    by default the reviewer's interpreter; bash_options go before the script.
    """
    home = tmp_path / "pr-agent-ci"
    home.mkdir()
    for name in ("review.sh", "base.toml"):
        shutil.copyfile(REPO / name, home / name)
    shutil.copytree(keychain_copy(standin), home / "keychain")
    # Each expects no call: review.sh calls only the Python it is given, and
    # touch is what a test's instruction text runs if it is ever evaluated.
    for tool in ("python3", "git", "curl", "touch"):
        fakebin.add(tool)
    runs = 0

    def run(*, primary="usable", secondary="usable", tertiary="usable", instructions=TEXT, env=None,
            cwd_has_shadow=False, choose_key=None, python=None, bash_options=()):
        nonlocal runs
        runs += 1
        assert (home / "review.sh").read_bytes() == REVIEW_SH.read_bytes()
        checkout = tmp_path / f"checkout-{runs}"
        checkout.mkdir()
        if instructions is not None:
            (checkout / "REVIEW.md").write_bytes(instructions.encode())
        (checkout / "docs").mkdir()
        (checkout / "docs" / "rules.md").write_bytes(RULES.encode())
        if cwd_has_shadow:
            write_shadow(checkout)
        if choose_key is not None:
            write_choose_key(home / "keychain", *choose_key)
        classes = {K1: primary, K2: secondary, K3: tertiary}
        standin.load({
            "token": TOKEN, "project": PROJECT_ID, "mr_iid": IID,
            "anthropic": {KEYS[name]: [ANSWERS[value]] for name, value in classes.items() if value is not None},
        })
        log = tmp_path / f"pr-agent-{runs}.jsonl"
        environment = {
            "PATH": fakebin.search_path(),
            "PR_AGENT_CI_HOME": str(home),
            "CI_SERVER_URL": SERVER,
            "CI_MERGE_REQUEST_PROJECT_URL": PROJECT_URL,
            "CI_MERGE_REQUEST_IID": IID,
            "GITLAB_TOKEN": TOKEN,
            "FAKE_PR_AGENT_LOG": str(log),
            "no_proxy": "*",
            "NO_PROXY": "*",
        }
        environment.update({name: KEYS[name] for name, value in classes.items() if value is not None})
        for name, value in (env or {}).items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        arguments = [str(reviewer_python.python)] if python is None else python
        completed = subprocess.run(
            [fakebin.real("bash"), *bash_options, str(home / "review.sh"), *arguments],
            cwd=checkout, env=environment, capture_output=True, timeout=RUN_WAIT_SECONDS,
        )
        log_text = log.read_text(encoding="utf-8") if log.exists() else ""
        result = Review(
            returncode=completed.returncode,
            stdout=completed.stdout.decode(errors="backslashreplace"),
            stderr=completed.stderr.decode(errors="backslashreplace"),
            events=[json.loads(line) for line in log_text.splitlines()],
            requests=standin.requests(),
        )
        record = json.dumps(result.requests)
        for secret in SECRETS:
            assert secret not in result.stdout, "a secret value reached stdout"
            assert secret not in result.stderr, "a secret value reached stderr"
            assert secret not in record, "a secret value reached the stand-in's record"
            assert secret not in log_text, "a secret value reached the fake's log"
        # review.sh needs no tool from PATH; a lookup there fails in vain.
        assert "command not found" not in result.stderr, result.stderr
        return result

    return run


def assert_runs_on(event: dict, value: str) -> None:
    """pr-agent saw value as its key under both names and no overflow key."""
    assert event["ANTHROPIC__KEY"] == {"set": True, "sha": sha12(value)}
    assert event["ANTHROPIC_API_KEY"] == {"set": True, "sha": sha12(value)}
    assert event["ANTHROPIC_API_KEY2"] == {"set": False, "sha": None}
    assert event["ANTHROPIC_API_KEY3"] == {"set": False, "sha": None}


def error_line(result: Review) -> str:
    """The one stderr line of a refused run, after checking that it ran nothing."""
    assert result.returncode == 1, result.stderr
    assert result.events == []
    assert result.anthropic_requests == []
    lines = result.stderr_lines()
    assert len(lines) == 1 and lines[0].startswith("review.sh: ERROR "), result.stderr
    return lines[0]


# ---- one review: the command line, the key, the text and the exit status -----


def test_runs_review_once_with_exactly_this_command_line(review):
    events = review().events
    assert len(events) == 1
    assert events[0]["argv"] == ["--pr_url=https://gitlab.example/g/p/-/merge_requests/7", "review"]


def test_the_reviewer_is_imported_from_the_given_python_only(review, tmp_path, reviewer_python):
    shadow = make_shadow_pr_agent(tmp_path)                # a second pr_agent package
    result = review(env={"PYTHONPATH": str(shadow)}, cwd_has_shadow=True)
    [event] = result.events
    assert Path(event["file"]).resolve().is_relative_to(reviewer_python.venv.resolve())
    assert event["isolated"] == 1
    assert result.stderr_lines()[0] == VERSION_LINE          # never the shadow's 9.9.9


def test_exports_the_settings_pr_agent_needs(review, tmp_path):
    e = review().events[0]
    home = tmp_path / "pr-agent-ci"
    assert e["CONFIG__GIT_PROVIDER"] == "gitlab" and e["GITLAB__URL"] == "https://gitlab.example"
    assert e["LITELLM__DROP_PARAMS"] == "true" and e["PR_REVIEWER__PUBLISH_ERROR_DETAILS"] == "true"
    assert e["PR_AGENT_EXTRA_CONFIG_URL"] == f"{home}/base.toml"
    assert e["GITLAB__PERSONAL_ACCESS_TOKEN"] == {"set": True, "sha": sha12(TOKEN)}


def test_a_usable_primary_key_takes_the_round(review):
    result = review()
    assert_runs_on(result.events[0], KEY1)
    assert result.probed() == [K1]


def test_gives_pr_agent_the_chosen_key_and_hides_the_others(review):
    result = review(primary="exhausted credits", secondary="usable")
    e = result.events[0]
    assert e["ANTHROPIC__KEY"]["sha"] == sha12(KEY2) and e["ANTHROPIC_API_KEY"]["sha"] == sha12(KEY2)
    assert e["ANTHROPIC_API_KEY2"]["set"] is False and e["ANTHROPIC_API_KEY3"]["set"] is False
    assert result.probed() == [K1, K2]


def test_with_no_usable_key_pr_agent_still_runs_on_the_primary(review):
    result = review(primary="exhausted credits", secondary="rejected", tertiary="exhausted credits")
    assert result.returncode == 0, result.stderr
    [event] = result.events
    assert_runs_on(event, KEY1)
    assert result.probed() == [K1, K2, K3]
    assert any(line.startswith("choose_key.py: reviewer key: none ") for line in result.stderr_lines())


def test_the_instruction_text_arrives_unevaluated(review, tmp_path):
    marker = tmp_path / "evaluated"
    text = f'Rule "one": $(touch {marker}) and `touch {marker}`; ქართული; \\n stays two characters\n\n'
    e = review(instructions=text).events[0]
    assert e["instructions"] == "\n" + text.rstrip("\n")   # trailing newlines dropped, one newline put before it
    assert not marker.exists()


# Evaluation probes that need no tool from PATH: a redirection creates the
# marker, so an evaluation leaves it behind whatever PATH holds. The first
# text has no quote or backslash, so even an eval inside double quotes would
# run it whole; the second carries the characters a shell treats specially.
@pytest.mark.parametrize("tail", ["\n", " 'single' \"double\" \\ $HOME ${PATH} * ? [a] ~ ! # end\n"],
                         ids=["plain", "special characters"])
def test_an_instruction_text_that_would_write_a_file_arrives_unevaluated(review, tmp_path, tail):
    markers = [tmp_path / f"evaluated-{number}" for number in range(3)]
    text = f"$(: >{markers[0]}) `: >{markers[1]}` ${{x[$(: >{markers[2]})]}}{tail}"
    result = review(instructions=text)
    assert [marker.exists() for marker in markers] == [False] * 3
    [event] = result.events
    assert event["instructions"] == "\n" + text.rstrip("\n")


def test_the_exit_status_is_pr_agents(review):
    result = review(env={"FAKE_PR_AGENT_EXIT": "37"})
    assert result.returncode == 37
    assert len(result.events) == 1


def test_prints_the_installed_pr_agent_version(review):
    lines = review().stderr_lines()
    assert lines[0] == VERSION_LINE
    assert lines.count(VERSION_LINE) == 1


@pytest.mark.parametrize("case", [
    {},
    {"primary": "exhausted credits", "secondary": "usable"},
    {"primary": "exhausted credits", "secondary": "rejected", "tertiary": "exhausted credits"},
    {"env": {"FAKE_PR_AGENT_EXIT": "1"}},
], ids=["primary", "secondary", "no usable key", "pr-agent fails"])
def test_no_output_contains_a_secret_value(review, case):
    result = review(**case)                                 # the fixture checks every output for each secret
    assert len(result.events) == 1
    assert KEY1 not in result.stderr + result.stdout and TOKEN not in result.stderr + result.stdout


@pytest.mark.parametrize("how", ["bash -x", "SHELLOPTS=xtrace"])
def test_refuses_xtrace(review, how):
    if how == "bash -x":
        result = review(bash_options=["-x"])
    else:
        result = review(env={"SHELLOPTS": "xtrace"})
    assert result.returncode == 1
    assert result.events == [] and result.anthropic_requests == []
    assert ("review.sh: ERROR refusing to run with xtrace (set -x) on, it would print secret values"
            in result.stderr_lines())


# ---- the instruction file ----------------------------------------------------


@pytest.mark.parametrize("value, expected", [
    (None, TEXT),
    ("", TEXT),
    ("REVIEW.md", TEXT),
    ("./REVIEW.md", TEXT),
    ("docs/rules.md", RULES),
    ("./docs/rules.md", RULES),
], ids=["unset", "empty", "REVIEW.md", "./REVIEW.md", "docs/rules.md", "./docs/rules.md"])
def test_reads_the_instruction_file_as_preflight_does(review, value, expected):
    e = review(env={"REVIEW_INSTRUCTIONS": value}).events[0]
    assert e["instructions"] == "\n" + expected.rstrip("\n")


def test_an_unreadable_instruction_file_stops_before_any_probe(review):
    line = error_line(review(instructions=None))
    assert line == "review.sh: ERROR cannot read the instruction file REVIEW.md"


# Dropping one leading ./ never changes the file a relative path names, except
# for .//<path>, which the rule turns into the absolute path preflight.sh
# refuses; the message shows the path as the rule leaves it.
@pytest.mark.parametrize("value, shown", [
    ("./missing.md", "missing.md"),
    (".//docs/rules.md", "/docs/rules.md"),
])
def test_names_the_instruction_file_it_cannot_read_as_preflight_does(review, value, shown):
    line = error_line(review(env={"REVIEW_INSTRUCTIONS": value}))
    assert line == f"review.sh: ERROR cannot read the instruction file {shown}"


# ---- the key choice's output -------------------------------------------------


def test_a_replaced_choice_of_a_configured_key_is_taken(review):
    result = review(choose_key=("ANTHROPIC_API_KEY3\n", 0))
    assert_runs_on(result.events[0], KEY3)
    assert not any(line.startswith("review.sh: choose_key.py") for line in result.stderr_lines())


@pytest.mark.parametrize("stdout, status", [
    ("ANTHROPIC_API_KEY2\n", 1),                 # the right shape from a failed run
    ("ANTHROPIC_API_KEY2\n", 3),
    ("ANTHROPIC_API_KEY2", 0),                   # no newline
    ("ANTHROPIC_API_KEY2\n\n", 0),               # one newline too many
    (" ANTHROPIC_API_KEY2\n", 0),
    ("anthropic_api_key2\n", 0),
    ("ANTHROPIC_API_KEY4\n", 0),
    ("ANTHROPIC__KEY\n", 0),
    ("PATH\n", 0),
    ("ANTHROPIC_API_KEY2\nANTHROPIC_API_KEY3\n", 0),
    ("", 0),
    (KEY2 + "\n", 0),                            # a mistaken choice that prints the key itself
])
def test_a_choice_that_is_not_exactly_one_key_name_runs_on_the_primary(review, stdout, status):
    result = review(choose_key=(stdout, status))
    assert result.returncode == 0, result.stderr
    assert_runs_on(result.events[0], KEY1)
    assert result.stderr_lines().count(NOT_A_KEY_LINE.format(status)) == 1


@pytest.mark.parametrize("name", ["x", "ANTHROPIC_API_KEY2"])
@pytest.mark.parametrize("command", [": >{}", "touch {}"], ids=["redirection", "touch"])
def test_a_subscripted_choice_is_never_evaluated(review, tmp_path, name, command):
    # The redirection writes the marker with no tool from PATH; touch would
    # call the stand-in, which fails the test.
    marker = tmp_path / "evaluated"
    result = review(choose_key=(f"{name}[$({command.format(marker)})]\n", 0))
    assert not marker.exists()
    assert_runs_on(result.events[0], KEY1)
    assert result.stderr_lines().count(NOT_A_KEY_LINE.format(0)) == 1


def test_a_choice_of_an_unset_overflow_key_runs_on_the_primary(review):
    result = review(tertiary=None, choose_key=("ANTHROPIC_API_KEY3\n", 0))
    assert_runs_on(result.events[0], KEY1)
    assert result.stderr_lines().count(EMPTY_KEY_LINE.format(K3)) == 1


# ---- refusals ----------------------------------------------------------------


@pytest.mark.parametrize("name", ["PR_AGENT_CI_HOME", "CI_SERVER_URL", "CI_MERGE_REQUEST_PROJECT_URL",
                                  "CI_MERGE_REQUEST_IID", "GITLAB_TOKEN", "ANTHROPIC_API_KEY"])
@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_refuses_to_run_without_a_required_variable(review, name, value):
    line = error_line(review(env={name: value}))
    assert line == f"review.sh: ERROR required env var {name} is empty or unset"


@pytest.mark.parametrize("arguments", [[], ["python3"], ["relative/bin/python"], ["/usr/bin/python3", "extra"]],
                         ids=["none", "a bare name", "a relative path", "two"])
def test_refuses_anything_but_one_absolute_python_path(review, arguments):
    line = error_line(review(python=arguments))
    assert line == "review.sh: ERROR usage: review.sh <absolute path of a Python that has pr-agent>"


def test_a_python_without_pr_agent_stops_before_any_probe(review, tmp_path):
    bare = tmp_path / "bare-venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(bare)], check=True, capture_output=True)
    result = review(python=[str(bare / "bin" / "python")])
    assert result.returncode == 1
    assert result.events == [] and result.anthropic_requests == []
    assert result.stderr_lines()[-1] == "review.sh: ERROR the Python given has no pr-agent distribution"
    assert not any(line.startswith("review.sh: pr-agent version") for line in result.stderr_lines())
