"""Tests for benchmark/bench.py: the verdict-agreement arithmetic, the parsers that turn mutmut, StrykerJS and bugbait
output into one vocabulary, and every row of the failure table in docs/benchmark.md.

Nothing here touches the network or installs a tool. The happy path runs on the canned fixtures in benchmark/fixtures
(a dry run: a tiny repo, the generator's output written down), and the failure rows run against throw-away git repos
made in a temp directory, with a stand-in for the generator or for bugbait where that row needs one."""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "benchmark", "bench.py")
FIXTURES = os.path.join(ROOT, "benchmark", "fixtures")
spec = importlib.util.spec_from_file_location("bench", BENCH)
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


class Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def ctx(self, **kw):
        kw.setdefault("jobs", 2)
        return bench.Ctx(os.path.join(self.dir, "work"), os.path.join(self.dir, "out"), **kw)

    def fixtures(self):
        dest = os.path.join(self.dir, "fixtures")
        shutil.copytree(FIXTURES, dest)
        return dest

    def pin(self, which):
        with open(os.path.join(FIXTURES, "pins.json"), encoding="utf-8") as fh:
            return next(r for r in json.load(fh)["repos"] if r["id"] == which)

    def script(self, name, body):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def git_repo(self):
        """A real local repo (so a clone needs no network); returns (path, its commit)."""
        path = os.path.join(self.dir, "origin")
        os.mkdir(path)
        with open(os.path.join(path, "a.py"), "w", encoding="utf-8") as fh:
            fh.write("X = 1\n")
        ident = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", "init", "-q", path], check=True)
        subprocess.run(["git", "-C", path, "add", "a.py"], check=True)
        subprocess.run(ident + ["-C", path, "commit", "-qm", "init"], check=True)
        sha = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        return path, sha

    def real_pin(self, **extra):
        path, sha = self.git_repo()
        pin = {"id": "r", "language": "python", "generator": "mutmut", "mutate": ["a.py"], "url": path, "sha": sha,
               "test_cmd": ["python3", "-c", "pass"], "install": [], "requires": ["git"]}
        pin.update(extra)
        return pin


# ---------------------------------------------------------------- the arithmetic

class Agreement(unittest.TestCase):
    C, S = bench.CAUGHT, bench.SURVIVED

    def test_counts_agree_and_both_ways_of_disagreeing(self):
        a = bench.agreement([(self.C, self.C), (self.C, self.C), (self.S, self.S), (self.C, self.S), (self.S, self.C),
                             (self.S, self.C)])
        self.assertEqual((a["pairs"], a["scored"], a["agree"]), (6, 6, 3))
        self.assertEqual(a["agreement"], 0.5)
        self.assertEqual((a["a_caught_b_survived"], a["a_survived_b_caught"]), (1, 2))
        self.assertEqual(a["excluded"], {})

    def test_every_unscored_pair_is_counted_by_class_and_never_dropped(self):
        pairs = [(self.C, self.C), (bench.TIMEOUT, self.C), (self.S, bench.TIMEOUT), (bench.NO_VERDICT, self.S),
                 (bench.NOT_EXPRESSIBLE, self.C), (self.C, bench.UNSTABLE), (self.C, None), (None, self.C)]
        a = bench.agreement(pairs)
        self.assertEqual(a["scored"], 1)
        self.assertEqual(a["pairs"], 8)
        self.assertEqual(a["excluded"], {"missing": 2, "no_verdict": 1, "not_expressible": 1, "timeout": 2, "unstable": 1})
        self.assertEqual(sum(a["excluded"].values()) + a["scored"], a["pairs"])

    def test_nothing_to_score_gives_no_number(self):
        a = bench.agreement([(bench.TIMEOUT, self.C)])
        self.assertIsNone(a["agreement"])
        self.assertIsNone(a["ci95"])
        self.assertIsNone(a["kappa"])
        self.assertIsNone(bench.agreement([])["agreement"])

    def test_kappa_is_one_for_identical_and_zero_for_independent(self):
        same = bench.agreement([(self.C, self.C), (self.S, self.S)] * 5)
        self.assertAlmostEqual(same["kappa"], 1.0)
        chance = bench.agreement([(self.C, self.C), (self.C, self.S), (self.S, self.C), (self.S, self.S)] * 5)
        self.assertAlmostEqual(chance["kappa"], 0.0)

    def test_kappa_is_undefined_when_both_sides_only_ever_say_one_thing(self):
        self.assertIsNone(bench.agreement([(self.C, self.C)] * 4)["kappa"])

    def test_wilson_interval_known_values(self):
        lo, hi = bench.wilson(10, 10)
        self.assertAlmostEqual(lo, 0.7225, places=3)
        self.assertAlmostEqual(hi, 1.0, places=6)
        lo, hi = bench.wilson(0, 10)
        self.assertAlmostEqual(lo, 0.0, places=6)
        self.assertAlmostEqual(hi, 0.2775, places=3)
        self.assertIsNone(bench.wilson(0, 0))


# ---------------------------------------------------------------- the vocabulary

class Verdicts(unittest.TestCase):
    def test_mutmut(self):
        want = {"killed": "caught", "caught by type check": "caught", "survived": "survived", "no tests": "survived",
                "timeout": "timeout", "suspicious": "no_verdict", "skipped": "no_verdict", "segfault": "no_verdict",
                "not checked": "no_verdict", "check was interrupted by user": "no_verdict"}
        for raw, v in want.items():
            self.assertEqual(bench.mutmut_verdict(raw), v, raw)

    def test_stryker(self):
        want = {"Killed": "caught", "Survived": "survived", "NoCoverage": "survived", "Timeout": "timeout",
                "CompileError": "no_verdict", "RuntimeError": "no_verdict", "Ignored": "no_verdict", "": "no_verdict"}
        for raw, v in want.items():
            self.assertEqual(bench.stryker_verdict(raw), v, raw)

    def test_bugbait_lines(self):
        out = bench.parse_bugbait_output("\n".join([
            "mutate: --shards 2 lowered to 1 (free cores: 1)",
            "1/8 CAUGHT [m0001] a.py: 'x' -> 'y' (exit 1)",
            "2/8 SURVIVED [m0002] a.py: 'x' -> 'z'",
            "3/8 NO-COVERAGE [m0003] a.py: 'x' -> 'w' (no test module executed line 3; not run)",
            "4/8 CAUGHT [m0004] a.py:1: 'x' -> 'v' (exit 124)",
            "5/8 UNRESOLVED [m0005] a.py:1: 'x' -> 'u' (exit 124; the timeout repeated alone)",
            "6/8 FLAKY [m0006 label] a.py: 'x' -> 't'",
            "7/8 NOT-RUN [m0007] a.py: 'zzz' -> 'x' ('zzz' is not in a.py)",
            "1 caught, 1 survived, 1 not run"]))
        self.assertEqual({k: v[0] for k, v in out.items()},
                         {"m0001": "caught", "m0002": "survived", "m0003": "survived", "m0004": "timeout",
                          "m0005": "timeout", "m0006": "no_verdict", "m0007": "no_verdict"})

    def test_mutmut_results_listing_ignores_warnings(self):
        text = ("/x/configuration.py:189: UserWarning: The config paths_to_mutate is deprecated.\n"
                "  warnings.warn(\"x\")\n    pkg.mod.x_f__mutmut_1: killed\n    pkg.mod.xǁCǁm__mutmut_12: no tests\n")
        self.assertEqual(bench.parse_mutmut_results(text),
                         [("pkg.mod.x_f__mutmut_1", "killed"), ("pkg.mod.xǁCǁm__mutmut_12", "no tests")])


# ---------------------------------------------------------------- turning a mutant into an edit

SRC = "def f(a, b):\n    if a >= 10:\n        return a + b\n    return a + b\n\n\ndef g(a, b):\n    return a + b\n"


