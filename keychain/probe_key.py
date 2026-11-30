#!/usr/bin/env python3
"""Probe one Anthropic API key's budget for the key choice.

Usage:
    probe_key.py <VARIABLE_NAME>

Reads the key from the environment variable VARIABLE_NAME, never from argv,
so no process listing carries it, sends a minimal Messages request
(PROBE_MODEL, max_tokens 1), once more after some failures (Retry, below),
and prints exactly one line on stdout, the class of the answer:

    usable                          a 2xx answer, whatever the body
    rejected                        a 401 or 403, whatever the body
    exhausted <scope> [<instant>]   a documented budget stop: <scope> is
                                    organization, workspace, tier, credits
                                    or billing (a 402, whatever the body),
                                    <instant> the resume time the message
                                    states, as YYYY-MM-DDTHH:MM:SSZ (never
                                    for credits or billing, which state none)
    inconclusive <reason>           anything else; <reason> is one of
                                    "key unset", "refused override",
                                    "redirect refused", "timeout",
                                    "network error", "model missing",
                                    "probe error" or "http <status>"

"model missing" means the API refused the probe's request, most likely for
its model, so the key's budget is unknown: a 404, whatever the body, or a 400
in the documented error shape whose message carries none of the budget
messages and contains PROBE_MODEL. A moved ENDPOINT would answer a 404 too.
The budget messages are tried first, so a key whose budget message happens to
name the model stays exhausted.

The status decides first; the body is read only for a 400 or a 429, the two
statuses whose class depends on it (a 402 and a 404 are decided by the status
alone), and one longer than BODY_LIMIT_BYTES is not read to its end and
counts as unrecognised.
Neither the key nor any provider text reaches stdout or stderr: the instant
is rendered again from the integers a strict date pattern matched, and every
reason, the retry line's included, is a fixed phrase or the status code.

Retry: when the first attempt times out,
fails on the network (a URLError other than a timeout, an OSError or an
http.client.HTTPException, a dropped connection included), or is answered
with a 5xx or with a 429 that is not the tier cap, the probe writes one line
on stderr,

    probe_key.py: retrying once after inconclusive (<reason>)

<reason> being the first attempt's reason ("timeout", "network error" or
"http <status>"), waits RETRY_PAUSE_SECONDS, sends the request again and
prints the second attempt's class, whatever it is, so a retry can reveal an
exhausted or a rejected key. Nothing else is retried: a 2xx, any other 4xx,
a refused redirect, a refused override, an unset key and a probe error are
decided at once. An attempt whose body read (a 400's or a 429's, the only
bodies read) times out or fails on the network after the status line
counts as the timeout or network error above and is retried, whatever its
status. A body that a clean close ends early is classed from what arrived
when it is framed by Content-Length or by the close itself; a chunked one
raises http.client.IncompleteRead (an HTTPException) instead, so it counts
as a network error and is retried. A probe therefore sends at most two
requests, each with the full timeout.
PR_AGENT_KEY_PROBE_RETRY_PAUSE (test only; empty counts as unset) replaces
the pause with a non-negative number of seconds.

Destination: ENDPOINT. PR_AGENT_KEY_PROBE_URL (the script tests' stand-in)
replaces it only when it is an http or https URL whose host is 127.0.0.1,
::1 or localhost and that carries no user information; any other non-empty
value sends nothing and prints "inconclusive refused override". No redirect
is followed from any destination, because urllib's redirect handler copies
the key's header onto the redirected request. An HTTP proxy named in the
environment is honoured for ENDPOINT (an https request tunnels through it,
so the proxy never reads the header) and bypassed for a loopback override,
whose plain http request a proxy would read in full.

PR_AGENT_KEY_PROBE_TIMEOUT (test only; empty counts as unset) replaces the
DEFAULT_TIMEOUT_SECONDS timeout, which urllib applies to the connection and
to each read of an attempt, not to the request as a whole.

Stdlib only. Failure posture: every outcome past the argument checks, an
unexpected error included, prints one class line and exits 0, so the probe
can never fail the job by itself; an unset or empty variable prints
"inconclusive key unset" and sends nothing. A usage error (not exactly one
argument, an argument that is not an environment variable name, a
PR_AGENT_KEY_PROBE_TIMEOUT that is not a positive number, or a
PR_AGENT_KEY_PROBE_RETRY_PAUSE that is not a non-negative number) prints one
line on stderr naming it, sends nothing and exits 1. Neither the argument nor
either override's value is echoed, since a mistaken call may pass the key
itself.
"""

