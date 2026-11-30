"""Tests of examples/gitlab-job.yml, the job a project copies.

The three script lines run in one bash process under pipefail and errexit,
as GitLab Runner's bash shell runs a job script, with a curl stand-in.
"""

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
    assert len(items) == 3, items
    return items


def run_example(fakebin, tmp_path, downloaded: str, curl_status: int):
    """Runs the job's script with a curl stand-in that writes downloaded and exits with curl_status."""
    payload = tmp_path / "downloaded-bootstrap.sh"
    payload.write_text(downloaded)
    fakebin.add_curl(BOOTSTRAP_URL, payload, status=curl_status)
    fakebin.allow("bash", "mktemp")
    job = tmp_path / "job-script.sh"
    job.write_text("set -o pipefail\nset -o errexit\n" + "\n".join(script_lines()) + "\n")
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    return subprocess.run(
        [fakebin.real("bash"), str(job)],
        cwd=tmp_path,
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
