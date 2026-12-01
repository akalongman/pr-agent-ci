"""Tests of keychain/choose_key.py, the choice of the reviewer key for one round.

The functions are loaded from the script's file by path, because the scripts
are no package. run_probe is driven with small probe scripts each test
writes, so it is tested without any request; choose with a fake probe that
answers a scripted class per variable name and records its calls.

The command is run as the job runs it, python3 -I, but always from a copy
of keychain/ that the keychain_copy fixture (conftest.py) makes: the copy's
choose_key.py is the shipped file, and the copy's probe_key.py sends to the
loopback stand-in (tests/standin.py), which answers each key as the case
plans and records every request. No test runs the shipped keychain/, and no
test calls main() with the shipped probe beside it, because the shipped
probe sends to the real API. Each run's environment is built after the copy
is made (the fixture removes the proxy variables from os.environ), holds no
inherited ANTHROPIC variable and holds the test keys the case sets, so no
developer key reaches a child. Every run is checked: it exits 0, prints one
variable name and a newline, and no key value or provider text reaches its
stdout, its stderr or the stand-in's record.
"""

import ast
import functools
import hashlib
import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "keychain" / "choose_key.py"

ROLES = ("primary", "secondary", "tertiary")
VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY2", "ANTHROPIC_API_KEY3")
K1, K2, K3 = VARIABLES
PROBE_FAILED = "inconclusive probe failed"
# The source's class grammar, reviewer_key_class_re in
# build/deploy/pr-agent/run-review.sh, line 488 (tsmulms, commit
# e739ec9d9eaf6348ff6bd2433d00cc7d6a3e3135), as it stands there. CLASS_RE is
# this text without its "refused override" alternative, a class the probe no
# longer has.
SOURCE_CLASS_RE = (
    r"^(usable|rejected|exhausted (organization|workspace|tier)( [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00Z)?"
    r"|exhausted (credits|billing)|inconclusive (key unset|refused override|redirect refused|timeout|network error"
    r"|model missing|probe error|http [1-9][0-9]{2}))$"
)
GUARD_LINE = (
    "choose_key.py: refusing to probe a reviewer key: the argument is not an environment variable name "
    "(not printed, since a mistaken call may pass the key itself)"
)
NONE_TAIL = "; running on the primary key so the reviewer reports the failure itself"
UNEXPECTED_LINE = "choose_key.py: unexpected error: {}; running on the primary key"

KEY1 = "test-primary-anthropic-key-7d2e91"
KEY2 = "test-secondary-anthropic-key-4b8c03"
KEY3 = "test-tertiary-anthropic-key-e15a6f"
KEYS = {K1: KEY1, K2: KEY2, K3: KEY3}
ENV = dict(KEYS)

# How long a test waits for a written probe, and for one run of the command.
# A run probes up to three keys, each at most twice, and every copy's probe
# times out after 60 s (the keychain_copy default) unless the case plans a
# hang, so the wait for a run is long enough that no delay of the processes
# can fail a case whose stand-in answers.
PROBE_WAIT_SECONDS = 60
RUN_WAIT_SECONDS = 400
# The copy's probe timeout in a case whose attempts all hang: a hang ends
# only on the client's own timeout, so its length sets only the duration.
HANG_TIMEOUT = 1.0


