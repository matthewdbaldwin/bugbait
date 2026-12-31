"""Tests for `mutbox health` (the caller's side: one report per worker box, an exit code a scheduled job can read) and
`mutbox worker-health` (the box's side: a read-only report of its disk and of processes left behind by ended jobs).
The boxes are fake transport programs and the process table is a fake /proc folder: no ssh, no real disk filled."""
import contextlib
import errno
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
os.environ["MUTBOX_ALLOW_OTHER_HOME"] = "1"      # under a temporary HOME mutbox would contact none of these tests' fake boxes
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()  # an inherited GIT_DIR would send this module's git into that repo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MUTBOX = os.path.join(ROOT, "bin", "mutbox")
GB = 1024 ** 3
# Every fake box answers this many seconds late: MUTBOX_TEST_LATE_S=1.5 stands for a loaded runner, and the tests with a
# time limit must pass there too.
LATE_S = float(os.environ.get("MUTBOX_TEST_LATE_S") or 0)

# A stand-in for a box: `python3 box.py CONF.json worker-health` prints the report CONF holds, and
# `python3 box.py CONF.json worker-smoke` answers the smoke job the way CONF["smoke"] says.
FAKE_BOX = r'''
import json, os, sys, time
conf = json.load(open(sys.argv[1]))


def flood():      # write without end, keeping count of what the reader took, until killed
    sent, fd = 0, os.open(conf["log"] + ".bytes", os.O_CREAT | os.O_WRONLY)
    while True:
        sent += os.write(1, b"x" * 65536)
        os.pwrite(fd, b"%20d" % sent, 0)


with open(conf["log"], "a") as fh:      # what the box was asked, and how many bytes came with it
    fh.write(" ".join(sys.argv[2:]) + (" stdin=%d" % len(sys.stdin.buffer.read()) if conf.get("count_stdin") else "") + "\n")
smoke = conf.get("smoke", "caught")
if sys.argv[2] == "worker-smoke" and smoke == "hang":      # before the lateness: a SIGTERM during it is still recorded
    import signal
    signal.signal(signal.SIGTERM, lambda *_: (open(conf["log"] + ".term", "w").close(), sys.exit(143)))
time.sleep(conf["late"])
if sys.argv[2] == "worker-health":
    if conf.get("report_hang"):
        time.sleep(60)
    if conf.get("report_flood"):
        flood()
    sys.stderr.write(conf.get("report_err", ""))
    sys.stdout.write(conf["report"] if isinstance(conf["report"], str) else json.dumps(conf["report"]))
    sys.exit(conf.get("report_rc", 0))
if smoke == "unreachable":
    sys.exit(255)
if smoke == "busy":
    sys.stderr.write("mutbox: busy: a job is already running on this box\n")
    sys.exit(75)
if smoke == "hang":
    time.sleep(60)
if smoke == "flood":
    flood()
if smoke == "error":
    sys.stderr.write("mutbox: refused: only 0.1 GB could be free on this box\n")
    sys.exit(2)
sys.stdout.write("mutbox: job started\n")
sys.stdout.flush()
time.sleep(conf.get("first_takes", 0))
if smoke in ("survived", "survived-hang"):
    sys.stdout.write("1/1 SURVIVED smoke.py: 'a + b' -> 'a - b'\n0 caught, 1 survived, 0 not run\n")
    sys.stdout.flush()
    time.sleep(60 if smoke == "survived-hang" else 0)
    sys.exit(1)
sys.stdout.write("1/1 CAUGHT smoke.py: 'a + b' -> 'a - b'\n1 caught, 0 survived, 0 not run\n")
sys.stdout.flush()
time.sleep(conf.get("node_takes", 0))      # the Node job, after the first job's verdict is out
sys.stdout.write(conf.get("node", "node-smoke: ok\n"))      # "" is a worker from before the Node smoke job
sys.stdout.flush()
time.sleep(conf.get("then_hangs", 0))      # a box that answered and then did not end
'''


def load():
    loader = importlib.machinery.SourceFileLoader("mutbox_script", MUTBOX)
    spec = importlib.util.spec_from_loader("mutbox_script", loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


def report(free=40, jobs=1, cap=30, floor=6, count=0, oldest=None):
    return {"disk": {"free_bytes": int(free * GB), "jobs_bytes": int(jobs * GB), "cap_bytes": cap * GB, "floor_bytes": floor * GB},
            "stale": {"count": count, "oldest_s": oldest}}


class HealthBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.script = os.path.join(self.tmp.name, "box.py")
        with open(self.script, "w") as fh:
            fh.write(FAKE_BOX)
        self.n = 0

    def box(self, rep=None, **conf):
        """A fake box as a MUTBOX_HOSTS entry; self.log(entry) is what it was asked."""
        self.n += 1
        path = os.path.join(self.tmp.name, f"box{self.n}.json")
        with open(path, "w") as fh:
            json.dump({"report": report() if rep is None else rep, "log": path + ".log", "late": LATE_S, **conf}, fh)
        return f"{sys.executable} {self.script} {path} worker"

    def log(self, entry):
        try:
            with open(entry.split()[2] + ".log") as fh:
                return fh.read().splitlines()
        except OSError:
            return []

    def health(self, *argv, hosts=(), env=None, drop=()):
        e = {**{k: v for k, v in os.environ.items() if k not in drop}, "MUTBOX_TRANSPORT": "", "MUTBOX_HOSTS": ",".join(hosts),
             **(env or {})}
        return subprocess.run([sys.executable, MUTBOX, "health", *argv], env=e, text=True, capture_output=True, timeout=120,
                              cwd=self.tmp.name)

    def one(self, *argv, **conf):
        """The single host object, and the exit code, for one fake box."""
        r = self.health("--json", *argv, hosts=[self.box(**conf)])
        self.assertNotIn("Traceback", r.stderr)
        doc = json.loads(r.stdout)
        self.assertEqual(doc["exit"], r.returncode, r.stderr)
        return doc["hosts"][0], r.returncode


class Disk(HealthBase):
    def test_a_box_with_room_and_jobs_under_the_cap_is_ok(self):
        host, rc = self.one()
        self.assertEqual((rc, host["ok"], host["disk"]["ok"], host["disk"]["status"]), (0, True, True, "ok"))

    def test_free_space_below_the_boxs_own_floor_fails(self):
        host, rc = self.one(rep=report(free=5.9, floor=6))
        self.assertEqual((rc, host["ok"], host["disk"]["ok"], host["disk"]["status"]), (1, False, False, "fail"))
        self.assertIn("free", host["disk"]["detail"])
        self.assertTrue(host["stale"]["ok"] and host["liveness"]["ok"])      # the other two checks still ran and passed

    def test_exactly_the_floor_free_is_ok(self):
        self.assertEqual(self.one(rep=report(free=6, floor=6))[1], 0)

    def test_min_free_gb_replaces_the_boxs_floor_both_ways(self):
        host, rc = self.one("--min-free-gb", "50", rep=report(free=40, floor=6))
        self.assertEqual((rc, host["disk"]["status"], host["disk"]["min_free_bytes"]), (1, "fail", 50 * GB))
        host, rc = self.one("--min-free-gb", "1.5", rep=report(free=2, floor=6))
        self.assertEqual((rc, host["disk"]["status"], host["disk"]["min_free_bytes"]), (0, "ok", int(1.5 * GB)))

    def test_job_folders_over_the_cap_fail_though_the_disk_has_room(self):
        host, rc = self.one(rep=report(free=40, jobs=30.5, cap=30))
        self.assertEqual((rc, host["disk"]["ok"], host["disk"]["status"]), (1, False, "fail"))
        self.assertIn("cap", host["disk"]["detail"])

    def test_job_folders_exactly_at_the_cap_are_ok(self):
        self.assertEqual(self.one(rep=report(jobs=30, cap=30))[1], 0)

    def test_the_figures_are_the_boxs(self):
        host, _ = self.one(rep=report(free=12, jobs=3, cap=30, floor=6))
        d = host["disk"]
        self.assertEqual((d["free_bytes"], d["jobs_bytes"], d["cap_bytes"], d["min_free_bytes"]), (12 * GB, 3 * GB, 30 * GB, 6 * GB))


class Stale(HealthBase):
    def test_no_stale_process_is_ok(self):
        host, rc = self.one()
        self.assertEqual((rc, host["stale"]), (0, {"ok": True, "status": "ok", "count": 0, "oldest_s": None, "detail": "none"}))

    def test_any_stale_process_fails_with_the_count_and_the_oldests_age(self):
        host, rc = self.one(rep=report(count=312, oldest=3 * 86400 + 4 * 3600 + 59))
        s = host["stale"]
        self.assertEqual((rc, host["ok"], s["ok"], s["status"], s["count"], s["oldest_s"]), (1, False, False, "fail", 312, 273659))
        r = self.health(hosts=[self.box(rep=report(count=312, oldest=273659))])
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"stale +FAIL +312 processes .*oldest 3d 4h")

    def test_one_stale_process_is_enough(self):
        self.assertEqual(self.one(rep=report(count=1, oldest=5))[1], 1)

    def test_a_box_that_cannot_list_processes_is_not_run_not_ok(self):
        rep = report()
        rep["stale"] = None
        host, rc = self.one(rep=rep)
        self.assertEqual((rc, host["ok"], host["stale"]["ok"], host["stale"]["status"]), (2, False, False, "not-run"))


