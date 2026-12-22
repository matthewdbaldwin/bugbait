"""Tests for benchmark/realbugs.py: the seeded draw, how a patch is read, which function a bug sits in, how a project's
requirements are read, how mutants are judged once and re-judged when they look like the bug, and which bugs are
skipped. Nothing here clones, installs or starts a test run: the runner is a stand-in."""
import importlib.util
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "benchmark")
spec = importlib.util.spec_from_file_location("realbugs", os.path.join(BENCH, "realbugs.py"))
rb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rb)

PATCH = """diff --git a/pkg/mod.py b/pkg/mod.py
index 1dddacf..935ab63 100644
--- a/pkg/mod.py
+++ b/pkg/mod.py
@@ -3,5 +3,5 @@ def f(x):
     a = 1
     b = 2
-    return a + b
+    return a - b
     c = 3
     d = 4
@@ -20,3 +20,4 @@ class K:
     def g(self):
         pass
+        x = 1
     tail
"""
SOURCE = ("import os\n\n\ndef f(x):\n    a = 1\n    b = 2\n    return a - b\n    c = 3\n    d = 4\n"
          + "\n" * 11 + "class K:\n    def g(self):\n        pass\n        x = 1\n    tail = 1\n")


class ReadingAPatch(unittest.TestCase):
    def test_files_and_changed_lines_of_the_fixed_side(self):
        files = rb.patch_lines(PATCH)
        self.assertEqual(list(files), ["pkg/mod.py"])
        self.assertEqual(files["pkg/mod.py"], [5, 22])

    def test_a_deletion_counts_at_the_line_that_follows_it(self):
        patch = "--- a/m.py\n+++ b/m.py\n@@ -1,4 +1,3 @@\n a\n-b\n c\n d\n"
        self.assertEqual(rb.patch_lines(patch)["m.py"], [2])

    def test_only_one_source_file_is_eligible(self):
        self.assertEqual(rb.single_source_file(PATCH), "pkg/mod.py")
        two = PATCH + "--- a/other.py\n+++ b/other.py\n@@ -1 +1 @@\n-a\n+b\n"
        self.assertIsNone(rb.single_source_file(two))
        tests = "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@ -1 +1 @@\n-a\n+b\n"
        self.assertIsNone(rb.single_source_file(tests))
        data = "--- a/data.json\n+++ b/data.json\n@@ -1 +1 @@\n-a\n+b\n"
        self.assertIsNone(rb.single_source_file(data))


class TheFunctionOfABug(unittest.TestCase):
    def test_the_innermost_function_holding_every_changed_line(self):
        self.assertEqual(rb.scope(SOURCE, [7]), (4, 9, "f"))
        self.assertEqual(rb.scope(SOURCE, [24]), (22, 24, "K.g"))

    def test_lines_in_two_functions_or_none_have_no_scope(self):
        self.assertIsNone(rb.scope(SOURCE, [7, 24]))
        self.assertIsNone(rb.scope(SOURCE, [1]))
        self.assertIsNone(rb.scope(SOURCE, [25]))
        self.assertIsNone(rb.scope("def f(:\n", [1]))

    def test_a_long_function_is_too_big(self):
        long = "def f():\n" + "    x = 1\n" * 200
        self.assertIsNone(rb.scope(long, [5], max_lines=150))
        self.assertEqual(rb.scope(long, [5], max_lines=300), (1, 201, "f"))

    def test_the_scope_as_a_diff_that_adds_those_lines(self):
        diff = rb.scope_diff("pkg/mod.py", SOURCE, 4, 9)
        self.assertIn("+++ b/pkg/mod.py", diff)
        self.assertIn("@@ -3,0 +4,6 @@", diff)
        self.assertEqual([l for l in diff.split("\n") if l.startswith("+") and not l.startswith("+++")],
                         ["+" + l for l in SOURCE.split("\n")[3:9]])

    def test_a_mutant_belongs_to_the_scope_when_it_changes_only_lines_inside(self):
        inside = SOURCE.replace("a - b", "a + b")
        outside = SOURCE.replace("tail = 1", "tail = 2")
        both = inside.replace("tail = 1", "tail = 2")
        self.assertTrue(rb.within(SOURCE, inside, 4, 9))
        self.assertFalse(rb.within(SOURCE, outside, 4, 9))
        self.assertFalse(rb.within(SOURCE, both, 4, 9))


