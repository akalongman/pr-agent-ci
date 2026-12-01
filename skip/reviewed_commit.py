#!/usr/bin/env python3
"""Print the commit pr-agent last reviewed cleanly for the merge request's target branch.

Usage:
    reviewed_commit.py

Reads CI_API_V4_URL, CI_MERGE_REQUEST_PROJECT_ID, CI_MERGE_REQUEST_IID,
CI_MERGE_REQUEST_TARGET_BRANCH_NAME and GITLAB_TOKEN, every one required (an
empty value counts as unset, and all five are checked before any request),
and prints on stdout the commit of pr-agent's "review" record for the
current target branch, or nothing. A wrong commit could skip a review that
should run, so every doubt prints nothing. When it prints nothing it writes
one line on stderr,

    reviewed_commit.py: no record: <reason>

<reason> being "<VARIABLE> unset", "CI_API_V4_URL not http or https",
"http <status>" (a refused redirect included), "timeout", "network error",
"unexpected response", "not in the notes" or "unexpected error". Neither the
token nor any text of an answer reaches stdout or stderr: the commit is the
hex digits RECORD_RE matched, and every reason is a fixed phrase or the
status code. It always exits 0.

The record (pr_agent/algo/unchanged_diff.py at v0.51.0) is a note pr-agent
writes and then edits in place: IDENTITY as its first line, then one line
per command in the RECORD_RE shape, holding the command, the diff
fingerprint, the head commit ("-" for none) and the target branch quoted
with urllib.parse.quote(target, safe=""). parse_record reads a body as
upstream's parse_unchanged_diff_comment does.

A record note is a note whose author is the token's user (GET /user) and
whose body holds IDENTITY anywhere. Only the newest record note, by
created_at and then by id, is read: when its review record is missing,
holds no commit or names another target branch, nothing is printed, never
an older note's record, so the reader trusts no record older than the one
pr-agent itself would read. A record note whose created_at (an ISO 8601
time with a zone) or id (an integer) cannot be read prints nothing, because
the newest one cannot be told then; so do two record notes sharing the
newest created_at and id whose review records differ.

Requests: GET <CI_API_V4_URL>/user, then GET
<CI_API_V4_URL>/projects/<id>/merge_requests/<iid>/notes?per_page=100&page=<n>
from page 1 until a page shorter than 100. Every page is read before the
record is looked for, so a failed page prints nothing. The token goes as a
PRIVATE-TOKEN header on the first request; when that answers 401 it goes
once more as an Authorization bearer header, and the form that worked
carries every later request. Each request times out after TIMEOUT_SECONDS,
which urllib applies to the connection and to each read, not to the request
as a whole, so a server sending a byte now and then could hold one request
for good. The requests together therefore end at DEADLINE_SECONDS, counted
from the first one: a real-time timer (setitimer, SIGALRM, so the run must
be in the main thread) interrupts the request in progress, its connection
is closed, and the run ends as "timeout". The timer is disarmed and the
previous SIGALRM handler restored before reviewed_commit returns, and no
thread is started. No redirect is followed, because urllib would copy the
token header onto the redirected request: a 3xx answer ends the run as
"http <status>". A proxy named in the environment is honoured, as urllib
does by default.

Stdlib only. Importing the file runs nothing, so parse_record and IDENTITY
can be loaded from it by its path.
"""

import datetime
import http.client
import json
import os
import re
import signal
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable

IDENTITY = "<!-- pr-agent:unchanged-diff -->"
RECORD_RE = re.compile(r"<!-- pr-agent:unchanged-diff:([a-z_]+) ([0-9a-f]{64}) ([0-9a-f]{7,64}|-) (\S*) -->")
REVIEW_COMMAND = "review"
NO_COMMIT = "-"
VARIABLES = (
    "CI_API_V4_URL",
    "CI_MERGE_REQUEST_PROJECT_ID",
    "CI_MERGE_REQUEST_IID",
    "CI_MERGE_REQUEST_TARGET_BRANCH_NAME",
    "GITLAB_TOKEN",
)
PER_PAGE = 100
TIMEOUT_SECONDS = 30
# The longest all requests together may take (module docstring).
DEADLINE_SECONDS = 120


class _DeadlinePassed(BaseException):
    """Raised by the SIGALRM handler inside the request in progress.

    A BaseException, so no "except Exception" on the way, urllib's or this
    file's, can take it for a failed request.
    """


class NoRecord(Exception):
    """Ends the run with nothing on stdout.

    reason is the stderr line's reason, a fixed phrase or "http <status>";
    status is the HTTP status for the latter, else None.
    """

    def __init__(self, reason, status=None):
        super().__init__(reason)
        self.reason = reason
        self.status = status


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Replaces urllib's redirect handler, which would copy the token header onto the redirected request.

    The 3xx answer is raised as the final one, an HTTPError with its status.
    """

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def parse_record(body: str) -> tuple[str, str] | None:
    """Return (reviewed commit, decoded target branch) of the body's "review" record, or None.

    The body's first line must be IDENTITY; each later line that fullmatches
    RECORD_RE is a record and every other line is skipped. Of several review
    records the last one counts, as upstream overwrites a command's record
    per line. A review record whose head is "-" holds no commit.
    """
    lines = body.splitlines()
    if lines[:1] != [IDENTITY]:
        return None
    review = None
    for line in lines[1:]:
        match = RECORD_RE.fullmatch(line)
        if match is not None and match[1] == REVIEW_COMMAND:
            review = match
    if review is None or review[3] == NO_COMMIT:
        return None
    return review[3], urllib.parse.unquote(review[4])


def is_record_note(note, user_id):
    """Return True when note is the user's (an integer author id equal to user_id) and its body holds IDENTITY."""
    if not isinstance(note, dict):
        return False
    author = note.get("author")
    author_id = author.get("id") if isinstance(author, dict) else None
    text = note.get("body")
    return type(author_id) is int and author_id == user_id and isinstance(text, str) and IDENTITY in text


