#!/usr/bin/env python3
"""Decide whether a push needs a model review: print REVIEW or SKIP.

Usage:
    decide_skip.py --reviewed <commit or empty> --diff-base <commit or empty>

--reviewed is the commit pr-agent last reviewed cleanly, as
reviewed_commit.py prints it, or empty when there is no usable record.
--diff-base is the merge request's diff base (CI_MERGE_REQUEST_DIFF_BASE_SHA),
or empty. The script runs from the root of the checkout, whose HEAD is the
pushed commit.

It reads two variables:

- REVIEW_SKIP_PATHS: patterns separated by whitespace. Empty or unset means
  no pattern, so every round is reviewed and git is not called.
- REVIEW_INSTRUCTIONS: the instruction file, read as preflight.sh reads it.
  Empty or unset means REVIEW.md, and one leading "./" is dropped.

Stdout is one word and a newline, SKIP or REVIEW. Stderr is one line,

    decide_skip.py: <verdict>: <reason>

and the exit status is always 0. A skip needs positive proof, so every doubt
prints REVIEW: no pattern, no usable base, a git call that fails, output of
git diff that cannot be read, a usage error, or an unexpected error (whose
line names the exception's class, never its text). A push that changed
nothing since the base is also REVIEW: pr-agent's own unchanged check ends
that round without a review, but only after the install and the one-token
key probe have run, since both come before pr-agent starts.

The base is the reviewed commit when it is a commit hash (7 to 64 lowercase
hex digits), a commit in the clone and an ancestor of HEAD, and the diff base
is a commit hash, a commit in the clone, an ancestor of HEAD and an ancestor
of the reviewed commit. Else it is the diff base when that is a commit hash,
a commit in the clone and an ancestor of HEAD. Else there is none. Either
base counts only as an ancestor of HEAD in the clone's own history: a
shallow clone can hold an old diff base behind its cut-off, and the merge
check below cannot see past the cut-off. An empty value, or one that is not
a commit hash, reaches no git call. So after a rewritten history, a retarget
(the reader then prints nothing) or a clone that lacks the reviewed commit,
the whole merge request diff decides, and without a usable diff base the
round is reviewed.

The check of the diff base against the reviewed commit is for a merge of
the target branch into the source branch, which moves the diff base past
the reviewed commit: on a merge request of the first adopting project,
GitLab gave the target branch's head as the diff base of the push that
carried such a merge (issue #1 of this repository; the design's section
7). Such a merge can keep the source's version of a file the target
changed: the delta since the reviewed commit then shows no code while the
merge request's diff does.

A merge commit between the chosen base and HEAD means the round is
reviewed, whichever base was chosen. This guard does not depend on what
GitLab reports as the diff base, although GitLab does move it after such a
merge and the pipeline sees the moved value (issue #1): git's own history
answers without either. The trial saw this guard review a round live (job
49507), and so did the round after the merge in issue #1. The guard runs
before the diff, and a rev-list call that fails means review as well.

The changed paths are those `git diff --no-renames --name-only -z
<base>..HEAD --` lists. With rename detection off a renamed file is listed
under its old and its new path, so a code file moved to a path that needs no
review is still reviewed. The round is skipped only when at least one path
changed, every changed path matches a pattern (fnmatch.fnmatchcase, where *
also matches /) and none is the instruction file, which always needs review.
The instruction path is compared after posixpath.normpath, so a spelling
preflight.sh accepts, such as docs/./rules.md, names the path git lists.

The script makes these git calls and no others:

    git cat-file -e <commit>^{commit}
    git merge-base --is-ancestor <commit> HEAD
    git merge-base --is-ancestor <diff base> <reviewed>
    git rev-list --min-parents=2 --max-count=1 <base>..HEAD --
    git diff --no-renames --name-only -z <base>..HEAD --

git's stderr is discarded, and a git that cannot be started counts as a
call that failed with status 127.

File names are decoded with os.fsdecode, the decoding Python applies to
REVIEW_INSTRUCTIONS from the environment (UTF-8 with surrogateescape in a
UTF-8 or C locale), so no name can fail to decode and the two compare in
one form. A name in the reason is shown as it is when it is plain, and
else in double quotes with backslash escapes, so the line stays one line
in a CI log.

Stdlib only. Importing the file runs nothing.
"""

import argparse
import fnmatch
import os
import posixpath
import re
import subprocess
import sys
from collections.abc import Callable, Sequence

# The arguments after "git" -> (exit status, stdout).
Git = Callable[[Sequence[str]], tuple[int, bytes]]

