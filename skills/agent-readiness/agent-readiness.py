#!/usr/bin/env python3
"""Check what a repository has in place for agent coding and review.

  agent-readiness.py --repo DIR [--measure] [--record]

Prints the facts as JSON, one per check. `status` is `ok`, `gap`, `note` (a recommendation
the repository cannot be required to follow) or `n/a`. `evidence` is where the status was
read: `file:line: text`. `by: search` marks a status decided by a search for words, which
a file can satisfy or miss by its wording. `fix` is the change that closes a gap, or that a
note recommends.

`--measure` runs the linter with the missing lints on its command line and counts what
they flag today in library and binary code. It builds the code and changes no file.
`--record` writes the date, the commit and every repository check with its status and first
line of evidence to docs/agents/agent-readiness.md: the history of the setup for whoever joins
later, and the date `review-panel` reads to say when this was last run.

Languages checked: Rust. Others found in the repository are listed as not checked.
"""
import argparse
import datetime
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib

RECORD = "docs/agents/agent-readiness.md"
RULE_FILES = ["AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md"]
GLOSSARIES = ["GLOSSARY.md", "CONTEXT.md"]
SPEC_GLOBS = GLOSSARIES + ["docs/adr/*.md", "docs/adrs/*.md", "adr/*.md", "docs/decisions/*.md"]
INDEXES = ("readme.md", "index.md")
COMPACT = "; the `compact-adrs` skill does this for every record and writes the digest"
MANIFESTS = {"Cargo.toml": "rust", "package.json": "javascript or typescript",
             "pyproject.toml": "python", "pom.xml": "java", "build.gradle": "java",
             "build.gradle.kts": "kotlin", "go.mod": "go"}
CHECKED = ["rust"]
HOOK_FOLDERS = r"(^|/)(\.githooks|\.husky|hooks)/"
HOOKS = HOOK_FOLDERS + r"(pre-commit|pre-push)$|^\.pre-commit-config\.yaml$|^\.?lefthook\.ya?ml$"
WORKTREE_HOOK = HOOK_FOLDERS + r"post-checkout$"
SEEDING_HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "post-checkout")
RUNNERS = {"make": ["Makefile", "makefile", "GNUmakefile"], "just": ["justfile", "Justfile", ".justfile"]}
REST = r"(?:[^\n\\]|\\\n|\\.)*"  # the rest of a shell command, across line continuations
# Where a command starts, so that a name inside a message or a pattern is not taken for a call.
AT = (r"(?:^[ \t]*(?:-[ \t]+)?(?:run:)?|[;&|(`!]|\b(?:if|then|else|do|exec|time))[ \t]*[@+-]*[ \t]*"
      r"(?:\w+=(?:\"[^\"\n]*\"|'[^'\n]*'|\S*)[ \t]+)*")
# Comments and messages name commands without running them.
SILENT = r"(?m)^[ \t]*(?:#|@?(?:printf|echo)\b).*$"
SCRIPTS = (".sh", ".bash", ".py", ".js", ".mjs", ".ts")
CALLS = AT + (r"(?:(?:sh|bash|zsh|node|python3?|source|\.)\s+(?:-\S+\s+)*)?"
              r"\"?(?:\./|\$\{?\w+\}?/|\$\(\w+\)/)?([\w./@-]+)")

COUNTS = r"\bwc\s+-[cmw]|tiktoken|count_tokens|tokens?\W+(budget|ceiling|limit)|context\W+budget"

PROPERTY_TOOLS = ["proptest", "quickcheck", "bolero"]
PROPERTY_DOCS = "https://proptest-rs.github.io/proptest/"
GATE = {"format": r"(?:cargo\s+fmt|rustfmt)\b" + REST + r"--check",
        "lint": r"cargo\s+clippy\b",
        "test": r"cargo\s+(?:nextest\s+run|test)\b"}
# Clippy lints for code that stops the process; none of them covers `assert!`.
STOPS = ["panic", "unwrap_used", "expect_used", "indexing_slicing", "unreachable", "todo",
         "unimplemented", "exit"]
ASSERTS = ["std::assert", "std::assert_eq", "std::assert_ne"]
UI_CRATES = ["dioxus", "leptos", "yew", "sycamore", "maud", "askama", "rinja", "tera",
             "minijinja", "handlebars", "egui", "iced", "slint", "tauri"]