class Liveness(HealthBase):
    def test_a_caught_smoke_mutant_is_ok_and_the_box_is_sent_two_fixed_words_and_nothing_else(self):
        entry = self.box(count_stdin=True)
        r = self.health("--json", "--timeout", "45", hosts=[entry])
        live = json.loads(r.stdout)["hosts"][0]["liveness"]
        self.assertEqual((r.returncode, live["ok"], live["status"], live["verdict"]), (0, True, "ok", "CAUGHT"), r.stderr)
        self.assertIsInstance(live["seconds"], float)
        # no number of ours, and not one byte of stream: the fixture is the box's own
        self.assertEqual(self.log(entry), ["worker-health stdin=0", "worker-smoke stdin=0"])

    def test_a_box_that_does_not_answer_the_smoke_job(self):
        host, rc = self.one(smoke="unreachable")
        live = host["liveness"]
        self.assertEqual((rc, host["ok"], live["ok"], live["status"]), (1, False, False, "no-answer"))
        self.assertTrue(host["disk"]["ok"] and host["stale"]["ok"])

    def test_a_box_that_answers_with_an_error(self):
        host, rc = self.one(smoke="error")
        live = host["liveness"]
        self.assertEqual((rc, live["ok"], live["status"]), (1, False, "error"))
        self.assertIn("exit 2", live["detail"])
        self.assertIn("refused: only 0.1 GB", live["detail"])      # the box's own words

    def test_a_box_that_returns_the_wrong_verdict(self):
        host, rc = self.one(smoke="survived")
        live = host["liveness"]
        self.assertEqual((rc, live["ok"], live["status"], live["verdict"]), (1, False, "wrong-verdict", "SURVIVED"))

    def test_a_busy_box_is_its_own_exit_code_not_a_pass_and_not_a_problem(self):
        host, rc = self.one(smoke="busy")
        live = host["liveness"]
        self.assertEqual((rc, host["ok"], live["ok"], live["status"]), (75, False, False, "busy"))
        self.assertTrue(host["disk"]["ok"] and host["stale"]["ok"])      # the report does not need the job slot
        r = self.health(hosts=[self.box(smoke="busy")])
        self.assertEqual(r.returncode, 75)
        self.assertRegex(r.stdout, r"worker: BUSY\n")

    def test_a_smoke_answer_without_end_is_cut_off_and_the_box_could_not_be_checked(self):
        entry = self.box(smoke="flood")
        r = self.health("--json", "--timeout", "30", hosts=[entry, self.box()])
        doc = json.loads(r.stdout)
        live = doc["hosts"][0]["liveness"]
        self.assertEqual((r.returncode, live["status"], doc["hosts"][1]["ok"]), (2, "not-run", True), r.stderr)
        self.assertIn("could not check", live["detail"])
        with open(entry.split()[2] + ".log.bytes") as fh:
            self.assertLess(int(fh.read()), 1024 * 1024)      # the box was stopped: it could hand over under 1 MB

    def test_the_human_lines_say_which_of_the_three_it_was(self):
        for smoke, words in (("unreachable", "did not answer"), ("error", "answered with an error"),
                             ("survived", "wrong verdict: SURVIVED")):
            r = self.health(hosts=[self.box(smoke=smoke)])
            self.assertEqual(r.returncode, 1, smoke)
            self.assertRegex(r.stdout, r"liveness +FAIL +.*" + words)


