"""Tests of run.sh, the run sequence around one pr-agent review.

run.sh is run as bootstrap.sh runs it, `bash <home>/run.sh` with
PR_AGENT_CI_HOME=<home>, from a checkout that holds the instruction file.
<home> is this test's copy of PR_AGENT_CI_HOME: the shipped run.sh,
review.sh, preflight.sh, skip/, requirements.txt and base.toml, and as
keychain/ the copy the keychain_copy fixture (conftest.py) makes, whose probe
sends to the loopback stand-in. No test runs the shipped keychain/.

Three stand-ins take the place of what run.sh reaches beyond those files:

- git, a fakebin stand-in, answers exactly the calls skip/decide_skip.py's
  docstring lists, for the commits of the case; any other call exits 99 and
  fails the test.
- python3, a fakebin stand-in, records every call: its arguments, the value
  of each name in RECORDED (in the fakebin call record) and the program it
  was started as (in a log of its own). For `-I -m venv <dir>` it creates
  <dir>/bin/python as a copy of itself, so every later call of that
  environment's Python reaches the stand-in too. `-I -m pip ...` exits 0,
  or the case's status. A call the case answers itself (answers=) prints
  the planned stdout and exits with the planned status. Any other call that
  starts with -I is handed by exec to reviewer_python, a virtual environment
  whose site-packages hold the fake pr-agent of tests/fake_pr_agent.
  choose_key.py starts the probe with its own interpreter, reviewer_python,
  so the probe runs outside the stand-in python3.
- tests/standin.py is GitLab and Anthropic: reviewed_commit.py reads the
  merge request's notes there, and the probe sends there.

Every child environment is built from nothing but what the test sets: PATH
holds the stand-ins (curl and rm among them, expecting no call) and, as real
tools, only bash, env, sha256sum, wc and tr, the tools run.sh and
preflight.sh call; the stand-ins reach any other real tool by its absolute
path. Every run is checked: no secret value reaches stdout, stderr, an
argument list, the stand-in's record or the fake pr-agent's log, and no
command was looked up on PATH in vain.
"""

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FAKE_PR_AGENT = REPO / "tests" / "fake_pr_agent"
# The shipped files a run reads, copied into each test's home.
SHIPPED = ["run.sh", "review.sh", "preflight.sh", "requirements.txt", "base.toml",
           "skip/reviewed_commit.py", "skip/decide_skip.py"]
# The real tools run.sh, preflight.sh and review.sh call through PATH.
REAL_TOOLS = ["bash", "env", "sha256sum", "wc", "tr"]
# Stand-ins for tools no step may call: a call fails the test. bootstrap.sh
# owns the removal of the home directory, so run.sh never calls rm.
NEVER_CALLED = ["curl", "rm"]

K1, K2, K3 = "ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY2", "ANTHROPIC_API_KEY3"
KEY1 = "test-run-primary-key-3e7d05"
KEY2 = "test-run-secondary-key-c90a18"
KEY3 = "test-run-tertiary-key-6b2f4e"
KEYS = {K1: KEY1, K2: KEY2, K3: KEY3}
TOKEN = "test-run-gitlab-token-d81f62"
SECRETS = [KEY1, KEY2, KEY3, TOKEN]
# The variables the python3 stand-in records for each call.
RECORDED = [K1, K2, K3, "GITLAB_TOKEN", "REVIEW_INSTRUCTIONS"]

SERVER = "https://gitlab.example"
PROJECT_URL = "https://gitlab.example/g/p"
PROJECT_ID = "42"
IID = "7"
PR_URL = "https://gitlab.example/g/p/-/merge_requests/7"
TARGET = "main"
REVIEWED = "a" * 40
DIFF_BASE = "b" * 40
MERGE = "e" * 40

TEXT = "# Review rules\n\nსახელები ქართულად.\n"
RULES = "# Rules kept under docs\n"

# pr-agent's record note (skip/reviewed_commit.py's docstring), written by the
# token's user, holding REVIEWED for the target branch.
USER = {"id": 1, "username": "reviewer-bot"}
RECORD_NOTE = {
    "id": 100,
    "author": {"id": USER["id"]},
    "created_at": "2026-11-30T10:00:00Z",
    "body": "<!-- pr-agent:unchanged-diff -->\n"
            f"<!-- pr-agent:unchanged-diff:review {'d' * 64} {REVIEWED} {TARGET} -->",
}

