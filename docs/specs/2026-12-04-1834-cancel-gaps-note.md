# Cancel gaps: no progress note, and two limits stated

A design note, not a full spec: one settings line with its tests, and
sentences in the guides.

**Why.** Worked example (design, section 7, the round of 2026-12-04): a
push superseded a running review, the runner signalled the job about 50
seconds later, and by then pr-agent had posted its "Preparing review..."
note. The watchdog ended the round, and the note stayed: pr-agent 0.51.0
removes it only at the end of the run that posted it, so every round killed
after pr-agent starts leaves one. Two limits showed beside it. A round
superseded during its model call still publishes when the call ends before
the runner's signal, because pr-agent publishes the summary, the labels and
its record with no check of the merge request's head and has no hook for
one. And a push that changes only skipped paths is not reviewed, so an
instruction-file rule about such paths cannot fire on it.

**What.**

1. `base.toml` sets `publish_output_progress = false` under `[config]`.
   pr-agent then posts no progress note
   (`pr_agent/git_providers/gitlab_provider.py`, lines 2155-2157). The
   cost: the merge request shows nothing while a review runs, and the
   pipeline's running job is the only sign.
2. `docs/adoption.md` says so in "A cancel that stops the round", and says
   in "The docs-only skip" that a rule about skipped paths cannot fire on a
   push that changes only those, so a rule a pipeline job can test exactly
   belongs in such a job. The design's sections 7 and 12 and the drift test
   table of `docs/upgrade.md` follow.
3. No code for a check before publishing: only a wrapper around pr-agent's
   internals could add it. The limit stays stated in the guide, and the
   check is proposed to pr-agent's maintainers separately.

**How to switch it off.** A project sets `publish_output_progress = true`
under `[config]` in its `.pr_agent.toml` on the default branch: the later
layer wins (design, section 5.4), and pr-agent 0.51.0 does not reserve the
key for the host (`pr_agent/config_security.py`). It then gets the stale
note again whenever a round is killed.

**How it is proven.** `EXPECTED` in `tests/unit/test_base_toml.py` gains
the key. The drift tests `test_base_toml_applies.py` and
`test_installed_config.py` already hold, for every key of `base.toml`, that
the installed package knows it and puts its value in effect. A new drift
test, `tests/pinned/test_progress_note.py`, holds that the installed GitLab
provider's `publish_comment` creates no note for a temporary comment while
the setting is off and one while it is on, so it can fail in both
directions. On the first project that moves its pin, a reviewed round's
model call leaves no "Preparing review..." note on the merge request.
