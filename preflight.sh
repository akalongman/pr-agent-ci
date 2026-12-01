#!/usr/bin/env bash
# preflight.sh: the gate run.sh runs first, from the reviewed project's
# checkout, before anything is installed. It writes no file and exports
# nothing.
#
# It proves, checking in this order:
#   - shell tracing is off, since it would print the secret values below;
#   - ANTHROPIC_API_KEY, GITLAB_TOKEN and CI_SERVER_URL are non-empty;
#   - any two configured reviewer keys differ. ANTHROPIC_API_KEY2 and
#     ANTHROPIC_API_KEY3, the optional overflow keys, must each belong to a
#     separate Anthropic organization, since a spend limit binds every key of
#     one organization. An overflow key that is unset or empty is not
#     configured and takes part in no comparison;
#   - the instruction file REVIEW_INSTRUCTIONS (default REVIEW.md, a leading
#     ./ dropped) is a relative path with no .. component and no symbolic
#     link anywhere along it, naming a readable regular file, so it cannot
#     lead out of the checkout;
#   - REVIEW_INSTRUCTIONS_MAX_BYTES (default 24000) is a whole number from 1
#     to 131038, so the text fits the one environment string that carries it
#     to pr-agent, the file is at most that many bytes as wc -c counts them
#     (a file of exactly the cap passes), and it holds no NUL byte.
#
# On success it prints one line on stdout: the instruction file's path, size
# and sha256 prefix, and the sha256 prefix of each secret, the overflow keys
# only when set. A prefix confirms that the right value reached the job
# without printing it. Each refusal writes one line on stderr, starting
# "preflight.sh: ERROR", and exits 1; so does a tool it runs (wc, tr,
# sha256sum) that fails or prints no answer, the line naming the step.
set -euo pipefail

# Tracing would print the secret values this script reads, so this check
# comes before any of them is read.
if [[ $- == *x* ]]; then
    set +x
    echo "preflight.sh: ERROR refusing to run with xtrace (set -x) on, it would print secret values" >&2
    exit 1
fi

fail() {
    printf 'preflight.sh: ERROR %s\n' "$1" >&2
    exit 1
}

# The two helpers below run inside command substitutions, where a fail would
# end only the subshell and bash outside POSIX mode turns errexit off. So
# each returns 1 when its tool fails or prints no answer, and the caller ends
# the run through fail with a line naming the step, the only error line of
# the run.

# The first 12 hex digits of the sha256 of standard input. A secret reaches
# sha256sum on its input, never in its arguments.
fingerprint() {
    local digest
    digest="$(sha256sum)" || return 1
    digest="${digest:0:12}"
    [[ $digest =~ ^[0123456789abcdef]{12}$ ]] || return 1
    printf '%s' "$digest"
}

# The byte count of standard input as wc -c prints it, some versions with
# padding.
byte_count() {
    local count
    count="$(wc -c)" || return 1
    count="${count// /}"
    [[ $count =~ ^[0123456789]+$ ]] || return 1
    printf '%s' "$count"
}

for name in ANTHROPIC_API_KEY GITLAB_TOKEN CI_SERVER_URL; do
    if [[ -z "${!name:-}" ]]; then
        fail "required env var $name is empty or unset"
    fi
done

