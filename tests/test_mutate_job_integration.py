"""The slow half of the bin/mutate-job tests: the cases that run real jobs which sleep, queue
behind a held heavy lock, wait out a cap or a baseline, or kill process groups. run_all.py runs this module; a mutation
batch for bin/mutate-job names the fast unit module, tests.test_mutate_job, never this one.
Fixtures live in test_mutate_job; a class split across both modules subclasses its unit half (tests/split_fixtures.py)."""
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import unittest
import unittest.mock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # the unit module and the shared fakes, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()  # an inherited GIT_DIR would send this module's git into that repo
from split_fixtures import own_tests_only  # noqa: E402
import test_mutate_job as unit  # noqa: E402  (the fixtures; importing it also sets what the unit module sets)
from test_mutate_job import Base, GREP_ALPHA, HERE, load_module, read_file  # noqa: E402


@own_tests_only
class Gate(unit.Gate):
    def test_a_baseline_killed_by_the_timeout_is_its_own_problem_not_a_red_baseline(self):
        # with --timeout given the job times no baseline of its own; mutate's baseline hits the limit (its exit 9)
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--timeout", "1", "--cmd", "sleep 60")
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2)
        self.assertIn("baseline timed out (infra, nothing tested)", j["problem"])
        self.assertNotIn("baseline red", j["problem"])
        self.assertEqual((j["total"], j["caught"]), (0, 0))

    def test_a_cancel_during_a_baseline_that_exits_137_is_a_cancel_not_a_retry(self):
        runs = os.path.join(self.tmp.name, "runs.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        cmd = "echo run >> %s; trap 'exit 137' TERM; sleep 30 & wait" % runs
        first = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--cmd", cmd))
        deadline = time.time() + 20
        while not os.path.exists(runs) and time.time() < deadline:
            time.sleep(0.05)
        self.job("cancel", first["job"])
        r = self.job("wait", first["job"], "--max-wait", "10")
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        self.assertIn("cancel", self.last_json(r)["problem"])
        with open(runs) as fh:
            self.assertEqual(fh.read().split(), ["run"])       # no second baseline after the cancel

    def test_a_cancel_during_the_second_baseline_run_is_a_cancel_not_killed_by_memory(self):
        runs = os.path.join(self.tmp.name, "runs.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        cmd = ("echo run >> %s; if [ $(wc -l < %s) -lt 2 ]; then exit 137; fi; trap 'exit 137' TERM; sleep 30 & wait" % (runs, runs))
        first = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--cmd", cmd))
        deadline = time.time() + 20
        while time.time() < deadline:
            if os.path.exists(runs) and len(open(runs).read().split()) >= 2:
                break
            time.sleep(0.05)
        time.sleep(0.3)      # the second run is at its trap
        self.job("cancel", first["job"])
        r = self.job("wait", first["job"], "--max-wait", "10")
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        self.assertNotIn("killed-by-memory", self.last_json(r)["problem"])

    def test_shards_lowered_to_the_free_cores_are_recorded_with_the_reason(self):
        # mutate lowers --shards to the idle cores of the machine it runs on and says so; the job keeps both numbers
        self.env["MUTATE_FREE_CORES"] = "2"
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "beta", "BETA"), self.mut("m3", "alpha", "Alpha")])
        j = self.last_json(self.job("gate", b, "--shards", "3", *GREP_ALPHA))
        self.assertEqual((j["shards"], j["shardsEffective"]), (3, 2))
        self.assertEqual(j["shardsNote"], "--shards 3 lowered to 2 (free cores: 2)")
        self.assertEqual((j["total"], j["caught"], j["survived"]), (3, 2, 1))

    def test_shards_that_fit_the_free_cores_have_no_note(self):
        self.env["MUTATE_FREE_CORES"] = "8"
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "beta", "BETA")])
        j = self.last_json(self.job("gate", b, "--shards", "2", *GREP_ALPHA))
        self.assertEqual((j["shards"], j["shardsEffective"], j["shardsNote"]), (2, 2, ""))

    def test_shards_reach_mutate_and_give_the_same_verdicts(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "beta", "BETA"), self.mut("m3", "alpha", "Alpha")])
        r = self.job("gate", b, "--shards", "2", *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((j["total"], j["caught"], j["survived"], j["shards"]), (3, 2, 1, 2))
        self.assertEqual(j["timeoutS"], 90)  # 60 s floor x 1.5 for two shards
        self.assertEqual([s["id"] for s in j["survivors"]], ["m2"])

    def test_shard_workers_are_used_only_when_asked_for(self):
        seen = os.path.join(self.tmp.name, "workers.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "alpha", "Alpha"), self.mut("m3", "alpha", "ALPHa")])
        cmd = ["--cmd", f'echo "w=${{MUTBOX_WORKER:-none}}" >> {seen}; grep -q alpha code.txt']
        self.job("gate", b, "--shards", "2", *cmd)
        with open(seen) as fh:
            self.assertLessEqual({"w=0", "w=1"}, {ln.strip() for ln in fh})  # the baselines log w=none too
        os.remove(seen)
        self.job("gate", b, *cmd)
        with open(seen) as fh:
            self.assertEqual({ln.strip() for ln in fh}, {"w=none"})  # no worker ids without --shards


@own_tests_only
class TimeoutFromEffectiveShards(unit.TimeoutFromEffectiveShards):
    def test_a_held_lock_fallback_with_shards_is_sized_for_the_cores_here(self):
        """The lock was held, so the batch went to the box with no baseline here; the box did not take it, the baseline is timed
        here once the lock is free, and its timeout and cap are for the one worker this machine has idle, not the four asked for."""
        holder = unit.HeldLockGoesToTheBox.hold(self, 600)
        unit.OnTheMutationBox.fake_mutbox(self, 'echo "mutbox: could not reach a free box" >&2\nexit 2\n')
        self.env["MUTATE_FREE_CORES"] = "1"
        job = self.last_json(self.job("gate", self.batch(self.entries(4)), "--shards", "4", "--max-wait", "0.1", *GREP_ALPHA))["job"]
        unit.Waiting.until_phase(self, job, "queued", limit=120)
        os.killpg(holder.pid, signal.SIGKILL)      # only once it is behind the lock
        j = self.last_json(self.job("wait", job, "--max-wait", "120", timeout=150))
        self.assertEqual((j["ranOn"], j["shardsEffective"], j["timeoutS"], j["jobCapS"]), ("local", 1, 60, self.cap(4, 60)), j)
        self.assertIn("queuedS", j)      # it did wait for the held lock: this was the held route

    def test_a_box_run_that_outlasted_the_smaller_cap_of_the_run_here_leaves_it_no_time(self):
        """The cap of the run here is the one for its own, smaller timeout, less what the box run used: a box run longer than
        that leaves nothing, and the job ends as any capped one (infra, nothing tested), not with a second full cap."""
        res, _, _ = self.in_process([1], mutbox='sleep 1\necho "mutbox: could not reach the box" >&2\nexit 2\n', mutate_then="exec sleep 300\n",
                                    default_cap=lambda n, timeout_s: timeout_s / 100)      # 1.5 s for the box's 150 s timeout, 0.6 s for the 60 s here
        self.assertEqual((res["ranOn"], res["timeoutS"], res["jobCapS"], res["fallbackCapS"], res["exit"]), ("local", 60, 0.6, 0.0, 2), res)
        self.assertIn("job timed out (infra, nothing tested): the local mutate run was still going after 0.6 s", res["problem"])
        self.assertEqual((res["total"], res["caught"]), (0, 0))


@own_tests_only
class Waiting(unit.Waiting):
    def test_wait_picks_the_job_up_and_returns_the_final_result(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA"), self.mut("m2", "alpha", "Alpha")])
        first = self.last_json(self.job("gate", b, "--max-wait", "0.2", *self.SLOW))
        r = self.job("wait", first["job"], "--max-wait", "30")
        self.assertEqual(r.returncode, 0, r.stderr)
        j = self.last_json(r)
        self.assertEqual((j["total"], j["caught"]), (2, 2))
        self.assertEqual(j["job"], first["job"])

    def test_a_job_whose_process_died_is_reported_as_a_problem(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        first = self.last_json(self.job("gate", b, "--max-wait", "0.2", "--cmd", "sleep 30; grep -q alpha code.txt"))
        with open(os.path.join(self.jobs, first["job"], "pid")) as fh:
            pid = int(fh.read())
        os.killpg(pid, signal.SIGKILL)
        time.sleep(0.3)
        r = self.job("wait", first["job"], "--max-wait", "5")
        self.assertEqual(r.returncode, 2)
        self.assertIn("died", self.last_json(r)["problem"])
        self.assertIsNone(self.last_json(r)["ranOn"])    # nobody knows where it ran

    def test_a_dead_runner_is_judged_by_the_tree_it_left_not_assumed_restored(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        first = self.last_json(self.job("gate", b, "--max-wait", "0.2", "--cmd", "echo drift >> code.txt; sleep 30"))
        deadline = time.time() + 20
        while "drift" not in self.content() and time.time() < deadline:
            time.sleep(0.05)
        with open(os.path.join(self.jobs, first["job"], "pid")) as fh:
            os.killpg(int(fh.read()), signal.SIGKILL)
        time.sleep(0.3)
        j = self.last_json(self.job("wait", first["job"], "--max-wait", "5"))
        self.assertIs(j["restored"], False)
        self.assertIn("died", j["problem"])

    def test_a_dead_runner_is_not_blamed_for_a_file_outside_the_batch(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        other = os.path.join(self.repo, "notes.txt")
        first = self.last_json(self.job("gate", b, "--max-wait", "0.2", "--cmd", f"echo hi > {other}; sleep 30"))
        deadline = time.time() + 20
        while not os.path.exists(other) and time.time() < deadline:
            time.sleep(0.05)
        with open(os.path.join(self.jobs, first["job"], "pid")) as fh:
            os.killpg(int(fh.read()), signal.SIGKILL)
        time.sleep(0.3)
        j = self.last_json(self.job("wait", first["job"], "--max-wait", "5"))
        self.assertIs(j["restored"], True)
        self.assertIn("died", j["problem"])

    def test_cancel_stops_the_job_and_the_file_is_still_restored(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        first = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--cmd", "sleep 30; grep -q alpha code.txt"))
        self.until_phase(first["job"], "baseline")  # the runner has installed its SIGTERM handler by then
        c = self.job("cancel", first["job"])
        self.assertEqual(c.returncode, 0, c.stderr)
        r = self.job("wait", first["job"], "--max-wait", "10")
        self.assertEqual(r.returncode, 130)
        self.assertIn("cancel", self.last_json(r)["problem"])
        self.assertEqual(self.content(), "alpha\nbeta\n")


@own_tests_only
class FakeMutate(unit.FakeMutate):
    def test_the_job_sizes_the_timeout_from_the_baseline_it_measured(self):
        self.env["MUTATE_JOB_TIMEOUT_FLOOR"] = "1"     # the test's override: under the 60 s floor 3 x 8 s would not show
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--cmd", "sleep 8; grep -q alpha code.txt"))
        self.assertGreaterEqual(j["timeoutS"], 24)  # 3 x ~8 s
        self.assertGreaterEqual(j["baselineS"], 8)


@own_tests_only
class PerCommand(unit.PerCommand):
    def test_the_slowest_command_sizes_the_timeout(self):
        self.env["MUTATE_JOB_TIMEOUT_FLOOR"] = "1"
        b = self.batch([self.own("m1", "alpha", "ALPHA", "grep -q alpha code.txt"),
                        self.own("m2", "beta", "BETA", "sleep 8; grep -q beta code.txt")])
        j = self.last_json(self.job("gate", b))
        self.assertGreaterEqual(j["timeoutS"], 24)      # 3 x ~8 s
        self.assertGreaterEqual(j["baselineS"], 8)


@own_tests_only
class HeavyLock(unit.HeavyLock):
    def test_a_second_job_queues_until_the_first_finishes_then_runs(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        gate = os.path.join(self.tmp.name, "go")
        hold = ["--cmd", f"while [ ! -e {gate} ]; do sleep 0.1; done; grep -q alpha code.txt"]
        first = self.last_json(self.job("gate", b, "--max-wait", "0.1", *hold))
        deadline = time.monotonic() + 30
        while self.last_json(self.job("status", first["job"])).get("phase") != "baseline":
            self.assertLess(time.monotonic(), deadline, "first job never reached its baseline")
            time.sleep(0.1)
        second = self.last_json(self.job("gate", b, "--max-wait", "0.1", *GREP_ALPHA))
        deadline = time.monotonic() + 30
        while self.last_json(self.job("status", second["job"])).get("phase") != "queued":
            self.assertLess(time.monotonic(), deadline, "second job did not queue behind the first")
            time.sleep(0.1)
        time.sleep(0.5)   # still queued: it never started while the first holds the lock
        self.assertEqual(self.last_json(self.job("status", second["job"])).get("phase"), "queued")
        open(gate, "w").close()
        r = self.job("wait", first["job"], "--max-wait", "30")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.job("wait", second["job"], "--max-wait", "30")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_queued_job_can_be_cancelled(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        slow = ["--cmd", "sleep 30; grep -q alpha code.txt"]
        first = self.last_json(self.job("gate", b, "--max-wait", "0.1", *slow))
        deadline = time.monotonic() + 30
        while self.last_json(self.job("status", first["job"])).get("phase") != "baseline":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)
        second = self.last_json(self.job("gate", b, "--max-wait", "0.1", *GREP_ALPHA))
        deadline = time.monotonic() + 30
        while self.last_json(self.job("status", second["job"])).get("phase") != "queued":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)
        self.job("cancel", second["job"])
        r = self.job("wait", second["job"], "--max-wait", "30")
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)


class QueueNote(Base):
    """a queued job says who holds the heavy lock and for how long, at once and then every minute
    (MUTATE_JOB_QUEUE_NOTE seconds), on stderr: stdout stays the one JSON line."""

    def phase_of(self, job):
        return self.last_json(self.job("status", job)).get("phase")

    def until_phase(self, job, want):
        end = time.monotonic() + 30
        while self.phase_of(job) != want:
            self.assertLess(time.monotonic(), end, f"{job} never reached {want}")
            time.sleep(0.1)

    def holding_job(self):
        """A job that holds the lock until the file `go` appears, or the test's temp dir goes (NoLeftovers)."""
        self.go = os.path.join(self.tmp.name, "go")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        first = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--cmd",
                                        f"while [ -d {self.tmp.name} ] && [ ! -e {self.go} ]; do sleep 0.1; done; grep -q alpha code.txt"))
        self.until_phase(first["job"], "baseline")
        return first["job"]

    def queued_job(self):
        b = self.batch([self.mut("m1", "alpha", "ALPHA")], "second.json")
        second = self.last_json(self.job("gate", b, "--max-wait", "0.1", *GREP_ALPHA))
        self.until_phase(second["job"], "queued")
        return second["job"]

    def pid_of(self, job):
        with open(os.path.join(self.jobs, job, "pid")) as fh:
            return int(fh.read())

    def notes(self, r):
        return [ln for ln in r.stderr.splitlines() if ln.startswith("mutate-job: queued")]

    def flock_holder(self):
        p = subprocess.Popen(["flock", self.env["HEAVY_LOCK"], "sleep", "30"], cwd=self.repo, start_new_session=True)
        self.addCleanup(p.wait)
        self.addCleanup(os.killpg, p.pid, signal.SIGKILL)
        end = time.monotonic() + 30
        while subprocess.run(["flock", "-n", self.env["HEAVY_LOCK"], "true"]).returncode == 0:
            self.assertLess(time.monotonic(), end, "flock never took the lock")
            time.sleep(0.05)
        return p

    def test_a_waiting_call_names_the_holding_job_its_pid_dir_and_age_at_once(self):
        first = self.holding_job()
        second = self.queued_job()
        r = self.job("wait", second, "--max-wait", "0.3")      # the default interval: one line, well within 60 s
        self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
        self.assertEqual(len(self.notes(r)), 1, r.stderr)
        note = self.notes(r)[0]
        self.assertRegex(note, rf"held by mutate-job {first} \(pid {self.pid_of(first)}, in {self.repo}\), held \d+s; `heavy-lock who` says more$")
        self.assertRegex(note, r"^mutate-job: queued [0-5]s for the heavy lock")      # the age counts from the queued file's own `since`, not from the epoch
        self.assertEqual(len(r.stdout.strip().splitlines()), 1, r.stdout)      # stdout is still just the JSON line

    def test_the_line_says_how_long_the_job_has_queued(self):
        first = self.holding_job()
        second = self.queued_job()
        with open(os.path.join(self.jobs, second, "queued"), "w") as fh:
            json.dump({"lock": self.env["HEAVY_LOCK"], "since": time.time() - 600}, fh)
        r = self.job("wait", second, "--max-wait", "0.3")
        self.assertRegex(self.notes(r)[0], rf"^mutate-job: queued 10m[0-5]\ds for the heavy lock, held by mutate-job {first} \(")

    def test_the_line_repeats_once_per_interval_not_once_per_poll(self):
        self.holding_job()
        second = self.queued_job()
        self.env["MUTATE_JOB_QUEUE_NOTE"] = "1"
        r = self.job("wait", second, "--max-wait", "2.5")      # polls every 0.05 s: lines at 0, 1 and 2 s
        self.assertIn(len(self.notes(r)), (2, 3), r.stderr)

    def test_the_gate_call_that_queues_prints_it_too(self):
        first = self.holding_job()
        b = self.batch([self.mut("m1", "alpha", "ALPHA")], "second.json")
        p = subprocess.Popen([sys.executable, unit.JOB, "gate", b, "--max-wait", "90", *GREP_ALPHA], cwd=self.repo, env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.communicate)
        self.addCleanup(p.kill)
        note = p.stderr.readline()      # blocks until it is said; a call that never says it ends at --max-wait
        self.assertTrue(note.startswith("mutate-job: queued"), note)
        self.assertIn(first, note)
        self.assertIsNone(p.poll(), "the call ended instead of waiting on")

    def test_the_age_counts_from_when_the_holder_took_the_lock(self):
        first = self.holding_job()
        with open(os.path.join(self.jobs, first, "locked"), "w") as fh:
            fh.write(str(time.time() - 600))
        second = self.queued_job()
        r = self.job("wait", second, "--max-wait", "0.3")
        self.assertRegex(self.notes(r)[0], r", held 10m0[0-9]s; `heavy-lock who` says more$")

    def test_the_progress_line_carries_the_holder_and_the_time_queued(self):
        first = self.holding_job()
        second = self.queued_job()
        time.sleep(1.1)
        j = self.last_json(self.job("status", second))
        self.assertIn(f"mutate-job {first} ", j["heldBy"])
        self.assertGreaterEqual(j["queuedS"], 1.0)
        self.assertLess(j["queuedS"], 30)      # seconds since it queued, not since the epoch

    def test_the_result_says_how_long_it_queued_and_behind_whom(self):
        first = self.holding_job()
        second = self.queued_job()
        time.sleep(1.1)
        open(self.go, "w").close()
        r = self.job("wait", second, "--max-wait", "30")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        res = self.last_json(r)
        self.assertGreaterEqual(res["queuedS"], 1.0)
        self.assertLess(res["queuedS"], 30)
        self.assertIn(f"mutate-job {first} ", res["queuedBehind"])
        unqueued = self.last_json(self.job("wait", first, "--max-wait", "30"))
        self.assertNotIn("queuedS", unqueued)
        self.assertNotIn("queuedBehind", unqueued)

    def test_a_holder_that_is_not_a_mutate_job_is_named_by_program_pid_dir_and_run_time(self):
        p = self.flock_holder()
        second = self.queued_job()
        r = self.job("wait", second, "--max-wait", "0.3")
        note = self.notes(r)[0]
        self.assertRegex(note, rf"held by flock \(pid {p.pid}, in {self.repo}\), running \d+s; `heavy-lock who` says more$")
        self.assertNotIn("sleep", note)      # no argument of another process's command line: it may hold anything

    def test_a_shell_script_holding_the_lock_on_its_own_fd_is_recorded_by_its_command_line(self):
        # `exec 9>>LOCK; flock 9`: /proc/locks names the flock that has already exited, not the script
        release = os.path.join(self.tmp.name, "release")
        script = ('exec 9>>"$0"; flock 9; export API_TOKEN=hunter2secret; '
                  f'while [ -d {self.tmp.name} ] && [ ! -e {release} ]; do sleep 0.1; done')
        p = subprocess.Popen(["bash", "-c", script, self.env["HEAVY_LOCK"]], cwd=self.repo, start_new_session=True)
        self.addCleanup(p.wait)
        self.addCleanup(os.killpg, p.pid, signal.SIGKILL)
        end = time.monotonic() + 30
        while subprocess.run(["flock", "-n", self.env["HEAVY_LOCK"], "true"]).returncode == 0:
            self.assertLess(time.monotonic(), end, "the script never took the lock")
            time.sleep(0.05)
        second = self.queued_job()
        note = self.notes(self.job("wait", second, "--max-wait", "0.3"))[0]
        open(release, "w").close()
        res = self.last_json(self.job("wait", second, "--max-wait", "60"))
        for said in (note, res["queuedBehind"]):
            self.assertIn(f"bash (pid {p.pid}, in {self.repo}, cmd: bash ...)", said)
            self.assertNotIn("flock 9", said)
            self.assertNotIn("hunter2secret", said)

    def test_a_queue_for_the_fallback_after_the_box_names_the_holder(self):
        OnTheMutationBox.fake_mutbox(self, f'(flock {self.env["HEAVY_LOCK"]} sleep 3) >/dev/null 2>&1 &\n'
                                           f'i=0; while flock -n {self.env["HEAVY_LOCK"]} true && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done\n'
                                           'echo "mutbox: could not reach the box" >&2\nexit 2\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--max-wait", "30", *GREP_ALPHA)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("held by flock (pid ", "".join(self.notes(r)), r.stderr)
        self.assertIn("flock (pid ", self.last_json(r)["queuedBehind"])

    def test_a_holding_job_with_no_lock_time_is_shown_by_its_run_time(self):
        first = self.holding_job()      # a job started by an older mutate-job writes no "locked" file
        os.unlink(os.path.join(self.jobs, first, "locked"))
        second = self.queued_job()
        r = self.job("wait", second, "--max-wait", "0.3")
        self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
        self.assertRegex(self.notes(r)[0], rf"held by mutate-job {first} \(.*\), running \d+s; `heavy-lock who` says more$")

    def test_a_job_that_left_the_queue_reports_no_holder(self):
        p = self.flock_holder()
        go = os.path.join(self.tmp.name, "go")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--cmd",
                                    f"while [ -d {self.tmp.name} ] && [ ! -e {go} ]; do sleep 0.1; done; grep -q alpha code.txt"))
        self.until_phase(j["job"], "queued")
        os.killpg(p.pid, signal.SIGKILL)
        self.until_phase(j["job"], "baseline")
        r = self.job("status", j["job"])
        self.assertNotIn("heldBy", self.last_json(r))
        self.assertEqual(self.notes(r), [])
        open(go, "w").close()

    def test_a_queued_job_with_no_queue_record_still_reports_progress(self):
        self.flock_holder()
        second = self.queued_job()
        os.unlink(os.path.join(self.jobs, second, "queued"))
        r = self.job("status", second)
        self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
        self.assertEqual(self.last_json(r)["phase"], "queued")
        self.assertNotIn("heldBy", self.last_json(r))

    def test_a_job_cancelled_in_the_queue_records_no_lock_time(self):
        self.flock_holder()
        second = self.queued_job()
        self.job("cancel", second)
        r = self.job("wait", second, "--max-wait", "30")
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.jobs, second, "locked")))

    def test_two_waits_add_up_and_the_first_holder_is_kept(self):
        go = os.path.join(self.tmp.name, "release")
        lock = self.env["HEAVY_LOCK"]
        first = subprocess.Popen(["flock", lock, "sh", "-c", f"while [ ! -e {go} ]; do sleep 0.1; done"], start_new_session=True)
        self.addCleanup(first.wait)
        self.addCleanup(lambda: first.poll() is None and os.killpg(first.pid, signal.SIGKILL))
        while subprocess.run(["flock", "-n", lock, "true"]).returncode == 0:
            time.sleep(0.05)
        OnTheMutationBox.fake_mutbox(self, f'(flock {lock} sleep 3) >/dev/null 2>&1 &\n'
                                           f'i=0; while flock -n {lock} true && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done\n'
                                           'echo "mutbox: could not reach the box" >&2\nexit 2\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--max-wait", "0.1", *GREP_ALPHA))
        self.until_phase(j["job"], "queued")
        time.sleep(2)
        open(go, "w").close()
        r = self.job("wait", j["job"], "--max-wait", "60")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        res = self.last_json(r)
        self.assertGreaterEqual(res["queuedS"], 3.5)      # 2 s in the first queue and about 3 s in the second
        self.assertLess(res["queuedS"], 15)      # a dropped first wait or an extra constant would leave this range
        self.assertIn(f"pid {first.pid},", res["queuedBehind"])

    def test_a_job_still_in_check_at_the_first_call_is_reported_queued_by_a_later_wait(self):
        """(Characterisation: the data the recipe tells the agent to report is already there). The job runs check, then queues for the lock,
        so a first call that returns in `check` has nothing to say yet; the `wait` after it must carry the holder."""
        first = self.holding_job()
        release = os.path.join(self.tmp.name, "check-release")
        fake = os.path.join(self.tmp.name, "slow-check")
        with open(fake, "w") as fh:
            fh.write(f'#!/bin/sh\nif [ "$1" = "--check" ]; then while [ ! -e {release} ]; do sleep 0.1; done; exit 0; fi\nexec "{os.path.join(HERE, "bin", "mutate")}" "$@"\n')
        os.chmod(fake, 0o755)
        self.env["MUTATE_JOB_MUTATE"] = fake
        b = self.batch([self.mut("m1", "alpha", "ALPHA")], "second.json")
        second = self.last_json(self.job("gate", b, "--max-wait", "0.1", *GREP_ALPHA))["job"]
        self.until_phase(second, "check")
        r1 = self.job("wait", second, "--max-wait", "0.1")
        self.assertEqual((r1.returncode, self.last_json(r1)["phase"]), (10, "check"), r1.stdout + r1.stderr)
        with open(release, "w"):
            pass
        self.until_phase(second, "queued")
        r2 = self.job("wait", second, "--max-wait", "1")
        line = self.last_json(r2)
        self.assertEqual((r2.returncode, line["phase"]), (10, "queued"), r2.stdout + r2.stderr)
        self.assertIn(f"mutate-job {first} ", line["heldBy"])
        self.assertIsInstance(line["queuedS"], float)
        self.assertGreater(line["queuedS"], 0)       # a constant 0.0 would pass the type check
        self.assertLess(line["queuedS"], 30)

class NoLeftovers(unittest.TestCase):
    """A queue test holds the lock with a command that waits for a file. The job runs it in its own session, so
    tearDown's kill of the runner does not reach it: the command itself has to end once the test is over."""

    def left_running(self, marker):
        found = []
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    if marker.encode() in fh.read():
                        found.append(int(pid))
            except OSError:
                pass
        return found

    def test_no_process_outlives_a_test_that_never_releases_its_holder(self):
        inner = QueueNote("test_a_waiting_call_names_the_holding_job_its_pid_dir_and_age_at_once")
        result = inner.run()
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
        end = time.monotonic() + 10
        while self.left_running(inner.tmp.name) and time.monotonic() < end:
            time.sleep(0.1)
        left = self.left_running(inner.tmp.name)
        for pid in left:        # started by this test just now: do not leave them behind on a red run
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        self.assertEqual(left, [])


@own_tests_only
class BaselineCap(unit.BaselineCap):
    def test_a_baseline_that_hangs_is_killed_at_the_cap_and_frees_the_lock(self):
        self.env["MUTATE_JOB_BASELINE_MAX"] = "1"
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", "sleep 60; true", timeout=20)      # a cap that does not kill fails here in 20 s, not after the 60 s sleep
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("baseline timed out (infra, nothing tested): the test command was still running after 1 s and was killed (MUTATE_JOB_BASELINE_MAX sets the limit)", j["problem"])
        self.assertGreaterEqual(j["baselineS"], 1)
        self.assertLess(j["baselineS"], 2.5)      # fires at the cap (1 s + one 0.5 s poll), not a multiple of it

    def test_a_capped_baseline_is_the_same_infra_status_as_exit_9_and_never_reaches_the_box(self):
        # mutate made a baseline killed by --timeout "baseline timed out (infra, nothing tested)"; the cap says the same, not "baseline red"
        called = os.path.join(self.tmp.name, "box-called")
        path = os.path.join(self.tmp.name, "fake-mutbox")
        with open(path, "w") as fh:
            fh.write(f"#!/bin/sh\ntouch {called}\nexit 0\n")
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTBOX"] = path
        self.env["MUTBOX_TRANSPORT"] = "unused-by-the-fake"
        self.env["MUTATE_JOB_BASELINE_MAX"] = "1"
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--cmd", "sleep 60; true"))
        self.assertTrue(j["problem"].startswith("baseline timed out (infra, nothing tested)"), j["problem"])
        self.assertNotIn("fails on the unchanged tree", j["problem"])
        self.assertEqual((j["ranOn"], j["total"]), ("local", 0))
        self.assertFalse(os.path.exists(called))

    def test_a_baseline_that_ignores_term_is_still_killed_at_the_cap(self):
        # SIGKILL, not SIGTERM: a suite whose child traps TERM would otherwise hold the heavy lock for its whole run
        self.env["MUTATE_JOB_BASELINE_MAX"] = "1"
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        started = time.monotonic()
        r = self.job("gate", b, "--max-wait", "40", "--cmd", "trap '' TERM; sleep 60; true")
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("still running after 1 s", self.last_json(r)["problem"])

    def test_a_capped_or_cancelled_baseline_leaves_no_pid_and_says_which_it_was(self):
        mod = load_module()
        for cancelled, want in (((), mod.BASELINE_CAPPED), ((True,), -9)):
            pidfile = os.path.join(self.tmp.name, f"capped-{len(cancelled)}.pid")
            r = mod.run_capped(["sh", "-c", "sleep 60"], self.tmp.name, dict(os.environ), 0.6, cancelled, pidfile)
            self.assertEqual(r.returncode, want)
            self.assertFalse(os.path.exists(pidfile))

    def test_a_baseline_killed_once_then_hanging_is_capped_not_red(self):
        # the exit-137 retry gets the cap too: its exit 124 must not read "fails on the unchanged tree"
        self.env["MUTATE_JOB_BASELINE_MAX"] = "1"
        marker = os.path.join(self.tmp.name, "first-run")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--max-wait", "40", "--cmd", f"if [ ! -f {marker} ]; then touch {marker}; exit 137; fi; sleep 60")
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertTrue(j["problem"].startswith("baseline timed out (infra, nothing tested)"), j["problem"])
        self.assertNotIn("fails on the unchanged tree", j["problem"])

    def test_a_cancel_that_arrives_while_the_baseline_runs_kills_it_before_the_cap(self):
        import threading
        mod = load_module()
        cancelled = []
        threading.Timer(1.0, lambda: cancelled.append(True)).start()
        started = time.monotonic()
        r = mod.run_capped(["sh", "-c", "sleep 60"], self.tmp.name, dict(os.environ), 60, cancelled)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual((r.returncode, r.capped), (-9, False))

    def test_a_capped_baseline_says_capped_and_a_finished_one_does_not(self):
        mod = load_module()
        self.assertTrue(mod.run_capped(["sh", "-c", "sleep 60"], self.tmp.name, dict(os.environ), 0.6).capped)
        done = mod.run_capped(["sh", "-c", "exit 3"], self.tmp.name, dict(os.environ), 30)
        self.assertEqual((done.returncode, done.capped), (3, False))

    def test_the_pid_file_names_the_baseline_and_its_start_time_while_it_runs(self):
        mod = load_module()
        pidfile = os.path.join(self.tmp.name, "live.pid")
        seen = os.path.join(self.tmp.name, "seen")
        mine = os.path.join(self.tmp.name, "mine")
        mod.run_capped(["sh", "-c", f"echo $$ > {mine}; sleep 1; cat {pidfile} > {seen}"], self.tmp.name, dict(os.environ), 30, (), pidfile)
        pid, start = read_file(seen).split()
        self.assertEqual(pid, read_file(mine).strip())
        self.assertTrue(start.isdigit())
        self.assertFalse(os.path.exists(pidfile))      # and a finished baseline takes it away

    def test_a_baseline_whose_start_time_cannot_be_read_leaves_no_half_written_pid_file(self):
        mod = load_module()
        pidfile = os.path.join(self.tmp.name, "none.pid")
        seen = os.path.join(self.tmp.name, "seen-none")
        with unittest.mock.patch.object(mod, "proc_start", return_value=None):
            r = mod.run_capped(["sh", "-c", f"sleep 1; if [ -e {pidfile} ]; then echo yes > {seen}; fi"], self.tmp.name, dict(os.environ), 30, (), pidfile)
        self.assertEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(seen))      # the file never existed while the baseline ran (the finish removes it, so look during)
        self.assertFalse(os.path.exists(pidfile))

    def test_a_dead_runners_cleanup_kills_the_baseline_group_but_not_a_reused_pid(self):
        mod = load_module()
        pidfile = os.path.join(self.tmp.name, "stale.pid")
        victims = []
        try:
            for _ in range(2):
                victims.append(subprocess.Popen(["sleep", "300"], start_new_session=True))
                time.sleep(0.2)      # start times tick every 10 ms: two processes need a gap to differ
            start = mod.proc_start(victims[0].pid)
            self.assertTrue(start)
            with open(pidfile, "w") as fh:        # the pid is live but is not the process the file recorded: left alone
                fh.write(f"{victims[1].pid} {start}x")
            mod.kill_pidfile_group(pidfile)
            time.sleep(0.3)
            self.assertIsNone(victims[1].poll())
            with open(pidfile, "w") as fh:        # a live pid with a well-formed start time that is another process's: left alone
                fh.write(f"{victims[1].pid} {mod.proc_start(victims[0].pid)}")
            mod.kill_pidfile_group(pidfile)
            time.sleep(0.3)
            self.assertIsNone(victims[1].poll())
            for bad in ("", "garbage", "0 1", "-1 1", f"{victims[1].pid}", "\u00b2 1", "\u0663 1"):
                with open(pidfile, "w") as fh:
                    fh.write(bad)
                mod.kill_pidfile_group(pidfile)       # no pid, a bad pid or a missing start time: nothing is signalled
            self.assertIsNone(victims[0].poll())
            with open(pidfile, "w") as fh:
                fh.write(f"{victims[0].pid} {start}")
            mod.kill_pidfile_group(pidfile)
            self.assertEqual(victims[0].wait(timeout=10), -9)
        finally:
            for v in victims:
                try:
                    os.killpg(v.pid, signal.SIGKILL)
                except OSError:
                    pass
                v.wait()


