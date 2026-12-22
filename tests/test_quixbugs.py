"""Tests for benchmark/quixbugs.py: what counts as the known bug, what a test run says about a mutant, bug coupling, and
which programs are left out. Nothing here clones, installs or starts a process: the test runner is a stand-in."""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("quixbugs", os.path.join(ROOT, "benchmark", "quixbugs.py"))
qb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qb)

GOOD = "def gcd(a, b):\n    if b == 0:\n        return a\n    return gcd(b, a % b)\n"
BAD = "def gcd(a, b):\n    if b == 0:\n        return a\n    return gcd(a % b, b)\n"


class SameProgram(unittest.TestCase):
    def test_comments_docstrings_and_layout_do_not_count(self):
        noisy = '"""Doc."""\n' + BAD.replace("    if b", "    # why\n    if  b") + '\n"""\nGCD\n"""\n'
        self.assertEqual(qb.canon(noisy), qb.canon(BAD))

    def test_a_changed_operand_order_counts(self):
        self.assertNotEqual(qb.canon(GOOD), qb.canon(BAD))

    def test_a_function_that_is_only_a_docstring_still_parses(self):
        self.assertEqual(qb.canon('def f():\n    """Doc."""\n'), qb.canon('def f():\n    """Other."""\n'))

    def test_a_pass_written_over_a_statement_is_not_the_same_tree(self):
        self.assertNotEqual(qb.canon("def f(x):\n    pass\n    return x\n"), qb.canon("def f(x):\n    return x\n"))

    def test_broken_source_has_no_canonical_form(self):
        self.assertIsNone(qb.canon("def f(:\n"))

    def test_changed_lines_of_the_bug(self):
        self.assertEqual(qb.changed_lines(GOOD, BAD), 1)
        self.assertEqual(qb.changed_lines(GOOD, GOOD + "x = 1\n"), 1)
        self.assertEqual(qb.changed_lines(GOOD, GOOD), 0)


LOOP = "def walk(n, seen):\n    for m in n:\n        seen.add(m)\n        walk(m, seen)\n    return seen\n"
DELETED = LOOP.replace("        seen.add(m)\n", "")
PASSED_OVER = LOOP.replace("seen.add(m)", "pass")
OTHER_ARGUMENT = LOOP.replace("seen.add(m)", "seen.add(None)")
ELSEWHERE = LOOP.replace("return seen", "return None")


class DeletedStatement(unittest.TestCase):
    def test_the_place_of_the_statement_the_bug_deletes_is_found(self):
        self.assertIsNotNone(qb.deleted_slot(LOOP, DELETED))

    def test_a_bug_that_changes_a_statement_deletes_none(self):
        self.assertIsNone(qb.deleted_slot(GOOD, BAD))

    def test_a_mutant_stands_in_when_it_changes_only_that_statement(self):
        slot = qb.deleted_slot(LOOP, DELETED)
        for mutant, want in ((PASSED_OVER, True), (OTHER_ARGUMENT, True), (ELSEWHERE, False), (LOOP, False),
                             ('"""Doc."""\n' + LOOP, False), ("def f(:\n", False), ("", False),
                             (PASSED_OVER.replace("return seen", "return None"), False)):
            self.assertEqual(qb.in_place_of(LOOP, mutant, slot), want, mutant)

    def test_a_mutant_without_that_many_statements_does_not_stand_in(self):
        good = "a()\nb()\n"
        self.assertFalse(qb.in_place_of(good, "a()\n", qb.deleted_slot(good, "a()\n")))

    def test_a_statement_that_is_the_whole_body_can_be_deleted(self):
        good, bad = "if a:\n    b()\n    c()\nelse:\n    d()\n", "if a:\n    b()\n    c()\n"
        self.assertTrue(qb.in_place_of(good, good.replace("d()", "pass"), qb.deleted_slot(good, bad)))


def run(failed=(), timeouts=(), state="ok", passed=("a", "b", "c")):
    return qb.Run(set(passed) - set(failed) - set(timeouts), set(failed), set(timeouts), state)


