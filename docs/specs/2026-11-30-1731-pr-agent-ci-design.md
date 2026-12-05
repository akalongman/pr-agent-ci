# pr-agent-ci: a shared merge request reviewer on pr-agent 0.51

Status: design, second version. Written 2026-11-30. It replaces a first
version, which the owner approved, and carries the corrections of an
independent review (Codex, 2026-11-30). Section 12 lists what changed.

This document lives in `docs/specs/` of this repository. It was written in
the tsmulms project and copied here on 2026-12-01. The copy added the
outcomes of the trial on a tsmulms merge request
(`docs/trials/2026-12-01-1559-tsmulms.md`) to sections 5.6, 6 and 7. Two
bullets of 5.6 were corrected here on 2026-12-02, and on the same day 5.6
and 7 recorded what issue #1 of this repository settled and reported. On
2026-12-03 section 7 named a partial publish a cancel can still leave, and
said that for an `--init-user` install to last, `USE_INIT_USER` must be
set at install and at every upgrade. The last four lines of section 12
name those changes. The copy also rewords the few references to working
files that this repository does not hold. The rest is the text as it
stood in tsmulms.

## 1. Intent

Two things are wanted at once:

1. Move the merge request review job from pr-agent 0.50.0 to 0.51.0.
2. Make the review setup easy to adopt in the owner's other projects, first on
   gitlab.srv.ge or gitlab.com, later perhaps on github.com.

They are one piece of work because 0.51.0 makes most of the current custom
machinery unnecessary. What upstream now does itself never has to be ported.

### Worked example

Today, tsmulms carries the reviewer inside its own repository: 9 files under
`build/deploy/pr-agent/` (about 6,200 lines with the test harness), a 106-line
job file, a 383-line `.pr_agent.toml`, and 20 requirements in its
`ci-pipeline` spec. A second project that wants the same reviewer has to copy
all of it and then keep two copies in step.

After this work, tsmulms-frontend (the second project) adopts the reviewer
like this:

1. It has two CI variables: `ANTHROPIC_API_KEY` and `GITLAB_TOKEN`.
2. It writes its own `REVIEW.md` (the review rules of that project).
3. It replaces its current review job, which includes another reviewer's
   template from a `main` branch, with one job of about 15 lines that names
   one commit hash of the shared repository.

Nothing else is copied. To take a newer pr-agent later, the project changes
that one hash. tsmulms adopts it the same way and deletes its in-repo scripts.

## 2. Goals, non-goals, anti-goals

Goals:

- One public repository holds everything shared. A project pins it by one
  commit hash, in one place.
- Every project gets the same behaviour. Projects differ only in data: when
  the job runs, the instruction file, the paths that never need a review, the
  secrets that exist, and optional config overrides.
- Custom code is kept only where pr-agent 0.51.0 has no equivalent.
- tsmulms is the first consumer, so there is never a second copy to drift.
- The reviewer key chain is one removable step, so it can be deleted if
  upstream gains the feature.

Non-goals:

- A GitHub implementation. The design names the seam (section 5.9); nothing
  for GitHub is built until a GitHub project is named.
- Providers other than Anthropic for the key chain.
- A change of review model. The models stay as tsmulms pins them today.
- A move to a command-line agent handler with a subscription login
  (`pr-agent-cli-handlers`). The owner ruled "not now" on 2026-11-30. The
  parked tsmulms note for it stands. Such a move would replace the
  requirements line, the command in `run.sh` and the key chain step.
- A webhook server or comment commands. The reviewer stays a pipeline job.
- Feature switches. There is no "light" mode.

Anti-goals (a result that works but is still a failure):

- A wrapper that again depends on pr-agent's log wording or other internals,
  so that every pr-agent release needs marker upkeep.
- A missed review that looks like a clean one. Whenever something cannot be
  decided, the job reviews.
- A shared component that a project can only pin by a movable name (a branch
  or a tag), since the job holds API keys and a forge token.

## 3. Constraints

- gitlab.srv.ge and gitlab.com are separate instances. `include: project:`
  and CI components resolve only inside one instance, so they cannot be the
  delivery route.
- The tsmulms runner is a shell executor with `python3`. gitlab.com's shared
  runners are Docker executors. One install path must work on both.
- pr-agent is installed from PyPI at a pinned version, never from a git
  reference (an existing rule of the tsmulms job, kept). tsmulms pins the
  version only. The shared repository adds a hash for every package it
  installs, which is new: it holds the keys of every adopting project.
- pr-agent reads a project's `.pr_agent.toml` from that project's default
  branch. A merge request cannot retune its own review through that file.
- The shared code runs with the Anthropic keys and a forge token of every
  project that adopts it.
- tsmulms changes go through its OpenSpec workflow. The new repository
  follows a written design and a written plan.

## 4. Approaches considered

1. **Upstream only.** The shared repository holds a base config and a short
   job. No code of ours. Loses the key overflow chain.
2. **Upstream plus the key chain (chosen).** As 1, and the key probe and
   selection survive as one forge-neutral step. Chosen because the key chain
   is the only behaviour pr-agent truly lacks, it exists because budgets ran
   out twice in November 2026, and it never touches pr-agent internals, so it
   costs almost nothing to carry across pr-agent releases.
3. **Extract the full current harness.** Keeps every current guarantee,
   including a failed job on a degraded review. Rejected: it keeps the
   forge-bound note scripts, needs a GitHub twin later, and keeps the marker
   upkeep on every pr-agent release.

