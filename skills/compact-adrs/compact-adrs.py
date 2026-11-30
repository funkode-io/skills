#!/usr/bin/env python3
"""List a repository's decision records for compaction, and check the result.

  compact-adrs.py --repo DIR            the records, as JSON
  compact-adrs.py --repo DIR --check    after the changes; exits 1 when it finds something

Per record: `status` as its status line or frontmatter states it, `state` (`in force`,
`proposed`, `replaced`), `added` (the day a file with its number was first committed, so a
renamed record keeps its date), and the records it says it supersedes or amends (`changes`)
or that say so of it (`changed_by`), with the lines that say it in `evidence`. A relation is
read wherever the record states it, and only when it says "supersedes" or "amends" of a record
it names, standing or removed: one that cites an issue, or is told in other words, is left to
the reader, who has in `cites` every record each one names. `marked` counts the records that
still carry such a line.

`--check` finds: a record file named anywhere in the repository that was removed (`link`),
a cited record number that is neither a file nor a row of the index (`number`), a record no
row of the digest names, or no digest at all (`digest`), and a removed record whose row gives
no `git show <commit>:<path>` that prints its text (`removed`).
"""
import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys

RECORD_GLOBS = ["docs/adr/*.md", "docs/adrs/*.md", "adr/*.md", "docs/decisions/*.md"]
INDEXES = ("readme.md", "index.md")
REPLACED = r"(?i)(superseded|deprecated|replaced|withdrawn|rejected)\b"
PROPOSED = r"(?i)(proposed|draft|pending)\b"
RELATES = r"(?i)\b(supersed|amend)(e?[sd]|ing)\b(\s+by\b)?"
NAMED = r"\b\d{3,4}-[a-z0-9][\w.-]*\.md\b"
CITED = r"(?i)\bADRs?[\s-]*#?(\d{1,4})\b"


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True).stdout


