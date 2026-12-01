"""Tests of skip/reviewed_commit.py, the reader of pr-agent's reviewed-commit record.

The script's functions are loaded from its file by path, as other code loads
them, because the scripts are no package. The command is run as the job runs
it, python3 -I with the five variables and PATH and nothing else, so no proxy
setting of the developer's can reroute a request, against the loopback
stand-in (tests/standin.py), which records every GitLab request it receives
as {method, path, body}. The record never holds a header, so a test reads the
header form from which requests were sent and how they were answered. Every
run is checked for leaks: stdout is empty or one commit line, stderr is empty
or the one no-record line with a fixed reason, and neither holds the token.
"""

import ast
import datetime
import functools
import importlib.util
import inspect
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "skip" / "reviewed_commit.py"

# Literal copies of upstream's identity and record pattern
# (pr_agent/algo/unchanged_diff.py at v0.51.0, _IDENTITY and _RECORD_RE), so a
# script whose own copy drifted fails test_the_record_format_is_upstreams
# instead of passing against itself.
IDENTITY = "<!-- pr-agent:unchanged-diff -->"
RECORD_PATTERN = r"<!-- pr-agent:unchanged-diff:([a-z_]+) ([0-9a-f]{64}) ([0-9a-f]{7,64}|-) (\S*) -->"
# The prose line and a skip notice as upstream's _render writes them around
# the record lines.
UPSTREAM_PROSE = (
    "`skip_unchanged_diff` is on: PR-Agent does not run an automatic `/review` or `/describe` again when "
    "the PR has not changed since that command last succeeded."
)
UPSTREAM_SKIP_NOTICE = "<!-- pr-agent:unchanged-diff-skipped:describe commit -->"

VARIABLES = [
    "CI_API_V4_URL",
    "CI_MERGE_REQUEST_PROJECT_ID",
    "CI_MERGE_REQUEST_IID",
    "CI_MERGE_REQUEST_TARGET_BRANCH_NAME",
    "GITLAB_TOKEN",
]
NO_RECORD = "reviewed_commit.py: no record: "
# The whole stderr of a run that prints no commit: one line, a fixed reason or
# an HTTP status, so no text of an answer, the environment or an exception can
# appear in it.
STDERR_RE = re.compile(
    r"reviewed_commit\.py: no record: (?:"
    r"(?:CI_API_V4_URL|CI_MERGE_REQUEST_PROJECT_ID|CI_MERGE_REQUEST_IID"
    r"|CI_MERGE_REQUEST_TARGET_BRANCH_NAME|GITLAB_TOKEN) unset"
    r"|CI_API_V4_URL not http or https|http [1-9][0-9]{2}|timeout|network error"
    r"|unexpected response|not in the notes|unexpected error)\n"
)
COMMIT_LINE_RE = re.compile(r"[0-9a-f]{7,64}\n")
# How long a test waits for one run of the script before it fails.
TEST_WAIT_SECONDS = 60