class TwoBaselines(Base):
    """The timeout is sized from two baseline runs, the slower one, each under the cap: one lucky-fast run made a limit a loaded box then missed."""

    def cmd(self, extra="true"):
        """Green on the unchanged tree; every unchanged run appends a line to a counter, and `extra` runs after the append with N its line count."""
        count = os.path.join(self.tmp.name, "count")
        return (f"grep -q alpha code.txt || exit 1; echo x >> {count}; N=$(wc -l < {count}); {extra}; true", count)

    def test_the_baseline_runs_twice_before_the_batch(self):
        cmd, count = self.cmd()
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--cmd", cmd))
        self.assertEqual(j["exit"], 0, j)
        self.assertEqual(len(open(count).read().split()), 4)      # the job's two baseline runs, mutate's own and the unchanged rerun of the catch; a mutated run fails the grep first, so it adds no line

    def test_a_slow_second_run_sizes_the_timeout(self):
        self.env["MUTATE_JOB_TIMEOUT_FLOOR"] = "1"
        cmd, _ = self.cmd('[ "$N" -eq 2 ] && sleep 8')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--cmd", cmd))
        self.assertGreaterEqual(j["timeoutS"], 24)      # 3 x ~8 s
        self.assertGreaterEqual(j["baselineS"], 8)

    def test_a_slow_first_run_sizes_the_timeout_too(self):
        self.env["MUTATE_JOB_TIMEOUT_FLOOR"] = "1"
        cmd, _ = self.cmd('[ "$N" -eq 1 ] && sleep 8')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--cmd", cmd))
        self.assertGreaterEqual(j["timeoutS"], 24)
        self.assertGreaterEqual(j["baselineS"], 8)

    def test_a_second_run_that_is_red_is_a_baseline_problem_and_nothing_is_mutated(self):
        cmd, _ = self.cmd('[ "$N" -ne 2 ] || exit 1')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", cmd)
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("baseline (second run): the test command fails on the unchanged tree", j["problem"])
        self.assertEqual((j["total"], j["caught"]), (0, 0))

    def test_a_second_run_that_hangs_is_killed_at_the_cap(self):
        self.env["MUTATE_JOB_BASELINE_MAX"] = "2"
        cmd, _ = self.cmd('[ "$N" -ne 2 ] || sleep 60')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, "--cmd", cmd, timeout=30)
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("baseline timed out (second run) (infra, nothing tested): the test command was still running after 2 s", j["problem"])
        self.assertEqual((j["total"], j["caught"]), (0, 0))


