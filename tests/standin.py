"""A stand-in GitLab API v4 and Anthropic Messages endpoint on 127.0.0.1 for the tests.

Usage: standin.py <port file>

It binds a free loopback port and writes the number to <port file>, which
appears only once it is complete. Two admin paths are never recorded: GET
/_load?file=<scenario.json> loads a scenario and clears the request record
and the per-key answer counts (below), and GET /_log returns the record.
GET /_log answers only once every connection accepted so far has had its
request recorded or has ended, so a client that gave up before its request
was read (on a hang, below) is still in the record, however the stand-in's
threads were scheduled. Connections are accepted in the order they were
established, so every request a script sent before the case reads the
record is in it.
Every other request is recorded before it is answered, so a case can assert
on what a script sent, or that it sent nothing at all:
- POST /v1/messages, the reviewer-key probe's request, as {method, path,
  key_sha256, arrived_at}, never with its body or the x-api-key header's
  value;
- every other request (a GitLab request) as {method, path, body}, body being
  the JSON request body's "body" field (a note's text), plus key_sha256 when
  it carries an x-api-key header, as a followed redirect of the probe would.
  The record never holds a GitLab token.
key_sha256 is the first 12 hex digits of the sha256 of the x-api-key value,
the fingerprint the scripts log for a key, or UNSET_FINGERPRINT ("unset",
which no prefix can equal) when the header is absent. arrived_at is
time.monotonic(), in seconds as a float, read when the request reaches its
handler and before it is answered, so a hanging or dropped answer carries
it too; its origin is arbitrary, so only the spacing between two entries
means anything (the gap between a probe's two attempts, for example).

A scenario holds the token's user ({id, username}), the merge request's
discussions (each with its notes), a mode, an optional anthropic map, and
these GitLab keys:
- token: the GitLab token. A GitLab request must carry it as the
  PRIVATE-TOKEN header or as an Authorization bearer header, else it answers
  401. A scenario without a token answers 401 to every GitLab request.
- first_auth_401: while true, the token sent as PRIVATE-TOKEN answers 401
  and the same token as a bearer header is accepted.
- project and mr_iid: GET /api/v4/projects/<project>/merge_requests/
  <mr_iid>/notes is the only path that serves notes, the project and the
  iid percent-encoded as GitLab expects them (a numeric id stays as it is).
  GET /api/v4/user is served only at that path. Any other GitLab path
  answers 404, so does the notes path of a scenario that names no project or
  no mr_iid.
- error_on_page: <n>: page n of the notes answers 500.
- gitlab_redirect_to: <path>: every GitLab GET, except one to that path
  itself, answers 302 with Location set to that path on this stand-in
  itself and an empty body, so a client that followed it would send a
  second, recorded request here. That second request is answered as any
  other GitLab request.
A GitLab request is answered in this order: the token check, then the
redirect, then the mode, then the route.
The modes govern the GitLab answers past the token check and the redirect:
- ok: GET /api/v4/user answers the user, GET of the notes path answers the
  notes of all discussions in order, paginated by per_page and page.
- truncated: every answer is a body shorter than its Content-Length, which
  urllib raises as http.client.IncompleteRead.
- bad_status_line: every answer is a status line that is not HTTP, which
  urllib raises as http.client.BadStatusLine.
Both failure modes are http.client.HTTPException, which is no OSError.
No GitLab path writes: a POST or a PUT to any GitLab path is recorded and
answered as a path no route serves, so 404 in mode ok.

POST /v1/messages answers from the anthropic map in every mode. The map is
keyed by x-api-key value; each entry is an answer object or a list of them.
A list answers the n-th request for its key with its n-th object and
repeats its last object once the list is spent: [{"status": 529},
{"status": 200}] answers 529 to a key's first request and 200 to its second
and every later one. The count is per x-api-key value and counts that key's
POST /v1/messages requests since the last /_load, which resets every count.
The server is threaded, so a request is recorded, its key's count read and
advanced, and its answer object chosen under one lock, which /_load takes
too: the n-th recorded request for a key gets the n-th object. An empty list
plans no answer, so it answers as a key the map does not name (below).

Before any answer object applies, the request itself is checked: one whose
JSON body does not name PROBE_MODEL as its model with max_tokens 1, or that
carries no anthropic-version header, answers 400 with the text body
UNEXPECTED_PROBE_REQUEST. Such a request is still recorded and still
advances its key's count. An answer object is {"status": <int>, "body":
<value>, "hang": <bool>, "drop": <bool>, "redirect_to": <path>}, every field
optional, applied in this order:
- hang true: the answer writes nothing and never closes the connection
  first: it waits, in its own thread, until the client closes or resets its
  end. A client can therefore end such an attempt only with its own
  timeout, whatever the order in which the two processes run. With a
  timer of the stand-in's own instead, a client held up past both timers
  (by a suspend of the machine, for example) would see whichever ran first.
  The wait never delays the process's exit on SIGTERM: Python leaves
  SIGTERM at its default action and the handler threads are daemons.
- drop true: closes the connection at once without writing a byte, after
  the request body has been read, so the client gets an orderly close and
  no reset. urllib raises it as http.client.RemoteDisconnected, which is an
  http.client.HTTPException and also a ConnectionResetError, an OSError.
- redirect_to: status (302 when the entry names none) with Location set to
  that path on this stand-in itself and an empty body, so a client that
  followed it would send a second, recorded request here.
- otherwise status (200 when the entry names none) with the body: a string
  is sent as that raw text, Content-Type text/plain; charset=utf-8; any
  other value (an object, a list, a number) as its JSON encoding,
  Content-Type application/json; no body field sends an empty body.
A request whose key the map does not name, or that carries no x-api-key
header, answers 401 with an Anthropic authentication_error body, so a key
a case did not plan for fails the case instead of passing as usable.

Stdlib only.
"""

