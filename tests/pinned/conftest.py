"""Setup of the drift tests, which run against the installed pr-agent package.

They run only where both requirement files are installed:

    pip install --require-hashes --only-binary :all: -r requirements.txt -r requirements-test.txt

and they import the package without a skip guard, so a missing package fails
them. This file only sets up; no test module imports from it.

LiteLLM fetches its model cost map over the network when it is imported,
unless LITELLM_LOCAL_MODEL_COST_MAP is set. It is set here, before any test
module imports the package, as upstream's own unit tests set it. Unlike
theirs, this overrides a value already in the environment, since these
tests never use the live map.

Every socket connection fails for the whole session, and so does every name
lookup through the socket module: socket.socket.connect,
socket.socket.connect_ex and socket.create_connection raise NetworkRefused,
which names the address, and so do getaddrinfo, gethostbyname,
gethostbyname_ex, gethostbyaddr and getnameinfo, naming the host or address
asked for, before any query is sent. A package that reaches the network at
import or in a test therefore fails instead of contacting a real service.
NetworkRefused is not an OSError, so a library that treats a connection or
lookup failure as an expected outcome does not catch it as one.
test_network_guard.py proves both refusals.

The refusal holds for the whole process, and some of the other tests talk
to a stand-in on loopback, so a session that collects tests outside this
directory as well stops with a usage error instead of failing those tests
on it. Run tests/pinned in a session of its own.
"""

import os
import socket
from pathlib import Path

import pytest

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"

HERE = Path(__file__).resolve().parent


class NetworkRefused(RuntimeError):
    """Raised for every socket connection and name lookup the drift tests attempt."""


def _refuse(address):
    raise NetworkRefused(f"the drift tests refuse every network connection; one was attempted to {address!r}")


def _refuse_connect(self, address):
    _refuse(address)


def _refuse_create_connection(address, *args, **kwargs):
    _refuse(address)


def _refuse_lookup(name, *args, **kwargs):
    raise NetworkRefused(f"the drift tests refuse every name lookup; one was attempted for {name!r}")


socket.socket.connect = _refuse_connect
socket.socket.connect_ex = _refuse_connect
socket.create_connection = _refuse_create_connection
socket.getaddrinfo = _refuse_lookup
socket.gethostbyname = _refuse_lookup
socket.gethostbyname_ex = _refuse_lookup
socket.gethostbyaddr = _refuse_lookup
socket.getnameinfo = _refuse_lookup


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """Refuses a session that, after deselection, holds tests outside this directory."""
    outside = [item.nodeid for item in items if HERE not in Path(item.path).resolve().parents]
    if outside:
        raise pytest.UsageError(
            f"tests/pinned refuses every network connection for the whole session, which tests that talk "
            f"to a loopback stand-in cannot run under, and {len(outside)} collected tests are outside it "
            f"(the first is {outside[0]}); run tests/pinned in a session of its own"
        )
