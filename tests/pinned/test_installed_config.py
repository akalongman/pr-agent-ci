"""Drift tests of base.toml against the installed pr-agent package's own defaults.

pr-agent ignores a key it does not define without a word, so a key that a
release renames or removes would stop working in every adopting project with
nothing to show for it. These tests read the defaults from the installed
package's settings/configuration.toml itself, never through get_settings(),
which overlays the whole environment on them.
"""

import importlib.resources
import tomllib
from pathlib import Path

import pytest

BASE_TOML = Path(__file__).resolve().parents[2] / "base.toml"


def installed_defaults() -> dict:
    """Returns the installed package's settings/configuration.toml, parsed."""
    source = importlib.resources.files("pr_agent") / "settings" / "configuration.toml"
    return tomllib.loads(source.read_text(encoding="utf-8"))


def test_every_key_in_base_toml_exists_in_the_installed_defaults():
    base = tomllib.loads(BASE_TOML.read_text(encoding="utf-8"))
    defaults = {
        section.lower(): {key.lower() for key in values}
        for section, values in installed_defaults().items()
        if isinstance(values, dict)
    }
    missing = []
    for section, values in base.items():
        if not isinstance(values, dict):
            missing.append(section)
            continue
        known = defaults.get(section.lower(), set())
        missing.extend(f"{section}.{key}" for key in values if key.lower() not in known)
    assert not missing, "base.toml sets keys the installed pr-agent does not define: " + ", ".join(missing)


@pytest.mark.parametrize("name", ["ignore_pr_target_branches", "ignore_pr_source_branches",
                                  "ignore_pr_labels", "ignore_pr_authors", "ignore_repositories",
                                  "include_pr_labels"])   # an allowlist: set, it skips every unlabelled merge request
def test_an_ignore_list_we_do_not_set_is_empty_upstream(name):
    assert installed_defaults()["config"][name] == []