import datetime
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ENDPOINT = "https://api.anthropic.com/v1/messages"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
# The cheapest current model, so a probe costs one 1-token request. A retired
# model is expected to answer 404 (a 400 naming it is caught too), which
# prints "inconclusive model missing": the caller learns nothing of the key's
# budget, and every round runs without a budget check until this constant
# names a current model, so the README's bump checklist names this constant.
PROBE_MODEL = "claude-haiku-5-5"
ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_TIMEOUT_SECONDS = 20.0
# The fixed wait before the one retry, so a brief overload can pass. A rate
# limit that outlasts it still ends inconclusive, which keeps the primary key
# as it did before the retry existed.
RETRY_PAUSE_SECONDS = 5
# A budget stop's body is a few hundred bytes, so a longer 400 or 429 body is
# none of them: the probe reads one byte past this and stops there.
BODY_LIMIT_BYTES = 64 * 1024
VARIABLE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
USAGE = "usage: probe_key.py <VARIABLE_NAME>"

# The budget stops that bind every key of an organization or a workspace, as
# documented at https://platform.claude.com/docs/en/api/rate-limits ("Spend
# limits", read 2026-11-04), except the credit-balance message, which that
# page does not list and the job log recorded on 2026-09-16:
#   - a spend limit set on the organization: HTTP 400 invalid_request_error
#     whose message starts ORGANIZATION_LIMIT_PREFIX and states the resume
#     instant ("... on 2026-12-01 at 00:00 UTC");
#   - a spend limit set on the key's workspace: the same, with
#     WORKSPACE_LIMIT_PREFIX;
#   - the prepaid credit balance: HTTP 400 invalid_request_error whose message
#     contains CREDIT_BALANCE_FRAGMENT and states no instant;
#   - the tier's monthly spend cap: HTTP 429 (error.type rate_limit_error, the
#     type a rate limit carries too) told apart by error.details.error_code
#     TIER_CAP_ERROR_CODE, its message stating the instant.
# A reworded message falls through to inconclusive, which keeps the primary
# key and lets the round fail as before, visibly; the README's bump checklist
# names these literals beside PROBE_MODEL.
ORGANIZATION_LIMIT_PREFIX = "You have reached your specified API usage limits"
WORKSPACE_LIMIT_PREFIX = "You have reached your specified workspace API usage limits"
CREDIT_BALANCE_FRAGMENT = "credit balance is too low"
TIER_CAP_ERROR_CODE = "enforced_spend_limit_reached"
# The resume instant as the budget messages state it. ASCII digits only, so
# nothing but the matched numbers can reach the output.
RESUME_INSTANT_RE = re.compile(
    r"\bon ([0-9]{4})-([0-9]{2})-([0-9]{2}) at ([0-9]{2}):([0-9]{2}) UTC\b"
)


