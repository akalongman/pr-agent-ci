"""Tests of keychain/probe_key.py, the reviewer key probe, against the loopback stand-in.

The probe is run as the key choice will run it, python3 -I with the key's
variable name as its only argument, but always from a copy of keychain/ that
the keychain_copy fixture (conftest.py) makes: in the copy, ENDPOINT is the
stand-in's /v1/messages and the timeout and the retry pause are the ones the
case gives. The stand-in (tests/standin.py) answers each request from the
answers the test plans for the key and records every request it receives,
so a test asserts the class line, the stderr and exactly the requests sent.
No test runs keychain/probe_key.py itself, so no run can reach the real API;
one test reads it to show that it holds no test hook and sends to the real
endpoint.
"""

import ast
import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from conftest import KEYCHAIN_SOURCE, copy_keychain

SHIPPED_PROBE = KEYCHAIN_SOURCE / "probe_key.py"
SHIPPED_ENDPOINT = "https://api.anthropic.com/v1/messages"

# The class line grammar: reviewer_key_class_re in the source's
# build/deploy/pr-agent/run-review.sh, line 488 (tsmulms, commit
# e739ec9d9eaf6348ff6bd2433d00cc7d6a3e3135), without its "refused override"
# alternative, a class the probe no longer has. Every class line the probe
# prints must match it whole.
CLASS_RE = re.compile(
    r"^(usable|rejected|exhausted (organization|workspace|tier)"
    r"( [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00Z)?|exhausted (credits|billing)"
    r"|inconclusive (key unset|redirect refused|timeout|network error|model missing"
    r"|probe error|http [1-9][0-9]{2}))$"
)

KEY_VARIABLE = "ANTHROPIC_API_KEY"
KEY = "test-primary-anthropic-key-5c1f8e"
# A key no scenario names, so the stand-in answers it 401.
UNPLANNED_KEY = "test-unplanned-anthropic-key-3e7b10"
# A key http.client refuses to send as a header value.
LINE_BREAK_KEY_FIRST_LINE = "test-line-break-anthropic-key-8a4f21"
LINE_BREAK_KEY = LINE_BREAK_KEY_FIRST_LINE + "\nX-Injected: 1"
PROBE_MODEL = "claude-haiku-5-5"
# How long a test waits for one probe run, or for one answer it asks the
# stand-in for directly, before it fails.
TEST_WAIT_SECONDS = 60
# The copy's timeout (its DEFAULT_TIMEOUT_SECONDS, which keychain_copy sets)
# decides a case only where a hang must end in it. A hang never ends from
# the stand-in's side, so in a case whose every attempt hangs the timeout can
# only fire, and its length sets nothing but the duration. Every other case
# runs with a timeout as long as the test's own wait, the keychain_copy
# default (test_the_copy_is_the_shipped_keychain_with_its_constants_replaced
# checks that the two agree), so no delay of either process can turn an
# answer into a timeout: a delay that long fails the test on its own wait
# instead. The one case in between, a hang and then a 200, needs the
# stand-in to answer the second attempt within the same timeout that ended
# the first, so it runs with 10 s, against the 3.4 s of CLOCK_MONOTONIC for
# which a suspend of the machine once froze both processes. Every copy waits
# no time before its retry (retry_pause 0, the keychain_copy default) except
# in the one case that measures the shipped pause, DEFAULT_RETRY_PAUSE_SECONDS.
ANSWER_TIMEOUT = float(TEST_WAIT_SECONDS)
HANG_TIMEOUT = 1.0
HANG_THEN_ANSWER_TIMEOUT = 10.0
DEFAULT_RETRY_PAUSE_SECONDS = 5

