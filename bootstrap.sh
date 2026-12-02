#!/usr/bin/env bash
# bootstrap.sh: the one file a project's CI job downloads and runs (see
# examples/gitlab-job.yml).
#
# It checks REVIEWER_REF and the runner's tools, downloads pr-agent-ci at the
# commit REVIEWER_REF names into a private directory, runs run.sh from there
# with PR_AGENT_CI_HOME naming that copy, and removes the directory on every
# exit. Its exit status is run.sh's. From the download on, a watchdog stops
# the whole round when a cancel kills the job's shell (start_watchdog).
#
# The body sits in functions and main is called on the last line, so a copy
# of this file cut off in transfer runs nothing.
set -euo pipefail

# Reads fields 3, 4, 5 and 22 of /proc/<pid>/stat (state, parent, process
# group and start time) into stat_state, stat_ppid, stat_group and
# stat_start, with builtins only. Field 2, the command name, is in
# parentheses and may hold spaces and parentheses itself, so the fields are
# counted after the last ")". Returns 1 when the file cannot be read or has
# another shape.
read_stat() {
    local line='' rest
    local shape='^ ([^ ]+) ([^ ]+) ([^ ]+)( [^ ]+){16} ([^ ]+)'
    stat_state='' stat_ppid='' stat_group='' stat_start=''
    # -d '' reads the whole file, a newline in the name included, and then
    # reports the delimiter it never found with status 1.
    read -r -d '' line 2>/dev/null <"/proc/$1/stat" || :
    if [[ $line != *')'* ]]; then
        return 1
    fi
    rest=${line##*)}
    if ! [[ $rest =~ $shape ]]; then
        return 1
    fi
    stat_state=${BASH_REMATCH[1]}
    stat_ppid=${BASH_REMATCH[2]}
    stat_group=${BASH_REMATCH[3]}
    stat_start=${BASH_REMATCH[5]}
}

# The watchdog's loop, run in the background. Every 2 seconds it checks
# first that this script still runs (its own parent is still $$), and ends
# quietly when not. Then it checks that the leader of process group $1 is
# still the process that led it when the watchdog started, with start time
# $2. When the leader is gone, a zombie, out of the group or another
# process, it sends SIGTERM to the whole group, itself included, and ends.
# SIGTERM ends it at once, and its sleep with it.
watch_group() {
    local group=$1 start=$2 sleeper=''
    trap 'if [ -n "$sleeper" ]; then kill -TERM "$sleeper" 2>/dev/null || :; wait "$sleeper" 2>/dev/null || :; fi; exit 0' TERM
    while :; do
        sleep 2 &
        sleeper=$!
        # SIGTERM interrupts the wait. A sleep that failed ends the watchdog
        # rather than letting it spin.
        if ! wait "$sleeper"; then
            exit 0
        fi
        sleeper=''
        if ! read_stat "$BASHPID" || [ "$stat_ppid" != "$$" ]; then
            exit 0
        fi
        if ! read_stat "$group" || [ "$stat_state" = Z ] || [ "$stat_state" = X ] \
            || [ "$stat_group" != "$group" ] || [ "$stat_start" != "$start" ]; then
            kill -TERM -- "-$group" 2>/dev/null || :
            exit 0
        fi
    done
}

# A runner installed with --user starts each job through su, which moves the
# job's shell into a process group of its own. On a cancel the runner
# signals only su, and su kills that shell alone (design, section 7): the
# rest of the group, this script and pr-agent among them, would run on and
# publish for a superseded commit. The watchdog sees the group's leader die
# and signals the whole group, as the runner does when no su is in the way.
#
# It starts only when it reads the leader as alive, so it never signals a
# group it has not seen led, and never the ids 0 or 1, which kill reads as
# its own group or as every process it may signal. When it does not start,
# one line says why. Its streams go to /dev/null, since the runner waits for
# the end of the job's output.
start_watchdog() {
    local why='' group
    if [ -n "$(trap -p TERM)" ]; then
        # Ignored on entry, so no trap can catch it and nothing would stop
        # the watchdog.
        why="SIGTERM is ignored"
    elif ! read_stat "$$"; then
        why="/proc/$$/stat cannot be read"
    else
        group=$stat_group
        if ! [[ $group =~ ^[123456789][0123456789]*$ ]] || [ "$group" = 1 ]; then
            why="its id '$group' is not a number above 1"
        elif ! read_stat "$group"; then
            why="/proc/$group/stat of its leader cannot be read"
        elif [ "$stat_state" = Z ] || [ "$stat_state" = X ]; then
            why="its leader $group has exited"
        elif [ "$stat_group" != "$group" ]; then
            why="its leader $group has left it"
        fi
    fi
    if [ -n "$why" ]; then
        printf "bootstrap.sh: no watchdog on the job's process group, %s; a cancelled job will not be stopped by bootstrap.sh\n" "$why" >&2
        return 0
    fi
    watch_group "$group" "$stat_start" </dev/null >/dev/null 2>&1 &
    watchdog=$!
}

# The exit trap. It stops the watchdog and then removes the directory,
# whatever stopping the watchdog returned: errexit holds in a trap too, so a
# kill or a wait that failed would otherwise skip the removal. main sets the
# trap, and a trap set inside a function is a call SC2329 does not see.
# shellcheck disable=SC2329
clean_up() {
    if [ -n "${watchdog:-}" ]; then
        kill -TERM "$watchdog" 2>/dev/null || :
        wait "$watchdog" 2>/dev/null || :
    fi
    rm -rf -- "$work_dir"
}

main() {
    # Tracing would print the secret values the job holds.
    case "$-" in
        *x*)
            echo "bootstrap.sh: ERROR refusing to run with xtrace (set -x) on, it would print secret values" >&2
            exit 1
            ;;
    esac

    # A commit hash fixes the content that runs; a branch or a tag can move.
    # The characters are listed, since a bracket range follows the locale.
    local ref="${REVIEWER_REF:-}"
    if ! [[ $ref =~ ^[0123456789abcdef]{40}$ ]]; then
        echo "bootstrap.sh: ERROR REVIEWER_REF must be a 40-character commit hash of pr-agent-ci in lowercase hex, not a branch, a tag or a short hash" >&2
        exit 1
    fi

    # run.sh needs git, sha256sum and python3 as well; checking them here
    # fails a runner that lacks one before anything is downloaded.
    local tool
    local missing=()
    for tool in curl tar gzip git mktemp sha256sum python3; do
        if ! command -v "$tool" >/dev/null 2>&1; then
            missing+=("$tool")
        fi
    done
    if [ "${#missing[@]}" -gt 0 ]; then
        echo "bootstrap.sh: ERROR missing from PATH: ${missing[*]}" >&2
        exit 1
    fi
    if ! python3 -I -c 'import sys, venv, ensurepip; sys.exit(sys.version_info < (3, 12))'; then
        echo "bootstrap.sh: ERROR python3 must be Python 3.12 or newer with the venv and ensurepip modules (on Debian and Ubuntu, the python3-venv package)" >&2
        exit 1
    fi

    # work_dir is global, so the exit trap still sees it after main returns.
    work_dir="$(mktemp -d)"
    trap clean_up EXIT
    start_watchdog

    # Both limits fail a stalled transfer instead of holding the job until
    # GitLab's own timeout ends it.
    curl -fsSL --connect-timeout 30 --max-time 300 -o "$work_dir/archive.tar.gz" \
        "https://codeload.github.com/akalongman/pr-agent-ci/tar.gz/$ref"
    # GitHub names the archive's top directory; its name is not relied on.
    mkdir "$work_dir/src"
    tar -xzf "$work_dir/archive.tar.gz" -C "$work_dir/src" --strip-components=1

    # A child, never exec, so the exit trap still removes the directory.
    local status=0
    PR_AGENT_CI_HOME="$work_dir/src" bash "$work_dir/src/run.sh" || status=$?
    exit "$status"
}

main "$@"