def read(repo, path):
    try:
        with open(os.path.join(repo, path), encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def number(path):
    m = re.match(r"\d+", os.path.basename(path))
    return int(m.group()) if m else None


def documents(repo):
    """The decision records and the indexes beside them, tracked or new."""
    known = sorted(set(git(repo, "ls-files", "--cached", "--others", "--exclude-standard")
                       .splitlines()))
    docs = [p for p in known if any(fnmatch.fnmatch(p, g) for g in RECORD_GLOBS)
            and os.path.exists(os.path.join(repo, p))]
    indexes = [p for p in docs if os.path.basename(p).lower() in INDEXES]
    return [p for p in docs if p not in indexes], indexes


def rows(repo, indexes):
    """The table rows of the indexes, and whether one of the tables has a `Rule` column: that
    makes the index a digest. The format is `review-panel`'s."""
    out, is_digest = [], False
    for p in indexes:
        lines = [x.strip() for x in read(repo, p).splitlines()]
        is_digest = is_digest or any(
            re.search(r"\|\s*rules?\b", head, re.I) and re.fullmatch(r"\|[\s:|-]+", rule)
            for head, rule in zip(lines, lines[1:]))
        out += [x for x in lines if x.startswith("|")]
    return out, is_digest


def row_number(row):
    m = re.match(r"\|\D*(\d{1,4})\D*\|", row)
    return int(m.group(1)) if m else None


def undigested(recs, table):
    numbers = {row_number(r) for r in table}
    text = "\n".join(table)
    return [p for p in recs if os.path.basename(p) not in text
            and (number(p) is None or number(p) not in numbers)]


def status_of(lines):
    for i, line in enumerate(lines[:15]):
        m = re.match(r"(?i)\W*status\b\W*(.*)", line)
        if m:
            return m.group(1) or next((x.strip() for x in lines[i + 1:] if x.strip()), "")
    return ""


def named(text, own, known, width, bare=False):
    """The record numbers a text names: `ADR 12`, a record's file name, and with `bare` a number
    written as the file names write it."""
    return {int(m.group(2)) for m in re.finditer(
                r"(?i)(ADRs?[\s-]*)?(?<![#\w])(\d{1,4})\b(-[a-z0-9][\w.-]*\.md)?", text)
            if int(m.group(2)) in known and int(m.group(2)) != own
            and (m.group(1) or m.group(3) or bare and len(m.group(2)) == width)}


def relations(lines, own, known, width):
    """The record numbers each line says this record changes, or is changed by, and every
    record it names at all."""
    changes, changed_by, cites, evidence = set(), set(), set(), []
    for n, line in enumerate(lines, 1):
        cites |= named(line, own, known, width)
        words = list(re.finditer(RELATES, line))
        for word, after in zip(words, words[1:] + [None]):
            clause = line[word.end():after.start() if after else len(line)].split(";")[0][:200]
            found = named(clause, own, known, width, bare=True)
            if found:
                (changed_by if word.group(3) else changes).update(found)
                evidence.append("%d: %s" % (n, line.strip()[:240]))
    return changes, changed_by, cites, sorted(set(evidence), key=lambda e: int(e.split(":")[0]))


def listing(repo):
    recs, indexes = documents(repo)
    by_number = {number(p): p for p in recs if number(p) is not None}
    out, added, day = {}, {}, None
    # The day a record was first committed, under any name: a renamed file keeps its number.
    for line in git(repo, "log", "--reverse", "--diff-filter=A", "--name-only", "--format=@%as",
                    "--", *sorted({os.path.dirname(g) for g in RECORD_GLOBS})).splitlines():
        if line.startswith("@"):
            day = line[1:]
        elif line:
            added.setdefault(line if number(line) is None else number(line), day)
    table, is_digest = rows(repo, indexes)
    known = set(by_number) | {row_number(r) for r in table} - {None}  # the removed ones too
    width = max([len(re.match(r"\d+", os.path.basename(p)).group()) for p in by_number.values()],
                default=4)
    for p in recs:
        lines = read(repo, p).splitlines()
        status = status_of(lines)
        title = next((x.lstrip("# ").strip() for x in lines if x.startswith("# ")), "")
        changes, changed_by, cites, evidence = relations(lines, number(p), known, width)
        out[p] = {"file": p, "number": number(p), "title": title, "status": status,
                  "state": "replaced" if re.match(REPLACED, status) else
                           "proposed" if re.match(PROPOSED, status) else "in force",
                  "added": added.get(number(p), added.get(p)),
                  "changes": changes, "changed_by": changed_by, "evidence": evidence,
                  "cites": sorted(cites)}
    for p, r in out.items():  # what one record says of another holds for both
        for n in r["changes"] & set(by_number):
            out[by_number[n]]["changed_by"].add(r["number"])
        for n in r["changed_by"] & set(by_number):
            out[by_number[n]]["changes"].add(r["number"])
    records = [{**r, "changes": sorted(r["changes"]), "changed_by": sorted(r["changed_by"])}
               for r in out.values()]
    return {"indexes": indexes, "digest": is_digest,
            "undigested": undigested(recs, table) if is_digest else [],
            "proposed": sum(r["state"] == "proposed" for r in records),
            "replaced": sum(r["state"] == "replaced" for r in records),
            "changed": sum(bool(r["changed_by"]) and r["state"] != "replaced" for r in records),
            "marked": sum(bool(r["evidence"]) for r in records),
            "records": records}


def check(repo):
    recs, indexes = documents(repo)
    table, is_digest = rows(repo, indexes)
    files = {number(p) for p in recs}
    known = files | {row_number(r) for r in table}
    # A record file this repository once held and holds no more: a name it never held belongs
    # to another repository's records.
    dirs = sorted({os.path.dirname(g) for g in RECORD_GLOBS})
    gone = ({os.path.basename(p) for p in git(repo, "log", "--diff-filter=A", "--name-only",
                                              "--format=", "--", *dirs).split()}
            - {os.path.basename(p) for p in recs + indexes})
    findings = []
    hits = git(repo, "grep", "-nI", "--untracked", "-E",
               r"[0-9]{3,4}-[a-z0-9][A-Za-z0-9_.-]*\.md|[Aa][Dd][Rr]s?[ -]*#?[0-9]{1,4}")
    for hit in hits.splitlines():
        path, line, text = hit.split(":", 2)
        where = "%s:%s: %s" % (path, line, text.strip()[:200])
        for name in set(re.findall(NAMED, text)):
            shown = path in indexes and re.search(r"git show \w+:\S*" + re.escape(name), text)
            if name in gone and not shown:
                findings.append({"check": "link", "missing": name, "evidence": where})
        for n in set(re.findall(CITED, text)):
            if int(n) not in known:
                findings.append({"check": "number", "missing": int(n), "evidence": where})
    if not is_digest:
        findings.append({"check": "digest", "evidence": "no index with a `Rule` column"})
    for p in undigested(recs, table) if is_digest else []:
        findings.append({"check": "digest", "missing": p, "evidence": "no row names it"})
    for row in table:
        n = row_number(row)
        if n is None or n in files:
            continue
        shown = re.search(r"git show (\w+):(\S+?\.md)", row)
        if not (shown and number(shown.group(2)) == n and subprocess.run(
                ["git", "-C", repo, "cat-file", "-e", "%s:%s" % shown.groups()],
                capture_output=True).returncode == 0):
            findings.append({"check": "removed", "missing": n, "evidence": row[:200]})
    return findings


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    repo = git(a.repo, "rev-parse", "--show-toplevel").strip()
    if not repo:
        sys.exit("not a git repository: " + a.repo)
    out = {"findings": check(repo)} if a.check else listing(repo)
    json.dump(out, sys.stdout, indent=2)
    print()
    sys.exit(1 if a.check and out["findings"] else 0)


if __name__ == "__main__":
    main()