def note_order(note):
    """Return the note's (created_at, id) as comparable values, or None when either cannot be read.

    created_at must be an ISO 8601 time with a zone, so notes are compared
    as instants; one without a zone cannot be placed against the others.
    """
    created_at = note.get("created_at")
    note_id = note.get("id")
    if not isinstance(created_at, str) or type(note_id) is not int:
        return None
    try:
        instant = datetime.datetime.fromisoformat(created_at)
    except ValueError:
        return None
    if instant.utcoffset() is None:
        return None
    return instant, note_id


def find_reviewed_commit(notes: Iterable[dict], user_id: int, target_branch: str) -> str | None:
    """Return the commit of the newest record note's review record for target_branch, or None.

    See the module docstring for what counts as a record note and why only
    the newest one is read.
    """
    newest = None
    records = set()
    for note in notes:
        if not is_record_note(note, user_id):
            continue
        order = note_order(note)
        if order is None:
            return None
        if newest is None or order > newest:
            newest, records = order, {parse_record(note["body"])}
        elif order == newest:
            records.add(parse_record(note["body"]))
    if len(records) != 1:
        return None
    (record,) = records
    if record is None or record[1] != target_branch:
        return None
    return record[0]


class GitLab:
    """GET requests to the GitLab API with the token, following no redirect."""

    def __init__(self, api_url, token):
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.headers = {"PRIVATE-TOKEN": token}
        self.opener = urllib.request.build_opener(RefuseRedirects())

    def get(self, path):
        """Return the decoded JSON answer to GET <api_url><path>, or raise NoRecord."""
        request = urllib.request.Request(self.api_url + path, headers=self.headers)
        try:
            with self.opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            error.close()
            raise NoRecord("http {}".format(error.code), error.code) from None
        except urllib.error.URLError as error:
            # urllib wraps a connection failure, a connect timeout included.
            timed_out = isinstance(error.reason, TimeoutError)
            raise NoRecord("timeout" if timed_out else "network error") from None
        except TimeoutError:
            raise NoRecord("timeout") from None
        except (OSError, http.client.HTTPException):
            raise NoRecord("network error") from None
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            raise NoRecord("unexpected response") from None

    def user_id(self):
        """Return the token's user id, choosing the header form on the way (module docstring)."""
        try:
            user = self.get("/user")
        except NoRecord as refused:
            if refused.status != 401:
                raise
            self.headers = {"Authorization": "Bearer " + self.token}
            user = self.get("/user")
        user_id = user.get("id") if isinstance(user, dict) else None
        if type(user_id) is not int:
            raise NoRecord("unexpected response")
        return user_id

    def notes(self, project_id, iid):
        """Return every note of the merge request, page by page until a short page."""
        path = "/projects/{}/merge_requests/{}/notes".format(
            urllib.parse.quote(project_id, safe=""), urllib.parse.quote(iid, safe="")
        )
        notes = []
        page = 1
        while True:
            answer = self.get("{}?per_page={}&page={}".format(path, PER_PAGE, page))
            if not isinstance(answer, list) or not all(isinstance(note, dict) for note in answer):
                raise NoRecord("unexpected response")
            notes.extend(answer)
            if len(answer) < PER_PAGE:
                return notes
            page += 1


def within_deadline(seconds, walk):
    """Return walk(), or raise NoRecord("timeout") when it still runs seconds after the call.

    The SIGALRM handler raises only while walk runs, inside whatever call is
    in progress, so a late signal after the walk ended changes nothing. The
    timer is disarmed and the previous handler restored however walk ends.
    """
    running = True

    def expire(signum, frame):
        if running:
            raise _DeadlinePassed

    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        try:
            return walk()
        finally:
            running = False
            signal.setitimer(signal.ITIMER_REAL, 0)
    except _DeadlinePassed:
        raise NoRecord("timeout") from None
    finally:
        signal.signal(signal.SIGALRM, previous)


def reviewed_commit(environ, *, deadline_seconds=DEADLINE_SECONDS):
    """Return the commit to print, or raise NoRecord with the reason.

    deadline_seconds bounds the requests together (module docstring).
    """
    values = {}
    for name in VARIABLES:
        values[name] = environ.get(name, "")
        if not values[name]:
            raise NoRecord("{} unset".format(name))
    try:
        scheme = urllib.parse.urlsplit(values["CI_API_V4_URL"]).scheme
    except ValueError:
        scheme = ""
    if scheme not in ("http", "https"):
        raise NoRecord("CI_API_V4_URL not http or https")
    gitlab = GitLab(values["CI_API_V4_URL"], values["GITLAB_TOKEN"])

    def walk():
        user_id = gitlab.user_id()
        return user_id, gitlab.notes(values["CI_MERGE_REQUEST_PROJECT_ID"], values["CI_MERGE_REQUEST_IID"])

    user_id, notes = within_deadline(deadline_seconds, walk)
    commit = find_reviewed_commit(notes, user_id, values["CI_MERGE_REQUEST_TARGET_BRANCH_NAME"])
    if commit is None:
        raise NoRecord("not in the notes")
    return commit


def main():
    try:
        commit = reviewed_commit(os.environ)
    except NoRecord as no_record:
        reason = no_record.reason
    except Exception:
        # A fixed reason, never the exception's text, which can quote the
        # token: http.client names an illegal header value.
        reason = "unexpected error"
    else:
        print(commit)
        return 0
    print("reviewed_commit.py: no record: {}".format(reason), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
