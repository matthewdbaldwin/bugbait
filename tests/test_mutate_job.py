"""Tests for bin/mutate-job: one detached job that checks, times, runs and summarises a mutation batch,
so the agent (or session) that asked for it waits in a few long blocking calls and never polls.

The job's last line is one JSON object shaped like mutate-job's usage describes."""
import contextlib
import errno
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import math
import os
import runpy
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
os.environ.setdefault("MUTATE_FREE_CORES", "64")      # shard counts in these tests must not depend on how busy the box is
os.environ["MUTBOX_ALLOW_OTHER_HOME"] = "1"      # inside a mutbox job (or any temp HOME) mutbox would refuse these tests' local and
                                              # fake boxes; the tests of that refusal take it out again
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()  # an inherited GIT_DIR would send this module's git into that repo
os.environ.pop("MUTATE_RECHECK_HOSTS", None)      # a --shards run here must not send a test tree to the caller's boxes
import unittest.mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOB = os.path.join(HERE, "bin", "mutate-job")
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]


def load_module():
    loader = importlib.machinery.SourceFileLoader("mutate_job", JOB)
    spec = importlib.util.spec_from_loader("mutate_job", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(self.tmp.name, "repo")
        os.mkdir(self.repo)
        self.jobs = os.path.join(self.tmp.name, "jobs")
        self.write("code.txt", "alpha\nbeta\n")
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        subprocess.run(GIT + ["-C", self.repo, "add", "-A"], check=True)
        subprocess.run(GIT + ["-C", self.repo, "commit", "-qm", "init"], check=True)
        # this suite may itself run in a mutate shard (MUTBOX_WORKER set): the nested runs must not inherit that
        self.env = {**{k: v for k, v in os.environ.items() if k not in ("MUTBOX_WORKER", "HEAVY_LOCK_HELD", "MUTBOX_TRANSPORT", "MUTBOX_HOSTS")},
                    "MUTATE_JOB_DIR": self.jobs, "MUTATE_JOB_POLL": "0.05",
                    "HEAVY_LOCK": os.path.join(self.tmp.name, "heavy.lock"),
                    "MUTATE_JOB_MUTBOX": "off",   # the gate tries the mutation box by default; these tests run mutate here
                    # a job killed on purpose (SIGKILL: no cleanup runs) leaves its mutate-* and mutate-isolate-* copies here, and
                    # tearDown removes them with the rest, instead of leaving them in the shared /tmp
                    "TMPDIR": os.path.join(self.tmp.name, "tmpdir")}
        os.mkdir(self.env["TMPDIR"])

    def tearDown(self):
        # a test that left a job running must not outlive it
        if os.path.isdir(self.jobs):
            for j in os.listdir(self.jobs):
                # the job's own group, then the baseline and mutate runs: each has its own session, named only by its pid file ("PID START"),
                # and one left running keeps writing into tmp while tmp.cleanup() removes it ('Directory not empty')
                for name in ("pid", "baseline.pid", "mutate.pid"):
                    try:
                        with open(os.path.join(self.jobs, j, name)) as fh:
                            pid = int(fh.read().split()[0])
                        os.killpg(pid, signal.SIGKILL)
                    except (OSError, ValueError, IndexError):
                        pass
        self.tmp.cleanup()

    def write(self, name, text):
        with open(os.path.join(self.tmp.name, "repo", name), "w") as fh:
            fh.write(text)

    def batch(self, entries, name="batch.json"):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w") as fh:
            json.dump(entries, fh)
        return path

    def mut(self, id, old, new, **kw):
        return {"id": id, "label": kw.get("label", id), "file": "code.txt", "old": old, "new": new}

    def job(self, *args, cwd=None, timeout=60):
        return subprocess.run([sys.executable, JOB, *args], text=True, capture_output=True, cwd=cwd or self.repo,
                              env=self.env, timeout=timeout)

    def last_json(self, r):
        return json.loads(r.stdout.strip().splitlines()[-1])

    def content(self):
        with open(os.path.join(self.repo, "code.txt")) as fh:
            return fh.read()


GREP_ALPHA = ["--cmd", "grep -q alpha code.txt"]


class Gate(Base):
    def test_all_caught_exits_0_with_counts_in_the_mutrun_shape(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, *GREP_ALPHA)
        self.assertEqual(r.returncode, 0, r.stderr)
        j = self.last_json(r)
        self.assertEqual((j["total"], j["caught"], j["survived"], j["notRun"], j["survivors"], j["problem"]),
                         (1, 1, 0, 0, [], ""))
        self.assertIs(j["restored"], True)
        self.assertEqual(j["file"], b)
        self.assertEqual(j["exit"], 0)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_survivor_exits_1_and_is_listed_verbatim_with_its_id(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "beta", "BETA", label="beta-guard")])
        r = self.job("gate", b, *GREP_ALPHA)
        self.assertEqual(r.returncode, 1, r.stderr)
        j = self.last_json(r)
        self.assertEqual((j["total"], j["caught"], j["survived"]), (2, 1, 1))
        self.assertEqual([s["id"] for s in j["survivors"]], ["m2"])
        self.assertIn("SURVIVED [m2 beta-guard] code.txt", j["survivors"][0]["line"])

    def test_the_id_comes_from_the_batch_entry_not_from_the_bracket_text(self):
        # an entry with no id is numbered by its position in the batch (1-based, as mutate prints it)
        entry = {"file": "code.txt", "old": "beta", "new": "BETA", "label": "two words"}
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), entry])
        j = self.last_json(self.job("gate", b, *GREP_ALPHA))
        self.assertEqual([s["id"] for s in j["survivors"]], ["2"])

    def test_an_entry_whose_old_is_missing_stops_before_anything_runs(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "nope", "x")])
        r = self.job("gate", b, *GREP_ALPHA)
        self.assertEqual(r.returncode, 2)
        j = self.last_json(r)
        self.assertEqual((j["total"], j["caught"], j["survived"]), (0, 0, 0))
        self.assertIn("check", j["problem"])
        self.assertIn("BAD", j["problem"])
        self.assertIn("2/2", j["problem"])  # names the bad entry
        self.assertNotIn("1/2", j["problem"])  # and only that one

    def test_a_red_baseline_is_a_problem_not_a_pile_of_catches(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", "grep -q gamma code.txt")
        self.assertEqual(r.returncode, 2)
        j = self.last_json(r)
        self.assertIn("baseline", j["problem"])
        self.assertIn("unchanged tree", j["problem"])  # this tool's own refusal, not mutate's
        self.assertIsNotNone(j["baselineS"])
        self.assertEqual((j["total"], j["caught"]), (0, 0))

    def test_the_baseline_writes_delegation_rows_to_a_private_folder_not_the_shared_log(self):
        # a test command that records a delegation row must not reach a shared log;
        # mutate gives its own runs a private LOCAL_FIRST_LOG_DIR, and this baseline uses the job's folder, even when
        # the caller's names the shared log
        shared = os.path.join(self.tmp.name, "shared-delegations")
        self.env["LOCAL_FIRST_LOG_DIR"] = shared
        seen = os.path.join(self.tmp.name, "seen.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", 'echo "$LOCAL_FIRST_LOG_DIR" >> %s && grep -q alpha code.txt' % seen)
        self.assertEqual((r.returncode, self.last_json(r)["problem"]), (0, ""), r.stdout + r.stderr)
        self.assertEqual(self.last_json(r)["caught"], 1)
        (job,) = os.listdir(self.jobs)
        with open(seen) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], os.path.join(self.jobs, job, "delegations"))   # the baseline's
        self.assertNotIn(shared, lines)                                            # nor any mutation run's

    def test_a_baseline_killed_with_137_is_run_again_once_and_a_pass_goes_on(self):
        # 137 is SIGKILL, usually the kernel out of memory with another run alongside. Once is no verdict on the suite.
        marker = os.path.join(self.tmp.name, "killed-once")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", "if [ ! -f %s ]; then touch %s; exit 137; fi; grep -q alpha code.txt" % (marker, marker))
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["problem"], j["caught"]), (0, "", 1), r.stdout + r.stderr)

    def test_a_baseline_killed_with_137_twice_says_killed_by_memory(self):
        runs = os.path.join(self.tmp.name, "runs.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", "echo run >> %s; exit 137" % runs)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        j = self.last_json(r)
        self.assertIn("killed-by-memory", j["problem"])
        self.assertNotIn("unchanged tree", j["problem"])    # not a red suite
        self.assertEqual((j["total"], j["caught"]), (0, 0))
        with open(runs) as fh:
            self.assertEqual(fh.read().split(), ["run", "run"])   # the first run and one more, no third

    def test_a_baseline_killed_by_sigkill_itself_twice_says_killed_by_memory_and_times_the_baseline(self):
        # the kernel's kill reaches Python as returncode -9 when the test command is the process killed; 137 is the shell's spelling of it
        runs = os.path.join(self.tmp.name, "runs.txt")
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--cmd", "echo run >> %s; kill -9 $$" % runs)
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("killed-by-memory", j["problem"])
        self.assertIsNotNone(j["baselineS"])
        with open(runs) as fh:
            self.assertEqual(fh.read().split(), ["run", "run"])

    def test_a_baseline_that_could_not_run_says_so_not_red(self):
        # a sandbox wrapper exits 126 when the sandbox cannot start; the shell gives 127 for a missing command. Neither is a failing test.
        for code in (126, 127):
            with self.subTest(code=code):
                b = self.batch([self.mut("m1", "alpha", "ALPHA")])
                r = self.job("gate", b, "--cmd", "echo 'sandbox: the sandbox cannot start' >&2; exit %d" % code)
                self.assertEqual(r.returncode, 2)
                j = self.last_json(r)
                self.assertIn("baseline: the test command could not run (exit %d); nothing was tested" % code, j["problem"])
                self.assertIn("sandbox cannot start", j["problem"])
                self.assertNotIn("unchanged tree", j["problem"])
                self.assertEqual((j["total"], j["caught"]), (0, 0))

    def test_a_mutate_refusal_without_a_summary_is_reported_as_the_problem(self):
        # --timeout skips this tool's own baseline, so mutate's red-baseline refusal (exit 2, no summary line) is what we see
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--timeout", "20", "--cmd", "grep -q gamma code.txt")
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2)
        self.assertIn("mutate exit 2", j["problem"])
        self.assertEqual(j["total"], 0)

    def test_cmd_and_double_dash_together_are_refused(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", "true", "--", "true")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not both", r.stderr)

    def test_a_command_after_double_dash_works_like_cmd(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--", "sh", "-c", "grep -q alpha code.txt")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_command_is_a_usage_error_and_starts_no_job(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b)
        self.assertEqual(r.returncode, 2)
        self.assertIn("command", r.stderr)
        self.assertFalse(os.path.isdir(self.jobs) and os.listdir(self.jobs))

    def test_a_missing_batch_file_is_a_usage_error(self):
        r = self.job("gate", os.path.join(self.tmp.name, "nope.json"), *GREP_ALPHA)
        self.assertEqual(r.returncode, 2)
        self.assertIn("nope.json", r.stderr)

    def test_the_timeout_is_three_baselines_but_at_least_60_s(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, *GREP_ALPHA))
        self.assertEqual(j["timeoutS"], 60)
        self.assertLess(j["baselineS"], 5)

    def test_timeout_flag_overrides_the_computed_one(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--timeout", "40", *GREP_ALPHA))
        self.assertEqual(j["timeoutS"], 40)

    def test_a_timeout_that_is_not_a_positive_finite_number_is_refused_before_any_job_starts(self):
        """float() takes 'inf' and 'nan', and the whole-second rounding for the box (math.ceil) then raised inside the job,
        which died with a traceback instead of a usage error; 0 and negatives are what mutate itself
        refuses. All four stop here, exit 2 and no result line, the way a bad --shards does."""
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        for bad in ("inf", "nan", "0", "-5"):
            with self.subTest(bad=bad):
                r = self.job("gate", b, "--timeout", bad, *GREP_ALPHA)
                self.assertEqual((r.returncode, r.stdout), (2, ""), r.stdout + r.stderr)
                self.assertIn("mutate-job: --timeout wants a positive number of seconds", r.stderr)

    def test_the_job_dir_is_private_because_job_json_holds_the_test_command(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        job = self.last_json(self.job("gate", b, *GREP_ALPHA))["job"]
        self.assertEqual(os.stat(os.path.join(self.jobs, job)).st_mode & 0o077, 0)

    def test_an_out_file_inside_the_repo_and_edits_to_other_files_do_not_read_as_drift(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        other = os.path.join(self.repo, "notes.txt")
        r = self.job("gate", b, "--out", os.path.join(self.repo, "mut.out"),
                     "--cmd", f"grep -q alpha code.txt && echo hi > {other}")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"], j["restored"]), (0, 0, True))
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "mut.out")))

    def test_restored_is_false_when_the_real_tree_changed_during_the_run(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        # the command edits the REAL tree by absolute path (--isolate only protects relative edits)
        real = os.path.join(self.repo, "code.txt")
        r = self.job("gate", b, "--cmd", f"grep -q alpha code.txt && echo drift >> {real}")
        j = self.last_json(r)
        self.assertIs(j["restored"], False)
        self.assertEqual((r.returncode, j["exit"]), (3, 3))  # a tree that drifted is exit 3, not a clean 0

    def test_drift_after_a_run_with_a_survivor_is_also_exit_3(self):
        b = self.batch([self.mut("m1", "beta", "BETA")])
        real = os.path.join(self.repo, "code.txt")
        r = self.job("gate", b, "--cmd", f"grep -q alpha code.txt && echo drift >> {real}")
        self.assertEqual((r.returncode, self.last_json(r)["survived"]), (3, 1))

    def test_restored_is_false_when_an_already_uncommitted_file_changed_during_the_run(self):
        # `git status` says " M" before and after: only the content shows it
        self.write("code.txt", "alpha\nbeta\nuncommitted\n")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        real = os.path.join(self.repo, "code.txt")
        r = self.job("gate", b, "--cmd", f"grep -q alpha code.txt && echo drift >> {real}")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"], j["restored"]), (3, 3, False), r.stdout)

    def test_restored_is_false_when_a_file_was_removed_or_became_a_link_during_the_run(self):
        real = os.path.join(self.repo, "code.txt")
        twin = os.path.join(self.tmp.name, "twin")
        for change in (f"rm -f {real}", f"cp {real} {twin} 2>/dev/null; ln -sf {twin} {real}", f"rm -f {real}; mkfifo {real}"):
            with self.subTest(change=change):
                if os.path.lexists(real):
                    os.remove(real)
                self.write("code.txt", "alpha\nbeta\n")
                b = self.batch([self.mut("m1", "alpha", "ALPHA")])
                # --timeout: no baseline here, whose own link check would end the job first
                # timeout: a job that opens the pipe to hash it never ends
                r = self.job("gate", b, "--timeout", "30", "--cmd", f"grep -q alpha code.txt; s=$?; {change}; exit $s", timeout=30)
                self.assertIs(self.last_json(r)["restored"], False, r.stdout)

    def test_restored_is_false_when_a_change_was_left_staged_and_the_file_put_back(self):
        # `git status` says "MM": the file holds what it held, the next commit would not
        real = os.path.join(self.repo, "code.txt")
        kept = os.path.join(self.tmp.name, "kept")
        git = shlex.join(["git", "-C", self.repo])
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", f"grep -q alpha code.txt; s=$?; cp {real} {kept}; echo drift >> {real}; "
                                         f"{git} add code.txt; cp {kept} {real}; exit $s")
        self.assertEqual(self.content(), "alpha\nbeta\n")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"], j["restored"]), (3, 3, False), r.stdout)

    def test_restored_is_true_when_the_index_still_holds_what_it_held_or_what_the_file_holds(self):
        stage = shlex.join(["git", "-C", self.repo, "add", "code.txt"])
        for name, command in (("left unstaged", "true"), ("staged during the run", stage)):
            with self.subTest(name):
                self.write("code.txt", f"alpha\nbeta\n{name}\n")
                b = self.batch([self.mut("m1", "alpha", "ALPHA")])
                r = self.job("gate", b, "--cmd", f"{command}; grep -q alpha code.txt")
                self.assertIs(self.last_json(r)["restored"], True, r.stdout)

    def test_restored_is_false_when_the_mode_of_a_file_changed_during_the_run(self):
        real = os.path.join(self.repo, "code.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", f"grep -q alpha code.txt && chmod +x {real}")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"], j["restored"]), (3, 3, False), r.stdout)

    def test_a_relative_batch_path_is_resolved_where_the_command_was_typed(self):
        self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", "batch.json", "--dir", self.repo, *GREP_ALPHA, cwd=self.tmp.name)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.last_json(r)["file"], os.path.join(self.tmp.name, "batch.json"))

    def test_out_saves_the_verdict_lines_where_asked(self):
        out = os.path.join(self.tmp.name, "scratch", "mutations.out")
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "beta", "BETA")])
        self.job("gate", b, "--out", out, *GREP_ALPHA)
        with open(out) as fh:
            text = fh.read()
        self.assertIn("1/2 CAUGHT [m1 m1]", text)
        self.assertIn("2/2 SURVIVED [m2 m2]", text)
        self.assertIn("1 caught, 1 survived, 0 not run", text)

    def test_a_relative_out_path_is_resolved_where_the_command_was_typed(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.job("gate", b, "--dir", self.repo, "--out", "kept/mutations.out", *GREP_ALPHA, cwd=self.tmp.name)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "kept", "mutations.out")))
        self.assertFalse(os.path.exists(os.path.join(self.repo, "kept")))

    def test_untracked_files_present_before_the_run_do_not_count_as_a_change(self):
        self.write("scratch.txt", "x")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.assertIs(self.last_json(self.job("gate", b, *GREP_ALPHA))["restored"], True)

    def test_dir_flag_runs_in_that_directory(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--dir", self.repo, *GREP_ALPHA, cwd=self.tmp.name)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_old_job_directories_are_removed_when_a_new_gate_starts(self):
        old = os.path.join(self.jobs, "j-ancient")
        os.makedirs(old)
        past = time.time() - 9 * 86400
        os.utime(old, (past, past))
        fresh = os.path.join(self.jobs, "j-fresh")
        os.makedirs(fresh)
        self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))

    def test_old_directories_that_are_not_jobs_are_left_alone(self):
        other = os.path.join(self.jobs, "keep-me")
        os.makedirs(other)
        past = time.time() - 9 * 86400
        os.utime(other, (past, past))
        self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA)
        self.assertTrue(os.path.exists(other))

    def test_a_job_just_inside_the_keep_window_is_kept(self):
        recent = os.path.join(self.jobs, "j-recent")
        os.makedirs(recent)
        past = time.time() - 6 * 86400
        os.utime(recent, (past, past))
        self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA)
        self.assertTrue(os.path.exists(recent))


class EnvFilesInAGate(Base):
    def gate(self, *flags):
        self.write(".gitignore", ".env\n")
        self.write(".env", "KEY=1\n")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        return self.job("gate", b, *flags, "--cmd", "test -e .env && grep -q alpha code.txt")

    def test_a_gate_leaves_the_env_file_out_so_a_suite_that_needs_it_is_red(self):
        r = self.gate()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_link_env_reaches_mutate(self):
        r = self.gate("--link-env")
        self.assertEqual((r.returncode, self.last_json(r)["caught"]), (0, 1), r.stdout + r.stderr)


class RunnerFromDir(Base):
    """With no --cmd and no `--`, the job picks the runner from the test directory's package.json (a dependency on
    vitest means vitest, else on jest means jest: and runs
    that runner. The directory name says nothing, so the package.json is the rule."""

    def runner_dir(self, deps):
        """A test directory whose package.json lists DEPS, with a fake jest and vitest that log their name and args and pass while code.txt has alpha."""
        self.log = os.path.join(self.tmp.name, "ran.txt")
        self.write("package.json", json.dumps({"devDependencies": deps}))
        os.makedirs(os.path.join(self.repo, "node_modules", ".bin"), exist_ok=True)
        for name in ("jest", "vitest"):
            path = os.path.join(self.repo, "node_modules", ".bin", name)
            with open(path, "w") as fh:
                fh.write('#!/bin/sh\necho "%s $*" >> %s\ngrep -q alpha code.txt\n' % (name, self.log))
            os.chmod(path, 0o755)

    def ran(self):
        with open(self.log) as fh:
            return {ln.split()[0] for ln in fh}

    def test_a_directory_that_depends_on_vitest_is_run_with_vitest(self):
        self.runner_dir({"vitest": "^4.1.10", "@testing-library/jest-dom": "^6.0.0"})
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]))
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["problem"], j["caught"]), (0, "", 1), r.stdout + r.stderr)
        self.assertEqual(self.ran(), {"vitest"})
        with open(self.log) as fh:
            self.assertIn("vitest run", fh.read())

    def test_a_directory_that_depends_on_jest_is_run_with_jest(self):
        self.runner_dir({"jest": "^30.3.0"})
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]))
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["problem"], j["caught"]), (0, "", 1), r.stdout + r.stderr)
        self.assertEqual(self.ran(), {"jest"})

    def test_a_directory_with_neither_is_a_usage_error_not_a_guess(self):
        self.runner_dir({"mocha": "^10"})
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]))
        self.assertEqual(r.returncode, 2)
        self.assertIn("test command", r.stderr)
        self.assertFalse(os.path.exists(self.log))

    def test_a_directory_that_depends_on_both_is_run_with_vitest(self):
        self.runner_dir({"vitest": "^4", "jest": "^30"})
        self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]))
        self.assertEqual(self.ran(), {"vitest"})

    def test_a_runner_listed_under_dependencies_counts(self):
        self.runner_dir({})
        self.write("package.json", json.dumps({"dependencies": {"vitest": "^4"}}))
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]))
        self.assertEqual((r.returncode, self.last_json(r)["caught"]), (0, 1), r.stdout + r.stderr)
        self.assertEqual(self.ran(), {"vitest"})

    def test_jest_runs_in_band(self):
        self.runner_dir({"jest": "^30"})
        self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]))
        with open(self.log) as fh:
            self.assertIn("jest --runInBand", fh.read())

    def test_a_package_json_that_is_not_an_object_or_not_json_is_a_usage_error(self):
        for text in ("{not json", "[]", '{"devDependencies": 3}', '"x"'):
            with self.subTest(text=text):
                self.runner_dir({"vitest": "^4"})
                self.write("package.json", text)
                r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]))
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("test command", r.stderr)
                self.assertFalse(os.path.exists(self.log))

    def test_an_explicit_command_still_wins_over_the_directory(self):
        self.runner_dir({"vitest": "^4.1.10"})
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.log))


class BaselineLink(Base):
    """a test command whose baseline run turns a batch file (or its directory) into a link would have mutate edit through that link, outside
    the tree. The job stops there: exit 3, nothing mutated."""
    def test_a_baseline_that_makes_a_batch_file_a_link_stops_the_job_before_any_mutation(self):
        outside = os.path.join(self.tmp.name, "outside.txt")
        with open(outside, "w") as fh:
            fh.write("alpha\n")                     # holds OLD: a mutation written through the link would change it
        seen = os.path.join(self.tmp.name, "seen")
        cmd = f"if [ ! -L code.txt ]; then rm code.txt && ln -s {outside} code.txt; fi; if grep -q ALPHA {outside}; then touch {seen}; fi; exit 0"
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--cmd", cmd, "--max-wait", "50")
        res = self.last_json(r)
        self.assertEqual((r.returncode, res["exit"]), (3, 3), r.stdout + r.stderr)
        self.assertIn("link", res["problem"])
        self.assertFalse(os.path.exists(seen))
        with open(outside) as fh:
            self.assertEqual(fh.read(), "alpha\n")


