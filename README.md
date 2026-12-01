# pr-agent-ci

pr-agent-ci runs [pr-agent](https://github.com/The-PR-Agent/pr-agent) as a merge request reviewer in a GitLab CI job that a project copies into its pipeline and pins to one commit of this repository.

- [docs/adoption.md](docs/adoption.md): the job to copy, what a project and its runner provide, and how the review, the reviewer keys and the docs-only skip behave.
- [docs/upgrade.md](docs/upgrade.md): how this repository moves to a newer pr-agent release.
- [docs/specs/2026-11-30-1731-pr-agent-ci-design.md](docs/specs/2026-11-30-1731-pr-agent-ci-design.md): the design.
- [docs/trials/2026-12-01-1559-tsmulms.md](docs/trials/2026-12-01-1559-tsmulms.md): the trial on a real merge request that tested the design's open assumptions.

pr-agent-ci is released under the MIT licence; see [LICENSE](LICENSE).