UI_FILES = r"\.(html|css|scss|tsx|jsx|vue|svelte)$"
ARCHITECTURE = r"architectur|\blayer(s|ed)?\b|hexagonal|onion|ports and adapters|dependency rule"
STANCES = {
    "ui-accessibility": {"accessibility": r"accessib|\ba11y\b|\bwcag\b|\baria\b|screen reader"},
    "ui-design-system": {
        "components": r"design system|atomic design|component library|\batoms?\b|\bmolecules?\b",
        "themes": r"\bthem(e|es|ing)\b|dark mode|design tokens?|colou?r palette",
        "icons": r"\bicons?\b",
        "fonts": r"\bfonts?\b|typograph"},
}


def git(repo, *args):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("git %s: %s" % (" ".join(args), r.stderr.strip()))
    return r.stdout


_FILES = {}


def files(repo):
    """Tracked files, and new ones not ignored: a fix is seen before it is committed."""
    if repo not in _FILES:
        _FILES[repo] = sorted(set(git(repo, "ls-files", "--cached", "--others",
                                      "--exclude-standard").splitlines()))
    return _FILES[repo]


def read(repo, path):
    try:
        with open(os.path.join(repo, path), encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def fact(check, status, evidence=(), **more):
    more = {k: {x: y for x, y in v.items() if y} if isinstance(v, dict) else v
            for k, v in more.items()}
    return {"check": check, "status": status, "evidence": list(evidence),
            **{k: v for k, v in more.items() if v}}


def hits(repo, paths, rx, limit=3):
    """The first lines of `paths` that match: `file:line: text`."""
    out = []
    for p in paths:
        for n, line in enumerate(read(repo, p).splitlines(), 1):
            if re.search(rx, line, re.I):
                out.append("%s:%d: %s" % (p, n, line.strip()[:160]))
                if len(out) == limit:
                    return out
    return out


# --- what CI and the hooks run -------------------------------------------------------------

def recipes(text):
    """The targets of a Makefile or justfile: name -> (prerequisites, recipe, its first line)."""
    out, name = {}, None
    for n, line in enumerate(text.splitlines(), 1):
        m = re.match(r"([\w.-]+)[^:=#]*:(?![=:])([^=#]*)(?:#.*)?$", line)
        if m:
            name = m.group(1)
            out[name] = (m.group(2).split(), [], n + 1)
        elif name and (line[:1] in ("\t", " ") or not line.strip()):
            out[name][1].append(line)
        else:
            name = None
    return {k: (deps, "\n".join(body), n) for k, (deps, body, n) in out.items()}


def reach(repo, roots):
    """`roots` and what they run, as (file, first line, text): the scripts, local actions and make
    or just targets they call, followed until nothing new turns up."""
    known = set(files(repo))
    seen, out, todo = set(), [], [(p, None) for p in roots]
    while todo:
        path, target = todo.pop()
        if (path, target) in seen:
            continue
        seen.add((path, target))
        text, start = re.sub(SILENT, "", read(repo, path)), 1
        if target is not None:
            if target not in (targets := recipes(text)):
                continue
            deps, text, start = targets[target]
            todo += [(path, d) for d in deps]
        out.append((path, start, text))
        todo += [(p, None) for p in re.findall("(?m)" + CALLS, text) if p in known and (
            p.endswith(SCRIPTS) or read(repo, p).startswith("#!"))]
        for used in re.findall(r"\buses:\s*\./([\w./-]+)", text):
            todo += [(p, None) for p in (used, used + "/action.yml", used + "/action.yaml")
                     if p in known]
        for tool, names in RUNNERS.items():
            called = re.findall(r"(?m)%s(?:%s|\$\(MAKE\))\s+(?:-\S+\s+)*([\w.-]+)" % (AT, tool), text)
            todo += [(n, t) for n in names if n in known for t in called]
    return out


def ran(chunks, rx):
    """Where `chunks` match: `file:line: the line`, with the lines a command continues on."""
    out = []
    for path, start, text in chunks:
        for m in re.finditer(rx + REST, text):
            line = text[text.rfind("\n", 0, m.start()) + 1:m.end()].replace("\\\n", " ")
            out.append("%s:%d: %s" % (path, start + text.count("\n", 0, m.start()),
                                      " ".join(line.split())[:160]))
    return out


def searched(chunks):
    return sorted({path for path, _, _ in chunks})


# --- rules and decision records ------------------------------------------------------------

def apply_to(text):
    """The `applyTo` globs of an instruction file's front matter, or None."""
    m = re.match(r"---\n(.*?)\n---", text, re.S)
    if not m:
        return None
    lines = m.group(1).splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("applyTo:"):
            value = line.split(":", 1)[1].strip()
            if value:
                return [g.strip().strip("'\"") for g in value.strip("[]").split(",") if g.strip()]
            globs = []
            for item in lines[i + 1:]:
                if not item.strip().startswith("-"):
                    break
                globs.append(re.sub(r"\s+#.*$", "", item.strip()[1:].strip()).strip("'\""))
            return globs or None
    return None


def rules(repo):
    """Rule files by when an agent loads them: (always, scoped by path, never by path)."""
    known = files(repo)
    always = [p for p in RULE_FILES if p in known]
    if "AGENTS.md" in always and "CLAUDE.md" in always:
        imported = re.findall(r"(?m)^@(\S+)$", read(repo, "CLAUDE.md"))
        if read(repo, "CLAUDE.md") == read(repo, "AGENTS.md") or imported == ["AGENTS.md"]:
            always.remove("CLAUDE.md")
    always += [p for p in re.findall(r"(?m)^@(\S+)$", read(repo, "CLAUDE.md"))
               if p in known and p not in always]
    scoped = [p for p in known if "/" in p and os.path.basename(p) in ("AGENTS.md", "CLAUDE.md")]
    unscoped = []
    for p in known:
        if not re.match(r"\.github/instructions/[^/]+\.md$", p):
            continue
        globs = apply_to(read(repo, p))
        if not globs:
            unscoped.append(p)
        elif all(g.strip() == "**" for g in globs):
            always.append(p)
        else:
            scoped.append(p)
    return always, scoped, unscoped


def spec_docs(repo):
    return [p for p in files(repo) if any(fnmatch.fnmatch(p, g) for g in SPEC_GLOBS)]


def records(docs):
    """The decision records among the spec documents: not a glossary, not an index."""
    return [p for p in docs if p not in GLOSSARIES and os.path.basename(p).lower() not in INDEXES]


def digest(repo, docs):
    """An index of the decision records is a digest when its table has a `Rule` column. Returns
    the digests and the records no row names. The format is `review-panel`'s."""
    digests, named = [], ""
    for p in docs:
        if os.path.basename(p).lower() not in INDEXES:
            continue
        lines = [x.strip() for x in read(repo, p).splitlines()]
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


def check_context(repo, ci):
    always, scoped, unscoped = rules(repo)
    if not always + scoped + unscoped:
        return [fact("always-on-context", "n/a", ["no rule files"])]
    size = sum(len(read(repo, p).encode()) for p in always)
    names = "|".join(re.escape(os.path.basename(p)) for p in always) or "$^"
    guard = [h for path, start, text in ci
             if re.search(names, text) and re.search(COUNTS, text, re.I)
             for h in ran([(path, start, text)], names)[:1]]
    ceiling = -(-size // 1000) * 1000
    out = [fact(
        "always-on-context", "ok" if guard or not always else "gap",
        guard or ["%d bytes (about %d tokens) in %s; no CI step that names them and counts"
                  % (size, size // 4, ", ".join(always))],
        by="search", bytes=size, tokens_estimate=size // 4, files=always,
        fix=None if guard or not always else {
            "a CI step": 'test "$(cat %s | wc -c)" -le %d' % (" ".join(always), ceiling),
            "why": "the ceiling is today's size rounded up: a rule added to every session "
                   "then needs a decision, not only a commit"})]
    out.append(fact(
        "rules-scoped", "gap" if unscoped else "ok" if scoped or not always else "note",
        ["%s: no applyTo, so no path loads it" % p for p in unscoped]
        or ["%d rule files scoped by path, %d loaded in every session" % (len(scoped), len(always))],
        scoped=scoped))
    return out


def check_records(repo):
    docs = spec_docs(repo)
    recs = records(docs)
    if not recs:
        return [fact("adr-digest", "n/a", ["no decision records under " + ", ".join(SPEC_GLOBS[2:])])]
    digests, undigested = digest(repo, docs)
    if not digests:
        first = fact("adr-digest", "gap", ["%d decision records, no index with a `Rule` column"
                                           % len(recs)],
                     fix="an index (README.md) beside the records: one row per record with its "
                         "number, the decision, the rule a change must keep, and its status"
                         + COMPACT)
    else:
        first = fact("adr-digest", "gap" if undigested else "ok",
                     ["%s: no row names it" % p for p in undigested] or digests)
    return [first] + standing(repo, recs)


def standing(repo, recs):
    """Records a later one replaced or changed, and records never confirmed, read from the status
    lines: a record whose status is superseded, a record that says it was amended or that a later
    record says it amends, and a record still marked proposed."""
    status, by_number = {}, {}
    for p in recs:
        lines = read(repo, p).splitlines()[:15]
        number = re.match(r"\d+", os.path.basename(p))
        if number:
            by_number[int(number.group())] = p
        for i, line in enumerate(lines):
            m = re.match(r"(?i)\W*status\b\W*(.*)", line)
            if m:
                status[p] = m.group(1) or next((x.strip() for x in lines[i + 1:] if x.strip()), "")
                break
    gone = sorted(p for p, s in status.items()
                  if re.match(r"(?i)(superseded|deprecated|replaced|withdrawn|rejected)\b", s))
    amended = {p: "its status: " + s[:120] for p, s in status.items()
               if p not in gone and re.search(r"(?i)\b(amended|superseded)\s+by\b", s)}
    for p, s in status.items():
        for clause in re.findall(r"(?i)\b(?:amends|supersedes)\b([^);]*)", s):
            for n in re.findall(r"\b\d{1,4}\b", clause):
                target = by_number.get(int(n))
                if target and target not in gone and target != p:
                    amended.setdefault(target, "%s says it changes it" % os.path.basename(p))
    proposed = sorted(p for p, s in status.items() if re.match(r"(?i)(proposed|draft|pending)\b", s))

    def counted(check, found, what, fix):
        """The count leads the evidence: it is the line the record keeps."""
        lines = ["%s: %s" % (p, why) for p, why in sorted(found.items())]
        return fact(check, "gap" if found else "ok",
                    ["%d of %d records %s" % (len(found), len(recs), what)] + lines if found else [],
                    count=len(found), fix=fix + COMPACT if found else None)
    return [
        counted("adr-superseded-standing", {p: status[p][:120] for p in gone},
                "superseded and still in the directory",
                "delete the file and keep its row in the index, with the record that replaced it"),
        counted("adr-amended", amended, "changed by a later record",
                "fold each amendment into the record it amends, so a decision is stated once"),
        counted("adr-proposed", {p: status[p][:120] for p in proposed}, "still marked proposed",
                "the owner says of each whether it is in force or withdrawn: a record on the "
                "default branch is held to from the day it is written")]


# --- Rust ----------------------------------------------------------------------------------

def cargo(repo):
    out = {}
    for p in files(repo):
        if os.path.basename(p) == "Cargo.toml":
            try:
                out[p] = tomllib.loads(read(repo, p))
            except tomllib.TOMLDecodeError:
                pass
    return out


def dependencies(manifests):
    """Dependency name -> the first manifest that declares it."""
    out = {}
    for p, m in manifests.items():
        for table in [m, m.get("workspace", {})] + list(m.get("target", {}).values()):
            for kind in ("dependencies", "dev-dependencies", "build-dependencies"):
                for name in table.get(kind, {}):
                    out.setdefault(name, p)
    return out


def workspace_root(manifests):
    return next((p for p, m in sorted(manifests.items(), key=lambda x: len(x[0]))
                 if "workspace" in m), min(manifests, key=len))


def lint_table(manifest, root, tool):
    table = manifest.get("lints", {})
    if table.get("workspace"):
        table = root.get("workspace", {}).get("lints", {})
    return {k: v.get("level") if isinstance(v, dict) else v for k, v in table.get(tool, {}).items()}


def crate_roots(repo, path, manifest):
    """The files that start a crate of this package, tests and examples left out."""
    d = os.path.dirname(path)
    declared = [manifest.get("lib", {}).get("path", "src/lib.rs"), "src/main.rs"]
    declared += [b["path"] for b in manifest.get("bin", []) if "path" in b]
    known = files(repo)
    roots = [os.path.join(d, r) for r in dict.fromkeys(declared)]
    roots += [p for p in known if re.fullmatch(re.escape(os.path.join(d, "src/bin/")) + r"[^/]+\.rs", p)]
    return [r for r in roots if r in known]


def attributes(src, tool):
    """Lint levels set by a crate root's own attributes, which win over `[lints]`. An attribute
    under `cfg_attr(not(test), ...)` counts: it is how test code is left out."""
    out = {}
    for lvl, names in re.findall(
            r"#!\[(?:cfg_attr\(\s*not\(test\)\s*,\s*)?(deny|forbid|warn|allow)\(([^\]]*?)\)", src):
        for name in re.findall(r"(?:(\w+)::)?(\w+)", names):
            if (name[0] or "rust") == tool:
                out[name[1]] = lvl
    return out


def clippy_conf(repo, path):
    """The clippy.toml that applies to a package: its own directory's, else a parent's."""
    d = os.path.dirname(path)
    while True:
        for name in ("clippy.toml", ".clippy.toml"):
            p = os.path.join(d, name)
            if p in files(repo):
                return p
        if not d:
            return None
        d = os.path.dirname(d)


def macros(repo, conf):
    try:
        entries = tomllib.loads(read(repo, conf)).get("disallowed-macros", []) if conf else []
    except tomllib.TOMLDecodeError:
        entries = []
    return [e["path"] if isinstance(e, dict) else e for e in entries]


def check_stops(repo, manifests, denied):
    """Per crate, the lints against code that stops the process that are not errors."""
    root = manifests[workspace_root(manifests)]
    missing, enforced = {}, []
    for path, m in sorted(manifests.items()):
        if "package" not in m:
            continue
        table = lint_table(m, root, "clippy")
        listed = macros(repo, clippy_conf(repo, path))
        for crate in crate_roots(repo, path, m):
            levels = {**table, **attributes(read(repo, crate), "clippy")}

            def on(lint, default=None):
                lvl = levels.get(lint, levels.get("restriction", default))
                return lvl in ("deny", "forbid") or (lvl == "warn" and denied)
            lacks = [x for x in STOPS if not on(x)]
            if not on("disallowed_macros", "warn"):
                lacks.append("disallowed_macros")
            lacks += [a for a in ASSERTS if a not in listed and a.replace("std::", "core::") not in listed]
            if lacks:
                missing[crate] = lacks
            else:
                enforced.append(crate)
    return missing, enforced


def stops_fix(missing):
    lints = sorted({x for lacks in missing.values() for x in lacks if "::" not in x},
                   key=(STOPS + ["disallowed_macros"]).index)
    asserts = sorted({x for lacks in missing.values() for x in lacks if "::" in x})
    if asserts and "disallowed_macros" not in lints:
        lints.append("disallowed_macros")  # allowed below for the tests, so the attribute turns it on
    fix = {"first line of " + ", ".join(sorted(missing)): "#![cfg_attr(not(test), deny(%s))]" % (
        ", ".join("clippy::" + x for x in lints))}
    if "disallowed_macros" in lints:
        fix["Cargo.toml [lints.clippy] (or [workspace.lints.clippy])"] = 'disallowed_macros = "allow"'
    if asserts:
        fix["clippy.toml"] = "disallowed-macros = [\n%s]" % "".join(
            '    { path = "%s", reason = "return an error: a failed assertion stops the process" },\n'
            % a for a in asserts)
    fix["why this shape"] = ("the attribute leaves test code out, where unwrap and assert! "
                             "belong; clippy's own allow-*-in-tests settings do not cover "
                             "assert! or helper functions in tests/")
    return fix


def measure(repo, manifests, missing):
    """Count what the missing lints flag today in library and binary code."""
    lints = sorted({x for lacks in missing.values() for x in lacks if "::" not in x})
    root = workspace_root(manifests)
    conf_path = clippy_conf(repo, root)
    conf, note = read(repo, conf_path) if conf_path else "", None
    if any("::" in x for lacks in missing.values() for x in lacks):
        if "disallowed-macros" in conf:
            note = "assert! not counted: %s already has disallowed-macros" % conf_path
        else:
            conf += "\ndisallowed-macros = [%s]\n" % ", ".join('"%s"' % a for a in ASSERTS)
            lints = sorted(set(lints) | {"disallowed_macros"})
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "clippy.toml"), "w", encoding="utf-8") as fh:
            fh.write(conf)
        # Capped at warn: a lint the repository already denies would stop the build half way.
        cmd = ["cargo", "clippy", "--workspace", "--lib", "--bins", "--message-format=json", "--",
               "--cap-lints", "warn"]
        cmd += [x for lint in lints for x in ("-W", "clippy::" + lint)]
        r = subprocess.run(cmd, cwd=os.path.join(repo, os.path.dirname(root)), text=True,
                           capture_output=True, env=dict(os.environ, CLIPPY_CONF_DIR=tmp))
    counts = {}
    for line in r.stdout.splitlines():
        try:
            msg = json.loads(line).get("message") or {}
        except ValueError:
            continue
        code = ((msg.get("code") or {}).get("code") or "").removeprefix("clippy::")
        span = next((s for s in msg.get("spans", []) if s.get("is_primary")), None)
        if code in lints and span:
            by_file = counts.setdefault(code, {})
            by_file[span["file_name"]] = by_file.get(span["file_name"], 0) + 1
    out = {"command": " ".join(cmd), "sites": counts,
           "total": sum(n for by_file in counts.values() for n in by_file.values())}
    if note:
        out["note"] = note
    if r.returncode != 0:
        out["failed"] = r.stderr.strip().splitlines()[-3:]
    return out


def check_warm_worktree(repo, hook_files):
    """Whether a new git worktree starts with the primary checkout's `target/`."""
    own = [p for p in files(repo) if re.search(WORKTREE_HOOK, p)]
    chunks = reach(repo, own)
    copies, target = ran(chunks, r"\bcp\s+-"), ran(chunks, r"/target\b")
    if copies and target:
        return fact("warm-worktree", "ok", copies[:1] + target[:1], searched=searched(chunks))
    folder = next((os.path.dirname(p) for p in hook_files if os.path.dirname(p)), None)
    hook = own[0] if own else (folder or ".githooks") + "/post-checkout"
    if own:
        change = "add what %s does: copying over it would drop what it runs today" % SEEDING_HOOK
        runs = None
    else:
        change = "mkdir -p %s && cp %s %s && chmod +x %s" % (
            os.path.dirname(hook), shlex.quote(SEEDING_HOOK), hook, hook)
        if hook_files and not folder:
            runs = ("%s: run it at post-checkout with git's three arguments; core.hooksPath stays "
                    "unset, or that tool's hooks stop running" % hook_files[0])
        elif folder and os.path.basename(folder) == ".husky":
            runs = "husky, once installed"
        else:
            runs = "once per clone: git config core.hooksPath %s%s" % (
                os.path.dirname(hook), ", as the other hooks there already require" if folder else "")
    return fact(
        "warm-worktree", "note",
        ["%s: does not copy target/" % p for p in own] or [
            "no post-checkout hook in a hooks folder: the first build in a new worktree is cold"],
        searched=searched(chunks),
        fix={hook: change,
             "what runs it": runs,
             "the primary checkout": "keep it built: its target/ is the one copied",
             "why this shape": "each worktree keeps its own target/, copied on write with its "
                               "modification times; one shared through CARGO_TARGET_DIR or a symlink "
                               "gives stale artifacts and builds that wait on each other's lock",
             "not covered": "a worktree Claude Code creates itself (`claude --worktree`, subagent "
                            "isolation) does not run git's post-checkout: it needs a Claude Code "
                            "WorktreeCreate hook"})


def check_rust(repo, ci, hooks, hook_files, want_measure):
    manifests = cargo(repo)
    deps = dependencies(manifests)
    out = []

    tools = ["%s: %s" % (deps[t], t) for t in PROPERTY_TOOLS if t in deps]
    used = sum(1 for p in files(repo) if p.endswith(".rs") and re.search(
        r"\bproptest!|\bquickcheck!|#\[quickcheck\]|\bbolero::check!", read(repo, p)))
    out.append(fact("property-testing", "ok" if tools and used else "note" if tools else "gap",
                    tools + ["%d source files use it" % used] if tools else
                    ["none of %s in any Cargo.toml" % ", ".join(PROPERTY_TOOLS)],
                    fix=None if tools else "cargo add --dev proptest", docs=PROPERTY_DOCS))

    lint = ran(ci, GATE["lint"])
    denying = [x for x in lint if re.search(r"-D\s*warnings", x)] or ran(
        ci, r"RUSTFLAGS[^\n]*-D\s*warnings")
    conf = [p for p in files(repo) if os.path.basename(p) in ("clippy.toml", ".clippy.toml")]
    conf += [p for p, m in manifests.items() if m.get("lints") or m.get("workspace", {}).get("lints")]
    out.append(fact(
        "linter", "ok" if denying else "gap",
        (denying[:4] or lint[:4] or ["no `cargo clippy` in what CI runs"]) + ["configuration: " + (
            ", ".join(sorted(conf)) or "none committed")], searched=searched(ci),
        fix=None if denying else "a CI step: cargo clippy --workspace --all-targets -- -D warnings"))

    missing, enforced = check_stops(repo, manifests, bool(denying))
    stops = fact("stops-the-process", "gap" if missing else "ok",
                 ["%s: not an error: %s" % (c, ", ".join(lacks)) for c, lacks in sorted(missing.items())]
                 or ["%d crates forbid it" % len(enforced)],
                 fix=stops_fix(missing) if missing else None)
    if missing and want_measure:
        stops["measured"] = measure(repo, manifests, missing)
    out.append(stops)

    fmt = ran(ci, GATE["format"])
    conf = [p for p in files(repo) if os.path.basename(p) in ("rustfmt.toml", ".rustfmt.toml")]
    out.append(fact("formatter", "ok" if fmt else "gap",
                    (fmt[:4] or ["no `cargo fmt --check` in what CI runs"]) + [
                        "configuration: " + (", ".join(conf) or "rustfmt's defaults")],
                    searched=searched(ci), fix=None if fmt else "a CI step: cargo fmt --all --check"))

    root = manifests[workspace_root(manifests)]
    unsafe_off = [p for p, m in sorted(manifests.items()) if "package" in m and all(
        {**lint_table(m, root, "rust"), **attributes(read(repo, c), "rust")}.get("unsafe_code")
        in ("deny", "forbid") for c in crate_roots(repo, p, m))]
    packages = [p for p, m in manifests.items() if "package" in m]
    uses = sum(len(re.findall(r"\bunsafe\s*(?:\{|fn\b|impl\b|extern\b|trait\b)", read(repo, p)))
               for p in files(repo) if p.endswith(".rs"))
    strict = "ok" if denying and len(unsafe_off) == len(packages) else \
        "gap" if not denying or not uses else "note"
    out.append(fact(
        "strict-compiler", strict,
        ([] if denying else ["compiler warnings do not fail CI"]) + [
            "unsafe_code forbidden in %d of %d packages; %d unsafe blocks or items in the code"
            % (len(unsafe_off), len(packages), uses)] + [
            "%s: does not forbid it" % p for p in sorted(packages) if p not in unsafe_off]
        + denying[:1],
        fix=None if strict == "ok" else {
            "CI": None if denying else "-D warnings on the clippy step",
            "Cargo.toml [lints.rust] (or [workspace.lints.rust])":
                None if len(unsafe_off) == len(packages) or uses else 'unsafe_code = "forbid"'}))

    gate = {name: (ran(ci, rx), ran(hooks, rx)) for name, rx in GATE.items()}
    only_ci = [name for name, (in_ci, local) in gate.items() if in_ci and not local]
    out.append(fact(
        "local-gate", "gap" if only_ci or not hook_files else "ok",
        ["%s: CI %s; hook %s" % (name, in_ci[0] if in_ci else "does not run it",
                                 local[0] if local else "does not run it")
         for name, (in_ci, local) in gate.items()] + ["hooks: " + (", ".join(hook_files) or "none")],
        searched=searched(hooks),
        fix=None if not only_ci and hook_files else
        "a committed pre-push hook (or one target that the hook and CI both call) running: "
        + "; ".join(re.sub(r"^\S+: (?:- )?(?:run: )?", "", gate[name][0][0]) for name in only_ci or
                    [n for n in gate if gate[n][0]])))
    out.append(check_warm_worktree(repo, hook_files))
    return out


# --- stances -------------------------------------------------------------------------------

def check_stances(repo):
    always, scoped, unscoped = rules(repo)
    docs = spec_docs(repo)
    corpus = always + scoped + unscoped + docs
    titles = []
    for p in corpus:
        for n, line in enumerate(read(repo, p).splitlines(), 1):
            if (line.startswith("#") or (p in digest(repo, docs)[0] and line.startswith("|"))) \
                    and re.search(ARCHITECTURE, line, re.I):
                titles.append("%s:%d: %s" % (p, n, line.strip()[:160]))
    titles += ["%s: its name" % p for p in corpus if re.search(ARCHITECTURE, os.path.basename(p), re.I)]
    manifests = cargo(repo)
    members = len([m for m in manifests.values() if "package" in m])
    enforced = (["%d crates: the compiler holds each one to its declared dependencies" % members]
                if members > 1 else []) + [p + ": bans" for p in files(repo)
                                           if os.path.basename(p) == "deny.toml"
                                           and "[bans]" in read(repo, p)]
    out = [fact("architecture", "gap" if not titles else "ok" if enforced else "note",
                (titles[:5] or ["no heading, digest row or file name states one"]) + enforced,
                by="search", searched_for=ARCHITECTURE)]

    deps = dependencies(manifests)
    ui = ["%s: %s" % (deps[c], c) for c in UI_CRATES if c in deps]
    ui += [p for p in files(repo) if re.search(UI_FILES, p) and not p.startswith("docs/")][:3]
    if not ui:
        return out + [fact("ui", "n/a", ["no UI crate and no markup or style file"])]
    out.append(fact("ui", "ok", ui[:5]))
    for name, parts in STANCES.items():
        found = {part: hits(repo, corpus, rx, 2) for part, rx in parts.items()}
        out.append(fact(
            name, "ok" if all(found.values()) else "gap",
            ["%s: %s" % (part, "; ".join(lines) or "no rule file or decision record (%d searched) "
                         "says a word of it" % len(corpus)) for part, lines in found.items()],
            by="search", searched_for=parts))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--measure", action="store_true")
    ap.add_argument("--record", action="store_true")
    a = ap.parse_args()
    repo = git(a.repo, "rev-parse", "--show-toplevel").strip()
    known = files(repo)

    languages = {}
    for p in known:
        lang = MANIFESTS.get(os.path.basename(p))
        if lang:
            languages[lang] = "checked" if lang in CHECKED else "found, not checked by this version"
    flows = [p for p in known if re.match(r"\.github/workflows/[^/]+\.ya?ml$", p)]
    hook_files = [p for p in known if re.search(HOOKS, p)]
    ci, hooks = reach(repo, flows), reach(repo, hook_files)

    checks = check_context(repo, ci) + check_records(repo)
    if "rust" in languages:
        checks += check_rust(repo, ci, hooks, hook_files, a.measure)
    checks += check_stances(repo)
    head = git(repo, "rev-parse", "--short", "HEAD").strip()
    gaps = [c["check"] for c in checks if c["status"] == "gap"]
    if a.record:
        rows = ["| `%s` | %s | %s |" % (c["check"], c["status"], " ".join(
            (c["evidence"] or [""])[0].replace("|", "\\|").split())[:200]) for c in checks]
        os.makedirs(os.path.join(repo, os.path.dirname(RECORD)), exist_ok=True)
        with open(os.path.join(repo, RECORD), "w", encoding="utf-8") as fh:
            fh.write("# Agent readiness\n\nLast checked: %s at `%s`, by the `agent-readiness` "
                     "skill.\n\n| Check | Status | Evidence |\n| --- | --- | --- |\n%s\n" % (
                         datetime.date.today().isoformat(), head, "\n".join(rows)))
    json.dump({"head": head, "languages": languages, "ci": flows, "checks": checks, "gaps": gaps,
               "record": RECORD if a.record else None}, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