class Waiting(Base):
    SLOW = ["--cmd", "sleep 0.4; grep -q alpha code.txt"]

    def test_a_job_that_outlasts_max_wait_reports_progress_and_exits_10(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "alpha", "Alpha")])
        r = self.job("gate", b, "--max-wait", "0.3", *self.SLOW)
        self.assertEqual(r.returncode, 10, r.stderr)
        j = self.last_json(r)
        self.assertIs(j["running"], True)
        self.assertTrue(j["job"])
        self.assertIn("done", j)

    def until_phase(self, job, phase, limit=30):
        """status until the job reports `phase` (the job is slow on purpose: this never races it)."""
        end = time.monotonic() + limit
        while time.monotonic() < end:
            j = self.last_json(self.job("status", job))
            if j.get("phase") == phase:
                return j
            time.sleep(0.1)
        self.fail(f"job never reached phase {phase!r}; last {j}")

    def test_progress_names_the_phase(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        slow = ["--cmd", "sleep 30; grep -q alpha code.txt"]
        self.env["HEAVY_LOCK"] = "off"   # this test wants two jobs running at once
        first = self.last_json(self.job("gate", b, "--max-wait", "0.1", *slow))
        self.until_phase(first["job"], "baseline")
        # with --timeout there is no baseline of ours: after the check, mutate is what runs
        second = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--timeout", "30", *slow))
        j = self.until_phase(second["job"], "mutate")
        self.assertTrue(0 <= j["elapsedS"] < 120, j)

    def test_wait_on_a_finished_job_returns_the_same_result_again(self):
        b = self.batch([self.mut("m1", "beta", "BETA")])
        a = self.job("gate", b, *GREP_ALPHA)
        job = self.last_json(a)["job"]
        r = self.job("wait", job)
        self.assertEqual((r.returncode, self.last_json(r)), (1, self.last_json(a)))

    def test_cancel_before_the_pid_is_recorded_is_refused_not_sent_to_our_own_group(self):
        d = os.path.join(self.jobs, "j-fresh")
        os.makedirs(d)
        with open(os.path.join(d, "job.json"), "w") as fh:
            fh.write("{}")
        r = self.job("cancel", "j-fresh")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not recorded", r.stderr)

    def test_bad_arguments_are_usage_errors_and_start_no_job(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        empty = self.batch([], name="empty.json")
        cases = {"no such dir": ["gate", b, "--dir", os.path.join(self.tmp.name, "nope"), *GREP_ALPHA],
                 "zero shards": ["gate", b, "--shards", "0", *GREP_ALPHA],
                 "zero job cap": ["gate", b, "--job-cap", "0", *GREP_ALPHA],
                 "negative job cap": ["gate", b, "--job-cap", "-5", *GREP_ALPHA],
                 "text job cap": ["gate", b, "--job-cap", "soon", *GREP_ALPHA],
                 "option without a value": ["gate", b, "--cmd"],
                 "two batches": ["gate", b, b, *GREP_ALPHA],
                 "empty batch": ["gate", empty, *GREP_ALPHA]}
        for name, args in cases.items():
            with self.subTest(name):
                r = self.job(*args)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(os.path.isdir(self.jobs) and os.listdir(self.jobs), "a refused gate must not leave a job")

    def test_no_arguments_is_a_usage_error_and_help_is_not(self):
        self.assertEqual(self.job().returncode, 2)
        self.assertEqual(self.job("--help").returncode, 0)

    def test_a_finished_job_dir_is_purged_after_seven_days_not_before(self):
        os.makedirs(self.jobs)
        for name, days in (("j-aged", 7.5), ("j-fresh", 6.5)):
            d = os.path.join(self.jobs, name)
            os.mkdir(d)
            t = time.time() - days * 86400
            os.utime(d, (t, t))
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.job("gate", b, *GREP_ALPHA)
        self.assertFalse(os.path.exists(os.path.join(self.jobs, "j-aged")))
        self.assertTrue(os.path.exists(os.path.join(self.jobs, "j-fresh")))

    def test_wait_on_an_unknown_job_is_a_usage_error(self):
        r = self.job("wait", "j-nope")
        self.assertEqual(r.returncode, 2)
        self.assertIn("j-nope", r.stderr)

    def test_cancel_of_a_finished_job_says_so_and_is_not_an_error(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        job = self.last_json(self.job("gate", b, *GREP_ALPHA))["job"]
        c = self.job("cancel", job)
        self.assertEqual(c.returncode, 0)
        self.assertIn("already finished", c.stderr)

    def test_status_names_the_state_without_waiting(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        first = self.last_json(self.job("gate", b, "--max-wait", "0.2", "--cmd", "sleep 30; grep -q alpha code.txt"))
        r = self.job("status", first["job"])
        self.assertEqual(r.returncode, 10)
        self.assertIs(self.last_json(r)["running"], True)


class FakeMutate(Base):
    """MUTATE_JOB_MUTATE swaps in a script that prints what the real one would, for outcomes that are hard to cause."""

    def fake(self, out, rc):
        path = os.path.join(self.tmp.name, "fake-mutate")
        with open(path, "w") as fh:
            fh.write('#!/bin/sh\n[ "$1" = "--check" ] && exit 0\ncat <<\'EOF\'\n' + out + "\nEOF\nexit " + str(rc) + "\n")
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTATE"] = path

    def run_fake(self, out, rc):
        self.fake(out, rc)
        return self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--timeout", "20", *GREP_ALPHA)

    def test_entries_that_were_not_run_exit_2_and_are_named_without_a_problem(self):
        r = self.run_fake("1/2 NOT-RUN [m1 a] code.txt: 'q' -> 'r' (OLD missing)\n2/2 CAUGHT [m2 b] code.txt: 'x' -> 'y' (exit 1)\n"
                          "1 caught, 0 survived, 1 not run", 2)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["total"], j["caught"], j["notRun"], j["problem"]), (2, 2, 1, 1, ""))
        self.assertEqual(len(j["notRunLines"]), 1)
        self.assertIn("NOT-RUN [m1 a]", j["notRunLines"][0])

    def test_flaky_entries_are_counted_as_not_run_named_and_exit_2_without_a_problem(self):
        r = self.run_fake("1/2 FLAKY [m1 a] code.txt: 'x' -> 'y' (exit 1; the unchanged tree also failed on a rerun (exit 1))\n"
                          "2/2 CAUGHT [m2 b] code.txt: 'x' -> 'z' (exit 1)\n1 caught, 0 survived, 1 not run", 2)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["total"], j["caught"], j["survived"], j["notRun"], j["problem"]), (2, 2, 1, 0, 1, ""))
        self.assertEqual(len(j["notRunLines"]), 1)
        self.assertIn("FLAKY [m1 a]", j["notRunLines"][0])
        self.assertEqual(j["survivors"], [])

    def test_unresolved_entries_are_counted_apart_named_and_exit_2_without_a_problem(self):
        r = self.run_fake("1/3 UNRESOLVED [m1 a] code.txt: 'x' -> 'y' (exit 124; the timeout repeated alone)\n"
                          "2/3 CAUGHT [m2 b] code.txt: 'x' -> 'z' (exit 1)\n3/3 SURVIVED [m3 c] code.txt: 'x' -> 'w'\n"
                          "1 caught, 1 survived, 0 not run, 1 unresolved", 2)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["total"], j["caught"], j["survived"], j["notRun"], j["unresolved"], j["problem"]),
                         (2, 3, 1, 1, 0, 1, ""))
        self.assertEqual([x["id"] for x in j["survivors"]], ["3"])  # (the fake batch has one entry, so ids are positions) an unresolved entry is not a survivor
        self.assertEqual(len(j["unresolvedLines"]), 1)
        self.assertIn("UNRESOLVED [m1 a]", j["unresolvedLines"][0])

    def test_a_timeout_catch_the_re_check_could_not_run_is_unresolved_never_caught(self):
        r = self.run_fake("1/2 UNRESOLVED [m1 a] code.txt: 'x' -> 'y' (exit 124; the serial re-check could not run)\n"
                          "2/2 CAUGHT [m2 b] code.txt: 'x' -> 'z' (exit 1)\n1 caught, 0 survived, 0 not run, 1 unresolved", 2)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["total"], j["caught"], j["survived"], j["notRun"], j["unresolved"], j["problem"]),
                         (2, 2, 1, 0, 0, 1, ""))
        self.assertEqual((j["survivors"], j["notRunLines"]), ([], []))
        self.assertEqual(j["unresolvedLines"], ["1/2 UNRESOLVED [m1 a] code.txt: 'x' -> 'y' (exit 124; the serial re-check could not run)"])

    def test_a_not_run_and_a_flaky_from_the_re_check_are_not_run_never_caught(self):
        not_run = "1/3 NOT-RUN [m1 a] code.txt: 'x' -> 'y' (CMD could not run (exit 127); serial re-check)"
        flaky = "2/3 FLAKY [m2 b] code.txt: 'x' -> 'z' (exit 1; the unchanged tree also failed on a rerun (exit 1): a flaky test or an environment problem, not a catch; serial re-check)"
        r = self.run_fake(not_run + "\n" + flaky + "\n3/3 CAUGHT [m3 c] code.txt: 'x' -> 'w' (exit 1)\n1 caught, 0 survived, 2 not run", 2)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["total"], j["caught"], j["survived"], j["notRun"], j["unresolved"], j["problem"]),
                         (2, 3, 1, 0, 2, 0, ""))
        self.assertEqual((j["notRunLines"], j["survivors"], j["unresolvedLines"]), ([not_run, flaky], [], []))

    def test_a_summary_without_unresolved_reports_zero(self):
        j = self.last_json(self.run_fake("1/1 CAUGHT [m1 a] code.txt: 'x' -> 'y' (exit 1)\n1 caught, 0 survived, 0 not run", 0))
        self.assertEqual((j["unresolved"], j["unresolvedLines"], j["total"]), (0, [], 1))

    def test_unresolved_lines_are_capped_at_ten(self):
        # the cap on unresolvedLines was pinned by no test
        lines = "\n".join(f"{i}/12 UNRESOLVED [m{i}] code.txt: 'q' -> 'r' (exit 124; the timeout repeated alone)" for i in range(1, 13))
        j = self.last_json(self.run_fake(lines + "\n0 caught, 0 survived, 0 not run, 12 unresolved", 2))
        self.assertEqual((j["unresolved"], len(j["unresolvedLines"])), (12, 10))
        self.assertIn("UNRESOLVED [m1]", j["unresolvedLines"][0])      # the first ten, not the last
        self.assertIn("UNRESOLVED [m10]", j["unresolvedLines"][-1])

    def test_not_run_lines_are_capped_at_ten(self):
        lines = "\n".join(f"{i}/12 NOT-RUN [m{i}] code.txt: 'q' -> 'r' (OLD missing)" for i in range(1, 13))
        j = self.last_json(self.run_fake(lines + "\n0 caught, 0 survived, 12 not run", 2))
        self.assertEqual((j["notRun"], len(j["notRunLines"])), (12, 10))
        self.assertIn("NOT-RUN [m1]", j["notRunLines"][0])  # the first ten, not the last
        self.assertIn("NOT-RUN [m10]", j["notRunLines"][-1])

    def test_only_whole_verdict_and_summary_lines_count_not_noise_that_contains_them(self):
        r = self.run_fake("note: see 7/9 SURVIVED [x] in the log and 5 caught, 5 survived, 5 not run so far\n"
                          "1/1 CAUGHT [m1 a] code.txt: 'x' -> 'y' (exit 1)\n1 caught, 0 survived, 0 not run", 0)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["total"], j["caught"], j["survived"], j["notRun"]), (0, 1, 1, 0, 0))
        self.assertEqual(j["survivors"], [])  # "7/9 SURVIVED" inside a line is not a verdict

    def test_a_survivor_line_is_mutates_whole_line_and_an_empty_id_falls_back_to_its_number(self):
        line = "1/1 SURVIVED [ a long label that goes on and on] code.txt: 'alpha' -> 'ALPHA'"
        self.fake(line + "\n0 caught, 1 survived, 0 not run", 1)
        b = self.batch([{"id": "", "file": "code.txt", "old": "alpha", "new": "ALPHA"}])
        j = self.last_json(self.job("gate", b, "--timeout", "20", *GREP_ALPHA))
        self.assertEqual(j["survivors"], [{"id": "1", "line": line}])

    def test_mutate_exit_3_says_a_file_was_not_restored(self):
        r = self.run_fake("1/1 CAUGHT [m1 a] code.txt: 'x' -> 'y' (exit 1)\n1 caught, 0 survived, 0 not run", 3)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"]), (3, 3))
        self.assertIn("not restored", j["problem"])

    def test_progress_counts_the_verdict_lines_printed_so_far(self):
        path = os.path.join(self.tmp.name, "fake-mutate")
        with open(path, "w") as fh:
            fh.write('#!/bin/sh\n[ "$1" = "--check" ] && exit 0\n'
                     "echo \"1/4 CAUGHT [m1] code.txt: 'a' -> 'b' (exit 1)\"\n"
                     "echo \"2/4 SURVIVED [m2] code.txt: 'a' -> 'c'\"\nsleep 30\n")
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTATE"] = path
        b = self.batch([self.mut(f"m{i}", "alpha", f"A{i}") for i in range(4)])
        first = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--timeout", "30", *GREP_ALPHA))
        end = time.monotonic() + 30
        j = first
        while time.monotonic() < end and j.get("done") != 2:
            time.sleep(0.1)
            j = self.last_json(self.job("status", first["job"]))
        self.assertEqual((j["running"], j["phase"], j["done"], j["total"]), (True, "mutate", 2, 4))

    def check_argv(self, *flags):
        """What the fake mutate's --check call was given, one argument per line."""
        log = os.path.join(self.tmp.name, "check-argv")
        path = os.path.join(self.tmp.name, "fake-mutate")
        with open(path, "w") as fh:
            fh.write(f'#!/bin/sh\nif [ "$1" = "--check" ]; then printf "%s\\n" "$@" > {log}; exit 0; fi\n'
                     "echo \"1/1 CAUGHT [m1] code.txt: 'a' -> 'b' (exit 1)\"\necho '1 caught, 0 survived, 0 not run'\n")
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTATE"] = path
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, *flags, "--timeout", "20", *GREP_ALPHA)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(log) as fh:
            return fh.read().splitlines(), b

    def test_gate_limits_hands_the_check_the_limits_and_the_test_command(self):
        argv, b = self.check_argv("--limits")
        self.assertEqual(argv, ["--check", b, "--limits", "--", "sh", "-c", "grep -q alpha code.txt"])

    def test_gate_without_limits_checks_as_before(self):
        argv, b = self.check_argv()
        self.assertEqual(argv, ["--check", b])

    def test_a_no_coverage_line_is_a_survivor(self):
        line = "2/2 NO-COVERAGE [m2 b] code.txt: 'x' -> 'y' (no test module executed line 3; not run)"
        self.fake("1/2 CAUGHT [m1 a] code.txt: 'q' -> 'r' (exit 1)\n" + line + "\n1 caught, 1 survived, 0 not run", 1)
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "beta", "BETA")])
        r = self.job("gate", b, "--timeout", "20", *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"], j["survived"], j["total"]), (1, 1, 1, 2))
        self.assertEqual(j["survivors"], [{"id": "m2", "line": line}])

    def test_the_summary_line_is_the_one_mutate_prints_last_and_only(self):
        j = self.last_json(self.run_fake("1/1 SURVIVED [m1 a] code.txt: 'x' -> 'y'\n0 caught, 1 survived, 0 not run", 1))
        self.assertEqual((j["total"], j["survived"], [s["id"] for s in j["survivors"]]), (1, 1, ["m1"]))


class RecheckLimit(Base):
    """mutate-job gives mutate the un-widened limit for the serial re-check, and its serial baselines with the verdict cache."""

    def recorder(self, out="1/1 CAUGHT [m1 a] code.txt: 'x' -> 'y' (exit 1)\n1 caught, 0 survived, 0 not run", rc=0):
        """A fake mutate that writes its arguments and MUTATE_BASELINES, then prints OUT."""
        path = os.path.join(self.tmp.name, "fake-mutate")
        self.seen = os.path.join(self.tmp.name, "seen")
        with open(path, "w") as fh:
            fh.write('#!/bin/sh\n[ "$1" = "--check" ] && exit 0\n'
                     f'echo "$@" > {self.seen}\necho "${{MUTATE_BASELINES-unset}}" >> {self.seen}\n'
                     "cat <<'EOF'\n" + out + f"\nEOF\nexit {rc}\n")
        os.chmod(path, 0o755)
        self.env.update({"MUTATE_JOB_MUTATE": path, "MUTATE_FREE_CORES": "4", "MUTATE_BASELINES": "stale"})   # 999: a caller's stale value

    def gate(self, *flags, own=None):
        second = self.mut("m2", "beta", "BETA")
        if own:
            second["cmd"] = own
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), second])
        r = self.job("gate", b, *flags, *GREP_ALPHA)
        with open(self.seen) as fh:
            argv, baseline = fh.read().splitlines()
        return argv.split(), baseline, self.last_json(r), r

    def value(self, argv, flag):
        return argv[argv.index(flag) + 1]

    def test_a_sharded_run_gets_the_unwidened_limit_for_the_recheck_and_the_serial_baseline(self):
        self.recorder()
        argv, baseline, j, _ = self.gate("--shards", "2", "--cache")
        self.assertEqual((self.value(argv, "--timeout"), self.value(argv, "--recheck-timeout")), ("90", "60"))
        [[command, seconds]] = json.loads(baseline)
        self.assertEqual(command, ["sh", "-c", "grep -q alpha code.txt"])
        self.assertTrue(0 < seconds < 5, baseline)

    def test_each_command_of_the_batch_gets_its_own_baseline(self):
        self.recorder()
        _, baseline, _, _ = self.gate("--shards", "2", "--cache", own="sleep 1; grep -q beta code.txt")
        got = {command[2]: seconds for command, seconds in json.loads(baseline)}
        self.assertEqual(sorted(got), ["grep -q alpha code.txt", "sleep 1; grep -q beta code.txt"])
        self.assertLess(got["grep -q alpha code.txt"], 1, got)
        self.assertGreaterEqual(got["sleep 1; grep -q beta code.txt"], 1, got)

    def test_a_given_timeout_means_no_baseline_and_no_recheck_limit(self):
        self.recorder()
        argv, baseline, _, _ = self.gate("--shards", "2", "--cache", "--timeout", "20")
        self.assertNotIn("--recheck-timeout", argv)
        self.assertEqual(baseline, "unset")

    def test_a_run_without_shards_gets_no_recheck_limit_and_without_the_cache_no_baseline(self):
        self.recorder()
        argv, baseline, _, _ = self.gate()
        self.assertNotIn("--recheck-timeout", argv)
        self.assertEqual(baseline, "unset")

    def test_the_mutation_box_is_given_no_recheck_limit(self):
        log = os.path.join(self.tmp.name, "mutbox-argv.txt")
        OnTheMutationBox.fake_mutbox(self, f'echo "$@ ${{MUTATE_BASELINES-unset}}" > {log}\n'
                                           'echo "1/1 CAUGHT [m1 m1] code.txt: x (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        self.env["MUTATE_BASELINES"] = "stale"
        self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--shards", "2", "--cache", *GREP_ALPHA)
        with open(log) as fh:
            argv = fh.read().split()
        self.assertNotIn("--recheck-timeout", argv)
        self.assertEqual(argv[-1], "unset")

    def test_a_cached_timeout_is_counted_unresolved_and_reused_never_caught(self):
        self.recorder("1/1 UNRESOLVED [m1 a] code.txt: 'x' -> 'y' (exit 124; the timeout repeated alone; cached)\n"
                      "0 caught, 0 survived, 0 not run, 1 unresolved", 2)
        _, _, j, r = self.gate("--shards", "2", "--cache")
        self.assertEqual((r.returncode, j["caught"], j["survived"], j["unresolved"], j["total"], j["reused"]), (2, 0, 0, 1, 1, 1), j)


class Limits(Base):
    """gate --limits: mutate --check --limits judges the batch's shape, and a refusal is a check: problem before any baseline."""

    def test_gate_limits_refuses_19_entries_before_any_baseline(self):
        self.write("code.txt", "".join(f"line{i:02d}\n" for i in range(1, 21)))
        count = os.path.join(self.tmp.name, "count")
        b = self.batch([dict(self.mut(f"m{i}", f"line{i:02d}", f"LINE{i:02d}")) for i in range(1, 20)])
        r = self.job("gate", b, "--limits", "--cmd", f"echo x >> {count}; true")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"], j["total"]), (2, 2, 0), j)
        self.assertTrue(j["problem"].startswith("check: "), j["problem"])
        self.assertIn("19/19 BAD [m19 m19] code.txt: 'line19' (--limits: more than 18 entries)", j["problem"])
        self.assertFalse(os.path.exists(count) and open(count).read())

    def test_gate_without_limits_runs_the_same_19_entries(self):
        self.write("code.txt", "".join(f"line{i:02d}\n" for i in range(1, 21)))
        b = self.batch([dict(self.mut(f"m{i}", f"line{i:02d}", f"LINE{i:02d}")) for i in range(1, 20)])
        r = self.job("gate", b, "--cmd", "true")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["total"], j["survived"]), (1, 19, 19), j)

    def test_gate_limits_refuses_a_full_suite_test_command(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--limits", "--cmd", "grep -q alpha code.txt && python3 -m unittest"))
        self.assertEqual(j["exit"], 2, j)
        self.assertIn("--limits: its test command runs the full suite (python -m unittest with no test names)", j["problem"])


class PerCommand(Base):
    """A batch whose entries carry their own "cmd" : no --cmd needed, each command gets its own baseline."""

    def own(self, id, old, new, cmd):
        return dict(self.mut(id, old, new), cmd=cmd)

    def test_no_cmd_is_needed_when_every_entry_has_its_own(self):
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q alpha code.txt"), self.own("m2", "beta", "BETA", "grep -q beta code.txt")])
        r = self.job("gate", b)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["total"], j["caught"], j["survived"]), (0, 2, 2, 0), r.stderr + str(j))

    def test_one_entry_without_a_cmd_still_needs_the_runner_or_a_cmd(self):
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q alpha code.txt"), self.mut("m2", "beta", "BETA")])
        r = self.job("gate", b)
        self.assertEqual(r.returncode, 2)
        self.assertIn("test command", r.stderr)

    def test_each_command_gets_its_own_baseline_and_a_red_one_names_itself(self):
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q alpha code.txt"), self.own("m2", "beta", "BETA", "grep -q gamma code.txt")])
        r = self.job("gate", b)
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("grep -q gamma code.txt", j["problem"])      # the failing command is named
        self.assertIn("unchanged tree", j["problem"])
        self.assertEqual((j["total"], j["caught"]), (0, 0))

    def test_a_single_command_is_not_named_in_a_baseline_problem(self):
        # one command, an entry's own: the problem says "baseline: the test command fails", with no "(command)" suffix
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q gamma code.txt")])
        j = self.last_json(self.job("gate", b))
        self.assertEqual(j["exit"], 2, j)
        self.assertTrue(j["problem"].startswith("baseline: the test command fails on the unchanged tree"), j["problem"])
        self.assertNotIn("(grep", j["problem"])

    def test_the_default_command_is_baselined_only_for_entries_that_use_it(self):
        # m1 uses --cmd; m2 has its own. A --cmd that is red on the unchanged tree is a problem only when an entry uses it.
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q alpha code.txt"), self.own("m2", "beta", "BETA", "grep -q beta code.txt")])
        j = self.last_json(self.job("gate", b, "--cmd", "grep -q gamma code.txt"))
        self.assertEqual((j["exit"], j["total"], j["caught"]), (0, 2, 2), j)

    def test_an_entrys_own_cmd_runs_instead_of_the_batch_cmd_when_both_are_given(self):
        # the gate passes --cmd for every batch and each entry carries its own cmd. --cmd "true" can never catch a
        # mutant, so a CAUGHT can only come from the entry's own command; the entry without one still uses --cmd.
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q alpha code.txt"), self.mut("m2", "beta", "BETA")])
        j = self.last_json(self.job("gate", b, "--cmd", "true"))
        self.assertEqual((j["total"], j["caught"], j["survived"]), (2, 1, 1), j)
        self.assertEqual([x["id"] for x in j["survivors"]], ["m2"], j)

    def test_two_entries_with_different_cmds_each_run_their_own_not_the_batch_cmd(self):
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q alpha code.txt"), self.own("m2", "beta", "BETA", "grep -q beta code.txt")])
        j = self.last_json(self.job("gate", b, "--cmd", "true"))
        self.assertEqual((j["exit"], j["total"], j["caught"], j["survived"]), (0, 2, 2, 0), j)

    def counter(self, name, extra):
        c = os.path.join(self.tmp.name, name)
        return f"echo x >> {c}; N=$(wc -l < {c}); {extra}; true", c

    def test_pair_order_runs_both_of_a_command_before_the_next_and_names_the_second_run(self):
        # A is green once and red on its second run; B is red always. Both runs of A come before B's first, so the problem names A's second run
        a, _ = self.counter("a", '[ "$N" -ne 2 ] || exit 1')
        b = self.batch([self.own("m1", "alpha", "ALPHA", a), self.own("m2", "beta", "BETA", "exit 1")])
        j = self.last_json(self.job("gate", b))
        self.assertEqual(j["exit"], 2, j)
        self.assertIn("(second run)", j["problem"])
        self.assertIn(f"({a})", j["problem"])

    def test_two_entries_with_one_command_share_one_baseline_and_the_problem_does_not_name_it(self):
        c, _ = self.counter("c", "exit 1")
        b = self.batch([self.own("m1", "alpha", "ALPHA", c), self.own("m2", "beta", "BETA", c)])
        j = self.last_json(self.job("gate", b))
        self.assertEqual(j["exit"], 2, j)
        self.assertTrue(j["problem"].startswith("baseline: the test command fails"), j["problem"])

    def test_the_default_command_is_not_named_in_a_mixed_batch_so_a_name_means_an_entrys_own_cmd(self):
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q alpha code.txt"), self.mut("m2", "beta", "BETA")])
        j = self.last_json(self.job("gate", b, "--cmd", "exit 1"))
        self.assertEqual(j["exit"], 2, j)
        self.assertTrue(j["problem"].startswith("baseline: the test command fails"), j["problem"])

    def test_killed_by_memory_names_the_command_that_was_killed(self):
        # {which} on the killed-by-memory message had no test; the older ones use one command, so which is empty
        killer = "kill -9 $$"
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q alpha code.txt"), self.own("m2", "beta", "BETA", killer)])
        j = self.last_json(self.job("gate", b))
        self.assertEqual(j["exit"], 2, j)
        self.assertIn(f"baseline ({killer}): killed-by-memory", j["problem"])

    def test_a_link_problem_names_the_command_that_made_it(self):
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q alpha code.txt"),
                        self.own("m2", "beta", "BETA", "cp code.txt c2.txt; rm code.txt; ln -s c2.txt code.txt")])
        j = self.last_json(self.job("gate", b))
        self.assertEqual(j["exit"], 3, j)
        self.assertIn("baseline (cp code.txt c2.txt", j["problem"])


class SuiteEnv(Base):
    def test_the_nested_env_drops_a_worker_or_lock_marker_the_suite_inherited(self):
        self.tearDown()
        with unittest.mock.patch.dict(os.environ, {"MUTBOX_WORKER": "1", "HEAVY_LOCK_HELD": "/x"}):
            self.setUp()
        self.assertNotIn("MUTBOX_WORKER", self.env)
        self.assertNotIn("HEAVY_LOCK_HELD", self.env)