# The provider texts the planned answers carry. No output may contain one.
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
TIER_CAP_NO_INSTANT_MESSAGE = "The monthly spend limit of the test usage tier is reached."
BILLING_MESSAGE = "The test organization has a problem with its billing or payment information."
RATE_LIMIT_MESSAGE = "This request would exceed the per-minute rate limit of the test organization."
UNMATCHED_400_MESSAGE = "messages.0.content: the test refuses this request for a reason that is no budget stop."
MODEL_REFUSED_MESSAGE = f"model: {PROBE_MODEL} is not served to the test organization."
NOT_FOUND_MESSAGE = "The test serves no model by the name this probe asked for."
OVERLOADED_MESSAGE = "The test reports the API as temporarily overloaded."
SERVER_ERROR_MESSAGE = "The test reports an internal server error."
GATEWAY_TIMEOUT_MESSAGE = "The test gateway gave up waiting for the API to answer."
PERMISSION_MESSAGE = "The test key may not call the Messages API."
NON_JSON_400_TEXT = "Bad request: the test gateway could not parse the probe request."
HTML_200_TEXT = "<html><body><h1>Test gateway</h1><p>served with status 200</p></body></html>"
HTML_401_TEXT = "<html><body><h1>Test gateway</h1><p>sign-in required, status 401</p></body></html>"
# The stand-in's own answer texts: its 401 for a key no scenario names and its
# 400 for a request that is not the probe's.
STANDIN_AUTHENTICATION_MESSAGE = "invalid x-api-key"
STANDIN_UNEXPECTED_REQUEST = "unexpected probe request"

SECRET_TEXTS = [
    KEY, UNPLANNED_KEY, LINE_BREAK_KEY, LINE_BREAK_KEY_FIRST_LINE,
    ORGANIZATION_LIMIT_MESSAGE, WORKSPACE_LIMIT_MESSAGE, CREDIT_BALANCE_MESSAGE, TIER_CAP_MESSAGE,
    TIER_CAP_NO_INSTANT_MESSAGE, BILLING_MESSAGE, RATE_LIMIT_MESSAGE, UNMATCHED_400_MESSAGE,
    MODEL_REFUSED_MESSAGE, NOT_FOUND_MESSAGE, OVERLOADED_MESSAGE, SERVER_ERROR_MESSAGE,
    GATEWAY_TIMEOUT_MESSAGE, PERMISSION_MESSAGE, NON_JSON_400_TEXT, HTML_200_TEXT, HTML_401_TEXT,
    STANDIN_AUTHENTICATION_MESSAGE, STANDIN_UNEXPECTED_REQUEST,
]


def anthropic_error(status, error_type, message, error_code=None):
    """An answer with Anthropic's error body, plus error.details.error_code when given."""
    error = {"type": error_type, "message": message}
    if error_code is not None:
        error["details"] = {"error_code": error_code}
    return {"status": status, "body": {"type": "error", "error": error}}


OK = {"status": 200}
HANG = {"hang": True}
DROP = {"drop": True}
HTML_200 = {"status": 200, "body": HTML_200_TEXT}
HTML_401 = {"status": 401, "body": HTML_401_TEXT}
PERMISSION = anthropic_error(403, "permission_error", PERMISSION_MESSAGE)
BILLING = anthropic_error(402, "billing_error", BILLING_MESSAGE)
ORGANIZATION_LIMIT = anthropic_error(400, "invalid_request_error", ORGANIZATION_LIMIT_MESSAGE)
WORKSPACE_LIMIT = anthropic_error(400, "invalid_request_error", WORKSPACE_LIMIT_MESSAGE)
CREDIT_BALANCE = anthropic_error(400, "invalid_request_error", CREDIT_BALANCE_MESSAGE)
TIER_CAP = anthropic_error(429, "rate_limit_error", TIER_CAP_MESSAGE, "enforced_spend_limit_reached")
TIER_CAP_NO_INSTANT = anthropic_error(429, "rate_limit_error", TIER_CAP_NO_INSTANT_MESSAGE,
                                      "enforced_spend_limit_reached")
RATE_LIMIT = anthropic_error(429, "rate_limit_error", RATE_LIMIT_MESSAGE)
UNMATCHED_400 = anthropic_error(400, "invalid_request_error", UNMATCHED_400_MESSAGE)
MODEL_REFUSED = anthropic_error(400, "invalid_request_error", MODEL_REFUSED_MESSAGE)
NOT_FOUND = anthropic_error(404, "not_found_error", NOT_FOUND_MESSAGE)
OVERLOADED = anthropic_error(529, "overloaded_error", OVERLOADED_MESSAGE)
SERVER_ERROR = anthropic_error(500, "api_error", SERVER_ERROR_MESSAGE)
GATEWAY_TIMEOUT = anthropic_error(504, "timeout_error", GATEWAY_TIMEOUT_MESSAGE)
NON_JSON_400 = {"status": 400, "body": NON_JSON_400_TEXT}


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


