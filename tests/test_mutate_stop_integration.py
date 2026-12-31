"""Stopping mutate ends the processes of the test command. These start real process trees and signal them, so they run
only on GitHub's own machines (the `stop` job in .github/workflows/tests.yml); everywhere else they are skipped."""
import importlib.machinery, importlib.util, os, pty, shlex, shutil, signal, subprocess, sys, tempfile, time, unittest, unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import git_scrub  # noqa: E402,F401

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin")
MUTATE, BUGBAIT = os.path.join(BIN, "mutate"), os.path.join(BIN, "bugbait")

# a child and a grandchild: each notes its pid and sleeps
TREE = """\
import os, subprocess, sys, time
with open(sys.argv[1], "a") as fh:
    fh.write(f"{os.getpid()}\\n")
if int(sys.argv[2]):
    subprocess.Popen([sys.executable, __file__, sys.argv[1], str(int(sys.argv[2]) - 1)])
time.sleep(60)
"""


BROKEN_MARK_CHECK = """\
import importlib.machinery, importlib.util, os, signal, subprocess, sys
loader = importlib.machinery.SourceFileLoader("helper_mutate", sys.argv[1])
mutate = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(mutate)
mutate.STOP_GRACE = 0.2
command = mutate._start(["sleep", "30"], own_group=False)
mutate._belongs = lambda proc, pid: True      # the mark check, broken: it claims every process
listdir, shown = os.listdir, [sys.argv[2], str(command.pid), str(os.getpid())]
mutate.os.listdir = lambda path=".": shown if path == "/proc" else listdir(path)
mutate._stop_command(command, signal.SIGTERM)
print(command.wait(timeout=5))
"""