class LightLane(Base):
    """a batch whose test commands run only modules that tests/run_all.py measured under 10 s on each of their last
    3 runs (bugbait/module_timings) skips the heavy lock: it neither queues nor holds it, and says "lane": "light".
    A slower, unmeasured or unrecognised suite still queues on the lock ("lane": "heavy")."""

    # logs what the suite sees: HEAVY_LOCK_HELD, and whether the heavy lock can be taken (no: the job, or another, holds it)
    FAKE = ("import fcntl, os, unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_alpha(self):\n"
            "        with open(os.environ['HEAVY_LOCK'], 'a') as lk:\n"
            "            try:\n"
            "                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "                state = 'free'\n"
            "            except OSError:\n"
            "                state = 'taken'\n"
            "        with open(os.environ['LANE_SEEN'], 'a') as fh:\n"
            "            fh.write(os.environ.get('HEAVY_LOCK_HELD', 'unset') + '\\n')\n"
            "        with open(os.environ['LANE_SEEN'] + '.lock', 'a') as fh:\n"
            "            fh.write(state + '\\n')\n"
            "        code = open('code.txt').read()\n"
            "        if 'alpha' in code and os.environ.get('LANE_SLEEP'):\n"
            "            import time; time.sleep(float(os.environ['LANE_SLEEP']))\n"      # the unchanged tree only: the baseline is slow, a mutant fails at once
            "        self.assertIn('alpha', code)\n")
    CMD = ["--cmd", "python3 -m unittest tests.test_fake"]

    def setUp(self):
        super().setUp()
        os.mkdir(os.path.join(self.repo, "tests"))
        self.write("tests/test_fake.py", self.FAKE)
        subprocess.run(GIT + ["-C", self.repo, "add", "-A"], check=True)
        subprocess.run(GIT + ["-C", self.repo, "commit", "-qm", "fake"], check=True)
        self.env["RUN_ALL_TIMINGS"] = os.path.join(self.tmp.name, "timings.json")
        self.env["LANE_SEEN"] = os.path.join(self.tmp.name, "seen")
        self.env.pop("MUTATE_JOB_LIGHT_LANE", None)

    def timings(self, data):
        with open(self.env["RUN_ALL_TIMINGS"], "w") as fh:
            json.dump(data, fh)

    def seen(self):
        with open(self.env["LANE_SEEN"]) as fh:
            return fh.read().split()

    def test_a_suite_measured_under_ten_seconds_runs_while_another_job_holds_the_heavy_lock(self):
        self.timings({"test_fake": [1.0, 2.0, 1.5]})
        HeldLockGoesToTheBox.hold(self)
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--max-wait", "40", *self.CMD)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["lane"], j["caught"], j["ranOn"]), (0, "light", 1, "local"), r.stdout + r.stderr)
        self.assertNotIn("queuedS", j)
        self.assertIsNotNone(j["baselineS"])      # the baseline still runs and sizes the timeout
        self.assertIn("test_fake", j["laneWhy"])
        self.assertEqual(set(self.seen()), {"unset"}, "a light job does not hold the lock, so it must not tell its suite it does")

    def lock_states(self):
        with open(self.env["LANE_SEEN"] + ".lock") as fh:
            return set(fh.read().split())

    def test_a_light_job_never_holds_the_heavy_lock_even_when_it_is_free(self):
        self.timings({"test_fake": [1.0, 1.0, 1.0]})
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--max-wait", "40", *self.CMD)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["lane"]), (0, "light"), r.stdout + r.stderr)
        self.assertEqual(self.lock_states(), {"free"}, "another heavy job would have queued behind this light one")

    def test_a_light_batch_the_box_does_not_run_runs_here_without_queueing(self):
        self.timings({"test_fake": [1.0, 1.0, 1.0]})
        HeldLockGoesToTheBox.hold(self)
        OnTheMutationBox.fake_mutbox(self, 'echo "mutbox: no answer" >&2\nexit 2\n')
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--max-wait", "20", *self.CMD)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["lane"], j["ranOn"], j["caught"]), (0, "light", "local", 1), r.stdout + r.stderr)
        self.assertNotIn("queuedS", j)

    def test_a_light_suite_whose_baseline_takes_ten_seconds_is_demoted_and_queues_for_the_lock(self):
        # option b: three fast runs on record, but the module got slower; the baseline shows it, so the
        # mutations run heavy: queued for the lock, holding it, and telling the suite so
        self.timings({"test_fake": [1.0, 1.0, 1.0]})
        self.env["LANE_SLEEP"] = "10.2"
        holder = HeldLockGoesToTheBox.hold(self, 120)
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--max-wait", "0.5", *self.CMD)
        j = self.last_json(r)
        Waiting.until_phase(self, j["job"], "queued", limit=90)
        os.killpg(holder.pid, signal.SIGKILL)
        r = self.job("wait", j["job"], "--max-wait", "60")
        done = self.last_json(r)
        self.assertEqual((r.returncode, done["lane"], done["caught"]), (0, "heavy", 1), r.stdout + r.stderr)
        self.assertIn("baseline", done["laneWhy"])
        self.assertIn("queuedS", done)
        self.assertEqual(self.seen()[-1], self.env["HEAVY_LOCK"], "the mutation run was not told the job holds the lock")

    def queued_then_heavy(self):
        """Gate with the lock held: the job queues; once the holder ends it runs. Returns its result line."""
        holder = HeldLockGoesToTheBox.hold(self)
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--max-wait", "1.5", *self.CMD)
        self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
        j = self.last_json(r)
        self.assertEqual(self.last_json(self.job("status", j["job"]))["phase"], "queued")
        os.killpg(holder.pid, signal.SIGKILL)
        r = self.job("wait", j["job"], "--max-wait", "40")
        done = self.last_json(r)
        self.assertEqual((r.returncode, done["lane"], done["caught"]), (0, "heavy", 1), r.stdout + r.stderr)
        self.assertIn("queuedS", done)
        return done

    def test_a_suite_with_one_slow_run_among_its_last_three_still_queues(self):
        self.timings({"test_fake": [1.0, 1.0, 12.0]})
        self.assertIn("test_fake", self.queued_then_heavy()["laneWhy"])

    def test_an_unmeasured_suite_still_queues(self):
        self.timings({"test_other": [1.0, 1.0, 1.0]})
        self.queued_then_heavy()

    def test_a_suite_measured_only_twice_still_queues(self):
        self.timings({"test_fake": [1.0, 1.0]})
        self.queued_then_heavy()

    def test_the_lane_can_be_turned_off(self):
        self.timings({"test_fake": [1.0, 1.0, 1.0]})
        self.env["MUTATE_JOB_LIGHT_LANE"] = "off"
        self.queued_then_heavy()

    def test_a_heavy_job_with_the_lock_free_says_heavy_and_holds_it(self):
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--max-wait", "40", *self.CMD)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["lane"]), (0, "heavy"), r.stdout + r.stderr)
        self.assertEqual(set(self.seen()), {self.env["HEAVY_LOCK"]})
        self.assertEqual(self.lock_states(), {"taken"})


class Pure(unittest.TestCase):
    def setUp(self):
        self.m = load_module()

    def test_timeout_for(self):
        # max(60, ceil(3 x slowest baseline)); a 5 s baseline once got 15 s and a loaded box killed good runs
        self.assertEqual(self.m.timeout_for(0.1), 60)
        self.assertEqual(self.m.timeout_for(5), 60)     # never 15
        self.assertEqual(self.m.timeout_for(20), 60)
        self.assertEqual(self.m.timeout_for(20.1), 61)  # ceil(60.3)
        self.assertEqual(self.m.timeout_for(100), 300)

    def test_timeout_floor_reads_the_override_at_least_1_and_ignores_a_non_number(self):
        for val, want in (("7", 7), ("0", 1), ("-5", 1), ("abc", 60), ("", 60)):
            with unittest.mock.patch.dict(os.environ, {"MUTATE_JOB_TIMEOUT_FLOOR": val}):
                self.assertEqual(self.m.timeout_floor(), want, val)
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("MUTATE_JOB_TIMEOUT_FLOOR", None)
            self.assertEqual(self.m.timeout_floor(), 60)

    def test_timeout_for_scales_by_one_plus_half_per_extra_shard(self):
        self.assertEqual(self.m.timeout_for(20.1, 1), 61)
        self.assertEqual(self.m.timeout_for(20.1, 2), 92)   # 61 x 1.5, rounded up
        self.assertEqual(self.m.timeout_for(20.1, 4), 153)  # 61 x 2.5, rounded up
        self.assertEqual(self.m.timeout_for(5, 2), 90)      # the floor widens too

    def test_parse_verdicts_reads_only_verdict_lines(self):
        out = ("1/3 CAUGHT [m1 a] code.txt: 'x' -> 'y' (exit 1)\n"
               "2/3 SURVIVED [m2 b] code.txt: 'x' -> 'z'\n"
               "3/3 NOT-RUN [m3 c] code.txt: 'q' -> 'r' (OLD missing)\n"
               "mutate: some stderr line\n"
               "1 caught, 1 survived, 1 not run\n")
        v = self.m.parse_verdicts(out)
        self.assertEqual([(i, kind) for i, kind, _ in v], [(1, "CAUGHT"), (2, "SURVIVED"), (3, "NOT-RUN")])
        self.assertEqual(self.m.parse_summary(out), (1, 1, 1))
        self.assertEqual(self.m.parse_summary(out + "x"), (1, 1, 1))
        self.assertEqual(self.m.parse_unresolved("1 caught, 0 survived, 0 not run, 2 unresolved\n"), 2)
        self.assertEqual(self.m.parse_summary("1 caught, 0 survived, 0 not run, 2 unresolved\n"), (1, 0, 0))
        self.assertEqual(self.m.parse_unresolved(out), 0)

    def test_tail_keeps_the_end_of_long_text(self):
        self.assertEqual(self.m.tail("x" * 50 + "THE ERROR", 9), "...THE ERROR")
        self.assertEqual(self.m.tail("short", 9), "short")

    def test_alive_is_false_for_a_zombie(self):
        p = subprocess.Popen(["sh", "-c", "exit 0"])
        time.sleep(0.3)  # exited, not yet waited for: a zombie
        try:
            self.assertFalse(self.m.alive(p.pid))
        finally:
            p.wait()
        self.assertTrue(self.m.alive(os.getpid()))

    def test_parse_verdicts_reads_no_coverage(self):
        line = "2/2 NO-COVERAGE [m2 b] code.txt: 'x' -> 'y' (no test module executed line 3; not run)"
        out = "1/2 CAUGHT [m1 a] code.txt: 'q' -> 'r' (exit 1)\n" + line + "\n1 caught, 1 survived, 0 not run\n"
        self.assertEqual(self.m.parse_verdicts(out), [(1, "CAUGHT", "1/2 CAUGHT [m1 a] code.txt: 'q' -> 'r' (exit 1)"), (2, "NO-COVERAGE", line)])
        self.assertEqual(self.m.parse_summary(out), (1, 1, 0))

    def test_parse_summary_is_none_without_a_summary_line(self):
        self.assertIsNone(self.m.parse_summary("1/1 CAUGHT x\n"))


class HeavyLock(Base):
    """a second heavy job waits (phase `queued`) instead of starting, so gates, installs and
    mutation runs cannot all start at once on a 7.9 GB box."""

    def test_the_job_tells_its_test_command_it_holds_the_lock(self):
        # a wrapper script reads HEAVY_LOCK_HELD so an install run inside the job does not wait on the job's own lock
        out = os.path.join(self.tmp.name, "held.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--cmd", f'printf %s "$HEAVY_LOCK_HELD" > {out}; grep -q alpha code.txt'))
        r = self.job("wait", j["job"], "--max-wait", "30")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(out) as fh:
            self.assertEqual(fh.read(), self.env["HEAVY_LOCK"])

    def test_the_baseline_run_and_every_mutation_run_get_the_marker(self):
        # the last write alone cannot tell the baseline run from the mutation runs: log every run
        out = os.path.join(self.tmp.name, "held-all.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--cmd", f'printf "%s\\n" "${{HEAVY_LOCK_HELD-unset}}" >> {out}; grep -q alpha code.txt'))
        self.assertEqual(self.job("wait", j["job"], "--max-wait", "30").returncode, 0)
        with open(out) as fh:
            lines = fh.read().split()
        self.assertGreaterEqual(len(lines), 2, lines)   # the baseline and the one mutation
        self.assertEqual(set(lines), {self.env["HEAVY_LOCK"]})

    def test_the_default_lock_is_the_one_npm_gh_uses(self):
        # with HEAVY_LOCK unset both tools must name ~/.cache/heavy-job.lock (a typo on one side splits the lock)
        home = os.path.join(self.tmp.name, "home")
        os.makedirs(home)
        self.env.pop("HEAVY_LOCK")
        self.env["HOME"] = home
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--max-wait", "0.1", *GREP_ALPHA))
        self.assertEqual(self.job("wait", j["job"], "--max-wait", "30").returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(home, ".cache", "heavy-job.lock")))

    def test_no_marker_when_the_lock_is_off(self):
        self.env["HEAVY_LOCK"] = "off"
        out = os.path.join(self.tmp.name, "held.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--cmd", f'printf %s "${{HEAVY_LOCK_HELD-unset}}" > {out}; grep -q alpha code.txt'))
        self.assertEqual(self.job("wait", j["job"], "--max-wait", "30").returncode, 0)
        with open(out) as fh:
            self.assertEqual(fh.read(), "unset")

    def test_heavy_lock_off_lets_jobs_run_together(self):
        self.env["HEAVY_LOCK"] = "off"
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        slow = ["--cmd", "sleep 30; grep -q alpha code.txt"]
        first = self.last_json(self.job("gate", b, "--max-wait", "0.1", *slow))
        second = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--timeout", "30", *slow))
        end = time.monotonic() + 30
        while self.last_json(self.job("status", second["job"])).get("phase") != "mutate":
            self.assertLess(time.monotonic(), end)
            time.sleep(0.1)