def load_script():
    """Loads skip/reviewed_commit.py by its file path, as a module of no package."""
    spec = importlib.util.spec_from_file_location("reviewed_commit", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.cache
def script():
    return load_script()


def parse_record(body):
    return script().parse_record(body)


def find_reviewed_commit(notes, user_id, target_branch):
    return script().find_reviewed_commit(notes, user_id=user_id, target_branch=target_branch)


def body(*lines): return IDENTITY + "\n\n" + "\n".join(lines) + "\n"


REVIEW = "<!-- pr-agent:unchanged-diff:review " + "a" * 64 + " " + "b" * 40 + " dev -->"
DESCRIBE = "<!-- pr-agent:unchanged-diff:describe " + "a" * 64 + " " + "c" * 40 + " dev -->"
REVIEWED = "b" * 40
OLDER = "d" * 40
OTHER = "e" * 40


def record_line(command, head, target="dev"):
    """A record line as upstream's format_unchanged_diff_marker writes it, the target given as written."""
    return f"<!-- pr-agent:unchanged-diff:{command} {'a' * 64} {head} {target} -->"


def test_the_record_format_is_upstreams():
    assert script().IDENTITY == IDENTITY
    assert script().RECORD_RE.pattern == RECORD_PATTERN


def test_loading_the_script_runs_nothing(capfd, monkeypatch):
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    assert str(SCRIPT.parent) not in sys.path
    module = load_script()
    assert callable(module.parse_record) and callable(module.find_reviewed_commit)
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


def test_parse_record_returns_commit_and_target():
    assert parse_record(body(REVIEW)) == ("b" * 40, "dev")


@pytest.mark.parametrize("written, target", [
    ("feature%2Fa--%3Eb", "feature/a-->b"),
    # unquote, not unquote_plus: upstream writes a space as %20, so a plus
    # stays a plus.
    ("release+1", "release+1"),
], ids=["percent-encoded", "plus"])
def test_parse_record_decodes_a_quoted_target(written, target):
    assert parse_record(body(record_line("review", REVIEWED, written))) == (REVIEWED, target)


def test_parse_record_ignores_another_command():
    assert parse_record(body(DESCRIBE)) is None


@pytest.mark.parametrize("text", [
    "\n" + body(REVIEW),
    "A line before the identity\n" + body(REVIEW),
    body(REVIEW).replace(IDENTITY, IDENTITY + " ", 1),
], ids=["after an empty line", "after a text line", "with a trailing space"])
def test_parse_record_needs_the_identity_on_the_first_line(text):
    assert parse_record(text) is None


@pytest.mark.parametrize("line", ["> " + REVIEW, REVIEW + " trailing"], ids=["quoted", "trailing text"])
def test_parse_record_needs_a_whole_line(line):
    assert parse_record(body(line)) is None


def test_parse_record_treats_a_dash_as_no_commit():
    assert parse_record(body(record_line("review", "-"))) is None


def test_parse_record_takes_the_last_review_line():
    assert parse_record(body(record_line("review", OLDER), REVIEW)) == (REVIEWED, "dev")
    assert parse_record(body(REVIEW, record_line("review", "-"))) is None


def test_parse_record_skips_the_lines_that_hold_no_record():
    text = "\n".join([
        IDENTITY, "", UPSTREAM_PROSE, "", DESCRIBE, REVIEW, "",
        UPSTREAM_SKIP_NOTICE, "**`/describe` skipped:** its earlier output was kept.",
    ])
    assert parse_record(text) == (REVIEWED, "dev")


REVIEWER_ID = 3


def note(text, author_id, created_at="2026-11-01T10:00:00Z", note_id=1):
    """A merge request note with the fields of GitLab's notes API that the reader reads."""
    return {
        "id": note_id,
        "body": text,
        "author": {"id": author_id, "username": f"test-user-{author_id}"},
        "created_at": created_at,
        "system": False,
    }


def test_find_returns_the_commit_of_the_reviewers_record():
    assert find_reviewed_commit([note(body(REVIEW), author_id=3)], user_id=3, target_branch="dev") == REVIEWED


def test_find_ignores_a_note_by_another_author():
    assert find_reviewed_commit([note(body(REVIEW), author_id=7)], user_id=3, target_branch="dev") is None
    # A newer note shaped like the record, by someone else, neither counts as
    # the newest record note nor hides the reviewer's.
    forged = note(body(record_line("review", OTHER)), author_id=7, created_at="2026-11-02T10:00:00Z", note_id=2)
    notes = [note(body(REVIEW), author_id=3), forged]
    assert find_reviewed_commit(notes, user_id=3, target_branch="dev") == REVIEWED


@pytest.mark.parametrize("author, user_id", [
    (None, 3),
    ({"username": "test-user-3"}, 3),
    ({"id": None, "username": "test-user-3"}, 3),
    ({"id": "3", "username": "test-user-3"}, 3),
    ({"id": 3.0, "username": "test-user-3"}, 3),
    ({"id": True, "username": "test-user-1"}, 1),
], ids=["no author", "no id", "null id", "text id", "float id", "boolean id"])
def test_find_ignores_a_note_without_an_author_id(author, user_id):
    record = note(body(REVIEW), author_id=user_id)
    if author is None:
        del record["author"]
    else:
        record["author"] = author
    assert find_reviewed_commit([record], user_id=user_id, target_branch="dev") is None


def test_find_ignores_a_record_for_another_target():
    assert find_reviewed_commit([note(body(REVIEW), author_id=3)], user_id=3, target_branch="staging") is None


NEWEST = {
    # created_at decides before the id, whatever the order of the list.
    "later created_at, smaller id": [
        note(body(record_line("review", OLDER)), 3, created_at="2026-11-01T23:30:00.000Z", note_id=9),
        note(body(REVIEW), 3, created_at="2026-11-02T10:00:00.000Z", note_id=5),
    ],
    "same created_at, greater id": [
        note(body(REVIEW), 3, created_at="2026-11-01T10:00:00Z", note_id=6),
        note(body(record_line("review", OLDER)), 3, created_at="2026-11-01T10:00:00Z", note_id=5),
    ],
    # The instants decide, not the texts: 01:00 at +02:00 on the 2nd is 23:00
    # UTC on the 1st, half an hour before the other note.
    "zone offsets": [
        note(body(record_line("review", OLDER)), 3, created_at="2026-11-02T01:00:00+02:00", note_id=7),
        note(body(REVIEW), 3, created_at="2026-11-01T23:30:00Z", note_id=6),
    ],
}


@pytest.mark.parametrize("case", NEWEST)
def test_find_uses_the_newest_created_record_note(case):
    notes = NEWEST[case]
    assert find_reviewed_commit(notes, user_id=3, target_branch="dev") == REVIEWED
    assert find_reviewed_commit(list(reversed(notes)), user_id=3, target_branch="dev") == REVIEWED


def test_find_does_not_fall_back_to_an_older_note():
    notes = [note(body(REVIEW), author_id=3, created_at="2026-11-01T10:00:00Z"),
             note(body(DESCRIBE), author_id=3, created_at="2026-11-02T10:00:00Z")]
    assert find_reviewed_commit(notes, user_id=3, target_branch="dev") is None


def test_find_skips_the_reviewers_notes_that_hold_no_identity():
    notes = [
        note(body(REVIEW), 3, created_at="2026-11-01T10:00:00Z", note_id=1),
        note("The test reviewer's newer comment.", 3, created_at="2026-11-02T10:00:00Z", note_id=2),
        note("Another comment with a time no reader can place.", 3, created_at="yesterday", note_id=3),
    ]
    assert find_reviewed_commit(notes, user_id=3, target_branch="dev") == REVIEWED


def test_find_counts_a_note_with_the_identity_anywhere_as_a_record_note():
    quoting = note("A reply quoting the record:\n" + body(REVIEW), 3, created_at="2026-11-02T10:00:00Z", note_id=2)
    notes = [note(body(REVIEW), 3, created_at="2026-11-01T10:00:00Z", note_id=1), quoting]
    assert find_reviewed_commit(notes, user_id=3, target_branch="dev") is None


MISSING = object()
UNORDERED = {
    "no created_at": ("created_at", MISSING),
    "null created_at": ("created_at", None),
    "created_at not a time": ("created_at", "yesterday"),
    "created_at without a zone": ("created_at", "2026-11-02T10:00:00"),
    "created_at as a number": ("created_at", 1793613600),
    "no id": ("id", MISSING),
    "text id": ("id", "2"),
    "boolean id": ("id", True),
}


@pytest.mark.parametrize("case", UNORDERED)
def test_find_gives_none_when_a_record_note_cannot_be_ordered(case):
    field, value = UNORDERED[case]
    # Both notes hold the same record, so only the ordering can turn the
    # answer into None.
    broken = note(body(REVIEW), 3, created_at="2026-11-02T10:00:00Z", note_id=2)
    if value is MISSING:
        del broken[field]
    else:
        broken[field] = value
    notes = [note(body(REVIEW), 3, created_at="2026-11-01T10:00:00Z", note_id=1), broken]
    assert find_reviewed_commit(notes, user_id=3, target_branch="dev") is None


@pytest.mark.parametrize("second, expected", [
    (body(DESCRIBE, REVIEW), REVIEWED),
    (body(record_line("review", OTHER)), None),
], ids=["same record", "another record"])
def test_find_reads_two_newest_notes_with_one_time_and_id_only_when_they_agree(second, expected):
    notes = [note(body(REVIEW), 3, note_id=4), note(second, 3, note_id=4)]
    assert find_reviewed_commit(notes, user_id=3, target_branch="dev") == expected


TOKEN = "test-gitlab-token-6d2a91"
OTHER_TOKEN = "test-other-gitlab-token-0b37c4"
LINE_BREAK_TOKEN_FIRST_LINE = "test-line-break-gitlab-token-91e5d0"
LINE_BREAK_TOKEN = LINE_BREAK_TOKEN_FIRST_LINE + "\nX-Injected: 1"
REVIEWER = {"id": REVIEWER_ID, "username": "test-reviewer-name-4c8e17"}
PROJECT_ID = 42
MR_IID = 7
TARGET = "dev"
NOTES_PATH = f"/api/v4/projects/{PROJECT_ID}/merge_requests/{MR_IID}/notes"
USER_REQUEST = ("GET", "/api/v4/user")
REDIRECT_TARGET = "/api/v4/redirected"
FIRST_NOTE_AT = datetime.datetime(2026, 11, 1, 9, 0, tzinfo=datetime.timezone.utc)
# Texts of the answers the scenarios plan, and the stand-in's own answer
# texts. No output may contain one.
COMMENT_TEXT = "test-comment-text-7a90c2"
RECORD_PROSE = "test-record-prose-e15b38"
ANSWER_TEXTS = [
    REVIEWER["username"], COMMENT_TEXT, RECORD_PROSE,
    "401 Unauthorized", "404 Not Found", "500 Internal Server Error", "NOT-HTTP garbage",
]


def notes_request(page, path=NOTES_PATH):
    return ("GET", f"{path}?per_page=100&page={page}")


def at(minute):
    """A created_at as GitLab writes it, the given number of minutes after the first note."""
    return (FIRST_NOTE_AT + datetime.timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def comments(count):
    """count notes numbered from 1 that are no record note: other authors' and the reviewer's own comments."""
    return [note(f"{COMMENT_TEXT} {number}", author_id=(11, 12, REVIEWER_ID)[number % 3],
                 created_at=at(number), note_id=number)
            for number in range(1, count + 1)]


def record_note(number, *lines):
    """The reviewer's record note numbered number, holding the record lines after upstream's prose."""
    return note(body(RECORD_PROSE, "", *lines), REVIEWER_ID, created_at=at(number), note_id=number)


def scenario(notes, **keys):
    """A stand-in scenario serving the notes, each in a discussion of its own, to the reviewer's token."""
    return {
        "token": TOKEN, "project": PROJECT_ID, "mr_iid": MR_IID, "user": REVIEWER, "mode": "ok",
        "discussions": [{"notes": [item]} for item in notes], **keys,
    }


def sent(standin):
    """The recorded requests as (method, path), oldest first; none of them may carry a body."""
    record = standin.requests()
    assert [entry["body"] for entry in record] == [""] * len(record)
    return [(entry["method"], entry["path"]) for entry in record]


def run_cli(standin, **env):
    """Runs the script with the five variables naming the stand-in, and PATH; env changes them, None unsets.

    Every run is checked for leaks: it exits 0, prints one commit line and
    nothing on stderr, or nothing on stdout and one line matching STDERR_RE,
    and neither stream nor the stand-in's record holds a token.
    """
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "CI_API_V4_URL": standin.url + "/api/v4",
        "CI_MERGE_REQUEST_PROJECT_ID": str(PROJECT_ID),
        "CI_MERGE_REQUEST_IID": str(MR_IID),
        "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": TARGET,
        "GITLAB_TOKEN": TOKEN,
    }
    for name, value in env.items():
        if value is None:
            environment.pop(name, None)
        else:
            environment[name] = value
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT)],
        env=environment, capture_output=True, text=True, timeout=TEST_WAIT_SECONDS,
    )
    assert result.returncode == 0, result.stderr
    if result.stdout:
        assert COMMIT_LINE_RE.fullmatch(result.stdout), result.stdout
        assert result.stderr == ""
    else:
        assert STDERR_RE.fullmatch(result.stderr), result.stderr
    record = json.dumps(standin.requests())
    tokens = {TOKEN, OTHER_TOKEN, LINE_BREAK_TOKEN, LINE_BREAK_TOKEN_FIRST_LINE, environment.get("GITLAB_TOKEN")}
    for token in tokens - {None, ""}:
        assert token not in result.stdout, "a token reached stdout"
        assert token not in result.stderr, "a token reached stderr"
        assert token not in record, "a token reached the stand-in record"
    return result


