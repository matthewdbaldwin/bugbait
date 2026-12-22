#!/usr/bin/env python3
"""Score bugbait's rules, rules plus model drafts, and mutmut on real bugs of real projects (BugsInPy).

    python3 benchmark/realbugs.py --workdir /some/new/empty/dir --out results/ --tools-python PATH --py38 PATH \
        --model-url URL --model NAME [--seed 3389] [--want 24] [--cap 60] [--jobs 4]
    python3 benchmark/realbugs.py --render results.json        (print a finished run's tables again)

The question is the one QuixBugs cannot answer: the rules were chosen after reading QuixBugs, so how do they do on bugs
and projects they were not tuned on? For each drawn bug the script takes the fixed version of the one source file the
fix changes, the project's own test files, and the function the fix sits in. Every tool makes mutants of that function
(rules and model drafts get the function as an added-lines diff; mutmut mutates the file and the mutants outside the
function are dropped). The same runner judges them all on the same tests, and the metrics are those of quixbugs.py
(`coupled`: a mutant that fails some test and only tests the real bug fails; `same`: it fails exactly them).

The draw is seeded and made from the list of bugs, not from reading them: the bugs of the allow-listed projects whose
patch changes exactly one non-test .py file, shuffled by --seed, taken in order. A bug that cannot be used (the fix is
not inside one function of at most MAX_FUNCTION lines, the dependencies do not install from wheels, the tests do not run)
is skipped, named with its reason, and the next one is taken.

It clones third-party projects and runs their tests and deliberately broken versions of their code: run it somewhere
disposable. Linux, git, uv, Python 3.12 (mutmut, from benchmark/requirements.txt, in --tools-python's venv) and 3.8 (the
projects' tests, --py38). Method, definitions and limits are in docs/real-bugs.md.
"""
import argparse
import ast
import concurrent.futures
import datetime
import difflib
import json
import os
import platform
import random
import re
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import bench  # noqa: E402
import quixbugs  # noqa: E402
from bench import CAUGHT, SURVIVED, TIMEOUT, UNSTABLE, StepFailed  # noqa: E402
from quixbugs import Run, canon, read, verdict, write  # noqa: E402

BUGSINPY = {"url": "https://github.com/soarsmu/BugsInPy.git", "sha": "11c5f1eea954a42132cfd06bf257766a7963e0fd"}
# Pure-Python projects whose tests run offline on Python 3.8 without compiling anything. pandas, matplotlib, keras, spacy
# and ansible are left out (compiled or very large); youtube-dl's tests fetch from the network.
PROJECTS = ("PySnooper", "black", "cookiecutter", "fastapi", "httpie", "luigi", "sanic", "scrapy", "thefuck", "tornado",
            "tqdm")
SEED = 3389
MAX_FUNCTION = 150          # lines of the function a bug may sit in
PYTEST_FALLBACK = "pytest==6.2.5"
GENERATE = os.path.join(bench.ROOT, "bin", "mutation-generate")
PROPOSE = os.path.join(bench.ROOT, "bin", "mutation-propose")
MUTMUT_DUMP = os.path.join(HERE, "quixbugs_mutmut.py")
PLUGIN = os.path.join(HERE, "quixbugs_outcomes.py")
TOOLS = ("rules", "model", "rules+model", "mutmut")
MAX_LOAD = 24.0


# ---------------------------------------------------------------- reading a patch

def _is_test_path(path):
    base = os.path.basename(path)
    parts = path.split("/")
    return (any(p in ("test", "tests", "testing") for p in parts[:-1]) or base.startswith(("test_", "tests_", "conftest"))
            or base.endswith(("_test.py", "_tests.py")))


def patch_files(patch):
    """The paths a unified diff changes, in order."""
    return [m.group(1) for m in re.finditer(r"^\+\+\+ b/(\S+)", patch, re.M)]


def single_source_file(patch):
    """The one non-test .py file the patch changes; None if it changes anything else or more than one file."""
    files = patch_files(patch)
    if len(files) != 1 or not files[0].endswith(".py") or _is_test_path(files[0]):
        return None
    return files[0]


