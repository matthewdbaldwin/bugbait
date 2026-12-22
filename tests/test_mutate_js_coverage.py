"""mutate --batch on a jest or vitest command: one coverage run per test file builds a line -> test files map, and each mutation then
runs only the test files whose coverage reaches its line; a line no test reached is NO-COVERAGE and is not run. Any other command
is unchanged. The runners here are fakes that print the same coverage-final.json (istanbul shape) the real ones write; one test at the
end runs a real jest when there is one on PATH."""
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
files = [a for a in args if a.endswith(".test.js")]
cov = [a for a in args if a == "--coverage" or a == "--coverage.enabled"]
if cov:
    d = [a.split("=", 1)[1] for a in args if a.startswith("--coverageDirectory=") or a.startswith("--coverage.reportsDirectory=")][0]
    reach = json.load(open(os.path.join(here, "reach.json")))[files[0]]
    src = os.path.join(here, "src.js")
    stmts = reach.get("stmts") or [[ln, ln, 1 if ln in reach["covered"] else 0] for ln in reach["all"]]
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


@unittest.skipUnless(shutil.which("jest"), "no jest on PATH")
class RealJest(unittest.TestCase):
    def test_the_real_jest_coverage_json_is_read(self):
        with tempfile.TemporaryDirectory() as d:
            for rel, text in (("src.js", "function add(a, b) {\n  return a + b;\n}\nfunction mul(a, b) {\n  return a * b;\n}\nmodule.exports = { add, mul };\n"),
                              ("a.test.js", "const { add } = require('./src');\ntest('adds', () => { expect(add(1, 2)).toBe(3); });\n"),
                              ("package.json", "{\"jest\": {\"testEnvironment\": \"node\"}}\n")):
                with open(os.path.join(d, rel), "w") as fh:
                    fh.write(text)
            subprocess.run(["git", "init", "-q", d], check=True)
            spec = os.path.join(d, "batch.json")
            with open(spec, "w") as fh:
                json.dump([{"file": os.path.join(d, "src.js"), "old": "a + b", "new": "a - b", "line": 2},
                           {"file": os.path.join(d, "src.js"), "old": "a * b", "new": "a + b", "line": 5}], fh)
            r = subprocess.run([sys.executable, MUTATE, "--batch", spec, "--", shutil.which("jest"), "a.test.js"], text=True, capture_output=True,
                               timeout=300, cwd=d)
            self.assertIn("1/2 CAUGHT", r.stdout, r.stdout + r.stderr)
            self.assertIn("2/2 NO-COVERAGE", r.stdout, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