def test_cli_reads_every_page(standin):
    # 250 notes, so pages 1 and 2 are full and page 3 is short. Page 1 holds
    # an older record of another commit and page 3 the newest record, so a
    # reader that stopped early would print the older commit.
    notes = comments(250)
    notes[10] = record_note(11, record_line("review", OLDER))
    notes[230] = record_note(231, DESCRIBE, REVIEW)
    standin.load(scenario(notes))
    result = run_cli(standin)
    assert (result.stdout, result.stderr) == (REVIEWED + "\n", "")
    assert sent(standin) == [USER_REQUEST, notes_request(1), notes_request(2), notes_request(3)]


def test_cli_reads_the_empty_page_after_full_ones(standin):
    notes = comments(200)
    notes[150] = record_note(151, REVIEW)
    standin.load(scenario(notes))
    result = run_cli(standin)
    assert (result.stdout, result.stderr) == (REVIEWED + "\n", "")
    assert sent(standin) == [USER_REQUEST, notes_request(1), notes_request(2), notes_request(3)]


def test_cli_prints_nothing_when_a_later_page_fails(standin):
    notes = comments(150)
    notes[5] = record_note(6, REVIEW)
    standin.load(scenario(notes, error_on_page=2))
    result = run_cli(standin)
    assert (result.stdout, result.stderr) == ("", NO_RECORD + "http 500\n")
    assert sent(standin) == [USER_REQUEST, notes_request(1), notes_request(2)]


