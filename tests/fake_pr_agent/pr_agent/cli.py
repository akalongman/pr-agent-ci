"""A stand-in for pr-agent's command line: records how it was started and exits.

Run as `<python> -I -m pr_agent.cli <arguments>`, it appends one JSON line to
the file that FAKE_PR_AGENT_LOG names, holding:

- argv: its arguments, sys.argv[1:];
- file: its own __file__, which shows the package it was imported from;
- isolated: sys.flags.isolated, 1 when started with -I;
- instructions: the text of PR_REVIEWER__EXTRA_INSTRUCTIONS, or null;
- for each name in SECRET_NAMES, {"set": <bool>, "sha": <the first 12 hex
  digits of the sha256 of the value's bytes, or null when unset>}, never the
  value itself;
- for each name in SETTING_NAMES, its plain value, or null.

It exits with FAKE_PR_AGENT_EXIT, default 0. It sends nothing anywhere.
"""

import hashlib
import json
import os
import sys

SECRET_NAMES = (
    "ANTHROPIC__KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_API_KEY2",
    "ANTHROPIC_API_KEY3",
    "GITLAB_TOKEN",
    "GITLAB__PERSONAL_ACCESS_TOKEN",
)
SETTING_NAMES = (
    "GITLAB__URL",
    "CONFIG__GIT_PROVIDER",
    "LITELLM__DROP_PARAMS",
    "PR_REVIEWER__PUBLISH_ERROR_DETAILS",
    "PR_AGENT_EXTRA_CONFIG_URL",
)


def fingerprint(name):
    """Return whether the variable is set and the sha256 prefix of its bytes."""
    value = os.environb.get(name.encode())
    if value is None:
        return {"set": False, "sha": None}
    return {"set": True, "sha": hashlib.sha256(value).hexdigest()[:12]}


def main():
    event = {
        "argv": sys.argv[1:],
        "file": __file__,
        "isolated": sys.flags.isolated,
        "instructions": os.environ.get("PR_REVIEWER__EXTRA_INSTRUCTIONS"),
    }
    for name in SECRET_NAMES:
        event[name] = fingerprint(name)
    for name in SETTING_NAMES:
        event[name] = os.environ.get(name)
    with open(os.environ["FAKE_PR_AGENT_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps(event) + "\n")
    return int(os.environ.get("FAKE_PR_AGENT_EXIT", "0"))


if __name__ == "__main__":
    sys.exit(main())
