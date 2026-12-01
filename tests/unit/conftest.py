"""Shared fixtures of the unit tests.

The shipped scripts carry no test hook, so a test replaces the commands they
call (curl, git, python3) with recording stand-ins first on PATH, and reads
back the arguments of every call. The rest of PATH is a directory of symbolic
links to exactly the real tools the test allows, so a command the test did not
provide is not found at all.

A stand-in exits 99 on any call its script does not answer, and the test then
fails at teardown even when the script under test swallowed that status. A
test also fails when its stand-in directory or a stand-in in it is missing,
because PATH would then silently reach past it, and when its call-record
directory is missing, because a stand-in could then record neither its call
nor an unexpected one.

GitLab and Anthropic are tests/standin.py, a loopback server the standin
fixture starts for one test and stops at its teardown. A test fails when that
server is not running at a call of the fixture or at the teardown, and when
it wrote anything on its stderr, which only a handler that crashed does.

The reviewer key probe always sends to the real Messages endpoint, so no test
runs keychain/ itself. The keychain_copy fixture copies keychain/ for one
test and points the copy's probe at the stand-in, with the timeout and the
retry pause the test gives; the copy differs from the shipped keychain/ in
those three assignments only.
"""

import ast
import http.client
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

UNEXPECTED_STATUS = 99

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# The bash text a stand-in runs before and after the test's script. The test's
# script answers each call it expects with an exit; a call that falls through
# is recorded as unexpected and exits 99.
_STANDIN_HEAD = """\
#!@BASH@
# Stand-in for @NAME@, written by the fakebin fixture in tests/unit/conftest.py.
__fakebin_env=()
@ENV@
if ! printf '%s\\0' "$#" "$@" "${__fakebin_env[@]}" >>@LOG@; then
    printf 'fakebin: %s could not record its call\\n' @NAME@ >&2
    exit @UNEXPECTED@
fi
"""

_STANDIN_TAIL = """
printf '%s\\n' @NAME@ >>@UNEXPECTED_LOG@
printf 'fakebin: unexpected call to %s' @NAME@ >&2
if [ "$#" -gt 0 ]; then
    printf ' %q' "$@" >&2
fi
printf '\\n' >&2
exit @UNEXPECTED@
"""

# A curl stand-in that answers calls naming one address last: it copies a
# prepared file to the path after -o and exits with a chosen status.
_CURL = """\
if [ "$#" -ge 3 ] && [ "${!#}" = @URL@ ]; then
    out=
    prev=
    for arg in "$@"; do
        if [ "$prev" = -o ]; then
            out=$arg
        fi
        prev=$arg
    done
    if [ -n "$out" ]; then
        @COPY@
        exit @STATUS@
    fi
fi
"""


def _fill(template: str, **values: str) -> str:
    for key, value in values.items():
        template = template.replace(f"@{key}@", value)
    return template