class Node(HealthBase):
    """The fourth check: the box's Node smoke job, read from one line of the same `worker-smoke` answer."""

    def test_a_caught_node_mutant_is_ok_and_no_third_request_is_sent(self):
        entry = self.box()
        r = self.health("--json", hosts=[entry])
        node = json.loads(r.stdout)["hosts"][0]["node"]
        self.assertEqual((r.returncode, node), (0, {"ok": True, "status": "ok", "detail": "Node smoke mutant CAUGHT"}), r.stderr)
        self.assertEqual(self.log(entry), ["worker-health", "worker-smoke"])

    def test_a_worker_from_before_the_node_job_is_not_run_not_a_failure(self):
        host, rc = self.one(node="")
        self.assertEqual((rc, host["ok"], host["node"]["ok"], host["node"]["status"]), (2, False, False, "not-run"))
        self.assertIn("the worker has no Node smoke job", host["node"]["detail"])
        self.assertTrue(host["liveness"]["ok"])

    def test_a_box_without_node_fails(self):
        host, rc = self.one(node="node-smoke: fail: node not found\n")
        self.assertEqual((rc, host["ok"], host["node"]), (1, False, {"ok": False, "status": "fail", "detail": "node not found"}))
        self.assertTrue(host["liveness"]["ok"])
        r = self.health(hosts=[self.box(node="node-smoke: fail: node not found\n")])
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"worker: FAIL\n")
        self.assertRegex(r.stdout, r"\n  node +FAIL +node not found\n")

    def test_a_failure_with_no_reason_still_fails(self):
        host, rc = self.one(node="node-smoke: fail\n")
        self.assertEqual((rc, host["node"]["status"], host["node"]["detail"]), (1, "fail", "failed"))

    def test_the_wrong_node_verdict_fails_and_is_named(self):
        host, rc = self.one(node="node-smoke: wrong-verdict: SURVIVED\n")
        self.assertEqual((rc, host["node"]["status"]), (1, "wrong-verdict"))
        self.assertIn("wrong verdict: SURVIVED", host["node"]["detail"])

    def test_a_node_answer_this_mutbox_cannot_read_is_could_not_check(self):
        for line in ("node-smoke: maybe\n", "node-smoke: \n", "node-smoke: okay: fine\n"):
            host, rc = self.one(node=line)
            self.assertEqual((rc, host["node"]["status"]), (2, "not-run"), line)
            self.assertIn("could not check", host["node"]["detail"])

    def test_the_line_must_start_a_line(self):
        host, rc = self.one(node="x node-smoke: ok\n")
        self.assertEqual((rc, host["node"]["status"]), (2, "not-run"))

    def test_the_boxs_words_are_shown_without_control_characters(self):
        host, _ = self.one(node="node-smoke: fail: exit 2: \x1b[31mred\x07\n")
        self.assertEqual(host["node"]["detail"], "exit 2: ?[31mred?")

    def test_a_busy_box_ran_neither_smoke_job(self):
        host, rc = self.one(smoke="busy")
        self.assertEqual((rc, host["node"]["ok"], host["node"]["status"]), (75, False, "busy"))

    def test_a_node_job_past_its_limit_is_no_answer_and_liveness_keeps_its_pass(self):
        host, rc = self.one("--timeout", "5", node_takes=60)
        self.assertEqual((rc, host["ok"], host["liveness"]["status"], host["liveness"]["verdict"]), (1, False, "ok", "CAUGHT"))
        self.assertEqual(host["node"], {"ok": False, "status": "no-answer",
                                        "detail": "did not answer: no Node verdict within 5 s of the first job's"})

    def test_a_wrong_verdict_from_a_box_that_then_does_not_end_is_still_the_wrong_verdict(self):
        host, rc = self.one("--timeout", "5", smoke="survived-hang")
        self.assertEqual((rc, host["liveness"]["status"], host["liveness"]["verdict"], host["node"]["status"]),
                         (1, "wrong-verdict", "SURVIVED", "not-run"))

    def test_a_box_that_gave_both_answers_and_then_did_not_end_is_not_healthy(self):
        for node, want in (("node-smoke: fail: node not found\n", "node not found; the box then did not end within 5 s"),
                           ("node-smoke: ok\n", "Node smoke mutant CAUGHT; the box then did not end within 5 s")):
            host, rc = self.one("--timeout", "5", node=node, then_hangs=60)
            self.assertEqual((host["liveness"]["status"], host["node"]["ok"], host["node"]["status"], host["node"]["detail"]),
                             ("ok", False, "fail", want), node)
            self.assertEqual((rc, host["ok"]), (1, False), node)

    def test_an_answer_the_client_cannot_read_stays_could_not_check_when_the_box_does_not_end(self):
        host, rc = self.one("--timeout", "5", node="node-smoke: later-word\n", then_hangs=60)
        self.assertEqual((rc, host["node"]["status"]), (2, "not-run"))
        self.assertIn("the box then did not end within 5 s", host["node"]["detail"])

    def test_a_wrong_node_verdict_from_a_box_that_does_not_end_keeps_its_name(self):
        host, rc = self.one("--timeout", "5", node="node-smoke: wrong-verdict: SURVIVED\n", then_hangs=60)
        self.assertEqual((rc, host["node"]["status"]), (1, "wrong-verdict"))
        self.assertEqual(host["node"]["detail"], "wrong verdict: SURVIVED where the Node smoke mutant must be CAUGHT; "
                                                 "the box then did not end within 5 s")

    def test_a_verdict_line_cut_off_before_its_end_is_no_verdict(self):
        self.assertIsNone(load().mutant_verdict(b"mutbox: job started\n1/1 CAUG"))
        self.assertEqual(load().mutant_verdict(b"1/1 CAUGHT smoke.py\n"), "CAUGHT")
        self.assertIsNone(load().node_line(b"1/1 CAUGHT smoke.py\nnode-smoke: o"))
        self.assertEqual(load().node_line(b"node-smoke: ok\n"), b"ok")

    def test_an_answer_that_was_cut_off_says_so_for_both_checks(self):
        host, rc = self.one("--timeout", "30", smoke="flood")
        self.assertEqual((rc, host["node"]["status"], host["node"]["detail"]), (2, "not-run", host["liveness"]["detail"]))
        self.assertIn("was cut off", host["node"]["detail"])

    def test_when_the_first_smoke_job_did_not_pass_the_node_job_is_not_run(self):
        for smoke, words in (("survived", "the liveness check did not pass"), ("error", "the liveness check did not pass"),
                             ("unreachable", "the box did not answer")):
            host, rc = self.one("--timeout", "30", smoke=smoke, node="node-smoke: ok\n")
            self.assertEqual((host["node"]["ok"], host["node"]["status"], host["node"]["detail"]), (False, "not-run", "not run: " + words), smoke)
            self.assertEqual(rc, 1, smoke)

    def test_a_box_that_cannot_be_reached_for_its_report_gets_no_smoke_job_and_no_node_check(self):
        entry = self.box(report_rc=255)
        r = self.health("--json", hosts=[entry])
        host = json.loads(r.stdout)["hosts"][0]
        self.assertEqual((r.returncode, host["node"]["status"], host["node"]["detail"]), (1, "not-run", "not run: the box did not answer"))
        self.assertEqual(self.log(entry), ["worker-health"])

    def test_a_transport_that_cannot_be_asked_has_no_node_check(self):
        r = self.health("--json", env={"MUTBOX_TRANSPORT": f"{sys.executable} {self.script} x serve"})
        host = json.loads(r.stdout)["hosts"][0]
        self.assertEqual((r.returncode, host["node"]["status"]), (2, "not-run"))
        self.assertIn("does not end in `worker`", host["node"]["detail"])