class Edits(unittest.TestCase):
    def test_apply_edit_needs_exactly_one_start_on_the_line(self):
        self.assertEqual(bench.apply_edit("x = 1\ny = x + x\n", 2, "x + x", "x"), "x = 1\ny = x\n")
        self.assertIsNone(bench.apply_edit("y = x + x\n", 1, "x", "z"))        # two starts on the line
        self.assertIsNone(bench.apply_edit("x = 1\n", 2, "x", "z"))             # not on that line
        self.assertIsNone(bench.apply_edit("x = 1\n", 1, "", "z"))              # nothing to find

    def test_make_edit_widens_until_unique_and_round_trips(self):
        src = "function c(n, max) { return n > max ? max : n; }\n"
        s = src.index("? max") + 2                     # the second `max`, three on the line
        line, old, new = bench.make_edit(src, s, s + 3, "n")
        self.assertEqual(line, 1)
        self.assertEqual(bench.starts_on_line(src, old, 1), 1)
        self.assertEqual(bench.apply_edit(src, line, old, new), src[:s] + "n" + src[s + 3:])

    def test_make_edit_multi_line_old(self):
        src = "a = 1\nif x {\n  y();\n}\nb = 2\n"
        s = src.index("{")
        e = src.index("}") + 1
        line, old, new = bench.make_edit(src, s, e, "{}")
        self.assertEqual(line, 2)
        self.assertEqual(bench.apply_edit(src, line, old, new), "a = 1\nif x {}\nb = 2\n")

    def test_parse_diff(self):
        file, hunks = bench.parse_diff("--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n ctx\n-old\n+new\n")
        self.assertEqual(file, "a/x.py")
        self.assertEqual(hunks, [[(" ", "ctx"), ("-", "old"), ("+", "new")]])

    def test_locate_single_line_change(self):
        diff = "--- m.py\n+++ m.py\n@@ -1,3 +1,3 @@\n def g(a, b):\n-    return a + b\n+    return a - b"
        edit, why = bench.locate_mutmut(diff, SRC, "m.x_g__mutmut_1")
        self.assertIsNone(why)
        line, old, new = edit
        self.assertEqual(bench.apply_edit(SRC, line, old, new), SRC[:-len("    return a + b\n")] + "    return a - b\n")

    def test_the_same_lines_in_two_functions_are_told_apart_by_the_function(self):
        diff = "--- m.py\n+++ m.py\n@@ -1,2 +1,2 @@\n-    return a + b\n+    return a * b"
        edit, why = bench.locate_mutmut(diff, "def f(a, b):\n    return a + b\n\n\ndef g(a, b):\n    return a + b\n",
                                        "m.x_g__mutmut_2")
        self.assertIsNone(why)
        self.assertEqual(edit[0], 6)
        _, why = bench.locate_mutmut(diff, "def f(a, b):\n    return a + b\n\n\ndef g(a, b):\n    return a + b\n",
                                     "m.x_nosuch__mutmut_2")
        self.assertEqual(why, "location is ambiguous")

    def test_method_inside_a_class_keeps_its_indent(self):
        src = "class C:\n    def m(self, a):\n        return a + 1\n"
        diff = "--- m.py\n+++ m.py\n@@ -1,2 +1,2 @@\n def m(self, a):\n-    return a + 1\n+    return a + 2"
        edit, why = bench.locate_mutmut(diff, src, "m.xǁCǁm__mutmut_1")
        self.assertIsNone(why)
        self.assertEqual(bench.apply_edit(src, *edit), "class C:\n    def m(self, a):\n        return a + 2\n")

    def test_what_cannot_be_an_edit_says_why(self):
        ins = "--- m.py\n+++ m.py\n@@ -1,2 +1,3 @@\n def g(a, b):\n+    a = 1\n     return a + b"
        self.assertEqual(bench.locate_mutmut(ins, SRC, "m.x_g__mutmut_1")[1], "pure insertion: nothing to replace")
        gone = "--- m.py\n+++ m.py\n@@ -1,2 +1,2 @@\n def g(a, b):\n-    return nothing\n+    return 1"
        self.assertEqual(bench.locate_mutmut(gone, SRC, "m.x_g__mutmut_1")[1], "diff does not match the file")
        two = "--- m.py\n@@ -1 +1 @@\n-a\n+b\n@@ -9 +9 @@\n-c\n+d"
        self.assertEqual(bench.locate_mutmut(two, SRC, "m.x_g__mutmut_1")[1], "diff has 2 hunks")

    def test_a_diff_that_changes_two_separate_places_is_refused(self):
        src = "def g(a, b):\n    x = a\n    y = b\n    z = a\n"
        for body in (" def g(a, b):\n-    x = a\n+    x = b\n     y = b\n-    z = a\n+    z = b",
                     " def g(a, b):\n-    x = a\n     y = b\n+    w = a",
                     " def g(a, b):\n+    x = b\n-    x = a"):
            got = bench.locate_mutmut("--- m.py\n+++ m.py\n@@ -1,4 +1,4 @@\n" + body, src, "m.x_g__mutmut_1")
            self.assertEqual(got, (None, "diff changes two separate places"), body)

    def test_mutants_from_mutmut_marks_unreadable_and_absolute_files(self):
        def reader(rel):
            raise FileNotFoundError(2, "No such file or directory")
        dump = [{"name": "m.x_g__mutmut_1", "status": "killed", "diff": "--- m.py\n@@ -1 +1 @@\n-a\n+b"},
                {"name": "m.x_g__mutmut_2", "status": "killed", "diff": "--- /abs/m.py\n@@ -1 +1 @@\n-a\n+b"},
                {"name": "m.x_g__mutmut_3", "status": "killed", "diff": ""}]
        got = bench.mutants_from_mutmut(dump, reader)
        self.assertEqual([m["not_expressible"] for m in got],
                         ["cannot read m.py: No such file or directory", "diff names no file", "diff names no file"])
        self.assertTrue(all(m["generator"] == "caught" for m in got))


class StrykerReport(unittest.TestCase):
    SRC = "const a = x + 1;\nconst b = y > 2 ? y : 0;\n"

    def report(self, **mutant):
        m = {"id": "1", "replacement": "x - 1", "status": "Killed",
             "location": {"start": {"line": 1, "column": 11}, "end": {"line": 1, "column": 16}}}
        m.update(mutant)
        return {"files": {"f.js": {"source": self.SRC, "mutants": [m]}}}

    def test_columns_are_one_based_and_the_edit_round_trips(self):
        (m,) = bench.mutants_from_stryker(self.report(), lambda rel: self.SRC)
        self.assertIsNone(m["not_expressible"])
        self.assertEqual(m["generator"], "caught")
        self.assertEqual(bench.apply_edit(self.SRC, m["line"], m["old"], m["new"]), self.SRC.replace("x + 1", "x - 1"))

    def test_columns_count_utf16_units_as_strykerjs_does(self):
        src = 'const s = "\U0001F600\U0001F600"; const t = 1 + 2;\n'
        rep = {"files": {"a.js": {"source": src, "mutants": [
            {"id": "0", "status": "Killed", "replacement": "1 - 2",
             "location": {"start": {"line": 1, "column": 29}, "end": {"line": 1, "column": 34}}},
            {"id": "1", "status": "Killed", "replacement": "x",
             "location": {"start": {"line": 1, "column": 13}, "end": {"line": 1, "column": 15}}}]}}}
        first, split = bench.mutants_from_stryker(rep, lambda rel: src)
        self.assertIsNone(first["not_expressible"])
        self.assertEqual(bench.apply_edit(src, first["line"], first["old"], first["new"]), src.replace("1 + 2", "1 - 2"))
        self.assertEqual(split["not_expressible"], "location or replacement unusable")   # half a surrogate pair

    def test_second_line_and_widening(self):
        col = self.SRC.split("\n")[1].index("? y") + 3                                     # 1-based column of the last y
        loc = {"start": {"line": 2, "column": col}, "end": {"line": 2, "column": col + 1}}
        (m,) = bench.mutants_from_stryker(self.report(replacement="1", location=loc), lambda rel: self.SRC)
        self.assertIsNone(m["not_expressible"])
        self.assertEqual(bench.apply_edit(self.SRC, m["line"], m["old"], m["new"]),
                         self.SRC.replace("? y :", "? 1 :"))

    def test_what_cannot_be_an_edit(self):
        cases = [
            (self.report(), lambda rel: self.SRC + "// changed\n", "report source differs from the checked-out file"),
            (self.report(replacement="x + 1"), lambda rel: self.SRC, "location or replacement unusable"),
            (self.report(location={"start": {"line": 9, "column": 1}, "end": {"line": 9, "column": 2}}),
             lambda rel: self.SRC, "location outside the file"),
        ]
        for rep, reader, why in cases:
            (m,) = bench.mutants_from_stryker(rep, reader)
            self.assertEqual(m["not_expressible"], why)
            self.assertIsNone(m["old"])

    def test_unreadable_file_is_not_expressible_not_a_crash(self):
        def reader(rel):
            raise FileNotFoundError(2, "gone")
        (m,) = bench.mutants_from_stryker(self.report(), reader)
        self.assertEqual(m["not_expressible"], "report source differs from the checked-out file")