class Verdict(unittest.TestCase):
    TESTS = frozenset("abc")

    def test_no_failing_test_survives(self):
        self.assertEqual(qb.verdict(run(), self.TESTS), ("survived", frozenset()))

    def test_a_failing_test_catches_and_names_the_tests(self):
        self.assertEqual(qb.verdict(run(failed="a", timeouts="b"), self.TESTS), ("caught", frozenset("ab")))

    def test_only_tests_that_ran_out_of_time_is_a_timeout(self):
        self.assertEqual(qb.verdict(run(timeouts="b"), self.TESTS), ("timeout", frozenset("b")))

    def test_a_collection_error_fails_every_test(self):
        self.assertEqual(qb.verdict(run(state="collect-error", passed=()), self.TESTS), ("caught", self.TESTS))

    def test_a_run_killed_whole_has_no_known_failing_tests(self):
        self.assertEqual(qb.verdict(run(state="timeout", passed=()), self.TESTS), ("timeout", None))

    def test_a_run_that_said_nothing_has_no_verdict(self):
        self.assertEqual(qb.verdict(run(state="no-report", passed=()), self.TESTS), ("no_verdict", None))

    def test_a_test_that_never_reported_is_no_verdict_not_survived(self):
        self.assertEqual(qb.verdict(run(passed="ab"), self.TESTS), ("no_verdict", None))


class Coupling(unittest.TestCase):
    BUG = frozenset("ab")

    def test_covered_strict_and_identical(self):
        kills = [frozenset("abcd"), frozenset("a"), frozenset("ab"), frozenset(), None]
        self.assertEqual(qb.coupling(self.BUG, kills), {"covered": 2, "coupled": 2, "same": 1})

    def test_a_mutant_that_fails_a_test_the_bug_passes_is_covered_but_not_coupled(self):
        self.assertEqual(qb.coupling(self.BUG, [frozenset("ac")]), {"covered": 1, "coupled": 0, "same": 0})

    def test_a_surviving_mutant_is_not_coupled(self):
        self.assertEqual(qb.coupling(self.BUG, [frozenset()]), {"covered": 0, "coupled": 0, "same": 0})

    def test_chance_of_a_hit_in_a_smaller_sample(self):
        self.assertAlmostEqual(qb.hit_chance(n=4, hits=1, k=2), 0.5)
        self.assertAlmostEqual(qb.hit_chance(n=4, hits=2, k=2), 1 - 1 / 6)
        self.assertEqual(qb.hit_chance(n=4, hits=0, k=4), 0.0)
        self.assertEqual(qb.hit_chance(n=4, hits=1, k=4), 1.0)
        self.assertEqual(qb.hit_chance(n=0, hits=0, k=0), 0.0)


class Judge:
    """A stand-in runner: says what each source does, and counts what it was asked."""

    def __init__(self, table, default=None):
        self.table, self.default, self.asked = table, default, []

    def __call__(self, program, source):
        self.asked.append(source)
        got = self.table.get(source, self.default)
        if isinstance(got, list):
            got = got.pop(0)
        return got


def mutants(*sources):
    return lambda program, source: (list(sources), 1.5)