@pytest.mark.parametrize("first_auth_401, user_requests", [(False, 1), (True, 2)],
                         ids=["private token accepted", "private token refused"])
def test_cli_retries_with_a_bearer_header_only_after_a_401(standin, first_auth_401, user_requests):
    # Under first_auth_401 the stand-in refuses the token as PRIVATE-TOKEN on
    # every request and accepts it as a bearer header, so a second GET /user
    # shows that the first went as PRIVATE-TOKEN, and the notes are answered
    # only when the bearer form that worked is kept for them.
    standin.load(scenario([record_note(1, REVIEW)], first_auth_401=first_auth_401))
    result = run_cli(standin)
    assert (result.stdout, result.stderr) == (REVIEWED + "\n", "")
    assert sent(standin) == [USER_REQUEST] * user_requests + [notes_request(1)]


def test_cli_gives_up_when_both_header_forms_are_refused(standin):
    standin.load(scenario([record_note(1, REVIEW)]))
    result = run_cli(standin, GITLAB_TOKEN=OTHER_TOKEN)
    assert (result.stdout, result.stderr) == ("", NO_RECORD + "http 401\n")
    assert sent(standin) == [USER_REQUEST, USER_REQUEST]


def test_cli_prints_nothing_when_the_notes_are_not_found(standin):
    standin.load(scenario([record_note(1, REVIEW)]))
    result = run_cli(standin, CI_MERGE_REQUEST_IID=str(MR_IID + 1))
    assert (result.stdout, result.stderr) == ("", NO_RECORD + "http 404\n")
    other_path = f"/api/v4/projects/{PROJECT_ID}/merge_requests/{MR_IID + 1}/notes"
    assert sent(standin) == [USER_REQUEST, notes_request(1, other_path)]