def patch_lines(patch):
    """{path: sorted line numbers in the fixed file} that the patch adds or, for a deletion, the line that follows it."""
    out, path, old_left, new_left, new_no = {}, None, 0, 0, 0
    for text in patch.split("\n"):
        if old_left <= 0 and new_left <= 0:
            m = re.match(r"\+\+\+ b/(\S+)", text)
            if m:
                path = m.group(1)
                out.setdefault(path, set())
                continue
            m = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", text)
            if m and path:
                old_left = int(m.group(1) if m.group(1) is not None else 1)
                new_no = int(m.group(2))
                new_left = int(m.group(3) if m.group(3) is not None else 1)
            continue
        if text.startswith("\\"):
            continue
        if text.startswith("-"):
            old_left -= 1
            out[path].add(new_no)
        elif text.startswith("+"):
            new_left -= 1
            out[path].add(new_no)
            new_no += 1
        else:
            old_left -= 1
            new_left -= 1
            new_no += 1
    return {p: sorted(v) for p, v in out.items()}


# ---------------------------------------------------------------- the function of a bug

def scope(source, lines, max_lines=MAX_FUNCTION):
    """(first line, last line, qualified name) of the innermost function that holds every one of `lines`; None if there
    is none, the source does not parse, or the function is longer than `max_lines`."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    found = []

    def visit(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = prefix + child.name
                found.append((child.lineno, child.end_lineno, name))
                visit(child, name + ".")
            elif isinstance(child, ast.ClassDef):
                visit(child, prefix + child.name + ".")
            else:
                visit(child, prefix)

    visit(tree, "")
    holding = [f for f in found if lines and all(f[0] <= n <= f[1] for n in lines)]
    if not holding:
        return None
    best = min(holding, key=lambda f: f[1] - f[0])
    return best if best[1] - best[0] + 1 <= max_lines else None


def scope_diff(path, source, start, end):
    """A unified diff that adds lines start..end of `source` to `path`: the form `--diff` takes."""
    body = source.split("\n")[start - 1:end]
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -{start - 1},0 +{start},{len(body)} @@\n"
            + "".join(f"+{line}\n" for line in body))


def within(good, mutant, start, end):
    """Whether `mutant` differs from `good` only in lines start..end (1-based, inclusive)."""
    a, b = good.split("\n"), mutant.split("\n")
    for tag, i1, i2, _, _ in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if tag == "insert":
            if not start - 1 <= i1 <= end:
                return False
        elif i1 < start - 1 or i2 > end:
            return False
    return True


def model_mutants(good, entries, target, start, end):
    """The sources of the model's drafts that can be judged: for `target`, an `old` text that occurs exactly once, and
    an edit that stays inside lines start..end (the function of the fix), as the other tools' mutants do."""
    made = []
    for e in entries:
        if e["file"] == target and good.count(e["old"]) == 1:
            mutant = good.replace(e["old"], e["new"], 1)
            if within(good, mutant, start, end):
                made.append(mutant)
    return made


WRAPPER = "class _Scope:\n"


def mini_source(good, start, end):
    """Lines start..end of `good` as a module of their own (a method goes in a class), so a mutation tool need not
    mutate a whole file of thousands of lines to reach one function."""
    text = "\n".join(good.split("\n")[start - 1:end]) + "\n"
    return WRAPPER + text if text[:1] in (" ", "\t") else text


def splice(good, start, end, mini):
    """`good` with lines start..end replaced by the function of `mini` (a mutant of `mini_source`)."""
    body = mini[len(WRAPPER):] if mini.startswith(WRAPPER) else mini
    lines = good.split("\n")
    return "\n".join(lines[:start - 1] + body.rstrip("\n").split("\n") + lines[end:])


def deleted_slot_in(good, bad, start, end):
    """quixbugs.deleted_slot, looking only at statements that start on lines start..end."""
    target = canon(bad)
    for slot, (body, i) in enumerate(quixbugs.statements(quixbugs.bare(good))):
        if not start <= getattr(body[i], "lineno", 0) <= end:
            continue
        tree = quixbugs.bare(good)
        del_body, del_i = quixbugs.statements(tree)[slot]
        del del_body[del_i]
        if ast.dump(tree) == target:
            return slot
    return None


