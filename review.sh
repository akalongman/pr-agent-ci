#!/usr/bin/env bash
# review.sh: runs one pr-agent review on the reviewer key the key chain
# chooses. run.sh hands over to it as
#
#     bash "$PR_AGENT_CI_HOME/review.sh" <absolute path of a Python that has pr-agent>
#
# from the root of the reviewed project's checkout, once preflight.sh passed
# and requirements.txt is installed into that Python's environment. Every
# call of that Python runs in isolated mode (-I), so neither the checkout nor
# an inherited PYTHONPATH can supply a module.
#
# In this order it:
#   1. refuses to run with shell tracing on, since it would print secret
#      values;
#   2. requires its one argument to be an absolute path, and PR_AGENT_CI_HOME,
#      CI_SERVER_URL, CI_MERGE_REQUEST_PROJECT_URL, CI_MERGE_REQUEST_IID,
#      GITLAB_TOKEN and ANTHROPIC_API_KEY to be non-empty;
#   3. reads the instruction file REVIEW_INSTRUCTIONS by preflight.sh's rule
#      (REVIEW.md when empty or unset, one leading ./ dropped), so it reads
#      the file the gate checked;
#   4. prints the installed pr-agent version on stderr, and fails with a line
#      starting "review.sh: ERROR" when the Python has none;
#   5. runs keychain/choose_key.py, which prints the name of the variable
#      holding the round's key. The answer counts only when it is exactly one
#      of ANTHROPIC_API_KEY, ANTHROPIC_API_KEY2 and ANTHROPIC_API_KEY3 and a
#      newline, from a run that exited 0, and the variable it names is
#      non-empty. Otherwise the round runs on ANTHROPIC_API_KEY, with one
#      stderr line that names no value: a failing key then makes pr-agent post
#      its own failure notice, and the job fails the normal way;
#   6. exports the chosen key as ANTHROPIC__KEY and ANTHROPIC_API_KEY and
#      removes ANTHROPIC_API_KEY2 and ANTHROPIC_API_KEY3, so pr-agent can read
#      one key only, and exports pr-agent's settings, the instruction text
#      among them, unchanged except that the newlines at its very end are
#      dropped and one newline is put before it (see the export);
#   7. replaces itself with
#      `<python> -I -m pr_agent.cli --pr_url=<merge request URL> review`, so
#      its exit status is pr-agent's.
#
# A refusal in steps 1 to 3 writes one line on stderr, starting
# "review.sh: ERROR", and exits 1.
set -euo pipefail

# Tracing would print the secret values this script exports.
if [[ $- == *x* ]]; then
    set +x
    echo "review.sh: ERROR refusing to run with xtrace (set -x) on, it would print secret values" >&2
    exit 1
fi

fail() {
    printf 'review.sh: ERROR %s\n' "$1" >&2
    exit 1
}

# A bare name would be looked up on PATH, which can lead to another Python.
if [[ $# -ne 1 || "${1:-}" != /* ]]; then
    fail "usage: review.sh <absolute path of a Python that has pr-agent>"
fi
py="$1"

for name in PR_AGENT_CI_HOME CI_SERVER_URL CI_MERGE_REQUEST_PROJECT_URL CI_MERGE_REQUEST_IID GITLAB_TOKEN \
    ANTHROPIC_API_KEY; do
    if [[ -z "${!name:-}" ]]; then
        fail "required env var $name is empty or unset"
    fi
done

instructions="${REVIEW_INSTRUCTIONS:-REVIEW.md}"
instructions="${instructions#./}"
printf -v shown '%q' "$instructions"
# $(<file) reads the file into the variable without running anything and
# drops only the newlines at its very end. The text is exported below and
# never becomes part of a command.
if [[ ! -f $instructions || ! -r $instructions ]] || ! instructions_text="$(<"$instructions")"; then
    fail "cannot read the instruction file $shown"
fi

if ! version="$("$py" -I -c 'import importlib.metadata; print(importlib.metadata.version("pr-agent"))')"; then
    fail "the Python given has no pr-agent distribution"
fi
printf 'review.sh: pr-agent version %s\n' "$version" >&2

# The dot, printed only after a run that exited 0, keeps the newline that
# command substitution would drop, so only one name and one newline from a
# clean exit match. Each name is matched literally and its variable read by
# name: an indirect expansion of an unchecked answer would evaluate an array
# subscript in it, and so run a command substitution.
status=0
answer="$("$py" -I "$PR_AGENT_CI_HOME/keychain/choose_key.py" && printf .)" || status=$?
case "$answer" in
    $'ANTHROPIC_API_KEY\n.')
        chosen=ANTHROPIC_API_KEY
        key="$ANTHROPIC_API_KEY"
        ;;
    $'ANTHROPIC_API_KEY2\n.')
        chosen=ANTHROPIC_API_KEY2
        key="${ANTHROPIC_API_KEY2:-}"
        ;;
    $'ANTHROPIC_API_KEY3\n.')
        chosen=ANTHROPIC_API_KEY3
        key="${ANTHROPIC_API_KEY3:-}"
        ;;
    *)
        printf 'review.sh: choose_key.py named none of the three reviewer key variables (exit status %s); running on the primary key\n' \
            "$status" >&2
        chosen=ANTHROPIC_API_KEY
        key="$ANTHROPIC_API_KEY"
        ;;
esac
if [[ -z $key ]]; then
    printf 'review.sh: choose_key.py named %s, which is empty or unset; running on the primary key\n' "$chosen" >&2
    key="$ANTHROPIC_API_KEY"
fi

export ANTHROPIC__KEY="$key"
export ANTHROPIC_API_KEY="$key"
unset ANTHROPIC_API_KEY2 ANTHROPIC_API_KEY3

# pr-agent reads each SECTION__KEY variable as the setting key of section
# SECTION; the environment is its last configuration layer (base.toml's
# header). PR_AGENT_EXTRA_CONFIG_URL names base.toml itself.
export GITLAB__PERSONAL_ACCESS_TOKEN="$GITLAB_TOKEN"
export GITLAB__URL="$CI_SERVER_URL"
export CONFIG__GIT_PROVIDER=gitlab
export LITELLM__DROP_PARAMS=true
export PR_REVIEWER__PUBLISH_ERROR_DETAILS=true
export PR_AGENT_EXTRA_CONFIG_URL="$PR_AGENT_CI_HOME/base.toml"
# pr-agent reads its environment through dynaconf, which retypes a value that
# parses as TOML: a text of true becomes a boolean, a quoted text loses its
# quotes. pr-agent 0.51.0 also switches dynaconf's directives off when its
# command line starts (AUTO_CAST_FOR_DYNACONF=false); a release that stopped
# doing so would let a text starting with @format {env[NAME]} copy a variable,
# a secret among them, into the instructions. A value that starts with a
# newline is neither retyped nor evaluated, so the text gets one newline in
# front. tests/pinned/test_extra_instructions.py holds this against the
# pinned package.
export PR_REVIEWER__EXTRA_INSTRUCTIONS=$'\n'"$instructions_text"

exec "$py" -I -m pr_agent.cli --pr_url="${CI_MERGE_REQUEST_PROJECT_URL}/-/merge_requests/${CI_MERGE_REQUEST_IID}" review
