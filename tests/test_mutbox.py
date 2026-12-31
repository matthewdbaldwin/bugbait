"""Tests for bin/mutbox: `mutbox run` ships the working tree to the mutation box and prints what
`mutate --isolate --batch` prints; `mutbox worker` is the box's side and holds no keys of the caller's."""
import io
import json
import math
import os
import pwd
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
os.environ["MUTATE_FREE_CORES"] = "64"      # shard counts in these tests must not depend on how busy the box is, nor on a smaller
                                            # share the box itself sets and its worker now forwards: a pin, not a default
os.environ["MUTBOX_ALLOW_OTHER_HOME"] = "1"      # inside a mutbox job (or any temp HOME) mutbox would refuse these tests' local and
                                              # fake boxes; the tests of that refusal take it out again
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()  # an inherited GIT_DIR would send this module's git into that repo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MUTBOX = os.path.join(ROOT, "bin", "mutbox")
MUTATE = os.path.join(ROOT, "bin", "mutate")
SECRETS = {"GH_TOKEN": "gh-secret", "GITHUB_TOKEN": "gh-secret2", "AWS_SECRET_ACCESS_KEY": "aws-secret",
           "SSH_AUTH_SOCK": "/tmp/agent-secret", "OLLAMA_API_KEY": "k"}


class MutboxBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.repo)
        self.git("init", "-q")
        self.write("code.txt", "".join(f"line{i}\n" for i in range(8)))
        self.git("add", "code.txt")
        self.git("commit", "-q", "-m", "one")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout

    def write(self, rel, text):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def entries(self, survive=(3,), cmd_for=None):
        out = []
        for i in range(6):
            cmd = "true" if i in survive else f"grep -q 'line{i}' code.txt"
            out.append({"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": cmd_for or cmd, "id": f"e{i}"})
        return out

    def spec(self, entries):
        path = os.path.join(self.tmp.name, "b.json")
        with open(path, "w") as fh:
            json.dump(entries, fh)
        return path

    def serial(self, entries):
        return subprocess.run([sys.executable, MUTATE, "--isolate", "--batch", self.spec(entries)], cwd=self.repo,
                              text=True, capture_output=True, timeout=120)

    def box(self, entries, *flags, env=None, cmd=(), drop=()):
        """`mutbox run` with the box's worker started on this machine, as the transport."""
        e = {**{k: v for k, v in os.environ.items() if k not in drop}, "MUTBOX_STATE": self.state,
             "MUTBOX_TRANSPORT": f"{sys.executable} {MUTBOX} worker", **(env or {})}
        return subprocess.run([sys.executable, MUTBOX, "run", *flags, self.spec(entries), *(["--", *cmd] if cmd else [])], cwd=self.repo, env=e,
                              text=True, capture_output=True, timeout=180)