# ---------------------------------------------------------------- the draw

def draw(ids, seed):
    """Every id, in the seeded order, whatever order they came in."""
    return random.Random(seed).sample(sorted(ids), len(ids))


def walk(order, check, want):
    """Take ids in order while `check(id)` returns None (usable); a reason string skips the id. Stops at `want`."""
    took, skipped = [], {}
    for i in order:
        if len(took) >= want:
            break
        why = check(i)
        if why is None:
            took.append(i)
        else:
            skipped[i] = why
    return took, skipped


def capped(items, k, seed):
    """At most k of items, a seeded pick that keeps their order."""
    if k is None or len(items) <= k:
        return list(items)
    keep = sorted(random.Random(seed).sample(range(len(items)), k))
    return [items[i] for i in keep]


def union(lists):
    """The sources of all lists, a tree seen before dropped."""
    seen, out = set(), []
    for sources in lists:
        for s in sources:
            key = canon(s) or s
            if key not in seen:
                seen.add(key)
                out.append(s)
    return out


# ---------------------------------------------------------------- project files

def parse_info(text):
    return dict(re.findall(r'^(\w+)="([^"]*)"', text, re.M))


def test_files(value):
    """The test files in a bug.info `test_file` value (it also lists data files a test reads)."""
    return [f for f in value.split(";") if f.endswith(".py") and "test" in os.path.basename(f)]


def requirements(raw):
    """Pinned requirement lines from a requirements.txt (bytes, UTF-8 or UTF-16): no editable, URL or path entries."""
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", "replace")
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "-", ".", "/")) or "://" in line or " @ " in line:
            continue
        out.append(line)
    return out


# ---------------------------------------------------------------- judging

def baseline(program, good, judge):
    """(tests, None): the tests that pass in three runs on the correct version. A test that fails or flips there is
    dropped, not fatal, since real suites have both. (None, why) when nothing usable is left."""
    runs = [judge(program, good) for _ in range(3)]
    bad = [r.state for r in runs if r.state != "ok"]
    if bad:
        return None, f"the tests do not run on the correct version ({bad[0]})"
    tests = frozenset.intersection(*(r.passed for r in runs))
    if not tests:
        return None, "no test passes stably on the correct version"
    return tests, None


def judge_sources(program, sources, tests, judge, jobs, bug_failing=None, always_twice=(), cache=None):
    """(verdict, failing tests) of each source. A source is judged once however often it appears (and across calls
    when `cache` is shared). It is judged a second time, and two different answers make it unstable, when it is in
    `always_twice` or fails some test and only tests of `bug_failing`: the mutants that decide the coupling counts."""
    cache = {} if cache is None else cache

    def one(source):
        a = verdict(judge(program, source), tests)
        looks_coupled = bool(a[1]) and bug_failing is not None and a[1] <= bug_failing
        if source in always_twice or looks_coupled:
            b = verdict(judge(program, source), tests)
            return a if a == b else (UNSTABLE, None)
        return a

    fresh = [s for s in dict.fromkeys(sources) if s not in cache]
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        for s, r in zip(fresh, ex.map(one, fresh)):
            cache[s] = r
    return [cache[s] for s in sources]


# ---------------------------------------------------------------- one bug on disk

def wait_for_load():
    while os.getloadavg()[0] > MAX_LOAD:
        print(f"realbugs: load {os.getloadavg()[0]:.1f}, waiting", file=sys.stderr)
        time.sleep(30)