PROBE_REQUEST = ("POST", "/v1/messages", fingerprint(KEY))


def retry_line(reason: str) -> str:
    return f"probe_key.py: retrying once after inconclusive ({reason})\n"


def plan(standin, *answers, key=KEY):
    """Loads a scenario answering the key's successive probe requests with the answers, the last repeating."""
    standin.load({"anthropic": {key: list(answers)}})


def sent(standin) -> list[tuple]:
    """The recorded requests as (method, path, key_sha256), oldest first."""
    return [(entry["method"], entry["path"], entry.get("key_sha256")) for entry in standin.requests()]


def run_copy(standin, keychain: Path, argv, environment: dict):
    """Runs the probe of the copy keychain with the arguments argv and exactly the environment given.

    Every run is checked for leaks: no stdout, no stderr and no stand-in
    record may contain a secret text, and a run that exits 0 prints one line
    matching CLASS_RE.
    """
    result = subprocess.run(
        [sys.executable, "-I", str(keychain / "probe_key.py"), *argv],
        env=environment, capture_output=True, text=True, timeout=TEST_WAIT_SECONDS,
    )
    record = json.dumps(standin.requests())
    for secret in SECRET_TEXTS:
        assert secret not in result.stdout, "a secret text reached stdout"
        assert secret not in result.stderr, "a secret text reached stderr"
        assert secret not in record, "a secret text reached the stand-in record"
    if result.returncode == 0:
        assert result.stdout.endswith("\n") and result.stdout.count("\n") == 1, result.stdout
        assert CLASS_RE.fullmatch(result.stdout[:-1]), result.stdout
    return result


def run_probe(standin, keychain: Path, argv=(KEY_VARIABLE,), **env):
    """Runs the probe of the copy keychain with the arguments argv and the test environment.

    The environment holds the key in KEY_VARIABLE and no_proxy and NO_PROXY
    set to *, as keychain_copy leaves os.environ, and nothing else; env
    changes it, None unsetting a variable. The run is checked as run_copy
    checks it.
    """
    environment = {KEY_VARIABLE: KEY, "no_proxy": "*", "NO_PROXY": "*"}
    for name, value in env.items():
        if value is None:
            environment.pop(name, None)
        else:
            environment[name] = value
    return run_copy(standin, keychain, argv, environment)


def assert_class(result, line: str, stderr: str = "") -> None:
    assert result.returncode == 0, result.stderr
    assert result.stdout == line + "\n"
    assert result.stderr == stderr


def assert_usage_error(standin, result, message: str, *not_echoed: str) -> None:
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == message + "\n"
    for value in not_echoed:
        assert value not in result.stderr
    assert sent(standin) == []