REVIEW = "REVIEW"
SKIP = "SKIP"
DEFAULT_INSTRUCTIONS = "REVIEW.md"
COMMIT_RE = re.compile(r"[0-9a-f]{7,64}")
# The status of a git call whose executable cannot be started, as a shell
# reports a command it cannot find.
GIT_NOT_STARTED = 127
FORCE_HINT = (
    "to force a review, set REVIEW_SKIP_PATHS to / (one slash) until a round is reviewed: "
    "run a new merge request pipeline, and if pr-agent's own unchanged check ends that round, "
    "delete the reviewer's hidden record note and run another"
)
_NAMED_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def needs_review(paths: Sequence[str], patterns: Sequence[str], instructions: str) -> bool:
    """Return False only when paths is not empty and every path matches a pattern and none is the instruction file."""
    return not paths or _first_reviewable(paths, patterns, posixpath.normpath(instructions)) is not None


def _first_reviewable(paths, patterns, instruction_path):
    """Return the first path that is the instruction file or matches no pattern, or None.

    instruction_path is the instruction path after posixpath.normpath.
    """
    for path in paths:
        if path == instruction_path or not any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns):
            return path
    return None


def pick_base(reviewed: str, diff_base: str, git: Git) -> str | None:
    """Return the commit to diff HEAD against, or None (module docstring)."""
    return _choose_base(reviewed, diff_base, git)[0]


def _choose_base(reviewed, diff_base, git):
    """Return (base, its description for the reason), or (None, why there is no base).

    The reviewed commit needs a usable diff base among its ancestors, so a
    usable reviewed commit without one gives no base at all.
    """
    why_not_reviewed = _unusable("reviewed commit", reviewed, git)
    why_not_diff_base = _unusable("diff base", diff_base, git)
    if why_not_diff_base is not None:
        if why_not_reviewed is None:
            return None, (f"{why_not_diff_base}; reviewed commit {reviewed} counts only with the diff base "
                          "among its ancestors")
        return None, f"{why_not_reviewed}; {why_not_diff_base}"
    if why_not_reviewed is None:
        status = git(["merge-base", "--is-ancestor", diff_base, reviewed])[0]
        if status == 0:
            return reviewed, f"the reviewed commit {reviewed}"
        if status == 1:
            why_not_reviewed = f"diff base {diff_base} is not an ancestor of reviewed commit {reviewed}"
        else:
            why_not_reviewed = (f"diff base {diff_base} could not be checked against reviewed commit "
                                f"{reviewed} (git exit {status})")
    return diff_base, f"the diff base {diff_base} ({why_not_reviewed})"


def _unusable(role, commit, git):
    """Return why commit cannot be the base, or None when it can.

    cat-file exits 128 for a commit the clone lacks (the ^{commit} peel
    fails) as for any other fatal error, so every failure of it reads as a
    missing commit, with the status; only a git that cannot be started is
    told apart. merge-base exits 1 for a commit that is no ancestor.
    """
    if not commit:
        return f"no {role}"
    if not COMMIT_RE.fullmatch(commit):
        return f"{role} {shown(commit)} is not a commit hash"
    status = git(["cat-file", "-e", f"{commit}^{{commit}}"])[0]
    if status == GIT_NOT_STARTED:
        return f"{role} {commit} could not be checked (git could not be started)"
    if status != 0:
        return f"{role} {commit} is not a commit in the clone (git exit {status})"
    status = git(["merge-base", "--is-ancestor", commit, "HEAD"])[0]
    if status == 1:
        return f"{role} {commit} is not an ancestor of HEAD"
    if status != 0:
        return f"{role} {commit} could not be checked against HEAD (git exit {status})"
    return None


def _merge_since(base, since, git):
    """Return why the history since base needs review, or None when it holds no merge commit.

    rev-list exits 0 and prints nothing when no commit between base and HEAD
    has two parents or more; anything it prints names one. Any other status
    is a check that failed.
    """
    status, output = git(["rev-list", "--min-parents=2", "--max-count=1", f"{base}..HEAD", "--"])
    if status == GIT_NOT_STARTED:
        return f"the history since {since} could not be checked for a merge commit (git could not be started)"
    if status != 0:
        return f"the history since {since} could not be checked for a merge commit (git exit {status})"
    if output:
        merge = os.fsdecode(output.removesuffix(b"\n"))
        return f"merge commit {shown(merge)} is in the history since {since}"
    return None