# How long a test waits for one run: a few Python processes and up to three
# probes, each with the copy's 60 s timeout (the keychain_copy default).
RUN_WAIT_SECONDS = 400
UNEXPECTED_STATUS = 99

CREDIT_BALANCE_MESSAGE = (
    "Your credit balance is too low to access the Anthropic API. Please go to Plans and Billing to purchase credits."
)
OK = {"status": 200}
CREDIT_BALANCE = {"status": 400, "body": {"type": "error", "error": {
    "type": "invalid_request_error", "message": CREDIT_BALANCE_MESSAGE}}}

# The scripts a case can tell the python3 stand-in to answer itself, by kind.
ANSWERABLE = {
    "reviewed_commit": "skip/reviewed_commit.py",
    "decide_skip": "skip/decide_skip.py",
    "choose_key": "keychain/choose_key.py",
}

_PYTHON3 = """\
printf '%s\\0' "$0" >>@PROGRAMS@ || exit @UNEXPECTED@
if [ "$#" -eq 4 ] && [ "$1" = -I ] && [ "$2" = -m ] && [ "$3" = venv ]; then
    if @MKDIR@ -p -- "$4/bin" && @CP@ -- "$0" "$4/bin/python"; then
        exit @VENV_STATUS@
    fi
    printf 'python3 stand-in: could not create %s\\n' "$4/bin/python" >&2
    exit @UNEXPECTED@
fi
if [ "$#" -ge 3 ] && [ "$1" = -I ] && [ "$2" = -m ] && [ "$3" = pip ]; then
    exit @PIP_STATUS@
fi
@ANSWERS@
if [ "$#" -ge 1 ] && [ "$1" = -I ]; then
    exec @REVIEWER@ "$@"
fi
"""


def sha12(value: str | bytes) -> str:
    if isinstance(value, str):
        value = value.encode()
    return hashlib.sha256(value).hexdigest()[:12]


def octal(data: bytes) -> str:
    """data as a printf format of octal escapes, so any byte survives the shell."""
    return "".join(f"\\{byte:03o}" for byte in data)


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


# The calls skip/decide_skip.py may make (its docstring), as argument lists after "git".
def CAT(commit):
    return ("cat-file", "-e", f"{commit}^{{commit}}")


def ANCESTOR(commit, of="HEAD"):
    return ("merge-base", "--is-ancestor", commit, of)


def REVLIST(base):
    return ("rev-list", "--min-parents=2", "--max-count=1", f"{base}..HEAD", "--")


def DIFF(base):
    return ("diff", "--no-renames", "--name-only", "-z", f"{base}..HEAD", "--")


def add_git(fakebin, changed, merge=None) -> None:
    """Installs a git stand-in for a clone holding REVIEWED and DIFF_BASE, both ancestors as a push makes them.

    It answers decide_skip.py's calls for those two commits: both present
    and ancestors of HEAD, DIFF_BASE an ancestor of REVIEWED, the rev-list
    from either one listing merge, or nothing when merge is None, and the
    diff from either one listing the changed paths; any other call exits 99.
    """
    listed = b"".join(os.fsencode(path) + b"\0" for path in changed)
    merges = b"" if merge is None else merge.encode() + b"\n"
    table = {
        CAT(REVIEWED): b"", ANCESTOR(REVIEWED): b"", CAT(DIFF_BASE): b"", ANCESTOR(DIFF_BASE): b"",
        ANCESTOR(DIFF_BASE, REVIEWED): b"",
        REVLIST(REVIEWED): merges, REVLIST(DIFF_BASE): merges,
        DIFF(REVIEWED): listed, DIFF(DIFF_BASE): listed,
    }
    branches = []
    for argv, output in table.items():
        test = " && ".join([f'[ "$#" -eq {len(argv)} ]']
                           + [f'[ "${{{number}}}" = {shlex.quote(argument)} ]'
                              for number, argument in enumerate(argv, 1)])
        branches.append(f"if {test}; then\n    printf '{octal(output)}'\n    exit 0\nfi")
    fakebin.add("git", "\n".join(branches))