class Sampling(unittest.TestCase):
    def test_same_seed_same_sample_and_only_expressible_ones(self):
        ms = [{"id": f"m{i:04d}", "not_expressible": None if i % 3 else "x"} for i in range(1, 60)]
        a = bench.sample_ids(ms, 10, 7)
        self.assertEqual(a, bench.sample_ids(ms, 10, 7))
        self.assertNotEqual(a, bench.sample_ids(ms, 10, 8))
        self.assertEqual(len(a), 10)
        self.assertTrue(all(int(i[1:]) % 3 for i in a))
        self.assertEqual(len(bench.sample_ids(ms, 1000, 1)), sum(1 for m in ms if m["not_expressible"] is None))


# ---------------------------------------------------------------- the whole run, on fixtures

class DryRun(Temp):
    @classmethod
    def setUpClass(cls):
        cls.tmp0 = tempfile.TemporaryDirectory()
        work = os.path.join(cls.tmp0.name, "work")
        cls.out = os.path.join(cls.tmp0.name, "out")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            cls.rc = bench.main(["--pins", os.path.join(FIXTURES, "pins.json"), "--dry-run", FIXTURES, "--workdir", work,
                             "--out", cls.out, "--jobs", "2"])
        with open(os.path.join(cls.out, "results.json"), encoding="utf-8") as fh:
            cls.results = json.load(fh)
        with open(os.path.join(cls.out, "results.md"), encoding="utf-8") as fh:
            cls.md = fh.read()

    @classmethod
    def tearDownClass(cls):
        cls.tmp0.cleanup()

    def repo(self, i):
        return next(r for r in self.results["repos"] if r["id"] == i)

    def test_ran_clean_and_is_labelled_a_dry_run_with_no_timings(self):
        self.assertEqual(self.rc, 0)
        self.assertTrue(self.results["run"]["dry_run"])
        self.assertIn("Dry run on canned fixtures", self.md)
        for r in self.results["repos"]:
            self.assertIsNone(r["generator"]["wall_s"])
            self.assertIsNone(r["bugbait"]["wall_s"])

    def test_python_fixture_numbers(self):
        r = self.repo("tiny-py")
        self.assertEqual((r["generator"]["mutants"], r["expressible"]), (11, 9))
        self.assertEqual(r["not_expressible"], {"diff does not match the file": 1, "pure insertion: nothing to replace": 1})
        a = r["agreement"]
        # mutmut said "killed" for x > hi -> x >= hi, which really survives: the one disagreement with the truth
        self.assertEqual((a["generator_vs_truth"]["scored"], a["generator_vs_truth"]["agree"]), (7, 6))
        self.assertEqual(a["generator_vs_truth"]["a_caught_b_survived"], 1)
        self.assertEqual(a["generator_vs_truth"]["excluded"], {"no_verdict": 1, "timeout": 1})
        self.assertEqual((a["bugbait_vs_truth"]["scored"], a["bugbait_vs_truth"]["agree"]), (9, 9))
        self.assertEqual(a["bugbait_vs_generator"]["excluded"], {"no_verdict": 1, "not_expressible": 2, "timeout": 1})

    def test_js_fixture_numbers(self):
        r = self.repo("tiny-js")
        self.assertEqual((r["generator"]["mutants"], r["expressible"]), (10, 9))
        a = r["agreement"]
        self.assertEqual((a["bugbait_vs_truth"]["scored"], a["bugbait_vs_truth"]["agree"]), (9, 9))
        self.assertEqual(a["generator_vs_truth"]["a_survived_b_caught"], 3)

    def test_the_equivalent_looking_survivor_is_a_survivor_not_an_equivalent_label(self):
        m = next(x for x in self.repo("tiny-py")["mutants"] if x["native"].endswith("x_clamp__mutmut_4"))
        self.assertEqual((m["generator"], m["bugbait"], m["truth"]), ("survived", "survived", "survived"))

    def test_every_mutant_keeps_both_its_own_verdict_and_the_truth_where_sampled(self):
        for r in self.results["repos"]:
            for m in r["mutants"]:
                self.assertIn("generator", m)
                if m["not_expressible"] is None:
                    self.assertIn(m["truth"], ("caught", "survived"))
                else:
                    self.assertEqual(m["bugbait"], "not_expressible")
                    self.assertIsNone(m["truth"])

    def test_markdown_carries_the_tables(self):
        for want in ("## Wall time and verdicts", "## Agreement with re-verified ground truth", "## Steps",
                     "## Mutants bugbait could not take", "tiny-py | mutmut vs truth", "tiny-js | bugbait vs truth"):
            self.assertIn(want, self.md)

    def test_the_same_seed_gives_the_same_results(self):
        again = self.repo("tiny-py")
        with tempfile.TemporaryDirectory() as d:
            res = bench.run_repo(self.pin("tiny-py"), bench.Ctx(os.path.join(d, "w"), d, jobs=2, dry_run=FIXTURES))
        self.assertEqual([m["truth"] for m in res["mutants"]], [m["truth"] for m in again["mutants"]])


# ---------------------------------------------------------------- the failure table, one row per test