class TheDraw(unittest.TestCase):
    IDS = [f"p/{i}" for i in range(1, 40)]

    def test_same_seed_same_order_whatever_order_the_ids_came_in(self):
        a = rb.draw(self.IDS, 7)
        self.assertEqual(a, rb.draw(list(reversed(self.IDS)), 7))
        self.assertEqual(sorted(a), sorted(self.IDS))
        self.assertNotEqual(a, rb.draw(self.IDS, 8))

    def test_walk_takes_the_first_usable_and_says_why_the_others_were_skipped(self):
        why = {"p/3": "no tests", "p/9": "deps"}
        order = ["p/3", "p/1", "p/9", "p/2", "p/5"]
        took, skipped = rb.walk(order, lambda i: why.get(i), want=2)
        self.assertEqual(took, ["p/1", "p/2"])
        self.assertEqual(skipped, {"p/3": "no tests", "p/9": "deps"})

    def test_walk_stops_when_the_draw_runs_out(self):
        took, skipped = rb.walk(["a", "b"], lambda i: "no", want=5)
        self.assertEqual((took, skipped), ([], {"a": "no", "b": "no"}))


class ProjectFiles(unittest.TestCase):
    def test_bug_info(self):
        info = rb.parse_info('python_version="3.8.3"\nbuggy_commit_id="aa"\nfixed_commit_id="bb"\n'
                             'test_file="tests/test_a.py;tests/data/x.py;tests/test_b.py"')
        self.assertEqual(info["fixed_commit_id"], "bb")
        self.assertEqual(rb.test_files(info["test_file"]), ["tests/test_a.py", "tests/test_b.py"])

    def test_requirements_are_decoded_and_cut_to_pinned_names(self):
        text = "-e git+https://example.invalid/x.git@abc#egg=x\nattrs==19.3.0\n\n# c\nFoo_Bar==1.0 ; python_version<'4'\n"
        self.assertEqual(rb.requirements(text.encode("utf-16")), ["attrs==19.3.0", "Foo_Bar==1.0 ; python_version<'4'"])
        self.assertEqual(rb.requirements(text.encode("utf-8")), ["attrs==19.3.0", "Foo_Bar==1.0 ; python_version<'4'"])

    def test_a_requirement_that_names_a_url_or_file_is_dropped(self):
        self.assertEqual(rb.requirements(b"a==1\nb @ https://x.invalid/b.zip\n./local\nhttps://x.invalid/c.tgz\n"), ["a==1"])


Run = rb.quixbugs.Run


class FakeJudge:
    def __init__(self, failing_of):
        self.failing_of, self.calls = failing_of, []

    def __call__(self, program, source):
        self.calls.append(source)
        n = self.calls.count(source)
        failed = frozenset(self.failing_of(source, n))
        return Run(frozenset({"t1", "t2", "t3"}) - failed, failed, frozenset(), "ok")


