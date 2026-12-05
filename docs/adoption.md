# Adopting pr-agent-ci

pr-agent-ci runs one [pr-agent](https://github.com/The-PR-Agent/pr-agent)
0.51.0 review on every push to an open GitLab merge request, from a job the
project adds to its own pipeline. The project pins this repository by one
commit hash, and everything that runs comes from that commit.

This guide is for a project that wants the reviewer. The design behind it is
[docs/specs/2026-11-30-1731-pr-agent-ci-design.md](specs/2026-11-30-1731-pr-agent-ci-design.md).
"The trial" below is the run on a real merge request recorded in
[docs/trials/2026-12-01-1559-tsmulms.md](trials/2026-12-01-1559-tsmulms.md),
and "row" names a row of its results table. Links to GitLab's documentation
were read on 2026-12-01.

## A worked example

A project `shop` on `gitlab.example.com` keeps its review rules in
`docs/review-rules.md`, and its `docs/` directory holds only prose that needs
no model review. It sets two CI/CD variables in its settings,
`ANTHROPIC_API_KEY` and `GITLAB_TOKEN`, as "Saving the secrets" describes,
and adds the job of the next section with these variables:

```yaml
  variables:
    PIP_CACHE_DIR: "$CI_PROJECT_DIR/.pip-cache"
    REVIEWER_REF: "<40-character commit hash of pr-agent-ci>"
    REVIEW_INSTRUCTIONS: "docs/review-rules.md"
    REVIEW_SKIP_PATHS: "docs/*"
```

Then, on one of its merge requests:

1. The first push adds `app/Cart.php` and `docs/cart.md`. It is reviewed:
   each finding arrives as an inline thread by the reviewer account, with a
   suggested change that can be applied from the merge request where the
   finding has a fix, and the review's summary arrives as one more thread.
2. The next push changes only `docs/cart.md`. It is skipped: the job ends
   green with no install and no model call (6 s in the trial), and its log
   says `decide_skip.py: SKIP: only paths matching REVIEW_SKIP_PATHS changed
   since the reviewed commit ...`.
3. A push that changes `docs/review-rules.md` is reviewed, although the path
   matches `docs/*`: the instruction file always counts.

## The job to copy

Add this job to the project's `.gitlab-ci.yml`. It is
[examples/gitlab-job.yml](../examples/gitlab-job.yml) with a pip cache added
(`PIP_CACHE_DIR` and the `cache` block), the form the trial ran:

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
    PIP_CACHE_DIR: "$CI_PROJECT_DIR/.pip-cache"
    REVIEWER_REF: "<40-character commit hash of pr-agent-ci>"
    REVIEW_SKIP_PATHS: "openspec/* *.md"
  cache:
    key: "pr-agent-ci-$REVIEWER_REF"
    paths:
      - .pip-cache/
  script:
    - bootstrap="$(curl -fsSL "https://raw.githubusercontent.com/akalongman/pr-agent-ci/$REVIEWER_REF/bootstrap.sh")"
    - bash -c "$bootstrap"
```

The project owns when the job runs; this repository owns what runs. Line by
line:

- `stage: review` is the project's choice. GitLab takes only a stage the
  project lists under `stages`, or one of its default stages
  ([`stage`](https://docs.gitlab.com/ci/yaml/#stage),
  [`stages`](https://docs.gitlab.com/ci/yaml/#stages)); with no `stages`
  list the defaults are `.pre`, `build`, `test`, `deploy` and `.post`. Add
  `review` to the project's `stages`, or name a stage it already has.
- `rules` must keep the `merge_request_event` condition, since the scripts
  refuse to run in any other pipeline (see "Supported pipelines"). Further
  conditions of the project's own can go around it, for example one that
  leaves out merge requests into a release branch.
- `allow_failure: true` makes a failed review a warning that does not fail
  the pipeline
  ([`allow_failure`](https://docs.gitlab.com/ci/yaml/#allow_failure)).
- `interruptible: true` lets GitLab cancel a running review that a newer
  pipeline made redundant
  ([`interruptible`](https://docs.gitlab.com/ci/yaml/#interruptible)).
- `REVIEWER_REF` is a full commit hash of this repository, taken from its
  default branch (see "What the pin protects"). `bootstrap.sh` refuses a
  branch, a tag, a short hash and uppercase hex.
- `REVIEW_SKIP_PATHS: "openspec/* *.md"` is the value of the project the
  trial ran in, not a default. It skips a push when every path it changed
  is under `openspec/` or is a Markdown file anywhere in the tree
  (`README.md`, `app/Http/README.md`). Set the patterns of the paths that
  never need a model review in your project, as `docs/*` in the worked
  example, or delete the line to review every push. A project whose
  Markdown files matter to the product (user documentation, prompt files)
  should not copy `*.md`. The patterns are explained under "The docs-only
  skip".
- `PIP_CACHE_DIR` and `cache` keep pip's downloads between jobs. The cache
  directory lies inside the checkout because GitLab caches only paths
  relative to the project directory
  ([`cache:paths`](https://docs.gitlab.com/ci/yaml/#cachepaths)), and the key
  names `REVIEWER_REF`, so every pinned commit gets its own cache
  ([`cache:key`](https://docs.gitlab.com/ci/yaml/#cachekey)). On the trial's
  shell runner the install took 235 s cold and 51 to 53 s in later rounds
  with the cache. A new `REVIEWER_REF` means a new key, so the first round
  after a change of the hash installs cold again.
- The two `script` lines download `bootstrap.sh` into a shell variable and
  run it only once the download has succeeded, so a failed or cut-off
  download runs nothing and no file is left behind (design, section 5.2).
  They run from the root of the checkout, the directory GitLab starts the
  job in (`CI_PROJECT_DIR`,
  [predefined variables](https://docs.gitlab.com/ci/variables/predefined_variables/)).

## What a project provides

The table uses three kinds:

- **job variable**: set under the job's `variables` in `.gitlab-ci.yml`, so
  anyone who can read the repository can read it;
- **secret**: a CI/CD variable set in the settings of the project or a group
  above it, never written into the job file (see "Secrets and logs"), and
  saved with **Protect variable** cleared, which GitLab's form may select
  (see "Saving the secrets");
- **file**: a file in the repository.

| Name | Kind | Required | Meaning |
|---|---|---|---|
| `REVIEWER_REF` | job variable | yes | Commit hash of pr-agent-ci, 40 lowercase hex digits, from its default branch |
| `REVIEW_INSTRUCTIONS` | job variable | no, default `REVIEW.md` | Path of the project's review rules, read from the merge request's own branch, so a branch that edits the rules is reviewed against its own edits. The path rules are below |
| `REVIEW_INSTRUCTIONS_MAX_BYTES` | job variable | no, default `24000` | Size cap of the instruction file: a whole number from 1 to 131038 with no leading zero. The bound is explained below |
| `REVIEW_SKIP_PATHS` | job variable | no, default empty | Path patterns that never need a review on their own. Empty means every push is reviewed |
| `ANTHROPIC_API_KEY` | secret | yes | The primary reviewer key |
| `ANTHROPIC_API_KEY2`, `ANTHROPIC_API_KEY3` | secret | no | Overflow keys, each of a separate Anthropic organization (see "The reviewer keys") |
| `GITLAB_TOKEN` | secret | yes | Token of the reviewer account, which posts the reviews (see below) |
| `.pr_agent.toml` at the repository root | file | no | Overrides of the shared [base.toml](../base.toml) for this project, read by pr-agent from the default branch |

GitLab provides every other variable the scripts read (`CI_SERVER_URL`,
`CI_API_V4_URL`, `CI_PIPELINE_SOURCE` and the `CI_MERGE_REQUEST_*`
variables); a project sets none of them.

The account that owns `GITLAB_TOKEN` is the reviewer account: pr-agent posts
as it, and the skip trusts only a record note written by it. pr-agent's own
GitLab guide asks for a user with the Developer role and a personal access
token with `api` scope
([pr-agent 0.51.0, "Run a GitLab webhook server"](https://github.com/The-PR-Agent/pr-agent/blob/v0.51.0/docs/docs/installation/gitlab.md#run-a-gitlab-webhook-server)).
`base.toml` also has the reviewer resolve its own threads that a later push
left outdated, and GitLab lets only the Developer role and above, or the
merge request's author, resolve a thread
([resolve a thread](https://docs.gitlab.com/user/discussions/#resolve-a-thread)).

A `.pr_agent.toml` on the default branch overrides any key of `base.toml`
for the project, and a merge request cannot change its own review through
it. For example, fewer findings per review:

```toml
[pr_reviewer]
num_max_findings = 5
```

### The instruction file

`preflight.sh` checks the file before anything is installed, and a file that
breaks a rule fails the job with one line starting `preflight.sh: ERROR`:

- An empty or unset `REVIEW_INSTRUCTIONS` means `REVIEW.md`, and one leading
  `./` is dropped.
- The path is relative to the repository root; an absolute path is refused.
- No component of the path may be `..`. A name that only contains two dots,
  such as `rules..v2.md`, is fine.
- No component may be a symbolic link, neither the file nor any directory on
  the way to it; a link that leads nowhere is refused as a link.
- It must name a readable regular file that holds no NUL byte.
- It may be at most `REVIEW_INSTRUCTIONS_MAX_BYTES` bytes; a file of exactly
  the cap passes.

On success the pre-flight prints one line with the file's path, size and
the first 12 hex digits of its sha256, and the same prefix for each secret,
never a value:

```
preflight.sh: validated instructions=REVIEW.md instructions_bytes=... instructions_sha256=<12 hex>... anthropic_key_sha256=<12 hex>... gitlab_token_sha256=<12 hex>...
```

To check that the right value reached the job, compare a prefix with the
same digest taken locally, in bash, without the value reaching the command
line or the shell history:

```bash
read -rs value && printf '%s' "$value" | sha256sum | cut -c1-12
```

The text reaches pr-agent unchanged, except that the newlines at its very
end are dropped and one newline is put in front of it (design, section 5.8).

### The size cap

`REVIEW_INSTRUCTIONS_MAX_BYTES` defaults to 24000 and cannot be set above
131038. The text reaches pr-agent in one environment variable,
`PR_REVIEWER__EXTRA_INSTRUCTIONS`, and Linux refuses to start a program
whose single environment string, name and terminating byte included, passes
131072 bytes. The name with its `=` (32 bytes), the leading newline and the
terminating byte leave 131038 bytes for the text. A larger cap would let the
job fail at the start of pr-agent, with no notice on the merge request, so
the pre-flight refuses it.

### Saving the secrets

GitLab's form protects a new CI/CD variable by default: it selects
**Protect variable** while the instance setting "Protect CI/CD variables by
default" is on, and GitLab's source gives that setting the default `true`
(step 1 of "Forcing a review" cites both). Keys and a token saved as the
form opens are then protected, so they never reach a merge request pipeline
whose source branch is not protected
([protected variables in merge request pipelines](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/#control-access-to-protected-variables-and-runners)).
In such a pipeline the pre-flight stops at the first required variable it
misses, which is the primary key when all of them are protected:

```
preflight.sh: ERROR required env var ANTHROPIC_API_KEY is empty or unset
```

An overflow key saved protected is unset in such a pipeline, and the key
choice passes over an unset key. So when adding `ANTHROPIC_API_KEY`,
`ANTHROPIC_API_KEY2`, `ANTHROPIC_API_KEY3` and `GITLAB_TOKEN`, clear
**Protect variable** on each. That exposes them to every pipeline of the
project, those of any branch included: whoever can push a branch can change
the job on it and run any code with them, the boundary "What the pin protects"
describes (design, section 5.11). It also exposes them to the code of a merge
request from a fork when a member of the project runs that merge request's
pipeline in the project, where it uses the project's CI/CD variables. GitLab
warns that fork merge requests "can contain malicious code that tries to
steal secrets in the parent project when the pipeline runs, even before
merge"
([run pipelines in the parent project](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/#run-pipelines-in-the-parent-project));
a protected variable never reaches them: "Merge request pipelines from
forked repositories cannot access these protected resources"
([protected variables in merge request pipelines](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/#control-access-to-protected-variables-and-runners)).

## What the runner needs

- **Programs**: bash, and on `PATH` curl, tar, gzip, git, mktemp, sha256sum
  and python3, plus env, mkdir, rm, sleep, tr and wc, which the scripts
  also call.
  `bootstrap.sh` checks the first seven before it downloads anything and
  names every one that is missing.
- **Python**: python3 must be Python 3.12 or newer with the `venv` and
  `ensurepip` modules (on Debian and Ubuntu, the `python3-venv` package).
  The pinned packages are proven on Python 3.12, 3.13 and 3.14: in this
  repository's CI, and on the trial's runner with Python 3.12.3 (row 9).
  `bootstrap.sh` does not refuse a newer Python. The install takes prebuilt
  packages only, so if a pinned package has none for a newer Python, the
  install fails with an error instead of building from source, and the job
  fails.
- **A temporary directory that allows executing files**. `bootstrap.sh`
  downloads this repository into a directory made by `mktemp -d` (under
  `TMPDIR`, or the system's default when `TMPDIR` is unset), and the
  virtual environment is built inside it. On a filesystem mounted without
  execute permission, Python cannot load the compiled modules of the
  installed packages, so every round that gets as far as pr-agent fails.
- **Clean-up**: `bootstrap.sh` removes that directory on every exit it sees.
  A job that GitLab cancelled (see `interruptible`) left none behind on the
  first adopting project's shell runner (design, section 7).
- **A cancel that stops the round** (shell runners). GitLab's Linux package
  installs the runner with `--user` unless `USE_INIT_USER` is set at
  install and again at every upgrade (see below), and a shell
  runner installed so starts every job through `su`. On a cancel, `su`
  kills the job's shell and nothing else, so before `bootstrap.sh` watched
  for this, a cancelled round ran to the end and published its review for
  the commit a newer push had superseded (design, section 7).
  `bootstrap.sh` now notices that shell's death and sends SIGTERM to the
  job's whole process group, pr-agent included, within about 4 seconds of
  the runner's signal to `su`, which the job log shows as
  `Session terminated, killing shell...`. That signal is not the cancel:
  the runner learns of a cancel only when it next reports on the job to
  GitLab, with GitLab's and the runner's default settings up to
  about 60 seconds later, and sooner while someone has the job's log
  open (design, section 7). An instance administrator can shorten
  that wait by lowering `ci_job_trace_update_interval` to 30. While
  the runner's `FF_USE_DYNAMIC_TRACE_FORCE_SEND_INTERVAL` is off,
  its default, a lower value gains nothing for a round that prints
  nothing, as during pr-agent's model call: the runner reports on
  such a round only once its last report is more than 30 seconds old
  (design, section 7). What pr-agent publishes before the SIGTERM still
  lands. A round whose model call ends in that time publishes its review of
  the commit it read, although a newer push has superseded that commit:
  pr-agent 0.51.0 does not check the merge request's head before it
  publishes the summary. Its record names the commit it reviewed, so the
  next round compares from there, and the next round that runs a review
  replaces the summary. pr-agent sets the review labels before it publishes
  the summary, so a SIGTERM that lands between the two leaves the superseded
  round's labels beside the previous summary until the next round that runs
  a review replaces them. `base.toml` turns off pr-agent's "Preparing
  review..." progress note: pr-agent removes that note only at the end of
  the run that posted it, so a round the SIGTERM ends would leave it on the
  merge request, and no later round removes it. A project that turns the
  note back on (`publish_output_progress = true` under `[config]` in its
  `.pr_agent.toml`) deletes such a leftover note by hand. `bootstrap.sh`
  needs `/proc` to watch; when
  it cannot watch, the job log has one line starting
  `bootstrap.sh: no watchdog` that says why. The `su` behaviour belongs to
  the runner, not to the
  review: on such a runner the cancel's signals, the runner's and `su`'s,
  do not reach the rest of the job's process group, so the command any
  cancelled job's shell was running, and what that command started, are
  not stopped by the cancel, and the `--init-user` install below helps
  every job; this follows from the source the design's section 7 cites,
  and was seen only for the review. The runner's
  owner can let the cancel reach the job directly: a runner installed with
  `--init-user` instead of `--user` has no `su` in the way, and GitLab's
  package installs it so when `USE_INIT_USER` is set. The design's
  section 7 cites the runner's source for both, and the package's
  post-install script says it installs this mode as the fix for
  [issue 37000](https://gitlab.com/gitlab-org/gitlab-runner/-/issues/37000).
  With `--init-user` the runner reads its `config.toml` from that user's
  home directory unless `--config` is given at install
  (`commands/service.go` of GitLab Runner v19.6.1, lines 90-96), and the
  post-install script copies the existing one there the first time
  (`packaging/root/usr/share/gitlab-runner/post-install`, lines 104-110).
  On Debian and Ubuntu that script runs again at every upgrade, since dpkg
  configures the package each time (`packaging/scripts/postinst.deb`,
  lines 8-9), and the RPM package's hook calls it with no condition
  (`packaging/scripts/postinst.rpm`, line 3). It reinstalls the service
  with `--user` unless `USE_INIT_USER` is set in that run (`post-install`,
  lines 81-85, 93-95 and 99-103): an upgrade without it puts `su` back,
  and the service then reads `/etc/gitlab-runner/config.toml`
  (`commands/service.go`, lines 90-96 and 182-186;
  `commands/config.go`, lines 7-8;
  `commands/config_unix.go`, lines 12-18), not the copy in the user's
  home, which the script copies to `/etc/gitlab-runner` only when that
  directory holds no `config.toml` (`post-install`, lines 65-69). After
  such a revert the watchdog in `bootstrap.sh` still signals a cancelled
  round's process group, as above.
- **Network**: `raw.githubusercontent.com` (the job's first line),
  `codeload.github.com` (the archive `bootstrap.sh` fetches), the package
  index pip uses (PyPI unless the runner configures another index; PyPI's
  hosts are `pypi.org` and, for the package files,
  `files.pythonhosted.org`), `api.anthropic.com` (the key probe and the
  review) and the GitLab instance's API.
- **GitLab's own checkout of the pushed commit**. The skip compares commits
  with `HEAD` of the checkout, which must be the commit the pipeline is for
  (`CI_COMMIT_SHA`). Do not set `GIT_STRATEGY` to `none`, which reuses the
  working copy and skips GitLab's git operations
  ([Git strategy](https://docs.gitlab.com/ci/runners/configure_runners/#git-strategy)),
  and do not check out another commit before the script lines.
- **A clone deep enough** to hold the merge request's diff base and the last
  reviewed commit; see "Clone depth" under "The docs-only skip".
- **Time**: `base.toml` allows each attempt of a model call up to 600 s
  (`ai_timeout`), so the job's timeout should leave room for a long review.

So far the job has run in the trial and in the first adopting project's
rounds, each time on a shell runner (design, section 7). No Docker runner
has run it yet; the `image` line names an image for one. A native Windows
runner is not supported: the scripts are bash.

## Supported pipelines

- **Merge request pipelines.** `run.sh` requires `GITLAB_CI`,
  `CI_MERGE_REQUEST_IID` and `CI_MERGE_REQUEST_PROJECT_URL` to be set and
  `CI_PIPELINE_SOURCE` to be `merge_request_event`; anywhere else the job
  fails with a line ending `this job runs only in a GitLab merge request
  pipeline`.
- **Merged results and merge train pipelines** (`CI_MERGE_REQUEST_EVENT_TYPE`
  `merged_result` or `merge_train`,
  [predefined variables](https://docs.gitlab.com/ci/variables/predefined_variables/))
  test "a temporary merged commit that combines code from the source and
  target branches"
  ([merged results pipelines](https://docs.gitlab.com/ci/pipelines/merged_results_pipelines/)),
  not the pushed commit, so no skip is decided there: every round is
  reviewed, and the log says
  `run.sh: no skip decision in a merged_result pipeline, ...`.
- **Merge requests from a fork** run their pipeline in the fork, with the
  fork's own CI/CD variables
  ([forked projects](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/#use-with-forked-projects)),
  so without keys there the pre-flight fails with `preflight.sh: ERROR
  required env var ANTHROPIC_API_KEY is empty or unset`. A member of the
  project can instead run a fork merge request's pipeline in the project
  itself, with the project's CI/CD variables
  ([run pipelines in the parent project](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/#run-pipelines-in-the-parent-project));
  what that exposes is under "Saving the secrets".

## The reviewer keys

The three key variables are three roles, tried in this order:

| Role | Variable |
|---|---|
| primary | `ANTHROPIC_API_KEY` |
| secondary | `ANTHROPIC_API_KEY2` |
| tertiary | `ANTHROPIC_API_KEY3` |

An overflow key is worth having only from a separate Anthropic organization,
since a spend limit binds every key of one organization. The pre-flight
refuses two equal keys; whether two different keys share an organization it
cannot see, so that is the operator's check.

Before pr-agent starts, each round probes the primary key with a one-token
request to the model named by `PROBE_MODEL` in
[keychain/probe_key.py](../keychain/probe_key.py), and sends it once more
after a timeout, a network error, a server error or a rate limit. The answer
falls into one of four classes:

- **usable**: the request was answered;
- **rejected**: the key was refused (HTTP 401 or 403), for example a wrong
  or revoked key;
- **exhausted**: a budget stop, namely a spend limit of the organization or
  the workspace, the tier's monthly spend cap, the credit balance, or a
  billing error (HTTP 402);
- **inconclusive**: anything else, such as a timeout or an unexpected
  status.

The key is chosen like this:

1. The primary key takes the round unless it is exhausted. A rejected
   primary key is therefore noticed, not hidden by an overflow key, and no
   overflow key is probed.
2. After an exhausted primary key, the overflow keys are walked in order. An
   unset one is passed over without a probe; the first that is usable or
   inconclusive takes the round; an exhausted or rejected one is passed
   over.
3. When no key is usable, the round runs on the primary key all the same.

Either way, a key that does not work makes pr-agent post its own failure
notice on the merge request, and the job fails. In the trial a rejected
primary key ran this way, and after the next good round the notice was
gone (row 4).

pr-agent sees only the chosen key: the others are removed from its
environment. The log names roles and classes, never a value, as in the
trial's rejected-key round:

```
choose_key.py: reviewer key: primary (sha256 1e5e418d30a4...) primary rejected
```

The probe costs one request with a one-token answer per reviewed round, a
second only on a retry, and the overflow keys are probed only after an
exhausted primary key. A skipped round probes nothing, while a round that
pr-agent's own unchanged check ends is probed like a reviewed one (see "How
a round is decided").

## Working with the review

- **While a review runs** the merge request shows nothing of it: the
  pipeline's running review job is the sign. `base.toml` turns pr-agent's
  progress note off (see "A cancel that stops the round").
- **Findings** are inline threads by the reviewer account, with a suggested
  change that can be applied from the merge request where the finding has a
  fix (row 1). The review's summary is a resolvable thread as well.
- **To dismiss a finding, resolve its thread.** A resolved finding is not
  raised again (row 3). A reply alone is not enough: if the thread stays
  open, the next round publishes the finding again in its earlier wording
  and repeats it in the review's failure modes, while deduplication keeps
  the existing open thread, so no second thread and no new note appear
  (row "3, open"). The summary lists a finding whose thread a person
  resolved under "Resolved findings" with the words "addressed by the
  pushes since then", the same words it uses for a fixed one.
- **A fixed finding's thread can stay open.** When a push fixes a finding
  and the round that reviews it raises no new finding, the thread of the
  fixed finding stays unresolved, although `base.toml` turns on
  `auto_resolve_fixed_inline_threads` (row "3, fixed"): pr-agent 0.51.0
  reaches its thread clean-up only while publishing findings.
- **The resolve step.** In a project that merges only when every thread is
  resolved, each open reviewer thread, the summary's included, blocks the
  merge until someone resolves it, as the threads of the earlier pr-agent
  0.50.0 job did (row 7). The fixed finding's thread above is the one case
  that blocks where the earlier job resolved the thread itself: after such a
  round, a person resolves it by hand. GitLab lets the Developer role and
  above, and the merge request's author, resolve a thread
  ([resolve a thread](https://docs.gitlab.com/user/discussions/#resolve-a-thread)).
- **A failed review** leaves one failure notice on the merge request, which
  pr-agent removes after the next successful review (design, section 5.7);
  in the trial the notice was gone after the next good round (row 4). A
  failed round records no reviewed commit, so the next round compares
  against the last clean one.

## The docs-only skip

A push that changes only paths matching `REVIEW_SKIP_PATHS` is not reviewed.
A skip needs positive proof: whenever something cannot be decided, the round
is reviewed.

### How a round is decided

1. **The base.** pr-agent keeps the commit it last reviewed cleanly in a
   hidden record note on the merge request. The skip reads it, trusting
   only a note written by the reviewer account and only for the branch the
   merge request targets now. That commit is the base while the merge
   request's diff base is one of its ancestors. Otherwise the base is the
   diff base, so the whole merge request diff decides; this is also what
   happens on the first round, after a rebase and after a retarget. Either
   commit counts only when the clone holds it as an ancestor of `HEAD`;
   without a base the round is reviewed.
2. **Merge commits.** A merge commit anywhere between the base and `HEAD`
   means the round is reviewed (next section).
3. **The paths.** The paths changed between the base and `HEAD` are listed
   with rename detection off, so a renamed file counts under its old and its
   new path, and a code file moved to a skipped path is still reviewed.
4. **The verdict.** The round is skipped only when at least one path
   changed, every changed path matches a pattern, and none is the
   instruction file. A push that changes nothing since the base is not
   skipped here: it goes on to pr-agent, whose own unchanged check ends a
   round without a review when the merge request is unchanged since its
   last clean review. Such a round still installs the packages and runs the
   one-token key probe, since both come before pr-agent starts.

A merge request that changes only skipped paths as a whole is never
reviewed.

A rule in the instruction file about skipped paths is not applied on a push
that changes only those paths. With `REVIEW_SKIP_PATHS: "openspec/* *.md"`,
a push that only ticks the last box of a task list under `openspec/` is
skipped, so a rule that flags a fully ticked task list does not see it. A
condition a pipeline job can test exactly belongs in such a job, which runs
on every push.

Patterns are separated by whitespace, so a pattern cannot hold a space.
Each is matched against the whole path as git lists it from the repository
root, case-sensitively, with Python's `fnmatch` rules: `*` matches any run
of characters including `/`, `?` matches one character, and `[abc]` one of
the listed characters. So `*.md` matches `README.md` and
`app/Http/README.md`, and `docs/*` matches every file under `docs/`.

### Merges into the source branch

A merge of the target branch, or of any other branch, into the merge
request's source branch makes the next round reviewed, even when only paths
matching `REVIEW_SKIP_PATHS` changed since the base. The log says so:

```
decide_skip.py: REVIEW: merge commit <hash> is in the history since the reviewed commit <hash>
```

This is deliberate: such a merge can keep the source branch's version of a
file the target changed, and then the paths changed since the last review
show no code while the merge request's diff does. In the trial the guard
reviewed a round after a docs-only side commit was merged into the branch
with a merge commit, although every changed path was Markdown
(row "2, merge"). The skip returns once a clean review has recorded a
commit after the merge, since the merge then no longer lies between the
base and `HEAD`.

### Clone depth

The skip reads the history in the job's own clone, so the clone must reach
the merge request's diff base. GitLab clones new projects with a depth of 20
commits by default, and `GIT_DEPTH` sets the depth for a job; `0` fetches the
whole history
([shallow cloning](https://docs.gitlab.com/ci/runners/configure_runners/#shallow-cloning)).
A merge request whose history since its diff base is deeper than the clone
loses the skip: every round is reviewed, with a log line that starts
`decide_skip.py: REVIEW: no usable diff base:` and names the diff base.
Nothing is skipped wrongly; the project only pays for the extra reviews.
To keep the skip on long merge requests, raise `GIT_DEPTH` in the job's
`variables`, for example to `"0"`. The trial's project used a full clone,
which held the diff base (trial, "Further observations").

### Forcing a review

The skip and pr-agent's own unchanged check can each end a round without a
review; the job log says which. To review anyway:

1. **When the skip ends the round** (the log says `decide_skip.py: SKIP`),
   give `REVIEW_SKIP_PATHS` the value `/` until a round is reviewed. That
   is a pattern no path matches: a pattern must match a whole path as git
   lists it from the repository root (see "How a round is decided"), and no
   such path is `/`. A Maintainer sets it without a commit, as a project
   CI/CD variable
   ([for a project](https://docs.gitlab.com/ci/variables/#for-a-project):
   "You must be a project member with the Maintainer role"):

   - **Key** `REVIEW_SKIP_PATHS` and **Value** `/`, with Type and
     Environments left at their defaults (Variable, All).
   - **Protect variable** cleared. A protected variable "is only available
     in pipelines that run on protected branches or protected tags"
     ([for a project](https://docs.gitlab.com/ci/variables/#for-a-project)),
     and reaches a merge request pipeline only under further conditions
     ([protected variables in merge request pipelines](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/#control-access-to-protected-variables-and-runners)).
     The form may open with the box selected: it selects it for a new
     variable when the instance setting "Protect CI/CD variables by
     default" is on, which GitLab documents as "Set all new CI/CD variables
     in projects and groups to be protected by default"
     ([protect CI/CD variables by default](https://docs.gitlab.com/administration/settings/continuous_integration/#protect-cicd-variables-by-default)).
     That page does not state the setting's default; GitLab's source at
     release v19.5.1 gives it `default: 'true'`
     ([protected_ci_variables.yml](https://github.com/gitlabhq/gitlabhq/blob/v19.5.1/config/application_setting_columns/protected_ci_variables.yml)),
     and the form sets `protected: true` on a new variable while it is on
     ([ci_variable_drawer.vue](https://github.com/gitlabhq/gitlabhq/blob/v19.5.1/app/assets/javascripts/ci/ci_variable_list/components/ci_variable_drawer.vue)).
     So clear the box whatever the form shows.
   - **Visibility** set to Visible. Since GitLab 18.3 a new variable is
     Masked by default
     ([for a project](https://docs.gitlab.com/ci/variables/#for-a-project)),
     and the value of a masked variable must "Be 8 characters or longer"
     ([mask a CI/CD variable](https://docs.gitlab.com/ci/variables/#mask-a-cicd-variable)).

   The project variable replaces the job's own value: "a project variable
   outranks both values set in the .gitlab-ci.yml file"
   ([variable precedence](https://docs.gitlab.com/ci/variables/#cicd-variable-precedence)).
   Then start a new merge request pipeline, which GitLab runs when you "Go
   to the Pipelines tab in a merge request and select Run pipeline"
   ([merge request pipelines](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/)).
   The new job's log shows that the value took effect with a line of this
   form, naming the first changed path and the same base as the `SKIP` line
   before it:

   ```
   decide_skip.py: REVIEW: docs/cart.md changed since the reviewed commit <hash> and matches no REVIEW_SKIP_PATHS pattern
   ```

   A `decide_skip.py: SKIP` line instead means the variable did not reach
   the job, for example because it was saved protected: edit it, clear
   **Protect variable**, and start a new merge request pipeline as above,
   rather than retrying the job. GitLab's documentation says a retried job
   "runs with the same parameters and variables as the original job"
   ([retry jobs](https://docs.gitlab.com/ci/jobs/#retry-jobs)). If
   pr-agent's own unchanged check ends the round instead of a review,
   delete the record note as step 2 describes and start one more merge
   request pipeline, with the variable still set. Delete the variable once
   a round has been reviewed: while it exists, no merge request pipeline of
   the project skips anything. The `SKIP` line itself ends with this method
   in short: "to force a review, set REVIEW_SKIP_PATHS to / (one slash)
   until a round is reviewed: run a new merge request pipeline, and if
   pr-agent's own unchanged check ends that round, delete the reviewer's
   hidden record note and run another". The second half is step 2.
2. **When pr-agent's unchanged check ends the round** (the merge request is
   unchanged since its last clean review), delete the reviewer's record
   note, which is what that check reads. Its body holds
   `<!-- pr-agent:unchanged-diff -->`, and it is written by the reviewer
   account (row 2), whose token may delete it. GitLab's notes API page says
   of the delete route only that it "Deletes an existing note of a merge
   request"
   ([delete a merge request note](https://docs.gitlab.com/api/notes/#delete-a-merge-request-note)),
   and names no role or other condition. GitLab's source names no role
   either, but it shows who may, here at release v19.5.1 of GitLab's CE
   mirror (`gitlabhq/gitlabhq` on GitHub). The route checks the note's
   `delete_note` permission, `authorize! :delete_note, note`
   ([notes_helpers.rb](https://github.com/gitlabhq/gitlabhq/blob/v19.5.1/lib/api/helpers/notes_helpers.rb)),
   and the note policy grants it to the note's author (`rule { is_author }`
   enables `:delete_note`) and withdraws it on a note that is not editable
   (`rule { ~editable }` prevents it)
   ([note_policy.rb](https://github.com/gitlabhq/gitlabhq/blob/v19.5.1/app/policies/note_policy.rb)),
   which is a system note (`editable?` is `!system?`,
   [note.rb](https://github.com/gitlabhq/gitlabhq/blob/v19.5.1/app/models/note.rb)).
   An EE build extends that model (`Note.prepend_mod`) with
   `ee/app/models/ee/note.rb`, which at the matching tag, v19.5.1-ee, does
   not redefine `editable?`
   ([ee/note.rb](https://gitlab.com/gitlab-org/gitlab/-/blob/v19.5.1-ee/ee/app/models/ee/note.rb)).
   "The system attribute is true for system notes"
   ([comments and system notes](https://docs.gitlab.com/api/notes/#comments-and-system-notes)),
   so the listing below prints `system` beside the author: delete only a
   record note whose author is the reviewer account and whose `system` is
   `false`. With GitLab's notes API
   ([list](https://docs.gitlab.com/api/notes/#list-all-merge-request-notes),
   [delete](https://docs.gitlab.com/api/notes/#delete-a-merge-request-note)),
   in bash, with the reviewer account's token in `GITLAB_TOKEN`:

   ```bash
   notes="https://gitlab.example.com/api/v4/projects/<project id>/merge_requests/<iid>/notes"
   # List the record notes: id, author, system flag and date. The API returns
   # at most 100 notes a page; raise page= until a page comes back shorter.
   printf 'PRIVATE-TOKEN: %s\n' "$GITLAB_TOKEN" |
       curl -fsS -H @- "$notes?per_page=100&page=1" |
       jq '.[] | select(.body | contains("<!-- pr-agent:unchanged-diff -->"))
           | {id, author: .author.username, system, created_at}'
   # Delete the one written by the reviewer account.
   printf 'PRIVATE-TOKEN: %s\n' "$GITLAB_TOKEN" |
       curl -fsS -X DELETE -H @- "$notes/<note id>"
   ```

   The token goes to curl on its standard input (`-H @-`), never in its
   arguments. This recipe has not been run in a trial yet; if GitLab
   refuses the request, `-f` makes curl fail with error code 22 instead of
   printing the answer. Then run a new pipeline for the merge request, with
   the variable of step 1 still set when step 1 led here. Without a record
   the skip falls back to the merge request's diff base as well, so a merge
   request with code anywhere in its diff is not skipped, while a docs-only
   one needs that variable set.

## What the pin protects

A commit hash fixes the content that runs. It does not prove where the
commit came from: GitHub makes the commits of every repository in a fork
network reachable from the others
([forks](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/working-with-forks/about-permissions-and-visibility-of-forks#important-security-considerations)),
so a hash can name code that was never on this repository's own branch.
`bootstrap.sh` checks the form of the hash only.

Whoever moves the hash therefore takes it from this repository's default
branch, `main`. The newest commit there:

```bash
git ls-remote https://github.com/akalongman/pr-agent-ci refs/heads/main
```

To check a hash someone proposes, in a clone of this repository:

```bash
git fetch origin main && git merge-base --is-ancestor <hash> origin/main && echo "on main"
```

This adds no new power to anyone. Whoever can push a branch to the project
can already edit the project's job and run any code with its secrets, as
with every CI job that holds secrets a merge request pipeline can read. The
reviewer keys and the token have to be such secrets: a protected variable
reaches only pipelines on protected branches and tags
([protected variables](https://docs.gitlab.com/ci/variables/#protect-a-cicd-variable)),
and a merge request pipeline reaches one only when both its source and
target branches are protected and the project allows it
([protected variables in merge request pipelines](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/#control-access-to-protected-variables-and-runners)).

The keys and the token are therefore saved unprotected; "Saving the secrets"
says how, and what that exposes.

## Secrets and logs

- **Inherited variables reach pr-agent.** A variable set on the project, a
  group above it or the instance reaches the job, a protected one only in
  the pipelines allowed to read it
  ([CI/CD variables](https://docs.gitlab.com/ci/variables/)), and so does a
  runner's own `environment` setting
  ([runner configuration](https://docs.gitlab.com/runner/configuration/advanced-configuration/)).
  The job passes its environment on to pr-agent, minus the reviewer keys not
  chosen, and pr-agent reads a variable named `SECTION__KEY` as the setting
  `key` of section `section`, over `base.toml` and the project's file: in
  the trial, exporting `PR_REVIEWER__NUM_MAX_FINDINGS=5` turned the
  setting `num_max_findings` in the review comment's configuration dump
  from 7, the project file's value, to 5 (row 5). `PR_AGENT_CONFIG_BRANCH`
  makes pr-agent read `.pr_agent.toml` from the branch it names instead of
  the default branch; the trial used it on its own branch only. A permanent
  job never sets it, since it moves the trust from the default branch to the
  named one.
- **Debug logging prints the secrets.** GitLab calls debug logging
  (`CI_DEBUG_TRACE`) "a serious security risk": its output "contains the
  content of all variables available to the job"
  ([debug logging](https://docs.gitlab.com/ci/variables/variables_troubleshooting/#enable-debug-logging)).
  The scripts refuse to run with shell tracing on, but that does not cover
  what the runner prints itself. Never turn it on for this job.
- **A secret written into the job script is in the log.** The runner echoes
  every line of the job script: the synthetic key the trial exported in its
  script (row 4) is visible in its log. Keys and the token reach the job
  only as CI/CD variables.
- **Mask the secrets.** GitLab can mask a variable's value in job logs
  ([masked variables](https://docs.gitlab.com/ci/variables/#mask-a-cicd-variable)),
  though by its own words masking "is not a guaranteed way to prevent
  malicious users from accessing variable values". When saving them, also
  clear **Protect variable** (see "Saving the secrets").

## Moving to a newer commit

A project moves its hash when it chooses: take the new hash from `main` as
above, change `REVIEWER_REF` in one commit, and expect one cold install on
the first round after it. How this repository itself takes a newer pr-agent
release is in [docs/upgrade.md](upgrade.md).