class FakeBin:
    """A directory of recording stand-ins and a directory of allowed real tools.

    str(fakebin) is the stand-in directory. A test runs its process with
    PATH=fakebin.search_path(), which puts the stand-ins first and the allowed
    real tools after them, and nothing else.
    """

    def __init__(self, root: Path):
        self.root = root
        self.dir = root / "fakebin"
        self.realbin = root / "realbin"
        self._log_dir = root / "fakebin-calls"
        self._unexpected_log = self._log_dir / "unexpected"
        self._recorded_env: dict[str, tuple[str, ...]] = {}
        for directory in (self.dir, self.realbin, self._log_dir):
            directory.mkdir()

    def __fspath__(self) -> str:
        return str(self.dir)

    def __str__(self) -> str:
        return str(self.dir)

    def __contains__(self, name: str) -> bool:
        return name in self._recorded_env

    def real(self, tool: str) -> str:
        """The absolute path of a real tool on the PATH the tests started with."""
        found = shutil.which(tool)
        if found is None:
            pytest.fail(f"fakebin: the real {tool} is not on the PATH the tests run with")
        return found

    def allow(self, *tools: str) -> None:
        """Links each named real tool into the directory that follows the stand-ins."""
        for tool in tools:
            if tool in self:
                pytest.fail(f"fakebin: {tool} is a stand-in and cannot also be allowed as the real tool")
            (self.realbin / tool).symlink_to(self.real(tool))

    def add(self, name: str, script: str = "", env: tuple[str, ...] | list[str] = ()) -> None:
        """Installs a stand-in for name that records each call and then runs script.

        script is bash; it sees the call's arguments as "$@" and answers each
        call it expects by exiting. A call that falls through exits 99. env
        names the environment variables whose values each call records.
        """
        if name in self or "/" in name or not name:
            pytest.fail(f"fakebin: cannot add a stand-in named {name!r}")
        for variable in env:
            if not _ENV_NAME.fullmatch(variable):
                pytest.fail(f"fakebin: {variable!r} is not an environment variable name")
        env_lines = "\n".join(
            f'if [ -n "${{{variable}+set}}" ]; then __fakebin_env+=("=${{{variable}}}"); '
            f'else __fakebin_env+=("-"); fi'
            for variable in env
        )
        values = {
            "BASH": self.real("bash"),
            "NAME": shlex.quote(name),
            "ENV": env_lines,
            "LOG": shlex.quote(str(self._log_dir / name)),
            "UNEXPECTED_LOG": shlex.quote(str(self._unexpected_log)),
            "UNEXPECTED": str(UNEXPECTED_STATUS),
        }
        path = self.dir / name
        path.write_text(_fill(_STANDIN_HEAD, **values) + script + "\n" + _fill(_STANDIN_TAIL, **values))
        path.chmod(0o755)
        self._recorded_env[name] = tuple(env)

    def add_curl(self, url: str, payload: Path | None = None, status: int = 0) -> None:
        """Installs a curl stand-in that expects calls ending with url and holding -o <path>.

        Such a call copies payload, when given, to that path and exits with
        status. Any other call exits 99.
        """
        copy = ":"
        if payload is not None:
            copy = f'{shlex.quote(self.real("cp"))} -- {shlex.quote(str(payload))} "$out" || exit {UNEXPECTED_STATUS}'
        self.add("curl", _fill(_CURL, URL=shlex.quote(url), COPY=copy, STATUS=str(status)))

    def search_path(self) -> str:
        """The PATH value for a process under test: the stand-ins, then the allowed real tools."""
        self.check()
        return f"{self.dir}{os.pathsep}{self.realbin}"

    def calls(self, name: str) -> list[dict]:
        """One entry per call of the stand-in, oldest first: argv and the recorded env.

        argv holds the arguments after the command name. env maps each name
        the stand-in was asked to record to its value, or None when unset.
        Fails the test when the call-record directory is missing; a stand-in
        never called has no entries.
        """
        self.check()
        if name not in self:
            pytest.fail(f"fakebin: no stand-in named {name!r} was added")
        log = self._log_dir / name
        if not log.exists():
            return []
        fields = log.read_bytes().split(b"\0")
        if fields[-1] != b"":
            pytest.fail(f"fakebin: the call record of {name} is cut off")
        fields.pop()
        names = self._recorded_env[name]
        calls = []
        position = 0
        try:
            while position < len(fields):
                count = int(fields[position])
                argv = fields[position + 1 : position + 1 + count]
                position += 1 + count
                env = {}
                for variable in names:
                    value = fields[position]
                    position += 1
                    env[variable] = None if value == b"-" else value[1:].decode(errors="surrogateescape")
                if len(argv) != count:
                    raise IndexError(name)
                calls.append({"argv": [arg.decode(errors="surrogateescape") for arg in argv], "env": env})
        except (IndexError, ValueError):
            pytest.fail(f"fakebin: the call record of {name} cannot be read")
        return calls

    def check(self) -> None:
        """Fails the test when one of the fixture's directories or a stand-in is missing.

        Those are the stand-in directory, each stand-in in it, the real-tool
        directory and the call-record directory.
        """
        if not self.dir.is_dir():
            pytest.fail(f"fakebin: the stand-in directory {self.dir} is missing")
        for name in self._recorded_env:
            if not (self.dir / name).is_file():
                pytest.fail(f"fakebin: the stand-in {name} is missing from {self.dir}")
        if not self.realbin.is_dir():
            pytest.fail(f"fakebin: the real-tool directory {self.realbin} is missing")
        if not self._log_dir.is_dir():
            pytest.fail(f"fakebin: the call-record directory {self._log_dir} is missing")

    def unexpected_calls(self) -> list[str]:
        """The names of the stand-ins that received a call they did not answer, in call order."""
        if not self._unexpected_log.exists():
            return []
        return self._unexpected_log.read_text().splitlines()


@pytest.fixture
def fakebin(tmp_path):
    fake = FakeBin(tmp_path)
    yield fake
    fake.check()
    unexpected = fake.unexpected_calls()
    if unexpected:
        pytest.fail(f"fakebin: stand-ins received calls they did not expect: {', '.join(unexpected)}")


