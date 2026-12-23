"""`mutbox health` against a real worker started on this machine as the transport (no ssh): the smoke fixture really is
CAUGHT by `mutate` on the box, and a real process left in a removed job folder is counted through the real /proc."""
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
git_scrub.scrub()  # an inherited GIT_DIR would send this module's git into that repo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MUTBOX = os.path.join(ROOT, "bin", "mutbox")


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

    def test_a_healthy_worker_passes_all_three_and_the_smoke_mutant_is_really_caught(self):
        r, host = self.health()
        self.assertEqual((r.returncode, host["ok"]), (0, True), r.stdout + r.stderr)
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


if __name__ == "__main__":
    unittest.main()