class Bug:
    """One checked-out bug: the fixed tree, a venv, and the generators and the judge that work on it."""

    def __init__(self, ctx, opts, project, number, info, patch):
        self.ctx, self.o, self.project, self.number, self.info, self.patch = ctx, opts, project, number, info, patch
        self.id = f"{project}/{number}"
        self.dir = os.path.join(ctx.workdir, "bugs", f"{project}-{number}")
        self.src = os.path.join(self.dir, "src")
        self.venv = os.path.join(self.dir, "venv")
        self.python = os.path.join(self.venv, "bin", "python")
        self.tmp = os.path.join(self.dir, "tmp")
        self.env = ctx.env()
        self.env.update(PYTHONHASHSEED="0", PYTHONPATH=opts.plugin_dir, QB_TEST_TIMEOUT=f"{opts.test_timeout:g}",
                        UV_CACHE_DIR=os.path.join(ctx.workdir, "uvcache"), TMPDIR=self.tmp)
        self.tests = test_files(info.get("test_file", ""))
        self.run_timeout = 120.0
        self.target = single_source_file(patch)
        self.notes = []

    # -- setup
    def checkout(self, repo):
        os.makedirs(self.tmp)
        r = bench.run(["git", "clone", "-q", "--local", "--no-checkout", repo, self.src], env=self.env, timeout=300)
        if r.rc:
            return f"clone failed: {bench.tail(self.ctx.scrub(r.out), 160)}"
        r = bench.run(["git", "-C", self.src, "checkout", "-q", self.info["fixed_commit_id"]], env=self.env, timeout=300)
        return "the fixed commit is not in the clone" if r.rc else None

    def buggy_source(self):
        """The fixed file with the bug patch applied backwards, or None."""
        patch_file = os.path.join(self.dir, "bug_patch.txt")
        write(patch_file, self.patch)
        r = bench.run(["git", "-C", self.src, "apply", "-R", "--whitespace=nowarn", patch_file], env=self.env, timeout=60)
        if r.rc:
            return None
        path = os.path.join(self.src, self.target)
        text = read(path)
        bench.run(["git", "-C", self.src, "checkout", "-q", "--", self.target], env=self.env, timeout=60)
        return text

    def install(self, req_bytes):
        r = bench.run(["uv", "venv", "-q", "--seed", "--python", self.o.py38, self.venv], env=self.env, timeout=300)
        if r.rc:
            return f"venv failed: {bench.tail(self.ctx.scrub(r.out), 160)}"
        reqs = requirements(req_bytes) if req_bytes else []
        if reqs:
            # A BugsInPy requirements file is a whole environment's freeze, so no resolving (--no-deps); sdists of the
            # pinned packages may build. When the whole list fails, each line goes in on its own and failures are dropped.
            base = ["uv", "pip", "install", "-q", "--python", self.python, "--no-deps"]
            rf = os.path.join(self.dir, "requirements.txt")
            write(rf, "\n".join(reqs) + "\n")
            if bench.run(base + ["-r", rf], env=self.env, timeout=1200).rc:
                dropped = [q for q in reqs if bench.run(base + [q], env=self.env, timeout=600).rc]
                self.notes.append(f"{len(dropped)} of {len(reqs)} pinned requirements did not install")
        # the seeded setuptools vendors a package that breaks on the old importlib-metadata of a project's freeze
        bench.run(["uv", "pip", "install", "-q", "--python", self.python, "--no-deps", "setuptools==59.8.0"],
                  env=self.env, timeout=300)
        if bench.run([self.python, "-c", "import pytest"], env=self.env, timeout=60).rc:
            r = bench.run(["uv", "pip", "install", "-q", "--python", self.python, PYTEST_FALLBACK], env=self.env, timeout=300)
            if r.rc:
                return "pytest does not install"
        return None

    # -- judging
    def judge(self, program, source):
        wait_for_load()
        with tempfile.TemporaryDirectory(dir=self.tmp) as d:
            tree = os.path.join(d, "t")
            shutil.copytree(self.src, tree, ignore=shutil.ignore_patterns(".git", "__pycache__"), symlinks=True)
            write(os.path.join(tree, self.target), source)
            report = os.path.join(d, "outcomes.json")
            cmd = [self.python, "-m", "pytest", "-q", "--tb=no", "-p", "no:cacheprovider", "-o", "addopts=",
                   "-p", "quixbugs_outcomes", *self.tests]
            r = bench.run(cmd, cwd=tree, env=dict(self.env, QB_OUTCOMES=report), timeout=self.run_timeout)
            none = frozenset()
            if r.timed_out:
                return Run(none, none, none, "timeout")
            try:
                got = json.loads(read(report))
            except (OSError, ValueError):
                return Run(none, none, none, "no-report")
            state = "collect-error" if got["collect_error"] else "ok" if r.rc in (0, 1) else "no-report"
            return Run(*(frozenset(got[k]) for k in ("passed", "failed", "timeouts")), state)

    # -- generators
    def scoped(self, good):
        start, end, _ = scope(good, patch_lines(self.patch)[self.target])
        return start, end

    def rules(self, program, good):
        start, end = self.scoped(good)
        diff = os.path.join(self.dir, "scope.diff")
        write(diff, scope_diff(self.target, good, start, end))
        out = os.path.join(self.tmp, "rules.json")
        r = bench.run([sys.executable, GENERATE, self.target, "--diff", diff, "--out", out], cwd=self.src,
                      env=self.env, timeout=300)
        if r.rc == 1 and not os.path.exists(out):
            return [], round(r.secs, 3)
        if r.rc or r.timed_out:
            raise StepFailed("generator-crash", f"exit {r.rc}: {bench.tail(self.ctx.scrub(r.out), 200)}")
        made = [bench.apply_edit(good, e["line"], e["old"], e["new"]) for e in json.loads(read(out))]
        if None in made:
            raise StepFailed("generator-crash", "an entry of its batch does not apply")
        return made, round(r.secs, 3)

    def model(self, program, good):
        start, end = self.scoped(good)
        diff = os.path.join(self.dir, "scope.diff")
        write(diff, scope_diff(self.target, good, start, end))
        out = os.path.join(self.tmp, "model.json")
        cmd = [sys.executable, PROPOSE, "--repo", self.src, "--diff", diff, "--out", out, "--max", str(self.o.model_max),
               "--url", self.o.model_url, "--model", self.o.model, "--timeout", "180"]
        r = bench.run(cmd, env=self.env, timeout=400)
        if r.rc == 1 and not os.path.exists(out):
            return [], round(r.secs, 3)
        if r.rc or r.timed_out:
            self.notes.append(f"model: exit {r.rc} {bench.tail(self.ctx.scrub(r.out), 120)}")
            return [], round(r.secs, 3)
        return model_mutants(good, json.loads(read(out)), self.target, start, end), round(r.secs, 3)

    def mutmut(self, program, good):
        start, end = self.scoped(good)
        with tempfile.TemporaryDirectory(dir=self.tmp) as d:
            write(os.path.join(d, "scope.py"), mini_source(good, start, end))
            write(os.path.join(d, "pyproject.toml"), '[tool.mutmut]\nsource_paths = ["scope.py"]\n')
            out = os.path.join(d, "mutants.json")
            r = bench.run([self.o.tools_python, "-I", MUTMUT_DUMP, "scope.py", out], cwd=d, env=self.env, timeout=300)
            if r.rc or r.timed_out:
                self.notes.append(f"mutmut: exit {r.rc} {bench.tail(self.ctx.scrub(r.out), 120)}")
                return [], round(r.secs, 3)
            mutants = json.loads(read(out))
        return [splice(good, start, end, m) for m in mutants], round(r.secs, 3)