def post_messages(standin, body: dict, headers: dict):
    """Sends one POST /v1/messages straight to the stand-in, following redirects as urllib does.

    Returns the final answer's (status, body text).
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        standin.url + "/v1/messages", data=json.dumps(body).encode(), method="POST",
        headers={"content-type": "application/json", **headers},
    )
    try:
        with opener.open(request, timeout=TEST_WAIT_SECONDS) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        try:
            return error.code, error.read().decode()
        finally:
            error.close()


PROBE_BODY = {"model": PROBE_MODEL, "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}]}
PROBE_HEADERS = {"x-api-key": KEY, "anthropic-version": "2023-06-01"}


# Answers decided by the first attempt. The second planned answer is of
# another class, so a retry would show in the class line as well as in the
# record.
DECIDED = {
    "200": ([OK, PERMISSION], "usable"),
    "200 with an HTML body": ([HTML_200, PERMISSION], "usable"),
    "401": ([HTML_401, OK], "rejected"),
    "403": ([PERMISSION, OK], "rejected"),
    "402": ([BILLING, OK], "exhausted billing"),
    "400 organization limit": ([ORGANIZATION_LIMIT, OK], "exhausted organization 2026-12-01T00:00:00Z"),
    "400 workspace limit": ([WORKSPACE_LIMIT, OK], "exhausted workspace 2026-11-15T06:30:00Z"),
    "400 credit balance": ([CREDIT_BALANCE, OK], "exhausted credits"),
    "429 tier cap with an instant": ([TIER_CAP, OK], "exhausted tier 2027-01-01T00:00:00Z"),
    "429 tier cap without an instant": ([TIER_CAP_NO_INSTANT, OK], "exhausted tier"),
    "400 budget message under another error type": (
        [{"status": 400, "body": {"type": "error", "error": {"type": "api_error",
                                                            "message": ORGANIZATION_LIMIT_MESSAGE}}}, OK],
        "inconclusive http 400"),
    "400 budget message without the top-level type": (
        [{"status": 400, "body": {"error": {"type": "invalid_request_error",
                                            "message": ORGANIZATION_LIMIT_MESSAGE}}}, OK],
        "inconclusive http 400"),
    "400 budget message as the error itself": (
        [{"status": 400, "body": {"type": "error", "error": ORGANIZATION_LIMIT_MESSAGE}}, OK],
        "inconclusive http 400"),
    "400 budget message as plain text": ([{"status": 400, "body": ORGANIZATION_LIMIT_MESSAGE}, OK],
                                         "inconclusive http 400"),
    "400 that is not JSON": ([NON_JSON_400, OK], "inconclusive http 400"),
    "400 with no budget message": ([UNMATCHED_400, OK], "inconclusive http 400"),
    "404": ([NOT_FOUND, OK], "inconclusive model missing"),
    "400 naming the probe model": ([MODEL_REFUSED, OK], "inconclusive model missing"),
}


@pytest.mark.parametrize("case", DECIDED)
def test_prints_the_class_of_a_decided_answer_after_one_request(standin, keychain_copy, case):
    answers, line = DECIDED[case]
    plan(standin, *answers)
    assert_class(run_probe(standin, keychain_copy(standin)), line)
    assert sent(standin) == [PROBE_REQUEST]


# Answers the probe retries once, each with the probe timeout it runs with.
# The third planned answer would print another class, so a third request
# could not go unseen.
RETRIED_TWICE = {
    "500": (SERVER_ERROR, "http 500", ANSWER_TIMEOUT),
    "529": (OVERLOADED, "http 529", ANSWER_TIMEOUT),
    "429 that is not the tier cap": (RATE_LIMIT, "http 429", ANSWER_TIMEOUT),
    "hang": (HANG, "timeout", HANG_TIMEOUT),
    "drop": (DROP, "network error", ANSWER_TIMEOUT),
}


@pytest.mark.parametrize("case", RETRIED_TWICE)
def test_retries_a_transient_answer_once_and_prints_the_second(standin, keychain_copy, case):
    answer, reason, timeout = RETRIED_TWICE[case]
    plan(standin, answer, answer, OK)
    result = run_probe(standin, keychain_copy(standin, timeout=timeout))
    assert_class(result, f"inconclusive {reason}", retry_line(reason))
    assert sent(standin) == [PROBE_REQUEST, PROBE_REQUEST]


RETRIED_THEN_200 = {
    "500": (SERVER_ERROR, "http 500", ANSWER_TIMEOUT),
    "529": (OVERLOADED, "http 529", ANSWER_TIMEOUT),
    "504": (GATEWAY_TIMEOUT, "http 504", ANSWER_TIMEOUT),
    "429 that is not the tier cap": (RATE_LIMIT, "http 429", ANSWER_TIMEOUT),
    "hang": (HANG, "timeout", HANG_THEN_ANSWER_TIMEOUT),
    "drop": (DROP, "network error", ANSWER_TIMEOUT),
}


@pytest.mark.parametrize("case", RETRIED_THEN_200)
def test_a_transient_answer_followed_by_200_is_usable(standin, keychain_copy, case):
    answer, reason, timeout = RETRIED_THEN_200[case]
    plan(standin, answer, OK)
    assert_class(run_probe(standin, keychain_copy(standin, timeout=timeout)), "usable", retry_line(reason))
    assert sent(standin) == [PROBE_REQUEST, PROBE_REQUEST]


def test_the_retry_can_reveal_an_exhausted_key(standin, keychain_copy):
    plan(standin, OVERLOADED, ORGANIZATION_LIMIT, OK)
    result = run_probe(standin, keychain_copy(standin))
    assert_class(result, "exhausted organization 2026-12-01T00:00:00Z", retry_line("http 529"))
    assert sent(standin) == [PROBE_REQUEST, PROBE_REQUEST]


def arrival_spacing(standin) -> float:
    arrivals = [entry["arrived_at"] for entry in standin.requests()]
    assert len(arrivals) == 2, arrivals
    return arrivals[1] - arrivals[0]


def test_the_default_pause_separates_the_two_attempts(standin, keychain_copy):
    plan(standin, OVERLOADED, OK)
    # retry_pause=None keeps the shipped RETRY_PAUSE_SECONDS in the copy.
    keychain = keychain_copy(standin, retry_pause=None)
    assert_class(run_probe(standin, keychain), "usable", retry_line("http 529"))
    assert arrival_spacing(standin) >= DEFAULT_RETRY_PAUSE_SECONDS


def test_baseline_a_client_that_follows_a_redirect_sends_a_second_recorded_request(standin):
    plan(standin, {"redirect_to": "/v1/redirected"})
    status, _ = post_messages(standin, PROBE_BODY, PROBE_HEADERS)
    # The redirected request reaches the stand-in's GitLab side, which this
    # scenario gives no token, so it answers 401.
    assert status == 401
    assert sent(standin) == [PROBE_REQUEST, ("GET", "/v1/redirected", fingerprint(KEY))]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_refuses_a_redirect_and_sends_nothing_further(standin, keychain_copy, status):
    plan(standin, {"status": status, "redirect_to": "/v1/redirected"}, OK)
    assert_class(run_probe(standin, keychain_copy(standin)), "inconclusive redirect refused")
    assert sent(standin) == [PROBE_REQUEST]


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_an_unset_or_empty_key_sends_nothing(standin, keychain_copy, value):
    plan(standin, OK)
    assert_class(run_probe(standin, keychain_copy(standin), **{KEY_VARIABLE: value}), "inconclusive key unset")
    assert sent(standin) == []


def test_a_key_the_scenario_does_not_name_is_rejected_under_its_own_fingerprint(standin, keychain_copy):
    plan(standin, OK)
    result = run_probe(standin, keychain_copy(standin), ("OTHER_KEY",), OTHER_KEY=UNPLANNED_KEY)
    assert_class(result, "rejected")
    assert sent(standin) == [("POST", "/v1/messages", fingerprint(UNPLANNED_KEY))]


def test_a_key_that_cannot_be_sent_as_a_header_is_a_probe_error_that_echoes_nothing(standin, keychain_copy):
    plan(standin, OK, key=LINE_BREAK_KEY)
    result = run_probe(standin, keychain_copy(standin), **{KEY_VARIABLE: LINE_BREAK_KEY})
    assert_class(result, "inconclusive probe error")
    assert sent(standin) == []


def test_baseline_the_standin_answers_a_request_without_a_key_401(standin):
    plan(standin, OK)
    status, body = post_messages(standin, PROBE_BODY, {"anthropic-version": "2023-06-01"})
    assert (status, json.loads(body)["error"]["type"]) == (401, "authentication_error")
    assert sent(standin) == [("POST", "/v1/messages", "unset")]


@pytest.mark.parametrize("body, headers", [
    ({**PROBE_BODY, "model": "claude-other-model"}, PROBE_HEADERS),
    ({**PROBE_BODY, "max_tokens": 2}, PROBE_HEADERS),
    ({**PROBE_BODY, "max_tokens": True}, PROBE_HEADERS),
    (PROBE_BODY, {"x-api-key": KEY}),
], ids=["another model", "max_tokens 2", "max_tokens true", "no anthropic-version"])
def test_baseline_the_standin_answers_a_request_that_is_not_the_probes_400(standin, body, headers):
    plan(standin, OK)
    assert post_messages(standin, PROBE_BODY, PROBE_HEADERS) == (200, "")
    assert post_messages(standin, body, headers) == (400, STANDIN_UNEXPECTED_REQUEST)
    assert sent(standin) == [PROBE_REQUEST, PROBE_REQUEST]


ARGUMENT_COUNT_REFUSAL = "usage: probe_key.py <VARIABLE_NAME> (expects exactly one argument, the variable's name)"
ARGUMENT_NAME_REFUSAL = "usage: probe_key.py <VARIABLE_NAME> (the argument is not an environment variable name)"


@pytest.mark.parametrize("argv", [(), (KEY_VARIABLE, KEY)], ids=["none", "two"])
def test_a_wrong_argument_count_is_a_usage_error(standin, keychain_copy, argv):
    plan(standin, OK)
    result = run_probe(standin, keychain_copy(standin), argv)
    assert_usage_error(standin, result, ARGUMENT_COUNT_REFUSAL, KEY)


@pytest.mark.parametrize("argument", [KEY, "1ANTHROPIC_API_KEY"], ids=["the key value", "a leading digit"])
def test_an_argument_that_is_not_a_variable_name_is_a_usage_error_that_echoes_nothing(standin, keychain_copy, argument):
    plan(standin, OK)
    result = run_probe(standin, keychain_copy(standin), (argument,))
    assert_usage_error(standin, result, ARGUMENT_NAME_REFUSAL, argument)


# The names os gives the environment. The shipped probe may reach it once:
# to read the key, by the name its one argument gives.
ENVIRONMENT_NAMES = {"environ", "environb", "getenv", "getenvb"}


def test_the_shipped_probe_reads_no_test_variable():
    text = SHIPPED_PROBE.read_text(encoding="utf-8")
    assert "PR_AGENT_KEY_PROBE_" not in text
    assert "refused override" not in text
    tree = ast.parse(text)
    endpoints = [
        ast.literal_eval(node.value) for node in tree.body
        if isinstance(node, ast.Assign) and [ast.unparse(target) for target in node.targets] == ["ENDPOINT"]
    ]
    assert endpoints == [SHIPPED_ENDPOINT]
    accesses = [
        node for node in ast.walk(tree)
        if (isinstance(node, ast.Attribute) and node.attr in ENVIRONMENT_NAMES)
        or (isinstance(node, ast.Name) and node.id in ENVIRONMENT_NAMES)
        or (isinstance(node, ast.alias) and node.name in ENVIRONMENT_NAMES)
    ]
    reads = [
        ast.unparse(node) for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.value in accesses
    ]
    assert [ast.unparse(node) for node in accesses] == ["os.environ"]
    assert reads == ["os.environ.get(variable_name, '')"]


def test_the_shipped_probe_holds_one_url_literal_the_endpoint():
    # A second URL in the code could send the key somewhere no copy's ENDPOINT
    # replaces. Every string literal of the parsed file counts: the parts of
    # an f-string and the docstrings too, since a URL that belongs in prose
    # goes in a comment, as the probe's documentation links do. Comments are
    # not in the syntax tree, so they never count.
    tree = ast.parse(SHIPPED_PROBE.read_text(encoding="utf-8"))
    [endpoint] = [
        ast.literal_eval(node.value) for node in tree.body
        if isinstance(node, ast.Assign) and [ast.unparse(target) for target in node.targets] == ["ENDPOINT"]
    ]
    urls = [
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))
        and ("://" if isinstance(node.value, str) else b"://") in node.value
    ]
    assert urls == [endpoint]


@pytest.mark.parametrize("options, timeout, pause", [
    ({}, ANSWER_TIMEOUT, 0),
    ({"timeout": HANG_TIMEOUT, "retry_pause": None}, HANG_TIMEOUT, None),
], ids=["defaults", "a short timeout and the shipped pause"])
def test_the_copy_is_the_shipped_keychain_with_its_constants_replaced(standin, keychain_copy, options, timeout, pause):
    keychain = keychain_copy(standin, **options)
    assert keychain.name == "keychain"
    assert list(keychain.parent.iterdir()) == [keychain]
    shipped = sorted(
        path.relative_to(KEYCHAIN_SOURCE) for path in KEYCHAIN_SOURCE.rglob("*")
        if "__pycache__" not in path.relative_to(KEYCHAIN_SOURCE).parts
    )
    assert sorted(path.relative_to(keychain) for path in keychain.rglob("*")) == shipped
    for relative in shipped:
        if relative != Path("probe_key.py") and (KEYCHAIN_SOURCE / relative).is_file():
            assert (keychain / relative).read_bytes() == (KEYCHAIN_SOURCE / relative).read_bytes(), relative
    shipped_lines = SHIPPED_PROBE.read_text(encoding="utf-8").splitlines()
    copied_lines = (keychain / "probe_key.py").read_text(encoding="utf-8").splitlines()
    assert len(copied_lines) == len(shipped_lines)
    changed = {old.partition(" = ")[0]: new for old, new in zip(shipped_lines, copied_lines) if old != new}
    expected = {
        "ENDPOINT": f"ENDPOINT = {standin.url + '/v1/messages'!r}",
        "DEFAULT_TIMEOUT_SECONDS": f"DEFAULT_TIMEOUT_SECONDS = {timeout!r}",
    }
    if pause is not None:
        expected["RETRY_PAUSE_SECONDS"] = f"RETRY_PAUSE_SECONDS = {pause!r}"
    assert changed == expected


def renamed(text: str, name: str) -> str:
    return re.sub(rf"^{name} = ", f"{name}_RENAMED = ", text, flags=re.MULTILINE)


def assigned_twice(text: str, name: str) -> str:
    return re.sub(rf"^{name} = .*$", r"\g<0>\n\g<0>", text, flags=re.MULTILINE)


def annotated_beside_a_plain_line_in_a_string(text: str, name: str) -> str:
    """The real assignment annotated, so only a copy of its line inside a string starts with "<name> = "."""
    line = re.search(rf"^{name} = .*$", text, re.MULTILINE).group(0)
    annotated = re.sub(rf"^{name} = ", f"{name}: object = ", text, flags=re.MULTILINE)
    return annotated + f'\nNOTE = """\n{line}\n"""\n'


# Each tampering of the probe and the start of the failure it must cause.
TAMPERINGS = {
    "renamed": (renamed, "keychain_copy: 0 lines of "),
    "assigned twice": (assigned_twice, "keychain_copy: 2 lines of "),
    "annotated beside a plain line in a string": (annotated_beside_a_plain_line_in_a_string, "keychain_copy: line "),
}


@pytest.mark.parametrize("tampering", TAMPERINGS)
@pytest.mark.parametrize("constant", ["ENDPOINT", "DEFAULT_TIMEOUT_SECONDS", "RETRY_PAUSE_SECONDS"])
def test_the_copy_fails_when_a_constant_is_missing(tmp_path, constant, tampering):
    tamper, failure = TAMPERINGS[tampering]
    tampered = tmp_path / "tampered"
    shutil.copytree(KEYCHAIN_SOURCE, tampered, ignore=shutil.ignore_patterns("__pycache__"))
    probe = tampered / "probe_key.py"
    shipped = probe.read_text(encoding="utf-8")
    probe.write_text(tamper(shipped, constant), encoding="utf-8")
    assert probe.read_text(encoding="utf-8") != shipped
    # The arguments keychain_copy passes, with the shipped pause kept, so a
    # kept constant is shown to be checked as well.
    with pytest.raises(pytest.fail.Exception, match=re.escape(failure) + f".*'{constant} = '"):
        copy_keychain(tampered, tmp_path / "copy" / "keychain", "http://127.0.0.1:9/v1/messages", HANG_TIMEOUT, None)


# Every spelling of a proxy variable that urllib reads.
PROXY_VARIABLES = ["http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "Http_Proxy"]


@contextlib.contextmanager
def refusing_address():
    """A loopback http address whose port is bound but not listening, so every connection to it is refused."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"


