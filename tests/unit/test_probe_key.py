"""Tests of keychain/probe_key.py, the reviewer key probe, against the loopback stand-in.

The probe is run as the key choice will run it, python3 -I with the key's
variable name as its only argument. PR_AGENT_KEY_PROBE_URL points it at the
stand-in (tests/standin.py), which answers each request from the answers the
test plans for the key and records every request it receives, so a test
asserts the class line, the stderr and exactly the requests sent.
"""

import hashlib
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PROBE = REPO / "keychain" / "probe_key.py"

# The class line grammar, copied from reviewer_key_class_re in the source's
# build/deploy/pr-agent/run-review.sh, line 488 (tsmulms, commit
# e739ec9d9eaf6348ff6bd2433d00cc7d6a3e3135). Every class line the probe
# prints must match it whole.
CLASS_RE = re.compile(
    r"^(usable|rejected|exhausted (organization|workspace|tier)"
    r"( [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00Z)?|exhausted (credits|billing)"
    r"|inconclusive (key unset|refused override|redirect refused|timeout|network error|model missing"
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
# The probe's timeout (PR_AGENT_KEY_PROBE_TIMEOUT) decides a case only where
# a hang must end in it. A hang never ends from the stand-in's side, so in
# a case whose every attempt hangs the timeout can only fire, and its length
# sets nothing but the duration. Every other case runs with a timeout as
# long as the test's own wait, so no delay of either process can turn an
# answer into a timeout: a delay that long fails the test on its own wait
# instead. The one case in between, a hang and then a 200, needs the
# stand-in to answer the second attempt within the same timeout that ended
# the first, so it runs with 10 s, against the 3.4 s of CLOCK_MONOTONIC for
# which a suspend of the machine once froze both processes.
ANSWER_TIMEOUT = str(TEST_WAIT_SECONDS)
HANG_TIMEOUT = "1"
HANG_THEN_ANSWER_TIMEOUT = "10"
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


def run_probe(standin, argv=(KEY_VARIABLE,), **env):
    """Runs the probe with the arguments argv and the test environment.

    The environment holds the key in KEY_VARIABLE and the three overrides
    (the stand-in's URL, ANSWER_TIMEOUT, no retry pause) and nothing else; env
    changes it, None unsetting a variable. Every run is checked for leaks: no
    stdout, no stderr and no stand-in record may contain a secret text, and a
    run that exits 0 prints one line matching CLASS_RE.
    """
    environment = {
        KEY_VARIABLE: KEY,
        "PR_AGENT_KEY_PROBE_URL": standin.url + "/v1/messages",
        "PR_AGENT_KEY_PROBE_TIMEOUT": ANSWER_TIMEOUT,
        "PR_AGENT_KEY_PROBE_RETRY_PAUSE": "0",
    }
    for name, value in env.items():
        if value is None:
            environment.pop(name, None)
        else:
            environment[name] = value
    result = subprocess.run(
        [sys.executable, "-I", str(PROBE), *argv],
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
def test_prints_the_class_of_a_decided_answer_after_one_request(standin, case):
    answers, line = DECIDED[case]
    plan(standin, *answers)
    assert_class(run_probe(standin), line)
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
def test_retries_a_transient_answer_once_and_prints_the_second(standin, case):
    answer, reason, timeout = RETRIED_TWICE[case]
    plan(standin, answer, answer, OK)
    result = run_probe(standin, PR_AGENT_KEY_PROBE_TIMEOUT=timeout)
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
def test_a_transient_answer_followed_by_200_is_usable(standin, case):
    answer, reason, timeout = RETRIED_THEN_200[case]
    plan(standin, answer, OK)
    assert_class(run_probe(standin, PR_AGENT_KEY_PROBE_TIMEOUT=timeout), "usable", retry_line(reason))
    assert sent(standin) == [PROBE_REQUEST, PROBE_REQUEST]


def test_the_retry_can_reveal_an_exhausted_key(standin):
    plan(standin, OVERLOADED, ORGANIZATION_LIMIT, OK)
    assert_class(run_probe(standin), "exhausted organization 2026-12-01T00:00:00Z", retry_line("http 529"))
    assert sent(standin) == [PROBE_REQUEST, PROBE_REQUEST]


def arrival_spacing(standin) -> float:
    arrivals = [entry["arrived_at"] for entry in standin.requests()]
    assert len(arrivals) == 2, arrivals
    return arrivals[1] - arrivals[0]


@pytest.mark.parametrize("pause", [None, ""], ids=["unset", "empty"])
def test_the_default_pause_separates_the_two_attempts(standin, pause):
    plan(standin, OVERLOADED, OK)
    assert_class(run_probe(standin, PR_AGENT_KEY_PROBE_RETRY_PAUSE=pause), "usable", retry_line("http 529"))
    assert arrival_spacing(standin) >= DEFAULT_RETRY_PAUSE_SECONDS


def test_baseline_a_client_that_follows_a_redirect_sends_a_second_recorded_request(standin):
    plan(standin, {"redirect_to": "/v1/redirected"})
    status, _ = post_messages(standin, PROBE_BODY, PROBE_HEADERS)
    # The redirected request reaches the stand-in's GitLab side, which this
    # scenario gives no token, so it answers 401.
    assert status == 401
    assert sent(standin) == [PROBE_REQUEST, ("GET", "/v1/redirected", fingerprint(KEY))]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_refuses_a_redirect_and_sends_nothing_further(standin, status):
    plan(standin, {"status": status, "redirect_to": "/v1/redirected"}, OK)
    assert_class(run_probe(standin), "inconclusive redirect refused")
    assert sent(standin) == [PROBE_REQUEST]


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_an_unset_or_empty_key_sends_nothing(standin, value):
    plan(standin, OK)
    assert_class(run_probe(standin, **{KEY_VARIABLE: value}), "inconclusive key unset")
    assert sent(standin) == []


# Each names the stand-in by a host outside the probe's loopback set: 127.1
# and 2130706433 resolve to 127.0.0.1, so a probe that accepted one would
# reach the stand-in and be recorded; the third hides 127.1 behind user
# information.
@pytest.mark.parametrize("host", ["127.1", "2130706433", "127.0.0.1@127.1"])
def test_refuses_an_override_that_is_not_loopback_and_sends_nothing(standin, host):
    plan(standin, OK)
    port = standin.url.rsplit(":", 1)[1]
    result = run_probe(standin, PR_AGENT_KEY_PROBE_URL=f"http://{host}:{port}/v1/messages")
    assert_class(result, "inconclusive refused override")
    assert sent(standin) == []


def test_a_key_the_scenario_does_not_name_is_rejected_under_its_own_fingerprint(standin):
    plan(standin, OK)
    result = run_probe(standin, ("OTHER_KEY",), OTHER_KEY=UNPLANNED_KEY)
    assert_class(result, "rejected")
    assert sent(standin) == [("POST", "/v1/messages", fingerprint(UNPLANNED_KEY))]


def test_a_key_that_cannot_be_sent_as_a_header_is_a_probe_error_that_echoes_nothing(standin):
    plan(standin, OK, key=LINE_BREAK_KEY)
    assert_class(run_probe(standin, **{KEY_VARIABLE: LINE_BREAK_KEY}), "inconclusive probe error")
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


TIMEOUT_REFUSAL = "probe_key.py: PR_AGENT_KEY_PROBE_TIMEOUT is not a positive number of seconds"
PAUSE_REFUSAL = "probe_key.py: PR_AGENT_KEY_PROBE_RETRY_PAUSE is not a non-negative number of seconds"
ARGUMENT_COUNT_REFUSAL = "usage: probe_key.py <VARIABLE_NAME> (expects exactly one argument, the variable's name)"
ARGUMENT_NAME_REFUSAL = "usage: probe_key.py <VARIABLE_NAME> (the argument is not an environment variable name)"


@pytest.mark.parametrize("argv", [(), (KEY_VARIABLE, KEY)], ids=["none", "two"])
def test_a_wrong_argument_count_is_a_usage_error(standin, argv):
    plan(standin, OK)
    assert_usage_error(standin, run_probe(standin, argv), ARGUMENT_COUNT_REFUSAL, KEY)


@pytest.mark.parametrize("argument", [KEY, "1ANTHROPIC_API_KEY"], ids=["the key value", "a leading digit"])
def test_an_argument_that_is_not_a_variable_name_is_a_usage_error_that_echoes_nothing(standin, argument):
    plan(standin, OK)
    assert_usage_error(standin, run_probe(standin, (argument,)), ARGUMENT_NAME_REFUSAL, argument)


@pytest.mark.parametrize("timeout", ["0", "-2.75", "nan", "inf", "test-timeout-7c1d"])
def test_an_invalid_timeout_override_is_a_usage_error_that_echoes_nothing(standin, timeout):
    plan(standin, OK)
    result = run_probe(standin, PR_AGENT_KEY_PROBE_TIMEOUT=timeout)
    assert_usage_error(standin, result, TIMEOUT_REFUSAL, timeout)


@pytest.mark.parametrize("pause", ["-2.75", "nan", "inf", "test-pause-4b9e"])
def test_an_invalid_pause_override_is_a_usage_error_that_echoes_nothing(standin, pause):
    plan(standin, OK)
    result = run_probe(standin, PR_AGENT_KEY_PROBE_RETRY_PAUSE=pause)
    assert_usage_error(standin, result, PAUSE_REFUSAL, pause)
