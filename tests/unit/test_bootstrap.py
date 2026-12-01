"""Tests of bootstrap.sh, the one file a project's CI job downloads and runs."""

import io
import random
import subprocess
import tarfile
import zlib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BOOTSTRAP = REPO / "bootstrap.sh"

GOOD_REF = "e739ec9d9eaf6348ff6bd2433d00cc7d6a3e3135"
REFUSED = ["", "main", "v1.0.0", "e739ec9", "E739EC9D9EAF6348FF6BD2433D00CC7D6A3E3135",
           "e739ec9d9eaf6348ff6bd2433d00cc7d6a3e313g", GOOD_REF + "0"]
ARCHIVE_URL = f"https://codeload.github.com/akalongman/pr-agent-ci/tar.gz/{GOOD_REF}"
PYTHON_CHECK = "import sys, venv, ensurepip; sys.exit(sys.version_info < (3, 12))"

# The tools bootstrap.sh checks for before it downloads anything.
REQUIRED = ["curl", "tar", "gzip", "git", "mktemp", "sha256sum", "python3"]
# The ones replaced by stand-ins; the others are allowed as the real tool.
STANDINS = ["curl", "git", "python3"]
# Real tools bootstrap.sh uses without checking, beside the required ones.
UNCHECKED = ["bash", "mkdir", "rm"]

# What the stand-in run.sh of an archive prints, so a test sees whether it ran.
RAN = "run.sh ran"


