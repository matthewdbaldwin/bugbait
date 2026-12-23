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

    def batch(self, entries, script="sh tests/check.sh", cache=True, cwd=None, worker=None, role=None, extra=None):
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
        env.update(extra or {})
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

    def two_directories(self):
        """a/check.sh notices the mutant of ../code.txt, b/check.sh notices nothing: one command text, two meanings."""
        for name, body in (("a", "grep -q alpha ../code.txt\n"), ("b", "true\n")):
            os.makedirs(os.path.join(self.repo, name))
            self.write(f"{name}/check.sh", body)
        return [{"file": "../code.txt", "old": "alpha", "new": "ALPHA"}]

    def test_a_catch_in_one_directory_is_not_reused_by_the_same_command_in_another(self):
        es = self.two_directories()
        first = self.batch(es, script="sh check.sh", cwd=os.path.join(self.repo, "a"))
        self.assertIn("1/1 CAUGHT", first.stdout, first.stderr)
        other = self.batch(es, script="sh check.sh", cwd=os.path.join(self.repo, "b"))
        self.assertIn("1/1 SURVIVED", other.stdout, other.stderr)
        self.assertNotIn("cached", other.stdout)
        self.assertEqual(other.returncode, 1)

    def test_a_survivor_in_one_directory_is_not_reused_by_the_same_command_in_another(self):
        es = self.two_directories()
        first = self.batch(es, script="sh check.sh", cwd=os.path.join(self.repo, "b"))
        self.assertIn("1/1 SURVIVED", first.stdout, first.stderr)
        other = self.batch(es, script="sh check.sh", cwd=os.path.join(self.repo, "a"))
        self.assertIn("1/1 CAUGHT", other.stdout, other.stderr)
        self.assertNotIn("cached", other.stdout)

    def test_another_worktree_of_the_clone_reuses_the_verdict_of_the_same_relative_directory(self):
        es = self.two_directories()
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com"]
        other = os.path.join(self.tmp.name, "other")
        for args in (["add", "."], ["commit", "-qm", "x"], ["worktree", "add", "-q", other]):
            subprocess.run([*git, *args], check=True)
        self.batch(es, script="sh check.sh", cwd=os.path.join(self.repo, "a"))
        r = self.batch(es, script="sh check.sh", cwd=os.path.join(other, "a"))
        self.assertRegex(r.stdout, r"1/1 CAUGHT .*\(exit 1; cached\)", r.stderr)

    def test_an_exported_git_dir_does_not_make_two_directories_look_like_one(self):
        es = self.two_directories()
        hook = {"GIT_DIR": os.path.join(self.repo, ".git")}      # as in a hook: git then calls the current directory the top
        self.batch(es, script="sh check.sh", cwd=os.path.join(self.repo, "a"), extra=hook)
        r = self.batch(es, script="sh check.sh", cwd=os.path.join(self.repo, "b"), extra=hook)
        self.assertIn("1/1 SURVIVED", r.stdout, r.stderr)
        self.assertNotIn("cached", r.stdout)

    def test_a_git_dir_naming_another_repository_does_not_hide_a_changed_test(self):
        other = os.path.join(self.tmp.name, "other")
        subprocess.run(["git", "init", "-q", other], check=True)
        with open(os.path.join(other, ".git", "info", "exclude"), "w") as fh:
            fh.write("tests/\n")
        foreign = {"GIT_DIR": os.path.join(other, ".git")}
        self.batch(self.entries(), extra=foreign)
        self.write("tests/check.sh", "grep -q alpha code.txt && grep -q beta code.txt\n")
        r = self.batch(self.entries(), extra=foreign)
        self.assertNotIn("cached", r.stdout, r.stderr)
        self.assertIn("2 caught, 0 survived", r.stdout)

    def test_a_work_tree_the_surrounding_repository_ignores_is_not_cached(self):
        tree, bare = os.path.join(self.repo, "wt"), os.path.join(self.tmp.name, "bare.git")
        os.makedirs(os.path.join(tree, "tests"))
        self.write(".gitignore", "wt/\n")
        self.write("wt/code.txt", "alpha\n")
        self.write("wt/tests/check.sh", "grep -q alpha code.txt\n")
        subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
        named = {"GIT_DIR": bare, "GIT_WORK_TREE": tree}       # the repository around it lists none of its tests
        es = [{"file": os.path.join(tree, "code.txt"), "old": "alpha", "new": "ALPHA"}]
        self.batch(es, cwd=tree, extra=named)
        self.write("wt/tests/check.sh", "true\n")
        r = self.batch(es, cwd=tree, extra=named)
        self.assertIn("1/1 SURVIVED", r.stdout, r.stderr)
        self.assertNotIn("cached", r.stdout)
        self.assertFalse(os.path.exists(self.cache))

    def test_a_hook_at_the_top_of_a_linked_worktree_still_caches(self):
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com"]
        other = os.path.join(self.tmp.name, "other")
        for args in (["add", "."], ["commit", "-qm", "x"], ["worktree", "add", "-q", other]):
            subprocess.run([*git, *args], check=True)
        hook = {"GIT_DIR": os.path.join(self.repo, ".git", "worktrees", "other")}
        es = [{"file": "code.txt", "old": "alpha", "new": "ALPHA"}]
        self.batch(es, cwd=other, extra=hook)
        r = self.batch(es, cwd=other, extra=hook)
        self.assertRegex(r.stdout, r"1/1 CAUGHT .*\(exit 1; cached\)", r.stderr)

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


