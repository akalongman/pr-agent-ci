#!/usr/bin/env bash
# run.sh: the run sequence around one pr-agent review. bootstrap.sh starts it
# as `PR_AGENT_CI_HOME=<dir> bash <dir>/run.sh`, <dir> being the downloaded
# copy of this repository, from the root of the reviewed project's checkout.
#
# In this order it:
#   1. refuses to run with shell tracing on, since it would print secret
#      values;
#   2. requires a GitLab merge request pipeline (GITLAB_CI,
#      CI_MERGE_REQUEST_IID and CI_MERGE_REQUEST_PROJECT_URL non-empty,
#      CI_PIPELINE_SOURCE exactly merge_request_event) and PR_AGENT_CI_HOME
#      an absolute path;
#   3. exports REVIEW_INSTRUCTIONS as preflight.sh reads it (REVIEW.md when
#      empty or unset, one leading ./ dropped);
#   4. runs preflight.sh, the gate;
#   5. decides whether the round needs a model review, unless
#      REVIEW_SKIP_PATHS holds no pattern (unset, empty, or only spaces,
#      tabs, newlines, carriage returns, vertical tabs and form feeds), when
#      no skip is possible, or CI_MERGE_REQUEST_EVENT_TYPE is set to
#      something other than detached: a merged results or merge train
#      pipeline checks out a synthetic merge commit, so its round is
#      reviewed. skip/reviewed_commit.py reads the commit pr-agent last
#      reviewed cleanly and skip/decide_skip.py compares the push with it; a
#      skipped round ends here;
#   6. creates a virtual environment in PR_AGENT_CI_HOME/.venv and installs
#      requirements.txt into it with hash checking and prebuilt packages
#      only, the reviewer keys and the forge token removed from the
#      environment of both steps;
#   7. hands over to review.sh with that environment's Python.
#
# Every Python process runs in isolated mode (-I), so neither the checkout
# nor an inherited PYTHONPATH can supply a module.
#
# A skip needs positive proof, so the answer of a skip script that cannot be
# trusted never ends the job and never skips: anything from
# reviewed_commit.py but one commit hash from a run that exited 0 reads as no
# record, and anything from decide_skip.py but exactly SKIP from a run that
# exited 0 reads as REVIEW.
#
# Exit status: 1 when a requirement, the gate, the virtual environment or the
# install fails, each with a line on stderr; 0 for a skipped round; otherwise
# review.sh's, which is pr-agent's.
set -euo pipefail

# Tracing would print the secret values the job holds.
if [[ $- == *x* ]]; then
    set +x
    echo "run.sh: ERROR refusing to run with xtrace (set -x) on, it would print secret values" >&2
    exit 1
fi

fail() {
    printf 'run.sh: ERROR %s\n' "$1" >&2
    exit 1
}

only_in_merge_requests="this job runs only in a GitLab merge request pipeline"
if [[ -z "${GITLAB_CI:-}" ]]; then
    fail "GITLAB_CI is empty or unset; $only_in_merge_requests"
fi
if [[ "${CI_PIPELINE_SOURCE:-}" != merge_request_event ]]; then
    printf -v shown '%q' "${CI_PIPELINE_SOURCE:-}"
    fail "CI_PIPELINE_SOURCE is $shown, not merge_request_event; $only_in_merge_requests"
fi
for name in CI_MERGE_REQUEST_IID CI_MERGE_REQUEST_PROJECT_URL; do
    if [[ -z "${!name:-}" ]]; then
        fail "$name is empty or unset; $only_in_merge_requests"
    fi
done
# review.sh takes the virtual environment's Python only by an absolute path.
if [[ "${PR_AGENT_CI_HOME:-}" != /* ]]; then
    fail "PR_AGENT_CI_HOME must be the absolute path of the downloaded pr-agent-ci; start this script through bootstrap.sh"
fi

# preflight.sh, decide_skip.py and review.sh each read the instruction file
# from this variable by the same rule, so exporting the rule's result makes
# every one of them read the file the gate checks.
instructions="${REVIEW_INSTRUCTIONS:-REVIEW.md}"
export REVIEW_INSTRUCTIONS="${instructions#./}"

if ! bash "$PR_AGENT_CI_HOME/preflight.sh"; then
    exit 1
fi

# With no pattern no push can be skipped, so neither skip script runs and
# the notes are not read. The blank characters are listed, so no locale
# decides what counts as one; a space outside the list reaches
# decide_skip.py, which then finds no pattern and reviews.
if [[ ${REVIEW_SKIP_PATHS:-} != *[!$' \t\n\r\v\f']* ]]; then
    printf 'run.sh: no skip paths; the round is reviewed\n' >&2
else
    # Command substitution drops every newline at the end of an answer. The
    # dot, printed only after a run that exited 0, keeps them, so an answer
    # counts only when it is exactly one line, its newline included, from a
    # clean exit.
    case "${CI_MERGE_REQUEST_EVENT_TYPE:-}" in
        "" | detached)
            answer="$(python3 -I "$PR_AGENT_CI_HOME/skip/reviewed_commit.py" && printf .)" || answer=""
            reviewed="${answer%$'\n.'}"
            # The hex digits are listed, since a bracket range follows the locale.
            if ! [[ $reviewed =~ ^[0123456789abcdef]{7,64}$ ]]; then
                reviewed=""
            fi
            printf 'run.sh: reviewed commit: %s\n' "${reviewed:-none}" >&2
            answer="$(python3 -I "$PR_AGENT_CI_HOME/skip/decide_skip.py" \
                --reviewed "$reviewed" --diff-base "${CI_MERGE_REQUEST_DIFF_BASE_SHA:-}" && printf .)" || answer=""
            if [[ $answer == $'SKIP\n.' ]]; then
                exit 0
            fi
            ;;
        *)
            printf -v shown '%q' "${CI_MERGE_REQUEST_EVENT_TYPE:-}"
            printf 'run.sh: no skip decision in a %s pipeline, since only a detached one checks out the pushed commit; the round is reviewed\n' \
                "$shown" >&2
            ;;
    esac
fi

# Neither step gets the reviewer keys or the forge token: python3 -I -m venv
# runs ensurepip in a child Python that is not isolated and inherits this
# environment, so the venv step needs the same care as the install.
if ! env -u ANTHROPIC_API_KEY -u ANTHROPIC_API_KEY2 -u ANTHROPIC_API_KEY3 -u GITLAB_TOKEN \
    python3 -I -m venv "$PR_AGENT_CI_HOME/.venv"; then
    fail "could not create the virtual environment PR_AGENT_CI_HOME/.venv"
fi
# Prebuilt packages only: a source build would pull build tools that no hash
# covers. pip's --quiet is a general option, so it goes before the subcommand.
if ! env -u ANTHROPIC_API_KEY -u ANTHROPIC_API_KEY2 -u ANTHROPIC_API_KEY3 -u GITLAB_TOKEN \
    "$PR_AGENT_CI_HOME/.venv/bin/python" -I -m pip --quiet install --require-hashes --only-binary :all: \
    -r "$PR_AGENT_CI_HOME/requirements.txt"; then
    fail "the install of requirements.txt into PR_AGENT_CI_HOME/.venv failed"
fi

exec bash "$PR_AGENT_CI_HOME/review.sh" "$PR_AGENT_CI_HOME/.venv/bin/python"
