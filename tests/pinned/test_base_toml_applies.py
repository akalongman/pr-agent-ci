"""Drift test of how the installed pr-agent's command line applies base.toml.

review.sh names base.toml in PR_AGENT_EXTRA_CONFIG_URL and starts the command
line as `python -I -m pr_agent.cli --pr_url=<merge request URL> review`. In
pr-agent 0.51.0 that variable is the default of --extra_config_url
(pr_agent/cli.py, set_parser). run() gives the command a copy of the global
settings of its own (_cli_settings_scope) and stores the path in it as
CONFIG.EXTRA_CONFIG_URL. The review command then applies the repository
settings (pr_agent/agent/pr_agent.py, PRAgent._run_command, which calls
apply_repo_settings), and those merge the file first (apply_host_settings in
pr_agent/git_providers/utils.py) and only then create the GitLab provider
(get_git_provider_with_context). A file that is missing or cannot be parsed
is only a line in pr-agent's log: the review goes on with upstream's
defaults, propagate_command_errors and skip_unchanged_diff among them, both
off. This test turns that into a failure.

It runs the command line as review.sh does, through pr_agent.cli.run, up to
the provider: a stand-in for get_git_provider_with_context records the
settings the command holds at that point and raises, which ends the command
before any GitLab call. A run without the variable records upstream's
defaults. Every key whose base.toml value differs from its default must hold
the base.toml value, and config.propagate_command_errors,
config.skip_unchanged_diff and pr_reviewer.num_max_findings must be among
those keys, so the test can never pass on keys the file does not change.

The command works on its own copy of the settings, so the global settings
object, the one later modules read, is left as it was; the test asserts that.
pr-agent's settings code also writes to the process environment
(AUTO_CAST_FOR_DYNACONF), which a fixture puts back after the test.
"""

import copy
import json
import os
import tomllib
from pathlib import Path

import pytest

BASE_TOML = Path(__file__).resolve().parents[2] / "base.toml"
MERGE_REQUEST_URL = "https://gitlab.example/g/p/-/merge_requests/7"
NAMED_KEYS = {"config.propagate_command_errors", "config.skip_unchanged_diff", "pr_reviewer.num_max_findings"}


class StopBeforeTheProvider(Exception):
    """Raised by the provider stand-in, so the command ends before any GitLab call."""


def base_toml_values() -> dict:
    """Returns base.toml's values by their dotted names, section.key."""
    parsed = tomllib.loads(BASE_TOML.read_text(encoding="utf-8"))
    return {f"{section}.{key}": value for section, values in parsed.items() for key, value in values.items()}


def plain(value):
    """Returns value as plain JSON types, so a settings value compares with a value tomllib read."""
    return json.loads(json.dumps(value))


@pytest.fixture
def environment_put_back():
    """Puts os.environ back, after the test, as it was once pr_agent.cli was imported.

    The import puts AUTO_CAST_FOR_DYNACONF in the environment (pr_agent.log),
    as it does for every module that imports the command line, and later
    modules rely on it being there, so only what the test's runs change is
    undone.
    """
    import pr_agent.cli  # noqa: F401 (its import effect on the environment is kept)
    held = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(held)


def settings_the_command_line_applies(monkeypatch, extra_config_url) -> dict:
    """Runs pr-agent's command line as review.sh does, up to the provider, and returns base.toml's keys there.

    extra_config_url is the value of PR_AGENT_EXTRA_CONFIG_URL, or None for
    a run without the variable. The values are read through the settings
    object the command holds when it would create the GitLab provider.
    """
    import pr_agent.cli as cli
    import pr_agent.config_loader as config_loader
    import pr_agent.git_providers.utils as provider_utils

    if extra_config_url is None:
        os.environ.pop("PR_AGENT_EXTRA_CONFIG_URL", None)
    else:
        os.environ["PR_AGENT_EXTRA_CONFIG_URL"] = extra_config_url
    recorded = []

    def provider_stand_in(pr_url):
        settings = config_loader.get_settings()
        recorded.append({
            "pr_url": pr_url,
            "own copy": settings is not config_loader.global_settings,
            "values": {name: plain(settings.get(name)) for name in base_toml_values()},
        })
        raise StopBeforeTheProvider

    monkeypatch.setattr(provider_utils, "get_git_provider_with_context", provider_stand_in)
    cli.run([f"--pr_url={MERGE_REQUEST_URL}", "review"])
    assert len(recorded) == 1, "the command line must reach the provider exactly once"
    [run] = recorded
    assert run["pr_url"] == MERGE_REQUEST_URL
    assert run["own copy"], "the command line must work on a copy of the global settings"
    return run["values"]


def test_the_command_line_applies_every_value_base_toml_changes(monkeypatch, environment_put_back):
    import pr_agent.config_loader as config_loader
    global_settings = config_loader.global_settings
    global_values = copy.deepcopy(global_settings.as_dict())

    defaults = settings_the_command_line_applies(monkeypatch, None)
    applied = settings_the_command_line_applies(monkeypatch, str(BASE_TOML))

    expected = {name: value for name, value in base_toml_values().items() if plain(value) != defaults[name]}
    assert NAMED_KEYS <= set(expected), (
        f"{sorted(NAMED_KEYS - set(expected))} no longer differ from the installed defaults, so they cannot "
        "show that base.toml applies; name other keys the file changes"
    )
    not_applied = {name: (applied[name], value) for name, value in expected.items() if applied[name] != plain(value)}
    assert not_applied == {}, "base.toml values not in effect, as (in effect, in base.toml): " + repr(not_applied)
    assert config_loader.global_settings is global_settings
    assert global_settings.as_dict() == global_values, "the command line changed the global settings"