def score_bug(bug, good, bad, jobs, cap, seed):
    """The row of one prepared bug, through quixbugs.compare_program with this module's baseline and judging."""
    cache, state, total = {}, {"bug": None}, {}
    made = {}

    def tool(name, fn):
        def generate(program, source):
            sources, secs = fn(program, source)
            made[name] = len(sources)
            return capped(sources, cap, seed), secs
        return generate

    def union_tool(program, source):
        return union([known["rules"], known["model"]]), 0.0

    known = {}

    def remember(name, fn):
        def generate(program, source):
            sources, secs = fn(program, source)
            known[name] = sources
            return sources, secs
        return generate

    tools = {n: remember(n, tool(n, getattr(bug, n))) for n in ("rules", "model", "mutmut")}
    tools["rules+model"] = union_tool
    tools = {n: tools[n] for n in TOOLS}

    def judge_all_fn(program, sources, tests, judge, n):
        if sources == [bad]:
            res = judge_sources(program, sources, tests, judge, 1, always_twice={bad}, cache=cache)
            state["bug"] = res[0][1]
            return res
        return judge_sources(program, sources, tests, judge, n, bug_failing=state["bug"], cache=cache)

    def baseline_fn(program, source, judge):
        t0 = time.monotonic()
        tests, why = baseline(program, source, judge)
        bug.run_timeout = max(60.0, 4 * (time.monotonic() - t0) / 3)
        return tests, why

    load0 = os.getloadavg()[0]
    lo, hi = bug.scoped(good)
    row = quixbugs.compare_program(bug.id, good, bad, tools, bug.judge, jobs, baseline_fn, judge_all_fn,
                                   lambda g, b: deleted_slot_in(g, b, lo, hi))
    row.update(project=bug.project, file=bug.target, function=scope(good, patch_lines(bug.patch)[bug.target])[2],
               made_before_cap=made, notes=bug.notes, load=[round(load0, 1), round(os.getloadavg()[0], 1)],
               run_timeout=round(bug.run_timeout, 1), test_files=bug.tests)
    return row