class NodeSmokeOnTheBox(unittest.TestCase):
    """node_smoke, the box's side, with the mutate run replaced: what it says for each way the job can end."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.job = os.path.join(self.tmp.name, "job")
        os.makedirs(self.job)
        self.m = load()
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
        self.bin = os.path.join(self.tmp.name, "bin")      # a PATH that has a node, whatever this machine has
        os.makedirs(self.bin)
        os.symlink(sys.executable, os.path.join(self.bin, "node"))
        self.env["PATH"] = self.bin + os.pathsep + self.env.get("PATH", "")
        self.ran = []

    def ends(self, rc, text):
        def run_mutate(tree, env, spec, flags, limit, cmd, lock, out=None):
            self.ran.append((tree, spec, flags, limit, cmd))
            self.held = (env, lock)
            if text is None:
                raise OSError(errno.ENOEXEC, "Exec format error")
            out.write(text)
            return rc
        self.m.run_mutate = run_mutate
        return self.m.node_smoke(self.job, self.env, 120.0, 7)

    def test_caught_is_ok_and_the_fixture_is_a_package_folder_with_its_dependency_outside_git(self):
        self.assertEqual(self.ends(0, b"1/1 CAUGHT web/sum.js: 'a + b' -> 'a - b' (exit 1)\n1 caught, 0 survived, 0 not run\n"), "ok")
        (tree, spec, flags, limit, cmd), = self.ran
        self.assertEqual((tree, flags, limit, cmd), (os.path.join(self.job, "node-tree"), {}, 120.0, None))
        with open(spec) as fh:
            batch = json.load(fh)
        self.assertEqual(batch, [{"file": "web/sum.js", "old": "a + b", "new": "a - b", "cmd": "cd web && node --test sum.test.js"}])
        with open(os.path.join(tree, "web", "sum.js")) as fh:
            self.assertEqual(fh.read().count("a + b"), 1)
        held = subprocess.run(["git", "ls-files"], cwd=tree, capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(sorted(held), ["web/sum.js", "web/sum.test.js"])
        self.assertTrue(os.path.isfile(os.path.join(tree, "web", "node_modules", "dep", "index.js")))

    def test_the_job_runs_in_the_jobs_environment_holding_the_boxs_lock(self):
        self.ends(0, b"1/1 CAUGHT web/sum.js\n")
        self.assertEqual((self.held[0] is self.env, self.held[1]), (True, 7))

    def test_a_mutate_that_cannot_be_run_is_said_so_not_a_fixture_fault(self):
        self.assertEqual(self.ends(0, None), "fail: mutate could not be run: Exec format error")

    def test_a_job_a_signal_stopped_has_no_answer(self):
        self.assertIsNone(self.ends(130, b"1/1 CAUGHT web/sum.js\n"))

    def test_the_end_of_a_long_output_is_what_is_read(self):
        noise = b"x" * 99 + b"\n"
        self.assertEqual(self.ends(0, noise * 2000 + b"1/1 CAUGHT web/sum.js\n"), "ok")

    def test_the_last_line_of_a_long_output_is_mutates_last(self):
        noise = b"x" * 99 + b"\n"
        self.assertEqual(self.ends(2, b"1/1 CAUGHT web/sum.js\n" + noise * 2000 + b"mutate: baseline red (exit 1)\n"),
                         "fail: exit 2: mutate: baseline red (exit 1)")

    def test_caught_with_a_failing_exit_is_not_ok(self):
        self.assertEqual(self.ends(3, b"1/1 CAUGHT web/sum.js\nmutate: a file was not restored\n"),
                         "fail: exit 3: mutate: a file was not restored")

    def test_another_verdict_is_named(self):
        self.assertEqual(self.ends(1, b"1/1 SURVIVED web/sum.js: 'a + b' -> 'a - b'\n"), "wrong-verdict: SURVIVED")

    def test_a_mutant_that_was_not_run_is_a_wrong_verdict_too(self):
        self.assertEqual(self.ends(2, b"1/1 NOT-RUN web/sum.js\n"), "wrong-verdict: NOT-RUN")

    def test_a_red_baseline_fails_with_mutates_last_line(self):
        self.assertEqual(self.ends(2, b"Error: Cannot find module 'dep'\nmutate: baseline red (exit 1)\n\n"),
                         "fail: exit 2: mutate: baseline red (exit 1)")

    def test_no_node_on_the_jobs_path_fails_before_anything_is_built(self):
        self.env["PATH"] = os.path.join(self.tmp.name, "empty")
        self.assertEqual(self.ends(0, b"1/1 CAUGHT\n"), "fail: node not found")
        self.assertEqual((self.ran, os.listdir(self.job)), ([], []))

    def test_a_fixture_that_cannot_be_written_is_said_so_not_a_verdict(self):
        with open(os.path.join(self.job, "node-tree"), "w") as fh:
            fh.write("in the way")
        self.assertEqual(self.ends(0, b"1/1 CAUGHT\n"), "fail: fixture not built")
        self.assertEqual(self.ran, [])

    def test_a_repository_that_cannot_be_made_is_fixture_not_built(self):
        self.m.throwaway_repo = lambda tree, env: "git init failed on the box: no"
        self.assertEqual(self.ends(0, b"1/1 CAUGHT\n"), "fail: fixture not built")
        self.assertEqual(self.ran, [])


class Hosts(HealthBase):
    def test_an_unreachable_host_beside_a_healthy_one_fails_alone_and_both_are_reported(self):
        good = self.box()
        r = self.health("--json", hosts=["sh -c 'exit 255' x worker", good])
        doc = json.loads(r.stdout)
        self.assertEqual((r.returncode, doc["ok"], [h["ok"] for h in doc["hosts"]]), (1, False, [False, True]), r.stderr)
        dead = doc["hosts"][0]
        self.assertEqual([dead[c]["status"] for c in ("disk", "stale", "liveness")], ["no-answer"] * 3)
        self.assertEqual(self.log(good), ["worker-health", "worker-smoke"])
        self.assertNotIn("Traceback", r.stderr)

    def test_a_transport_program_that_cannot_start_is_a_failed_host_not_a_crash(self):
        r = self.health("--json", hosts=["/nonexistent/ssh-program x worker", self.box()])
        doc = json.loads(r.stdout)
        self.assertEqual((r.returncode, [h["ok"] for h in doc["hosts"]]), (1, [False, True]), r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_box_too_old_to_know_the_report_still_gets_the_smoke_job(self):
        host, rc = self.one(rep="", report_rc=126, report_err="mutbox-ssh: only `worker [--shards N] [--timeout S]` is allowed\n")
        self.assertEqual((rc, host["ok"]), (1, False))
        self.assertEqual([host[c]["status"] for c in ("disk", "stale", "liveness")], ["error", "error", "ok"])
        self.assertIn("exit 126", host["disk"]["detail"])
        self.assertIn("is allowed", host["disk"]["detail"])

    def test_a_box_that_never_sends_its_report_is_given_up_on_at_the_limit(self):
        host, rc = self.one("--timeout", "1", report_hang=True)
        self.assertEqual((rc, [host[c]["status"] for c in ("disk", "stale", "liveness")]), (1, ["no-answer"] * 3))
        self.assertIn("no report within 1 s", host["disk"]["detail"])

    def test_a_report_that_cannot_be_read_is_that_boxs_could_not_check_and_the_next_box_is_still_checked(self):
        def bad(path, value):
            rep = report()
            node = rep
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            return json.dumps(rep)
        good = json.dumps(report())
        reports = ["not json", "[1, 2]", "{}", "null", good + "trailing", "[" * 20000,
                   bad(("disk", "free_bytes"), "lots"), bad(("disk", "free_bytes"), True), bad(("disk", "free_bytes"), 1.5),
                   bad(("disk", "free_bytes"), -1), bad(("disk", "cap_bytes"), 2 ** 63 + 1),
                   good.replace(str(40 * GB), "1" + "0" * 400), good.replace(str(40 * GB), "NaN"),
                   good.replace(str(40 * GB), "1e400"), good.replace(str(40 * GB), "1" + "0" * 5000),
                   bad(("disk", "extra"), 1), bad(("extra",), 1), bad(("disk",), [1]),
                   bad(("stale",), {"count": "many", "oldest_s": None}), bad(("stale",), {"count": 1, "oldest_s": 2 ** 70}),
                   bad(("stale",), {"count": 1, "oldest_s": None, "pids": [1]}), bad(("stale", "count"), False)]
        for rep in reports:
            r = self.health("--json", hosts=[self.box(rep=rep), self.box()])
            self.assertNotIn("Traceback", r.stderr, rep[:60])
            doc = json.loads(r.stdout)
            first = doc["hosts"][0]
            self.assertEqual((r.returncode, first["disk"]["status"], first["stale"]["status"], doc["hosts"][1]["ok"]),
                             (2, "not-run", "not-run", True), rep[:60])
            self.assertIn("could not check", first["disk"]["detail"])
            self.assertEqual(first["liveness"]["status"], "ok", rep[:60])      # only the report was bad: the smoke job still ran

    def test_the_largest_sizes_a_real_box_could_report_are_read(self):
        rep = report()
        rep["disk"] = {k: 2 ** 63 for k in rep["disk"]}
        host, rc = self.one(rep=rep)
        self.assertEqual((rc, host["disk"]["status"], host["disk"]["free_bytes"]), (0, "ok", 2 ** 63))

    def test_a_report_without_end_is_cut_off_and_the_box_could_not_be_checked(self):
        entry = self.box(report_flood=True)
        r = self.health("--json", "--timeout", "30", hosts=[entry, self.box()])
        doc = json.loads(r.stdout)
        first = doc["hosts"][0]
        self.assertEqual((r.returncode, first["disk"]["status"], first["stale"]["status"], doc["hosts"][1]["ok"]),
                         (2, "not-run", "not-run", True), r.stderr)
        self.assertIn("could not check", first["disk"]["detail"])
        with open(entry.split()[2] + ".log.bytes") as fh:
            self.assertLess(int(fh.read()), 1024 * 1024)      # the box was stopped: it could hand over under 1 MB

    def test_what_the_box_wrote_on_stderr_is_shown_without_its_control_characters(self):
        host, _ = self.one(rep="", report_rc=3, report_err="first\n\x1b[31mred\x07 alert\x00\x9b2J\n")
        self.assertEqual(host["disk"]["detail"], "answered with an error: exit 3: ?[31mred? alert??2J")
        m = load()
        self.assertEqual(m.last_line(b"x" * 100000 + b"\n"), "x" * 200)

    def test_the_host_is_named_by_its_alias_or_its_whole_command(self):
        m = load()
        self.assertEqual(m.box_name(["ssh", "--", "box-a", "worker"]), "box-a")
        self.assertEqual(m.box_name(["ssh", "mutbox-worker", "worker"]), "mutbox-worker")
        self.assertEqual(m.box_name(["ssh", "-p", "2222", "me@host", "worker"]), "ssh -p 2222 me@host worker")

    def test_a_transport_that_does_not_end_in_worker_cannot_be_asked_for_the_report(self):
        r = self.health("--json", env={"MUTBOX_TRANSPORT": f"{sys.executable} {self.script} {self.box().split()[2]}"})
        host = json.loads(r.stdout)["hosts"][0]
        self.assertEqual((r.returncode, [host[c]["status"] for c in ("disk", "stale", "liveness")]), (2, ["not-run"] * 3), r.stderr)

    def test_an_explicit_transport_is_the_only_box_checked(self):
        one, other = self.box(), self.box()
        r = self.health("--json", hosts=[other], env={"MUTBOX_TRANSPORT": one})
        self.assertEqual((r.returncode, len(json.loads(r.stdout)["hosts"])), (0, 1), r.stderr)
        self.assertEqual(self.log(other), [])


class LinksInTheJobsFolder(unittest.TestCase):
    """A link a job left in jobs/ is removed as a link by the worker's clean-ups, never followed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = os.path.join(self.tmp.name, "jobs")
        self.outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(self.jobs)
        os.makedirs(os.path.join(self.outside, "tree"))
        os.symlink(self.outside, os.path.join(self.jobs, "link"))
        old = 0
        os.utime(self.outside, (old, old))      # as old as can be: the 24-hour rule would take a folder of this age
        self.m = load()

    def check(self):
        self.assertEqual(os.listdir(self.jobs), [])
        self.assertTrue(os.path.isdir(os.path.join(self.outside, "tree")))

    def test_the_24_hour_rule_unlinks_it(self):
        self.m.clean_old(self.jobs)
        self.check()

    def test_the_size_budget_unlinks_it_and_does_not_weigh_what_it_points_at(self):
        weighed = []
        self.m.folder_size = lambda p: weighed.append(p) or 0
        got = self.m.make_room(self.jobs, disk_usage=lambda p: (60 * GB, 0, 60 * GB), env={})
        self.assertIsNone(got)
        self.assertEqual(weighed, [])
        self.check()


