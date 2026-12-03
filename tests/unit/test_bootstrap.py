"""Tests of bootstrap.sh, the one file a project's CI job downloads and runs."""

import io
import os
import random
import shlex
import signal
import subprocess
import tarfile
import time
import zlib
from collections.abc import Callable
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
UNCHECKED = ["bash", "mkdir", "rm", "sleep"]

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


def prepare_bootstrap(fakebin, env, archive=None, *, without=(), tmpdir=None):
    """Sets up a run of bootstrap.sh and returns its environment and its working directory.

    The environment is clean, PATH being fakebin.search_path(). archive maps
    file names to texts of an archive the curl stand-in serves for
    ARCHIVE_URL. Stand-ins the test added already are kept; the others are
    added (python3 passes the version check, git expects no call). without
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
    return {"PATH": fakebin.search_path(), "TMPDIR": str(tmpdir), **env}, project


def run_bootstrap(fakebin, env, archive=None, *, bash_options=(), without=(), tmpdir=None):
    """Runs bash bootstrap.sh as prepare_bootstrap sets it up and returns the finished process."""
    full_env, project = prepare_bootstrap(fakebin, env, archive, without=without, tmpdir=tmpdir)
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


# A cancel on a runner installed with --user: the runner signals the process
# group it started, which holds only su, and su kills its child alone, the
# job's shell, which leads the group bootstrap.sh runs in. bootstrap.sh's
# watchdog must then stop the rest of that group.
#
# The watchdog checks every 2 seconds, a literal in bootstrap.sh; a test
# allows three of its periods.
POLL_SECONDS = 2
CANCEL_SECONDS = 3 * POLL_SECONDS
# How long a test waits for bootstrap.sh to reach a step. Long, so a slow
# machine cannot fail a test; a bootstrap.sh that stopped early is caught at
# once by its leader's exit.
START_SECONDS = 60
# How long a check that no signal came waits after the watchdog ended, for a
# signal it had sent to be acted on.
SETTLE_SECONDS = 0.5
# How long a healthy round's run.sh runs on after it started: two poll
# periods and a second more. The watchdog started before run.sh did, so by
# then it has found the live leader at least once, and typically twice: the
# second check, about 4 seconds into its life, falls outside that time only
# when the machine delays the watchdog by more than about a second.
HEALTHY_SECONDS = 2 * POLL_SECONDS + 1

# The group leader, a stand-in for the job's shell. It runs bootstrap.sh as a
# child and waits for it: the command after it keeps bash from replacing
# itself with bootstrap.sh. LEADER_HOLD stays alive after bootstrap.sh ends.
# LEADER_TERM_IGNORED starts bootstrap.sh with SIGTERM ignored, which a child
# inherits.
LEADER = 'bash "$1"; status=$?; exit "$status"'
LEADER_HOLD = 'bash "$1"; sleep 600'
LEADER_TERM_IGNORED = 'trap "" TERM; ' + LEADER


def proc_stat(pid: int) -> dict | None:
    """State, parent, process group and start time of pid, from /proc/<pid>/stat, or None when it has none.

    The fields are counted after the last ")", since the command name before
    it is in parentheses and may hold spaces and parentheses itself.
    """
    try:
        text = Path(f"/proc/{pid}/stat").read_text(errors="replace")
    except OSError:
        return None
    fields = text[text.rindex(")") + 1:].split()
    return {"state": fields[0], "ppid": int(fields[1]), "pgrp": int(fields[2]), "start": int(fields[19])}


def start_time(pid: int, name: str) -> int:
    """proc_stat's start time of pid; fails, naming the process as name, when it has no /proc entry."""
    stat = proc_stat(pid)
    if stat is None:
        pytest.fail(f"the {name} {pid} has ended: /proc/{pid}/stat cannot be read for its start time")
    return stat["start"]


def group_members(pgid: int) -> dict[int, dict]:
    """Every process of the process group pgid, zombies included: pid to proc_stat's fields and argv."""
    members = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        stat = proc_stat(int(entry.name))
        if stat is None or stat["pgrp"] != pgid:
            continue
        try:
            argv = [arg.decode(errors="replace") for arg in (entry / "cmdline").read_bytes().split(b"\0")[:-1]]
        except OSError:
            argv = []
        members[int(entry.name)] = {**stat, "argv": argv}
    return members