# The reviewer keys in chain order: the required primary key, then the
# secondary and the tertiary overflow key. Each configured key is
# compared with every key before it, so when several are equal the first
# equal pair found is the one named. Equal values are the only sameness this
# gate can see; whether two different keys share an organization stays the
# operator's check.
reviewer_key_variables=(ANTHROPIC_API_KEY ANTHROPIC_API_KEY2 ANTHROPIC_API_KEY3)
for ((later = 1; later < ${#reviewer_key_variables[@]}; later++)); do
    later_variable="${reviewer_key_variables[later]}"
    if [[ -z "${!later_variable:-}" ]]; then
        continue
    fi
    for ((earlier = 0; earlier < later; earlier++)); do
        earlier_variable="${reviewer_key_variables[earlier]}"
        if [[ -n "${!earlier_variable:-}" && "${!later_variable:-}" == "${!earlier_variable:-}" ]]; then
            fail "$later_variable equals $earlier_variable; the overflow key must belong to a separate Anthropic organization (its own billing and spend limit), or be left unset"
        fi
    done
done

# Whatever reads the file later must take it from the same variable with the
# same default and ./ rule, so that it reads the file checked here.
instructions="${REVIEW_INSTRUCTIONS:-REVIEW.md}"
instructions="${instructions#./}"
# The path is shown quoted, so an odd name keeps every message on one line.
printf -v shown '%q' "$instructions"

if [[ $instructions == /* ]]; then
    fail "instruction file $shown is an absolute path; name it relative to the repository root"
fi
case "/$instructions/" in
    */../*)
        fail "instruction file $shown has a .. component; it must stay inside the checkout"
        ;;
esac

# A symbolic link at any step, a directory as much as the file, could lead
# out of the checkout, so each leading part of the path is checked. A link
# that leads nowhere is refused as a link, not as a missing file.
prefix=""
rest="$instructions"
while [[ -n $rest ]]; do
    component="${rest%%/*}"
    if [[ $rest == */* ]]; then
        rest="${rest#*/}"
    else
        rest=""
    fi
    if [[ -z $component || $component == . ]]; then
        continue
    fi
    prefix="${prefix:+$prefix/}$component"
    if [[ -L $prefix ]]; then
        printf -v shown_prefix '%q' "$prefix"
        fail "instruction file $shown passes through the symbolic link $shown_prefix; it must be a regular file inside the checkout"
    fi
done

if [[ ! -e $instructions ]]; then
    fail "instruction file not found at $shown"
fi
if [[ ! -f $instructions ]]; then
    fail "instruction file $shown is not a regular file"
fi
if [[ ! -r $instructions ]]; then
    fail "instruction file $shown is not readable"
fi

# The digits are listed, since a bracket range follows the locale. Nine
# digits at most and no leading zero keep the value a plain decimal number
# in bash arithmetic, which reads 08 as octal.
max_bytes="${REVIEW_INSTRUCTIONS_MAX_BYTES:-24000}"
if ! [[ $max_bytes =~ ^[123456789][0123456789]{0,8}$ ]]; then
    printf -v shown_max '%q' "$max_bytes"
    fail "REVIEW_INSTRUCTIONS_MAX_BYTES must be a whole number of bytes from 1 to 131038 with no leading zero, not $shown_max"
fi

# review.sh exports the text as PR_REVIEWER__EXTRA_INSTRUCTIONS, a newline
# first, and Linux starts no program whose single environment string passes
# 131072 bytes (MAX_ARG_STRLEN). The name with its "=" (32 bytes), that
# newline and the terminating byte leave 131038 bytes for the text. A larger
# cap would let the job fail at the start of pr-agent, with no notice on the
# merge request.
if ((max_bytes > 131038)); then
    fail "REVIEW_INSTRUCTIONS_MAX_BYTES is $max_bytes, above the bound of 131038 bytes: the instruction text reaches pr-agent in one environment variable, and Linux refuses to start a program whose single environment string, name and terminating byte included, passes 131072 bytes"
fi

instructions_bytes="$(byte_count < "$instructions")" ||
    fail "could not count the bytes of instruction file $shown with wc -c"
if ((instructions_bytes > max_bytes)); then
    fail "instruction file $shown is $instructions_bytes bytes, over the cap of $max_bytes bytes; shorten it or raise REVIEW_INSTRUCTIONS_MAX_BYTES"
fi

# After the size check, so this read is bounded by the cap. A file without a
# NUL byte keeps its size when NUL bytes are deleted. Under pipefail a
# failing tr fails the pipeline even when wc -c counts what it got.
text_bytes="$(tr -d '\000' < "$instructions" | byte_count)" ||
    fail "could not scan instruction file $shown for NUL bytes with tr -d and wc -c"
if [[ $text_bytes != "$instructions_bytes" ]]; then
    fail "instruction file $shown holds a NUL byte; it must be text"
fi

instructions_sha="$(fingerprint < "$instructions")" ||
    fail "could not take the sha256 prefix of instruction file $shown with sha256sum"
# All three reviewer keys are CI variables, so ANTHROPIC_API_KEY is no
# misspelling of ANTHROPIC_API_KEY2, which is all that SC2153 suspects here.
# shellcheck disable=SC2153
anthropic_sha="$(printf '%s' "$ANTHROPIC_API_KEY" | fingerprint)" ||
    fail "could not take the sha256 prefix of ANTHROPIC_API_KEY with sha256sum"
gitlab_token_sha="$(printf '%s' "$GITLAB_TOKEN" | fingerprint)" ||
    fail "could not take the sha256 prefix of GITLAB_TOKEN with sha256sum"

overflow_fields=""
if [[ -n "${ANTHROPIC_API_KEY2:-}" ]]; then
    key2_sha="$(printf '%s' "${ANTHROPIC_API_KEY2:-}" | fingerprint)" ||
        fail "could not take the sha256 prefix of ANTHROPIC_API_KEY2 with sha256sum"
    overflow_fields+=" anthropic_key2_sha256=$key2_sha..."
fi
if [[ -n "${ANTHROPIC_API_KEY3:-}" ]]; then
    key3_sha="$(printf '%s' "${ANTHROPIC_API_KEY3:-}" | fingerprint)" ||
        fail "could not take the sha256 prefix of ANTHROPIC_API_KEY3 with sha256sum"
    overflow_fields+=" anthropic_key3_sha256=$key3_sha..."
fi

printf 'preflight.sh: validated instructions=%s instructions_bytes=%s instructions_sha256=%s... anthropic_key_sha256=%s... gitlab_token_sha256=%s...%s\n' \
    "$shown" "$instructions_bytes" "$instructions_sha" "$anthropic_sha" "$gitlab_token_sha" "$overflow_fields"
