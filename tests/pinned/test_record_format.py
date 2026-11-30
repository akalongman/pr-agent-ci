"""Drift tests of the record reader against the record the installed pr-agent writes.

skip/reviewed_commit.py reads pr-agent's reviewed-commit record with its own
copy of the format. Here the installed package renders a record and the
reader's parse_record must read it back. The reader is loaded from its file
by path, since the scripts are no package.
"""

import importlib.util
from pathlib import Path

READER_PATH = Path(__file__).resolve().parents[2] / "skip" / "reviewed_commit.py"


def load_reader():
    spec = importlib.util.spec_from_file_location("reviewed_commit", READER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reader = load_reader()
parse_record = reader.parse_record
IDENTITY = reader.IDENTITY


def test_a_record_rendered_by_the_package_is_parsed_by_our_reader():
    from pr_agent.algo.unchanged_diff import RunState, _render
    body = _render({"review": RunState("a" * 64, "b" * 40, "feature/a-->b")}, {})
    assert body.splitlines()[0] == IDENTITY
    assert parse_record(body) == ("b" * 40, "feature/a-->b")


def test_the_review_record_is_read_beside_another_command_and_a_skip_notice():
    from pr_agent.algo.unchanged_diff import RunState, _render
    # The percent escape in the target tells a quoted record from an unquoted
    # one: read back from an unquoted record it would decode to "release/A".
    records = {
        "describe": RunState("c" * 64, "d" * 40, "release/%41"),
        "review": RunState("a" * 64, "b" * 40, "release/%41"),
    }
    body = _render(records, {"describe": "diff"})
    assert parse_record(body) == ("b" * 40, "release/%41")


def test_a_review_record_without_a_head_commit_holds_no_commit():
    from pr_agent.algo.unchanged_diff import RunState, _render
    body = _render({"review": RunState("a" * 64, "", "main")}, {})
    assert parse_record(body) is None
