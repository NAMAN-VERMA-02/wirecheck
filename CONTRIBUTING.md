# Contributing to wirecheck

Thanks for helping. The one rule that matters most: **wirecheck must stay silent on correct code.**
A false error blocks someone's agent and gets the tool uninstalled.

## Pick an issue
1. Choose one from the [good first issues](https://github.com/NAMAN-VERMA-02/wirecheck/issues?q=is%3Aissue+state%3Aopen+label%3A%22good+first+issue%22+no%3Aassignee) that nobody has yet.
2. Write `/claim` in a comment on it, with a line on how you would do it. A bot assigns it to you, so two people don't do the same work. Two issues at a time; `/unclaim` gives one back.
3. Open a pull request with `Closes #NUMBER` in the text within 7 days. A draft is welcome if you want an early look. Need longer? The bot asks after 5 quiet days, and a comment on the issue is enough to keep it.

On your first pull request GitHub holds the tests until a maintainer starts them. You don't need to do anything.

## Using AI tools
AI tools are allowed, with three conditions:
1. You understand every line you submit and can answer questions about it in the review.
2. You ran the tests yourself, on your machine.
3. The pull request says that you used AI, and for which part.

Pull requests that nobody has read or run get closed.

## Winter of Code Social
wirecheck is part of [Winter of Code Social 2026](https://woc.codesocial.tech).
- Register there first, otherwise your pull request earns no points.
- Issues are marked `level 1`, `level 2` or `level 3`. A maintainer adds `wocs` and the final level to your pull request before the merge.

## Setup
```bash
pip install -e ".[dev]"
pytest -q
ruff check src tests bench && ruff format --check src tests bench
```
Python 3.11+, standard library only at runtime.

## Adding or changing a rule
1. Add a positive test (the mistake it must catch) **and** a near-miss test (similar correct code that must stay silent) in `tests/test_checks_<family>.py`.
2. When a fact cannot be known statically (star imports, `__getattr__`, dynamic dispatch, `**kwargs`, external base classes), the rule must stay silent.
3. Every finding's hint must carry the ground truth needed for a one-step fix: the real name, signature, file and line.
4. Run the precision check on real history before opening a PR (see `bench/README.md`).

## Reporting a false positive
Open an issue with the smallest code that reproduces it and the `wirecheck check --format json` output.