Also considered: contributing the key chain to pr-agent instead of carrying
it. The code would be smaller there (the fallback loop already walks
model and deployment pairs), but no upstream issue or pull request asks for
it, the project is before its 1.0 and has said it prefers work aligned with
what exists, and a merged change still waits for a release on PyPI. It is
kept as a side track (section 9), not a dependency.

Existing third-party tools were searched for (a GitLab component or template
for pr-agent, a wrapper with key failover). None worth adopting was found.

The owner's earlier tool, `akalongman/universal-ai-reviewer`, is a different
reviewer (its own prompts and provider clients, not pr-agent), so it is not a
base for this work. tsmulms retired it; tsmulms-frontend still includes its
template from the `main` branch.

## 5. Design

### 5.1 The shared repository

Public, on GitHub, proposed name `akalongman/pr-agent-ci`, MIT licence like
its sibling `pr-agent-cli-handlers`. Proposed layout:

| Path | Purpose |
|---|---|
| `bootstrap.sh` | The one file a project fetches. Checks the pin and the runner's tools, downloads the rest of the repository at the same commit into a private directory, runs `run.sh`, and removes that directory, which it alone created |
| `run.sh`, `review.sh` | The run sequence of section 5.3: `run.sh` up to the install, `review.sh` from the key choice on |
| `examples/gitlab-job.yml` | The job a project copies. It is tested, so the guide cannot drift from what works |
| `requirements.txt` | pr-agent with the `gitlab` extra, pinned with hashes. The pr-agent version lives here and nowhere else |
| `base.toml` | The shared pr-agent configuration (section 5.4) |
| `keychain/` | The reviewer key probe and selection (section 5.5) |
| `skip/` | The docs-only skip decision and the reader of pr-agent's record (section 5.6) |
| `tests/` | Section 5.10 |
| `docs/` | Adoption guide, upgrade procedure, this design |

### 5.2 What a project provides

A job in its own pipeline. The project owns when the job runs (stage, rules,
runner). The shared repository owns what runs.

```yaml
pr_agent_review:
  stage: review
  image: python:3.14            # a shell runner ignores this line
  needs: []
  allow_failure: true
  interruptible: true
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
  variables:
    REVIEWER_REF: "<40-character commit hash of pr-agent-ci>"
    REVIEW_SKIP_PATHS: "openspec/* *.md"
  script:
    - bootstrap="$(curl -fsSL "https://raw.githubusercontent.com/akalongman/pr-agent-ci/$REVIEWER_REF/bootstrap.sh")"
    - bash -c "$bootstrap"
```

The script is downloaded into a shell variable and run only after the
download succeeded: the runner runs the job's script under errexit, so a
failed or cut-off download fails the assignment and nothing runs. No file is
written, so nothing is left behind on a shell runner. A fetch piped straight
into a shell can run a script that was cut off mid-transfer, and a failed
download can end green with nothing reviewed.

The contract, complete:

| Name | Kind | Required | Meaning |
|---|---|---|---|
| `REVIEWER_REF` | job variable | yes | Commit hash of the shared repository. `bootstrap.sh` refuses anything that is not a 40-character hash |
| `REVIEW_INSTRUCTIONS` | job variable | no, default `REVIEW.md` | Path of the project's review rules, relative to the repository root, read from the merge request's own branch. It must be a regular file inside the checkout: a symbolic link, an absolute path, a path with `..` or a file holding a NUL byte fails the job |
| `REVIEW_INSTRUCTIONS_MAX_BYTES` | job variable | no, default `24000` | Size cap of that file. A larger file fails the job before anything is installed. The cap itself is at most 131038: the text reaches pr-agent in one environment variable, and Linux refuses to start a program whose single environment string, name and terminating byte included, passes 131072 bytes |
| `REVIEW_SKIP_PATHS` | job variable | no, default empty | Path patterns that never need a review on their own. Empty means every push is reviewed |
| `ANTHROPIC_API_KEY` | secret | yes | Primary reviewer key |
| `ANTHROPIC_API_KEY2`, `ANTHROPIC_API_KEY3` | secret | no | Overflow keys, each of a separate Anthropic organization |
| `GITLAB_TOKEN` | secret | yes on GitLab | Token the reviewer posts with |
| `.pr_agent.toml` at the repository root | file | no | Overrides of `base.toml` for this project, read by pr-agent from the default branch |

There is no `include`, so there is no second place that must name the same
version.

### 5.3 Run sequence

1. Refuse to run with shell tracing on (it would print secret values).
2. Pre-flight: the required secrets are present, any two configured reviewer
   keys differ, the instruction file exists and is within its cap. Print
   sha256 prefixes of the secrets and the instruction file, never values.
3. Skip decision (section 5.6). A skipped round ends here, green, with no
   install, no key probe and no model call.
4. Create a fresh virtual environment and install `requirements.txt` from
   the downloaded commit, with hash checking and from prebuilt packages only
   (a source build would pull build tools that no hash covers). The
   installer runs without the reviewer keys and the forge token in its
   environment. The pip cache directory is the project job's to cache.
5. Key chain (section 5.5): choose the key for this round.
6. Export pr-agent's settings: the provider, the forge URL and token, the
   path of `base.toml` as the external configuration, the instruction file's
   text as the reviewer's extra instructions.