def test_baseline_the_copy_sends_through_a_proxy_its_environment_names(standin, keychain_copy):
    plan(standin, OK)
    keychain = keychain_copy(standin)
    with refusing_address() as proxy:
        result = run_probe(standin, keychain, http_proxy=proxy, no_proxy=None, NO_PROXY=None)
    assert_class(result, "inconclusive network error", retry_line("network error"))
    assert sent(standin) == []


def test_the_copy_runs_with_every_host_exempt_from_proxies(standin, keychain_copy, monkeypatch):
    plan(standin, OK)
    with refusing_address() as proxy:
        for name in PROXY_VARIABLES:
            monkeypatch.setenv(name, proxy)
        keychain = keychain_copy(standin)
        # Names, then only the values the fixture set: a proxy value can carry credentials.
        assert sorted(name for name in os.environ if name.lower().endswith("_proxy")) == ["NO_PROXY", "no_proxy"]
        assert os.environ["no_proxy"] == os.environ["NO_PROXY"] == "*"
        # The map is not empty, so urllib on macOS and Windows never falls back
        # to the system's proxy settings, and "*" exempts every host.
        assert urllib.request.getproxies_environment() == {"no": "*"}
        assert urllib.request.proxy_bypass_environment("127.0.0.1")
        result = run_copy(standin, keychain, (KEY_VARIABLE,), {**os.environ, KEY_VARIABLE: KEY})
    assert_class(result, "usable")
    assert sent(standin) == [PROBE_REQUEST]
