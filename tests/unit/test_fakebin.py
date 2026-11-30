"""Tests of the fakebin fixture in conftest.py.

A stand-in records each call, and each call it did not expect, in the
call-record directory. Without that directory a call is recorded nowhere,
so a script that swallows the stand-in's 99 would pass; the fixture fails
the test instead.
"""

import contextlib

import pytest


@contextlib.contextmanager
def call_record_directory_missing(fakebin):
    """Moves the call-record directory aside for the block and puts it back after it."""
    directory = fakebin._log_dir
    aside = directory.with_name(directory.name + "-aside")
    directory.rename(aside)
    try:
        yield
    finally:
        aside.rename(directory)


def test_calls_fails_when_the_call_record_directory_is_missing(fakebin):
    fakebin.add("tool")
    with call_record_directory_missing(fakebin):
        with pytest.raises(pytest.fail.Exception, match="call-record directory .* is missing"):
            fakebin.calls("tool")


def test_check_fails_when_the_call_record_directory_is_missing(fakebin):
    with call_record_directory_missing(fakebin):
        with pytest.raises(pytest.fail.Exception, match="call-record directory .* is missing"):
            fakebin.check()


def test_a_tool_never_called_has_no_calls(fakebin):
    fakebin.add("tool")
    assert fakebin.calls("tool") == []