def add_python3(fakebin, home: Path, programs: Path, reviewer: Path, answers: dict, venv_status: int,
                pip_status: int) -> None:
    """Installs the python3 stand-in of the module docstring."""
    branches = []
    for kind, (stdout, status) in answers.items():
        script = shlex.quote(str(home / ANSWERABLE[kind]))
        branches.append(
            f'if [ "$#" -ge 2 ] && [ "$1" = -I ] && [ "$2" = {script} ]; then\n'
            f"    printf '{octal(stdout.encode())}'\n"
            f"    exit {status}\n"
            "fi"
        )
    values = {
        "PROGRAMS": shlex.quote(str(programs)),
        "UNEXPECTED": str(UNEXPECTED_STATUS),
        "MKDIR": shlex.quote(fakebin.real("mkdir")),
        "CP": shlex.quote(fakebin.real("cp")),
        "VENV_STATUS": str(venv_status),
        "PIP_STATUS": str(pip_status),
        "ANSWERS": "\n".join(branches),
        "REVIEWER": shlex.quote(str(reviewer)),
    }
    script = _PYTHON3
    for key, value in values.items():
        script = script.replace(f"@{key}@", value)
    fakebin.add("python3", script, env=RECORDED)


def kind_of(argv: list, home: Path) -> str:
    """Names a python3 call by what it runs; "unknown" for a call no step makes."""
    if argv[:1] != ["-I"]:
        return "unknown"
    rest = argv[1:]
    if rest == [f"{home}/skip/reviewed_commit.py"]:
        return "reviewed_commit"
    if rest[:1] == [f"{home}/skip/decide_skip.py"]:
        return "decide_skip"
    if rest[:2] == ["-m", "venv"]:
        return "venv"
    if rest[:2] == ["-m", "pip"]:
        return "pip"
    if rest[:1] == ["-c"]:
        return "version"
    if rest == [f"{home}/keychain/choose_key.py"]:
        return "choose_key"
    if rest[:2] == ["-m", "pr_agent.cli"]:
        return "review"
    return "unknown"


@dataclass
class RunResult:
    home: Path
    checkout: Path
    returncode: int
    stdout: str
    stderr: str
    python_calls: list
    git_calls: list
    events: list
    requests: list

    @property
    def anthropic_requests(self) -> list:
        return [entry for entry in self.requests if entry["path"] == "/v1/messages"]

    @property
    def gitlab_requests(self) -> list:
        return [entry for entry in self.requests if entry["path"] != "/v1/messages"]

    def kinds(self) -> list:
        return [call["kind"] for call in self.python_calls]

    def call(self, kind: str) -> dict:
        calls = [call for call in self.python_calls if call["kind"] == kind]
        assert len(calls) == 1, self.kinds()
        return calls[0]

    def stderr_lines(self) -> list:
        return self.stderr.splitlines()