def changed_paths(base: str, git: Git) -> list[str] | None:
    """Return the paths changed between base and HEAD, or None when git fails or its output cannot be read.

    Each name in the output ends with a NUL, so output that does not end
    with one, or that holds an empty name, is not trusted.
    """
    status, output = git(["diff", "--no-renames", "--name-only", "-z", f"{base}..HEAD", "--"])
    if status != 0:
        return None
    if not output:
        return []
    names = output.split(b"\0")
    if names.pop() != b"" or b"" in names:
        return None
    return [os.fsdecode(name) for name in names]


def decide(reviewed: str, diff_base: str, patterns: Sequence[str], instructions: str, git: Git) -> tuple[str, str]:
    """Return (REVIEW or SKIP, the reason for the stderr line)."""
    if not patterns:
        return REVIEW, "REVIEW_SKIP_PATHS is empty"
    base, since = _choose_base(reviewed, diff_base, git)
    if base is None:
        return REVIEW, f"no usable diff base: {since}"
    why = _merge_since(base, since, git)
    if why is not None:
        return REVIEW, why
    paths = changed_paths(base, git)
    if paths is None:
        return REVIEW, f"the paths changed since {since} cannot be read from git diff"
    if not paths:
        return REVIEW, f"nothing changed since {since}; pr-agent's own unchanged check decides"
    instruction_path = posixpath.normpath(instructions)
    path = _first_reviewable(paths, patterns, instruction_path)
    if path is None:
        listed = ", ".join(shown(name) for name in paths)
        return SKIP, f"only paths matching REVIEW_SKIP_PATHS changed since {since}: {listed}; {FORCE_HINT}"
    if path == instruction_path:
        return REVIEW, f"the instruction file {shown(path)} changed since {since}"
    return REVIEW, f"{shown(path)} changed since {since} and matches no REVIEW_SKIP_PATHS pattern"


def shown(text):
    """Return text as it is when it is plain, else in double quotes with backslash escapes.

    Plain is printable, no whitespace and none of the characters double
    quote, backslash and comma, so a list joined with ", " stays readable.
    """
    if text and all(ch.isprintable() and not ch.isspace() and ch not in '"\\,' for ch in text):
        return text
    return '"' + "".join("\\" + ch if ch in '"\\' else _escaped(ch) for ch in text) + '"'


def _escaped(ch):
    """Return ch when it is printable, else a backslash escape of it.

    A byte that did not decode (a surrogate from surrogateescape) is shown
    as \\xNN, and a code point from U+0080 on as \\uNNNN or \\UNNNNNNNN, so the
    two cannot be confused.
    """
    if ch.isprintable():
        return ch
    if ch in _NAMED_ESCAPES:
        return _NAMED_ESCAPES[ch]
    code = ord(ch)
    if 0xDC80 <= code <= 0xDCFF:
        return f"\\x{code - 0xDC00:02x}"
    if code < 0x80:
        return f"\\x{code:02x}"
    if code < 0x10000:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def _one_line(text):
    """Return text with every character that is not printable escaped."""
    return "".join(_escaped(ch) for ch in text)


def run_git(arguments: Sequence[str]) -> tuple[int, bytes]:
    """Run git with arguments; return (exit status, stdout), discarding its stderr."""
    try:
        completed = subprocess.run(
            ["git", *arguments],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
        )
    except OSError:
        return GIT_NOT_STARTED, b""
    return completed.returncode, completed.stdout


def read_instructions(environ) -> str:
    """Return the instruction path as preflight.sh reads it: REVIEW.md when empty or unset, one leading ./ dropped."""
    return (environ.get("REVIEW_INSTRUCTIONS") or DEFAULT_INSTRUCTIONS).removeprefix("./")


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    """An argument parser that raises on a usage error instead of printing the usage and exiting 2."""

    def error(self, message):
        raise _UsageError(message)


def _verdict(argv, environ):
    parser = _Parser(prog="decide_skip.py", add_help=False, allow_abbrev=False)
    parser.add_argument("--reviewed", required=True)
    parser.add_argument("--diff-base", required=True)
    try:
        arguments = parser.parse_args(argv)
    except _UsageError as error:
        return REVIEW, f"usage error: {error}"
    patterns = environ.get("REVIEW_SKIP_PATHS", "").split()
    return decide(arguments.reviewed, arguments.diff_base, patterns, read_instructions(environ), run_git)


def main():
    try:
        verdict, reason = _verdict(sys.argv[1:], os.environ)
    except Exception as error:
        verdict, reason = REVIEW, f"unexpected error: {type(error).__name__}"
    print(verdict)
    print(f"decide_skip.py: {verdict}: {_one_line(reason)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