import hashlib
import json
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UNSET_FINGERPRINT = "unset"
# A literal copy of keychain/probe_key.py's PROBE_MODEL, so a probe whose
# model changed while this copy did not reads every answer as a 400.
PROBE_MODEL = "claude-haiku-5-5"
UNEXPECTED_PROBE_REQUEST = "unexpected probe request"
AUTHENTICATION_ERROR = {
    "type": "error",
    "error": {"type": "authentication_error", "message": "invalid x-api-key"},
}

STATE = {
    "scenario": {"user": {"id": 1, "username": "bot"}, "discussions": [], "mode": "ok"},
    "log": [],
    # POST /v1/messages requests per x-api-key value since the last /_load.
    "answer_counts": {},
    # Connections accepted whose request is not recorded yet and that have
    # not ended (StandInServer.process_request, Handler.settle).
    "unrecorded": 0,
}
# Held while /_load replaces the scenario, the record and the answer counts,
# while a probe request is recorded and its answer object chosen, while a
# GitLab request is recorded, and while "unrecorded" changes.
STATE_LOCK = threading.Lock()
# Notified whenever "unrecorded" goes down, for GET /_log.
STATE_CHANGED = threading.Condition(STATE_LOCK)


def page_of(items, query):
    per_page = int(query.get("per_page", ["20"])[0])
    page = int(query.get("page", ["1"])[0])
    return items[(page - 1) * per_page : page * per_page]


def key_fingerprint(value):
    """Return the sha256 prefix of an x-api-key value, or UNSET_FINGERPRINT for None."""
    if value is None:
        return UNSET_FINGERPRINT
    # http.server decodes header values as ISO-8859-1, so encoding them back
    # recovers the bytes the client sent.
    return hashlib.sha256(value.encode("iso-8859-1")).hexdigest()[:12]


def next_answer(api_key):
    """Advance api_key's count and return the answer object for this request, or None when none is planned.

    The caller holds STATE_LOCK.
    """
    if api_key is None:
        return None
    count = STATE["answer_counts"].get(api_key, 0)
    STATE["answer_counts"][api_key] = count + 1
    entry = STATE["scenario"].get("anthropic", {}).get(api_key)
    if isinstance(entry, list):
        return entry[min(count, len(entry) - 1)] if entry else None
    return entry


def is_probe_request(headers, raw_body):
    """Return True when the request is the probe's: PROBE_MODEL, max_tokens 1, an anthropic-version header."""
    if headers.get("anthropic-version") is None:
        return False
    try:
        document = json.loads(raw_body)
    except (ValueError, RecursionError):
        return False
    if not isinstance(document, dict):
        return False
    max_tokens = document.get("max_tokens")
    return document.get("model") == PROBE_MODEL and type(max_tokens) is int and max_tokens == 1


def carries_token(headers, scenario):
    """Return True when a GitLab request carries the scenario's token in a form the scenario accepts."""
    token = scenario.get("token")
    if token is None:
        return False
    scheme, _, credentials = (headers.get("Authorization") or "").partition(" ")
    if scheme.lower() == "bearer" and credentials == token:
        return True
    return headers.get("PRIVATE-TOKEN") == token and not scenario.get("first_auth_401")


def notes_path(scenario):
    """Return the one path that serves the scenario's notes, or None when it names no project or no mr_iid."""
    if "project" not in scenario or "mr_iid" not in scenario:
        return None
    return "/api/v4/projects/{}/merge_requests/{}/notes".format(
        urllib.parse.quote(str(scenario["project"]), safe=""),
        urllib.parse.quote(str(scenario["mr_iid"]), safe=""),
    )


