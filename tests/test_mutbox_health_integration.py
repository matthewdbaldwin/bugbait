"""`mutbox health` against a real worker started on this machine as the transport (no ssh): the smoke fixture really is
CAUGHT by `mutate` on the box, and a real process left in a removed job folder is counted through the real /proc.
The time-limit tests that sleep and end a box are here too, with test_mutbox_health's fake box."""
import contextlib
import functools
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import tarfile
import sys
import tempfile
import time
import unittest
os.environ["MUTATE_FREE_CORES"] = "64"      # the worker forwards this box's share; a pin, so the run does not depend on its load
os.environ["MUTBOX_ALLOW_OTHER_HOME"] = "1"      # under a temporary HOME mutbox would refuse this local box
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
from test_mutbox_health import HealthBase  # noqa: E402
git_scrub.scrub()  # an inherited GIT_DIR would send this module's git into that repo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MUTBOX = os.path.join(ROOT, "bin", "mutbox")


def needs_node(test):
    """Skip a test that runs Node where there is none; REQUIRE_NODE=1 (CI sets it) turns the skip into a failure."""
    @functools.wraps(test)
    def run(self):
        if not shutil.which("node"):
            if os.environ.get("REQUIRE_NODE"):
                self.fail("REQUIRE_NODE is set and there is no node on PATH")
            self.skipTest("needs node on PATH")
        return test(self)
    return run


class RealWorker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(os.path.realpath(self.tmp.name), "state")

    def health(self, *argv, **more):
        # MUTBOX_MIN_FREE_GB=0: how full this machine's disk happens to be is not what these tests are about
        env = {**os.environ, "MUTBOX_STATE": self.state, "MUTBOX_MIN_FREE_GB": "0", "MUTBOX_HOSTS": "",
               "MUTBOX_TRANSPORT": f"{sys.executable} {MUTBOX} worker", **more}
        r = subprocess.run([sys.executable, MUTBOX, "health", "--json", *argv], env=env, text=True, capture_output=True,
                           timeout=300, cwd=self.tmp.name)
        self.assertNotIn("Traceback", r.stderr)
        return r, json.loads(r.stdout)["hosts"][0]

    def test_a_healthy_worker_passes_its_checks_and_the_smoke_mutants_are_really_caught(self):
        r, host = self.health()
        if shutil.which("node"):
            self.assertEqual((r.returncode, host["ok"]), (0, True), r.stdout + r.stderr)
            self.assertEqual(host["node"], {"ok": True, "status": "ok", "detail": "Node smoke mutant CAUGHT"})
        else:      # the other three are checked on a machine without node too
            self.assertEqual((r.returncode, host["node"]["detail"]), (1, "node not found"), r.stdout + r.stderr)
        self.assertEqual((host["liveness"]["status"], host["liveness"]["verdict"]), ("ok", "CAUGHT"))
        self.assertEqual((host["stale"]["count"], host["disk"]["status"]), (0, "ok"))
        self.assertGreater(host["disk"]["cap_bytes"], 0)

    def test_a_process_left_in_a_removed_job_folder_is_counted_and_not_killed(self):
        gone = os.path.join(self.state, "jobs", "gone", "tree")
        os.makedirs(gone)
        left = subprocess.Popen(["sleep", "120"], cwd=gone)
        self.addCleanup(left.wait)
        self.addCleanup(left.kill)
        shutil.rmtree(os.path.join(self.state, "jobs", "gone"))
        time.sleep(1.1)      # so its age is at least a second
        r, host = self.health()
        self.assertEqual((r.returncode, host["stale"]["status"], host["stale"]["count"]), (1, "fail", 1), r.stdout + r.stderr)
        self.assertGreaterEqual(host["stale"]["oldest_s"], 1)
        self.assertLess(host["stale"]["oldest_s"], 600)
        self.assertEqual(host["liveness"]["status"], "ok")      # the other checks still ran
        self.assertIsNone(left.poll())      # reported, never killed

    def test_a_marker_left_by_a_killed_worker_hides_a_process_only_while_a_job_holds_the_lock(self):
        dead = os.path.join(self.state, "jobs", "dead")
        os.makedirs(os.path.join(dead, "tree"))
        open(os.path.join(dead, ".running"), "w").close()
        left = subprocess.Popen(["sleep", "120"], cwd=os.path.join(dead, "tree"))
        self.addCleanup(left.wait)
        self.addCleanup(left.kill)

        def count():
            r = subprocess.run([sys.executable, MUTBOX, "worker-health"], capture_output=True, text=True, timeout=60,
                               env={**os.environ, "MUTBOX_STATE": self.state})
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)["stale"]["count"]
        lock = os.open(os.path.join(self.state, "lock"), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)      # as a running job holds it: read through the real /proc/locks
        self.assertEqual(count(), 0)
        fcntl.flock(lock, fcntl.LOCK_UN)
        self.assertEqual(count(), 1)

    def test_a_health_run_removes_no_job_folder_but_its_own(self):
        jobs = os.path.join(self.state, "jobs")
        old, small = os.path.join(jobs, "old"), os.path.join(jobs, "small")
        os.makedirs(old)
        os.makedirs(small)
        with open(os.path.join(old, "batch.json"), "w") as fh:
            fh.write("[]")
        with open(os.path.join(small, "big"), "wb") as fh:
            fh.write(os.urandom(3 * 1024 * 1024))
        two_days = time.time() - 2 * 86400
        os.utime(old, (two_days, two_days))
        # a cap of about 1 KB: a normal job would drop both folders to make room, and the 24-hour rule would drop the old one
        r, host = self.health(MUTBOX_JOBS_MAX_GB="0.000001")
        self.assertEqual(host["liveness"]["status"], "ok", r.stdout + r.stderr)
        self.assertEqual(host["disk"]["status"], "fail")      # over the cap is reported, not fixed
        self.assertEqual(sorted(os.listdir(jobs)), ["old", "small"])      # both kept, and the smoke job's own folder is gone
        self.assertEqual(os.listdir(old), ["batch.json"])
        self.assertEqual(os.path.getsize(os.path.join(small, "big")), 3 * 1024 * 1024)