class Endings(unittest.TestCase):
    """Every way the report call and the smoke call can end: what each check says and what `health` exits with. `ask` is
    replaced, so no process runs and no time passes."""

    def run_health(self, report_end, smoke_end, transport=("ssh", "box", "worker")):
        m, asked = load(), []

        def ask(argv, limit, cap, watch=None):
            asked.append(argv[-1])
            end = report_end if argv[-1] == "worker-health" else smoke_end
            if isinstance(end, str):
                raise {"cannot-start": OSError(errno.ENOENT, "no such program"), "late": m.Late(), "flood": m.Flood(),
                       "bug": RuntimeError()}[end]
            if end[0] == "late":
                raise m.Late(end[1])
            return end
        m.ask, m.transports, m.other_home = ask, lambda: [list(transport)], lambda: None
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = m.health(["--json"])
        doc = json.loads(out.getvalue())
        self.assertEqual(doc["exit"], rc)
        host = doc["hosts"][0]
        return (host["disk"]["status"], host["stale"]["status"], host["liveness"]["status"], host["node"]["status"], rc), asked

    def test_every_way_the_two_calls_end(self):
        def said(out=b"", rc=0, err=b""):
            return rc, out, err

        def rep(**change):
            return said(json.dumps({**report(), **change}).encode())
        job = b"mutbox: job started\n"
        caught, survived = job + b"1/1 CAUGHT smoke.py\n", job + b"1/1 SURVIVED smoke.py\n"
        node_ok, node_fail = caught + b"node-smoke: ok\n", caught + b"node-smoke: fail: node not found\n"
        node_wrong, node_odd = caught + b"node-smoke: wrong-verdict: SURVIVED\n", caught + b"node-smoke: maybe\n"
        good, passed = rep(), said(node_ok)

        def of_report(disk, stale, rc):      # the smoke job passes: what the report call's ending does
            return (disk, stale, "ok", "ok", rc)

        def of_smoke(liveness, node, rc):      # the report is good: what the smoke call's ending does
            return ("ok", "ok", liveness, node, rc)
        unasked = ("no-answer", "no-answer", "no-answer", "not-run", 1)      # no report, so no smoke job
        rows = [
            ("report: ok", good, passed, of_report("ok", "ok", 0)),
            ("smoke: exit 0 with no verdict", good, said(job), of_smoke("error", "not-run", 1)),
            ("smoke: 75 after the job started", good, said(job, rc=75), of_smoke("error", "not-run", 1)),
            ("report: over the cap", rep(disk=report(jobs=31)["disk"]), passed, of_report("fail", "ok", 1)),
            ("report: a stale process", rep(stale={"count": 1, "oldest_s": 9}), passed, of_report("ok", "fail", 1)),
            ("report: no process table", rep(stale=None), passed, of_report("ok", "not-run", 2)),
            ("report: cannot start", "cannot-start", passed, unasked),
            ("report: late", "late", passed, unasked),
            ("report: ssh 255", said(rc=255), passed, unasked),
            ("report: flood", "flood", passed, of_report("not-run", "not-run", 2)),
            ("report: exit 3", said(rc=3), passed, of_report("error", "error", 1)),
            ("report: signal", said(rc=-9), passed, of_report("error", "error", 1)),
            ("report: unreadable", said(b"not json"), passed, of_report("not-run", "not-run", 2)),
            ("smoke: passed", good, passed, of_smoke("ok", "ok", 0)),
            ("smoke: node failed", good, said(node_fail), of_smoke("ok", "fail", 1)),
            ("smoke: node wrong verdict", good, said(node_wrong), of_smoke("ok", "wrong-verdict", 1)),
            ("smoke: node answer unread", good, said(node_odd), of_smoke("ok", "not-run", 2)),
            ("smoke: no node line", good, said(caught), of_smoke("ok", "not-run", 2)),
            ("smoke: cannot start", good, "cannot-start", of_smoke("no-answer", "not-run", 1)),
            ("smoke: ssh 255", good, said(rc=255), of_smoke("no-answer", "not-run", 1)),
            ("smoke: busy", good, said(rc=75), of_smoke("busy", "busy", 75)),
            ("smoke: signal", good, said(job, rc=-9), of_smoke("error", "not-run", 1)),
            ("smoke: exit 2", good, said(rc=2), of_smoke("error", "not-run", 1)),
            ("smoke: 255 after the job started", good, said(job, rc=255), of_smoke("error", "not-run", 1)),
            ("smoke: wrong verdict", good, said(survived, rc=1), of_smoke("wrong-verdict", "not-run", 1)),
            ("smoke: caught with a failing exit", good, said(node_ok, rc=3), of_smoke("error", "not-run", 1)),
            ("smoke: late, no verdict", good, ("late", job), of_smoke("no-answer", "not-run", 1)),
            ("smoke: late after the first verdict", good, ("late", caught), of_smoke("ok", "no-answer", 1)),
            ("smoke: late after a wrong verdict", good, ("late", survived), of_smoke("wrong-verdict", "not-run", 1)),
            ("smoke: late after both passed", good, ("late", node_ok), of_smoke("ok", "fail", 1)),
            ("smoke: late after node failed", good, ("late", node_fail), of_smoke("ok", "fail", 1)),
            ("smoke: late after a wrong node verdict", good, ("late", node_wrong), of_smoke("ok", "wrong-verdict", 1)),
            ("smoke: late after a node answer unread", good, ("late", node_odd), of_smoke("ok", "not-run", 2)),
            ("smoke: flood", good, "flood", of_smoke("not-run", "not-run", 2)),
            ("smoke: health's own fault", good, "bug", ("not-run", "not-run", "not-run", "not-run", 2)),
        ]
        for name, report_end, smoke_end, want in rows:
            with self.subTest(name):
                got, asked = self.run_health(report_end, smoke_end)
                self.assertEqual(got, want)
                self.assertEqual(asked, ["worker-health"] if want == unasked else ["worker-health", "worker-smoke"])

    def test_a_transport_that_cannot_be_asked_ends_both_without_a_call(self):
        got, asked = self.run_health("bug", "bug", transport=("ssh", "box", "serve"))
        self.assertEqual((got, asked), (("not-run",) * 4 + (2,), []))