@own_tests_only
class OnTheMutationBox(unit.OnTheMutationBox):
    def test_a_box_that_cannot_be_reached_falls_back_to_the_local_run(self):
        self.fake_mutbox('echo "mutbox: could not reach the box with ssh mutbox-worker worker" >&2\nexit 2\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["caught"], j["total"], j["ranOn"], j["problem"]), (0, 1, 1, "local", ""), r.stderr)
        self.assertIn("mutbox: could not reach the box", j["boxNote"])      # the fallback is reported

    def test_a_box_that_refuses_for_want_of_disk_falls_back_and_reports_why(self):
        self.fake_mutbox('echo "mutbox: refused: only 1.0 GB could be free on this box, below its floor of 6.0 GB (MUTBOX_MIN_FREE_GB); run this batch elsewhere" >&2\nexit 2\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        r = self.job("gate", b, *GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["caught"], j["total"], j["ranOn"], j["problem"]), (0, 1, 1, "local", ""), r.stderr)
        self.assertIn("MUTBOX_MIN_FREE_GB", j["boxNote"])

    def test_a_job_queued_for_the_fallback_can_be_cancelled(self):
        self.unreachable_box_that_leaves_the_lock_held(30)
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--max-wait", "0.1", *GREP_ALPHA))
        deadline = time.monotonic() + 30
        while self.last_json(self.job("status", j["job"])).get("phase") != "queued":
            self.assertLess(time.monotonic(), deadline, "the fallback never queued for the lock")
            time.sleep(0.1)
        self.job("cancel", j["job"])
        r = self.job("wait", j["job"], "--max-wait", "30")
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        res = self.last_json(r)
        self.assertEqual((res["total"], res["caught"]), (0, 0))      # no mutation ran after the cancel

    def test_the_fallback_goes_back_to_the_mutate_phase_once_it_has_the_lock(self):
        self.unreachable_box_that_leaves_the_lock_held(2)
        seen = os.path.join(self.tmp.name, "phases.txt")
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        cmd = f'cat {self.jobs}/*/phase >> {seen}; echo >> {seen}; grep -q alpha code.txt'
        j = self.last_json(self.job("gate", b, "--max-wait", "0.1", "--cmd", cmd))
        r = self.job("wait", j["job"], "--max-wait", "60")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(seen) as fh:
            phases = fh.read().split()
        self.assertEqual(phases[-1], "mutate", phases)   # the run after the fallback, not "queued"
        self.assertEqual(self.last_json(self.job("status", j["job"]))["ranOn"], "local")

    def test_a_job_cancelled_while_the_box_run_ends_could_not_reach_does_not_fall_back(self):
        # the cancel (SIGTERM to the job's runner) lands during the box run; running the batch here anyway would ignore it
        self.fake_mutbox('kill -TERM $PPID\nsleep 1\necho "mutbox: could not reach the box" >&2\nexit 2\n')
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        j = self.last_json(self.job("gate", b, "--max-wait", "0.1", *GREP_ALPHA))
        r = self.job("wait", j["job"], "--max-wait", "30")
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        self.assertEqual(self.last_json(self.job("status", j["job"])).get("ranOn"), "mutbox")


@own_tests_only
class NoHostForTheDefaultBox(unit.NoHostForTheDefaultBox):
    def test_a_host_that_resolves_is_still_used(self):
        self.fake_ssh("hostname 127.0.0.1", "bareword", "proxyusefdpass no")
        out = os.path.join(self.tmp.name, "run.txt")
        j = self.gate("--out", out)
        with open(out) as fh:
            self.assertRegex(fh.readline(), r"^1/1 CAUGHT ")      # no note, so no line for one
        self.assertEqual(j["ranOn"], "mutbox", j)
        self.assertEqual(self.ssh_calls(), ["mutbox-worker worker --timeout 60"])
        self.assertNotIn("boxNote", j)

    def test_a_host_behind_a_proxy_is_still_used(self):
        # the proxy resolves the name, not this machine
        for line in ("proxyjump bastion", "proxycommand nc %h %p"):
            with self.subTest(line):
                shutil.rmtree(os.path.join(self.tmp.name, "fakessh"), ignore_errors=True)
                self.fake_ssh("hostname inside.invalid", line)
                self.assertEqual(self.gate()["ranOn"], "mutbox")

    def test_a_named_box_is_still_tried(self):
        self.fake_ssh("hostname no-such-box.invalid")
        for name, value in (("MUTBOX_HOSTS", "somebox"), ("MUTBOX_HOSTS", "somebox,"), ("MUTBOX_TRANSPORT", "ssh somebox worker")):
            with self.subTest(value):
                self.env.pop("MUTBOX_HOSTS", None)
                self.env[name] = value
                self.assertEqual(self.gate()["ranOn"], "mutbox")


@own_tests_only
class JobCap(unit.JobCap):
    def test_a_hung_local_run_is_stopped_at_the_cap_frees_the_lock_and_fails_the_job(self):
        r = self.capped("--cmd", "sleep 60")      # the real mutate: its own baseline hangs, is told to stop and restores the file
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(j["problem"], self.timed_out("local mutate", "0.4"))      # the stated limit is the one in force
        self.assertEqual((j["exit"], j["total"], j["caught"], j["survived"], j["survivors"], j["ranOn"]), (2, 0, 0, 0, [], "local"))
        self.assertIs(j["restored"], True)
        self.assertEqual(self.content(), "alpha\nbeta\n")
        self.assertGreaterEqual(j["wallS"], 0.4)
        self.assertLess(j["wallS"], 2.5)
        self.assert_lock_free()

    def test_a_hung_mutbox_run_is_stopped_at_the_cap_and_is_not_run_again_here(self):
        path = os.path.join(self.tmp.name, "fake-mutbox")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\nexec sleep 60\n")
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTBOX"] = path
        self.env["MUTBOX_TRANSPORT"] = "unused-by-the-fake"      # a named box: the gate runs here when none is named
        r = self.capped(*GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["ranOn"], j["problem"]), (2, "mutbox", self.timed_out("mutbox", "0.4")), r.stdout + r.stderr)
        self.assertNotIn("boxNote", j)      # a hang on the box would hang here too: no local retry
        self.assertEqual((j["total"], j["caught"], j["survived"]), (0, 0, 0))

    def test_verdicts_printed_before_the_cap_are_not_counts_and_the_problem_says_how_many_ran(self):
        self.fake_mutate('echo "1/3 CAUGHT [m1 a] code.txt: x -> y (exit 1)"\n'
                         'echo "2/3 NOT-RUN [m2 b] code.txt: x -> y (OLD missing)"\nexec sleep 60\n')
        out = os.path.join(self.tmp.name, "run.out")
        r = self.capped(*GREP_ALPHA, "--out", out, entries=3)
        j = self.last_json(r)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(j["problem"], self.timed_out("local mutate", "0.4", ran=2, total=3))
        self.assertEqual((j["total"], j["caught"], j["survived"], j["notRun"], j["survivors"]), (0, 0, 0, 0, []))
        self.assertEqual(j["notRunLines"], ["2/3 NOT-RUN [m2 b] code.txt: x -> y (OLD missing)"])
        self.assertIn("1/3 CAUGHT", read_file(out))

    def test_a_mutate_that_does_not_restore_in_the_grace_time_is_killed_and_exit_3(self):
        self.fake_mutate('trap "" TERM\necho drift >> code.txt\nexec sleep 60\n')
        r = self.capped(*GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"]), (3, 3), r.stdout + r.stderr)
        self.assertIs(j["restored"], False)
        self.assertEqual(j["problem"], self.timed_out("local mutate", "0.4"))
        self.assertEqual((j["total"], j["caught"], j["survived"]), (0, 0, 0))
        self.assertGreaterEqual(j["wallS"], 0.7)      # cap 0.4 s + the whole 0.3 s grace before the KILL
        self.assertLess(j["wallS"], 2.5)
        self.assert_lock_free()

    def test_a_grandchild_of_a_hung_mutate_does_not_outlive_the_cap(self):
        """Only mutate's pid was signalled, so what it started (test commands, shard workers) lived on."""
        self.fake_mutate(self.GRANDCHILD.format(pidfile=os.path.join(self.tmp.name, "gc.pid")))
        r = self.capped(*GREP_ALPHA)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assert_dead(self.until_file("gc.pid"), "the grandchild of mutate")
        self.assert_lock_free()

    def test_a_child_of_a_hung_mutbox_run_does_not_outlive_the_cap(self):
        """Mutbox's ssh child was left behind (it holds the box's one-job lock there)."""
        path = os.path.join(self.tmp.name, "fake-mutbox")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\n" + self.GRANDCHILD.format(pidfile=os.path.join(self.tmp.name, "ssh.pid")))
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTBOX"] = path
        self.env["MUTBOX_TRANSPORT"] = "unused-by-the-fake"      # a named box: the gate runs here when none is named
        r = self.capped(*GREP_ALPHA)
        self.assertEqual((r.returncode, self.last_json(r)["ranOn"]), (2, "mutbox"), r.stdout + r.stderr)
        self.assert_dead(self.until_file("ssh.pid"), "the ssh child of mutbox")

    def test_a_group_that_ignores_term_is_killed_after_the_grace_time(self):
        self.fake_mutate('trap "" TERM\n' + self.GRANDCHILD.format(pidfile=os.path.join(self.tmp.name, "gc.pid")))
        r = self.capped(*GREP_ALPHA)
        self.assertEqual((r.returncode, self.last_json(r)["problem"]), (2, self.timed_out("local mutate", "0.4")), r.stdout + r.stderr)
        self.assert_dead(self.until_file("gc.pid"), "the grandchild that ignores TERM")
        self.assert_lock_free()

    def test_a_cancel_stops_a_mutate_that_ignores_term_and_frees_the_lock(self):
        """After a cancel the loop only waited, so a TERM-ignoring mutate held the heavy lock for good."""
        self.fake_mutate('trap "" TERM\necho $$ > ' + os.path.join(self.tmp.name, "mutate.pid") + '\nsleep 300 &\nwait\n')
        job = self.detached(*[])
        pid = self.until_file("mutate.pid")
        self.assertEqual(self.job("cancel", job).returncode, 0)
        r = self.job("wait", job, "--max-wait", "20")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"], j["problem"]), (130, 130, "cancelled"), r.stdout + r.stderr)
        self.assertLess(j["wallS"], 3)
        self.assert_dead(pid, "mutate")
        self.assert_lock_free()

    def test_a_cancel_well_before_the_cap_ends_the_job_at_once_as_cancelled(self):
        """Cancel and cap together. The cap is far off here: the job must not wait for it."""
        self.fake_mutate("exec sleep 300\n")
        job = self.detached(cap="25")
        time.sleep(0.3)
        self.job("cancel", job)
        r = self.job("wait", job, "--max-wait", "20")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["exit"], j["problem"]), (130, 130, "cancelled"), r.stdout + r.stderr)
        self.assertLess(j["wallS"], 2)

    def test_a_cancel_that_arrives_after_the_cap_fired_is_still_a_cancel(self):
        """The cap has sent TERM and mutate is slow to stop when the cancel comes: cancel wins, exit 130."""
        mark, go = os.path.join(self.tmp.name, "term.mark"), os.path.join(self.tmp.name, "go")
        self.env["MUTATE_JOB_KILL_GRACE"] = "120"      # a limit, not a wait: mutate exits as soon as `go` appears
        self.fake_mutate(f"trap 'touch {mark}; while [ -d {self.tmp.name} ] && [ ! -e {go} ]; do sleep 0.05; done; exit 0' TERM\n"
                         "sleep 300 &\nwait\n")
        job = self.detached(cap="0.3")
        end = time.monotonic() + 60
        while not os.path.exists(mark) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(mark), "the cap never fired")
        self.assertEqual(self.job("cancel", job).returncode, 0)      # sent while mutate is still stopping
        open(go, "w").close()
        r = self.job("wait", job, "--max-wait", "30")
        self.assertEqual((r.returncode, self.last_json(r)["problem"]), (130, "cancelled"), r.stdout + r.stderr)

    def test_a_mutbox_run_stopped_by_the_cap_is_not_rerun_here_even_when_it_exits_2_without_a_summary(self):
        """A fake mutbox that dies on TERM exits -15, never 2; one that traps it and exits 2 looked like 'the box did not answer'."""
        path = os.path.join(self.tmp.name, "fake-mutbox")
        ran = os.path.join(self.tmp.name, "ran-here")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\ntrap 'exit 2' TERM\nsleep 300 &\nwait\n")
        os.chmod(path, 0o755)
        self.env["MUTATE_JOB_MUTBOX"] = path
        self.env["MUTBOX_TRANSPORT"] = "unused-by-the-fake"      # a named box: the gate runs here when none is named
        self.fake_mutate(f"touch {ran}\nexit 0\n")
        r = self.capped(*GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["ranOn"], j["problem"]), (2, "mutbox", self.timed_out("mutbox", "0.4")), r.stdout + r.stderr)
        self.assertNotIn("boxNote", j)
        self.assertFalse(os.path.exists(ran), "mutate ran here after the capped mutbox run")

    def test_a_mutate_that_restores_its_file_on_term_leaves_the_tree_clean_and_the_job_waits_no_longer_than_that(self):
        """TERM is what makes mutate restore; with a 30 s grace a prompt restore must not cost the grace."""
        self.env["MUTATE_JOB_KILL_GRACE"] = "30"
        self.fake_mutate("cp code.txt orig.bak\necho drift >> code.txt\ntrap 'cp orig.bak code.txt; rm orig.bak; exit 130' TERM\nsleep 300 &\nwait\n")
        r = self.capped(*GREP_ALPHA)
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["restored"], j["problem"]), (2, True, self.timed_out("local mutate", "0.4")), r.stdout + r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")
        self.assertLess(j["wallS"], 2.5)      # the grace time (30 s) is a limit, not a wait

    def test_the_fallback_run_gets_what_is_left_of_the_cap_not_a_second_cap(self):
        """the cap's clock starts at the batch, so a box run that burns 0.8 s of a 1 s cap and exits 2 with
        no summary leaves the local run 0.2 s, and the job times out near 1 s + grace, not 0.8 + 1 + grace."""
        self.env.setdefault("MUTATE_JOB_KILL_GRACE", "0.3")
        box = os.path.join(self.tmp.name, "fake-mutbox")
        with open(box, "w") as fh:
            fh.write('#!/bin/sh\nsleep 0.8\necho "mutbox: could not reach the box" >&2\nexit 2\n')
        os.chmod(box, 0o755)
        self.env["MUTATE_JOB_MUTBOX"], self.env["MUTBOX_TRANSPORT"] = box, "unused-by-the-fake"
        self.fake_mutate("exec sleep 300\n")
        j = self.last_json(self.capped(*GREP_ALPHA, cap="1"))
        self.assertEqual((j["problem"], j["ranOn"]), (self.timed_out("local mutate", "1"), "local"))
        self.assertGreaterEqual(j["wallS"], 1.0, j)
        self.assertLess(j["wallS"], 1.9, j)      # one cap (1 s) + grace plus slack; a second full cap puts it past 2.1 s

    def test_queue_time_on_the_box_to_local_fallback_does_not_eat_the_cap(self):
        """the heavy lock is held for 5 s, longer than the 3 s cap; the local run still gets the cap's remainder."""
        self.queued_fallback(0.8)
        self.fake_mutate('sleep 0.3\necho "1/1 CAUGHT [m1 x] code.txt: alpha -> ALPHA (exit 1)"\necho "1 caught, 0 survived, 0 not run"\nexit 0\n')
        r = self.capped(*GREP_ALPHA, cap="0.6")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["problem"], j["total"], j["caught"], j["ranOn"]), (0, "", 1, 1, "local"), r.stdout + r.stderr)
        self.assertGreaterEqual(j["queuedS"], 0.6)

    def test_the_cap_still_bounds_the_local_run_after_a_long_queue(self):
        """The queue is not charged, but the local run is killed at what was left before it: ~3 s after the lock, not never."""
        self.queued_fallback(0.8)
        self.fake_mutate("exec sleep 300\n")
        j = self.last_json(self.capped(*GREP_ALPHA, cap="0.4"))
        self.assertEqual((j["problem"], j["ranOn"]), (self.timed_out("local mutate", "0.4"), "local"))
        self.assertGreaterEqual(j["wallS"], 1.0, j)      # 0.8 s queue + most of the 0.4 s remainder (a zero-second run ends at 0.8 s)
        self.assertLess(j["wallS"], 2.5, j)      # queue + cap + grace + slack

    def test_a_dead_runners_cleanup_kills_a_group_member_that_outlives_its_leader(self):
        """the leader in mutate.pid exits on TERM and is reaped, a child in its group ignores TERM: KILL still reaches it."""
        self.env["MUTATE_JOB_KILL_GRACE"] = "0.3"
        kid = os.path.join(self.tmp.name, "kid-pid")
        self.fake_mutate(f"sh -c 'trap \"\" TERM; echo $$ > {kid}; while :; do sleep 1; done' &\n"
                         f'trap "exit 0" TERM\necho $$ > {os.path.join(self.tmp.name, "mutate-pid")}\nwhile :; do sleep 1; done\n')
        job = self.detached(*GREP_ALPHA, cap="300")
        self.until_file("mutate-pid")
        kpid = self.until_file("kid-pid")
        with open(os.path.join(self.jobs, job, "pid")) as fh:
            os.kill(int(fh.read()), signal.SIGKILL)
        time.sleep(0.3)
        self.assertTrue(load_module().alive(int(kpid)))
        r = self.job("wait", job, "--max-wait", "10", timeout=30)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assert_dead(kpid, "the child the dead runner's mutate left behind", limit=5)
        self.assert_lock_free()

    def test_a_dead_runner_leaves_no_mutate_group_behind_even_one_that_ignores_term(self):
        """wait_for's dead-runner cleanup kills the group in mutate.pid, TERM then KILL."""
        self.env["MUTATE_JOB_KILL_GRACE"] = "0.3"
        self.fake_mutate(f'trap "" TERM\necho $$ > {os.path.join(self.tmp.name, "mutate-pid")}\nwhile :; do sleep 1; done\n')
        job = self.detached(*GREP_ALPHA, cap="300")
        mpid = self.until_file("mutate-pid")
        with open(os.path.join(self.jobs, job, "mutate.pid")) as fh:
            self.assertEqual(fh.read().split()[0], mpid)
        with open(os.path.join(self.jobs, job, "pid")) as fh:
            os.kill(int(fh.read()), signal.SIGKILL)      # the runner only: mutate has its own session
        time.sleep(0.3)
        self.assertTrue(load_module().alive(int(mpid)))
        r = self.job("wait", job, "--max-wait", "10", timeout=30)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("died", self.last_json(r)["problem"])
        self.assert_dead(mpid, "the mutate the dead runner left behind", limit=5)
        self.assert_lock_free()

    def test_the_restore_grace_is_not_cut_by_max_wait(self):
        """the TERM-to-KILL grace is mutate's window to put its file back; --max-wait 0 must not make it 0 s."""
        self.env["MUTATE_JOB_KILL_GRACE"] = "10"
        self.fake_mutate(f'echo $$ > {os.path.join(self.tmp.name, "mutate-pid")}\necho drift >> code.txt\n'
                         'trap "sleep 0.5; sed -i /drift/d code.txt; exit 0" TERM\nwhile :; do sleep 0.2; done\n')
        job = self.detached(*GREP_ALPHA, cap="300")
        self.until_file("mutate-pid")
        with open(os.path.join(self.jobs, job, "pid")) as fh:
            os.kill(int(fh.read()), signal.SIGKILL)
        time.sleep(0.3)
        j = self.last_json(self.job("wait", job, "--max-wait", "0", timeout=30))
        self.assertEqual((j["exit"], j["restored"]), (2, True), j)
        self.assertNotIn("drift", self.content())

    def test_a_valid_cap_variable_is_honoured(self):
        self.fake_mutate("exec sleep 300\n")
        self.env["MUTATE_JOB_CAP"] = "0.4"
        j = self.last_json(self.capped(*GREP_ALPHA, cap=None))
        self.assertEqual(j["problem"], self.timed_out("local mutate", "0.4"))

    def test_a_fractional_cap_is_taken_as_given(self):
        self.fake_mutate("exec sleep 300\n")
        j = self.last_json(self.capped(*GREP_ALPHA, cap="0.5"))
        self.assertEqual(j["problem"], self.timed_out("local mutate", "0.5"))


