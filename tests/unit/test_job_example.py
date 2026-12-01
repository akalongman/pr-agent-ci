"""Tests of examples/gitlab-job.yml, the job a project copies.

The two script lines run in one bash process under pipefail and errexit,
as GitLab Runner's bash shell runs a job script, with a curl stand-in that
prints the downloaded script on stdout, as curl does without an output file.
"""

import shlex
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples" / "gitlab-job.yml"

REF = "e739ec9d9eaf6348ff6bd2433d00cc7d6a3e3135"
BOOTSTRAP_URL = f"https://raw.githubusercontent.com/akalongman/pr-agent-ci/{REF}/bootstrap.sh"

# YAML gives a plain scalar's text as written; these start or contain the
# characters after which the text written is no longer the value.
_NOT_PLAIN_STARTS = "'\"|>&*!%@`{[#"
_NOT_PLAIN_INSIDE = (": ", " #")

# curl's long options that write the transfer to a file or choose where such
# a file goes, by their full names: curl 8.18 refuses an abbreviated long
# option (--outp is unknown).
_FILE_OPTIONS = {"--output", "--output-dir", "--remote-name", "--remote-name-all"}


def script_lines() -> list[str]:
    """The items of the job's script list, as the runner receives them."""
    lines = EXAMPLE.read_text().splitlines()
    starts = [index for index, line in enumerate(lines) if line.strip() == "script:"]
    assert len(starts) == 1, "the example must hold exactly one script list"
    indent = len(lines[starts[0]]) - len(lines[starts[0]].lstrip())
    items = []
    for line in lines[starts[0] + 1 :]:
        text = line.strip()
        if not text:
            continue
        if len(line) - len(line.lstrip()) <= indent:
            break
        assert text.startswith("- "), f"not a list item: {line!r}"
        item = text[2:]
        assert item[0] not in _NOT_PLAIN_STARTS, f"not a plain scalar: {item!r}"
        assert not any(mark in item for mark in _NOT_PLAIN_INSIDE), f"not a plain scalar: {item!r}"
        items.append(item)
    assert len(items) == 2, items
    return items


def writes_a_file(arg: str) -> bool:
    """Whether a curl argument is one of the forms that make curl write a file.

    Those are -o and -O, alone or in a cluster of short options such as
    -fsSLo, and the long options in _FILE_OPTIONS, alone or as --name=value.
    """
    if arg.startswith("--"):
        return arg.split("=", 1)[0] in _FILE_OPTIONS
    return arg.startswith("-") and any(letter in arg[1:] for letter in "oO")


def job_directories(tmp_path) -> tuple[Path, Path]:
    """The job's working directory and its TMPDIR, empty unless the job writes a file."""
    return tmp_path / "work", tmp_path / "tmp"


def run_example(fakebin, tmp_path, downloaded: str, curl_status: int):
    """Runs the job's script with a curl stand-in that prints downloaded and exits with curl_status.

    The stand-in answers only a call whose last argument is the pinned
    bootstrap address. Each run replaces its answer, so a test may run the
    job more than once. The job script and the answer stay outside the
    job's directories.
    """
    answer = tmp_path / "curl-answer.sh"
    answer.write_text(f"printf '%s' {shlex.quote(downloaded)}\nexit {curl_status}\n")
    if "curl" not in fakebin:
        fakebin.add("curl", (
            f'if [ "$#" -ge 1 ] && [ "${{!#}}" = {shlex.quote(BOOTSTRAP_URL)} ]; then\n'
            f"    . {shlex.quote(str(answer))}\n"
            "fi\n"
        ))
        fakebin.allow("bash")
    job = tmp_path / "job-script.sh"
    job.write_text("set -o pipefail\nset -o errexit\n" + "\n".join(script_lines()) + "\n")
    workdir, tmpdir = job_directories(tmp_path)
    workdir.mkdir(exist_ok=True)
    tmpdir.mkdir(exist_ok=True)
    return subprocess.run(
        [fakebin.real("bash"), str(job)],
        cwd=workdir,
        env={"PATH": fakebin.search_path(), "TMPDIR": str(tmpdir), "REVIEWER_REF": REF},
        capture_output=True, text=True, timeout=60,
    )


def test_the_example_runs_the_downloaded_script(fakebin, tmp_path):
    result = run_example(fakebin, tmp_path, "echo ran\n", curl_status=0)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "ran\n"


def test_the_example_runs_nothing_when_the_download_fails(fakebin, tmp_path):
    # The first half of "echo ran\necho the rest\n", then curl reports the
    # cut (18, a partial file). Run anyway, the half would print "ran".
    result = run_example(fakebin, tmp_path, "echo ran\n", curl_status=18)
    assert result.returncode != 0
    assert "ran" not in result.stdout


def test_the_example_asks_for_the_pinned_bootstrap(fakebin, tmp_path):
    run_example(fakebin, tmp_path, "true\n", curl_status=0)
    [call] = fakebin.calls("curl")
    assert call["argv"][-1].endswith(f"/{REF}/bootstrap.sh")
    assert call["argv"][-1] == BOOTSTRAP_URL


def test_the_example_leaves_no_file_behind(fakebin, tmp_path):
    # A shell runner keeps what a job writes: mktemp writes in TMPDIR, curl -O
    # and a redirection in the working directory.
    workdir, tmpdir = job_directories(tmp_path)
    good = run_example(fakebin, tmp_path, "echo ran\n", curl_status=0)
    assert good.returncode == 0, good.stderr
    assert list(workdir.iterdir()) == []
    assert list(tmpdir.iterdir()) == []
    failed = run_example(fakebin, tmp_path, "echo ran\n", curl_status=18)
    assert failed.returncode != 0
    assert list(workdir.iterdir()) == []
    assert list(tmpdir.iterdir()) == []


def test_the_example_calls_curl_with_exactly_these_flags(fakebin, tmp_path):
    # The stand-in answers whatever flags come before the address, so only
    # this pin keeps -f: without it curl exits 0 on an HTTP error and prints
    # the error page, which bash -c would then run as the script. -sS hides
    # the progress meter but still prints an error, and -L follows a redirect.
    run_example(fakebin, tmp_path, "true\n", curl_status=0)
    [call] = fakebin.calls("curl")
    assert call["argv"] == ["-fsSL", BOOTSTRAP_URL]


def test_the_example_writes_no_file_argument(fakebin, tmp_path):
    run_example(fakebin, tmp_path, "true\n", curl_status=0)
    [call] = fakebin.calls("curl")
    assert [arg for arg in call["argv"] if writes_a_file(arg)] == []