class Asking(unittest.TestCase):
    """`ask` itself, and the second wait `smoke` gives it."""

    def test_a_verdict_that_lands_at_the_limit_still_gets_the_second_wait(self):
        m = load()
        wait = m.SmokeWait(8)
        t0 = time.monotonic()
        deadline = wait.until(b"1/1 CAUGHT smoke.py\n")      # the reader has not shown it to `saw` yet
        self.assertGreaterEqual(deadline, t0 + 8)
        self.assertGreaterEqual(wait.at, t0)

    def test_the_second_wait_is_for_a_pass_only_and_counts_from_the_first_line(self):
        m = load()
        wait = m.SmokeWait(8)
        self.assertIsNone(wait.until(b"mutbox: job started\n"))
        self.assertIsNone(wait.at)
        wait.saw(b"1/1 CAUGHT smoke.py\n")
        first = wait.at
        self.assertEqual(wait.until(b"1/1 CAUGHT smoke.py\nnode-smoke: ok\n"), first + 8)
        self.assertIsNone(m.SmokeWait(8).until(b"1/1 SURVIVED smoke.py\n"))


class Output(HealthBase):
    def test_the_json_is_one_line_with_one_object_per_host_and_the_four_checks(self):
        r = self.health("--json", hosts=[self.box(), self.box(rep=report(count=2, oldest=90))])
        self.assertEqual(r.stdout.count("\n"), 1)
        doc = json.loads(r.stdout)
        self.assertEqual(sorted(doc), ["exit", "hosts", "ok"])
        self.assertEqual((doc["ok"], doc["exit"], r.returncode), (False, 1, 1))
        for host in doc["hosts"]:
            self.assertEqual(sorted(host), ["disk", "host", "liveness", "node", "ok", "stale"])
            self.assertEqual(sorted(host["node"]), ["detail", "ok", "status"])
            self.assertEqual(sorted(host["disk"]), ["cap_bytes", "detail", "free_bytes", "jobs_bytes", "min_free_bytes", "ok", "status"])
            self.assertEqual(sorted(host["stale"]), ["count", "detail", "ok", "oldest_s", "status"])
            self.assertEqual(sorted(host["liveness"]), ["detail", "ok", "seconds", "status", "verdict"])
            self.assertEqual(host["ok"], all(host[c]["ok"] for c in ("disk", "stale", "liveness", "node")))
        self.assertEqual([h["ok"] for h in doc["hosts"]], [True, False])

    def test_the_human_lines_name_each_host_and_each_check(self):
        r = self.health(hosts=[self.box(rep=report(free=12, jobs=3, cap=30, floor=6))])
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.splitlines()
        self.assertRegex(lines[0], r"worker: ok$")
        self.assertRegex(lines[1], r"^  disk +ok +12\.0 GB free \(at least 6\.0 GB\), job folders and kept node_modules 3\.0 GB of a 30\.0 GB cap$")
        self.assertRegex(lines[2], r"^  stale +ok +none$")
        self.assertRegex(lines[3], r"^  liveness +ok +smoke mutant CAUGHT in \d+\.\d s$")
        self.assertRegex(lines[4], r"^  node +ok +Node smoke mutant CAUGHT$")
        self.assertEqual(len(lines), 5)

    def test_ages_read_in_the_two_largest_units(self):
        m = load()
        self.assertEqual([m.age(s) for s in (5, 59, 60, 3725, 273659, None)], ["5s", "59s", "1m 0s", "1h 2m", "3d 4h", "unknown"])


