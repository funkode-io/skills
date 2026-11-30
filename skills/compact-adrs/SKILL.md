---
name: compact-adrs
description: Compact a repository's decision records (ADRs) so each decision is stated once, as it stands today, and write the digest `review-panel` reads. Settles records still marked proposed, removes superseded ones, folds amendments and repeated decisions into one record, puts contradictions to the owner, and widens a rule narrower than its reasoning. Use when asked to compact, prune or clean up ADRs or decision records, or when `agent-readiness` reports superseded, amended or proposed records or no digest.
---

# Compact the decision records

A reader learns each decision from one record, as it stands **today**. How it got there is git's to keep, and the index says where to find it. You propose, the owner picks, and the changes land in one pull request with one commit per step.

## 1. List the records

```bash
python3 <this skill's directory>/compact-adrs.py --repo .
```

Per record: `status` as written, `state` (`in force`, `proposed`, `replaced`), `added` (the day it was first committed), the records it says it supersedes or amends (`changes`) or that say so of it (`changed_by`) with the lines in `evidence`, and every record it names (`cites`). `digest` is true when the index beside the records has a `Rule` column. The counts at the top are of what the records mark themselves: `changed` is the records another says it changes, `marked` those that still carry a "supersedes" or "amends" line. What no record marks is found by reading, in step 3.

## 2. Settle the status

A record is in force from the day it is written until a later one supersedes it, with or without a status line. So `proposed` on the default branch is a question, and it comes before every other: show the owner each `proposed` record (number, title, date added, the records it changes or replaces) in one table, and ask of each whether it is **in force** or **withdrawn**. Withdrawing a record puts back in force what it replaced: say so in its row.

Done when the owner has answered for every one; with none proposed, go on. Read no record and propose nothing before that: what follows depends on which records stand.

## 3. Read every record

In full, each one, and the code wherever a judgement below turns on it. As you read, keep a table outside the repository with one row per record that stands: its decision in one sentence, the rules a change must keep in the record's own words, and its subject (what it decides for). It is the draft of the digest. A row whose rules will not fit in a sentence or two is a sign that its record holds more than one decision: ask the owner whether to split that record. A record holds several rules, and a finding is about one of them. Then find:

- **Removed**: a record whose state is `replaced`, that the owner withdrew, or that only restates general practice or what the code or the language already guarantees. A rule of a `replaced` record that is still in force and that the record replacing it does not state moves there, or it is lost with the file.
- **Stated twice**: two records that state the same decision, or a part of it. Check every pair in `changed_by`, and what each record says of every record in its `cites`: a later record may restate an earlier one or change it with no mark at all, or with another word ("refines", "builds on", "settles"). Each such pair takes the fold test below.
- **History**: a record that tells how its decision was reached: a revision or addendum block, a status that cites the issue which amended it, a struck-through line, "the first version of this", an account of what another record used to say. It is rewritten to state today's decision. A design it dropped becomes a rejected option with its reason.
- **Contradiction**: two statements in force, in two records or in one, where a change that one allows the other forbids. Quote both and name such a change. It is the owner's to say which stands. Where the later record names the earlier one or argues against its rule, it meant the change: that is a pair stated twice, and the later one stands.
- **Narrow**: a rule that names one member of the class its reasoning is about. Give the sentence of reasoning and the sentence of rule, quoted, a member of the class the rule leaves out that the repository or another record already has, and the rule in the class's terms: what the quoted reasoning already decided and nothing more. Where the compiler, a lint or a test already refuses what the wider rule forbids, there is nothing to add. A case the reasoning is silent on is a new decision: list it as a question for the owner.

Code you meet that does otherwise than a record says is a question for the owner too: which of the two is right is not yours to say. This is no audit of the code against the records.

### The fold test

Think of the reviewer who holds a change to these records. *Would a reviewer who opens one of the two always have to open the other?*