class EnvFiles(MutboxBase):
    """An env file that is untracked and not ignored is not sent to the box; a tracked one is part of the repo."""

    def check(self, cmd, *flags):
        self.write(".env.local", "KEY=1\n")            # untracked, not ignored
        self.write("kept.env", "KEY=1\n")
        self.git("add", "kept.env")
        r = self.box([{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": cmd}], *flags)
        self.assertIn("0 caught, 1 survived, 0 not run", r.stdout, r.stdout + r.stderr)

    def test_an_untracked_env_file_stays_here(self):
        self.check("test ! -e .env.local && test -e kept.env")

    def test_link_env_sends_it(self):
        self.check("test -e .env.local && test -e kept.env", "--link-env")


class Equivalence(MutboxBase):
    def test_three_shards_print_the_serial_lines_and_exit_code(self):
        serial = self.serial(self.entries())
        box = self.box(self.entries(), "--shards", "3")
        self.assertEqual(serial.returncode, 1, serial.stdout + serial.stderr)
        self.assertEqual((box.returncode, box.stdout), (serial.returncode, serial.stdout), box.stderr)
        self.assertEqual(box.stdout.splitlines()[-1], "5 caught, 1 survived, 0 not run")

    def test_run_names_the_box_the_job_ran_on(self):
        fake = os.path.join(self.tmp.name, "fakebin")      # ssh: box-a does not answer, box-b is the worker on this machine
        os.makedirs(fake)
        with open(os.path.join(fake, "ssh"), "w") as fh:
            fh.write(f'#!/bin/sh\n[ "$1" = -- ] && shift\nhost=$1; shift\n[ "$host" = box-a ] && exit 255\nexec {sys.executable} {MUTBOX} "$@"\n')
        os.chmod(os.path.join(fake, "ssh"), 0o755)
        path = fake + os.pathsep + os.environ["PATH"]
        r = self.box(self.entries(survive=()), env={"MUTBOX_TRANSPORT": "", "MUTBOX_HOSTS": "box-a", "PATH": path})
        self.assertNotIn("mutbox: ran on", r.stderr)      # nothing ran, so nothing is named
        r = self.box(self.entries(survive=()), env={"MUTBOX_TRANSPORT": "", "MUTBOX_HOSTS": "box-a,box-b", "PATH": path})
        self.assertEqual((r.returncode, [ln for ln in r.stderr.splitlines() if "ran on" in ln]), (0, ["mutbox: ran on box-b"]), r.stderr)
        r = self.box(self.entries(survive=()))
        self.assertIn(f"mutbox: ran on {sys.executable} {MUTBOX} worker\n", r.stderr)
        r = self.box(self.entries(survive=()), env={"MUTBOX_JOB_TOKEN": "0123456789abcdef" * 2})      # a re-check slot: its stderr is mutate's to read
        self.assertNotIn("mutbox: ran on", r.stderr)

    def test_all_caught_exits_zero(self):
        r = self.box(self.entries(survive=()), "--shards", "2")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (0, "6 caught, 0 survived, 0 not run"), r.stderr)

    def test_the_callers_tree_is_not_touched(self):
        self.box(self.entries(), "--shards", "3")
        self.assertEqual(self.git("status", "--short"), "")

    def test_edits_not_yet_committed_and_untracked_files_are_what_the_box_tests(self):
        self.write("code.txt", "".join(f"line{i}\n" for i in range(8)) + "extra\n")   # unstaged edit
        self.write("new.txt", "fresh\n")                                              # untracked
        es = self.entries(survive=(), cmd_for="grep -q extra code.txt && grep -q fresh new.txt")
        r = self.box(es, "--shards", "2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)   # baseline green means both files arrived
        self.assertNotIn("refused", r.stderr)

    def test_node_modules_goes_along_though_git_ignores_it(self):
        self.write(".gitignore", "node_modules/\n")
        self.write("node_modules/dep/index.js", "x\n")
        es = self.entries(survive=(), cmd_for="test -f node_modules/dep/index.js")
        r = self.box(es, "--shards", "2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)   # all survive: nothing in CMD reads code.txt
        self.assertEqual(r.stdout.splitlines()[-1], "0 caught, 6 survived, 0 not run")

    def test_a_red_baseline_is_exit_two_as_in_mutate(self):
        r = self.box(self.entries(cmd_for="false"), "--shards", "2")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)


class Keyless(MutboxBase):
    def test_the_worker_passes_none_of_the_callers_keys_to_the_suite(self):
        cmd = ('test -z "$GH_TOKEN$GITHUB_TOKEN$AWS_SECRET_ACCESS_KEY$SSH_AUTH_SOCK$OLLAMA_API_KEY" '
               f'&& test "$HOME" != "{os.path.expanduser("~")}" && test ! -e "$HOME/memory" && test "$GIT_CONFIG_GLOBAL" = /dev/null '
               '&& case "$TMPDIR" in "$HOME"/*) ;; *) exit 1;; esac && grep -q line0 code.txt')
        es = self.entries(survive=(), cmd_for=cmd)
        r = self.box(es, "--shards", "2", env=SECRETS)
        # a leak makes the baseline red (exit 2); with none, every entry but the one that edits line0 survives
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("secret", r.stdout + r.stderr)


class Forwarding(MutboxBase):
    """What the caller types must reach mutate on the box."""

    def test_a_trailing_command_is_the_one_every_entry_runs(self):
        es = [{k: v for k, v in e.items() if k != "cmd"} for e in self.entries()]
        r = self.box(es, "--shards", "2", cmd=["sh", "-c", "test $(grep -c '^line' code.txt) = 8"])
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (0, "6 caught, 0 survived, 0 not run"), r.stdout + r.stderr)

    def workers_seen(self, *flags, env=None):
        """`mutbox run --shards N` of six surviving mutations, each logging its MUTBOX_WORKER: (the set of workers seen, the run)."""
        log = os.path.join(self.tmp.name, "workers.log")
        cmd = f'echo "${{MUTBOX_WORKER:-none}}" >> {log}; true'
        r = self.box(self.entries(survive=(0, 1, 2, 3, 4, 5), cmd_for=cmd), *flags, env=env)
        with open(log) as fh:
            return set(fh.read().split()), r

    def test_shards_reach_mutate_each_worker_with_its_own_number(self):
        """MUTATE_FREE_CORES reaches mutate through the worker and pins the idle-core cap (mutate lowers --shards to the cores the
        load leaves free), so --shards 3 gives three workers at any box load (a test run once failed at load
        above the core count when this test leaned on the module-level pin alone)."""
        seen, r = self.workers_seen("--shards", "3", env={"MUTATE_FREE_CORES": "3"})
        self.assertEqual(seen, {"0", "1", "2"}, r.stderr)

    def test_the_boxes_own_core_share_reaches_mutate_through_the_worker(self):
        """The worker forwards its own MUTATE_FREE_CORES (the box's fixed share of cores) to mutate, so the shard count on the
        box side comes from that share, not from how busy the machine is: a share of 1 lowers --shards 3 to the
        serial run (no MUTBOX_WORKER set)."""
        seen, r = self.workers_seen("--shards", "3", env={"MUTATE_FREE_CORES": "1"})
        self.assertEqual(seen, {"none"}, r.stderr)
        self.assertIn("mutate: --shards 3 lowered to 1 (free cores: 1)", r.stderr)

    def test_a_box_with_no_core_share_set_runs_the_job_without_one(self):
        """A box that sets no MUTATE_FREE_CORES forwards nothing: the job runs and the suite sees the variable unset (a worker
        that forwarded it unconditionally would die on the missing key before the baseline)."""
        log = os.path.join(self.tmp.name, "share.log")
        cmd = f'echo "${{MUTATE_FREE_CORES:-unset}}" >> {log}; true'
        r = self.box(self.entries(survive=(0, 1, 2, 3, 4, 5), cmd_for=cmd), drop=("MUTATE_FREE_CORES",))
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (1, "0 caught, 6 survived, 0 not run"), r.stdout + r.stderr)
        with open(log) as fh:
            self.assertEqual(set(fh.read().split()), {"unset"})

    def test_the_worker_hands_mutate_its_own_free_cores_and_nothing_else_of_the_environment(self):
        log = os.path.join(self.tmp.name, "env.log")
        cmd = f'echo "cores=${{MUTATE_FREE_CORES:-unset}} token=${{SECRET_TOKEN:-unset}}" >> {log}; true'
        self.box(self.entries(survive=(0,), cmd_for=cmd), "--shards", "2", env={"MUTATE_FREE_CORES": "2", "SECRET_TOKEN": "s3"})
        with open(log) as fh:
            self.assertIn("cores=2 token=unset", fh.read())

    def test_timeout_reaches_mutate(self):
        # entry e0's change makes the command hang: only a --timeout that reached mutate ends it, as a CAUGHT
        cmd = "if grep -q LINE0 code.txt; then sleep 30; fi"
        r = self.box(self.entries(cmd_for=cmd)[:2], "--timeout", "2")      # serial: under --shards a timeout catch is re-checked alone
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"1/2 CAUGHT \[e0\]")
        self.assertIn("1 caught, 1 survived, 0 not run", r.stdout)

    def test_no_node_modules_leaves_it_behind(self):
        self.write("node_modules/dep/index.js", "x\n")
        es = self.entries(cmd_for="test -f node_modules/dep/index.js")
        self.assertEqual(self.box(es, "--shards", "2", "--no-node-modules").returncode, 2)
        self.assertEqual(self.box(es, "--shards", "2").returncode, 1)

    def test_a_nested_node_modules_goes_along_too(self):
        self.write(".gitignore", "node_modules/\n")
        self.write("node_modules/dep/index.js", "x\n")
        self.write("web/node_modules/dep/index.js", "x\n")      # a fleet app: the suite runs as `cd web && npx vitest`
        es = self.entries(survive=(), cmd_for="test -f web/node_modules/dep/index.js && test -f node_modules/dep/index.js")
        r = self.box(es, "--shards", "2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "0 caught, 6 survived, 0 not run")

    def test_the_root_node_modules_is_not_listed_as_a_nested_one(self):
        """send adds the root one itself: listed again, its files would go into the tar twice."""
        self.write(".gitignore", "node_modules/\n")
        self.write("node_modules/dep/index.js", "x\n")
        self.write("web/node_modules/dep/index.js", "x\n")
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("mutbox_script", MUTBOX)
        spec = importlib.util.spec_from_loader("mutbox_script", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        self.assertEqual(mod.nested_modules(self.repo), ["web/node_modules"])

    def test_a_nested_node_modules_with_no_root_one_goes_along(self):
        self.write(".gitignore", "node_modules/\n")
        self.write("web/node_modules/dep/index.js", "x\n")
        r = self.box(self.entries(survive=(), cmd_for="test -f web/node_modules/dep/index.js"))
        self.assertEqual(r.stdout.splitlines()[-1:], ["0 caught, 6 survived, 0 not run"], r.stdout + r.stderr)

    def test_no_node_modules_leaves_a_nested_one_behind(self):
        self.write(".gitignore", "node_modules/\n")
        self.write("web/node_modules/dep/index.js", "x\n")
        es = self.entries(cmd_for="test -f web/node_modules/dep/index.js")
        self.assertEqual(self.box(es, "--no-node-modules").returncode, 2)
        self.assertEqual(self.box(es).returncode, 1)

    def test_a_nested_node_modules_linked_out_of_the_tree_stays_here(self):
        outside = os.path.join(self.tmp.name, "elsewhere", "node_modules")
        os.makedirs(os.path.join(outside, "dep"))
        self.write(".gitignore", "node_modules\n")
        self.write("web/keep.txt", "k\n")
        os.symlink(outside, os.path.join(self.repo, "web", "node_modules"))
        r = self.box(self.entries(survive=(), cmd_for="test -f web/keep.txt && test ! -e web/node_modules && test ! -L web/node_modules"))
        self.assertEqual(r.stdout.splitlines()[-1:], ["0 caught, 6 survived, 0 not run"], r.stdout + r.stderr)

    def run_from_a_copy(self, es, *flags):
        """`mutbox run` from a clone of the repo: the tree of one of mutate's re-check slots, with nothing git ignores in it."""
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        copy = os.path.join(self.tmp.name, "copy")
        subprocess.run(["git", "clone", "-q", self.repo, copy], check=True)
        e = {**os.environ, "MUTBOX_STATE": self.state, "MUTBOX_TRANSPORT": f"{sys.executable} {MUTBOX} worker"}
        return subprocess.run([sys.executable, MUTBOX, "run", *flags, self.spec(es)], cwd=copy, env=e, text=True,
                              capture_output=True, timeout=180)

    def test_a_run_from_a_copy_sends_the_nested_ones_of_the_tree_it_names(self):
        """mutate gives a re-check slot --node-modules TOP/node_modules and --nested-from TOP."""
        self.write(".gitignore", "node_modules/\n")
        self.write("node_modules/dep/index.js", "x\n")
        self.write("web/node_modules/dep/index.js", "x\n")
        es = self.entries(survive=(), cmd_for="test -f web/node_modules/dep/index.js && test -f node_modules/dep/index.js")
        r = self.run_from_a_copy(es, "--node-modules", os.path.join(self.repo, "node_modules"), "--nested-from", self.repo)
        self.assertEqual(r.stdout.splitlines()[-1:], ["0 caught, 6 survived, 0 not run"], r.stdout + r.stderr)

    def test_a_run_from_a_copy_sends_the_nested_ones_of_a_tree_with_no_top_one(self):
        self.write(".gitignore", "node_modules/\n")
        self.write("web/node_modules/dep/index.js", "x\n")
        r = self.run_from_a_copy(self.entries(survive=(), cmd_for="test -f web/node_modules/dep/index.js"), "--nested-from", self.repo)
        self.assertEqual(r.stdout.splitlines()[-1:], ["0 caught, 6 survived, 0 not run"], r.stdout + r.stderr)

    def test_node_modules_from_a_folder_outside_any_git_tree_is_still_sent(self):
        """--node-modules alone says nothing of nested ones: its folder need not be in a git working tree."""
        loose = os.path.join(self.tmp.name, "loose", "node_modules")
        os.makedirs(os.path.join(loose, "dep"))
        r = self.box(self.entries(survive=(), cmd_for="test -d node_modules/dep"), "--node-modules", loose)
        self.assertEqual(r.stdout.splitlines()[-1:], ["0 caught, 6 survived, 0 not run"], r.stdout + r.stderr)

    def test_nested_from_wants_the_top_of_a_git_working_tree(self):
        self.write("sub/keep.txt", "k\n")
        loose = os.path.join(self.tmp.name, "loose")
        os.makedirs(loose)
        for given in (os.path.join(self.tmp.name, "missing"), loose, os.path.join(self.repo, "sub")):
            r = self.box(self.entries(), "--nested-from", given)
            self.assertEqual(r.returncode, 2, given)
            self.assertIn("--nested-from wants the top of a git working tree", r.stderr)
            self.assertIn("nothing was sent", r.stderr)

    def test_a_nested_node_modules_linked_inside_the_tree_goes_as_a_link(self):
        self.write(".gitignore", "node_modules\n")
        self.write("node_modules/dep/index.js", "x\n")
        self.write("web/keep.txt", "k\n")
        os.symlink("../node_modules", os.path.join(self.repo, "web", "node_modules"))
        r = self.box(self.entries(survive=(), cmd_for="test -L web/node_modules && test -f web/node_modules/dep/index.js"))
        self.assertEqual(r.stdout.splitlines()[-1:], ["0 caught, 6 survived, 0 not run"], r.stdout + r.stderr)

    def test_node_modules_is_not_in_the_boxs_commit(self):
        self.write("node_modules/dep/index.js", "x\n")      # no .gitignore: git would list it
        es = self.entries(survive=(), cmd_for='test -z "$(git ls-files node_modules)" && grep -q line0 code.txt')
        self.assertEqual(self.box(es, "--shards", "2").returncode, 1)

    def test_a_tracked_file_deleted_but_not_committed_does_not_stop_the_run(self):
        self.write("gone.txt", "x\n")
        self.git("add", "gone.txt")
        self.git("commit", "-q", "-m", "two")
        os.remove(os.path.join(self.repo, "gone.txt"))
        r = self.box(self.entries(), "--shards", "2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)


class Usage(MutboxBase):
    def run_client(self, *argv):
        return subprocess.run([sys.executable, MUTBOX, *argv], cwd=self.repo, text=True, capture_output=True,
                              timeout=30, env={**os.environ, "MUTBOX_TRANSPORT": "false"})

    def test_bad_arguments_are_exit_two_with_a_reason_and_no_traceback(self):
        spec = self.spec(self.entries())
        for argv, word in ((["run"], "BATCH"), (["run", spec, spec], "BATCH"), (["run", spec, "--shards"], "wants a value"),
                           (["run", spec, "--bogus"], "unknown flag"), (["run", "/nonexistent.json"], "cannot read"),
                           ([], "mutbox")):
            r = self.run_client(*argv)
            self.assertEqual(r.returncode, 2, (argv, r.stderr))
            self.assertIn(word, r.stderr)
            self.assertNotIn("Traceback", r.stderr)

    def test_a_signal_that_ends_the_transport_is_the_shells_128_plus_n(self):
        r = self.box(self.entries(), env={"MUTBOX_TRANSPORT": "sh -c 'kill -TERM $$' x"})
        self.assertEqual(r.returncode, 143, r.stderr)

    def test_ctrl_c_is_130(self):
        import signal
        p = subprocess.Popen([sys.executable, MUTBOX, "run", self.spec(self.entries())], cwd=self.repo,
                             env={**os.environ, "MUTBOX_TRANSPORT": "sleep 60"}, stderr=subprocess.PIPE)
        time.sleep(1)
        p.send_signal(signal.SIGINT)
        self.assertEqual(p.wait(timeout=20), 130)


class WorkerSide(MutboxBase):
    def worker(self, stdin=b"", *argv):
        return subprocess.run([sys.executable, MUTBOX, "worker", *argv], input=stdin, capture_output=True, timeout=60,
                              env={**os.environ, "MUTBOX_STATE": self.state})

    def tar_with(self, *members):
        import io
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            for name, data in members:
                i = tarfile.TarInfo(name)
                i.size = len(data)
                t.addfile(i, io.BytesIO(data))
        return buf.getvalue()

    def test_the_worker_takes_no_file_argument(self):
        r = self.worker(b"", "x.json")
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"takes no file", r.stderr)

    def test_a_garbled_stream_is_exit_two_not_a_traceback(self):
        r = self.worker(b"this is not a tar stream" * 100)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn(b"did not arrive whole", r.stderr)

    def test_a_stream_with_no_request_is_refused(self):
        r = self.worker(self.tar_with(("code.txt", b"x\n")))
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"no request", r.stderr)

    def test_a_member_that_climbs_out_of_the_tree_is_refused_and_not_written(self):
        req = json.dumps({"batch": [], "cmd": None}).encode()
        r = self.worker(self.tar_with((".mutbox-request.json", req), ("../../escape.txt", b"x\n")))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.state, "jobs", "escape.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.state, "escape.txt")))

    def test_a_suites_leftover_process_does_not_outlive_the_job(self):
        self.addCleanup(subprocess.run, ["pkill", "-f", "sleep 777[1]"])
        cmd = "(sleep 7771 </dev/null >/dev/null 2>&1 &); grep -q line0 code.txt"
        self.box(self.entries(survive=(), cmd_for=cmd), "--shards", "1")
        time.sleep(0.5)
        self.assertNotEqual(subprocess.run(["pgrep", "-f", "sleep 777[1]"], capture_output=True).returncode, 0)


class JobDirectories(MutboxBase):
    def test_jobs_older_than_a_day_go_and_newer_ones_stay(self):
        jobs = os.path.join(self.state, "jobs")
        old, fresh = os.path.join(jobs, "old"), os.path.join(jobs, "fresh")
        os.makedirs(old)
        os.makedirs(fresh)
        past = time.time() - 25 * 3600
        os.utime(old, (past, past))
        self.box(self.entries(survive=()), "--shards", "2")
        left = os.listdir(jobs)
        self.assertNotIn("old", left)
        self.assertIn("fresh", left)
        self.assertEqual(len(left), 2)   # fresh plus this run's own, kept for a day


    def test_a_job_directory_is_private_to_the_worker_user(self):
        self.box(self.entries(survive=()), "--shards", "2")
        jobs = os.path.join(self.state, "jobs")
        for name in os.listdir(jobs):
            self.assertEqual(os.stat(os.path.join(jobs, name)).st_mode & 0o077, 0, name)


class Transport(MutboxBase):
    def test_a_box_that_cannot_be_reached_is_exit_two_with_the_reason(self):
        r = self.box(self.entries(), env={"MUTBOX_TRANSPORT": "sh -c 'exit 255' x"})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("could not reach", r.stderr)

    def default_transport_argv(self, transport):
        d = os.path.join(self.tmp.name, "fakessh")
        os.makedirs(d)
        log = os.path.join(self.tmp.name, "ssh.argv")
        with open(os.path.join(d, "ssh"), "w") as fh:
            fh.write(f'#!/bin/sh\necho "$@" > {log}\necho "${{MUTBOX_TRANSPORT-UNSET}}" > {log}.env\ncat >/dev/null\nexit 0\n')
        os.chmod(os.path.join(d, "ssh"), 0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("MUTBOX_TRANSPORT", "MUTBOX_HOSTS")}
        if transport is not None:
            env["MUTBOX_TRANSPORT"] = transport
        subprocess.run([sys.executable, MUTBOX, "run", "--shards", "2", self.spec(self.entries())], cwd=self.repo,
                       env={**env, "PATH": d + os.pathsep + env["PATH"]}, capture_output=True, text=True, timeout=60)
        with open(log + ".env") as fh:
            self.seen_transport = fh.read().rstrip("\n")
        with open(log) as fh:
            return fh.read().split()

    def test_the_default_transport_is_the_forced_command_key_not_an_admin_login(self):
        self.assertEqual(self.default_transport_argv(None), ["mutbox-worker", "worker", "--shards", "2"])
        self.assertEqual(self.seen_transport, "UNSET")

    def test_an_empty_transport_variable_uses_the_default_too(self):
        self.assertEqual(self.default_transport_argv(""), ["mutbox-worker", "worker", "--shards", "2"])
        self.assertEqual(self.seen_transport, "")   # the variable really was set, to empty, not absent

    def test_outside_a_git_tree_nothing_is_sent(self):
        r = subprocess.run([sys.executable, MUTBOX, "run", self.spec(self.entries())], cwd=self.tmp.name,
                           env={**os.environ, "MUTBOX_STATE": self.state, "MUTBOX_TRANSPORT": "false"},
                           text=True, capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("git", r.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_a_file_that_cannot_be_read_is_exit_two_naming_it_not_a_traceback(self):
        self.write("secret.txt", "x")
        os.chmod(os.path.join(self.repo, "secret.txt"), 0)
        r = self.box(self.entries())
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("secret.txt", r.stderr)
        self.assertNotIn("Traceback", r.stderr)


class RelayTail(MutboxBase):
    def test_output_still_on_its_way_when_the_transport_exits_is_relayed(self):  # run waits for the relay
        late = "sh -c 'cat >/dev/null; (sleep 0.5; echo late line) & exit 3' x"
        r = self.box(self.entries(), env={"MUTBOX_TRANSPORT": late})
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("late line", r.stdout)


class Hosts(MutboxBase):
    """MUTBOX_HOSTS: an ordered list of boxes; a host that cannot be reached (ssh 255) or is busy (worker exit 75)
    is skipped, and any other result, a survivor included, is the answer."""
    def worker_cmd(self):
        return f"{sys.executable} {MUTBOX} worker"

    def hosts(self, *transports):
        return {"MUTBOX_TRANSPORT": "", "MUTBOX_HOSTS": ",".join(transports)}

    def test_a_transport_setting_that_does_not_parse_is_exit_two_naming_it_not_a_traceback(self):
        marker = os.path.join(self.tmp.name, "ran")
        for env, name in (({"MUTBOX_TRANSPORT": "ssh 'oops"}, "MUTBOX_TRANSPORT"),
                          ({"MUTBOX_TRANSPORT": "   "}, "MUTBOX_TRANSPORT"),
                          (self.hosts(f"sh -c 'touch {marker}' x", "sh -c 'oops"), "MUTBOX_HOSTS")):
            r = self.box(self.entries(), env=env)
            self.assertEqual(r.returncode, 2, (env, r.stdout + r.stderr))
            self.assertIn(f"mutbox: {name} ", r.stderr)
            self.assertIn("nothing was sent", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
            self.assertFalse(os.path.exists(marker), env)      # checked before any box is tried

    def test_an_unreachable_first_host_moves_on_to_the_next(self):
        entries = self.entries()
        r = self.box(entries, env=self.hosts("sh -c 'exit 255' x", self.worker_cmd()))
        want = self.serial(entries)
        self.assertEqual((r.returncode, r.stdout), (want.returncode, want.stdout), r.stderr)
        self.assertIn("unreachable", r.stderr)
        self.assertNotIn("could not reach", r.stderr)

    def test_a_busy_first_host_moves_on_to_the_next(self):
        r = self.box(self.entries(), env=self.hosts("sh -c 'cat >/dev/null; exit 75' x", self.worker_cmd()))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)      # the survivor e3, from the second host
        self.assertIn("` busy; trying the next box", r.stderr)

    def test_a_connection_lost_after_the_job_started_is_not_run_again_on_the_next_host(self):
        marker = os.path.join(self.tmp.name, "second-ran")
        lost = "sh -c 'cat >/dev/null; echo mutbox: job started; exit 255' x"
        r = self.box(self.entries(), env=self.hosts(lost, f"sh -c 'touch {marker}' x"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("after its job started", r.stderr)
        self.assertFalse(os.path.exists(marker))
        self.assertNotIn("job started", r.stdout)

    def test_a_job_that_ends_75_after_it_started_is_not_read_as_busy(self):
        marker = os.path.join(self.tmp.name, "second-ran")
        r = self.box(self.entries(), env=self.hosts("sh -c 'cat >/dev/null; echo mutbox: job started; exit 75' x",
                                                    f"sh -c 'touch {marker}' x"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(marker))

    def test_a_real_busy_worker_first_moves_on_to_a_real_free_one(self):
        held = os.path.join(self.tmp.name, "held-state")
        os.makedirs(held)
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import fcntl,os,sys,time\n"
                                   "fd=os.open(sys.argv[1],os.O_CREAT|os.O_RDWR);fcntl.flock(fd,fcntl.LOCK_EX)\n"
                                   "print('held',flush=True);time.sleep(60)", os.path.join(held, "lock")],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        entries = self.entries()
        r = self.box(entries, env=self.hosts(f"env MUTBOX_STATE={held} {self.worker_cmd()}", self.worker_cmd()))
        want = self.serial(entries)
        self.assertEqual((r.returncode, r.stdout), (want.returncode, want.stdout), r.stderr)
        self.assertRegex(r.stderr, r"mutbox: `env MUTBOX_STATE=\S+ .*` busy; trying the next box")

    def test_every_host_failing_is_exit_two_naming_each_and_why(self):
        r = self.box(self.entries(), env=self.hosts("sh -c 'exit 255' one", "sh -c 'exit 75' two"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("could not reach", r.stderr)
        self.assertIn("`sh -c exit 255 one` unreachable; `sh -c exit 75 two` busy", r.stderr)
        self.assertIn("mutbox: `sh -c exit 255 one` unreachable; trying the next box", r.stderr)
        self.assertIn("mutbox: `sh -c exit 75 two` busy\n", r.stderr)      # the last box has no next one to wait for

    def test_a_program_that_cannot_start_is_unreachable_and_the_next_host_runs(self):
        entries = self.entries()
        r = self.box(entries, env=self.hosts("nosuchcmd-mutbox x", self.worker_cmd()))
        want = self.serial(entries)
        self.assertEqual((r.returncode, r.stdout), (want.returncode, want.stdout), r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("`nosuchcmd-mutbox x` unreachable; trying the next box", r.stderr)

    def test_a_program_that_cannot_start_and_no_other_host_is_could_not_reach_not_a_traceback(self):
        r = self.box(self.entries(), env=self.hosts("nosuchcmd-mutbox x"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("could not reach a free box: `nosuchcmd-mutbox x` unreachable", r.stderr)

    def test_a_survivor_on_the_first_host_is_the_answer_and_the_next_is_not_run(self):
        marker = os.path.join(self.tmp.name, "second-ran")
        r = self.box(self.entries(), env=self.hosts(self.worker_cmd(), f"sh -c 'touch {marker}' x"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(marker))

    def test_an_explicit_transport_wins_over_the_host_list(self):
        marker = os.path.join(self.tmp.name, "listed-ran")
        r = self.box(self.entries(), env={"MUTBOX_HOSTS": f"sh -c 'touch {marker}' x"})   # box() sets MUTBOX_TRANSPORT
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(marker))

    def test_a_bare_name_is_an_ssh_alias_running_worker_and_the_list_keeps_its_order(self):
        d = os.path.join(self.tmp.name, "fakessh")
        os.makedirs(d)
        log = os.path.join(self.tmp.name, "ssh.log")
        with open(os.path.join(d, "ssh"), "w") as fh:
            fh.write(f'#!/bin/sh\necho "$@" >> {log}\ncat >/dev/null\nexit 255\n')
        os.chmod(os.path.join(d, "ssh"), 0o755)
        env = {k: v for k, v in os.environ.items() if k != "MUTBOX_TRANSPORT"}
        r = subprocess.run([sys.executable, MUTBOX, "run", "--shards", "2", self.spec(self.entries())], cwd=self.repo,
                           env={**env, "MUTBOX_HOSTS": "mutbox-worker, box-a ,box-b", "PATH": d + os.pathsep + env["PATH"]},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stderr)
        with open(log) as fh:
            self.assertEqual([l.split() for l in fh], [["--", "mutbox-worker", "worker", "--shards", "2"],
                                                       ["--", "box-a", "worker", "--shards", "2"],
                                                       ["--", "box-b", "worker", "--shards", "2"]])


class OneJobAtATime(MutboxBase):
    def hold(self):
        os.makedirs(self.state, exist_ok=True)
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import fcntl,os,sys,time\n"
                                   "fd=os.open(sys.argv[1],os.O_CREAT|os.O_RDWR);fcntl.flock(fd,fcntl.LOCK_EX)\n"
                                   "print('held',flush=True);time.sleep(60)", os.path.join(self.state, "lock")],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")

    def test_a_worker_with_a_job_running_refuses_a_second_with_75_and_reads_nothing(self):
        self.hold()
        r = self.box(self.entries())
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)      # the only host is busy: nothing to move on to
        w = subprocess.run([sys.executable, MUTBOX, "worker"], input=b"not a tar stream", capture_output=True,
                           env={**os.environ, "MUTBOX_STATE": self.state}, timeout=30)
        self.assertEqual(w.returncode, 75, w.stderr)
        self.assertIn(b"busy", w.stderr)
        self.assertEqual(os.listdir(os.path.join(self.state, "jobs")) if os.path.isdir(os.path.join(self.state, "jobs")) else [], [])

    def capture(self, entries):
        """The tar stream `run` would send, saved by a transport that is just `tee`."""
        sent = os.path.join(self.tmp.name, "sent")
        subprocess.run([sys.executable, MUTBOX, "run", self.spec(entries)], cwd=self.repo, capture_output=True,
                       env={**os.environ, "MUTBOX_TRANSPORT": f"tee {sent}"}, timeout=60)
        return sent

    def test_the_worker_says_job_started_before_the_job_runs(self):
        sent = self.capture(self.entries())
        with open(sent, "rb") as fh:
            w = subprocess.run([sys.executable, MUTBOX, "worker"], stdin=fh, capture_output=True,
                               env={**os.environ, "MUTBOX_STATE": self.state}, timeout=120)
        self.assertTrue(w.stdout.startswith(b"mutbox: job started\n"), w.stdout[:80])

    def end_job(self, pid, env):
        """Kill the suite, then wait until the job lets go of the lock, so the temp dir is not removed under it."""
        os.kill(pid, 9)
        deadline = time.time() + 30
        while time.time() < deadline:
            r = subprocess.run([sys.executable, MUTBOX, "worker"], input=b"x", capture_output=True, env=env, timeout=30)
            if r.returncode != 75:
                break
            time.sleep(0.2)

    def test_the_job_keeps_the_lock_when_its_worker_is_killed(self):
        os.makedirs(self.state, exist_ok=True)
        pidfile = os.path.join(self.tmp.name, "job.pid")
        entries = [{"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": f"echo $$ > {pidfile}; exec sleep 60", "id": "slow"}]
        sent = self.capture(entries)
        env = {**os.environ, "MUTBOX_STATE": self.state}
        with open(sent, "rb") as fh:
            w = subprocess.Popen([sys.executable, MUTBOX, "worker"], stdin=fh, stdout=subprocess.PIPE, env=env)
        self.addCleanup(w.stdout.close)
        self.assertEqual(w.stdout.readline(), b"mutbox: job started\n")
        deadline = time.time() + 30
        while not (os.path.exists(pidfile) and os.path.getsize(pidfile)) and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(os.path.exists(pidfile), "the job never reached the suite")
        with open(pidfile) as fh:
            self.addCleanup(self.end_job, int(fh.read()), env)
        w.kill()
        w.wait()
        second = subprocess.run([sys.executable, MUTBOX, "worker"], input=b"x", capture_output=True, env=env, timeout=30)
        self.assertEqual(second.returncode, 75, second.stderr)

    def test_the_lock_is_free_again_when_the_job_ends(self):
        self.assertEqual(self.box(self.entries()).returncode, 1)
        self.assertEqual(self.box(self.entries()).returncode, 1)


class BoxBaseline(MutboxBase):
    """the caller sizes --timeout from its own baseline (its own machine's). A box slower than that kills its own baseline
    (mutate's exit 9); the worker then times the baseline itself and reruns the batch once with
    max(timeout, ceil(2.5 x the box's baseline)), recorded in the job's batch.json."""

    def mod(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("mutbox_script", MUTBOX)
        spec = importlib.util.spec_from_loader("mutbox_script", loader)
        m = importlib.util.module_from_spec(spec)
        loader.exec_module(m)
        return m

    def job_batch(self):
        jobs = os.path.join(self.state, "jobs")
        (name,) = os.listdir(jobs)
        with open(os.path.join(jobs, name, "batch.json")) as fh:
            return json.load(fh)

    def test_the_rerun_timeout_is_the_larger_of_the_given_one_and_two_and_a_half_baselines(self):
        m = self.mod()
        self.assertEqual(m.rerun_timeout(1, 1.2), 3)        # ceil(3.0)
        self.assertEqual(m.rerun_timeout(1, 1.21), 4)       # ceil(3.025): rounded up to whole seconds
        self.assertEqual(m.rerun_timeout(10, 1.2), 10)      # the given limit is kept when it is the larger
        self.assertEqual(m.rerun_timeout(None, 2.0), 5)     # no --timeout: entry limits alone killed it

    def test_a_timeout_below_the_boxs_baseline_reruns_with_one_sized_from_it(self):
        entries = self.entries(cmd_for="sleep 1.2")[:2]
        r = self.box(entries, "--timeout", "1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)      # nothing reads code.txt: both survive, nothing timed out
        self.assertEqual(r.stdout.splitlines()[-1], "0 caught, 2 survived, 0 not run", r.stderr)
        m = re.search(r"mutbox: the baseline took ([0-9.]+) s on this box, over the 1 s limit; rerunning with --timeout (\d+)", r.stderr)
        self.assertIsNotNone(m, r.stderr)
        took, used = float(m.group(1)), int(m.group(2))
        self.assertGreaterEqual(took, 1.2)
        self.assertEqual(used, math.ceil(2.5 * took - 1e-9) if 2.5 * took > 1 else 1)
        self.assertEqual([e.get("timeout") for e in self.job_batch()], [used, used])     # the job's batch.json records it

    def test_an_entry_limit_below_the_boxs_baseline_is_raised_and_a_larger_one_kept(self):
        entries = self.entries(cmd_for="sleep 1.2")[:2]
        entries[0]["timeout"] = 1
        entries[1]["timeout"] = 50
        r = self.box(entries)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        used = int(re.search(r"rerunning with --timeout (\d+)", r.stderr).group(1))
        self.assertEqual([e["timeout"] for e in self.job_batch()], [used, 50])

    def test_a_timeout_the_baseline_fits_is_not_touched(self):
        r = self.box(self.entries(survive=())[:2], "--timeout", "30")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("rerunning", r.stderr)
        self.assertEqual([e.get("timeout") for e in self.job_batch()], [None, None])

    def test_a_baseline_that_is_red_when_timed_is_still_exit_nine_and_not_rerun(self):
        r = self.box(self.entries(cmd_for="sleep 1.2; false")[:2], "--timeout", "1")
        self.assertEqual(r.returncode, 9, r.stdout + r.stderr)
        self.assertIn("baseline timed out (infra, nothing tested)", r.stderr)
        self.assertNotIn("rerunning", r.stderr)
        self.assertIn("mutbox: the baseline", r.stderr)

    def test_a_baseline_slow_only_the_first_time_fits_the_limit_when_timed_and_is_not_rerun(self):
        marker = os.path.join(self.tmp.name, "ran-once")
        cmd = f"if [ -e {marker} ]; then true; else touch {marker}; sleep 3; fi"
        r = self.box(self.entries(cmd_for=cmd)[:2], "--timeout", "1")
        self.assertEqual(r.returncode, 9, r.stdout + r.stderr)
        self.assertRegex(r.stderr, r"mutbox: the baseline took [0-9.]+ s on this box, inside the limit; not rerun")
        self.assertNotIn("rerunning", r.stderr)
        self.assertEqual([e.get("timeout") for e in self.job_batch()], [None, None])

    def test_the_timing_run_keeps_the_lock_when_its_worker_is_killed(self):
        """The baseline timing (up to MUTBOX_BASELINE_MAX) runs in its own session like mutate: it must hold the box's lock
        too, or a worker killed mid-timing frees the box while the orphaned suite still runs in the capped slice."""
        os.makedirs(self.state, exist_ok=True)
        marker, pidfile = os.path.join(self.tmp.name, "first"), os.path.join(self.tmp.name, "timing.pid")
        cmd = f"if [ -e {marker} ]; then echo $$ > {pidfile}; exec sleep 60; else touch {marker}; sleep 5; fi"
        sent = os.path.join(self.tmp.name, "sent")
        subprocess.run([sys.executable, MUTBOX, "run", self.spec(self.entries(cmd_for=cmd)[:1])], cwd=self.repo,
                       capture_output=True, env={**os.environ, "MUTBOX_TRANSPORT": f"tee {sent}"}, timeout=60)
        env = {**os.environ, "MUTBOX_STATE": self.state}
        with open(sent, "rb") as fh:
            w = subprocess.Popen([sys.executable, MUTBOX, "worker", "--timeout", "1"], stdin=fh, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=env)
        self.addCleanup(w.stdout.close)
        deadline = time.time() + 60
        while not (os.path.exists(pidfile) and os.path.getsize(pidfile)) and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(os.path.exists(pidfile), "the timing run never started")
        with open(pidfile) as fh:
            pid = int(fh.read())
        self.addCleanup(OneJobAtATime.end_job, self, pid, env)
        w.kill()
        w.wait()
        second = subprocess.run([sys.executable, MUTBOX, "worker"], input=b"x", capture_output=True, env=env, timeout=30)
        self.assertEqual(second.returncode, 75, second.stderr)

    def test_a_baseline_past_the_boxs_own_cap_is_exit_nine_and_not_rerun(self):
        r = self.box(self.entries(cmd_for="sleep 3")[:2], "--timeout", "1", env={"MUTBOX_BASELINE_MAX": "2"})
        self.assertEqual(r.returncode, 9, r.stdout + r.stderr)
        self.assertNotIn("rerunning", r.stderr)


class Isolated(MutboxBase):
    """a PR suite runs as the worker user and can write a .pth into its user site-packages. mutbox starts
    mutate with `python3 -I`, and mutate starts its shard workers the same way, so none of the box's Python loads it."""

    def test_mutate_and_its_shard_workers_run_isolated_on_the_box(self):
        log = os.path.join(self.tmp.name, "parents.log")
        cmd = f"tr '\\0' ' ' < /proc/$PPID/cmdline >> {log}; echo >> {log}; true"
        r = self.box(self.entries(survive=(0, 1, 2, 3, 4, 5), cmd_for=cmd), "--shards", "2", env={"MUTATE_FREE_CORES": "2"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        with open(log) as fh:
            parents = [l.split() for l in fh if l.strip()]
        self.assertTrue(parents)
        for argv in parents:
            self.assertEqual(argv[1], "-I", argv)


class SecondBox(MutboxBase):
    """MUTBOX_HOSTS=mutbox-worker,second-worker. A busy first box (its worker answers 75 before reading anything) hands the
    batch to the second worker; a free first box keeps it. ssh is a fake on PATH that runs the real worker for second-worker."""

    def run_hosts(self, first_busy):
        d = os.path.join(self.tmp.name, "fakessh")
        os.makedirs(d, exist_ok=True)
        log = os.path.join(self.tmp.name, "ssh.log")
        busy = "exit 75" if first_busy else f'shift 3; exec {sys.executable} {MUTBOX} worker "$@"'
        with open(os.path.join(d, "ssh"), "w") as fh:
            fh.write(f'#!/bin/sh\necho "$2" >> {log}\n'
                     f'case "$2" in\n  mutbox-worker) {busy};;\n'
                     f'  second-worker) shift 3; exec {sys.executable} {MUTBOX} worker "$@";;\n'
                     f'esac\nexit 255\n')
        os.chmod(os.path.join(d, "ssh"), 0o755)
        env = {k: v for k, v in os.environ.items() if k != "MUTBOX_TRANSPORT"}
        r = subprocess.run([sys.executable, MUTBOX, "run", "--shards", "2", self.spec(self.entries())], cwd=self.repo,
                           env={**env, "MUTBOX_STATE": self.state, "MUTBOX_HOSTS": "mutbox-worker,second-worker",
                                "PATH": d + os.pathsep + env["PATH"]},
                           capture_output=True, text=True, timeout=120)
        with open(log) as fh:
            return r, fh.read().split()

    def test_a_busy_first_box_sends_the_batch_to_the_second_worker(self):
        r, tried = self.run_hosts(first_busy=True)
        want = self.serial(self.entries())
        self.assertEqual((r.returncode, r.stdout), (want.returncode, want.stdout), r.stderr)
        self.assertEqual(tried, ["mutbox-worker", "second-worker"])
        self.assertIn("mutbox: `ssh -- mutbox-worker worker --shards 2` busy; trying the next box", r.stderr)

    def test_a_free_first_box_runs_it_and_the_second_is_not_asked(self):
        r, tried = self.run_hosts(first_busy=False)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(tried, ["mutbox-worker"])


class OtherHome(MutboxBase):
    """ssh takes its config and keys from the account's passwd home, not $HOME: with a $HOME that is somewhere else (a trial
    meant to look like a clean machine), `run` contacts no box unless MUTBOX_ALLOW_OTHER_HOME=1. ssh is a fake that fails."""

    def run_at(self, home, allow=None, hosts="box-a, box-b"):
        d = os.path.join(self.tmp.name, "fakessh")
        os.makedirs(d, exist_ok=True)
        calls = os.path.join(self.tmp.name, "ssh.calls")
        with open(os.path.join(d, "ssh"), "w") as fh:
            fh.write(f'#!/bin/sh\necho "$2" >> {calls}\nexit 255\n')
        os.chmod(os.path.join(d, "ssh"), 0o755)
        env = {k: v for k, v in os.environ.items()
               if k not in ("HOME", "MUTBOX_TRANSPORT", "MUTBOX_HOSTS", "MUTBOX_ALLOW_OTHER_HOME")}
        env.update({"PATH": d + os.pathsep + env["PATH"], "MUTBOX_HOSTS": hosts})
        if home is not None:
            env["HOME"] = home
        if allow is not None:
            env["MUTBOX_ALLOW_OTHER_HOME"] = allow
        r = subprocess.run([sys.executable, MUTBOX, "run", self.spec(self.entries())], cwd=self.repo, env=env,
                           capture_output=True, text=True, timeout=60)
        if not os.path.exists(calls):
            return r, []
        with open(calls) as fh:
            tried = fh.read().split()
        os.remove(calls)
        return r, tried

    def assert_refused(self, r, tried):
        self.assertEqual((r.returncode, r.stdout, tried), (2, "", []), r.stderr)
        self.assertEqual(len(r.stderr.splitlines()), 1, r.stderr)
        self.assertIn("mutbox: could not reach a free box: ", r.stderr)
        self.assertIn("MUTBOX_ALLOW_OTHER_HOME=1", r.stderr)

    def test_a_home_that_is_not_the_accounts_contacts_no_box(self):
        self.assert_refused(*self.run_at(self.tmp.name))

    def test_no_home_or_an_empty_one_contacts_no_box(self):
        for home in (None, ""):
            self.assert_refused(*self.run_at(home))

    def test_a_transport_command_is_not_started_either(self):
        marker = os.path.join(self.tmp.name, "started")
        self.assert_refused(*self.run_at(self.tmp.name, hosts=f"sh -c 'touch {marker}' x"))
        self.assertFalse(os.path.exists(marker))

    def test_only_the_value_1_opts_out(self):
        for allow in ("", "0"):
            self.assert_refused(*self.run_at(self.tmp.name, allow=allow))
        self.assertEqual(self.run_at(self.tmp.name, allow="1")[1], ["box-a", "box-b"])

    def test_the_accounts_home_reached_another_way_is_the_accounts_home(self):
        home = pwd.getpwuid(os.getuid()).pw_dir
        link = os.path.join(self.tmp.name, "home-link")
        os.symlink(home, link)
        for same in (home, home + "/", link):
            self.assertEqual(self.run_at(same)[1], ["box-a", "box-b"], same)


class GitFailures(MutboxBase):
    def fake_git(self, body):
        """A directory whose `git` runs BODY first, then the real git."""
        import shutil
        d = os.path.join(self.tmp.name, "fakebin")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "git")
        with open(path, "w") as fh:
            fh.write(f'#!/bin/sh\n{body}\nexec {shutil.which("git")} "$@"\n')
        os.chmod(path, 0o755)
        return d

    def test_a_file_list_that_git_cannot_give_stops_the_client_before_anything_is_sent(self):
        d = self.fake_git('if [ "$1" = ls-files ]; then echo lsfiles-broke >&2; exit 1; fi')
        r = self.box(self.entries(), env={"PATH": d + os.pathsep + os.environ["PATH"]})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("lsfiles-broke", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_a_git_step_that_fails_on_the_box_is_exit_two_naming_the_step(self):
        d = self.fake_git('for a in "$@"; do if [ "$a" = commit ]; then echo commit-broke >&2; exit 1; fi; done')
        r = self.box(self.entries(), env={"MUTBOX_TRANSPORT": f"env PATH={d}:{os.environ['PATH']} {sys.executable} {MUTBOX} worker"})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("git commit failed", r.stderr)
        self.assertIn("commit-broke", r.stderr)


class JobFolderBudget(MutboxBase):
    """The worker keeps its job folders under a size budget as well as the age limit, and refuses a job that could not fit
    even in an empty jobs folder. Sizes and the disk are faked: no test fills a real disk."""
    GB = 1024 ** 3

    def mod(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("mutbox_script", MUTBOX)
        spec = importlib.util.spec_from_loader("mutbox_script", loader)
        m = importlib.util.module_from_spec(spec)
        loader.exec_module(m)
        return m

    def folders(self, sizes, running=(), start_age=10):
        """jobs/<name> for each name in SIZES (GB), the first the oldest. Returns the jobs folder and a fake disk for it."""
        jobs = os.path.join(self.state, "jobs")
        os.makedirs(jobs, exist_ok=True)
        now = time.time()
        for i, name in enumerate(sizes):
            os.makedirs(os.path.join(jobs, name))
            if name in running:
                open(os.path.join(jobs, name, ".running"), "w").close()
            t = now - (start_age - i) * 60
            os.utime(os.path.join(jobs, name), (t, t))
        return jobs

    def room(self, sizes, total=60, other=2, running=(), env=None, **kw):
        m = self.mod()
        jobs = self.folders(sizes, running)
        m.folder_size = lambda p: int(sizes.get(os.path.basename(p), 0) * self.GB) if os.path.isdir(p) else 0

        def disk(path):
            used = int(other * self.GB) + sum(m.folder_size(os.path.join(jobs, n)) for n in os.listdir(jobs))
            return (int(total * self.GB), used, int(total * self.GB) - used)
        got = m.make_room(jobs, disk_usage=disk, env=env or {}, **kw)
        return got, sorted(os.listdir(jobs))

    def test_the_defaults_for_a_60_gb_disk(self):
        m = self.mod()
        cap, floor, estimate = m.job_budget(60 * self.GB, [], {})
        self.assertEqual((cap / self.GB, floor / self.GB, estimate / self.GB), (30, 6, 1))

    def test_the_settings_override_the_defaults_and_the_estimate_is_the_largest_finished_folder(self):
        m = self.mod()
        env = {"MUTBOX_JOBS_MAX_GB": "12", "MUTBOX_MIN_FREE_GB": "3"}
        self.assertEqual([x / self.GB for x in m.job_budget(60 * self.GB, [], env)], [12, 3, 1])
        self.assertEqual(m.job_budget(60 * self.GB, [int(2.5 * self.GB), self.GB], {})[2], int(2.5 * self.GB))
        self.assertEqual(m.job_budget(60 * self.GB, [4096], {})[2], self.GB)      # trees are dropped, so small folders do not shrink it
        self.assertEqual(m.job_budget(60 * self.GB, [], {"MUTBOX_JOB_ESTIMATE_GB": "4"})[2], 4 * self.GB)

    def test_the_oldest_finished_folders_go_until_the_jobs_fit_the_cap(self):
        got, left = self.room({"a": 10, "b": 10, "c": 10, "d": 10}, env={"MUTBOX_JOBS_MAX_GB": "25", "MUTBOX_JOB_ESTIMATE_GB": "1"})
        self.assertIsNone(got)
        self.assertEqual(left, ["c", "d"])      # 40 -> 30 -> 20: two dropped, oldest first, then it stops

    def test_a_job_under_the_cap_with_room_drops_nothing(self):
        got, left = self.room({"a": 10, "b": 10}, env={"MUTBOX_JOBS_MAX_GB": "25", "MUTBOX_JOB_ESTIMATE_GB": "1"})
        self.assertIsNone(got)
        self.assertEqual(left, ["a", "b"])

    def test_a_folder_with_a_stale_running_marker_is_dropped_like_any_other(self):
        # the worker holds the box lock here, and a job keeps that lock until it ends: a marker left by a killed worker is stale
        got, left = self.room({"a": 10, "b": 10, "c": 10}, running=("a",), env={"MUTBOX_JOBS_MAX_GB": "15", "MUTBOX_JOB_ESTIMATE_GB": "1"})
        self.assertIsNone(got)
        self.assertEqual(left, ["c"])

    def test_stale_marker_folders_do_not_force_a_refusal(self):
        got, left = self.room({"a": 5, "b": 5}, total=14, other=2, running=("a", "b"), env={"MUTBOX_MIN_FREE_GB": "4", "MUTBOX_JOB_ESTIMATE_GB": "1"})
        self.assertIsNone(got)      # free 2 < floor 4 + 1; dropping a (marked) frees 5
        self.assertEqual(left, ["b"])

    def test_the_cap_counts_this_jobs_estimate_too(self):
        got, left = self.room({"a": 10, "b": 10}, env={"MUTBOX_JOBS_MAX_GB": "20", "MUTBOX_JOB_ESTIMATE_GB": "1"})
        self.assertIsNone(got)
        self.assertEqual(left, ["b"])      # 20 fits the cap, 20 + 1 does not

    def test_exactly_the_floor_free_is_allowed_and_a_byte_less_is_refused(self):
        env = {"MUTBOX_MIN_FREE_GB": "4", "MUTBOX_JOB_ESTIMATE_GB": "0"}
        got, _ = self.room({}, total=6, other=2, env=env)
        self.assertIsNone(got)      # 4 free, floor 4
        got, _ = self.room({}, total=6, other=2.001, env=env)
        self.assertIn("refus", got)

    def test_a_setting_of_zero_is_a_setting_not_a_default(self):
        m = self.mod()
        cap, floor, est = m.job_budget(60 * self.GB, [5 * self.GB], {"MUTBOX_JOBS_MAX_GB": "0", "MUTBOX_MIN_FREE_GB": "0", "MUTBOX_JOB_ESTIMATE_GB": "0"})
        self.assertEqual((cap, floor, est), (0, 0, 0))

    def test_a_setting_that_is_not_a_number_or_negative_falls_back_to_the_default(self):
        m = self.mod()
        self.assertEqual(m.job_budget(60 * self.GB, [], {"MUTBOX_JOBS_MAX_GB": "x", "MUTBOX_MIN_FREE_GB": "-1"})[:2], (30 * self.GB, 6 * self.GB))

    def test_folder_size_counts_allocated_blocks_on_a_real_filesystem(self):
        m = self.mod()
        d = os.path.join(self.tmp.name, "sz")
        os.makedirs(os.path.join(d, "sub"))
        with open(os.path.join(d, "sub", "f"), "wb") as fh:
            fh.write(b"x" * 100000)
        os.symlink("/usr", os.path.join(d, "link"))      # not followed
        blocks = os.stat(os.path.join(d, "sub", "f")).st_blocks * 512
        got = m.folder_size(d)
        self.assertGreaterEqual(got, blocks)
        self.assertLess(got, blocks + 64 * 1024)
        with open(os.path.join(d, "sparse"), "wb") as fh:
            fh.truncate(10 * 1024 ** 3)      # apparent size 10 GB, nothing allocated
        self.assertLess(m.folder_size(d), blocks + 64 * 1024)

    def test_a_folder_that_cannot_be_removed_is_not_counted_as_freed(self):
        if os.geteuid() == 0:
            self.skipTest("root can remove it")
        m = self.mod()
        jobs = self.folders({"a": 5})
        locked = os.path.join(jobs, "a", "sub")
        os.makedirs(locked)
        open(os.path.join(locked, "f"), "w").close()
        os.chmod(locked, 0o500)
        self.addCleanup(os.chmod, locked, 0o700)
        m.folder_size = lambda p: 5 * self.GB
        disk = lambda path: (10 * self.GB, 8 * self.GB, 2 * self.GB)
        got = m.make_room(jobs, disk_usage=disk, env={"MUTBOX_MIN_FREE_GB": "4"})
        self.assertIn("refus", got)      # 2 free; the 5 GB were not freed

    def test_clean_old_runs_before_make_room(self):
        m = self.mod()
        calls = []
        m.clean_old = lambda jobs: calls.append("age")
        m.make_room = lambda jobs: calls.append("size") or "refused: stop here"
        stream = io.BytesIO()      # the request, which the worker reads before it makes room
        with tarfile.open(fileobj=stream, mode="w|") as tar:
            info = tarfile.TarInfo(".mutbox-request.json")
            info.size = 2
            tar.addfile(info, io.BytesIO(b"{}"))
        stream.seek(0)
        old, stdin = dict(os.environ), sys.stdin
        os.environ["MUTBOX_STATE"] = self.state
        sys.stdin = io.TextIOWrapper(stream)
        try:
            self.assertEqual(m.worker([]), 2)
        finally:
            sys.stdin = stdin
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(calls, ["age", "size"])

    def test_a_job_in_flight_has_its_running_marker(self):
        es = self.entries(survive=(), cmd_for='test -e "$HOME/.running" && grep -q line0 code.txt')
        r = self.box(es[:1], "--shards", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)      # a red baseline (exit 2) if the marker is missing
        jobs = os.path.join(self.state, "jobs")
        (name,) = os.listdir(jobs)
        self.assertNotIn(".running", os.listdir(os.path.join(jobs, name)))      # and gone when it ends

    def test_enough_must_be_free_for_this_job_besides_the_cap(self):
        # cap is generous (30 GB share), but only 6.5 GB are free: the floor 6 + the 1 GB estimate wants 7 free
        got, left = self.room({"a": 5, "b": 5}, total=17.5, other=2, env={"MUTBOX_JOBS_MAX_GB": "100"})
        self.assertIsNone(got)
        self.assertEqual(left, ["b"])      # dropping a frees 5: 6.5 -> 11.5

    def test_a_job_that_cannot_fit_even_when_every_finished_folder_goes_is_refused(self):
        got, left = self.room({"a": 1, "b": 1}, total=10, other=7.5, env={"MUTBOX_MIN_FREE_GB": "4", "MUTBOX_JOB_ESTIMATE_GB": "0"})
        self.assertIn("refus", got)
        self.assertIn("MUTBOX_MIN_FREE_GB", got)
        self.assertEqual(left, [])      # both went; 2.5 GB free is still under the floor of 4

    def test_a_disk_too_small_for_the_floor_even_when_empty_is_refused(self):
        got, left = self.room({}, total=5, other=0, env={"MUTBOX_MIN_FREE_GB": "6"})
        self.assertIn("refus", got)

    def test_the_worker_refuses_with_exit_two_and_a_problem_before_the_job_starts(self):
        r = self.box(self.entries(), env={"MUTBOX_MIN_FREE_GB": "100000000"})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refus", r.stderr)
        self.assertIn("MUTBOX_MIN_FREE_GB", r.stderr)
        self.assertNotIn("job started", r.stdout + r.stderr)
        self.assertEqual(r.stdout, "")
        jobs = os.path.join(self.state, "jobs")
        self.assertEqual([n for n in os.listdir(jobs)], [])      # nothing was unpacked

    def test_the_worker_drops_old_folders_over_the_cap_before_it_unpacks(self):
        jobs = os.path.join(self.state, "jobs")
        for i, name in enumerate(("o1", "o2", "o3")):
            os.makedirs(os.path.join(jobs, name))
            with open(os.path.join(jobs, name, "blob"), "wb") as fh:
                fh.write(b"x" * 16384)
            t = time.time() - (100 - i) * 60
            os.utime(os.path.join(jobs, name), (t, t))
        r = self.box(self.entries(survive=()), "--shards", "2", env={"MUTBOX_JOBS_MAX_GB": "0.00004", "MUTBOX_MIN_FREE_GB": "0", "MUTBOX_JOB_ESTIMATE_GB": "0"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        left = os.listdir(jobs)
        self.assertNotIn("o1", left)
        self.assertIn("o2", left)
        self.assertIn("o3", left)

    def test_a_finished_job_keeps_its_result_files_and_drops_the_unpacked_tree(self):
        r = self.box(self.entries(survive=()), "--shards", "2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        jobs = os.path.join(self.state, "jobs")
        (name,) = os.listdir(jobs)
        left = os.listdir(os.path.join(jobs, name))
        self.assertIn("batch.json", left)
        self.assertNotIn("tree", left)
        self.assertNotIn("tmp", left)
        self.assertNotIn(".running", left)

    def test_the_tree_can_be_kept_for_a_look(self):
        r = self.box(self.entries(survive=()), "--shards", "2", env={"MUTBOX_KEEP_TREE": "1"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        jobs = os.path.join(self.state, "jobs")
        (name,) = os.listdir(jobs)
        self.assertTrue(os.path.isdir(os.path.join(jobs, name, "tree")))
        self.assertNotIn(".running", os.listdir(os.path.join(jobs, name)))


if __name__ == "__main__":
    unittest.main()