class FailureTable(Temp):
    def run_pin(self, pin, **kw):
        return bench.run_repo(pin, self.ctx(**kw))

    def step(self, res, name):
        return next(s for s in res["steps"] if s["step"] == name)

    def assertAllCellsFailed(self, res, step, contains=""):
        self.assertEqual(self.step(res, step)["status"], "failed")
        for c in ("generator", "bugbait", "ground_truth"):
            self.assertEqual(res[c]["status"], "failed", c)
            self.assertIn(step, res[c]["detail"])
            self.assertIn(contains, res[c]["detail"])
        for a in res["agreement"].values():
            self.assertEqual(a["status"], "failed")
        md = bench.render_markdown({"run": {"date": "d", "dry_run": False, "environment": {}, "total_seconds": 0},
                                    "repos": [res]})
        row = next(ln for ln in md.splitlines() if ln.startswith(f"| {res['id']} | {res['generator_tool']} |"))
        self.assertIn("FAILED", row)
        self.assertFalse(any(ch.isdigit() for ch in row.split("FAILED", 1)[0].replace(res["id"], "").replace("-", "")),
                         row)    # no number stands where the failure is

    def test_row_tool_missing(self):
        with unittest.mock.patch.object(bench.shutil, "which", return_value=None):
            res = self.run_pin(self.pin("tiny-py"), dry_run=FIXTURES)
        self.assertAllCellsFailed(res, "tool-missing", "not on PATH: git, python3")

    def test_row_clone_failed_local_path_that_is_not_a_repo(self):
        res = self.run_pin(self.real_pin(url=os.path.join(self.dir, "no-such-repo")))
        self.assertAllCellsFailed(res, "clone-failed", "does not exist")      # git's own message, not a later step's

    def test_row_clone_failed_no_fixture_in_a_dry_run(self):
        os.makedirs(os.path.join(self.dir, "empty"))
        res = self.run_pin(self.pin("tiny-py"), dry_run=os.path.join(self.dir, "empty"))
        self.assertAllCellsFailed(res, "clone-failed", "no fixture repo")

    def test_row_clone_failed_when_a_fixture_repo_cannot_be_committed(self):
        os.makedirs(os.path.join(self.dir, "bare", "tiny-py", "repo"))       # nothing in it, so the commit fails
        res = self.run_pin(self.pin("tiny-py"), dry_run=os.path.join(self.dir, "bare"))
        self.assertAllCellsFailed(res, "clone-failed", "nothing to commit")

    def test_row_no_network_is_told_from_a_bad_url_by_the_message(self):
        for text in ("fatal: unable to access 'https://x/': Could not resolve host: x",
                     "fatal: unable to access 'https://x/': Failed to connect: Network is unreachable",
                     "ssh: connect to host x port 22: Connection timed out"):
            self.assertEqual(bench.classify_clone_failure(text), "no-network", text)
        self.assertEqual(bench.classify_clone_failure("fatal: repository '/x' does not exist"), "clone-failed")

    def test_row_no_network_when_the_clone_times_out(self):
        pin = self.real_pin()
        with unittest.mock.patch.object(bench, "run", return_value=bench.Result(-15, "", 1.0, timed_out=True)):
            res = self.run_pin(pin)
        self.assertAllCellsFailed(res, "no-network", "timed out")

    def test_row_sha_mismatch(self):
        res = self.run_pin(self.real_pin(sha="0" * 40))
        self.assertAllCellsFailed(res, "sha-mismatch", "000000000000")

    def test_row_sha_mismatch_when_the_checkout_lands_on_another_commit(self):
        path, _ = self.git_repo()
        ident = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", path]
        subprocess.run(ident + ["tag", "-a", "v1", "-m", "v1"], check=True)
        tag = subprocess.run(ident + ["rev-parse", "v1"], capture_output=True, text=True, check=True).stdout.strip()
        pin = {"id": "r", "language": "python", "generator": "mutmut", "mutate": ["a.py"], "url": path, "sha": tag,
               "test_cmd": ["python3", "-c", "pass"], "install": [], "requires": ["git"]}
        self.assertAllCellsFailed(self.run_pin(pin), "sha-mismatch", tag[:12])     # git checks a tag object out happily

    def test_row_empty_mutant_set_when_no_mutant_can_be_written_as_an_edit(self):
        with self.assertRaises(bench.StepFailed) as cm:
            bench.step_bugbait({"test_cmd": ["true"]}, self.ctx(mutate="/nonexistent"), self.dir, self.dir,
                               [{"id": "1", "not_expressible": "pure insertion"}])
        self.assertIn("empty-mutant-set", str(cm.exception.__dict__) + str(cm.exception))

    def test_row_deps_failed(self):
        res = self.run_pin(self.real_pin(install=[["python3", "-c", "import sys; print('no such package'); sys.exit(1)"]]))
        self.assertAllCellsFailed(res, "deps-failed", "no such package")

    def test_row_baseline_red(self):
        pin = self.real_pin(test_cmd=["python3", "-c", "import sys; sys.exit(1)"])
        res = self.run_pin(pin)
        self.assertAllCellsFailed(res, "baseline-red", "run 1: exit 1")

    def test_row_baseline_flaky_second_run_red(self):
        marker = os.path.join(self.dir, "ran-once")
        code = f"import os, sys; p = {marker!r}; sys.exit(1 if os.path.exists(p) else (open(p, 'w').close() or 0))"
        res = self.run_pin(self.real_pin(test_cmd=["python3", "-c", code]))
        self.assertAllCellsFailed(res, "baseline-red", "run 2")

    def test_row_generator_crash(self):
        res = self.run_pin(self.real_pin(generator_cmd=["python3", "-c", "import sys; print('boom'); sys.exit(3)"]))
        self.assertAllCellsFailed(res, "generator-crash", "exit 3: boom")

    def test_row_generator_crash_when_the_report_is_missing(self):
        pin = self.real_pin(generator="stryker", language="javascript", generator_cmd=["python3", "-c", "pass"])
        res = self.run_pin(pin)
        self.assertAllCellsFailed(res, "generator-crash", "no readable mutation report")

    def test_row_generator_crash_when_canned_output_is_unreadable(self):
        fx = self.fixtures()
        with open(os.path.join(fx, "tiny-py", "mutmut-dump.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        res = self.run_pin(self.pin("tiny-py"), dry_run=fx)
        self.assertAllCellsFailed(res, "generator-crash", "unreadable")

    def test_row_generator_timeout(self):
        res = self.run_pin(self.real_pin(generator_cmd=["sleep", "30"]), gen_timeout=0.5)
        self.assertAllCellsFailed(res, "generator-timeout", "still running after 0.5 s")

    def test_row_empty_mutant_set(self):
        fx = self.fixtures()
        with open(os.path.join(fx, "tiny-py", "mutmut-dump.json"), "w", encoding="utf-8") as fh:
            fh.write("[]")
        res = self.run_pin(self.pin("tiny-py"), dry_run=fx)
        self.assertAllCellsFailed(res, "empty-mutant-set", "no mutants")

    def test_row_bugbait_crash_leaves_the_other_cells_standing(self):
        fake = self.script("mutate", "import sys\nprint('mutate: file could not be restored', file=sys.stderr)\nsys.exit(3)\n")
        res = self.run_pin(self.pin("tiny-py"), dry_run=FIXTURES, mutate=fake)
        self.assertEqual(self.step(res, "bugbait-crash")["status"], "failed")
        self.assertEqual(res["bugbait"]["status"], "failed")
        self.assertIn("exit 3", res["bugbait"]["detail"])
        self.assertEqual(res["generator"]["status"], "ok")
        self.assertEqual(res["ground_truth"]["status"], "ok")
        self.assertEqual(res["agreement"]["generator_vs_truth"]["status"], "ok")
        self.assertEqual(res["agreement"]["bugbait_vs_truth"]["status"], "failed")
        self.assertEqual(res["agreement"]["bugbait_vs_generator"]["status"], "failed")
        self.assertNotIn("wall_s", res["bugbait"])        # no number to show

    def test_row_bugbait_crash_when_it_prints_no_verdict_at_all(self):
        fake = self.script("mutate", "import sys\nprint('mutate: baseline red')\nsys.exit(2)\n")
        res = self.run_pin(self.pin("tiny-py"), dry_run=FIXTURES, mutate=fake)
        self.assertEqual(res["bugbait"]["status"], "failed")
        self.assertIn("baseline red", res["bugbait"]["detail"])

    def test_row_bugbait_timeout(self):
        fake = self.script("mutate", "import time\ntime.sleep(30)\n")
        res = self.run_pin(self.pin("tiny-py"), dry_run=FIXTURES, mutate=fake, bugbait_timeout=0.5)
        self.assertEqual(self.step(res, "bugbait-timeout")["status"], "failed")
        self.assertEqual(res["bugbait"]["status"], "failed")
        self.assertEqual(res["generator"]["status"], "ok")

    def test_row_bugbait_crash_when_a_verdict_line_is_missing(self):
        fake = self.script("mutate", "import sys\nprint(\"1/9 CAUGHT [m0001] calc.py: 'a' -> 'b' (exit 1)\")\nsys.exit(1)\n")
        res = self.run_pin(self.pin("tiny-py"), dry_run=FIXTURES, mutate=fake)
        self.assertEqual(res["bugbait"]["status"], "failed")
        self.assertIn("1 verdicts for 9 mutants", res["bugbait"]["detail"])
        self.assertNotIn("wall_s", res["bugbait"])
        self.assertEqual(res["agreement"]["bugbait_vs_truth"]["status"], "failed")

    def test_row_bugbait_crash_on_exit_3_even_with_every_verdict_printed(self):
        fake = self.script("mutate", "import json, sys\nb = json.load(open(sys.argv[sys.argv.index('--batch') + 1]))\n"
                           "for i, m in enumerate(b, 1):\n    print(f\"{i}/{len(b)} SURVIVED [{m['id']}] x\")\nsys.exit(3)\n")
        res = self.run_pin(self.pin("tiny-py"), dry_run=FIXTURES, mutate=fake)
        self.assertEqual(res["bugbait"]["status"], "failed")
        self.assertIn("exit 3", res["bugbait"]["detail"])

    def test_row_ground_truth_failed_when_the_copy_cannot_pass(self):
        # green in the checkout (it has .git), red in the copy the ground-truth script makes (no .git): the script
        # refuses to score anything rather than call every mutant caught
        pin = self.pin("tiny-py")
        pin["test_cmd"] = ["sh", "-c", "test -d .git || test -d .git/../.git"]
        res = self.run_pin(pin, dry_run=FIXTURES, mutate=self.script("mutate", "import sys\nsys.exit(2)\n"))
        self.assertEqual(res["ground_truth"]["status"], "failed")
        self.assertIn("baseline is not green in the copy", res["ground_truth"]["detail"])
        self.assertEqual(res["agreement"]["generator_vs_truth"]["status"], "failed")
        self.assertEqual(res["generator"]["status"], "ok")

    def test_row_ground_truth_failed_when_nothing_is_stable(self):
        with unittest.mock.patch.object(bench, "truth_run", side_effect=[("survived", ""), ("survived", ""),
                                                                      ("caught", ""), ("survived", ""),
                                                                      ("caught", ""), ("survived", ""), ("survived", "")]):
            with self.assertRaises(bench.StepFailed) as cm:
                bench.ground_truth(self.dir, [{"id": "m1"}, {"id": "m2"}], ["x"], {}, 1, 1, self.dir)
        self.assertIn("no sampled mutant gave a stable", cm.exception.detail)

    def test_ground_truth_calls_a_flipping_mutant_unstable_and_keeps_the_rest(self):
        seq = {"m1": [("caught", ""), ("survived", "")], "m2": [("caught", ""), ("caught", "")]}

        def fake(base, mutant, cmd, env, timeout, tmp):
            return ("survived", "") if mutant is None else seq[mutant["id"]].pop(0)

        with unittest.mock.patch.object(bench, "truth_run", side_effect=fake):
            out = bench.ground_truth(self.dir, [{"id": "m1"}, {"id": "m2"}], ["x"], {}, 1, 1, self.dir)
        self.assertEqual(out, {"m1": "unstable", "m2": "caught"})

    def test_row_ground_truth_failed_when_the_baseline_goes_red_after_the_runs(self):
        green, red = ("survived", ""), ("caught", "exit 1")
        with unittest.mock.patch.object(bench, "truth_run", side_effect=[green, green, red, red, red]):
            with self.assertRaises(bench.StepFailed) as cm:
                bench.ground_truth(self.dir, [{"id": "m1"}], ["x"], {}, 1, 1, self.dir)
        self.assertIn("went red after the runs", cm.exception.detail)

    def test_the_pinned_commit_is_checked_out_not_the_branch_head(self):
        path, first = self.git_repo()
        with open(os.path.join(path, "a.py"), "w", encoding="utf-8") as fh:
            fh.write("X = 2\n")
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", path,
                        "commit", "-qam", "later"], check=True)
        base = os.path.join(self.dir, "base")
        ctx = self.ctx()
        self.assertEqual(bench.step_clone({"id": "r", "url": path, "sha": first}, ctx, base), first)
        with open(os.path.join(base, "a.py"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "X = 1\n")

    def test_ground_truth_timeout_is_its_own_class(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "a.py"), "w", encoding="utf-8") as fh:
                fh.write("X = 1\n")
            m = {"id": "m1", "file": "a.py", "line": 1, "old": "X = 1", "new": "X = 2"}
            cmd = ["python3", "-c", "import a, time; time.sleep(30) if a.X == 2 else None"]
            self.assertEqual(bench.truth_run(d, m, cmd, os.environ.copy(), 1, self.dir)[0], "timeout")
            self.assertEqual(bench.truth_run(d, None, cmd, os.environ.copy(), 1, self.dir)[0], "survived")
            m["old"] = "nope"
            self.assertEqual(bench.truth_run(d, m, cmd, os.environ.copy(), 1, self.dir)[0], "no_verdict")

    def test_a_failed_cell_never_renders_a_number(self):
        res = {"id": "r", "generator_tool": "mutmut", "expressible": None, "not_expressible": {}, "steps": [],
               "generator": {"status": "failed", "detail": "generator-crash: boom"}, "bugbait": None,
               "ground_truth": None, "agreement": {}}
        md = bench.render_markdown({"run": {"date": "d", "dry_run": False, "environment": {}, "total_seconds": 0},
                                    "repos": [res]})
        self.assertIn("| r | mutmut | FAILED (generator-crash: boom) | - | - | - | - | - |", md)
        self.assertIn("| r | bugbait (the same mutants) | not run | - |", md)