@own_tests_only
class WorktreeGone(unit.WorktreeGone):
    def test_a_job_queued_behind_another_stops_when_its_worktree_is_removed(self):
        first = self.start(self.repo)
        self.phase_is(first, "baseline")
        second = self.start(self.second)
        self.phase_is(second, "queued")
        self.remove_second()
        r = self.job("wait", second, "--max-wait", "30")
        res = self.last_json(r)
        self.assertEqual((r.returncode, res["problem"], res["restored"]), (130, "reaped: worktree gone", True), r.stdout + r.stderr)
        self.assertFalse(self.lock_is_free())            # the first job still holds it: the reaped one never took it

    def test_a_job_in_its_baseline_stops_and_frees_the_lock_when_its_worktree_is_removed(self):
        job = self.start(self.second)
        self.phase_is(job, "baseline")
        self.remove_second()
        r = self.job("wait", job, "--max-wait", "30")
        res = self.last_json(r)
        self.assertEqual((r.returncode, res["problem"], res["restored"]), (130, "reaped: worktree gone", True), r.stdout + r.stderr)
        end = time.monotonic() + 10
        while not self.lock_is_free() and time.monotonic() < end:
            time.sleep(0.1)
        self.assertTrue(self.lock_is_free())

    def test_a_job_whose_worktree_is_gone_before_it_starts_says_why(self):
        first = self.start(self.repo)
        self.phase_is(first, "baseline")
        job = self.start(self.second)
        self.remove_second()
        r = self.job("wait", job, "--max-wait", "30")
        self.assertEqual((r.returncode, self.last_json(r)["problem"]), (130, "reaped: worktree gone"), r.stdout + r.stderr)

    def test_a_job_in_a_present_worktree_is_left_alone(self):
        job = self.start(self.second, "sleep 1; grep -q alpha code.txt")
        r = self.job("wait", job, "--max-wait", "60")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_reap_stops_a_job_whose_worktree_is_gone(self):
        self.env["MUTATE_JOB_WATCH"] = "1000"             # only the sweep may notice
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        job = self.start(self.second)
        self.phase_is(job, "baseline")
        self.remove_second()
        r = self.job("reap")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"reaped {job}", r.stdout)
        w = self.job("wait", job, "--max-wait", "30")
        self.assertEqual((w.returncode, self.last_json(w)["problem"]), (130, "reaped: worktree gone"), w.stdout + w.stderr)

    def test_a_job_on_the_mutation_box_stops_when_its_worktree_is_removed(self):
        fake = os.path.join(self.tmp.name, "fake-mutbox")
        with open(fake, "w") as fh:
            fh.write("#!/bin/sh\nexec sleep 30\n")
        os.chmod(fake, 0o755)
        self.env["MUTATE_JOB_MUTBOX"] = fake
        self.env["MUTBOX_TRANSPORT"] = "unused-by-the-fake"
        j = self.last_json(self.job("gate", self.b, "--dir", self.second, "--max-wait", "0.1", "--cmd", "true", "--timeout", "60"))["job"]
        self.started.append(j)
        self.phase_is(j, "mutate")
        self.remove_second()
        r = self.job("wait", j, "--max-wait", "15")      # the fake mutbox sleeps 30 s
        res = self.last_json(r)
        self.assertEqual((r.returncode, res["problem"], res["ranOn"]), (130, "reaped: worktree gone", "mutbox"), r.stdout + r.stderr)

    def test_reap_leaves_a_live_job_in_a_present_worktree_alone(self):
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        job = self.start(self.second)
        self.phase_is(job, "baseline")
        r = self.job("reap")
        self.assertNotIn(job, r.stdout)
        self.assertNotIn("not a mutate-job", r.stdout)      # the job holding the lock is one
        self.assertEqual(self.last_json(self.job("status", job)).get("phase"), "baseline")

    def test_reap_gives_a_dead_job_the_cause(self):
        self.env["MUTATE_JOB_WATCH"] = "1000"
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        job = self.start(self.second)
        self.phase_is(job, "baseline")
        with open(os.path.join(self.jobs, job, "pid")) as fh:
            pid = int(fh.read())
        self.remove_second()
        os.killpg(pid, signal.SIGKILL)
        end = time.monotonic() + 10
        while os.path.exists(f"/proc/{pid}") and time.monotonic() < end:
            time.sleep(0.05)
        r = self.job("reap")
        self.assertIn("its process was already dead", r.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.jobs, job, "result.json")))      # the sweep wrote it, not the waiter
        w = self.job("wait", job, "--max-wait", "30")
        self.assertEqual(w.returncode, 2, w.stdout + w.stderr)
        self.assertTrue(self.last_json(w)["problem"].startswith("job died: worktree gone"), w.stdout)
        self.assertTrue(self.last_json(w)["restored"])      # nothing of the batch was touched

    def test_a_job_in_its_mutate_phase_stops_mutate_too_when_its_worktree_is_removed(self):
        fake = os.path.join(self.tmp.name, "slow-mutate")
        with open(fake, "w") as fh:
            fh.write('#!/bin/sh\n[ "$1" = "--check" ] && exit 0\nexec sleep 30\n')
        os.chmod(fake, 0o755)
        self.env["MUTATE_JOB_MUTATE"] = fake
        j = self.last_json(self.job("gate", self.b, "--dir", self.second, "--max-wait", "0.1", "--cmd", "true", "--timeout", "60"))["job"]
        self.phase_is(j, "mutate")
        self.remove_second()
        r = self.job("wait", j, "--max-wait", "15")      # mutate sleeps 30 s: the job ends sooner only if the stop reached it
        self.assertEqual((r.returncode, self.last_json(r)["problem"]), (130, "reaped: worktree gone"), r.stdout + r.stderr)

    def test_a_plain_cancel_of_a_job_that_changed_a_file_is_not_reported_restored(self):
        job = self.start(self.second, "echo x >> code.txt; sleep 30")
        self.phase_is(job, "baseline")
        self.job("cancel", job)
        res = self.last_json(self.job("wait", job, "--max-wait", "30"))
        self.assertEqual((res["problem"], res["restored"]), ("cancelled", False))

    def test_a_real_job_from_before_pidstart_was_recorded_is_still_cancelled_and_reaped(self):
        self.env["MUTATE_JOB_REAP_MIN_AGE"] = "0"
        self.env["MUTATE_JOB_WATCH"] = "1000"
        first = self.start(self.second)
        self.phase_is(first, "baseline")
        os.unlink(os.path.join(self.jobs, first, "pidstart"))      # an older job: the command line names its directory
        self.assertEqual(self.job("cancel", first).returncode, 0)
        self.assertEqual(self.job("wait", first, "--max-wait", "30").returncode, 130)
        third = os.path.join(self.tmp.name, "repo3")
        shutil.copytree(self.repo, third)
        old = self.start(third)
        self.phase_is(old, "baseline")
        os.unlink(os.path.join(self.jobs, old, "pidstart"))
        shutil.rmtree(third)
        self.assertIn(f"reaped {old}", self.job("reap").stdout)
        self.assertEqual(self.job("wait", old, "--max-wait", "30").returncode, 130)


