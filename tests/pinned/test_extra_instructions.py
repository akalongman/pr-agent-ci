r"""Drift tests of how the installed pr-agent reads the instruction text review.sh exports.

review.sh exports the instruction file's text as PR_REVIEWER__EXTRA_INSTRUCTIONS,
with the newlines at its very end dropped and one newline put before it.
pr-agent reads its environment through dynaconf, which retypes a value that
parses as TOML (true becomes a boolean, a quoted string loses its quotes) and,
while its switch AUTO_CAST_FOR_DYNACONF is on, evaluates a value whose first
word is a directive (@format {env[NAME]} copies a variable into the text,
@read_file a file). A value that starts with a newline is neither, so the text
reaches the reviewer's settings as exported. pr-agent 0.51.0 turns the switch
off when its command line imports pr_agent.log. These tests hold the newline
in two states, so a release that changes either shows here and not in a
project's pipeline:

- command-line: the environment the command line leaves, after
  `import pr_agent.cli`;
- evaluation-on: the same with AUTO_CAST_FOR_DYNACONF removed, which is
  dynaconf's default.

Each case imports pr_agent.cli before it changes anything, so pr_agent.log has
put its switch in the environment whichever test ran first, and monkeypatch
puts back what the case changes. The settings object reads the environment
once, when it is first used, so the case then sets its variables, reloads
pr_agent.config_loader for a settings object of its own and reads it through
that module's get_settings(). The settings object the module held before the
test is put back afterwards.

X is a synthetic variable of these tests only, and the @read_file case names
a file the test writes with synthetic content.

A known edge the newline does not cover: dynaconf lowercases a value whose
stripped text is True or False, so a text of exactly True arrives as "\ntrue".
It is left out of the cases.
"""

import importlib

import pytest

VARIABLE = "PR_REVIEWER__EXTRA_INSTRUCTIONS"
SWITCH = "AUTO_CAST_FOR_DYNACONF"
X = "PR_AGENT_CI_TEST_SYNTHETIC_X"
X_VALUE = "synthetic-x-value-4be1d0"
FILE_CONTENT = "synthetic file content 2c9f71"
STATES = ["command-line", "evaluation-on"]

# The texts after the newline; <file> stands for the path of the synthetic file.
TEXTS = {
    "format": f"@format {{env[{X}]}}",
    "jinja": f"@jinja {{{{ env.{X} }}}}",
    "note": "@note x",
    "read_file": "@read_file <file>",
    "quoted": '"quoted rule"',
    "true": "true",
    "42": "42",
    "list": "[1, 2]",
    "plain": "# Review rules\n\nსახელები ქართულად.\nKeep {braces}, $(this) and `that` as written.",
}


def exported(text):
    """Returns the value review.sh exports for a text without newlines at its end."""
    return "\n" + text


@pytest.fixture(autouse=True)
def settings_object_put_back():
    """Puts back the settings object pr_agent.config_loader held before the test."""
    import pr_agent.config_loader as config_loader
    held = config_loader.global_settings
    yield
    config_loader.global_settings = held


def settings_for(monkeypatch, state, value):
    """Builds a settings object for this state and value, and returns it through get_settings()."""
    import pr_agent.cli  # noqa: F401 (pr_agent.log, imported on the way, sets the command line's switch)
    import pr_agent.config_loader as config_loader
    if state == "evaluation-on":
        monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setenv(X, X_VALUE)
    monkeypatch.setenv(VARIABLE, value)
    importlib.reload(config_loader)
    return config_loader.get_settings()


def extra_instructions(monkeypatch, state, value):
    return settings_for(monkeypatch, state, value).pr_reviewer.extra_instructions


@pytest.mark.parametrize("name", list(TEXTS))
@pytest.mark.parametrize("state", STATES)
def test_a_text_after_the_newline_reads_back_exactly(monkeypatch, tmp_path, state, name):
    synthetic_file = tmp_path / "synthetic.txt"
    synthetic_file.write_text(FILE_CONTENT, encoding="utf-8")
    value = exported(TEXTS[name].replace("<file>", str(synthetic_file)))
    read_back = extra_instructions(monkeypatch, state, value)
    assert X_VALUE not in str(read_back) and FILE_CONTENT not in str(read_back)
    assert read_back == value


def test_without_the_newline_the_command_line_state_retypes_the_text(monkeypatch):
    assert extra_instructions(monkeypatch, "command-line", "true") is True


def test_without_the_newline_a_directive_is_evaluated_once_evaluation_is_on(monkeypatch):
    assert extra_instructions(monkeypatch, "evaluation-on", TEXTS["format"]) == X_VALUE


# When a release stops switching directives off, the command-line state is no
# longer what it names here; the newline cases then cover directives in that
# state too, and this expectation moves to True.
@pytest.mark.parametrize("state, switch", [("command-line", False), ("evaluation-on", True)])
def test_each_state_builds_its_settings_with_the_switch_it_names(monkeypatch, state, switch):
    assert settings_for(monkeypatch, state, exported("any text")).get(SWITCH) is switch


@pytest.mark.parametrize("state", STATES)
def test_a_second_case_reads_its_own_value_not_the_first_ones(monkeypatch, state):
    assert extra_instructions(monkeypatch, state, exported("the first case")) == exported("the first case")
    assert extra_instructions(monkeypatch, state, exported("the second case")) == exported("the second case")
