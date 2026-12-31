"""mutate --batch on a jest or vitest command: one coverage run per test file builds a line -> test files map, and each mutation then
runs only the test files whose coverage reaches its line; a line no test reached is NO-COVERAGE and is not run. Any other command
is unchanged. The runners here are fakes that print the same coverage-final.json (istanbul shape) the real ones write and read their
command line as the real ones do; the tests at the end run a real jest and a real vitest when there is one: on PATH, or in the
node_modules directory MUTATE_TEST_NODE_MODULES names. They skip otherwise; REQUIRE_JEST=1 and REQUIRE_VITEST=1 turn the skip into a failure."""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import git_scrub  # noqa: E402
git_scrub.scrub()

MUTATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "mutate")

SRC = "export function add(a, b) {\n  return a + b;\n}\nexport function sub(a, b) {\n  return a - b;\n}\nexport function mul(a, b) {\n  return a * b;\n}\n"
# a.test.js reaches add (line 2) and sub (line 5); b.test.js reaches add (line 2); nobody reaches mul (line 8)
REACH = {"a.test.js": {"covered": [2, 5], "all": [2, 5, 8]}, "b.test.js": {"covered": [2], "all": [2, 5, 8]}}

# Stands in for jest or vitest. With --coverage / --coverage.enabled it writes coverage-final.json for the one test file it was given,
# from reach.json; otherwise it "runs" the test files it was given: a file passes while the source still has its unmutated operator.
FAKE = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
name = os.path.basename(sys.argv[0])
here = os.getcwd()
with open(os.path.join(here, "calls.log"), "a") as fh:
    fh.write(name + " " + " ".join(args) + "\n")
with open(os.path.join(here, "envs.log"), "a") as fh:
    fh.write(os.environ.get("FOO", "") + "\n")
# What the real runners refuse (jest 30, vitest 5): an option they do not have, and for vitest a word right after --silent, which takes a value.
unknown = {"jest": {"--run"}, "vitest": {"--runInBand", "-i", "--ci", "--forceExit", "--verbose"}}[name]
if any(a in unknown for a in args) or (name == "vitest" and any(a == "--silent" and not b.startswith("-") for a, b in zip(args, args[1:]))):
    sys.exit(1)
# The command line as the real runner reads it. jest (yargs): --coverageReporters takes every word up to the next option, in the
# --opt=value form too, and the words after a bare -- are all test files. vitest (cac): the words after a bare -- are not test files.
words, taking = [], False
for i, a in enumerate(args):
    if a == "--":
        if name == "jest":
            words += args[i + 1:]
        break
    if a.startswith("-"):
        taking = name == "jest" and a.split("=", 1)[0] == "--coverageReporters"
    elif not taking:
        words.append(a)
files = [a for a in words if a.endswith(".test.js")]
cov = [a for a in args if a == "--coverage" or a == "--coverage.enabled"]
if cov:
    d = [a.split("=", 1)[1] for a in args if a.startswith("--coverageDirectory=") or a.startswith("--coverage.reportsDirectory=")][0]
    every = json.load(open(os.path.join(here, "reach.json")))
    src = os.path.join(here, "src.js")
    merged = {}          # no test file named: the whole suite runs, and a statement any file ran is run
    for f in files or sorted(every):
        reach = every[f]
        for a, b, h in reach.get("stmts") or [[ln, ln, 1 if ln in reach["covered"] else 0] for ln in reach["all"]]:
            merged[(a, b)] = merged.get((a, b), 0) or h
    stmts = [[a, b, h] for (a, b), h in merged.items()]
    smap = {str(i): {"start": {"line": a, "column": 0}, "end": {"line": b, "column": 9}} for i, (a, b, _) in enumerate(stmts)}
    hits = {str(i): h for i, (_, _, h) in enumerate(stmts)}
    os.makedirs(d, exist_ok=True)
    json.dump({src: {"path": src, "statementMap": smap, "s": hits}}, open(os.path.join(d, "coverage-final.json"), "w"))
    sys.exit(0)