def add_member(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    member = tarfile.TarInfo(name)
    member.size = len(data)
    member.mode = 0o644
    archive.addfile(member, io.BytesIO(data))


def make_archive(path: Path, files: dict[str, str], padding: int = 0) -> Path:
    """Writes a tar.gz shaped like GitHub's: the files under one top directory.

    The top directory's name differs from GitHub's, since bootstrap.sh must
    not rely on it. padding appends that many incompressible bytes in a last
    member, so a cut through the middle of the archive falls after the files.
    """
    with tarfile.open(path, "w:gz") as archive:
        top = tarfile.TarInfo("any-top-directory")
        top.type = tarfile.DIRTYPE
        top.mode = 0o755
        archive.addfile(top)
        for name, text in files.items():
            add_member(archive, f"any-top-directory/{name}", text.encode())
        if padding:
            add_member(archive, "any-top-directory/padding", random.Random(0).randbytes(padding))
    return path


def cut_off(archive: Path) -> Path:
    """Writes the first half of archive beside it, as a transfer cut off midway."""
    half = archive.read_bytes()[: archive.stat().st_size // 2]
    # The cut must fall after run.sh (top directory and run.sh headers, run.sh
    # data, padding header: four 512-byte blocks), so that tar has unpacked a
    # complete run.sh when it fails, and a bootstrap that ignored the failure
    # would run it.
    assert len(zlib.decompressobj(wbits=31).decompress(half)) > 4 * 512
    path = archive.with_name("cut-off.tar.gz")
    path.write_bytes(half)
    return path


def add_python3(fakebin, status: int) -> None:
    """A python3 stand-in that answers bootstrap.sh's version check with status."""
    fakebin.add("python3", f"""\
if [ "$#" -eq 3 ] && [ "$1" = -I ] && [ "$2" = -c ] && [ "$3" = '{PYTHON_CHECK}' ]; then
    exit {status}
fi
""")


def run_bootstrap(fakebin, env, archive=None, *, bash_options=(), without=(), tmpdir=None):
    """Runs bash bootstrap.sh in a clean environment, PATH being fakebin.search_path().

    archive maps file names to texts of an archive the curl stand-in serves
    for ARCHIVE_URL. Stand-ins the test added already are kept; the others
    are added (python3 passes the version check, git expects no call). without
    names required tools left off PATH entirely. TMPDIR is tmpdir, by default
    a fresh directory.
    """
    if "curl" not in fakebin and "curl" not in without:
        payload = None
        if archive is not None:
            payload = make_archive(fakebin.root / "archive.tar.gz", archive)
        fakebin.add_curl(ARCHIVE_URL, payload)
    if "python3" not in fakebin and "python3" not in without:
        add_python3(fakebin, status=0)
    if "git" not in fakebin and "git" not in without:
        fakebin.add("git")
    fakebin.allow(*[tool for tool in REQUIRED + UNCHECKED if tool not in STANDINS and tool not in without])
    if tmpdir is None:
        tmpdir = fakebin.root / "tmp"
        tmpdir.mkdir()
    project = fakebin.root / "project"
    project.mkdir()
    full_env = {"PATH": fakebin.search_path(), "TMPDIR": str(tmpdir), **env}
    return subprocess.run(
        [fakebin.real("bash"), *bash_options, str(BOOTSTRAP)],
        cwd=project, env=full_env, capture_output=True, text=True, timeout=60,
    )


def error_lines(result) -> list[str]:
    return [line for line in result.stderr.splitlines() if line.startswith("bootstrap.sh: ERROR")]


def download_path(fakebin) -> Path:
    [call] = fakebin.calls("curl")
    argv = call["argv"]
    return Path(argv[argv.index("-o") + 1])


@pytest.mark.parametrize("ref", REFUSED + [GOOD_REF + "\n"])
def test_refuses_a_ref_that_is_not_a_40_character_lowercase_hash(ref, fakebin):
    result = run_bootstrap(fakebin, env={"REVIEWER_REF": ref})
    assert result.returncode == 1
    assert "REVIEWER_REF must be a 40-character commit hash" in result.stderr
    assert fakebin.calls("curl") == []
    assert fakebin.calls("python3") == []


def test_refuses_an_unset_ref(fakebin):
    result = run_bootstrap(fakebin, env={})
    assert result.returncode == 1
    assert "REVIEWER_REF must be a 40-character commit hash" in result.stderr
    assert fakebin.calls("curl") == []


@pytest.mark.parametrize("how", ["bash -x", "SHELLOPTS=xtrace"])
def test_refuses_xtrace(how, fakebin):
    env = {"REVIEWER_REF": GOOD_REF}
    options = []
    if how == "bash -x":
        options = ["-x"]
    else:
        env["SHELLOPTS"] = "xtrace"
    result = run_bootstrap(fakebin, env=env, archive={"run.sh": f"echo '{RAN}'"}, bash_options=options)
    assert result.returncode == 1
    [line] = error_lines(result)
    assert "xtrace" in line
    assert fakebin.calls("curl") == []
    assert RAN not in result.stdout


def test_downloads_the_archive_of_exactly_that_commit(fakebin):
    result = run_bootstrap(fakebin, env={"REVIEWER_REF": GOOD_REF}, archive={"run.sh": "exit 0"})
    assert result.returncode == 0, result.stderr
    [call] = fakebin.calls("curl")
    assert call["argv"][-1] == f"https://codeload.github.com/akalongman/pr-agent-ci/tar.gz/{GOOD_REF}"
    assert [call["argv"] for call in fakebin.calls("python3")] == [["-I", "-c", PYTHON_CHECK]]
    assert fakebin.calls("git") == []


def test_bounds_the_archive_download_in_time(fakebin):
    # A stalled transfer fails the job instead of holding it until GitLab's timeout.
    result = run_bootstrap(fakebin, env={"REVIEWER_REF": GOOD_REF}, archive={"run.sh": "exit 0"})
    assert result.returncode == 0, result.stderr
    [call] = fakebin.calls("curl")
    pairs = list(zip(call["argv"], call["argv"][1:]))
    assert ("--connect-timeout", "30") in pairs, call["argv"]
    assert ("--max-time", "300") in pairs, call["argv"]


def test_runs_run_sh_from_the_unpacked_commit_and_returns_its_status(fakebin):
    result = run_bootstrap(fakebin, env={"REVIEWER_REF": GOOD_REF},
                           archive={"run.sh": 'test -f "$PR_AGENT_CI_HOME/run.sh" && exit 37'})
    assert result.returncode == 37, result.stderr


@pytest.mark.parametrize("failure", ["curl exits 22", "archive is cut off", "run.sh exits 1", "success"])
def test_leaves_no_directory_behind(failure, fakebin, tmp_path):
    tmpdir = tmp_path / "tmpdir-for-this-check"
    tmpdir.mkdir()
    run_sh_status = 1 if failure == "run.sh exits 1" else 0
    archive = make_archive(tmp_path / "archive.tar.gz",
                           {"run.sh": f"echo '{RAN}'; exit {run_sh_status}"}, padding=64 * 1024)
    if failure == "curl exits 22":
        fakebin.add_curl(ARCHIVE_URL, archive, status=22)
    elif failure == "archive is cut off":
        # curl did not notice the cut and exits 0; tar must catch it.
        fakebin.add_curl(ARCHIVE_URL, cut_off(archive))
    else:
        fakebin.add_curl(ARCHIVE_URL, archive)

    result = run_bootstrap(fakebin, env={"REVIEWER_REF": GOOD_REF}, tmpdir=tmpdir)

    if failure == "success":
        assert result.returncode == 0, result.stderr
    elif failure == "run.sh exits 1":
        assert result.returncode == 1, result.stderr
    else:
        assert result.returncode != 0
    assert (RAN in result.stdout) == (failure in ("run.sh exits 1", "success"))
    # The private directory was made under TMPDIR, so its absence there counts.
    assert download_path(fakebin).is_relative_to(tmpdir)
    assert list(tmpdir.iterdir()) == []


def test_a_failed_download_fails_the_job_and_runs_nothing(fakebin, tmp_path):
    # The stand-in writes the complete archive and still exits 22, so a
    # bootstrap that ignored curl's status would run run.sh.
    archive = make_archive(tmp_path / "archive.tar.gz", {"run.sh": f"echo '{RAN}'"})
    fakebin.add_curl(ARCHIVE_URL, archive, status=22)
    result = run_bootstrap(fakebin, env={"REVIEWER_REF": GOOD_REF})
    assert result.returncode != 0
    assert RAN not in result.stdout


@pytest.mark.parametrize("tool", REQUIRED)
def test_names_a_missing_tool(tool, fakebin):
    result = run_bootstrap(fakebin, env={"REVIEWER_REF": GOOD_REF}, archive={"run.sh": f"echo '{RAN}'"},
                           without=[tool])
    assert result.returncode == 1
    assert error_lines(result) == [f"bootstrap.sh: ERROR missing from PATH: {tool}"]
    if "curl" in fakebin:
        assert fakebin.calls("curl") == []
    if "python3" in fakebin:
        assert fakebin.calls("python3") == []


def test_refuses_a_python_older_than_3_12_or_without_venv(fakebin):
    add_python3(fakebin, status=1)
    result = run_bootstrap(fakebin, env={"REVIEWER_REF": GOOD_REF}, archive={"run.sh": f"echo '{RAN}'"})
    assert result.returncode == 1
    [line] = error_lines(result)
    assert "Python 3.12" in line
    assert "venv" in line
    assert [call["argv"] for call in fakebin.calls("python3")] == [["-I", "-c", PYTHON_CHECK]]
    assert fakebin.calls("curl") == []