@own_tests_only
class HeldLockGoesToTheBox(unit.HeldLockGoesToTheBox):
    def until_queued(self, *args):
        """Start a job and wait until it says it is queued; its id."""
        b = self.batch([self.mut("m1", "alpha", "ALPHA")])
        job = self.last_json(self.job("gate", b, "--max-wait", "0.1", *args))["job"]
        unit.Waiting.until_phase(self, job, "queued", limit=120)
        return job

    def assert_queues(self):
        self.hold(600)
        job = self.until_queued(*GREP_ALPHA)
        r = self.job("wait", job, "--max-wait", "0.1")
        self.assertEqual((r.returncode, self.last_json(r)["phase"]), (10, "queued"), r.stdout + r.stderr)
        self.job("cancel", job)

    def release_once_queued(self, *args):
        """The lock is held until the job is queued for it, however long that takes, then freed; the finished job's `wait`."""
        holder = self.hold(600)
        job = self.until_queued(*args)
        os.killpg(holder.pid, signal.SIGKILL)
        return self.job("wait", job, "--max-wait", "120", timeout=150)

    def test_with_the_box_off_a_held_lock_still_queues(self):
        self.assert_queues()

    def test_with_no_host_for_the_box_a_held_lock_still_queues(self):
        NoHostForTheDefaultBox.fake_ssh(self, "hostname no-such-box.invalid")
        self.env.pop("MUTATE_JOB_MUTBOX")
        self.assert_queues()

    def test_a_box_that_cannot_be_reached_then_queues_times_a_baseline_and_runs_here(self):
        OnTheMutationBox.fake_mutbox(self, 'echo "mutbox: could not reach a free box" >&2\nexit 2\n')
        r = self.release_once_queued(*self.counted())
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["ranOn"], j["caught"], j["problem"]), (0, "local", 1, ""), r.stdout + r.stderr)
        self.assertEqual(self.local_runs(), 5)      # two baseline runs once the lock was free, then mutate's own, the mutation and the catch's unchanged rerun
        self.assertEqual(j["timeoutS"], 60)      # sized from the baseline here, not the box's 600
        self.assertIsNotNone(j["baselineS"])
        self.assertIn("could not reach", j["boxNote"])
        self.assertIn("queuedS", j)

    def test_the_baseline_after_a_failed_box_run_still_holds_the_lock(self):
        lock, seen = self.env["HEAVY_LOCK"], os.path.join(self.tmp.name, "lock-state")
        OnTheMutationBox.fake_mutbox(self, 'echo "mutbox: could not reach a free box" >&2\nexit 2\n')
        cmd = f"if flock -n {lock} true; then echo free; else echo held; fi >> {seen}; grep -q alpha code.txt"
        r = self.release_once_queued("--cmd", cmd)
        self.assertEqual(self.last_json(r)["ranOn"], "local", r.stdout + r.stderr)
        with open(seen) as fh:
            self.assertEqual(set(fh.read().split()), {"held"})

    def test_a_red_baseline_after_a_failed_box_run_is_the_problem(self):
        OnTheMutationBox.fake_mutbox(self, 'echo "mutbox: could not reach a free box" >&2\nexit 2\n')
        r = self.release_once_queued("--cmd", "grep -q gamma code.txt")
        j = self.last_json(r)
        self.assertEqual((r.returncode, j["ranOn"]), (2, "local"), r.stdout + r.stderr)
        self.assertIn("fails on the unchanged tree", j["problem"])

    def test_a_fallback_that_times_a_baseline_gets_a_cap_from_that_timeout(self):
        OnTheMutationBox.fake_mutbox(self, 'sleep 2\necho "mutbox: could not reach a free box" >&2\nexit 2\n')
        j = self.last_json(self.release_once_queued(*GREP_ALPHA))
        self.assertEqual((j["ranOn"], j["timeoutS"]), ("local", 60), j)
        self.assertEqual(j["jobCapS"], math.ceil(1.5 * 60) + 300, j)      # from the baseline's 60 s (the floor), not the held route's 480 (the box run's time comes off the clock, not this figure)

    def test_the_fallback_gets_the_baselines_cap_less_the_box_run_not_what_was_left_of_the_held_cap(self):
        OnTheMutationBox.fake_mutbox(self, 'sleep 2\necho "mutbox: could not reach a free box" >&2\nexit 2\n')
        j = self.last_json(self.release_once_queued(*GREP_ALPHA))
        full = math.ceil(1.5 * 60) + 300
        self.assertLessEqual(j["fallbackCapS"], full - 2, j)      # the box run's 2 s came off the clock
        self.assertGreater(j["fallbackCapS"], full - 10, j)      # not the held cap's 480 less the box run

    def test_a_fallback_off_the_free_route_reports_what_was_left(self):
        OnTheMutationBox.fake_mutbox(self, 'sleep 1\necho "mutbox: could not reach a free box" >&2\nexit 2\n')
        j = self.last_json(self.job("gate", self.batch([self.mut("m1", "alpha", "ALPHA")]), *GREP_ALPHA))
        self.assertLessEqual(j["fallbackCapS"], j["jobCapS"] - 1, j)

    def test_a_default_box_whose_port_does_not_answer_queues_here_without_trying_ssh(self):
        self.env.pop("MUTATE_JOB_MUTBOX")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        NoHostForTheDefaultBox.fake_ssh(self, "hostname 127.0.0.1", f"port {port}")
        self.assert_queues()
        self.assertFalse(os.path.exists(self.tried))      # no ssh to a box that is down


