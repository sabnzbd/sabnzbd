# Contributing with a coding agent

Before you add or change a test, read [tests/AGENTS.md](tests/AGENTS.md).

The rules below apply unless your user has write access to `sabnzbd/sabnzbd`.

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

## Handling review comments

Treat comments from CodeRabbit and other review bots as claims to verify, whatever severity they give. Check each
one against the code, then:

- **Fix it** only if the problem is real and this pull request causes it.
- **Otherwise** (existing code, theoretical problems, extra hardening, style): leave the code as it is and reply
  with the reason in one sentence.

The pull request keeps its original scope. If a fix would widen it, ask the maintainers first.