class Handler(BaseHTTPRequestHandler):
    # True once this connection no longer counts in STATE["unrecorded"].
    settled = False

    def log_message(self, *args):
        pass

    def settle(self):
        """Take this connection out of STATE["unrecorded"]. The caller holds STATE_LOCK."""
        if not self.settled:
            self.settled = True
            STATE["unrecorded"] -= 1
            STATE_CHANGED.notify_all()

    def handle(self):
        try:
            super().handle()
        finally:
            # A connection that ends without a recorded request, a hang's
            # included, never holds GET /_log back.
            with STATE_LOCK:
                self.settle()

    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, status, text):
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_redirect(self, status, path):
        host, port = self.server.server_address[:2]
        self.send_response(status)
        self.send_header("Location", "http://{}:{}{}".format(host, port, path))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_truncated(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "1000")
        self.end_headers()
        self.wfile.write(b'[{"id": 1')
        self.close_connection = True

    def send_bad_status_line(self):
        self.wfile.write(b"NOT-HTTP garbage\r\n\r\n")
        self.close_connection = True

    def answer_messages(self, entry):
        if entry is None:
            return self.send_json(401, AUTHENTICATION_ERROR)
        if entry.get("hang"):
            # Read until the client closes or resets its end; never answer.
            try:
                while self.rfile.read1(65536):
                    pass
            except ConnectionError:
                pass
            self.close_connection = True
            return None
        if entry.get("drop"):
            self.close_connection = True
            return None
        if "redirect_to" in entry:
            return self.send_redirect(entry.get("status", 302), entry["redirect_to"])
        if "body" not in entry:
            body, content_type = b"", None
        elif isinstance(entry["body"], str):
            body, content_type = entry["body"].encode(), "text/plain; charset=utf-8"
        else:
            body, content_type = json.dumps(entry["body"]).encode(), "application/json"
        self.send_response(entry.get("status", 200))
        if content_type is not None:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return None

    def answer_gitlab(self, method, parsed, query, scenario):
        if not carries_token(self.headers, scenario):
            return self.send_json(401, {"message": "401 Unauthorized"})
        redirect_to = scenario.get("gitlab_redirect_to")
        if (
            redirect_to is not None
            and method == "GET"
            and parsed.path != urllib.parse.urlparse(redirect_to).path
        ):
            return self.send_redirect(302, redirect_to)
        mode = scenario.get("mode", "ok")
        if mode == "truncated":
            return self.send_truncated()
        if mode == "bad_status_line":
            return self.send_bad_status_line()

        if parsed.path == "/api/v4/user" and method == "GET":
            return self.send_json(200, scenario["user"])
        if parsed.path == notes_path(scenario) and method == "GET":
            if scenario.get("error_on_page") == int(query.get("page", ["1"])[0]):
                return self.send_json(500, {"message": "500 Internal Server Error"})
            notes = [note for discussion in scenario["discussions"] for note in discussion["notes"]]
            return self.send_json(200, page_of(notes, query))
        return self.send_json(404, {"message": "404 Not Found"})

    def handle_any(self, method):
        arrived_at = time.monotonic()
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/_load":
            with open(query["file"][0], encoding="utf-8") as scenario_file:
                scenario = json.load(scenario_file)
            with STATE_LOCK:
                self.settle()
                STATE["scenario"] = scenario
                STATE["log"] = []
                STATE["answer_counts"] = {}
            return self.send_json(200, {"loaded": True})
        if parsed.path == "/_log":
            with STATE_CHANGED:
                self.settle()
                STATE_CHANGED.wait_for(lambda: STATE["unrecorded"] == 0)
                log = list(STATE["log"])
            return self.send_json(200, log)

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw_body = self.rfile.read(length) if length else b""
        api_key = self.headers.get("x-api-key")
        if parsed.path == "/v1/messages" and method == "POST":
            record = {
                "method": method,
                "path": self.path,
                "key_sha256": key_fingerprint(api_key),
                "arrived_at": arrived_at,
            }
            with STATE_LOCK:
                STATE["log"].append(record)
                self.settle()
                entry = next_answer(api_key)
            if not is_probe_request(self.headers, raw_body):
                return self.send_text(400, UNEXPECTED_PROBE_REQUEST)
            return self.answer_messages(entry)

        payload = json.loads(raw_body) if raw_body else {}
        record = {"method": method, "path": self.path, "body": payload.get("body", "")}
        if api_key is not None:
            record["key_sha256"] = key_fingerprint(api_key)
        with STATE_LOCK:
            STATE["log"].append(record)
            self.settle()
            scenario = STATE["scenario"]
        return self.answer_gitlab(method, parsed, query, scenario)

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_PUT(self):
        self.handle_any("PUT")


class StandInServer(ThreadingHTTPServer):
    def process_request(self, request, client_address):
        # The serving thread accepts connections one at a time, in the order
        # they were established, and counts each before its handler starts.
        with STATE_LOCK:
            STATE["unrecorded"] += 1
        super().process_request(request, client_address)


server = StandInServer(("127.0.0.1", 0), Handler)
# Written whole, then renamed into place, so a reader polling for the file
# never sees a partial port number.
with open(sys.argv[1] + ".partial", "w", encoding="utf-8") as port_file:
    port_file.write(str(server.server_address[1]))
os.replace(sys.argv[1] + ".partial", sys.argv[1])
server.serve_forever()