class TimeoutRecords(unittest.TestCase):
    """A mutant that hit the time limit in its shard and again alone is stored as such, and a later sharded run may
    print it UNRESOLVED without running it. It is never CAUGHT, and every doubt runs the mutant again."""

    HIT = "1/2 UNRESOLVED code.txt: 'alpha' -> 'ALPHA' (exit 124; the timeout repeated alone; cached)"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.repo)
        self.cache = os.path.join(self.tmp.name, "cache")
        self.hangs = os.path.join(self.tmp.name, "hangs.log")
        with open(os.path.join(self.repo, "code.txt"), "w") as fh:
            fh.write("alpha\nbeta\n")
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t"]
        for args in (["init", "-q"], ["add", "code.txt"], ["commit", "-qm", "one"]):
            subprocess.run([*git, *args], check=True)

    def hung(self):
        """How many times the alpha mutant has been run."""
        if not os.path.exists(self.hangs):
            return 0
        with open(self.hangs) as fh:
            return len(fh.read().split())

    def stored(self):
        found = []
        for name in os.listdir(self.cache) if os.path.isdir(self.cache) else []:
            with open(os.path.join(self.cache, name)) as fh:
                got = json.load(fh)
            if got["kind"] == "TIMEOUT":
                found.append(got)
        return found

    def cmd(self, mutant="sleep 30"):
        return ["sh", "-c", f"if grep -q ALPHA code.txt; then echo run >> {self.hangs}; {mutant}; fi; grep -q beta code.txt"]

    def run_mutate(self, flags, env=None, mutant="sleep 30", entry=None, cwd=None):
        spec = os.path.join(self.tmp.name, "batch.json")
        with open(spec, "w") as fh:
            json.dump([{"file": "code.txt", "old": "alpha", "new": "ALPHA", **(entry or {})},
                       {"file": "code.txt", "old": "beta", "new": "BETA"}], fh)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("MUTATE_") and k != "MUTBOX_WORKER"}
        clean.update({"MUTATE_VERDICT_CACHE": self.cache, "MUTATE_FREE_CORES": "4", **(env or {})})
        return subprocess.run([sys.executable, MUTATE, *flags, "--batch", spec, "--", *self.cmd(mutant)],
                              cwd=cwd or self.repo, text=True, capture_output=True, timeout=120, env=clean)

    def sharded(self, baseline="1", recheck="2", **kw):
        env = {} if baseline is None else {"MUTATE_BASELINES": json.dumps([[self.cmd(kw.get("mutant", "sleep 30")), float(baseline)]])}
        return self.run_mutate(["--isolate", "--shards", "2", "--timeout", "3", "--recheck-timeout", recheck], env, **kw)

    def worker(self, role, limit=1, baseline=10, timed_out=(1,), timeout="1", of=None, **kw):
        """One worker of a sharded run, as the parent starts it: much quicker than the whole run."""
        ran = of or self.cmd(kw.get("mutant", "sleep 30"))       # the command BASELINE is of: the entries' own unless OF says
        told = {"limit": limit, "baselines": [] if baseline is None else [[ran, baseline]], "timedOut": list(timed_out)}
        env = {"MUTATE_SHARD_ROLE": role + ":t", "MUTATE_SHARD_TIMEOUTS": json.dumps(told)}
        return self.run_mutate(["--timeout", timeout], env, **kw)

    def seed(self, baseline=10):
        """A record at limit 1 s and BASELINE, written by a re-check worker."""
        r = self.worker("recheck", baseline=baseline)
        self.assertEqual([(g["limit"], g["baseline"]) for g in self.stored()], [(1, baseline)], r.stdout + r.stderr)

    def test_a_timeout_repeated_alone_is_not_run_again_by_the_next_sharded_run(self):
        first = self.sharded()
        self.assertEqual(first.stdout.splitlines()[0], "1/2 UNRESOLVED code.txt: 'alpha' -> 'ALPHA' (exit 124; the timeout repeated alone)",
                         first.stdout + first.stderr)
        self.assertEqual((first.returncode, self.hung()), (2, 2))       # in its shard, and alone
        second = self.sharded()
        self.assertEqual(second.stdout.splitlines(), [
            self.HIT, "2/2 CAUGHT code.txt: 'beta' -> 'BETA' (exit 1; cached)",
            "1 caught, 0 survived, 0 not run, 1 unresolved"], second.stdout + second.stderr)
        self.assertEqual((second.returncode, self.hung()), (2, 2))

    def test_a_shard_worker_reads_the_record_and_exits_2_without_a_catch(self):
        self.seed()
        r = self.worker("shard")
        self.assertEqual(r.stdout.splitlines()[0], self.HIT, r.stdout + r.stderr)
        self.assertEqual((r.returncode, self.hung()), (2, 1))

    def test_a_slower_machine_with_the_same_limit_reuses_the_record(self):
        self.seed()
        for limit, baseline in ((1, 20), (0.5, 10)):
            with self.subTest(limit=limit, baseline=baseline):
                r = self.worker("shard", limit=limit, baseline=baseline)
                self.assertEqual(r.stdout.splitlines()[0], self.HIT, r.stdout + r.stderr)
        self.assertEqual(self.hung(), 1)

    def test_a_more_generous_limit_for_the_machine_runs_the_mutant_again(self):
        self.seed()
        cases = {"a larger limit": {"limit": 2}, "a smaller baseline": {"baseline": 5}, "no baseline": {"baseline": None},
                 "no limit": {"limit": None}, "the entry's own larger limit": {"entry": {"timeout": 2}}}
        for n, (why, kw) in enumerate(cases.items(), 2):
            with self.subTest(why=why):
                r = self.worker("shard", **kw)
                self.assertNotIn("UNRESOLVED", r.stdout, r.stderr)
                self.assertEqual(self.hung(), n, r.stdout + r.stderr)

    def test_a_plain_batch_and_the_serial_recheck_do_not_read_the_record(self):
        self.seed()
        plain = self.run_mutate(["--timeout", "1"], {"MUTATE_BASELINES": json.dumps([[self.cmd(), 10]])})
        self.assertRegex(plain.stdout.splitlines()[0], r"\A1/2 CAUGHT .*\(exit 124\)\Z", plain.stdout + plain.stderr)
        again = self.worker("recheck")
        self.assertNotIn("cached", again.stdout, again.stderr)
        self.assertEqual(self.hung(), 3)
        told = json.dumps({"limit": 1, "baselines": [[self.cmd(), 10]]})      # even told what a shard worker is told, a run that is not one runs it
        roleless = self.run_mutate(["--timeout", "1"], {"MUTATE_SHARD_TIMEOUTS": told})
        self.assertNotIn("UNRESOLVED", roleless.stdout, roleless.stderr)
        self.assertEqual(self.hung(), 4)

    def test_only_the_serial_recheck_of_a_shard_timeout_stores_a_record(self):
        cases = {"a shard worker": lambda: self.worker("shard"),
                 "a plain batch": lambda: self.run_mutate(["--timeout", "1"], {"MUTATE_BASELINES": json.dumps([[self.cmd(), 10]])}),
                 "an entry that did not time out in its shard": lambda: self.worker("recheck", timed_out=()),
                 "no baseline": lambda: self.worker("recheck", baseline=None),
                 "a command that exits 124 by itself": lambda: self.worker("recheck", mutant="exit 124")}
        for n, (why, run) in enumerate(cases.items(), 1):
            with self.subTest(why=why):
                r = run()
                self.assertEqual((self.hung(), self.stored()), (n, []), r.stdout + r.stderr)

    def test_a_baseline_a_tenth_short_of_the_stored_ratio_still_reuses_the_record(self):
        # an identical rerun times its baseline a little under or over the last one; the record only ever says UNRESOLVED
        self.seed(baseline=11)
        for limit, baseline in ((1, 10), (1.1, 11)):
            with self.subTest(limit=limit, baseline=baseline):
                r = self.worker("shard", limit=limit, baseline=baseline)
                self.assertEqual(r.stdout.splitlines()[0], self.HIT, r.stdout + r.stderr)
        for n, (limit, baseline) in enumerate(((1, 9.99), (1.11, 11)), 2):
            with self.subTest(limit=limit, baseline=baseline):
                r = self.worker("shard", limit=limit, baseline=baseline)
                self.assertNotIn("UNRESOLVED", r.stdout, r.stderr)
                self.assertEqual(self.hung(), n)

    def test_a_limit_a_tenth_above_the_stored_one_runs_the_mutant_again_whatever_the_baseline(self):
        # an inherited variable or a source file outside the key can slow the baseline; the limit that follows it is more time
        self.seed()
        r = self.worker("shard", limit=2, baseline=20)
        self.assertNotIn("UNRESOLVED", r.stdout, r.stderr)
        self.assertEqual(self.hung(), 2)

    def test_the_same_command_from_another_directory_does_not_reuse_the_record(self):
        sub = os.path.join(self.repo, "sub")       # the same file and command text, run from here: other tests, for all mutate knows
        os.mkdir(sub)
        os.symlink("../code.txt", os.path.join(sub, "code.txt"))
        self.seed()
        r = self.worker("shard", cwd=sub)
        self.assertNotIn("UNRESOLVED", r.stdout, r.stderr)
        self.assertEqual(self.hung(), 2, r.stdout + r.stderr)

    def test_a_record_timed_for_another_command_is_not_read(self):
        # the key holds the command the coverage map narrowed to; two commands can narrow to one and have other baselines
        self.seed()
        for name in os.listdir(self.cache):
            path = os.path.join(self.cache, name)
            with open(path) as fh:
                got = json.load(fh)
            if got["kind"] == "TIMEOUT":
                with open(path, "w") as fh:
                    json.dump({**got, "command": [*got["command"], "test_slow"]}, fh)
        r = self.worker("shard")
        self.assertNotIn("UNRESOLVED", r.stdout, r.stderr)
        self.assertEqual(self.hung(), 2)

    def test_the_baseline_is_the_one_of_the_entrys_own_command(self):
        other = ["sh", "-c", "sleep 3"]
        self.seed()
        r = self.worker("shard", of=other)       # a baseline is listed, but of another command: none for this one
        self.assertNotIn("UNRESOLVED", r.stdout, r.stderr)
        self.assertEqual(self.hung(), 2)
        for name in os.listdir(self.cache):
            os.remove(os.path.join(self.cache, name))
        r = self.worker("recheck", of=other)
        self.assertEqual((self.hung(), self.stored()), (3, []), r.stdout + r.stderr)

    def test_a_record_that_is_not_two_positive_numbers_is_not_read(self):
        self.seed()
        name = None
        for n in os.listdir(self.cache):
            with open(os.path.join(self.cache, n)) as fh:
                name = n if json.load(fh)["kind"] == "TIMEOUT" else name
        for bad in ({"limit": "1"}, {"limit": True}, {"limit": float("inf")}, {"baseline": 0}, {"baseline": None}, {"limit": 10 ** 400}, {"baseline": 10 ** 400}):
            with self.subTest(bad=bad):
                with open(os.path.join(self.cache, name), "w") as fh:
                    json.dump({"kind": "TIMEOUT", "exit": 124, "limit": 1, "baseline": 10, **bad}, fh)
                before = self.hung()
                r = self.worker("shard")
                self.assertEqual(self.hung(), before + 1, r.stdout + r.stderr)

    # --recheck-timeout

    def test_the_recheck_limit_is_the_one_the_alone_run_gets(self):
        first = os.path.join(self.tmp.name, "first")       # hangs in its shard; alone it would pass inside --timeout 3
        r = self.sharded(recheck="1", mutant=f"if [ ! -e {first} ]; then touch {first}; sleep 30; fi; sleep 2")
        self.assertEqual(r.stdout.splitlines()[0], "1/2 UNRESOLVED code.txt: 'alpha' -> 'ALPHA' (exit 124; the timeout repeated alone)",
                         r.stdout + r.stderr)
        self.assertEqual([(g["limit"], g["baseline"]) for g in self.stored()], [(1, 1)])

    def test_the_recheck_limit_does_not_apply_to_a_shard_run_or_to_a_run_lowered_to_one_worker(self):
        r = self.sharded(recheck="1", mutant="sleep 2; exit 1")
        self.assertEqual(r.stdout.splitlines()[0], "1/2 CAUGHT code.txt: 'alpha' -> 'ALPHA' (exit 1)", r.stdout + r.stderr)
        one = self.run_mutate(["--isolate", "--shards", "2", "--cores", "1", "--timeout", "3", "--recheck-timeout", "1"], mutant="sleep 2")
        self.assertRegex(one.stdout.splitlines()[0], r"\A1/2 SURVIVED ", one.stdout + one.stderr)

    def test_a_survivor_that_hits_the_limit_alone_is_unresolved_not_caught(self):
        r = self.sharded(recheck="1", mutant="sleep 2")      # passes in its shard under 3 s; killed alone under 1 s
        self.assertEqual(r.stdout.splitlines()[0], "1/2 UNRESOLVED code.txt: 'alpha' -> 'ALPHA' "
                         "(exit 124; serial re-check: passed in its shard, killed by the timeout alone)", r.stdout + r.stderr)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (2, "1 caught, 0 survived, 0 not run, 1 unresolved"))
        self.assertEqual(self.stored(), [])

    def test_recheck_timeout_is_refused_without_shards_and_for_a_bad_value(self):
        for flags, word in ((["--recheck-timeout", "5"], "--shards"), (["--isolate", "--recheck-timeout", "5"], "--shards"),
                            (["--isolate", "--shards", "2", "--recheck-timeout", "0"], "positive"),
                            (["--isolate", "--shards", "2", "--recheck-timeout", "inf"], "positive"),
                            (["--isolate", "--shards", "2", "--recheck-timeout", "1e12"], "99999"),
                            (["--isolate", "--shards", "2", "--recheck-timeout", "100000"], "99999")):
            with self.subTest(flags=flags):
                r = self.run_mutate(flags)
                self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
                self.assertIn("--recheck-timeout", r.stderr)
                self.assertIn(word, r.stderr)

    def test_the_internal_timeout_variables_never_reach_cmd(self):
        log = os.path.join(self.tmp.name, "seen")
        r = self.sharded(mutant=f"echo ${{MUTATE_BASELINES-unset}}:${{MUTATE_SHARD_TIMEOUTS-unset}} >> {log}")
        with open(log) as fh:
            self.assertEqual(set(fh.read().split()), {"unset:unset"}, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
