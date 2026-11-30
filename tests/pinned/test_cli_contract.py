"""Drift tests of what the job relies on in the installed pr-agent's code.

The job runs pr-agent's command line with base.toml given through
PR_AGENT_EXTRA_CONFIG_URL, reads the record the reviewer writes under the
command name "review", and talks to GitLab through the gitlab extra.
"""


def test_the_reviewer_still_records_under_the_name_review():
    import inspect

    import pr_agent.commands.pr_reviewer as reviewer
    assert 'UnchangedDiffGuard("review"' in inspect.getsource(reviewer)


def test_the_parser_accepts_the_command_line_review_sh_uses(monkeypatch):
    from pr_agent.cli import set_parser
    monkeypatch.setenv("PR_AGENT_EXTRA_CONFIG_URL", "/tmp/base.toml")
    args = set_parser().parse_args(["--pr_url=https://gitlab.example/g/p/-/merge_requests/7", "review"])
    assert args.command == "review" and args.pr_url.endswith("/merge_requests/7")
    assert "/tmp/base.toml" in vars(args).values()


def test_the_gitlab_provider_imports():
    import gitlab  # noqa: F401 (the extra is installed)

    import pr_agent.git_providers.gitlab_provider  # noqa: F401
