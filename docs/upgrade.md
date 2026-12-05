# Upgrading pr-agent in pr-agent-ci

This is the procedure for moving this repository to a newer pr-agent
release, for whoever maintains it. A project that only wants a newer commit
of pr-agent-ci reads "Moving to a newer commit" in
[docs/adoption.md](adoption.md) instead.

An upgrade is one commit in this repository: the new pin and its hashes,
the tests green, and a trial round on a real merge request through one
branch whose `REVIEWER_REF` names the candidate commit. Each project then
moves its own hash when it chooses (design, section 5.12, in
[docs/specs/2026-11-30-1731-pr-agent-ci-design.md](specs/2026-11-30-1731-pr-agent-ci-design.md)).

The commands below run in bash on Linux or macOS, from the root of a clone
of this repository. They need Python 3.12 or newer, [uv](https://docs.astral.sh/uv/),
shellcheck (CI uses 0.11.0), curl and jq.

## 1. Pin the new release

pr-agent comes from PyPI at a pinned version, never from a git reference.
Check that the release is published, here for a release `0.52.0`:

```bash
curl -s https://pypi.org/pypi/pr-agent/0.52.0/json | jq -r .info.version
```

Then change the one line of `requirements.in`:

```
pr-agent[gitlab]==0.52.0
```

and compile both requirement files with the commands their headers record,
`requirements.txt` first, since `requirements-test.in` constrains its
packages to it (`-c requirements.txt`):

```bash
uv pip compile --universal --generate-hashes --python-version 3.12 requirements.in -o requirements.txt
uv pip compile --universal --generate-hashes --python-version 3.12 requirements-test.in -o requirements-test.txt
```

Read the diff of `requirements.txt`: a package that is new or gone is a
change in what runs with every project's keys.

The version also appears in prose and test fixtures. List the places and
correct each statement the new release changes, the first paragraph of
[docs/adoption.md](adoption.md) among them:

```bash
git grep -n -F '0.51'
```

## 2. Run the unit tests and the lint

As the `unit` and `lint` jobs of `.github/workflows/ci.yml` run them, in a
fresh virtual environment outside the checkout:

```bash
unit="$(mktemp -d)/venv"
python3 -m venv "$unit"
"$unit/bin/python" -m pip install --disable-pip-version-check --require-hashes --only-binary :all: \
    -r requirements-test.txt
"$unit/bin/python" -m pytest -v
shellcheck bootstrap.sh preflight.sh run.sh review.sh
```

`pytest` with no path runs `tests/unit`, the default set in
`pyproject.toml`.

## 3. Run the drift tests

`tests/pinned` runs against the installed pr-agent package itself, so a
change in the new release shows here and not in a project's pipeline:

| File | What it holds against the installed package |
|---|---|
| `test_installed_config.py` | Every key in `base.toml` exists in pr-agent's own defaults (pr-agent ignores an unknown key without a word), and the five ignore lists `base.toml` leaves alone and the label allowlist `include_pr_labels` are empty upstream |
| `test_base_toml_applies.py` | The command line, started as `review.sh` starts it, applies `base.toml` through `PR_AGENT_EXTRA_CONFIG_URL` |
| `test_cli_contract.py` | What the job relies on in pr-agent's code: the command line, the record written under the command name `review`, the `gitlab` extra |
| `test_record_format.py` | `skip/reviewed_commit.py` reads back a record the installed package writes |
| `test_extra_instructions.py` | The instruction text, exported with a newline in front, reaches the reviewer's settings unchanged |
| `test_progress_note.py` | The GitLab provider posts a temporary comment only while `config.publish_output_progress` is on, and the reviewer posts its progress note as a temporary comment, so the key `base.toml` turns off stops that note, and pr-agent does not reserve that key for the host, so a project's own settings may turn the note back on |
| `test_network_guard.py` | The guard that refuses every network connection during these tests works |

Run them as the `pinned` job of `.github/workflows/ci.yml` does, once with
each Python from 3.12 to 3.14 that you have (replace `python3` with
`python3.12`, `python3.13`, `python3.14`):

```bash
pinned="$(mktemp -d)/venv"
python3 -m venv "$pinned"
"$pinned/bin/python" -m pip install --disable-pip-version-check --require-hashes --only-binary :all: \
    -r requirements.txt -r requirements-test.txt
env -i PATH="$pinned/bin:/usr/bin:/bin" HOME="$HOME" "$pinned/bin/python" -m pytest tests/pinned -v
```

Three things in it matter:

- **A fresh environment with the hashed, prebuilt-only install**, so the
  tests run against exactly the packages a project's job installs, and a
  package without a prebuilt file for that Python fails here.
- **`env -i` with only `PATH` and `HOME`.** pr-agent's settings loader
  reads every environment variable into its settings. Run from a normal
  shell, the tests would build settings that hold your shell's variables,
  your tokens among them, and a value the loader evaluates when a test
  turns its evaluation on (one starting with `@int` before a non-number,
  for example) can fail the load. CI runs the same way.
- **A session of its own.** The drift tests refuse every network connection
  for the whole test process, so they never share a pytest run with
  `tests/unit`, which talks to a stand-in on the loopback address.

A drift test that fails names what changed. Adapt `base.toml`, the record
reader or `review.sh` to the release, or stay on the old one; never edit the
test until it passes without knowing why it failed.

## 4. Check the key probe

The key probe in [keychain/probe_key.py](../keychain/probe_key.py) talks to
Anthropic directly, so it ages with Anthropic's API, not with pr-agent.
Check it at every upgrade:

- **`PROBE_MODEL`** must name a current model, the cheapest one, on
  Anthropic's [models overview](https://platform.claude.com/docs/en/about-claude/models/overview).
  A retired model is expected to answer 404 (a 400 naming it is caught as
  well); the probe then prints "inconclusive model missing" for every key,
  and every round runs on the primary key without a budget check, until the
  constant is corrected.
- **The budget-stop literals beside it** must still match Anthropic's
  wording: `ORGANIZATION_LIMIT_PREFIX`, `WORKSPACE_LIMIT_PREFIX` and
  `TIER_CAP_ERROR_CODE` against the "Spend limits" section of the
  [rate limits page](https://platform.claude.com/docs/en/api/rate-limits),
  the resume instant they state against `RESUME_INSTANT_RE`, and the 402
  billing class against the [errors page](https://platform.claude.com/docs/en/api/errors).
  `CREDIT_BALANCE_FRAGMENT` is not on those pages; it was taken from a job
  log of 2026-09-16, so it can only be checked against a real answer. A
  reworded message falls through to "inconclusive": the primary key stays,
  and an exhausted budget then fails the round visibly instead of moving to
  an overflow key.

## 5. Try the candidate on a real merge request

Commit the changes and push them to a branch of this repository, so that
GitHub serves the candidate commit by its hash; CI runs on its pull
request. Then, in a project, open a merge request from a trial branch whose
job sets `REVIEWER_REF` to the candidate's full hash. If the project's
`.pr_agent.toml` on its default branch does not suit the new release, the
trial branch carries its own file and its job sets
`PR_AGENT_CONFIG_BRANCH` to the trial branch, for the trial only (design,
section 8). Never merge the trial branch.

The checklist is the results table of the last trial record,
[docs/trials/2026-12-01-1559-tsmulms.md](trials/2026-12-01-1559-tsmulms.md):
its rows 1 to 9, with "2, skip", "2, merge", "3, open" and "3, fixed", say
what each round does and what to read in the merge request and the job log.
Row 6 also covers the review models `base.toml` names (`config.model`,
`config.fallback_models`). Record the round in a new dated file under
`docs/trials/`, giving each row one of the four states that record uses:

- **settled**: the evidence shows the assumption holds;
- **failed**: it does not; the fallback the design's section 7 names applies,
  and the row is run again on the corrected commit;
- **inconclusive**: the round ran, but its evidence cannot decide the row;
- **pending**: the round has not run yet.

Two lessons of the last trial:

- Row 4 stages an unusable key by exporting a synthetic `ANTHROPIC_API_KEY`
  in the job script. The runner echoes every script line into the log, so
  never write a real key there.
- A check that needs a shell on the runner host can stay open: the last
  record left one, cancelling a running job on a shell runner and listing
  its temporary directory afterwards. Issue #1 of this repository has
  since settled it (design, section 7).

## 6. Land it

Merge the commit into `main` once the trial is settled. The hash projects
pin must be on `main`, so if the merge changes the hash (a squash or a
rebase), make sure the commit on `main` holds what the trial ran:

```bash
git diff <trialled hash> <hash on main>
```

shows nothing when the two trees are the same.

## 7. The project side

Each project moves its own `REVIEWER_REF` when it chooses, taking the hash
from `main` as [docs/adoption.md](adoption.md) describes under "What the
pin protects". The cache key changes with the hash, so its first round after
the move installs cold (235 s on the last trial's runner, against 51 to 53 s
with the cache).
