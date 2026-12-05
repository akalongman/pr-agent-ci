Draft only, not posted to The-PR-Agent/pr-agent.

Title: /review publishes its summary for a head that moved during the model call

### Feature request

`/review` reads the diff, calls the model, and publishes. When a push lands during the model call, the run still publishes, and its summary replaces the persistent review although it describes a commit that is no longer the head. Between [the model call](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/commands/pr_reviewer.py#L931-L932) and [the publishing of the summary](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/commands/pr_reviewer.py#L986-L1096) nothing compares the reviewed head with the live one.

The other outputs of the same run already make that comparison. On GitLab:

- [`auto_approve`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/git_providers/gitlab_provider.py#L1759-L1788) pins the approval to the reviewed head and logs "Skipping auto-approval: the merge request revision changed since the review" (#4698). GitHub's [`auto_approve`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/git_providers/github_provider.py#L2816-L2840) does the same against the snapshot it loaded.
- [`get_relevant_diff`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/git_providers/gitlab_provider.py#L2787-L2807) refuses to anchor an inline finding when the latest diff version differs from the reviewed refs.
- [`resolve_outdated_inline_threads`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/git_providers/gitlab_provider.py#L2298-L2300) stops when [`_cleanup_revision_is_current`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/git_providers/gitlab_provider.py#L2243-L2263) says the merge request changed.

So after a push during the model call, a run withholds its approval and its inline anchors, and still publishes the summary and sets the review labels. I read this in the source at 0.51.0 (`e34269a`, also `main` today); I have not yet caught a run doing it.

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
