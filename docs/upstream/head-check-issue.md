Posted on 2026-12-05 as https://github.com/The-PR-Agent/pr-agent/issues/5270.

Title: /review publishes its summary for a head that moved during the model call

### Feature request

`/review` reads the diff, calls the model, and publishes. When a push lands during the model call, the run still publishes, and its summary replaces the persistent review although it describes a commit that is no longer the head. Between [the model call](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/commands/pr_reviewer.py#L931-L932) and [the publishing of the summary](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/commands/pr_reviewer.py#L986-L1096) nothing compares the reviewed head with the live one.

The other outputs of the same run already make that comparison. On GitLab:

- [`auto_approve`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/git_providers/gitlab_provider.py#L1759-L1788) pins the approval to the reviewed head and logs "Skipping auto-approval: the merge request revision changed since the review" (#4698). GitHub's [`auto_approve`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/git_providers/github_provider.py#L2816-L2840) does the same against the snapshot it loaded.
- [`get_relevant_diff`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/git_providers/gitlab_provider.py#L2787-L2807) refuses to anchor an inline finding when the latest diff version differs from the reviewed refs.
- [`resolve_outdated_inline_threads`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/git_providers/gitlab_provider.py#L2298-L2300) stops when [`_cleanup_revision_is_current`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/git_providers/gitlab_provider.py#L2243-L2263) says the merge request changed.

So after a push during the model call, a run withholds its approval and its inline anchors, and still publishes the summary and sets the review labels. The test under Reproduction shows the summary and the approval on 0.51.0 (`e34269a`; `main` today adds only a dependency bump): the summary is posted after the head has moved, while `_cleanup_revision_is_current` answers `False` for the reviewed head and `auto_approve` declines. The labels and the anchors I read in the source. I have not yet caught it on a live merge request.

I know where you stand before v1: on #3640 you wrote "before v1 we are taking bug fixes and work aligned with what exists (#3147)", and the 8 November status on #3147 keeps "no new model calls, only optimising what we have". I think this fits. It adds one read of the pull request per review and no model call, and it reuses a check the providers already have. If you would rather keep it until v1, I will wait.

The proposal: after the model call returns and before [`_run_prepare_pr_review`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/commands/pr_reviewer.py#L941) (which posts the inline findings and sets the labels), ask the provider whether the reviewed revision is still the live one. Three questions of shape:

1. **What a moved head does.** (a) Skip publishing: log one line, leave the earlier persistent review, labels and threads as they are, and end the run as a success. Right where another run follows the push (a push trigger, or a CI job per pipeline), wrong for a `/review` typed by a person on a project without one, who would get nothing. (b) Publish as today, with one line at the top naming the reviewed commit and saying the head has moved since. I lean to (a) behind a setting that is off by default, for example `pr_reviewer.skip_publish_on_moved_head`, since only the deployment knows whether another run follows. With the setting off nothing changes.
2. **Where the check lives.** A public provider method that returns `True`, `False`, or `None` when the provider cannot tell, in the pattern of `get_head_ci_status` and `is_head_stale_against_base` (#4694). On GitLab its body is `_cleanup_revision_is_current` with the reviewed head; on GitHub it is the comparison `auto_approve` makes. On `None`, an unsupported provider or a failed read, the review publishes as today: for an approval "cannot tell" has to mean no, for a comment I think it should mean yes.
3. **External sinks.** The run delivers to the sinks before it publishes. Should a skipped run still deliver, with the reviewed commit named? I have no use of them and would follow your call.

This narrows the window and does not close it. A push between the check and the publishing still lands, but that is the time of one request, where today it is the whole model call.

If you want it, I will send the pull request with tests, for GitLab and GitHub first.

### Motivation

We run pr-agent from the CLI in a GitLab CI job, one job per merge request pipeline. A push starts a new pipeline and GitLab cancels the old one, but a runner learns of a cancel only at its next report on the job, up to 60 seconds later with default settings. A model call that ends in that time publishes. On three reviews of one day our model calls took 58, 149 and 319 seconds, so a minute is a large share of them. The next job replaces the summary a few minutes later; until then the merge request shows a review of code its author has already changed, and the labels of that review.

A webhook deployment has no cancel at all, as far as I can tell: as I read the queue described in #5245, a run that is in flight when the next push arrives finishes and publishes while the newer one waits for its slot. I have not run that case.

### Reproduction

The real `GitLabProvider` over a fake merge request, and a stub model call during which the head moves. Both tests pass on 0.51.0 with `pytest` alone; the first is the control without a push.

<details>
<summary>test_stale_summary.py</summary>

```python
"""A push that lands during the model call: what /review still publishes on GitLab.

Run against pr-agent 0.51.0. The provider is the real GitLabProvider with a fake
python-gitlab merge request; the model call is a stub that moves the head.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pr_agent.algo.types import EDIT_TYPE, FilePatchInfo
from pr_agent.commands.pr_reviewer import PRReviewer
from pr_agent.config_loader import get_settings
from pr_agent.git_providers.gitlab_provider import GitLabProvider

MR_URL = "https://gitlab.example.com/group/project/-/merge_requests/1"
REVIEWED_HEAD = "aaa111"
PUSHED_HEAD = "bbb222"
START = "start111"
HEAD_FILE = "def retry():\n    attempts = 0\n    while attempts < 3:\n        pass\n"
PATCH = "@@ -1,3 +1,4 @@\n def retry():\n     attempts = 0\n+    while attempts < 3:\n+        pass\n"
DIFF = "## File: 'src/app.py'\n\n" + PATCH
FINDING = "The retry loop never increments `attempts`, so it spins forever."
REVIEW_YAML = f"""review:
  estimated_effort_to_review_[1-5]: |
    2
  relevant_tests: |
    No
  key_issues_to_review:
    - relevant_file: |
        src/app.py
      issue_header: |
        Possible Bug
      issue_content: |
        {FINDING}
      start_line: 3
      end_line: 4
  security_concerns: |
    No
"""


def _mr(head_sha):
    mr = MagicMock()
    mr.diff_refs = {"base_sha": "base111", "start_sha": START, "head_sha": head_sha}
    mr.sha = head_sha
    mr.target_branch = "main"
    mr.source_branch = "feature/retry"
    mr.web_url = MR_URL
    mr.title = "Add retry loop"
    mr.description = "Adds a retry loop."
    mr.labels = []
    return mr


class Forge:
    """The merge request as GitLab holds it: its head, and the notes posted to it."""

    def __init__(self):
        self.head = REVIEWED_HEAD
        self.notes = []

    def create_note(self, payload):
        note = SimpleNamespace(id=len(self.notes) + 1, body=payload["body"], head_when_posted=self.head)
        self.notes.append(note)
        return note


def _provider(forge):
    provider = GitLabProvider.__new__(GitLabProvider)
    provider.id_mr = 1
    provider.id_project = "group/project"
    provider.temp_comments = []
    provider.max_comment_chars = 65000
    provider.pr_url = MR_URL
    provider.gitlab_url = "https://gitlab.example.com"
    provider.git_files = None
    provider.mr_commits = None
    provider._commit_diff_refs = None
    provider._merge_request_changes_cache = None
    provider._diff_mr_refs = None
    provider._latest_commit_url = None
    provider.incremental = SimpleNamespace(is_incremental=False)
    provider.mr = _mr(REVIEWED_HEAD)
    provider.mr.notes.create.side_effect = forge.create_note
    provider.mr.notes.list.side_effect = lambda **kwargs: list(forge.notes)
    # A fresh read of the merge request returns whatever head the forge has now.
    provider._get_merge_request = lambda: _mr(forge.head)
    # The state get_diff_files() leaves behind after it read the diff at REVIEWED_HEAD.
    provider.diff_files = [FilePatchInfo(base_file="def retry():\n    attempts = 0\n", head_file=HEAD_FILE,
                                         patch=PATCH, filename="src/app.py", edit_type=EDIT_TYPE.MODIFIED)]
    provider._diff_head_sha = REVIEWED_HEAD
    provider._cleanup_diff_start_sha = START
    provider.get_diff_files = lambda: provider.diff_files
    provider.get_files = lambda: ["src/app.py"]
    provider.get_num_of_files = lambda: 1
    provider.get_languages = lambda: {"Python": 100}
    provider.get_commit_messages = lambda: ""
    provider.get_pr_description = lambda full=True, split_changes_walkthrough=False: ("Adds a retry loop.", [])
    provider.get_pr_branch = lambda: "feature/retry"
    provider.get_latest_commit_url = lambda: ""
    return provider


@pytest.fixture
def run_review(monkeypatch):
    settings = get_settings()
    monkeypatch.setitem(settings.config, "git_provider", "gitlab")
    monkeypatch.setitem(settings.config, "publish_output", True)
    monkeypatch.setitem(settings.config, "publish_output_progress", False)
    monkeypatch.setitem(settings.config, "is_auto_command", False)
    monkeypatch.setitem(settings.pr_reviewer, "persistent_comment", True)
    monkeypatch.setitem(settings.pr_reviewer, "persistent_finding_state", False)
    monkeypatch.setitem(settings.pr_reviewer, "final_update_message", False)
    monkeypatch.setitem(settings.pr_reviewer, "inline_key_issues", False)
    monkeypatch.setitem(settings.pr_reviewer, "enable_review_labels_effort", False)
    monkeypatch.setitem(settings.pr_reviewer, "enable_review_labels_security", False)

    def run(push_during_model_call):
        forge = Forge()
        provider = _provider(forge)

        class Model:
            main_pr_language = None

            async def chat_completion(self, model, system, user, temperature=0.2, img_path=None):
                if push_during_model_call:
                    forge.head = PUSHED_HEAD
                return REVIEW_YAML, "stop"

        async def no_tickets(git_provider, vars):
            return None

        async def direct_model(f, model_type=None, git_provider=None):
            return await f("gpt-4o")

        monkeypatch.setattr("pr_agent.commands.pr_reviewer.get_git_provider_with_context", lambda url: provider)
        monkeypatch.setattr("pr_agent.commands.pr_reviewer.build_repo_context", lambda git_provider: "")
        monkeypatch.setattr("pr_agent.commands.pr_reviewer.get_skills_context", lambda: "")
        monkeypatch.setattr("pr_agent.commands.pr_reviewer.extract_and_cache_pr_tickets", no_tickets)
        monkeypatch.setattr("pr_agent.commands.pr_reviewer.get_pr_diff", lambda *args, **kwargs: (DIFF, []))
        monkeypatch.setattr("pr_agent.commands.pr_reviewer.retry_with_fallback_models", direct_model)
        asyncio.run(PRReviewer(MR_URL, ai_handler=Model).run())
        return forge, provider

    return run


def _summaries(forge):
    return [note for note in forge.notes if FINDING in note.body]


def test_control_no_push_publishes_and_the_revision_check_passes(run_review):
    forge, provider = run_review(push_during_model_call=False)

    assert len(_summaries(forge)) == 1
    assert provider._cleanup_revision_is_current(REVIEWED_HEAD) is True
    assert provider.auto_approve() is True


def test_push_during_the_model_call_still_publishes_the_summary(run_review):
    forge, provider = run_review(push_during_model_call=True)

    summaries = _summaries(forge)
    # The summary of the superseded commit was posted, after the head had moved.
    assert len(summaries) == 1
    assert summaries[0].head_when_posted == PUSHED_HEAD
    assert provider.get_pr_head_sha() == REVIEWED_HEAD
    # The provider's own check, made at the same moment, says the revision is not current,
    # and the approval that relies on it is withheld.
    assert provider._cleanup_revision_is_current(REVIEWED_HEAD) is False
    assert provider.auto_approve() is False
    provider.mr.approve.assert_not_called()
```

</details>