@pytest.fixture
def run(tmp_path, fakebin, standin, keychain_copy, reviewer_python):
    """A function: run(**case) runs this test's copy of run.sh once and returns a RunResult.

    The case: changed lists the paths git diff reports; merge is the merge
    commit git rev-list reports since the base, None for none; skip_paths is
    REVIEW_SKIP_PATHS; record says whether the notes hold pr-agent's record
    of REVIEWED; primary, secondary and tertiary are the probe answers for
    the three keys (None leaves a variable unset); instructions is the text
    of REVIEW.md, None for no file; env adds variables, None removing one;
    answers maps a kind of ANSWERABLE to (stdout, status) the python3
    stand-in gives instead of running the script; venv_status and pip_status
    are the stand-in's exits for those two steps; bash_options go before the
    script.
    """
    home = tmp_path / "pr-agent-ci"
    for name in SHIPPED:
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / name, home / name)
    shutil.copytree(keychain_copy(standin), home / "keychain")
    used = False

    def go(*, changed=("app/x.php",), merge=None, skip_paths="*.md", record=True, primary=OK, secondary=OK,
           tertiary=OK, instructions=TEXT, env=None, answers=None, venv_status=0, pip_status=0, bash_options=()):
        nonlocal used
        assert not used, "run() runs once per test: the stand-ins are added once"
        used = True
        for name in SHIPPED:
            assert (home / name).read_bytes() == (REPO / name).read_bytes()
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        if instructions is not None:
            (checkout / "REVIEW.md").write_bytes(instructions.encode())
        (checkout / "docs").mkdir()
        (checkout / "docs" / "rules.md").write_bytes(RULES.encode())
        programs = tmp_path / "python3-programs"
        add_git(fakebin, changed, merge)
        add_python3(fakebin, home, programs, reviewer_python.python, answers or {}, venv_status, pip_status)
        for tool in NEVER_CALLED:
            fakebin.add(tool)
        fakebin.allow(*REAL_TOOLS)
        keys = {K1: primary, K2: secondary, K3: tertiary}
        standin.load({
            "token": TOKEN, "project": PROJECT_ID, "mr_iid": IID, "user": USER, "mode": "ok",
            "discussions": [{"notes": [RECORD_NOTE]}] if record else [],
            "anthropic": {KEYS[name]: [answer] for name, answer in keys.items() if answer is not None},
        })
        log = tmp_path / "pr-agent.jsonl"
        environment = {
            "PATH": fakebin.search_path(),
            "GITLAB_CI": "true",
            "CI_PIPELINE_SOURCE": "merge_request_event",
            "CI_MERGE_REQUEST_EVENT_TYPE": "detached",
            "CI_MERGE_REQUEST_IID": IID,
            "CI_MERGE_REQUEST_PROJECT_ID": PROJECT_ID,
            "CI_MERGE_REQUEST_PROJECT_URL": PROJECT_URL,
            "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": TARGET,
            "CI_MERGE_REQUEST_DIFF_BASE_SHA": DIFF_BASE,
            "CI_SERVER_URL": SERVER,
            "CI_API_V4_URL": standin.url + "/api/v4",
            "PR_AGENT_CI_HOME": str(home),
            "GITLAB_TOKEN": TOKEN,
            "REVIEW_SKIP_PATHS": skip_paths,
            "FAKE_PR_AGENT_LOG": str(log),
            "no_proxy": "*",
            "NO_PROXY": "*",
        }
        environment.update({name: KEYS[name] for name, answer in keys.items() if answer is not None})
        for name, value in (env or {}).items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        completed = subprocess.run(
            [fakebin.real("bash"), *bash_options, str(home / "run.sh")],
            cwd=checkout, env=environment, capture_output=True, timeout=RUN_WAIT_SECONDS,
        )
        recorded = fakebin.calls("python3")
        started = programs.read_bytes().split(b"\0")[:-1] if programs.exists() else []
        assert len(started) == len(recorded), "the python3 stand-in's two logs disagree"
        python_calls = [
            {**call, "program": os.fsdecode(program), "kind": kind_of(call["argv"], home)}
            for call, program in zip(recorded, started)
        ]
        log_text = log.read_text(encoding="utf-8") if log.exists() else ""
        result = RunResult(
            home=home, checkout=checkout, returncode=completed.returncode,
            stdout=completed.stdout.decode(errors="backslashreplace"),
            stderr=completed.stderr.decode(errors="backslashreplace"),
            python_calls=python_calls, git_calls=[tuple(call["argv"]) for call in fakebin.calls("git")],
            events=[json.loads(line) for line in log_text.splitlines()],
            requests=standin.requests(),
        )
        arguments = json.dumps([call["argv"] for call in python_calls] + result.git_calls)
        record_text = json.dumps(result.requests)
        for secret in SECRETS:
            assert secret not in result.stdout, "a secret value reached stdout"
            assert secret not in result.stderr, "a secret value reached stderr"
            assert secret not in arguments, "a secret value reached an argument list"
            assert secret not in record_text, "a secret value reached the stand-in's record"
            assert secret not in log_text, "a secret value reached the fake pr-agent's log"
        assert "unknown" not in result.kinds(), result.python_calls
        # A tool missing from PATH would otherwise fail quietly inside a step.
        assert "command not found" not in result.stderr, result.stderr
        return result

    return go


def assert_refused(result: RunResult) -> str:
    """The one stderr line of a run refused before any call, after checking that nothing ran."""
    assert result.returncode == 1, result.stderr
    assert result.stdout == ""
    assert result.python_calls == [] and result.git_calls == []
    assert result.requests == [] and result.events == []
    lines = result.stderr_lines()
    assert len(lines) == 1 and lines[0].startswith("run.sh: ERROR "), result.stderr
    return lines[0]


def reviewed_line(commit: str) -> str:
    return f"run.sh: reviewed commit: {commit}"


# ---- one job: install, skip, refusals and secrets ----------------------------


def test_a_normal_round_installs_then_reviews(run):
    result = run(skip_paths="*.md", changed=["app/Models/User.php"])
    assert result.returncode == 0, result.stderr
    assert [c["kind"] for c in result.python_calls] == ["reviewed_commit", "decide_skip", "venv", "pip", "version",
                                                        "choose_key", "review"]
    assert len(result.events) == 1
    assert len(result.anthropic_requests) == 1             # the probe, which choose_key starts itself, outside the stand-in python3
    venv_python = f"{result.home}/.venv/bin/python"
    assert [c["program"].endswith("/fakebin/python3") for c in result.python_calls[:3]] == [True] * 3
    assert [c["program"] for c in result.python_calls[3:]] == [venv_python] * 4


