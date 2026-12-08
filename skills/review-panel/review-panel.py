#!/usr/bin/env python3
"""Run a panel of isolated reviewers over a PR branch, then a checker.

  review-panel.py plan    --repo DIR --ledger FILE [--base main]
  review-panel.py run     --repo DIR --ledger FILE --model M --reviewers a,b,... [options]
  review-panel.py post    --repo DIR --ledger FILE --pr N|URL [--out DIR] [--dry-run]
  review-panel.py fixed   --ledger FILE --commit SHA "finding title" ...
  review-panel.py decline --ledger FILE --reason WHY "finding title" ...

`plan` prints the facts the caller chooses reviewers from (JSON). `run` prints the
verdict line first, then the findings, and records the round in the ledger. `post`
publishes the round in DIR as one pull request review (verdict in the body, one inline
comment per finding) and replies in the threads of findings since `fixed` or declined.
Exit codes: 0 verdict printed or posted, 2 panel incomplete or review refused (ledger
untouched), 3 round limit, 1 usage or setup error.
"""
import argparse
import collections
import concurrent.futures
import datetime
import fnmatch
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROMPTS = os.path.join(HERE, "reviewers")
ALWAYS = ["correctness", "attacker", "smells"]
# The reviewers the caller chooses. What in a change points to each one: the phrase the report
# says it with, and its count from the run's arguments and the plan's facts.
Pointer = collections.namedtuple("Pointer", "phrase count")
PATH_HINT = "changed files matching its path hint: %d"
OPTIONAL = {
    "spec": Pointer("linked issue and spec documents: %d",
                    lambda a, f: bool(a.issue) + len(f["spec_docs"])),
    "security": Pointer(PATH_HINT, lambda a, f: len(f["path_hints"].get("security", []))),
    "data": Pointer(PATH_HINT, lambda a, f: len(f["path_hints"].get("data", []))),
    "ui": Pointer("presentation files changed: %d", lambda a, f: len(f["presentation"])),
    "rules": Pointer("rule topics with something to judge: %d",
                     lambda a, f: len(f["rule_topics"])),
}
MAX_ROUND = 5
VERDICTS = {
    "red": "🔴 Changes required",
    "yellow": "🟡 Changes recommended",
    "blue": "🔵 Needs a closer look",
    "green": "🟢 Approval recommended",
}
# Path hints only; the caller's assessment decides. Topic matching for Rules uses applyTo.
HINTS = {
    "security": r"auth|login|session|token|secret|crypt|password|permission|telegram|bot|webhook|"
                r"handler|route|api/|parse|deserial|upload|cors|csrf|\.env",
    "data": r"migration|\.sql$|schema|events?[/_.]|event_?store|aggregate|projection|repositor|ledger|balance|price|"
            r"money|amount|decimal|fee|pnl",
}
# Presentation code, which `ui` reviews: by path, and in Rust by the macro a UI crate writes
# markup in. Where the repository depends on such a crate, a `.rs` file counts only for the
# changed lines inside an invocation of its macro.
MARKUP = (r"\.(html|css|scss|tsx|jsx|vue|svelte)$|"
          r"(templates|assets|web|ui|static)/(?!.*\.(ya?ml|json|xlsx?|csv|toml)$)")
MACROS = {"dioxus": "rsx", "maud": "html", "yew": "html", "leptos": "view", "sycamore": "view"}
DEPENDS = r"(?m)^(?:\[[\w.-]*dependencies\.)?(%s)\b" % "|".join(MACROS)
RUST_SKIP = re.compile(r"""//[^\n]*|/\*|b?r(#*)"[\s\S]*?"\1|b?"(?:\\[\s\S]|[^"\\])*"|"""
                       r"""b?'(?:\\.[^'\n]*|[^'\\\n])'""")
RULE_FILES = ["AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md"]
GLOSSARIES = ["GLOSSARY.md", "CONTEXT.md"]
SPEC_GLOBS = GLOSSARIES + ["docs/adr/*.md", "docs/adrs/*.md", "adr/*.md", "docs/decisions/*.md"]
INDEXES = ("readme.md", "index.md")
RELATES = r"(?i)\b(supersed|amend)(e?[sd]|ing)\b"
SEPARATE = ("Recommended to separate code from decision records and the glossary, unless this "
            "decision was taken during the implementation of this pull request.")
READERS = ("cat", "sed", "head", "tail", "nl", "less")
# Written by the `agent-readiness` skill, which checks the repository and not a change.
READINESS = "docs/agents/agent-readiness.md"
READINESS_DAYS = 90

FINDING = {
    "type": "object",
    "required": ["title", "severity", "file", "line", "problem", "evidence"],
    "properties": {
        "title": {"type": "string"},
        "severity": {"enum": ["blocking", "note"]},
        "file": {"type": "string"},
        "line": {"type": "integer"},
        "problem": {"type": "string"},
        "evidence": {"type": "string", "description": "quoted line, spec line, rule, or reasoning"},
        "proof": {"type": "object", "properties": {"command": {"type": "string"},
                                                   "output": {"type": "string"}}},
        "preexisting": {"type": "boolean", "description": "true when the bug is not in this diff"},
        "suggestion": {
            "type": "object", "required": ["start_line", "end_line", "replacement"],
            "description": "only when the whole fix is replacing these lines of `file` at HEAD",
            "properties": {"start_line": {"type": "integer"}, "end_line": {"type": "integer"},
                           "replacement": {"type": "string", "description": "the new text of "
                                           "those lines, complete and indented; empty deletes"}}},
    },
}
BRIEF = {"bullets": {"type": "array", "items": {"type": "string"}},
         "questions": {"type": "array", "items": {"type": "string"}}}
REVIEWER_SCHEMA = {
    "type": "object",
    "required": ["findings"],
    "properties": {
        "findings": {"type": "array", "items": FINDING},
        "safety_fact": {"type": "string"},
        "attention": {"type": "array", "items": {"type": "string"}},
    },
}
CHECKER_SCHEMA = {
    "type": "object",
    "required": ["findings", "preexisting", "attention", "dropped"],
    "properties": {
        "findings": {"type": "array", "items": {**FINDING, "required": FINDING["required"] + [
            "bullets"], "properties": {
            **FINDING["properties"], **BRIEF,
            "reviewers": {"type": "array", "items": {"type": "string"}},
            "same_as": {"type": "string", "description": "title of the open earlier finding this "
                                                         "repeats"}}}},
        "preexisting": {"type": "array", "items": {
            "type": "object",
            "required": ["title", "file", "line", "problem", "effort", "fix", "bullets"],
            "properties": {**BRIEF, "title": {"type": "string"}, "file": {"type": "string"},
                           "line": {"type": "integer"}, "problem": {"type": "string"},
                           "effort": {"enum": ["easy", "hard"]}, "fix": {"type": "string"}}}},
        "attention": {"type": "array", "items": {"type": "string"}},
        "dropped": {"type": "array", "items": {
            "type": "object", "properties": {"title": {"type": "string"},
                                             "reason": {"type": "string"}}}},
    },
}


def die(msg, code=1):
    print("review-panel: " + msg, file=sys.stderr)
    sys.exit(code)


def git(repo, *args, stdin=None):
    args = ("-c", "core.quotepath=off") + args  # a non-ASCII file name is printed as it is
    r = subprocess.run(["git", "-C", repo, *args], input=stdin, capture_output=True, text=True,
                       errors="backslashreplace")  # bytes that are not UTF-8 do not stop a round
    if r.returncode != 0:
        die("git %s: %s" % (" ".join(args), r.stderr.strip()))
    return r.stdout


def patch_id(repo, diff):
    out = git(repo, "patch-id", "--stable", stdin=diff).split()
    return out[0] if out else ""


def load_ledger(path):
    if not os.path.exists(path):
        return {"round": 0, "declined": []}
    with open(path) as f:
        ledger = json.load(f)
    ledger.setdefault("round", 0)
    ledger.setdefault("declined", [])
    return ledger