def load():
    loader = importlib.machinery.SourceFileLoader("mutbox_script", MUTBOX)
    spec = importlib.util.spec_from_loader("mutbox_script", loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


class BoxBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(os.path.realpath(self.tmp.name), "state")
        self.jobs = os.path.join(self.state, "jobs")
        os.makedirs(os.path.join(self.jobs, "other"))
        self.env = {**os.environ, "MUTBOX_STATE": self.state}
        self.marker = os.path.join(self.tmp.name, "ran")

    def stream(self, cmd):
        """What `mutbox run` would send for a batch whose command is CMD."""
        buf = io.BytesIO()
        batch = [{"file": "code.txt", "old": "one", "new": "two", "cmd": cmd}]
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, text in ((".mutbox-request.json", json.dumps({"batch": batch, "cmd": None})), ("code.txt", "one\n")):
                info = tarfile.TarInfo(name)
                info.size = len(text)
                tar.addfile(info, io.BytesIO(text.encode()))
        return buf.getvalue()

    def run_box(self, word, stdin=b"", *argv, **env):
        return subprocess.run([sys.executable, MUTBOX, word, *argv], input=stdin, capture_output=True, timeout=120,
                              env={**self.env, **env})


class WorkerSmoke(BoxBase):
    """`mutbox worker-smoke`, the box's side of the liveness check: the box's own fixture, nothing of the caller's, and no
    folder removed but its own."""

    def test_the_boxs_own_fixture_is_caught_and_its_folder_is_gone_afterwards(self):
        r = self.run_box("worker-smoke")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"1/1 CAUGHT", r.stdout)
        self.assertIn(b"smoke.py", r.stdout)
        self.assertEqual(os.listdir(self.jobs), ["other"])

    @needs_node
    def test_the_node_fixture_is_caught_too_after_the_first_and_the_exit_code_is_the_first_jobs(self):
        r = self.run_box("worker-smoke")
        lines = r.stdout.decode().splitlines()
        self.assertEqual((r.returncode, lines[-1]), (0, "node-smoke: ok"), r.stderr)
        self.assertRegex(lines[1], r"^1/1 CAUGHT smoke\.py")      # where a mutbox from before the Node job reads its verdict
        self.assertEqual(sum(ln.startswith("1/1 ") for ln in lines), 1)
        self.assertEqual(os.listdir(self.jobs), ["other"])

    @needs_node
    def test_the_node_fixture_needs_its_dependency_from_node_modules(self):
        m = load()
        m.NODE_SMOKE = {k: v for k, v in m.NODE_SMOKE.items() if "node_modules" not in k}
        job = os.path.join(self.tmp.name, "job")
        os.makedirs(os.path.join(job, "tmp"))
        env = {"PATH": os.environ["PATH"], "HOME": job, "TMPDIR": os.path.join(job, "tmp"), "CI": "1",
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
        lock = os.open(os.path.join(self.tmp.name, "lock"), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, lock)
        os.set_inheritable(lock, True)
        self.assertRegex(m.node_smoke(job, env, 120.0, lock), r"^fail: exit 2: ")      # a red baseline, never "ok"
        with open(os.path.join(job, "node-out")) as fh:      # the baseline is what was red, and mutate's stderr is kept
            self.assertIn("mutate: baseline red (exit 1): CMD [cd web && node --test sum.test.js]", fh.read())

    def test_a_box_without_node_says_so_and_the_first_job_still_passes(self):
        only = os.path.join(self.tmp.name, "bin")      # every program this machine has but node
        os.makedirs(only)
        for d in reversed(os.environ["PATH"].split(os.pathsep)):
            for name in (os.listdir(d) if os.path.isdir(d) else ()):
                if name not in ("node", "nodejs") and not os.path.lexists(os.path.join(only, name)):
                    os.symlink(os.path.join(d, name), os.path.join(only, name))
        r = self.run_box("worker-smoke", PATH=only)
        self.assertEqual((r.returncode, r.stdout.decode().splitlines()[-1]), (0, "node-smoke: fail: node not found"), r.stderr)
        self.assertIn(b"1/1 CAUGHT", r.stdout)
        self.assertEqual(os.listdir(self.jobs), ["other"])

    def test_when_the_first_job_does_not_pass_the_node_job_is_not_run(self):
        m = load()
        m.run_mutate = lambda *a, **k: 1
        m.node_smoke = lambda *a: self.fail("the Node job ran")
        out = io.TextIOWrapper(io.BytesIO())
        os.environ["MUTBOX_STATE"], before = self.state, os.environ.get("MUTBOX_STATE")
        self.addCleanup(lambda: os.environ.pop("MUTBOX_STATE") if before is None else os.environ.update(MUTBOX_STATE=before))
        with contextlib.redirect_stdout(out):
            self.assertEqual(m.worker([], smoke=True), 1)
        out.flush()
        self.assertNotIn(b"node-smoke", out.buffer.getvalue())

    def test_a_stream_sent_with_it_is_not_read_and_its_command_never_runs(self):
        hostile = self.stream(f"touch {self.marker}; false")
        self.assertEqual(self.run_box("worker", hostile).returncode, 2)      # the same stream as a job: its command runs (red baseline)
        self.assertTrue(os.path.exists(self.marker))
        os.unlink(self.marker)
        for stdin in (hostile, b"not a tar stream at all" * 1000, os.urandom(3 * 1024 * 1024)):
            r = self.run_box("worker-smoke", stdin)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(b"1/1 CAUGHT", r.stdout)
            self.assertIn(b"smoke.py: 'a + b' -> 'a - b'", r.stdout)      # the built-in mutant's verdict, not the stream's
            self.assertFalse(os.path.exists(self.marker))
        left = [n for n in os.listdir(self.jobs) if n != "other"]
        self.assertEqual(len(left), 1)      # the one folder the `worker` job above made; no smoke job left one

    def test_a_floor_that_refuses_every_job_does_not_stop_the_smoke_job_and_the_disk_check_says_so(self):
        floor = {"MUTBOX_MIN_FREE_GB": "999999"}
        refused = self.run_box("worker", self.stream(f"touch {self.marker}"), **floor)
        self.assertEqual(refused.returncode, 2)
        self.assertIn(b"refused", refused.stderr)
        self.assertFalse(os.path.exists(self.marker))
        r = self.run_box("worker-smoke", self.stream(f"touch {self.marker}"), **floor)
        self.assertEqual(r.returncode, 0, r.stderr)      # the fixture is a few KB: it runs, and says the box can run a job
        self.assertFalse(os.path.exists(self.marker))      # and that is no way round the floor for a caller's command
        env = {**self.env, **floor, "MUTBOX_HOSTS": "", "MUTBOX_TRANSPORT": f"{sys.executable} {MUTBOX} worker"}
        h = subprocess.run([sys.executable, MUTBOX, "health", "--json"], env=env, text=True, capture_output=True, timeout=300)
        host = json.loads(h.stdout)["hosts"][0]
        self.assertEqual((h.returncode, host["disk"]["status"], host["liveness"]["status"]), (1, "fail", "ok"), h.stderr)

    def test_a_smoke_job_that_cannot_run_is_an_error_in_one_line_and_leaves_no_folder(self):
        r = self.run_box("worker-smoke", PATH="/nonexistent")      # no git, no python3 for the fixture's test
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(b"mutbox: ", r.stderr)
        self.assertNotIn(b"Traceback", r.stderr)
        self.assertNotIn(b"CAUGHT", r.stdout)
        self.assertEqual(os.listdir(self.jobs), ["other"])

    def test_it_takes_no_argument(self):
        for argv in (["--timeout", "5"], ["--shards", "2"], ["x"], [""]):
            r = self.run_box("worker-smoke", b"", *argv)
            self.assertEqual((r.returncode, r.stdout), (2, b""), argv)
            self.assertIn(b"takes no argument", r.stderr)
        self.assertEqual(os.listdir(self.jobs), ["other"])

    def test_a_box_with_a_job_running_answers_busy(self):
        lock = os.open(os.path.join(self.state, "lock"), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        r = self.run_box("worker-smoke")
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertEqual(os.listdir(self.jobs), ["other"])

    def test_a_smoke_job_stopped_halfway_still_removes_its_folder(self):
        p = subprocess.Popen([sys.executable, MUTBOX, "worker-smoke"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=self.env)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(p.stdout.readline(), b"mutbox: job started\n")
        self.assertEqual(len(os.listdir(self.jobs)), 2)      # its folder is there while it runs
        p.send_signal(signal.SIGTERM)      # what `health` sends when its time limit ends
        self.assertEqual(p.wait(30), 130)      # stopped as Ctrl-C stops a job
        p.stdout.close()
        p.stderr.close()
        self.assertEqual(os.listdir(self.jobs), ["other"])


class SwappedJobFolder(BoxBase):
    """A job's command runs as the worker user and can move its own job folder away and put a link in its place. What the
    worker removes and ends when the job is over is the folder it made, never what such a link points at."""

    def bystander(self):
        tree = os.path.join(self.jobs, "other", "tree")
        os.makedirs(tree)
        with open(os.path.join(tree, "kept"), "w") as fh:
            fh.write("x")
        p = subprocess.Popen(["sleep", "120"], cwd=tree)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p, tree

    def test_a_job_that_swaps_its_folder_for_a_link_gets_nothing_removed_through_it(self):
        bystander, tree = self.bystander()
        other = os.path.join(self.jobs, "other")
        r = self.run_box("worker", self.stream(f'J=$HOME; cd /; mv "$J" "$J.moved"; ln -s {other} "$J"; exit 1'))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertTrue(os.path.exists(os.path.join(tree, "kept")), "the other job's tree was removed through the link")
        self.assertIsNone(bystander.poll())
        self.assertIn(b"no longer the folder this job made", r.stderr)
        links = [n for n in os.listdir(self.jobs) if os.path.islink(os.path.join(self.jobs, n))]
        self.assertEqual(len(links), 1)      # left for the next job's clean-up, which unlinks it
        self.assertTrue(os.path.isdir(os.path.join(self.jobs, links[0] + ".moved", "tree")))      # the moved folder: untouched too

    def test_ending_a_jobs_processes_goes_by_the_path_recorded_when_its_folder_was_made(self):
        m = load()
        bystander, _ = self.bystander()
        job = os.path.join(self.jobs, "mine")
        os.makedirs(job)
        made = m.folder_made(job)
        own = subprocess.Popen(["sleep", "120"], cwd=job)
        self.addCleanup(own.wait)
        self.addCleanup(own.kill)
        self.assertTrue(m.still_that_folder(job, made))
        os.rename(job, job + ".moved")
        os.symlink(os.path.join(self.jobs, "other"), job)
        self.assertFalse(m.still_that_folder(job, made))      # a link now
        m.end_job_processes(made[0])      # even if it were called: the recorded path, not what the link resolves to
        time.sleep(0.3)
        self.assertIsNone(bystander.poll())
        os.unlink(job)
        os.symlink(job + ".moved", job)
        self.assertFalse(m.still_that_folder(job, made))      # a link to the very folder that was made is still a link
        os.unlink(job)
        os.makedirs(job)
        self.assertFalse(m.still_that_folder(job, made))      # a folder of that name again, but not the one that was made
        os.rmdir(job)
        os.rename(job + ".moved", job)
        self.assertTrue(m.still_that_folder(job, made))
        m.end_job_processes(made[0])
        self.assertEqual(own.wait(10), -9)      # its own leftover is ended


class SlowLiveness(HealthBase):
    """The liveness time limit against the fake box of test_mutbox_health: these wait it out and end the box."""

    def test_a_box_that_answers_nothing_within_the_limit(self):
        host, rc = self.one("--timeout", "5", smoke="hang")
        live = host["liveness"]
        self.assertEqual((rc, live["ok"], live["status"]), (1, False, "no-answer"))
        self.assertIn("no verdict within 5 s", live["detail"])      # the smoke job's limit, not the report's
        self.assertTrue(host["disk"]["ok"])

    def test_a_smoke_job_given_up_on_is_asked_to_stop_so_a_local_worker_can_clean_up(self):
        entry = self.box(smoke="hang")
        r = self.health("--json", "--timeout", "5", hosts=[entry])
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertTrue(os.path.exists(entry.split()[2] + ".log.term"))      # SIGTERM first, not SIGKILL


class SlowNode(HealthBase):
    """The two smoke jobs' time limits, against the same fake box."""

    def test_a_first_job_past_the_limit_is_no_answer_and_the_node_job_was_not_run(self):
        host, rc = self.one("--timeout", "5", smoke="hang")
        self.assertEqual((rc, host["disk"]["status"], host["liveness"]["status"], host["node"]["status"]),
                         (1, "ok", "no-answer", "not-run"))
        self.assertEqual(host["node"]["detail"], "not run: the box did not answer")

    def test_the_node_jobs_limit_is_not_a_second_whole_wait(self):
        host, rc = self.one("--timeout", "6", node_takes=7.5)      # over 6 s after the verdict, under 2 whole waits
        self.assertEqual((rc, host["liveness"]["status"], host["node"]["status"]), (1, "ok", "no-answer"), host)

    def test_the_node_job_has_a_limit_of_its_own_counted_from_the_first_verdict(self):
        host, rc = self.one("--timeout", "8", first_takes=4, node_takes=5)      # 9 s of jobs, each inside 8
        self.assertEqual((rc, host["liveness"]["status"], host["node"]["status"]), (0, "ok", "ok"), host)

    def test_liveness_times_the_first_job_not_the_node_job(self):
        t0 = time.monotonic()
        host, rc = self.one("--timeout", "30", node_takes=6)
        took = time.monotonic() - t0
        self.assertEqual(rc, 0, host)
        # the Node job's 6 s are not in the figure, however slowly the box started (0.1: the figure is rounded)
        self.assertGreaterEqual(took - host["liveness"]["seconds"], 5.9)
        self.assertEqual(host["liveness"]["detail"], f"smoke mutant CAUGHT in {host['liveness']['seconds']:.1f} s")

    def test_a_wrong_verdict_from_a_box_that_does_not_end_gets_no_second_wait(self):
        entry, m = self.box(smoke="survived-hang", first_takes=3), load()
        t0 = time.monotonic()
        live, node = m.smoke(entry.split(), 8)      # the smoke call alone, so the report's time is not in `took`
        took = time.monotonic() - t0
        self.assertEqual((live["status"], node["status"]), ("wrong-verdict", "not-run"))
        self.assertLess(live["seconds"], 7)      # the first job's time, not the whole wait
        # One wait of 8 s ends at most 5 s after a verdict that took 3 or more: the later the box, the sooner after it.
        # Were a SURVIVED box given the second wait too, that would end a whole 8 s after the verdict, however late the box.
        self.assertLess(took - live["seconds"], 6.5)

    def test_a_transport_asked_without_the_second_wait_is_late_whatever_it_wrote(self):
        m = load()
        with self.assertRaises(m.Late):      # the health report's call: nothing watches it, so no second wait
            m.ask([sys.executable, "-c", "import time; print('1/1 CAUGHT x', flush=True); time.sleep(30)"], 5, 4096)


class SlowAsking(unittest.TestCase):
    """`ask` with real child processes: the ones it waits out and kills, and one that holds its pipes."""

    def test_ask_closes_both_pipes_however_it_ends(self):
        m, started = load(), []
        popen = m.subprocess.Popen

        def keep(*a, **k):
            started.append(popen(*a, **k))
            return started[-1]
        m.subprocess = type("S", (), {**vars(subprocess), "Popen": staticmethod(keep)})
        m.ask([sys.executable, "-c", "print('x')"], 30, 4096)
        with self.assertRaises(m.Late):
            m.ask([sys.executable, "-c", "import time; time.sleep(30)"], 1, 4096)
        with self.assertRaises(m.Flood):
            m.ask([sys.executable, "-c", "print('x' * 100000)"], 30, 16)
        self.assertEqual([(p.stdout.closed, p.stderr.closed) for p in started], [(True, True)] * 3)

    def test_ask_leaves_a_pipe_open_that_another_process_still_holds_and_returns(self):
        m = load()
        real = m.threading.Thread

        class Impatient(real):
            def join(self, timeout=None):
                super().join(0.2)
        m.threading = type("T", (), {"Thread": Impatient})
        child = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'])"
        t0 = time.monotonic()
        self.assertEqual(m.ask([sys.executable, "-c", child], 30, 4096)[0], 0)
        self.assertLess(time.monotonic() - t0, 6)      # it did not wait for the process holding the pipes


if __name__ == "__main__":
    unittest.main()
