#!/usr/bin/env python3
"""Choose the reviewer key of one round: print the name of its variable.

Usage:
    choose_key.py

The chain is three keys, each of a separate Anthropic organization, since a
budget stop binds an organization or a workspace, never one key:

    primary     ANTHROPIC_API_KEY
    secondary   ANTHROPIC_API_KEY2
    tertiary    ANTHROPIC_API_KEY3

Each key is probed by probe_key.py, the file beside this one, started as
`<this interpreter> -I probe_key.py <VARIABLE_NAME>`, so the key travels by
the name of its variable in the inherited environment, never on a command
line. The primary key is always probed and stays the round's key unless its
class starts with "exhausted ", so a rejected key is noticed rather than
masked; no overflow key is then probed. After an exhausted primary key, each
overflow key in order is:

- "not configured" when its variable is unset or empty, never probed and
  passed over;
- chosen when its class is usable or starts with "inconclusive ", which ends
  the walk: the key before it is exhausted for certain while this one may
  work, and probing on during an outage would spend a further
  organization's budget on a guess;
- passed over otherwise (exhausted or rejected).

Stdout is exactly one line, the variable name of the chosen key. When no key
is usable it is ANTHROPIC_API_KEY all the same, so the reviewer runs on the
primary key and reports the failure itself. The exit status is always 0.

Stderr carries, in this order, each line the probes wrote on their stderr
(the one fixed line of a retry), relayed once the probe returned as

    choose_key.py: probe of <VARIABLE_NAME>: <line>

after the lines of a probe stopped at its time limit the stop line (below),
and one selection line, which names the role, the first 12 hex digits of the
sha256 of the chosen key (computed over the variable's bytes, as
preflight.sh computes its fingerprints, so the two lines compare), and the
role and class of every key the walk reached, on one line:

    choose_key.py: reviewer key: secondary (sha256 <12 hex>...)
        primary exhausted (credits limit), secondary usable

When no key is usable, the line names no fingerprint and every class:

    choose_key.py: reviewer key: none primary <class>, secondary <class>,
        tertiary <class>; running on the primary key so the reviewer
        reports the failure itself

A probe's class is taken only when the probe exits 0 and its stdout is
exactly one ASCII line that CLASS_RE matches whole, followed by one newline;
anything else is PROBE_FAILED, an inconclusive class. So the selection line
holds only the class grammar's fixed words, never provider text or a key.

A probe still running after PROBE_TIME_LIMIT_SECONDS is killed and its
class is PROBE_FAILED. What it wrote on stderr so far is relayed as above,
then one line names the variable and the limit, never a key:

    choose_key.py: probe of <VARIABLE_NAME> stopped at its time limit of 60 s

The probe bounds each socket operation, not its whole run, so without this
limit a peer that sends a byte now and then could hold the key choice until
the job's own timeout, and the merge request would get no failure notice.

An unexpected error, a missing probe_key.py included, prints
ANTHROPIC_API_KEY and one stderr line naming the error's class, never its
text, and exits 0. Arguments are ignored.

Stdlib only. Importing the file runs nothing.
"""

import hashlib
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

ROLES = ("primary", "secondary", "tertiary")
VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY2", "ANTHROPIC_API_KEY3")
PROBE_FAILED = "inconclusive probe failed"
NOT_CONFIGURED = "not configured"
NOT_PROBED = "not probed"
PROBE_FILE = "probe_key.py"
# The longest one probe may run: two attempts of probe_key.py's 20-second
# socket timeout, its 5-second pause before the retry, and margin.
PROBE_TIME_LIMIT_SECONDS = 60
# The class lines probe_key.py prints (its module docstring): usable;
# rejected; exhausted with the scope organization, workspace or tier and an
# optional resume instant, or with credits or billing, which never state
# one; inconclusive with one of the probe's fixed reasons. It is the class
# grammar of the shell script this job was carried over from, without the
# "refused override" class the probe no longer has. Matched with fullmatch on
# the line without its newline.
CLASS_RE = re.compile(
    r"^(usable|rejected|exhausted (organization|workspace|tier)( [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00Z)?"
    r"|exhausted (credits|billing)|inconclusive (key unset|redirect refused|timeout|network error"
    r"|model missing|probe error|http [1-9][0-9]{2}))$"
)
# An environment variable name as probe_key.py's VARIABLE_NAME_RE accepts it.
VARIABLE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class Choice:
    index: int | None          # None: no usable key
    classes: tuple[str, ...]   # one per role: a class line, NOT_CONFIGURED or NOT_PROBED