def load_script(path=SCRIPT):
    """Loads a choose_key.py by its file path, as a module of no package."""
    spec = importlib.util.spec_from_file_location("choose_key", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.cache
def script():
    return load_script()


def sha12(value: str | bytes) -> str:
    if isinstance(value, str):
        value = value.encode()
    return hashlib.sha256(value).hexdigest()[:12]


# ---- the module's surface ----------------------------------------------------


def test_loading_the_script_runs_nothing(capfd):
    assert str(SCRIPT.parent) not in sys.path
    module = load_script()
    assert callable(module.main) and callable(module.choose)
    assert capfd.readouterr() == ("", "")


def test_the_script_imports_only_the_standard_library():
    imported = set()
    for node in ast.walk(ast.parse(SCRIPT.read_text())):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import needs a package or a sibling file"
            imported.add(node.module.split(".")[0])
    assert imported and imported <= sys.stdlib_module_names, imported - sys.stdlib_module_names


def test_the_chain_constants():
    module = script()
    assert module.ROLES == ROLES
    assert module.VARIABLES == VARIABLES
    assert module.PROBE_FAILED == PROBE_FAILED


def test_class_re_is_the_source_grammar_without_refused_override():
    assert script().CLASS_RE.pattern == SOURCE_CLASS_RE.replace("refused override|", "", 1)
    assert "refused override" not in script().CLASS_RE.pattern


# Every class line keychain/probe_key.py can print: one per branch of its
# classify, probe_once and probe, an instant where the scope can carry one,
# and the lowest and highest status of "inconclusive http" (http.client
# refuses a status outside 100 to 999 and reads past a 100).
PROBE_CLASSES = [
    "usable",
    "rejected",
    "exhausted billing",
    "exhausted credits",
    "exhausted organization",
    "exhausted organization 2026-12-01T00:00:00Z",
    "exhausted workspace",
    "exhausted workspace 2026-11-15T06:30:00Z",
    "exhausted tier",
    "exhausted tier 2027-01-01T00:00:00Z",
    "inconclusive key unset",
    "inconclusive redirect refused",
    "inconclusive timeout",
    "inconclusive network error",
    "inconclusive model missing",
    "inconclusive probe error",
    "inconclusive http 101",
    "inconclusive http 400",
    "inconclusive http 529",
    "inconclusive http 999",
]


@pytest.mark.parametrize("line", PROBE_CLASSES)
def test_class_re_admits_each_class_the_probe_prints(line):
    assert script().CLASS_RE.fullmatch(line)


@pytest.mark.parametrize("line", [
    "inconclusive refused override",                   # dropped with the probe's test-only variables
    "inconclusive probe failed",                       # choose_key.py's own class, never the probe's
    "exhausted credits 2026-12-01T00:00:00Z",          # credits and billing state no instant
    "exhausted billing 2026-12-01T00:00:00Z",
    "exhausted tier 2027-01-01T00:00:01Z",             # the probe renders whole minutes
    "exhausted tier 2027-01-01",
    "exhausted quota",
    "inconclusive http 099",
    "inconclusive http 1000",
    "inconclusive",
    "Usable",
    " usable",
    "usable ",
    "usable\n",
    "usable\r",
    "inconclusive http ٥٢٩",            # digits outside ASCII
])
def test_class_re_refuses_anything_else(line):
    assert not script().CLASS_RE.fullmatch(line)


# ---- run_probe, against probe scripts the test writes ------------------------


def write_probe(directory: Path, stdout: str | bytes = b"", status: int = 0, stderr: str | bytes = b"") -> Path:
    """Writes directory/probe_key.py, a probe that writes the given bytes on stdout and stderr and exits with status."""
    if isinstance(stdout, str):
        stdout = stdout.encode()
    if isinstance(stderr, str):
        stderr = stderr.encode()
    path = directory / "probe_key.py"
    path.write_text(
        "import sys\n"
        f"sys.stdout.buffer.write({stdout!r})\n"
        "sys.stdout.flush()\n"
        f"sys.stderr.buffer.write({stderr!r})\n"
        "sys.stderr.flush()\n"
        f"sys.exit({status})\n"
    )
    return path


def write_recording_probe(directory: Path) -> tuple[Path, Path]:
    """Writes a probe that records how it was started and prints usable; returns (probe, record)."""
    record = directory / "probe-record.json"
    path = directory / "probe_key.py"
    path.write_text(
        "import hashlib, json, os, sys\n"
        "value = os.environ.get(sys.argv[-1], '')\n"
        f"with open({str(record)!r}, 'w', encoding='utf-8') as record:\n"
        "    json.dump({'orig_argv': sys.orig_argv, 'isolated': sys.flags.isolated,\n"
        "               'key_sha256': hashlib.sha256(os.fsencode(value)).hexdigest()[:12]}, record)\n"
        "print('usable')\n"
    )
    return path, record


@pytest.mark.parametrize("script_stdout, status, expected", [
    ("usable\n", 0, "usable"),
    ("usable\n", 1, PROBE_FAILED),                       # a valid line with a failed status
    ("usable\nrejected\n", 0, PROBE_FAILED),             # more than one line
    ("usable and more\n", 0, PROBE_FAILED),              # not a whole-line match
    ("", 0, PROBE_FAILED),
    ("exhausted tier 2026-12-01T00:00:00Z\n", 0, "exhausted tier 2026-12-01T00:00:00Z"),
    ("usable", 0, PROBE_FAILED),                         # no newline
    ("usable\n\n", 0, PROBE_FAILED),                     # one newline too many
    ("\nusable\n", 0, PROBE_FAILED),
    ("usable\r\n", 0, PROBE_FAILED),
    (b"usable\xff\n", 0, PROBE_FAILED),                  # bytes that do not decode
    ("inconclusive refused override\n", 0, PROBE_FAILED),
    ("inconclusive http 529\n", 0, "inconclusive http 529"),
])
def test_run_probe_accepts_only_one_valid_line_with_status_zero(tmp_path, capfd, script_stdout, status, expected):
    probe = write_probe(tmp_path, script_stdout, status)
    assert script().run_probe(K1, probe) == expected
    # The probe's stdout never reaches the caller's, and a probe that wrote
    # nothing on stderr has nothing relayed.
    assert capfd.readouterr() == ("", "")


def test_run_probe_relays_each_stderr_line_with_the_variable_name(tmp_path, capfd):
    probe = write_probe(tmp_path, "usable\n", 0, "x: retrying once\nsecond line\n")
    assert script().run_probe(K1, probe) == "usable"
    assert capfd.readouterr() == (
        "",
        "choose_key.py: probe of ANTHROPIC_API_KEY: x: retrying once\n"
        "choose_key.py: probe of ANTHROPIC_API_KEY: second line\n",
    )


def test_run_probe_relays_the_stderr_of_a_failed_probe_too(tmp_path, capfd):
    probe = write_probe(tmp_path, "", 1, "usage: probe_key.py <VARIABLE_NAME>")   # no final newline
    assert script().run_probe(K2, probe) == PROBE_FAILED
    assert capfd.readouterr() == (
        "", "choose_key.py: probe of ANTHROPIC_API_KEY2: usage: probe_key.py <VARIABLE_NAME>\n"
    )


def test_run_probe_never_puts_the_key_value_on_the_command_line(tmp_path, capfd, monkeypatch):
    monkeypatch.setenv(K1, KEY1)
    probe, record = write_recording_probe(tmp_path)
    assert script().run_probe(K1, probe) == "usable"
    started = json.loads(record.read_text())
    assert started["orig_argv"] == [sys.executable, "-I", str(probe), K1]
    assert started["isolated"] == 1
    # The key reached the probe by its variable's name, from the inherited environment.
    assert started["key_sha256"] == sha12(KEY1)
    assert not any(KEY1 in argument for argument in started["orig_argv"])
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize("argument", [
    KEY1, "", "1ANTHROPIC", "ANTHROPIC-API-KEY", "ANTHROPIC_API_KEY\n", "ANTHROPIC_API_KEY ", "ANTHROPIC_É",
])
def test_run_probe_refuses_an_argument_that_is_not_a_variable_name(tmp_path, capfd, argument):
    probe, record = write_recording_probe(tmp_path)
    assert script().run_probe(argument, probe) == PROBE_FAILED
    assert not record.exists(), "the probe ran"
    out, err = capfd.readouterr()
    assert (out, err) == ("", GUARD_LINE + "\n")
    assert KEY1 not in err


@pytest.mark.parametrize("make", ["missing", "directory"])
def test_run_probe_raises_when_the_probe_is_not_a_regular_file(tmp_path, capfd, make):
    probe = tmp_path / "probe_key.py"
    if make == "directory":
        probe.mkdir()
    run_probe = script().run_probe    # outside the raises block, so only run_probe's own error counts
    with pytest.raises(FileNotFoundError):
        run_probe(K1, probe)
    assert capfd.readouterr() == ("", "")


# ---- run_probe's time limit --------------------------------------------------

# The limit a case passes to stop a hanging probe. It is long enough that the
# probe has written its pid and its stderr line before it is stopped, even
# through a delay of the machine (a suspend once froze every process for
# 3.4 s), and far below the default. The probe hangs for less than the
# default, so a run_probe that kept the default would still return, late.
SHORT_LIMIT = 5.0
HANG_SECONDS = 50
STARTED_LINE = "x: started, hanging now"


def write_hanging_probe(directory: Path) -> tuple[Path, Path]:
    """Writes a probe that writes its pid to a file, one stderr line, then sleeps HANG_SECONDS; returns (probe, pid file)."""
    pid_file = directory / "probe-pid"
    path = directory / "probe_key.py"
    path.write_text(
        "import os, sys, time\n"
        f"with open({str(pid_file)!r}, 'w', encoding='ascii') as pid_file:\n"
        "    pid_file.write(str(os.getpid()))\n"
        f"sys.stderr.write({STARTED_LINE + chr(10)!r})\n"
        "sys.stderr.flush()\n"
        f"time.sleep({HANG_SECONDS})\n"
    )
    return path, pid_file


def runs_program(pid: int, path: Path) -> bool:
    """True when process pid exists and runs path; a pid reused by another program is not it."""
    try:
        command_line = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return os.fsencode(str(path)) in command_line.split(b"\0")


def shipped_probe_constants() -> dict:
    """The literal module-level constants of the shipped keychain/probe_key.py, read without running it."""
    values = {}
    for node in ast.parse((REPO / "keychain" / "probe_key.py").read_text()).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                values[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass
    return values


def test_the_probe_time_limit_is_60_seconds_and_only_a_keyword_changes_it():
    module = script()
    assert module.PROBE_TIME_LIMIT_SECONDS == 60
    parameter = inspect.signature(module.run_probe).parameters["time_limit_seconds"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default == module.PROBE_TIME_LIMIT_SECONDS
    # Two attempts of the shipped probe's socket timeout and its pause fit, with margin.
    probe = shipped_probe_constants()
    assert 2 * probe["DEFAULT_TIMEOUT_SECONDS"] + probe["RETRY_PAUSE_SECONDS"] < module.PROBE_TIME_LIMIT_SECONDS
    # main() passes no limit, so neither the command line nor the environment sets one.
    calls = [node for node in ast.walk(ast.parse(SCRIPT.read_text()))
             if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "run_probe"]
    assert calls and all(not call.keywords for call in calls)


def test_run_probe_stops_a_probe_at_its_time_limit(tmp_path, capfd):
    probe, pid_file = write_hanging_probe(tmp_path)
    started = time.monotonic()
    assert script().run_probe(K1, probe, time_limit_seconds=SHORT_LIMIT) == PROBE_FAILED
    elapsed = time.monotonic() - started
    assert elapsed < script().PROBE_TIME_LIMIT_SECONDS / 2, elapsed
    # What the probe wrote before it was stopped is relayed, then the stop, by name and limit only.
    assert capfd.readouterr() == (
        "",
        f"choose_key.py: probe of ANTHROPIC_API_KEY: {STARTED_LINE}\n"
        "choose_key.py: probe of ANTHROPIC_API_KEY stopped at its time limit of 5 s\n",
    )
    assert not runs_program(int(pid_file.read_text(encoding="ascii")), probe), "the probe is still running"


# ---- choose, with a fake probe -----------------------------------------------


class FakeProbe:
    """A probe answering a scripted class per variable name; a variable it has no class for raises."""

    def __init__(self, answers):
        self.answers = dict(answers)
        self.calls = []

    def __call__(self, variable):
        self.calls.append(variable)
        if variable not in self.answers:
            raise AssertionError(f"unexpected probe of {variable}")
        return self.answers[variable]


SET = object()        # the variable holds a key, which the case does not expect to be probed
UNSET = None
EMPTY = ""


@pytest.mark.parametrize("primary, secondary, tertiary, index, classes, probed", [
    ("usable", SET, SET, 0, ("usable", "not probed", "not probed"), [K1]),
    ("rejected", SET, SET, 0, ("rejected", "not probed", "not probed"), [K1]),
    ("inconclusive timeout", SET, SET, 0, ("inconclusive timeout", "not probed", "not probed"), [K1]),
    (PROBE_FAILED, SET, SET, 0, (PROBE_FAILED, "not probed", "not probed"), [K1]),
    ("exhausted credits", "usable", SET, 1, ("exhausted credits", "usable", "not probed"), [K1, K2]),
    ("exhausted credits", UNSET, "usable", 2, ("exhausted credits", "not configured", "usable"), [K1, K3]),
    ("exhausted credits", EMPTY, "usable", 2, ("exhausted credits", "not configured", "usable"), [K1, K3]),
    ("exhausted credits", "rejected", "inconclusive network error", 2,
     ("exhausted credits", "rejected", "inconclusive network error"), [K1, K2, K3]),
    ("exhausted credits", "exhausted tier", "rejected", None, ("exhausted credits", "exhausted tier", "rejected"),
     [K1, K2, K3]),
    ("exhausted credits", UNSET, UNSET, None, ("exhausted credits", "not configured", "not configured"), [K1]),
    # An exhausted class with an instant is exhausted all the same, and an
    # inconclusive overflow key is chosen whatever its reason.
    ("exhausted organization 2026-12-01T00:00:00Z", PROBE_FAILED, SET, 1,
     ("exhausted organization 2026-12-01T00:00:00Z", PROBE_FAILED, "not probed"), [K1, K2]),
    ("exhausted billing", "exhausted workspace 2026-11-15T06:30:00Z", "inconclusive model missing", 2,
     ("exhausted billing", "exhausted workspace 2026-11-15T06:30:00Z", "inconclusive model missing"), [K1, K2, K3]),
])
def test_choose(primary, secondary, tertiary, index, classes, probed):
    environ = {K1: KEY1}
    answers = {K1: primary}
    for variable, key, value in ((K2, KEY2, secondary), (K3, KEY3, tertiary)):
        if value == EMPTY:
            environ[variable] = ""
        elif value is not UNSET:
            environ[variable] = key
            if value is not SET:
                answers[variable] = value
    probe = FakeProbe(answers)
    assert script().choose(probe, environ) == script().Choice(index, classes)
    assert probe.calls == probed


def test_choose_probes_the_primary_even_when_it_is_unset():
    probe = FakeProbe({K1: "inconclusive key unset"})
    choice = script().choose(probe, {K2: KEY2, K3: KEY3})
    assert choice == script().Choice(0, ("inconclusive key unset", "not probed", "not probed"))
    assert probe.calls == [K1]


# ---- the selection line --------------------------------------------------------


@pytest.mark.parametrize("key_class, shown", [
    ("exhausted organization 2026-12-01T00:00:00Z", "exhausted (organization limit, until 2026-12-01T00:00:00Z)"),
    ("exhausted credits", "exhausted (credits limit)"),
    ("exhausted billing", "exhausted (billing limit)"),
    ("exhausted tier", "exhausted (tier limit)"),
    ("inconclusive timeout", "inconclusive (timeout)"),
    ("inconclusive http 529", "inconclusive (http 529)"),
    (PROBE_FAILED, "inconclusive (probe failed)"),
    ("usable", "usable"),
    ("rejected", "rejected"),
    ("not configured", "not configured"),
    ("not probed", "not probed"),
])
def test_format_class(key_class, shown):
    assert script().format_class(key_class) == shown


def test_selection_line_names_role_fingerprint_and_reached_classes():
    line = script().selection_line(script().Choice(1, ("exhausted credits", "usable", "not probed")), ENV)
    assert line == (f"choose_key.py: reviewer key: secondary (sha256 {sha12(ENV['ANTHROPIC_API_KEY2'])}...) "
                    "primary exhausted (credits limit), secondary usable")


def test_selection_line_of_the_primary_names_only_the_primary():
    line = script().selection_line(script().Choice(0, ("rejected", "not probed", "not probed")), ENV)
    assert line == f"choose_key.py: reviewer key: primary (sha256 {sha12(KEY1)}...) primary rejected"


def test_selection_line_of_the_tertiary_names_every_role():
    choice = script().Choice(2, ("exhausted tier 2027-01-01T00:00:00Z", "not configured", "inconclusive http 529"))
    assert script().selection_line(choice, ENV) == (
        f"choose_key.py: reviewer key: tertiary (sha256 {sha12(KEY3)}...) "
        "primary exhausted (tier limit, until 2027-01-01T00:00:00Z), secondary not configured, "
        "tertiary inconclusive (http 529)"
    )


def test_selection_line_without_a_usable_key_names_every_class_and_no_fingerprint():
    choice = script().Choice(None, ("exhausted credits", "not configured", "rejected"))
    line = script().selection_line(choice, ENV)
    assert line == ("choose_key.py: reviewer key: none primary exhausted (credits limit), "
                    "secondary not configured, tertiary rejected" + NONE_TAIL)
    assert "sha256" not in line


def test_selection_line_fingerprints_the_bytes_of_the_variable():
    # A value as os.environ holds bytes that are no UTF-8: the fingerprint is
    # that of the bytes, as preflight.sh's sha256sum computes it.
    value = os.fsdecode(b"test-primary-key-\xff")
    line = script().selection_line(script().Choice(0, ("usable", "not probed", "not probed")), {K1: value})
    assert f"(sha256 {sha12(b'test-primary-key-' + bytes([0xff]))}...)" in line


# ---- the command, from a keychain copy against the stand-in ------------------

ORGANIZATION_LIMIT_MESSAGE = (
    "You have reached your specified API usage limits. You will regain access on 2026-12-01 at 00:00 UTC."
)
WORKSPACE_LIMIT_MESSAGE = (
    "You have reached your specified workspace API usage limits. You will regain access on 2026-11-15 at 06:30 UTC."
)
CREDIT_BALANCE_MESSAGE = (
    "Your credit balance is too low to access the Anthropic API. Please go to Plans and Billing to purchase credits."
)
TIER_CAP_MESSAGE = (
    "You have reached the monthly spend limit of your usage tier. You will regain access on 2027-01-01 at 00:00 UTC."
)
BILLING_MESSAGE = "The test organization has a problem with its billing or payment information."
RATE_LIMIT_MESSAGE = "This request would exceed the per-minute rate limit of the test organization."
UNMATCHED_400_MESSAGE = "messages.0.content: the test refuses this request for a reason that is no budget stop."
OVERLOADED_MESSAGE = "The test reports the API as temporarily overloaded."
SERVER_ERROR_MESSAGE = "The test reports an internal server error."
PERMISSION_MESSAGE = "The test key may not call the Messages API."
NON_JSON_400_TEXT = "Bad request: the test gateway could not parse the probe request."
HTML_401_TEXT = "<html><body><h1>Test gateway</h1><p>sign-in required, status 401</p></body></html>"
STANDIN_AUTHENTICATION_MESSAGE = "invalid x-api-key"

SECRET_TEXTS = [
    KEY1, KEY2, KEY3,
    ORGANIZATION_LIMIT_MESSAGE, WORKSPACE_LIMIT_MESSAGE, CREDIT_BALANCE_MESSAGE, TIER_CAP_MESSAGE, BILLING_MESSAGE,
    RATE_LIMIT_MESSAGE, UNMATCHED_400_MESSAGE, OVERLOADED_MESSAGE, SERVER_ERROR_MESSAGE, PERMISSION_MESSAGE,
    NON_JSON_400_TEXT, HTML_401_TEXT, STANDIN_AUTHENTICATION_MESSAGE,
]


def anthropic_error(status, error_type, message, error_code=None):
    """An answer with Anthropic's error body, plus error.details.error_code when given."""
    error = {"type": error_type, "message": message}
    if error_code is not None:
        error["details"] = {"error_code": error_code}
    return {"status": status, "body": {"type": "error", "error": error}}


OK = {"status": 200}
HANG = {"hang": True}
HTML_401 = {"status": 401, "body": HTML_401_TEXT}
PERMISSION = anthropic_error(403, "permission_error", PERMISSION_MESSAGE)
BILLING = anthropic_error(402, "billing_error", BILLING_MESSAGE)
ORGANIZATION_LIMIT = anthropic_error(400, "invalid_request_error", ORGANIZATION_LIMIT_MESSAGE)
WORKSPACE_LIMIT = anthropic_error(400, "invalid_request_error", WORKSPACE_LIMIT_MESSAGE)
CREDIT_BALANCE = anthropic_error(400, "invalid_request_error", CREDIT_BALANCE_MESSAGE)
TIER_CAP = anthropic_error(429, "rate_limit_error", TIER_CAP_MESSAGE, "enforced_spend_limit_reached")
RATE_LIMIT = anthropic_error(429, "rate_limit_error", RATE_LIMIT_MESSAGE)
UNMATCHED_400 = anthropic_error(400, "invalid_request_error", UNMATCHED_400_MESSAGE)
OVERLOADED = anthropic_error(529, "overloaded_error", OVERLOADED_MESSAGE)
SERVER_ERROR = anthropic_error(500, "api_error", SERVER_ERROR_MESSAGE)
NON_JSON_400 = {"status": 400, "body": NON_JSON_400_TEXT}

ORGANIZATION_LOGGED = "exhausted (organization limit, until 2026-12-01T00:00:00Z)"
WORKSPACE_LOGGED = "exhausted (workspace limit, until 2026-11-15T06:30:00Z)"
TIER_LOGGED = "exhausted (tier limit, until 2027-01-01T00:00:00Z)"


def child_environment(keys: dict) -> dict:
    """os.environ without any ANTHROPIC variable, plus each key variable given; None leaves it unset.

    Called only after keychain_copy returned, so the proxy variables it
    removed from os.environ stay out too.
    """
    environment = {name: value for name, value in os.environ.items() if not name.startswith("ANTHROPIC")}
    environment.update({name: value for name, value in keys.items() if value is not None})
    return environment


def run_choose(script_path: Path, keys: dict, standin=None):
    """Runs script_path as the job runs choose_key.py, with the key variables given, and checks the run.

    The run exits 0, prints one variable name of the chain and a newline,
    and no secret text reaches stdout, stderr or the stand-in's record.
    """
    result = subprocess.run(
        [sys.executable, "-I", str(script_path)],
        env=child_environment(keys), capture_output=True, text=True, timeout=RUN_WAIT_SECONDS,
    )
    record = json.dumps(standin.requests()) if standin is not None else ""
    for secret in SECRET_TEXTS:
        assert secret not in result.stdout, "a secret text reached stdout"
        assert secret not in result.stderr, "a secret text reached stderr"
        assert secret not in record, "a secret text reached the stand-in record"
    assert result.returncode == 0, result.stderr
    assert result.stdout in {variable + "\n" for variable in VARIABLES}, result.stdout
    return result


def run_copy(standin, keychain: Path, keys: dict):
    """Runs the copy's choose_key.py, which must be the shipped file, with the key variables given."""
    assert (keychain / "choose_key.py").read_bytes() == SCRIPT.read_bytes()
    return run_choose(keychain / "choose_key.py", keys, standin)


def plan(standin, answers: dict) -> None:
    """Loads a scenario answering each key's successive probe requests with its list of answers."""
    standin.load({"anthropic": {KEYS[variable]: list(planned) for variable, planned in answers.items()}})


def probes_sent(standin) -> list[str]:
    """The probe requests the stand-in recorded, oldest first, as the variable whose key each carried."""
    by_fingerprint = {sha12(key): variable for variable, key in KEYS.items()}
    requests = standin.requests()
    assert all((entry["method"], entry["path"]) == ("POST", "/v1/messages") for entry in requests), requests
    return [by_fingerprint.get(entry["key_sha256"], entry["key_sha256"]) for entry in requests]


def relay_line(variable: str, reason: str) -> str:
    return f"choose_key.py: probe of {variable}: probe_key.py: retrying once after inconclusive ({reason})\n"


def chosen_line(variable: str, reached: str) -> str:
    role = ROLES[VARIABLES.index(variable)]
    return f"choose_key.py: reviewer key: {role} (sha256 {sha12(KEYS[variable])}...) {reached}\n"


def test_cli_prints_only_the_variable_name(standin, keychain_copy):
    keychain = keychain_copy(standin)
    plan(standin, {K1: [CREDIT_BALANCE], K2: [OK], K3: [OK]})
    result = run_copy(standin, keychain, KEYS)
    assert result.stdout == "ANTHROPIC_API_KEY2\n"
    assert result.stderr == chosen_line(K2, "primary exhausted (credits limit), secondary usable")
    assert probes_sent(standin) == [K1, K2]


def test_cli_with_no_usable_key_prints_the_primary_and_says_so(standin, keychain_copy):
    keychain = keychain_copy(standin)
    plan(standin, {K1: [CREDIT_BALANCE], K2: [TIER_CAP], K3: [HTML_401]})
    result = run_copy(standin, keychain, KEYS)
    assert result.stdout == "ANTHROPIC_API_KEY\n"
    assert "reviewer key: none" in result.stderr
    assert "running on the primary key so the reviewer reports the failure itself" in result.stderr
    assert result.stderr == (f"choose_key.py: reviewer key: none primary exhausted (credits limit), "
                             f"secondary {TIER_LOGGED}, tertiary rejected{NONE_TAIL}\n")
    assert probes_sent(standin) == [K1, K2, K3]


def test_cli_never_prints_a_key_value(standin, keychain_copy):
    # All three keys probed, two of them retried, so the run writes relayed
    # lines and a selection line with a fingerprint. run_copy checks that no
    # key value and no provider text reaches the output or the record.
    keychain = keychain_copy(standin)
    plan(standin, {K1: [OVERLOADED, CREDIT_BALANCE], K2: [ORGANIZATION_LIMIT], K3: [OVERLOADED, OVERLOADED, OK]})
    result = run_copy(standin, keychain, KEYS)
    assert result.stdout == "ANTHROPIC_API_KEY3\n"
    assert result.stderr == (
        relay_line(K1, "http 529")
        + relay_line(K3, "http 529")
        + chosen_line(K3, f"primary exhausted (credits limit), secondary {ORGANIZATION_LOGGED}, "
                          "tertiary inconclusive (http 529)")
    )
    assert probes_sent(standin) == [K1, K1, K2, K3, K3]
    for key in KEYS.values():
        assert key not in result.stdout + result.stderr


def test_cli_falls_back_to_the_primary_on_an_unexpected_error(tmp_path):
    # A lone copy of choose_key.py, in a directory without probe_key.py: run_probe
    # raises FileNotFoundError, a deployment defect rather than a probe outcome.
    lone = tmp_path / "lone"
    lone.mkdir()
    shutil.copyfile(SCRIPT, lone / "choose_key.py")
    assert sorted(path.name for path in lone.iterdir()) == ["choose_key.py"]
    result = run_choose(lone / "choose_key.py", KEYS)
    assert result.stdout == "ANTHROPIC_API_KEY\n"
    assert result.stderr == UNEXPECTED_LINE.format("FileNotFoundError") + "\n"


def test_main_names_only_the_class_of_an_unexpected_error(tmp_path, capfd, monkeypatch):
    # Loaded from a lone copy, so main() has no probe beside it to reach.
    lone = tmp_path / "lone"
    lone.mkdir()
    shutil.copyfile(SCRIPT, lone / "choose_key.py")
    module = load_script(lone / "choose_key.py")

    def broken(*arguments):
        raise RuntimeError("test-exception-text-5d0b7e")

    monkeypatch.setattr(module, "choose", broken)
    assert module.main() == 0
    assert capfd.readouterr() == ("ANTHROPIC_API_KEY\n", UNEXPECTED_LINE.format("RuntimeError") + "\n")


# The key chain cases of the source (pr-agent-scripts.test.sh, "the reviewer
# key selection through the main block" and "the three-key chain through the
# main block"), each with every key of the chain configured unless it says
# otherwise and every key it does not expect probed planned as usable, so a
# probe too many shows in the request record and in the choice. Each case:
# the answers per variable (a list, or UNSET or EMPTY), the variable chosen,
# the classes the selection line logs, the probes sent, the relayed retry
# lines as (variable, reason), and the copy's probe timeout.
CHAIN_CASES = {
    # A primary key that is not exhausted stays, and no overflow key is probed.
    "usable primary": (
        {K1: [OK], K2: [OK], K3: [OK]}, K1, "primary usable", [K1], [], None),
    "rejected primary (401)": (
        {K1: [HTML_401], K2: [OK], K3: [OK]}, K1, "primary rejected", [K1], [], None),
    "rejected primary (403)": (
        {K1: [PERMISSION], K2: [OK], K3: [OK]}, K1, "primary rejected", [K1], [], None),
    "primary timing out twice": (
        {K1: [HANG], K2: [OK], K3: [OK]}, K1, "primary inconclusive (timeout)", [K1, K1], [(K1, "timeout")],
        HANG_TIMEOUT),
    "primary 529 twice": (
        {K1: [OVERLOADED], K2: [OK], K3: [OK]}, K1, "primary inconclusive (http 529)", [K1, K1],
        [(K1, "http 529")], None),
    "primary 500 twice": (
        {K1: [SERVER_ERROR], K2: [OK], K3: [OK]}, K1, "primary inconclusive (http 500)", [K1, K1],
        [(K1, "http 500")], None),
    "primary plain 429 twice": (
        {K1: [RATE_LIMIT], K2: [OK], K3: [OK]}, K1, "primary inconclusive (http 429)", [K1, K1],
        [(K1, "http 429")], None),
    "primary 400 that is not JSON": (
        {K1: [NON_JSON_400], K2: [OK], K3: [OK]}, K1, "primary inconclusive (http 400)", [K1], [], None),
    "primary 400 without a budget message": (
        {K1: [UNMATCHED_400], K2: [OK], K3: [OK]}, K1, "primary inconclusive (http 400)", [K1], [], None),
    # An exhausted primary moves the round to a usable or inconclusive
    # secondary, and the tertiary key is not probed.
    "organization-limited primary": (
        {K1: [ORGANIZATION_LIMIT], K2: [OK], K3: [OK]}, K2, f"primary {ORGANIZATION_LOGGED}, secondary usable",
        [K1, K2], [], None),
    "workspace-limited primary": (
        {K1: [WORKSPACE_LIMIT], K2: [OK], K3: [OK]}, K2, f"primary {WORKSPACE_LOGGED}, secondary usable",
        [K1, K2], [], None),
    "primary out of credits": (
        {K1: [CREDIT_BALANCE], K2: [OK], K3: [OK]}, K2, "primary exhausted (credits limit), secondary usable",
        [K1, K2], [], None),
    "primary at its tier cap": (
        {K1: [TIER_CAP], K2: [OK], K3: [OK]}, K2, f"primary {TIER_LOGGED}, secondary usable", [K1, K2], [], None),
    "primary 402 (billing)": (
        {K1: [BILLING], K2: [OK], K3: [OK]}, K2, "primary exhausted (billing limit), secondary usable",
        [K1, K2], [], None),
    "primary whose retry turns a 529 into an organization limit": (
        {K1: [OVERLOADED, ORGANIZATION_LIMIT], K2: [OK], K3: [OK]}, K2,
        f"primary {ORGANIZATION_LOGGED}, secondary usable", [K1, K1, K2], [(K1, "http 529")], None),
    "secondary 529 twice after an exhausted primary": (
        {K1: [ORGANIZATION_LIMIT], K2: [OVERLOADED], K3: [OK]}, K2,
        f"primary {ORGANIZATION_LOGGED}, secondary inconclusive (http 529)", [K1, K2, K2], [(K2, "http 529")],
        None),
    # Two exhausted keys move the round to the tertiary key.
    "usable tertiary after two exhausted keys": (
        {K1: [CREDIT_BALANCE], K2: [ORGANIZATION_LIMIT], K3: [OK]}, K3,
        f"primary exhausted (credits limit), secondary {ORGANIZATION_LOGGED}, tertiary usable", [K1, K2, K3], [],
        None),
    "tertiary 529 twice after two exhausted keys": (
        {K1: [WORKSPACE_LIMIT], K2: [TIER_CAP], K3: [OVERLOADED]}, K3,
        f"primary {WORKSPACE_LOGGED}, secondary {TIER_LOGGED}, tertiary inconclusive (http 529)",
        [K1, K2, K3, K3], [(K3, "http 529")], None),
    # An unset or empty secondary is passed over unprobed.
    "unset secondary": (
        {K1: [ORGANIZATION_LIMIT], K2: UNSET, K3: [OK]}, K3,
        f"primary {ORGANIZATION_LOGGED}, secondary not configured, tertiary usable", [K1, K3], [], None),
    "empty secondary": (
        {K1: [ORGANIZATION_LIMIT], K2: EMPTY, K3: [OK]}, K3,
        f"primary {ORGANIZATION_LOGGED}, secondary not configured, tertiary usable", [K1, K3], [], None),
}


@pytest.mark.parametrize("case", CHAIN_CASES)
def test_cli_runs_the_key_chain_as_the_source_did(standin, keychain_copy, case):
    answers, chosen, reached, probes, relayed, timeout = CHAIN_CASES[case]
    keychain = keychain_copy(standin) if timeout is None else keychain_copy(standin, timeout=timeout)
    plan(standin, {variable: planned for variable, planned in answers.items() if isinstance(planned, list)})
    keys = {variable: (KEYS[variable] if isinstance(planned, list) else planned)
            for variable, planned in answers.items()}
    result = run_copy(standin, keychain, keys)
    assert result.stdout == chosen + "\n"
    assert result.stderr == "".join(relay_line(*line) for line in relayed) + chosen_line(chosen, reached)
    assert probes_sent(standin) == probes