class Program(unittest.TestCase):
    def compare(self, table, tools=None, good=GOOD, bad=BAD):
        judge = Judge(table, default=run())
        tools = tools or {"bugbait": mutants("m1"), "mutmut": mutants("m2")}
        return qb.compare_program("gcd", good, bad, tools, judge, jobs=1), judge

    def test_a_red_suite_excludes_the_program_and_generates_nothing(self):
        def never(program, source):
            raise AssertionError("generated for an excluded program")
        row, _ = self.compare({GOOD: run(failed="a")}, tools={"bugbait": never, "mutmut": never})
        self.assertEqual(row["excluded"], "tests fail on the correct version (1 of 3)")

    def test_a_slow_test_on_the_correct_version_excludes(self):
        row, _ = self.compare({GOOD: run(timeouts="ab")})
        self.assertEqual(row["excluded"], "tests time out on the correct version (2 of 3)")

    def test_a_suite_that_does_not_run_excludes(self):
        row, _ = self.compare({GOOD: run(state="collect-error", passed=())})
        self.assertEqual(row["excluded"], "the tests do not run on the correct version (collect-error)")

    def test_a_suite_with_nothing_passing_excludes(self):
        row, _ = self.compare({GOOD: run(passed=())})
        self.assertEqual(row["excluded"], "no test runs on the correct version")

    def test_a_suite_that_answers_differently_the_second_time_excludes(self):
        row, _ = self.compare({GOOD: [run(), run(failed="a")]})
        self.assertEqual(row["excluded"], "the correct version's tests are not stable")

    def test_a_generator_that_fails_excludes_the_program_for_both_tools(self):
        def broken(program, source):
            raise qb.StepFailed("generator-crash", "boom")
        row, _ = self.compare({}, tools={"bugbait": mutants("m1"), "mutmut": broken})
        self.assertEqual(row["excluded"], "mutmut: generator-crash: boom")

    def test_each_mutant_is_run_twice_and_a_disagreement_is_unstable(self):
        row, judge = self.compare({BAD: run(failed="a"), "m1": [run(), run(failed="a")]})
        self.assertEqual(judge.asked.count("m2"), 2)
        self.assertEqual(row["tools"]["bugbait"]["unstable"], 1)
        self.assertEqual(row["tools"]["bugbait"]["survived"], 0)
        self.assertEqual(row["tools"]["mutmut"]["survived"], 1)

    def test_the_tools_are_counted_against_the_known_bug(self):
        row, _ = self.compare({BAD: run(failed="ab"), BAD + "# c\n": run(failed="ab"), "x = 1\n": run(failed="c"),
                               "y = 1\n": run(failed="a")},
                              tools={"bugbait": mutants(BAD + "# c\n", "x = 1\n", GOOD),
                                     "mutmut": mutants("y = 1\n", "y = 1\n")})
        self.assertIsNone(row["excluded"])
        self.assertEqual((row["tests"], row["bug_tests"]), (3, 2))
        self.assertEqual(row["bug_lines"], 1)
        bb, mm = row["tools"]["bugbait"], row["tools"]["mutmut"]
        self.assertEqual({k: bb[k] for k in ("made", "caught", "survived", "exact", "coupled", "same", "covered",
                                             "noop", "duplicates", "gen_s")},
                         {"made": 3, "caught": 2, "survived": 1, "exact": 1, "coupled": 1, "same": 1, "covered": 2,
                          "noop": 1, "duplicates": 0, "gen_s": 1.5})
        self.assertEqual((mm["made"], mm["caught"], mm["exact"], mm["coupled"], mm["same"], mm["covered"],
                          mm["duplicates"]), (2, 2, 0, 2, 0, 1, 1))
        # equal budget: 2 mutants each. bugbait has 1 coupled of 3, so a sample of 2 holds it with chance 2/3
        self.assertAlmostEqual(bb["coupled_at_budget"], 2 / 3)
        self.assertEqual(mm["coupled_at_budget"], 1.0)
        self.assertAlmostEqual(bb["exact_at_budget"], 2 / 3)

    def test_a_bug_that_is_only_a_comment_excludes(self):
        row, _ = self.compare({}, bad="# c\n" + GOOD)
        self.assertEqual(row["excluded"], "the buggy version does not parse or does not differ from the correct one")

    def test_only_mutants_that_are_the_bug_count_as_exact(self):
        row, _ = self.compare({}, tools={"bugbait": mutants(BAD, "# c\n" + BAD, "x = 1\n"), "mutmut": mutants()})
        self.assertEqual((row["tools"]["bugbait"]["exact"], row["tools"]["bugbait"]["noop"]), (2, 0))

    def test_a_mutant_that_is_the_original_again_is_counted_as_a_noop(self):
        row, _ = self.compare({BAD: run(failed="a")}, tools={"bugbait": mutants("# c\n" + GOOD), "mutmut": mutants()})
        self.assertEqual(row["tools"]["bugbait"]["noop"], 1)

    def test_a_bug_no_test_sees_leaves_test_coupling_empty(self):
        row, _ = self.compare({})
        self.assertIsNone(row["excluded"])
        self.assertEqual(row["bug_tests"], 0)
        self.assertIsNone(row["tools"]["bugbait"]["coupled"])
        self.assertEqual(row["tools"]["bugbait"]["exact"], 0)

    def test_a_bug_run_without_failing_tests_is_unknown_not_zero(self):
        row, _ = self.compare({BAD: run(state="timeout", passed=())})
        self.assertIsNone(row["bug_tests"])
        self.assertIsNone(row["tools"]["mutmut"]["covered"])