class RedirectRefused(Exception):
    """Raised in place of following a redirect."""


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Replaces urllib's redirect handler, which would resend the key's header."""

    def http_error_302(self, req, fp, code, msg, headers):
        if fp is not None:
            fp.close()
        raise RedirectRefused()

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def resolve_timeout():
    """Return the timeout in seconds, or None when the override is not valid."""
    text = os.environ.get("PR_AGENT_KEY_PROBE_TIMEOUT", "")
    if not text:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        seconds = float(text)
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def resolve_retry_pause():
    """Return the retry pause in seconds, or None when the override is not valid."""
    text = os.environ.get("PR_AGENT_KEY_PROBE_RETRY_PAUSE", "")
    if not text:
        return RETRY_PAUSE_SECONDS
    try:
        seconds = float(text)
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def is_loopback_url(text):
    """Return True when text is an http or https URL on a loopback host.

    The host is read from the parsed URL, never from a prefix, so
    http://localhost@example.com/ is not loopback. A URL carrying user
    information is refused whatever its host, and so is one holding a
    character outside visible ASCII: urlsplit drops tabs and line breaks that
    urllib's own parser keeps, so such a URL could be judged on one host and
    sent to another.
    """
    if not all("!" <= char <= "~" for char in text):
        return False
    try:
        parts = urllib.parse.urlsplit(text)
        # Reading .port raises ValueError for a port that is no number in range.
        hostname, _ = parts.hostname, parts.port
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https")
        and hostname in LOOPBACK_HOSTS
        and parts.username is None
        and parts.password is None
    )


def resolve_destination():
    """Return (url, use_environment_proxy), or None for a refused override."""
    override = os.environ.get("PR_AGENT_KEY_PROBE_URL", "")
    if not override:
        return ENDPOINT, True
    if not is_loopback_url(override):
        return None
    return override, False


def read_capped(response):
    """Return the response body, or None when it exceeds BODY_LIMIT_BYTES."""
    body = b""
    while len(body) <= BODY_LIMIT_BYTES:
        chunk = response.read(BODY_LIMIT_BYTES + 1 - len(body))
        if not chunk:
            return body
        body += chunk
    return None


def send_probe(url, key, timeout, use_environment_proxy):
    """Send the probe request and return (status, body).

    The body is read only for a 400 or a 429 (None when it exceeds
    BODY_LIMIT_BYTES) and is b"" otherwise. Network failures and a refused
    redirect propagate as exceptions.
    """
    handlers = [RefuseRedirects()]
    if not use_environment_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(
        url,
        data=json.dumps(
            {
                "model": PROBE_MODEL,
                "max_tokens": 1,
                "messages": [{"role": "user", "content": "ping"}],
            }
        ).encode(),
        headers={
            "x-api-key": key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        },
        method="POST",
    )
    try:
        response = opener.open(request, timeout=timeout)
        status = response.status
    except urllib.error.HTTPError as error:
        response, status = error, error.code
    try:
        body = read_capped(response) if status in (400, 429) else b""
    finally:
        response.close()
    return status, body


def parse_error(body):
    """Return (document, error) for a JSON object whose "error" is an object.

    Anything else returns None, a body past BODY_LIMIT_BYTES (None) included.
    """
    if body is None:
        return None
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        return None
    error = document.get("error") if isinstance(document, dict) else None
    return (document, error) if isinstance(error, dict) else None


def invalid_request_message(body):
    """Return the message of a body in the documented 400 error shape, or None.

    The shape is {"type": "error", "error": {"type": "invalid_request_error",
    "message": <string>}}.
    """
    parsed = parse_error(body)
    if parsed is None:
        return None
    document, error = parsed
    message = error.get("message")
    if (
        document.get("type") != "error"
        or error.get("type") != "invalid_request_error"
        or not isinstance(message, str)
    ):
        return None
    return message


def budget_stop(status, body):
    """Return (scope, message) when a 400 or a 429 is a documented budget stop.

    A 400 must carry the documented error shape (invalid_request_message); a
    429 is decided by error.details.error_code alone, whatever error.type
    says. Anything else returns None.
    """
    if status == 429:
        parsed = parse_error(body)
        if parsed is None:
            return None
        _, error = parsed
        details = error.get("details")
        if (
            isinstance(details, dict)
            and details.get("error_code") == TIER_CAP_ERROR_CODE
        ):
            message = error.get("message")
            return "tier", message if isinstance(message, str) else ""
        return None
    if status != 400:
        return None
    message = invalid_request_message(body)
    if message is None:
        return None
    if message.startswith(ORGANIZATION_LIMIT_PREFIX):
        return "organization", message
    if message.startswith(WORKSPACE_LIMIT_PREFIX):
        return "workspace", message
    if CREDIT_BALANCE_FRAGMENT in message:
        return "credits", message
    return None


def resume_instant(message):
    """Return the first RESUME_INSTANT_RE match as ISO 8601 UTC, or None.

    The match must name a real date and time; a first match that does not
    (2026-02-30, 24:00) yields None rather than a later match.
    """
    match = RESUME_INSTANT_RE.search(message)
    if match is None:
        return None
    try:
        instant = datetime.datetime(*(int(part) for part in match.groups()))
    except ValueError:
        return None
    return "{:04d}-{:02d}-{:02d}T{:02d}:{:02d}:00Z".format(
        instant.year, instant.month, instant.day, instant.hour, instant.minute
    )


def classify(status, body):
    """Return the class line for one attempt's status and body (send_probe)."""
    if 200 <= status <= 299:
        return "usable"
    if status in (401, 403):
        return "rejected"
    if status == 402:
        # billing_error, "an issue with your billing or payment information"
        # (https://platform.claude.com/docs/en/api/errors, read 2026-11-05):
        # a stop of the whole organization, which the overflow key's separate
        # organization escapes. Decided by the status; it states no instant.
        return "exhausted billing"
    if status == 404:
        # The destination is the Messages endpoint, so a 404 there means the
        # probe's request needs maintenance, whatever the body says: most
        # likely a retired or renamed PROBE_MODEL, though a 404 cannot tell
        # that from a moved ENDPOINT.
        return "inconclusive model missing"
    stop = budget_stop(status, body)
    if stop is not None:
        scope, message = stop
        # The credit-balance message states no resume instant.
        instant = None if scope == "credits" else resume_instant(message)
        return "exhausted {}".format(scope) + (" " + instant if instant else "")
    if status == 400:
        # Tried only after the budget messages, so a budget message that names
        # the model stays exhausted. The match is the probe's own constant,
        # not provider wording, and nothing of the message is printed.
        message = invalid_request_message(body)
        if message is not None and PROBE_MODEL in message:
            return "inconclusive model missing"
    return "inconclusive http {}".format(status)


