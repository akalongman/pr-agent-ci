"""Proof of the network refusal that tests/pinned/conftest.py sets up.

Each case calls a function the guard replaces and expects the guard's
NetworkRefused, which is no OSError. Unguarded, every call here would
succeed without the network: a connection goes to a loopback port this test
listens on, and a lookup asks for localhost or 127.0.0.1, which the system
answers from its hosts file. The connection cases also show that the
listening socket received nothing. The error is told by its class name and
message, since no test module imports from conftest.py.
"""

import socket

import pytest

CONNECTION_REFUSED = "the drift tests refuse every network connection; one was attempted to "
LOOKUP_REFUSED = "the drift tests refuse every name lookup; one was attempted for "

CONNECTIONS = {
    "socket.connect": lambda client, address: client.connect(address),
    "socket.connect_ex": lambda client, address: client.connect_ex(address),
    "socket.create_connection": lambda client, address: socket.create_connection(address, timeout=5),
}

LOOKUPS = {
    "getaddrinfo": lambda: socket.getaddrinfo("localhost", 80),
    "gethostbyname": lambda: socket.gethostbyname("localhost"),
    "gethostbyname_ex": lambda: socket.gethostbyname_ex("localhost"),
    "gethostbyaddr": lambda: socket.gethostbyaddr("127.0.0.1"),
    "getnameinfo": lambda: socket.getnameinfo(("127.0.0.1", 80), 0),
}


def assert_the_guard_refused(error, message):
    assert type(error).__name__ == "NetworkRefused"
    assert not isinstance(error, OSError)
    assert str(error).startswith(message), str(error)


@pytest.mark.parametrize("call", CONNECTIONS)
def test_a_connection_is_refused_before_it_is_made(call):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        address = listener.getsockname()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            with pytest.raises(RuntimeError) as refused:
                CONNECTIONS[call](client, address)
        assert_the_guard_refused(refused.value, CONNECTION_REFUSED + repr(address))
        # The kernel completes a connection to a listening socket without an
        # accept, so a connection that was made would be waiting here.
        listener.setblocking(False)
        with pytest.raises(BlockingIOError):
            listener.accept()


@pytest.mark.parametrize("call", LOOKUPS)
def test_a_name_lookup_is_refused(call):
    with pytest.raises(RuntimeError) as refused:
        LOOKUPS[call]()
    assert_the_guard_refused(refused.value, LOOKUP_REFUSED)