# ---------------------------------------------------------------- tables

def installed_version(python, package, env=None):
    """The version of `package` installed for `python`, as the interpreter itself reports it; "unknown" if it cannot."""
    r = bench.run([python, "-I", "-c", f"import importlib.metadata as m; print(m.version({package!r}))"], env=env)
    return r.out.strip().splitlines()[-1] if r.rc == 0 and r.out.strip() else "unknown"


def by_project(rows):
    """{project: {"bugs": scored bugs, "coupled": bugs with a coupled mutant, per tool in TOOLS order}}; a bug that no
    test fails is not counted as coupled or uncoupled, as in `quixbugs.totals`."""
    out = {}
    for r in rows:
        if r["excluded"]:
            continue
        p = out.setdefault(r["program"].split("/")[0], {"bugs": 0, "coupled": [0] * len(TOOLS)})
        p["bugs"] += 1
        if r["bug_tests"]:
            p["coupled"] = [c + bool(r["tools"][t]["coupled"]) for c, t in zip(p["coupled"], TOOLS)]
    return out


def generation_seconds(secs, tool):
    """Generation time of `tool`; the union has no time of its own, it is its two parts."""
    return secs["rules"] + secs["model"] if tool == "rules+model" else secs[tool]


def render(results):
    rows, run_ = results["programs"], results["run"]
    used = [r for r in rows if not r["excluded"]]
    L = [f"# Real bugs (BugsInPy): bugbait rules, rules + model, mutmut ({run_['date']})", "", "| | |", "|---|---|"]
    L += [f"| {k} | {v} |" for k, v in run_["environment"].items()]
    L += ["", f"## Totals over {len(used)} bugs", "", "| | " + " | ".join(TOOLS) + " |", "|---|" + "---|" * len(TOOLS)]
    t = {n: quixbugs.totals(rows, n) for n in TOOLS}
    t["rules+model"]["gen_s"] = generation_seconds({n: t[n]["gen_s"] for n in ("rules", "model")}, "rules+model")
    rate = lambda x: f"{100 * x[SURVIVED] / x['made']:.1f}%" if x["made"] else "n/a"
    for label, fmt in (
            ("mutants judged", lambda x: str(x["made"])),
            ("caught / survived / timeout", lambda x: f"{x[CAUGHT]} / {x[SURVIVED]} / {x[TIMEOUT]}"),
            ("unstable or no verdict", lambda x: str(x["no_verdict"] + x[UNSTABLE])),
            ("survivor share", rate),
            ("same tree as the original", lambda x: str(x["noop"])),
            ("bugs where a mutant is the real bug", lambda x: f"{x['exact_programs']} of {x['programs']}"),
            ("... or stands in for the deleted statement and fails the same tests",
             lambda x: f"{x['like_programs']} of {x['programs']}"),
            ("bugs with a coupled mutant", lambda x: f"{x['coupled_programs']} of {x['bug_test_programs']}"),
            ("... only bugs that pass some test", lambda x: f"{x['partial_coupled']} of {x['partial_programs']}"),
            ("bugs with a mutant failing exactly the bug's tests",
             lambda x: f"{x['same_programs']} of {x['bug_test_programs']}"),
            ("... only bugs that pass some test", lambda x: f"{x['partial_same']} of {x['partial_programs']}"),
            ("bug-failing tests that some mutant also fails", lambda x: f"{x['covered']} of {x['bug_tests']}"),
            ("generation s (rules+model: both)", lambda x: f"{x['gen_s']:.1f}"), ("judging s (4 workers)", lambda x: f"{x['judge_s']:.0f}")):
        L.append(f"| {label} | " + " | ".join(fmt(t[n]) for n in TOOLS) + " |")
    L += ["", "## By project", "", "| project | bugs | coupled: " + " / ".join(TOOLS) + " |", "|---|---|---|"]
    L += [f"| {p} | {v['bugs']} | {' / '.join(map(str, v['coupled']))} |" for p, v in sorted(by_project(rows).items())]
    L += ["", "## Per bug", "",
          "`bug` is lines changed / tests that fail on the bug / tests judged. Cells are rules/model/mutmut. `made` is "
          "after the cap.", "",
          "| bug | function | bug | made | coupled | exact | same tests |", "|---|---|---|---|---|---|---|"]
    for r in used:
        tl = r["tools"]
        cells = lambda k: "/".join("n/a" if tl[n][k] is None else str(tl[n][k]) for n in ("rules", "model", "mutmut"))
        tests = "?" if r["bug_tests"] is None else r["bug_tests"]
        L.append(f"| {r['program']} | {r['function']} | {r['bug_lines']} / {tests} / {r['tests']} | {cells('made')} | "
                 f"{cells('coupled')} | {cells('exact')} | {cells('same')} |")
    L += ["", "## Skipped, in draw order", "", "| bug | why |", "|---|---|"]
    L += [f"| {r['program']} | {r['excluded']} |" for r in rows if r["excluded"]] or ["| none | |"]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- running for real