class JudgingMutants(unittest.TestCase):
    TESTS = frozenset({"t1", "t2", "t3"})

    def test_a_source_is_judged_once_however_often_it_is_asked_for(self):
        j = FakeJudge(lambda s, n: {"t3"} if s == "x" else set())
        out = rb.judge_sources("p", ["x", "y", "x"], self.TESTS, j, 1, bug_failing=frozenset({"t1"}))
        self.assertEqual(j.calls.count("y"), 1)
        self.assertEqual(out[0], out[2])
        self.assertEqual(out[1][0], "survived")

    def test_a_mutant_that_fails_only_the_bugs_tests_is_judged_again(self):
        j = FakeJudge(lambda s, n: {"t1"})
        out = rb.judge_sources("p", ["x"], self.TESTS, j, 1, bug_failing=frozenset({"t1"}))
        self.assertEqual(j.calls, ["x", "x"])
        self.assertEqual(out[0], ("caught", frozenset({"t1"})))

    def test_two_answers_for_a_coupled_looking_mutant_make_it_unstable(self):
        j = FakeJudge(lambda s, n: {"t1"} if n == 1 else {"t1", "t2"})
        out = rb.judge_sources("p", ["x"], self.TESTS, j, 1, bug_failing=frozenset({"t1"}))
        self.assertEqual(out[0], ("unstable", None))

    def test_the_bug_itself_is_always_judged_twice(self):
        j = FakeJudge(lambda s, n: {"t1"})
        rb.judge_sources("p", ["BAD"], self.TESTS, j, 1, bug_failing=None, always_twice={"BAD"})
        self.assertEqual(j.calls, ["BAD", "BAD"])


class Baseline(unittest.TestCase):
    def test_tests_that_fail_or_flip_on_the_correct_version_are_dropped_not_fatal(self):
        runs = iter([Run(frozenset({"a", "b", "c"}), frozenset({"d"}), frozenset(), "ok"),
                     Run(frozenset({"a", "b", "d"}), frozenset({"c"}), frozenset(), "ok"),
                     Run(frozenset({"a", "b", "c"}), frozenset({"d"}), frozenset(), "ok")])
        tests, why = rb.baseline("p", "src", lambda p, s: next(runs))
        self.assertEqual((tests, why), (frozenset({"a", "b"}), None))

    def test_no_stable_passing_test_excludes_the_bug(self):
        r = Run(frozenset(), frozenset({"a"}), frozenset(), "ok")
        tests, why = rb.baseline("p", "src", lambda p, s: r)
        self.assertIsNone(tests)
        self.assertIn("no test", why)

    def test_a_collect_error_excludes_the_bug(self):
        r = Run(frozenset(), frozenset(), frozenset(), "collect-error")
        self.assertIn("collect-error", rb.baseline("p", "src", lambda p, s: r)[1])


class Capping(unittest.TestCase):
    def test_a_seeded_cap_keeps_order_and_the_same_picks(self):
        items = [f"m{i}" for i in range(50)]
        a = rb.capped(items, 10, 1)
        self.assertEqual(len(a), 10)
        self.assertEqual(a, sorted(a, key=items.index))
        self.assertEqual(a, rb.capped(items, 10, 1))
        self.assertEqual(rb.capped(items, 100, 1), items)
        self.assertEqual(rb.capped(items, None, 1), items)


class Union(unittest.TestCase):
    def test_the_union_drops_a_second_copy_of_the_same_tree(self):
        a = ["def f():\n    return 1\n", "def f():\n    return 2\n"]
        b = ["def f():\n    return  2\n", "def f():\n    return 3\n"]
        self.assertEqual(rb.union([a, b]), [a[0], a[1], b[1]])



class MutatingOnlyTheFunction(unittest.TestCase):
    def test_the_function_alone_is_wrapped_in_a_class_and_put_back(self):
        mini = rb.mini_source(SOURCE, 22, 24)
        self.assertEqual(mini, "class _Scope:\n    def g(self):\n        pass\n        x = 1\n")
        mutated = mini.replace("x = 1", "x = 2")
        self.assertEqual(rb.splice(SOURCE, 22, 24, mutated), SOURCE.replace("x = 1", "x = 2"))

    def test_a_top_level_function_needs_no_wrapper(self):
        mini = rb.mini_source(SOURCE, 4, 9)
        self.assertTrue(mini.startswith("def f(x):\n"))
        self.assertEqual(rb.splice(SOURCE, 4, 9, mini.replace("a - b", "a + b")), SOURCE.replace("a - b", "a + b"))

    def test_a_mutant_that_changes_the_number_of_lines_still_goes_in(self):
        mini = rb.mini_source(SOURCE, 22, 24)
        out = rb.splice(SOURCE, 22, 24, mini.replace("        pass\n", "        pass\n        pass\n"))
        self.assertEqual(out.count("        pass\n"), 2)
        self.assertTrue(out.endswith("    tail = 1\n"))