def test_baseline_a_client_that_follows_a_gitlab_redirect_sends_a_second_request(standin):
    standin.load(scenario([], gitlab_redirect_to=REDIRECT_TARGET))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(standin.url + "/api/v4/user", headers={"PRIVATE-TOKEN": TOKEN})
    try:
        with opener.open(request, timeout=TEST_WAIT_SECONDS) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
    # urllib copied the token onto the redirected request: the stand-in
    # accepted it and answered 404, a path no route serves, not 401.
    assert status == 404
    assert sent(standin) == [USER_REQUEST, ("GET", REDIRECT_TARGET)]


def test_cli_follows_no_redirect(standin):
    standin.load(scenario([record_note(1, REVIEW)], gitlab_redirect_to=REDIRECT_TARGET))
    result = run_cli(standin)
    assert (result.stdout, result.stderr) == ("", NO_RECORD + "http 302\n")
    assert sent(standin) == [USER_REQUEST]


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
@pytest.mark.parametrize("variable", VARIABLES)
def test_cli_prints_nothing_when_a_variable_is_missing(standin, variable, value):
    standin.load(scenario([record_note(1, REVIEW)]))
    result = run_cli(standin, **{variable: value})
    assert (result.stdout, result.stderr) == ("", NO_RECORD + f"{variable} unset\n")
    assert sent(standin) == []


