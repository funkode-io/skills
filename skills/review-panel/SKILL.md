---
name: review-panel
description: Review a PR branch with a panel of isolated reviewers (correctness, attacker, smells, spec, curator, security, data, UI, repo rules) run in parallel in fresh sessions, then a checker, ending in a Copilot-style verdict. Use when asked to review a PR or branch locally, replace a Copilot review, or get a PR to approval.
---

# Review panel

A **panel** is a set of reviewers, each a fresh session of the harness you run in (Claude Code or pi) that sees only the diff, the repository at HEAD and the linked issue, never the PR body or your summary. [`review-panel.py`](review-panel.py) runs them in parallel, then a **checker** that keeps only proven findings, prints the verdict line first, and posts the round as a pull request review:

- `🟢 Approval recommended`: no findings.
- `🟡 Changes recommended`: notes only, non-blocking.
- `🔴 Changes required`: at least one blocking finding.
- `🔵 Needs a closer look`: no findings, but a named risky area needs the owner. It goes to the owner and never triggers another round.

```bash
PANEL=<this skill's directory>/review-panel.py
LEDGER=$(git rev-parse --git-dir)/review-panel-<PR number>.json
```

## Setup (once per machine)

Reviewers run on the harness that starts the script, read from its environment: pi from a pi session, Claude Code otherwise; `--runner claude|pi` overrides, and the report names the one that ran. They use that harness's login of whoever runs the panel, with none of that user's rules, memory, skills, extensions or MCP servers.

