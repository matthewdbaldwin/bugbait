"""mutate --batch with MUTATE_VERDICT_CACHE=DIR: a verdict stored for the same file content, mutant, command and test
tree is reused, and any change to one of them runs the mutation again. Off unless the variable is set."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import git_scrub  # noqa: E402
git_scrub.scrub()

MUTATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "mutate")


class VerdictCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(os.path.join(self.repo, "tests"))
        self.cache = os.path.join(self.tmp.name, "cache")
        self.log = os.path.join(self.tmp.name, "runs.log")
        self.write("code.txt", "alpha\nbeta\n")
        self.write("tests/check.sh", "grep -q alpha code.txt\n")
        subprocess.run(["git", "init", "-q", self.repo], check=True)

    def write(self, rel, text):
        with open(os.path.join(self.repo, rel), "w") as fh:
            fh.write(text)

    def runs(self):
        if not os.path.exists(self.log):
            return 0
        with open(self.log) as fh:
            return len(fh.read().split())

    def batch(self, entries, script="sh tests/check.sh", cache=True, cwd=None, worker=None, role=None):
        spec = os.path.join(self.tmp.name, "batch.json")
        with open(spec, "w") as fh:
            json.dump(entries, fh)
        env = {k: v for k, v in os.environ.items() if k not in ("MUTATE_VERDICT_CACHE", "MUTATE_SHARD_ROLE")}
        if role is not None:
            env["MUTATE_SHARD_ROLE"] = role       # what a --shards run gives its workers: "shard", or "recheck" for the serial re-check
        if cache:
            env["MUTATE_VERDICT_CACHE"] = self.cache
        if worker is not None:
            env["MUTBOX_WORKER"] = str(worker)
        cmd = ["sh", "-c", f"echo run >> {self.log}; {script}"]
        return subprocess.run([sys.executable, MUTATE, "--batch", spec, "--", *cmd], text=True, capture_output=True, timeout=60,
                              cwd=cwd or self.repo, env=env)

    def entries(self):
        f = os.path.join(self.repo, "code.txt")
        return [{"file": f, "old": "alpha", "new": "ALPHA"}, {"file": f, "old": "beta", "new": "BETA"}]

    def test_the_second_identical_run_reuses_every_verdict_and_runs_only_the_baseline(self):
        first = self.batch(self.entries())
        self.assertEqual(self.runs(), 4, first.stdout + first.stderr)      # baseline + 2 mutations + 1 rerun of the catch
        self.assertIn("1/2 CAUGHT", first.stdout)
        self.assertIn("2/2 SURVIVED", first.stdout)
        self.assertNotIn("cached", first.stdout)
        second = self.batch(self.entries())
        self.assertEqual(self.runs(), 5, second.stdout + second.stderr)   # only the baseline again
        self.assertRegex(second.stdout, r"1/2 CAUGHT .*\(exit 1; cached\)")
        self.assertRegex(second.stdout, r"2/2 SURVIVED .*\(cached\)")
        self.assertIn("1 caught, 1 survived, 0 not run", second.stdout)
        self.assertEqual(second.returncode, first.returncode)

    def test_a_changed_test_file_runs_the_mutations_again(self):
        self.batch(self.entries())
        self.write("tests/check.sh", "grep -q alpha code.txt && grep -q beta code.txt\n")
        r = self.batch(self.entries())
        self.assertNotIn("cached", r.stdout)
        self.assertEqual(self.runs(), 9)       # 4 + baseline + 2 mutations + 2 reruns
        self.assertIn("2 caught, 0 survived, 0 not run", r.stdout)       # the stronger test now catches the second mutant too

    def test_a_change_to_a_file_that_is_not_a_test_leaves_the_verdicts_reusable(self):
        self.batch(self.entries())
        self.write("notes.md", "unrelated\n")
        r = self.batch(self.entries())
        self.assertRegex(r.stdout, r"1/2 CAUGHT .*cached")
        self.assertEqual(self.runs(), 5)

    def test_a_test_file_named_by_pattern_outside_a_test_directory_counts_as_a_test(self):
        for name in ("a.test.js", "b.spec.ts", "test_c.py", "d_test.go"):
            with self.subTest(name=name):
                self.write(name, "one\n")
                self.batch(self.entries())
                self.write(name, "two\n")
                r = self.batch(self.entries())
                self.assertNotIn("cached", r.stdout)
                os.remove(os.path.join(self.repo, name))
                for f in os.listdir(self.cache):
                    os.remove(os.path.join(self.cache, f))

    def test_a_changed_source_line_runs_the_mutations_again(self):
        self.batch(self.entries())
        self.write("code.txt", "alpha\nbeta\ngamma\n")
        r = self.batch(self.entries())
        self.assertNotIn("cached", r.stdout)
        self.assertEqual(self.runs(), 8)

    def test_a_changed_mutant_runs_again_and_the_unchanged_one_is_reused(self):
        self.batch(self.entries())
        es = self.entries()
        es[1]["new"] = "bEta"
        r = self.batch(es)
        self.assertRegex(r.stdout, r"1/2 CAUGHT .*cached")
        self.assertNotRegex(r.stdout, r"2/2 SURVIVED .*cached")
        self.assertEqual(self.runs(), 4 + 1 + 1)       # baseline + the one changed mutant

    def test_replacing_every_occurrence_is_a_different_mutant_from_replacing_the_first(self):
        self.write("code.txt", "x\nx\n")
        f = os.path.join(self.repo, "code.txt")
        script = "test $(grep -c x code.txt) -ge 1"        # one x left passes, none left fails
        first = self.batch([{"file": f, "old": "x", "new": "y", "line": 1}], script=script)
        self.assertIn("1 survived", first.stdout)
        every = self.batch([{"file": f, "old": "x", "new": "y", "all": True}], script=script)
        self.assertIn("1 caught", every.stdout)
        self.assertNotIn("cached", every.stdout)

    def test_the_same_text_on_another_line_is_a_different_mutant(self):
        self.write("code.txt", "x\nx\n")
        f = os.path.join(self.repo, "code.txt")
        script = "head -1 code.txt | grep -q x"           # only the first line is checked
        one = self.batch([{"file": f, "old": "x", "new": "y", "line": 1}], script=script)
        self.assertIn("1 caught", one.stdout)
        two = self.batch([{"file": f, "old": "x", "new": "y", "line": 2}], script=script)
        self.assertIn("1 survived", two.stdout)
        self.assertNotIn("cached", two.stdout)

    def test_a_shard_worker_stores_no_survivor_because_the_serial_recheck_would_read_it_back(self):
        self.batch(self.entries(), worker=2)
        r = self.batch(self.entries())
        self.assertRegex(r.stdout, r"1/2 CAUGHT .*cached")             # a catch is stored by a worker
        self.assertNotRegex(r.stdout, r"2/2 SURVIVED .*cached")         # a survivor is not: a disturbed worker can be wrong
        self.assertIn("1 caught, 1 survived", r.stdout)

    def test_the_serial_recheck_worker_and_a_plain_run_do_store_a_survivor(self):
        self.batch(self.entries(), worker=0)
        r = self.batch(self.entries())
        self.assertRegex(r.stdout, r"2/2 SURVIVED .*\(cached\)")

    def test_shard_worker_zero_stores_no_survivor_either(self):
        # it shares its number with the serial re-check, so the number alone cannot say which one is running
        self.batch(self.entries(), worker=0, role="shard")
        r = self.batch(self.entries())
        self.assertRegex(r.stdout, r"1/2 CAUGHT .*cached")
        self.assertNotRegex(r.stdout, r"2/2 SURVIVED .*cached")

    def test_the_serial_recheck_reads_nothing_from_the_cache(self):
        self.batch(self.entries())
        before = self.runs()
        r = self.batch(self.entries(), worker=0, role="recheck")
        self.assertNotIn("cached", r.stdout)                # it is there to run: a stored catch may be a shard's, made under load
        self.assertIn("1 caught, 1 survived, 0 not run", r.stdout)
        self.assertEqual(self.runs(), before + 4)           # the baseline, both mutants, and the catch's unchanged rerun

    def test_a_stored_catch_by_the_timeout_is_not_read(self):
        # mutate never stores one; an entry that says so (another version's, a hand edit) would skip the re-check of a timeout catch
        self.batch(self.entries())
        for name in os.listdir(self.cache):
            path = os.path.join(self.cache, name)
            with open(path) as fh:
                got = json.load(fh)
            if got["kind"] == "CAUGHT":
                with open(path, "w") as fh:
                    json.dump({"kind": "CAUGHT", "exit": 124}, fh)
        r = self.batch(self.entries())
        self.assertRegex(r.stdout, r"1/2 CAUGHT [^\n]*\(exit 1\)")          # run again, and caught for what it is
        self.assertRegex(r.stdout, r"2/2 SURVIVED .*\(cached\)")            # the entry beside it is still read
        self.assertNotIn("exit 124", r.stdout)

    def test_the_serial_recheck_stores_the_survivor_it_ran(self):
        self.batch(self.entries(), worker=0, role="recheck")
        r = self.batch(self.entries())
        self.assertRegex(r.stdout, r"2/2 SURVIVED .*\(cached\)")

    def test_the_same_bytes_in_another_file_is_a_different_mutant(self):
        self.write("other.txt", "alpha\nbeta\n")
        a = [{"file": os.path.join(self.repo, "code.txt"), "old": "beta", "new": "BETA"}]
        b = [{"file": os.path.join(self.repo, "other.txt"), "old": "beta", "new": "BETA"}]
        self.batch(a)
        r = self.batch(b)
        self.assertNotIn("cached", r.stdout)

    def test_a_test_configuration_file_counts_as_part_of_the_tests(self):
        for name in ("conftest.py", "pytest.ini", "package.json", "jest.config.js", "vitest.config.ts", "vite.config.mjs", "setup.cfg", "tox.ini", "pyproject.toml"):
            with self.subTest(name=name):
                self.write(name, "one\n")
                self.batch(self.entries())
                self.write(name, "two\n")
                r = self.batch(self.entries())
                self.assertNotIn("cached", r.stdout)
                os.remove(os.path.join(self.repo, name))
                for f in os.listdir(self.cache):
                    os.remove(os.path.join(self.cache, f))

    def test_a_changed_command_runs_the_mutations_again(self):
        self.batch(self.entries())
        r = self.batch(self.entries(), script="sh tests/check.sh; true")
        self.assertNotIn("cached", r.stdout)
        self.assertEqual(self.runs(), 7)

    def test_without_the_variable_nothing_is_stored_or_reused(self):
        self.batch(self.entries(), cache=False)
        r = self.batch(self.entries(), cache=False)
        self.assertNotIn("cached", r.stdout)
        self.assertEqual(self.runs(), 8)
        self.assertFalse(os.path.exists(self.cache))

    def test_a_catch_by_the_timeout_is_not_stored(self):
        spec = os.path.join(self.tmp.name, "batch.json")
        with open(spec, "w") as fh:
            json.dump(self.entries()[:1], fh)
        hang = "if grep -q ALPHA code.txt; then sleep 30; fi"      # only the mutant hangs: the baseline is the unchanged file
        cmd = ["sh", "-c", f"echo run >> {self.log}; {hang}"]
        env = {**os.environ, "MUTATE_VERDICT_CACHE": self.cache}
        for _ in range(2):
            r = subprocess.run([sys.executable, MUTATE, "--timeout", "1", "--batch", spec, "--", *cmd], text=True, capture_output=True,
                               timeout=60, cwd=self.repo, env=env)
            self.assertIn("(exit 124)", r.stdout)
            self.assertNotIn("cached", r.stdout)

    def test_a_catch_by_the_timeout_is_not_rerun(self):
        spec = os.path.join(self.tmp.name, "batch.json")
        with open(spec, "w") as fh:
            json.dump(self.entries()[:1], fh)
        cmd = ["sh", "-c", f"echo run >> {self.log}; if grep -q ALPHA code.txt; then sleep 30; fi"]
        r = subprocess.run([sys.executable, MUTATE, "--timeout", "1", "--batch", spec, "--", *cmd], text=True, capture_output=True,
                           timeout=60, cwd=self.repo)
        self.assertRegex(r.stdout, r"1/1 CAUGHT .*\(exit 124\)")
        self.assertEqual(self.runs(), 2)               # baseline and the mutant: no unchanged rerun of a hang

    def test_a_directory_that_is_not_a_git_tree_stores_nothing(self):
        bare = os.path.join(self.tmp.name, "plain")
        os.makedirs(bare)
        with open(os.path.join(bare, "code.txt"), "w") as fh:
            fh.write("alpha\nbeta\n")
        es = [{"file": os.path.join(bare, "code.txt"), "old": "alpha", "new": "ALPHA"}]
        self.batch(es, script="true", cwd=bare)
        r = self.batch(es, script="true", cwd=bare)
        self.assertNotIn("cached", r.stdout)
        self.assertFalse(os.path.exists(self.cache))

    def test_a_corrupt_cache_file_is_ignored_and_the_mutation_runs(self):
        self.batch(self.entries())
        for name in os.listdir(self.cache):
            with open(os.path.join(self.cache, name), "w") as fh:
                fh.write("{not json")
        r = self.batch(self.entries())
        self.assertNotIn("cached", r.stdout)
        self.assertIn("1 caught, 1 survived, 0 not run", r.stdout)


    def flaky(self):
        # passes on its first run (the baseline), then fails every run: the mutant's and the unchanged rerun's
        return f"test $(wc -l < {self.log}) -lt 2"

    def test_a_failure_the_unchanged_tree_repeats_is_flaky_not_caught(self):
        r = self.batch(self.entries()[:1], script=self.flaky())
        self.assertRegex(r.stdout, r"1/1 FLAKY .*the unchanged tree also failed.*environment problem")
        self.assertNotIn("CAUGHT", r.stdout)
        self.assertIn("0 caught, 0 survived, 1 not run", r.stdout)
        self.assertEqual(r.returncode, 2)              # as for NOT-RUN
        self.assertEqual(self.runs(), 3)                # baseline, mutant, one unchanged rerun

    def test_a_flaky_verdict_is_not_stored_as_caught(self):
        self.batch(self.entries()[:1], script=self.flaky())
        r = self.batch(self.entries()[:1])              # a stable suite now: the mutant must really run
        self.assertNotIn("cached", r.stdout)
        self.assertIn("1 caught", r.stdout)

    def test_a_real_catch_costs_one_unchanged_rerun_and_a_survivor_none(self):
        r = self.batch(self.entries())
        self.assertIn("1 caught, 1 survived, 0 not run", r.stdout)
        self.assertEqual(self.runs(), 1 + 2 + 1)        # baseline, 2 mutants, 1 rerun (for the catch only)
        self.assertEqual(r.returncode, 1)

    def test_a_cached_catch_is_not_rerun(self):
        self.batch(self.entries())
        self.batch(self.entries())
        self.assertEqual(self.runs(), 4 + 1)            # first run 4, second: baseline only

    def test_a_flaky_entry_is_an_error_in_the_report(self):
        report = os.path.join(self.tmp.name, "r.sarif")
        spec = os.path.join(self.tmp.name, "batch.json")
        with open(spec, "w") as fh:
            json.dump(self.entries()[:1], fh)
        subprocess.run([sys.executable, MUTATE, "--report", report, "--batch", spec, "--", "sh", "-c", f"echo run >> {self.log}; {self.flaky()}"],
                       text=True, capture_output=True, cwd=self.repo, timeout=60)
        with open(report) as fh:
            run = json.load(fh)["runs"][0]
        res = run["results"]
        self.assertEqual([(x["ruleId"], x["level"]) for x in res], [("bugbait/flaky", "error")])
        self.assertEqual(run["properties"]["notRun"], 1)


if __name__ == "__main__":
    unittest.main()