def test_pip_installs_the_downloaded_requirements_with_hashes_and_wheels_only(run):
    result = run(changed=["a.php"])
    pip = result.call("pip")
    assert pip["argv"][-6:] == ["install", "--require-hashes", "--only-binary", ":all:", "-r",
                                f"{result.home}/requirements.txt"]


def test_pip_runs_without_the_secrets(run):
    pip = run(changed=["a.php"]).call("pip")
    assert not any(pip["env"][n] for n in ["ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY2", "ANTHROPIC_API_KEY3", "GITLAB_TOKEN"])


def test_the_venv_step_runs_without_the_secrets(run):
    # python3 -I -m venv starts ensurepip as a child that is not isolated, so
    # the step gets the installer's environment.
    venv = run(changed=["a.php"]).call("venv")
    names = ["ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY2", "ANTHROPIC_API_KEY3", "GITLAB_TOKEN"]
    assert {name: venv["env"][name] for name in names} == dict.fromkeys(names)


def test_a_docs_only_round_is_skipped_before_any_install_probe_or_review(run):
    result = run(skip_paths="*.md", changed=["README.md"])
    assert result.returncode == 0 and result.events == []
    assert [c["kind"] for c in result.python_calls] == ["reviewed_commit", "decide_skip"]
    assert result.anthropic_requests == []
    assert "decide_skip.py: SKIP" in result.stderr and "run.sh: reviewed commit:" in result.stderr
    assert not (result.home / ".venv").exists()


def test_a_docs_only_round_with_a_merge_since_the_reviewed_commit_is_reviewed(run):
    result = run(skip_paths="*.md", changed=["README.md"], merge=MERGE)
    assert result.returncode == 0, result.stderr
    assert result.kinds() == ["reviewed_commit", "decide_skip", "venv", "pip", "version", "choose_key", "review"]
    assert len(result.events) == 1
    assert (f"decide_skip.py: REVIEW: merge commit {MERGE} is in the history since the reviewed commit "
            f"{REVIEWED}") in result.stderr_lines()
    assert result.git_calls == [CAT(REVIEWED), ANCESTOR(REVIEWED), CAT(DIFF_BASE), ANCESTOR(DIFF_BASE),
                                ANCESTOR(DIFF_BASE, REVIEWED), REVLIST(REVIEWED)]


@pytest.mark.parametrize("case, message", [
    ({"env": {"GITLAB_TOKEN": None}}, "preflight.sh: ERROR required env var GITLAB_TOKEN is empty or unset"),
    ({"instructions": None}, "preflight.sh: ERROR instruction file not found at REVIEW.md"),
], ids=["no token", "no instruction file"])
def test_a_failed_preflight_stops_before_any_python_or_git_call(run, case, message):
    result = run(**case)
    assert result.returncode == 1
    assert result.python_calls == [] and result.git_calls == []
    assert result.requests == [] and result.events == []
    assert result.stderr_lines() == [message]


def test_an_unset_diff_base_variable_is_passed_as_empty(run):
    result = run(env={"CI_MERGE_REQUEST_DIFF_BASE_SHA": None}, changed=["README.md"])
    assert result.returncode == 0, result.stderr
    assert result.call("decide_skip")["argv"][2:] == ["--reviewed", REVIEWED, "--diff-base", ""]
    assert len(result.events) == 1                         # no diff base: the round is reviewed


@pytest.mark.parametrize("event_type", ["merged_result", "merge_train"])
def test_a_merged_results_pipeline_is_reviewed_without_a_skip_decision(run, event_type):
    result = run(env={"CI_MERGE_REQUEST_EVENT_TYPE": event_type}, skip_paths="*.md", changed=["README.md"])
    assert len(result.events) == 1 and "decide_skip" not in [c["kind"] for c in result.python_calls]
    assert result.kinds() == ["venv", "pip", "version", "choose_key", "review"]
    assert result.git_calls == [] and result.gitlab_requests == []
    assert (f"run.sh: no skip decision in a {event_type} pipeline, since only a detached one checks out the "
            "pushed commit; the round is reviewed") in result.stderr_lines()