@pytest.mark.parametrize("url", ["ftp://127.0.0.1/api/v4", "file:///api/v4", "127.0.0.1/api/v4"],
                         ids=["ftp", "file", "no scheme"])
def test_cli_refuses_an_api_url_that_is_not_http(standin, url):
    standin.load(scenario([record_note(1, REVIEW)]))
    result = run_cli(standin, CI_API_V4_URL=url)
    assert (result.stdout, result.stderr) == ("", NO_RECORD + "CI_API_V4_URL not http or https\n")
    assert sent(standin) == []


@pytest.mark.parametrize("mode", ["truncated", "bad_status_line"])
def test_cli_prints_nothing_when_an_answer_is_broken(standin, mode):
    standin.load(scenario([record_note(1, REVIEW)], mode=mode))
    result = run_cli(standin)
    assert (result.stdout, result.stderr) == ("", NO_RECORD + "network error\n")
    assert sent(standin) == [USER_REQUEST]


@pytest.mark.parametrize("user", [
    {"username": REVIEWER["username"]},
    {"id": str(REVIEWER_ID), "username": REVIEWER["username"]},
    {"id": True, "username": REVIEWER["username"]},
    [REVIEWER],
], ids=["no id", "text id", "boolean id", "a list"])
def test_cli_prints_nothing_when_the_user_has_no_numeric_id(standin, user):
    standin.load(scenario([record_note(1, REVIEW)], user=user))
    result = run_cli(standin)
    assert (result.stdout, result.stderr) == ("", NO_RECORD + "unexpected response\n")
    assert sent(standin) == [USER_REQUEST]


@pytest.mark.parametrize("target, line, expected", [
    ("dev", REVIEW, REVIEWED),
    ("staging", REVIEW, None),
    ("feature/a-->b", record_line("review", REVIEWED, "feature%2Fa--%3Eb"), REVIEWED),
], ids=["same target", "another target", "quoted target"])
def test_cli_prints_the_commit_only_for_the_current_target(standin, target, line, expected):
    standin.load(scenario([record_note(1, line)]))
    result = run_cli(standin, CI_MERGE_REQUEST_TARGET_BRANCH_NAME=target)
    if expected is None:
        assert (result.stdout, result.stderr) == ("", NO_RECORD + "not in the notes\n")
    else:
        assert (result.stdout, result.stderr) == (expected + "\n", "")
    assert sent(standin) == [USER_REQUEST, notes_request(1)]


LEAK_CASES = {
    "record found": ({}, {}, REVIEWED + "\n", ""),
    "a page fails": ({"error_on_page": 1}, {}, "", "http 500"),
    "a broken status line": ({"mode": "bad_status_line"}, {}, "", "network error"),
    "another token": ({}, {"GITLAB_TOKEN": OTHER_TOKEN}, "", "http 401"),
    "a token with a line break": ({}, {"GITLAB_TOKEN": LINE_BREAK_TOKEN}, "", "unexpected error"),
}


@pytest.mark.parametrize("case", LEAK_CASES)
def test_cli_never_prints_the_token_or_a_response_body(standin, case):
    keys, env, stdout, reason = LEAK_CASES[case]
    standin.load(scenario(comments(3) + [record_note(4, DESCRIBE, REVIEW)], **keys))
    result = run_cli(standin, **env)
    assert (result.stdout, result.stderr) == (stdout, NO_RECORD + reason + "\n" if reason else "")
    for text in ANSWER_TEXTS:
        assert text not in result.stdout, "an answer's text reached stdout"
        assert text not in result.stderr, "an answer's text reached stderr"


# ---- the deadline over the whole walk ----------------------------------------
#
# tests/standin.py has no slow GitLab answer, so these cases run
# reviewed_commit() in this process against SlowGitLab, a loopback listener
# of their own. The deadline is a keyword parameter, so a case passes a short
# one; main() never does.

