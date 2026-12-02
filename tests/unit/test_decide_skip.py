"""Tests of skip/decide_skip.py, the decision whether a push needs a model review.

The functions are loaded from the script's file by path, because the scripts
are no package, and driven with a fake git: a table from exact argument lists
to results. A call that is not in the table raises, so a call without
--no-renames or -z, or a call the decision should not make at all, fails the
test.

The command is run as the job runs it, python3 -I from the checkout's root,
with git replaced by a recording stand-in on PATH (the fakebin fixture). The
stand-in writes a line on its own stderr at every call, so a run shows
whether git's stderr reaches the job's. Every run is checked: it exits 0,
prints one word and a newline on stdout, and one line on stderr that carries
the same verdict. No test creates a git commit.
"""

import ast
import functools
import importlib.util
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "skip" / "decide_skip.py"
# How long a test waits for one run of the script before it fails.
TEST_WAIT_SECONDS = 60


def load_script():
    """Loads skip/decide_skip.py by its file path, as a module of no package."""
    spec = importlib.util.spec_from_file_location("decide_skip", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.cache
def script():
    return load_script()


def needs_review(paths, patterns, instructions):
    return script().needs_review(paths, patterns, instructions)


def pick_base(reviewed, diff_base, git):
    return script().pick_base(reviewed, diff_base, git)


def changed_paths(base, git):
    return script().changed_paths(base, git)


def decide(reviewed, diff_base, patterns, instructions, git):
    return script().decide(reviewed, diff_base, patterns, instructions, git)


REVIEWED = "a" * 40
DIFF_BASE = "b" * 40
BASE = "c" * 40
P = ["openspec/*", "*.md"]
FORCE_HINT = (
    "to force a review, set REVIEW_SKIP_PATHS to / (one slash) until a round is reviewed: "
    "run a new merge request pipeline, and if pr-agent's own unchanged check ends that round, "
    "delete the reviewer's hidden record note and run another"
)


# The only git calls the script may make, as argument lists after "git":
# cat-file, merge-base --is-ancestor <reviewed or diff base> HEAD,
# merge-base --is-ancestor <diff base> <reviewed>, rev-list of the merge
# commits since the base, and diff.
def CAT(commit):
    return ("cat-file", "-e", f"{commit}^{{commit}}")


def ANCESTOR(commit, of="HEAD"):
    return ("merge-base", "--is-ancestor", commit, of)


def REVLIST(base):
    return ("rev-list", "--min-parents=2", "--max-count=1", f"{base}..HEAD", "--")


def DIFF(base):
    return ("diff", "--no-renames", "--name-only", "-z", f"{base}..HEAD", "--")


OK = (0, b"")
# rev-list lists no merge commit since the base: it exits 0 and prints nothing.
NO_MERGE = (0, b"")
MERGE = "e" * 40
FAIL = (1, b"")
# git 2.x exits 128 from cat-file -e <commit>^{commit} when the clone lacks
# the commit: the peel fails while the name is resolved.
MISSING = (128, b"")
# The answers that make the reviewed commit the base, and the calls that ask
# for them: it is present and an ancestor of HEAD, and the diff base is
# present, an ancestor of HEAD and an ancestor of it.
ON_REVIEWED = {CAT(REVIEWED): OK, ANCESTOR(REVIEWED): OK, CAT(DIFF_BASE): OK, ANCESTOR(DIFF_BASE): OK,
               ANCESTOR(DIFF_BASE, REVIEWED): OK}
ON_REVIEWED_CALLS = [CAT(REVIEWED), ANCESTOR(REVIEWED), CAT(DIFF_BASE), ANCESTOR(DIFF_BASE),
                     ANCESTOR(DIFF_BASE, REVIEWED)]
# The answers that make the diff base usable: present and an ancestor of HEAD.
ON_DIFF_BASE = {CAT(DIFF_BASE): OK, ANCESTOR(DIFF_BASE): OK}
ON_DIFF_BASE_CALLS = [CAT(DIFF_BASE), ANCESTOR(DIFF_BASE)]


class FakeGit:
    """A git callable answering from a table of exact argument lists; any other call raises."""

    def __init__(self, table):
        self.table = dict(table)
        self.calls = []

    def __call__(self, arguments):
        call = tuple(arguments)
        assert all(isinstance(argument, str) for argument in call), call
        self.calls.append(call)
        if call not in self.table:
            raise AssertionError(f"unexpected git call: {call!r}")
        return self.table[call]


def fake_git(table=None, *, missing=()):
    """A FakeGit for table, where cat-file fails as git does for every commit in missing."""
    entries = dict(table or {})
    for commit in missing:
        entries[CAT(commit)] = MISSING
    return FakeGit(entries)


def test_loading_the_script_runs_nothing(capfd, monkeypatch):
    monkeypatch.delenv("REVIEW_SKIP_PATHS", raising=False)
    monkeypatch.delenv("REVIEW_INSTRUCTIONS", raising=False)
    assert str(SCRIPT.parent) not in sys.path
    module = load_script()
    assert callable(module.decide) and callable(module.main)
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


@pytest.mark.parametrize("paths, expected", [
    (["openspec/changes/x/tasks.md", "docs/dev/guide.md"], False),
    (["openspec/changes/x/.openspec.yaml"], False),          # under openspec/, not Markdown
    (["openspec/specs/a/spec.md", "app/Models/User.php"], True),
    (["src/rules.py", "docs/rules.md"], True),               # a rename, listed under its old and new path
    (["REVIEW.md"], True),                                   # the instruction file is always reviewable
    (["docs/REVIEW.md"], False),                             # only the configured path
    ([], True),                                              # nothing changed: pr-agent's own check decides
])
def test_needs_review(paths, expected):
    assert needs_review(paths, P, "REVIEW.md") is expected


def test_only_the_md_pattern_would_review_a_yaml_under_openspec():
    assert needs_review(["openspec/changes/x/.openspec.yaml"], ["*.md"], "REVIEW.md") is True


def test_no_patterns_means_always_review():
    assert needs_review(["README.md"], [], "REVIEW.md") is True


@pytest.mark.parametrize("instructions, path", [
    ("docs/./rules.md", "docs/rules.md"),
    ("docs//rules.md", "docs/rules.md"),
    ("././REVIEW.md", "REVIEW.md"),
    ("./REVIEW.md", "REVIEW.md"),
])
def test_needs_review_compares_the_instruction_path_normalised(instructions, path):
    # Spellings preflight.sh accepts name the path git lists.
    assert needs_review([path], ["*.md"], instructions) is True


@pytest.mark.parametrize("environ, expected", [
    ({}, "REVIEW.md"),
    ({"REVIEW_INSTRUCTIONS": ""}, "REVIEW.md"),
    ({"REVIEW_INSTRUCTIONS": "./docs/rules.md"}, "docs/rules.md"),
    ({"REVIEW_INSTRUCTIONS": "././REVIEW.md"}, "./REVIEW.md"),   # exactly one ./, as ${instructions#./}
    ({"REVIEW_INSTRUCTIONS": "docs/rules.md"}, "docs/rules.md"),
], ids=["unset", "empty", "dot slash", "two dot slashes", "plain"])
def test_read_instructions_reads_the_path_as_preflight_does(environ, expected):
    assert script().read_instructions(environ) == expected


def test_changed_paths_splits_on_nul_and_keeps_unusual_names():
    git = fake_git({DIFF(BASE): (0, b'docs/a.md\x00docs/we"ird\nname.md\x00')})
    assert changed_paths(BASE, git) == ["docs/a.md", 'docs/we"ird\nname.md']


def test_changed_paths_of_an_empty_diff_is_empty():
    assert changed_paths(BASE, fake_git({DIFF(BASE): (0, b"")})) == []


def test_changed_paths_decodes_any_bytes_as_the_environment_is_decoded():
    git = fake_git({DIFF(BASE): (0, b"docs/\xff.md\x00docs/\xe1\x83\xa5.md\x00")})
    assert changed_paths(BASE, git) == [os.fsdecode(b"docs/\xff.md"), "docs/\u10e5.md"]


@pytest.mark.parametrize("result", [
    (128, b""),
    (1, b"docs/a.md\x00"),
    (0, b"docs/a.md"),
    (0, b"\x00"),
    (0, b"docs/a.md\x00\x00"),
], ids=["git fails", "git fails after output", "no final NUL", "an empty name", "an empty name after one"])
def test_changed_paths_gives_none_when_git_fails_or_its_output_cannot_be_read(result):
    assert changed_paths(BASE, fake_git({DIFF(BASE): result})) is None


def test_base_is_the_reviewed_commit_when_it_is_an_ancestor():
    git = fake_git(ON_REVIEWED)
    assert pick_base(REVIEWED, DIFF_BASE, git) == REVIEWED
    assert git.calls == ON_REVIEWED_CALLS


def test_base_is_the_diff_base_when_history_was_rewritten():
    git = fake_git({CAT(REVIEWED): OK, ANCESTOR(REVIEWED): FAIL, **ON_DIFF_BASE})
    assert pick_base(REVIEWED, DIFF_BASE, git) == DIFF_BASE
    assert git.calls == [CAT(REVIEWED), ANCESTOR(REVIEWED), *ON_DIFF_BASE_CALLS]


@pytest.mark.parametrize("status", [1, 128], ids=["status 1", "status 128 as git gives it"])
def test_base_is_the_diff_base_when_the_reviewed_commit_is_missing(status):
    # The runner's clone lacks the last reviewed commit, so the diff base decides.
    git = fake_git({CAT(REVIEWED): (status, b""), **ON_DIFF_BASE})
    assert pick_base(REVIEWED, DIFF_BASE, git) == DIFF_BASE
    assert git.calls == [CAT(REVIEWED), *ON_DIFF_BASE_CALLS]


def test_base_is_the_diff_base_when_there_is_no_reviewed_commit():
    # After a retarget the reader prints nothing, so the merge request's diff
    # base decides, and the empty value makes no call.
    git = fake_git(ON_DIFF_BASE)
    assert pick_base("", DIFF_BASE, git) == DIFF_BASE
    assert git.calls == ON_DIFF_BASE_CALLS


def test_there_is_no_base_when_the_diff_base_is_missing_too():
    git = fake_git({CAT(REVIEWED): OK, ANCESTOR(REVIEWED): FAIL}, missing={DIFF_BASE})
    assert pick_base(REVIEWED, DIFF_BASE, git) is None


@pytest.mark.parametrize("value", ["HEAD", "-v", "--output=x", "abc12", "A" * 40, "a" * 65, "a" * 40 + "\n"],
                         ids=["a ref", "an option", "an option with a value", "too short", "upper case",
                              "too long", "a trailing newline"])
def test_a_value_that_is_not_a_commit_hash_reaches_no_git_call(value):
    git = fake_git(ON_DIFF_BASE)
    assert pick_base(value, DIFF_BASE, git) == DIFF_BASE
    assert git.calls == ON_DIFF_BASE_CALLS
    git = fake_git({})
    assert pick_base("", value, git) is None
    assert git.calls == []
    # Nor does it reach the check of the diff base against the reviewed commit.
    git = fake_git({CAT(REVIEWED): OK, ANCESTOR(REVIEWED): OK})
    assert pick_base(REVIEWED, value, git) is None
    assert git.calls == [CAT(REVIEWED), ANCESTOR(REVIEWED)]


def test_base_is_the_diff_base_after_the_target_was_merged_into_the_source():
    # A merge of the target branch into the source branch moves the diff
    # base past the reviewed commit, so
    # merge-base --is-ancestor <diff base> <reviewed> exits 1.
    git = fake_git({**ON_REVIEWED, ANCESTOR(DIFF_BASE, REVIEWED): FAIL})
    assert pick_base(REVIEWED, DIFF_BASE, git) == DIFF_BASE
    assert git.calls == ON_REVIEWED_CALLS


# Two shapes built with git 2.53.0 in a real repository: the source branch
# merges the target and keeps its own app.php over the target's change.
# R..HEAD lists only README.md, while the merge request's diff, from the
# moved diff base, holds app.php.
@pytest.mark.parametrize("since_diff_base", [
    b"README.md\x00app.php\x00",
    b"app.php\x00",
], ids=["the merge and a docs commit", "the merge alone"])
def test_a_merge_that_keeps_the_source_version_of_a_target_change_is_reviewed(since_diff_base):
    # rev-list answers that no merge is in the history since the diff base,
    # so this test shows the diff base deciding on its own.
    git = fake_git({**ON_REVIEWED, ANCESTOR(DIFF_BASE, REVIEWED): FAIL, REVLIST(DIFF_BASE): NO_MERGE,
                    DIFF(REVIEWED): (0, b"README.md\x00"), DIFF(DIFF_BASE): (0, since_diff_base)})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == (f"app.php changed since the diff base {DIFF_BASE} (diff base {DIFF_BASE} is not an "
                      f"ancestor of reviewed commit {REVIEWED}) and matches no REVIEW_SKIP_PATHS pattern")
    assert git.calls == ON_REVIEWED_CALLS + [REVLIST(DIFF_BASE), DIFF(DIFF_BASE)]


# A merge commit between the chosen base and HEAD means the round is
# reviewed, whichever base was chosen. Each table below answers the diff
# with docs only, so without the check the round would be skipped.
@pytest.mark.parametrize("output, name", [
    (MERGE.encode() + b"\n", MERGE),
    (MERGE.encode(), MERGE),
    (b"\n", '""'),
    (b"\xff\x1b[31m\n", r'"\xff\x1b[31m"'),
], ids=["a hash and a newline", "no newline", "only a newline", "bytes that are not text"])
def test_a_merge_since_the_reviewed_commit_is_reviewed(output, name):
    # Any output of rev-list names a merge; one trailing newline is dropped.
    git = fake_git({**ON_REVIEWED, REVLIST(REVIEWED): (0, output), DIFF(REVIEWED): (0, b"docs/a.md\x00")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == f"merge commit {name} is in the history since the reviewed commit {REVIEWED}"
    assert git.calls == ON_REVIEWED_CALLS + [REVLIST(REVIEWED)]


def test_a_merge_with_an_unmoved_diff_base_is_reviewed():
    # A merge with a stale diff base: the source branch merges the target
    # and keeps its own app.php over the target's change, then a docs
    # commit follows. When the diff base the pipeline sees has not moved past
    # the reviewed commit, it is still an ancestor of it, so the reviewed
    # commit is the base and the diff since it lists only README.md.
    git = fake_git({**ON_REVIEWED, REVLIST(REVIEWED): (0, MERGE.encode() + b"\n"),
                    DIFF(REVIEWED): (0, b"README.md\x00")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == f"merge commit {MERGE} is in the history since the reviewed commit {REVIEWED}"
    assert git.calls == ON_REVIEWED_CALLS + [REVLIST(REVIEWED)]


def test_a_merge_since_the_diff_base_is_reviewed():
    git = fake_git({**ON_DIFF_BASE, REVLIST(DIFF_BASE): (0, MERGE.encode() + b"\n"),
                    DIFF(DIFF_BASE): (0, b"docs/a.md\x00")})
    verdict, reason = decide("", DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == f"merge commit {MERGE} is in the history since the diff base {DIFF_BASE} (no reviewed commit)"
    assert git.calls == ON_DIFF_BASE_CALLS + [REVLIST(DIFF_BASE)]


@pytest.mark.parametrize("result, why", [
    ((128, b""), "git exit 128"),
    ((1, b""), "git exit 1"),
    ((128, MERGE.encode() + b"\n"), "git exit 128"),
    ((127, b""), "git could not be started"),
], ids=["git fails", "status 1", "git fails after output", "git cannot start"])
def test_a_failing_rev_list_is_reviewed(result, why):
    git = fake_git({**ON_REVIEWED, REVLIST(REVIEWED): result, DIFF(REVIEWED): (0, b"docs/a.md\x00")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == (f"the history since the reviewed commit {REVIEWED} could not be checked for a merge "
                      f"commit ({why})")
    assert git.calls == ON_REVIEWED_CALLS + [REVLIST(REVIEWED)]


@pytest.mark.parametrize("reviewed, table, calls, since", [
    (REVIEWED, ON_REVIEWED, ON_REVIEWED_CALLS, f"the reviewed commit {REVIEWED}"),
    ("", ON_DIFF_BASE, ON_DIFF_BASE_CALLS, f"the diff base {DIFF_BASE} (no reviewed commit)"),
], ids=["since the reviewed commit", "since the diff base"])
def test_no_merge_keeps_the_docs_only_skip(reviewed, table, calls, since):
    base = reviewed or DIFF_BASE
    git = fake_git({**table, REVLIST(base): NO_MERGE, DIFF(base): (0, b"docs/a.md\x00")})
    verdict, reason = decide(reviewed, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "SKIP"
    assert reason == f"only paths matching REVIEW_SKIP_PATHS changed since {since}: docs/a.md; {FORCE_HINT}"
    assert git.calls == calls + [REVLIST(base), DIFF(base)]


# The diff base counts only when it is an ancestor of HEAD in the clone's own
# history. A shallow clone can hold an old diff base behind its cut-off, and
# rev-list stops at the cut-off, so it would list no merge from that base.
# Each table answers rev-list with no merge and the diff with docs only, so
# without the check the round would be skipped.
@pytest.mark.parametrize("status, why", [
    (1, f"diff base {DIFF_BASE} is not an ancestor of HEAD"),
    (128, f"diff base {DIFF_BASE} could not be checked against HEAD (git exit 128)"),
], ids=["no ancestor", "git fails"])
def test_a_diff_base_hidden_behind_a_shallow_cut_off_is_reviewed(status, why):
    git = fake_git({CAT(DIFF_BASE): OK, ANCESTOR(DIFF_BASE): (status, b""), REVLIST(DIFF_BASE): NO_MERGE,
                    DIFF(DIFF_BASE): (0, b"README.md\x00")})
    verdict, reason = decide("", DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == f"no usable diff base: no reviewed commit; {why}"
    assert git.calls == [CAT(DIFF_BASE), ANCESTOR(DIFF_BASE)]


def test_a_diff_base_off_the_head_history_is_reviewed():
    # The source was rewritten onto another base: the reviewed commit is no
    # longer an ancestor of HEAD, and the stale diff base, still in the
    # clone, is not one either.
    git = fake_git({CAT(REVIEWED): OK, ANCESTOR(REVIEWED): FAIL, CAT(DIFF_BASE): OK, ANCESTOR(DIFF_BASE): FAIL,
                    REVLIST(DIFF_BASE): NO_MERGE, DIFF(DIFF_BASE): (0, b"README.md\x00")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == (f"no usable diff base: reviewed commit {REVIEWED} is not an ancestor of HEAD; "
                      f"diff base {DIFF_BASE} is not an ancestor of HEAD")
    assert git.calls == [CAT(REVIEWED), ANCESTOR(REVIEWED), CAT(DIFF_BASE), ANCESTOR(DIFF_BASE)]


@pytest.mark.parametrize("diff_base, answers, why", [
    ("", {}, "no diff base"),
    (DIFF_BASE, {CAT(DIFF_BASE): MISSING}, f"diff base {DIFF_BASE} is not a commit in the clone (git exit 128)"),
    (DIFF_BASE, {CAT(DIFF_BASE): OK, ANCESTOR(DIFF_BASE): FAIL}, f"diff base {DIFF_BASE} is not an ancestor of HEAD"),
], ids=["empty", "missing", "not an ancestor of HEAD"])
def test_the_reviewed_commit_is_not_the_base_without_a_diff_base(diff_base, answers, why):
    # The delta since the reviewed commit is docs only, so using it would skip.
    git = fake_git({CAT(REVIEWED): OK, ANCESTOR(REVIEWED): OK, DIFF(REVIEWED): (0, b"docs/a.md\x00"), **answers})
    verdict, reason = decide(REVIEWED, diff_base, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == (f"no usable diff base: {why}; reviewed commit {REVIEWED} counts only with the diff base "
                      "among its ancestors")
    assert git.calls == [CAT(REVIEWED), ANCESTOR(REVIEWED), *answers]
    assert pick_base(REVIEWED, diff_base, fake_git(git.table)) is None


def test_a_short_hash_is_a_commit_hash():
    git = fake_git({CAT("abc1234"): OK, ANCESTOR("abc1234"): OK, CAT("bcd2345"): OK, ANCESTOR("bcd2345"): OK,
                    ANCESTOR("bcd2345", "abc1234"): OK})
    assert pick_base("abc1234", "bcd2345", git) == "abc1234"


def test_a_missing_reviewed_commit_with_code_in_the_merge_request_is_reviewed():
    git = fake_git({**ON_DIFF_BASE, REVLIST(DIFF_BASE): NO_MERGE,
                    DIFF(DIFF_BASE): (0, b"docs/a.md\x00app/Models/User.php\x00")},
                   missing={REVIEWED})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert "app/Models/User.php" in reason and DIFF_BASE in reason
    assert f"reviewed commit {REVIEWED} is not a commit in the clone" in reason


def test_a_missing_reviewed_commit_with_a_docs_only_merge_request_is_skipped():
    git = fake_git({**ON_DIFF_BASE, REVLIST(DIFF_BASE): NO_MERGE,
                    DIFF(DIFF_BASE): (0, b"docs/a.md\x00openspec/changes/x/tasks.md\x00")},
                   missing={REVIEWED})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "SKIP"
    assert f"the diff base {DIFF_BASE}" in reason
    assert f"reviewed commit {REVIEWED} is not a commit in the clone" in reason
    assert git.calls == [CAT(REVIEWED), *ON_DIFF_BASE_CALLS, REVLIST(DIFF_BASE), DIFF(DIFF_BASE)]


@pytest.mark.parametrize("changed, expected", [
    (b"app/Models/User.php\x00", "REVIEW"),
    (b"docs/a.md\x00", "SKIP"),
], ids=["code", "docs only"])
def test_an_empty_reviewed_commit_with_a_usable_diff_base_decides_on_the_diff_base(changed, expected):
    # After a retarget the reader prints nothing.
    git = fake_git({**ON_DIFF_BASE, REVLIST(DIFF_BASE): NO_MERGE, DIFF(DIFF_BASE): (0, changed)})
    verdict, reason = decide("", DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == expected
    assert f"the diff base {DIFF_BASE} (no reviewed commit)" in reason
    assert git.calls == ON_DIFF_BASE_CALLS + [REVLIST(DIFF_BASE), DIFF(DIFF_BASE)]


def test_both_commits_missing_is_reviewed():
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", fake_git(missing={REVIEWED, DIFF_BASE}))
    assert verdict == "REVIEW" and "no usable diff base" in reason


def test_empty_reviewed_and_empty_diff_base_is_reviewed():
    git = fake_git({})
    verdict, reason = decide("", "", P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == "no usable diff base: no reviewed commit; no diff base"
    assert git.calls == []


@pytest.mark.parametrize("result", [(128, b""), (128, b"docs/a.md\x00"), (0, b"docs/a.md")],
                         ids=["git fails", "git fails after output", "output cut off"])
def test_a_failing_diff_is_reviewed(result):
    git = fake_git({**ON_REVIEWED, REVLIST(REVIEWED): NO_MERGE, DIFF(REVIEWED): result})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == f"the paths changed since the reviewed commit {REVIEWED} cannot be read from git diff"


def test_a_docs_only_delta_is_skipped_and_the_reason_lists_base_and_files():
    git = fake_git({**ON_REVIEWED, REVLIST(REVIEWED): NO_MERGE,
                    DIFF(REVIEWED): (0, b"docs/a.md\x00openspec/changes/x/.openspec.yaml\x00docs/b.md\x00")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "SKIP"
    assert reason == (
        f"only paths matching REVIEW_SKIP_PATHS changed since the reviewed commit {REVIEWED}: "
        f"docs/a.md, openspec/changes/x/.openspec.yaml, docs/b.md; {FORCE_HINT}"
    )
    assert git.calls == ON_REVIEWED_CALLS + [REVLIST(REVIEWED), DIFF(REVIEWED)]


def test_a_code_file_renamed_to_a_path_needing_no_review_is_reviewed():
    # A rename: with rename detection off git lists the old path too.
    # The fake answers only the call with --no-renames.
    git = fake_git({**ON_REVIEWED, REVLIST(REVIEWED): NO_MERGE,
                    DIFF(REVIEWED): (0, b"docs/rules.md\x00src/rules.py\x00")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == (f"src/rules.py changed since the reviewed commit {REVIEWED} "
                      "and matches no REVIEW_SKIP_PATHS pattern")


def test_a_changed_instruction_file_is_reviewed():
    git = fake_git({**ON_REVIEWED, REVLIST(REVIEWED): NO_MERGE, DIFF(REVIEWED): (0, b"docs/a.md\x00REVIEW.md\x00")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == f"the instruction file REVIEW.md changed since the reviewed commit {REVIEWED}"


def test_an_unchanged_delta_is_left_to_pr_agent():
    git = fake_git({**ON_REVIEWED, REVLIST(REVIEWED): NO_MERGE, DIFF(REVIEWED): (0, b"")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == f"nothing changed since the reviewed commit {REVIEWED}; pr-agent's own unchanged check decides"


def test_no_patterns_is_reviewed_without_a_git_call():
    git = fake_git({})
    assert decide(REVIEWED, DIFF_BASE, [], "REVIEW.md", git) == ("REVIEW", "REVIEW_SKIP_PATHS is empty")
    assert git.calls == []


def test_the_reason_names_a_missing_commit_with_gits_status():
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", fake_git(missing={REVIEWED, DIFF_BASE}))
    assert verdict == "REVIEW"
    assert reason == (f"no usable diff base: reviewed commit {REVIEWED} is not a commit in the clone "
                      f"(git exit 128); diff base {DIFF_BASE} is not a commit in the clone (git exit 128)")


def test_the_reason_names_a_git_that_cannot_start():
    git = fake_git({CAT(REVIEWED): (127, b""), CAT(DIFF_BASE): (127, b"")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert reason == (f"no usable diff base: reviewed commit {REVIEWED} could not be checked (git could not be "
                      f"started); diff base {DIFF_BASE} could not be checked (git could not be started)")


@pytest.mark.parametrize("status, phrase", [
    (1, f"reviewed commit {REVIEWED} is not an ancestor of HEAD"),
    (128, f"reviewed commit {REVIEWED} could not be checked against HEAD (git exit 128)"),
], ids=["no ancestor", "git fails"])
def test_the_reason_tells_a_rewritten_history_from_a_failing_ancestor_check(status, phrase):
    git = fake_git({CAT(REVIEWED): OK, ANCESTOR(REVIEWED): (status, b""), **ON_DIFF_BASE,
                    REVLIST(DIFF_BASE): NO_MERGE, DIFF(DIFF_BASE): (0, b"app/x.php\x00")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert f"the diff base {DIFF_BASE} ({phrase})" in reason


@pytest.mark.parametrize("status, phrase", [
    (1, f"diff base {DIFF_BASE} is not an ancestor of reviewed commit {REVIEWED}"),
    (128, f"diff base {DIFF_BASE} could not be checked against reviewed commit {REVIEWED} (git exit 128)"),
], ids=["no ancestor", "git fails"])
def test_the_reason_tells_a_merged_target_from_a_failing_check_against_the_reviewed_commit(status, phrase):
    git = fake_git({**ON_REVIEWED, ANCESTOR(DIFF_BASE, REVIEWED): (status, b""),
                    REVLIST(DIFF_BASE): NO_MERGE, DIFF(DIFF_BASE): (0, b"app/x.php\x00")})
    verdict, reason = decide(REVIEWED, DIFF_BASE, P, "REVIEW.md", git)
    assert verdict == "REVIEW"
    assert f"the diff base {DIFF_BASE} ({phrase})" in reason
    assert git.calls == ON_REVIEWED_CALLS + [REVLIST(DIFF_BASE), DIFF(DIFF_BASE)]


def test_the_reason_shows_unusual_names_escaped_on_one_line():
    names = (b'docs/we"ird\nname.md\x00docs/\xff.md\x00docs/my file.md\x00docs/\xe1\x83\xa5.md\x00'
             b"docs/a\xe2\x80\xa8b.md\x00docs/x,y.md\x00docs/back\\slash.md\x00docs/\xc2\x85.md\x00")
    git = fake_git({**ON_REVIEWED, REVLIST(REVIEWED): NO_MERGE, DIFF(REVIEWED): (0, names)})
    verdict, reason = decide(REVIEWED, DIFF_BASE, ["*.md"], "REVIEW.md", git)
    assert verdict == "SKIP"
    assert reason.isprintable(), reason
    listed = reason.split(": ", 1)[1].split("; ")[0]
    assert listed == ", ".join([
        r'"docs/we\"ird\nname.md"',
        r'"docs/\xff.md"',              # a byte that is not UTF-8
        '"docs/my file.md"',
        "docs/\u10e5.md",              # printable text stays as it is
        r'"docs/a\u2028b.md"',          # a line separator
        '"docs/x,y.md"',
        r'"docs/back\\slash.md"',
        r'"docs/\u0085.md"',            # a C1 control, told apart from the byte 0x85
    ])


# The CLI, run as the job runs it.

GIT_STDERR = "fatal: test-git-stderr-5e0b7d"
LINE_RE = re.compile(r"decide_skip\.py: (REVIEW|SKIP): [^\n]+\n")


def add_git(fakebin, table):
    """Installs a git stand-in answering each exact argument list in table with (status, stdout bytes).

    Every answer also writes GIT_STDERR on the stand-in's stderr. Any other
    call exits 99 and fails the test.
    """
    branches = []
    for argv, (status, output) in table.items():
        test = " && ".join([f'[ "$#" -eq {len(argv)} ]']
                           + [f'[ "${{{number}}}" = {shlex.quote(argument)} ]'
                              for number, argument in enumerate(argv, 1)])
        octal = "".join(f"\\{byte:03o}" for byte in output)
        branches.append(
            f"if {test}; then\n"
            f"    printf '{octal}'\n"
            f"    printf '%s\\n' {shlex.quote(GIT_STDERR)} >&2\n"
            f"    exit {status}\n"
            f"fi"
        )
    fakebin.add("git", "\n".join(branches))


def run_cli(fakebin, tmp_path, *arguments, **env):
    """Runs the script from a checkout directory with PATH from fakebin; env adds variables, None leaves one unset.

    Every run is checked: exit 0, stdout one word and a newline, stderr one
    line with the same verdict and nothing of git's stderr. Returns
    (verdict, the stderr line without its newline).
    """
    checkout = tmp_path / "checkout"
    checkout.mkdir(exist_ok=True)
    environment = {"PATH": fakebin.search_path()}
    environment.update({name: value for name, value in env.items() if value is not None})
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *arguments],
        env=environment, cwd=checkout, capture_output=True, timeout=TEST_WAIT_SECONDS,
    )
    stderr = result.stderr.decode()
    assert result.returncode == 0, stderr
    assert result.stdout in (b"REVIEW\n", b"SKIP\n"), result.stdout
    verdict = result.stdout.decode().strip()
    match = LINE_RE.fullmatch(stderr)
    assert match, stderr
    assert match[1] == verdict
    assert "usage:" not in stderr
    return verdict, stderr[:-1]


DOCS_ONLY = {**ON_REVIEWED, REVLIST(REVIEWED): NO_MERGE, DIFF(REVIEWED): (0, b"docs/a.md\x00openspec/x.yaml\x00")}
WITH_CODE = {**ON_REVIEWED, REVLIST(REVIEWED): NO_MERGE, DIFF(REVIEWED): (0, b"docs/a.md\x00app/x.php\x00")}


@pytest.mark.parametrize("table, expected", [(DOCS_ONLY, "SKIP"), (WITH_CODE, "REVIEW")],
                         ids=["docs only", "with code"])
def test_cli_prints_one_word_and_one_reason_line(fakebin, tmp_path, table, expected):
    add_git(fakebin, table)
    verdict, line = run_cli(fakebin, tmp_path, "--reviewed", REVIEWED, "--diff-base", DIFF_BASE,
                            REVIEW_SKIP_PATHS="openspec/* *.md")
    assert verdict == expected
    assert GIT_STDERR not in line
    assert [tuple(call["argv"]) for call in fakebin.calls("git")] == ON_REVIEWED_CALLS + [REVLIST(REVIEWED),
                                                                                         DIFF(REVIEWED)]
    if expected == "SKIP":
        assert line == (f"decide_skip.py: SKIP: only paths matching REVIEW_SKIP_PATHS changed since the "
                        f"reviewed commit {REVIEWED}: docs/a.md, openspec/x.yaml; {FORCE_HINT}")
    else:
        assert line == (f"decide_skip.py: REVIEW: app/x.php changed since the reviewed commit {REVIEWED} "
                        "and matches no REVIEW_SKIP_PATHS pattern")


def test_cli_reviews_a_merge_that_keeps_the_source_version_of_a_target_change(fakebin, tmp_path):
    add_git(fakebin, {**ON_REVIEWED, ANCESTOR(DIFF_BASE, REVIEWED): FAIL, REVLIST(DIFF_BASE): NO_MERGE,
                      DIFF(REVIEWED): (0, b"README.md\x00"), DIFF(DIFF_BASE): (0, b"README.md\x00app.php\x00")})
    verdict, line = run_cli(fakebin, tmp_path, "--reviewed", REVIEWED, "--diff-base", DIFF_BASE,
                            REVIEW_SKIP_PATHS="openspec/* *.md")
    assert verdict == "REVIEW"
    assert line.startswith(f"decide_skip.py: REVIEW: app.php changed since the diff base {DIFF_BASE} ")
    assert [tuple(call["argv"]) for call in fakebin.calls("git")] == ON_REVIEWED_CALLS + [REVLIST(DIFF_BASE),
                                                                                         DIFF(DIFF_BASE)]


def test_cli_takes_the_diff_base_when_the_reviewed_commit_is_empty(fakebin, tmp_path):
    add_git(fakebin, {**ON_DIFF_BASE, REVLIST(DIFF_BASE): NO_MERGE, DIFF(DIFF_BASE): (0, b"docs/a.md\x00")})
    verdict, line = run_cli(fakebin, tmp_path, "--reviewed", "", "--diff-base", DIFF_BASE,
                            REVIEW_SKIP_PATHS="*.md")
    assert verdict == "SKIP"
    assert f"the diff base {DIFF_BASE} (no reviewed commit)" in line
    assert [tuple(call["argv"]) for call in fakebin.calls("git")] == ON_DIFF_BASE_CALLS + [REVLIST(DIFF_BASE),
                                                                                          DIFF(DIFF_BASE)]


@pytest.mark.parametrize("instructions, changed, expected", [
    (None, b"REVIEW.md\x00", "REVIEW"),
    ("", b"REVIEW.md\x00", "REVIEW"),
    ("./REVIEW.md", b"REVIEW.md\x00", "REVIEW"),
    ("././REVIEW.md", b"REVIEW.md\x00", "REVIEW"),
    ("docs/./rules.md", b"docs/rules.md\x00", "REVIEW"),
    ("./docs/rules.md", b"REVIEW.md\x00", "SKIP"),
], ids=["unset", "empty", "dot slash", "two dot slashes", "dot component", "another file"])
def test_cli_reads_the_instruction_path_as_preflight_does(fakebin, tmp_path, instructions, changed, expected):
    add_git(fakebin, {**ON_REVIEWED, REVLIST(REVIEWED): NO_MERGE, DIFF(REVIEWED): (0, changed)})
    verdict, _ = run_cli(fakebin, tmp_path, "--reviewed", REVIEWED, "--diff-base", DIFF_BASE,
                         REVIEW_SKIP_PATHS="*.md", REVIEW_INSTRUCTIONS=instructions)
    assert verdict == expected


def test_cli_splits_the_skip_paths_on_any_whitespace(fakebin, tmp_path):
    add_git(fakebin, DOCS_ONLY)
    verdict, _ = run_cli(fakebin, tmp_path, "--reviewed", REVIEWED, "--diff-base", DIFF_BASE,
                         REVIEW_SKIP_PATHS="\n  openspec/*\t\n*.md  \n")
    assert verdict == "SKIP"


@pytest.mark.parametrize("value", [None, "", " \n\t"], ids=["unset", "empty", "whitespace"])
def test_cli_without_skip_paths_reviews_without_calling_git(fakebin, tmp_path, value):
    add_git(fakebin, {})
    verdict, line = run_cli(fakebin, tmp_path, "--reviewed", REVIEWED, "--diff-base", DIFF_BASE,
                            REVIEW_SKIP_PATHS=value)
    assert (verdict, line) == ("REVIEW", "decide_skip.py: REVIEW: REVIEW_SKIP_PATHS is empty")
    assert fakebin.calls("git") == []


@pytest.mark.parametrize("arguments", [
    [],
    ["--reviewed", REVIEWED],
    ["--diff-base", DIFF_BASE],
    ["--reviewed", REVIEWED, "--diff-base", DIFF_BASE, "extra"],
    ["--help"],
    ["--reviewed"],
    ["--rev", REVIEWED, "--diff-base", DIFF_BASE],
    ["--reviewed", REVIEWED, "--diff-base", DIFF_BASE, "--bogus=a\nb"],
], ids=["none", "no diff base", "no reviewed", "a positional", "help", "no value", "an abbreviation",
        "an unknown option with a newline"])
def test_cli_treats_a_usage_error_as_review(fakebin, tmp_path, arguments):
    add_git(fakebin, {})
    verdict, line = run_cli(fakebin, tmp_path, *arguments, REVIEW_SKIP_PATHS="*.md")
    assert verdict == "REVIEW"
    assert line.startswith("decide_skip.py: REVIEW: usage error: "), line
    assert fakebin.calls("git") == []


def test_cli_treats_a_git_that_cannot_start_as_failing(fakebin, tmp_path):
    # No stand-in and no real git: PATH reaches no git at all.
    verdict, line = run_cli(fakebin, tmp_path, "--reviewed", REVIEWED, "--diff-base", DIFF_BASE,
                            REVIEW_SKIP_PATHS="*.md")
    assert (verdict, line) == ("REVIEW", (
        f"decide_skip.py: REVIEW: no usable diff base: reviewed commit {REVIEWED} could not be checked "
        f"(git could not be started); diff base {DIFF_BASE} could not be checked (git could not be started)"
    ))


def test_cli_keeps_an_unusual_name_on_one_line(fakebin, tmp_path):
    add_git(fakebin, {**ON_REVIEWED, REVLIST(REVIEWED): NO_MERGE,
                      DIFF(REVIEWED): (0, b"docs/new\nline.md\x00docs/\xff\x1b[31m.md\x00")})
    verdict, line = run_cli(fakebin, tmp_path, "--reviewed", REVIEWED, "--diff-base", DIFF_BASE,
                            REVIEW_SKIP_PATHS="*.md")
    assert verdict == "SKIP"
    assert r'"docs/new\nline.md", "docs/\xff\x1b[31m.md"' in line


def test_main_names_only_the_class_of_an_unexpected_error(capsys, monkeypatch):
    module = load_script()

    def broken(*arguments):
        raise RuntimeError("test-exception-text-93c1fa")

    monkeypatch.setattr(module, "decide", broken)
    monkeypatch.setattr(sys, "argv", ["decide_skip.py", "--reviewed", REVIEWED, "--diff-base", DIFF_BASE])
    monkeypatch.setenv("REVIEW_SKIP_PATHS", "*.md")
    assert module.main() == 0
    assert capsys.readouterr() == ("REVIEW\n", "decide_skip.py: REVIEW: unexpected error: RuntimeError\n")
