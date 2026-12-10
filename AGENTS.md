# Agent Contribution Guidelines

This repository is maintained with the help of AI coding agents. These rules apply to
every agent (and human) contributing to this project.

## Releases: bundle, don't spam

**Do NOT create a release (git tag) for every small improvement.**

- Small improvements, bug fixes and tweaks are committed to `main` and **bundled into
  the next release**. One release collects many changes.
- Only the repository owner decides when a release happens. Agents must not push
  `v*` tags or trigger the release workflow unless explicitly asked to.
- A release is created by tagging `main` (`git tag -a vX.Y.Z -m "Release vX.Y.Z"` and
  pushing the tag). The version number comes from the tag name — there is no version
  file in the repo.

## Changelog: every release must say what changed

Every release must have a changelog telling the reader **what has changed since the
last release**.

- When creating a release, write the release notes (the GitHub release body) as a
  changelog grouped by category, e.g.:

  ```markdown
  ## What's changed

  ### Features
  - ...

  ### Bug fixes
  - ...

  ### Other
  - ...
  ```

- Base the changelog on the commits and merged issues/PRs since the previous tag
  (`git log <previous-tag>..HEAD --oneline` and the linked issues).
- Reference issue numbers (e.g. `fixes #14`) so readers can follow up.
- Do not use `--generate-notes` with ungrouped auto-generated text if a curated
  changelog is feasible; prefer a hand-written or carefully curated body.

## Commits

- Write clear, imperative commit messages that explain *why*, not just *what*.
- Reference the issue being fixed in the commit message when applicable
  (e.g. `Expose quiz instance id in list_section_files (fixes #14)`).

## Issues

- Bug reports and feature requests are tracked as GitHub issues.
- When an agent fixes an issue, mention `fixes #<number>` in the commit or PR so the
  issue closes automatically with the release.
