"""bugbait/limits.py, in process: which test commands run a whole suite, and which batch shapes --limits refuses. And how bin/mutate
finds the module: from a checkout, through a symlink, under `python3 -I`, and what it says when the package is not there."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MUTATE = os.path.join(ROOT, "bin", "mutate")
sys.path.insert(0, ROOT)
from bugbait import limits  # noqa: E402


class FullSuite(unittest.TestCase):
    """full_suite(cmd): the decided shapes of a test command that runs a whole suite, named; else None."""

    def sh(self, text):
        return limits.full_suite(["sh", "-c", text])

    def test_full_suite_shapes_are_named(self):
        for text in ("python3 tests/run_all.py", "tests/run_all.py", "FOO=1 timeout 300 python3 -m unittest",
                     "python3 -m unittest discover -s tests", "env X=1 pytest -q", "sh -c 'npm test'",
                     "cd web && npx vitest run", "node_modules/.bin/jest --runInBand", "npm run test", "yarn test",
                     "pnpm test", "python -m pytest -k fast", "py.test", "bash -c 'timeout -s KILL 60 npm test'",
                     "npx jest", "vitest", "npm test --", "env -i PATH=/bin python3 -m unittest", "npm test 2>&1",
                     "pytest > out.log", "env -u HOME pytest", "python3 -u tests/run_all.py"):
            self.assertIsNotNone(self.sh(text), text)

    def test_scoped_commands_are_not_the_full_suite(self):
        for text in ("python3 tests/run_all.py --only test_mutate", "python3 -m unittest tests.test_mutate",
                     "pytest tests/a.py::test_x", "npm test -- src/a.test.js", "npx jest src/a.test.js", "vitest run src/a",
                     "PYTHONPATH=tests python3 -m unittest test_x", "pytest -k fast tests/a.py", "grep -q alpha code.txt",
                     "node_modules/.bin/jest --runInBand tests/x.test.js", "true", ""):
            self.assertIsNone(self.sh(text), text)

    def test_only_with_an_equals_sign_scopes_run_all(self):
        self.assertIsNone(self.sh("python3 tests/run_all.py --only=test_mutate"))

    def test_a_suite_under_nested_sh_c_layers_is_found(self):
        # the judge stopped after one sh -c layer, so a second layer hid the suite
        self.assertIsNotNone(self.sh("sh -c \"bash -c 'pytest'\""))
        self.assertIsNone(self.sh("sh -c \"bash -c 'pytest tests/a.py'\""))

    def test_an_argv_command_is_judged_as_its_joined_text(self):
        self.assertIsNotNone(limits.full_suite(["python3", "-m", "unittest"]))
        self.assertIsNone(limits.full_suite(["python3", "-m", "unittest", "tests.test_mutate"]))

    def test_python_options_that_take_a_value_are_skipped_with_it(self):
        # `-W error` stopped the option loop at `error`, so the command read as no suite
        for text in ("python3 -W error -m unittest", "python3 -X dev -m unittest", "python3 -Werror -m unittest",
                     "python3 -bW error -m unittest discover", "python3 -X dev tests/run_all.py", "python3 -um unittest",
                     "python3 --check-hash-based-pycs never -m pytest", "python3 -E -W ignore -X utf8 -m unittest"):
            self.assertIsNotNone(self.sh(text), text)
        for text in ("python3 -W error -m unittest tests.test_mutate", "python3 -X dev tests/run_all.py --only test_mutate",
                     "python3 -W error -c 'import unittest'", "python3 -uc 'print(1)'", "python3 -W error script.py",
                     "python3 -c pass tests/run_all.py", "python3 -c pass -m unittest", "python3 - tests/run_all.py < x.py"):
            self.assertIsNone(self.sh(text), text)

    def test_a_suite_inside_a_compound_command_is_found(self):
        # the part after `do` or `then` began with the keyword, not the test runner
        for text in ("for f in a; do pytest; done", "if true; then pytest; fi", "if false; then :; else npm test; fi",
                     "while true; do python3 -m unittest; done", "until false; do tests/run_all.py; done", "{ pytest; }",
                     "! pytest", "time pytest", "time -p python3 -m unittest", "if pytest; then :; fi",
                     "if false; then :; elif npm test; then :; fi", "f() { vitest; }", "while pytest; do :; done",
                     "until npm test; do :; done"):
            self.assertIsNotNone(self.sh(text), text)
        for text in ("for f in a; do pytest tests/a.py; done", "if true; then python3 -m unittest tests.test_a; fi",
                     "{ npm test -- a.test.js; }", "for pytest in a; do :; done"):
            self.assertIsNone(self.sh(text), text)

    def test_the_shape_is_named(self):
        self.assertEqual(self.sh("python3 tests/run_all.py"), "tests/run_all.py without --only")
        self.assertEqual(self.sh("python3 -m unittest discover"), "python -m unittest with no test names")
        self.assertEqual(self.sh("pytest -q"), "pytest with no test path")
        self.assertEqual(self.sh("npm test"), "npm test with no test file")
        self.assertEqual(self.sh("npx vitest run"), "vitest with no test file")


class LimitProblems(unittest.TestCase):
    """limit_problems(items, cmd): the first reason an entry is refused wins, and a missing OLD is left to the usual check."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = os.path.join(self.tmp.name, "code.txt")
        with open(self.f, "w") as fh:
            fh.write("".join(f"line{i:02d} = {i}\n" for i in range(1, 25)))

    def entry(self, old, **kw):
        return SimpleNamespace(**{"file": self.f, "old": old, "cmd": None, "line": None, **kw})

    def test_two_missing_olds_in_one_file_are_not_on_the_same_line(self):
        self.assertEqual(limits.limit_problems([self.entry("nope1"), self.entry("nope2")]), {})

    def test_a_third_entry_on_one_line_names_the_first(self):
        got = limits.limit_problems([self.entry("line01"), self.entry("= 1\n"), self.entry("01 =")])
        self.assertEqual(sorted(got), [2, 3])
        self.assertIn("on the same line as entry 1 (", got[3])

    def test_a_full_suite_command_does_not_replace_an_earlier_reason(self):
        items = [self.entry(f"line{i:02d}") for i in range(1, 20)] + [self.entry("= 1\n", cmd=["sh", "-c", "pytest"])]
        got = limits.limit_problems(items, ["sh", "-c", "pytest tests/a.py"])
        self.assertEqual(got[19], "--limits: more than 18 entries")
        self.assertEqual(got[20], "--limits: more than 18 entries")
        got = limits.limit_problems([self.entry("line01"), self.entry("= 1\n", cmd=["sh", "-c", "pytest"])])
        self.assertIn("on the same line as entry 1", got[2])

    def test_the_eighteenth_entry_is_taken_and_the_nineteenth_is_not(self):
        items = [self.entry(f"line{i:02d}") for i in range(1, 20)]
        self.assertEqual(limits.limit_problems(items[:18]), {})
        self.assertEqual(limits.limit_problems(items), {19: "--limits: more than 18 entries"})

    def test_a_line_given_by_the_entry_is_the_one_judged(self):
        got = limits.limit_problems([self.entry("line02"), self.entry("line", line=2)])      # "line" alone first occurs on line 1
        self.assertEqual(sorted(got), [2])

    def test_the_same_file_under_another_name_is_the_same_line(self):
        other = os.path.join(self.tmp.name, "link.txt")
        os.symlink(self.f, other)
        got = limits.limit_problems([self.entry("line01"), self.entry("= 1\n", file=other)])
        self.assertIn(f"on the same line as entry 1 ({self.f}:1)", got[2])

    def test_an_unreadable_file_is_left_to_the_usual_check(self):
        self.assertEqual(limits.limit_problems([self.entry("x", file=self.f + ".gone")]), {})