def _load(path=MUTATE):
    loader = importlib.machinery.SourceFileLoader("stop_" + os.path.basename(path), path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


# A wrong line in the code under test can signal nearly every process of the user: no override, on purpose.
@unittest.skipUnless(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
                     "stop tests run only on GitHub's own machines")
class StopEndsTheTestCommand(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        os.mkdir(os.path.join(self.tmp, "tmpdir"))
        self.pids = os.path.join(self.tmp, "pids")
        self.tree = self.write(os.path.join(self.tmp, "tree.py"), TREE)
        self.env = {**os.environ, "TMPDIR": os.path.join(self.tmp, "tmpdir"), "MUTATE_FREE_CORES": "2", "MUTATE_STOP_GRACE": "0.5"}
        self.addCleanup(self.kill_leftovers)     # runs before the folder goes

    def write(self, rel, text):
        path = os.path.join(self.repo, rel)
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def read(self, rel):
        with open(os.path.join(self.repo, rel), "rb") as fh:
            return fh.read()

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.repo,
                       check=True, capture_output=True)

    def spawn_tree(self):
        return f"{sys.executable} {self.tree} {self.pids} 2"

    def survivors(self):
        """Live processes whose command line names this test's own folder: only ones this test started."""
        found = []
        for name in os.listdir("/proc"):
            if not name.isdigit() or int(name) == os.getpid():
                continue
            try:
                with open(f"/proc/{name}/cmdline", "rb") as fh:
                    line = fh.read()
            except OSError:
                continue
            if os.fsencode(self.tmp) in line:     # a zombie's command line is empty
                found.append(int(name))
        return found

    def kill_leftovers(self):
        for pid in self.survivors():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def assert_no_survivors(self):
        end = time.monotonic() + 5
        while self.survivors() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(self.survivors(), [])

    def wait_for_tree(self):
        end = time.monotonic() + 20
        while time.monotonic() < end:
            if os.path.exists(self.pids) and len(self.read(self.pids).split()) >= 3:
                return
            time.sleep(0.05)
        self.fail("the test command never started its processes")

    def stop_mid_run(self, argv, sig, group=False):
        if os.path.exists(self.pids):
            os.remove(self.pids)
        p = subprocess.Popen([sys.executable, *argv], cwd=self.repo, env=self.env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            self.wait_for_tree()
            (os.killpg if group else os.kill)(p.pid, sig)
            p.wait(timeout=20)
        finally:
            if p.poll() is None:
                p.kill(); p.wait()
        self.assertEqual(p.returncode, 130)
        self.assert_no_survivors()

    def one_mutation(self, *flags):
        self.write("a.txt", "alpha\n")
        return [MUTATE, *flags, "a.txt", "alpha", "ALPHA", "--", "sh", "-c",
                f"if grep -q ALPHA a.txt; then {self.spawn_tree()}; fi"]

    def test_every_stop_signal_ends_the_command_and_restores_the_file(self):
        for flags in (("--timeout", "60"), ()):
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                with self.subTest(flags=flags, sig=sig):
                    self.stop_mid_run(self.one_mutation(*flags), sig)
                    self.assertEqual(self.read("a.txt"), b"alpha\n")

    def test_a_stop_sent_to_mutates_process_group_ends_the_command(self):
        self.stop_mid_run(self.one_mutation("--timeout", "60"), signal.SIGTERM, group=True)     # the job cap, a cancel
        self.assertEqual(self.read("a.txt"), b"alpha\n")

    def shard_batch(self):
        self.write("a.txt", "alpha beta\n")
        self.write("batch.json", '[{"file": "a.txt", "old": "alpha", "new": "ALPHA"}, {"file": "a.txt", "old": "beta", "new": "BETA"}]')
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "x")
        return ["--batch", "batch.json", "--", "sh", "-c", f"if grep -q '[AB][LE]' a.txt; then {self.spawn_tree()}; fi"]

    def test_stopping_a_sharded_run_ends_every_workers_command(self):
        for flags in (("--timeout", "60"), ()):
            with self.subTest(flags=flags):
                if not os.path.exists(os.path.join(self.repo, ".git")):
                    batch = self.shard_batch()
                self.stop_mid_run([MUTATE, "--isolate", "--shards", "2", *flags, *batch], signal.SIGTERM)

    def test_stopping_during_the_python_coverage_run_ends_it(self):
        self.write("m.py", "def f():\n    return 1\n")
        self.write("test_m.py", "import os, subprocess, unittest, m\n\n\nclass T(unittest.TestCase):\n    def test_f(self):\n"
                   "        if 'MUTATE_COV_EACH' in os.environ:\n"
                   f"            subprocess.run({self.spawn_tree()!r}.split())\n"
                   "        self.assertEqual(m.f(), 1)\n")
        self.write("batch.json", '[{"file": "m.py", "old": "return 1", "new": "return 2"}]')
        self.stop_mid_run([MUTATE, "--batch", "batch.json", "--", sys.executable, "-m", "unittest", "test_m"], signal.SIGTERM)

    def test_stopping_during_the_js_coverage_run_ends_it(self):
        jest = self.write("jest", f'#!/bin/sh\ncase "$*" in *--coverage*) {self.spawn_tree()};; esac\n')
        os.chmod(jest, 0o755)
        self.write("m.js", "const one = 1\n")
        self.write("m.test.js", "")
        self.write("batch.json", '[{"file": "m.js", "old": "= 1", "new": "= 2"}]')
        self.stop_mid_run([MUTATE, "--batch", "batch.json", "--", jest, "m.test.js"], signal.SIGTERM)

    def test_a_stop_that_arrives_while_the_command_is_being_started_still_ends_it(self):
        mutate = _load()
        real = subprocess.Popen

        class StopsAtOnce(real):
            def __init__(proc, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.wait_for_tree()
                os.kill(os.getpid(), signal.SIGTERM)     # before the caller has the process in hand

        old = signal.signal(signal.SIGTERM, mutate._on_signal)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        with unittest.mock.patch.object(mutate.subprocess, "Popen", StopsAtOnce), self.assertRaises(SystemExit) as stop:
            mutate._run(self.spawn_tree().split())
        self.assertEqual(stop.exception.code, 130)
        self.assert_no_survivors()

    def test_leaving_by_an_exception_ends_the_command(self):
        mutate = _load()

        class Interrupted(subprocess.Popen):
            def communicate(proc, *args, **kwargs):
                self.wait_for_tree()
                raise KeyboardInterrupt

        with unittest.mock.patch.object(mutate.subprocess, "Popen", Interrupted), self.assertRaises(KeyboardInterrupt):
            mutate._run(self.spawn_tree().split())
        self.assert_no_survivors()

    def test_a_stop_that_arrives_while_a_shard_worker_is_being_started_reaches_it(self):
        mutate = _load()
        told = []

        class Worker:
            def __init__(proc, *args, **kwargs):
                os.kill(os.getpid(), signal.SIGTERM)

            def send_signal(proc, sig):
                told.append(sig)

        old = signal.signal(signal.SIGTERM, mutate._on_signal)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        with unittest.mock.patch.object(mutate.subprocess, "Popen", Worker), self.assertRaises(SystemExit):
            mutate._worker(0, "slice.json", ["true"], self.tmp, "rev", "token", {}, None)
        self.assertEqual(told, [signal.SIGTERM])

    def test_a_stop_that_arrives_while_a_remote_slot_is_being_started_reaches_it(self):
        mutate = _load()
        told = []

        class Slot:
            def __init__(proc, *args, **kwargs):
                os.kill(os.getpid(), signal.SIGTERM)

            def send_signal(proc, sig):
                told.append(sig)

        old = signal.signal(signal.SIGTERM, mutate._on_signal)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        with unittest.mock.patch.object(mutate, "_Slot", Slot), self.assertRaises(SystemExit):
            mutate._start_slot("box", [], ["true"], self.tmp, self.tmp, self.tmp, 0, None)
        self.assertEqual(told, [signal.SIGTERM])

    def test_a_sharded_run_that_crashes_stops_its_workers_rather_than_killing_them(self):
        batch = self.shard_batch()
        mutate = _load()
        start = mutate._worker

        def second_cannot_start(k, *args, **kwargs):
            if k == 0:
                return start(k, *args, **kwargs)
            self.wait_for_tree()
            raise OSError("no more processes")

        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.repo)
        with unittest.mock.patch.dict(os.environ, self.env), unittest.mock.patch.object(mutate, "_worker", second_cannot_start), \
                self.assertRaises(OSError):
            mutate.sharded_batch(batch[1], batch[3:], 2)
        self.assert_no_survivors()

    def test_a_stop_while_the_isolated_copy_is_being_removed_leaves_no_worktree_registered(self):
        # a git that waits at one step of the cleanup until told to go on, so the stop arrives during that step
        removing, go = os.path.join(self.tmp, "removing"), os.path.join(self.tmp, "go")
        shim = os.path.join(self.tmp, "shim")
        os.mkdir(shim)
        added = os.path.join(self.tmp, "added")      # the copy exists, so the next rev-parse is the cleanup's
        with open(os.path.join(shim, "git"), "w") as fh:
            fh.write('#!/bin/sh\n'
                     f'if [ "$1 $2" = "$WAIT_AT" ] && {{ [ "$1" = worktree ] || [ -e {added} ]; }}; then\n'
                     f'  echo > {removing}\n  for i in $(seq 200); do [ -e {go} ] && break; sleep 0.05; done\nfi\n'
                     f'if [ "$1 $2" = "worktree add" ]; then echo > {added}; fi\n'
                     f'exec {shlex.quote(shutil.which("git"))} "$@"\n')
        os.chmod(os.path.join(shim, "git"), 0o755)
        self.write("a.txt", "alpha\n")
        self.write("batch.json", '[{"file": "a.txt", "old": "alpha", "new": "ALPHA"}]')
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "x")
        env = {**self.env, "PATH": shim + os.pathsep + self.env["PATH"]}
        steps = ("rev-parse --git-common-dir", "worktree remove", "worktree prune")
        for step, group in ((s, g) for s in steps for g in (False, True)):     # True: the signal is to the whole group
            with self.subTest(step=step, group=group):
                for path in (removing, go, added):
                    if os.path.exists(path):
                        os.remove(path)
                p = subprocess.Popen([sys.executable, MUTATE, "--isolate", "--batch", "batch.json", "--", "grep", "-q", "alpha", "a.txt"],
                                     cwd=self.repo, env={**env, "WAIT_AT": step}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
                self.addCleanup(lambda p=p: (p.poll() is None and p.kill(), p.wait()))
                self.wait_until(lambda: os.path.exists(removing))
                (os.killpg if group else os.kill)(p.pid, signal.SIGTERM)
                time.sleep(0.5)     # the handler has run before the removal goes on
                with open(go, "w"):
                    pass
                self.assertEqual(p.wait(timeout=20), 130)
                listed = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=self.repo, check=True,
                                        capture_output=True, text=True).stdout
                self.assertEqual([l for l in listed.splitlines() if l.startswith("worktree ")], [f"worktree {self.repo}"])
                left = [n for n in os.listdir(os.path.join(self.tmp, "tmpdir")) if n.startswith("mutate-isolate-")]
                self.assertEqual(left, [])
                self.assertFalse(os.path.exists(os.path.join(self.repo, "mutate-isolate.lock")))
                self.assert_no_survivors()

    def start(self, argv, **kwargs):
        p = subprocess.Popen([sys.executable, *argv], cwd=self.repo, env=self.env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, **kwargs)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        self.wait_for_tree()
        return p

    def wait_until(self, what):
        end = time.monotonic() + 10
        while not what() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertTrue(what())

    def test_nested_mutate_stopped_by_a_group_signal_restores_both_files(self):
        for flags in ((), ("--timeout", "60")):
            with self.subTest(flags=flags):
                self.write("a.txt", "alpha\n")
                self.write("b.txt", "beta\n")
                inner = shlex.join([sys.executable, MUTATE, *flags, "b.txt", "beta", "BETA", "--", "sh", "-c",
                                    f"if grep -q BETA b.txt; then {self.spawn_tree()}; fi"])
                self.stop_mid_run([MUTATE, *flags, "a.txt", "alpha", "ALPHA", "--", "sh", "-c",
                                   f"if grep -q ALPHA a.txt; then {inner}; fi"], signal.SIGTERM, group=True)
                self.assertEqual((self.read("a.txt"), self.read("b.txt")), (b"alpha\n", b"beta\n"))

    def trapping(self, trap, *flags):
        self.write("a.txt", "alpha\n")
        return [MUTATE, *flags, "a.txt", "alpha", "ALPHA", "--", "sh", "-c",
                f"if grep -q ALPHA a.txt; then trap {shlex.quote(trap)} INT TERM; {self.spawn_tree()}; fi"]

    def test_the_commands_cleanup_trap_runs_on_a_stop(self):
        cleaned = os.path.join(self.tmp, "cleaned")
        for flags in ((), ("--timeout", "60")):
            for sig, group in ((signal.SIGINT, True), (signal.SIGTERM, False)):     # a terminal's Ctrl-C; a kill of mutate
                with self.subTest(flags=flags, sig=sig):
                    if os.path.exists(cleaned):
                        os.remove(cleaned)
                    self.stop_mid_run(self.trapping(f"echo > {cleaned}; echo ALPHA > a.txt; exit 1", *flags), sig, group)
                    self.assertTrue(os.path.exists(cleaned))
                    self.assertEqual(self.read("a.txt"), b"alpha\n")     # the trap put the change back: undone

    def test_the_file_is_restored_before_a_slow_cleanup_is_over(self):
        self.env["MUTATE_STOP_GRACE"] = "30"
        p = self.start(self.trapping(""))     # ignores TERM
        os.kill(p.pid, signal.SIGTERM)
        self.wait_until(lambda: self.read("a.txt") == b"alpha\n")
        self.assertIsNone(p.poll())     # still waiting for the command: a SIGKILL now would find the file restored

    def test_without_a_timeout_a_signal_to_mutates_group_reaches_the_command_as_before(self):
        for sig in (signal.SIGKILL, signal.SIGQUIT):
            with self.subTest(sig=sig):
                if os.path.exists(self.pids):
                    os.remove(self.pids)
                p = self.start(self.one_mutation())
                os.killpg(p.pid, sig)
                p.wait(timeout=20)
                self.assert_no_survivors()

    def test_without_a_timeout_the_command_can_read_the_terminal(self):
        self.write("a.txt", "alpha\n")
        got = os.path.join(self.tmp, "got")
        cmd = f"if grep -q ALPHA a.txt; then read x < /dev/tty && echo $x > {got}; fi"
        pid, terminal = pty.fork()
        if not pid:
            try:
                os.chdir(self.repo)
                os.execve(sys.executable, [sys.executable, MUTATE, "a.txt", "alpha", "ALPHA", "--", "sh", "-c", cmd], self.env)
            finally:
                os._exit(99)
        self.addCleanup(os.close, terminal)
        os.write(terminal, b"typed\n")
        try:
            while os.read(terminal, 1024):
                pass
        except OSError:      # the terminal closed: mutate has ended
            pass
        os.waitpid(pid, 0)
        with open(got) as fh:
            self.assertEqual(fh.read(), "typed\n")

    def test_a_group_whose_leader_was_already_waited_for_is_not_signalled(self):
        mutate = _load()
        for known_to_popen in (True, False):     # False: reaped before returncode was set, or SIGCHLD ignored
            with self.subTest(known_to_popen=known_to_popen):
                proc = subprocess.Popen(["true"], start_new_session=True)
                if known_to_popen:
                    proc.wait()
                else:
                    os.waitpid(proc.pid, 0)
                with unittest.mock.patch.object(mutate.os, "killpg") as killpg:
                    mutate._kill_group(proc)
                killpg.assert_not_called()
                proc.returncode = 0

        # Popen has waited: the pid may since have gone to another child, which the kernel would answer for
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), os.waitpid(proc.pid, 0)))
        proc.returncode = 0
        with unittest.mock.patch.object(mutate.os, "killpg") as killpg:
            mutate._kill_group(proc)
        killpg.assert_not_called()

    def test_a_stop_while_prove_starts_the_command_ends_it(self):
        bugbait = _load(BUGBAIT)
        self.write("calc.txt", "one\n")
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        real = subprocess.Popen
        tree = self.tree

        class StopsAtOnce(real):
            def __init__(proc, argv, *args, **kwargs):
                super().__init__(argv, *args, **kwargs)
                if tree in argv:
                    self.wait_for_tree()
                    os.kill(os.getpid(), signal.SIGTERM)

        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.repo)
        with unittest.mock.patch.dict(os.environ, self.env), unittest.mock.patch.object(subprocess, "Popen", StopsAtOnce), \
                self.assertRaises(SystemExit):
            bugbait.prove_main(["calc.txt", "one", "two", "--", *self.spawn_tree().split()])
        self.assert_no_survivors()

    def test_output_written_during_the_cleanup_is_read(self):
        self.env["MUTATE_STOP_GRACE"] = "3"
        cleaned = os.path.join(self.tmp, "cleaned")
        for flags in ((), ("--timeout", "60")):
            with self.subTest(flags=flags):
                if os.path.exists(cleaned):
                    os.remove(cleaned)
                # more than a pipe holds: the trap ends only if somebody reads it
                self.stop_mid_run(self.trapping(f"head -c 300000 /dev/zero; echo > {cleaned}; exit 1", *flags), signal.SIGTERM)
                self.assertTrue(os.path.exists(cleaned))

    def test_without_a_timeout_the_command_is_first_left_to_end_by_itself(self):
        self.env["MUTATE_STOP_GRACE"] = "10"
        self.write("a.txt", "alpha\n")
        done = os.path.join(self.tmp, "done")
        started = os.path.join(self.tmp, "started")
        p = subprocess.Popen([sys.executable, MUTATE, "a.txt", "alpha", "ALPHA", "--", "sh", "-c",
                              f"if grep -q ALPHA a.txt; then echo > {started}; sleep 1; echo > {done}; fi"],
                             cwd=self.repo, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        self.wait_until(lambda: os.path.exists(started))
        os.kill(p.pid, signal.SIGTERM)     # to mutate alone; a signal to the group would have reached the command itself
        self.assertEqual(p.wait(timeout=30), 130)
        self.assertTrue(os.path.exists(done))

    def test_a_file_the_cleanup_rewrites_gets_the_original_back(self):
        self.env["MUTATE_STOP_GRACE"] = "10"
        # The group signal reaches the trap and mutate at once: the edit waits for the restored text (not only for ALPHA to go:
        # the restore empties the file before it writes it), then for mutate to have read it back.
        argv = self.trapping("until grep -q alpha a.txt; do sleep 0.05; done; sleep 1; echo edited > a.txt; exit 1")
        p = subprocess.Popen([sys.executable, *argv], cwd=self.repo, env=self.env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        self.wait_for_tree()
        os.killpg(p.pid, signal.SIGTERM)
        _, err = p.communicate(timeout=30)
        self.assertEqual((p.returncode, self.read("a.txt")), (130, b"alpha\n"), err)
        for ending, held in ((".rewritten", b"edited\n"), (".orig", b"alpha\n")):
            saved = [w for w in err.split() if w.endswith(ending)]
            self.assertTrue(saved, err)
            with open(saved[0], "rb") as fh:
                self.assertEqual(fh.read(), held)

    def test_a_stop_while_the_change_is_being_written_restores_the_file(self):
        mutate = _load()
        target = self.write("a.txt", "alpha-original\n")

        class StopsAfterWrite:
            def __init__(fh, real):
                fh.real = real

            def __enter__(fh):
                return fh

            def __exit__(fh, *exc):
                fh.real.close()     # flushes what write() buffered, over anything written meanwhile

            def write(fh, data):
                fh.real.write(data)
                if data == b"x\n":
                    os.kill(os.getpid(), signal.SIGTERM)

        def opening(path, mode="r", *args, **kwargs):
            real = open(path, mode, *args, **kwargs)
            return StopsAfterWrite(real) if (path, mode) == (target, "wb") else real

        old = signal.signal(signal.SIGTERM, mutate._on_signal)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        mutate.open = opening
        with self.assertRaises(SystemExit):
            mutate.apply_and_run(target, "alpha-original", "x", False, ["true"])
        self.assertEqual(self.read("a.txt"), b"alpha-original\n")

    def test_only_what_carries_the_commands_mark_is_signalled(self):
        mutate = _load()
        mutate.STOP_GRACE = 0.2
        # The one test to run when the mark check is changed: it can reach only the three processes started here. The tests
        # that run mutate as a program would let a broken check signal every process of this user.
        bystander = subprocess.Popen(["sleep", "30"])
        command = mutate._start(["sleep", "30"], own_group=False)
        sibling = mutate._start(["sleep", "30"], own_group=False)
        for proc in (bystander, command, sibling):
            self.addCleanup(lambda p=proc: (p.kill(), p.wait()))
        listdir = os.listdir
        ours = [str(p.pid) for p in (bystander, command, sibling)]
        with unittest.mock.patch.object(mutate.os, "listdir", lambda path=".": ours if path == "/proc" else listdir(path)):
            mutate._stop_command(command, signal.SIGTERM)
        self.assertEqual(command.wait(timeout=5), -signal.SIGTERM)
        for other in (bystander, sibling):
            with self.assertRaises(subprocess.TimeoutExpired):
                other.wait(timeout=0.3)

    def test_a_broken_mark_check_cannot_reach_a_process_outside_mutate(self):
        # A helper plays mutate, so the bystander (this test's child, the helper's sibling) is a stranger to it. The helper
        # is shown only the processes named here, so a broken guard can reach nothing else.
        helper = self.write("helper.py", BROKEN_MARK_CHECK)
        bystander = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (bystander.kill(), bystander.wait()))
        # -B: a bin/__pycache__ left in the checkout fails test_packaging, which reads every entry of bin/
        done = subprocess.run([sys.executable, "-B", helper, MUTATE, str(bystander.pid)], capture_output=True, text=True, timeout=30)
        self.assertEqual((done.returncode, done.stdout), (0, f"{-signal.SIGTERM}\n"), done.stderr)
        with self.assertRaises(subprocess.TimeoutExpired):
            bystander.wait(timeout=0.3)

    def test_a_stop_ends_a_process_whose_parent_had_already_gone(self):
        # The subshell ends at once, so the tree it started is nobody's child but the reaper's.
        self.write("a.txt", "alpha\n")
        self.stop_mid_run([MUTATE, "a.txt", "alpha", "ALPHA", "--", "sh", "-c",
                           f"if grep -q ALPHA a.txt; then ( {self.spawn_tree()} & ); sleep 60; fi"], signal.SIGTERM)

    def test_an_orphan_that_ends_while_the_command_runs_is_not_left_a_zombie(self):
        # A zombie answers `kill -0`: a command waiting for its daemon to go would wait for ever.
        orphan = os.path.join(self.tmp, "orphan")
        cmd = (f"if grep -q ALPHA a.txt; then ( sh -c 'echo $$ > {orphan}' & ); "
               f"while [ ! -s {orphan} ]; do sleep 0.05; done; "
               f"for i in $(seq 60); do kill -0 $(cat {orphan}) 2>/dev/null || exit 1; sleep 0.05; done; fi")
        for flags in ((), ("--timeout", "60")):
            with self.subTest(flags=flags):
                self.write("a.txt", "alpha\n")
                done = subprocess.run([sys.executable, MUTATE, *flags, "a.txt", "alpha", "ALPHA", "--", "sh", "-c", cmd],
                                      cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=30)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)     # CAUGHT: the orphan was gone

    def test_orphans_that_had_ended_are_reaped_when_the_command_ends(self):
        mutate = _load()
        orphan = os.path.join(self.tmp, "orphan")
        # The command ends as soon as its orphan is a zombie: before any reaping made while it runs.
        mutate._REAP_EVERY = 60
        done = mutate._run(["sh", "-c", f"( sh -c 'echo $$ > {orphan}' & ); while [ ! -s {orphan} ]; do sleep 0.01; done; "
                                        f"while ! grep -q '^State:.Z' /proc/$(cat {orphan})/status; do sleep 0.01; done"])
        self.assertEqual(done.returncode, 0, done.stdout)
        with open(orphan) as fh:
            self.assertFalse(os.path.exists(f"/proc/{int(fh.read())}"))

    def test_a_cleanup_trap_that_deletes_or_empties_the_file_does_not_leave_it_missing(self):
        for trap in ("rm a.txt; exit 1", ": > a.txt; exit 1"):
            for flags in ((), ("--timeout", "60")):
                with self.subTest(trap=trap, flags=flags):
                    self.stop_mid_run(self.trapping(trap, *flags), signal.SIGTERM)
                    self.assertEqual(self.read("a.txt"), b"alpha\n")

    def test_with_a_timeout_a_stopped_command_gets_its_grace_to_clean_up(self):
        self.env["MUTATE_STOP_GRACE"] = "10"
        cleaned = os.path.join(self.tmp, "cleaned")
        self.stop_mid_run(self.trapping(f"sleep 1; echo > {cleaned}; exit 1", "--timeout", "60"), signal.SIGTERM)
        self.assertTrue(os.path.exists(cleaned))

    def test_with_a_timeout_what_ignores_the_stop_is_killed_even_after_its_leader_has_gone(self):
        # The shell ends on the TERM; the tree under it ignores it and is all that is left of the group.
        self.write("a.txt", "alpha\n")
        stubborn = f"(trap '' TERM; exec {self.spawn_tree()}) & wait"
        self.stop_mid_run([MUTATE, "--timeout", "60", "a.txt", "alpha", "ALPHA", "--", "sh", "-c",
                           f"if grep -q ALPHA a.txt; then {stubborn}; fi"], signal.SIGTERM)

    def test_no_grace_is_waited_for_a_group_whose_leader_has_been_waited_for(self):
        # Nothing can be signalled by then: what is left in the group is what the command meant to leave.
        mutate = _load()
        mutate.STOP_GRACE = 20
        command = mutate._start(["sh", "-c", "sleep 30 &"], own_group=True)
        self.addCleanup(os.killpg, command.pid, signal.SIGKILL)     # the sleep holds the group's id until then
        command.wait(timeout=10)
        began = time.monotonic()
        mutate._stop_command(command, signal.SIGTERM)
        self.assertLess(time.monotonic() - began, 10)

    def test_the_grace_is_a_bounded_number_of_seconds(self):
        for given, taken in (("inf", 30.0), ("1e9", 30.0), ("nan", 2.0), ("-1", 2.0), ("soon", 2.0), ("", 2.0), ("0", 0.0), ("5", 5.0)):
            with self.subTest(given=given), unittest.mock.patch.dict(os.environ, {"MUTATE_STOP_GRACE": given}):
                self.assertEqual(_load().STOP_GRACE, taken)

if __name__ == "__main__":
    unittest.main()