class TheDeletedStatement(unittest.TestCase):
    GOOD = "def f(a):\n    a.append(1)\n    return a\n\n\ndef g(a):\n    a.append(2)\n    return a\n"

    def test_finds_the_statement_a_bug_deleted_inside_the_scope(self):
        bad = self.GOOD.replace("    a.append(1)\n", "")
        slot = rb.deleted_slot_in(self.GOOD, bad, 1, 3)
        self.assertEqual(slot, rb.quixbugs.deleted_slot(self.GOOD, bad))
        self.assertIsNotNone(slot)

    def test_does_not_look_outside_the_scope(self):
        bad = self.GOOD.replace("    a.append(2)\n", "")
        self.assertIsNone(rb.deleted_slot_in(self.GOOD, bad, 1, 3))
        self.assertIsNotNone(rb.deleted_slot_in(self.GOOD, bad, 6, 8))


class ByProject(unittest.TestCase):
    def row(self, name, coupled, bug_tests=1):
        return {"program": name, "excluded": None, "bug_tests": bug_tests,
                "tools": {t: {"coupled": c} for t, c in zip(rb.TOOLS, coupled)}}

    def test_counts_bugs_and_coupled_bugs_per_project(self):
        rows = [self.row("a/1", (1, 0, 1, 2)), self.row("a/2", (0, 0, 0, 0)), self.row("b/1", (3, 1, 3, 0)),
                {"program": "b/2", "excluded": "x", "tools": {}}, self.row("b/3", (None, None, None, None), 0)]
        got = rb.by_project(rows)
        self.assertEqual(got["a"], {"bugs": 2, "coupled": [1, 0, 1, 1]})
        self.assertEqual(got["b"], {"bugs": 2, "coupled": [1, 1, 1, 0]})

    def test_the_union_time_is_the_sum_of_its_parts(self):
        self.assertEqual(rb.generation_seconds({"rules": 2.0, "model": 3.5, "mutmut": 1.0}, "rules+model"), 5.5)
        self.assertEqual(rb.generation_seconds({"rules": 2.0, "model": 3.5, "mutmut": 1.0}, "mutmut"), 1.0)


class ModelDrafts(unittest.TestCase):
    GOOD = "A = 1\n\n\ndef f(x):\n    y = x + 1\n    return y + 1\n\n\ndef g(x):\n    return x + 1\n"

    def drafts(self, *entries):
        return rb.model_mutants(self.GOOD, [dict(file="m.py", **e) for e in entries], "m.py", 4, 6)

    def test_a_draft_inside_the_fix_function_is_kept(self):
        got = self.drafts({"old": "y = x + 1", "new": "y = x - 1"})
        self.assertEqual(got, [self.GOOD.replace("y = x + 1", "y = x - 1")])

    def test_a_draft_that_edits_a_line_outside_the_function_is_dropped(self):
        self.assertEqual(self.drafts({"old": "A = 1", "new": "A = 2"}), [])
        self.assertEqual(self.drafts({"old": "def g(x):\n    return x + 1", "new": "def g(x):\n    return x"}), [])

    def test_a_draft_whose_old_text_is_not_unique_is_dropped_even_when_its_first_match_is_inside(self):
        self.assertEqual(self.drafts({"old": "x + 1", "new": "x - 1"}), [])

    def test_a_draft_for_another_file_is_dropped(self):
        got = rb.model_mutants(self.GOOD, [{"file": "other.py", "old": "y = x + 1", "new": "y = 0"}], "m.py", 4, 6)
        self.assertEqual(got, [])