7. Run `/review` once. The job's exit status is pr-agent's.

There is no `/improve` step: from 0.51.0 it only runs `/review` again.

Every Python process the job starts runs in Python's isolated mode, so
neither the reviewed checkout nor an inherited `PYTHONPATH` can supply a
module. The job runs only in a merge request pipeline. In a merged-results
or merge-train pipeline the checkout is a synthetic merge commit, so no skip
is decided there and the round is reviewed.

### 5.4 Configuration layering

pr-agent 0.51.0 merges settings in this order, later layers winning:

```
pr-agent defaults < external config (base.toml) < project .pr_agent.toml < environment
```

- `base.toml` is given to pr-agent as a local file path through
  `PR_AGENT_EXTRA_CONFIG_URL`. It is part of the fetched commit, so it is
  pinned by the same hash and needs no second download.
- It starts from tsmulms's current `.pr_agent.toml` (models, adaptive
  thinking, token budgets, reviewer flags, GitLab publishing, prompt
  caching), adapted to 0.51.0: `propagate_tool_errors` becomes
  `propagate_command_errors`, the removed suggestion keys go,
  `skip_unchanged_diff` is turned on, `persistent_finding_state` is left at
  upstream's default (on), and `committable_code_suggestions` stays on so
  inline findings keep their apply button.
- The environment layer is reserved for what must not be overridden by a
  project file or what pr-agent accepts only from its host: the provider,
  the secrets, the instruction text.
- tsmulms's own `.pr_agent.toml` shrinks to real overrides, or disappears if
  it has none.

### 5.5 Reviewer key chain

Kept from tsmulms, because pr-agent has model fallback but no key fallback.

- Before pr-agent starts, the primary key is probed with a one-token request.
  If its budget is exhausted, the overflow keys are tried in order. An
  overflow key that is unset, exhausted or rejected is passed over. The first
  key that reads usable or inconclusive takes the whole round.
- The chosen key is exported to pr-agent, and the keys not chosen are removed
  from the environment pr-agent runs in, so the third-party process can read
  one key only. The job log names the class of every key it probed, by
  role (primary, secondary, tertiary, in the order of the three
  variables), never by value.
- The step is self-contained: it reads the three key variables, writes the
  chosen key into the environment of the next step, and nothing else depends
  on it. Deleting it leaves a working reviewer on the primary key.
- It posts nothing to the merge request. Today's key notice note is not
  carried over (see 5.7).

### 5.6 Docs-only skip

A push that changes only paths matching `REVIEW_SKIP_PATHS` is not reviewed.
The instruction file itself always counts as reviewable.

- The comparison base is the last commit pr-agent reviewed cleanly. With
  `skip_unchanged_diff` on, pr-agent 0.51.0 keeps that commit in a hidden
  record note on the merge request, written only after a clean run. A small
  read-only helper finds that note and reads the commit from it.