def save_ledger(path, ledger):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(ledger, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def glob_match(path, pattern):
    """applyTo glob: `**` spans directories; a pattern without `/` matches the basename."""
    pattern = pattern.strip()
    if not pattern:
        return False
    rx = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            rx += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            rx += ".*"
            i += 2
        elif pattern[i] == "*":
            rx += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            rx += "[^/]"
            i += 1
        else:
            rx += re.escape(pattern[i])
            i += 1
    target = path if "/" in pattern else os.path.basename(path)
    return re.fullmatch(rx, target) is not None


def same_or_import(repo, a, b):
    """True when b repeats a or only imports it (`@AGENTS.md`)."""
    with open(os.path.join(repo, a), encoding="utf-8") as fa, open(os.path.join(repo, b),
                                                                   encoding="utf-8") as fb:
        ta, tb = fa.read(), fb.read()
    return ta == tb or tb.strip() == "@" + a


def apply_to(text):
    m = re.match(r"---\n(.*?)\n---", text, re.S)
    if not m:
        return None
    lines = m.group(1).splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("applyTo:"):
            value = line.split(":", 1)[1].strip()
            if value:  # one line: "a,b" or ["a", "b"]
                value = value.strip("[]")
                return [g.strip().strip("'\"") for g in value.split(",") if g.strip()]
            globs = []  # YAML list on the following lines
            for item in lines[i + 1:]:
                if not item.strip().startswith("-"):
                    break
                globs.append(re.sub(r"\s+#.*$", "", item.strip()[1:].strip()).strip("'\""))
            return globs or None
    return None


def rule_topics(repo, files):
    """Deterministic: repo-wide rules plus every applyTo file that a changed path matches."""
    topics = []
    wide = [p for p in RULE_FILES if os.path.isfile(os.path.join(repo, p))]
    if "AGENTS.md" in wide and "CLAUDE.md" in wide and same_or_import(repo, "AGENTS.md", "CLAUDE.md"):
        wide.remove("CLAUDE.md")
    # Nested AGENTS.md / CLAUDE.md in a changed file's ancestor directories are path-scoped too.
    for f in files:
        d = os.path.dirname(f)
        while d:
            for name in ("AGENTS.md", "CLAUDE.md"):
                p = os.path.join(d, name)
                if os.path.isfile(os.path.join(repo, p)) and p not in wide:
                    wide.append(p)
            d = os.path.dirname(d)
    topics.append({"topic": "repo-wide", "rules": wide, "files": files})
    idir = os.path.join(repo, ".github", "instructions")
    if os.path.isdir(idir):
        for name in sorted(os.listdir(idir)):
            if not name.endswith(".md"):
                continue
            rel = ".github/instructions/" + name
            with open(os.path.join(idir, name), encoding="utf-8") as fh:
                globs = apply_to(fh.read())
            if not globs:
                continue
            if globs == ["**"] or all(g.strip() == "**" for g in globs):
                # Applies to every path (commit messages, PR bodies); fold into repo-wide.
                topics[0]["rules"].append(rel)
                continue
            hit = [f for f in files if any(glob_match(f, g) for g in globs)]
            if hit:
                topics.append({"topic": name[:-len(".instructions.md")] if name.endswith(
                    ".instructions.md") else name[:-3], "rules": [rel], "files": hit})
    return name_topics([t for t in topics if t["rules"]], set())


def name_topics(topics, taken):
    """Each topic gets the name of its session, unique among `taken` and one another."""
    for t in topics:
        slug = "rules-" + re.sub(r"[^a-z0-9-]+", "-", t["topic"].lower())
        t["name"], n = slug, 2
        while t["name"] in taken:
            t["name"], n = "%s-%d" % (slug, n), n + 1
        taken.add(t["name"])
    return topics


def topic_basis(repo, topics, per_file):
    """Per rule topic, what its judgement rests on: the change in each file it matched, and its
    rule files as the sessions read them, at HEAD."""
    paths = sorted({r for t in topics for r in t["rules"]})
    listed = git(repo, "ls-tree", "-z", "HEAD", "--", *paths).split("\0") if paths else []
    at_head = {x.split("\t")[1]: x.split()[2] for x in listed if x}
    return {t["name"]: {"files": {x: per_file[x] for x in t["files"]},
                        "rules": {r: at_head.get(r) for r in t["rules"]}} for t in topics}


def standing_verdict(ledger):
    """The verdict on the change the last round reviewed: that round's own, until the last of
    its posted findings is fixed or declined. Then nothing is open but the areas it named for
    the owner."""
    answered = ledger.get("posted") == ledger.get("round") and not unanswered(ledger)
    if ledger.get("verdict") in ("red", "yellow") and answered:
        return "blue" if ledger.get("attention") else "green"
    return ledger.get("verdict")


def posted_judgements(ledger):
    """Per rule topic, what its judgement rested on in the round it last ran in. A round counts
    once it is posted: that is when its findings reach the ledger, and so the later verdicts."""
    return {name: then for name, then in ledger.get("judged", {}).items()
            if then["round"] <= ledger.get("posted", 0)}


def files_to_judge(topic, now, then):
    """The files of a rule topic that it has not judged as they are: all of them when it never
    ran or one of its rule files changed since it did, else those whose change differs."""
    if not then or now["rules"] != then["rules"]:
        return topic["files"]
    return [x for x in topic["files"] if now["files"][x] != then["files"].get(x)]


def unanswered(ledger):
    """The findings of earlier rounds that are neither fixed nor declined. A pre-existing bug is
    not one: it never counted in a verdict."""
    return [t for t in ledger.get("threads", [])
            if not t.get("outcome") and t.get("kind") != "preexisting"]


_TRACKED = {}


def spec_docs(repo):
    """The standing spec: the glossary and the decision records."""
    return sorted(p for p in tracked(repo) if any(fnmatch.fnmatch(p, g) for g in SPEC_GLOBS))


def records(docs):
    """The decision records among the spec documents: not a glossary, not an index."""
    return [p for p in docs if p not in GLOSSARIES and os.path.basename(p).lower() not in INDEXES]


def spec_digest(repo, docs):
    """Deterministic: an index of the decision records is a digest when its table has a `Rule`
    column. Returns the digests and the records no row of a digest names; `spec` reads those in
    full. With no digest both are empty and `spec` chooses what to read."""
    digests, named = [], ""
    for p in docs:
        if os.path.basename(p).lower() not in INDEXES:
            continue
        lines = [x.strip() for x in git(repo, "show", "HEAD:" + p).splitlines()]
        if any(re.search(r"\|\s*rules?\b", head, re.I) and re.fullmatch(r"\|[\s:|-]+", rule)
               for head, rule in zip(lines, lines[1:])):
            digests.append(p)
            named += "\n".join(x for x in lines if x.startswith("|")) + "\n"

    def in_a_row(p):
        name = os.path.basename(p)
        number = re.match(r"\d+", name)
        return name in named or bool(number and re.search(
            r"(?m)^\|\D*%s\D*\|" % number.group(), named))
    return digests, [p for p in records(docs) if not in_a_row(p)] if digests else []


def number(path):
    m = re.match(r"\d+", os.path.basename(path))
    return int(m.group()) if m else None


def named(text, own, known, width):
    """The record numbers a text names: `ADR 12`, a record's file name, or a number written as
    the file names write it."""
    return {int(m.group(2)) for m in re.finditer(
                r"(?i)(ADRs?[\s-]*)?(?<![#\w])(\d{1,4})\b(-[a-z0-9][\w.-]*\.md)?", text)
            if int(m.group(2)) in known and int(m.group(2)) != own
            and (m.group(1) or m.group(3) or len(m.group(2)) == width)}


def added_lines(diff):
    """{path: [text, ...]}: the lines the diff adds to each file."""
    out, path, before = {}, None, ""
    for line in diff.splitlines():
        if line.startswith("+++ ") and before.startswith("--- "):
            path = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("+") and path:
            out.setdefault(path, []).append(line[1:])
        before = line
    return out


def spec_warnings(files, docs, digests, undigested, diff):
    """What a script can say of a change to the glossary or the decision records. A warning is a
    line of the report: no finding, and no part of the verdict."""
    changed = [p for p in files if p in docs]
    recs, out = records(changed), []

    def ticked(paths):
        return ", ".join("`%s`" % os.path.basename(p) for p in paths)
    unnamed = [p for p in recs if p in undigested]
    if unnamed:
        out.append("No row of the digest names %s." % ticked(unnamed))
    if digests and not set(digests) & set(files) and [p for p in recs if p not in unnamed]:
        out.append("The change edits %s and leaves the digest %s untouched: check that each row "
                   "still says what its record says." % (
                       ticked(p for p in recs if p not in unnamed), ticked(digests)))
    if changed and not all(any(fnmatch.fnmatch(p, g) for g in SPEC_GLOBS) for p in files):
        out.append(SEPARATE)
    standing = {number(p): p for p in records(docs) if number(p) is not None}
    width = max([len(re.match(r"\d+", os.path.basename(p)).group()) for p in standing.values()],
                default=4)
    added, seen = added_lines(diff), set()
    for p in recs:
        for line in added.get(p, []):
            words = list(re.finditer(RELATES, line))
            for word, after in zip(words, words[1:] + [None]):
                clause = line[word.end():after.start() if after else len(line)].split(";")[0]
                for n in sorted(named(clause[:200], number(p), set(standing), width) - seen):
                    seen.add(n)
                    out.append("`%s` says \"%s\" while `%s` still stands: state the change in "
                               "one of the two records, or remove the replaced one and keep its "
                               "row in the index." % (os.path.basename(p), line.strip()[:120],
                                                      os.path.basename(standing[n])))
    return out


def readiness(repo):
    """When the `agent-readiness` skill last checked the repository, from the record it commits."""
    m = READINESS in tracked(repo) and re.search(
        r"Last checked: (\d{4}-\d{2}-\d{2})", git(repo, "show", "HEAD:" + READINESS))
    if not m:
        return {"checked": None, "stale": True}
    days = (datetime.date.today() - datetime.date.fromisoformat(m.group(1))).days
    return {"checked": m.group(1), "days": days, "stale": days > READINESS_DAYS}


def rust_code(src):
    """Rust source with comments and literals blanked, so its delimiters can be matched."""
    out, pos = [], 0
    while True:
        m = RUST_SKIP.search(src, pos)
        if not m:
            return "".join(out) + src[pos:]
        end = m.end()
        depth = 1 if m.group() == "/*" else 0  # block comments nest
        while depth:
            c = re.compile(r"/\*|\*/").search(src, end)
            if not c:
                end = len(src)
                break
            depth, end = depth + (1 if c.group() == "/*" else -1), c.end()
        out += [src[pos:m.start()], re.sub(r"[^\n]", " ", src[m.start():end])]
        pos = end


def macro_lines(src, macros):
    """The lines of Rust source inside an invocation of one of the macros."""
    code, lines = rust_code(src), set()
    for m in re.finditer(r"\b(?:%s)\s*!\s*[({\[]" % "|".join(macros), code):
        depth, i = 0, m.end() - 1
        while i < len(code):
            depth += (code[i] in "({[") - (code[i] in ")}]")
            if not depth:
                break
            i += 1
        lines.update(range(code.count("\n", 0, m.start()) + 1, code.count("\n", 0, i) + 2))
    return lines


def presentation(repo, base_sha, files):
    """The changed files that hold what a user sees, with the changed lines where a macro decided."""
    def at(rev, path):
        r = subprocess.run(["git", "-C", repo, "show", "%s:%s" % (rev, path)],
                           capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else ""

    macros = sorted({MACROS[c] for p in tracked(repo) if os.path.basename(p) == "Cargo.toml"
                     for c in re.findall(DEPENDS, at("HEAD", p))})
    found = []
    for f in files:
        if not (macros and f.endswith(".rs")):
            if re.search(MARKUP, f, re.I):
                found.append({"file": f, "by": "path"})
            continue
        old, new = set(), set()
        for m in re.finditer(r"(?m)^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@",
                             git(repo, "diff", "-U0", base_sha, "HEAD", "--", f)):
            a, b, c, d = (1 if x is None else int(x) for x in m.groups())
            old.update(range(a, a + b))
            new.update(range(c, c + d))
        lines = sorted(new & macro_lines(at("HEAD", f), macros))
        removed = old & macro_lines(at(base_sha, f), macros)
        if lines or removed:
            found.append({"file": f, "by": ", ".join(x + "!" for x in macros),
                          "lines": spans(lines), "removed": len(removed)})
    return found


def spans(lines):
    """Sorted line numbers as ranges: [3, 4, 5, 9] is "3-5, 9"."""
    runs = []
    for n in lines:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ", ".join(str(a) if a == b else "%d-%d" % (a, b) for a, b in runs)


def tracked(repo):
    if repo not in _TRACKED:
        _TRACKED[repo] = git(repo, "ls-files").splitlines()
    return _TRACKED[repo]


def facts(repo, base, ledger, force=False):
    git(repo, "fetch", "-q", "origin", base)
    base_ref = "origin/" + base
    base_sha = git(repo, "merge-base", base_ref, "HEAD").strip()
    head = git(repo, "rev-parse", "HEAD").strip()
    files = [f for f in git(repo, "diff", "--name-only", base_ref + "...HEAD").splitlines() if f]
    if not files:
        die("no changes against %s" % base_ref)
    diff = git(repo, "diff", base_ref + "...HEAD")
    per_file = {f: patch_id(repo, git(repo, "diff", base_ref + "...HEAD", "--", f)) for f in files}
    pid = patch_id(repo, diff)
    last = ledger.get("files", {})
    changed = [f for f in files if per_file[f] != last.get(f)]
    only_merges = False
    if ledger.get("head") and ledger["head"] != head:
        r = subprocess.run(["git", "-C", repo, "rev-list", "--no-merges", ledger["head"] + "..HEAD",
                            "^" + base_ref], capture_output=True, text=True)
        only_merges = r.returncode == 0 and not r.stdout.split()
    nxt = ledger.get("round", 0) + 1
    # Scope: rounds 1-2 review the whole diff; 3+ or a pure main-merge only the files whose own
    # change moved since the last reviewed round. A forced round on a change in which no file
    # moved reviews all of it again.
    review_all_again = force and not changed
    scope = files if review_all_again or (nxt <= 2 and not only_merges) else changed
    hints = {k: [f for f in files if re.search(rx, f, re.I)] for k, rx in HINTS.items()}
    # A rule topic judges fixed rules against its files, so it follows its own record and not
    # the round's scope. When all of the change is reviewed again, no record counts.
    matched = rule_topics(repo, files)
    basis = topic_basis(repo, matched, per_file)
    judged = {} if review_all_again else posted_judgements(ledger)
    topics = [{**t, "files": files_to_judge(t, basis[t["name"]], judged.get(t["name"]))}
              for t in matched]
    docs = spec_docs(repo)
    digests, undigested = spec_digest(repo, docs)
    return {
        "base": base, "base_sha": base_sha, "head": head, "patch_id": pid,
        "files": files, "_per_file": per_file, "changed_since_last": changed,
        "only_merges_since_last": only_merges, "round": nxt, "scope": scope,
        "blocking_only": nxt >= 3,
        "skip": bool(ledger.get("patch_id")) and ledger["patch_id"] == pid,
        "standing_verdict": standing_verdict(ledger),
        "last_round": ledger.get("round", 0),
        "path_hints": {k: v for k, v in hints.items() if v},
        "rule_topics": [t for t in topics if t["files"]],
        "rule_topics_unmoved": {
            t["name"]: "nothing it judges changed since round %d" % judged[t["name"]]["round"]
            for t in topics if not t["files"]},
        "unanswered": [t["title"] for t in unanswered(ledger)],
        "spec_docs": docs, "spec_digest": digests, "spec_undigested": undigested,
        "spec_changed": [p for p in files if p in docs],
        "spec_warnings": spec_warnings(files, docs, digests, undigested, diff),
        "presentation": presentation(repo, base_sha, files),
        "readiness": readiness(repo),
        "_diff": diff, "_rule_matches": matched, "_basis": basis,
        "_added": git(repo, "diff", "--name-only", "--diff-filter=A", base_ref + "...HEAD").split(),
    }


def cmd_plan(a):
    f = facts(a.repo, a.base, load_ledger(a.ledger))
    json.dump({k: v for k, v in f.items() if not k.startswith("_")}, sys.stdout, indent=2)
    print()


def cmd_outcome(a):
    """Record what the author did with a finding; `post` says it in the finding's thread."""
    ledger = load_ledger(a.ledger)
    threads = [t for t in ledger.get("threads", []) if t.get("outcome") != "fixed"]
    for title in a.titles:
        hit = [t for t in threads if t["title"] == title]
        if a.cmd == "fixed" and not hit:
            die("no open finding titled %r; open: %s" % (title, "; ".join(
                t["title"] for t in threads) or "none"))
        if a.cmd == "decline" and title not in ledger["declined"]:
            ledger["declined"].append(title)
        for t in hit:
            t["outcome"] = "fixed" if a.cmd == "fixed" else "declined"
            t["say"] = "Fixed in %s." % a.commit if a.cmd == "fixed" else "Declined: " + a.reason
    save_ledger(a.ledger, ledger)


def scratch_copy(repo, dest, head, base, base_sha):
    """A throwaway clone at HEAD: no untracked files, no worker notes, no session state."""
    subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", repo, dest], check=True)
    git(dest, "checkout", "-q", "--detach", head)
    git(dest, "update-ref", "refs/remotes/origin/" + base, base_sha)
    return dest


# What the attacker's and the checker's shell may write besides its clone, and reach.
CACHES = ["~/.cargo", "~/.rustup", "~/.npm", "~/.cache", "~/go", "~/.gradle", "~/.m2",
          "~/Library/Caches"]
REGISTRIES = ["crates.io", "index.crates.io", "static.crates.io", "static.rust-lang.org",
              "registry.npmjs.org", "pypi.org", "files.pythonhosted.org", "proxy.golang.org",
              "sum.golang.org", "repo.maven.apache.org", "github.com", "codeload.github.com",
              "objects.githubusercontent.com"]


def sandbox(a, login, exec_):
    """What a session's shell may touch, in the shape Claude Code's settings and `srt` both read:
    the harness's login unreadable, and for the attacker and the checker (`exec_`) the toolchain
    caches writable and the package registries reachable."""
    caches = [os.path.expanduser(c) for c in CACHES if os.path.isdir(os.path.expanduser(c))]
    return {"filesystem": {"denyRead": [login], "allowWrite": caches if exec_ else []},
            "network": {"allowedDomains": REGISTRIES + a.allow_domain if exec_ else []}}


def clean_env(*also):
    """The caller's PATH, HOME and the like, and nothing else of its environment."""
    keep = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TERM", "TMPDIR")
    return {k: os.environ[k] for k in keep + also if k in os.environ}


class Claude:
    """Sessions on Claude Code: a fresh `claude -p` process each, held by its permission rules
    and, for the attacker and the checker, its sandbox."""
    label = "Claude Code"
    started_by = "CLAUDECODE"  # set in the commands a Claude Code session runs
    READ_ONLY = ["Read", "Grep", "Glob", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
                 "Bash(git blame:*)", "Bash(git grep:*)"]
    EXEC = ["Read", "Grep", "Glob", "Bash", "Edit", "Write"]

    @staticmethod
    def login():
        return os.path.abspath(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))

    @staticmethod
    def tools(job):
        return Claude.EXEC if job.get("exec") else Claude.READ_ONLY

    @staticmethod
    def unready(a):
        return ""  # a sandboxed session refuses to start by itself (`failIfUnavailable`)

    @staticmethod
    def settings(a, exec_):
        """Deny the Claude login to every session's file tools; exec sessions also sandbox Bash.

        Read-only sessions run their git commands unsandboxed, and `git blame --contents <file>` or
        a command substitution in a path still reads any file: sandboxing them too is the open fix.
        """
        login = Claude.login()
        # A command's output above this size is saved under the login directory, where no session
        # may read it back; 128000 is the most Claude Code returns inline.
        settings = {"permissions": {"deny": ["Read(/%s/**)" % login, "Edit(/%s/**)" % login]},
                    "bashOutputMaxChars": 128000}
        if exec_:
            settings["sandbox"] = {
                "enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True,
                "allowUnsandboxedCommands": False, **sandbox(a, login, True)}
        return json.dumps(settings)

    @staticmethod
    def start(job, a):
        """The command and the environment of one session: the caller's Claude login and nothing
        else of its environment."""
        tools = Claude.tools(job)
        argv = ["claude", "-p", "--no-session-persistence", "--setting-sources", "",
                "--strict-mcp-config", "--model", a.model, "--effort", job["effort"],
                "--permission-mode", "dontAsk", "--output-format", "stream-json", "--verbose",
                "--tools", ",".join(sorted({t.split("(")[0] for t in tools})),
                "--allowedTools", *tools,
                "--json-schema", json.dumps(job["schema"]),
                "--append-system-prompt", job["system"],
                "--settings", Claude.settings(a, job.get("exec"))]
        for d in [a.inputs] + job.get("add_dirs", []):
            argv += ["--add-dir", d]
        env = clean_env()
        if os.environ.get("CLAUDE_CONFIG_DIR"):
            env["CLAUDE_CONFIG_DIR"] = Claude.login()
        env.update({"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"})
        return argv, env

    @staticmethod
    def result(stream):
        """The last line of the stream, where Claude Code puts the answer, an error (not logged
        in, usage limit: it still exits 0) and the refused tool calls."""
        try:
            env = json.loads((stream.strip().splitlines() or [""])[-1])
        except ValueError:
            return {}
        return env if isinstance(env, dict) else {}

    @staticmethod
    def answer(stream):
        """(the answer or None, what claude said went wrong)."""
        env = Claude.result(stream)
        if env.get("is_error"):
            return None, str(env.get("result") or "claude reported an error")
        out = env.get("structured_output")
        if out is None:
            text = env.get("result", "")
            blocks = re.findall(r"```(?:json)?\s*\n(.*?)\n\s*```", text, re.S)
            for cand in reversed(blocks or [text]):
                try:
                    out = json.loads(cand)
                    break
                except ValueError:
                    continue
        return out, ""

    @staticmethod
    def refused(stream):
        return [(d.get("tool_name", "?"), w.get("file_path") or w.get("command") or w.get("pattern")
                 or "") for d in Claude.result(stream).get("permission_denials") or []
                for w in [d.get("tool_input") or {}]]

    @staticmethod
    def reads(stream):
        """(file, None) for each `Read` that worked and (None, command) for each shell command."""
        calls, failed = {}, set()
        for line in stream.splitlines():
            message = json.loads(line).get("message")
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                asked = block.get("input") or {}
                if block.get("type") == "tool_use" and block.get("name") == "Read":
                    calls[block["id"]] = (asked.get("file_path", ""), None)
                if block.get("type") == "tool_use" and block.get("name") == "Bash":
                    calls[block["id"]] = (None, asked.get("command", ""))
                if block.get("type") == "tool_result" and block.get("is_error"):
                    failed.add(block.get("tool_use_id"))
        return [c for i, c in calls.items() if i not in failed]


class Pi:
    """Sessions on pi: a fresh `pi -p` process each. pi has no sandbox, no permission rule and no
    output schema, so the session loads one extension, pi-session.ts, and nothing else of the
    user's pi: it refuses the file tools the login folder, runs every shell command inside `srt`
    and takes the answer as the arguments of a tool."""
    label = "pi"
    REFUSAL = "Refused by review-panel"  # how pi-session.ts starts the reason it gives a tool
    started_by = "PI_CODING_AGENT"  # set in the commands a pi session runs
    # pi runs its file tools outside `srt`. pi-session.ts holds `read` to the shell's read lists;
    # the session searches, lists and writes with the shell, inside `srt`.
    TOOLS = ["read", "bash", "answer"]

    @staticmethod
    def login():
        return os.path.realpath(os.environ.get("PI_CODING_AGENT_DIR")
                                or os.path.expanduser("~/.pi/agent"))

    @staticmethod
    def tools(job):
        return Pi.TOOLS

    @staticmethod
    def box(a, job, tmp=""):
        """The `srt` settings of one session; pi-session.ts holds the file tools to its two read
        lists. No session reads the round's own folder, where the other reviewers' answers are,
        beyond what it is given there. A read-only reviewer needs no toolchain: it reads nothing
        else of the home folder or the temp folder either, and has no network. Nothing it writes
        reaches the disk: `srt` puts an empty stand-in over a folder closed to reading, gone when
        the command ends, and the folders `srt` opens for writing by itself are closed too."""
        box = sandbox(a, Pi.login(), job.get("exec"))
        box["network"]["deniedDomains"] = []
        fs = box["filesystem"]
        fs["denyRead"].append(a.out)
        # Its clone, what it is handed, and the object store its clone borrows from the repository.
        fs["allowRead"] = [job["cwd"], a.inputs] + job.get("add_dirs", [])
        try:
            with open(os.path.join(job["cwd"], ".git", "objects", "info", "alternates")) as fh:
                fs["allowRead"] += fh.read().splitlines()
        except OSError:
            pass
        if job.get("exec"):
            # A cache can hold a folder that is on PATH (`~/.cargo/bin`). What a build wrote there
            # would be run by name outside the sandbox: `srt` itself, `node`, `pi`, `git`.
            on_path = [d for d in os.environ.get("PATH", "").split(os.pathsep) if os.path.isdir(d)]
            fs.update(allowWrite=fs["allowWrite"] + [job["cwd"], tmp], denyWrite=on_path)
        else:
            fs["denyRead"] += [os.path.expanduser("~"), "/tmp", tempfile.gettempdir()]
            fs["allowRead"] += Pi.srt_package()
            fs["denyWrite"] = ["/tmp/claude", "~/.npm/_logs", "~/.claude/debug"]
        for key in ("denyRead", "allowRead") + ("denyWrite",) * bool(job.get("exec")):
            fs[key] = sorted({os.path.realpath(p) for p in fs[key]})
        # pi downloads a ripgrep of its own when the machine has none.
        box["ripgrep"] = {"command": shutil.which("rg") or os.path.join(Pi.login(), "bin", "rg")}
        return box

    @staticmethod
    def srt_package():
        """Where `srt` is installed: it runs a helper of its own inside the sandbox, and a global
        install is often under the home folder. `srt` on PATH is a link to the package's
        `dist/cli.js` (npm) or a script that names it (pnpm)."""
        try:
            exe = os.path.realpath(shutil.which("srt") or "")
            with open(exe, errors="replace") as fh:
                named = re.search(r"cmd-shim-target=(.+)", fh.read())
        except OSError:
            return []
        return [os.path.dirname(os.path.dirname(os.path.realpath(named.group(1) if named else exe)))]

    @staticmethod
    def unready(a):
        """Why no session may start: a shell command that cannot run inside `srt` does not run."""
        if not shutil.which("pi"):
            return "`pi` is not on PATH"
        path = os.path.join(a.out, "srt-check.json")
        with open(path, "w") as fh:
            json.dump(Pi.box(a, {"cwd": a.inputs}), fh)
        try:
            r = subprocess.run(["srt", "--settings", path, "-c", "true"], capture_output=True,
                               text=True, timeout=60)
            said = "" if r.returncode == 0 else (r.stderr or r.stdout).strip()[-400:] or "it failed"
        except (OSError, subprocess.TimeoutExpired) as e:
            said = str(e)
        return said and (
            "the pi runner runs every shell command inside `srt`, which does not work here: %s\n"
            "Install it with `npm install -g @anthropic-ai/sandbox-runtime`; on Linux it needs "
            "bubblewrap, socat and ripgrep." % said)

    @staticmethod
    def start(job, a):
        """The command and the environment of one session: the caller's pi login and nothing else
        of its environment or its pi configuration."""
        base = os.path.join(a.out, job["name"])
        tmp = job["cwd"] + "-tmp"
        if job.get("exec"):
            os.makedirs(tmp, exist_ok=True)
        with open(base + ".srt.json", "w") as fh:
            json.dump(Pi.box(a, job, tmp), fh)
        with open(base + ".session.json", "w") as fh:
            json.dump({"schema": job["schema"], "refusal": Pi.REFUSAL, "srt": base + ".srt.json",
                       "tmp": tmp, "system": base + ".system.md"}, fh)
        argv = ["pi", "-p", "--mode", "json", "--no-session", "--no-context-files", "--no-skills",
                "--no-extensions", "--no-mcp", "--no-prompt-templates", "--no-themes",
                "--no-approve", "--offline", "--extension", os.path.join(HERE, "pi-session.ts"),
                "--tools", ",".join(Pi.tools(job)), "--model", a.model, "--thinking", job["effort"],
                # Both: a SYSTEM.md of the user's stands in for the one, an APPEND_SYSTEM.md for
                # the other, when the flag is not given.
                "--system-prompt", job["system"],
                "--append-system-prompt", "Give your answer by calling the `answer` tool, once, "
                "as your last action: its parameters are the JSON schema." + (
                    "" if job.get("exec") else "\nYour shell is for reading: it sees your clone "
                    "and what you are handed, keeps nothing it writes and has no network, so a "
                    "build or a test cannot run in it.")]
        return argv, dict(clean_env("PI_CODING_AGENT_DIR"), REVIEW_PANEL_SESSION=base + ".session.json")

    @staticmethod
    def events(stream):
        """The session's events. A line that is no JSON object (a warning that reached stdout) is
        passed over: it must not cost the session its answer."""
        for line in stream.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                yield event

    @staticmethod
    def calls(stream):
        """Every tool call on record: [tool, its arguments, the event that ended it]."""
        calls = {}
        for e in Pi.events(stream):
            if e.get("type") == "tool_execution_start":
                calls[e.get("toolCallId")] = [e.get("toolName"), e.get("args") or {}, {}]
            if e.get("type") == "tool_execution_end" and e.get("toolCallId") in calls:
                calls[e["toolCallId"]][2] = e
        return list(calls.values())

    @staticmethod
    def answer(stream):
        """(the arguments of the last `answer` call or None, the provider's error). pi exits 0
        when the provider fails: the error is in the assistant message it ends on."""
        out, err = None, ""
        for tool, _, end in Pi.calls(stream):
            if tool == "answer" and end and not end.get("isError"):
                out = (end.get("result") or {}).get("details")
        for e in Pi.events(stream):
            message = e.get("message")
            if isinstance(message, dict) and message.get("stopReason") == "error":
                err = str(message.get("errorMessage") or "pi reported an error").strip()
        return out, err

    @staticmethod
    def refused(stream):
        """The calls the extension refused, and the shell commands that name the login folder:
        the sandbox shows it empty, so whatever such a command wanted from it, it did not get."""
        out = []
        for tool, args, end in Pi.calls(stream):
            command = re.sub(r"~(?=/)|\$\{?HOME\}?", os.path.expanduser("~"),
                             args.get("command") or "")
            said = ((end.get("result") or {}).get("content") or [{}])[0].get("text") or ""
            if said.startswith(Pi.REFUSAL):
                out.append((tool, args.get("path") or ""))
            elif Pi.login() in command:
                out.append((tool, command))
        return out

    @staticmethod
    def reads(stream):
        """(file, None) for each `read` that worked and (None, command) for each shell command.
        pi takes a path with `@` or `file://` in front."""
        return [(re.sub(r"^(@|file://)", "", args.get("path", "")), None) if tool == "read"
                else (None, args.get("command", "")) for tool, args, end in Pi.calls(stream)
                if tool in ("read", "bash") and not end.get("isError")]


RUNNERS = {"claude": Claude, "pi": Pi}


def run_session(job, a):
    """One fresh session of the runner; returns (name, parsed JSON or None, error, seconds)."""
    name = job["name"]
    argv, env = a.runner.start(job, a)
    log = os.path.join(a.out, name + ".json")
    start = time.time()
    try:
        # The prompt goes on stdin: a positional after variadic --add-dir would be read as a dir.
        r = subprocess.run(argv, cwd=job["cwd"], env=env, input=job["prompt"],
                           capture_output=True, text=True, timeout=a.timeout)
        stream, err = r.stdout, r.stderr if r.returncode else ""
    except subprocess.TimeoutExpired:
        stream, err = "", "timeout after %ss" % a.timeout
    # The stream is every message of the session; on Claude Code its last line is the result.
    with open(log + "l", "w") as fh:
        fh.write(stream)
    with open(log, "w") as fh:
        fh.write((stream.strip().splitlines() or [""])[-1] or err)
    out, failure = a.runner.answer(stream)
    return (name, out if isinstance(out, dict) and "findings" in out else None, err or failure,
            round(time.time() - start))


def stream_of(a, name):
    with open(os.path.join(a.out, name + ".jsonl"), encoding="utf-8") as fh:
        return fh.read()


def refused(a, names):
    """Tool calls the sessions were refused, read from each session's stream. A session is
    never asked: it gets an error and goes on, so without this list a refused read is invisible."""
    lines = []
    for name in names:
        try:
            calls = a.runner.refused(stream_of(a, name))
        except (OSError, ValueError, AttributeError):
            continue
        # The list is posted: the login and the home folder are named, not spelled out.
        lines += ["%s: %s %s" % (name, tool, " ".join(target.replace(
            a.runner.login(), "<%s login>" % a.runner.label).replace(
            os.path.expanduser("~"), "~").split())[:160]) for tool, target in calls]
    return lines


def shell_reads(command, root):
    """The files a shell command prints in full or in part: the arguments of `cat`, `sed` and
    the like, with their globs, from the directory a `cd` before them names."""
    cwd, out = root, []
    for part in re.split(r"[;|&\n]+", command):
        words = [w.strip("'\"") for w in part.split()]
        if words[:1] == ["cd"] and len(words) > 1:
            cwd = os.path.join(cwd, words[1])
        elif words and words[0] in READERS:
            out += [x for w in words[1:] for x in glob.glob(os.path.join(cwd, w))]
    return out


def opened(a, name, root):
    """The files a session read, with its read tool or with a shell command, as paths in its copy
    of the repository: taken from its tool calls, not from what it says it read. None when the
    calls are not on record."""
    try:
        calls = a.runner.reads(stream_of(a, name))
    except (OSError, ValueError, AttributeError, KeyError):
        return None
    paths = [p for path, command in calls
             for p in ([path] if command is None else shell_reads(command, root))]
    root = os.path.realpath(root)
    return {os.path.relpath(os.path.realpath(os.path.join(root, path)), root) for path in paths}


def spec_reading(f, read):
    """One report line: the decision records `spec` opened, and a warning when the repository has
    no digest and it chose them from their file names."""
    all_ = records(f["spec_docs"])
    if not all_:
        return ""
    if read is None:
        return "⚠ What `spec` read is not on record."
    hit = [os.path.basename(p) for p in all_ if p in read or p in f["_added"]]  # in the diff
    count = "%d of %d decision records%s" % (len(hit), len(all_), ": " + ", ".join(
        "`%s`" % x for x in hit) if 0 < len(hit) < len(all_) else "")
    digests = ", ".join("`%s`" % p for p in f["spec_digest"])
    if not digests:
        return ("⚠ The decision records have no digest (an index whose table has a `Rule` "
                "column), so `spec` chose which to read from their file names. It read %s." % count)
    if not all(p in read for p in f["spec_digest"]):
        return "⚠ `spec` did not open the digest %s. It read %s." % (digests, count)
    return "`spec` read the digest %s and %s." % (digests, count)


def spec_brief(f):
    """What `spec` is told about: the digest when there is one, else every document."""
    if not f["spec_digest"]:
        return "Glossary and decision records: %s." % (", ".join(f["spec_docs"]) or "none")
    return ("Glossary: %s.\nDigest of the decision records: %s.\nRecords the digest does not "
            "name, to read in full: %s." % (
                ", ".join(p for p in f["spec_docs"] if p in GLOSSARIES) or "none",
                ", ".join(f["spec_digest"]), ", ".join(f["spec_undigested"]) or "none"))


def curated(f):
    """The glossary and the decision records this round's change adds or edits: what `curator`
    reads. It runs when there is one, and only then; no caller chooses it."""
    return [p for p in f["spec_changed"]
            if p in f["scope"] and os.path.basename(p).lower() not in INDEXES]


def docs_brief(f):
    """What the checker is told when the change touches the glossary or a decision record: such a
    document is checked as text, by rules of its own."""
    docs = [p for p in f["spec_changed"] if p in f["scope"]]
    return "\n\n%s\nDocuments: %s." % (prompt_file("checker-docs"), ", ".join(docs)) if docs else ""


def ui_brief(f, a):
    """What `ui` is handed: the presentation code in scope, the rule files that cover it, and the
    approved prototype when there is one."""
    shown = [x for x in f["presentation"] if x["file"] in f["scope"]]
    names = {x["file"] for x in shown}
    rules = sorted({r for t in f["_rule_matches"] if names & set(t["files"]) for r in t["rules"]})
    lines = ["Presentation code the change touches: %s." % ("; ".join(
        x["file"] + (" (changed lines inside %s: %s)" % (x["by"], x["lines"] or "removals only")
                     if "lines" in x else "") for x in shown)
        or "none found by path or macro; find it in the diff"),
        "Rule files that cover it: %s." % (", ".join(rules) or "none")]
    if a.prototype:
        lines.append("\n%s\nApproved prototype: %s\nScreenshots of the change: %s" % (
            prompt_file("ui-prototype"), os.path.abspath(a.prototype),
            a.screenshots or "none given; say so as attention"))
    return "\n".join(lines)


def prompt_file(name):
    with open(os.path.join(PROMPTS, name + ".md"), encoding="utf-8") as fh:
        return fh.read()


def common_context(f, issue_path, declined):
    lines = [
        "You are one reviewer on an independent panel. You did not write this change and know "
        "nothing about it beyond what is in the repository and the files named here.",
        "The change is saved at %s (it is `git diff origin/%s...HEAD` in the current directory): "
        "read it there with Read, in parts when it is long. A tool result too large to show is "
        "saved to a file you cannot open, so ask for less: one file's diff, a narrower search, a "
        "range of lines." % (f["_diff_path"], f["base"]),
        "Round %d. Files in scope: %s." % (f["round"], ", ".join(f["scope"])),
    ]
    if f["blocking_only"]:
        lines.append("This is round 3 or later: report blocking findings only.")
    if issue_path:
        lines.append("The linked issue is at %s." % issue_path)
    if declined:
        lines.append("Already declined by the author; re-raise only with new evidence: "
                     + "; ".join(declined))
    lines.append("When the whole fix is replacing a few lines of one changed file, give it as "
                 "`suggestion`; the checker applies it and keeps it only when it works.")
    return "\n".join(lines)


def build_jobs(a, f, issue_path, work, declined):
    effort = "high" if f["round"] <= 2 else "medium"
    ro = scratch_copy(a.repo, os.path.join(work, "tree"), f["head"], f["base"], f["base_sha"])
    ctx = common_context(f, issue_path, declined)
    jobs = []
    for name in a.reviewers + ["curator"] * bool(curated(f)):
        if name == "rules":
            continue
        job = {"name": name, "reviewer": name, "effort": effort, "schema": REVIEWER_SCHEMA,
               "cwd": ro,
               "system": ctx + "\n\n" + prompt_file(name),
               "prompt": "Review the change as your brief says and answer in the JSON schema."}
        if name == "attacker":
            job["cwd"] = scratch_copy(a.repo, os.path.join(work, "attack"), f["head"], f["base"],
                                      f["base_sha"])
            job["exec"] = True
        if name == "spec":
            job["system"] += "\n\n" + spec_brief(f)
        if name == "curator":
            job["system"] += "\n\nDocuments to curate: %s." % ", ".join(curated(f))
        if name == "ui":
            job["add_dirs"] = [d for d in (a.prototype and os.path.dirname(
                os.path.abspath(a.prototype)), a.screenshots) if d]
            job["system"] += "\n\n" + ui_brief(f, a)
        jobs.append(job)
    if "rules" in a.reviewers:
        extra = name_topics([{"topic": os.path.basename(t), "rules": [t], "files": f["scope"]}
                             for t in a.topics], {t["name"] for t in f["_rule_matches"]})
        for t in f["rule_topics"] + extra:
            jobs.append({
                "name": t["name"], "reviewer": "rules", "files": t["files"],
                "effort": effort, "schema": REVIEWER_SCHEMA, "cwd": ro,
                "system": common_context({**f, "scope": t["files"]}, issue_path, declined)
                + "\n\n" + prompt_file("rules") + "\n\nYour topic: %s.\nRule files: "
                "%s.\nChanged files this topic covers: %s." % (
                    t["topic"], ", ".join(t["rules"]), ", ".join(t["files"])),
                "prompt": "Check the change against your rule files and answer in the JSON schema."})
    return jobs


def not_run(a, f, ledger):
    """Every reviewer of the panel with no session this round, each with the fact that says why:
    a reader of the report sees a reviewer that is missing, and what pointed to it. Those that
    ran before or that the change points to come first."""
    last, idle, pointed, plain = ledger.get("ran", {}), f["rule_topics_unmoved"], [], []
    for r in OPTIONAL:
        if r not in a.reviewers:
            n = OPTIONAL[r].count(a, f)
            why = "ran in round %d, not chosen in this one" % last[r] if r in last else "not chosen"
            (pointed if n or r in last else plain).append(
                "`%s` (%s)" % (r, why + ("; " + OPTIONAL[r].phrase % n) * bool(n)))
    pointed += ["`%s` (%s)" % x for x in idle.items()]
    if "rules" in a.reviewers and not (f["rule_topics"] or a.topics or idle):
        plain.append("`rules` (no rule file covers the change)")
    if not curated(f):
        plain.append("`curator` (no glossary or decision record in this round's scope)")
    return pointed + plain


def verdict(checked, blocking_only):
    """A finding of an earlier round that nobody answered counts in every round, a note too:
    round 3 on drops new notes so that a review ends, not the answer a posted one is owed."""
    carried = checked.get("carried", [])
    if any(x["severity"] == "blocking" for x in checked["findings"] + carried):
        return "red"
    if carried or (not blocking_only and checked["findings"]):
        return "yellow"
    if checked["attention"]:
        return "blue"
    return "green"


def fenced(text, lang=""):
    """A code block whose fence is longer than any backtick run inside it."""
    fence = "`" * max([3] + [len(m) + 1 for m in re.findall(r"`+", text)])
    return "%s%s\n%s\n%s" % (fence, lang, text, fence)


def render(f, colour, checked, timings, inline=None):
    """The round as Markdown. `inline` (a summary line) marks a review body: its findings are the
    ones no inline comment could carry."""
    out = ["### " + VERDICTS[colour], ""]
    out.append("Round %d · %s · patch-id %s · reviewers%s: %s" % (
        f["round"], f["head"][:12], f["patch_id"][:12],
        " on " + f["runner"] if f.get("runner") else "",
        ", ".join("%s %ss" % (n, s) for n, s in timings)))
    if checked.get("not_run"):
        out += ["", "Not run: " + "; ".join(checked["not_run"])]
    if checked.get("spec_reading"):
        out += ["", checked["spec_reading"]]
    for warning in checked.get("spec_warnings") or []:
        out += ["", "⚠ " + warning]
    if inline:
        out += ["", inline]
    if checked["findings"]:
        out += ["", "#### Findings outside the diff" if inline else "#### Findings"]
    for x in checked["findings"]:
        out += ["", brief(x, where=True)]
    if checked.get("carried"):
        out += ["", "#### Still open from earlier rounds", ""] + [
            "- **%s** (%s, round %d): neither fixed nor declined" % (
                x["title"], x["severity"] or "severity not recorded", x["round"])
            for x in checked["carried"]]
    if checked["preexisting"]:
        out += ["", "#### Pre-existing bugs (not this PR's change)"]
    for x in checked["preexisting"]:
        out += ["", brief(x, where=True)]
    if checked["attention"]:
        out += ["", "#### Needs a human look"] + ["- " + x for x in checked["attention"]]
    if checked["dropped"]:
        out += ["", "<details><summary>Dropped by the checker (%d)</summary>" % len(
            checked["dropped"]), ""]
        out += ["- %s — %s" % (x.get("title", "?"), x.get("reason", "")) for x in checked["dropped"]]
        out += ["", "</details>"]
    if checked.get("refused"):
        out += ["", "<details><summary>Tool calls refused to the reviewers (%d)</summary>" % len(
            checked["refused"]), ""]
        out += ["- `%s`" % x.replace("`", "'") for x in checked["refused"]] + ["", "</details>"]
    return "\n".join(out)


def right_lines(diff):
    """{path: [hunk, ...]}, each hunk {line number at HEAD: text}: where GitHub accepts an inline
    comment, which is only on a line inside a hunk of the pull request's diff."""
    files, path, hunk, old, new, n = {}, None, None, 0, 0, 0
    for line in diff.splitlines():
        if old <= 0 and new <= 0:  # between hunks
            if line.startswith("+++ "):
                path = line[6:] if line.startswith("+++ b/") else None  # None: a deleted file
            m = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if m and path:
                old, n, new = int(m[1] or 1), int(m[2]), int(m[3] or 1)
                hunk = {}
                files.setdefault(path, []).append(hunk)
        elif not line.startswith("\\"):
            if not line.startswith("+"):
                old -= 1
            if not line.startswith("-"):
                hunk[n] = line[1:]
                n, new = n + 1, new - 1
    return files


def anchor(x, files):
    """(first line, last line, suggestion applies) for a finding's inline comment, or None when
    its line is outside the diff. A suggestion applies when its lines sit in one hunk and it
    changes them: GitHub replaces exactly the lines the comment spans."""
    hunks = files.get(x["file"], [])
    s = x.get("suggestion")
    if s and s["start_line"] <= s["end_line"]:
        span = range(s["start_line"], s["end_line"] + 1)
        for h in hunks:
            if all(i in h for i in span) and "\n".join(h[i] for i in span) != s[
                    "replacement"].rstrip("\n"):
                return span[0], span[-1], True
    return next(((x["line"], x["line"], False) for h in hunks if x["line"] in h), None)


def brief(x, where=False, suggest=False):
    """One finding as Markdown, the same wherever it is shown: what the owner decides from first,
    the reviewer's paragraph and the proof collapsed, the suggestion last so that a one-click
    block (`suggest`) keeps its button. A finding with no bullets shows its paragraph in their
    place. `where` names the line when the comment is not on it."""
    label = "%s; %s" % (x["severity"], ", ".join(x.get("reviewers", []))) if x.get(
        "severity") else "pre-existing, %s: %s" % (x["effort"], (
            "fix in this PR with a note" if x["effort"] == "easy" else "propose a follow-up issue"))
    out = ["**%s**%s (%s)" % (x["title"], " `%s:%s`" % (x["file"], x["line"]) if where else "",
                              label), ""]
    bullets = "\n".join("- " + b for b in x.get("bullets") or [])
    out.append(bullets or x["problem"])
    if x.get("questions"):
        out += ["", "To answer:"] + ["- " + q for q in x["questions"]]
    for name in ("fix", "evidence"):
        if x.get(name):
            out += ["", "%s: %s" % (name.capitalize(), x[name])]
    if bullets:
        out += ["", "<details><summary>Full reasoning</summary>", "", x["problem"], "", "</details>"]
    if x.get("proof", {}).get("command"):
        out += ["", "<details><summary>Proof</summary>", "", fenced(x["proof"]["command"], "sh"),
                "", fenced(x["proof"].get("output", "")[:2000]), "", "</details>"]
    s = x.get("suggestion")
    if s:
        out += ["", fenced(s["replacement"].rstrip("\n"), "suggestion")] if suggest else [
            "", "Proposed lines %d-%d:" % (s["start_line"], s["end_line"]), "",
            fenced(s["replacement"].rstrip("\n"))]
    return "\n".join(out)[:60000]


def gh_api(a, method, endpoint, payload=None):
    """One GitHub API call through gh; with --dry-run a write is printed instead of sent."""
    if a.dry_run and method != "GET":
        a.printed.append({"method": method, "endpoint": endpoint, "body": payload})
        return {}
    r = subprocess.run(["gh", "api", "--method", method, endpoint] + (
        ["--input", "-"] if payload is not None else []),
        input=json.dumps(payload) if payload is not None else None, capture_output=True, text=True)
    if r.returncode != 0:
        refused = "reviews" in endpoint and method == "POST"
        die("gh api %s %s: %s%s" % (method, endpoint, (r.stderr or r.stdout).strip()[:500],
                                    "\nGitHub refused the review; nothing was posted. Rerun with "
                                    "--body-only to post it without inline comments."
                                    if refused else ""), 2 if refused else 1)
    return json.loads(r.stdout) if r.stdout.strip() else {}


THREADS = """query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){
reviewThreads(first:100){nodes{id comments(first:1){nodes{databaseId}}}}}}}"""
RESOLVE = "mutation($t:ID!){resolveReviewThread(input:{threadId:$t}){thread{isResolved}}}"


def cmd_post(a):
    a.printed = []
    ledger = load_ledger(a.ledger)
    threads = ledger.setdefault("threads", [])
    try:
        r = subprocess.run(["gh", "pr", "view", a.pr, "--json", "url,headRefOid"] + (
            ["-R", a.pr_repo] if a.pr_repo else []), cwd=a.repo, capture_output=True, text=True)
    except FileNotFoundError:
        die("post needs the gh CLI on PATH")
    if r.returncode != 0:
        die("gh pr view %s: %s" % (a.pr, r.stderr.strip()))
    pr = json.loads(r.stdout)
    # The pull request lives in the base repository, also when its branch is in a fork.
    repo, number = re.search(r"://[^/]+/([^/]+/[^/]+)/pull/(\d+)", pr["url"]).groups()
    pulls = "repos/%s/pulls/%s" % (repo, number)

    rnd = None
    if a.out:
        with open(os.path.join(a.out, "findings.json"), encoding="utf-8") as fh:
            rnd = json.load(fh)
        if rnd["round"] <= ledger.get("posted", 0):
            rnd = None
    loose = [t for t in threads if t.get("say") and not t.get("comment")]
    review, new = None, []
    if rnd:
        if rnd["head"] != pr["headRefOid"]:
            print("review-panel: the PR head moved to %s; comments anchor to the reviewed %s" % (
                pr["headRefOid"][:12], rnd["head"][:12]), file=sys.stderr)
        with open(os.path.join(a.out, "inputs", "change.diff"), encoding="utf-8") as fh:
            files = {} if a.body_only else right_lines(fh.read())
        checked, comments, rest = rnd["checked"], [], {"findings": [], "preexisting": []}
        for kind in ("findings", "preexisting"):
            for x in checked[kind]:
                same = [t for t in threads if t["title"] == x.get("same_as")
                        and t.get("outcome") != "fixed"]
                open_ = [t for t in same if t.get("comment")]
                thread = {"title": x["title"], "round": rnd["round"], "kind": kind,
                          "severity": x.get("severity")}
                if open_:  # the earlier round's thread carries it: reply there, no new thread
                    open_[-1].update(thread, outcome=None, say="\n\n".join(filter(None, [
                        open_[-1].get("say"), "Still open in round %d." % rnd["round"], brief(x)])))
                    continue
                for t in same:  # it had no comment to continue in: the new thread replaces it
                    threads.remove(t)
                at = anchor(x, files)
                mark = "<!-- review-panel %d.%d -->" % (rnd["round"], len(new))
                new.append({**thread, "comment": None, "mark": mark if at else None})
                if not at:
                    rest[kind].append(x)
                    continue
                c = {"path": x["file"], "line": at[1], "side": "RIGHT",
                     "body": brief(x, suggest=at[2]) + "\n\n" + mark}
                if at[0] != at[1]:
                    c.update(start_line=at[0], start_side="RIGHT")
                comments.append(c)
        total = len(checked["findings"]) + len(checked["preexisting"])
        inline = None if a.body_only or not total else (
            "Inline comments: %d. Continued in earlier threads: %d. Below: %d." % (
                len(comments), total - len(new), len(new) - len(comments)))
        body = render(rnd, rnd["verdict"], {**checked, **rest}, rnd["timings"], inline)
        review = {"commit_id": rnd["head"], "event": "COMMENT", "comments": comments, "body": body}
    elif loose:
        review = {"event": "COMMENT", "comments": [], "body": "### Review panel: earlier findings"}
    if review:
        if loose:
            review["body"] += "\n\n#### Earlier findings without a thread\n" + "\n".join(
                "- **%s** (round %d): %s" % (t["title"], t["round"], t["say"]) for t in loose)
        tag = "<!-- review-panel round %d -->" % rnd["round"] if rnd else ""
        review["body"] = review["body"][:60000] + "\n\n" + tag
        # A review already on the PR for this round (posted, then the ledger write lost) is adopted.
        done = next((r for r in gh_api(a, "GET", pulls + "/reviews?per_page=100")
                     if tag and tag in (r.get("body") or "")), None) if not a.dry_run else None
        done = done or gh_api(a, "POST", pulls + "/reviews", review)
        if not a.dry_run:
            marks = {t["mark"]: t for t in new if t["mark"]}
            for c in gh_api(a, "GET", "%s/reviews/%s/comments?per_page=100" % (pulls, done["id"])):
                for mark, t in marks.items():
                    if mark in c["body"]:
                        t["comment"] = c["id"]
            for t in new:
                del t["mark"]
            for t in loose:
                del t["say"]
            threads += new
            if rnd:
                # A round passed over can no longer be posted: what its topics judged is void.
                ledger["judged"] = {
                    name: then for name, then in ledger.get("judged", {}).items()
                    if not ledger.get("posted", 0) < then["round"] < rnd["round"]}
                ledger["posted"] = rnd["round"]
            save_ledger(a.ledger, ledger)
            print(done.get("html_url", ""))

    ids, said = None, 0
    for t in threads:
        if not (t.get("say") and t.get("comment")):
            continue
        gh_api(a, "POST", "%s/comments/%s/replies" % (pulls, t["comment"]), {"body": t["say"]})
        if t.get("outcome"):  # fixed or declined: the thread is settled
            if ids is None:  # thread ids are read, so a dry run names the thread by its comment
                owner, name = repo.split("/")
                got = {} if a.dry_run else gh_api(a, "POST", "graphql", {
                    "query": THREADS, "variables": {"o": owner, "r": name, "n": int(number)}})
                ids = {n["comments"]["nodes"][0]["databaseId"]: n["id"] for n in got.get(
                    "data", {}).get("repository", {}).get("pullRequest", {}).get(
                    "reviewThreads", {}).get("nodes", []) if n["comments"]["nodes"]}
            gh_api(a, "POST", "graphql", {"query": RESOLVE, "variables": {
                "t": ids.get(t["comment"], "<thread of comment %s>" % t["comment"])}})
        said += 1
        if not a.dry_run:
            del t["say"]
            save_ledger(a.ledger, ledger)
    if a.dry_run:
        json.dump(a.printed, sys.stdout, indent=2, ensure_ascii=False)
        print()
    print("review-panel: %s, %d thread replies%s" % (
        "1 review" if review else "no review", said, " (dry run)" if a.dry_run else ""),
        file=sys.stderr)


def model_identity(model):
    """A model's name with what providers and harnesses add to it taken off, so that the
    spellings of one model seen so far compare equal: a provider path (`github-copilot/…`), a
    region and vendor (`us.anthropic.…`), pi's `:<thinking>`, Claude Code's `[1m]`, a release
    date (`…-20251101`, `…-2025-08-07`) and a version after it, case and punctuation. It is a
    list of known spellings, not a registry of models: the caller still names two models that
    differ."""
    name = re.sub(r"\[[^\]]*\]$", "", model.split("/")[-1].split(":")[0].lower())
    name = re.sub(r"[^a-z0-9]+", "-", re.sub(r"^(?:[a-z]+\.)+", "", name)).strip("-")
    return re.sub(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})(?:-v\d+)?$", "", name)