class TearDownKillsGroups(Base):
    """a job's baseline and mutate runs live in their own sessions, named only by baseline.pid and mutate.pid. A job killed on purpose
    leaves them behind, still writing into tmp: the next tmp.cleanup() then fails 'Directory not empty'. tearDown kills both groups first."""

    def leftover(self, name):
        job = os.path.join(self.jobs, "j1")
        os.makedirs(job, exist_ok=True)
        # a group leader with a child of its own, in its own session, as run_capped starts one
        proc = subprocess.Popen(["sh", "-c", "sleep 60 & wait"], start_new_session=True)
        self.addCleanup(lambda: (self.kill_group(proc.pid), proc.wait()))
        with open(os.path.join(job, name), "w") as fh:
            fh.write(f"{proc.pid} 0")
        return proc

    @staticmethod
    def kill_group(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass

    def group_gone(self, proc):
        proc.wait(timeout=10)
        end = time.monotonic() + 10
        while time.monotonic() < end:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    def test_a_leftover_baseline_group_and_mutate_group_are_gone_after_tear_down(self):
        base = self.leftover("baseline.pid")
        mut = self.leftover("mutate.pid")
        self.tearDown()
        self.assertTrue(self.group_gone(base), "baseline group survived tearDown")
        self.assertTrue(self.group_gone(mut), "mutate group survived tearDown")


class HolderPure(unittest.TestCase):
    def setUp(self):
        self.m = load_module()
        fh = tempfile.NamedTemporaryFile(delete=False)
        fh.close()
        self.path = fh.name
        self.addCleanup(os.unlink, self.path)
        st = os.stat(self.path)
        self.at = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"

    def test_the_holder_is_the_flock_line_of_this_file_not_a_waiter_or_another_file(self):
        table = (f"1: FLOCK  ADVISORY  WRITE 11 00:00:1 0 EOF\n"
                 f"2: -> FLOCK  ADVISORY  WRITE 22 {self.at} 0 EOF\n"
                 f"3: POSIX  ADVISORY  WRITE 33 {self.at} 0 EOF\n"
                 f"4: FLOCK  ADVISORY  WRITE 44 {self.at} 0 EOF\n")
        self.assertEqual(self.m.lock_pid(self.path, table), 44)
        self.assertIsNone(self.m.lock_pid(self.path, table.splitlines()[1]))
        self.assertIsNone(self.m.lock_pid(self.path + ".gone", table))

    def test_a_truncated_line_is_skipped(self):
        self.assertIsNone(self.m.lock_pid(self.path, "1: FLOCK  ADVISORY\n"))

    HOLD = ("import fcntl, os, sys, time\n"
            "fd = os.open(os.environ['HOLD_PATH'], os.O_RDWR)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print(os.getpid(), flush=True)\n"
            "if os.environ.get('HOLD_THEN_EXIT'):\n"
            "    for n in range(int(os.environ['HOLD_THEN_EXIT'])):\n"
            "        time.sleep(0.05 * n)\n"      # start times count in 10 ms ticks: each child needs its own
            "        kid = os.fork()\n"
            "        if not kid:\n"
            "            break\n"
            "        print(kid, flush=True)\n"
            "    else:\n"
            "        os._exit(0)\n"
            "time.sleep(60)\n")

    def holder(self, argv, **env):
        """A real process that takes the flock on self.path and prints its pid (then its child's, when it exits first)."""
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True, env=dict(os.environ, HOLD_PATH=self.path, **env))
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p, int(p.stdout.readline())

    def locker_that_exited(self, heirs=1):
        """(dead locker's pid, its live children's pids, oldest first): they keep the open file, so /proc/locks still names
        the dead locker."""
        p, pid = self.holder([sys.executable, "-c", self.HOLD], HOLD_THEN_EXIT=str(heirs))
        kids = []
        for _ in range(heirs):
            kids.append(int(p.stdout.readline()))
            self.addCleanup(os.kill, kids[-1], signal.SIGKILL)
        p.wait()
        self.assertIsNone(self.m.proc_age(pid))
        return (pid, *kids)

    def test_a_locker_that_exited_is_replaced_by_the_process_that_still_holds_the_file(self):
        _, kid = self.locker_that_exited()
        with open(self.path):      # open but not locked, as a waiter has it: not a holder
            said = self.m.describe_holder(self.path)
        self.assertTrue(said.startswith(f"{os.path.basename(sys.executable)} (pid {kid}, in "), said)
        self.assertIn(f", cmd: {os.path.basename(sys.executable)} ...)", said)
        self.assertNotIn("fcntl", said)

    def test_a_locker_that_exited_with_no_readable_heir_is_still_named_by_pid(self):
        pid, _ = self.locker_that_exited()
        # a stand-in table: in a child PID namespace (WSL) /proc/locks drops the line of a locker that has exited
        with self.locks_naming(pid), unittest.mock.patch.object(self.m, "heir_pid", return_value=None):
            self.assertEqual(self.m.describe_holder(self.path), f"a process (pid {pid})")

    def test_with_no_line_in_proc_locks_the_process_that_holds_the_file_is_named(self):
        _, kid = self.locker_that_exited()
        with self.locks_naming(None):
            said = self.m.describe_holder(self.path)
        self.assertTrue(said.startswith(f"{os.path.basename(sys.executable)} (pid {kid}, in "), said)

    def test_with_no_line_in_proc_locks_a_holder_is_named_though_a_gate_job_waits(self):
        _, kid = self.locker_that_exited()
        with self.locks_naming(None), unittest.mock.patch.object(self.m, "gate_waiting", return_value=True):
            said = self.m.describe_holder(self.path)
        self.assertIn(f"(pid {kid}, in ", said)

    def test_with_no_line_in_proc_locks_no_holder_and_a_gate_job_waiting_nobody_holds_it(self):
        with open(self.path), self.locks_naming(None), unittest.mock.patch.object(self.m, "gate_waiting", return_value=True):
            self.assertEqual(self.m.describe_holder(self.path), "nobody: a gate job is waiting for it and goes first")

    def test_with_no_line_in_proc_locks_and_no_holder_the_holder_is_unknown(self):
        with open(self.path), self.locks_naming(None):      # open but not locked
            self.assertEqual(self.m.describe_holder(self.path), "an unknown process (/proc/locks names no holder)")

    def test_a_command_line_echoes_no_argument_outside_the_allowlist(self):
        secret = "hunter2"
        for argv in (["env", f"API_TOKEN={secret}", "npm", "ci"],
                     ["mysql", f"-p{secret}"],
                     ["sshpass", f"-p{secret}", "ssh", "host"],
                     ["curl", "--user", f"me:{secret}", "https://x.test"],
                     ["curl", f"-ume:{secret}"],
                     ["bash", "-c", f"cd /x&&TOOL_PIN={secret};run"],
                     ["bash", "-c", f"echo {secret}|sudo -S true"],
                     ["sh", "-ec", f"./deploy.sh {secret}"],
                     ["node", "-e", f"login('{secret}')"],
                     ["tool", "--pat", secret],
                     ["tool", "--passcode=" + secret],
                     ["tool", "login", secret],
                     ["bash", "-o", secret, "x.sh"],
                     ["python3", "-W", f"{secret}/x.py", "s.py"],
                     ["python3", "run.py", secret, f"{secret}.py"],
                     ["python3", "-m", f"a/{secret}"],
                     [f"npm exec tool --token={secret}"],
                     ["ruby", f"postgres://me:{secret}@db/x.rb"],
                     ["ruby", f"me:{secret}@db/x"],
                     [f"PGPASSWORD={secret} psql"],
                     [f"PGPASSWORD=x/{secret}"],
                     [f"postgres://me:{secret}@db", "worker"],
                     ["", f"-p{secret}"],
                     [f"worker:{secret}"]):
            self.assertNotIn(secret, self.m.safe_cmdline(argv), argv)

    def test_a_command_line_keeps_the_program_the_script_or_module_and_known_subcommands(self):
        for argv, said in (
                (["/usr/bin/npm", "ci"], "npm ci"),
                (["npm", "run", "build", "--", "--x"], "npm run build ..."),
                (["npm run build"], "npm run build"),
                (["make", "secretword", "test", "other"], "make test ..."),
                (["tool", "--password", "test"], "tool ..."),
                (["bash", "/x/bin/deploy", "prod"], "bash /x/bin/deploy ..."),
                (["bash", "-eu", "ship.sh"], "bash ship.sh ..."),
                (["python3", "-u", "/x/worker.py", "--n", "3"], "python3 /x/worker.py ..."),
                (["/usr/bin/python3.12", "-B", "-m", "unittest", "-q", "test_x"], "python3.12 -m unittest ..."),
                (["bash", "-c", "npm ci"], "bash ..."),
                (["node", "/x/node_modules/.bin/vitest", "run"], "node /x/node_modules/.bin/vitest run"),
                (["node", "/x/node_modules/@playwright/test/cli.js", "test"], "node /x/node_modules/@playwright/test/cli.js test")):
            self.assertEqual(self.m.safe_cmdline(argv), said, argv)

    def test_a_holder_whose_program_name_could_be_a_secret_is_a_process_with_no_command_line(self):
        # the command line is stood in for: a python started under another argv[0] cannot find its stdlib everywhere (CI)
        p, pid = self.holder([sys.executable, "-c", self.HOLD])
        read = self.m.read_text
        with unittest.mock.patch.object(self.m, "read_text", side_effect=lambda path, *a: (
                "worker:hunter2\0-c\0x\0" if path == f"/proc/{pid}/cmdline" else read(path, *a))):
            said = self.m.describe_holder(self.path)
        self.assertTrue(said.startswith(f"a process (pid {p.pid}, in "), said)
        self.assertNotIn("hunter2", said)
        self.assertNotIn("cmd:", said)

    def test_a_holder_that_exits_while_the_heirs_are_listed_is_not_the_heir(self):
        _, kid = self.locker_that_exited()
        self.assertEqual(self.m.heir_pid(self.path), kid)
        with unittest.mock.patch.object(self.m, "proc_start", return_value=None):
            self.assertIsNone(self.m.heir_pid(self.path))

    def locks_naming_a_stranger(self):
        """(a live process that holds nothing, /proc/locks naming it): the dead locker's pid, reused."""
        stranger = subprocess.Popen(["sleep", "60"])
        self.addCleanup(stranger.wait)
        self.addCleanup(stranger.kill)
        return stranger.pid, self.locks_naming(stranger.pid)

    def locks_naming(self, pid):
        """A patch under which /proc/locks has one line, naming PID as the holder of self.path; no line when PID is None."""
        table = "" if pid is None else f"1: FLOCK  ADVISORY  WRITE {pid} {self.at} 0 EOF\n"
        read = self.m.read_text
        return unittest.mock.patch.object(
            self.m, "read_text", side_effect=lambda path, *a: table if path == "/proc/locks" else read(path, *a))

    def test_a_reused_locker_pid_is_passed_over_for_the_process_that_holds_the_file(self):
        _, kid = self.locker_that_exited()
        _, patched = self.locks_naming_a_stranger()
        with patched:
            said = self.m.describe_holder(self.path)
        self.assertIn(f"(pid {kid}, in ", said)

    def test_of_two_processes_that_hold_the_file_the_older_is_named(self):
        _, older, newer = self.locker_that_exited(heirs=2)
        self.assertTrue(self.m.holds_lock(older, self.path) and self.m.holds_lock(newer, self.path))
        self.assertLess(int(self.m.proc_start(older)), int(self.m.proc_start(newer)))
        # a stand-in table: in a child PID namespace (WSL) /proc/locks drops the line of a locker that has exited
        _, patched = self.locks_naming_a_stranger()
        with patched:
            said = self.m.describe_holder(self.path)
        self.assertIn(f"(pid {older}, in ", said)

    def test_a_reused_locker_pid_with_no_heir_is_not_described(self):
        stranger, patched = self.locks_naming_a_stranger()
        with patched:
            self.assertEqual(self.m.describe_holder(self.path), f"a process (pid {stranger})")

    def test_a_holder_whose_descriptors_may_not_be_read_is_still_described(self):
        stranger, patched = self.locks_naming_a_stranger()      # as under `sudo flock`: live, and its fdinfo is closed to us
        listdir = os.listdir

        def closed(path):
            if path == f"/proc/{stranger}/fdinfo":
                raise PermissionError(13, "Permission denied", path)
            return listdir(path)

        with patched, unittest.mock.patch.object(self.m.os, "listdir", side_effect=closed):
            said = self.m.describe_holder(self.path)
        self.assertRegex(said, rf"^sleep \(pid {stranger}, in .+, cmd: sleep \.\.\.\), running \d+s$")

    def job_holder(self, job_id, job_dir):
        """A real lock holder whose command line is `<python> .../mutate-job _run JOBDIR`, JOBDIR ours, saying ID and DIR."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        tool = os.path.join(d, "mutate-job")
        with open(tool, "w") as fh:
            fh.write(self.HOLD)
        with open(os.path.join(d, "job.json"), "w") as fh:
            json.dump({"id": job_id, "dir": job_dir}, fh)
        return self.holder([sys.executable, tool, "_run", d])[1]

    def test_another_users_holder_never_has_its_job_directory_read(self):
        pid = self.job_holder("j-chosen", "/chosen")
        listdir = os.listdir

        def closed(path):
            if path == f"/proc/{pid}/fdinfo":
                raise PermissionError(13, "Permission denied", path)
            return listdir(path)

        with unittest.mock.patch.object(self.m.os, "listdir", side_effect=closed), \
                unittest.mock.patch.object(self.m, "load_spec", wraps=self.m.load_spec) as load:
            said = self.m.describe_holder(self.path)
        load.assert_not_called()
        self.assertTrue(said.startswith(f"{os.path.basename(sys.executable)} (pid {pid}, in "), said)
        self.assertNotIn("j-chosen", said)

    def test_a_job_directory_another_user_owns_is_not_read(self):
        pid = self.job_holder("j-chosen", "/chosen")
        with unittest.mock.patch.object(self.m.os, "getuid", return_value=os.getuid() + 1), \
                unittest.mock.patch.object(self.m, "load_spec", wraps=self.m.load_spec) as load:
            said = self.m.describe_holder(self.path)
        load.assert_not_called()
        self.assertTrue(said.startswith(f"{os.path.basename(sys.executable)} (pid {pid}, in "), said)

    def test_a_jobs_recorded_id_and_dir_keep_no_control_character(self):
        pid = self.job_holder("j-1\x1b[31m\nx", "/a\r\x07b")
        self.assertTrue(self.m.describe_holder(self.path).startswith(f"mutate-job j-1[31mx (pid {pid}, in /ab)"))

    def test_another_programs_folder_keeps_no_control_character(self):
        p, pid = self.holder([sys.executable, "-c", self.HOLD])
        readlink = os.readlink
        with unittest.mock.patch.object(self.m.os, "readlink", side_effect=lambda path, *a, **kw: (
                "/a\x1b[31m\nb" if path == f"/proc/{pid}/cwd" else readlink(path, *a, **kw))):
            said = self.m.describe_holder(self.path)
        self.assertIn(f"(pid {p.pid}, in /a[31mb, cmd: ", said)

    def test_a_long_command_line_is_cut(self):
        said = self.m.safe_cmdline(["make"] + ["test"] * 100)
        self.assertEqual((len(said), said[-3:]), (200, "..."))

    def test_a_program_that_only_has_a_run_argument_is_not_taken_for_a_job(self):
        tool = os.path.join(os.path.dirname(self.path), os.path.basename(self.path) + "-other-tool")
        with open(tool, "w") as fh:
            fh.write(self.HOLD)
        self.addCleanup(os.unlink, tool)
        _, pid = self.holder([sys.executable, tool, "_run", "/x/dir"])
        self.assertTrue(self.m.describe_holder(self.path).startswith(f"{os.path.basename(sys.executable)} (pid {pid}"))

    def not_a_job(self, *args):
        """A real holder run as `<python> <dir>/mutate-job ARGS`, which describe_holder must name as a plain program."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        tool = os.path.join(d, "mutate-job")
        with open(tool, "w") as fh:
            fh.write(self.HOLD)
        _, pid = self.holder([sys.executable, tool, *args])
        self.assertTrue(self.m.describe_holder(self.path).startswith(f"{os.path.basename(sys.executable)} (pid {pid}"))

    def test_a_mutate_job_without_a_run_argument_is_not_taken_for_a_job(self):
        self.not_a_job("status", "/x/dir")

    def test_a_lock_nobody_is_listed_for_says_unknown(self):
        self.assertIn("unknown", self.m.describe_holder(self.path))

    def test_the_default_interval_is_a_minute(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUTATE_JOB_QUEUE_NOTE", None)
            self.assertEqual(self.m.queue_note_seconds(), 60.0)
            os.environ["MUTATE_JOB_QUEUE_NOTE"] = "soon"
            self.assertEqual(self.m.queue_note_seconds(), 60.0)

    def test_ages_read_as_seconds_minutes_and_hours(self):
        self.assertEqual([self.m.age_text(s) for s in (0.4, 59, 60, 192, 3599, 3600, 3900)],
                         ["0s", "59s", "1m00s", "3m12s", "59m59s", "1h00m", "1h05m"])


def read_file(path):
    with open(path) as fh:
        return fh.read()


class BaselineCap(Base):
    """A baseline that never ends holds the heavy lock for ever (a 7 h job did): it is killed at a cap."""

    def test_a_suite_that_exits_124_is_a_red_baseline_not_a_capped_one(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--cmd", "exit 124"))
        self.assertIn("fails on the unchanged tree (exit 124)", j["problem"])
        self.assertNotIn("still running", j["problem"])
        self.assertEqual(subprocess.run(["flock", "-n", self.env["HEAVY_LOCK"], "true"]).returncode, 0)

    def test_a_runner_killed_during_the_baseline_takes_the_baseline_with_it(self):
        pidfile = os.path.join(self.tmp.name, "baseline-child.pid")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--cmd", f"trap '' TERM; echo $$ > {pidfile}; exec sleep 300"))
        deadline = time.monotonic() + 30
        while not (os.path.exists(pidfile) and read_file(pidfile).strip()):
            self.assertLess(time.monotonic(), deadline, "the baseline never started")
            time.sleep(0.1)
        child = int(read_file(pidfile))
        with open(os.path.join(self.jobs, j["job"], "pid")) as fh:
            os.kill(int(fh.read()), signal.SIGKILL)
        self.job("wait", j["job"], "--max-wait", "30")
        deadline = time.monotonic() + 15
        while True:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            self.assertLess(time.monotonic(), deadline, "the baseline's test command is still running")
            time.sleep(0.1)

    def test_a_finished_baseline_leaves_no_pid_for_a_dead_runner_to_signal(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, *GREP_ALPHA))
        self.assertFalse(os.path.exists(os.path.join(self.jobs, j["job"], "baseline.pid")))

    def test_a_pid_file_that_names_pid_zero_or_a_negative_pid_never_signals_a_group(self):
        mod = load_module()
        pidfile = os.path.join(self.tmp.name, "zero.pid")
        for text, signalled in (("0 5", False), ("-1 5", False), ("\u00b2 5", False), ("4242 5", True)):
            with open(pidfile, "w") as fh:
                fh.write(text)
            with unittest.mock.patch.object(mod, "proc_start", return_value="5"), unittest.mock.patch.object(mod.os, "killpg") as kp:
                mod.kill_pidfile_group(pidfile)
            self.assertEqual(kp.called, signalled, text)      # killpg(0) would hit the caller's own group

    def test_proc_start_is_the_kernels_start_time_field_even_for_a_name_with_a_bracket(self):
        mod = load_module()
        link = os.path.join(self.tmp.name, "odd) 1 name")
        os.symlink(os.path.realpath(shutil.which("sh")), link)
        quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        procs = [subprocess.Popen([link, "-c", "sleep 300; true"], **quiet), None]
        try:
            time.sleep(0.2)
            procs[1] = subprocess.Popen(["sleep", "300"], **quiet)
            for proc in procs:
                text = read_file(f"/proc/{proc.pid}/stat")
                if proc is procs[0]:
                    self.assertIn("odd) 1 name", text)      # the odd name did reach the kernel's comm field
                stat = text.split()
                self.assertEqual(mod.proc_start(proc.pid), stat[-31])      # field 22 counted from the end (52 fields on Linux): the name's spaces do not move it
            self.assertNotEqual(mod.proc_start(procs[0].pid), mod.proc_start(procs[1].pid))
        finally:
            for proc in procs:
                if proc:
                    os.killpg(proc.pid, signal.SIGKILL)      # the shell's own sleep too
                    proc.wait()
        self.assertIsNone(mod.proc_start(2 ** 22 + 12345))

    def test_the_baseline_limit_is_3600_unless_the_variable_holds_a_number(self):
        mod = load_module()
        with unittest.mock.patch.dict(os.environ, {"MUTATE_JOB_BASELINE_MAX": "abc"}):
            self.assertEqual(mod.baseline_cap(), 3600.0)
        with unittest.mock.patch.dict(os.environ, {"MUTATE_JOB_BASELINE_MAX": "7"}):
            self.assertEqual(mod.baseline_cap(), 7.0)
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("MUTATE_JOB_BASELINE_MAX", None)
            self.assertEqual(mod.baseline_cap(), 3600.0)


class OnTheMutationBox(Base):
    """The gate's mutation run goes to the mutation box when it answers and runs here when it does not."""

    def fake_mutbox(self, body):
        path = os.path.join(self.tmp.name, "fake-mutbox")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTBOX"] = path
        self.env["MUTBOX_TRANSPORT"] = "unused-by-the-fake"      # a named box: these do not depend on this machine's ssh config
        self.argv_log = os.path.join(self.tmp.name, "mutbox-argv.txt")
        return path

    def test_the_batch_runs_through_mutbox_run_and_the_result_says_so(self):
        self.fake_mutbox(f'echo "$@" > {os.path.join(self.tmp.name, "mutbox-argv.txt")}\n'
                         'echo "1/1 CAUGHT [m1 m1] code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--shards", "2", *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["caught"], j["total"], j["ranOn"]), (0, 1, 1, "mutbox"), r.stderr)
        with open(self.argv_log) as fh:
            argv = fh.read().split()
        self.assertEqual(argv[0], "run")
        self.assertIn("--shards", argv)
        self.assertEqual(argv[argv.index("--shards") + 1], "2")
        self.assertIn(b, argv)
        self.assertEqual(argv[argv.index("--") + 1:], ["sh", "-c", "grep", "-q", "alpha", "code.txt"])

    def lifted(self, body, *cmd, own=None, at_top=False):
        """A gate run from repo/web against a fake mutbox that records where it ran, its arguments (one a line) and its batch."""
        os.mkdir(os.path.join(self.repo, "web"))
        self.write("web/code.txt", "alpha\nbeta\n")
        subprocess.run(GIT + ["-C", self.repo, "add", "-A"], check=True)
        subprocess.run(GIT + ["-C", self.repo, "commit", "-qm", "web"], check=True)
        seen = os.path.join(self.tmp.name, "seen")
        os.mkdir(seen)
        self.fake_mutbox(f'pwd > {seen}/pwd\nprintf "%s\\n" "$@" > {seen}/argv\n'
                         f'for a in "$@"; do case "$a" in *.json) cp "$a" {seen}/batch.json;; esac; done\n' + body)
        ent = self.mut("m1", "alpha", "ALPHA")
        if own:
            ent["cmd"] = own
        if at_top:
            ent["file"] = "web/" + ent["file"]
        b = self.batch([ent])
        r = self.job("gate", b, "--dir", self.repo if at_top else os.path.join(self.repo, "web"), *cmd)
        got = {}
        for name in ("pwd", "argv", "batch.json"):
            if os.path.exists(os.path.join(seen, name)):
                with open(os.path.join(seen, name)) as fh:
                    got[name] = fh.read()
        return r, self.last_json(r), got, b

    BOX_SURVIVOR = 'echo "1/1 SURVIVED [m1 m1] web/code.txt: alpha -> ALPHA"\necho "0 caught, 1 survived, 0 not run"\nexit 1\n'

    def test_a_batch_from_a_subfolder_reaches_the_box_lifted_to_the_git_top(self):
        r, j, got, b = self.lifted(self.BOX_SURVIVOR, own="grep -q alpha code.txt")
        self.assertEqual((r.returncode, j["ranOn"], j["survived"]), (1, "mutbox", 1), r.stdout + r.stderr)
        self.assertEqual(os.path.realpath(got["pwd"].strip()), os.path.realpath(self.repo))
        sent = json.loads(got["batch.json"])
        self.assertEqual((sent[0]["file"], sent[0]["cmd"]), ("web/code.txt", "cd -- web && grep -q alpha code.txt"))
        self.assertEqual((sent[0]["id"], sent[0]["old"], sent[0]["new"]), ("m1", "alpha", "ALPHA"))
        with open(b) as fh:      # the caller's own batch file is not rewritten
            self.assertEqual(json.load(fh)[0]["file"], "code.txt")
        self.assertEqual(j["file"], b)

    def test_a_lifted_run_names_files_as_the_caller_did(self):
        out = os.path.join(self.tmp.name, "run.txt")
        r, j, _, _ = self.lifted(self.BOX_SURVIVOR, "--out", out, own="grep -q alpha code.txt")
        self.assertEqual(j["survivors"], [{"id": "m1", "line": "1/1 SURVIVED [m1 m1] code.txt: alpha -> ALPHA"}], r.stderr)
        with open(out) as fh:
            self.assertNotIn("web/code.txt", fh.read())

    def test_a_lifted_batch_runs_its_shared_command_in_the_subfolder(self):
        _, j, got, _ = self.lifted(self.BOX_SURVIVOR, "--", "grep", "-q", "alpha", "code.txt")
        argv = got["argv"].splitlines()
        self.assertEqual(argv[argv.index("--") + 1:], ["sh", "-c", 'cd -- "$0" && exec "$@"', "web", "grep", "-q", "alpha", "code.txt"])
        self.assertNotIn("cmd", json.loads(got["batch.json"])[0])

    def test_cdpath_does_not_take_a_job_s_cmd_to_another_folder(self):
        decoy = os.path.join(self.tmp.name, "decoy")
        os.makedirs(os.path.join(decoy, "web"))
        self.env["CDPATH"] = decoy
        self.env["MUTATE_JOB_MUTBOX"] = "off"
        r, j, _, _ = self.lifted("exit 2\n", own="cd web && grep -q alpha code.txt", at_top=True)
        self.assertEqual((r.returncode, j["caught"], j["total"]), (0, 1, 1), r.stdout + r.stderr)

    def test_a_lifted_batch_the_box_bounces_runs_here_from_the_subfolder(self):
        r, j, _, _ = self.lifted('echo "mutbox: could not reach the box" >&2\nexit 2\n', own="grep -q alpha code.txt")
        self.assertEqual((r.returncode, j["ranOn"], j["caught"], j["total"], j["restored"]), (0, "local", 1, 1, True), r.stdout + r.stderr)

    def test_a_batch_with_a_file_outside_the_subfolder_is_not_lifted_and_runs_here(self):
        mod = load_module()
        for bad in ("/abs/a.py", "../a.py", "x/../../a.py", ".."):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                mod.lift_batch([{"file": "ok.py"}, {"file": bad}], "web")
        self.assertEqual(mod.lift_batch([{"file": "x/../a.py"}], "web"), [{"file": "web/x/../a.py"}])
        os.mkdir(os.path.join(self.repo, "web"))
        self.write("web/keep.txt", "kept\n")
        subprocess.run(GIT + ["-C", self.repo, "add", "-A"], check=True)
        subprocess.run(GIT + ["-C", self.repo, "commit", "-qm", "web"], check=True)
        seen = os.path.join(self.tmp.name, "box-ran")
        self.fake_mutbox(f'touch {seen}\necho "1 caught, 0 survived, 0 not run"\n')
        b = self.batch([{**self.mut("m1", "alpha", "ALPHA"), "file": "../code.txt", "cmd": "grep -q alpha ../code.txt"}])
        j = self.last_json(self.job("gate", b, "--dir", os.path.join(self.repo, "web")))
        self.assertFalse(os.path.exists(seen))
        self.assertEqual((j["ranOn"], j["caught"], j["total"]), ("local", 1, 1), j)
        self.assertIn("mutbox skipped: entry 1's file '../code.txt' is not below the folder", j["boxNote"])

    def test_unlifting_changes_only_each_line_s_own_file_and_leaves_old_and_new_alone(self):
        mod = load_module()

        def back(names, text, sub="web"):
            return mod.unlift_text(text, [{"file": n} for n in names], sub)
        self.assertEqual(mod.unlift_text("1/2 SURVIVED [m1 check a[0] bound] web/a.py: 'x' -> 'y'\n2/2 CAUGHT [[x]] web/b.py: 'x' -> 'y'\n",
                                         [{"file": "a.py", "id": "m1", "label": "check a[0] bound"}, {"file": "b.py", "label": "[x]"}], "web"),
                         "1/2 SURVIVED [m1 check a[0] bound] a.py: 'x' -> 'y'\n2/2 CAUGHT [[x]] b.py: 'x' -> 'y'\n")
        self.assertEqual(back(["index.ts", "src/web/index.ts"],
                              "1/2 CAUGHT [a] web/index.ts: 'x' -> 'y'\n2/2 SURVIVED [b] web/src/web/index.ts: 'x' -> 'y'\n"),
                         "1/2 CAUGHT [a] index.ts: 'x' -> 'y'\n2/2 SURVIVED [b] src/web/index.ts: 'x' -> 'y'\n")
        self.assertEqual(back(["code.txt", "subweb/code.txt"], "2/2 SURVIVED [b] web/subweb/code.txt: 'x' -> 'y'\n"),
                         "2/2 SURVIVED [b] subweb/code.txt: 'x' -> 'y'\n")
        self.assertEqual(back(["code.txt", "web/code.txt"], "1/2 CAUGHT web/code.txt: 'x' -> 'y'\n2/2 CAUGHT web/web/code.txt: 'x' -> 'y'\n"),
                         "1/2 CAUGHT code.txt: 'x' -> 'y'\n2/2 CAUGHT web/code.txt: 'x' -> 'y'\n")
        self.assertEqual(back(["code.txt"], "1/1 SURVIVED [m1 m1] web/code.txt: 'see web/code.txt' -> 'x'\n"),
                         "1/1 SURVIVED [m1 m1] code.txt: 'see web/code.txt' -> 'x'\n")
        # the box's own words (not a verdict line): every lifted path at a path boundary, in one pass
        self.assertEqual(back(["code.txt", "web/code.txt", "a.py"],
                              "mutate: web/web/code.txt: OLD not found; web/code.txt and subweb/code.txt read; web/a.py too\n"),
                         "mutate: web/code.txt: OLD not found; code.txt and subweb/code.txt read; a.py too\n")
        self.assertEqual(back(["a.py"], "9/9 CAUGHT [z] web/a.py: 'x' -> 'y'\nplain line\n"), "9/9 CAUGHT [z] web/a.py: 'x' -> 'y'\nplain line\n",
                         "a verdict number past the batch is left as it came")
        self.assertEqual(back(["a.py"], "1/1 CAUGHT web/a.pyc: 'x' -> 'y'\n"), "1/1 CAUGHT web/a.pyc: 'x' -> 'y'\n",
                         "a verdict line that names another file is left as it came")
        self.assertEqual(back([], "web/a.py\n"), "web/a.py\n")

    def test_the_box_s_own_words_about_a_lifted_file_name_it_as_the_caller_did(self):
        r, j, _, _ = self.lifted('echo "mutate: baseline red: web/code.txt failed" >&2\nexit 2\n', own="grep -q alpha code.txt")
        self.assertEqual(j["ranOn"], "local", r.stdout + r.stderr)
        self.assertIn("baseline red: code.txt failed", j["boxNote"])
        self.assertNotIn("web/code.txt", j["boxNote"])

    def test_a_subfolder_reached_through_a_symlink_is_lifted_by_its_real_place(self):
        link = os.path.join(self.tmp.name, "link-to-repo")
        os.symlink(self.repo, link)
        os.mkdir(os.path.join(self.repo, "web"))
        mod = load_module()
        self.assertEqual(mod.below_top(os.path.join(link, "web")), (os.path.realpath(self.repo), "web"))

    def test_a_subfolder_named_like_an_option_is_not_read_as_one(self):
        mod = load_module()
        self.assertEqual(mod.lift_batch([{"file": "a.py", "cmd": "t"}], "-x")[0]["cmd"], "cd -- -x && t")

    def test_a_subfolder_whose_name_needs_quoting_is_quoted_in_the_lifted_command(self):
        mod = load_module()
        self.assertEqual(mod.lift_batch([{"file": "a.py", "cmd": "t"}, {"file": "b.py"}, "junk"], "my web/x"),
                         [{"file": "my web/x/a.py", "cmd": "cd -- 'my web/x' && t"}, {"file": "my web/x/b.py"}, "junk"])

    def test_link_env_reaches_mutbox_only_when_asked(self):
        self.fake_mutbox(f'echo "$@" > {os.path.join(self.tmp.name, "mutbox-argv.txt")}\n'
                         'echo "1/1 CAUGHT [m1 m1] code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        for flags in (["--link-env"], []):
            self.job("gate", b, *flags, *GREP_ALPHA)
            with open(self.argv_log) as fh:
                argv = fh.read().split()
            self.assertEqual(argv.count("--link-env"), len(flags), argv)

    def test_an_explicit_timeout_reaches_mutbox_as_whole_seconds(self):
        """The box's forced command takes `--timeout S` with an integer S: "400.0" would be refused and the batch would run
        here instead. A fraction rounds up, so the cap never shrinks."""
        self.fake_mutbox(f'echo "$@" > {os.path.join(self.tmp.name, "mutbox-argv.txt")}\n'
                         'echo "1/1 CAUGHT [m1 m1] code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        for given, whole in (("400.0", 400), ("87.5", 88)):
            with self.subTest(given=given):
                r = self.job("gate", b, "--timeout", given, *GREP_ALPHA)
                j = self.last_json(r)
                with open(self.argv_log) as fh:
                    argv = fh.read().split()
                self.assertEqual(argv[argv.index("--timeout") + 1], str(whole), argv)
                self.assertEqual((j["ranOn"], j["timeoutS"]), ("mutbox", whole), r.stderr)

    def test_a_commit_made_while_a_bounced_batch_ran_here_is_not_a_file_left_changed(self):
        # the box's baseline was red, the batch ran here, and the session committed meanwhile. The file
        # holds what it held when the job started, so nothing was left unrestored, whatever `git status` says now.
        self.fake_mutbox('echo "mutate: baseline red on the box" >&2\nexit 2\n')
        self.write("code.txt", "alpha\nbeta\nuncommitted\n")
        commit = shlex.join(GIT + ["-C", self.repo, "commit", "-qam", "mid-run"])
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", f"{commit} >/dev/null 2>&1; grep -q alpha code.txt")
        j = self.last_json(r)
        status = subprocess.run(["git", "-C", self.repo, "status", "--short"], capture_output=True, text=True)
        self.assertEqual(status.stdout, "")      # the commit landed during the run
        self.assertEqual((j["ranOn"], j["boxNote"]), ("local", "the remote box skipped: the tests are red there without the change, so the batch was moved to this machine\nmutate: baseline red on the box"))
        self.assertEqual((r.returncode, j["exit"], j["caught"], j["total"], j["restored"]), (0, 0, 1, 1, True), r.stdout)

    def test_the_run_log_file_says_the_box_was_not_reached(self):
        self.fake_mutbox('echo "mutbox: could not reach the box" >&2\nexit 2\n')
        out = os.path.join(self.tmp.name, "log", "run.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.job("gate", b, "--out", out, *GREP_ALPHA)
        with open(out) as fh:
            self.assertIn("mutbox fallback: mutbox: could not reach the box", fh.read())

    def test_a_box_that_ran_the_batch_leaves_no_box_note(self):
        self.fake_mutbox('echo "1/1 CAUGHT [m1 m1] code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.assertNotIn("boxNote", self.last_json(self.job("gate", b, *GREP_ALPHA)))

    def test_a_refusal_the_box_wrote_on_stdout_is_kept_in_the_box_note(self):
        self.fake_mutbox('echo "mutate: refused on stdout"\nexit 2\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, *GREP_ALPHA))
        self.assertEqual((j["ranOn"], j["boxNote"]), ("local", "mutate: refused on stdout"))

    def test_a_long_box_refusal_is_cut_to_300_characters_in_the_note(self):
        self.fake_mutbox('printf "%0400d" 0 >&2\nexit 2\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.assertEqual(self.last_json(self.job("gate", b, *GREP_ALPHA))["boxNote"], load_module().tail("0" * 400, 300))

    def test_a_box_that_exits_3_without_a_summary_is_not_run_again_here(self):
        # only exit 2 means "nothing ran"; 3 is a file not restored on the box
        self.fake_mutbox('echo "mutate: not restored" >&2\nexit 3\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--timeout", "20", *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["ranOn"]), (3, "mutbox"))

    def unreachable_box_that_leaves_the_lock_held(self, seconds):
        """A fake mutbox that, as the box run starts, lets another job take the heavy lock, then says it
        could not reach the box: the fallback has to queue for the lock the job gave up."""
        lock = self.env["HEAVY_LOCK"]
        self.fake_mutbox(f'(flock {lock} sleep {seconds}) >/dev/null 2>&1 &\n'
                         f'i=0; while flock -n {lock} true && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done\n'
                         'echo "mutbox: could not reach the box" >&2\nexit 2\n')

    def test_a_box_that_already_ran_the_mutations_is_not_run_again_here(self):
        # "could not reach" with a summary on stdout means the run happened (say, the ssh link dropped after it): a local rerun would double it
        self.fake_mutbox('echo "1/1 SURVIVED [m1]"\necho "0 caught, 1 survived, 0 not run"\necho "mutbox: could not reach the box" >&2\nexit 2\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--timeout", "20", *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual(j["ranOn"], "mutbox")
        self.assertEqual((j["caught"], j["survived"]), (0, 1))

    def test_the_result_names_the_box_that_ran_the_batch(self):
        self.fake_mutbox('echo "mutbox: ran on second-worker" >&2\n'
                         'echo "1/1 CAUGHT [m1 m1] code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
        self.assertEqual((j["ranOn"], j["box"]), ("mutbox", "second-worker"))
        self.assertNotIn("bounce", j)

    def test_a_box_run_with_no_name_line_has_no_box(self):
        self.fake_mutbox('echo "1/1 CAUGHT [m1 m1] code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
        self.assertEqual(j["ranOn"], "mutbox")
        self.assertNotIn("box", j)

    def test_a_bounce_says_why_and_which_box_refused(self):
        for words, why, box in (
                ("mutate: baseline red (exit 1): CMD [x] fails without the change", "baseline-red", "mutbox-worker"),
                ("mutate: CMD [x] could not run (exit 127); nothing was tested\nmutate: baseline red (exit 127)", "cannot-run", "mutbox-worker"),
                ("mutate: baseline timed out (infra, nothing tested)", "baseline-timeout", "mutbox-worker"),
                ("mutbox: could not reach a free box: `ssh -- a worker` busy", "no-free-box", None),
                ("mutate: refused for a reason of its own", "other", "mutbox-worker")):
            with self.subTest(why=why):
                named = "" if box is None else f'echo "mutbox: ran on {box}" >&2\n'
                self.fake_mutbox(named + "cat >&2 <<'EOF'\n" + words + "\nEOF\nexit 2\n")
                j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
                self.assertEqual((j["ranOn"], j["caught"], j["bounce"], j.get("box")), ("local", 1, why, box))

    def test_a_bounce_reads_the_box_s_stdout_when_its_stderr_is_empty(self):
        self.fake_mutbox('echo "mutbox: ran on box-b" >&2\n'      # mutbox always names the box once a job started
                         "echo 'mutate: baseline red (exit 1): CMD [x] fails without the change'\nexit 2\n")
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
        self.assertEqual((j["ranOn"], j["bounce"], j["box"]), ("local", "baseline-red", "box-b"))
        self.assertEqual(j["boxNote"], "box-b skipped: the tests are red there without the change, so the batch was moved to this machine\nmutate: baseline red (exit 1): CMD [x] fails without the change")

    def test_a_bounce_is_read_from_the_tools_own_lines_not_the_suite_s_output(self):
        """A sharded run's stderr holds the suite's last lines too."""
        self.fake_mutbox("cat >&2 <<'EOF'\nmutate: shard 0 of 2 refused:\nError: worker could not run migrations\n"
                         "  could not reach a free box, said the suite\nmutate: baseline red (exit 1): CMD fails without the change\nEOF\nexit 2\n")
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
        self.assertEqual((j["ranOn"], j["bounce"]), ("local", "baseline-red"))

    def test_the_box_named_is_the_last_one_that_started_the_job(self):
        self.fake_mutbox('echo "mutbox: ran on box-a" >&2\necho "mutbox: ran on box-b" >&2\necho "mutate: baseline red" >&2\nexit 2\n')
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
        self.assertEqual((j["ranOn"], j["box"]), ("local", "box-b"))

    def test_a_red_baseline_on_the_box_is_told_as_a_skipped_box_not_as_the_batch_s_result(self):
        # mutate's own words end "so nothing was caught; fix it and rerun", beside a batch that ran here
        said = open(os.path.join(os.path.dirname(JOB), "mutate"), encoding="utf-8").read()
        self.assertIn("fails without the change, so nothing was caught; fix it and rerun", said)      # the clause box_note takes out is mutate's own
        self.fake_mutbox('echo "mutbox: ran on second-worker" >&2\n'
                         'echo "mutate: baseline red (exit 1): CMD [x] fails without the change, so nothing was caught; fix it and rerun" >&2\nexit 2\n')
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
        self.assertEqual((j["ranOn"], j["caught"], j["bounce"]), ("local", 1, "baseline-red"))
        self.assertEqual(j["boxNote"], "second-worker skipped: the tests are red there without the change, so the batch was moved to this machine\nmutate: baseline red (exit 1): CMD [x] fails without the change")
        self.assertEqual(load_module().bounce_of(j["boxNote"]), "baseline-red")      # --stats reads old results by the note

    def test_a_long_red_baseline_keeps_the_line_that_says_the_box_was_skipped(self):
        self.fake_mutbox('echo "mutate: baseline red on the box" >&2\nprintf "%0400d" 0 >&2\nexit 2\n')
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
        first, _, rest = j["boxNote"].partition("\n")
        self.assertEqual(first + "\n", "the remote box skipped: the tests are red there without the change, so the batch was moved to this machine\n")
        self.assertEqual(rest, load_module().tail("0" * 400, 300))

    def test_a_local_run_that_tried_no_box_has_no_bounce(self):
        self.env["MUTATE_JOB_MUTBOX"] = "off"
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
        self.assertEqual(j["ranOn"], "local")
        self.assertNotIn("bounce", j)
        self.assertNotIn("box", j)

    def test_a_refusal_from_the_box_runs_the_batch_here_and_keeps_the_box_words(self):
        # exit 2 without a summary and without "could not reach": nothing ran there (a suite green here and red on the box,
        # which sees only PATH and LANG). The local baseline passed, so the verdict comes from here, not a refusal
        self.fake_mutbox('echo "mutate: baseline red on the box" >&2\nexit 2\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["caught"], j["total"], j["ranOn"], j["problem"]), (0, 1, 1, "local", ""), r.stderr)
        self.assertEqual(j["boxNote"], "the remote box skipped: the tests are red there without the change, so the batch was moved to this machine\nmutate: baseline red on the box")

    def test_a_box_whose_baseline_timed_out_runs_the_batch_here_like_a_refusal(self):
        # mutate's exit 9 (baseline killed by --timeout) from the box is its speed, not a verdict; the local baseline passed
        self.fake_mutbox('echo "mutate: baseline timed out (infra, nothing tested)" >&2\nexit 9\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, *GREP_ALPHA))
        self.assertEqual((j["caught"], j["total"], j["ranOn"], j["problem"]), (1, 1, "local", ""))
        self.assertEqual(j["boxNote"], "mutate: baseline timed out (infra, nothing tested)")

    def test_a_batch_the_box_refused_and_this_machine_refuses_too_is_the_local_problem(self):
        self.fake_mutbox('echo "mutate: baseline red on the box" >&2\nexit 2\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--timeout", "20", "--cmd", "false"))
        self.assertEqual((j["ranOn"], j["total"]), ("local", 0))
        self.assertIn("mutate exit 2", j["problem"])
        # nothing ran here either, so the note may say only that the batch was moved, not that it ran
        self.assertEqual(j["boxNote"], "the remote box skipped: the tests are red there without the change, so the batch was moved to this machine\nmutate: baseline red on the box")

    def test_the_heavy_lock_is_free_while_the_box_runs_the_batch(self):
        lock = self.env["HEAVY_LOCK"]
        seen = os.path.join(self.tmp.name, "lock-state")
        self.fake_mutbox(f'if flock -n {lock} true; then echo free > {seen}; else echo held > {seen}; fi\n'
                         'echo "1/1 CAUGHT [m1 m1] code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.assertEqual(self.last_json(self.job("gate", b, *GREP_ALPHA))["ranOn"], "mutbox")
        with open(seen) as fh:
            self.assertEqual(fh.read().strip(), "free")

    def test_off_runs_here_and_says_local(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, *GREP_ALPHA))
        self.assertEqual(j["ranOn"], "local")

    def test_the_box_is_given_the_timeout_for_each_mutation(self):
        self.fake_mutbox(f'echo "$@" > {os.path.join(self.tmp.name, "mutbox-argv.txt")}\n'
                         'echo "1/1 CAUGHT [m1 m1] code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.job("gate", b, *GREP_ALPHA)
        with open(self.argv_log) as fh:
            argv = fh.read().split()
        self.assertEqual(argv[argv.index("--timeout") + 1], "60")      # a fast baseline gets the floor, 3 x 0 s lifted to 60

    def test_shards_are_left_out_of_the_box_run_when_there_is_one(self):
        self.fake_mutbox(f'echo "$@" > {os.path.join(self.tmp.name, "mutbox-argv.txt")}\n'
                         'echo "1/1 CAUGHT [m1 m1] code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.job("gate", b, *GREP_ALPHA)
        with open(self.argv_log) as fh:
            self.assertNotIn("--shards", fh.read().split())

    def test_a_box_that_fails_with_could_not_reach_but_not_exit_2_is_not_run_again_here(self):
        self.fake_mutbox('echo "mutbox: could not reach the box" >&2\nexit 1\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--timeout", "20", *GREP_ALPHA))
        self.assertEqual(j["ranOn"], "mutbox")

    def test_a_mutbox_that_is_not_there_runs_the_batch_here(self):
        # a caller may ship only mutate and mutate-job to a machine: the default mutbox path does not exist there
        self.env["MUTATE_JOB_MUTBOX"] = os.path.join(self.tmp.name, "no-such-mutbox")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["caught"], j["ranOn"], j["problem"]), (0, 1, "local", ""), r.stderr)
        self.assertNotIn("boxNote", j)

    def test_a_mutbox_that_is_not_executable_runs_the_batch_here(self):
        path = os.path.join(self.tmp.name, "flat-mutbox")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\nexit 7\n")
        os.chmod(path, 0o644)
        self.env["MUTATE_JOB_MUTBOX"] = path
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, *GREP_ALPHA))
        self.assertEqual((j["caught"], j["ranOn"]), (1, "local"))

    def test_a_directory_that_is_not_a_git_repo_stays_local(self):
        # git says nothing there, and an empty path must not pass for the directory the job runs in
        plain = os.path.join(self.tmp.name, "plain")
        os.mkdir(plain)
        with open(os.path.join(plain, "code.txt"), "w") as fh:
            fh.write("alpha\n")
        self.fake_mutbox('echo "1/1 CAUGHT [m1 m1] code.txt: x (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, *GREP_ALPHA, cwd=plain))
        self.assertEqual(j["ranOn"], "local")

    def test_the_default_box_is_the_mutbox_beside_this_script(self):
        env = {k: v for k, v in os.environ.items() if k != "MUTATE_JOB_MUTBOX"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            mod = load_module()
        self.assertEqual(mod.MUTBOX, os.path.join(os.path.dirname(JOB), "mutbox"))
        self.assertTrue(os.access(mod.MUTBOX, os.X_OK))

    def test_a_directory_in_no_git_tree_stays_local(self):
        # mutbox ships a git working tree: a plain folder has none to send (a folder below a git top is sent lifted: see lifted)
        self.fake_mutbox('echo "1/1 CAUGHT [m1 m1] code.txt: x (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        plain = os.path.join(self.tmp.name, "plain")
        os.mkdir(plain)
        with open(os.path.join(plain, "code.txt"), "w") as fh:
            fh.write("alpha\n")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--dir", plain, *GREP_ALPHA))
        self.assertEqual(j["ranOn"], "local")


class NoHostForTheDefaultBox(Base):
    """with no box named (no MUTBOX_TRANSPORT or MUTBOX_HOSTS) and no host behind `ssh mutbox-worker`, the gate
    does not try ssh. A fake ssh stands for the machine's ssh config (`ssh -G`) and, when tried, for the box."""

    def setUp(self):
        super().setUp()
        del self.env["MUTATE_JOB_MUTBOX"]      # the mutbox beside the script
        self.tried = os.path.join(self.tmp.name, "ssh-tried")

    def fake_ssh(self, *config):
        """`ssh -G` prints these config lines; any other call is logged and runs the box's worker on this machine."""
        d = os.path.join(self.tmp.name, "fakessh")
        os.mkdir(d)
        mutbox = os.path.join(os.path.dirname(JOB), "mutbox")
        with open(os.path.join(d, "ssh"), "w") as fh:
            fh.write(f'#!/bin/sh\nif [ "$1" = -G ]; then printf "%s\\n" {" ".join(repr(c) for c in config)}; exit 0; fi\n'
                     f'echo "$@" >> {self.tried}\n'
                     f'while [ "$1" != worker ]; do shift; done; shift\n'
                     f'MUTBOX_STATE={os.path.join(self.tmp.name, "box")} exec {sys.executable} {mutbox} worker "$@"\n')
        os.chmod(os.path.join(d, "ssh"), 0o755)
        self.env["PATH"] = d + os.pathsep + self.env["PATH"]

    def gate(self, *extra):
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *extra, *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["caught"], j["total"], j["problem"]), (0, 1, 1, ""), r.stdout + r.stderr)
        return j

    def ssh_calls(self):
        if not os.path.exists(self.tried):
            return []
        with open(self.tried) as fh:
            return fh.read().splitlines()

    def test_no_host_runs_here_without_trying_ssh_and_says_why(self):
        self.fake_ssh("hostname no-such-box.invalid", "proxyusefdpass no")
        out = os.path.join(self.tmp.name, "run.txt")
        j = self.gate("--out", out)
        self.assertEqual((j["ranOn"], self.ssh_calls()), ("local", []))
        self.assertTrue(j["boxNote"].startswith("mutbox skipped: "), j["boxNote"])
        self.assertIn("no-such-box.invalid does not resolve", j["boxNote"])
        self.assertIn("MUTBOX_HOSTS", j["boxNote"])
        with open(out) as fh:
            self.assertEqual(fh.readline(), j["boxNote"] + "\n")

    def test_a_host_list_that_names_nothing_is_not_a_named_box(self):
        self.fake_ssh("hostname no-such-box.invalid")
        self.env["MUTBOX_HOSTS"] = " , "      # mutbox falls back to the default for this
        self.assertEqual(self.gate()["ranOn"], "local")
        self.assertEqual(self.ssh_calls(), [])

    def test_the_heavy_lock_stays_held_for_the_run_that_stays_here(self):
        self.fake_ssh("hostname no-such-box.invalid")
        lock, seen = self.env["HEAVY_LOCK"], os.path.join(self.tmp.name, "lock-state")
        cmd = f"if flock -n {lock} true; then echo free; else echo held; fi >> {seen}; grep -q alpha code.txt"
        self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--cmd", cmd)
        with open(seen) as fh:
            self.assertEqual(set(fh.read().split()), {"held"})      # the baselines and the mutation

    def test_a_cancel_during_the_host_check_runs_no_batch(self):
        for host in ("no-such-box.invalid", "127.0.0.1"):      # skipped, and bound for the box
            with self.subTest(host):
                shutil.rmtree(os.path.join(self.tmp.name, "fakessh"), ignore_errors=True)
                self.fake_ssh(f"hostname {host}")
                path = os.path.join(self.tmp.name, "fakessh", "ssh")
                with open(path) as fh:
                    script = fh.read().replace("exit 0; fi", "kill -TERM $PPID; exit 0; fi")
                with open(path, "w") as fh:
                    fh.write(script)
                seen = os.path.join(self.tmp.name, f"runs-{host}")
                r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--cmd", f"echo run >> {seen}; grep -q alpha code.txt")
                j = self.last_json(r)
                self.assertEqual((r.returncode, j["total"], self.ssh_calls()), (130, 0, []), r.stdout + r.stderr)
                with open(seen) as fh:
                    self.assertEqual(fh.read().split(), ["run", "run"])      # the baseline only

    def note(self, config="hostname h.invalid\n", code=0, ssh=None, resolve=None):
        """box_skip_note() with `ssh -G` and, when `resolve` is given, the resolver stood in."""
        mod = load_module()
        ssh = ssh or unittest.mock.Mock(return_value=subprocess.CompletedProcess([], code, config, ""))
        env = {k: v for k, v in os.environ.items() if k not in ("MUTBOX_TRANSPORT", "MUTBOX_HOSTS")}
        resolver = unittest.mock.patch.object(mod.socket, "getaddrinfo", side_effect=resolve) if resolve else contextlib.nullcontext()
        with unittest.mock.patch.dict(os.environ, env, clear=True), unittest.mock.patch.object(mod.subprocess, "run", ssh), resolver:
            return mod.box_skip_note()

    def test_the_note_gives_the_resolvers_reason(self):
        for error, why in ((socket.gaierror(-2, "Name or service not known"), "Name or service not known"), (OSError("boom"), "boom")):
            with self.subTest(why):
                self.assertEqual(self.note(resolve=error),
                                 f"mutbox skipped: no host for `ssh mutbox-worker` (h.invalid does not resolve: {why}); "
                                 "ran here. Add the ssh_config alias, or set MUTBOX_HOSTS or MUTBOX_TRANSPORT")

    def test_a_host_name_the_resolver_cannot_encode_is_skipped(self):
        self.assertIn("a..b does not resolve", self.note("hostname a..b\n"))

    def test_an_ssh_that_cannot_answer_leaves_the_box_to_mutbox(self):
        for error in (FileNotFoundError("ssh"), subprocess.TimeoutExpired("ssh", 30)):
            with self.subTest(type(error).__name__):
                ssh = unittest.mock.Mock(side_effect=error)
                self.assertEqual(self.note(ssh=ssh), "")
                self.assertEqual(ssh.call_args.kwargs["timeout"], 30)      # a hung config would hold the heavy lock

    def test_a_config_that_gives_no_host_to_check_leaves_the_box_to_mutbox(self):
        unresolved = socket.gaierror(-2, "unused")
        self.assertEqual(self.note("hostname h.invalid\n", code=255, resolve=unresolved), "")
        self.assertEqual(self.note("user mutbox\n", resolve=unresolved), "")

    def test_the_host_checked_is_the_one_mutbox_tries_by_default(self):
        loader = importlib.machinery.SourceFileLoader("mutbox", os.path.join(os.path.dirname(JOB), "mutbox"))
        mutbox = importlib.util.module_from_spec(importlib.util.spec_from_loader("mutbox", loader))
        loader.exec_module(mutbox)
        self.assertEqual(f"ssh {load_module().BOX_HOST} worker", mutbox.DEFAULT_TRANSPORT)


class OtherHomeStaysHere(Base):
    """$HOME is not the account's home (mutbox's rule, see test_mutbox.OtherHome): the batch runs here, as for a box that
    cannot be reached, and no ssh reaches a box. The fake ssh gives a config (`ssh -G`) whose host is this machine."""

    def setUp(self):
        super().setUp()
        del self.env["MUTATE_JOB_MUTBOX"]      # the mutbox beside the script
        del self.env["MUTBOX_ALLOW_OTHER_HOME"]
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.listener.close)
        self.tried = os.path.join(self.tmp.name, "ssh-tried")
        d = os.path.join(self.tmp.name, "fakessh")
        os.mkdir(d)
        with open(os.path.join(d, "ssh"), "w") as fh:
            fh.write(f'#!/bin/sh\nif [ "$1" = -G ]; then echo "hostname 127.0.0.1"; echo "port {self.listener.getsockname()[1]}"; exit 0; fi\n'
                     f'echo "$@" >> {self.tried}\nexit 255\n')
        os.chmod(os.path.join(d, "ssh"), 0o755)
        self.env.update({"PATH": d + os.pathsep + self.env["PATH"], "HOME": self.tmp.name})

    def connected(self):
        self.listener.settimeout(0.2)
        try:
            self.listener.accept()[0].close()
        except socket.timeout:
            return False
        return True

    def where(self):
        return json.loads(self.job("where").stdout)

    def test_a_named_box_is_not_tried_and_the_batch_runs_here(self):
        self.env["MUTBOX_HOSTS"] = "box-a"
        r = self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["caught"], j["ranOn"]), (0, 1, "local"), r.stdout + r.stderr)
        self.assertIn("could not reach a free box", j["boxNote"])
        self.assertFalse(os.path.exists(self.tried))

    def test_where_says_local_without_connecting_to_the_box(self):
        for hosts in (None, "box-a"):
            if hosts:
                self.env["MUTBOX_HOSTS"] = hosts
            w = self.where()
            self.assertEqual(w["runsOn"], "local", w)
            self.assertIn("MUTBOX_ALLOW_OTHER_HOME", w["why"])
        self.assertFalse(self.connected())

    def test_the_opt_out_tries_the_box_again(self):
        self.env["MUTBOX_ALLOW_OTHER_HOME"] = "1"
        self.assertEqual(self.where()["runsOn"], "mutbox")
        self.assertTrue(self.connected())


class DeferInputs(unittest.TestCase):
    """the defer limit's and the marker's bad inputs, and the box run's stdin."""

    def setUp(self):
        self.job = runpy.run_path(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "mutate-job"))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def test_a_negative_or_unreadable_defer_limit_is_the_default(self):
        for said in ("-1", "soon"):
            with self.subTest(said=said), unittest.mock.patch.dict(os.environ, {"HEAVY_LOCK_BULK_DEFER_MAX": said}):
                self.assertEqual(self.job["bulk_defer_max"](), 3600.0)

    def test_a_marker_that_cannot_be_opened_is_no_gate(self):
        lock = os.path.join(self.tmp, "lock")
        os.mkdir(lock + ".gate")
        self.assertFalse(self.job["gate_waiting"](lock))

    def test_a_gate_job_that_cannot_mark_itself_now_goes_on_unmarked(self):
        lock = os.path.join(self.tmp, "lock")
        os.mkdir(lock + ".gate")
        self.assertIsNone(self.job["mark_gate"](lock))
        busy = os.path.join(self.tmp, "busy")
        with open(busy + ".gate", "a") as looking:
            fcntl.flock(looking, fcntl.LOCK_EX)
            self.assertIsNone(self.job["mark_gate"](busy))
        mark = self.job["mark_gate"](busy)
        self.addCleanup(mark.close)
        self.assertTrue(self.job["gate_waiting"](busy))

    def test_the_capped_run_does_not_read_its_caller_s_stdin(self):
        out, err = os.path.join(self.tmp, "out"), os.path.join(self.tmp, "err")
        self.job["run_with_cap"](["readlink", "/proc/self/fd/0"], self.tmp, dict(os.environ), out, err, 30, [], 1)
        with open(out) as fh:
            self.assertEqual(fh.read().strip(), "/dev/null")


class BulkWaitsBehindAGate(Base):
    """a gate job queued for the heavy lock goes ahead of bulk jobs. A queued gate job holds a shared
    flock on <lock>.gate, and a bulk job (--bulk, or a batch over one batch's cap) does not try the lock while it is held."""

    def hold_lock(self, suffix="", mode=fcntl.LOCK_EX):
        fh = open(self.env["HEAVY_LOCK"] + suffix, "a")
        self.addCleanup(fh.close)
        fcntl.flock(fh, mode)
        return fh

    def start(self, *args, cmd="grep -q alpha code.txt", entries=None):
        b = self.batch(entries or [self.mut("m1", "alpha", "ALPHA")], name=f"batch{len(os.listdir(self.tmp.name))}.json")
        return self.last_json(self.job("gate", b, *args, "--max-wait", "0.1", "--cmd", cmd))["job"]

    def until(self, job, phase):
        end = time.monotonic() + 30
        while (got := self.last_json(self.job("status", job))).get("phase") != phase:
            self.assertLess(time.monotonic(), end, got)
            time.sleep(0.05)
        return got

    def done(self, job):
        r = self.job("wait", job, "--max-wait", "30")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.last_json(r)

    def until_marked(self, marked=True):
        end = time.monotonic() + 30
        while True:
            with open(self.env["HEAVY_LOCK"] + ".gate", "a") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = False
                except OSError:
                    held = True
            if held == marked:
                return
            self.assertLess(time.monotonic(), end, f"the marker is {'not ' if marked else 'still '}held")
            time.sleep(0.05)

    def test_a_gate_job_is_not_held_behind_a_waiting_bulk_job(self):
        held = self.hold_lock()
        order = os.path.join(self.tmp.name, "order")
        bulk = self.start("--bulk", cmd=f"echo bulk >> {order}; grep -q alpha code.txt")
        self.until(bulk, "queued")
        gate = self.start(cmd=f"echo gate >> {order}; grep -q alpha code.txt")
        self.until(gate, "queued")
        self.until_marked()
        held.close()
        self.done(gate)
        self.assertEqual(self.done(bulk)["bulk"], True)
        with open(order) as fh:
            ran = fh.read().split()
        self.assertEqual(ran, sorted(ran, reverse=True))      # every run of the gate job, then every run of the bulk one
        self.assertEqual(set(ran), {"gate", "bulk"})

    def test_a_free_lock_is_left_to_a_waiting_gate_job(self):
        marker = self.hold_lock(".gate", fcntl.LOCK_SH)
        bulk = self.start("--bulk")
        self.assertIn("a gate job is waiting", self.until(bulk, "queued")["heldBy"])
        time.sleep(0.6)
        self.assertEqual(self.last_json(self.job("status", bulk)).get("phase"), "queued")
        marker.close()
        self.assertNotIn("deferExpired", self.done(bulk))

    def test_a_gate_job_does_not_defer_to_another(self):
        self.hold_lock(".gate", fcntl.LOCK_SH)
        j = self.done(self.start())
        self.assertNotIn("bulk", j)
        self.assertNotIn("queuedS", j)

    def test_a_bulk_job_stops_deferring_after_the_limit(self):
        self.env["HEAVY_LOCK_BULK_DEFER_MAX"] = "0.3"
        self.hold_lock(".gate", fcntl.LOCK_SH)
        j = self.done(self.start("--bulk"))
        self.assertEqual(j["deferExpired"], True)
        self.assertGreaterEqual(j["queuedS"], 0.2)

    def test_a_batch_over_one_batch_s_cap_is_bulk_without_the_flag(self):
        self.write("code.txt", "".join(f"line{i:02d}\n" for i in range(19)))
        entries = [self.mut(f"m{i}", f"line{i:02d}", f"x{i}") for i in range(19)]
        marker = self.hold_lock(".gate", fcntl.LOCK_SH)
        job = self.start(entries=entries, cmd="test $(grep -c line code.txt) = 19")
        self.until(job, "queued")
        marker.close()
        self.assertEqual(self.done(job)["bulk"], True)

    def test_eighteen_entries_are_not_bulk(self):
        self.write("code.txt", "".join(f"line{i:02d}\n" for i in range(18)))
        entries = [self.mut(f"m{i}", f"line{i:02d}", f"x{i}") for i in range(18)]
        self.hold_lock(".gate", fcntl.LOCK_SH)
        self.assertNotIn("bulk", self.done(self.start(entries=entries, cmd="test $(grep -c line code.txt) = 18")))

    def test_a_queued_gate_job_that_is_killed_leaves_no_marker(self):
        self.hold_lock()
        gate = self.start()
        self.until(gate, "queued")
        self.until_marked()
        with open(os.path.join(self.jobs, gate, "pid")) as fh:
            os.killpg(int(fh.read()), signal.SIGKILL)
        self.until_marked(False)

    def test_a_gate_job_s_test_command_does_not_carry_the_marker(self):
        """A command the job leaves running must not keep bulk jobs deferring."""
        held = self.hold_lock()
        free = os.path.join(self.tmp.name, "free")
        gate = self.start(cmd=f"flock -n {self.env['HEAVY_LOCK']}.gate true || exit 7; echo free >> {free}; grep -q alpha code.txt")
        self.until(gate, "queued")
        held.close()
        self.done(gate)
        with open(free) as fh:
            said = fh.read().split()
        with open(os.path.join(self.jobs, gate, "result.json")) as fh:
            self.assertGreaterEqual(len(said), 3, fh.read())      # both baseline runs and the mutation found it free


class HeldLockGoesToTheBox(Base):
    """a batch that finds the heavy lock held runs on the mutation box instead of queueing behind it (nine batches
    sat hours behind one). With the lock held there is no local baseline: the box's own mutate runs one, under
    --timeout (given, or MUTATE_JOB_BOX_TIMEOUT, default 600 s). When the box then does not run it, the job queues here,
    times its baseline and runs the batch here as before."""

    CAUGHT = 'echo "1/1 CAUGHT [m1 m1] code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n'

    def setUp(self):
        super().setUp()
        self.tried = os.path.join(self.tmp.name, "ssh-tried")      # for NoHostForTheDefaultBox.fake_ssh

    def hold(self, seconds=30):
        """Another process holds the heavy lock for `seconds`."""
        p = subprocess.Popen(["flock", self.env["HEAVY_LOCK"], "sleep", str(seconds)], cwd=self.repo, start_new_session=True)
        self.addCleanup(p.wait)
        self.addCleanup(lambda: os.killpg(p.pid, signal.SIGKILL) if p.poll() is None else None)
        end = time.monotonic() + 30
        while subprocess.run(["flock", "-n", self.env["HEAVY_LOCK"], "true"]).returncode == 0:
            self.assertLess(time.monotonic(), end, "flock never took the lock")
            time.sleep(0.05)
        return p

    def counted(self):
        """A --cmd that logs each run here (the baseline) and is green on the unchanged tree."""
        self.runs = os.path.join(self.tmp.name, "runs")
        return ["--cmd", f"echo run >> {self.runs}; grep -q alpha code.txt"]

    def local_runs(self):
        if not os.path.exists(self.runs):
            return 0
        with open(self.runs) as fh:
            return len(fh.read().split())

    def test_a_held_lock_sends_the_batch_to_the_box_without_queueing_or_a_local_baseline(self):
        holder = self.hold()
        OnTheMutationBox.fake_mutbox(self, f'echo "$@" > {os.path.join(self.tmp.name, "mutbox-argv.txt")}\n' + self.CAUGHT)
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--max-wait", "20", *self.counted())
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["ranOn"], j["caught"]), (0, "mutbox", 1), r.stdout + r.stderr)
        self.assertEqual(self.local_runs(), 0)      # no baseline here: the lock's holder has the box's memory
        self.assertNotIn("queuedS", j)
        self.assertIsNone(j["baselineS"])
        self.assertIn(f"flock (pid {holder.pid}", j["lockHeldBy"])
        self.assertEqual(j["timeoutS"], 600)
        with open(self.argv_log) as fh:
            argv = fh.read().split()
        self.assertEqual(argv[argv.index("--timeout") + 1], "600")

    def test_a_held_lock_and_a_subfolder_batch_go_to_the_box_lifted(self):
        self.hold()
        os.mkdir(os.path.join(self.repo, "web"))
        self.write("web/code.txt", "alpha\n")
        subprocess.run(GIT + ["-C", self.repo, "add", "-A"], check=True)
        subprocess.run(GIT + ["-C", self.repo, "commit", "-qm", "web"], check=True)
        OnTheMutationBox.fake_mutbox(self, 'echo "1/1 CAUGHT [m1 m1] web/code.txt: x -> y (exit 1)"\necho "1 caught, 0 survived, 0 not run"\n')
        b = self.batch([{**self.mut("m1", "alpha", "ALPHA"), "cmd": "grep -q alpha code.txt"}])
        j = self.last_json(self.job("gate", b, "--dir", os.path.join(self.repo, "web"), "--max-wait", "20"))
        self.assertEqual((j["ranOn"], j["caught"]), ("mutbox", 1), j)
        self.assertNotIn("queuedS", j)

    def test_a_held_lock_and_a_batch_that_cannot_be_lifted_queue_here_and_time_a_baseline(self):
        """Not liftable is known before the lock route: the batch waits for the lock and times its baseline, as any batch that runs here."""
        self.hold(3)
        os.mkdir(os.path.join(self.repo, "web"))
        self.write("web/keep.txt", "kept\n")
        subprocess.run(GIT + ["-C", self.repo, "add", "-A"], check=True)
        subprocess.run(GIT + ["-C", self.repo, "commit", "-qm", "web"], check=True)
        seen = os.path.join(self.tmp.name, "box-ran")
        OnTheMutationBox.fake_mutbox(self, f'touch {seen}\n' + self.CAUGHT)
        b = self.batch([{**self.mut("m1", "alpha", "ALPHA"), "file": "../code.txt", "cmd": "grep -q alpha ../code.txt"}])
        j = self.last_json(self.job("gate", b, "--dir", os.path.join(self.repo, "web"), "--max-wait", "60"))
        self.assertFalse(os.path.exists(seen))
        self.assertEqual((j["ranOn"], j["caught"], j["total"]), ("local", 1, 1), j)
        self.assertIn("queuedS", j)
        self.assertIsNotNone(j["baselineS"])
        self.assertNotEqual(j["timeoutS"], 600)
        self.assertIn("is not below the folder", j["boxNote"])

    def test_the_box_timeout_comes_from_the_option_or_the_variable(self):
        self.hold()
        OnTheMutationBox.fake_mutbox(self, f'echo "$@" > {os.path.join(self.tmp.name, "mutbox-argv.txt")}\n' + self.CAUGHT)
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.assertEqual(self.last_json(self.job("gate", b, "--timeout", "42", *GREP_ALPHA))["timeoutS"], 42)
        self.env["MUTATE_JOB_BOX_TIMEOUT"] = "77"
        self.assertEqual(self.last_json(self.job("gate", b, *GREP_ALPHA))["timeoutS"], 77)

    def test_a_free_lock_still_times_the_baseline_here_first(self):
        OnTheMutationBox.fake_mutbox(self, self.CAUGHT)
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, *self.counted()))
        self.assertEqual((j["ranOn"], self.local_runs(), j["timeoutS"]), ("mutbox", 2, 60))
        self.assertNotIn("lockHeldBy", j)

    # the whole-job cap of a batch sent to the box with the lock held is not built from the 600 s guess (about
    # 5 h for 20 mutations, with the gate waiting all that time) but from 120 s a mutation; a fallback that times a real
    # baseline gets a cap from that baseline's timeout, less what the box run used. The line carries the cap as jobCapS.

    def test_the_held_route_cap_is_built_from_120_s_a_mutation_not_the_box_timeout(self):
        self.hold()
        OnTheMutationBox.fake_mutbox(self, self.CAUGHT)
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "beta", "BETA")])
        j = self.last_json(self.job("gate", b, "--max-wait", "20", *GREP_ALPHA))
        self.assertEqual((j["ranOn"], j["timeoutS"], j["jobCapS"]), ("mutbox", 600, math.ceil(1.5 * 2 * 120) + 300), j)

    def test_a_given_job_cap_still_wins_on_the_held_route(self):
        self.hold()
        OnTheMutationBox.fake_mutbox(self, self.CAUGHT)
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), "--job-cap", "77", *GREP_ALPHA))
        self.assertEqual(j["jobCapS"], 77)

    def test_the_free_route_cap_is_unchanged(self):
        OnTheMutationBox.fake_mutbox(self, self.CAUGHT)
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
        self.assertEqual((j["timeoutS"], j["jobCapS"]), (60, math.ceil(1.5 * 60) + 300))


class TimeoutFromEffectiveShards(Base):
    """The per-mutation timeout and the job cap are sized for the workers the run has, not for the --shards asked for: a run on
    k workers has the timeout and the cap of `--shards k`, never less. A run here reads the idle cores once and hands mutate
    that number (--cores), so the run cannot have more workers than the timeout was sized for."""

    FLOOR = 60      # timeout_for(a fast baseline, k) is 60 x (1 + (k - 1) / 2): 60, 90, 120, 150 for 1..4

    def entries(self, n=4):
        return [self.mut(f"m{i}", "alpha", "ALPHA" + "x" * i) for i in range(1, n + 1)]

    def cap(self, n, timeout_s):
        return math.ceil(1.5 * n * timeout_s) + 300

    def gate(self, free, *args, n=4):
        self.env["MUTATE_FREE_CORES"] = str(free)
        r = self.job("gate", self.batch(self.entries(n)), *args, *GREP_ALPHA)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.last_json(r)

    def test_four_shards_asked_for_get_the_timeout_and_cap_of_the_shards_the_idle_cores_allow(self):
        for free, k, timeout_s in ((1, 1, 60), (2, 2, 90), (4, 4, 150), (64, 4, 150)):
            with self.subTest(free=free):
                j = self.gate(free, "--shards", "4")
                self.assertEqual((j["shards"], j["shardsEffective"], j["timeoutS"], j["jobCapS"]), (4, k, timeout_s, self.cap(4, timeout_s)), j)
                same = self.gate(64, *(["--shards", str(k)] if k > 1 else []))      # what asking for k shards gives
                self.assertEqual((j["timeoutS"], j["jobCapS"]), (same["timeoutS"], same["jobCapS"]))
                self.assertEqual(j["shardsNote"], f"--shards 4 lowered to {k} (free cores: {k})" if k < 4 else "")

    def test_a_batch_with_fewer_entries_than_shards_is_sized_for_its_entries(self):
        j = self.gate(64, "--shards", "4", n=2)
        self.assertEqual((j["shards"], j["shardsEffective"], j["timeoutS"], j["jobCapS"]), (4, 2, 90, self.cap(2, 90)), j)
        self.assertEqual(j["shardsNote"], "--shards 4 lowered to 2 (entries: 2)")

    def test_a_given_timeout_or_job_cap_is_the_callers_whatever_the_shards(self):
        j = self.gate(1, "--shards", "4", "--timeout", "77")
        self.assertEqual((j["timeoutS"], j["jobCapS"], j["shardsEffective"]), (77, self.cap(4, 77), 1), j)
        j = self.gate(1, "--shards", "4", "--job-cap", "500")
        self.assertEqual((j["timeoutS"], j["jobCapS"]), (60, 500), j)
        j = self.gate(4, "--shards", "4", "--timeout", "77", "--job-cap", "500")
        self.assertEqual((j["timeoutS"], j["jobCapS"], j["shardsEffective"]), (77, 500, 4), j)

    def in_process(self, free, shards=4, n=4, mutbox=None, mutate_then=None, default_cap=None):
        """run_job in this process with a mutate that records its arguments; (result, mutate's argv, the free_cores mock).
        MUTBOX is the body of a mutation box that is tried first, MUTATE_THEN what the mutate does after recording its
        arguments (default: all caught), DEFAULT_CAP a stand-in for default_job_cap."""
        argv_log = os.path.join(self.tmp.name, "mutate-argv.txt")
        JobCap.fake_mutate(self, f'echo "$@" > {argv_log}\n' + (mutate_then or f'echo "{n} caught, 0 survived, 0 not run"\nexit 0\n'))
        mod = load_module()
        mod.MUTATE, mod.MUTBOX = self.env["MUTATE_JOB_MUTATE"], "off"
        box_env = {}
        if mutbox is not None:
            mod.MUTBOX = OnTheMutationBox.fake_mutbox(self, mutbox)
            box_env = {"MUTBOX_TRANSPORT": self.env["MUTBOX_TRANSPORT"], "MUTATE_JOB_KILL_GRACE": "0.3"}
        if default_cap is not None:
            mod.default_job_cap = default_cap
        job_dir = os.path.join(self.jobs, "j-shards")
        os.makedirs(job_dir)
        with open(os.path.join(job_dir, "job.json"), "w") as fh:
            json.dump({"id": "j-shards", "batch": self.batch(self.entries(n)), "dir": self.repo, "cmd": ["true"], "shards": shards, "timeout": None,
                       "job_cap": None, "out": None, "entries": self.entries(n), "started": time.time()}, fh)
        old = signal.getsignal(signal.SIGTERM)
        try:
            with unittest.mock.patch.dict(os.environ, {"HEAVY_LOCK": self.env["HEAVY_LOCK"], "MUTATE_JOB_WATCH": "1000", "MUTATE_JOB_LIGHT_LANE": "off", **box_env}), \
                    unittest.mock.patch.object(mod, "free_cores", side_effect=free) as cores:
                mod.run_job(job_dir)
        finally:
            signal.signal(signal.SIGTERM, old)
        return json.loads(read_file(os.path.join(job_dir, "result.json"))), (read_file(argv_log).split() if os.path.exists(argv_log) else []), cores      # a mutate stopped at once may not have got to write it

    def test_the_idle_cores_are_read_once_and_mutate_is_given_that_number(self):
        """The cores can change between the sizing and the run: more idle ones by then must not give the run more workers than
        its timeout was sized for, so mutate is told the number the timeout came from."""
        for later in (64, 1):      # the machine got idle, or busy, after the sizing
            with self.subTest(later=later):
                shutil.rmtree(self.jobs, ignore_errors=True)
                res, argv, cores = self.in_process([2, later, later, later])
                self.assertEqual(cores.call_count, 1)
                self.assertEqual((argv[argv.index("--shards") + 1], argv[argv.index("--cores") + 1]), ("4", "2"), argv)
                self.assertEqual((res["timeoutS"], res["jobCapS"], res["shardsEffective"]), (90, self.cap(4, 90), 2), res)
                self.assertEqual(argv[argv.index("--timeout") + 1], "90")

    def test_one_shard_reads_no_cores_and_gives_mutate_none(self):
        res, argv, cores = self.in_process([1], shards=1)
        self.assertEqual(cores.call_count, 0)
        self.assertNotIn("--cores", argv)
        self.assertNotIn("--shards", argv)
        self.assertEqual((res["timeoutS"], res["shardsEffective"]), (60, 1))

    def test_shards_for_takes_the_rule_from_mutate_and_is_at_least_one(self):
        mod = load_module()
        self.assertEqual([mod.shards_for(4, 10, free) for free in (1, 2, 4, 9)], [1, 2, 4, 4])
        self.assertEqual(mod.shards_for(4, 3, 9), 3)
        self.assertEqual(mod.shards_for(4, 10, None), 4)      # another machine's cores are not known here: no limit from them
        self.assertEqual(mod.shards_for(4, 3, None), 3)
        self.assertEqual(mod.shards_for(4, 0, 9), 1)
        mod = load_module()      # a fresh one: it reads mutate once
        with unittest.mock.patch.object(mod.runpy, "run_path", return_value={"effective_shards": lambda requested, entries, free: 7}) as run:
            self.assertEqual(mod.shards_for(4, 10, 2), 7)      # mutate's own function, not a copy of it
        self.assertEqual(run.call_args[0][0], os.path.join(os.path.dirname(JOB), "mutate"))

    def test_the_timeout_never_shrinks_as_the_shards_grow(self):
        """What makes "sized for at least the workers that run" enough: more workers never need a shorter timeout."""
        mod = load_module()
        for base in (0.1, 20.1, 100, 333.3):
            sizes = [mod.timeout_for(base, k) for k in range(1, 9)]
            self.assertEqual(sizes, sorted(sizes), base)

    # the mutation box: its worker lowers the shards to the box's own idle cores, which are not known here

    def box(self, body, free, *args, n=4):
        OnTheMutationBox.fake_mutbox(self, f'echo "$@" > {os.path.join(self.tmp.name, "mutbox-argv.txt")}\n' + body)
        self.env["MUTATE_FREE_CORES"] = str(free)
        r = self.job("gate", self.batch(self.entries(n)), "--shards", "4", *args, *GREP_ALPHA)
        with open(self.argv_log) as fh:
            return self.last_json(r), fh.read().split()

    def test_a_box_run_is_sized_for_the_most_workers_the_box_could_use_not_for_the_cores_here(self):
        for n, timeout_s in ((4, 150), (2, 90)):
            with self.subTest(n=n):
                j, argv = self.box(f'echo "{n} caught, 0 survived, 0 not run"\n', 1, n=n)
                self.assertEqual((j["ranOn"], j["timeoutS"], j["jobCapS"]), ("mutbox", timeout_s, self.cap(n, timeout_s)), j)
                self.assertEqual(argv[argv.index("--shards") + 1], "4")      # the box's worker lowers them itself
                self.assertNotIn("--cores", argv)
                self.assertEqual(argv[argv.index("--timeout") + 1], str(timeout_s))

    def test_a_box_run_that_falls_back_here_is_sized_again_for_the_cores_here(self):
        j, _ = self.box('echo "mutbox: could not reach the box" >&2\nexit 2\n', 1)
        self.assertEqual((j["ranOn"], j["shardsEffective"], j["timeoutS"], j["jobCapS"]), ("local", 1, 60, self.cap(4, 60)), j)
        self.assertLessEqual(j["fallbackCapS"], j["jobCapS"])
        self.assertGreater(j["fallbackCapS"], j["jobCapS"] - 30)

    def test_the_fallback_run_gives_mutate_the_cores_its_timeout_was_sized_from(self):
        """The run here after a box that did not take the batch is the one whose workers this machine's cores decide: it too
        must tell mutate the reading its timeout came from, or more idle cores by then give it more workers than that."""
        res, argv, cores = self.in_process([2, 64, 64], mutbox='echo "mutbox: could not reach the box" >&2\nexit 2\n')
        self.assertEqual(cores.call_count, 1)
        self.assertEqual((res["ranOn"], res["timeoutS"], res["jobCapS"], res["shardsEffective"]), ("local", 90, self.cap(4, 90), 2), res)
        self.assertEqual((argv[argv.index("--shards") + 1], argv[argv.index("--cores") + 1], argv[argv.index("--timeout") + 1]), ("4", "2", "90"), argv)

    def test_a_fallback_keeps_a_given_timeout_and_cap(self):
        j, _ = self.box('echo "mutbox: could not reach the box" >&2\nexit 2\n', 1, "--timeout", "77", "--job-cap", "500")
        self.assertEqual((j["ranOn"], j["timeoutS"], j["jobCapS"]), ("local", 77, 500), j)


class Where(Base):
    """`mutate-job where [--dir D]`: where a batch from D would run, so a gate round can wait on the heavy lock only when
    the batch must run here . One JSON line {"runsOn": "mutbox"|"local", "why"}."""

    def setUp(self):
        super().setUp()
        self.tried = os.path.join(self.tmp.name, "ssh-tried")      # for NoHostForTheDefaultBox.fake_ssh

    def where(self, *args):
        r = self.job("where", *args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.last_json(r)

    def test_off_is_local(self):
        j = self.where("--dir", self.repo)
        self.assertEqual(j["runsOn"], "local")
        self.assertIn("MUTATE_JOB_MUTBOX=off", j["why"])

    def test_a_named_box_beside_the_git_top_is_the_box(self):
        OnTheMutationBox.fake_mutbox(self, "exit 0\n")
        self.assertEqual(self.where("--dir", self.repo), {"runsOn": "mutbox", "why": ""})

    def test_a_dir_below_the_git_top_is_the_box_too(self):
        OnTheMutationBox.fake_mutbox(self, "exit 0\n")
        sub = os.path.join(self.repo, "sub")
        os.mkdir(sub)
        self.assertEqual(self.where("--dir", sub), {"runsOn": "mutbox", "why": ""})

    def test_a_dir_in_no_git_tree_is_local(self):
        OnTheMutationBox.fake_mutbox(self, "exit 0\n")
        j = self.where("--dir", self.tmp.name)
        self.assertEqual(j["runsOn"], "local")
        self.assertIn("is not in a git working tree whose top is at or above it", j["why"])

    def test_a_dir_whose_git_work_tree_is_elsewhere_is_local(self):
        """core.worktree names another folder as the top: the dir is not below it, so there is nothing to lift."""
        OnTheMutationBox.fake_mutbox(self, "exit 0\n")
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        os.mkdir(elsewhere)
        subprocess.run(["git", "-C", self.repo, "config", "core.worktree", elsewhere], check=True)
        self.assertEqual(self.where("--dir", self.repo)["runsOn"], "local")

    def test_the_dir_defaults_to_here(self):
        OnTheMutationBox.fake_mutbox(self, "exit 0\n")
        self.assertEqual(self.where()["runsOn"], "mutbox")

    def listed(self, ports):
        """MUTBOX_HOSTS naming one box per entry of PORTS (name -> the port `ssh -G` gives it, in order); the names probed land in self.tried."""
        self.env.pop("MUTATE_JOB_MUTBOX")
        d = os.path.join(self.tmp.name, "fakessh")
        os.mkdir(d)
        cases = "".join(f'{n}) echo "hostname 127.0.0.1"; echo "port {p}";; ' for n, p in ports.items())
        head = subprocess.run(["git", "-C", HERE, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        with open(os.path.join(d, "ssh"), "w") as fh:      # anything but -G is `worker-commit`: the box is on this commit
            fh.write(f'#!/bin/sh\nif [ "$1" != -G ]; then echo "{head}"; exit 0; fi\necho "$3" >> {self.tried}\ncase "$3" in {cases}esac\n')
        os.chmod(os.path.join(d, "ssh"), 0o755)
        self.env.update({"PATH": d + os.pathsep + self.env["PATH"], "MUTBOX_HOSTS": ",".join(ports)})

    def open_port(self):
        s = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(s.close)
        return s.getsockname()[1]

    def closed_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))      # bound and never listening: refused, and nothing else can take it
        self.addCleanup(s.close)
        return s.getsockname()[1]

    def probed(self):
        with open(self.tried) as fh:
            return fh.read().split()

    def test_listed_boxes_are_probed_in_order_and_the_first_that_answers_is_named(self):
        self.listed({"box-a": self.closed_port(), "box-b": self.open_port()})
        self.assertEqual(self.where("--dir", self.repo), {"runsOn": "mutbox", "why": "", "box": "box-b"})
        self.assertEqual(self.probed(), ["box-a", "box-b"])

    def test_a_first_box_that_answers_ends_the_probing(self):
        self.listed({"box-a": self.open_port(), "box-b": self.open_port()})
        self.assertEqual(self.where("--dir", self.repo), {"runsOn": "mutbox", "why": "", "box": "box-a"})
        self.assertEqual(self.probed(), ["box-a"])

    def test_no_listed_box_answering_is_local_and_says_why_for_each(self):
        self.listed({"box-a": self.closed_port(), "box-b": self.closed_port()})
        j = self.where("--dir", self.repo)
        self.assertEqual((j["runsOn"], "box" in j), ("local", False))
        self.assertIn("no listed box answered: `ssh box-a`", j["why"])
        self.assertIn("; `ssh box-b`", j["why"])

    def test_a_listed_transport_command_is_not_run_and_counts_as_answering(self):
        self.listed({"box-a": self.closed_port()})
        ran = os.path.join(self.tmp.name, "ran")
        self.env["MUTBOX_HOSTS"] = f"box-a,touch {ran}"
        self.assertEqual(self.where("--dir", self.repo), {"runsOn": "mutbox", "why": "", "box": f"touch {ran}"})
        self.assertFalse(os.path.exists(ran))
        self.assertEqual(self.probed(), ["box-a"])      # the command is not asked of `ssh -G` as though it were an alias

    def test_a_listed_entry_that_does_not_parse_is_local_with_the_reason(self):
        self.listed({"box-a": self.open_port()})
        self.env["MUTBOX_HOSTS"] = "ssh 'box-a"
        j = self.where("--dir", self.repo)
        self.assertEqual(j["runsOn"], "local")
        self.assertIn("MUTBOX_HOSTS entry", j["why"])

    def test_a_transport_set_beside_the_list_is_what_mutbox_uses_so_nothing_is_probed(self):
        self.listed({"box-a": self.closed_port()})
        self.env["MUTBOX_TRANSPORT"] = "some transport"
        self.assertEqual(self.where("--dir", self.repo), {"runsOn": "mutbox", "why": ""})
        self.assertFalse(os.path.exists(self.tried))

    def test_a_default_box_with_no_host_is_local_with_the_reason(self):
        self.env.pop("MUTATE_JOB_MUTBOX")
        NoHostForTheDefaultBox.fake_ssh(self, "hostname no-such-box.invalid")
        j = self.where("--dir", self.repo)
        self.assertEqual(j["runsOn"], "local")
        self.assertIn("no-such-box.invalid does not resolve", j["why"])

    def test_a_default_box_that_does_not_answer_is_local(self):
        self.env.pop("MUTATE_JOB_MUTBOX")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()      # nothing listens there now
        NoHostForTheDefaultBox.fake_ssh(self, "hostname 127.0.0.1", f"port {port}")
        j = self.where("--dir", self.repo)
        self.assertEqual(j["runsOn"], "local")
        self.assertIn(f"127.0.0.1:{port}", j["why"])

    def test_a_default_box_that_answers_is_the_box(self):
        self.env.pop("MUTATE_JOB_MUTBOX")
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        NoHostForTheDefaultBox.fake_ssh(self, "hostname 127.0.0.1", f"port {s.getsockname()[1]}")
        self.assertEqual(self.where("--dir", self.repo), {"runsOn": "mutbox", "why": ""})


class WhereSaysTheBoxVersion(Base):
    """`mutate-job where` names a box and says when the commit that box was installed from is not the caller's pin. It runs
    a copy of bin/ in a folder named for its commit, as a caller that pins a commit keeps it."""
    PIN, OTHER = "1" * 40, "2" * 40

    def setUp(self):
        super().setUp()
        self.env.pop("MUTATE_JOB_MUTBOX")
        self.asked = os.path.join(self.tmp.name, "asked")
        s = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(s.close)
        self.port = s.getsockname()[1]

    def where_on_a_box(self, answer, rc=0, err="", folder=None, checkout=False):
        """(`where`'s answer, the commit the caller runs from) when the box answers `worker-commit` with ANSWER and exit RC."""
        top = os.path.join(self.tmp.name, folder or self.PIN)
        for d in ("bin", "bugbait"):
            shutil.copytree(os.path.join(HERE, d), os.path.join(top, d), ignore=shutil.ignore_patterns("__pycache__"))
        pin = self.PIN
        if checkout:
            subprocess.run(["git", "init", "-q", top], check=True)
            subprocess.run(GIT + ["-C", top, "commit", "-q", "--allow-empty", "-m", "c"], check=True)
            pin = subprocess.run(["git", "-C", top, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        d = os.path.join(self.tmp.name, "fakessh")
        os.mkdir(d)
        with open(os.path.join(d, "answer"), "w") as fh:
            fh.write(answer)
        with open(os.path.join(d, "ssh"), "w") as fh:
            fh.write(f'#!/bin/sh\nif [ "$1" = -G ]; then echo "hostname 127.0.0.1"; echo "port {self.port}"; exit 0; fi\n'
                     f'echo "$*" >> {self.asked}\ncat {d}/answer\necho "{err}" >&2\nexit {rc}\n')
        os.chmod(os.path.join(d, "ssh"), 0o755)
        self.env.update({"PATH": d + os.pathsep + self.env["PATH"], "MUTBOX_HOSTS": "box-a,box-b"})
        r = subprocess.run([sys.executable, os.path.join(top, "bin", "mutate-job"), "where", "--dir", self.repo], text=True,
                           capture_output=True, cwd=self.repo, env=self.env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.last_json(r), pin

    def assert_box_used_and_says(self, j, *words):
        self.assertEqual((j["runsOn"], j["box"], j["why"]), ("mutbox", "box-a", ""))
        for w in words:
            self.assertIn(w, j.get("boxVersion", ""))

    def test_a_box_on_another_commit_is_named_with_both_and_still_used(self):
        j, _ = self.where_on_a_box(self.OTHER + "\n")
        self.assert_box_used_and_says(j, "box-a", self.OTHER[:12], self.PIN[:12])
        with open(self.asked) as fh:
            self.assertEqual(fh.read(), "-- box-a worker-commit\n")      # asked of that box only; box-b is not tried

    def test_a_box_on_the_callers_commit_says_nothing(self):
        j, _ = self.where_on_a_box(self.PIN + "\n")
        self.assertEqual(j, {"runsOn": "mutbox", "why": "", "box": "box-a"})
        self.assertTrue(os.path.exists(self.asked))

    def test_a_caller_in_a_git_checkout_compares_its_head(self):
        j, head = self.where_on_a_box(self.OTHER + "\n", folder="clone", checkout=True)
        self.assert_box_used_and_says(j, self.OTHER[:12], head[:12])

    def test_a_box_whose_forced_command_predates_the_question_is_said_to_be_older(self):
        j, _ = self.where_on_a_box("", rc=126, err="mutbox-ssh: only `worker` is allowed")
        self.assert_box_used_and_says(j, "older")

    def test_a_box_that_recorded_no_commit_is_said_so(self):
        j, _ = self.where_on_a_box("")
        self.assert_box_used_and_says(j, "records no commit", "from a checkout", "BUGBAIT_COMMIT=SHA")

    def test_an_inherited_git_dir_does_not_answer_for_the_callers_checkout(self):
        heads = {}
        for name in ("mine", "other"):
            top = os.path.join(self.tmp.name, name)
            subprocess.run(["git", "init", "-q", top], check=True)
            subprocess.run(GIT + ["-C", top, "commit", "-q", "--allow-empty", "-m", name], check=True)
            heads[name] = subprocess.run(["git", "-C", top, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        m = load_module()
        with unittest.mock.patch.object(m, "HERE", os.path.join(self.tmp.name, "mine", "bin")), \
                unittest.mock.patch.dict(os.environ, {"GIT_DIR": os.path.join(self.tmp.name, "other", ".git")}):
            self.assertEqual(m.own_commit(), heads["mine"])

    def test_an_answer_that_is_no_commit_is_not_echoed(self):
        j, _ = self.where_on_a_box("surprise\n")
        self.assert_box_used_and_says(j, "not known")
        self.assertNotIn("surprise", j["boxVersion"])

    def test_a_question_that_fails_says_why_and_the_box_is_still_used(self):
        j, _ = self.where_on_a_box("", rc=255, err="Permission denied")
        self.assert_box_used_and_says(j, "not known", "Permission denied")

    def test_a_caller_that_cannot_tell_its_own_commit_asks_nothing(self):
        j, _ = self.where_on_a_box(self.OTHER + "\n", folder="installed")
        self.assertEqual(j, {"runsOn": "mutbox", "why": "", "box": "box-a"})
        self.assertFalse(os.path.exists(self.asked))


class BoxCommitNote(unittest.TestCase):
    """mutbox's commit_note(): a box that cannot be asked in time, or at all, is said so and never raises."""

    def setUp(self):
        loader = importlib.machinery.SourceFileLoader("mutbox_note", os.path.join(HERE, "bin", "mutbox"))
        self.m = importlib.util.module_from_spec(importlib.util.spec_from_loader("mutbox_note", loader))
        loader.exec_module(self.m)

    def note(self, script, **kw):
        """The note for a transport that runs the shell SCRIPT when it is asked."""
        return self.m.commit_note(["sh", "-c", script, "worker"], "1" * 40, **kw)

    def test_a_transport_that_cannot_be_started_is_said_so(self):
        note = self.m.commit_note(["/nonexistent/ssh", "worker"], "1" * 40)
        self.assertIn("not known: /nonexistent/ssh cannot be started", note)

    def test_a_box_that_does_not_answer_in_time_is_said_so(self):
        self.assertIn("not known: no answer within 0.2 s", self.note("exec sleep 30", limit=0.2))

    def test_a_box_that_floods_is_said_so(self):
        self.assertEqual(self.note("head -c 5000 /dev/zero"), "its bugbait commit is not known: its answer is not a commit")

    def test_a_box_has_ten_seconds_to_answer(self):
        with unittest.mock.patch.object(self.m, "ask", return_value=(0, b"1" * 40, b"")) as ask:
            self.m.commit_note(["ssh", "--", "box-a", "worker"], "1" * 40)
        self.assertEqual(ask.call_args.args[1], 10)


class FileRunsItsTests(unittest.TestCase):
    def test_the_main_guard_is_the_last_statement_so_a_direct_run_reaches_every_class(self):
        # `python3 tests/test_mutate_job.py` stops inside unittest.main(): a class defined after it never runs
        import ast
        with open(os.path.abspath(__file__)) as fh:
            tree = ast.parse(fh.read())
        guards = [i for i, n in enumerate(tree.body) if isinstance(n, ast.If) and "__main__" in ast.dump(n.test)]
        self.assertEqual(guards, [len(tree.body) - 1])


class JobCap(Base):
    """The mutate phase has a whole-job cap: past it mutate is told to stop (it restores the file), then killed, the heavy lock is
    freed and the job fails as infra with nothing tested. A mutation killed by the cap is never a caught one."""

    def fake_mutate(self, body):
        path = os.path.join(self.tmp.name, "fake-mutate")
        with open(path, "w") as fh:
            fh.write('#!/bin/sh\n[ "$1" = "--check" ] && exit 0\n' + body)
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTATE"] = path

    def capped(self, *extra, entries=1, cap="0.4"):
        self.env.setdefault("MUTATE_JOB_KILL_GRACE", "0.3")
        b = self.batch([self.mut(f"m{i}", "alpha", "ALPHA") for i in range(1, entries + 1)])
        return self.job("gate", b, "--timeout", "20", *(["--job-cap", cap] if cap else []), "--max-wait", "40", *extra, timeout=50)

    def detached(self, *extra, cap="30"):
        """Start a job and leave it running; its job id."""
        self.env.setdefault("MUTATE_JOB_KILL_GRACE", "0.3")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        return self.last_json(self.job("gate", b, "--timeout", "20", "--job-cap", cap, "--max-wait", "0.1", *GREP_ALPHA, *extra))["job"]

    def until_file(self, name, limit=20):
        path = os.path.join(self.tmp.name, name)
        end = time.monotonic() + limit
        while time.monotonic() < end:
            text = read_file(path) if os.path.exists(path) else ""
            if text.strip():
                return text.strip()
            time.sleep(0.05)
        self.fail(f"{name} never appeared")

    def assert_dead(self, pid, what, limit=5):
        mod = load_module()
        end = time.monotonic() + limit
        while mod.alive(int(pid)) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(mod.alive(int(pid)), f"{what} (pid {pid}) is still running")

    def in_process(self, body, entries=3, **spec_extra):
        """run_job in this process, with a fake mutate; (module, result dict, heavy-lock probes taken while result.json was written)."""
        self.fake_mutate(body)
        mod = load_module()
        mod.MUTATE, mod.MUTBOX = self.env["MUTATE_JOB_MUTATE"], "off"
        job_dir = os.path.join(self.jobs, "j-inproc")
        os.makedirs(job_dir)
        batch = self.batch([self.mut(f"m{i}", "alpha", "ALPHA") for i in range(1, entries + 1)])
        spec = {"id": "j-inproc", "batch": batch, "dir": self.repo, "cmd": ["true"], "shards": 1, "timeout": 20, "job_cap": None, "out": None,
                "entries": [self.mut(f"m{i}", "alpha", "ALPHA") for i in range(1, entries + 1)], "started": time.time(), **spec_extra}
        with open(os.path.join(job_dir, "job.json"), "w") as fh:
            json.dump(spec, fh)
        lock, probes, write = self.env["HEAVY_LOCK"], [], mod.write_atomic

        def probe(path, text):
            if path.endswith("result.json"):
                probes.append(subprocess.run(["flock", "-n", lock, "true"]).returncode)
            return write(path, text)
        old = signal.getsignal(signal.SIGTERM)
        try:
            with unittest.mock.patch.dict(os.environ, {"HEAVY_LOCK": lock, "MUTATE_JOB_KILL_GRACE": "0.3", "MUTATE_JOB_WATCH": "1000"}), \
                    unittest.mock.patch.object(mod, "write_atomic", probe):
                mod.run_job(job_dir)
        finally:
            signal.signal(signal.SIGTERM, old)
        return mod, json.loads(read_file(os.path.join(job_dir, "result.json"))), probes

    def timed_out(self, on, limit, ran=0, total=1):
        """The exact problem text of a job stopped by its cap."""
        return (f"job timed out (infra, nothing tested): the {on} run was still going after {limit} s and was stopped "
                f"({ran} of {total} ran; MUTATE_JOB_CAP or --job-cap sets the limit)")

    def assert_lock_free(self):
        self.assertEqual(subprocess.run(["flock", "-n", self.env["HEAVY_LOCK"], "true"]).returncode, 0, "the heavy lock is still held")

    def test_a_run_that_finished_when_the_cap_fires_keeps_its_verdict(self):
        mod = load_module()
        proc = unittest.mock.MagicMock()
        proc.wait.side_effect = subprocess.TimeoutExpired("x", 1)
        proc.poll.return_value = proc.returncode = 0      # it exited between the last wait and the cap check
        with unittest.mock.patch.object(mod.subprocess, "Popen", return_value=proc):
            rc, timed_out = mod.run_with_cap(["x"], "/", {}, "/dev/null", "/dev/null", 0, (), 30)
        self.assertEqual((rc, timed_out), (0, False))
        proc.terminate.assert_not_called()

    def test_the_default_cap_is_one_and_a_half_worst_cases_plus_300_s(self):
        mod = load_module()
        self.assertEqual(mod.default_job_cap(33, 40), 2280)
        self.assertEqual(mod.default_job_cap(1, 15), 323)

    def test_the_default_cap_is_not_divided_by_the_requested_shards(self):
        """mutate lowers --shards to the idle cores at run time, so the cap assumes one effective shard."""
        mod = load_module()
        self.assertEqual(mod.job_cap_of({"job_cap": None, "entries": [1] * 33, "shards": 8}, 40), 2280)

    def test_the_job_cap_is_one_helper_for_the_run_and_the_message(self):
        """The enforced limit and the reported one come from one place."""
        mod = load_module()
        self.assertEqual(mod.job_cap_of({"job_cap": None, "entries": [1, 2, 3], "shards": 2}, 20), mod.default_job_cap(3, 20))
        self.assertEqual(mod.job_cap_of({"job_cap": 7.5, "entries": [1, 2, 3], "shards": 2}, 20), 7.5)

    def test_a_bad_cap_variable_is_a_usage_error_even_when_the_flag_is_given(self):
        """The flag used to swallow a malformed MUTATE_JOB_CAP silently."""
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.env["MUTATE_JOB_CAP"] = "soon"
        r = self.job("gate", b, "--job-cap", "5", *GREP_ALPHA)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("MUTATE_JOB_CAP", r.stderr)

    def test_a_cap_variable_that_is_not_a_positive_number_is_a_usage_error(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        for bad in ("0", "-1", "soon"):
            with self.subTest(bad):
                self.env["MUTATE_JOB_CAP"] = bad
                r = self.job("gate", b, *GREP_ALPHA)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("MUTATE_JOB_CAP", r.stderr)

    # ── review round 1 ──

    GRANDCHILD = "sleep 300 &\necho $! > {pidfile}\nwait\n"

    def test_the_grace_time_is_30_s_unless_the_variable_says_otherwise(self):
        mod = load_module()
        for value, want in ((None, 30.0), ("", 30.0), ("garbage", 30.0), ("2.5", 2.5)):
            with self.subTest(value), unittest.mock.patch.dict(os.environ):
                os.environ.pop("MUTATE_JOB_KILL_GRACE", None)
                if value is not None:
                    os.environ["MUTATE_JOB_KILL_GRACE"] = value
                self.assertEqual(mod.kill_grace(), want)

    def test_a_run_that_ends_inside_the_cap_keeps_its_real_verdict_end_to_end(self):
        """The fake exits 0.3 s into a 1 s cap with its own summary; the job reports that, not a timeout."""
        self.fake_mutate('sleep 0.3\necho "1/1 CAUGHT [m1 x] code.txt: alpha -> ALPHA (exit 1)"\necho "1 caught, 0 survived, 0 not run"\nexit 0\n')
        r = self.capped(*GREP_ALPHA, cap="1")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["problem"], j["total"], j["caught"]), (0, "", 1, 1), r.stdout + r.stderr)

    def test_a_capped_job_names_the_flaky_lines_it_saw_with_the_not_run_ones(self):
        self.fake_mutate('echo "1/2 FLAKY [m1 x] code.txt: alpha -> ALPHA (exit 1; the unchanged tree also failed on a rerun (exit 1))"\nexec sleep 300\n')
        j = self.last_json(self.capped(*GREP_ALPHA, cap="1"))
        self.assertIn("job timed out", j["problem"])
        self.assertEqual(len(j["notRunLines"]), 1, j)
        self.assertIn("FLAKY [m1 x]", j["notRunLines"][0])

    def test_a_capped_job_counts_only_the_lines_that_are_a_verdict(self):
        self.fake_mutate('echo "1/4 SURVIVED [m1 x] code.txt: alpha -> ALPHA"\necho "2/4 UNRESOLVED [m1 x] code.txt: alpha -> ALPHA (exit 124)"\n'
                         'echo "3/4 NOT-RUN [m1 x] code.txt: alpha -> ALPHA (OLD missing)"\nexec sleep 300\n')
        j = self.last_json(self.capped(*GREP_ALPHA, cap="1"))
        self.assertIn("job timed out", j["problem"])
        self.assertEqual(j["judged"], 1, j)

    def test_a_capped_job_that_left_a_file_changed_is_exit_3_and_one_that_did_not_is_exit_2(self):
        real = os.path.join(self.repo, "code.txt")
        for body, want in (("exec sleep 300\n", 2), (f"echo drift >> {real}\nexec sleep 300\n", 3)):
            with self.subTest(want=want):
                self.write("code.txt", "alpha\nbeta\n")
                self.fake_mutate(body)
                r = self.capped(*GREP_ALPHA, cap="1")
                self.assertEqual((r.returncode, self.last_json(r)["exit"]), (want, want), r.stdout + r.stderr)

    def test_a_line_no_test_covered_is_a_verdict_of_a_capped_job(self):
        self.fake_mutate('echo "1/2 NO-COVERAGE [m1 x] code.txt: alpha -> ALPHA"\nexec sleep 300\n')
        j = self.last_json(self.capped(*GREP_ALPHA, cap="1"))
        self.assertEqual(j["judged"], 1, j)

    def test_the_default_cap_reaches_the_run_from_the_entries_the_shards_and_the_timeout(self):
        """Nothing else passes len(entries), timeout_s and shards to the default cap."""
        seen = []
        mod = load_module()
        real = mod.run_with_cap
        self.fake_mutate("exit 0\n")
        mod.run_with_cap = lambda argv, cwd, env, out_path, err_path, cap, *a, **k: (seen.append(cap), real(argv, cwd, env, out_path, err_path, cap, *a, **k))[1]
        # run_job reads these from the module it lives in, so the in-process helper is bypassed here
        job_dir = os.path.join(self.jobs, "j-cap")
        os.makedirs(job_dir)
        entries = [self.mut(f"m{i}", "alpha", "ALPHA") for i in range(1, 4)]
        with open(os.path.join(job_dir, "job.json"), "w") as fh:
            json.dump({"id": "j-cap", "batch": self.batch(entries), "dir": self.repo, "cmd": ["true"], "shards": 2, "timeout": 20,
                       "job_cap": None, "out": None, "entries": entries, "started": time.time()}, fh)
        mod.MUTATE, mod.MUTBOX = self.env["MUTATE_JOB_MUTATE"], "off"
        old = signal.getsignal(signal.SIGTERM)
        try:
            with unittest.mock.patch.dict(os.environ, {"HEAVY_LOCK": self.env["HEAVY_LOCK"], "MUTATE_JOB_WATCH": "1000"}):
                mod.run_job(job_dir)
        finally:
            signal.signal(signal.SIGTERM, old)
        self.assertEqual(len(seen), 1)
        self.assertAlmostEqual(seen[0], mod.default_job_cap(3, 20), delta=5)      # what is left of the phase's one deadline
        self.assertEqual(mod.default_job_cap(3, 20), 390)

    def queued_fallback(self, hold):
        """A fake mutbox that exits 2 with no summary while another job takes the heavy lock for HOLD seconds."""
        lock = self.env["HEAVY_LOCK"]
        OnTheMutationBox.fake_mutbox(self, f'(flock {lock} sleep {hold}) >/dev/null 2>&1 &\n'
                                           f'i=0; while flock -n {lock} true && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done\n'
                                           'echo "mutbox: could not reach the box" >&2\nexit 2\n')

    def test_cleanup_does_not_kill_a_live_group_whose_leader_is_not_the_recorded_process(self):
        """a stale mutate.pid whose pid is now an unrelated live session leader (wrong start time) is left alone, KILL included."""
        mod = load_module()
        pidfile = os.path.join(self.tmp.name, "stale.pid")
        victim = subprocess.Popen(["sleep", "300"], start_new_session=True)
        try:
            with open(pidfile, "w") as fh:
                fh.write(f"{victim.pid} {mod.proc_start(victim.pid)}x")
            mod.stop_pidfile_group(pidfile, 0.3)
            time.sleep(0.3)
            self.assertIsNone(victim.poll(), "an unrelated group was killed")
        finally:
            victim.kill()
            victim.wait()

    def test_cleanup_of_a_reused_pid_returns_at_once_instead_of_waiting_out_the_grace(self):
        """a stale pid file naming an unrelated live group is declined before the wait, not after it."""
        mod = load_module()
        pidfile = os.path.join(self.tmp.name, "stale.pid")
        victim = subprocess.Popen(["sleep", "300"], start_new_session=True)
        try:
            with open(pidfile, "w") as fh:
                fh.write(f"{victim.pid} {mod.proc_start(victim.pid)}x")
            t0 = time.monotonic()
            mod.stop_pidfile_group(pidfile, 5)
            self.assertLess(time.monotonic() - t0, 1, "the cleanup waited out the grace for a group it never signalled")
            self.assertIsNone(victim.poll(), "an unrelated group was killed")
        finally:
            victim.kill()
            victim.wait()

    def test_a_group_that_lost_its_leader_gets_term_before_kill(self):
        """a member that honours TERM ends during the grace; it is not left to the KILL at the grace's end."""
        mod = load_module()
        pidfile = os.path.join(self.tmp.name, "orphan.pid")
        marker = os.path.join(self.tmp.name, "term.seen")
        ready = os.path.join(self.tmp.name, "trap.ready")
        # The member is one process (no fork-then-exec window that loses the TERM): handler first, then the ready file.
        member = ("import signal, sys, time\n"
                  "def term(*_):\n"
                  f"    open({marker!r}, 'w').write('term')\n"
                  "    sys.exit(0)\n"
                  "signal.signal(signal.SIGTERM, term)\n"
                  f"open({ready!r}, 'w').close()\n"
                  "time.sleep(300)\n")
        leader = subprocess.Popen(["sh", "-c", '"$0" -c "$1" & exit 0', sys.executable, member], start_new_session=True)
        leader.wait()
        try:
            deadline = time.monotonic() + 10            # a TERM sent before the handler is set kills the member outright
            while not os.path.exists(ready) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(os.path.exists(ready), "the member never set its TERM handler")
            with open(pidfile, "w") as fh:
                fh.write(f"{leader.pid} 0")             # the leader is gone: its start time cannot be read any more
            t0 = time.monotonic()
            mod.stop_pidfile_group(pidfile, 5)
            self.assertLess(time.monotonic() - t0, 2, "the member got no TERM and waited for the KILL")
            self.assertTrue(os.path.exists(marker), "the member never saw a TERM")
        finally:
            try:
                os.killpg(leader.pid, signal.SIGKILL)
            except OSError:
                pass

    def test_the_cap_frees_the_heavy_lock_before_the_result_is_written(self):
        """Free once the process ends proves nothing (the kernel drops it); free while the job still runs does."""
        _, res, probes = self.in_process("exec sleep 300\n", job_cap=0.4)
        self.assertIn("job timed out", res["problem"])
        self.assertEqual(probes, [0], "the heavy lock was still held when the capped job wrote its result")

    def test_an_explicit_cap_flag_wins_over_the_cap_variable(self):
        self.fake_mutate("exec sleep 300\n")
        self.env["MUTATE_JOB_CAP"] = "500"
        j = self.last_json(self.capped(*GREP_ALPHA, cap="0.3"))
        self.assertEqual(j["problem"], self.timed_out("local mutate", "0.3"))


class WorktreeState(unittest.TestCase):
    """What counts as a worktree that is gone."""

    def setUp(self):
        self.m = load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "wt")
        os.mkdir(self.dir)

    def test_a_present_tree_with_its_recorded_identity_is_ok(self):
        self.assertEqual(self.m.worktree_state(self.dir, self.m.worktree_id(self.dir)), "ok")

    def test_a_removed_tree_is_gone(self):
        ident = self.m.worktree_id(self.dir)
        os.rmdir(self.dir)
        self.assertEqual(self.m.worktree_state(self.dir, ident), "gone")

    def test_a_path_that_became_a_file_is_gone(self):
        ident = self.m.worktree_id(self.dir)
        os.rmdir(self.dir)
        open(self.dir, "w").close()
        self.assertEqual(self.m.worktree_state(self.dir, ident), "gone")

    def test_a_path_below_a_file_is_gone(self):
        ident = self.m.worktree_id(self.dir)
        os.rmdir(self.dir)
        open(self.dir, "w").close()
        self.assertEqual(self.m.worktree_state(os.path.join(self.dir, "sub"), ident), "gone")      # ENOTDIR, not ENOENT

    def test_a_different_device_or_inode_at_the_same_path_is_replaced(self):
        dev, ino = self.m.worktree_id(self.dir)
        self.assertEqual(self.m.worktree_state(self.dir, [dev, ino + 1]), "replaced")
        self.assertEqual(self.m.worktree_state(self.dir, [dev + 1, ino]), "replaced")

    def test_a_job_with_no_recorded_identity_is_judged_by_the_path_alone(self):
        self.assertEqual(self.m.worktree_state(self.dir, None), "ok")
        os.rmdir(self.dir)
        self.assertEqual(self.m.worktree_state(self.dir, None), "gone")

    def test_a_stat_error_that_is_not_a_missing_path_is_unknown_not_gone(self):
        for code in (errno.EIO, errno.ESTALE, errno.EACCES):
            with unittest.mock.patch.object(self.m.os, "stat", side_effect=OSError(code, "x")):
                self.assertEqual(self.m.worktree_state(self.dir, [1, 2]), "unknown", code)

    def test_two_misses_in_a_row_end_the_wait_and_one_miss_does_not(self):
        seen, naps = iter(["gone", "ok", "gone", "gone"]), []
        why = self.m.wait_until_gone(self.dir, None, 5, naps.append, lambda *_: next(seen))
        self.assertEqual((why, len(naps)), ("gone", 3))      # the first miss was forgiven: the tree was back on the second look

    def test_the_watch_and_sweep_intervals_come_from_the_environment(self):
        with unittest.mock.patch.dict(os.environ, {"MUTATE_JOB_WATCH": "0.25", "MUTATE_JOB_REAP_MIN_AGE": "7"}):
            self.assertEqual((self.m.watch_seconds(), self.m.reap_min_age()), (0.25, 7.0))
        with unittest.mock.patch.dict(os.environ, {"MUTATE_JOB_WATCH": "soon", "MUTATE_JOB_REAP_MIN_AGE": "soon"}):
            self.assertEqual((self.m.watch_seconds(), self.m.reap_min_age()), (5.0, 30.0))
        env = {k: v for k, v in os.environ.items() if k not in ("MUTATE_JOB_WATCH", "MUTATE_JOB_REAP_MIN_AGE")}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual((self.m.watch_seconds(), self.m.reap_min_age()), (5.0, 30.0))

    def test_an_unknown_look_breaks_a_streak(self):
        seen, naps = iter(["gone", "unknown", "gone", "replaced"]), []
        why = self.m.wait_until_gone(self.dir, None, 5, naps.append, lambda *_: next(seen))
        self.assertEqual((why, len(naps)), ("replaced", 3))
        self.assertEqual(naps, [5, 5, 5])


class WorktreeGone(Base):
    """a job whose worktree was removed stops itself and frees the heavy lock; `reap` stops one that has not."""

    def setUp(self):
        super().setUp()
        self.env["MUTATE_JOB_WATCH"] = "0.1"
        self.second = os.path.join(self.tmp.name, "repo2")
        shutil.copytree(self.repo, self.second)
        self.b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        self.started = []

    def tearDown(self):
        for j in self.started:      # a failed assert must not leave a runner and its 30 s sleep holding the lock for the next test
            self.job("cancel", j)
        super().tearDown()

    def start(self, directory, cmd="sleep 30; grep -q alpha code.txt"):
        j = self.last_json(self.job("gate", self.b, "--dir", directory, "--max-wait", "0.1", "--cmd", cmd))["job"]
        self.started.append(j)
        return j

    def phase_is(self, job, want):
        deadline = time.monotonic() + 30
        while self.last_json(self.job("status", job)).get("phase") != want:
            self.assertLess(time.monotonic(), deadline, f"{job} never reached {want}")
            time.sleep(0.05)

    def remove_second(self):
        """the runner's own `git status` can write into .git while the tree is being removed (rmtree: 'Directory not empty'): remove again."""
        for _ in range(50):
            try:
                shutil.rmtree(self.second)
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.02)
        shutil.rmtree(self.second)

    def lock_is_free(self):
        with open(self.env["HEAVY_LOCK"], "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                return False

    def test_a_worktree_removed_after_the_check_passed_still_ends_as_reaped_not_as_a_dead_job(self):
        """the tree can vanish between the batch check and the runner's next look at it; the watcher has not noticed yet (it needs two looks)."""
        self.env["MUTATE_JOB_WATCH"] = "1000"
        path = os.path.join(self.tmp.name, "fake-mutate")
        with open(path, "w") as fh:
            fh.write(f'#!/bin/sh\nrm -rf "{self.second}"\nexit 0\n')
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTATE"] = path
        r = self.job("gate", self.b, "--dir", self.second, "--max-wait", "30", "--cmd", "true")
        res = self.last_json(r)
        self.assertEqual((r.returncode, res["problem"], res["restored"]), (130, "reaped: worktree gone", True), r.stdout + r.stderr)

    def test_a_check_that_failed_on_a_half_removed_worktree_ends_as_reaped_not_as_a_bad_batch(self):
        """the check can run while the tree is being removed: the directory is still there, its files are not."""
        self.env["MUTATE_JOB_WATCH"] = "0.3"
        path = os.path.join(self.tmp.name, "fake-mutate")
        with open(path, "w") as fh:
            fh.write(f'#!/bin/sh\nrm "{self.second}/code.txt"\n(sleep 0.1; rm -rf "{self.second}") >/dev/null 2>&1 &\n'
                     'echo "1/1 BAD [m1 m1] code.txt: No such file or directory"\nexit 2\n')
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTATE"] = path
        r = self.job("gate", self.b, "--dir", self.second, "--max-wait", "30", "--cmd", "true")
        res = self.last_json(r)
        self.assertEqual((r.returncode, res["problem"]), (130, "reaped: worktree gone"), r.stdout + r.stderr)

    def fake_check(self, body):
        path = os.path.join(self.tmp.name, "fake-mutate")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTATE"] = path

    def test_a_job_with_no_spec_is_not_reported_as_reaped(self):
        m = load_module()
        for text in (None, ""):
            d = os.path.join(self.tmp.name, f"nospec{bool(text is None)}")
            os.mkdir(d)
            if text is not None:
                with open(os.path.join(d, "job.json"), "w") as fh:
                    fh.write(text)
            with self.assertRaises(KeyError):
                m.run_job(d)
            self.assertFalse(os.path.exists(os.path.join(d, "result.json")))

    def test_a_crash_after_the_result_was_written_keeps_that_result(self):
        m = load_module()
        d = os.path.join(self.tmp.name, "wrote")
        os.mkdir(d)
        gone = os.path.join(self.tmp.name, "nowhere")
        with open(os.path.join(d, "job.json"), "w") as fh:
            json.dump({"dir": gone, "wt": None}, fh)

        def crash(job_dir):
            with open(os.path.join(job_dir, "result.json"), "w") as fh:
                fh.write('{"exit": 2, "problem": "real"}')
            raise RuntimeError("late crash")
        with unittest.mock.patch.object(m, "run_job_steps", crash):
            with self.assertRaises(RuntimeError):
                m.run_job(d)
        with open(os.path.join(d, "result.json")) as fh:
            self.assertEqual(json.load(fh), {"exit": 2, "problem": "real"})

    def test_a_bad_batch_on_a_present_tree_is_reported_at_once(self):
        self.env["MUTATE_JOB_WATCH"] = "1.5"        # a retry of the look would add this much (capped at 2 s) to the job's wall time
        self.fake_check('echo "1/1 BAD [m1 m1] code.txt: old text not found"\nexit 2\n')
        r = self.job("gate", self.b, "--dir", self.second, "--max-wait", "30", "--cmd", "true")
        res = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertTrue(res["problem"].startswith("check:"), res["problem"])
        self.assertLess(res["wallS"], 1.4)

    def test_a_negative_watch_interval_does_not_break_a_failed_check(self):
        self.env["MUTATE_JOB_WATCH"] = "-1"
        self.fake_check('echo "1/1 BAD [m1 m1] code.txt: No such file or directory"\nexit 2\n')
        r = self.job("gate", self.b, "--dir", self.second, "--max-wait", "30", "--cmd", "true")
        res = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertTrue(res["problem"].startswith("check:"), res["problem"])

    def test_gate_records_the_worktrees_device_and_inode(self):
        job = self.start(self.second)
        with open(os.path.join(self.jobs, job, "job.json")) as fh:
            spec = json.load(fh)
        st = os.stat(self.second)
        self.assertEqual(spec["wt"], [st.st_dev, st.st_ino])

    def test_the_runner_is_its_own_session_leader_so_a_dead_launcher_does_not_take_it_down(self):
        job = self.start(self.second)
        with open(os.path.join(self.jobs, job, "pid")) as fh:
            pid = int(fh.read())
        self.assertEqual(os.getsid(pid), pid)           # setsid: a session restart signals the launcher's group, not this one
        self.assertNotEqual(os.getsid(pid), os.getsid(0))
        self.assertEqual(os.getpgid(pid), pid)          # the leader stop_self's killpg relies on
        with open(os.path.join(self.jobs, job, "pidstart")) as fh:
            self.assertEqual(fh.read(), load_module().proc_start(pid))      # a real gate records the runner's start time, which cancel and reap check

    def test_an_unknown_look_leaves_one_line_in_the_jobs_err_file_and_only_one(self):
        d = os.path.join(self.tmp.name, "jobdir")
        os.mkdir(d)
        look = load_module().noting_state(d)
        with unittest.mock.patch.object(os, "stat", side_effect=OSError(errno.EIO, "x")):
            self.assertEqual((look(self.repo, [1, 2]), look(self.repo, [1, 2])), ("unknown", "unknown"))
        with open(os.path.join(d, "err")) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines, [f"mutate-job: could not tell whether {self.repo} is still there (a stat error that is not a missing path); carrying on"])

    def test_a_gone_or_ok_look_leaves_no_line_and_an_existing_err_line_is_kept(self):
        d = os.path.join(self.tmp.name, "jobdir2")
        os.mkdir(d)
        with open(os.path.join(d, "err"), "w") as fh:
            fh.write("earlier line\n")
        m = load_module()
        look = m.noting_state(d)
        ident = [os.stat(self.repo).st_dev, os.stat(self.repo).st_ino]
        self.assertEqual((look(self.repo, ident), look(os.path.join(self.tmp.name, "nope"), ident), look(self.repo, [0, 0])), ("ok", "gone", "replaced"))
        with open(os.path.join(d, "err")) as fh:
            self.assertEqual(fh.read(), "earlier line\n")      # only an unknown look writes
        with unittest.mock.patch.object(os, "stat", side_effect=OSError(errno.EIO, "x")):
            look(self.repo, ident)
        with open(os.path.join(d, "err")) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], "earlier line")      # appended, not truncated
        self.assertEqual(len(lines), 2)

    def test_an_unwritable_err_file_does_not_stop_the_look(self):
        look = load_module().noting_state(os.path.join(self.tmp.name, "no-such-job-dir"))
        with unittest.mock.patch.object(os, "stat", side_effect=OSError(errno.EIO, "x")):
            self.assertEqual(look(self.repo, [1, 2]), "unknown")

    def test_a_buried_job_says_whether_its_worktree_was_gone_replaced_or_still_there(self):
        m = load_module()
        present = os.path.join(self.tmp.name, "present")
        os.mkdir(present)
        ident = [os.stat(present).st_dev, os.stat(present).st_ino]
        cases = {
            "ok": (present, ident, "job died: its process is gone"),
            "gone": (os.path.join(self.tmp.name, "nowhere"), ident, "job died: worktree gone, and its process is gone"),
            "replaced": (present, [0, 0], "job died: worktree gone, and its process is gone"),
        }
        for n, (path, wt, want) in cases.items():
            name = f"j-20200101-000000-{n}"
            d = self.hand_job(name, path, started=time.time() - 3600)
            with open(os.path.join(d, "job.json")) as fh:
                spec = json.load(fh)
            spec["wt"] = wt
            with open(os.path.join(d, "job.json"), "w") as fh:
                json.dump(spec, fh)
            m.bury_dead_job(d, self.dead_pid())
            with open(os.path.join(d, "result.json")) as fh:
                self.assertTrue(json.load(fh)["problem"].startswith(want), n)

    def test_a_buried_job_judges_its_files_by_what_they_hold_and_a_gone_tree_has_none_left_changed(self):
        m = load_module()
        ident = [os.stat(self.repo).st_dev, os.stat(self.repo).st_ino]
        before = m.file_state(self.repo, ["code.txt"])
        cases = {"committed": (self.repo, ident, True), "older-before-file": (self.repo, ident, False),
                 "changed": (self.repo, ident, False), "gone": (os.path.join(self.tmp.name, "nowhere"), ident, True)}
        for n, (path, wt, want) in cases.items():
            with self.subTest(case=n):
                if n == "changed":
                    self.write("code.txt", "ALPHA\nbeta\n")
                d = self.hand_job(f"j-20200101-000000-{n}", path, wt=wt)
                with open(os.path.join(d, "before"), "w") as fh:
                    fh.write(" M code.txt\n" if n == "older-before-file" else before)
                m.bury_dead_job(d, self.dead_pid())
                with open(os.path.join(d, "result.json")) as fh:
                    self.assertIs(json.load(fh)["restored"], want)

    def test_reap_skips_a_job_younger_than_the_minimum_age(self):
        self.env["MUTATE_JOB_WATCH"] = "1000"
        job = self.start(self.second)
        self.phase_is(job, "baseline")
        shutil.rmtree(self.second)
        r = self.job("reap")
        self.assertNotIn(job, r.stdout)                    # default 30 s: it may still be starting
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        self.assertIn(job, self.job("reap").stdout)         # the same job is swept once the minimum age allows it: the skip above was the age, not silence

    def test_worktree_id_is_none_when_the_path_cannot_be_read_and_the_device_and_inode_when_it_can(self):
        m = load_module()
        self.assertIsNone(m.worktree_id(os.path.join(self.tmp.name, "nowhere")))
        st = os.stat(self.repo)
        self.assertEqual(m.worktree_id(self.repo), [st.st_dev, st.st_ino])

    def test_reap_leaves_the_result_of_a_finished_job_alone_even_when_its_worktree_is_gone(self):
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        d = self.fake_gone_job("j-20200101-000000-7", str(self.dead_pid()))
        good = json.dumps({"exit": 0, "caught": 3, "total": 3, "problem": ""})
        with open(os.path.join(d, "result.json"), "w") as fh:
            fh.write(good)
        r = self.job("reap")
        self.assertNotIn("j-20200101-000000-7", r.stdout)
        with open(os.path.join(d, "result.json")) as fh:
            self.assertEqual(fh.read(), good)               # a real pass is never overwritten with "job died"

    def hand_job(self, name, directory, **extra):
        """A job directory written by hand, for running `_run` on it directly."""
        d = os.path.join(self.jobs, name)
        os.makedirs(d)
        spec = {"id": name, "batch": self.b, "dir": directory, "cmd": ["sh", "-c", "grep -q alpha code.txt"], "shards": 1, "timeout": 60,
                "out": None, "entries": [self.mut("m1", "alpha", "ALPHA")], "started": time.time(), "wt": None, **extra}
        with open(os.path.join(d, "job.json"), "w") as fh:
            json.dump(spec, fh)
        return d

    def test_a_reaped_file_with_no_signal_does_not_make_a_finished_job_reaped(self):
        d = self.hand_job("j-hand-1", self.second)
        with open(os.path.join(d, "reaped"), "w") as fh:
            fh.write("gone")
        r = self.job("_run", d)
        res = json.loads(read_file(os.path.join(d, "result.json")))
        self.assertEqual((r.returncode, res["exit"], res["problem"]), (0, 0, ""), r.stdout + r.stderr)

    def test_a_worktree_that_is_gone_before_the_check_runs_is_reaped_not_a_crash(self):
        d = self.hand_job("j-hand-2", os.path.join(self.tmp.name, "never-there"))
        r = self.job("_run", d)
        res = json.loads(read_file(os.path.join(d, "result.json")))
        self.assertEqual((r.returncode, res["exit"], res["problem"]), (130, 130, "reaped: worktree gone"), r.stdout + r.stderr)

    def test_a_check_that_cannot_start_in_a_present_worktree_is_not_called_reaped(self):
        d = self.hand_job("j-hand-3", self.second)
        self.env["MUTATE_JOB_MUTATE"] = os.path.join(self.tmp.name, "no-such-mutate")
        r = self.job("_run", d)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("FileNotFoundError", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(d, "result.json")))

    def dead_pid(self):
        p = subprocess.Popen(["true"])
        p.wait()
        return p.pid

    def fake_gone_job(self, name, pid_text):
        d = self.hand_job(name, os.path.join(self.tmp.name, "gone"), started=time.time() - 3600)
        with open(os.path.join(d, "pid"), "w") as fh:
            fh.write(pid_text)
        return d

    def test_reap_ignores_a_garbage_or_empty_pid_file_and_goes_on_to_the_next_job(self):
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        self.fake_gone_job("j-20200101-000000-1", "xx")
        self.fake_gone_job("j-20200101-000000-2", "")
        self.fake_gone_job("j-20200101-000000-4", str(self.dead_pid()))
        r = self.job("reap")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("j-20200101-000000-1", r.stdout)
        self.assertNotIn("j-20200101-000000-2", r.stdout)
        self.assertIn("j-20200101-000000-4: its process was already dead", r.stdout)       # the sweep went on past the bad ones

    def test_a_runner_that_ends_between_the_look_and_the_signal_is_buried_not_a_traceback(self):
        d = self.fake_gone_job("j-20200101-000000-9", "12345")
        m = load_module()
        out = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {"MUTATE_JOB_DIR": self.jobs, "MUTATE_JOB_REAP_MIN_AGE": "0", "HEAVY_LOCK": "off"}), \
                unittest.mock.patch.object(m, "alive", return_value=True), unittest.mock.patch.object(m, "runner_is_ours", return_value=True), \
                unittest.mock.patch.object(m.os, "killpg", side_effect=ProcessLookupError()), contextlib.redirect_stdout(out):
            self.assertEqual(m.cmd_reap([]), 0)
        self.assertIn("j-20200101-000000-9: its process was already dead; result written", out.getvalue())
        self.assertNotIn("reaped j-20200101-000000-9", out.getvalue())      # a job that died is not also reported as reaped
        self.assertTrue(os.path.exists(os.path.join(d, "result.json")))

    def test_reap_goes_through_the_jobs_in_name_order(self):
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        for n in ("b", "a", "c"):
            self.fake_gone_job(f"j-20200101-000000-{n}", str(self.dead_pid()))
        m = load_module()
        real = os.listdir
        out = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {"MUTATE_JOB_DIR": self.jobs, "MUTATE_JOB_REAP_MIN_AGE": "0", "HEAVY_LOCK": "off"}), \
                unittest.mock.patch.object(m.os, "listdir", side_effect=lambda p: sorted(real(p), reverse=True)), contextlib.redirect_stdout(out):
            m.cmd_reap([])      # listdir hands the names back in reverse: only a sort puts them in name order
        lines = [ln.split(":")[0] for ln in out.getvalue().splitlines() if "already dead" in ln]
        self.assertEqual(lines, [f"j-20200101-000000-{n}" for n in ("a", "b", "c")])

    def test_reap_looks_only_at_j_directories_and_takes_no_arguments(self):
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        self.fake_gone_job("x-20200101-000000-1", str(self.dead_pid()))      # not a job directory by its name
        self.assertNotIn("x-20200101", self.job("reap").stdout)
        r = self.job("reap", "now")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no arguments", r.stderr)

    def fake_job_with_reused_pid(self):
        """A job directory whose pid file names an unrelated live process (the pid was reused)."""
        sleeper = subprocess.Popen(["sleep", "60"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        job = "j-20200101-000000-1"
        d = os.path.join(self.jobs, job)
        os.makedirs(d)
        with open(os.path.join(d, "job.json"), "w") as fh:
            json.dump({"id": job, "dir": os.path.join(self.tmp.name, "gone"), "entries": [], "started": time.time() - 3600}, fh)
        with open(os.path.join(d, "pid"), "w") as fh:
            fh.write(str(sleeper.pid))
        return job, sleeper

    def test_reap_does_not_signal_a_reused_pid(self):
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        job, sleeper = self.fake_job_with_reused_pid()
        r = self.job("reap")
        self.assertIn("skipped (pid reused)", r.stdout)
        time.sleep(0.3)
        self.assertIsNone(sleeper.poll())

    def test_a_recorded_start_time_that_does_not_match_means_a_reused_pid(self):
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        job, sleeper = self.fake_job_with_reused_pid()
        with open(os.path.join(self.jobs, job, "pidstart"), "w") as fh:
            fh.write("1")
        self.assertIn("skipped (pid reused)", self.job("reap").stdout)
        self.assertNotEqual(self.job("cancel", job).returncode, 0)
        self.assertIsNone(sleeper.poll())

    def test_cancel_does_not_signal_a_reused_pid(self):
        job, sleeper = self.fake_job_with_reused_pid()
        r = self.job("cancel", job)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pid", r.stderr)
        time.sleep(0.3)
        self.assertIsNone(sleeper.poll())

    def test_reap_names_a_lock_holder_that_is_not_a_mutate_job_and_leaves_it(self):
        holder = subprocess.Popen(["flock", self.env["HEAVY_LOCK"], "sleep", "60"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        deadline = time.monotonic() + 10
        while self.lock_is_free() and time.monotonic() < deadline:
            time.sleep(0.05)
        r = self.job("reap")
        self.assertIn("not a mutate-job", r.stdout)
        self.assertIsNone(holder.poll())


class WaitFromAnotherSession(Base):
    """a round stalled or cancelled in Mutate is finished from a second session: `wait` and `status` find the job by its
    batch file (the second session never saw the job id), and a job whose runner died leaves its result where the first asked for it."""

    def setUp(self):
        super().setUp()
        self.b = self.batch([self.mut("m1", "alpha", "ALPHA")])

    def stalled(self, name, batch=None, started=None, **extra):
        """A job whose runner is gone and left no result: the fake stalled job."""
        d = os.path.join(self.jobs, name)
        os.makedirs(d)
        spec = {"id": name, "batch": batch or self.b, "dir": self.repo, "cmd": ["sh", "-c", "grep -q alpha code.txt"], "shards": 2, "timeout": 60,
                "out": None, "entries": [self.mut("m1", "alpha", "ALPHA")], "started": started or time.time() - 3600, "wt": None, **extra}
        with open(os.path.join(d, "job.json"), "w") as fh:
            json.dump(spec, fh)
        gone = subprocess.Popen(["true"])
        gone.wait()
        with open(os.path.join(d, "pid"), "w") as fh:
            fh.write(str(gone.pid))
        return d

    def test_wait_by_batch_buries_a_dead_job_and_prints_its_result(self):
        self.stalled("j-20200101-000000-1")
        r = self.job("wait", "--batch", self.b, "--max-wait", "5")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"], j["job"]), (2, 2, "j-20200101-000000-1"), r.stdout + r.stderr)
        self.assertTrue(j["problem"].startswith("job died"))

    def test_wait_by_batch_takes_the_newest_job_of_that_batch_and_no_other_batch(self):
        other = self.batch([self.mut("m2", "beta", "BETA")], name="other.json")
        self.stalled("j-20200101-000000-1", started=1000)
        self.stalled("j-20200101-000000-2", started=2000)
        self.stalled("j-20200101-000000-3", batch=other, started=3000)
        j = self.last_json(self.job("status", "--batch", self.b))
        self.assertEqual(j["job"], "j-20200101-000000-2")

    def test_wait_by_batch_with_no_job_for_it_is_a_usage_error(self):
        r = self.job("wait", "--batch", self.b)
        self.assertEqual(r.returncode, 2)
        self.assertIn("no job for batch", r.stderr)

    def test_wait_takes_a_job_id_or_a_batch_never_both(self):
        self.stalled("j-20200101-000000-1")
        r = self.job("wait", "j-20200101-000000-1", "--batch", self.b)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not both", r.stderr)

    def test_a_buried_job_writes_the_out_file_the_first_session_asked_for(self):
        out = os.path.join(self.tmp.name, "scratch", "mutations.out")
        self.stalled("j-20200101-000000-1", out=out)
        self.assertEqual(self.job("wait", "j-20200101-000000-1", "--max-wait", "5").returncode, 2)
        with open(out) as fh:
            self.assertIn("job died", fh.read())

    def test_a_second_session_finishes_a_live_job_the_first_left_running(self):
        first = self.last_json(self.job("gate", self.b, "--max-wait", "0.1", "--timeout", "30", "--cmd", "sleep 1; grep -q alpha code.txt"))
        self.assertTrue(first["running"])
        r = self.job("wait", "--batch", self.b, "--max-wait", "60")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["job"], j["caught"]), (0, first["job"], 1), r.stdout + r.stderr)


class NoGit(Base):
    """A folder that is not a git repo: the batch runs in a temporary copy, the folder is never edited."""

    def setUp(self):
        super().setUp()
        self.plain = os.path.join(self.tmp.name, "plain")
        os.mkdir(self.plain)
        self.code = os.path.join(self.plain, "code.txt")
        with open(self.code, "w") as fh:
            fh.write("alpha\nbeta\n")
        self.seen = os.path.join(self.tmp.name, "seen.txt")

    def gate(self, entries, cmd, *extra):
        return self.job("gate", self.batch(entries), "--cmd", cmd, *extra, cwd=self.plain)

    def test_the_batch_runs_on_a_copy(self):
        # every run records what the real file holds at that moment
        cmd = f"cat {self.code} >> {self.seen}; grep -q alpha code.txt"
        r = self.gate([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "beta", "BETA")], cmd)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["caught"], j["survived"], j["problem"], j["restored"]), (1, 1, 1, "", True), r.stdout)
        with open(self.seen) as fh:
            self.assertEqual(set(fh.read().split()), {"alpha", "beta"})
        self.assertEqual(os.listdir(self.env["TMPDIR"]), [])
        self.assertEqual(self.copies(), [])

    def test_the_copy_is_gone_by_the_time_the_result_is_read(self):
        # a caller reads the result while the runner may still be exiting, so hold its exit handlers back
        slow = os.path.join(self.tmp.name, "slow-exit")
        os.mkdir(slow)
        with open(os.path.join(slow, "sitecustomize.py"), "w") as fh:
            fh.write("import atexit, time\n_register = atexit.register\n"
                     "atexit.register = lambda f, *a: _register(lambda: (time.sleep(3), f(*a)))\n")
        self.env["PYTHONPATH"] = slow
        r = self.gate([self.mut("m1", "alpha", "ALPHA")], "grep -q alpha code.txt")
        self.assertEqual((r.returncode, self.last_json(r)["caught"]), (0, 1), r.stdout + r.stderr)
        self.assertEqual(self.copies(), [])

    def copies(self):
        return [j for j in os.listdir(self.jobs) if os.path.exists(os.path.join(self.jobs, j, "copy"))]

    def test_a_killed_job_leaves_no_copy_and_no_change(self):
        # the baselines run in the folder itself; the batch runs in the copy, where this command blocks
        marker = os.path.join(self.tmp.name, "in-copy")
        cmd = f"if grep -q ALPHA code.txt; then touch {marker}; sleep 30; fi"
        r = self.gate([self.mut("m1", "alpha", "ALPHA")], cmd, "--max-wait", "0")
        job = self.last_json(r)["job"]
        for _ in range(600):
            if os.path.exists(marker):
                break
            time.sleep(0.05)
        self.assertTrue(os.path.exists(marker))
        with open(os.path.join(self.jobs, job, "pid")) as fh:
            os.kill(int(fh.read()), signal.SIGKILL)
        for _ in range(100):
            j = self.last_json(self.job("status", job))
            if not j.get("running"):
                break
            time.sleep(0.05)
        self.assertIn("job died", j["problem"])
        self.assertEqual(self.copies(), [])
        with open(self.code) as fh:
            self.assertEqual(fh.read(), "alpha\nbeta\n")

    def test_a_suite_that_is_red_only_in_the_copy_says_it_ran_in_a_copy(self):
        r = self.gate([self.mut("m1", "alpha", "ALPHA")], "test -f ../plain/code.txt")
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("ran in a copy of", j["problem"])

    def test_an_absolute_file_and_an_absolute_link_inside_the_folder_are_copied_too(self):
        os.symlink(self.code, os.path.join(self.plain, "link.txt"))
        cmd = f"cat {self.code} >> {self.seen}; grep -q alpha code.txt"
        entries = [{"file": self.code, "old": "alpha", "new": "ALPHA"}, {"file": "link.txt", "old": "alpha", "new": "ALPHA"}]
        j = self.last_json(self.gate(entries, cmd))
        self.assertEqual((j["caught"], j["problem"]), (2, ""), j)
        with open(self.seen) as fh:
            self.assertNotIn("ALPHA", fh.read())

    def test_a_file_outside_the_folder_is_refused(self):
        outside = os.path.join(self.tmp.name, "out.txt")
        with open(outside, "w") as fh:
            fh.write("alpha\n")
        r = self.gate([{"file": "../out.txt", "old": "alpha", "new": "ALPHA"}], "true")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["total"]), (2, 0), r.stdout)
        self.assertIn("../out.txt is outside", j["problem"])

    def test_shards_need_git(self):
        r = self.gate([self.mut("m1", "alpha", "ALPHA")], f"touch {self.seen}", "--shards", "2")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["total"]), (2, 0), r.stdout)
        self.assertIn("--shards needs a git repo", j["problem"])
        self.assertFalse(os.path.exists(self.seen), "refused before any baseline runs")