@pytest.mark.parametrize("env", [
    {"GITLAB_CI": None}, {"GITLAB_CI": ""},
    {"CI_PIPELINE_SOURCE": "push"}, {"CI_PIPELINE_SOURCE": None}, {"CI_PIPELINE_SOURCE": "merge_request_event "},
    {"CI_MERGE_REQUEST_IID": None}, {"CI_MERGE_REQUEST_IID": ""},
    {"CI_MERGE_REQUEST_PROJECT_URL": None}, {"CI_MERGE_REQUEST_PROJECT_URL": ""},
    {"PR_AGENT_CI_HOME": None}, {"PR_AGENT_CI_HOME": ""}, {"PR_AGENT_CI_HOME": "relative/home"},
], ids=lambda env: " ".join(f"{name}={value!r}" for name, value in env.items()))
def test_refuses_anything_but_a_gitlab_merge_request_pipeline(run, env):
    assert_refused(run(env=env))


@pytest.mark.parametrize("case", [
    {"changed": ["app/x.php"]},
    {"changed": ["README.md"]},
    {"env": {"GITLAB_TOKEN": None}},
    {"pip_status": 1},
], ids=["reviewed", "skipped", "failed preflight", "failed install"])
def test_never_removes_its_home_directory(run, case):              # bootstrap owns that
    result = run(**case)
    for name in [*SHIPPED, "keychain/choose_key.py", "keychain/probe_key.py"]:
        assert (result.home / name).is_file(), name


@pytest.mark.parametrize("case", [
    {},
    {"changed": ["README.md"]},
    {"primary": CREDIT_BALANCE, "secondary": OK},
    {"primary": CREDIT_BALANCE, "secondary": CREDIT_BALANCE, "tertiary": CREDIT_BALANCE},
    {"env": {"FAKE_PR_AGENT_EXIT": "1"}},
    {"pip_status": 1},
], ids=["reviewed", "skipped", "secondary key", "no usable key", "pr-agent fails", "failed install"])
def test_no_output_contains_a_secret_value(run, case):
    result = run(**case)                                    # the fixture checks every output for each secret
    assert all(secret not in result.stdout + result.stderr for secret in SECRETS)


@pytest.mark.parametrize("how", ["bash -x", "SHELLOPTS=xtrace"])
def test_refuses_xtrace(run, how):
    if how == "bash -x":
        result = run(bash_options=["-x"])
    else:
        result = run(env={"SHELLOPTS": "xtrace"})
    assert result.returncode == 1
    assert result.python_calls == [] and result.git_calls == [] and result.requests == []
    assert ("run.sh: ERROR refusing to run with xtrace (set -x) on, it would print secret values"
            in result.stderr_lines())


# ---- the sequence ------------------------------------------------------------


def test_every_python_call_is_isolated_with_exactly_these_arguments(run):
    result = run()
    home = result.home
    argv = {call["kind"]: call["argv"] for call in result.python_calls}
    assert argv["reviewed_commit"] == ["-I", f"{home}/skip/reviewed_commit.py"]
    assert argv["decide_skip"] == ["-I", f"{home}/skip/decide_skip.py", "--reviewed", REVIEWED,
                                   "--diff-base", DIFF_BASE]
    assert argv["venv"] == ["-I", "-m", "venv", f"{home}/.venv"]
    assert argv["pip"] == ["-I", "-m", "pip", "--quiet", "install", "--require-hashes", "--only-binary", ":all:",
                           "-r", f"{home}/requirements.txt"]
    assert argv["version"][:2] == ["-I", "-c"] and len(argv["version"]) == 3
    assert argv["choose_key"] == ["-I", f"{home}/keychain/choose_key.py"]
    assert argv["review"] == ["-I", "-m", "pr_agent.cli", f"--pr_url={PR_URL}", "review"]
    [event] = result.events
    assert event["isolated"] == 1 and event["argv"] == [f"--pr_url={PR_URL}", "review"]


def test_the_recorded_commit_and_the_diff_base_reach_the_skip_decision(run):
    result = run()
    assert reviewed_line(REVIEWED) in result.stderr_lines()
    assert result.git_calls == [CAT(REVIEWED), ANCESTOR(REVIEWED), CAT(DIFF_BASE), ANCESTOR(DIFF_BASE),
                                ANCESTOR(DIFF_BASE, REVIEWED), REVLIST(REVIEWED), DIFF(REVIEWED)]
    assert [entry["path"].partition("?")[0] for entry in result.gitlab_requests] == [
        "/api/v4/user", f"/api/v4/projects/{PROJECT_ID}/merge_requests/{IID}/notes"]