- **Yes**: the later record (the higher number) only amends, repeats or extends the earlier decision. **Merge**: rewrite the earlier record to state the decision as it stands today, and remove the later one.
- **No**: each is a decision of its own, and a change can touch one subject and not the other. **Split**: both stay, and each rule is stated in one of them: the record whose subject it belongs to, which for a rule that changed is the later one. The other record may mention it to make a point of its own, with a link; it does not state it.

Done when every record is listed with its findings, or with none, each finding with the lines that say so.

## 4. Brief the owner

Removals first (with each rule that moves out of a replaced record), then folds (the test's answer, and each sentence that changes with its new wording), then histories, then contradictions (both quotes, the change that cannot keep both, what each choice rewrites), then narrow rules with their quotes, then the questions. Ask which to apply: all, a selection, or none, and for each contradiction which statement stands. The full text of every rewrite is the pull request, which the owner reads commit by commit.

## 5. Apply what the owner chose

On a new branch. Before the first commit, note the commit you start from (`git rev-parse --short HEAD`): removed records stay readable there whichever way the pull request is merged. One commit per step, in this order, because each builds on the one before; a step with nothing to do has no commit.

1. **Status**: each record the owner confirmed is marked `accepted`, wherever the record keeps its status. Only that word changes here; what else the status line says goes with the folds.
2. **Removals**: delete the file and move its row to a table of removed records in the index: `README.md` beside the records, or the `index.md` already there. Its number is never given to another record, because numbers are cited in code, issues and commit messages.

   ```markdown
   ## Removed records

   A new record takes the number after the highest in either table.

   | # | Decision | Why removed | Text |
   | --- | --- | --- | --- |
   | 0018 | Copy is stored as blocks | superseded by [0022](0022-copy-is-markdown.md) | `git show 1a2b3c4:docs/adr/0018-copy-is-blocks.md` |
   ```

3. **Folds**: the merges, the splits and the histories. A record merged away is removed as in the step above, its row saying which record it was merged into.
4. **Contradictions**: the statement that lost is rewritten or deleted where it stands. A record left with no rule of its own is removed as above.
5. **Wording**: each narrow rule gets the wording the owner approved.
6. **Digest**: write or refresh the table of the records that stand, in the same index, above the removed ones, from the table of step 3 and what the commits before changed. One row per record: its number, its title linked to its file, the rules a change must keep, and its status (`accepted` for a record with no status line). A row is there to tell a reviewer which record to open: in a sentence or two of the record's own words it names everything the record rules on, and leaves the detail to the record. `review-panel` opens a record only when its row covers what the change does, and reports a row that says more than its record. Inside a cell a `|` is written `\|`.

   ```markdown
   | # | Decision | Rule a change must keep | Status |
   | --- | --- | --- | --- |
   | 0022 | [Copy is one Markdown document per locale](0022-copy-is-markdown.md) | Copy is stored and served as sanitized Markdown, one document per locale. | accepted |
   ```

When the last commit is in, every record the owner let you change states today's decision and its reasons, with no trace of the order they were reached in: no "supersedes", "amends" or "amended by", in its status or its text. A record the owner left as it is stays whole: change no sentence of it. And in every commit that removes a file, repair what named it, anywhere in the repository: a link goes to the record that now holds the decision, and a citation of the number stays, since the index still answers for it.

## 6. Check, then open the pull request

```bash
python3 <this skill's directory>/compact-adrs.py --repo . --check
```

It exits 1 with what is left: `link` (a removed file is still named), `number` (a cited record is neither a file nor a row), `digest` (a record has no row), `removed` (a removed record's row gives no `git show` that prints it). After each commit there is no `link`; after the last there is nothing.

Then run the listing of step 1 again: `proposed`, `replaced`, `changed` and `marked` count what still stands uncompacted. The pull request body says what was removed, merged, split and reworded, and what is left: each record those counts name, each proposal the owner declined, and each question still open.