STANDIN_SOURCE = Path(__file__).resolve().parents[1] / "standin.py"
# How long the stand-in may take to report its port and to answer an admin
# request before the test fails. Both are long, so a delay of the stand-in's
# process (a suspend of the machine froze every process for 3.4 s of
# CLOCK_MONOTONIC once) cannot fail a test; a stand-in that died is caught
# at once by its exit status instead. The stop at teardown waits
# STANDIN_STOP_SECONDS for SIGTERM before it kills.
STANDIN_START_SECONDS = 60
STANDIN_ADMIN_SECONDS = 60
STANDIN_STOP_SECONDS = 5


class StandIn:
    """A running tests/standin.py, the loopback GitLab and Anthropic of one test.

    url is its base address. load(scenario) replaces its scenario and clears
    its request record; requests() returns that record. The scenario format
    and the record are the ones tests/standin.py's docstring defines.
    """

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir()
        self._scenarios = 0
        self._stderr_path = root / "stderr"
        port_file = root / "port"
        with self._stderr_path.open("wb") as stderr:
            self._process = subprocess.Popen(
                [sys.executable, "-I", str(STANDIN_SOURCE), str(port_file)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr,
            )
        deadline = time.monotonic() + STANDIN_START_SECONDS
        while not port_file.exists():
            if self._process.poll() is not None or time.monotonic() > deadline:
                self.stop()
                written = self._stderr_path.read_text(errors="replace")
                pytest.fail(f"standin: the stand-in did not report its port within {STANDIN_START_SECONDS} s "
                            f"(exit {self._process.returncode}):\n{written}")
            time.sleep(0.05)
        self.url = f"http://127.0.0.1:{port_file.read_text()}"
        # No proxy from the environment ever sees a request to the stand-in.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def load(self, scenario: dict) -> None:
        """Loads the scenario and clears the request record and the per-key answer counts."""
        self._scenarios += 1
        path = self.root / f"scenario-{self._scenarios}.json"
        path.write_text(json.dumps(scenario))
        if self._admin("/_load?file=" + urllib.parse.quote(str(path))) != {"loaded": True}:
            pytest.fail("standin: the stand-in did not confirm the scenario load")

    def requests(self) -> list[dict]:
        """The requests recorded since the last load, oldest first."""
        return self._admin("/_log")

    def check(self) -> None:
        """Fails the test when the stand-in is not running or wrote anything on its stderr."""
        if self._process.poll() is not None:
            pytest.fail(f"standin: the stand-in is not running (exit {self._process.returncode})")
        self._check_stderr()

    def stop(self) -> None:
        """Stops the stand-in and waits for its exit, killing it when SIGTERM is not enough."""
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=STANDIN_STOP_SECONDS)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()

    def _check_stderr(self) -> None:
        written = self._stderr_path.read_text(errors="replace")
        if written:
            pytest.fail(f"standin: the stand-in wrote on its stderr, so a handler crashed:\n{written}")

    def _admin(self, path: str):
        self.check()
        try:
            with self._opener.open(self.url + path, timeout=STANDIN_ADMIN_SECONDS) as response:
                return json.load(response)
        except (OSError, http.client.HTTPException, ValueError) as error:
            pytest.fail(f"standin: the admin request {path} failed: {error!r}")


@pytest.fixture
def standin(tmp_path):
    server = StandIn(tmp_path / "standin")
    try:
        yield server
        server.check()
    finally:
        server.stop()


KEYCHAIN_SOURCE = Path(__file__).resolve().parents[2] / "keychain"
# The keychain_copy defaults suit a stand-in that answers: a timeout as long
# as the test's own wait for one run (TEST_WAIT_SECONDS in test_probe_key.py),
# so no delay of either process can turn an answer into a timeout, and no
# pause before the retry.
KEYCHAIN_COPY_TIMEOUT_SECONDS = 60.0
KEYCHAIN_COPY_RETRY_PAUSE_SECONDS = 0


def _binds(node: ast.AST, name: str) -> bool:
    """True when the syntax node binds name: an assignment target, a deletion, an import, a def or a class."""
    if isinstance(node, ast.Name):
        return node.id == name and isinstance(node.ctx, (ast.Store, ast.Del))
    if isinstance(node, ast.alias):
        return (node.asname or node.name.partition(".")[0]) == name
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name == name
    return False