def probe_once(url, key, timeout, use_environment_proxy):
    """Send one probe request and return (class line, retry reason).

    The retry reason is set only for the outcomes the retry absorbs: a
    timeout ("timeout"), a network failure ("network error"), and a 5xx or a
    429 that is not the tier cap ("http <status>"), each the reason its
    inconclusive class line ends with. Every other outcome returns None.
    """
    try:
        status, body = send_probe(url, key, timeout, use_environment_proxy)
    except RedirectRefused:
        return "inconclusive redirect refused", None
    except urllib.error.URLError as error:
        # urllib wraps a connection failure, a connect timeout included.
        if isinstance(error.reason, TimeoutError):
            return "inconclusive timeout", "timeout"
        return "inconclusive network error", "network error"
    except TimeoutError:
        return "inconclusive timeout", "timeout"
    except (OSError, http.client.HTTPException):
        return "inconclusive network error", "network error"
    line = classify(status, body)
    if 500 <= status <= 599 or (status == 429 and budget_stop(status, body) is None):
        return line, "http {}".format(status)
    return line, None


def probe(variable_name):
    """Return the class line for the key VARIABLE_NAME holds (module docstring)."""
    destination = resolve_destination()
    if destination is None:
        return "inconclusive refused override"
    key = os.environ.get(variable_name, "")
    if not key:
        return "inconclusive key unset"
    url, use_environment_proxy = destination
    timeout = resolve_timeout()
    line, retry_reason = probe_once(url, key, timeout, use_environment_proxy)
    if retry_reason is None:
        return line
    # Written before the pause and flushed, so it is on the probe's own stderr
    # at once and a hand run shows it during the wait. A caller that captures
    # that stderr can relay the line only after the probe returns.
    print(
        "probe_key.py: retrying once after inconclusive ({})".format(
            retry_reason
        ),
        file=sys.stderr,
        flush=True,
    )
    time.sleep(resolve_retry_pause())
    line, _ = probe_once(url, key, timeout, use_environment_proxy)
    return line


def usage_error():
    """Return the usage error to print, or None."""
    if len(sys.argv) != 2:
        return USAGE + " (expects exactly one argument, the variable's name)"
    if not VARIABLE_NAME_RE.fullmatch(sys.argv[1]):
        # Never echoed: a mistaken call may pass the key itself.
        return USAGE + " (the argument is not an environment variable name)"
    if resolve_timeout() is None:
        return (
            "probe_key.py: PR_AGENT_KEY_PROBE_TIMEOUT is not a positive"
            " number of seconds"
        )
    if resolve_retry_pause() is None:
        return (
            "probe_key.py: PR_AGENT_KEY_PROBE_RETRY_PAUSE is not a"
            " non-negative number of seconds"
        )
    return None


def main():
    problem = usage_error()
    if problem is not None:
        print(problem, file=sys.stderr)
        return 1
    try:
        line = probe(sys.argv[1])
    except Exception:
        # The probe itself failed. A fixed reason, never the exception's text,
        # which can quote a header value: http.client names an illegal one.
        line = "inconclusive probe error"
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
