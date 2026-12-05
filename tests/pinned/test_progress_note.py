"""Drift tests of how the installed pr-agent posts its review progress note.

base.toml sets config.publish_output_progress to false, so pr-agent posts no
"Preparing review..." note. pr-agent removes that note only at the end of the
run that posted it, so a round a cancel kills would leave it on the merge
request, and no later round removes it. The setting stops the note only
while two things hold in the installed package: the reviewer posts the note
as a temporary comment (pr_agent/commands/pr_reviewer.py,
PRReviewer._run_review), and the GitLab provider posts a temporary comment
only while the setting is on (pr_agent/git_providers/gitlab_provider.py,
GitLabProvider.publish_comment). These tests hold both, the provider's side
in each direction, and that with the setting off a comment that is not
temporary is still posted and a review in chunks gets no progress reporter.
A release that posts the note by another route, or posts a temporary
comment with the setting off, shows here and not on a project's merge
request. The file also holds that pr-agent does not reserve the key for the
host (pr_agent/config_security.py, is_repo_host_only_key), which the adoption
guide's instruction to turn the note back on in a project's .pr_agent.toml
rests on.

The provider is built without its constructor, which would call GitLab, on a
stand-in merge request whose notes record what would be posted, so no GitLab
call is made. A fixture sets the setting on the global settings object that
get_settings() returns and puts back the value it held after each test.
"""

import inspect
import types

import pytest

PROGRESS_TEXT = "Preparing review..."


class Notes:
    """Stands in for the merge request's notes, recording what would be posted."""

    def __init__(self):
        self.created = []

    def create(self, data):
        self.created.append(data)
        return types.SimpleNamespace(id=1)


def provider_on_a_stand_in_merge_request():
    """Returns the installed GitLab provider, built without its constructor, which would call GitLab."""
    from pr_agent.git_providers.gitlab_provider import GitLabProvider
    provider = object.__new__(GitLabProvider)
    provider.mr = types.SimpleNamespace(notes=Notes())
    provider.temp_comments = []
    provider.max_comment_chars = 65000
    return provider


@pytest.fixture
def progress_setting():
    """Gives a function that sets config.publish_output_progress, and puts the held value back after the test."""
    from pr_agent.config_loader import get_settings
    settings = get_settings()
    held = settings.config.publish_output_progress

    def set_to(value):
        settings.set("CONFIG.PUBLISH_OUTPUT_PROGRESS", value)

    yield set_to
    settings.set("CONFIG.PUBLISH_OUTPUT_PROGRESS", held)


def test_off_posts_no_temporary_comment(progress_setting):
    progress_setting(False)
    provider = provider_on_a_stand_in_merge_request()
    assert provider.publish_comment(PROGRESS_TEXT, is_temporary=True) is None
    assert provider.mr.notes.created == []
    assert provider.temp_comments == []


def test_on_posts_the_temporary_comment(progress_setting):
    progress_setting(True)
    provider = provider_on_a_stand_in_merge_request()
    comment = provider.publish_comment(PROGRESS_TEXT, is_temporary=True)
    assert [data["body"].strip() for data in provider.mr.notes.created] == [PROGRESS_TEXT]
    assert provider.temp_comments == [comment]


def test_off_still_posts_a_comment_that_is_not_temporary(progress_setting):
    progress_setting(False)
    provider = provider_on_a_stand_in_merge_request()
    provider.publish_comment("the review")
    assert [data["body"].strip() for data in provider.mr.notes.created] == ["the review"]
    assert provider.temp_comments == []


def test_off_gives_a_chunked_review_no_progress_reporter(progress_setting):
    import pr_agent.commands.pr_reviewer as reviewer
    progress_setting(False)
    assert reviewer.PRReviewer._chunk_progress_reporter(types.SimpleNamespace(_progress_response=None), 3) is None


def test_the_reviewer_posts_its_progress_note_as_a_temporary_comment():
    import pr_agent.commands.pr_reviewer as reviewer
    source = " ".join(inspect.getsource(reviewer.PRReviewer._run_review).split())
    assert 't("review.progress"), is_temporary=True' in source
    assert reviewer.t("review.progress") == PROGRESS_TEXT


def test_a_project_may_turn_the_note_back_on():
    from pr_agent.config_security import is_repo_host_only_key
    assert is_repo_host_only_key("anthropic", "key") is True
    assert is_repo_host_only_key("config", "publish_output_progress") is False
