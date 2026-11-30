---
name: agent-readiness
description: Check whether a repository is ready for agent coding and review, and propose the changes that make it so, in the tools, CI guards, rule files and decision records that stop an error before a review sees it. Use when asked whether a repo is ready for agentic coding, to check or audit a repository's setup or configuration for agents, or when `review-panel` reports the check was never run or is old.
---

# Agent readiness: repository check

An error a tool or a recorded decision can prevent should never reach a review. A **gap** is a place where this repository lets one through. The check reports every gap with the change that closes it, and ends in a pull request the owner chose the contents of.

## 1. Collect the facts

```bash
python3 <this skill's directory>/agent-readiness.py --repo . --measure
```

One fact per check: `status` (`ok`, `gap`, `note` for a recommendation the repository cannot be required to follow, `n/a`), `evidence` as `file:line: text`, and `fix`. `--measure` builds the code to count what each missing lint flags today; leave it out when the code cannot be built here, and say the counts are missing. `languages` names the ones found and not checked: report them as unchecked, never as passing.

## 2. Confirm what a search decided

A fact marked `by: search` was decided by looking for words, so it can be wrong in both directions. For each one, open the lines in `evidence` and keep `ok` only when they state:

- `always-on-context`: a CI step that fails when the rule files loaded in every session outgrow a ceiling;
- `architecture`: which part of the code may depend on which, and what enforces it;
- `ui-accessibility`: whether accessibility is required, and to which level;
- `ui-design-system`: where components, themes, icons and fonts come from.

For a `gap`, search the rule files and decision records in your own words before reporting it. These are stances: report one as present or missing, never as right or wrong.

Done when every `by: search` fact has a line you read behind it, or is confirmed missing.

## 3. Brief the owner

Gaps first, then notes. For each: what is missing, the evidence, the exact change, and what the change will cost today (the measured count of sites a lint flags). Then ask which changes to apply: all, a selection, or none, and whether to open a pull request with them.

## 4. Apply what the owner chose

On a new branch. A lint goes in together with the repair of every site it flags, so the pull request passes CI. The gaps in the decision records (`adr-*`) are closed by the `compact-adrs` skill, in a pull request of their own.

## 5. Record the run

```bash
python3 <this skill's directory>/agent-readiness.py --repo . --record
```

Run it after the changes, so `docs/agents/agent-readiness.md` holds the repository as the pull request leaves it: the date, the commit, and every check with its status. Commit it with the changes, or alone when the owner applied none: `review-panel` reads its date on every pull request.