class LikeTheBug(unittest.TestCase):
    def compare(self, table, bugbait, mutmut=(), bad=DELETED):
        judge = Judge(table, default=run())
        return qb.compare_program("walk", LOOP, bad, {"bugbait": mutants(*bugbait), "mutmut": mutants(*mutmut)},
                                  judge, jobs=1)

    def test_a_stand_in_counts_when_it_fails_exactly_the_tests_of_the_bug(self):
        row = self.compare({DELETED: run(failed="ab"), PASSED_OVER: run(failed="ab"), OTHER_ARGUMENT: run(failed="ab"),
                            ELSEWHERE: run(failed="ab")},
                           bugbait=(PASSED_OVER, ELSEWHERE), mutmut=(OTHER_ARGUMENT, DELETED))
        bb, mm = row["tools"]["bugbait"], row["tools"]["mutmut"]
        self.assertEqual((bb["exact"], bb["like"], mm["exact"], mm["like"]), (0, 1, 1, 2))
        self.assertEqual([m["like"] for m in bb["mutants"]], [True, False])

    def test_a_stand_in_that_fails_other_tests_does_not_count(self):
        row = self.compare({DELETED: run(failed="ab"), PASSED_OVER: run(failed="a")}, bugbait=(PASSED_OVER,))
        self.assertEqual(row["tools"]["bugbait"]["like"], 0)

    def test_a_bug_no_test_sees_has_no_stand_in(self):
        row = self.compare({}, bugbait=(PASSED_OVER,))
        self.assertEqual(row["tools"]["bugbait"]["like"], 0)

    def test_without_a_deleted_statement_only_the_bug_itself_counts(self):
        row = self.compare({ELSEWHERE: run(failed="a")}, bugbait=(ELSEWHERE, OTHER_ARGUMENT), bad=ELSEWHERE)
        bb = row["tools"]["bugbait"]
        self.assertEqual((bb["exact"], bb["like"]), (1, 1))

    def test_the_stand_ins_at_an_equal_budget(self):
        row = self.compare({DELETED: run(failed="a"), PASSED_OVER: run(failed="a")},
                           bugbait=(PASSED_OVER, ELSEWHERE), mutmut=(ELSEWHERE,))
        self.assertAlmostEqual(row["tools"]["bugbait"]["like_at_budget"], 0.5)


class CountedOnce(unittest.TestCase):
    def test_a_bug_that_answers_differently_the_second_time_has_unknown_tests(self):
        judge = Judge({BAD: [run(failed="a"), run(failed="b")]}, default=run())
        row = qb.compare_program("gcd", GOOD, BAD, {"bugbait": mutants("m1")}, judge, jobs=1)
        self.assertEqual((row["bug_verdict"], row["bug_tests"]), ("unstable", None))

    def test_only_a_mutant_failing_nothing_but_the_bugs_tests_is_marked_coupled(self):
        judge = Judge({BAD: run(failed="ab"), "m1": run(failed="c"), "m2": run(failed="a")}, default=run())
        row = qb.compare_program("gcd", GOOD, BAD, {"bugbait": mutants("m1", "m2", "m3")}, judge, jobs=1)
        self.assertEqual([m["coupled"] for m in row["tools"]["bugbait"]["mutants"]], [False, True, False])

    def test_a_mutant_with_unknown_failing_tests_is_not_drawn_for_coupling(self):
        judge = Judge({BAD: run(failed="a"), "m1": run(failed="a"), "m2": run(failed="c"),
                       "k": run(state="timeout", passed=())}, default=run())
        row = qb.compare_program("gcd", GOOD, BAD, {"bugbait": mutants("m1", "m2", "k"), "mutmut": mutants("m2", "m2")},
                                 judge, jobs=1)
        # bugbait has 2 mutants with known tests, 1 of them coupled; the smaller set also has 2
        self.assertEqual(row["tools"]["bugbait"]["coupled_at_budget"], 1.0)


