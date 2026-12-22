"""The parts of benchmark/quixbugs.py that need a real process: the pytest plugin that says which tests failed, and the
runner around it, on a tiny tree laid out like QuixBugs. Needs pytest."""
import importlib.util
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("quixbugs", os.path.join(ROOT, "benchmark", "quixbugs.py"))
qb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qb)

HAVE_PYTEST = importlib.util.find_spec("pytest") is not None
if not HAVE_PYTEST and os.environ.get("REQUIRE_PYTEST"):
    raise RuntimeError("REQUIRE_PYTEST is set and pytest is not installed")

CONFTEST = """import pytest


def pytest_addoption(parser):
    parser.addoption("--correct", action="store_true")


def pytest_configure(config):
    pytest.use_correct = config.getoption("--correct")
"""
TEST = """import pytest

if pytest.use_correct:
    from correct_python_programs.half import half


@pytest.mark.parametrize("n,want", [(2, 1), (4, 2), (0, 0)])
def test_half(n, want):
    assert half(n) == want
"""
ID = "python_testcases/test_half.py::test_half"


@unittest.skipUnless(HAVE_PYTEST, "pytest is not installed")
class RealRuns(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(tmp.name, "repo")
        for name, text in (("conftest.py", CONFTEST), ("python_testcases/test_half.py", TEST),
                           ("json_testcases/half.json", ""), ("correct_python_programs/half.py", "")):
            os.makedirs(os.path.dirname(os.path.join(repo, name)), exist_ok=True)
            qb.write(os.path.join(repo, name), text)
        ctx = qb.bench.Ctx(os.path.join(tmp.name, "work"), tmp.name, jobs=1)
        self.runner = qb.Runner(ctx, repo, test_timeout=1, run_timeout=30)
        self.runner.python = sys.executable

    def judge(self, body):
        return self.runner.judge("half", "def half(n):\n" + body)

    def test_which_tests_fail_is_named(self):
        got = self.judge("    return 1 if n == 2 else n\n")
        self.assertEqual((got.state, got.passed, got.failed, got.timeouts),
                         ("ok", {ID + "[2-1]", ID + "[0-0]"}, {ID + "[4-2]"}, set()))

    def test_a_looping_test_is_a_timeout_and_the_others_still_run(self):
        got = self.judge("    while n == 4:\n        pass\n    return n // 2\n")
        self.assertEqual((got.timeouts, got.passed, got.failed),
                         ({ID + "[4-2]"}, {ID + "[2-1]", ID + "[0-0]"}, set()))

    def test_a_test_that_ran_out_of_time_is_not_passed_even_if_the_code_swallows_that(self):
        got = self.judge("    try:\n        while n == 4:\n            pass\n    except BaseException:\n        pass\n"
                         "    return n // 2\n")
        self.assertEqual((got.timeouts, got.passed), ({ID + "[4-2]"}, {ID + "[2-1]", ID + "[0-0]"}))

    def test_a_mutant_that_asks_for_too_much_memory_fails(self):
        got = self.judge("    bytes(3 << 30) if n == 4 else None\n    return n // 2\n")
        self.assertEqual(got.failed, {ID + "[4-2]"})

    def test_a_module_that_does_not_import_is_a_collection_error(self):
        self.assertEqual(self.judge("    return (\n").state, "collect-error")

    def test_a_run_that_outlives_its_limit_is_killed(self):
        self.runner.run_timeout = 0.5
        self.assertEqual(self.judge("    while True:\n        pass\n").state, "timeout")

    def suite(self, body):
        qb.write(os.path.join(self.runner.repo, "python_testcases", "test_half.py"), "import time\n\nimport pytest\n" + body)
        return self.runner.judge("half", "")

    def test_an_error_in_setup_or_teardown_fails_the_test(self):
        got = self.suite("""

@pytest.fixture
def broken_setup():
    raise RuntimeError


@pytest.fixture
def broken_teardown():
    yield
    raise RuntimeError


def test_a(broken_setup):
    pass


def test_b(broken_teardown):
    pass
""")
        name = "python_testcases/test_half.py::"
        self.assertEqual((got.passed, got.failed), (set(), {name + "test_a", name + "test_b"}))

    def test_the_time_limit_ends_with_the_test_call(self):
        self.runner.env["QB_TEST_TIMEOUT"] = "0.2"
        got = self.suite("""

@pytest.fixture
def slow_teardown():
    yield
    time.sleep(0.4)


def test_a(slow_teardown):
    pass
""")
        self.assertEqual((len(got.passed), got.failed, got.timeouts), (1, set(), set()))


if __name__ == "__main__":
    unittest.main()