- The reviewed commit is the base only while the merge request's diff base
  is one of its ancestors. A merge of the target branch into the source
  branch moves the diff base past it: on a merge request of the first
  adopting project, GitLab gave the target branch's head as the diff base
  of the push that carried such a merge (issue #1, section 7).
  Such a merge can keep the source's version of a file the target changed:
  the delta since the reviewed commit then shows no code while the merge
  request's diff does. When the diff base has moved past the reviewed
  commit, the merge request's diff decides. The merge commit check of the
  next bullet, proven live in the trial (job 49507), does not depend on
  whether the diff base moves. Without a diff base the round is reviewed.
- A merge commit between the chosen base and the head means the round is
  reviewed, whatever GitLab reports as the diff base. GitLab does move the
  diff base after such a merge, and the pipeline sees the moved value: in
  issue #1 the round that followed the merge logged the target branch's
  head as its diff base, and this check reviewed it. The check rests on
  git's own history, not on either.
- Either base counts only when it is an ancestor of the head in the
  checkout's own history. A shallow clone can hold an old diff base behind
  its cut-off; the merge check cannot see past the cut-off, so such a round
  is reviewed.
- The helper trusts only a note written by the reviewer's own account.
  Otherwise a commenter could forge a record and suppress a review. It
  picks the note pr-agent itself would pick (the newest one carrying the
  record's identity line) and looks no further when that note holds no
  review record.
- The record also names the target branch it was written for. It counts
  only while the merge request still targets that branch: after a retarget
  the same head can hide a different, unreviewed diff.
- The changed files are listed with rename detection off. With it on, a code
  file moved to a path that needs no review would show only its new name.
- A push that changes nothing since the reviewed commit is not skipped by
  us. It goes to pr-agent, whose own unchanged check ends it without a
  review. The install and the one-token key probe still run in such a
  round, since both come before pr-agent starts (5.3).
- If there is no usable record (first round, rewritten history, a retarget,
  unreadable notes, a record format this version cannot parse), the base is
  the merge request's diff base, so the whole merge request diff decides.
  If that is unusable too, the round is reviewed.
- A merge request that is docs-only as a whole is never reviewed. To force a
  review, set `REVIEW_SKIP_PATHS` to `/`, a pattern no path matches, until a
  round is reviewed. If pr-agent's own unchanged check then ends the round,
  also delete the reviewer's record note, which clears that check, and run
  again with `/` still set.
- pr-agent's own `[ignore]` filter is deliberately not used for this. It
  would also hide those files from the reviewer, and tsmulms has a review
  rule that needs to see `openspec/` files.

This helper is the only forge-bound code in the design (one GitLab notes
read).

### 5.7 Failure visibility

- A failed review makes the job fail: the pr-agent command line exits
  non-zero, and with `propagate_command_errors` on it does so for a partial
  result too.
- pr-agent keeps one failure notice on the merge request and removes it after
  the next successful review.
- When the key chain finds no usable key, the job does not stop early. It
  runs pr-agent on the primary key, so that pr-agent's own failure notice
  appears on the merge request and the job fails through the normal path.
- A degraded but published review (a pruned diff, an answer from the fallback
  model) no longer fails the job. pr-agent states it inside the review
  comment (a fallback note, coverage warnings).

Three things are separate observations and none implies another: the job's
status, whether a review was published, and whether pr-agent wrote a new
record. pr-agent's record and its failure notice are best effort: each needs
a working publish and a verified author. One case ends green with nothing
reviewed: a merge request that matches one of pr-agent's own ignore lists.
`base.toml` empties the title list, the other five lists and the label
allowlist `include_pr_labels` (which, once set, skips every merge request
without one of its labels) are empty in 0.51.0, and a test fails at upgrade
time if a later release fills one.

### 5.8 Instructions

The instruction file is read from the merge request's own branch and passed
as the reviewer's extra instructions, as tsmulms does today, so a branch that
edits the rules is reviewed against its own edits. The text reaches pr-agent
unchanged except that newlines at its very end are dropped and one newline
is put before it. pr-agent reads its environment through dynaconf, which
retypes a value that parses as TOML (`true` becomes a boolean, a quoted
string loses its quotes); a value that starts with a newline is taken
verbatim, except a text that is exactly `True` or `False`, which comes back
lowercased. pr-agent 0.51.0 also turns dynaconf's directives off when its
command line starts (`AUTO_CAST_FOR_DYNACONF=false`); a release that
stopped doing so would let a leading `@format {env[...]}` copy a secret
into the text, which the newline prevents as well. A test against the
pinned package checks both, so a change shows at upgrade time. pr-agent's own context
file feature (`repo_context_files`) reads the default branch only and is
switched off in `base.toml`, so the rules are not sent twice.

### 5.9 The GitHub seam (not built)

Three places would change for GitHub: where `run.sh` reads the pull request
coordinates and the token from, the `github` extra in the requirements, and a
GitHub twin of the record reader in 5.6. The key chain, the pre-flight, the
skip decision and `base.toml` are forge-neutral.

### 5.10 Tests in the shared repository

- The key chain's existing cases, carried over.
- The skip decision: pattern matching, base selection, every fall-through to
  "review".
- Two checks that run against the pinned pr-agent package, so drift shows at
  upgrade time and not in a project's pipeline:
  - every key in `base.toml` exists in the installed package's own default
    configuration (0.51.0 silently ignores a renamed key);
  - a record produced by the installed package's own formatter is parsed by
    the helper of 5.6.
  - the five ignore lists `base.toml` leaves alone and the label allowlist
    `include_pr_labels` are empty in the installed defaults (5.7).
- Shell linting.

No test hook lives in the shipped scripts. Tests replace `curl`, `git` and
`python3` with recording stand-ins on the search path, and a stand-in refuses
any call it was not told to expect, so the real command line is under test.

These replace the 2,708-line harness and the log-marker tables in tsmulms.

### 5.11 What the pin does and does not protect

A commit hash fixes the content that runs. It does not prove where the commit
came from: GitHub also serves a fork's commits under the parent repository's
download addresses, so a hash can name code that was never on the shared
repository's own branch. `bootstrap.sh` checks the form of the hash only.

This adds no new power to anyone. Whoever can push a branch to a project can
already edit that project's job and run any code with its secrets, as with
every CI job that holds unprotected variables. The adoption and upgrade guide
says so, and tells the person who moves the hash to take it from the shared
repository's default branch.

The same boundary covers what the job inherits. A variable set on the
project, its group or the runner reaches the job, `PR_AGENT_CONFIG_BRANCH`
among them, which pr-agent honours and the trial uses. The guide also warns
that GitLab's debug logging of a job prints every variable, the secrets
included, before any script of ours runs.

### 5.12 Upgrading pr-agent later

One commit in the shared repository: new pin and hashes, tests green, a trial
round on a real merge request by pointing one branch's `REVIEWER_REF` at the
candidate commit. Each project then moves its own hash when it chooses.

## 6. What changes for tsmulms

"Replaced" means pr-agent now gives the same guarantee. "Changed" means the
behaviour differs in the way described. "Kept" means our code survives.

| Today | After | Status |
|---|---|---|
| `/review` then `/improve` | `/review` once, findings inline with a suggested fix | Changed |
| Continuity digest built from merge request discussions: an author's reply to a finding is enough to stop it returning | pr-agent's persisted finding state. A finding stays dismissed only once a person has resolved its thread. A reply that leaves the thread open does not dismiss it: the finding is repeated in its earlier wording | Changed (accepted by the owner on 2026-11-30, to be confirmed in the trial). Confirmed in the trial, row "3, open" |
| A fixed finding's thread is cleaned up on every round | Not on a round without new findings: the thread of a finding fixed in such a round stays open after that round (trial row "3, fixed") | Changed, measured in the trial |
| Hidden last-reviewed marker note | pr-agent's own record note | Replaced |
| Docs-only skip | Same rule, base read from pr-agent's record | Kept |
| Key probe and overflow | Same | Kept |
| Key notice note on the merge request | pr-agent's failure notice | Changed |
| Job fails on a degraded review | Job stays green, the review comment says so | Changed |
| Log-marker scan and package self-check | Gone | Removed |
| Pre-flight gate | Same checks | Kept |
| Open merge requests at the switch | Their old marker notes are ignored, so the first round of each judges its whole diff (a docs-only merge request is still skipped) | One-time effect |

Touch points of the tsmulms change (for its own OpenSpec proposal):
`build/deploy/gitlab/review.yml`, everything under `build/deploy/pr-agent/`,
`.pr_agent.toml`, the `ci:pr-agent-test` composer script,
`tests/Unit/Conformance/PrAgentHostOnlyKeyDeliveryConformanceTest.php`, the
review section of `docs/dev/developer-guide.md`, the `ci-pipeline` row in
`CLAUDE.md`, the merge request review command file, a comment in
`bin/check-spec-requirement-loss.sh`, and about 20 requirements of
`openspec/specs/ci-pipeline/spec.md`, most of which shrink to what tsmulms
itself configures.

## 7. Facts this design rests on that were not yet proven when it was written

Each was read in the 0.51.0 documentation or source at the release tag. When
this was written, none had been run, and 0.51.0 was not on PyPI, which
blocked the trial. Each row names what happens if the trial disproves it.

The trial has since run on a tsmulms merge request, and its record,
`docs/trials/2026-12-01-1559-tsmulms.md`, gives the evidence. The last
column gives each row's state there, with the record's row names in quotes:
settled (the evidence shows the assumption holds), failed (it does not, and
the fallback of the column before applies), or inconclusive (the round ran,
but its evidence cannot decide).

| # | Assumption | If it fails | Trial outcome |
|---|---|---|---|
| 1 | `/review` posts inline findings with apply buttons on GitLab under the current publishing keys | Tune the GitLab keys in `base.toml` | Settled (row 1) |
| 2 | A command-line run on GitLab writes the unchanged-diff record, and the record carries the reviewed commit | Carry our own marker note (read and write, about 100 lines) | Settled (row 2). The skip read the record and skipped a Markdown-only push (row "2, skip", settled). Row "2, merge": settled for the merge commit check; whether GitLab moves the diff base after a merge of the target is inconclusive, since the target branch never moved. Issue #1 has since settled it (below) |
| 3 | Persisted finding state stops a later round from re-raising answered findings, and its authorship check passes with a project token | Carry the continuity digest | Settled (rows 3 and "3, open") |
| 4 | With every key unusable, pr-agent posts its failure notice and exits non-zero | Stop early in the key chain and fail the job with the log line only | Settled, run with a rejected key (row 4) |
| 5 | The environment overrides the project file, and a local path works as the external configuration | Deliver `base.toml` settings as environment variables | Settled (row 5) |
| 6 | The thinking configuration is live for both pinned models at 0.51.0 | Fix the config before any project adopts | Settled (row 6) |
| 7 | Inline finding threads do not block a merge that requires resolved threads more than today's threads do | Adjust thread settings, or document the resolve step | Failed in one case: a fixed finding's thread stays open after a round without new findings (row "3, fixed"). Fallback taken: the resolve step is documented in `docs/adoption.md` |
| 8 | pr-agent runs correctly under Python's isolated mode | Use the narrower option the tsmulms job uses today and clear `PYTHONPATH` by hand | Settled (row 8) |
| 9 | Every package of the requirements has a prebuilt package for Python 3.12 to 3.14 | Build the missing one in a separate, hash-checked step | Settled (row 9) |

An exhausted budget cannot be staged, so row 4 is tried with a rejected key
and says so. The current pr-agent order of settings in 5.4 is the order of
this deployment: an installation that also uses group settings repositories
has more layers.

One check could not be run in the trial: cancelling a running job on the
shell runner and listing its temporary directory afterwards, which needs a
shell on the runner host.

Issue #1 of this repository (2026-12-02) brings evidence from the first
adopting project: a self-managed GitLab, the job of `docs/adoption.md` with
`interruptible: true`, a shell runner (GitLab Runner 19.6.1), and
pr-agent-ci at commit `5bc82740e414` (pr-agent 0.51.0). It settles both
facts left open above and reports a defect:

1. **A merge of the target moves the diff base** (row 2). On a merge
   request whose source branch merged its target branch, GitLab's merge
   request versions API gave the old fork point as `base_commit_sha` for
   every push before that merge, and the target branch's head of the time
   for the push that carried it. The round that followed logged
   `decide_skip.py: REVIEW: merge commit <hash> is in the history since the diff base <target head> (no reviewed commit)`,
   so the pipeline saw the moved diff base, and the merge commit check
   reviewed the round (5.6).
2. **A cancelled job leaves no download directory on a shell runner** (the
   check above). A push cancelled a running review during pr-agent's model
   call. About twenty minutes later the runner host held no `tmp.*`
   directory in the system's temporary directory (the runner's service has
   no private one, and its configuration sets no `TMPDIR`) or in any build
   directory's `.tmp`, no download of pr-agent-ci under the runner user's
   home directory or in the system's persistent temporary directory, and
   no running pr-agent.
3. **A cancelled round ran to the end and published** (a defect). After the
   runner logged `Session terminated, killing shell... ...killed.`,
   pr-agent went on: about 25 seconds later it set the review labels,
   published the review summary and wrote its record, all for the commit
   the newer push had superseded. Had it finished after the newer round,
   the merge request would have shown the superseded summary as current,
   and the record would have named the older commit, which for the skip is
   the safe direction: the next round compares from further back and
   reviews more. The cancelled round's model call is spent in full either
   way.

The cause of item 3, read in the source of GitLab Runner v19.6.1 and of
util-linux `su` v2.39.3 (the log line is util-linux su's text; the host's
version was not seen):

- GitLab's Linux package installs the runner's service with `--user`
  unless `USE_INIT_USER` is set at install and again at every upgrade
  (`packaging/root/usr/share/gitlab-runner/post-install`, lines 97-103;
  below). That flag puts `--user` on the runner's command
  (`commands/service_linux.go`, line 10). With a user set, the shell
  executor starts each job's script as
  `su -s /bin/bash <user> -c "bash -l"` (`shells/bash.go`, lines 504-525,
  with the login shell of `executors/shell/shell.go`, lines 168-171; the
  user reaches it through `commands/multi.go`, lines 119 and 432,
  `common/build.go`, line 1762, and `executors/shell/shell.go`, lines
  31-34).
- A cancel ends the context of the job's script (`common/build.go`, lines
  1014-1019), and the shell executor then sends SIGTERM to the process
  group it started (`executors/shell/shell.go`, lines 124-132;
  `helpers/process/killer.go`, lines 66-77;
  `helpers/process/killer_unix.go`, lines 21-33 and 46-52;
  `helpers/process/job_unix.go`, lines 16-19 and 36-40). That group holds
  `su` alone, because `su` runs its child, the job's shell, in a session
  and group of its own (`setsid()`, `login-utils/su-common.c`, lines
  1217-1218 and 1268-1272).