def runs_bootstrap(member: dict) -> bool:
    """True for bootstrap.sh's shell and its forks, the watchdog among them, which share its argv."""
    return member["argv"][1:] == [str(BOOTSTRAP)]


def recorded(record: Path) -> list[str]:
    """The lines a stand-in run.sh wrote to record so far."""
    try:
        return record.read_text().splitlines()
    except FileNotFoundError:
        return []


def wait_for(condition, deadline: float, failure: str | Callable[[], str]) -> None:
    """Polls condition until it holds; fails with failure (a text, or a callable giving one) after deadline.

    deadline is a time.monotonic() value.
    """
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(failure() if callable(failure) else failure)
        time.sleep(0.05)


def long_run_sh(record: Path) -> str:
    """A run.sh that writes "started" to record, and "TERM" when SIGTERM comes; otherwise it runs a minute."""
    return f"""\
record={shlex.quote(str(record))}
trap 'echo TERM >>"$record"; exit 143' TERM
echo started >>"$record"
sleep 60 &
wait $!
"""


def start_leader(fakebin, tmp_path: Path, run_sh: str, *, leader: str = LEADER):
    """Starts the group leader in a session of its own; it runs bootstrap.sh, whose archive's run.sh is run_sh.

    leader is the leader's bash script, LEADER or one of its variants.
    Returns the leader's Popen, the TMPDIR bootstrap.sh makes its private
    directory in, and the file holding its stderr. Its output goes to files,
    not pipes, which a process left behind would hold open.
    """
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    env, project = prepare_bootstrap(fakebin, {"REVIEWER_REF": GOOD_REF}, {"run.sh": run_sh}, tmpdir=tmpdir)
    stdout, stderr = tmp_path / "stdout", tmp_path / "stderr"
    with stdout.open("wb") as out, stderr.open("wb") as err:
        process = subprocess.Popen(
            [fakebin.real("bash"), "-c", leader, "leader", str(BOOTSTRAP)],
            cwd=project, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True,
        )
    return process, tmpdir, stderr