class Main(Temp):
    def test_exit_status_is_one_when_a_cell_failed_and_the_results_are_still_written(self):
        out = os.path.join(self.dir, "out")
        pins = os.path.join(self.dir, "pins.json")
        with open(os.path.join(FIXTURES, "pins.json"), encoding="utf-8") as fh:
            doc = json.load(fh)
        doc["repos"][0]["requires"] = ["a-tool-that-does-not-exist"]
        with open(pins, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = bench.main(["--pins", pins, "--dry-run", FIXTURES, "--workdir", os.path.join(self.dir, "w"),
                             "--out", out, "--repos", "tiny-py"])
        self.assertEqual(rc, 1)
        with open(os.path.join(out, "results.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["repos"][0]["generator"]["status"], "failed")

    def test_pins_must_carry_a_full_sha_and_a_supported_generator(self):
        base = {"schema": 1, "repos": [{"id": "x", "language": "python", "generator": "mutmut", "mutate": ["a.py"],
                                        "test_cmd": ["true"], "url": "u", "sha": "abc123"}]}
        path = os.path.join(self.dir, "p.json")
        for mutate, why in ((lambda d: None, "40-hex"),
                            (lambda d: d["repos"][0].update(sha="a" * 41), "40-hex"),
                            (lambda d: d["repos"][0].update(sha="a" * 40, generator="cosmic-ray"), "not supported"),
                            (lambda d: d["repos"][0].pop("test_cmd"), "lacks")):
            doc = json.loads(json.dumps(base))
            mutate(doc)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            with self.assertRaises(SystemExit) as cm:
                bench.load_pins(path)
            self.assertIn(why, str(cm.exception))

    def test_the_shipped_pins_are_pinned_to_full_shas_and_versions(self):
        pins = bench.load_pins(os.path.join(ROOT, "benchmark", "pins.json"))
        self.assertEqual({r["id"] for r in pins["repos"]}, {"python-slugify", "ms"})
        self.assertTrue(all(len(r["sha"]) == 40 for r in pins["repos"]))
        self.assertRegex(pins["tools"]["mutmut"], r"^\d+\.\d+\.\d+$")
        self.assertRegex(pins["tools"]["stryker"], r"^\d+\.\d+\.\d+$")

    def test_a_tool_run_gets_no_inherited_git_or_mutbox_variables(self):
        with unittest.mock.patch.dict(os.environ, {"GIT_DIR": "/x", "MUTBOX_HOSTS": "h", "MUTATE_FREE_CORES": "99"}):
            env = self.ctx().env()
        self.assertNotIn("GIT_DIR", env)
        self.assertNotIn("MUTBOX_HOSTS", env)
        self.assertEqual(env["MUTATE_FREE_CORES"], "2")
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")

    def test_scrub_hides_the_work_directory_and_home(self):
        c = self.ctx()
        self.assertEqual(c.scrub(f"{c.workdir}/x and {c.home}/y"), "<work>/x and ~/y")


class Recorder:
    """Stands in for bench.run: notes every command and answers from a table of (substring, Result)."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, cmd, cwd=None, env=None, timeout=None):
        self.calls.append((list(cmd), cwd, env))
        line = " ".join(cmd)
        for key, result in self.answers:
            if key in line:
                return result
        return bench.Result(0, "", 0.0)

    def find(self, *words):
        return [c for c, _, _ in self.calls if all(w in " ".join(c) for w in words)]


def ok(out="", secs=0.0, rc=0):
    return bench.Result(rc, out, secs)


class Install(Temp):
    SHOW = [("show mutmut", ok("Version: 3.10.0\n")), ("show pytest", ok("Version: 9.2.0\n"))]
    PY = {"id": "r", "language": "python", "pip": ["pytest==9.2.0"]}
    JS = {"id": "r", "language": "javascript"}

    def install(self, pin, *answers, **kw):
        rec, versions = Recorder(*answers), {}
        ctx = self.ctx(tool_versions={"mutmut": "3.10.0", "stryker": "10.2.0"}, **kw)
        os.makedirs(ctx.workdir, exist_ok=True)
        with unittest.mock.patch.object(bench, "run", rec):
            bench.step_install(pin, ctx, self.dir, versions)
        return rec, versions

    def test_python_installs_only_hashed_wheels_and_checks_the_versions(self):
        rec, versions = self.install(self.PY, *self.SHOW)
        self.assertTrue(rec.find("-m venv"))
        [cmd] = rec.find("pip", "install")
        for flag in ("--require-hashes", "--only-binary=:all:"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("-r") + 1], bench.REQUIREMENTS)
        self.assertEqual(versions, {"mutmut": "3.10.0", "pytest": "9.2.0"})

    def test_a_wrong_mutmut_version_fails_the_install(self):
        with self.assertRaises(bench.StepFailed) as cm:
            self.install(self.PY, ("show mutmut", ok("Version: 3.9.0\n")), self.SHOW[1])
        self.assertIn("mutmut 3.9.0 installed, 3.10.0 pinned", cm.exception.detail)

    def test_javascript_installs_from_lockfiles_without_scripts(self):
        rec, versions = self.install(self.JS, ("--version", ok("10.2.0\n")))
        installs = [(c, cwd) for c, cwd, _ in rec.calls if c[0] == "npm"]
        self.assertEqual([c[1] for c, _ in installs], ["ci", "ci"])
        self.assertTrue(all("--ignore-scripts" in c for c, _ in installs))
        tools = os.path.join(self.dir, "work", "tools")
        self.assertEqual([cwd for _, cwd in installs], [self.dir, tools])
        self.assertTrue(os.path.isfile(os.path.join(tools, "package-lock.json")))
        self.assertEqual(versions["stryker"], "10.2.0")

    def test_a_wrong_stryker_version_fails_the_install(self):
        with self.assertRaises(bench.StepFailed) as cm:
            self.install(self.JS, ("--version", ok("10.1.0\n")))
        self.assertIn("stryker 10.1.0 installed, 10.2.0 pinned", cm.exception.detail)

    def test_a_pins_install_list_is_run_and_a_dry_run_installs_nothing(self):
        rec, _ = self.install({"id": "r", "install": [["make", "deps"]]})
        self.assertEqual([c for c, _, _ in rec.calls], [["make", "deps"]])
        rec, _ = self.install({"id": "r", "install": [["make", "deps"]]}, dry_run=FIXTURES)
        self.assertEqual(rec.calls, [])

    def test_the_shipped_lock_files_pin_the_versions_in_pins_json(self):
        tools = bench.load_pins(os.path.join(ROOT, "benchmark", "pins.json"))["tools"]
        with open(bench.REQUIREMENTS, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn(f"mutmut=={tools['mutmut']} ", text)
        for spec in ("pytest==9.2.0", "text-unidecode==1.3"):
            self.assertIn(spec + " ", text)
        for block in re.split(r"\n(?=\S)", text.strip()):
            if not block.startswith("#"):
                self.assertIn("--hash=sha256:", block)
        with open(os.path.join(bench.STRYKER_LOCK, "package-lock.json"), encoding="utf-8") as fh:
            lock = json.load(fh)
        self.assertEqual(lock["packages"]["node_modules/@stryker-mutator/core"]["version"], tools["stryker"])


class Commands(Temp):
    """What is actually run and measured."""

    def generate(self, kind, jobs=3, secs=12.5):
        ctx = self.ctx(jobs=jobs)
        base, work = os.path.join(self.dir, "base"), os.path.join(self.dir, "w")
        os.makedirs(base)
        rec = Recorder(("results", ok("    m.x_f__mutmut_1: killed\n")), ("show", ok("--- m.py\n+++ m.py\n@@ -1 +1 @@\n-a\n+b\n")),
                       (" run", ok("", secs)))
        pin = {"id": "r", "generator": kind, "mutate": ["a.py"], "test_cmd": ["python3", "-m", "pytest", "-q", "--ignore=x", "tests"],
               "mutmut": {"also_copy": ["pkg/"], "test_selection": ["t/"]}}
        real = bench.write_stryker_config

        def and_report(p, c, gen):
            real(p, c, gen)
            os.makedirs(os.path.join(gen, "reports"))
            with open(os.path.join(gen, "reports", "mutation.json"), "w", encoding="utf-8") as fh:
                fh.write('{"files": {}}')

        with unittest.mock.patch.object(bench, "run", rec), unittest.mock.patch.object(bench, "write_stryker_config", and_report), \
                unittest.mock.patch.object(bench, "mutmut_meta_names", return_value={"m.x_f__mutmut_1"}):
            wall, artifact = bench.step_generate(pin, ctx, base, work)
        return rec, wall, artifact, os.path.join(work, "gen")

    def test_mutmut_gets_the_worker_count_its_config_and_its_wall_time_is_the_runs(self):
        rec, wall, artifact, gen = self.generate("mutmut")
        [cmd] = rec.find("mutmut", " run")
        self.assertEqual(cmd[cmd.index("--max-children") + 1], "3")
        self.assertEqual(wall, 12.5)
        self.assertEqual(artifact, [{"name": "m.x_f__mutmut_1", "status": "killed",
                                     "diff": "--- m.py\n+++ m.py\n@@ -1 +1 @@\n-a\n+b\n"}])
        with open(os.path.join(gen, "pyproject.toml"), encoding="utf-8") as fh:
            cfg = fh.read()
        for line in ('[tool.mutmut]', 'source_paths = ["a.py"]', 'pytest_add_cli_args = ["--ignore=x"]',
                     'pytest_add_cli_args_test_selection = ["t/"]', 'also_copy = ["pkg/"]'):
            self.assertIn(line, cfg.splitlines())

    def test_stryker_gets_the_worker_count_its_config_and_its_wall_time_is_the_runs(self):
        rec, wall, _, gen = self.generate("stryker", jobs=5)
        self.assertEqual(wall, 12.5)
        with open(os.path.join(gen, "stryker.conf.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.assertEqual(cfg["concurrency"], 5)
        self.assertEqual(cfg["testRunner"], "command")
        self.assertEqual(cfg["commandRunner"]["command"], "python3 -m pytest -q '--ignore=x' tests"
                         if "'" in cfg["commandRunner"]["command"] else "python3 -m pytest -q --ignore=x tests")
        self.assertEqual((cfg["mutate"], cfg["coverageAnalysis"], cfg["timeoutMS"]), (["a.py"], "off", 60000))

    def test_bugbait_gets_the_worker_count_and_its_wall_time_is_the_runs(self):
        rec = Recorder(("--batch", ok("1/1 SURVIVED [m0001] a.py\n", 7.25, 1)))
        mutant = {"id": "m0001", "file": "a.py", "old": "a", "new": "b", "line": 1, "not_expressible": None}
        with unittest.mock.patch.object(bench, "run", rec):
            wall, verdicts = bench.step_bugbait({"test_cmd": ["t"]}, self.ctx(jobs=3), self.dir, self.dir, [mutant])
        [cmd] = rec.find("--batch")
        self.assertEqual(cmd[cmd.index("--shards") + 1], "3")
        self.assertIn("--isolate", cmd)
        self.assertEqual((wall, verdicts), (7.25, {"m0001": ("survived", "SURVIVED")}))


class CollectMutmut(Temp):
    DIFF = "--- m.py\n+++ m.py\n@@ -1 +1 @@\n-a\n+b\n"

    def collect(self, show, meta=("m.x_f__mutmut_1", "m.x_f__mutmut_2")):
        gen = os.path.join(self.dir, "gen")
        os.makedirs(os.path.join(gen, "mutants", "pkg"))
        with open(os.path.join(gen, "mutants", "pkg", "m.py.meta"), "w", encoding="utf-8") as fh:
            json.dump({"exit_code_by_key": {k: 1 for k in meta}}, fh)
        rec = Recorder(("results", ok("warn\n    m.x_f__mutmut_1: killed\n    m.x_f__mutmut_2: no tests\n")),
                       ("show m.x_f__mutmut_2", show), ("show", ok("# x\n" + self.DIFF)))
        with unittest.mock.patch.object(bench, "run", rec):
            return bench.collect_mutmut(gen, self.ctx(), {})

    def test_statuses_and_diffs_are_collected(self):
        got = self.collect(ok("# m: no tests\n" + self.DIFF))
        self.assertEqual(got, [{"name": "m.x_f__mutmut_1", "status": "killed", "diff": self.DIFF},
                               {"name": "m.x_f__mutmut_2", "status": "no tests", "diff": self.DIFF}])

    def test_row_a_failed_mutmut_show_fails_the_generator_step(self):
        for show in (ok("Traceback", rc=1), ok("no diff here"), bench.Result(0, self.DIFF, 1, timed_out=True)):
            shutil.rmtree(os.path.join(self.dir, "gen"), ignore_errors=True)
            with self.assertRaises(bench.StepFailed) as cm:
                self.collect(show)
            self.assertEqual(cm.exception.step, "generator-crash")
            self.assertIn("mutmut show m.x_f__mutmut_2", cm.exception.detail)

    def test_row_a_result_count_unlike_what_mutmut_generated_fails(self):
        with self.assertRaises(bench.StepFailed) as cm:
            self.collect(ok(self.DIFF), meta=("m.x_f__mutmut_1", "m.x_f__mutmut_2", "m.x_f__mutmut_3"))
        self.assertIn("lists 2 mutants, 3 were generated", cm.exception.detail)


class Safety(Temp):
    def marker(self, ctx):
        return os.path.join(ctx.workdir, "tiny-py" + bench.MARKER)

    def repo_dir(self, ctx):
        with open(self.marker(ctx), encoding="utf-8") as fh:
            return os.path.join(ctx.workdir, fh.read().strip())

    def precious(self, *parts):
        path = os.path.join(*parts, "precious.txt")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()
        return path

    def status(self, ctx):
        res = bench.run_repo(self.pin("tiny-py"), ctx)
        return res["generator"]["status"], res["generator"].get("detail", "")

    def test_a_repo_directory_the_script_did_not_make_is_never_deleted(self):
        ctx = self.ctx(dry_run=FIXTURES)
        kept = [self.precious(ctx.workdir, "tiny-py"), self.precious(ctx.workdir, "tiny-py.work-abcdefgh")]
        open(os.path.join(ctx.workdir, "tiny-py", bench.MARKER), "w").close()     # an earlier version's marker
        self.assertEqual(self.status(ctx)[0], "ok")
        self.assertTrue(all(map(os.path.isfile, kept)))

    def test_a_marker_left_without_its_directory_does_not_cost_a_directory_made_later(self):
        ctx = self.ctx(dry_run=FIXTURES)
        self.assertEqual(self.status(ctx)[0], "ok")
        shutil.rmtree(self.repo_dir(ctx))
        mine = self.precious(ctx.workdir, "tiny-py")
        self.assertEqual(self.status(ctx)[0], "ok")
        self.assertTrue(os.path.isfile(mine))

    def test_a_marker_the_script_did_not_write_deletes_nothing(self):
        ctx = self.ctx(dry_run=FIXTURES)
        mine = [self.precious(ctx.workdir, n) for n in ("tiny-py", "tiny-js.work-abcdefgh")]
        mine.append(self.precious(self.dir, "tiny-py.work-abcdefgh"))
        mine.append(self.precious(self.dir, "tiny-py"))                # where the path with .. below would lead
        os.makedirs(os.path.join(ctx.workdir, "tiny-py.work-abcdefgh"))
        elsewhere = os.path.join(self.dir, "elsewhere")
        with open(elsewhere, "w") as fh:
            fh.write("tiny-py.work-abcdefgh")
        for text in ("", "tiny-py", "tiny-js.work-abcdefgh", "../tiny-py.work-abcdefgh",
                     "tiny-py.work-abcdefgh/../../tiny-py",
                     os.path.join(self.dir, "tiny-py.work-abcdefgh")):
            with open(self.marker(ctx), "w") as fh:
                fh.write(text)
            self.assertIn("workdir-refused", self.status(ctx)[1], repr(text))
        os.remove(self.marker(ctx))
        os.symlink(elsewhere, self.marker(ctx))
        self.assertIn("workdir-refused", self.status(ctx)[1])
        os.remove(self.marker(ctx))
        os.makedirs(self.marker(ctx))
        self.assertIn("workdir-refused", self.status(ctx)[1])
        self.assertTrue(all(map(os.path.isfile, mine)))

    def test_a_link_or_a_file_where_the_marked_directory_was_is_refused(self):
        ctx = self.ctx(dry_run=FIXTURES)
        os.makedirs(ctx.workdir)
        mine = self.precious(self.dir, "other")
        named = os.path.join(ctx.workdir, "tiny-py.work-abcdefgh")
        with open(self.marker(ctx), "w") as fh:
            fh.write(os.path.basename(named))
        os.symlink(os.path.dirname(mine), named)
        self.assertIn("workdir-refused", self.status(ctx)[1])
        self.assertTrue(os.path.islink(named) and os.path.isfile(mine))
        os.remove(named)
        open(named, "w").close()
        self.assertIn("workdir-refused", self.status(ctx)[1])
        self.assertTrue(os.path.isfile(named))

    def test_its_own_repo_directory_is_replaced(self):
        ctx = self.ctx(dry_run=FIXTURES)
        for _ in range(2):
            self.assertEqual(self.status(ctx)[0], "ok")
        self.assertEqual([n for n in os.listdir(ctx.workdir) if n.startswith("tiny-py.work-")],
                         [os.path.basename(self.repo_dir(ctx))])

    def test_a_directory_that_wins_the_race_for_the_new_name_is_not_marked(self):
        ctx = self.ctx(dry_run=FIXTURES)

        def lose(prefix=None, dir=None, **kw):
            self.precious(dir, prefix + "abcdefgh")
            raise FileExistsError("File exists")
        with unittest.mock.patch.object(bench.tempfile, "mkdtemp", lose):
            self.assertIn("cleanup-failed", bench.run_repo(self.pin("tiny-py"), ctx)["bugbait"]["detail"])
        self.assertFalse(os.path.lexists(self.marker(ctx)))
        self.assertEqual(self.status(ctx)[0], "ok")
        self.assertTrue(os.path.isfile(os.path.join(ctx.workdir, "tiny-py.work-abcdefgh", "precious.txt")))

    def test_row_cleanup_failed_when_the_marker_cannot_be_written(self):
        ctx = self.ctx(dry_run=FIXTURES)
        with unittest.mock.patch.object(bench.os, "replace", side_effect=OSError("No space left on device")):
            self.assertIn("No space left", self.status(ctx)[1])

    def test_a_removal_stopped_part_way_is_finished_by_the_next_run(self):
        ctx = self.ctx(dry_run=FIXTURES)
        self.assertEqual(self.status(ctx)[0], "ok")
        for error in (PermissionError("Permission denied"), KeyboardInterrupt(), SystemExit(143)):
            old = self.repo_dir(ctx)

            def half_done(path, *a, **kw):
                for d, _, files in os.walk(path):           # every file goes, then the removal stops
                    for f in files:
                        os.remove(os.path.join(d, f))
                raise error
            with unittest.mock.patch.object(bench.shutil, "rmtree", half_done):
                if isinstance(error, OSError):
                    self.assertIn("cleanup-failed", self.status(ctx)[1])
                else:
                    self.assertRaises(type(error), bench.run_repo, self.pin("tiny-py"), ctx)
            self.assertEqual(self.repo_dir(ctx), old)
            self.assertEqual(self.status(ctx)[0], "ok", repr(error))
            self.assertFalse(os.path.lexists(old))

    def test_a_non_empty_workdir_it_did_not_make_is_refused_before_anything_is_touched(self):
        wd = os.path.join(self.dir, "home")
        os.makedirs(os.path.join(wd, "tiny-py"))
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
            bench.main(["--pins", os.path.join(FIXTURES, "pins.json"), "--dry-run", FIXTURES, "--workdir", wd])
        self.assertIn("not empty", str(cm.exception.code))
        self.assertEqual(os.listdir(wd), ["tiny-py"])

    def test_unknown_repos_and_zero_counts_are_refused(self):
        for args in (["--repos", "nosuch"], ["--repos", "tiny-py,nosuch"], ["--sample", "0"], ["--jobs", "0"]):
            err = io.StringIO()
            with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                bench.main(["--pins", os.path.join(FIXTURES, "pins.json"), "--dry-run", FIXTURES,
                            "--workdir", os.path.join(self.dir, "w")] + args)
            self.assertEqual(cm.exception.code, 2, args)

    def test_a_repo_id_cannot_point_outside_the_workdir(self):
        path = os.path.join(self.dir, "p.json")
        for bad in ("..", "a/b", "venv", "tools", "tmp", "home"):
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"repos": [{"id": bad, "language": "python", "generator": "mutmut", "mutate": [], "test_cmd": []}]}, fh)
            with self.assertRaises(SystemExit):
                bench.load_pins(path)

    def test_children_get_no_credentials_and_a_throwaway_home(self):
        secrets = {"GH_TOKEN": "t", "NPM_TOKEN": "t", "AWS_SECRET_ACCESS_KEY": "k", "SSH_AUTH_SOCK": "/s",
                   "ANTHROPIC_API_KEY": "k", "XDG_CONFIG_HOME": "/c", "NODE_OPTIONS": "--x", "HOME": "/real"}
        kept = {"LD_LIBRARY_PATH": "/opt/py/lib"}   # without it a relocated Python does not start
        with unittest.mock.patch.dict(os.environ, dict(secrets, **kept)):
            ctx = self.ctx()
            env = ctx.env()
        for name in secrets:
            if name != "HOME":
                self.assertNotIn(name, env)
        self.assertEqual(env["HOME"], os.path.join(ctx.workdir, "home"))
        self.assertTrue(os.path.isdir(env["HOME"]))
        self.assertIn("PATH", env)
        self.assertEqual(env["LD_LIBRARY_PATH"], kept["LD_LIBRARY_PATH"])

    def test_a_dirty_bugbait_tree_is_flagged(self):
        for status, want in (("", "abc1234"), (" M bin/mutate\n", "abc1234 (uncommitted changes)")):
            rec = Recorder(("rev-parse", ok("abc1234\n")), ("status", ok(status)))
            with unittest.mock.patch.object(bench, "run", rec):
                self.assertEqual(bench.environment(self.ctx(), [])["bugbait commit"], want)


class ChildEnvironment(Temp):
    """Every child process gets the scrubbed environment, never the parent's."""

    SECRET = {"GH_TOKEN": "t"}

    def assertClean(self, envs, what):
        self.assertTrue(envs, what)
        for env in envs:
            self.assertIsNotNone(env, f"{what}: inherited the parent environment")
            self.assertNotIn("GH_TOKEN", env, what)
            self.assertTrue(env["HOME"].startswith(os.path.join(self.dir, "work")), (what, env["HOME"]))

    def recorded(self, call, *answers):
        rec = Recorder(*answers)
        with unittest.mock.patch.dict(os.environ, self.SECRET), unittest.mock.patch.object(bench, "run", rec):
            call()
        return [env for _, _, env in rec.calls]

    def test_clone_and_checkout(self):
        sha = "a" * 40
        envs = self.recorded(lambda: bench.step_clone({"id": "r", "url": "u", "sha": sha}, self.ctx(), self.dir),
                             ("rev-parse", ok(sha + "\n")))
        self.assertEqual(len(envs), 3)
        self.assertClean(envs, "clone")

    def test_the_fixture_repo_of_a_dry_run(self):
        ctx = self.ctx(dry_run=FIXTURES)
        envs = self.recorded(lambda: bench.step_clone({"id": "tiny-py"}, ctx, os.path.join(self.dir, "base")))
        self.assertEqual(len(envs), 4)
        self.assertClean(envs, "fixture repo")

    def test_installs_and_baseline(self):
        pin = {"id": "r", "install": [["make"]], "test_cmd": ["t"]}
        self.assertClean(self.recorded(lambda: bench.step_install(pin, self.ctx(), self.dir, {})), "install")
        self.assertClean(self.recorded(lambda: bench.step_baseline(pin, self.ctx(), self.dir)), "baseline")

    def test_the_generator_and_its_listing(self):
        os.makedirs(os.path.join(self.dir, "base"))
        pin = {"id": "r", "generator": "mutmut", "mutate": ["a.py"], "test_cmd": ["t"]}
        with unittest.mock.patch.object(bench, "mutmut_meta_names", return_value={"m.x_f__mutmut_1"}):
            envs = self.recorded(lambda: bench.step_generate(pin, self.ctx(), os.path.join(self.dir, "base"),
                                                             os.path.join(self.dir, "w")),
                                 ("results", ok("    m.x_f__mutmut_1: killed\n")), ("show", ok("--- m.py\n")))
        self.assertEqual(len(envs), 3)
        self.assertClean(envs, "generator")

    def test_bugbait(self):
        mutant = {"id": "m0001", "file": "a.py", "old": "a", "new": "b", "line": 1, "not_expressible": None}
        envs = self.recorded(lambda: bench.step_bugbait({"test_cmd": ["t"]}, self.ctx(), self.dir, self.dir, [mutant]),
                             ("--batch", ok("1/1 SURVIVED [m0001] a.py\n", rc=1)))
        self.assertClean(envs, "bugbait")

    def test_each_ground_truth_run(self):
        seen = []
        real = bench.truth_run

        def spy(base, mutant, cmd, env, timeout, tmp):
            seen.append(env)
            return real(base, mutant, cmd, env, timeout, tmp)

        with unittest.mock.patch.dict(os.environ, self.SECRET), unittest.mock.patch.object(bench, "truth_run", spy):
            bench.run_repo(self.pin("tiny-py"), self.ctx(dry_run=FIXTURES))
        self.assertClean(seen, "ground truth")
        envs = self.recorded(lambda: real(FIXTURES, None, ["t"], {"HOME": os.path.join(self.dir, "work")}, 1, self.dir))
        self.assertClean(envs, "the suite itself")

    def test_the_version_probes(self):
        self.assertClean(self.recorded(lambda: bench.environment(self.ctx(), [])), "environment")

    def test_home_is_new_for_each_repo_and_each_run(self):
        ctx = self.ctx(dry_run=FIXTURES)
        bench.run_repo(self.pin("tiny-py"), ctx)
        first = ctx.env()["HOME"]
        self.assertRegex(first, r"/tiny-py\.work-\w{8}/home$")
        open(os.path.join(first, ".gitconfig"), "w").close()
        bench.run_repo(self.pin("tiny-py"), ctx)
        self.assertEqual(os.listdir(ctx.env()["HOME"]).count(".gitconfig"), 0)
        if shutil.which("node"):
            bench.run_repo(self.pin("tiny-js"), ctx)
            self.assertNotEqual(ctx.env()["HOME"], first)
        bench.environment(ctx, [])
        self.assertNotIn("tiny-", ctx.env()["HOME"])       # the version probes do not read what a suite left behind


class ReviewGaps(Temp):
    def test_row_bugbait_crash_when_a_verdict_line_is_printed_twice(self):
        line = "1/1 SURVIVED [m0001] a.py\n"
        mutant = {"id": "m0001", "file": "a.py", "old": "a", "new": "b", "line": 1, "not_expressible": None}
        with unittest.mock.patch.object(bench, "run", Recorder(("--batch", ok(line * 2, rc=1)))):
            with self.assertRaises(bench.StepFailed) as cm:
                bench.step_bugbait({"test_cmd": ["t"]}, self.ctx(), self.dir, self.dir, [mutant])
        self.assertIn("2 verdicts for 1 mutants", cm.exception.detail)

    @unittest.skipIf(os.geteuid() == 0, "root removes read-only directories anyway")
    def test_row_cleanup_failed_when_the_old_repo_directory_cannot_be_removed(self):
        ctx = self.ctx(dry_run=FIXTURES)
        bench.run_repo(self.pin("tiny-py"), ctx)
        with open(os.path.join(ctx.workdir, "tiny-py" + bench.MARKER), encoding="utf-8") as fh:
            locked = os.path.join(ctx.workdir, fh.read().strip(), "locked")
        os.makedirs(os.path.join(locked, "inner"))
        os.chmod(locked, 0o500)
        self.addCleanup(lambda: os.path.isdir(locked) and os.chmod(locked, 0o700))
        res = bench.run_repo(self.pin("tiny-py"), ctx)
        for c in ("generator", "bugbait", "ground_truth"):
            self.assertEqual(res[c]["status"], "failed")
            self.assertIn("cleanup-failed", res[c]["detail"])
            self.assertIn("Permission denied", res[c]["detail"])

    def main(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return bench.main(["--pins", os.path.join(FIXTURES, "pins.json"), "--dry-run", FIXTURES,
                               "--workdir", os.path.join(self.dir, "w"), *args])

    def test_a_workdir_from_an_earlier_run_is_accepted_again(self):
        self.assertEqual(self.main("--repos", "tiny-py"), 0)
        self.assertEqual(self.main("--repos", "tiny-py"), 0)

    def test_an_empty_repos_list_is_refused_not_read_as_all(self):
        with self.assertRaises(SystemExit) as cm:
            self.main("--repos", "")
        self.assertEqual(cm.exception.code, 2)

    def test_the_commit_is_unknown_outside_a_git_tree_not_gits_error_text(self):
        with unittest.mock.patch.object(bench, "ROOT", self.dir):
            self.assertEqual(bench.environment(self.ctx(), [])["bugbait commit"], "unknown")


if __name__ == "__main__":
    unittest.main()