- `su` catches that SIGTERM (`su-common.c`, lines 508-518), prints
  `Session terminated, killing shell...`, sends SIGTERM to the job's shell
  only, waits 2 seconds, kills it with SIGKILL and prints ` ...killed.`
  (lines 618-631). The job's shell leads the group its descendants run
  in, `bootstrap.sh` and pr-agent among them, and nothing signals the rest
  of that group.

The fix is in `bootstrap.sh`. Before it downloads anything, it starts a
watchdog that records the job's process group and the start time of the
group's leader, and checks every 2 seconds that the leader is still that
process. When the leader is gone, it sends SIGTERM to the whole group,
pr-agent included, the signal the runner itself sends when no `su` stands
between them, and `bootstrap.sh`'s exit trap removes the directory. With
the 2 seconds `su` waits, the round is signalled within about 4 seconds of
the runner's SIGTERM to `su`; what pr-agent publishes within that time
still lands. pr-agent 0.51.0 sets the review labels while it prepares the
review, before it publishes the summary (`set_review_labels` in
`pr_agent/commands/pr_reviewer.py`), so a SIGTERM that lands between the
two leaves the superseded round's labels beside the previous summary until
the next round that runs a review replaces them. When the
watchdog cannot read the leader as alive (without `/proc`, or with a
leader that has already exited), it does not start, and the job log says
so in one line starting `bootstrap.sh: no watchdog`.