class Tables(unittest.TestCase):
    def test_each_figure_lands_in_its_own_cell(self):
        def tool(made, caught, survived, timeout, no_verdict, unstable, covered):
            return {"made": made, "caught": caught, "survived": survived, "timeout": timeout, "no_verdict": no_verdict,
                    "unstable": unstable, "noop": 0, "duplicates": 0, "exact": 0, "like": 0, "coupled": 1, "same": 1,
                    "covered": covered, "gen_s": 1.0, "judge_s": 2.0, "exact_at_budget": 0.0, "like_at_budget": 0.0,
                    "coupled_at_budget": 1.0}
        stand_in = {"bugbait": {"like": 1, "like_at_budget": 0.5}, "mutmut": {"exact": 1, "exact_at_budget": 0.25}}
        rows = [{"program": "p", "excluded": None, "tests": 9, "bug_tests": 7, "bug_lines": 1,
                 "tools": {"bugbait": {**tool(20, 11, 4, 2, 1, 2, 5), **stand_in["bugbait"]},
                           "mutmut": {**tool(10, 7, 2, 1, 0, 0, 6), **stand_in["mutmut"]}}},
                {"program": "node", "excluded": "no unit tests", "tools": {}}]
        text = qb.render({"run": {"date": "d", "environment": {"python": "3"}}, "programs": rows})
        for line in ("| python | 3 |", "## Totals over 1 programs", "| mutants made | 20 | 10 |",
                     "| caught | 11 | 7 |", "| survived | 4 | 2 |", "| timeout | 2 | 1 |",
                     "| no verdict or unstable | 3 | 0 |", "| caught / made | 55.0% | 70.0% |",
                     "| bug-failing tests that some mutant also fails | 5 of 7 | 6 of 7 |",
                     "| p | 1 / 7 / 9 | 20/10 | 11/7 | 4/2 | 2/1 | 0/1 | 1/1 | 5/6 | 1.00/1.00 | 2.0/2.0 |",
                     "| node | no unit tests |"):
            self.assertIn(line + "\n", text)
        self.assertIn("| programs where a mutant is the known bug | 0 of 1 | 1 of 1 |\n"
                      "| ... expected at an equal mutant budget | 0.0 | 0.2 |\n"
                      "| ... which | none | p |\n"
                      "| ... or stands in for the deleted statement and fails the same tests | 1 of 1 | 0 of 1 |\n"
                      "| ... expected at an equal mutant budget | 0.5 | 0.0 |\n"
                      "| ... which | p | none |\n", text)