def test_without_a_record_the_diff_base_decides(run):
    result = run(record=False, changed=["README.md"])
    assert result.returncode == 0 and result.events == []  # docs only since the diff base: skipped
    assert reviewed_line("none") in result.stderr_lines()
    assert result.call("decide_skip")["argv"][2:] == ["--reviewed", "", "--diff-base", DIFF_BASE]
    assert result.git_calls == [CAT(DIFF_BASE), ANCESTOR(DIFF_BASE), REVLIST(DIFF_BASE), DIFF(DIFF_BASE)]


@pytest.mark.parametrize("event_type", [None, "", "detached"])
def test_the_skip_decision_runs_in_a_detached_pipeline(run, event_type):
    result = run(env={"CI_MERGE_REQUEST_EVENT_TYPE": event_type}, changed=["README.md"])
    assert result.returncode == 0 and result.events == []
    assert result.kinds() == ["reviewed_commit", "decide_skip"]


NO_SKIP_PATHS_LINE = "run.sh: no skip paths; the round is reviewed"
# Blank: only the six characters run.sh lists, each of them.
BLANK = " \t\n\r\v\f"


@pytest.mark.parametrize("event_type", ["detached", "merged_result"])
@pytest.mark.parametrize("skip_paths", [None, "", BLANK], ids=["unset", "empty", "blank"])
def test_without_skip_paths_no_skip_script_runs(run, skip_paths, event_type):
    # A docs-only push, so only the missing patterns can explain the review.
    env = {"CI_MERGE_REQUEST_EVENT_TYPE": event_type}
    if skip_paths is None:
        env["REVIEW_SKIP_PATHS"] = None
    result = run(skip_paths="" if skip_paths is None else skip_paths, env=env, changed=["README.md"])
    assert result.returncode == 0, result.stderr
    assert result.kinds() == ["venv", "pip", "version", "choose_key", "review"]
    assert len(result.events) == 1
    assert result.git_calls == [] and result.gitlab_requests == []
    # The line comes before the pipeline type is looked at, so no other line of the skip step follows.
    assert NO_SKIP_PATHS_LINE in result.stderr_lines()
    assert not any(line.startswith("run.sh: no skip decision") for line in result.stderr_lines())


def test_a_space_outside_the_listed_six_leaves_the_decision_to_the_skip_scripts(run):
    # EM SPACE is a space to a locale's character class and to Python's
    # str.split(), not to run.sh, so the skip scripts run and decide_skip.py,
    # finding no pattern, reviews the round.
    result = run(skip_paths=" ", env={"LC_ALL": "C.UTF-8"}, changed=["README.md"])
    assert result.returncode == 0, result.stderr
    assert result.kinds() == ["reviewed_commit", "decide_skip", "venv", "pip", "version", "choose_key", "review"]
    assert NO_SKIP_PATHS_LINE not in result.stderr_lines()
    assert "decide_skip.py: REVIEW: REVIEW_SKIP_PATHS is empty" in result.stderr_lines()


def test_reads_the_event_type_only_as_an_optional_variable():
    # Every expansion of the variable outside a comment is ${NAME:-}, so an
    # unset variable never meets set -u. Comment lines may name it bare.
    name = "CI_MERGE_REQUEST_EVENT_TYPE"
    code = "\n".join(line for line in (REPO / "run.sh").read_text().splitlines()
                     if not line.lstrip().startswith("#"))
    assert code.count(name) > 0
    assert code.count(name) == code.count("${" + name + ":-}"), [
        line for line in code.splitlines() if name in line and "${" + name + ":-}" not in line]


def test_the_exit_status_is_review_shs(run):
    result = run(env={"FAKE_PR_AGENT_EXIT": "37"})
    assert result.returncode == 37
    assert len(result.events) == 1


@pytest.mark.parametrize("step", ["venv", "pip"])
def test_a_failed_environment_or_install_stops_before_the_probe(run, step):
    result = run(**{f"{step}_status": 1})
    assert result.returncode == 1
    assert result.kinds()[-1] == step
    assert result.anthropic_requests == [] and result.events == []
    assert result.stderr_lines()[-1].startswith("run.sh: ERROR ")


def test_the_reviewer_keys_reach_the_review_step(run):
    result = run(primary=CREDIT_BALANCE, secondary=OK)
    [event] = result.events
    assert event["ANTHROPIC__KEY"] == {"set": True, "sha": sha12(KEY2)}
    assert event["ANTHROPIC_API_KEY2"]["set"] is False and event["ANTHROPIC_API_KEY3"]["set"] is False
    assert event["GITLAB__PERSONAL_ACCESS_TOKEN"] == {"set": True, "sha": sha12(TOKEN)}