Those 4 seconds start when the runner signals `su`, not at the cancel. The
runner learns that a job was cancelled from the `Job-Status` header of
GitLab's answer to a log upload or a job update (`lib/api/ci/runner.rb` of
GitLab v19.6.2, lines 285 and 358; `network/remote_job_state_response.go`
of GitLab Runner v19.6.1, lines 13, 16 and 39-41). One loop sends both and
wakes once per interval (`network/trace.go`, `watch` and
`incrementalUpdate`, lines 440-454 and 279-306): 3 seconds until GitLab
names another (`common/consts.go`, line 54), then the value of the
`X-GitLab-Trace-Update-Interval` header of the upload's answer
(`runner.rb`, line 360), which is the instance setting
`ci_job_trace_update_interval`, 60 seconds by default, or
`ci_job_trace_update_interval_when_being_watched`, 3 seconds by default,
while someone has the job's log open (`lib/gitlab/ci/trace.rb`, lines
128-134; `app/models/application_setting.rb`, lines 76-79). A wake with no
new output reports only when the last report is more than 30 seconds old
(`trace.go`, lines 372-378; `common/consts.go`, line 57), which every
60-second wake is. So with the default settings a cancelled round runs on
for up to about 60 seconds before the runner signals `su`. The runner's
`FF_USE_DYNAMIC_TRACE_FORCE_SEND_INTERVAL`, off by default
(`helpers/featureflags/flags.go`, lines 191-192), makes that age four
times the interval, and never under 30 seconds
(`trace.go`, lines 365-367), so with it on a round that
prints nothing during its model call would learn of a cancel later still;
this was read, not run. An instance administrator can lower
`ci_job_trace_update_interval`, to 3 seconds at the least
(`app/models/application_setting.rb`, lines 76 and 660-667). That shortens
the wait only down to the 30-second age above for a round that prints
nothing, and a review round prints nothing during pr-agent's model call:
three finished rounds on the second adopting project (2026-12-04) logged no
line between the start of pr-agent's model call
(`Using adaptive thinking ...`) and the first line of publishing, for 58,
149 and 319 seconds. Since the runner counts each interval from its last
report (`trace.go`, lines 374, 396 and 440-445), the wait becomes the first
multiple of the setting that reaches 30 seconds: about 30 seconds for 30,
15, 10, 6, 5 or 3, 40 for 20, and under 40 for any setting of 10 or lower;
with the flag on, four times the setting, or 30 to 35 seconds for 7 or
lower. This too was read, not run.