class FakeBug:
    """What score_bug needs of a Bug, with a test runner that answers from the text of the source."""
    id, project, target, tests, run_timeout = "p/1", "p", "m.py", ["t.py"], 120.0
    patch = "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n def f(x):\n-    return x - 1\n+    return x + 1\n"
    GOOD = "def f(x):\n    return x + 1\n"
    BAD = "def f(x):\n    return x - 1\n"

    def __init__(self):
        self.notes, self.calls = [], []

    def scoped(self, good):
        return 1, 2

    def judge(self, program, source):
        self.calls.append(source)
        failed = {"x - 1": {"t1"}, "x * 1": {"t1"}, "x + 2": {"t2"}}.get(source.split("return ")[1].strip(), set())
        return Run(frozenset({"t1", "t2", "t3"}) - failed, frozenset(failed), frozenset(), "ok")

    def rules(self, program, good):
        return [self.BAD, self.GOOD.replace("x + 1", "x + 2")], 0.1

    def model(self, program, good):
        return [self.GOOD.replace("x + 1", "x + 2"), self.GOOD.replace("x + 1", "x * 1")], 0.2

    def mutmut(self, program, good):
        return [], 0.0


class ScoringABug(unittest.TestCase):
    def setUp(self):
        self.bug = FakeBug()
        self.row = rb.score_bug(self.bug, FakeBug.GOOD, FakeBug.BAD, 1, None, 1)

    def test_each_tool_and_their_union_are_scored(self):
        made = {t: self.row["tools"][t]["made"] for t in rb.TOOLS}
        self.assertEqual(made, {"rules": 2, "model": 2, "rules+model": 3, "mutmut": 0})

    def test_the_real_bug_is_found_and_coupled_mutants_are_counted(self):
        tl = self.row["tools"]
        self.assertEqual((tl["rules"]["exact"], tl["model"]["exact"]), (1, 0))
        self.assertEqual((tl["rules"]["coupled"], tl["model"]["coupled"], tl["rules+model"]["coupled"]), (1, 1, 2))
        self.assertEqual((self.row["bug_tests"], self.row["tests"], self.row["function"]), (1, 3, "f"))

    def test_the_real_bug_is_run_twice_and_a_repeated_mutant_once(self):
        self.assertEqual(self.bug.calls.count(FakeBug.BAD), 2)
        self.assertEqual(self.bug.calls.count(FakeBug.GOOD.replace("x + 1", "x + 2")), 1)

    def test_the_run_limit_is_never_below_sixty_seconds(self):
        self.assertEqual(self.bug.run_timeout, 60.0)
        self.assertEqual(self.row["run_timeout"], 60.0)


class NestedAndCountlessHunks(unittest.TestCase):
    def test_the_innermost_of_two_nested_functions_is_the_scope(self):
        src = "def outer():\n    x = 1\n    def inner():\n        return 2\n    return inner\n"
        self.assertEqual(rb.scope(src, [4]), (3, 4, "outer.inner"))
        self.assertEqual(rb.scope(src, [2]), (1, 5, "outer"))

    def test_a_hunk_header_without_counts_means_one_line(self):
        add = "--- a/m.py\n+++ b/m.py\n@@ -0,0 +1 @@\n+x\n"
        self.assertEqual(rb.patch_lines(add)["m.py"], [1])
        delete = "--- a/m.py\n+++ b/m.py\n@@ -1 +0,0 @@\n-x\n"
        self.assertEqual(rb.patch_lines(delete)["m.py"], [0])

    def test_two_hunks_without_counts_in_a_row_are_both_read(self):
        two = "--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a\n+b\n@@ -5 +5 @@\n-c\n+d\n"
        self.assertEqual(rb.patch_lines(two)["m.py"], [1, 5])


if __name__ == "__main__":
    unittest.main()
