#!/usr/bin/env bash
# bootstrap.sh: the one file a project's CI job downloads and runs (see
# examples/gitlab-job.yml).
#
# It checks REVIEWER_REF and the runner's tools, downloads pr-agent-ci at the
# commit REVIEWER_REF names into a private directory, runs run.sh from there
# with PR_AGENT_CI_HOME naming that copy, and removes the directory on every
# exit. Its exit status is run.sh's.
#
# The whole body sits in main, called on the last line, so a copy of this
# file cut off in transfer runs nothing.
set -euo pipefail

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
    trap 'rm -rf -- "$work_dir"' EXIT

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