class FromMutate(unittest.TestCase):
    """bin/mutate --limits loads bugbait/limits.py from where it is: nothing else mutate does needs the package."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.code = os.path.join(self.dir, "code.txt")
        with open(self.code, "w") as fh:
            fh.write("alpha\n")
        self.spec = self.spec_with("pytest")

    def spec_with(self, cmd):
        path = os.path.join(self.dir, "b.json")
        with open(path, "w") as fh:
            json.dump([{"file": self.code, "old": "alpha", "new": "beta", "cmd": cmd}], fh)
        return path

    def mutate(self, path, *args):
        # -I, as mutbox runs it: neither the script's directory nor PYTHONPATH is on sys.path
        return subprocess.run([sys.executable, "-I", "-B", path, *args], capture_output=True, text=True, timeout=60, cwd=self.dir,
                              stdin=subprocess.DEVNULL)

    def assert_refused(self, path):
        r = self.mutate(path, "--check", self.spec, "--limits")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("runs the full suite (pytest with no test path)", r.stdout)

    def lone_copy(self):
        """bin/mutate by itself, with no bugbait/ beside it or above it."""
        path = os.path.join(self.dir, "x", "bin", "mutate")
        os.makedirs(os.path.dirname(path))
        shutil.copy(MUTATE, path)
        if self.python_finds_bugbait():
            self.skipTest("this interpreter already has a bugbait package installed")
        return path

    def python_finds_bugbait(self):
        r = subprocess.run([sys.executable, "-I", "-c", "import importlib.util as u; print(u.find_spec('bugbait') is not None)"],
                           capture_output=True, text=True, timeout=60, cwd=self.dir)
        return r.stdout.strip() == "True"

    def test_from_a_checkout(self):
        self.assert_refused(MUTATE)

    def test_through_a_symlink(self):
        link = os.path.join(self.dir, "mutate")
        os.symlink(MUTATE, link)
        self.assert_refused(link)

    def test_with_the_package_beside_it_as_on_a_worker(self):
        path = os.path.join(self.dir, "opt", "mutate")
        os.makedirs(os.path.dirname(path))
        shutil.copy(MUTATE, path)
        shutil.copytree(os.path.join(ROOT, "bugbait"), os.path.join(self.dir, "opt", "bugbait"))
        self.assert_refused(path)

    def test_a_batch_judges_the_command_after_the_dashes_for_an_entry_with_none_of_its_own(self):
        with open(self.spec, "w") as fh:
            json.dump([{"file": self.code, "old": "alpha", "new": "beta"}], fh)
        r = self.mutate(MUTATE, "--limits", "--batch", self.spec, "--", "pytest")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("entry 1: --limits: its test command runs the full suite", r.stderr)

    def test_without_the_package_limits_is_a_usage_error_and_nothing_runs(self):
        path = self.lone_copy()
        ran = os.path.join(self.dir, "ran")
        old = os.path.join(self.dir, "old.sarif")      # --report removes an earlier run's file; a refused run must not
        with open(old, "w") as fh:
            fh.write("an earlier report\n")
        for args in (("--check", self.spec, "--limits"), ("--limits", "--report", old, "--batch", self.spec, "--", "touch", ran)):
            r = self.mutate(path, *args)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("mutate: --limits needs the bugbait package", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
            self.assertEqual(r.stdout, "")
        self.assertFalse(os.path.exists(ran))
        with open(old) as fh:
            self.assertEqual(fh.read(), "an earlier report\n")

    def test_without_the_package_a_batch_without_limits_runs_as_before(self):
        path = self.lone_copy()
        r = self.mutate(path, "--batch", self.spec_with("grep -q alpha code.txt"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 caught, 0 survived, 0 not run", r.stdout)

    def test_the_copies_mutate_keeps_agree_with_the_ones_in_limits(self):
        # bin/mutate runs without the package, so it has its own _ASSIGN, _PYTHON and _first_line
        with open(MUTATE, encoding="utf-8") as fh:
            script = fh.read()
        with open(limits.__file__, encoding="utf-8") as fh:
            module = fh.read()
        for pattern in (r"^_ASSIGN = .*$", r"^_PYTHON = .*$", r"^def _first_line\(.*(?:\n    .*)+$"):
            want = re.findall(pattern, module, re.M)
            self.assertEqual(len(want), 1, pattern)
            self.assertEqual(re.findall(pattern, script, re.M), want, pattern)


if __name__ == "__main__":
    unittest.main()