SHORT_DEADLINE = 1.0
# Far below urllib's 30 s per operation, and far above SHORT_DEADLINE.
ELAPSED_BOUND = 10
# A trickle sends one byte per TRICKLE_INTERVAL, each read well inside
# urllib's 30 s, and gives up after TRICKLE_SECONDS, longer than those 30 s,
# so only a deadline over the whole walk ends it sooner.
TRICKLE_INTERVAL = 0.2
TRICKLE_SECONDS = 45
TRICKLE_LENGTH = 1_000_000
# A held answer waits HOLD seconds, less than SHORT_DEADLINE, so no single
# request reaches the deadline while two in a row pass it. The answer to
# /user arrives HOLD seconds in, leaving the client SHORT_DEADLINE - HOLD to
# send page 1 before the deadline. Pages past FULL_PAGES answer empty, so a
# walk without an overall deadline ends, as "not in the notes".
HOLD = 0.6
FULL_PAGES = 3
LISTENER_THREAD = "slow-gitlab"


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def process_request(self, request, client_address):
        # Named, so a case can tell the listener's threads from any other.
        threading.Thread(target=self.process_request_thread, args=(request, client_address),
                         name=LISTENER_THREAD + "-request", daemon=True).start()


class SlowGitLab:
    """A loopback GitLab whose answers come slowly.

    It checks every request as tests/standin.py does: the token as the
    PRIVATE-TOKEN header or an Authorization bearer header, else 401; GET
    /api/v4/user and GET of the merge request's notes path, else 404. A
    refused request is recorded in refused, every request in requests as
    (method, path). /user answers REVIEWER.

    mode "prompt" answers at once, page 1 holding one record note of
    REVIEWED. mode "trickle" answers at once, every page 100 comments, except
    the request slow names: its status line and headers announce a body of
    TRICKLE_LENGTH bytes, of which one byte follows every TRICKLE_INTERVAL.
    mode "hold" answers every request after HOLD seconds, pages up to
    FULL_PAGES with 100 comments and later ones empty.

    client_closed is set when the client closes a connection whose answer is
    held or trickling.
    """

    def __init__(self, mode, slow=None):
        self.mode = mode
        self.slow = slow
        self.requests = []
        self.refused = []
        self.client_closed = threading.Event()
        self.stopping = threading.Event()
        listener = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                listener.answer(self)

        self.server = _Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:{}".format(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, name=LISTENER_THREAD, daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    @staticmethod
    def carries_token(headers):
        scheme, _, credentials = (headers.get("Authorization") or "").partition(" ")
        return (scheme.lower() == "bearer" and credentials == TOKEN) or headers.get("PRIVATE-TOKEN") == TOKEN

    def page(self, number):
        if self.mode == "prompt":
            return [record_note(1, REVIEW)] if number == 1 else []
        if self.mode == "hold" and number > FULL_PAGES:
            return []
        return comments(100)

    def answer(self, handler):
        request = ("GET", handler.path)
        self.requests.append(request)
        parsed = urllib.parse.urlsplit(handler.path)
        if not self.carries_token(handler.headers):
            self.refused.append(request)
            return self.send_json(handler, 401, {"message": "401 Unauthorized"})
        if parsed.path == "/api/v4/user":
            payload = REVIEWER
        elif parsed.path == NOTES_PATH:
            payload = self.page(int(urllib.parse.parse_qs(parsed.query).get("page", ["1"])[0]))
        else:
            self.refused.append(request)
            return self.send_json(handler, 404, {"message": "404 Not Found"})
        if self.mode == "trickle" and request == self.slow:
            return self.trickle(handler)
        if self.mode == "hold" and self.client_closes_within(handler, HOLD):
            return None
        return self.send_json(handler, 200, payload)

    @staticmethod
    def send_json(handler, status, payload):
        body = json.dumps(payload).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def client_closes_within(self, handler, seconds):
        """Waits up to seconds for the client to close its end; True, with client_closed set, when it did."""
        connection = handler.connection
        ends = time.monotonic() + seconds
        while not self.stopping.is_set():
            remaining = ends - time.monotonic()
            if remaining <= 0:
                return False
            readable, _, _ = select.select([connection], [], [], remaining)
            if not readable:
                continue
            try:
                closed = connection.recv(1, socket.MSG_PEEK) == b""
            except ConnectionError:
                closed = True
            if closed:
                self.client_closed.set()
                handler.close_connection = True
                return True
            # Bytes after a GET's head are no request this listener serves.
            self.refused.append(("unexpected bytes", handler.path))
            handler.close_connection = True
            return True
        return False

    def trickle(self, handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(TRICKLE_LENGTH))
        handler.end_headers()
        handler.close_connection = True
        ends = time.monotonic() + TRICKLE_SECONDS
        while time.monotonic() < ends and not self.stopping.is_set():
            if self.client_closes_within(handler, TRICKLE_INTERVAL):
                return
            try:
                handler.wfile.write(b" ")
            except (BrokenPipeError, ConnectionResetError):
                self.client_closed.set()
                return


