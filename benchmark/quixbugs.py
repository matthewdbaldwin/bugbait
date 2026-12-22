#!/usr/bin/env python3
"""Compare the mutants `mutation-generate` makes with the ones mutmut makes, on the Python programs of QuixBugs.

    python3 benchmark/quixbugs.py --workdir /some/new/empty/dir --out results/ [--programs gcd,sqrt] [--jobs 4]

Each tool only makes mutants. Every mutant of both is then judged by the same runner on the same tests: pytest on the
program's test file, against the correct version, in a fresh copy of the tree. The program's known bug is the yardstick.
Method, definitions and limits are in docs/mutation-generators-comparison.md.

It clones QuixBugs at a pinned commit and runs its tests and broken versions of its code, so use a throwaway machine or
container. Linux, git, Python 3.12+. mutmut and pytest are installed into the workdir from benchmark/requirements.txt.
"""
import argparse
import ast
import collections
import concurrent.futures
import datetime
import difflib
import json
import math
import os
import platform
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import bench  # noqa: E402
from bench import CAUGHT, NO_VERDICT, SURVIVED, TIMEOUT, UNSTABLE, StepFailed  # noqa: E402

PIN = {"id": "quixbugs", "url": "https://github.com/jkoppel/QuixBugs.git",
       "sha": "4257f44b0ff1181dedaedee6a447e133219fcebf", "language": "python", "pip": ["pytest==9.2.0"]}
TOOL_VERSIONS = {"mutmut": "3.10.0"}
GENERATE = os.path.join(bench.ROOT, "bin", "mutation-generate")
MUTMUT_DUMP = os.path.join(HERE, "quixbugs_mutmut.py")
CORRECT, BUGGY, TESTS = "correct_python_programs", "python_programs", "python_testcases"
COPIED = ("conftest.py", TESTS, "json_testcases", CORRECT)      # all a test run needs
TOOLS = ("bugbait", "mutmut")
MAX_LOAD = 24.0

# One test run: the test ids that passed, failed and ran out of their time, and how the run as a whole ended:
# "ok", "collect-error" (pytest could not import the tests), "timeout" (killed whole) or "no-report".
Run = collections.namedtuple("Run", "passed failed timeouts state")


# ---------------------------------------------------------------- source