class ExitCodes(HealthBase):
    def test_a_failed_check_is_one_then_could_not_check_is_two_then_busy_is_75(self):
        no_table = report()
        no_table["stale"] = None
        r = self.health("--json", hosts=[self.box(smoke="busy"), self.box(rep=no_table), self.box(rep=report(count=1, oldest=1))])
        self.assertEqual(r.returncode, 1, r.stderr)
        r = self.health("--json", hosts=[self.box(smoke="busy"), self.box(rep=no_table)])
        self.assertEqual(r.returncode, 2, r.stderr)
        r = self.health("--json", hosts=[self.box(smoke="busy"), self.box()])
        self.assertEqual((r.returncode, json.loads(r.stdout)["ok"], json.loads(r.stdout)["exit"]), (75, False, 75), r.stderr)

    def test_bad_arguments_are_exit_two_and_no_box_is_asked(self):
        entry = self.box()
        for argv, word in ((["--bogus"], "unknown"), (["extra"], "unknown"), (["--timeout"], "wants a value"),
                           (["--timeout", "0"], "--timeout"), (["--timeout", "1.5"], "--timeout"),
                           (["--timeout", "100000"], "--timeout"), (["--timeout", "1\u0663"], "--timeout"), (["--min-free-gb", "-1"], "--min-free-gb"),
                           (["--min-free-gb", "nan"], "--min-free-gb"), (["--min-free-gb", "x"], "--min-free-gb")):
            r = self.health(*argv, hosts=[entry])
            self.assertEqual((r.returncode, r.stdout), (2, ""), argv)
            self.assertIn(word, r.stderr)
            self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.log(entry), [])

    def test_a_host_list_that_does_not_parse_is_exit_two_before_any_box_is_asked(self):
        entry = self.box()
        r = self.health(hosts=[entry, "sh -c 'oops"])
        self.assertEqual(r.returncode, 2)
        self.assertIn("MUTBOX_HOSTS", r.stderr)
        self.assertEqual(self.log(entry), [])

    def test_under_another_home_no_box_is_contacted_and_that_is_exit_two(self):
        entry = self.box()
        r = self.health(hosts=[entry], env={"HOME": self.tmp.name}, drop=("MUTBOX_ALLOW_OTHER_HOME",))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("no box was contacted", r.stderr)
        self.assertEqual(self.log(entry), [])


class FakeProc:
    """A /proc look-alike: numbered folders holding `cwd` and `exe` links (dangling, as /proc's are when the target is gone)
    and a `stat` whose 22nd field is the start time in clock ticks."""

    def __init__(self, root, uptime=1000.0):
        self.root = root
        os.makedirs(root)
        with open(os.path.join(root, "uptime"), "w") as fh:
            fh.write(f"{uptime} 500.0\n")
        os.makedirs(os.path.join(root, "self"))      # not a number: never a process
        self.locks("")

    def locks(self, text):
        with open(os.path.join(self.root, "locks"), "w") as fh:
            fh.write(text)

    def hold(self, path):
        """As /proc/locks reads while a process holds a flock on PATH."""
        st = os.stat(path)
        self.locks("1: POSIX  ADVISORY  WRITE 77 00:01:%d 0 EOF\n" % (st.st_ino + 1)
                   + "2: FLOCK  ADVISORY  WRITE 4242 %02x:%02x:%d 0 EOF\n" % (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino))

    def add(self, pid, cwd, exe="/usr/bin/python3", start_s=0.0, comm="node"):
        d = os.path.join(self.root, str(pid))
        os.makedirs(d)
        os.symlink(cwd, os.path.join(d, "cwd"))
        os.symlink(exe, os.path.join(d, "exe"))
        fields = ["S"] + ["0"] * 18 + [str(int(start_s * 100))] + ["0"] * 5      # fields 3 to 27; the 22nd is the start
        with open(os.path.join(d, "stat"), "w") as fh:
            fh.write(f"{pid} ({comm}) " + " ".join(fields) + "\n")