class CachedTimeouts(Base):
    """A timeout is remembered by the baseline of the mutant's OWN command, not of the batch's slowest one."""

    def test_a_slower_command_in_the_batch_does_not_make_a_stored_timeout_hide_a_survivor(self):
        self.env.update({"MUTATE_JOB_TIMEOUT_FLOOR": "1", "MUTATE_FREE_CORES": "4"})
        slow_mutant = {**self.mut("m1", "alpha", "ALPHA"), "cmd": "if grep -q ALPHA code.txt; then sleep 5; fi"}
        fast = {**self.mut("m2", "beta", "BETA"), "cmd": "grep -q beta code.txt"}
        first = self.last_json(self.job("gate", self.batch([slow_mutant, fast]), "--shards", "2", "--cache"))
        self.assertEqual((first["unresolved"], first["caught"]), (1, 1), first)      # 5 s is over the 1 s limit: stored
        slower = {**self.mut("m3", "alpha", "Alpha"), "cmd": "sleep 3; grep -q alpha code.txt"}      # raises the limit to 10 s
        r = self.job("gate", self.batch([slow_mutant, fast, slower]), "--shards", "2", "--cache", "--max-wait", "50")
        j = self.last_json(r)
        self.assertEqual((j["unresolved"], [x["id"] for x in j["survivors"]]), (0, ["m1"]), j)      # m1 ran again, and passes

    def test_a_command_the_coverage_map_narrows_to_the_same_one_does_not_reuse_the_record(self):
        # both commands narrow to `unittest test_a`, so the key is the same; the second one's baseline and limit are larger
        self.env.update({"MUTATE_JOB_TIMEOUT_FLOOR": "2", "MUTATE_FREE_CORES": "4"})
        self.write("price.py", "def f(x):\n    return x + 1\ndef g(x):\n    return x\n")
        for name, body in (("test_a", "self.assertEqual(price.f(1), 2)"), ("test_o", "pass"), ("test_slow", "time.sleep(3)")):
            self.write(f"{name}.py", "import time, unittest, price\nclass T(unittest.TestCase):\n"
                       f"    def test_it(self):\n        {body}\n")
        subprocess.run(unit.GIT + ["-C", self.repo, "add", "-A"], check=True)
        subprocess.run(unit.GIT + ["-C", self.repo, "commit", "-qm", "py"], check=True)
        entries = [{"id": "m1", "file": "price.py", "old": "x + 1", "new": "x + 1 + (__import__('time').sleep(5) or 0)"},
                   {"id": "m2", "file": "code.txt", "old": "beta", "new": "BETA", "cmd": "grep -q beta code.txt"}]
        first = self.last_json(self.job("gate", self.batch(entries), "--shards", "2", "--cache", "--max-wait", "50",
                                        "--cmd", "python3 -m unittest test_a test_o"))
        self.assertEqual((first["unresolved"], first["caught"]), (1, 1), first)
        j = self.last_json(self.job("gate", self.batch(entries), "--shards", "2", "--cache", "--max-wait", "50",
                                    "--cmd", "python3 -m unittest test_a test_o test_slow"))
        self.assertEqual((j["unresolved"], [x["id"] for x in j["survivors"]]), (0, ["m1"]), j)


if __name__ == "__main__":
    unittest.main()