def end_group(leader) -> None:
    """Kills (SIGKILL) what is left of the leader's process group and reaps the leader.

    The other members were orphaned when their parent died, and the process
    that adopted them reaps them; the test fails when one is still there
    START_SECONDS later.
    """
    if group_members(leader.pid):
        try:
            os.killpg(leader.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    leader.wait()
    wait_for(lambda: not group_members(leader.pid), time.monotonic() + START_SECONDS,
             lambda: f"processes of group {leader.pid} outlived the test: {group_members(leader.pid)}")


def wait_for_run_sh(leader, record: Path, stderr: Path) -> None:
    """Waits until the stand-in run.sh wrote "started"; fails at once when the leader ended first."""
    deadline = time.monotonic() + START_SECONDS
    while "started" not in recorded(record):
        if leader.poll() is not None or time.monotonic() > deadline:
            pytest.fail(f"run.sh did not start (leader exit {leader.returncode}):\n{stderr.read_text()}")
        time.sleep(0.05)


def bootstrap_pid(leader) -> int:
    """bootstrap.sh's shell: a child of the leader in its group, and not the leader itself."""
    members = group_members(leader.pid)
    shells = {pid for pid, member in members.items() if runs_bootstrap(member)}
    tops = [pid for pid in shells if members[pid]["ppid"] not in shells]
    assert len(tops) == 1, f"expected one bootstrap.sh shell in group {leader.pid}: {members}"
    [pid] = tops
    assert pid != leader.pid, "bash replaced the leader with bootstrap.sh, so there is no separate leader to kill"
    assert members[pid]["pgrp"] == leader.pid
    assert members[pid]["ppid"] == leader.pid
    return pid


def watchdog_pid(leader, bootstrap: int) -> int:
    """The watchdog: during the download or run.sh, the one fork of bootstrap.sh's shell among that shell's children."""
    members = group_members(leader.pid)
    forks = [pid for pid, member in members.items() if runs_bootstrap(member) and member["ppid"] == bootstrap]
    assert len(forks) == 1, f"expected one watchdog, a fork of bootstrap.sh's shell {bootstrap}: {members}"
    return forks[0]


def is_zombie(pid: int) -> bool:
    stat = proc_stat(pid)
    return stat is not None and stat["state"] == "Z"


@pytest.mark.parametrize("reap", [True, False], ids=["leader reaped", "leader left a zombie"])
def test_a_cancel_that_kills_the_group_leader_stops_the_round(reap, fakebin, tmp_path):
    record = tmp_path / "run-sh-record"
    leader, tmpdir, stderr = start_leader(fakebin, tmp_path, long_run_sh(record))
    try:
        wait_for_run_sh(leader, record, stderr)
        bootstrap_pid(leader)
        # The private directory is under TMPDIR, so its absence there counts.
        assert len(list(tmpdir.iterdir())) == 1
        # As su does to the job's shell on a cancel.
        leader.kill()
        killed = time.monotonic()
        if reap:
            leader.wait()
        else:
            wait_for(lambda: is_zombie(leader.pid), killed + START_SECONDS, "the killed leader did not become a zombie")
        wait_for(lambda: "TERM" in recorded(record), killed + CANCEL_SECONDS,
                 f"run.sh got no SIGTERM within {CANCEL_SECONDS} s of the leader's SIGKILL: {recorded(record)}")
        wait_for(lambda: not any(tmpdir.iterdir()), killed + CANCEL_SECONDS,
                 lambda: f"the private directory is still there: {list(tmpdir.iterdir())}")
        wait_for(lambda: set(group_members(leader.pid)) <= {leader.pid}, killed + CANCEL_SECONDS,
                 lambda: f"processes left in group {leader.pid}: {group_members(leader.pid)}")
        if not reap:
            assert is_zombie(leader.pid)
    finally:
        end_group(leader)


def test_a_normal_run_ends_at_once_with_no_signal_and_no_process_left(fakebin, tmp_path):
    record, stamp = tmp_path / "run-sh-record", tmp_path / "run-sh-exit"
    # run.sh writes the time it exits. /proc/uptime counts the clock that
    # CLOCK_BOOTTIME reads, in hundredths of a second, and bash reads it with
    # a builtin, so taking the stamp starts no process.
    run_sh = f"""\
record={shlex.quote(str(record))}
trap 'echo TERM >>"$record"; exit 143' TERM
echo ran >>"$record"
read -r now _ </proc/uptime
printf '%s\\n' "$now" >{shlex.quote(str(stamp))}
exit 37
"""
    leader, tmpdir, stderr = start_leader(fakebin, tmp_path, run_sh)
    try:
        status = leader.wait(timeout=START_SECONDS)
        ended = time.clock_gettime(time.CLOCK_BOOTTIME)
        assert status == 37, stderr.read_text()
        assert recorded(record) == ["ran"]
        assert group_members(leader.pid) == {}
        # From run.sh's exit to the leader's is bootstrap.sh's exit trap. The
        # watchdog sleeps 2 seconds between checks; the exit trap must end
        # that sleep, not wait for it.
        elapsed = ended - float(stamp.read_text())
        assert elapsed < POLL_SECONDS / 2, f"the exit trap took {elapsed:.2f} s after run.sh's exit"
        assert list(tmpdir.iterdir()) == []
        assert stderr.read_text() == ""
    finally:
        end_group(leader)


def test_a_healthy_round_outlives_at_least_one_poll_typically_two_with_no_signal_and_no_process_left(fakebin, tmp_path):
    # A real round runs for minutes, so the watchdog finds its live leader at
    # many polls, and none of them may signal the group.
    record, finish = tmp_path / "run-sh-record", tmp_path / "run-sh-finish"
    run_sh = f"""\
record={shlex.quote(str(record))}
trap 'echo TERM >>"$record"; exit 143' TERM
echo started >>"$record"
tries=0
while [ ! -e {shlex.quote(str(finish))} ] && [ "$tries" -lt 1200 ]; do
    sleep 0.05
    tries=$((tries + 1))
done
echo ran >>"$record"
exit 41
"""
    leader, tmpdir, stderr = start_leader(fakebin, tmp_path, run_sh)
    try:
        wait_for_run_sh(leader, record, stderr)
        watchdog = watchdog_pid(leader, bootstrap_pid(leader))
        started = start_time(watchdog, "watchdog")
        healthy_until = time.monotonic() + HEALTHY_SECONDS
        while time.monotonic() < healthy_until:
            stat = proc_stat(watchdog)
            if leader.poll() is not None or stat is None or stat["state"] == "Z" or stat["start"] != started:
                pytest.fail(f"the round or its watchdog {watchdog} ended under a live leader: leader exit "
                            f"{leader.returncode}, watchdog {stat}, run.sh recorded {recorded(record)}")
            time.sleep(0.05)
        finish.touch()
        status = leader.wait(timeout=START_SECONDS)
        assert status == 41, stderr.read_text()
        assert recorded(record) == ["started", "ran"]
        assert stderr.read_text() == ""
        assert list(tmpdir.iterdir()) == []
        assert group_members(leader.pid) == {}
    finally:
        end_group(leader)


def test_the_watchdog_ends_quietly_when_bootstrap_is_killed_alone(fakebin, tmp_path):
    record = tmp_path / "run-sh-record"
    leader, _, stderr = start_leader(fakebin, tmp_path, long_run_sh(record), leader=LEADER_HOLD)
    try:
        wait_for_run_sh(leader, record, stderr)
        bootstrap = bootstrap_pid(leader)
        watchdog = watchdog_pid(leader, bootstrap)
        started = start_time(watchdog, "watchdog")
        os.kill(bootstrap, signal.SIGKILL)
        killed = time.monotonic()

        def watchdog_gone():
            stat = proc_stat(watchdog)
            return stat is None or stat["state"] == "Z" or stat["start"] != started

        wait_for(watchdog_gone, killed + CANCEL_SECONDS,
                 f"the watchdog {watchdog} still runs {CANCEL_SECONDS} s after bootstrap.sh's SIGKILL")
        time.sleep(SETTLE_SECONDS)
        assert "TERM" not in recorded(record)
        assert leader.poll() is None
    finally:
        end_group(leader)


@pytest.mark.parametrize("reap", [True, False], ids=["leader reaped", "leader left a zombie"])
def test_no_watchdog_when_the_leader_is_gone_before_it_would_start(reap, fakebin, tmp_path):
    reached, go = tmp_path / "python3-reached", tmp_path / "python3-go"
    record, finish = tmp_path / "run-sh-record", tmp_path / "run-sh-finish"
    # The version check is the last step before the watchdog would start. It
    # writes the pid of its parent, bootstrap.sh's shell, and waits until the
    # test has killed the leader.
    fakebin.add("python3", f"""\
if [ "$#" -eq 3 ] && [ "$1" = -I ] && [ "$2" = -c ] && [ "$3" = '{PYTHON_CHECK}' ]; then
    printf '%s\\n' "$PPID" >{shlex.quote(str(reached))}
    tries=0
    while [ ! -e {shlex.quote(str(go))} ] && [ "$tries" -lt 1200 ]; do
        sleep 0.05
        tries=$((tries + 1))
    done
    exit 0
fi
""")
    run_sh = f"""\
record={shlex.quote(str(record))}
trap 'echo TERM >>"$record"; exit 143' TERM
echo started >>"$record"
tries=0
while [ ! -e {shlex.quote(str(finish))} ] && [ "$tries" -lt 1200 ]; do
    sleep 0.05
    tries=$((tries + 1))
done
"""
    leader, tmpdir, stderr = start_leader(fakebin, tmp_path, run_sh)
    try:
        wait_for(lambda: reached.exists() and reached.read_text().endswith("\n"), time.monotonic() + START_SECONDS,
                 lambda: f"bootstrap.sh did not reach the version check:\n{stderr.read_text()}")
        bootstrap = int(reached.read_text())
        leader.kill()
        if reap:
            leader.wait()
            why = f"/proc/{leader.pid}/stat of its leader cannot be read"
        else:
            wait_for(lambda: is_zombie(leader.pid), time.monotonic() + START_SECONDS,
                     "the killed leader did not become a zombie")
            why = f"its leader {leader.pid} has exited"
        go.touch()
        wait_for(lambda: "started" in recorded(record), time.monotonic() + START_SECONDS,
                 lambda: f"run.sh did not start:\n{stderr.read_text()}")
        members = group_members(leader.pid)
        forks = [pid for pid, member in members.items() if runs_bootstrap(member) and member["ppid"] == bootstrap]
        assert forks == [], f"a watchdog runs: {members}"
        finish.touch()
        wait_for(lambda: set(group_members(leader.pid)) <= {leader.pid}, time.monotonic() + START_SECONDS,
                 lambda: f"processes left in group {leader.pid}: {group_members(leader.pid)}")
        assert stderr.read_text().splitlines() == [
            f"bootstrap.sh: no watchdog on the job's process group, {why}; "
            "a cancelled job will not be stopped by bootstrap.sh"
        ]
        assert recorded(record) == ["started"]
        assert list(tmpdir.iterdir()) == []
    finally:
        end_group(leader)


def test_no_watchdog_when_sigterm_is_ignored_and_the_run_still_ends(fakebin, tmp_path):
    # A signal ignored on entry cannot be trapped, so the exit trap could not
    # stop a watchdog and would wait for it until GitLab's own timeout.
    record = tmp_path / "run-sh-record"
    run_sh = f"""\
record={shlex.quote(str(record))}
echo ran >>"$record"
exit 37
"""
    leader, tmpdir, stderr = start_leader(fakebin, tmp_path, run_sh, leader=LEADER_TERM_IGNORED)
    try:
        try:
            status = leader.wait(timeout=START_SECONDS)
        except subprocess.TimeoutExpired:
            pytest.fail(f"the run still runs {START_SECONDS} s after it started; run.sh recorded "
                        f"{recorded(record)}; group {leader.pid}: {group_members(leader.pid)}")
        assert status == 37, stderr.read_text()
        assert stderr.read_text().splitlines() == [
            "bootstrap.sh: no watchdog on the job's process group, SIGTERM is ignored; "
            "a cancelled job will not be stopped by bootstrap.sh"
        ]
        assert recorded(record) == ["ran"]
        assert list(tmpdir.iterdir()) == []
        assert group_members(leader.pid) == {}
    finally:
        end_group(leader)


def test_a_download_that_fails_after_the_watchdog_started_leaves_no_process_behind(fakebin, tmp_path):
    reached, go = tmp_path / "curl-reached", tmp_path / "curl-go"
    # The download is the first step after the watchdog started. The curl
    # stand-in writes the pid of its parent, bootstrap.sh's shell, waits until
    # the test has seen the watchdog, and fails as curl does on an HTTP error,
    # having written nothing.
    fakebin.add("curl", f"""\
if [ "$#" -ge 3 ] && [ "${{!#}}" = {shlex.quote(ARCHIVE_URL)} ]; then
    printf '%s\\n' "$PPID" >{shlex.quote(str(reached))}
    tries=0
    while [ ! -e {shlex.quote(str(go))} ] && [ "$tries" -lt 1200 ]; do
        sleep 0.05
        tries=$((tries + 1))
    done
    exit 22
fi
""")
    # No archive is served, so no run.sh runs.
    leader, tmpdir, stderr = start_leader(fakebin, tmp_path, "exit 0")
    try:
        wait_for(lambda: reached.exists() and reached.read_text().endswith("\n"), time.monotonic() + START_SECONDS,
                 lambda: f"bootstrap.sh did not reach the download:\n{stderr.read_text()}")
        bootstrap = bootstrap_pid(leader)
        assert int(reached.read_text()) == bootstrap
        watchdog_pid(leader, bootstrap)
        # The private directory is under TMPDIR, so its absence there counts.
        assert len(list(tmpdir.iterdir())) == 1
        go.touch()
        status = leader.wait(timeout=START_SECONDS)
        assert status == 22, stderr.read_text()
        assert stderr.read_text() == ""
        assert list(tmpdir.iterdir()) == []
        assert group_members(leader.pid) == {}
    finally:
        end_group(leader)


def test_the_watchdog_holds_none_of_the_jobs_streams(fakebin, tmp_path):
    # The runner waits for the end of the job's output, so a watchdog holding
    # it open would hold the job.
    record = tmp_path / "run-sh-record"
    leader, _, stderr = start_leader(fakebin, tmp_path, long_run_sh(record))
    try:
        wait_for_run_sh(leader, record, stderr)
        watchdog = watchdog_pid(leader, bootstrap_pid(leader))
        assert {fd: os.readlink(f"/proc/{watchdog}/fd/{fd}") for fd in (0, 1, 2)} == {
            0: "/dev/null", 1: "/dev/null", 2: "/dev/null"}
    finally:
        end_group(leader)