# ---- the instruction file ----------------------------------------------------


@pytest.mark.parametrize("value, exported, text", [
    (None, "REVIEW.md", TEXT),
    ("", "REVIEW.md", TEXT),
    ("./REVIEW.md", "REVIEW.md", TEXT),
    ("docs/rules.md", "docs/rules.md", RULES),
    ("./docs/rules.md", "docs/rules.md", RULES),
], ids=["unset", "empty", "./REVIEW.md", "docs/rules.md", "./docs/rules.md"])
def test_exports_the_instruction_path_as_preflight_reads_it(run, value, exported, text):
    result = run(env={"REVIEW_INSTRUCTIONS": value})
    assert {call["env"]["REVIEW_INSTRUCTIONS"] for call in result.python_calls} == {exported}
    assert result.events[0]["instructions"] == "\n" + text.rstrip("\n")
    assert f"preflight.sh: validated instructions={exported} " in result.stdout


def test_a_changed_instruction_file_is_reviewed_even_when_its_path_needs_no_review(run):
    result = run(env={"REVIEW_INSTRUCTIONS": "./docs/rules.md"}, skip_paths="*.md", changed=["docs/rules.md"])
    assert len(result.events) == 1
    assert "decide_skip.py: REVIEW: the instruction file docs/rules.md changed" in result.stderr


# ---- what run.sh accepts from the two skip scripts ---------------------------


def test_exactly_skip_from_a_clean_exit_skips_the_round(run):
    result = run(answers={"decide_skip": ("SKIP\n", 0)})
    assert result.returncode == 0 and result.events == []
    assert result.kinds() == ["reviewed_commit", "decide_skip"]


@pytest.mark.parametrize("stdout, status", [
    ("SKIP\n", 1),                                         # the verdict from a failed run
    ("SKIP\n", 2),
    ("SKIP", 0),                                           # no newline
    ("SKIP\n\n", 0),                                       # one newline too many
    ("SKIP\ndecide_skip.py: SKIP: the reason, when its stderr was closed\n", 0),
    ("skip\n", 0),
    (" SKIP\n", 0),
    ("SKIPPED\n", 0),
    ("REVIEW\n", 0),
    ("", 0),
    ("", 1),
])
def test_anything_but_exactly_skip_from_a_clean_exit_is_reviewed(run, stdout, status):
    result = run(changed=["README.md"], answers={"decide_skip": (stdout, status)})
    assert result.returncode == 0, result.stderr
    assert len(result.events) == 1
    assert result.kinds() == ["reviewed_commit", "decide_skip", "venv", "pip", "version", "choose_key", "review"]


@pytest.mark.parametrize("stdout", [REVIEWED + "\n", "1234567\n", "f" * 64 + "\n"])
def test_one_hash_from_a_clean_exit_is_the_reviewed_commit(run, stdout):
    # decide_skip.py is answered too: the fake clone holds only REVIEWED and DIFF_BASE.
    result = run(answers={"reviewed_commit": (stdout, 0), "decide_skip": ("REVIEW\n", 0)})
    commit = stdout.rstrip("\n")
    assert reviewed_line(commit) in result.stderr_lines()
    assert result.call("decide_skip")["argv"][2:4] == ["--reviewed", commit]
    assert len(result.events) == 1


@pytest.mark.parametrize("stdout, status", [
    (REVIEWED + "\n", 1),                                  # a hash from a failed run
    (REVIEWED + "\n", 3),
    (REVIEWED, 0),                                         # no newline
    (REVIEWED + "\n\n", 0),                                # one newline too many
    (REVIEWED + "\n" + REVIEWED + "\n", 0),
    (REVIEWED.upper() + "\n", 0),
    ("123456\n", 0),                                       # six digits
    ("f" * 65 + "\n", 0),
    ("g" * 40 + "\n", 0),
    (" " + REVIEWED + "\n", 0),
    ("-\n", 0),
    ("١٢٣٤٥٦٧\n", 0),                                      # digits outside ASCII
    ("", 0),
])
def test_anything_but_one_hash_from_a_clean_exit_reads_as_no_record(run, stdout, status):
    result = run(answers={"reviewed_commit": (stdout, status)}, changed=["app/x.php"])
    assert result.returncode == 0, result.stderr
    assert reviewed_line("none") in result.stderr_lines()
    assert result.call("decide_skip")["argv"][2:4] == ["--reviewed", ""]
    assert len(result.events) == 1
