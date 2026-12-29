"""Tests of base.toml, the configuration every adopting project's review runs with.

EXPECTED is base.toml's content as a Python value. A change to base.toml needs
the matching change here, on purpose: this file governs what every adopting
project spends. The comparison is by type as well as by value, so 1 cannot
stand in for true, nor 1.0 for 1.
"""

import tomllib
from pathlib import Path

BASE_TOML = Path(__file__).resolve().parents[2] / "base.toml"

EXPECTED = {
    "config": {
        "model": "anthropic/claude-opus-5-5",
        "fallback_models": ["anthropic/claude-sonnet-5-5"],
        "custom_model_max_tokens": 1000000,
        "max_model_tokens": 288000,
        "max_description_tokens": 4000,
        "max_commits_tokens": 2000,
        "patch_extra_lines_before": 10,
        "enable_claude_adaptive_thinking": True,
        "reasoning_effort": "xhigh",
        "max_output_tokens": 128000,
        "ai_timeout": 600,
        "persistent_inline_comments": True,
        "propagate_command_errors": True,
        "skip_unchanged_diff": True,
        "publish_output_progress": False,
        "output_relevant_configurations": True,
        "skip_keys": ["extra_instructions"],
        "output_run_details": True,
        "output_run_cost": True,
        "repo_context_files": [],
        "ignore_pr_title": [],
    },
    "pr_reviewer": {
        "num_max_findings": 8,
        "require_tests_review": True,
        "require_security_review": True,
        "require_failure_modes": True,
        "final_update_message": False,
    },
    "pr_code_suggestions": {
        "committable_code_suggestions": True,
    },
    "gitlab": {
        "publish_review_as_thread": True,
        "publish_code_suggestions_as_review": True,
        "resolve_outdated_inline_threads": True,
        "auto_resolve_fixed_inline_threads": True,
    },
    "litellm": {
        "cache_control_injection_points": [{"location": "message", "role": "system"}],
    },
}


def typed(value):
    """Returns value with each leaf paired with its type name, so equal values of different types differ."""
    if isinstance(value, dict):
        return {key: typed(item) for key, item in value.items()}
    if isinstance(value, list):
        return [typed(item) for item in value]
    return (type(value).__name__, value)


def test_base_toml_holds_exactly_the_expected_configuration():
    loaded = tomllib.loads(BASE_TOML.read_text(encoding="utf-8"))
    assert loaded == EXPECTED
    assert typed(loaded) == typed(EXPECTED)


def test_the_comparison_tells_a_number_from_a_boolean():
    # Python counts 1 == True and 1 == 1.0, so the plain comparison alone would pass both.
    assert typed({"key": 1}) != typed({"key": True})
    assert typed({"key": [1]}) != typed({"key": [1.0]})