def candidates(bip):
    """{id: (project, number)} for the allow-listed projects' bugs whose patch changes one non-test .py file."""
    out = {}
    for project in PROJECTS:
        base = os.path.join(bip, "projects", project, "bugs")
        for number in sorted(os.listdir(base), key=int):
            patch = read(os.path.join(base, number, "bug_patch.txt"))
            if single_source_file(patch):
                out[f"{project}/{number}"] = (project, number)
    return out


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "--render":          # the tables of a finished run: --render results.json
        print(render(json.loads(read(argv[1]))), end="")
        return 0
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workdir", required=True, help="a new or empty directory")
    ap.add_argument("--out", help="where results.json and results.md go (default: the workdir)")
    ap.add_argument("--tools-python", required=True, help="python of a venv with mutmut (benchmark/requirements.txt)")
    ap.add_argument("--py38", required=True, help="the Python 3.8 interpreter the projects' tests run on")
    ap.add_argument("--model-url", default=os.environ.get("BUGBAIT_MODEL_URL"))
    ap.add_argument("--model", default=os.environ.get("BUGBAIT_MODEL"))
    ap.add_argument("--model-max", type=int, default=8, help="drafts asked of the model per bug (the hook's default)")
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--want", type=int, default=24, help="usable bugs to score")
    ap.add_argument("--cap", type=int, default=60, help="mutants judged per tool per bug (seeded pick; 0 = all)")
    ap.add_argument("--only", help="comma-separated ids like tqdm/3, in this order, instead of the draw")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--test-timeout", type=float, default=10, help="seconds for one test")
    a = ap.parse_args(argv)
    if a.jobs < 1 or a.jobs > 4:
        ap.error("--jobs must be 1 to 4")
    if not (a.model_url and a.model):
        ap.error("the model is needed: --model-url and --model, or $BUGBAIT_MODEL_URL and $BUGBAIT_MODEL")
    workdir = os.path.abspath(a.workdir)
    os.makedirs(workdir, exist_ok=True)
    if os.listdir(workdir):
        ap.error(f"--workdir {workdir} is not empty; give a new one")
    out = os.path.abspath(a.out or workdir)
    os.makedirs(out, exist_ok=True)
    a.plugin_dir = os.path.join(workdir, "plugin")
    os.makedirs(a.plugin_dir)
    shutil.copy(PLUGIN, a.plugin_dir)
    ctx = bench.Ctx(workdir, out, a.jobs)
    env = ctx.env()
    t0 = time.monotonic()
    bip = os.path.join(workdir, "bugsinpy")
    r = bench.run(["git", "clone", "-q", BUGSINPY["url"], bip], env=env, timeout=600)
    r2 = bench.run(["git", "-C", bip, "checkout", "-q", BUGSINPY["sha"]], env=env, timeout=60)
    if r.rc or r2.rc:
        print("realbugs: cannot get BugsInPy", file=sys.stderr)
        return 2
    cands = candidates(bip)
    order = a.only.split(",") if a.only else draw(list(cands), a.seed)
    repos, rows = {}, {}

    def check(bug_id):
        project, number = cands[bug_id]
        base = os.path.join(bip, "projects", project)
        info = parse_info(read(os.path.join(base, "bugs", number, "bug.info")))
        patch = read(os.path.join(base, "bugs", number, "bug_patch.txt"))
        bug = Bug(ctx, a, project, number, info, patch)

        def skip(why):
            rows[bug_id] = {"program": bug_id, "excluded": why, "tools": {}}
            print(f"realbugs: {bug_id}: skipped: {why}", file=sys.stderr)
            return why

        wait_for_load()
        if project not in repos:
            url = parse_info(read(os.path.join(base, "project.info")))["github_url"].rstrip("/")
            path = os.path.join(workdir, "repos", project)
            os.makedirs(path)
            c = bench.run(["git", "clone", "-q", "--no-checkout", url, path], env=env, timeout=1800)
            repos[project] = None if c.rc else path
        if repos[project] is None:
            return skip("the project does not clone")
        why = bug.checkout(repos[project])
        if why:
            return skip(why)
        good = read(os.path.join(bug.src, bug.target))
        found = scope(good, patch_lines(patch).get(bug.target, []))
        if not found:
            return skip(f"the fix is not inside one function of at most {MAX_FUNCTION} lines")
        if not bug.tests or not all(os.path.exists(os.path.join(bug.src, t)) for t in bug.tests):
            return skip("no test file of the bug exists in the fixed tree")
        bad = bug.buggy_source()
        if bad is None:
            return skip("the bug patch does not reverse onto the fixed tree")
        req = os.path.join(base, "bugs", number, "requirements.txt")
        why = bug.install(open(req, "rb").read() if os.path.exists(req) else None)
        if why:
            return skip(why)
        try:
            row = score_bug(bug, good, bad, a.jobs, a.cap or None, a.seed)
        except StepFailed as e:
            return skip(f"{e}")
        if row["excluded"]:
            return skip(row["excluded"])
        rows[bug_id] = row
        print(f"realbugs: {bug_id} ({row['function']}): done", file=sys.stderr)
        return None

    took, skipped = walk(order, check, a.want if not a.only else len(order))
    ordered = [rows[i] for i in order if i in rows]
    head = bench.run(["git", "-C", bench.ROOT, "rev-parse", "HEAD"], env=env).out.strip()
    dirty = bench.run(["git", "-C", bench.ROOT, "status", "--porcelain", "--", "bin", "bugbait", "benchmark"],
                      env=env).out.strip()
    environment = {"bugbait commit": head + (" (uncommitted changes)" if dirty else ""),
                   "BugsInPy commit": BUGSINPY["sha"], "seed": a.seed, "model": a.model,
                   "mutmut": installed_version(a.tools_python, "mutmut", env), "python of the tests": "3.8",
                   "candidates (one source file in the patch)": len(cands),
                   "bugs looked at (scored and skipped)": len(ordered), "cap per tool": a.cap or "none",
                   "workers": a.jobs, "platform": platform.platform(), "cpus": os.cpu_count(),
                   "load average at the end": f"{os.getloadavg()[0]:.1f}", "total run time": f"{time.monotonic() - t0:.0f} s"}
    results = {"schema": 1, "run": {"date": datetime.date.today().isoformat(), "environment": environment},
               "programs": ordered, "draw": order}
    write(os.path.join(out, "results.json"), json.dumps(results, indent=1))
    write(os.path.join(out, "results.md"), render(results))
    print(render(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