class StaleProcesses(unittest.TestCase):
    """The box's side: which of the worker user's processes run from a job folder that is gone or finished."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = os.path.join(os.path.realpath(self.tmp.name), "state", "jobs")
        os.makedirs(self.jobs)
        self.lock = os.path.join(os.path.dirname(self.jobs), "lock")
        open(self.lock, "w").close()
        self.proc = FakeProc(os.path.join(self.tmp.name, "proc"))
        self.m = load()

    def job(self, name, running):
        os.makedirs(os.path.join(self.jobs, name, "tree"))
        if running:
            open(os.path.join(self.jobs, name, ".running"), "w").close()
        return os.path.join(self.jobs, name)

    def stale(self, **kw):
        return self.m.stale_processes(self.jobs, self.lock, proc=self.proc.root, uid=os.getuid(), ticks=100, **kw)

    def test_nothing_running_from_a_job_folder_is_a_count_of_zero(self):
        self.proc.add(10, "/home/someone")
        self.proc.add(11, self.jobs)      # the jobs folder itself is no job
        self.assertEqual(self.stale(), {"count": 0, "oldest_s": None})

    def test_a_working_directory_in_a_job_folder_that_is_gone_is_stale(self):
        self.proc.add(10, os.path.join(self.jobs, "gone1", "tree") + " (deleted)", start_s=400)
        self.proc.add(11, os.path.join(self.jobs, "gone2") + " (deleted)", start_s=900)      # the job folder itself
        self.assertEqual(self.stale(), {"count": 2, "oldest_s": 600})

    def test_an_executable_in_a_job_folder_that_is_gone_is_stale(self):
        self.proc.add(10, "/", exe=os.path.join(self.jobs, "gone", "tree", "node_modules", ".bin", "srv") + " (deleted)", start_s=990)
        self.assertEqual(self.stale(), {"count": 1, "oldest_s": 10})

    def test_a_process_of_a_finished_job_whose_folder_is_still_there_is_stale(self):
        done = self.job("done", running=False)
        self.proc.add(10, os.path.join(done, "tree"), start_s=1)
        self.assertEqual(self.stale()["count"], 1)

    def test_a_marker_left_by_a_killed_worker_hides_nothing_once_no_job_holds_the_lock(self):
        dead = self.job("dead", running=True)
        self.proc.add(10, os.path.join(dead, "tree"), start_s=100)
        self.assertEqual(self.stale(), {"count": 1, "oldest_s": 900})      # the lock is free: no job is running, so the marker is stale
        self.proc.hold(self.lock)
        self.assertEqual(self.stale(), {"count": 0, "oldest_s": None})      # a job holds it: the marker may be that job's

    def test_a_lock_that_cannot_be_looked_up_is_taken_as_held(self):
        dead = self.job("dead", running=True)
        self.proc.add(10, os.path.join(dead, "tree"))
        os.unlink(os.path.join(self.proc.root, "locks"))
        self.assertEqual(self.stale()["count"], 0)      # never a false alarm about a job that may be running

    def test_a_box_with_no_lock_file_has_no_job_running(self):
        dead = self.job("dead", running=True)
        self.proc.add(10, os.path.join(dead, "tree"))
        os.unlink(self.lock)
        self.assertEqual(self.stale()["count"], 1)

    def test_another_files_lock_is_not_this_boxs(self):
        dead = self.job("dead", running=True)
        self.proc.add(10, os.path.join(dead, "tree"))
        self.proc.hold(os.path.join(dead, ".running"))
        self.assertEqual(self.stale()["count"], 1)
        self.proc.locks("1: POSIX  ADVISORY  WRITE 77 00:01:%d 0 EOF\n" % os.stat(self.lock).st_ino)
        self.assertEqual(self.stale()["count"], 1)      # a job's lock is a flock; another kind on the file is not a job

    def test_a_process_of_a_job_still_running_is_not_stale(self):
        self.proc.hold(self.lock)
        live = self.job("live", running=True)
        self.proc.add(10, os.path.join(live, "tree"))
        self.proc.add(11, os.path.join(live, "tree", "shard-1") + " (deleted)")      # a shard's copy already removed
        self.proc.add(12, "/", exe=os.path.join(live, "tree", "bin", "srv"))
        self.assertEqual(self.stale(), {"count": 0, "oldest_s": None})

    def test_another_users_process_is_not_counted(self):
        self.proc.add(10, os.path.join(self.jobs, "gone", "tree") + " (deleted)")
        self.assertEqual(self.m.stale_processes(self.jobs, self.lock, proc=self.proc.root, uid=os.getuid() + 1, ticks=100),
                         {"count": 0, "oldest_s": None})

    def test_a_folder_that_only_starts_like_the_jobs_folder_is_not_one(self):
        self.proc.add(10, self.jobs + "-old/gone/tree (deleted)")
        self.assertEqual(self.stale()["count"], 0)

    def test_a_process_that_is_stale_twice_over_counts_once(self):
        gone = os.path.join(self.jobs, "gone", "tree")
        self.proc.add(10, gone + " (deleted)", exe=gone + "/srv (deleted)", start_s=0)
        self.assertEqual(self.stale(), {"count": 1, "oldest_s": 1000})

    def test_a_process_whose_links_or_stat_cannot_be_read_does_not_stop_the_count(self):
        self.proc.add(10, os.path.join(self.jobs, "gone") + " (deleted)", start_s=500)
        os.makedirs(os.path.join(self.proc.root, "11"))      # exited meanwhile: no links at all
        self.proc.add(12, os.path.join(self.jobs, "gone") + " (deleted)", comm="a b) c")
        with open(os.path.join(self.proc.root, "12", "stat"), "w") as fh:
            fh.write("12 (a b) c) S\n")      # too short: its age is unknown, and it still counts
        self.assertEqual(self.stale(), {"count": 2, "oldest_s": 500})

    def test_a_command_name_with_a_bracket_and_spaces_does_not_shift_the_start_time(self):
        self.proc.add(10, os.path.join(self.jobs, "gone") + " (deleted)", start_s=250, comm="a b) c")
        self.assertEqual(self.stale(), {"count": 1, "oldest_s": 750})

    def test_without_a_process_table_there_is_no_answer_rather_than_a_zero(self):
        self.assertIsNone(self.m.stale_processes(self.jobs, self.lock, proc=os.path.join(self.tmp.name, "none"), uid=os.getuid(),
                                                 ticks=100))


class WorkerHealth(unittest.TestCase):
    """`mutbox worker-health`: the report, read-only, with no argument of any kind."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(os.path.realpath(self.tmp.name), "state")
        self.m = load()

    def report(self, env=None, total=60, free=20, proc=None):      # 60 GB disk: cap 30 GB, floor 6 GB by default
        out = io.StringIO()
        rc = self.m.worker_health([], env={"MUTBOX_STATE": self.state, **(env or {})}, out=out,
                                  disk_usage=lambda p: (total * GB, (total - free) * GB, free * GB),
                                  proc=proc or os.path.join(self.tmp.name, "none"))
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().count("\n"), 1)
        return json.loads(out.getvalue())

    def test_the_report_carries_the_disk_the_job_folders_and_the_configured_budget(self):
        os.makedirs(os.path.join(self.state, "jobs", "a"))
        with open(os.path.join(self.state, "jobs", "a", "big"), "wb") as fh:
            fh.write(b"x" * 100000)
        rep = self.report()
        self.assertEqual(sorted(rep), ["disk", "stale"])
        d = rep["disk"]
        self.assertEqual(sorted(d), ["cap_bytes", "floor_bytes", "free_bytes", "jobs_bytes"])
        self.assertEqual((d["free_bytes"], d["cap_bytes"], d["floor_bytes"]), (20 * GB, 30 * GB, 6 * GB))
        self.assertEqual(d["jobs_bytes"], self.m.folder_size(os.path.join(self.state, "jobs")))
        self.assertGreaterEqual(d["jobs_bytes"], 100000)
        d = self.report(env={"MUTBOX_JOBS_MAX_GB": "12", "MUTBOX_MIN_FREE_GB": "3"})["disk"]
        self.assertEqual((d["cap_bytes"], d["floor_bytes"]), (12 * GB, 3 * GB))

    def test_the_stale_count_comes_from_the_jobs_folder_of_this_state(self):
        os.makedirs(os.path.join(self.state, "jobs"))
        proc = FakeProc(os.path.join(self.tmp.name, "proc"))
        proc.add(10, os.path.join(self.state, "jobs", "gone", "tree") + " (deleted)", start_s=940)
        self.assertEqual(self.report(proc=proc.root)["stale"], {"count": 1, "oldest_s": 60})
        self.assertIsNone(self.report()["stale"])      # no process table: null, which the caller reads as "not run"

    def test_a_box_that_never_ran_a_job_reports_zeros_and_gets_nothing_created(self):
        asked = []
        out = io.StringIO()
        rc = self.m.worker_health([], env={"MUTBOX_STATE": self.state}, out=out, proc=os.path.join(self.tmp.name, "none"),
                                  disk_usage=lambda p: asked.append(p) or (60 * GB, 0, 60 * GB))
        self.assertEqual((rc, json.loads(out.getvalue())["disk"]["jobs_bytes"]), (0, 0))
        self.assertEqual(asked, [os.path.realpath(self.tmp.name)])      # the nearest folder that exists, on the same filesystem
        self.assertFalse(os.path.exists(self.state))

    def test_it_writes_nothing_into_a_state_that_exists(self):
        os.makedirs(os.path.join(self.state, "jobs", "a"))

        def listing():
            return sorted((root, tuple(sorted(dirs)), tuple(sorted(files))) for root, dirs, files in os.walk(self.state))
        before = listing()
        self.report()
        self.assertEqual(listing(), before)      # no lock file, no job folder

    def test_any_argument_is_refused_with_exit_two_and_no_report(self):
        for argv in (["--json"], ["x"], ["--state", "/etc"], ["--shards", "2"], [""]):
            r = subprocess.run([sys.executable, MUTBOX, "worker-health", *argv], capture_output=True, text=True, timeout=30,
                               env={**os.environ, "MUTBOX_STATE": self.state})
            self.assertEqual((r.returncode, r.stdout), (2, ""), argv)
            self.assertIn("takes no argument", r.stderr)
        self.assertFalse(os.path.exists(self.state))

    def test_the_command_prints_one_json_line(self):
        r = subprocess.run([sys.executable, MUTBOX, "worker-health"], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "MUTBOX_STATE": self.state})
        self.assertEqual((r.returncode, r.stdout.count("\n")), (0, 1), r.stderr)
        self.assertEqual(sorted(json.loads(r.stdout)), ["disk", "stale"])


if __name__ == "__main__":
    unittest.main()