def _replace_constant(text: str, name: str, value, path: Path) -> str:
    """Returns the Python source text with the module-level assignment of name set to repr(value).

    Exactly one line must start with "<name> = ", else the test fails naming
    the constant and the number of such lines. That line must also be the
    file's one binding of name and a module-level assignment on that line
    alone, so the replaced line is the value the copy runs with. A value of
    None keeps the line as shipped, after the same checks.
    """
    matches = list(re.finditer(rf"^{re.escape(name)} = .*$", text, re.MULTILINE))
    if len(matches) != 1:
        pytest.fail(f"keychain_copy: {len(matches)} lines of {path} start with '{name} = ', expected exactly one")
    match = matches[0]
    line = text.count("\n", 0, match.start()) + 1
    tree = ast.parse(text, filename=str(path))
    bindings = [node.lineno for node in ast.walk(tree) if _binds(node, name)]
    assignments = [
        node.lineno for node in tree.body
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and _binds(node.targets[0], name)
        and node.end_lineno == node.lineno
    ]
    if bindings != [line] or assignments != [line]:
        pytest.fail(f"keychain_copy: line {line} of {path} starts with '{name} = ' but is not the file's "
                    f"one binding of {name} as a one-line module-level assignment")
    if value is None:
        return text
    return text[:match.start()] + f"{name} = {value!r}" + text[match.end():]


def copy_keychain(source: Path, destination: Path, endpoint: str, timeout, retry_pause) -> Path:
    """Copies the directory source to destination without __pycache__ and sets the probe's constants.

    In the copy's probe_key.py, ENDPOINT becomes endpoint,
    DEFAULT_TIMEOUT_SECONDS timeout and RETRY_PAUSE_SECONDS retry_pause, each
    written with repr(); a timeout or a retry_pause of None keeps the shipped
    line. Each of the three lines is checked by _replace_constant whether it
    is replaced or kept, and the test fails when one is not found exactly
    once. Returns destination.
    """
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__"))
    probe = destination / "probe_key.py"
    text = probe.read_text(encoding="utf-8")
    for name, value in (
        ("ENDPOINT", endpoint),
        ("DEFAULT_TIMEOUT_SECONDS", timeout),
        ("RETRY_PAUSE_SECONDS", retry_pause),
    ):
        text = _replace_constant(text, name, value, probe)
    probe.write_text(text, encoding="utf-8")
    return destination


@pytest.fixture
def keychain_copy(tmp_path, monkeypatch):
    """A factory: keychain_copy(standin, timeout=60.0, retry_pause=0) returns the Path of a copy of keychain/.

    Each call copies keychain/, without __pycache__, to
    <tmp_path>/keychain-copy-<n>/keychain, a directory of its own, and sets
    in the copy's probe_key.py ENDPOINT to the stand-in's /v1/messages,
    DEFAULT_TIMEOUT_SECONDS to timeout and RETRY_PAUSE_SECONDS to retry_pause
    (copy_keychain). The defaults suit a stand-in that answers: a timeout as
    long as the test's own wait, so a delay cannot turn an answer into a
    timeout, and no pause before the retry. A test that plans a hang gives a
    short timeout, since a stand-in hang ends only when the client closes.
    None keeps the shipped value: retry_pause=None for a test of the shipped
    pause, timeout=None for the shipped timeout.

    The endpoint is taken from the stand-in object, so a copy can point
    nowhere else. Each call also deletes from os.environ, until the test
    ends, every variable whose lowercased name ends in "_proxy", the names
    urllib reads its proxies from, and then sets no_proxy and NO_PROXY to
    *, which exempts every host. So an environment a test builds from
    os.environ sends the copy's request to the stand-in and to no proxy:
    urllib falls back to the system's proxy settings on macOS and Windows
    only while the environment names no proxy variable at all, and the
    two entries end that. An environment a test builds from nothing gives
    the copy the same two entries.
    """
    copies = 0

    def make(standin, timeout=KEYCHAIN_COPY_TIMEOUT_SECONDS, retry_pause=KEYCHAIN_COPY_RETRY_PAUSE_SECONDS):
        nonlocal copies
        if not isinstance(standin, StandIn):
            pytest.fail("keychain_copy: the first argument must be the standin fixture's stand-in")
        for name in list(os.environ):
            if name.lower().endswith("_proxy"):
                monkeypatch.delenv(name)
        monkeypatch.setenv("no_proxy", "*")
        monkeypatch.setenv("NO_PROXY", "*")
        copies += 1
        root = tmp_path / f"keychain-copy-{copies}"
        root.mkdir()
        return copy_keychain(KEYCHAIN_SOURCE, root / "keychain", standin.url + "/v1/messages", timeout, retry_pause)

    return make