class VerdictCacheFlag(Base):
    """gate --cache: the job gives mutate a verdict cache in the clone's common git dir, so a second gate over the same
    batch, tests and command reuses the stored verdicts and its line says how many."""

    def gate(self, entries, *flags):
        return self.job("gate", self.batch(entries), *flags, *GREP_ALPHA)

    def cache_dir(self):
        return os.path.join(self.repo, ".git", "bugbait-verdicts")

    def test_a_second_gate_reuses_the_first_ones_verdicts_and_says_how_many(self):
        entries = [self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "beta", "BETA")]
        first = self.last_json(self.gate(entries, "--cache"))
        second = self.last_json(self.gate(entries, "--cache"))
        self.assertEqual((first["reused"], first["caught"], first["survived"]), (0, 1, 1), first)
        self.assertEqual((second["reused"], second["caught"], second["survived"]), (2, 1, 1), second)
        self.assertEqual([s["id"] for s in second["survivors"]], ["m2"])
        self.assertTrue(os.path.isdir(self.cache_dir()))

    def test_a_changed_test_file_makes_the_next_gate_run_again(self):
        entries = [self.mut("m1", "alpha", "ALPHA")]
        self.write("test_code.sh", "true\n")
        self.gate(entries, "--cache")
        self.write("test_code.sh", "true # changed\n")
        self.assertEqual(self.last_json(self.gate(entries, "--cache"))["reused"], 0)

    def test_without_the_flag_nothing_is_stored_or_reused(self):
        entries = [self.mut("m1", "alpha", "ALPHA")]
        self.gate(entries)
        j = self.last_json(self.gate(entries))
        self.assertEqual(j["reused"], 0)
        self.assertFalse(os.path.exists(self.cache_dir()))

    def test_a_directory_that_is_not_a_git_tree_runs_with_no_cache_and_no_error(self):
        plain = os.path.join(self.tmp.name, "plain")
        os.mkdir(plain)
        with open(os.path.join(plain, "code.txt"), "w") as fh:
            fh.write("alpha\nbeta\n")
        entries = [self.mut("m1", "alpha", "ALPHA")]
        b = self.batch(entries, "plainbatch.json")
        for _ in range(2):
            r = self.job("gate", b, "--cache", *GREP_ALPHA, "--dir", plain)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["reused"], j["caught"]), (0, 0, 1), r.stdout + r.stderr)

if __name__ == "__main__":
    unittest.main()