def run_probe(variable: str, probe_path: Path, *, time_limit_seconds: float = PROBE_TIME_LIMIT_SECONDS) -> str:
    """Return the class of the key the variable holds, as probe_path prints it, or PROBE_FAILED.

    Raises FileNotFoundError when probe_path is not a regular file, a
    deployment defect rather than a probe outcome. An argument that is not a
    variable name is refused before the probe runs: one fixed line on
    stderr that does not print it, since a mistaken call may pass the key
    itself, and PROBE_FAILED. The probe's stderr is captured and each of its
    lines relayed once the probe returned (module docstring); its stdout
    never reaches this process's. A probe still running after
    time_limit_seconds is killed, its stderr so far relayed, one line names
    the stop, and the class is PROBE_FAILED (module docstring).
    """
    if not probe_path.is_file():
        raise FileNotFoundError(f"the reviewer key probe is not a regular file: {probe_path}")
    if not VARIABLE_NAME_RE.fullmatch(variable):
        print(
            "choose_key.py: refusing to probe a reviewer key: the argument is not an environment variable name "
            "(not printed, since a mistaken call may pass the key itself)",
            file=sys.stderr,
        )
        return PROBE_FAILED
    try:
        # On expiry subprocess.run kills the probe and waits for it before it raises.
        completed = subprocess.run(
            [sys.executable, "-I", str(probe_path), variable],
            stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=time_limit_seconds,
        )
    except subprocess.TimeoutExpired as expired:
        _relay(variable, expired.stderr or b"")
        print(f"choose_key.py: probe of {variable} stopped at its time limit of {time_limit_seconds:g} s",
              file=sys.stderr)
        return PROBE_FAILED
    _relay(variable, completed.stderr)
    if completed.returncode != 0:
        return PROBE_FAILED
    try:
        text = completed.stdout.decode("ascii")
    except UnicodeDecodeError:
        return PROBE_FAILED
    line, newline, rest = text.partition("\n")
    if newline != "\n" or rest or not CLASS_RE.fullmatch(line):
        return PROBE_FAILED
    return line


def _relay(variable: str, stderr: bytes) -> None:
    """Write each line of a probe's stderr on this process's stderr, prefixed with the variable name."""
    lines = stderr.decode("utf-8", errors="backslashreplace").split("\n")
    if lines[-1] == "":
        lines.pop()
    for line in lines:
        print(f"choose_key.py: probe of {variable}: {line}", file=sys.stderr)


def choose(probe: Callable[[str], str], environ: Mapping[str, str]) -> Choice:
    """Walk the chain with probe (a variable name -> its class) and return the choice (module docstring)."""
    classes = [probe(VARIABLES[0])] + [NOT_PROBED] * (len(VARIABLES) - 1)
    if not classes[0].startswith("exhausted "):
        return Choice(0, tuple(classes))
    for index in range(1, len(VARIABLES)):
        variable = VARIABLES[index]
        if not environ.get(variable):
            classes[index] = NOT_CONFIGURED
            continue
        classes[index] = probe(variable)
        if classes[index] == "usable" or classes[index].startswith("inconclusive "):
            return Choice(index, tuple(classes))
    return Choice(None, tuple(classes))


def format_class(key_class: str) -> str:
    """Return the class as the selection line shows it.

    An exhausted class reads "exhausted (<scope> limit)", or "exhausted
    (<scope> limit, until <instant>)" when the probe stated a resume
    instant; an inconclusive class "inconclusive (<reason>)"; any other
    (usable, rejected, NOT_CONFIGURED, NOT_PROBED) as it is.
    """
    if key_class.startswith("exhausted "):
        scope, space, instant = key_class.removeprefix("exhausted ").partition(" ")
        if space:
            return f"exhausted ({scope} limit, until {instant})"
        return f"exhausted ({scope} limit)"
    if key_class.startswith("inconclusive "):
        return f"inconclusive ({key_class.removeprefix('inconclusive ')})"
    return key_class


def selection_line(choice: Choice, environ: Mapping[str, str]) -> str:
    """Return the selection line of the choice (module docstring), without its newline."""
    if choice.index is None:
        return (f"choose_key.py: reviewer key: none {_reached(choice.classes, len(ROLES) - 1)}; "
                "running on the primary key so the reviewer reports the failure itself")
    value = environ.get(VARIABLES[choice.index], "")
    # os.fsencode recovers the bytes the environment held, as sha256sum reads them.
    fingerprint = hashlib.sha256(os.fsencode(value)).hexdigest()[:12]
    return (f"choose_key.py: reviewer key: {ROLES[choice.index]} (sha256 {fingerprint}...) "
            f"{_reached(choice.classes, choice.index)}")


def _reached(classes, last):
    """Return "primary <class>, secondary <class>, ..." for the roles from the primary through index last."""
    return ", ".join(f"{ROLES[index]} {format_class(classes[index])}" for index in range(last + 1))


def main():
    variable = VARIABLES[0]
    try:
        probe_path = Path(__file__).resolve().parent / PROBE_FILE
        choice = choose(lambda name: run_probe(name, probe_path), os.environ)
        line = selection_line(choice, os.environ)
        if choice.index is not None:
            variable = VARIABLES[choice.index]
    except Exception as error:
        # The class only: an exception's text could quote a path or a value.
        variable = VARIABLES[0]
        line = f"choose_key.py: unexpected error: {type(error).__name__}; running on the primary key"
    print(line, file=sys.stderr)
    print(variable)
    return 0


if __name__ == "__main__":
    sys.exit(main())