- **Claude Code**: `claude` logged in with `/login`; an API key or token in the environment is not passed on, and no settings file is loaded. The attacker and checker run commands in Claude Code's sandbox, which on Linux needs `bubblewrap` and `socat`; without them those two sessions refuse to start.
- **pi**: `pi` logged in with `/login`, and [`srt`](https://github.com/anthropics/sandbox-runtime) (`npm install -g @anthropic-ai/sandbox-runtime`). pi has no sandbox, so every session's shell runs inside `srt`, and `read`, its one file tool, is held to the same folders. A reviewer reads its clone and what it is handed, nothing else of the home or temp folder, keeps nothing it writes and has no network. The attacker and the checker write their clone and the toolchain caches, reach the package registries, and read the home folder, where the toolchains are. No session reads pi's login or another reviewer's answer. pi has no flag to leave out its own `settings.json`, so the caller's thinking budgets, compaction, retries, proxy and shell path still apply. On Linux `srt` needs `bubblewrap`, `socat` and `ripgrep` (pi's own copy serves when the machine has none). Without a working `srt` no session starts. Not yet run on macOS ([#37](https://github.com/funkode-io/skills/issues/37)).

## 1. Plan

`python3 $PANEL plan --repo . --ledger $LEDGER` prints the round, the files in scope, path hints, the Rules topics matched from `applyTo` globs (`rule_topics`, and `rule_topics_unmoved`), `unanswered`, `spec_docs` (the glossary and decision records), `spec_digest`, `spec_changed`, `spec_warnings`, `presentation` and `readiness`.

- `spec_digest` is the index of the decision records (`README.md` or `index.md` beside them) when its table has a `Rule` column: per record its number, the decision, the rule a change must keep and its status. `spec` then reads the digest and opens only the records the change touches, plus those in `spec_undigested`, which no row names. A row says what its record says: `spec` reports a row that says more than its record and does not apply it. With no digest `spec` chooses the records to read from their file names, and the report warns of it and names the ones it opened.
- `spec_changed` lists the glossary and decision records the change adds or edits. `spec_warnings` is what the script can say of them with no reviewer: a record no row of the digest names, a record edited while the digest is left as it was, records changed together with code, and a record that says it supersedes or amends one that still stands. The report prints them under the verdict; they are no part of it. Tell the user.
- `presentation` lists the changed files that hold what a user sees: markup, style and template files by path, and Rust files by the changed lines that fall inside the macro a UI crate writes markup in (`rsx!`, `html!`, `view!`). In a repository that depends on such a crate, a change elsewhere in a `.rs` file does not count.
- `readiness.stale: true`: the `agent-readiness` skill has never checked this repository (`checked: null`) or not for 90 days. It finds what a tool or a recorded decision can settle for every change (a missing lint, a property-testing tool, a digest), which no reviewer here looks for. Tell the user and recommend running it; the panel runs either way.
- `rule_topics` holds the rule topics that get a session, each with the files it has not judged as they are: all its files when it never ran or one of its rule files changed, else those whose change moved since the round it last ran in. A topic follows this record and not the round's scope. `rule_topics_unmoved` names the topics with nothing to judge. Only a posted round counts as run.
- `unanswered`: posted findings of earlier rounds that are neither fixed nor declined. Each one counts in the verdict of every round until it is answered: a blocking one keeps it red, any other keeps it from green. Settle them first (step 5).
- `skip: true`: the PR's own change (its patch-id) is unchanged since the last round, for example after a main merge that touched none of its lines. Report `standing_verdict` and stop; once every finding of a 🟡 or 🔴 round is fixed or declined it is 🟢, or 🔵 when that round named areas for the owner.
- `round` above 5: stop and ask the user whether to continue.

## 2. Choose the reviewers

Read the diff. Correctness, Attacker and Smells always run: any edit can add a smell. Add:

- `spec` when the PR links an issue (pass `--issue`) or `spec_docs` is non-empty: it checks the change against the issue, the glossary and the decision records;
- `security` when it touches auth, input parsing, secrets, bot or web surfaces;
- `data` when it touches migrations, events or the command handlers that record them, projections, or money maths;
- `ui` when `presentation` is non-empty: it reviews how the interface behaves for the person using it, against the repository's own UI rules where it has them. With an approved prototype (`--prototype`, `--screenshots`) it also compares the change with it;
- `rules` when `rule_topics` is non-empty. Pass `--topics <rule file>` only for a rule area the paths cannot show.

`curator` is not yours to choose: the script starts it when `spec_changed` holds the glossary or a decision record, and only then. It reviews that text itself, not the code against it: a rule narrower than its reason, a sentence that is neither the decision, its reason nor a rejected option, a glossary definition that is one example. The checker keeps a finding on those documents by what it quotes (is the text correct, complete, and no longer than that), where a finding on code needs a wrong result.

`path_hints` are hints; the diff decides. When you cannot tell whether a reviewer applies, ask the user, naming the reviewer and what made it unclear.

Done when every reviewer is in or out with a one-line reason.

## 3. Run

```bash
python3 $PANEL run --repo . --ledger $LEDGER --model <reviewer model> --implementer-model <yours> \
  --reviewers correctness,attacker,smells,spec,rules --issue <N> --out <scratch dir>
```

The reviewer model differs from the one that wrote the change; on pi it is `provider/id`, as `pi --list-models` prints it. The script picks the depth: rounds 1-2 review the whole diff at high effort; round 3 on reviews only files whose own change moved, blocking findings only. After a main merge, only files whose own change moved are reviewed, in any round. Exit 2 means a session failed: rerun, the ledger is untouched. The report names the decision records `spec` read, taken from its tool calls (every session's messages are in `<out>/<reviewer>.jsonl`; on pi its system prompt is in `<out>/<reviewer>.system.md`). Under the verdict, `Not run:` names every reviewer without a session and the fact behind it: not chosen, the round it last ran in, what in the change pointed to it (its path hint, presentation files, rule topics, an issue or spec documents), or, for a rule topic, why it had nothing to judge. Tell the user when it names a reviewer that ran in an earlier round, or one the change points to. The report ends with the tool calls refused to the reviewers: a session is never asked, so that list is the only sign that a reviewer could not read something.

## 4. Post

```bash
python3 $PANEL post --repo . --ledger $LEDGER --pr <PR number or URL> --out <scratch dir>
```

One pull request review per round: the verdict is its body, each finding is an inline comment on its line, with a one-click suggestion when the checker proved the replacement. Findings on lines outside the diff stay in the body. A finding that repeats an open one continues in that finding's thread. Exit 2 means GitHub refused an anchor and nothing was posted: rerun with `--body-only`.

## 5. Act on the verdict

- 🟢: done.
- 🟡 / 🔴: settle every finding, then commit, push, run `post` again without `--out` (it answers each settled thread, fixed or declined, and resolves it) and go back to step 1.
  - Fixed, by your own commit: `python3 $PANEL fixed --ledger $LEDGER --commit <sha> "<title>"`.
  - Declined: `python3 $PANEL decline --ledger $LEDGER --reason "<why, and where it was decided>" "<title>"`; reviewers re-raise a declined title only with new evidence. Reviewers never see the PR body, so a decision made after the issue was written reads as a spec deviation: decline it, citing where the decision is recorded.
- A finding with a `To answer:` list is the owner's decision: put its questions to the owner with the finding's evidence, and change the code only after the answer.
- 🔵: report the named areas to the owner and stop.
- **Pre-existing bugs**: `easy` ones you fix in this PR with a note in the PR body; for `hard` ones propose a follow-up issue.