class Generators(unittest.TestCase):
    """Runner around a generator process that is not started: `bench.run` is a stand-in."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(tmp.name, "repo")
        for name in ("conftest.py", "python_testcases/t.py", "json_testcases/t.json", "correct_python_programs/gcd.py"):
            os.makedirs(os.path.dirname(os.path.join(repo, name)), exist_ok=True)
            qb.write(os.path.join(repo, name), "")
        self.runner = qb.Runner(qb.bench.Ctx(os.path.join(tmp.name, "work"), tmp.name, jobs=1), repo, 1, 30)
        os.makedirs(self.runner.tmp, exist_ok=True)

    def process(self, rc=0, out="", writes=None, timed_out=False):
        def fake(cmd, cwd=None, env=None, timeout=None):
            if writes is not None:
                path = env.get("QB_OUTCOMES") if "pytest" in cmd else cmd[-1]
                qb.write(path, json.dumps(writes))
            return mock.Mock(rc=rc, out=out, secs=0.5, timed_out=timed_out)
        return mock.patch.object(qb.bench, "run", fake)

    def test_bugbait_with_nothing_to_mutate_makes_no_mutant(self):
        with self.process(rc=1):
            self.assertEqual(self.runner.bugbait("gcd", GOOD), ([], 0.5))

    def test_a_batch_entry_that_does_not_apply_is_a_generator_failure(self):
        with self.process(writes=[{"line": 1, "old": "not there", "new": "x"}]):
            with self.assertRaisesRegex(qb.StepFailed, "does not apply"):
                self.runner.bugbait("gcd", GOOD)

    def test_a_generator_that_exits_badly_fails(self):
        for tool in (self.runner.bugbait, self.runner.mutmut):
            with self.process(rc=2, out="boom", writes=[]):
                with self.assertRaisesRegex(qb.StepFailed, "exit 2: boom"):
                    tool("gcd", GOOD)

    def test_a_test_run_that_exits_badly_has_no_report(self):
        said = {"collect_error": False, "passed": ["a"], "failed": [], "timeouts": []}
        for rc, state in ((0, "ok"), (1, "ok"), (2, "no-report")):
            with self.process(rc=rc, writes=said):
                self.assertEqual(self.runner.judge("gcd", GOOD).state, state)

    def test_test_runs_order_sets_the_same_way_every_time(self):
        self.assertEqual(self.runner.env["PYTHONHASHSEED"], "0")


class Load(unittest.TestCase):
    def test_it_waits_while_the_box_is_busier_than_the_limit(self):
        with mock.patch.object(qb.os, "getloadavg", side_effect=[(30, 0, 0), (30, 0, 0), (25, 0, 0), (25, 0, 0),
                                                                (24, 0, 0)]), \
                mock.patch.object(qb.time, "sleep") as sleep, contextlib.redirect_stderr(io.StringIO()):
            qb.wait_for_load()
        self.assertEqual(sleep.call_count, 2)


class Main(unittest.TestCase):
    """main() with the clone, the install and the processes stood in for."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = os.path.join(tmp.name, "work")
        self.asked = []
        asked = self.asked

        class Runner:
            def __init__(self, *_):
                pass

            def judge(self, program, source):
                return run()

            def bugbait(self, program, source):
                asked.append((program, "bugbait"))
                return [], 0.0

            def mutmut(self, program, source):
                asked.append((program, "mutmut"))
                return [], 0.0

        def clone(pin, ctx, repo):
            for name in ("python_testcases/test_a.py", "python_testcases/test_b.py", "correct_python_programs/a.py",
                         "correct_python_programs/b.py", "correct_python_programs/node.py", "python_programs/a.py",
                         "python_programs/b.py"):
                os.makedirs(os.path.dirname(os.path.join(repo, name)), exist_ok=True)
                qb.write(os.path.join(repo, name), BAD if name.startswith("python_programs") else GOOD)
            return "sha"

        for patch in (mock.patch.object(qb, "Runner", Runner), mock.patch.object(qb.bench, "step_clone", clone),
                      mock.patch.object(qb.bench, "step_install"), mock.patch.object(qb, "wait_for_load"),
                      mock.patch.object(qb.bench, "run", return_value=mock.Mock(out=""))):
            patch.start()
            self.addCleanup(patch.stop)

    def main(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(qb.main(["--workdir", self.work, *args]), 0)
        return json.loads(qb.read(os.path.join(self.work, "results.json")))["programs"]

    def test_the_tools_take_turns_to_go_first_and_untested_files_are_listed(self):
        rows = self.main()
        self.assertEqual(self.asked, [("a", "bugbait"), ("a", "mutmut"), ("b", "mutmut"), ("b", "bugbait")])
        self.assertEqual([(r["program"], r["excluded"]) for r in rows],
                         [("a", None), ("b", None), ("node", "no unit tests")])

    def test_chosen_programs_are_the_only_rows(self):
        self.assertEqual([r["program"] for r in self.main("--programs", "b")], ["b"])

    def test_a_work_directory_with_something_in_it_is_refused(self):
        os.makedirs(os.path.join(self.work, "old"))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            qb.main(["--workdir", self.work])


class Totals(unittest.TestCase):
    def test_sums_leave_out_excluded_programs_and_bugs_without_failing_tests(self):
        def tool(made, exact, coupled, covered):
            return {"made": made, "caught": made, "survived": 0, "timeout": 0, "no_verdict": 0, "unstable": 0,
                    "noop": 0, "duplicates": 0, "exact": exact, "coupled": coupled, "same": coupled, "covered": covered,
                    "gen_s": 1.0, "judge_s": 2.0, "exact_at_budget": float(exact > 0),
                    "coupled_at_budget": None if coupled is None else float(coupled > 0)}
        rows = [{"program": "a", "excluded": None, "tests": 5, "bug_tests": 3, "tools": {"bugbait": tool(2, 1, 2, 3)}},
                {"program": "d", "excluded": None, "tests": 4, "bug_tests": 4, "tools": {"bugbait": tool(1, 0, 1, 4)}},
                {"program": "b", "excluded": None, "tests": 4, "bug_tests": 0, "tools": {"bugbait": tool(4, 0, None, None)}},
                {"program": "c", "excluded": "no unit tests", "tools": {}}]
        for row, like, at_budget in zip(rows, (2, 1, 0), (1.0, 0.25, 0.0)):
            row["tools"]["bugbait"].update(like=like, like_at_budget=at_budget)
        t = qb.totals(rows, "bugbait")
        self.assertEqual((t["programs"], t["made"], t["gen_s"], t["judge_s"]), (3, 7, 3.0, 6.0))
        self.assertEqual((t["exact_programs"], t["bug_test_programs"], t["coupled_programs"], t["same_programs"]),
                         (1, 2, 2, 2))
        self.assertEqual((t["covered"], t["bug_tests"]), (7, 7))
        self.assertEqual((t["exact_at_budget"], t["coupled_at_budget"]), (1.0, 2.0))
        # where the bug fails every test, any caught mutant is coupled: counted apart
        self.assertEqual((t["partial_programs"], t["partial_coupled"], t["partial_same"],
                          t["partial_coupled_at_budget"]), (1, 1, 1, 1.0))
        self.assertEqual(t["exact_in"], ["a"])
        self.assertEqual((t["like_programs"], t["like_in"], t["like_at_budget"]), (2, ["a", "d"], 1.25))


if __name__ == "__main__":
    unittest.main()