text = open(os.path.join(here, "src.js")).read()
sys.exit(0 if ("a + b" in text and "a - b" in text and "a * b" in text) else 1)
'''


class JsCoverage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(os.path.join(self.repo, "node_modules", ".bin"))
        for rel, text in (("src.js", SRC), ("a.test.js", "//\n"), ("b.test.js", "//\n"), ("reach.json", json.dumps(REACH))):
            with open(os.path.join(self.repo, rel), "w") as fh:
                fh.write(text)
        for runner in ("jest", "vitest"):
            path = os.path.join(self.repo, "node_modules", ".bin", runner)
            with open(path, "w") as fh:
                fh.write(FAKE)
            os.chmod(path, 0o755)
        npx = os.path.join(self.repo, "node_modules", ".bin", "npx")
        with open(npx, "w") as fh:
            fh.write('#!/bin/sh\nexec "$@"\n')
        os.chmod(npx, 0o755)
        self.calls = os.path.join(self.repo, "calls.log")

    def lines(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as fh:
            return fh.read().splitlines()

    def mutate(self, entries, cmd, flags=()):
        spec = os.path.join(self.tmp.name, "batch.json")
        with open(spec, "w") as fh:
            json.dump(entries, fh)
        return subprocess.run([sys.executable, MUTATE, *flags, "--batch", spec, "--", *cmd], text=True, capture_output=True, timeout=60, cwd=self.repo,
                              env={**os.environ, "PATH": os.path.join(self.repo, "node_modules", ".bin") + os.pathsep + os.environ["PATH"]})

    def entry(self, old, new, line):
        return {"file": os.path.join(self.repo, "src.js"), "old": old, "new": new, "line": line}

    def ran_tests(self, runner):
        """The test files each non-coverage call of RUNNER was given, after the coverage runs."""
        out = []
        for ln in self.lines():
            parts = ln.split()
            if parts[0] == runner and "--coverage" not in parts and "--coverage.enabled" not in parts:
                out.append([p for p in parts if p.endswith(".test.js")])
        return out

    JEST = ["node_modules/.bin/jest", "--runInBand", "a.test.js", "b.test.js"]
    VITEST = ["node_modules/.bin/vitest", "run", "a.test.js", "b.test.js"]

    def test_jest_runs_only_the_test_files_that_reached_the_line(self):
        r = self.mutate([self.entry("a - b", "a + b", 5)], self.JEST)
        self.assertIn("1 caught, 0 survived, 0 not run", r.stdout)
        self.assertEqual(self.ran_tests("jest")[-1], ["a.test.js"])          # b.test.js never reached line 5

    def test_a_line_both_files_reached_runs_both(self):
        self.mutate([self.entry("a + b", "a - b", 2)], self.JEST)
        self.assertEqual(self.ran_tests("jest")[-1], ["a.test.js", "b.test.js"])

    def test_a_line_no_test_reached_is_no_coverage_and_is_not_run(self):
        r = self.mutate([self.entry("a * b", "a + b", 8)], self.JEST)
        self.assertRegex(r.stdout, r"1/1 NO-COVERAGE .*no test module executed line 8; not run")
        self.assertIn("0 caught, 1 survived, 0 not run", r.stdout)
        runs = self.ran_tests("jest")
        self.assertEqual(len(runs), 1)          # only the baseline ran: the mutation was never run

    def test_vitest_gets_the_same_selection(self):
        r = self.mutate([self.entry("a - b", "a + b", 5)], self.VITEST)
        self.assertIn("1 caught", r.stdout)
        self.assertEqual(self.ran_tests("vitest")[-1], ["a.test.js"])
        cov = [c for c in self.lines() if "--coverage.enabled" in c]
        self.assertEqual(len(cov), 2)             # one coverage run per test file
        self.assertTrue(all(c.startswith("vitest run ") for c in cov), cov)

    def test_one_coverage_run_per_test_file_for_jest(self):
        self.mutate([self.entry("a - b", "a + b", 5)], self.JEST)
        cov = [c for c in self.lines() if " --coverage " in c + " "]
        self.assertEqual(len(cov), 2)
        self.assertEqual(sorted(t for c in cov for t in c.split() if t.endswith(".test.js")), ["a.test.js", "b.test.js"])

    def test_the_coverage_run_names_its_test_file_where_no_option_can_take_it(self):
        """jest reads the words after --coverageReporters as more reporters, and vitest drops the words after a bare --: either way
        the run is the whole suite. So the test file comes before every coverage option, and no bare -- is used."""
        for runner, cmd in (("jest", self.JEST), ("vitest", self.VITEST)):
            open(self.calls, "w").close()
            self.mutate([self.entry("a - b", "a + b", 5)], cmd)
            cov = [c.split() for c in self.lines() if "--coverage" in c.split() or "--coverage.enabled" in c.split()]
            self.assertEqual(len(cov), 2, runner)
            for words in cov:
                first = min(i for i, w in enumerate(words) if w.startswith("--coverage"))
                files = [i for i, w in enumerate(words) if w.endswith(".test.js")]
                self.assertEqual(len(files), 1, words)
                self.assertLess(files[0], first, words)
                self.assertTrue(all(w.startswith("-") for w in words[first:]), words)
                self.assertNotIn("--", words)

    def test_the_users_own_flags_stay_before_the_test_file_in_the_coverage_run(self):
        self.mutate([self.entry("a - b", "a + b", 5)], ["npx", "jest", "--ci", "--runInBand", "a.test.js", "b.test.js"])
        cov = [c for c in self.lines() if " --coverage " in c + " "]
        self.assertEqual([c.split()[:4] for c in cov], [["jest", "--ci", "--runInBand", "a.test.js"], ["jest", "--ci", "--runInBand", "b.test.js"]])
        self.assertEqual(self.ran_tests("jest")[-1], ["a.test.js"])

    def test_vitest_gets_its_test_files_before_the_users_flags(self):
        """vitest's --silent takes a value, so `--silent a.test.js` is refused: the files go first, in the coverage runs and the selected run."""
        r = self.mutate([self.entry("a - b", "a + b", 5)], ["node_modules/.bin/vitest", "run", "a.test.js", "b.test.js", "--no-cache", "--silent"])
        self.assertNotIn("the coverage run of", r.stderr)
        self.assertIn("1 caught, 0 survived, 0 not run", r.stdout)
        cov = [c.split() for c in self.lines() if "--coverage.enabled" in c.split()]
        self.assertEqual([c[:5] for c in cov], [["vitest", "run", "a.test.js", "--no-cache", "--silent"], ["vitest", "run", "b.test.js", "--no-cache", "--silent"]])
        self.assertIn("vitest run a.test.js --no-cache --silent", self.lines())      # the selected run
        self.assertEqual(self.ran_tests("vitest")[-1], ["a.test.js"])

    def test_a_flag_the_runner_refuses_is_a_red_baseline_and_no_coverage_run(self):
        for cmd in (["node_modules/.bin/vitest", "run", "--ci", "a.test.js", "b.test.js"], ["node_modules/.bin/vitest", "run", "a.test.js", "--runInBand"],
                    ["node_modules/.bin/vitest", "-i", "a.test.js"], ["node_modules/.bin/vitest", "run", "--verbose", "a.test.js"],
                    ["node_modules/.bin/vitest", "run", "--forceExit", "a.test.js"], ["node_modules/.bin/jest", "--run", "a.test.js", "b.test.js"]):
            open(self.calls, "w").close()
            r = self.mutate([self.entry("a - b", "a + b", 5)], cmd)
            self.assertEqual(r.returncode, 2, cmd)
            self.assertIn("baseline red", r.stderr, cmd)
            self.assertEqual([c for c in self.lines() if "--coverage" in c], [], cmd)

    def test_a_bare_double_dash_in_the_command_runs_the_whole_command(self):
        for cmd in (["node_modules/.bin/jest", "--", "a.test.js", "b.test.js"], ["node_modules/.bin/vitest", "run", "a.test.js", "--", "b.test.js"],
                    ["npm", "test", "--", "a.test.js"], ["yarn", "jest", "a.test.js"]):
            open(self.calls, "w").close()
            self.mutate([self.entry("a - b", "a + b", 5)], cmd)
            self.assertEqual([c for c in self.lines() if "--coverage" in c], [], cmd)

    def test_no_coverage_map_turns_it_off(self):
        r = self.mutate([self.entry("a * b", "a + b", 8)], self.JEST, flags=("--no-coverage-map",))
        self.assertNotIn("NO-COVERAGE", r.stdout)
        self.assertEqual([c for c in self.lines() if "--coverage" in c], [])
        self.assertEqual(self.ran_tests("jest")[-1], ["a.test.js", "b.test.js"])

    def test_another_command_is_unchanged(self):
        r = self.mutate([self.entry("a - b", "a + b", 5)], ["sh", "-c", "node_modules/.bin/jest a.test.js b.test.js && true"])
        self.assertEqual([c for c in self.lines() if "--coverage" in c], [])
        self.assertIn("1 caught", r.stdout)

    def test_an_option_that_could_change_which_ran_tests_runs_the_whole_command(self):
        self.mutate([self.entry("a * b", "a + b", 8)], ["node_modules/.bin/jest", "-t", "adds", "a.test.js", "b.test.js"])
        self.assertEqual([c for c in self.lines() if "--coverage" in c], [])

    def test_a_failed_coverage_run_runs_the_whole_command_and_says_why(self):
        os.remove(os.path.join(self.repo, "reach.json"))
        with open(os.path.join(self.repo, "reach.json"), "w") as fh:
            fh.write("{}")           # the fake then dies with a KeyError in the coverage run
        r = self.mutate([self.entry("a - b", "a + b", 5)], self.JEST)
        self.assertIn("the coverage run of", r.stderr)
        self.assertIn("1 caught", r.stdout)
        self.assertEqual(self.ran_tests("jest")[-1], ["a.test.js", "b.test.js"])

    def test_a_mutated_file_the_coverage_never_saw_runs_the_whole_command(self):
        with open(os.path.join(self.repo, "other.js"), "w") as fh:
            fh.write("export const x = 1;\n")
        e = {"file": os.path.join(self.repo, "other.js"), "old": "1", "new": "2", "line": 1}
        r = self.mutate([e], self.JEST)
        self.assertNotIn("NO-COVERAGE", r.stdout)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("1 survived", r.stdout)
        self.assertEqual(self.ran_tests("jest")[-1], ["a.test.js", "b.test.js"])

    def test_a_python_file_with_a_jest_command_is_not_selected(self):
        with open(os.path.join(self.repo, "x.py"), "w") as fh:
            fh.write("x = 1\n")
        e = {"file": os.path.join(self.repo, "x.py"), "old": "1", "new": "2", "line": 1}
        r = self.mutate([e], self.JEST)
        self.assertNotIn("NO-COVERAGE", r.stdout)
        self.assertEqual([c for c in self.lines() if "--coverage" in c], [])     # no coverage run for a file the runner does not run

    def test_an_inner_statement_that_never_ran_is_not_covered_by_the_block_around_it(self):
        with open(os.path.join(self.repo, "reach.json"), "w") as fh:
            json.dump({n: {"covered": [], "all": [], "stmts": [[1, 3, 1], [2, 2, 0]]} for n in REACH}, fh)
        r = self.mutate([self.entry("a + b", "a - b", 2)], self.JEST)
        self.assertRegex(r.stdout, r"1/1 NO-COVERAGE .*no test module executed line 2; not run")
        self.assertEqual(len(self.ran_tests("jest")), 1)

    def test_an_inner_statement_that_ran_selects_its_test_file(self):
        with open(os.path.join(self.repo, "reach.json"), "w") as fh:
            json.dump({"a.test.js": {"covered": [], "all": [], "stmts": [[1, 3, 1], [2, 2, 1]]},
                       "b.test.js": {"covered": [], "all": [], "stmts": [[1, 3, 1], [2, 2, 0]]}}, fh)
        self.mutate([self.entry("a + b", "a - b", 2)], self.JEST)
        self.assertEqual(self.ran_tests("jest")[-1], ["a.test.js"])

    def test_a_hit_statements_first_line_is_run_even_when_a_smaller_unrun_statement_starts_on_it(self):
        with open(os.path.join(self.repo, "reach.json"), "w") as fh:
            json.dump({"a.test.js": {"covered": [], "all": [], "stmts": [[1, 2, 1], [1, 1, 0]]},
                       "b.test.js": {"covered": [], "all": [], "stmts": [[1, 2, 0], [1, 1, 0]]}}, fh)
        r = self.mutate([self.entry("add(a, b)", "add(b, a)", 1)], self.JEST)
        self.assertNotIn("NO-COVERAGE", r.stdout)
        self.assertEqual(self.ran_tests("jest")[-1], ["a.test.js"])

    def test_two_statements_on_one_line_count_as_run_when_either_ran(self):
        with open(os.path.join(self.repo, "reach.json"), "w") as fh:
            json.dump({n: {"covered": [], "all": [], "stmts": [[2, 2, 0], [2, 2, 1]]} for n in REACH}, fh)
        r = self.mutate([self.entry("a + b", "a - b", 2)], self.JEST)
        self.assertNotIn("NO-COVERAGE", r.stdout)

    def test_a_statement_that_spans_lines_covers_them_all_when_nothing_is_nested(self):
        with open(os.path.join(self.repo, "reach.json"), "w") as fh:
            json.dump({"a.test.js": {"covered": [], "all": [], "stmts": [[1, 3, 1]]}, "b.test.js": {"covered": [], "all": [], "stmts": [[1, 3, 0]]}}, fh)
        self.mutate([self.entry("a + b", "a - b", 2)], self.JEST)
        self.assertEqual(self.ran_tests("jest")[-1], ["a.test.js"])

    def test_vars_of_an_sh_command_reach_the_coverage_runs_and_the_selected_run(self):
        self.mutate([self.entry("a - b", "a + b", 5)], ["sh", "-c", "FOO=1 node_modules/.bin/jest a.test.js b.test.js"])
        with open(os.path.join(self.repo, "envs.log")) as fh:
            self.assertEqual(set(fh.read().split("\n")) - {""}, {"1"})
        self.assertEqual(self.ran_tests("jest")[-1], ["a.test.js"])
        self.assertEqual(len(self.ran_tests("jest")), 3)     # baseline, the selected run and its unchanged rerun

    def test_npx_vitest_without_run_is_selected_and_run_as_vitest_run(self):
        self.mutate([self.entry("a - b", "a + b", 5)], ["npx", "vitest", "a.test.js", "b.test.js"])
        self.assertEqual(self.ran_tests("vitest")[-1], ["a.test.js"])
        self.assertTrue(all(c.startswith("vitest run ") for c in self.lines() if "--coverage.enabled" in c))

    def test_another_vitest_subcommand_runs_the_whole_command(self):
        for sub in ("related", "watch", "list", "typecheck"):
            open(self.calls, "w").close()
            self.mutate([self.entry("a - b", "a + b", 5)], ["node_modules/.bin/vitest", sub, "a.test.js", "b.test.js"])
            self.assertEqual([c for c in self.lines() if "--coverage" in c], [], sub)


def _load(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_") + "_mod", os.path.join(os.path.dirname(MUTATE), name))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


class BelowTheTop(unittest.TestCase):
    """A command that first changes into a subfolder (`cd web && jest ...`, or a form mutate-job lifts a batch from web/ into) is
    narrowed as the same command run in web/ is. The repo of JsCoverage is web/, and mutate runs one folder above it."""
    lines, ran_tests = JsCoverage.lines, JsCoverage.ran_tests
    CMD = "node_modules/.bin/jest --runInBand a.test.js b.test.js"
    CAUGHT, UNCOVERED = ("a - b", "a + b", 5), ("a * b", "a + b", 8)

    def setUp(self):
        JsCoverage.setUp(self)
        self.top = os.path.join(self.tmp.name, "top")
        os.mkdir(self.top)
        os.rename(self.repo, os.path.join(self.top, "web"))
        self.repo = os.path.join(self.top, "web")
        self.calls = os.path.join(self.repo, "calls.log")
        self.job = _load("mutate-job")

    def batch(self, entries, cmd=None):
        spec = os.path.join(self.tmp.name, "batch.json")
        with open(spec, "w") as fh:
            json.dump(entries, fh)
        path = os.path.join(self.repo, "node_modules", ".bin") + os.pathsep + os.environ["PATH"]
        return subprocess.run([sys.executable, MUTATE, "--batch", spec, *(["--", *cmd] if cmd else [])], text=True, capture_output=True,
                              timeout=60, cwd=self.top, env={**os.environ, "PATH": path})

    def entries(self, **extra):
        return [{"file": "web/src.js", "old": old, "new": new, "line": line, **extra} for old, new, line in (self.CAUGHT, self.UNCOVERED)]

    def assert_narrowed(self, r):
        out = r.stdout + r.stderr
        self.assertRegex(r.stdout, r"(?m)^1/2 CAUGHT ", out)
        self.assertRegex(r.stdout, r"(?m)^2/2 NO-COVERAGE .*no test module executed line 8; not run", out)
        self.assertEqual(self.ran_tests("jest")[-2], ["a.test.js"], out)      # the selected run, then its unchanged rerun

    def test_an_entry_cmd_with_cd_is_narrowed(self):
        for cmd in ("cd web && " + self.CMD, "cd -- web && FOO=1 " + self.CMD, "cd './web' && " + self.CMD):
            with self.subTest(cmd=cmd):
                open(self.calls, "w").close()
                self.assert_narrowed(self.batch(self.entries(cmd=cmd)))

    def test_a_lifted_entry_cmd_is_narrowed(self):
        lifted = self.job.lift_batch([{**e, "file": "src.js"} for e in self.entries(cmd=self.CMD)], "web")
        self.assert_narrowed(self.batch(lifted))

    def test_the_lifted_shared_cmd_is_narrowed(self):
        for inner in (self.CMD.split(), ["sh", "-c", self.CMD]):
            with self.subTest(inner=inner):
                open(self.calls, "w").close()
                self.assert_narrowed(self.batch(self.entries(), ["sh", "-c", self.job.LIFTED_CMD, "web", *inner]))

    def test_an_entry_cmd_that_already_changed_folder_is_narrowed_once_lifted(self):
        os.rename(self.repo, os.path.join(self.top, "app"))
        os.mkdir(os.path.join(self.top, "web"))
        os.rename(os.path.join(self.top, "app"), os.path.join(self.top, "web", "app"))
        self.repo = os.path.join(self.top, "web", "app")
        self.calls = os.path.join(self.repo, "calls.log")
        lifted = self.job.lift_batch([{**e, "file": "app/src.js"} for e in self.entries(cmd="cd app && " + self.CMD)], "web")
        self.assert_narrowed(self.batch(lifted))

    def test_a_coverage_run_names_its_folder_in_pwd(self):
        jest = os.path.join(self.repo, "node_modules", ".bin", "jest")
        fake = os.path.join(self.tmp.name, "jest")      # the fake tells its runner from its file name
        os.rename(jest, fake)
        log = os.path.join(self.tmp.name, "pwd.log")
        with open(jest, "w") as fh:      # in Python: a shell would put a wrong PWD right by itself
            fh.write(f"#!{sys.executable}\nimport os, sys\nif '--coverage' in sys.argv:\n"
                     f"    open({log!r}, 'a').write(os.environ.get('PWD', '') + '\\n')\n"
                     f"os.execv({fake!r}, [{fake!r}, *sys.argv[1:]])\n")
        os.chmod(jest, 0o755)
        self.assert_narrowed(self.batch(self.entries(cmd="cd web && " + self.CMD)))
        with open(log) as fh:
            self.assertEqual({os.path.realpath(p) for p in fh.read().splitlines()}, {os.path.realpath(self.repo)})

    def test_anything_more_than_cd_and_one_command_runs_whole(self):
        for cmd in (f"cd web && {self.CMD} && true", f"cd web && {self.CMD}; true", f"cd web; {self.CMD}", f"cd web || exit 1 && {self.CMD}"):
            with self.subTest(cmd=cmd):
                open(self.calls, "w").close()
                r = self.batch(self.entries(cmd=cmd))
                self.assertNotIn("NO-COVERAGE", r.stdout, r.stdout + r.stderr)
                self.assertEqual([c for c in self.lines() if "--coverage" in c], [], r.stderr)


def _real(runner):
    """The real RUNNER's path: node_modules/.bin of the directory MUTATE_TEST_NODE_MODULES names, else PATH; None when there is none."""
    root = os.environ.get("MUTATE_TEST_NODE_MODULES")
    if root:
        path = os.path.join(os.path.abspath(root), ".bin", runner)
        if os.access(path, os.X_OK):
            return path
    return shutil.which(runner)


def _node_modules(path):
    """The node_modules directory the runner at PATH was installed into, or None."""
    for start in (os.path.abspath(path), os.path.realpath(path)):
        d = os.path.dirname(start)
        while d != os.path.dirname(d):
            if os.path.basename(d) == "node_modules":
                return d
            d = os.path.dirname(d)
    return None


def _load_mutate():
    loader = importlib.machinery.SourceFileLoader("mutate_js_cov_mod", MUTATE)
    spec = importlib.util.spec_from_loader("mutate_js_cov_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class RealRunner(unittest.TestCase):
    """Two test files, each reaching one function of src.js: the map of each must hold its own function's line and not the other's."""
    RUNNER = None

    def need(self, runner):
        path = _real(runner)
        if not path:
            if os.environ.get("REQUIRE_" + runner.upper()):
                self.fail(f"REQUIRE_{runner.upper()} is set and there is no {runner} on PATH or in MUTATE_TEST_NODE_MODULES")
            self.skipTest(f"no {runner} on PATH or in MUTATE_TEST_NODE_MODULES")
        return path

    def fixture(self, files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = os.path.realpath(tmp.name)
        for rel, text in files:
            with open(os.path.join(d, rel), "w") as fh:
                fh.write(text)
        subprocess.run(["git", "init", "-q", d], check=True)
        return d

    def maps(self, d, cmd):
        """{test file: the lines of src.js it ran} from mutate's own coverage runs of CMD in D."""
        mod = _load_mutate()
        self.addCleanup(lambda: [shutil.rmtree(p, True) for p in mod._private])
        back = os.getcwd()
        self.addCleanup(os.chdir, back)
        os.chdir(d)
        mod._timeout[0] = 60
        shape = mod._js_shape(cmd)
        self.assertIsNotNone(shape, cmd)
        cov = mod._js_coverage_map(shape, cmd)
        self.assertIsNotNone(cov, cmd)
        return cov["hit"][os.path.join(d, "src.js")]

    def check(self, hit):
        self.assertIn(2, hit["a.test.js"])              # add
        self.assertNotIn(5, hit["a.test.js"], hit)      # mul: only b.test.js calls it
        self.assertIn(5, hit["b.test.js"])
        self.assertNotIn(2, hit["b.test.js"], hit)
        self.assertNotEqual(hit["a.test.js"], hit["b.test.js"])


JEST_FILES = (("src.js", "function add(a, b) {\n  return a + b;\n}\nfunction mul(a, b) {\n  return a * b;\n}\nmodule.exports = { add, mul };\n"),
              ("a.test.js", "const { add } = require('./src');\ntest('adds', () => { expect(add(1, 2)).toBe(3); });\n"),
              ("b.test.js", "const { mul } = require('./src');\ntest('muls', () => { expect(mul(2, 3)).toBe(6); });\n"),
              ("package.json", "{\"jest\": {\"testEnvironment\": \"node\"}}\n"))
VITEST_FILES = (("src.js", "export function add(a, b) {\n  return a + b;\n}\nexport function mul(a, b) {\n  return a * b;\n}\n"),
                ("a.test.js", "import { test, expect } from 'vitest';\nimport { add } from './src.js';\ntest('adds', () => { expect(add(1, 2)).toBe(3); });\n"),
                ("b.test.js", "import { test, expect } from 'vitest';\nimport { mul } from './src.js';\ntest('muls', () => { expect(mul(2, 3)).toBe(6); });\n"),
                ("package.json", "{\"type\": \"module\"}\n"))


class RealJest(RealRunner):
    def test_each_test_files_map_holds_only_the_lines_it_ran(self):
        jest = self.need("jest")
        d = self.fixture(JEST_FILES)
        self.check(self.maps(d, [jest, "a.test.js", "b.test.js"]))
        self.check(self.maps(d, [jest, "--ci", "--runInBand", "a.test.js", "b.test.js"]))

    def test_the_real_jest_coverage_json_is_read(self):
        jest = self.need("jest")
        d = self.fixture(JEST_FILES)        # b.test.js is there and reaches line 5, but the command does not name it
        spec = os.path.join(d, "batch.json")
        with open(spec, "w") as fh:
            json.dump([{"file": os.path.join(d, "src.js"), "old": "a + b", "new": "a - b", "line": 2},
                       {"file": os.path.join(d, "src.js"), "old": "a * b", "new": "a + b", "line": 5}], fh)
        r = subprocess.run([sys.executable, MUTATE, "--batch", spec, "--", jest, "a.test.js"], text=True, capture_output=True,
                           timeout=300, cwd=d)
        self.assertIn("1/2 CAUGHT", r.stdout, r.stdout + r.stderr)
        self.assertIn("2/2 NO-COVERAGE", r.stdout, r.stdout + r.stderr)


class RealVitest(RealRunner):
    def need_vitest(self):
        vitest = self.need("vitest")
        root = _node_modules(vitest)
        if not root or not os.path.isdir(os.path.join(root, "@vitest", "coverage-v8")):
            if os.environ.get("REQUIRE_VITEST"):
                self.fail("REQUIRE_VITEST is set and @vitest/coverage-v8 is not installed beside vitest")
            self.skipTest("no @vitest/coverage-v8 beside vitest")
        return vitest, root

    def test_each_test_files_map_holds_only_the_lines_it_ran(self):
        vitest, root = self.need_vitest()
        d = self.fixture(VITEST_FILES)
        os.symlink(root, os.path.join(d, "node_modules"))       # the test files import vitest, and vitest loads its coverage provider from here
        self.check(self.maps(d, [vitest, "run", "a.test.js", "b.test.js"]))
        self.check(self.maps(d, [vitest, "a.test.js", "b.test.js"]))
        self.check(self.maps(d, [vitest, "run", "a.test.js", "b.test.js", "--silent", "--no-cache", "--run", "--passWithNoTests"]))

    def test_a_command_with_silent_is_selected_and_judged(self):
        vitest, root = self.need_vitest()
        d = self.fixture(VITEST_FILES)
        os.symlink(root, os.path.join(d, "node_modules"))
        spec = os.path.join(d, "batch.json")
        with open(spec, "w") as fh:
            json.dump([{"file": os.path.join(d, "src.js"), "old": "a + b", "new": "a - b", "line": 2},
                       {"file": os.path.join(d, "src.js"), "old": "a * b", "new": "a + b", "line": 5}], fh)
        r = subprocess.run([sys.executable, MUTATE, "--batch", spec, "--", vitest, "run", "a.test.js", "b.test.js", "--silent"], text=True,
                           capture_output=True, timeout=300, cwd=d)
        self.assertNotIn("the coverage run of", r.stderr)
        self.assertIn("2 caught, 0 survived, 0 not run", r.stdout, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
