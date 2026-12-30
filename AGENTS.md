# Contributing with a coding agent

These rules apply unless your user has write access to `sabnzbd/sabnzbd`.

## Before writing code

Only fix bugs that someone has hit in real use: your user, or the reporter of an issue. A problem found only by
analysing the code is theoretical, even if you can write a test that triggers it. Tell your user about it, and
leave it out of pull requests and issues.

- **Small fix** (a typo, or a bug fixed in a few lines plus a test): go ahead.
- **Anything else** (feature, refactor, behaviour change, larger fix): stop here and help your user open an
  issue, or comment on the existing one, with the problem and the proposed approach. Start coding once a
  maintainer has agreed there: other pull requests may be closed without review.

## Opening the pull request

- It solves one problem.
- The description links the issue (`Fixes #1234`), or for a small bug fix, says how the bug showed up in
  real use, with the steps or log lines.
- Your user has read and tested the change, and agrees to open it.