Seen on the second adopting project (2026-12-04; GitLab 19.6.2, GitLab
Runner 19.6.1, both settings at their defaults, pr-agent-ci at commit
`d4e873dc562b`; job 50272): a push superseded a round about 14 seconds
after its job started. The job log shows
`Session terminated, killing shell...` 63 seconds after the job started,
the runner's second wake, about 50 seconds after the push. By then the
round had installed pr-agent and started it. About 2.5 seconds after that
line pr-agent logged `Reviewing PR`, posted its "Preparing review..."
progress note and began its model call, and 4.5 seconds after the line the
watchdog's SIGTERM ended the round, before any review. The progress note
stayed on the merge request: pr-agent 0.51.0 removes it at the end of the
run that posted it (`pr_agent/commands/pr_reviewer.py`, lines 910-912 and
1117-1121) and keeps its handle in that process only
(`pr_agent/git_providers/gitlab_provider.py`, lines 2183-2186 and
3000-3011), so a killed run leaves it and no later round removes it.

Since then `base.toml` sets `publish_output_progress = false`, so pr-agent
posts no progress note (`pr_agent/git_providers/gitlab_provider.py`, lines
2155-2157) and a killed round leaves none. The note
`docs/specs/2026-12-04-1834-cancel-gaps-note.md` holds the reasons and the
two limits left as they are.