def cmd_run(a):
    if a.parallel < 1:
        die("--parallel must be at least 1")
    if not a.implementer_model:
        die("--implementer-model is required: the reviewer model must differ from it")
    if model_identity(a.implementer_model) == model_identity(a.model):
        die("reviewer model must differ from the implementer's (%s)" % a.model)
    started = [name for name, r in RUNNERS.items() if os.environ.get(r.started_by)]
    if len(started) > 1 and not a.runner_name:
        die("started from both %s by the environment: pass --runner" % " and ".join(
            RUNNERS[name].label for name in started))
    a.runner = RUNNERS[a.runner_name or (started or ["claude"])[0]]
    if a.prototype and not os.path.isfile(a.prototype):
        die("prototype not found: %s" % a.prototype)
    chosen = [r.strip() for r in a.reviewers.split(",") if r.strip()]
    unknown = [r for r in chosen if r not in ALWAYS + list(OPTIONAL)]
    if unknown:
        die("unknown reviewers: %s" % ", ".join(unknown))
    a.reviewers = ALWAYS + [r for r in OPTIONAL if r in chosen]
    ledger = load_ledger(a.ledger)
    f = facts(a.repo, a.base, ledger, a.force)
    if "spec" in chosen and not (a.issue or f["spec_docs"]):
        die("spec needs --issue (the linked issue) or a glossary or decision record in the repo")
    if f["skip"] and not a.force:
        print("### " + VERDICTS.get(f["standing_verdict"], "🔵 Needs a closer look"))
        print("\nNo re-review: the PR's own change (patch-id %s) is unchanged since round %d."
              % (f["patch_id"][:12], ledger["round"]))
        return 0
    if f["round"] > MAX_ROUND and not a.force:
        print("### 🔵 Needs a closer look\n\nRound %d done without convergence; the owner decides "
              "whether to continue (rerun with --force)." % MAX_ROUND)
        return 3
    if not f["scope"]:
        die("nothing in scope: no file's own change moved since round %d" % ledger["round"])
    a.out = os.path.abspath(a.out or tempfile.mkdtemp(prefix="review-panel-"))
    # Reviewers see only the inputs dir; a.out also holds the other reviewers' answers.
    a.inputs = os.path.join(a.out, "inputs")
    os.makedirs(a.inputs, exist_ok=True)
    work = tempfile.mkdtemp(prefix="review-panel-work-")
    try:
        f["_diff_path"] = os.path.join(a.inputs, "change.diff")
        with open(f["_diff_path"], "w") as fh:
            fh.write(f["_diff"])
        issue_path = None
        if a.issue:
            issue_path = os.path.join(a.inputs, "issue.md")
            try:
                r = subprocess.run(["gh", "issue", "view", a.issue, "--json", "title,body"] + (
                    ["-R", a.issue_repo] if a.issue_repo else []),
                    cwd=a.repo, capture_output=True, text=True)
            except FileNotFoundError:
                die("--issue needs the gh CLI on PATH")
            if r.returncode != 0:
                die("gh issue view %s: %s (check `gh auth status` and --issue-repo)" % (
                    a.issue, r.stderr.strip()))
            iss = json.loads(r.stdout)
            with open(issue_path, "w") as fh:
                fh.write("# %s\n\n%s\n" % (iss["title"], iss["body"]))
        jobs = build_jobs(a, f, issue_path, work, ledger.get("declined", []))
        print("review-panel: round %d, %d sessions: %s" % (
            f["round"], len(jobs), ", ".join(j["name"] for j in jobs)), file=sys.stderr)
        if a.dry_run:
            for j in jobs:
                print("%s: cwd=%s effort=%s tools=%s prompt=%r" % (
                    j["name"], j["cwd"], j["effort"], ",".join(a.runner.tools(j)),
                    j["prompt"]))
            missing = not_run(a, f, ledger)
            if missing:
                print("Not run: " + "; ".join(missing))
            return 0
        unready = a.runner.unready(a)
        if unready:
            die(unready)
        results, timings, failed = {}, [], []
        with concurrent.futures.ThreadPoolExecutor(max_workers=a.parallel) as pool:
            for name, out, err, secs in pool.map(lambda j: run_session(j, a), jobs):
                timings.append((name, secs))
                if out is None:
                    failed.append("%s (%s)" % (name, (err or "unparseable output").strip()[:200]))
                else:
                    results[name] = out
        if failed:
            print("### ⚠ Panel incomplete\n\nNo verdict; ledger untouched. Failed: %s. Raw output "
                  "in %s." % ("; ".join(failed), a.out))
            return 2
        panel = os.path.join(a.out, "checker-input")
        os.makedirs(panel, exist_ok=True)
        with open(os.path.join(panel, "panel.json"), "w") as fh:
            json.dump(results, fh, indent=2, ensure_ascii=False)
        judged = set(f["scope"]).union(*(j.get("files", []) for j in jobs))
        ctx = common_context({**f, "scope": [x for x in f["files"] if x in judged]}, issue_path,
                             ledger.get("declined", []))
        check = {"name": "checker", "effort": "high" if f["round"] <= 2 else "medium",
                 "schema": CHECKER_SCHEMA, "exec": True,
                 "cwd": scratch_copy(a.repo, os.path.join(work, "check"), f["head"], f["base"],
                                     f["base_sha"]),
                 "system": ctx + "\n\n" + prompt_file("checker") + docs_brief(f)
                 + "\n\nThe panel's raw findings: "
                 + os.path.join(panel, "panel.json") + "\n\nOpen findings from earlier rounds: "
                 + json.dumps([t["title"] for t in ledger.get("threads", [])
                               if t.get("outcome") != "fixed"], ensure_ascii=False),
                 "add_dirs": [panel],
                 "prompt": "Check the panel's findings as your brief says and answer in the JSON "
                           "schema."}
        name, checked, err, secs = run_session(check, a)
        timings.append((name, secs))
        if checked is None:
            print("### ⚠ Panel incomplete\n\nNo verdict; ledger untouched. Checker failed: %s. Raw "
                  "output in %s." % ((err or "unparseable output").strip()[:200], a.out))
            return 2
        for k in ("preexisting", "attention", "dropped"):
            checked.setdefault(k, [])
        if f["blocking_only"]:
            checked["findings"] = [x for x in checked["findings"] if x["severity"] == "blocking"]
        again = {x.get("same_as") for x in checked["findings"]}
        checked["carried"] = [{k: t.get(k) for k in ("title", "round", "severity")}
                              for t in unanswered(ledger) if t["title"] not in again]
        colour = verdict(checked, f["blocking_only"])
        f["runner"] = a.runner.label
        checked["not_run"] = not_run(a, f, ledger)
        checked["refused"] = refused(a, [n for n, _ in timings])
        checked["spec_warnings"] = f["spec_warnings"]
        if "spec" in results:
            checked["spec_reading"] = spec_reading(f, opened(
                a, "spec", next(j["cwd"] for j in jobs if j["name"] == "spec")))
        report = render(f, colour, checked, timings)
        with open(os.path.join(a.out, "report.md"), "w") as fh:
            fh.write(report + "\n")
        with open(os.path.join(a.out, "findings.json"), "w") as fh:  # what `post` publishes
            json.dump({"round": f["round"], "head": f["head"], "patch_id": f["patch_id"],
                       "verdict": colour, "runner": f["runner"], "timings": timings,
                       "checked": checked}, fh, indent=2,
                      ensure_ascii=False)
        print(report)
        n = f["round"]
        ledger.update({"round": n, "patch_id": f["patch_id"], "head": f["head"],
                       "base_sha": f["base_sha"], "files": f["_per_file"], "verdict": colour,
                       "attention": len(checked["attention"]),
                       "ran": {**ledger.get("ran", {}), **{j["reviewer"]: n for j in jobs}},
                       "judged": {**ledger.get("judged", {}), **{
                           j["name"]: {"round": n, **f["_basis"][j["name"]]}
                           for j in jobs if j["name"] in f["_basis"]}}})
        save_ledger(a.ledger, ledger)
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "run"):
        s = sub.add_parser(name)
        s.add_argument("--repo", required=True, help="the PR branch's checkout")
        s.add_argument("--base", default="main")
        s.add_argument("--ledger", required=True, help="JSON ledger file the caller keeps")
    r = sub.choices["run"]
    r.add_argument("--reviewers", required=True,
                   help="comma list; correctness, attacker and smells are always added, and curator "
                        "when the change adds or edits the glossary or a decision record")
    r.add_argument("--model", default=os.environ.get("REVIEW_PANEL_MODEL"), required=not os.environ.get(
        "REVIEW_PANEL_MODEL"), help="reviewer model (env REVIEW_PANEL_MODEL)")
    r.add_argument("--implementer-model", help="the model that wrote the change; must differ")
    r.add_argument("--runner", dest="runner_name", choices=list(RUNNERS),
                   help="the harness the sessions run on (default: the one that started this "
                        "script, by its environment; else claude)")
    r.add_argument("--issue", help="linked issue number or URL; enables spec")
    r.add_argument("--issue-repo", help="owner/repo when --issue is a bare number of another repo")
    r.add_argument("--topics", nargs="*", default=[],
                   help="extra rule files the assessment found that paths cannot show")
    r.add_argument("--prototype", help="approved prototype HTML; ui also compares against it")
    r.add_argument("--screenshots", help="directory of screenshots of the change, for ui")
    r.add_argument("--out", help="directory for raw outputs and report.md")
    r.add_argument("--allow-domain", nargs="*", default=[],
                   help="extra hosts the attacker and checker may reach (registries are allowed)")
    r.add_argument("--timeout", type=int, default=1800, help="seconds per session")
    r.add_argument("--parallel", type=int, default=4)
    r.add_argument("--force", action="store_true", help="review an unchanged patch-id or round 6+")
    r.add_argument("--dry-run", action="store_true", help="list the sessions without running them")
    o = sub.add_parser("post")
    o.add_argument("--repo", required=True, help="the PR branch's checkout")
    o.add_argument("--ledger", required=True)
    o.add_argument("--pr", required=True, help="pull request number or URL")
    o.add_argument("--pr-repo", help="owner/repo of the PR when --pr is a number gh cannot place")
    o.add_argument("--out", help="the round's --out directory; omit to only reply in threads")
    o.add_argument("--body-only", action="store_true", help="no inline comments: all in the body")
    o.add_argument("--dry-run", action="store_true", help="print the requests, send nothing")
    for name in ("fixed", "decline"):
        d = sub.add_parser(name)
        d.add_argument("--ledger", required=True)
        d.add_argument("titles", nargs="+")
    sub.choices["fixed"].add_argument("--commit", required=True, help="the commit that fixes them")
    sub.choices["decline"].add_argument("--reason", required=True,
                                        help="posted in the finding's thread")
    a = p.parse_args()
    if getattr(a, "repo", None):
        a.repo = os.path.abspath(a.repo)
    sys.exit({"plan": cmd_plan, "run": cmd_run, "post": cmd_post, "fixed": cmd_outcome,
              "decline": cmd_outcome}[a.cmd](a) or 0)


if __name__ == "__main__":
    main()
