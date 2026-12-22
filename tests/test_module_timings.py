"""bugbait/module_timings keeps each test module's last wall times (a test runner records them) and decides
which mutation suites are light: every module the command runs measured under 10 s on each of its last 3 runs. A light
suite skips the heavy-job lock (bin/mutate-job); anything slower, unmeasured or not understood still queues on it."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bugbait import module_timings as mt  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "run_all-timings.json")

    def put(self, data):
        with open(self.path, "w") as fh:
            json.dump(data, fh)


class Record(Base):
    def test_each_module_keeps_its_last_three_times_newest_last(self):
        for secs in (1.0, 2.0, 3.0, 4.0):
            self.assertIsNone(mt.record(self.path, {"test_a": secs}))
        self.assertEqual(mt.load(self.path), {"test_a": [2.0, 3.0, 4.0]})

    def test_a_record_adds_to_other_modules_without_touching_them(self):
        mt.record(self.path, {"test_a": 1.0})
        mt.record(self.path, {"test_b": 20.0})
        self.assertEqual(mt.load(self.path), {"test_a": [1.0], "test_b": [20.0]})

    def test_a_file_that_cannot_be_written_is_said_not_raised(self):
        open(self.path, "w").close()      # a file where the directory must go
        got = mt.record(os.path.join(self.path, "under-a-file"), {"test_a": 1.0})
        self.assertIn("could not record", got)

    def test_a_malformed_file_reads_as_nothing_measured_and_is_rewritten(self):
        with open(self.path, "w") as fh:
            fh.write("{not json")
        self.assertEqual(mt.load(self.path), {})
        mt.record(self.path, {"test_a": 1.0})
        self.assertEqual(mt.load(self.path), {"test_a": [1.0]})

    def test_entries_that_are_not_lists_of_numbers_are_dropped(self):
        self.put({"test_a": "fast", "test_b": [1, "x"], "test_c": [1.5], "test_d": [True, 1.0]})
        self.assertEqual(mt.load(self.path), {"test_c": [1.5]})

    def test_a_run_too_quick_to_register_still_counts(self):
        self.put({"test_a": [0, 0.0, 0]})
        self.assertEqual(mt.load(self.path), {"test_a": [0.0, 0.0, 0.0]})

    def test_a_missing_file_is_nothing_measured(self):
        self.assertEqual(mt.load(self.path), {})
        self.assertEqual(mt.load(None), {})


class LightRule(unittest.TestCase):
    def test_three_runs_all_under_ten_seconds_is_light(self):
        self.assertTrue(mt.light([9.9, 0.5, 3.0]))

    def test_fewer_than_three_runs_is_not_light(self):
        self.assertFalse(mt.light([1.0, 1.0]))
        self.assertFalse(mt.light([]))
        self.assertFalse(mt.light(None))

    def test_one_slow_run_among_the_last_three_is_not_light(self):
        for times in ([12.0, 1.0, 1.0], [1.0, 12.0, 1.0], [1.0, 1.0, 12.0]):
            with self.subTest(times=times):
                self.assertFalse(mt.light(times))

    def test_ten_seconds_exactly_is_not_under_ten(self):
        self.assertFalse(mt.light([1.0, 1.0, 10.0]))

    def test_only_the_last_three_count(self):
        self.assertTrue(mt.light([50.0, 1.0, 1.0, 1.0]))


class ModulesOf(unittest.TestCase):
    def test_the_forms_mutation_batches_use(self):
        cases = {
            "python3 -m unittest tests.test_needs": ["test_needs"],
            "python3 -m unittest tests.test_a tests.test_b": ["test_a", "test_b"],
            "python3 -m unittest -v tests.test_a.Class.test_one": ["test_a"],
            "PYTHONPATH=tests python3 -m unittest test_hunt": ["test_hunt"],
            "python3 tests/test_builder_fallback_proxy.py": ["test_builder_fallback_proxy"],
            "python -m unittest tests/test_x.py": ["test_x"],
        }
        for cmd, want in cases.items():
            with self.subTest(cmd=cmd):
                self.assertEqual(mt.modules_of(cmd), want)

    def test_an_argv_list_and_sh_dash_c_are_read_the_same(self):
        self.assertEqual(mt.modules_of(["python3", "-m", "unittest", "tests.test_a"]), ["test_a"])
        self.assertEqual(mt.modules_of(["sh", "-c", "python3 -m unittest tests.test_a"]), ["test_a"])

    def test_anything_else_is_not_understood(self):
        for cmd in ["npx jest tests/tracking", "node_modules/.bin/vitest run", "sh -c 'cd ts && npm test'",
                    "python3 -m unittest tests.test_a; sleep 60", "python3 -m unittest tests.test_a && make",
                    "python3 -m unittest discover -s tests", "python3 -m unittest", "python3 -m pytest tests/test_a.py",
                    "REQUIRE_SANDBOX=1 python3 -m unittest tests.test_a", "python3 tests/run_all.py",
                    "python3 -m unittest $(ls tests)", "python3 -m unittest tests.test_a | tee x", "",
                    "python3 -m unittest 'tests.test_a", None, ["npx", "jest"], 42]:
            with self.subTest(cmd=cmd):
                self.assertIsNone(mt.modules_of(cmd))


    def test_only_a_well_formed_python_command_is_understood(self):
        for cmd in [["npx", "jest", "python3 -m unittest tests.test_a"],   # three words, but not `sh -c`
                    ["python3", 1],                                        # an argv entry that is not text
                    "python3 -m unittest tests.test_a\ntests.test_b",      # two lines are two shell commands
                    "npx -m unittest tests.test_a",                        # not python
                    "PYTHONPATH=tests"]:                                   # a setting and no command
            with self.subTest(cmd=cmd):
                self.assertIsNone(mt.modules_of(cmd))


class Lane(Base):
    def test_a_command_whose_modules_are_all_light_is_light(self):
        self.put({"test_a": [1.0, 2.0, 1.5], "test_b": [3.0, 3.0, 3.0]})
        light, why = mt.lane(["python3 -m unittest tests.test_a tests.test_b"], self.path)
        self.assertTrue(light, why)
        self.assertIn("test_a", why)

    def test_a_slow_module_makes_the_command_heavy_and_says_which(self):
        self.put({"test_a": [1.0, 1.0, 1.0], "test_slow": [1.0, 1.0, 30.0]})
        light, why = mt.lane(["python3 -m unittest tests.test_a tests.test_slow"], self.path)
        self.assertFalse(light)
        self.assertIn("test_slow", why)

    def test_an_unmeasured_module_makes_the_command_heavy(self):
        self.put({"test_a": [1.0, 1.0, 1.0]})
        light, why = mt.lane(["python3 -m unittest tests.test_a tests.test_new"], self.path)
        self.assertFalse(light)
        self.assertIn("test_new", why)

    def test_light_modules_that_together_take_ten_seconds_or_more_are_heavy(self):
        self.put({"test_a": [6.0, 6.0, 6.0], "test_b": [5.0, 5.0, 5.0]})
        light, why = mt.lane(["python3 -m unittest tests.test_a tests.test_b"], self.path)
        self.assertFalse(light, why)

    def test_light_modules_that_together_take_exactly_ten_seconds_are_heavy(self):
        self.put({"test_a": [5.0, 5.0, 5.0], "test_b": [5.0, 5.0, 5.0]})
        light, why = mt.lane(["python3 -m unittest tests.test_a tests.test_b"], self.path)
        self.assertFalse(light, why)

    def test_every_command_of_the_batch_must_be_light(self):
        self.put({"test_a": [1.0, 1.0, 1.0]})
        self.assertTrue(mt.lane(["python3 -m unittest tests.test_a", "python3 tests/test_a.py"], self.path)[0])
        self.assertFalse(mt.lane(["python3 -m unittest tests.test_a", "npx jest x"], self.path)[0])

    def test_no_command_or_no_file_is_heavy(self):
        self.put({"test_a": [1.0, 1.0, 1.0]})
        self.assertFalse(mt.lane([], self.path)[0])
        light, why = mt.lane(["python3 -m unittest tests.test_a"], None)
        self.assertFalse(light)
        self.assertIn("no module timings", why)


class PathFor(unittest.TestCase):
    def test_the_env_names_the_file_and_off_turns_the_lane_off(self):
        old = os.environ.get("RUN_ALL_TIMINGS")
        self.addCleanup(lambda: os.environ.pop("RUN_ALL_TIMINGS", None) if old is None else os.environ.update(RUN_ALL_TIMINGS=old))
        os.environ["RUN_ALL_TIMINGS"] = "/x/t.json"
        self.assertEqual(mt.path_for("/anywhere"), "/x/t.json")
        os.environ["RUN_ALL_TIMINGS"] = "off"
        self.assertIsNone(mt.path_for("/anywhere"))

    def test_without_the_env_it_is_beside_run_all_results_in_the_common_git_dir(self):
        old = os.environ.pop("RUN_ALL_TIMINGS", None)
        if old is not None:
            self.addCleanup(os.environ.update, RUN_ALL_TIMINGS=old)
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            got = mt.path_for(d)
            self.assertEqual(got, os.path.join(os.path.realpath(d), ".git", mt.FILE))
            self.assertIsNone(mt.path_for(os.path.join(d, "missing")))

    def test_a_failed_or_silent_git_is_no_file(self):
        old = os.environ.pop("RUN_ALL_TIMINGS", None)
        if old is not None:
            self.addCleanup(os.environ.update, RUN_ALL_TIMINGS=old)
        for code, out in ((128, "/somewhere/.git\n"), (0, "\n")):
            with self.subTest(code=code, out=out):
                done = subprocess.CompletedProcess([], code, stdout=out, stderr="")
                with mock.patch.object(mt.subprocess, "run", return_value=done):
                    self.assertIsNone(mt.path_for("/anywhere"))


if __name__ == "__main__":
    unittest.main()