def bare(source):
    """The syntax tree without docstrings (and so without comments and layout); None if unparsable."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            body = getattr(node, field, None)
            if isinstance(body, list):
                kept = [s for s in body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                                                and isinstance(s.value.value, str))]
                setattr(node, field, kept or ([ast.Pass()] if body and field == "body" else []))
    return tree


def canon(source):
    """`bare` as text, to compare two programs; None if unparsable."""
    tree = bare(source)
    return None if tree is None else ast.dump(tree)


def statements(tree):
    """(list, index) of every statement, in an order that two trees of the same shape share."""
    return [(body, i) for node in ast.walk(tree) for field in ("body", "orelse", "finalbody")
            for body in [getattr(node, field, None)] if isinstance(body, list) for i in range(len(body))]


def deleted_slot(good, bad):
    """The number, in `statements`, of the statement of `good` whose deletion gives `bad`; None if there is none."""
    target = canon(bad)
    for slot in range(len(statements(bare(good)))):
        tree = bare(good)
        body, i = statements(tree)[slot]
        del body[i]
        if ast.dump(tree) == target:
            return slot
    return None


def in_place_of(good, mutant, slot):
    """Whether `mutant` differs from `good` in the statement numbered `slot` and nowhere else."""
    def blanked(source):
        tree = bare(source)
        found = [] if tree is None else statements(tree)
        if slot >= len(found):
            return None
        body, i = found[slot]
        body[i] = ast.Pass()
        return ast.dump(tree)

    return canon(mutant) != canon(good) and blanked(mutant) == blanked(good)


def changed_lines(good, bad):
    """How many lines differ once both are re-printed from their trees (without docstrings and comments)."""
    def lines(source):
        tree = ast.parse(source)
        tree.body = [s for s in tree.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
        return ast.unparse(tree).split("\n")

    a, b = lines(good), lines(bad)
    ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    return sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in ops if tag != "equal")


# ---------------------------------------------------------------- verdicts and coupling

def verdict(run, tests):
    """(verdict, failing tests or None when not known) of one run against `tests`, those the correct version passes."""
    if run.state == "collect-error":
        return CAUGHT, frozenset(tests)
    if run.state == "timeout":
        return TIMEOUT, None
    if run.state != "ok" or not frozenset(tests) <= run.passed | run.failed | run.timeouts:
        return NO_VERDICT, None
    failing = frozenset(tests) & (run.failed | run.timeouts)
    if not failing:
        return SURVIVED, failing
    return (CAUGHT if run.failed & failing else TIMEOUT), failing


def coupling(bug, kills):
    """`bug` is the set of tests that fail on the real bug, `kills` each mutant's set of failing tests (None: unknown).

    covered: how many of the bug's tests fail on at least one mutant. coupled: mutants that fail some test and only
    tests the bug fails, so a suite that catches such a mutant catches the bug. same: mutants that fail exactly them."""
    known = [k for k in kills if k]
    return {"covered": len(bug & frozenset().union(*known)), "coupled": sum(1 for k in known if k <= bug),
            "same": sum(1 for k in known if k == bug)}


def hit_chance(n, hits, k):
    """The chance that k of n mutants, drawn at random, include at least one of the `hits`."""
    return 1 - math.comb(n - hits, k) / math.comb(n, k) if n else 0.0


# ---------------------------------------------------------------- one program

def baseline(program, good, judge):
    """The tests that pass on the correct version, or the reason the program cannot be used."""
    first, second = judge(program, good), judge(program, good)
    total = len(first.passed | first.failed | first.timeouts)
    if first.state != "ok":
        return None, f"the tests do not run on the correct version ({first.state})"
    if first.failed:
        return None, f"tests fail on the correct version ({len(first.failed)} of {total})"
    if first.timeouts:
        return None, f"tests time out on the correct version ({len(first.timeouts)} of {total})"
    if first != second:
        return None, "the correct version's tests are not stable"
    if not first.passed:
        return None, "no test runs on the correct version"
    return frozenset(first.passed), None


def judge_all(program, sources, tests, judge, jobs):
    """(verdict, failing tests) of each source, run twice; two different answers make it unstable."""
    def one(source):
        a = verdict(judge(program, source), tests)
        b = verdict(judge(program, source), tests)
        return a if a == b else (UNSTABLE, None)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        return list(ex.map(one, sources))


def compare_program(program, good, bad, tools, judge, jobs=4, baseline_fn=None, judge_all_fn=None, slot_fn=None):
    """One program's row. `tools` is {name: generate(program, source) -> (mutant sources, seconds)}, judged in that
    order; `judge(program, source) -> Run` is the one runner for all of them. `baseline_fn` and `judge_all_fn` replace
    `baseline` and `judge_all` (realbugs.py judges real projects' tests another way), `slot_fn` for `deleted_slot`
    (which parses the whole file once per statement: too slow for a file of thousands of lines)."""
    baseline_fn, judge_all_fn, slot_fn = baseline_fn or baseline, judge_all_fn or judge_all, slot_fn or deleted_slot
    row = {"program": program, "excluded": None, "tests": None, "bug_tests": None, "bug_lines": None, "tools": {}}

    def exclude(why):
        row["excluded"] = why
        return row

    tests, why = baseline_fn(program, good, judge)
    if why:
        return exclude(why)
    row["tests"] = len(tests)
    made = {}
    for name, generate in tools.items():
        try:
            made[name] = generate(program, good)
        except StepFailed as e:
            return exclude(f"{name}: {e}")
    target, original = canon(bad), canon(good)
    if target is None or target == original:
        return exclude("the buggy version does not parse or does not differ from the correct one")
    row["bug_lines"] = changed_lines(good, bad)
    bug_verdict, bug = judge_all_fn(program, [bad], tests, judge, 1)[0]
    row["bug_tests"] = None if bug is None else len(bug)
    row["bug_verdict"] = bug_verdict
    slot = slot_fn(good, bad)

    known = {}
    for name, (sources, gen_s) in made.items():
        t0 = time.monotonic()
        results = judge_all_fn(program, sources, tests, judge, jobs)
        judge_s = time.monotonic() - t0
        trees = [canon(s) for s in sources]
        verdicts = collections.Counter(v for v, _ in results)
        t = {"made": len(sources), "noop": sum(1 for c in trees if c == original),
             "duplicates": len(trees) - len(set(trees)), "exact": sum(1 for c in trees if c == target),
             "gen_s": gen_s, "judge_s": round(judge_s, 2), "covered": None, "coupled": None, "same": None}
        t.update({v: verdicts[v] for v in (CAUGHT, SURVIVED, TIMEOUT, NO_VERDICT, UNSTABLE)})
        # the known bug, or where the bug deletes a statement, a mutant of that statement that fails the same tests
        like = [c == target or bool(slot is not None and bug and k == bug and in_place_of(good, s, slot))
                for s, c, (_, k) in zip(sources, trees, results)]
        t["like"] = sum(like)
        if bug:
            t.update(coupling(bug, [k for _, k in results]))
        known[name] = sum(1 for _, k in results if k is not None)
        t["mutants"] = [{"verdict": v, "failing": None if k is None else len(k), "exact": c == target, "like": same,
                         "coupled": bool(bug and k and k <= bug)}
                        for (v, k), c, same in zip(results, trees, like)]
        row["tools"][name] = t

    budget = min((t["made"] for t in row["tools"].values()), default=0)
    test_budget = min(known.values(), default=0)
    for name, t in row["tools"].items():
        t["exact_at_budget"] = hit_chance(t["made"], t["exact"], budget)
        t["like_at_budget"] = hit_chance(t["made"], t["like"], budget)
        t["coupled_at_budget"] = None if t["coupled"] is None else hit_chance(known[name], t["coupled"], test_budget)
    return row


# ---------------------------------------------------------------- totals and tables

SUMMED = ("made", CAUGHT, SURVIVED, TIMEOUT, NO_VERDICT, UNSTABLE, "noop", "duplicates", "gen_s", "judge_s")


def totals(rows, name):
    used = [r for r in rows if not r["excluded"]]
    ts = [r["tools"][name] for r in used]
    seen = [(r, r["tools"][name]) for r in used if r["bug_tests"]]      # bugs some test fails on
    part = [(r, t) for r, t in seen if r["bug_tests"] < r["tests"]]     # the bug fails only some of the tests
    out = {k: sum(t[k] for t in ts) for k in SUMMED}
    out.update(programs=len(used), bug_test_programs=len(seen),
               exact_programs=sum(1 for t in ts if t["exact"]), exact=sum(t["exact"] for t in ts),
               coupled_programs=sum(1 for _, t in seen if t["coupled"]),
               same_programs=sum(1 for _, t in seen if t["same"]),
               covered=sum(t["covered"] for _, t in seen), bug_tests=sum(r["bug_tests"] for r, _ in seen),
               exact_at_budget=sum(t["exact_at_budget"] for t in ts),
               coupled_at_budget=sum(t["coupled_at_budget"] for _, t in seen),
               exact_in=[r["program"] for r in used if r["tools"][name]["exact"]],
               like_programs=sum(1 for t in ts if t["like"]),
               like_at_budget=sum(t["like_at_budget"] for t in ts),
               like_in=[r["program"] for r in used if r["tools"][name]["like"]],
               partial_programs=len(part), partial_coupled=sum(1 for _, t in part if t["coupled"]),
               partial_same=sum(1 for _, t in part if t["same"]),
               partial_coupled_at_budget=sum(t["coupled_at_budget"] for _, t in part))
    return out


def render(results):
    rows, run_ = results["programs"], results["run"]
    used = [r for r in rows if not r["excluded"]]
    L = [f"# QuixBugs: mutation-generate and mutmut ({run_['date']})", "", "| | |", "|---|---|"]
    L += [f"| {k} | {v} |" for k, v in run_["environment"].items()]
    L += ["", f"## Totals over {len(used)} programs", "", "| | " + " | ".join(TOOLS) + " |",
          "|---|" + "---|" * len(TOOLS)]
    t = {n: totals(rows, n) for n in TOOLS}
    rate = lambda x: f"{100 * x[CAUGHT] / x['made']:.1f}%" if x["made"] else "n/a"
    for label, fmt in (
            ("mutants made", lambda x: str(x["made"])), ("caught", lambda x: str(x[CAUGHT])),
            ("survived", lambda x: str(x[SURVIVED])), ("timeout", lambda x: str(x[TIMEOUT])),
            ("no verdict or unstable", lambda x: str(x[NO_VERDICT] + x[UNSTABLE])), ("caught / made", rate),
            ("same tree as the original", lambda x: str(x["noop"])),
            ("repeats of another of its mutants", lambda x: str(x["duplicates"])),
            ("generation wall time", lambda x: f"{x['gen_s']:.1f} s"),
            ("judging wall time (each mutant twice)", lambda x: f"{x['judge_s']:.1f} s"),
            ("programs where a mutant is the known bug", lambda x: f"{x['exact_programs']} of {x['programs']}"),
            ("... expected at an equal mutant budget", lambda x: f"{x['exact_at_budget']:.1f}"),
            ("... which", lambda x: ", ".join(x["exact_in"]) or "none"),
            ("... or stands in for the deleted statement and fails the same tests",
             lambda x: f"{x['like_programs']} of {x['programs']}"),
            ("... expected at an equal mutant budget", lambda x: f"{x['like_at_budget']:.1f}"),
            ("... which", lambda x: ", ".join(x["like_in"]) or "none"),
            ("programs with a coupled mutant", lambda x: f"{x['coupled_programs']} of {x['bug_test_programs']}"),
            ("... expected at an equal mutant budget", lambda x: f"{x['coupled_at_budget']:.1f}"),
            ("programs with a mutant failing exactly the bug's tests",
             lambda x: f"{x['same_programs']} of {x['bug_test_programs']}"),
            ("coupled, only bugs that pass some test",
             lambda x: f"{x['partial_coupled']} of {x['partial_programs']}"),
            ("... expected at an equal mutant budget", lambda x: f"{x['partial_coupled_at_budget']:.1f}"),
            ("same failing tests, only bugs that pass some test",
             lambda x: f"{x['partial_same']} of {x['partial_programs']}"),
            ("bug-failing tests that some mutant also fails", lambda x: f"{x['covered']} of {x['bug_tests']}")):
        L.append(f"| {label} | " + " | ".join(fmt(t[n]) for n in TOOLS) + " |")
    L += ["", "## Per program", "",
          "bb is bugbait, mm is mutmut. s/t are survived/timeout. `bug` is lines changed / tests that fail on it / tests in all. `exact` "
          "counts mutants that are the known bug, `coupled` mutants that fail only tests the bug fails, `covered` how "
          "many of the bug's tests some mutant fails.", "",
          "| program | bug | made bb/mm | caught bb/mm | s/t bb | s/t mm | exact bb/mm | coupled bb/mm | covered bb/mm | "
          "gen s bb/mm | judge s bb/mm |", "|---|" + "---|" * 10]
    for r in used:
        b, m = (r["tools"][n] for n in TOOLS)
        pair = lambda k: "/".join("n/a" if x[k] is None else str(x[k]) for x in (b, m))
        tests = "?" if r["bug_tests"] is None else r["bug_tests"]
        L.append(f"| {r['program']} | {r['bug_lines']} / {tests} / {r['tests']} | {pair('made')} | {pair(CAUGHT)} | "
                 f"{b[SURVIVED]}/{b[TIMEOUT]} | {m[SURVIVED]}/{m[TIMEOUT]} | {pair('exact')} | {pair('coupled')} | "
                 f"{pair('covered')} | {b['gen_s']:.2f}/{m['gen_s']:.2f} | {b['judge_s']:.1f}/{m['judge_s']:.1f} |")
    L += ["", "## Excluded", "", "| program | why |", "|---|---|"]
    L += [f"| {r['program']} | {r['excluded']} |" for r in rows if r["excluded"]] or ["| none | |"]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- running for real

def programs_of(repo):
    """(programs with a test file, {name: why} for the files without one)."""
    tested = sorted(f[5:-3] for f in os.listdir(os.path.join(repo, TESTS))
                    if f.startswith("test_") and f.endswith(".py"))
    untested = {f[:-3]: "no unit tests" for f in sorted(os.listdir(os.path.join(repo, CORRECT)))
                if f.endswith(".py") and f[:-3] not in tested}
    return tested, untested


def read(path):
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


def write(path, text):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


class Runner:
    """The generators and the one test runner, on copies of the checkout made under the workdir."""

    def __init__(self, ctx, repo, test_timeout, run_timeout):
        self.ctx, self.repo, self.test_timeout, self.run_timeout = ctx, repo, test_timeout, run_timeout
        self.tmp = os.path.join(ctx.workdir, "tmp")
        self.python = os.path.join(ctx.workdir, "venv", "bin", "python")
        self.env = ctx.env()
        self.env.update(PYTHONPATH=HERE, PYTHONHASHSEED="0", QB_TEST_TIMEOUT=f"{test_timeout:g}")

    def copy(self, into):
        tree = os.path.join(into, "t")
        os.makedirs(tree)
        for name in COPIED:
            src = os.path.join(self.repo, name)
            if os.path.isdir(src):
                shutil.copytree(src, os.path.join(tree, name), ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy(src, tree)
        return tree

    def judge(self, program, source):
        with tempfile.TemporaryDirectory(dir=self.tmp) as d:
            tree = self.copy(d)
            write(os.path.join(tree, CORRECT, program + ".py"), source)
            report = os.path.join(d, "outcomes.json")
            cmd = [self.python, "-m", "pytest", "-q", "--tb=no", "-p", "no:cacheprovider", "-p", "quixbugs_outcomes",
                   "--correct", f"{TESTS}/test_{program}.py"]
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

    def bugbait(self, program, source):
        with tempfile.TemporaryDirectory(dir=self.tmp) as d:
            tree = self.copy(d)
            target, out = f"{CORRECT}/{program}.py", os.path.join(d, "batch.json")
            write(os.path.join(tree, target), source)
            r = bench.run([sys.executable, GENERATE, target, "--out", out], cwd=tree, env=self.env, timeout=120)
            if r.rc == 1 and not os.path.exists(out):
                return [], round(r.secs, 3)            # nothing to mutate
            if r.rc or r.timed_out:
                raise StepFailed("generator-crash", f"exit {r.rc}: {bench.tail(self.ctx.scrub(r.out), 200)}")
            made = [bench.apply_edit(source, e["line"], e["old"], e["new"]) for e in json.loads(read(out))]
            if None in made:
                raise StepFailed("generator-crash", "an entry of its batch does not apply")
            return made, round(r.secs, 3)

    def mutmut(self, program, source):
        with tempfile.TemporaryDirectory(dir=self.tmp) as d:
            tree = self.copy(d)
            target, out = f"{CORRECT}/{program}.py", os.path.join(d, "mutants.json")
            write(os.path.join(tree, target), source)
            write(os.path.join(tree, "pyproject.toml"), f'[tool.mutmut]\nsource_paths = ["{target}"]\n')
            r = bench.run([self.python, "-I", MUTMUT_DUMP, target, out], cwd=tree, env=self.env, timeout=120)
            if r.rc or r.timed_out:
                raise StepFailed("generator-crash", f"exit {r.rc}: {bench.tail(self.ctx.scrub(r.out), 200)}")
            return json.loads(read(out)), round(r.secs, 3)


def wait_for_load():
    while os.getloadavg()[0] > MAX_LOAD:
        print(f"quixbugs: load {os.getloadavg()[0]:.1f}, waiting", file=sys.stderr)
        time.sleep(30)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workdir", help="a new or empty directory for the clone, the venv and the copies")
    ap.add_argument("--out", help="where results.json and results.md go (default: the workdir)")
    ap.add_argument("--programs", help="comma-separated program names (default: all)")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--test-timeout", type=float, default=5, help="seconds for one test")
    ap.add_argument("--run-timeout", type=float, default=120, help="seconds for one whole test run")
    a = ap.parse_args(argv)
    if a.jobs < 1:
        ap.error("--jobs must be at least 1")
    workdir = os.path.abspath(a.workdir or tempfile.mkdtemp(prefix="bugbait-quixbugs-"))
    os.makedirs(workdir, exist_ok=True)
    if os.listdir(workdir):
        ap.error(f"--workdir {workdir} is not empty; give a new one")
    out = os.path.abspath(a.out or workdir)
    os.makedirs(out, exist_ok=True)
    ctx = bench.Ctx(workdir, out, a.jobs, tool_versions=TOOL_VERSIONS)
    t0 = time.monotonic()
    repo = os.path.join(workdir, PIN["id"])
    versions = {}
    try:
        sha = bench.step_clone(PIN, ctx, repo)
        bench.step_install(PIN, ctx, repo, versions)
    except StepFailed as e:
        print(f"quixbugs: {e}", file=sys.stderr)
        return 2
    tested, untested = programs_of(repo)
    if a.programs:
        wanted = a.programs.split(",")
        unknown = sorted(set(wanted) - set(tested))
        if unknown:
            ap.error("no tests for: " + ", ".join(unknown))
        tested, untested = sorted(wanted), {}
    runner = Runner(ctx, repo, a.test_timeout, a.run_timeout)
    rows = []
    for i, program in enumerate(tested):
        wait_for_load()
        order = TOOLS if i % 2 == 0 else TOOLS[::-1]        # neither tool is always judged first
        rows.append(compare_program(program, read(os.path.join(repo, CORRECT, program + ".py")),
                                    read(os.path.join(repo, BUGGY, program + ".py")),
                                    {n: getattr(runner, n) for n in order}, runner.judge, a.jobs))
        print(f"quixbugs: {i + 1}/{len(tested)} {program}: {rows[-1]['excluded'] or 'done'}", file=sys.stderr)
    rows += [{"program": p, "excluded": why, "tools": {}} for p, why in untested.items()]
    head = bench.run(["git", "-C", bench.ROOT, "rev-parse", "--short", "HEAD"], env=ctx.env()).out.strip()
    dirty = bench.run(["git", "-C", bench.ROOT, "status", "--porcelain", "--", "bin", "bugbait", "benchmark"],
                      env=ctx.env()).out.strip()
    env = {"bugbait commit": head + (" (uncommitted changes)" if dirty else ""), "QuixBugs commit": sha,
           "mutmut": versions.get("mutmut"), "pytest": versions.get("pytest"), "python": platform.python_version(),
           "cpus": os.cpu_count(), "workers": a.jobs, "time limit per test / per run":
           f"{a.test_timeout:g} s / {a.run_timeout:g} s", "load average at the end": f"{os.getloadavg()[0]:.1f}",
           "total run time": f"{time.monotonic() - t0:.0f} s"}
    results = {"schema": 1, "run": {"date": datetime.date.today().isoformat(), "environment": env}, "programs": rows}
    write(os.path.join(out, "results.json"), json.dumps(results, indent=1))
    write(os.path.join(out, "results.md"), render(results))
    print(render(results))
    print(f"quixbugs: wrote results.json and results.md in {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