@pytest.fixture
def slow_gitlab(monkeypatch):
    """A factory: slow_gitlab(mode, slow=None) starts a SlowGitLab, stopped when the test ends.

    It first deletes from os.environ every variable whose lowercased name
    ends in "_proxy", so the in-process urllib sends to the listener and to
    no proxy.
    """
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    listeners = []

    def make(mode, slow=None):
        listener = SlowGitLab(mode, slow)
        listeners.append(listener)
        return listener

    yield make
    for listener in listeners:
        listener.stop()


def environ_for(listener):
    return {
        "CI_API_V4_URL": listener.url + "/api/v4",
        "CI_MERGE_REQUEST_PROJECT_ID": str(PROJECT_ID),
        "CI_MERGE_REQUEST_IID": str(MR_IID),
        "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": TARGET,
        "GITLAB_TOKEN": TOKEN,
    }


def disarm_and_restore(handler):
    """Disarms the real-time timer and puts handler back on SIGALRM; returns (the timer, the handler) found."""
    found_timer = signal.setitimer(signal.ITIMER_REAL, 0)
    found_handler = signal.signal(signal.SIGALRM, handler)
    return found_timer, found_handler


def test_the_deadline_is_120_seconds_and_only_a_keyword_changes_it():
    module = script()
    assert module.DEADLINE_SECONDS == 120
    parameter = inspect.signature(module.reviewed_commit).parameters["deadline_seconds"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default == module.DEADLINE_SECONDS
    # main() passes no deadline, so neither the command line nor the environment sets one.
    calls = [node for node in ast.walk(ast.parse(SCRIPT.read_text()))
             if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "reviewed_commit"]
    assert calls and all(not call.keywords for call in calls)


DEADLINE_CASES = {
    "the user request trickles": ("trickle", USER_REQUEST, [USER_REQUEST]),
    "a later notes page trickles": ("trickle", notes_request(2), [USER_REQUEST, notes_request(1), notes_request(2)]),
    "each answer is held for less than the deadline": ("hold", None, [USER_REQUEST, notes_request(1)]),
}


@pytest.mark.parametrize("case", DEADLINE_CASES)
def test_the_deadline_ends_the_walk_and_leaves_nothing_behind(slow_gitlab, capfd, case):
    mode, slow, expected_requests = DEADLINE_CASES[case]
    module = script()
    threads_before = set(threading.enumerate())
    handler_before = signal.getsignal(signal.SIGALRM)
    listener = slow_gitlab(mode, slow)
    started = time.monotonic()
    with pytest.raises(module.NoRecord) as raised:
        module.reviewed_commit(environ_for(listener), deadline_seconds=SHORT_DEADLINE)
    elapsed = time.monotonic() - started
    found_timer, found_handler = disarm_and_restore(handler_before)
    assert raised.value.reason == "timeout"
    assert elapsed < ELAPSED_BOUND, elapsed
    assert capfd.readouterr() == ("", "")
    # The request in progress was ended by the client closing its connection.
    assert listener.client_closed.wait(ELAPSED_BOUND), "the listener never saw the client close"
    assert found_timer == (0.0, 0.0), "a timer was left armed"
    assert found_handler == handler_before, "the SIGALRM handler was left changed"
    assert [thread for thread in threading.enumerate()
            if thread not in threads_before and not thread.name.startswith(LISTENER_THREAD)] == []
    assert listener.refused == []
    assert listener.requests == expected_requests


def test_a_walk_inside_the_deadline_leaves_no_timer_or_handler_behind(slow_gitlab, capfd):
    listener = slow_gitlab("prompt")
    handler_before = signal.getsignal(signal.SIGALRM)
    try:
        commit = script().reviewed_commit(environ_for(listener))
    finally:
        found_timer, found_handler = disarm_and_restore(handler_before)
    assert commit == REVIEWED
    assert found_timer == (0.0, 0.0), "a timer was left armed"
    assert found_handler == handler_before, "the SIGALRM handler was left changed"
    assert listener.requests == [USER_REQUEST, notes_request(1)] and listener.refused == []
    assert capfd.readouterr() == ("", "")