A runner installed with `--init-user` instead of `--user` has no `su` in
the way: that flag names the user in the service's unit file and adds no
`--user` to the runner's command (`commands/service.go`, lines 214-217;
`commands/service_linux.go`, lines 10-11), so the runner's own SIGTERM
reaches every process of the job. GitLab's package installs it that way
when `USE_INIT_USER` is set, which its post-install script calls the fix
for [issue 37000](https://gitlab.com/gitlab-org/gitlab-runner/-/issues/37000).
For an `--init-user` install to last, `USE_INIT_USER` must be set at
install and at every upgrade: on Debian and Ubuntu that script runs again
at every upgrade, the RPM package's hook calls it with no condition, and a
run without the variable installs the service with `--user` again. The
item "A cancel that stops the round" of `docs/adoption.md` cites the
source.

## 8. Delivery order

1. Create the repository with a working `bootstrap.sh`, `run.sh`,
   `base.toml` and the key chain (protect its default branch before the
   first push).
2. Trial on a real tsmulms merge request, from a branch whose job points at
   that repository. Settle the seven rows of section 7. The default branch's
   `.pr_agent.toml` is still written for 0.50.0 (it switches the persisted
   finding state off, among others) and would mix into the trial, so the
   trial branch carries the slimmed file and its job sets
   `PR_AGENT_CONFIG_BRANCH` to that branch's fixed name. That setting is for
   the trial only: the permanent job never sets it, since it moves trust from
   the default branch to the named one. The default branch is not touched
   before step 4.
3. Harden: tests, adoption guide, upgrade procedure.
4. tsmulms: one OpenSpec change that switches the job over, deletes the
   in-repo scripts and rewrites the spec. The upgrade to 0.51.0 and the move
   happen together, after the trial has run the new setup on real merge
   requests.
5. tsmulms-frontend adopts, replacing its include of
   `universal-ai-reviewer`. It is on the same instance as tsmulms, so it
   removes a live risk (a reviewer fetched from a movable branch while
   holding the group's key) but tests nothing new.
6. A project on gitlab.com adopts third. That is the first run on a Docker
   runner.

### What approval of this design covers

Approval covers writing the implementation plan, nothing outward. Each of
these needs its own go-ahead when its turn comes: creating the public
repository, any push, opening a merge request in tsmulms or
tsmulms-frontend, and posting the upstream issue.

## 9. Side track: proposing key fallback upstream

Draft an issue for pr-agent that proposes key fallback as an extension of its
existing fallback chain, for the owner to post. Nothing is posted without the
owner's approval of the exact text. If upstream accepts and releases it, the
key chain step of 5.5 is deleted.

## 10. Calls made without asking

- The key chain posts nothing to the merge request, and an all-keys-unusable
  round runs pr-agent anyway so that its notice appears (5.5, 5.7).
- The record reader trusts only the reviewer account's own note (5.6).
- `REVIEW_SKIP_PATHS` defaults to empty (5.2).
- tsmulms's tuned values become the shared defaults in `base.toml` (5.4).
- pr-agent's context file feature stays off (5.8).
- The new deterministic risk checks of 0.51.0 stay at upstream's default (on).
- The switch and the upgrade land in one tsmulms change (section 8).
- The keys not chosen are hidden from pr-agent (5.5). This takes up a parked
  hardening note of tsmulms.
- The pin is checked for form only, and its limit is documented (5.11).
- The trial reads its config from the trial branch (section 8).

## 10a. Decided by the owner on 2026-11-30

- Approach 2 of section 4, with the upstream proposal as a side track.
- The shared repository is public.
- The docs-only skip is kept, with its base read from pr-agent's own record
  (5.6).
- The command-line agent handler is not part of this work (section 2).
- tsmulms-frontend is the second project (section 8).

- Decided on 2026-11-30 after the independent review: the corrections of section
  12 are taken; `PR_AGENT_CONFIG_BRANCH` stays usable; the weaker continuity
  of section 6 is accepted and measured in the trial; the rename defect in
  the live tsmulms job is left to the migration, which deletes that script.

## 11. Left to the builder

- The language and internal layout of the key chain and the skip helper
  (the current probe is Python with the standard library only).
- The exact pattern syntax of `REVIEW_SKIP_PATHS`.
- How `bootstrap.sh` downloads the commit (an archive download is enough).
- The shared repository's own CI.
- Whether implementation plans are kept out of the public repository's
  history.

## 12. Changed since the first version

Each line names the review finding it answers.

- The job downloads `bootstrap.sh` to a file and then runs it (5.2).
  Finding 1.
- No test hook in shipped scripts, and Python runs in isolated mode (5.3,
  5.10). Finding 2.
- The record counts only for the target branch it names, and an unchanged
  head goes to pr-agent (5.6). Finding 3.
- Changed files are listed with rename detection off (5.6). Finding 4. The
  same defect is in the live tsmulms job and leaves with it.
- The instruction text loses only its trailing newlines, and the path must
  be a regular file inside the checkout (5.2, 5.8). Findings 5 and 7.
- Packages install from prebuilt files only, with the secrets out of the
  installer's environment (5.3). Finding 8.
- The record note is chosen as pr-agent chooses it (5.6). Finding 11.
- `bootstrap.sh` owns the download directory and removes it (5.1). Finding
  19, the one decision the reviewer reopened.
- Merged-results pipelines are reviewed without a skip decision (5.3).
  Finding 20.
- Section 6 states the weaker continuity, and 5.7 separates job status,
  published review and record. Findings 21 and 22.
- Section 7 gains rows 8 and 9.
- How to force a review, and what a docs-only merge request gets (5.6).
  Finding 10.
- The key log names roles, as the carried-over code does (5.5). Finding 16.
- The job keeps the downloaded script in a variable instead of a temporary
  file, so a shell runner keeps no file per job (5.2). The owner, 2026-11-30,
  after the review of the job example.
- The key probe carries no test-only variable: its tests run a copy with the
  endpoint, timeout and retry pause replaced (5.10). The owner, 2026-11-30.
- The reviewed commit is the skip base only while the diff base is its
  ancestor, so a merge of the target that keeps the source's version of a
  changed file is reviewed (5.6). The owner, 2026-11-30, after the skip
  decision's review.
- The instruction text gets one leading newline, so pr-agent's settings
  loader does not retype it, and would not evaluate a directive if a
  release turned directives back on (5.8). The owner, 2026-12-01,
  after the run sequence's review.
- A merge commit since the skip base means the round is reviewed, so the
  merge case no longer rests on how GitLab computes the diff base (5.6).
  The owner, 2026-12-01.
- The label allowlist `include_pr_labels` joins the lists that must stay
  empty upstream (5.7, 5.10). The owner, 2026-12-01.
- The instruction file's size cap is at most 131038 bytes, since the text
  reaches pr-agent in one environment variable and Linux refuses a single
  environment string over 131072 bytes (5.2). The owner, 2026-12-01.
- At the copy into this repository (2026-12-01), sections 6 and 7 record
  the trial's outcomes (`docs/trials/2026-12-01-1559-tsmulms.md`), and 5.6
  marks as unchecked whether a merge of the target moves the diff base.
- In this repository (2026-12-02), 5.6 says that a round pr-agent's own
  unchanged check ends still runs the install and the key probe, since both
  come before pr-agent, and forces a review with the value `/` instead of an
  empty `REVIEW_SKIP_PATHS`, the method `docs/adoption.md` gives (GitLab's
  CI/CD variables page does not say that a variable with an empty value is
  saved and reaches the job), with `/` still set for the run after the
  record note is deleted. The owner, 2026-12-02.
- In this repository (2026-12-02), from issue #1: 5.6 and section 7
  record that a merge of the target moves the diff base and that the
  pipeline sees the moved value, and section 7 that a cancelled job left
  no download directory on a shell runner. Section 7 also records that a
  cancelled round ran to the end and published, its cause in GitLab
  Runner and `su`, the watchdog `bootstrap.sh` gained against it, and the
  runner install that avoids `su`. The owner, 2026-12-02.
- In this repository (2026-12-03), section 7 names the partial publish a
  cancel can still leave: pr-agent sets the review labels before it
  publishes the summary, so a SIGTERM between the two leaves the
  superseded round's labels beside the previous summary; it also says that
  for an `--init-user` install to last, `USE_INIT_USER` must be set at
  install and at every upgrade. The owner, 2026-12-03.
- In this repository (2026-12-04), section 7 counts the watchdog's 4
  seconds from the runner's signal to `su`, not from the cancel, names
  what delays that signal (the interval at which the runner reports on a
  job to GitLab, 60 seconds by default) and records a cancelled round of
  the second adopting project that left pr-agent's progress note on the
  merge request. The owner, 2026-12-04.
- In this repository (2026-12-04), `base.toml` turns pr-agent's progress
  note off, since a killed round left it on the merge request (section 7),
  and the adoption guide states two limits that stay: a round whose model
  call ends before the runner's signal still publishes, and a rule about
  skipped paths is not applied on a push that changes only those. The owner,
  2026-12-04.
