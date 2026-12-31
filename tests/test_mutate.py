"""Tests for bin/mutate: it must report whether a test notices a change, and ALWAYS put the file back."""
import fcntl
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import shlex
import shutil
import signal
import time
import re
import unittest
import unittest.mock
os.environ.setdefault("MUTATE_FREE_CORES", "64")      # shard counts in these tests must not depend on how busy the box is
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()  # an inherited GIT_DIR would send this module's git into that repo
os.environ.pop("MUTATE_RECHECK_HOSTS", None)      # a --shards run here must not send a test tree to the caller's boxes

NOT_ROOT = unittest.skipIf(os.geteuid() == 0, "root ignores chmod, so the write cannot be refused")
MUTATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "mutate")


class Mutate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = os.path.join(self.tmp.name, "code.txt")
        with open(self.f, "w") as fh:
            fh.write("alpha\nbeta\n")

    def tearDown(self):
        self.tmp.cleanup()

    def mut(self, old, new, *cmd, flags=()):
        return subprocess.run([sys.executable, MUTATE, *flags, self.f, old, new, "--", *cmd], text=True, capture_output=True, timeout=30)

    def content(self):
        with open(self.f) as fh:
            return fh.read()

    def test_failing_command_means_caught_and_the_file_is_restored(self):
        r = self.mut("alpha", "ALPHA", "sh", "-c", f"grep -q alpha {self.f}")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1].split()[0]), (0, "CAUGHT"))
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_the_command_cannot_read_or_write_python_bytecode(self):
        # A same-size, same-second edit left the old .pyc in use, so a mutant read SURVIVED.
        # PYTHONDONTWRITEBYTECODE alone still reads an old .pyc; an empty cache prefix hides them all.
        check = ("import os, sys; p = os.environ.get('PYTHONPYCACHEPREFIX'); "
                 "sys.exit(0 if os.environ.get('PYTHONDONTWRITEBYTECODE') == '1' and p and not os.path.exists(p) else 3)")
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
        r = subprocess.run([sys.executable, MUTATE, self.f, "alpha", "ALPHA", "--", sys.executable, "-c", check],
                           text=True, capture_output=True, timeout=30, env=env)
        self.assertEqual(r.stdout.splitlines()[-1].split()[0], "SURVIVED", r.stdout)  # the check passed on the mutant

    def test_the_command_writes_delegation_rows_to_a_private_folder_not_the_shared_log(self):
        # a mutation replay of an old tree ran its tests under mutate and wrote hundreds of
        # fake rows into a shared log. NOTES_DIR stands in for a shared notes directory.
        mem = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, mem, True)
        shared = os.path.join(mem, "shared", "logs")
        # a tool under test may write rows under LOCAL_FIRST_LOG_DIR; this stands in for it (a row written there)
        check = ("import os, sys; "
                 "d = os.environ.get('LOCAL_FIRST_LOG_DIR'); "
                 "d and (os.makedirs(d, exist_ok=True), open(os.path.join(d, 'rows.jsonl'), 'a').write('{}')); "
                 "sys.exit(0 if d and os.listdir(d) and not os.path.exists(%r) else 3)") % (shared,)
        env = {k: v for k, v in os.environ.items() if k != "LOCAL_FIRST_LOG_DIR"}
        env["NOTES_DIR"] = mem
        r = subprocess.run([sys.executable, MUTATE, self.f, "alpha", "ALPHA", "--", sys.executable, "-c", check],
                           text=True, capture_output=True, timeout=30, env=env)
        self.assertEqual((r.returncode, r.stdout.split()[:1]), (1, ["SURVIVED"]), r.stdout + r.stderr)
        self.assertFalse(os.path.exists(shared))

    def test_a_caller_set_shared_log_is_not_written_either(self):
        # a session's LOCAL_FIRST_LOG_DIR can name the shared log itself: mutate still uses its private folder 
        mem = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, mem, True)
        shared = os.path.join(mem, "shared", "logs")
        check = ("import os, sys; "
                 "d = os.environ.get('LOCAL_FIRST_LOG_DIR'); "
                 "d and d != %r and (os.makedirs(d, exist_ok=True), open(os.path.join(d, 'rows.jsonl'), 'a').write('{}')); "
                 "sys.exit(0 if d and d != %r and os.listdir(d) and not os.path.exists(%r) else 3)") % (shared, shared, shared)
        env = {**os.environ, "LOCAL_FIRST_LOG_DIR": shared, "NOTES_DIR": mem}
        r = subprocess.run([sys.executable, MUTATE, self.f, "alpha", "ALPHA", "--", sys.executable, "-c", check],
                           text=True, capture_output=True, timeout=30, env=env)
        self.assertEqual((r.returncode, r.stdout.split()[:1]), (1, ["SURVIVED"]), r.stdout + r.stderr)
        self.assertFalse(os.path.exists(shared))

    def test_passing_command_means_survived(self):
        r = self.mut("alpha", "ALPHA", "true")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1].split()[0]), (1, "SURVIVED"))
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_the_change_is_in_place_while_the_command_runs(self):
        r = self.mut("alpha", "ALPHA", "sh", "-c", f"grep -q ALPHA {self.f}")
        self.assertEqual(r.stdout.splitlines()[-1].split()[0], "SURVIVED")   # the command saw ALPHA and passed

    def test_a_crashing_command_still_restores(self):
        # Crashes only while the change is in, so the baseline is green and the crash is the mutated run's.
        r = self.mut("beta", "BETA", "sh", "-c", f"grep -q BETA {self.f} && exit 7 || exit 0")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1].split()[0]), (0, "CAUGHT"))
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_hang_with_the_change_in_is_caught_and_the_file_is_restored(self):
        # CMD hangs only while the change is in (an endless loop a mutation caused); its child must die too.
        script = f"if grep -q ALPHA {self.f}; then sleep 60 & wait; fi"
        r = self.mut("alpha", "ALPHA", "sh", "-c", script, flags=("--timeout", "2"))
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1].split()[0]), (0, "CAUGHT"))
        self.assertIn("killed after 2s", r.stdout)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_command_that_hangs_without_the_change_is_a_baseline_timeout_not_a_red_baseline(self):
        # a baseline killed by --timeout says nothing about the tests (the box was slow or the limit short);
        # "baseline red" would send the reader to fix a suite that is fine. Its own exit, 9, tells the two apart.
        r = self.mut("alpha", "ALPHA", "sh", "-c", "echo stalled-here; sleep 60", flags=("--timeout", "1"))
        self.assertEqual(r.returncode, 9)
        self.assertIn("stalled-here", r.stdout)   # the hung baseline's last lines are shown
        self.assertIn("mutate: baseline timed out (infra, nothing tested)", r.stderr)
        self.assertNotIn("baseline red", r.stdout + r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_bad_timeout_is_a_usage_error(self):
        for bad in ("0", "soon"):
            r = self.mut("alpha", "ALPHA", "true", flags=("--timeout", bad))
            self.assertEqual(r.returncode, 2)

    def test_a_command_that_fails_without_the_change_is_not_a_catch(self):
        # A red suite fails with or without the change: calling that CAUGHT is the false positive this guards.
        r = self.mut("alpha", "ALPHA", "false")
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("CAUGHT", r.stdout + r.stderr)
        self.assertIn("baseline", r.stdout + r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_passing_command_is_still_survived_with_no_baseline_complaint(self):
        r = self.mut("alpha", "ALPHA", "true")
        self.assertNotIn("baseline", r.stdout + r.stderr)

    def test_missing_or_ambiguous_text_runs_nothing(self):
        r = self.mut("gamma", "x", "false")
        self.assertEqual(r.returncode, 2)
        with open(self.f, "w") as fh:
            fh.write("a a\n")
        r = self.mut("a", "b", "true")
        self.assertEqual(r.returncode, 2)
        r = self.mut("a", "b", "true", flags=("-a",))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.content(), "a a\n")

    def test_a_command_that_cannot_run_is_a_usage_failure_not_a_catch(self):
        # 127 is the shell's "not found", 126 "not executable"; neither says anything about the change.
        for code in (126, 127):
            r = self.mut("alpha", "ALPHA", "sh", "-c", f"exit {code}")
            self.assertEqual(r.returncode, 2, code)
            self.assertNotIn("CAUGHT", r.stdout + r.stderr)
            self.assertIn("could not run", r.stdout + r.stderr)
            self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_missing_program_is_a_usage_failure_with_the_file_restored(self):
        r = self.mut("alpha", "ALPHA", "/nonexistent/program")
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("could not run", r.stdout + r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_file_that_cannot_be_read_is_a_usage_failure_not_a_survivor(self):
        for target in (os.path.join(self.tmp.name, "nofile"), self.tmp.name):   # missing, a directory
            r = subprocess.run([sys.executable, MUTATE, target, "a", "b", "--", "true"], text=True, capture_output=True, timeout=30)
            self.assertEqual(r.returncode, 2, target)
            self.assertNotIn("Traceback", r.stderr)
            self.assertIn(target, r.stderr)

    def test_text_that_cannot_be_encoded_is_a_usage_failure_not_a_survivor(self):
        r = self.mut("\udcff", "x", "true")   # what a non-UTF-8 byte on the command line becomes
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("UTF-8", r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    @NOT_ROOT
    def test_a_restore_that_fails_exits_3_and_names_the_saved_original(self):
        # CMD makes the file read-only while the change is in, so the write-back is refused.
        r = self.mut("alpha", "ALPHA", "sh", "-c", f"if grep -q ALPHA {self.f}; then chmod 444 {self.f}; fi")
        os.chmod(self.f, 0o644)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("FAILED TO RESTORE", r.stderr)
        saved = [w for w in r.stderr.split() if w.endswith(".orig")]
        self.assertTrue(saved, r.stderr)
        try:
            with open(saved[0]) as fh:
                self.assertEqual(fh.read(), "alpha\nbeta\n")
        finally:
            os.unlink(saved[0])

    def test_the_saved_original_is_deleted_after_a_normal_run(self):
        tmpdir = os.path.join(self.tmp.name, "tmpdir")
        os.mkdir(tmpdir)
        subprocess.run([sys.executable, MUTATE, self.f, "alpha", "ALPHA", "--", "true"], text=True, capture_output=True,
                       timeout=30, env={**os.environ, "TMPDIR": tmpdir})
        self.assertEqual(os.listdir(tmpdir), [])

    def test_empty_old_text_is_a_usage_failure_even_with_all(self):
        for flags in ((), ("-a",)):
            r = subprocess.run([sys.executable, MUTATE, *flags, self.f, "", "X", "--", "true"], text=True, capture_output=True, timeout=30)
            self.assertEqual(r.returncode, 2, flags)
            self.assertIn("empty", r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_signal_mid_run_restores_the_file_and_deletes_the_saved_original(self):
        tmpdir = os.path.join(self.tmp.name, "tmpdir")
        os.mkdir(tmpdir)
        script = f"if grep -q ALPHA {self.f}; then sleep 5 & wait; fi"
        p = subprocess.Popen([sys.executable, MUTATE, "--timeout", "60", self.f, "alpha", "ALPHA", "--", "sh", "-c", script],
                             text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={**os.environ, "TMPDIR": tmpdir})
        try:
            deadline = time.time() + 10
            while "ALPHA" not in self.content() and time.time() < deadline:
                time.sleep(0.05)
            self.assertIn("ALPHA", self.content())   # the change is in and CMD is hanging
            p.send_signal(signal.SIGTERM)
            p.communicate(timeout=20)
        finally:
            if p.poll() is None:
                p.kill()
        self.assertEqual(p.returncode, 130)
        self.assertEqual(self.content(), "alpha\nbeta\n")
        self.assertEqual(os.listdir(tmpdir), [])

    @NOT_ROOT
    def test_a_signal_while_the_restore_is_failing_exits_3_and_names_the_saved_original(self):
        script = f"if grep -q ALPHA {self.f}; then chmod 444 {self.f}; sleep 5 & wait; fi"
        p = subprocess.Popen([sys.executable, MUTATE, "--timeout", "60", self.f, "alpha", "ALPHA", "--", "sh", "-c", script],
                             text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.time() + 10
            while os.access(self.f, os.W_OK) and time.time() < deadline:   # CMD has made it read-only
                time.sleep(0.05)
            p.send_signal(signal.SIGTERM)
            _, err = p.communicate(timeout=20)
        finally:
            if p.poll() is None:
                p.kill()
            os.chmod(self.f, 0o644)
        self.assertEqual(p.returncode, 3, err)
        self.assertNotIn("Traceback", err)
        self.assertIn("FAILED TO RESTORE", err)
        saved = [w for w in err.split() if w.endswith(".orig")]
        self.assertTrue(saved, err)
        try:
            with open(saved[0]) as fh:
                self.assertEqual(fh.read(), "alpha\nbeta\n")   # the saved copy is the original
        finally:
            os.unlink(saved[0])
        self.assertEqual(self.content(), "ALPHA\nbeta\n")   # and the file is still mutated, as the message says

    def test_output_that_is_not_utf8_is_not_a_crash(self):
        r = self.mut("alpha", "ALPHA", "sh", "-c", f"grep -q ALPHA {self.f} && printf '\\377\\376'; exit 0")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1].split()[0]), (1, "SURVIVED"), r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    @NOT_ROOT
    def test_a_saved_copy_that_cannot_be_deleted_does_not_turn_the_verdict_into_a_crash(self):
        tmpdir = os.path.join(self.tmp.name, "tmpdir")
        os.mkdir(tmpdir)
        # CMD makes TMPDIR read-only while the change is in: the file restores fine, the copy cannot be removed
        r = subprocess.run([sys.executable, MUTATE, self.f, "alpha", "ALPHA", "--", "sh", "-c",
                            f"if grep -q ALPHA {self.f}; then chmod 555 {tmpdir}; exit 1; fi"],
                           text=True, capture_output=True, timeout=30, env={**os.environ, "TMPDIR": tmpdir})
        os.chmod(tmpdir, 0o755)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_failing_command_that_leaves_a_child_behind_keeps_its_exit_status(self):
        # The child holds the output pipe, so CMD has ended and is not yet waited for while mutate reaps orphans.
        for flags in ((), ("--timeout", "20")):
            with self.subTest(flags=flags):
                r = subprocess.run([sys.executable, MUTATE, *flags, self.f, "alpha", "ALPHA", "--", "sh", "-c",
                                    f"if grep -q ALPHA {self.f}; then sleep 1 & exit 1; fi"],
                                   text=True, capture_output=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)     # CAUGHT
                self.assertIn("CAUGHT", r.stdout)

    def test_a_caller_that_imported_mutate_is_not_left_the_reaper_of_orphans(self):
        # In a helper process: the flag belongs to the whole process, so the test runner must not be the one that sets it.
        probe = ("import ctypes, importlib.machinery, importlib.util, sys\n"
                 "loader = importlib.machinery.SourceFileLoader('m', sys.argv[1])\n"
                 "m = importlib.util.module_from_spec(importlib.util.spec_from_loader('m', loader))\n"
                 "loader.exec_module(m)\n"
                 "def flag():\n"
                 "    got = ctypes.c_int(9)\n"
                 "    ctypes.CDLL(None).prctl(37, ctypes.byref(got), 0, 0, 0)\n"
                 "    return got.value\n"
                 "ctypes.CDLL(None).prctl(36, int(sys.argv[2]), 0, 0, 0)\n"
                 "m._run(['true'])\n"
                 "ran = flag()\n"
                 "m._run(['/no/such/program'])\n"
                 "print(ran, flag())\n")
        for before in ("0", "1"):
            with self.subTest(before=before):
                r = subprocess.run([sys.executable, "-B", "-c", probe, MUTATE, before], text=True, capture_output=True, timeout=30)
                self.assertEqual(r.stdout, f"{before} {before}\n", r.stderr)

    def test_a_crash_that_is_not_a_verdict_exits_2_not_1(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("mutate_under_test", MUTATE)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("mutate_under_test", loader))
        loader.exec_module(mod)
        mod.apply_and_run = lambda *a: 1 / 0
        err = io.StringIO()
        old, sys.stderr = sys.stderr, err
        try:
            rc = mod.run([self.f, "alpha", "ALPHA", "--", "true"])
        finally:
            sys.stderr = old
        self.assertEqual(rc, 2)
        self.assertIn("nothing was tested", err.getvalue())

    @NOT_ROOT
    def test_a_file_that_cannot_be_written_is_a_usage_failure_with_nothing_run(self):
        marker = os.path.join(self.tmp.name, "ran")
        os.chmod(self.f, 0o444)
        r = self.mut("alpha", "ALPHA", "touch", marker)
        os.chmod(self.f, 0o644)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(os.path.exists(marker), "CMD ran although the change was never written")
        self.assertEqual(self.content(), "alpha\nbeta\n")


class RestoreAfterAStop(unittest.TestCase):
    """apply_and_run's restore once a stop has put the file back: CMD is played in process, so no signal is sent."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = os.path.join(tmp.name, "code.txt")
        with open(self.f, "wb") as fh:
            fh.write(b"alpha\n")
        loader = importlib.machinery.SourceFileLoader("restore_mutate", MUTATE)
        self.mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(self.mod)
        patch = unittest.mock.patch.object(self.mod.tempfile, "tempdir", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)

    def read(self, path):
        with open(path, "rb") as fh:
            return fh.read()

    def stop_then(self, cleanup, before=lambda: None):
        """What _on_signal does while CMD runs (restore, keeping the copy), then CMD's cleanup, then CMD ends.
        BEFORE is a cleanup that wrote ahead of that first restore."""
        def run(cmd):
            self.mod._commands.append(cmd)
            before()
            try:
                self.mod._restore_now[0](keep=True)
            except self.mod.NoRestore:
                pass      # as _on_signal does
            self.mod._commands.remove(cmd)
            cleanup()
        err = io.StringIO()
        with unittest.mock.patch.object(self.mod, "_run", run), unittest.mock.patch.object(self.mod.sys, "stderr", err):
            kind, out = self.mod.apply_and_run(self.f, "alpha", "ALPHA", False, ["cmd"])
        return kind, out, err.getvalue()

    def rewrite(self, data=b"rewritten\n"):
        with open(self.f, "wb") as fh:
            fh.write(data)

    def at(self, name):
        return os.path.join(os.path.dirname(self.f), name)

    def saved(self):
        return sorted(n for n in os.listdir(os.path.dirname(self.f)) if ".orig" in n)

    def test_a_file_the_cleanup_rewrote_gets_the_original_back_and_the_rewrite_is_saved(self):
        kind, _, err = self.stop_then(self.rewrite)
        self.assertEqual((kind, self.read(self.f)), ("ran", b"alpha\n"))
        orig, copy = self.saved()
        self.assertTrue(copy.startswith(orig + ".") and copy.endswith(".rewritten"), copy)
        self.assertEqual((self.read(self.at(orig)), self.read(self.at(copy))), (b"alpha\n", b"rewritten\n"))
        self.assertEqual(os.stat(self.at(copy)).st_mode & 0o777, 0o600)
        self.assertEqual(err, f"mutate: {self.f} was changed by the stopped command; the original is put back. The changed "
                              f"copy is saved at {self.at(copy)} and the original at {self.at(orig)}\n")

    def test_a_cleanup_write_ahead_of_the_first_restore_is_saved_too(self):
        for name, cleanup, held in (("only then", lambda: None, [b"early\n"]),
                                    ("and again", self.rewrite, [b"early\n", b"rewritten\n"])):
            with self.subTest(name):
                for old in self.saved():
                    os.remove(self.at(old))
                kind, _, err = self.stop_then(cleanup, before=lambda: self.rewrite(b"early\n"))
                self.assertEqual((kind, self.read(self.f)), ("ran", b"alpha\n"))
                orig, *copies = self.saved()
                self.assertEqual(sorted(self.read(self.at(n)) for n in copies), held)
                for n in (orig, *copies):
                    self.assertIn(self.at(n), err)

    def test_a_restore_that_fails_after_a_copy_was_saved_names_that_copy(self):
        patches = []
        def broken(*args, **kwargs):
            patches.append(unittest.mock.patch.object(*args, **kwargs))
            patches[-1].start()
        def stop_patches():
            while patches:
                patches.pop().stop()
        self.addCleanup(stop_patches)
        def linked():
            os.remove(self.f)
            os.symlink(self.at("elsewhere"), self.f)
        def unreadable():
            self.rewrite()
            broken(self.mod, "open", side_effect=PermissionError(13, "Permission denied"), create=True)
        def disk_full():
            self.rewrite()
            broken(self.mod.tempfile, "mkstemp", side_effect=OSError(28, "No space left on device"))
        for cleanup in (linked, unreadable, disk_full):
            with self.subTest(cleanup.__name__):
                for name in os.listdir(os.path.dirname(self.f)):
                    os.remove(self.at(name))
                with open(self.f, "wb") as fh:
                    fh.write(b"alpha\n")
                kind, out, _ = self.stop_then(cleanup, before=lambda: self.rewrite(b"early\n"))
                stop_patches()
                orig, copy = self.saved()
                self.assertEqual(kind, "norestore")
                self.assertIn(f"the original is saved at {self.at(orig)} and the changed copy at {self.at(copy)}", out)

    def test_a_partial_copy_that_cannot_be_removed_still_reports_the_failed_restore(self):
        full = OSError(28, "No space left on device")
        def half_written(fd, mode):
            fh = real(fd, mode)
            fh.write = unittest.mock.Mock(side_effect=full)
            return fh
        real = os.fdopen
        with unittest.mock.patch.object(self.mod.os, "fdopen", half_written), \
                unittest.mock.patch.object(self.mod.os, "unlink", side_effect=OSError(30, "Read-only file system")):
            kind, out, _ = self.stop_then(self.rewrite)
        self.assertEqual(kind, "norestore")
        self.assertIn("that copy could not be saved: No space left on device", out)
        self.assertEqual(self.read(self.f), b"rewritten\n")

    def test_a_rewrite_that_cannot_be_saved_is_not_overwritten(self):
        full = OSError(28, "No space left on device")
        real = os.fdopen
        def half_written(fd, mode):
            fh = real(fd, mode)
            fh.write = unittest.mock.Mock(side_effect=full)
            return fh
        for name, patch in (("not made", lambda: unittest.mock.patch.object(self.mod.tempfile, "mkstemp", side_effect=full)),
                            ("half written", lambda: unittest.mock.patch.object(self.mod.os, "fdopen", half_written))):
            with self.subTest(name):
                for old in self.saved():
                    os.remove(self.at(old))
                self.rewrite(b"alpha\n")
                broken = patch()
                def cleanup():
                    self.rewrite()
                    broken.start()
                try:
                    kind, out, _ = self.stop_then(cleanup)
                finally:
                    broken.stop()
                self.assertEqual((kind, self.read(self.f)), ("norestore", b"rewritten\n"))
                (orig,) = self.saved()     # no part of a copy is left
                self.assertEqual(out, f"mutate: FAILED TO RESTORE {self.f} (it was changed by the stopped command, and that "
                                      f"copy could not be saved: No space left on device); the original is saved at {self.at(orig)}")
                self.assertEqual(self.read(self.at(orig)), b"alpha\n")

    @NOT_ROOT
    def test_a_file_the_cleanup_made_unreadable_is_not_overwritten(self):
        self.addCleanup(os.chmod, self.f, 0o600)
        def cleanup():
            self.rewrite()
            os.chmod(self.f, 0o200)
        kind, out, _ = self.stop_then(cleanup)
        os.chmod(self.f, 0o600)
        self.assertEqual((kind, self.read(self.f)), ("norestore", b"rewritten\n"))
        self.assertIn("could not be read (Permission denied)", out)

    @NOT_ROOT
    def test_a_failed_write_back_names_the_saved_rewrite(self):
        self.addCleanup(os.chmod, self.f, 0o600)
        def cleanup():
            self.rewrite()
            os.chmod(self.f, 0o400)
        kind, out, _ = self.stop_then(cleanup)
        orig, copy = self.saved()
        self.assertEqual(kind, "norestore")
        self.assertIn(f"the original is saved at {self.at(orig)} and the changed copy at {self.at(copy)}", out)

    def test_a_file_the_cleanup_left_mutated_deleted_or_empty_leaves_no_copy(self):
        def write(data):
            with open(self.f, "wb") as fh:
                fh.write(data)
        for name, cleanup in (("untouched", lambda: None), ("mutated again", lambda: write(b"ALPHA\n")),
                              ("emptied", lambda: write(b"")), ("deleted", lambda: os.remove(self.f))):
            with self.subTest(name):
                kind, _, err = self.stop_then(cleanup)
                self.assertEqual((kind, self.read(self.f), self.saved(), err), ("ran", b"alpha\n", [], ""))


class MutateBatch(unittest.TestCase):
    """--batch FILE -- CMD: one baseline run, then one verdict line per mutation and a summary."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = os.path.join(self.tmp.name, "code.txt")
        self.log = os.path.join(self.tmp.name, "runs.log")
        with open(self.f, "w") as fh:
            fh.write("alpha\nbeta\n")

    def tearDown(self):
        self.tmp.cleanup()

    def batch(self, entries, script, raw=None, flags=()):
        spec = os.path.join(self.tmp.name, "batch.json")
        with open(spec, "w") as fh:
            fh.write(raw if raw is not None else json.dumps(entries))
        cmd = ["sh", "-c", f"echo run >> {self.log}; {script}"]
        return subprocess.run([sys.executable, MUTATE, *flags, "--batch", spec, "--", *cmd], text=True, capture_output=True, timeout=30)

    def runs(self):
        if not os.path.exists(self.log):
            return 0
        with open(self.log) as fh:
            return len(fh.read().split())

    def content(self):
        with open(self.f) as fh:
            return fh.read()

    def entry(self, old, new, **kw):
        return {"file": self.f, "old": old, "new": new, **kw}

    def test_every_mutation_caught_exits_0_with_a_line_each_and_a_summary(self):
        r = self.batch([self.entry("alpha", "ALPHA"), self.entry("beta", "BETA")], f"grep -q alpha {self.f} && grep -q beta {self.f}")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[1] for l in lines[:2]], ["CAUGHT", "CAUGHT"])
        self.assertIn("2 caught, 0 survived, 0 not run", lines[-1])
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_survivor_exits_1_and_is_named_on_its_line(self):
        r = self.batch([self.entry("alpha", "ALPHA"), self.entry("beta", "BETA")], f"grep -q alpha {self.f}")
        self.assertEqual(r.returncode, 1)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[1] for l in lines[:2]], ["CAUGHT", "SURVIVED"])
        self.assertIn("beta", lines[1])
        self.assertIn("1 caught, 1 survived, 0 not run", lines[-1])
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_the_baseline_runs_once_for_the_whole_batch(self):
        self.batch([self.entry("alpha", "ALPHA"), self.entry("beta", "BETA")], "true")
        self.assertEqual(self.runs(), 3)   # one baseline + one per mutation

    def test_a_baseline_killed_by_the_timeout_refuses_the_batch_with_its_own_status_and_exit(self):
        r = self.batch([self.entry("alpha", "ALPHA")], "sleep 60", flags=("--timeout", "1"))
        self.assertEqual(r.returncode, 9, r.stdout + r.stderr)
        self.assertIn("mutate: baseline timed out (infra, nothing tested): CMD was killed after 1s without the change; "
                      "raise --timeout or check the box, then rerun", r.stderr)
        self.assertNotIn("baseline red", r.stdout + r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_baseline_timeout_names_the_entry_command_that_hung(self):
        entries = [self.entry("alpha", "ALPHA", cmd="true"), self.entry("beta", "BETA", cmd="sleep 61")]
        r = self.batch(entries, "true", flags=("--timeout", "1"))
        self.assertEqual(r.returncode, 9, r.stdout + r.stderr)
        self.assertIn("CMD [sleep 61] was killed after 1s", r.stderr)

    def test_a_baseline_that_exits_124_by_itself_is_red_not_a_timeout(self):
        r = self.batch([self.entry("alpha", "ALPHA")], "exit 124", flags=("--timeout", "20"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("baseline red (exit 124)", r.stderr)

    def test_a_baseline_that_fails_on_its_own_inside_the_timeout_is_still_red(self):
        r = self.batch([self.entry("alpha", "ALPHA")], "exit 1", flags=("--timeout", "20"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("baseline red", r.stderr)
        self.assertNotIn("timed out", r.stderr)

    def test_a_red_baseline_refuses_the_batch_and_mutates_nothing(self):
        r = self.batch([self.entry("alpha", "ALPHA"), self.entry("beta", "BETA")], "exit 1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("baseline red", r.stdout + r.stderr)
        self.assertNotIn("CAUGHT", r.stdout + r.stderr)
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_command_that_cannot_run_refuses_the_batch(self):
        r = self.batch([self.entry("alpha", "ALPHA")], "exit 127")
        self.assertEqual(r.returncode, 2)
        self.assertIn("could not run", r.stdout + r.stderr)
        self.assertNotIn("CAUGHT", r.stdout + r.stderr)
        self.assertEqual(self.runs(), 1)

    def test_a_mutation_whose_text_is_missing_is_not_run_and_the_rest_still_are(self):
        r = self.batch([self.entry("gamma", "x"), self.entry("alpha", "ALPHA")], f"grep -q alpha {self.f}")
        self.assertEqual(r.returncode, 2)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[1] for l in lines[:2]], ["NOT-RUN", "CAUGHT"])
        self.assertIn("1 caught, 0 survived, 1 not run", lines[-1])
        self.assertEqual(self.runs(), 3)   # baseline + the one mutation that could apply + the catch's unchanged rerun
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_mutated_run_that_cannot_run_is_not_a_catch(self):
        # Baseline is green (exit 0); only the changed file makes CMD "not found".
        r = self.batch([self.entry("alpha", "ALPHA")], f"grep -q ALPHA {self.f} && exit 127; exit 0")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout.splitlines()[0].split()[1], "NOT-RUN")
        self.assertIn("0 caught, 0 survived, 1 not run", r.stdout)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_all_replaces_every_occurrence_for_that_mutation_only(self):
        with open(self.f, "w") as fh:
            fh.write("a a\n")
        r = self.batch([self.entry("a", "b", all=True)], f"grep -q 'a a' {self.f}")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.batch([self.entry("a", "b")], "true")   # ambiguous without all
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.content(), "a a\n")

    def test_a_malformed_batch_file_runs_nothing(self):
        for raw in ("not json", "{}", "[1]", json.dumps([{"file": self.f, "old": "alpha"}]), "[]",
                    json.dumps([self.entry("alpha", "ALPHA", all="yes")])):
            r = self.batch(None, "true", raw=raw)
            self.assertEqual(r.returncode, 2, raw)
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_text_that_cannot_be_encoded_is_not_run_and_the_rest_still_are(self):
        raw = json.dumps([self.entry("\ud800", "x"), self.entry("alpha", "ALPHA")])   # a lone surrogate
        r = self.batch(None, f"grep -q alpha {self.f}", raw=raw)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual([l.split()[1] for l in r.stdout.splitlines()[:2]], ["NOT-RUN", "CAUGHT"])
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_file_that_cannot_be_read_is_not_run_and_the_rest_still_are(self):
        raw = json.dumps([{"file": os.path.join(self.tmp.name, "nofile"), "old": "a", "new": "b"},
                          {"file": self.tmp.name, "old": "a", "new": "b"}, self.entry("alpha", "ALPHA")])
        r = self.batch(None, f"grep -q alpha {self.f}", raw=raw)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual([l.split()[1] for l in r.stdout.splitlines()[:3]], ["NOT-RUN", "NOT-RUN", "CAUGHT"])

    def test_a_file_name_with_a_nul_is_not_run_and_the_rest_still_are(self):
        # open() raises ValueError, not OSError, for an embedded NUL; it must not abort the batch.
        raw = json.dumps([{"file": "f\u0000x", "old": "a", "new": "b"}, self.entry("alpha", "ALPHA")])
        r = self.batch(None, f"grep -q alpha {self.f}", raw=raw)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn("crashed", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual([l.split()[1] for l in r.stdout.splitlines()[:2]], ["NOT-RUN", "CAUGHT"])
        self.assertIn("1 caught, 0 survived, 1 not run", r.stdout.splitlines()[-1])
        self.assertEqual(self.content(), "alpha\nbeta\n")

    @NOT_ROOT
    def test_a_restore_that_fails_stops_the_batch_with_exit_3(self):
        raw = json.dumps([self.entry("alpha", "ALPHA"), self.entry("beta", "BETA")])
        r = self.batch(None, f"if grep -q ALPHA {self.f}; then chmod 444 {self.f}; fi", raw=raw)
        os.chmod(self.f, 0o644)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("FAILED TO RESTORE", r.stderr)
        self.assertEqual(self.runs(), 2)   # the baseline and the first mutation; the second never ran
        for w in r.stderr.split():
            if w.endswith(".orig"):
                os.unlink(w)


class MutateBatchPerEntry(unittest.TestCase):
    """Batch entries may bring their own "cmd", "id" and "label"; --check counts OLD without running anything."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = os.path.join(self.tmp.name, "code.txt")
        self.log = os.path.join(self.tmp.name, "runs.log")
        self.spec = os.path.join(self.tmp.name, "batch.json")
        with open(self.f, "w") as fh:
            fh.write("alpha\nbeta\n")

    def tearDown(self):
        self.tmp.cleanup()

    def logged(self, tag, script):
        """A shell command that logs TAG each time it runs, then runs SCRIPT."""
        return f"echo {tag} >> {self.log}; {script}"

    def runs(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return fh.read().split()

    def content(self):
        with open(self.f) as fh:
            return fh.read()

    def run_mutate(self, entries, *args):
        with open(self.spec, "w") as fh:
            json.dump(entries, fh)
        return subprocess.run([sys.executable, MUTATE, *args], text=True, capture_output=True, timeout=30)

    def entry(self, old, new, **kw):
        return {"file": self.f, "old": old, "new": new, **kw}

    def test_an_entry_cmd_overrides_the_batch_cmd_for_that_entry_only(self):
        # The batch CMD checks nothing (true): alone it would let both survive. Entry 1's own cmd catches its change.
        entries = [self.entry("alpha", "ALPHA", cmd=self.logged("own", f"grep -q alpha {self.f}")),
                   self.entry("beta", "BETA")]
        r = self.run_mutate(entries, "--batch", self.spec, "--", "sh", "-c", self.logged("batch", "true"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[1] for l in lines[:2]], ["CAUGHT", "SURVIVED"])
        self.assertEqual(sorted(self.runs()), ["batch", "batch", "own", "own", "own"])   # each: one baseline + its one mutation; the catch is rerun unchanged
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_the_batch_cmd_is_optional_when_every_entry_has_one(self):
        entries = [self.entry("alpha", "ALPHA", cmd=f"grep -q alpha {self.f}"),
                   self.entry("beta", "BETA", cmd=f"grep -q beta {self.f}")]
        r = self.run_mutate(entries, "--batch", self.spec)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("2 caught, 0 survived, 0 not run", r.stdout)

    def test_an_entry_with_no_cmd_and_no_batch_cmd_is_a_usage_error_and_nothing_runs(self):
        entries = [self.entry("alpha", "ALPHA", cmd=self.logged("own", "true")), self.entry("beta", "BETA")]
        for args in (("--batch", self.spec), ("--batch", self.spec, "--")):
            r = self.run_mutate(entries, *args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("entry 2", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_an_entry_timeout_overrides_the_batch_timeout_for_that_entry_only(self):
        # a slow entry cmd needs its own limit. Both mutations make their cmd sleep 4 s and then pass: entry 1's own
        # 1 s limit kills it (CAUGHT), entry 2 has no limit of its own and the batch's 30 s lets it finish (SURVIVED).
        slow = lambda word: f"if grep -q {word.upper()} {self.f}; then sleep 4; fi; true"
        entries = [self.entry("alpha", "ALPHA", cmd=slow("alpha"), timeout=1), self.entry("beta", "BETA", cmd=slow("beta"))]
        r = self.run_mutate(entries, "--timeout", "30", "--batch", self.spec)
        lines = [l for l in r.stdout.splitlines() if l[:1].isdigit() and "/" in l.split()[0]]
        self.assertEqual([l.split()[1] for l in lines], ["CAUGHT", "SURVIVED"], r.stdout + r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_an_entry_timeout_needs_no_batch_timeout(self):
        entries = [self.entry("alpha", "ALPHA", cmd=f"if grep -q ALPHA {self.f}; then sleep 4; fi; true", timeout=1)]
        r = self.run_mutate(entries, "--batch", self.spec)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 caught, 0 survived, 0 not run", r.stdout)

    def test_a_bad_entry_timeout_is_a_malformed_batch(self):
        for bad in (0, -1, "5", True, None):
            r = self.run_mutate([self.entry("alpha", "ALPHA", cmd="true", timeout=bad)], "--batch", self.spec)
            self.assertEqual(r.returncode, 2, bad)
            self.assertIn("entry 1: timeout", r.stderr, bad)
            self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_a_bad_cmd_id_or_label_is_a_malformed_batch(self):
        for bad in ({"cmd": ""}, {"cmd": ["true"]}, {"label": 3}, {"id": True}, {"id": [1]}):
            r = self.run_mutate([self.entry("alpha", "ALPHA", **bad)], "--batch", self.spec, "--", "true")
            self.assertEqual(r.returncode, 2, bad)
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_each_distinct_command_gets_one_baseline(self):
        a, b = self.logged("a", "true"), self.logged("b", "true")
        entries = [self.entry("alpha", "ALPHA", cmd=a), self.entry("beta", "BETA", cmd=b),
                   self.entry("alpha", "ALPHA2", cmd=a)]
        r = self.run_mutate(entries, "--batch", self.spec)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(sorted(self.runs()), ["a", "a", "a", "b", "b"])   # a: 1 baseline + 2 runs; b: 1 + 1

    def test_a_red_baseline_for_any_command_refuses_the_batch(self):
        entries = [self.entry("alpha", "ALPHA", cmd=self.logged("green", "true")),
                   self.entry("beta", "BETA", cmd=self.logged("red", "exit 1"))]
        r = self.run_mutate(entries, "--batch", self.spec)
        self.assertEqual(r.returncode, 2)
        self.assertIn("baseline red", r.stderr)
        self.assertIn("red", r.stderr.split("baseline red", 1)[1])   # the failing command is named
        self.assertNotIn("CAUGHT", r.stdout)
        self.assertEqual(sorted(self.runs()), ["green", "red"])   # baselines only, no mutation ran
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_the_verdict_line_shows_id_and_label(self):
        entries = [self.entry("alpha", "ALPHA", id="M7", label="drop-alpha"), self.entry("beta", "BETA", id=8),
                   self.entry("alpha", "A2")]
        r = self.run_mutate(entries, "--batch", self.spec, "--", "grep", "-q", "alpha", self.f)
        lines = r.stdout.splitlines()
        self.assertIn("[M7 drop-alpha]", lines[0])
        self.assertIn("[8]", lines[1])
        self.assertNotIn("[", lines[2])
        self.assertEqual([l.split()[1] for l in lines[:3]], ["CAUGHT", "SURVIVED", "CAUGHT"])

    def test_an_entry_cmd_runs_in_the_current_directory_like_the_batch_cmd(self):
        entries = [self.entry("alpha", "ALPHA", cmd="grep -q alpha code.txt")]
        with open(self.spec, "w") as fh:
            json.dump(entries, fh)
        r = subprocess.run([sys.executable, MUTATE, "--batch", self.spec], text=True, capture_output=True, timeout=30,
                           cwd=self.tmp.name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_an_old_batch_file_prints_exactly_what_it_did_before(self):
        entries = [self.entry("alpha", "ALPHA"), self.entry("beta", "BETA")]
        r = self.run_mutate(entries, "--batch", self.spec, "--", "grep", "-q", "alpha", self.f)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.splitlines(), [
            f"1/2 CAUGHT {self.f}: 'alpha' -> 'ALPHA' (exit 1)",
            f"2/2 SURVIVED {self.f}: 'beta' -> 'BETA'",
            "1 caught, 1 survived, 0 not run"])
        r = self.run_mutate(entries, "--batch", self.spec, "--", "false")
        self.assertEqual(r.stderr.strip().splitlines()[-1],
                         "mutate: baseline red (exit 1): CMD fails without the change, so nothing was caught; fix it and rerun")

    def test_check_passes_when_every_old_occurs_exactly_once_and_runs_nothing(self):
        marker = os.path.join(self.tmp.name, "ran")
        entries = [self.entry("alpha", "ALPHA", id="m1", cmd=f"touch {marker}"), self.entry("beta", "BETA")]
        r = self.run_mutate(entries, "--check", self.spec)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([l.split()[1] for l in r.stdout.splitlines()[:2]], ["OK", "OK"])
        self.assertIn("[m1]", r.stdout)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(self.content(), "alpha\nbeta\n")

    def test_check_names_entries_whose_old_is_missing_or_ambiguous(self):
        with open(self.f, "w") as fh:
            fh.write("alpha\nbeta\nbeta\n")
        entries = [self.entry("alpha", "x"), self.entry("gamma", "x", id="g"), self.entry("beta", "x", id="b")]
        r = self.run_mutate(entries, "--check", self.spec)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[1] for l in lines[:3]], ["OK", "BAD", "BAD"])
        self.assertIn("[g]", lines[1]); self.assertIn("0 times", lines[1])
        self.assertIn("[b]", lines[2]); self.assertIn("2 times", lines[2])
        self.assertIn("1 ok, 2 bad", lines[-1])

    def test_check_accepts_several_occurrences_with_all_and_flags_an_unreadable_file(self):
        with open(self.f, "w") as fh:
            fh.write("a a\n")
        r = self.run_mutate([self.entry("a", "b", all=True)], "--check", self.spec)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_mutate([{"file": os.path.join(self.tmp.name, "nofile"), "old": "a", "new": "b"}], "--check", self.spec)
        self.assertEqual(r.returncode, 2)
        self.assertIn("BAD", r.stdout)
        self.assertNotIn("Traceback", r.stderr)

    def test_check_marks_a_python_mutation_that_does_not_parse_bad_and_runs_no_command(self):
        py = os.path.join(self.tmp.name, "mod.py")
        with open(py, "w") as fh:
            fh.write("x = 1\ny = 2\nz = [3]\n")
        marker = os.path.join(self.tmp.name, "ran")
        entries = [{"file": py, "old": "x = 1", "new": "x = (", "id": "broken", "cmd": f"touch {marker}"},
                   {"file": py, "old": "y = 2", "new": "y = 3", "id": "fine"},
                   {"file": py, "old": "[3]", "new": "[3", "id": "bracket"},
                   # not a Python file: the same broken text is not judged
                   self.entry("alpha", "alpha (")]
        r = self.run_mutate(entries, "--check", self.spec)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[1] for l in lines[:4]], ["BAD", "OK", "BAD", "OK"], r.stdout)
        self.assertIn("[broken]", lines[0]); self.assertIn("does not parse", lines[0])
        self.assertNotIn("parse: )", lines[0])      # the compiler's own words follow the colon
        self.assertIn("[bracket]", lines[2]); self.assertIn("does not parse", lines[2])
        self.assertIn("2 ok, 2 bad", lines[-1])
        self.assertFalse(os.path.exists(marker))
        with open(py) as fh:
            self.assertEqual(fh.read(), "x = 1\ny = 2\nz = [3]\n")  # nothing was changed

    def test_check_judges_a_python_mutation_with_all_on_every_occurrence(self):
        # replacing only the first "(" (inside a string) parses; replacing both leaves "g = 1)"
        py = os.path.join(self.tmp.name, "mod.py")
        with open(py, "w") as fh:
            fh.write('f = "("\ng = (1)\n')
        r = self.run_mutate([{"file": py, "old": "(", "new": "", "all": True, "id": "both"}], "--check", self.spec)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("BAD", r.stdout); self.assertIn("does not parse", r.stdout)

    def test_check_marks_a_python_mutation_that_leaves_the_program_the_same_bad(self):
        py = os.path.join(self.tmp.name, "mod.py")
        src = 'def f(a, b):\n    """Add."""\n    return a + b  # sum\n\nx = [1, 2]\n'
        with open(py, "w") as fh:
            fh.write(src)
        entries = [{"file": py, "old": "# sum", "new": "# total", "id": "comment"},
                   {"file": py, "old": "a + b", "new": "a  +  b", "id": "spacing"},
                   {"file": py, "old": "a + b", "new": "(a + b)", "id": "brackets"},
                   {"file": py, "old": "[1, 2]", "new": "[1,\n     2]", "id": "linebreak"},
                   {"file": py, "old": "a + b", "new": "a - b", "id": "real"},
                   {"file": py, "old": '"""Add."""', "new": '"""Sum."""', "id": "docstring"}]
        r = self.run_mutate(entries, "--check", self.spec)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[1] for l in lines[:6]], ["BAD", "BAD", "BAD", "BAD", "OK", "OK"], r.stdout)
        for line in lines[:4]:
            self.assertIn("leaves the program the same", line)
            self.assertNotIn("does not parse", line)
        self.assertIn("2 ok, 4 bad", lines[-1])
        with open(py) as fh:
            self.assertEqual(fh.read(), src)

    def test_check_judges_sameness_on_the_occurrence_line_picks_and_on_every_occurrence_with_all(self):
        py = os.path.join(self.tmp.name, "mod.py")
        with open(py, "w") as fh:
            fh.write("x = 1  # a\ny = '# a'\n")
        entries = [{"file": py, "old": "# a", "new": "# b", "line": 1, "id": "comment-line"},
                   {"file": py, "old": "# a", "new": "# b", "line": 2, "id": "string-line"},
                   {"file": py, "old": "# a", "new": "# b", "all": True, "id": "both"}]
        r = self.run_mutate(entries, "--check", self.spec)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[1] for l in lines[:3]], ["BAD", "OK", "OK"], r.stdout)

    def test_check_judges_a_python_script_named_by_its_first_line(self):
        script = os.path.join(self.tmp.name, "tool")
        with open(script, "w") as fh:
            fh.write("#!/usr/bin/env python3\nx = 1  # one\ny = 2\n")
        entries = [{"file": script, "old": "# one", "new": "# uno", "id": "same"},
                   {"file": script, "old": "y = 2", "new": "y = (", "id": "broken"},
                   {"file": script, "old": "y = 2", "new": "y = 3", "id": "real"}]
        r = self.run_mutate(entries, "--check", self.spec)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[1] for l in lines[:3]], ["BAD", "BAD", "OK"], r.stdout)
        self.assertIn("leaves the program the same", lines[0])
        self.assertIn("does not parse", lines[1])

    def test_check_gives_no_sameness_verdict_when_the_original_does_not_parse(self):
        py = os.path.join(self.tmp.name, "old.py")
        with open(py, "w") as fh:
            fh.write('print "hi"  # py2\n')
        r = self.run_mutate([{"file": py, "old": "# py2", "new": "# two", "id": "c"}], "--check", self.spec)
        self.assertIn("BAD", r.stdout)
        self.assertIn("does not parse", r.stdout)
        self.assertNotIn("leaves the program the same", r.stdout)
        # a change that makes it parse is judged OK: nothing to compare it with
        r = self.run_mutate([{"file": py, "old": 'print "hi"', "new": 'print("hi")', "id": "fix"}], "--check", self.spec)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)
        self.assertNotIn("Traceback", r.stderr)

    def test_check_takes_no_command(self):
        r = self.run_mutate([self.entry("alpha", "ALPHA")], "--check", self.spec, "--", "true")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)


class MutateFlagOrder(unittest.TestCase):
    """--timeout and --batch work in either order, and a wrong argument count is one error line, not the manual.

    The work skill once showed `--batch FILE --timeout SECS`, which printed the whole help and exited 2; a grep
    over that help then matched its example line "1 caught, 1 survived" as if it were a result.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = os.path.join(self.tmp.name, "code.txt")
        self.spec = os.path.join(self.tmp.name, "batch.json")
        with open(self.f, "w") as fh:
            fh.write("alpha\nbeta\n")
        with open(self.spec, "w") as fh:
            json.dump([{"file": self.f, "old": "alpha", "new": "ALPHA"}], fh)

    def tearDown(self):
        self.tmp.cleanup()

    def run_mutate(self, *args):
        return subprocess.run([sys.executable, MUTATE, *args], text=True, capture_output=True, timeout=30)

    def test_batch_then_timeout_runs_the_batch(self):
        r = self.run_mutate("--batch", self.spec, "--timeout", "20", "--", "grep", "-q", "alpha", self.f)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 caught, 0 survived, 0 not run", r.stdout)

    def test_timeout_then_batch_still_runs_the_batch(self):
        r = self.run_mutate("--timeout", "20", "--batch", self.spec, "--", "grep", "-q", "alpha", self.f)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 caught, 0 survived, 0 not run", r.stdout)

    def test_the_timeout_is_applied_when_it_comes_after_the_batch(self):
        r = self.run_mutate("--batch", self.spec, "--timeout", "1", "--", "sleep", "60")
        self.assertEqual(r.returncode, 9)          # the unchanged baseline hangs: a baseline timeout, not a red one
        self.assertIn("baseline timed out", r.stdout + r.stderr)
        with open(self.f) as fh:
            self.assertEqual(fh.read(), "alpha\nbeta\n")

    def test_single_mutation_takes_the_timeout_after_the_all_flag(self):
        r = self.run_mutate("-a", "--timeout", "20", self.f, "alpha", "ALPHA", "--", "grep", "-q", "alpha", self.f)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_wrong_argument_count_is_one_line_naming_the_count(self):
        r = self.run_mutate(self.f, "alpha", "--", "true")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertIn("FILE OLD NEW", r.stderr)
        self.assertIn("2", r.stderr)
        self.assertNotIn("CAUGHT", r.stderr + r.stdout)

    def test_a_batch_with_stray_arguments_is_one_line(self):
        r = self.run_mutate("--batch", self.spec, self.f, "--", "true")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertIn("--batch", r.stderr)

    def test_a_flag_missing_its_value_is_one_line(self):
        r = self.run_mutate("--batch", "--", "true")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)

    def test_no_command_still_prints_the_manual(self):
        r = self.run_mutate()
        self.assertEqual(r.returncode, 2)
        self.assertIn("CAUGHT", r.stderr)


def _suite(status, message="", assertions=()):
    """One entry of testResults[] as jest --json and vitest --reporter=json both write it."""
    return {"name": "/repo/tests/new.test.js", "status": status, "message": message,
            "assertionResults": [{"title": "t", "fullName": "t", "status": "failed", "failureMessages": [m]} for m in assertions]}


def _report(*suites):
    # jest writes numFailedTestSuites first, vitest numTotalTestSuites: the keys that open the report differ.
    return json.dumps({"numFailedTestSuites": len(suites), "numTotalTestSuites": len(suites), "success": False,
                       "testResults": list(suites)})


# Output shapes captured from jest 29 and vitest 4.1 (--json / --reporter=json), trimmed to the fields that matter.
# jest: a suite that does not load has an empty assertionResults and one message. vitest: the same, with its own wording.
JEST_ASSERT = _report(_suite("failed", "  \u25cf adds\n\n    expect(received).toBe(expected)", [
    "Error: expect(received).toBe(expected) // Object.is equality\n\nExpected: 3\nReceived: 2\n    at Object.toBe (new.test.js:1:31)"]))
JEST_LOAD = _report(_suite("failed", "  \u25cf Test suite failed to run\n\n    Cannot find module './nope' from 'new.test.js'\n"))
JEST_SYNTAX = _report(_suite("failed", "  \u25cf Test suite failed to run\n\n    Jest encountered an unexpected token\n\n"
                             "    Details:\n\n    SyntaxError: /repo/src/sum.js: Unexpected token (1:21)\n"))
JEST_TIMEOUT = _report(_suite("failed", "  \u25cf slow\n\n    thrown: \"Exceeded timeout of 200 ms for a test.\"", [
    "Error: thrown: \"Exceeded timeout of 200 ms for a test.\nAdd a timeout value to this test to increase the timeout.\"\n    at Object.<anonymous> (new.test.js:1:1)"]))
JEST_TYPEERROR = _report(_suite("failed", "  \u25cf adds\n\n    TypeError: Cannot read properties of undefined (reading 'x')", [
    "TypeError: Cannot read properties of undefined (reading 'x')\n    at Object.x (new.test.js:1:40)"]))
VITEST_ASSERT = _report(_suite("failed", "", ["AssertionError: expected 2 to be 3 // Object.is equality\n    at new.test.mjs:2:20"]))
VITEST_LOAD = _report(_suite("failed", "Cannot find module './nope.mjs' imported from /repo/tests/new.test.mjs"))
VITEST_SYNTAX = _report(_suite("failed", "Parse failure: Parse failed with 1 error:\nUnexpected token\n1: export const sum=(a,b)=>a+;\nAt file: /synbad.mjs:1:26"))
VITEST_TIMEOUT = _report(_suite("failed", "", ["Error: Test timed out in 200ms.\nIf this is a long-running test, pass a timeout value as the last argument."]))
VITEST_REFERENCE = _report(_suite("failed", "", ["ReferenceError: nothere is not defined\n    at new.test.mjs:2:16"]))
# jest 29 under FORCE_COLOR=1 (a CI log, a terminal that sets it): the message carries colour codes, which json.dumps writes
# as the six characters \u001b[2m inside the report, so only a parsed string holds a real escape byte. Shape captured from a real run.
JEST_ASSERT_COLOUR = _report(_suite("failed", "  \u25cf adds\n\n    \x1b[2mexpect(\x1b[22m\x1b[31mreceived\x1b[39m\x1b[2m).\x1b[22mtoBe\x1b[2m(\x1b[22m\x1b[32mexpected\x1b[39m\x1b[2m)", [
    "Error: \x1b[2mexpect(\x1b[22m\x1b[31mreceived\x1b[39m\x1b[2m).\x1b[22mtoBe\x1b[2m(\x1b[22m\x1b[32mexpected\x1b[39m\x1b[2m) // Object.is equality\x1b[22m\n\nExpected: \x1b[32m3\x1b[39m\nReceived: \x1b[31m2\x1b[39m\n    at Object.toBe (new.test.js:1:32)"]))
JEST_LOAD_COLOUR = _report(_suite("failed", "  \x1b[1m\x1b[31m\u25cf Test suite failed to run\x1b[39m\x1b[22m\n\n    Cannot find module './nope' from 'new.test.js'\n"))
VITEST_BARE_ERROR = _report(_suite("failed", "", ["Error: STACK_TRACE_ERROR\n    at task (chunk-artifact.js:1784:27)"]))   # vitest 4.1 names no cause for a test timeout


class AssertionOnly(unittest.TestCase):
    """--assertion-only: CMD prints a jest or vitest JSON report; CAUGHT only when the test failed on an assertion."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = os.path.join(self.tmp.name, "code.txt")
        with open(self.f, "w") as fh:
            fh.write("alpha\nbeta\n")
        self.report = os.path.join(self.tmp.name, "report.json")

    def tearDown(self):
        self.tmp.cleanup()

    def run_with(self, report, *flags, code=1):
        """CMD is green on the unchanged file; with ALPHA in it, CMD prints REPORT and exits CODE."""
        with open(self.report, "w") as fh:
            fh.write(report)
        script = f"if grep -q ALPHA {self.f}; then echo 'RUN banner'; cat {self.report}; echo; exit {code}; fi"
        r = subprocess.run([sys.executable, MUTATE, *flags, self.f, "alpha", "ALPHA", "--", "sh", "-c", script],
                           text=True, capture_output=True, timeout=30)
        with open(self.f) as fh:
            self.assertEqual(fh.read(), "alpha\nbeta\n")   # restored, whatever the verdict
        return r, (r.stdout.splitlines() or [""])[-1].split()[:1]

    def check(self, report, verdict, code):
        r, got = self.run_with(report, "--assertion-only")
        self.assertEqual((r.returncode, got), (code, [verdict]), r.stdout + r.stderr)

    def test_a_failed_assertion_is_caught_for_jest_and_vitest(self):
        for report in (JEST_ASSERT, VITEST_ASSERT):
            self.check(report, "CAUGHT", 0)

    def test_a_syntax_error_is_its_own_verdict_for_jest_and_vitest(self):
        for report in (JEST_SYNTAX, VITEST_SYNTAX):
            self.check(report, "SYNTAX-ERROR", 4)

    def test_a_load_error_is_its_own_verdict_for_jest_and_vitest(self):
        for report in (JEST_LOAD, VITEST_LOAD):
            self.check(report, "LOAD-ERROR", 5)

    def test_a_test_timeout_is_its_own_verdict_for_jest_and_vitest(self):
        for report in (JEST_TIMEOUT, VITEST_TIMEOUT):
            self.check(report, "TIMEOUT", 6)

    def test_a_killed_command_is_a_timeout_not_a_catch(self):
        script = f"if grep -q ALPHA {self.f}; then sleep 60 & wait; fi"
        r = subprocess.run([sys.executable, MUTATE, "--assertion-only", "--timeout", "2", self.f, "alpha", "ALPHA", "--", "sh", "-c", script],
                           text=True, capture_output=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1].split()[0]), (6, "TIMEOUT"), r.stdout + r.stderr)

    def test_a_runtime_error_in_the_test_is_not_an_assertion(self):
        for report in (JEST_TYPEERROR, VITEST_REFERENCE):
            self.check(report, "RUNTIME-ERROR", 7)

    def test_when_one_report_holds_several_causes_the_order_is_syntax_load_timeout_runtime(self):
        by = {"SYNTAX-ERROR": JEST_SYNTAX, "LOAD-ERROR": JEST_LOAD, "TIMEOUT": JEST_TIMEOUT, "RUNTIME-ERROR": JEST_TYPEERROR}
        order = ["SYNTAX-ERROR", "LOAD-ERROR", "TIMEOUT", "RUNTIME-ERROR"]
        code = {"SYNTAX-ERROR": 4, "LOAD-ERROR": 5, "TIMEOUT": 6, "RUNTIME-ERROR": 7}
        for i, win in enumerate(order):
            for lose in order[i + 1:]:
                for first, second in ((win, lose), (lose, win)):   # the report's own order must not matter
                    mixed = _report(json.loads(by[first])["testResults"][0], json.loads(by[second])["testResults"][0])
                    with self.subTest(win=win, lose=lose, first=first):
                        self.check(mixed, win, code[win])
        everything = _report(*[json.loads(by[v])["testResults"][0] for v in reversed(order)])
        self.check(everything, "SYNTAX-ERROR", 4)

    def test_a_failure_nobody_can_name_is_unclassified_not_caught(self):
        for out in (VITEST_BARE_ERROR, "no json here\nFAIL tests/new.test.js", "{not json", _report(_suite("passed"))):
            self.check(out, "UNCLASSIFIED", 8)

    def test_a_colourised_report_is_read_like_a_plain_one(self):
        self.assertIn("\\u001b[2m", JEST_ASSERT_COLOUR)   # the report really holds the six-character escape, as jest writes it
        self.check(JEST_ASSERT_COLOUR, "CAUGHT", 0)
        self.check(JEST_LOAD_COLOUR, "LOAD-ERROR", 5)

    def test_one_real_assertion_failure_among_errors_is_still_caught(self):
        both = _report(json.loads(JEST_LOAD)["testResults"][0], json.loads(JEST_ASSERT)["testResults"][0])
        self.check(both, "CAUGHT", 0)

    def test_a_report_that_opens_with_either_frameworks_first_key_is_read(self):
        vitest_order = JEST_LOAD.replace('{"numFailedTestSuites": 1, "numTotalTestSuites": 1,', '{"numTotalTestSuites": 1, "numFailedTestSuites": 1,')
        self.assertNotEqual(vitest_order, JEST_LOAD)
        for report in (JEST_LOAD, vitest_order):
            self.check(report, "LOAD-ERROR", 5)

    def test_the_report_is_found_among_other_output(self):
        r, got = self.run_with("progress line\n" + JEST_LOAD + "\ntrailing text", "--assertion-only")
        self.assertEqual((r.returncode, got), (5, ["LOAD-ERROR"]))

    def test_a_passing_command_is_still_survived_and_a_red_baseline_still_exit_2(self):
        r = subprocess.run([sys.executable, MUTATE, "--assertion-only", self.f, "alpha", "ALPHA", "--", "true"], text=True, capture_output=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1].split()[0]), (1, "SURVIVED"))
        r = subprocess.run([sys.executable, MUTATE, "--assertion-only", self.f, "alpha", "ALPHA", "--", "false"], text=True, capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("baseline", r.stdout + r.stderr)

    def test_without_the_option_every_one_of_these_is_still_caught(self):
        for report in (JEST_ASSERT, JEST_SYNTAX, JEST_LOAD, JEST_TIMEOUT, VITEST_LOAD, "no json"):
            r, got = self.run_with(report)
            self.assertEqual((r.returncode, got), (0, ["CAUGHT"]), report)

    def test_the_option_comes_in_any_order_with_the_other_flags(self):
        r, got = self.run_with(JEST_LOAD, "--timeout", "20", "--assertion-only", "-a")
        self.assertEqual((r.returncode, got), (5, ["LOAD-ERROR"]))

    def test_batch_and_check_refuse_the_option_instead_of_ignoring_it(self):
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump([{"file": self.f, "old": "alpha", "new": "ALPHA"}], fh)
        for mode in ("--batch", "--check"):
            r = subprocess.run([sys.executable, MUTATE, "--assertion-only", mode, spec, "--", "true"], text=True, capture_output=True, timeout=30)
            self.assertEqual(r.returncode, 2, mode)
            self.assertIn("mutate: --assertion-only works on a single mutation", r.stderr, mode)
            self.assertIn("not with --batch or --check", r.stderr, mode)
            self.assertNotIn("CAUGHT", r.stdout)

    def test_the_manual_describes_the_option_and_its_exit_codes(self):
        r = subprocess.run([sys.executable, MUTATE], text=True, capture_output=True, timeout=30)
        for word in ("--assertion-only", "SYNTAX-ERROR", "LOAD-ERROR", "TIMEOUT", "RUNTIME-ERROR", "UNCLASSIFIED"):
            self.assertIn(word, r.stderr)
        self.assertIn("SYNTAX-ERROR, then LOAD-ERROR, then TIMEOUT, then RUNTIME-ERROR", r.stderr)
        self.assertIn("Run only the test file under gate in CMD", r.stderr)
        self.assertIn("SURVIVED is 1, a usage error or red baseline is 2, and a file", r.stderr)



class MutateIsolate(unittest.TestCase):
    """--isolate: a batch running in place locks the worktree for its whole run, so a
    session that needed to fix code meanwhile made a second worktree and branch. --isolate runs the batch in a
    throwaway copy of the working tree (uncommitted edits, untracked files, ignored files linked) and removes it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        self.sub = os.path.join(self.repo, "sub")
        os.makedirs(os.path.join(self.repo, "deps"))
        os.makedirs(self.sub)
        self.git("init", "-q")
        self.write("sub/code.txt", "alpha\nbeta\n")
        self.write(".gitignore", "deps/\n")
        self.write("deps/lib.txt", "lib\n")
        self.git("add", "sub/code.txt", ".gitignore")
        self.git("commit", "-q", "-m", "one")
        self.write("sub/code.txt", "alpha\nbeta\ngamma\n")    # uncommitted
        self.write("sub/extra.txt", "delta\n")                  # untracked
        self.orig = os.path.join(self.sub, "code.txt")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout

    def write(self, rel, text):
        with open(os.path.join(self.repo, rel), "w") as fh:
            fh.write(text)

    def run_batch(self, entries, *flags, env=None):
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump(entries, fh)
        return subprocess.run([sys.executable, MUTATE, *flags, "--batch", spec], cwd=self.sub,
                              text=True, capture_output=True, timeout=60, env=env)

    def entries(self):
        return [
            {"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": "grep -q gamma code.txt && test -f ../deps/lib.txt"},
            {"file": "extra.txt", "old": "delta", "new": "DELTA", "cmd": "grep -q delta extra.txt"},
            {"file": "code.txt", "old": "beta", "new": "BETA", "cmd": f"grep -q beta {self.orig}"},
        ]

    def test_the_batch_runs_on_a_copy_of_the_working_tree_and_leaves_the_worktree_alone(self):
        status = self.git("status", "--porcelain")
        r = self.run_batch(self.entries(), "--isolate")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        verdicts = [l.split()[1] for l in r.stdout.splitlines() if l[:1].isdigit() and "/" in l.split()[0]]
        # the uncommitted edit, the untracked file and the ignored deps/ are all in the copy; the original
        # file is never mutated, so the check on it survives
        self.assertEqual(verdicts, ["CAUGHT", "CAUGHT", "SURVIVED"], r.stdout)
        self.assertIn("1 survived", r.stdout.splitlines()[-1])
        with open(self.orig) as fh:
            self.assertEqual(fh.read(), "alpha\nbeta\ngamma\n")
        self.assertEqual(self.git("status", "--porcelain"), status)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_an_absolute_file_in_the_tree_is_mutated_in_the_copy_not_the_tree(self):
        r = self.run_batch([{"file": self.orig, "old": "beta", "new": "BETA", "cmd": f"grep -q beta {self.orig}"}], "--isolate")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)   # the real file kept beta: SURVIVED
        self.assertIn("SURVIVED", r.stdout.splitlines()[0])

    def test_a_red_baseline_still_removes_the_copy(self):
        r = self.run_batch([{"file": "code.txt", "old": "beta", "new": "BETA", "cmd": "false"}], "--isolate")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)
        self.assertEqual(self.git("stash", "list"), "")

    def test_without_isolate_the_worktree_itself_is_mutated(self):
        r = self.run_batch(self.entries())
        self.assertEqual([l.split()[1] for l in r.stdout.splitlines()[:3]], ["CAUGHT", "CAUGHT", "CAUGHT"], r.stdout)

    def test_isolate_needs_a_git_working_tree_and_runs_nothing_otherwise(self):
        plain = os.path.join(self.tmp.name, "plain")
        os.makedirs(plain)
        with open(os.path.join(plain, "f.txt"), "w") as fh:
            fh.write("x\n")
        spec = os.path.join(self.tmp.name, "p.json")
        with open(spec, "w") as fh:
            json.dump([{"file": "f.txt", "old": "x", "new": "y", "cmd": "true"}], fh)
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--batch", spec], cwd=plain,
                           text=True, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(r.stderr, "mutate: --isolate needs a git working tree here (it copies it); nothing was run\n")

    def test_isolate_is_for_a_batch_only(self):
        r = subprocess.run([sys.executable, MUTATE, "--isolate", self.orig, "alpha", "A", "--", "true"],
                           cwd=self.sub, text=True, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(r.stderr, "mutate: --isolate works with --batch FILE.json only\n")

    # review round 1
    def test_an_absolute_file_reached_through_a_symlink_is_mutated_in_the_copy(self):
        # a home directory can be a link to another: git gives the resolved top, the entry the link
        link = os.path.join(self.tmp.name, "link")
        os.symlink(self.repo, link)
        r = self.run_batch([{"file": os.path.join(link, "sub", "code.txt"), "old": "beta", "new": "BETA",
                             "cmd": "grep -q beta code.txt"}], "--isolate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.orig) as fh:
            self.assertEqual(fh.read(), "alpha\nbeta\ngamma\n")

    def env_files(self):
        """Ignored and untracked .env-style files, an ignored .env DIRECTORY (a virtualenv) and a look-alike."""
        self.write(".gitignore", "deps/\n.env\n.env.local\n.envrc\nprod.env\nenv.txt\n")
        for rel in (".env", "sub/.env.local", ".envrc", "sub/prod.env", "env.txt"):
            self.write(rel, "KEY=1\n")
        self.write("sub/.env.untracked", "KEY=1\n")     # not ignored: would be copied
        os.makedirs(os.path.join(self.sub, ".env"))
        self.write("sub/.env/pyvenv.cfg", "home\n")

    SECRETS = ("../.env", ".env.local", "../.envrc", "prod.env", ".env.untracked")

    def env_batch(self, check, *flags):
        cmd = " && ".join(f"{check} {p}" for p in self.SECRETS) + " && test -e ../env.txt && test -e .env/pyvenv.cfg"
        # the mutation survives only when CMD passes, so exit 1 with SURVIVED says every check held
        return self.run_batch([{"file": "extra.txt", "old": "delta", "new": "DELTA", "cmd": cmd}], "--isolate", *flags)

    def test_env_files_are_left_out_of_the_copy(self):
        self.env_files()
        r = self.env_batch("test ! -e")
        self.assertIn("0 caught, 1 survived, 0 not run", r.stdout, r.stdout + r.stderr)

    def test_link_env_puts_them_in_the_copy(self):
        self.env_files()
        r = self.env_batch("test -e", "--link-env")
        self.assertIn("0 caught, 1 survived, 0 not run", r.stdout, r.stdout + r.stderr)

    def test_a_folder_holding_only_ignored_files_does_not_carry_its_env_file_in(self):
        self.write(".gitignore", ".env\nother.ignored\ndeps/\n")
        for d in ("config/deeper",):
            os.makedirs(os.path.join(self.sub, d))
        for rel in ("sub/config/.env", "sub/config/other.ignored", "sub/config/deeper/.env"):
            self.write(rel, "KEY=1\n")
        cmd = "test ! -e config/.env && test ! -e config/deeper/.env && test -e config/other.ignored"
        r = self.run_batch([{"file": "extra.txt", "old": "delta", "new": "DELTA", "cmd": cmd}], "--isolate")
        self.assertIn("0 caught, 1 survived, 0 not run", r.stdout, r.stdout + r.stderr)

    def test_a_run_from_a_folder_holding_only_ignored_env_files_still_runs(self):
        self.write(".gitignore", ".env\ndeps/\n")
        self.sub = os.path.join(self.repo, "onlyenv")
        os.makedirs(self.sub)
        self.write("onlyenv/.env", "KEY=1\n")
        r = self.run_batch([{"file": "../sub/extra.txt", "old": "delta", "new": "DELTA", "cmd": "test ! -e .env"}], "--isolate")
        self.assertIn("0 caught, 1 survived, 0 not run", r.stdout, r.stdout + r.stderr)

    def test_link_env_is_for_isolate_only(self):
        r = self.run_batch(self.entries()[:1], "--link-env")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(r.stderr, "mutate: --link-env works with --isolate --batch FILE.json only\n")

    def test_an_untracked_nested_repo_is_copied_whole(self):
        nested = os.path.join(self.sub, "nested")
        os.makedirs(nested)
        subprocess.run(["git", "init", "-q", nested], check=True)
        with open(os.path.join(nested, "n.txt"), "w") as fh:
            fh.write("n\n")
        os.symlink(os.path.join(self.tmp.name, "nowhere"), os.path.join(nested, "dangling"))
        r = self.run_batch([{"file": "extra.txt", "old": "delta", "new": "DELTA",
                             "cmd": "test -f nested/n.txt && test -L nested/dangling && grep -q delta extra.txt"}], "--isolate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_the_copy_is_gone_afterwards_and_the_linked_ignored_files_are_not(self):
        scratch = os.path.join(self.tmp.name, "scratch")
        os.makedirs(scratch)
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump(self.entries()[:1], fh)
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--batch", spec], cwd=self.sub, text=True,
                           capture_output=True, timeout=60, env=dict(os.environ, TMPDIR=scratch))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.listdir(scratch), [])
        with open(os.path.join(self.repo, "deps", "lib.txt")) as fh:
            self.assertEqual(fh.read(), "lib\n")
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_a_relative_spec_path_is_read_from_where_mutate_was_started(self):
        with open(os.path.join(self.tmp.name, "b.json"), "w") as fh:
            json.dump(self.entries()[:1], fh)
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--batch", "../../b.json"], cwd=self.sub,
                           text=True, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_clean_tree_is_copied_from_head(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "two")
        r = self.run_batch(self.entries()[:2], "--isolate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_an_absolute_file_outside_the_tree_is_mutated_where_it_is(self):
        outside = os.path.join(self.tmp.name, "outside.txt")
        with open(outside, "w") as fh:
            fh.write("keep\n")
        r = self.run_batch([{"file": outside, "old": "keep", "new": "KEEP", "cmd": f"grep -q keep {outside}"}], "--isolate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(outside) as fh:
            self.assertEqual(fh.read(), "keep\n")

    def test_an_untracked_symlink_is_copied_as_a_link(self):
        os.symlink(os.path.join(self.tmp.name, "nowhere"), os.path.join(self.sub, "dangling"))
        r = self.run_batch([{"file": "extra.txt", "old": "delta", "new": "DELTA",
                             "cmd": "test -L dangling && grep -q delta extra.txt"}], "--isolate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_copy_that_cannot_be_made_runs_nothing(self):
        empty = os.path.join(self.tmp.name, "empty")
        subprocess.run(["git", "init", "-q", empty], check=True)     # no commit: nothing to check out
        with open(os.path.join(empty, "f.txt"), "w") as fh:
            fh.write("x\n")
        spec = os.path.join(self.tmp.name, "e.json")
        with open(spec, "w") as fh:
            json.dump([{"file": "f.txt", "old": "x", "new": "y", "cmd": "true"}], fh)
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--batch", spec], cwd=empty,
                           text=True, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        # git's own reason is kept: it says what to fix
        self.assertRegex(r.stderr, r"^mutate: --isolate could not make the copy: fatal: .+; nothing was run\n$")
        self.assertEqual(r.stdout, "")

    # review round 2
    def test_an_ignored_directory_is_linked_not_copied(self):
        r = self.run_batch([{"file": "code.txt", "old": "gamma", "new": "GAMMA",
                             "cmd": "test -L ../deps && grep -q gamma code.txt"}], "--isolate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    # the restore never writes through a path that became a link while CMD ran
    def _swap_run(self, entry):
        scratch = os.path.join(self.tmp.name, "scratch")
        os.makedirs(scratch)
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump([entry], fh)
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--batch", spec], cwd=self.sub, text=True,
                           capture_output=True, timeout=60, env=dict(os.environ, TMPDIR=scratch))
        return r, scratch

    def test_a_file_cmd_turned_into_a_link_out_of_the_copy_is_not_written_through(self):
        outside = os.path.join(self.tmp.name, "outside.txt")
        with open(outside, "w") as fh:
            fh.write("keep me\n")
        # the baseline sees gamma and leaves the file alone; the mutated run swaps it for a link to the outside file
        cmd = f"if grep -q GAMMA code.txt; then rm code.txt && ln -s {outside} code.txt; exit 1; fi"
        r, scratch = self._swap_run({"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": cmd})
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("FAILED TO RESTORE", r.stderr)
        with open(outside, "rb") as fh:
            self.assertEqual(fh.read(), b"keep me\n")
        kept = [n for n in os.listdir(scratch) if n.endswith(".orig")]
        self.assertEqual(len(kept), 1, os.listdir(scratch))
        with open(os.path.join(scratch, kept[0]), "rb") as fh:
            self.assertEqual(fh.read(), b"alpha\nbeta\ngamma\n")
        self.assertIn(kept[0], r.stderr)

    def test_a_directory_cmd_turned_into_a_link_out_of_the_copy_is_not_written_through(self):
        out_dir = os.path.join(self.tmp.name, "outdir")
        os.makedirs(out_dir)
        with open(os.path.join(out_dir, "code.txt"), "w") as fh:
            fh.write("keep me\n")
        cmd = f"if grep -q GAMMA code.txt; then cd .. && mv sub sub.moved && ln -s {out_dir} sub; exit 1; fi"
        r, scratch = self._swap_run({"file": self.orig, "old": "gamma", "new": "GAMMA", "cmd": cmd})
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("FAILED TO RESTORE", r.stderr)
        with open(os.path.join(out_dir, "code.txt"), "rb") as fh:
            self.assertEqual(fh.read(), b"keep me\n")
        self.assertEqual(len([n for n in os.listdir(scratch) if n.endswith(".orig")]), 1, os.listdir(scratch))

    def test_a_file_the_baseline_turned_into_a_link_out_of_the_copy_is_never_mutated_through_it(self):
        outside = os.path.join(self.tmp.name, "outside.txt")
        with open(outside, "w") as fh:
            fh.write("gamma\n")                 # holds OLD: a mutant written through the link would land here
        seen = os.path.join(self.tmp.name, "seen")
        cmd = f"if [ ! -L code.txt ]; then rm code.txt && ln -s {outside} code.txt; fi; if grep -q GAMMA {outside}; then touch {seen}; fi; exit 0"
        r, scratch = self._swap_run({"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": cmd})
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("became a link", r.stderr)
        self.assertFalse(os.path.exists(seen))
        with open(outside, "rb") as fh:
            self.assertEqual(fh.read(), b"gamma\n")

    def test_a_file_that_was_a_link_before_the_run_is_still_restored(self):
        target = os.path.join(self.sub, "real.txt")
        with open(target, "w") as fh:
            fh.write("one\n")
        os.symlink("real.txt", os.path.join(self.sub, "via.txt"))
        r = self.run_batch([{"file": "via.txt", "old": "one", "new": "ONE", "cmd": "grep -q one real.txt"}], "--isolate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    # a node_modules that is a link out of the tree runs another checkout's installed libraries
    def _link_node_modules(self, rel, target):
        os.symlink(target, os.path.join(self.repo, rel))
        ran = os.path.join(self.tmp.name, "ran")
        return ran, [{"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": f"touch {ran}; grep -q gamma code.txt"}]

    def test_a_node_modules_link_out_of_the_tree_refuses_the_run_naming_the_link(self):
        shared = os.path.join(self.tmp.name, "main-checkout", "node_modules")
        os.makedirs(shared)
        self.write(".gitignore", "deps/\nnode_modules\n")
        ran, entries = self._link_node_modules("node_modules", shared)
        r = self.run_batch(entries, "--isolate")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"node_modules -> {shared}", r.stderr)
        self.assertIn("nothing was run", r.stderr)
        self.assertFalse(os.path.exists(ran))
        self.assertEqual(r.stdout, "")
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_an_untracked_nested_node_modules_link_out_of_the_tree_refuses_the_run(self):
        # untracked and not ignored: no .gitignore rule, and no global one (a box may ignore node_modules links
        # in ~/.config/git/ignore, which would hide the untracked pass behind the ignored one)
        shared = os.path.join(self.tmp.name, "main-checkout", "web", "node_modules")
        os.makedirs(shared)
        ran, entries = self._link_node_modules("sub/node_modules", os.path.relpath(shared, self.sub))
        xdg = os.path.join(self.tmp.name, "xdg")
        os.makedirs(xdg)
        env = dict(os.environ, XDG_CONFIG_HOME=xdg, GIT_CONFIG_GLOBAL=os.devnull)
        self.assertIn("sub/node_modules", subprocess.run(
            ["git", "-C", self.repo, "ls-files", "--others", "--exclude-standard"], env=env,
            capture_output=True, text=True, check=True).stdout.split(), "the link must be untracked, not ignored")
        r = self.run_batch(entries, "--isolate", env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("sub/node_modules -> ", r.stderr)
        self.assertFalse(os.path.exists(ran))

    def test_sharded_runs_refuse_a_node_modules_link_out_of_the_tree_too(self):
        shared = os.path.join(self.tmp.name, "main-checkout", "node_modules")
        os.makedirs(shared)
        ran, entries = self._link_node_modules("node_modules", shared)
        r = self.run_batch(entries * 2, "--isolate", "--shards", "2")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"node_modules -> {shared}", r.stderr)
        self.assertFalse(os.path.exists(ran))
        # refused before any shard starts: one refusal, not one per shard worker
        self.assertEqual(r.stderr.count("refuses a node_modules"), 1, r.stderr)

    def test_a_link_into_a_sibling_whose_path_starts_with_the_trees_is_out_of_the_tree(self):
        shared = self.repo + "-old"    # <repo>-old/node_modules: same path prefix as <repo>, but another tree
        os.makedirs(os.path.join(shared, "node_modules"))
        self.write(".gitignore", "deps/\nnode_modules\n")
        ran, entries = self._link_node_modules("node_modules", os.path.join(shared, "node_modules"))
        r = self.run_batch(entries, "--isolate")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"node_modules -> {shared}/node_modules", r.stderr)
        self.assertFalse(os.path.exists(ran))

    def test_a_node_modules_link_that_stays_in_the_tree_is_taken(self):
        os.makedirs(os.path.join(self.repo, "node_modules"))
        self.write(".gitignore", "deps/\nnode_modules\n")
        ran, entries = self._link_node_modules("sub/node_modules", "../node_modules")
        r = self.run_batch(entries, "--isolate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.exists(ran))

    # git stash create fails on a conflicted merge and the hand snapshot quietly stages the conflict
    # away, so the copy is nobody's merge. Refuse, naming the paths, unless --allow-conflicts says otherwise.
    _IDENT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    # the --allow-conflicts runs reach the hand snapshot, whose commit-tree needs an identity the box may not have

    def _conflict_on_conflict_txt(self, *names):
        """Leaves sub/conflict.txt (and any `names`) unmerged; asserts the conflicts are really there. Staged file by
        file so the uncommitted edit to sub/code.txt from setUp stays uncommitted."""
        paths = ["sub/conflict.txt", *names]
        base = self.git("rev-parse", "--abbrev-ref", "HEAD").strip()
        for side, branch in (("base", None), ("theirs", "other"), ("ours", "back")):
            if branch == "other":
                self.git("checkout", "-q", "-b", "other")
            if branch == "back":
                self.git("checkout", "-q", base)
            for p in paths:
                self.write(p, side + "\n")
                self.git("add", "--", p)
            self.git("commit", "-q", "-m", side)
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "other"],
                       capture_output=True)      # conflicted: it exits 2, which is the point
        self.assertEqual(sorted(self.git("diff", "--name-only", "--diff-filter=U").split()), sorted(paths))

    def _touch_then_check_entries(self):
        ran = os.path.join(self.tmp.name, "ran")
        return ran, [{"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": f"touch {ran}; grep -q gamma code.txt"}]

    def test_a_tree_with_unmerged_paths_refuses_isolate_naming_them(self):
        ran, entries = self._touch_then_check_entries()
        self._conflict_on_conflict_txt()
        r = self.run_batch(entries, "--isolate")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refuses a tree with unmerged paths", r.stderr)
        self.assertIn("sub/conflict.txt", r.stderr)
        self.assertIn("--allow-conflicts", r.stderr)     # the refusal names its own answer
        self.assertIn("nothing was run", r.stderr)
        self.assertFalse(os.path.exists(ran))
        self.assertEqual(r.stdout, "")
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_the_refusal_lists_five_paths_and_counts_the_rest(self):
        ran, entries = self._touch_then_check_entries()
        self._conflict_on_conflict_txt(*[f"sub/more{i}.txt" for i in range(6)])   # seven in all: two counted, not named
        r = self.run_batch(entries, "--isolate")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("(+2 more)", r.stderr)
        self.assertEqual(r.stderr.count(".txt"), 5, r.stderr)

    def test_allow_conflicts_without_isolate_exits_2_and_runs_nothing(self):
        ran, entries = self._touch_then_check_entries()
        r = self.run_batch(entries, "--allow-conflicts")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--allow-conflicts answers --isolate's refusal", r.stderr)
        self.assertFalse(os.path.exists(ran))

    def test_allow_conflicts_snapshots_a_conflicted_tree_as_it_is(self):
        ran, entries = self._touch_then_check_entries()
        self._conflict_on_conflict_txt()
        r = self.run_batch(entries, "--isolate", "--allow-conflicts", env={**os.environ, **self._IDENT})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)    # the batch ran on the copy: CAUGHT
        self.assertTrue(os.path.exists(ran))

    def test_sharded_runs_refuse_a_tree_with_unmerged_paths_too(self):
        ran, entries = self._touch_then_check_entries()
        self._conflict_on_conflict_txt()
        r = self.run_batch(entries * 2, "--isolate", "--shards", "2")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("sub/conflict.txt", r.stderr)
        self.assertFalse(os.path.exists(ran))
        # refused before any shard starts: one refusal, not one per shard worker
        self.assertEqual(r.stderr.count("refuses a tree with unmerged paths"), 1, r.stderr)

    def test_shards_pass_allow_conflicts_down_to_their_workers(self):
        ran, entries = self._touch_then_check_entries()
        self._conflict_on_conflict_txt()
        r = self.run_batch(entries * 2, "--isolate", "--shards", "2", "--allow-conflicts",
                           env={**os.environ, **self._IDENT})     # the parent snapshots; workers inherit the rev and the env
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.exists(ran))

    def test_an_untracked_file_in_a_new_directory_is_copied(self):
        os.makedirs(os.path.join(self.sub, "newmod", "deep"))
        with open(os.path.join(self.sub, "newmod", "deep", "x.txt"), "w") as fh:
            fh.write("x\n")
        r = self.run_batch([{"file": "newmod/deep/x.txt", "old": "x", "new": "y",
                             "cmd": "grep -q x newmod/deep/x.txt"}], "--isolate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class FreeCores(unittest.TestCase):
    """free_cores() with the load average and the cpu count stubbed : the cpus less the 1-minute load, at least 1."""

    def setUp(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("mutate_free_cores_under_test", MUTATE)
        self.mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("mutate_free_cores_under_test", loader))
        loader.exec_module(self.mod)
        env = {k: v for k, v in os.environ.items() if k != "MUTATE_FREE_CORES"}
        p = unittest.mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def free(self, cpus, load, **env):
        with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch("os.cpu_count", return_value=cpus), \
                unittest.mock.patch("os.getloadavg", side_effect=OSError) if load is None else unittest.mock.patch("os.getloadavg", return_value=(load, 0.0, 0.0)):
            return self.mod.free_cores()

    def test_it_is_the_cpus_less_the_load_rounded_up(self):
        self.assertEqual(self.free(8, 2.5), 5)
        self.assertEqual(self.free(8, 0.0), 8)
        self.assertEqual(self.free(8, 2.0), 6)

    def test_a_load_above_the_cpus_still_leaves_one(self):
        self.assertEqual(self.free(4, 9.0), 1)
        self.assertEqual(self.free(4, 4.0), 1)

    def test_an_unreadable_load_falls_back_to_the_cpu_count_and_a_missing_count_to_one(self):
        self.assertEqual(self.free(8, None), 8)
        self.assertEqual(self.free(None, None), 1)
        self.assertEqual(self.free(None, 0.0), 1)

    def test_the_override_wins_and_is_floored_at_one(self):
        self.assertEqual(self.free(8, 7.0, MUTATE_FREE_CORES="3"), 3)
        self.assertEqual(self.free(8, 0.0, MUTATE_FREE_CORES="0"), 1)
        self.assertEqual(self.free(8, 0.0, MUTATE_FREE_CORES="-2"), 1)

    def test_a_non_numeric_or_empty_override_is_ignored(self):
        # design rows 1 and 2
        for bad in ("x", "", "2.5"):
            self.assertEqual(self.free(8, 3.0, MUTATE_FREE_CORES=bad), 5, bad)

    def test_the_effective_shards_are_the_least_of_the_request_the_entries_and_the_free_cores(self):
        # the one rule mutate and mutate-job share: mutate-job sizes its timeout from this number
        self.assertEqual(self.mod.effective_shards(4, 10, 1), 1)
        self.assertEqual(self.mod.effective_shards(4, 10, 2), 2)
        self.assertEqual(self.mod.effective_shards(4, 10, 8), 4)
        self.assertEqual(self.mod.effective_shards(4, 3, 8), 3)


class MutateShards(unittest.TestCase):
    """--shards N: the same batch, run by N isolated workers at once. The verdict lines, the
    summary and the exit code must be what the serial run prints, whatever order the shards finish in."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.repo)
        self.git("init", "-q")
        self.write("code.txt", "".join(f"line{i}\n" for i in range(8)))
        self.git("add", "code.txt")
        self.git("commit", "-q", "-m", "one")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout

    def write(self, rel, text):
        with open(os.path.join(self.repo, rel), "w") as fh:
            fh.write(text)

    def entries(self, survive=(3,), slow=()):
        """Six mutations on lines 0-5. Entry i's command fails when line i is changed, except the ones in
        SURVIVE, whose command always passes (a survivor). SLOW entries sleep, so they finish last."""
        out = []
        for i in range(6):
            cmd = "true" if i in survive else f"grep -q 'line{i}' code.txt"
            if i in slow:
                cmd = "sleep 1; " + cmd
            out.append({"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": cmd, "id": f"e{i}"})
        return out

    def run_batch(self, entries, *flags, env_drop=None):
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump(entries, fh)
        env = {k: v for k, v in os.environ.items() if k != env_drop}
        return subprocess.run([sys.executable, MUTATE, *flags, "--batch", spec], cwd=self.repo,
                              text=True, capture_output=True, timeout=120, env=env)

    def test_link_env_reaches_every_shard(self):
        self.write(".gitignore", ".env\n")
        self.write(".env", "KEY=1\n")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": "test -e .env"} for i in range(2)]
        r = self.run_batch(es, "--isolate", "--shards", "2", "--link-env")
        self.assertEqual(r.stdout.splitlines()[-1:], ["0 caught, 2 survived, 0 not run"], r.stdout + r.stderr)
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("baseline red", r.stderr)

    def test_a_flaky_entry_is_kept_and_exits_2_sharded(self):
        flag = os.path.join(self.tmp.name, "flag")
        es = self.entries()
        # passes while unchanged and no flag exists; the first failing run leaves the flag, so the unchanged rerun fails too
        es[0]["cmd"] = f"test ! -e {flag} || exit 1; grep -q line0 code.txt || {{ touch {flag}; exit 1; }}"
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"(?m)^1/6 FLAKY .*the unchanged tree also failed")
        self.assertIn("4 caught, 1 survived, 1 not run", r.stdout)

    def test_an_entry_timeout_reaches_the_shards_and_the_serial_recheck(self):
        # entry e0's own 1 s limit kills its 4 s sleep in its shard and again in the re-check alone (UNRESOLVED, not CAUGHT); e1 has
        # no limit of its own, so the batch's 30 s lets it finish (SURVIVED).
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "id": f"e{i}",
               "cmd": f"if grep -q LINE{i} code.txt; then sleep 4; fi; true"} for i in range(2)]
        es[0]["timeout"] = 1
        r = self.run_batch(es, "--isolate", "--timeout", "30", "--shards", "2")
        self.assertEqual([l.split()[1] for l in r.stdout.splitlines() if l.startswith(("1/2", "2/2"))],
                         ["UNRESOLVED", "SURVIVED"], r.stdout + r.stderr)

    def test_a_no_coverage_entry_reads_the_same_sharded_as_serial(self):
        # a worker's NO-COVERAGE line is a verdict, counted as survived, never re-run
        for d in ("pkg", "tests"):
            os.makedirs(os.path.join(self.repo, d))
            self.write(f"{d}/__init__.py", "")
        self.write("pkg/lib.py", LIB)
        self.write("tests/test_a.py", TEST_MODULE.replace("BODY", "self.assertEqual(lib.f(1), 2)"))
        self.write("tests/test_b.py", TEST_MODULE.replace("BODY", "self.assertEqual(lib.g(2), 4)"))
        self.write(".gitignore", "runs.log\n")
        cmd = "python3 -m unittest tests.test_a tests.test_b"
        es = [{"file": "pkg/lib.py", "old": "return x + 1", "new": "return x + 2 #MUT", "id": "f", "cmd": cmd},
              {"file": "pkg/lib.py", "old": "return x - 1", "new": "return x + 1 #MUT", "id": "h", "cmd": cmd},
              {"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 3 #MUT", "id": "g", "cmd": cmd}]
        serial = self.run_batch(es, "--isolate")
        sharded = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual(serial.stdout.splitlines(), [
            "1/3 CAUGHT [f] pkg/lib.py: 'return x + 1' -> 'return x + 2 #MUT' (exit 1)",
            "2/3 NO-COVERAGE [h] pkg/lib.py: 'return x - 1' -> 'return x + 1 #MUT' (no test module executed line 13; not run)",
            "3/3 CAUGHT [g] pkg/lib.py: 'return x * 2' -> 'return x * 3 #MUT' (exit 1)",
            "2 caught, 1 survived, 0 not run"], serial.stderr)
        self.assertEqual((sharded.returncode, sharded.stdout), (1, serial.stdout), sharded.stderr)
        self.assertEqual(serial.returncode, 1)
        self.assertNotIn("serial re-check", sharded.stderr + sharded.stdout)
        off = self.run_batch(es, "--isolate", "--shards", "2", "--no-coverage-map")     # the workers are given it too
        self.assertEqual(off.stdout.splitlines()[1], "2/3 SURVIVED [h] pkg/lib.py: 'return x - 1' -> 'return x + 1 #MUT'", off.stderr)

    def test_the_shard_workers_are_given_per_test(self):
        for d in ("pkg", "tests"):
            os.makedirs(os.path.join(self.repo, d))
            self.write(f"{d}/__init__.py", "")
        self.write("pkg/lib.py", LIB)
        self.write(".gitignore", "runs.log\n")
        # an isolated worker runs in a copy, so the test logs to a path given in the environment
        log_path = os.path.join(self.repo, "shard-runs.log")
        self.write("tests/test_ab.py", MutateCoverageMap.TWO_TESTS.replace(
            'os.path.join(os.path.dirname(pkg), "runs.log")', 'os.environ["RUNS_LOG"]'))
        cmd = "python3 -m unittest tests.test_ab"
        es = [{"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 3 #MUT", "id": "g", "cmd": cmd},
              {"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 4 #MUT", "id": "g2", "cmd": cmd}]
        with unittest.mock.patch.dict(os.environ, {"RUNS_LOG": log_path}):
            r = self.run_batch(es, "--isolate", "--shards", "2", "--per-test")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(log_path) as fh:
            ran = sorted(set(l.split()[0] for l in fh.read().splitlines() if l.endswith(" M")))
        self.assertEqual(ran, ["tests.test_ab.T.test_fg", "tests.test_ab.T.test_g"])

    def test_three_shards_print_the_serial_verdict_lines_and_exit_code(self):
        serial = self.run_batch(self.entries(), "--isolate")
        sharded = self.run_batch(self.entries(slow=(0, 3)), "--isolate", "--shards", "3")
        self.assertEqual(serial.returncode, 1, serial.stdout + serial.stderr)
        self.assertEqual((sharded.returncode, sharded.stdout), (serial.returncode, serial.stdout), sharded.stderr)
        self.assertEqual(sharded.stdout.splitlines()[-1], "5 caught, 1 survived, 0 not run")

    def test_shards_are_lowered_to_the_free_cores_and_the_verdicts_stay_the_same(self):
        serial = self.run_batch(self.entries(), "--isolate")
        for free, want in (("2", "--shards 4 lowered to 2 (free cores: 2)"), ("1", "--shards 4 lowered to 1 (free cores: 1)")):
            with unittest.mock.patch.dict(os.environ, {"MUTATE_FREE_CORES": free}):
                r = self.run_batch(self.entries(), "--isolate", "--shards", "4")
            self.assertEqual((r.returncode, r.stdout), (serial.returncode, serial.stdout), r.stderr)
            self.assertIn(want, r.stderr)

    def test_shards_within_the_free_cores_are_left_alone_and_say_nothing(self):
        with unittest.mock.patch.dict(os.environ, {"MUTATE_FREE_CORES": "4"}):
            r = self.run_batch(self.entries(), "--isolate", "--shards", "4")
        self.assertNotIn("lowered", r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "5 caught, 1 survived, 0 not run")

    def test_without_the_override_the_free_cores_are_the_cpus_less_the_load(self):
        # the default is read from the machine; whatever it is, it is at least 1 and never above the cpu count
        r = self.run_batch(self.entries(), "--isolate", "--shards", "4", env_drop="MUTATE_FREE_CORES")
        self.assertEqual(r.stdout.splitlines()[-1], "5 caught, 1 survived, 0 not run", r.stdout + r.stderr)
        m = re.search(r"lowered to (\d+) \(free cores: (\d+)\)", r.stderr)
        if m:
            self.assertTrue(1 <= int(m.group(1)) <= min(4, os.cpu_count()), r.stderr)

    def workers_seen(self, free):
        log = os.path.join(self.tmp.name, "workers.log")
        if os.path.exists(log):
            os.remove(log)
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": f"echo $MUTBOX_WORKER >> {log}; grep -q line{i} code.txt"} for i in range(6)]
        with unittest.mock.patch.dict(os.environ, {"MUTATE_FREE_CORES": free}):
            r = self.run_batch(es, "--isolate", "--shards", "4")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(log) as fh:
            return sorted(set(fh.read().split()))

    def test_the_lowered_shard_count_is_the_number_of_workers_that_run(self):
        # `n = free` -> `pass` printed the note and still ran four workers
        self.assertEqual(self.workers_seen("2"), ["0", "1"])
        self.assertEqual(self.workers_seen("1"), [])      # the serial run has no worker number
        self.assertEqual(self.workers_seen("4"), ["0", "1", "2", "3"])

    def test_cores_stands_for_the_idle_cores_whatever_the_machine_has(self):
        # a caller that sized its timeout for K workers gives K: the run has those, not what the load allows by then
        def seen(cores, free):
            log = os.path.join(self.tmp.name, "workers.log")
            if os.path.exists(log):
                os.remove(log)
            es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": f"echo $MUTBOX_WORKER >> {log}; grep -q line{i} code.txt"} for i in range(6)]
            with unittest.mock.patch.dict(os.environ, {"MUTATE_FREE_CORES": free}):
                r = self.run_batch(es, "--isolate", "--shards", "4", "--cores", cores)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            with open(log) as fh:
                return sorted(set(fh.read().split())), r.stderr
        workers, err = seen("2", free="64")      # the machine got idle since: still two
        self.assertEqual(workers, ["0", "1"])
        self.assertIn("--shards 4 lowered to 2 (free cores: 2)", err)
        workers, err = seen("4", free="1")       # the machine got busy since: still four
        self.assertEqual(workers, ["0", "1", "2", "3"])
        self.assertNotIn("lowered", err)

    def test_cores_wants_a_positive_whole_number_and_shards(self):
        for bad in ("0", "-1", "two", "1.5"):
            r = self.run_batch(self.entries(), "--isolate", "--shards", "2", "--cores", bad)
            self.assertEqual(r.returncode, 2, bad + r.stdout + r.stderr)
            self.assertIn("--cores wants a whole number of at least 1", r.stderr)
        r = self.run_batch(self.entries(), "--isolate", "--cores", "2")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--cores works with --shards only", r.stderr)

    def test_one_free_core_runs_the_batch_serially(self):
        r = self.run_batch(self.entries(), "--isolate", "--shards", "4")  # the module default is 64 free cores: no note
        self.assertNotIn("lowered", r.stderr)
        with unittest.mock.patch.dict(os.environ, {"MUTATE_FREE_CORES": "1"}):
            r = self.run_batch(self.entries(), "--isolate", "--shards", "4")
        self.assertIn("lowered to 1 (free cores: 1)", r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "5 caught, 1 survived, 0 not run", r.stdout + r.stderr)

    def test_shards_are_numbered_in_batch_order_not_finish_order(self):
        r = self.run_batch(self.entries(slow=(0,)), "--isolate", "--shards", "3")
        nums = [l.split()[0] for l in r.stdout.splitlines()[:-1]]
        self.assertEqual(nums, [f"{i}/6" for i in range(1, 7)], r.stdout)

    def test_more_shards_than_entries_is_fine(self):
        r = self.run_batch(self.entries(survive=()), "--isolate", "--shards", "20")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (0, "6 caught, 0 survived, 0 not run"), r.stdout + r.stderr)

    def test_each_shard_gets_its_own_worker_number_and_temp_directory(self):
        # a suite that binds a port or a database reads MUTBOX_WORKER; two shards must never share one
        seen = os.path.join(self.tmp.name, "seen")
        os.makedirs(seen)
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}",
               "cmd": f"echo $MUTBOX_WORKER $TMPDIR > {seen}/{i}; sleep 1; grep -q line{i} code.txt"} for i in range(4)]
        r = self.run_batch(es, "--isolate", "--shards", "4")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rows = []
        for i in range(4):
            with open(os.path.join(seen, str(i))) as fh:
                rows.append(fh.read().split())
        self.assertEqual(sorted(w for w, _ in rows), ["0", "1", "2", "3"])
        self.assertEqual(len({t for _, t in rows}), 4)

    def test_a_survivor_that_the_serial_rerun_catches_is_reported_caught(self):
        # fails only while another mutant's copy is running (it looks for a sibling's marker file), so the
        # sharded run sees SURVIVED but the serial re-check alone sees the test notice the change
        marker = os.path.join(self.tmp.name, "busy")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0", "id": "a",
               "cmd": f"touch {marker}; sleep 2; rm -f {marker}; grep -q line0 code.txt"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "id": "b",
               "cmd": f"i=0; while [ ! -e {marker} ] && [ $i -lt 25 ]; do sleep 0.1; i=$((i+1)); done; "
                      f"if [ -e {marker} ]; then true; else grep -q line1 code.txt; fi"}]
        r = self.run_batch(es, "--isolate", "--shards", "2")
        lines = r.stdout.splitlines()
        self.assertIn("CAUGHT", lines[1], r.stdout)
        self.assertIn("serial re-check", lines[1], r.stdout)
        self.assertEqual((r.returncode, lines[-1]), (0, "2 caught, 0 survived, 0 not run"), r.stdout + r.stderr)

    def test_a_red_baseline_in_any_shard_refuses_the_run_with_exit_2(self):
        es = self.entries(survive=())
        es[1]["cmd"] = "false"      # shard 1's baseline is red
        r = self.run_batch(es, "--isolate", "--shards", "3")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertRegex(r.stderr, r"shard \d+ of 3 refused")

    def test_a_baseline_killed_by_the_timeout_in_every_refusing_shard_is_exit_9_not_red(self):
        es = self.entries(survive=())
        for e in es:
            e["cmd"] = "sleep 60"
        r = self.run_batch(es, "--isolate", "--shards", "2", "--timeout", "1")
        self.assertEqual(r.returncode, 9, r.stdout + r.stderr)
        self.assertIn("baseline timed out (infra, nothing tested)", r.stderr)
        self.assertNotIn("baseline red", r.stderr)

    def test_a_timed_out_shard_beside_a_red_one_is_exit_2_the_red_one_can_be_fixed(self):
        es = self.entries(survive=())
        es[0]["cmd"] = "sleep 60"      # shard 0: killed by the limit
        es[1]["cmd"] = "false"         # shard 1: red
        r = self.run_batch(es, "--isolate", "--shards", "2", "--timeout", "1")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_shards_without_isolate_or_batch_is_a_usage_error(self):
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump(self.entries(), fh)
        for argv in (["--shards", "2", "--batch", spec], ["--isolate", "--shards", "2", "x", "a", "b", "--", "true"]):
            r = subprocess.run([sys.executable, MUTATE, *argv], cwd=self.repo, text=True, capture_output=True, timeout=30)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("--shards", r.stderr)

    def test_shards_wants_a_positive_whole_number(self):
        for bad in ("0", "-1", "two", "1.5"):
            r = self.run_batch(self.entries(), "--isolate", "--shards", bad)
            self.assertEqual(r.returncode, 2, bad + r.stdout + r.stderr)
            self.assertIn("--shards wants a whole number of at least 1", r.stderr)

    def test_the_timeout_reaches_every_shard(self):
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}",
               "cmd": "if grep -q LINE code.txt; then sleep 60; fi; grep -q line code.txt"} for i in range(2)]
        t = time.time()
        r = self.run_batch(es, "--isolate", "--shards", "2", "--timeout", "4")
        # both shards were killed by --timeout, and each repeated alone: unresolved, not caught (the point is that both were killed)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (2, "0 caught, 0 survived, 0 not run, 2 unresolved"), r.stdout + r.stderr)
        self.assertLess(time.time() - t, 40)

    def test_a_signal_stops_every_shard_and_removes_every_copy(self):
        marker = os.path.join(self.tmp.name, "started")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}",
               "cmd": f"if grep -q LINE{i} code.txt; then touch {marker}{i}; sleep 60; fi"} for i in range(2)]
        scratch = os.path.join(self.tmp.name, "scratch")
        os.makedirs(scratch)
        p = subprocess.Popen([sys.executable, MUTATE, "--isolate", "--shards", "2", "--batch", self._spec(es)],
                             cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env={**os.environ, "TMPDIR": scratch})
        deadline = time.time() + 30
        while time.time() < deadline and not all(os.path.exists(f"{marker}{i}") for i in range(2)):
            time.sleep(0.2)
        self.assertTrue(all(os.path.exists(f"{marker}{i}") for i in range(2)), "both shards should be inside a mutant")
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=60)
        self.assertEqual(p.returncode, 130)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)
        self.assertEqual(os.listdir(scratch), [])      # the shards' own directory is gone too

    def test_sixteen_runs_at_once_each_copy_the_edited_tree_without_colliding(self):
        # 16 parallel `--isolate` runs lost one to git's "failed to read .../commondir" (worktree
        # add and prune racing on .git/worktrees), and with 5 at once `git stash create` failed and the run
        # quietly copied HEAD. The edit below is uncommitted: a copy of HEAD has no "gamma" and a red baseline.
        self.write("code.txt", "line0\ngamma\n")
        es = [{"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": "grep -q gamma code.txt"}]
        spec = self._spec(es)      # once: writing it again would empty it under a run that is reading it
        for _ in range(3):
            procs = [subprocess.Popen([sys.executable, MUTATE, "--isolate", "--batch", spec], cwd=self.repo,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(16)]
            outs = [(p.communicate(timeout=120), p.returncode) for p in procs]
            self.assertEqual([(rc, o[1]) for o, rc in outs if rc != 0], [])
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_the_snapshot_the_workers_share_does_not_reach_the_suite_under_test(self):
        # a suite that runs mutate itself (this one does) must make its own snapshot, not use ours
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": 'test -z "$MUTATE_ISOLATE_REV"'}] * 2
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (1, "0 caught, 2 survived, 0 not run"), r.stdout + r.stderr)

    def test_every_shard_copies_the_same_snapshot_of_the_edited_tree(self):
        self.write("code.txt", "line0\ngamma\n")
        es = [{"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": "grep -q gamma code.txt"} for _ in range(4)]
        r = self.run_batch(es, "--isolate", "--shards", "4")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (0, "4 caught, 0 survived, 0 not run"), r.stdout + r.stderr)

    def _lock(self):
        """Hold the lock mutate takes around making and removing its copies, as another run would. Held shared,
        so that a run which took it shared (and so never waited) would not pass the tests below."""
        common = self.git("rev-parse", "--git-common-dir").strip()
        fh = open(os.path.join(self.repo, common, "mutate-isolate.lock"), "w")
        fcntl.flock(fh, fcntl.LOCK_SH)    # shared: only a run that wants the lock exclusively waits for it
        return fh

    def _start(self, es, env=None, cwd=None):
        return subprocess.Popen([sys.executable, MUTATE, "--isolate", "--batch", self._spec(es)], cwd=cwd or self.repo,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env={**os.environ, **(env or {})})

    def _blocked(self, p, secs=1.5):
        time.sleep(secs)
        return p.poll() is None

    def test_the_snapshot_waits_for_the_copy_lock(self):
        marker = os.path.join(self.tmp.name, "ran")
        lock = self._lock()
        p = self._start([{"file": "code.txt", "old": "line0", "new": "X", "cmd": f"touch {marker}; true"}])
        try:
            self.assertTrue(self._blocked(p))
            self.assertFalse(os.path.exists(marker))
        finally:
            lock.close()
        p.communicate(timeout=60)
        self.assertTrue(os.path.exists(marker))

    def test_the_copy_lock_is_shared_by_every_linked_worktree_of_the_repo(self):
        linked = os.path.join(self.tmp.name, "linked")
        self.git("worktree", "add", "-q", "--detach", linked)
        marker = os.path.join(self.tmp.name, "ran")
        lock = self._lock()      # held in the main repo's common git dir
        p = self._start([{"file": "code.txt", "old": "line0", "new": "X", "cmd": f"touch {marker}; true"}], cwd=linked)
        try:
            self.assertTrue(self._blocked(p))
            self.assertFalse(os.path.exists(marker))
        finally:
            lock.close()
        p.communicate(timeout=60)
        self.assertTrue(os.path.exists(marker))

    def test_making_the_copy_waits_for_the_copy_lock(self):
        head = self.git("rev-parse", "HEAD").strip()
        marker = os.path.join(self.tmp.name, "ran")
        lock = self._lock()
        p = self._start([{"file": "code.txt", "old": "line0", "new": "X", "cmd": f"touch {marker}; true"}],
                        env={"MUTATE_ISOLATE_REV": head})      # a given snapshot: the first thing left to wait for is the copy
        try:
            self.assertTrue(self._blocked(p))
            self.assertFalse(os.path.exists(marker))
        finally:
            lock.close()
        p.communicate(timeout=60)
        self.assertTrue(os.path.exists(marker))

    def test_removing_the_copy_waits_for_the_copy_lock(self):
        started, go = os.path.join(self.tmp.name, "started"), os.path.join(self.tmp.name, "go")
        cmd = f"touch {started}; while [ ! -e {go} ]; do sleep 0.1; done; true"
        p = self._start([{"file": "code.txt", "old": "line0", "new": "X", "cmd": cmd}])
        deadline = time.time() + 30
        while time.time() < deadline and not os.path.exists(started):
            time.sleep(0.1)
        self.assertTrue(os.path.exists(started))
        lock = self._lock()
        with open(go, "w"):
            pass
        try:
            self.assertTrue(self._blocked(p))        # the run is done but for taking its copy down
        finally:
            lock.close()
        p.communicate(timeout=60)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_a_snapshot_that_cannot_be_made_stops_the_run_and_does_not_fall_back_to_head(self):
        self.write("code.txt", "line0\ngamma\n")
        es = [{"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": "grep -q gamma code.txt"}] * 2
        for flags in ((), ("--shards", "2")):
            spec = self._spec(es)
            r = subprocess.run([sys.executable, MUTATE, "--isolate", *flags, "--batch", spec], cwd=self.repo, text=True,
                               capture_output=True, timeout=60, env={**os.environ, "GIT_INDEX_FILE": "/nonexistent/index"})
            self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
            self.assertIn("could not snapshot the tree", r.stderr)

    def test_a_stash_create_that_exits_1_still_copies_the_edited_tree(self):
        # In some worktrees `git stash create` exits 1 with nothing on stdout or stderr. The run must
        # still copy the tree (edits included) and give verdicts, not stop with "could not snapshot".
        self.write("code.txt", "line0\ngamma\n")
        env = self._git_shim('case " $* " in *" stash create "*) exit 1;; esac')
        env = {**env, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        es = [{"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": "grep -q gamma code.txt"}]   # gamma is only in the edit
        for flags in ((), ("--shards", "2")):
            r = subprocess.run([sys.executable, MUTATE, "--isolate", *flags, "--batch", self._spec(es * 2)], cwd=self.repo,
                               text=True, capture_output=True, timeout=60, env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(r.stdout.splitlines()[-1], "2 caught, 0 survived, 0 not run", r.stdout + r.stderr)
            self.assertEqual(self._stash_lines(r.stderr), [], r.stderr)     # no known cause: no line
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    _IDENT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def _stash_lines(self, stderr):
        return [l for l in stderr.splitlines() if l.startswith("mutate: git stash create failed")]

    def _conflict_on_code_txt(self):
        """A merge that leaves code.txt unmerged; asserts the conflict is really there."""
        base = self.git("rev-parse", "--abbrev-ref", "HEAD").strip()
        self.git("checkout", "-q", "-b", "other")
        self.write("code.txt", "theirs\n")
        self.git("commit", "-qam", "theirs")
        self.git("checkout", "-q", base)
        self.write("code.txt", "ours\n")
        self.git("commit", "-qam", "ours")
        subprocess.run(["git", "-C", self.repo, "merge", "-q", "other"], capture_output=True, env={**os.environ, **self._IDENT})
        self.assertEqual(self.git("diff", "--name-only", "--diff-filter=U").split(), ["code.txt"])

    def test_a_failed_stash_create_says_why_for_unmerged_and_intent_to_add_entries(self):
        # git stash create fails on both; the run went on with no word of why
        env = {**os.environ, **self._IDENT}
        self.write("new.txt", "fresh\n")
        self.git("add", "-N", "new.txt")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": "true"}]
        self.write("code.txt", "line0\n")
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--batch", self._spec(es)], cwd=self.repo, text=True,
                           capture_output=True, timeout=60, env=env)
        self.assertEqual(self._stash_lines(r.stderr), ["mutate: git stash create failed on intent-to-add entries "
                                                       "(git add -N): new.txt; snapshotted the tree by hand"], r.stdout + r.stderr)
        self.git("rm", "-q", "--cached", "new.txt")
        os.unlink(os.path.join(self.repo, "new.txt"))
        self.git("checkout", "-q", "--", "code.txt")
        self._conflict_on_code_txt()
        es = [{"file": "code.txt", "old": "ours", "new": "OURS", "cmd": "true"}]
        # --isolate now refuses an unmerged tree without --allow-conflicts; this test wants the hand snapshot
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--allow-conflicts", "--batch", self._spec(es)], cwd=self.repo,
                           text=True, capture_output=True, timeout=60, env=env)
        self.assertEqual(self._stash_lines(r.stderr), ["mutate: git stash create failed on unmerged paths (a conflicted merge; "
                                                       "the copy keeps the conflict markers): code.txt; snapshotted the tree by hand"],
                         r.stdout + r.stderr)

    def test_the_stash_why_joins_both_causes_and_caps_each_list_at_five(self):
        self._snapshot_env()
        self._conflict_on_code_txt()
        for i in range(7):
            self.write(f"n{i}.txt", "fresh\n")
        self.git("add", "-N", *[f"n{i}.txt" for i in range(7)])
        self.assertEqual(self._mutate_module()._stash_why(self.repo),
                         "unmerged paths (a conflicted merge; the copy keeps the conflict markers): code.txt; "
                         "intent-to-add entries (git add -N): n0.txt, n1.txt, n2.txt, n3.txt, n4.txt (+2 more)")

    def test_the_stash_why_lists_five_paths_without_a_more_suffix(self):
        self._snapshot_env()
        for i in range(5):
            self.write(f"n{i}.txt", "fresh\n")
        self.git("add", "-N", *[f"n{i}.txt" for i in range(5)])
        self.assertEqual(self._mutate_module()._stash_why(self.repo),
                         "intent-to-add entries (git add -N): n0.txt, n1.txt, n2.txt, n3.txt, n4.txt")

    def test_the_stash_why_is_empty_when_git_diff_fails(self):
        self._snapshot_env({"GIT_INDEX_FILE": "/nonexistent/index"})
        self.assertEqual(self._mutate_module()._stash_why(os.path.join(self.tmp.name)), "")

    def test_a_stash_failure_line_does_not_claim_a_hand_snapshot_that_was_not_made(self):
        import contextlib, io
        self._snapshot_env()
        self.write("new.txt", "fresh\n")
        self.git("add", "-N", "new.txt")
        mod = self._mutate_module()
        mod._commit_of_tree = lambda top: None
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rev, problem = mod._snapshot(self.repo)
        self.assertIsNone(rev)
        self.assertTrue(problem)
        self.assertEqual(self._stash_lines(err.getvalue()),
                         ["mutate: git stash create failed on intent-to-add entries (git add -N): new.txt"])

    def test_a_stash_failure_line_on_an_unborn_head_does_not_claim_a_hand_snapshot(self):
        import contextlib, io
        self._snapshot_env()
        fresh = os.path.join(self.tmp.name, "fresh")
        subprocess.run(["git", "init", "-q", fresh], check=True)
        with open(os.path.join(fresh, "a.txt"), "w") as fh:
            fh.write("a\n")
        subprocess.run(["git", "-C", fresh, "add", "-N", "a.txt"], check=True)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rev, problem = self._mutate_module()._snapshot(fresh)
        self.assertEqual((rev, problem), ("HEAD", None))
        self.assertEqual(self._stash_lines(err.getvalue()),
                         ["mutate: git stash create failed on intent-to-add entries (git add -N): a.txt"])

    def _mutate_module(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("mutate_snapshot_under_test", MUTATE)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("mutate_snapshot_under_test", loader))
        loader.exec_module(mod)
        return mod

    def _snapshot_env(self, extra=None):
        ident = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        saved = {k: os.environ.get(k) for k in (*ident, "PATH", "GIT_INDEX_FILE")}
        os.environ.update(ident)
        os.environ.pop("GIT_INDEX_FILE", None)
        if extra:
            os.environ.update(extra)

        def restore():
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.addCleanup(restore)

    def _index_bytes(self):
        with open(os.path.join(self.repo, ".git", "index"), "rb") as fh:
            return fh.read()

    def test_the_hand_built_snapshot_is_a_child_of_head_with_the_edits_and_leaves_the_real_index_alone(self):
        self.write("code.txt", "line0\ngamma\n")
        self._snapshot_env()
        before = self._index_bytes()
        rev = self._mutate_module()._commit_of_tree(self.repo)
        self.assertTrue(rev)
        self.assertEqual(self._index_bytes(), before)                       # the edit was staged in a copy, not the real index
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertEqual(self.git("rev-parse", rev + "^").strip(), self.git("rev-parse", "HEAD").strip())   # HEAD is the parent
        self.assertEqual(self.git("show", rev + ":code.txt"), "line0\ngamma\n")

    def test_the_hand_built_snapshot_reads_the_index_GIT_INDEX_FILE_names(self):
        self._snapshot_env()
        other = os.path.join(self.tmp.name, "other-index")
        shutil.copyfile(os.path.join(self.repo, ".git", "index"), other)
        self.write("only-in-other.txt", "x\n")
        subprocess.run(["git", "-C", self.repo, "add", "only-in-other.txt"], check=True, env={**os.environ, "GIT_INDEX_FILE": other})
        os.environ["GIT_INDEX_FILE"] = other
        rev = self._mutate_module()._commit_of_tree(self.repo)
        self.assertTrue(rev)
        os.environ.pop("GIT_INDEX_FILE")
        self.assertEqual(self.git("show", rev + ":only-in-other.txt"), "x\n")

    def test_the_hand_built_snapshot_is_none_when_any_git_step_fails_or_gives_no_tree(self):
        self.write("code.txt", "line0\ngamma\n")
        real_path = os.environ["PATH"]      # each shim must find the real git, not the last subtest's shim
        for step, body in (("add -u", 'case " $* " in *" add -u "*) exit 1;; esac'),
                           ("write-tree", 'case " $* " in *" write-tree "*) exit 1;; esac'),
                           ("commit-tree", 'case " $* " in *" commit-tree "*) echo deadbeef; exit 1;; esac'),
                           ("empty tree", 'case " $* " in *" write-tree "*) exit 0;; esac')):
            with self.subTest(step=step):
                os.environ["PATH"] = real_path
                self._snapshot_env({"PATH": self._git_shim(body)["PATH"]})
                self.assertIsNone(self._mutate_module()._commit_of_tree(self.repo))

    def test_the_hand_built_snapshot_is_made_while_holding_the_copy_lock(self):
        self._snapshot_env({"PATH": self._git_shim('case " $* " in *" stash create "*) exit 1;; esac')["PATH"]})
        mod = self._mutate_module()
        held, seen = [], []

        class Lock:
            def __enter__(self_):
                held.append(1)
            def __exit__(self_, *a):
                held.pop()
        real = mod._commit_of_tree
        mod._gitlock = lambda top: Lock()
        mod._commit_of_tree = lambda top: (seen.append(bool(held)), real(top))[1]
        rev, err = mod._snapshot(self.repo)
        self.assertTrue(rev, err)
        self.assertEqual(seen, [True])

    def test_a_mutation_that_could_not_be_applied_makes_the_sharded_run_exit_2(self):
        es = self.entries(survive=())
        es[2]["old"] = "no such text"
        serial = self.run_batch(es, "--isolate")
        sharded = self.run_batch(es, "--isolate", "--shards", "3")
        self.assertEqual((serial.returncode, sharded.returncode), (2, 2), sharded.stdout + sharded.stderr)
        self.assertEqual(sharded.stdout, serial.stdout)

    @NOT_ROOT
    def test_a_file_that_could_not_be_restored_in_any_shard_exits_3(self):
        es = self.entries(survive=())
        es[1]["cmd"] = "if grep -q LINE1 code.txt; then chmod 444 code.txt; fi; grep -q line1 code.txt"
        r = self.run_batch(es, "--isolate", "--shards", "3")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertNotEqual(r.stderr.strip(), "")

    # review round 1
    def run_with_cmd(self, entries, cmd, *flags):
        return subprocess.run([sys.executable, MUTATE, "--isolate", *flags, "--batch", self._spec(entries), "--", *cmd],
                              cwd=self.repo, text=True, capture_output=True, timeout=120)

    def test_a_cmd_after_the_dashes_reaches_every_shard(self):
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}"} for i in (0, 0, 0, 5)]
        es[1]["new"], es[2]["new"] = "X1", "X2"
        r = self.run_with_cmd(es, ["grep", "-q", "line0", "code.txt"], "--shards", "2")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (1, "3 caught, 1 survived, 0 not run"), r.stdout + r.stderr)

    def test_the_re_check_runs_as_worker_zero(self):
        # a suite adds MUTBOX_WORKER to a port number: the re-check, run alone, must give it a number too
        log = os.path.join(self.tmp.name, "workers")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}",
               "cmd": f"if grep -q LINE{i} code.txt; then echo e{i}=w$MUTBOX_WORKER >> {log}; fi; true"} for i in range(2)]
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (1, "0 caught, 2 survived, 0 not run"), r.stdout + r.stderr)
        with open(log) as fh:
            seen = fh.read().split()
        # each mutation ran once in its shard (entry 1 in worker 0, entry 2 in worker 1), then once more in the re-check as 0
        self.assertEqual(sorted(seen), ["e0=w0", "e0=w0", "e1=w0", "e1=w1"], seen)

    def _once_then_fail(self, i):
        """A CMD that lets mutation i pass the first time it runs and fails the second time: a survivor in its shard
        that the serial re-check catches, with no timing involved."""
        seen = os.path.join(self.tmp.name, f"seen{i}")
        return f"if grep -q LINE{i} code.txt; then if [ -e {seen} ]; then exit 1; fi; touch {seen}; fi; true"

    def test_a_survivor_caught_by_the_re_check_says_so_in_its_brackets_on_its_own_line(self):
        # three survivors, only the last caught alone: a re-check result put on the wrong entry shows (a reversed or
        # rotated pairing would put it on another line; the odd one out is last so that reversing does not hide it)
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": "true"},
              {"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": "true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": self._once_then_fail(1)}]
        self.write("code.txt", "line0\nline1\ngamma\n")
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual(r.stdout.splitlines(), [
            "1/3 SURVIVED code.txt: 'line0' -> 'LINE0'",
            "2/3 SURVIVED code.txt: 'gamma' -> 'GAMMA'",
            "3/3 CAUGHT code.txt: 'line1' -> 'LINE1' (exit 1; serial re-check)",
            "1 caught, 2 survived, 0 not run"], r.stdout + r.stderr)
        self.assertEqual(r.returncode, 1)

    def test_a_catch_by_timeout_is_run_again_alone(self):
        # killed at --timeout only the first time (the stand-in for a suite slowed by the other workers)
        done = os.path.join(self.tmp.name, "slowed")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if grep -q LINE0 code.txt && [ ! -e {done} ]; then touch {done}; sleep 60; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        r = self.run_batch(es, "--isolate", "--shards", "2", "--timeout", "4")
        lines = r.stdout.splitlines()
        self.assertEqual(lines[0], "1/2 SURVIVED code.txt: 'line0' -> 'LINE0' (serial re-check: the timeout did not repeat alone)", r.stdout)
        self.assertEqual((r.returncode, lines[-1]), (1, "1 caught, 1 survived, 0 not run"), r.stderr)

    def test_a_catch_by_timeout_that_repeats_alone_is_unresolved_not_caught(self):
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": "if grep -q LINE0 code.txt; then sleep 60; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        r = self.run_batch(es, "--isolate", "--shards", "2", "--timeout", "3")
        self.assertEqual(r.stdout.splitlines(), [
            "1/2 UNRESOLVED code.txt: 'line0' -> 'LINE0' (exit 124; the timeout repeated alone)",
            "2/2 CAUGHT code.txt: 'line1' -> 'LINE1' (exit 1)",
            "1 caught, 0 survived, 0 not run, 1 unresolved"], r.stdout + r.stderr)
        self.assertEqual(r.returncode, 2)  # a gate that could not say caught must not pass

    def test_a_catch_by_timeout_that_fails_normally_alone_stays_caught(self):
        # killed at --timeout only in its shard, red on its own: the suite noticed the change
        done = os.path.join(self.tmp.name, "slowed")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if grep -q LINE0 code.txt; then if [ ! -e {done} ]; then touch {done}; sleep 60; fi; exit 1; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        r = self.run_batch(es, "--isolate", "--shards", "2", "--timeout", "4")
        self.assertEqual(r.stdout.splitlines(), [
            "1/2 CAUGHT code.txt: 'line0' -> 'LINE0' (exit 1; serial re-check)",
            "2/2 CAUGHT code.txt: 'line1' -> 'LINE1' (exit 1)",
            "2 caught, 0 survived, 0 not run"], r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0)

    def test_no_unresolved_means_the_summary_line_has_no_unresolved_count(self):
        r = self.run_batch([{"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}], "--isolate", "--shards", "1")
        self.assertEqual(r.stdout.splitlines()[-1], "1 caught, 0 survived, 0 not run", r.stdout + r.stderr)

    def test_a_re_check_that_cannot_run_is_said_so_and_the_lines_stay(self):
        # both survive in their shards; the re-check's baseline then finds the marker its shard left and goes red
        def cmd(i):
            seen = os.path.join(self.tmp.name, f"mutated{i}")
            return (f"if [ -e {seen} ] && ! grep -q LINE code.txt; then echo marker-{i}-found; exit 1; fi; "
                    f"grep -q LINE{i} code.txt && touch {seen}; true")
        self.write("code.txt", "line0\nline1\n")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": cmd(i)} for i in range(2)]
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual(r.stdout.splitlines()[:2], ["1/2 SURVIVED code.txt: 'line0' -> 'LINE0'",
                                                     "2/2 SURVIVED code.txt: 'line1' -> 'LINE1'"], r.stdout)
        self.assertEqual(r.returncode, 1)
        head = "mutate: the serial re-check of 2 mutations could not run; they are shown as the shards found them:\n"
        self.assertTrue(r.stderr.startswith(head), r.stderr)
        self.assertRegex(r.stderr[len(head):], r"(?s)baseline.*marker-\d-found")      # why: the re-check's own refusal and CMD's words

    def test_a_re_check_of_one_mutation_says_mutation_not_mutations(self):
        self.write("code.txt", "line0\nline1\n")
        seen = os.path.join(self.tmp.name, "mutated")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if [ -e {seen} ] && ! grep -q LINE code.txt; then exit 1; fi; grep -q LINE0 code.txt && touch {seen}; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertIn("mutate: the serial re-check of 1 mutation could not run;", r.stderr)

    def test_a_survivor_and_a_mutation_that_could_not_run_make_the_sharded_run_exit_2(self):
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": "true"},
              {"file": "code.txt", "old": "no such text", "new": "x", "cmd": "true"}]
        serial = self.run_batch(es, "--isolate")
        sharded = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual((serial.returncode, sharded.returncode), (2, 2), sharded.stdout + sharded.stderr)
        self.assertEqual(sharded.stdout, serial.stdout)

    def test_a_shard_whose_output_has_no_summary_is_refused_even_when_it_prints_verdict_like_lines(self):
        es = self.entries(survive=())
        es[1]["cmd"] = "echo '1/1 CAUGHT code.txt: forged'; false"       # red baseline: mutate shows CMD's last lines
        r = self.run_batch(es, "--isolate", "--shards", "3")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertRegex(r.stderr, r"shard \d+ of 3 refused")

    def test_a_shard_that_gives_more_verdict_lines_than_it_has_entries_is_refused(self):
        es = self.entries(survive=())
        es[0]["label"] = "x\n7/9 CAUGHT forged"        # a label with a line break forges a second verdict line
        r = self.run_batch(es, "--isolate", "--shards", "3")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("mutate: shard 0 of 3 gave 3 verdict lines for 2 entries", r.stderr)

    def test_one_entry_with_shards_is_the_serial_run(self):
        log = os.path.join(self.tmp.name, "runs")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": f"echo w=$MUTBOX_WORKER >> {log}; true"}]
        env = {k: v for k, v in os.environ.items() if k != "MUTBOX_WORKER"}   # this suite may itself run inside a shard
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "4", "--batch", self._spec(es)], cwd=self.repo,
                           text=True, capture_output=True, timeout=120, env=env)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (1, "0 caught, 1 survived, 0 not run"), r.stdout + r.stderr)
        with open(log) as fh:
            self.assertEqual(fh.read().split(), ["w=", "w="])     # a baseline and the mutation: no worker, no second run

    def test_the_snapshot_is_taken_once_for_all_the_shards(self):
        self.write("code.txt", "line0\ngamma\n")
        shim = os.path.join(self.tmp.name, "shim")
        os.makedirs(shim)
        log = os.path.join(self.tmp.name, "stash-calls")
        real = shutil.which("git")
        with open(os.path.join(shim, "git"), "w") as fh:
            fh.write(f'#!/bin/sh\ncase " $* " in *" stash create "*) echo x >> {log};; esac\nexec {real} "$@"\n')
        os.chmod(os.path.join(shim, "git"), 0o755)
        es = [{"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": "grep -q gamma code.txt"} for _ in range(4)]
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "4", "--batch", self._spec(es)], cwd=self.repo,
                           text=True, capture_output=True, timeout=120, env={**os.environ, "PATH": shim + os.pathsep + os.environ["PATH"]})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(log) as fh:
            self.assertEqual(fh.read().split(), ["x"])

    # review: after its mutation run: what survived
    def no_worker_env(self):
        return {k: v for k, v in os.environ.items() if k != "MUTBOX_WORKER"}      # this suite may itself run inside a shard

    def test_a_batch_file_that_cannot_be_read_stops_a_sharded_run_with_exit_2(self):
        spec = os.path.join(self.tmp.name, "bad.json")
        with open(spec, "w") as fh:
            fh.write("{not json")
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "2", "--batch", spec], cwd=self.repo,
                           text=True, capture_output=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertNotEqual(r.stderr.strip(), "")

    def test_entries_with_no_cmd_and_no_dashes_cmd_stop_a_sharded_run_with_exit_2(self):
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}"} for i in range(3)]
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "2", "--batch", self._spec(es)], cwd=self.repo,
                           text=True, capture_output=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("has no cmd and there is no `-- CMD`", r.stderr)
        self.assertNotIn("refused", r.stderr)      # stopped before any worker started, not refused by one
        # not "shard": inside a sharded run (this suite as the CMD of one) TMPDIR is .../mutate-shards-XXXX/wK/tmp and the path is in the text

    def test_outside_a_git_tree_a_sharded_run_refuses(self):
        plain = os.path.join(self.tmp.name, "plain")
        os.makedirs(plain)
        with open(os.path.join(plain, "code.txt"), "w") as fh:
            fh.write("line0\nline1\n")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": "true"} for i in range(2)]
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "2", "--batch", self._spec(es)], cwd=plain,
                           text=True, capture_output=True, timeout=60, env={**os.environ, "GIT_CEILING_DIRECTORIES": self.tmp.name})
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("needs a git working tree", r.stderr)

    def test_a_refusal_names_the_shard_and_shows_what_cmd_printed(self):
        es = self.entries(survive=())
        es[1]["cmd"] = "echo boom-marker; false"      # entry 2 goes to shard 1
        r = self.run_batch(es, "--isolate", "--shards", "3")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("mutate: shard 1 of 3 refused:\nboom-marker", r.stderr)

    @NOT_ROOT
    def test_a_file_that_could_not_be_restored_by_the_re_check_exits_3(self):
        seen = os.path.join(self.tmp.name, "seen")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if grep -q LINE0 code.txt; then if [ -e {seen} ]; then chmod 444 code.txt; fi; touch {seen}; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertNotEqual(r.stderr.strip(), "")

    def test_shards_with_check_is_a_usage_error(self):
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "2", "--check", self._spec(self.entries())],
                           cwd=self.repo, text=True, capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--shards works with --isolate --batch", r.stderr)

    def test_shards_with_check_and_batch_is_still_the_shards_usage_error(self):
        spec = self._spec(self.entries())
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "2", "--batch", spec, "--check", spec],
                           cwd=self.repo, text=True, capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--shards works with --isolate --batch", r.stderr)

    def test_one_shard_is_the_serial_run(self):
        log = os.path.join(self.tmp.name, "runs")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": f"echo w=$MUTBOX_WORKER >> {log}; true"}
              for i in range(2)]
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "1", "--batch", self._spec(es)], cwd=self.repo,
                           text=True, capture_output=True, timeout=120, env=self.no_worker_env())
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (1, "0 caught, 2 survived, 0 not run"), r.stdout + r.stderr)
        with open(log) as fh:
            self.assertEqual(fh.read().split(), ["w="] * 3)       # one baseline of the command, two mutations; no worker, no re-check

    # review: fixes
    def _outside(self, text="line0\nline1\nline2\nline3\n"):
        path = os.path.join(self.tmp.name, "outside.txt")
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def _four_on(self, file_):
        return [{"file": file_, "old": f"line{i}", "new": f"LINE{i}", "id": f"o{i}", "cmd": f"grep -q line{i} {file_}"} for i in range(4)]

    def test_shards_refuses_an_entry_whose_file_is_outside_the_tree(self):
        # the workers' copies keep only the tree apart: a file elsewhere is mutated in place by all of them at once
        outside = self._outside()
        r = self.run_batch(self._four_on(outside), "--isolate", "--shards", "4")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("entry 1", r.stderr)
        self.assertIn(outside, r.stderr)
        self.assertIn("--shards", r.stderr)
        with open(outside) as fh:
            self.assertEqual(fh.read(), "line0\nline1\nline2\nline3\n")      # nothing ran, so nothing was touched
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_shards_refuses_a_relative_file_that_climbs_out_of_the_tree(self):
        outside = self._outside()
        es = self._four_on(os.path.relpath(outside, self.repo))
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("entry 1", r.stderr)

    def test_shards_names_the_first_entry_that_is_not_in_the_tree(self):
        outside = self._outside()
        es = self.entries(survive=())
        es[3] = {"file": outside, "old": "line0", "new": "LINE0", "cmd": f"grep -q line0 {outside}"}
        r = self.run_batch(es, "--isolate", "--shards", "3")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("entry 4", r.stderr)
        self.assertNotIn("entry 1", r.stderr)

    def test_shards_refuses_an_entry_whose_file_is_in_an_ignored_directory(self):
        # --isolate links ignored directories to the real tree, so a mutant written there is shared by every worker
        self.write(".gitignore", "dist/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore dist")
        os.makedirs(os.path.join(self.repo, "dist"))
        self.write("dist/x.js", "line0\nline1\nline2\nline3\n")
        r = self.run_batch(self._four_on("dist/x.js"), "--isolate", "--shards", "4")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("entry 1", r.stderr)
        self.assertIn("dist/x.js", r.stderr)
        with open(os.path.join(self.repo, "dist", "x.js")) as fh:
            self.assertEqual(fh.read(), "line0\nline1\nline2\nline3\n")

    def test_the_serial_isolated_run_still_takes_a_file_outside_the_tree(self):
        # only --shards refuses it: the one process mutates the file one entry at a time and puts it back
        outside = self._outside()
        r = self.run_batch(self._four_on(outside), "--isolate")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (0, "4 caught, 0 survived, 0 not run"), r.stdout + r.stderr)

    def test_files_in_the_tree_still_shard_by_relative_path_absolute_path_subdirectory_and_untracked(self):
        os.makedirs(os.path.join(self.repo, "sub"))
        self.write("sub/a.txt", "alpha\n")
        self.git("add", "sub/a.txt")
        self.git("commit", "-q", "-m", "sub")
        self.write("new.txt", "fresh\n")                 # untracked, not ignored: copied into every worker's copy
        spec = self._spec([
            {"file": "../code.txt", "old": "line0", "new": "LINE0", "cmd": "grep -q line0 ../code.txt"},
            {"file": os.path.join(self.repo, "code.txt"), "old": "line1", "new": "LINE1", "cmd": "grep -q line1 ../code.txt"},
            {"file": "a.txt", "old": "alpha", "new": "ALPHA", "cmd": "grep -q alpha a.txt"},
            {"file": "../new.txt", "old": "fresh", "new": "STALE", "cmd": "grep -q fresh ../new.txt"}])
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "3", "--batch", spec], cwd=os.path.join(self.repo, "sub"),
                           text=True, capture_output=True, timeout=120)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (0, "4 caught, 0 survived, 0 not run"), r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("CAUGHT"), 4)

    def _git_shim(self, body):
        """A `git` in front of the real one on PATH: BODY (shell) runs first, then the real git. Returns the env to use."""
        shim = os.path.join(self.tmp.name, "gitshim")
        os.makedirs(shim, exist_ok=True)
        with open(os.path.join(shim, "git"), "w") as fh:
            fh.write(f'#!/bin/sh\n{body}\nexec {shutil.which("git")} "$@"\n')
        os.chmod(os.path.join(shim, "git"), 0o755)
        return {**os.environ, "PATH": shim + os.pathsep + os.environ["PATH"]}

    def _start_in_own_group(self, argv, env, scratch=None):
        env = {**env, "TMPDIR": scratch} if scratch else env
        return subprocess.Popen(argv, cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env=env, start_new_session=True)       # its own group: killpg(SIGINT) is a tty Ctrl-C

    def _wait_for(self, *paths, secs=30):
        deadline = time.time() + secs
        while time.time() < deadline and not all(os.path.exists(x) for x in paths):
            time.sleep(0.1)
        self.assertTrue(all(os.path.exists(x) for x in paths), f"never appeared: {paths}")

    def test_a_double_group_sigint_leaves_no_copy_and_no_scratch_directory_behind(self):
        # Ctrl-C reaches the parent and (same group) every worker, and the parent forwards SIGTERM on top: each worker is
        # signalled twice, and a second Ctrl-C makes it three. A slow `git worktree remove` holds every worker inside its
        # cleanup until the second signal lands, so that the order does not depend on timing.
        marker, removing = os.path.join(self.tmp.name, "started"), os.path.join(self.tmp.name, "removing")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}",
               "cmd": f"if grep -q LINE{i} code.txt; then touch {marker}{i}; sleep 60; fi"} for i in range(2)]
        # `trap '' INT`: the shim, its sleep and the real git ignore SIGINT, so that the second killpg cannot kill a worker's
        # own `git worktree remove` and leave it to another worker's prune: each worker's removal has to finish by itself
        env = self._git_shim(f'trap "" INT; case " $* " in *" worktree remove "*) touch {removing}; sleep 1;; esac')
        scratch = os.path.join(self.tmp.name, "scratch")
        os.makedirs(scratch)
        p = self._start_in_own_group([sys.executable, MUTATE, "--isolate", "--shards", "2", "--batch", self._spec(es)], env, scratch)
        self._wait_for(f"{marker}0", f"{marker}1")
        os.killpg(p.pid, signal.SIGINT)
        self._wait_for(removing)
        os.killpg(p.pid, signal.SIGINT)
        p.communicate(timeout=90)
        self.assertEqual(p.returncode, 130)
        self.assertEqual(self.git("worktree", "list").splitlines()[1:], [])      # a prunable entry is still listed
        self.assertEqual(os.listdir(scratch), [])
        wt = os.path.join(self.repo, ".git", "worktrees")
        self.assertEqual(os.listdir(wt) if os.path.isdir(wt) else [], [])

    def test_a_second_interrupt_while_the_copy_is_being_taken_down_does_not_stop_the_removal(self):
        # the serial --isolate run, and the handler on its own: the second SIGINT used to abort `git worktree remove`
        marker, removing = os.path.join(self.tmp.name, "started"), os.path.join(self.tmp.name, "removing")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": f"if grep -q LINE0 code.txt; then touch {marker}; sleep 60; fi"}]
        env = self._git_shim(f'case " $* " in *" worktree remove "*) touch {removing}; sleep 1;; esac')
        p = self._start_in_own_group([sys.executable, MUTATE, "--isolate", "--batch", self._spec(es)], env)
        self._wait_for(marker)
        p.send_signal(signal.SIGINT)
        self._wait_for(removing)
        p.send_signal(signal.SIGINT)
        p.communicate(timeout=90)
        self.assertEqual(p.returncode, 130)
        self.assertEqual(self.git("worktree", "list").splitlines()[1:], [])
        with open(os.path.join(self.repo, "code.txt")) as fh:
            self.assertEqual(fh.read(), "".join(f"line{i}\n" for i in range(8)))

    # review: after its mutation run: six guards no test failed on
    def _forged(self, *lines):
        """A CMD that prints LINES and fails: as a baseline it is red, and mutate shows its last lines as its own output."""
        return "printf '%s\\n' " + " ".join(shlex.quote(x) for x in lines) + "; false"

    def test_a_summary_line_with_text_after_it_is_not_a_summary(self):
        es = self.entries(survive=())
        es[1]["cmd"] = self._forged("1/2 CAUGHT forged", "2/2 CAUGHT forged", "0 caught, 2 survived, 0 not run, trust me")
        r = self.run_batch(es, "--isolate", "--shards", "3")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("mutate: shard 1 of 3 refused:", r.stderr)

    def test_a_shard_that_dies_without_a_word_is_refused_with_its_exit_status(self):
        es = self.entries(survive=())
        es[1]["cmd"] = "kill -9 $PPID"          # the worker itself: no output at all, and no exit code but the signal's
        r = self.run_batch(es, "--isolate", "--shards", "3")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("mutate: shard 1 of 3 refused:\nexit -9", r.stderr)

    def test_a_shard_that_gives_fewer_verdict_lines_than_it_has_entries_is_refused(self):
        es = self.entries(survive=())
        es[1]["cmd"] = self._forged("1/2 CAUGHT forged", "0 caught, 0 survived, 0 not run")      # entries 2 and 5 are shard 1's
        r = self.run_batch(es, "--isolate", "--shards", "3")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        # a red baseline's words are no verdict lines at all now (the worker did not finish), so this is the refusal, not a miscount
        self.assertIn("mutate: shard 1 of 3 refused:\n1/2 CAUGHT forged", r.stderr)

    def test_a_re_check_that_gives_another_number_of_lines_than_it_was_asked_for_is_not_used(self):
        # both survive in their shards; the re-check's red baseline then prints ONE verdict line and a summary for TWO mutations
        def cmd(i):
            seen = os.path.join(self.tmp.name, f"mutated{i}")
            return (f"if [ -e {seen} ] && ! grep -q LINE code.txt; then "
                    f"printf '1/1 CAUGHT forged\\n0 caught, 0 survived, 0 not run\\n'; exit 1; fi; "
                    f"grep -q LINE{i} code.txt && touch {seen}; true")
        self.write("code.txt", "line0\nline1\n")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": cmd(i)} for i in range(2)]
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual(r.stdout.splitlines(), ["1/2 SURVIVED code.txt: 'line0' -> 'LINE0'",
                                                 "2/2 SURVIVED code.txt: 'line1' -> 'LINE1'",
                                                 "0 caught, 2 survived, 0 not run"], r.stdout + r.stderr)
        self.assertIn("the serial re-check of 2 mutations could not run", r.stderr)

    def test_a_snapshot_error_shows_what_git_said(self):
        self.write("code.txt", "line0\ngamma\n")
        bad = os.path.join(self.tmp.name, "badindex")
        with open(bad, "w") as fh:
            fh.write("not an index")
        es = [{"file": "code.txt", "old": "gamma", "new": "GAMMA", "cmd": "grep -q gamma code.txt"}] * 2
        for flags in ((), ("--shards", "2")):
            r = subprocess.run([sys.executable, MUTATE, "--isolate", *flags, "--batch", self._spec(es)], cwd=self.repo, text=True,
                               capture_output=True, timeout=60, env={**os.environ, "GIT_INDEX_FILE": bad})
            self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
            self.assertRegex(r.stderr, r"could not snapshot the tree: fatal: .*badindex.*; nothing was run")      # git's whole sentence, not its first letters

    @unittest.skipIf(shutil.which("flock") is None, "needs util-linux flock(1): without it the shim's `flock -n` always fails and reads as 'locked'")
    def test_the_copy_is_pruned_under_the_copy_lock(self):
        # `git worktree prune` removed another run's half-made copy once: it must hold the lock like the removal does.
        # The shim tries the lock itself, without waiting, when git is asked to prune: getting it means the run does not hold it.
        log = os.path.join(self.tmp.name, "prunes")
        lock = os.path.join(self.repo, ".git", "mutate-isolate.lock")
        env = self._git_shim(f'case " $* " in *" worktree prune "*) if flock -n {lock} true; then echo unlocked >> {log}; else echo locked >> {log}; fi;; esac')
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": "grep -q line0 code.txt"}]
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--batch", self._spec(es)], cwd=self.repo, text=True,
                           capture_output=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(log) as fh:
            self.assertEqual(fh.read().split(), ["locked"])

    # review: fixes: the refusal's guards, and a link the copy keeps pointing at the real tree
    def _commit_link(self, name, target):
        os.symlink(target, os.path.join(self.repo, name))
        self.git("add", name)
        self.git("commit", "-q", "-m", f"link {name}")

    def _refused_and_untouched(self, r, entry, *files):
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn(f"entry {entry}", r.stderr)
        for rel, text in files:
            with open(os.path.join(self.repo, rel)) as fh:
                self.assertEqual(fh.read(), text, rel)       # nothing ran, so nothing was edited
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_shards_refuses_a_tracked_link_whose_absolute_target_is_in_the_tree(self):
        # the copy keeps such a link pointing at the REAL tree, so every worker would edit the real code.txt at once
        text = "".join(f"line{i}\n" for i in range(8))
        self._commit_link("abslink.txt", os.path.join(os.path.realpath(self.repo), "code.txt"))
        r = self.run_batch(self._four_on("abslink.txt"), "--isolate", "--shards", "2")
        self._refused_and_untouched(r, 1, ("code.txt", text))
        self.assertIn("symbolic link", r.stderr)

    def test_shards_refuses_a_file_reached_through_a_directory_link_with_an_absolute_target(self):
        os.makedirs(os.path.join(self.repo, "real"))
        self.write("real/a.txt", "line0\nline1\nline2\nline3\n")
        self.git("add", "real/a.txt")
        self.git("commit", "-q", "-m", "real")
        self._commit_link("via", os.path.join(os.path.realpath(self.repo), "real"))
        r = self.run_batch(self._four_on("via/a.txt"), "--isolate", "--shards", "2")
        self._refused_and_untouched(r, 1, ("real/a.txt", "line0\nline1\nline2\nline3\n"))

    def test_shards_takes_a_tracked_link_whose_relative_target_stays_in_the_tree(self):
        # the copy keeps a relative link relative, so it points into the copy's own tree
        self._commit_link("rellink.txt", "code.txt")
        es = [{"file": "rellink.txt", "old": f"line{i}", "new": f"LINE{i}", "id": f"r{i}", "cmd": f"grep -q line{i} rellink.txt"} for i in range(4)]
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (0, "4 caught, 0 survived, 0 not run"), r.stdout + r.stderr)
        with open(os.path.join(self.repo, "code.txt")) as fh:
            self.assertEqual(fh.read(), "".join(f"line{i}\n" for i in range(8)))

    def test_shards_refuses_a_tracked_link_that_points_out_of_the_tree(self):
        outside = self._outside()
        self._commit_link("outlink.txt", os.path.relpath(outside, self.repo))
        r = self.run_batch(self._four_on("outlink.txt"), "--isolate", "--shards", "2")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("entry 1", r.stderr)
        with open(outside) as fh:
            self.assertEqual(fh.read(), "line0\nline1\nline2\nline3\n")

    def test_a_refused_entry_is_refused_when_the_load_leaves_one_core_too(self):
        # the cap lowering n to 1 took the serial path before the refusal, so a busy box ran what a free one refuses
        for free in ("4", "1"):
            with unittest.mock.patch.dict(os.environ, {"MUTATE_FREE_CORES": free}):
                r = self.run_batch(self._four_on(self._outside()), "--isolate", "--shards", "2")
            self.assertEqual((r.returncode, r.stdout), (2, ""), free + r.stderr)
            self.assertIn("nothing was run", r.stderr)

    def test_a_batch_that_was_one_worker_anyway_still_runs_serially_on_an_entry_shards_would_refuse(self):
        # the refusal is for a load-lowered n, not for every n of 1; master ran these serially
        one = self._four_on(self._outside())[:1]
        for entries, shards in ((one, "4"), (self._four_on(self._outside()), "1")):
            with unittest.mock.patch.dict(os.environ, {"MUTATE_FREE_CORES": "64"}):
                r = self.run_batch(entries, "--isolate", "--shards", shards)
            self.assertNotIn("--shards cannot take", r.stderr)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("CAUGHT", r.stdout)

    def test_the_refusal_says_what_it_refuses(self):
        r = self.run_batch(self._four_on(self._outside()), "--isolate", "--shards", "2")
        self.assertIn("outside the working tree, ignored by git, or a symbolic link", r.stderr)
        self.assertIn("run it without --shards; nothing was run", r.stderr)

    def test_a_name_with_a_nul_in_it_is_not_refused_but_reported_not_run_by_the_worker(self):
        es = self.entries(survive=())
        es[1]["file"] = "co\u0000de.txt"
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertNotIn("--shards cannot take", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[1].split()[:2], ["2/6", "NOT-RUN"], r.stdout)
        self.assertEqual(r.stdout.splitlines()[-1], "5 caught, 0 survived, 1 not run")

    def test_a_sibling_directory_that_shares_the_trees_name_as_a_prefix_is_outside_it(self):
        sibling = os.path.join(self.tmp.name, "repo-x")
        os.makedirs(sibling)
        with open(os.path.join(sibling, "f.txt"), "w") as fh:
            fh.write("line0\nline1\nline2\nline3\n")
        r = self.run_batch(self._four_on("../repo-x/f.txt"), "--isolate", "--shards", "2")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("entry 1", r.stderr)
        with open(os.path.join(sibling, "f.txt")) as fh:
            self.assertEqual(fh.read(), "line0\nline1\nline2\nline3\n")

    def test_a_link_to_a_sibling_directory_that_shares_the_trees_name_as_a_prefix_points_out(self):
        # repo/sib.txt -> ../repo-x/f.txt: the path is in the tree, the file it resolves to is not
        sibling = os.path.join(self.tmp.name, "repo-x")
        os.makedirs(sibling)
        with open(os.path.join(sibling, "f.txt"), "w") as fh:
            fh.write("line0\nline1\nline2\nline3\n")
        self._commit_link("sib.txt", "../repo-x/f.txt")
        r = self.run_batch(self._four_on("sib.txt"), "--isolate", "--shards", "2")
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("entry 1", r.stderr)
        with open(os.path.join(sibling, "f.txt")) as fh:
            self.assertEqual(fh.read(), "line0\nline1\nline2\nline3\n")

    def test_a_tracked_file_whose_name_starts_with_a_dash_is_in_the_tree(self):
        self.write("-dash.txt", "line0\nline1\nline2\nline3\n")
        self.git("add", "--", "-dash.txt")
        self.git("commit", "-q", "-m", "dash")
        es = [{"file": "-dash.txt", "old": f"line{i}", "new": f"LINE{i}", "id": f"d{i}", "cmd": f"grep -q line{i} -- -dash.txt"} for i in range(4)]
        r = self.run_batch(es, "--isolate", "--shards", "2")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (0, "4 caught, 0 survived, 0 not run"), r.stdout + r.stderr)

    def test_the_ignore_check_runs_from_the_top_of_the_tree_not_from_where_mutate_was_started(self):
        # a path from the top, handed to git in a subdirectory, names a different (unignored) file there
        self.write(".gitignore", "/dist/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore /dist")
        os.makedirs(os.path.join(self.repo, "dist"))
        os.makedirs(os.path.join(self.repo, "sub"))
        self.write("dist/x.js", "line0\nline1\nline2\nline3\n")
        spec = self._spec(self._four_on("../dist/x.js"))
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "2", "--batch", spec], cwd=os.path.join(self.repo, "sub"),
                           text=True, capture_output=True, timeout=120)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("entry 1", r.stderr)

    def test_a_git_that_fails_on_the_ignore_check_is_not_a_yes(self):
        env = self._git_shim('case " $* " in *" check-ignore "*) echo "fatal: shim" >&2; exit 128;; esac')
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "2", "--batch", self._spec(self.entries(survive=()))],
                           cwd=self.repo, text=True, capture_output=True, timeout=120, env=env)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("entry 1", r.stderr)

    # the serial re-check: what it could not settle must not stand as the shards found it
    def _run_two_shards(self, entries, *flags, cache=None):
        """The batch under --shards 2 with cores to spare (a busy box must not lower it to the serial run), the verdict cache on when CACHE names its directory."""
        env = {k: v for k, v in os.environ.items() if k not in ("MUTBOX_WORKER", "MUTATE_VERDICT_CACHE")}
        env["MUTATE_FREE_CORES"] = "4"
        if cache:
            env["MUTATE_VERDICT_CACHE"] = cache
        return subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "2", *flags, "--batch", self._spec(entries)],
                              cwd=self.repo, text=True, capture_output=True, timeout=120, env=env)

    def _survivor_in_worker_zero_with_the_cache_on(self):
        """Entry 1 (shard worker 0) passes the first time its mutant runs and fails the second time, as _once_then_fail does,
        and counts its mutant runs in `runs`. The first unchanged run after the mutant has run once is the re-check's baseline:
        it copies the cache as the shards left it to `snap`. Returns (the run, the path of runs, the path of snap)."""
        cache, snap = os.path.join(self.tmp.name, "cache"), os.path.join(self.tmp.name, "cache-at-re-check")
        seen, runs = os.path.join(self.tmp.name, "seen0"), os.path.join(self.tmp.name, "mutant-runs")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if grep -q LINE0 code.txt; then echo run >> {runs}; if [ -e {seen} ]; then exit 1; fi; touch {seen}; exit 0; fi; "
                      f"if [ -e {seen} ] && [ ! -e {snap} ]; then cp -r {cache} {snap} 2>/dev/null || mkdir {snap}; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        return self._run_two_shards(es, cache=cache), runs, snap

    def test_a_survivor_of_shard_worker_zero_is_really_run_again_with_the_cache_on(self):
        r, runs, _ = self._survivor_in_worker_zero_with_the_cache_on()
        self.assertEqual(r.stdout.splitlines(), [
            "1/2 CAUGHT code.txt: 'line0' -> 'LINE0' (exit 1; serial re-check)",
            "2/2 CAUGHT code.txt: 'line1' -> 'LINE1' (exit 1)",
            "2 caught, 0 survived, 0 not run"], r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0)
        with open(runs) as fh:
            self.assertEqual(fh.read().split(), ["run", "run"])      # once in its shard, once alone: not read back from the cache

    def test_no_shard_worker_stores_a_survivor_not_even_worker_zero(self):
        r, _, snap = self._survivor_in_worker_zero_with_the_cache_on()
        self.assertTrue(os.path.isdir(snap), r.stdout + r.stderr)   # the re-check's baseline ran and saw the cache
        kinds = []
        for name in sorted(os.listdir(snap)):
            with open(os.path.join(snap, name)) as fh:
                kinds.append(json.load(fh)["kind"])
        self.assertEqual(kinds, ["CAUGHT"], "what the shards had stored when the re-check began")       # worker 1's catch, and nothing else

    def test_a_catch_by_timeout_is_not_caught_when_the_re_check_cannot_run(self):
        # entry 1 is killed at --timeout in its shard and entry 2 survives in its own; the re-check's baseline then finds the
        # marker entry 1's shard left and goes red
        seen, report = os.path.join(self.tmp.name, "mutated"), os.path.join(self.tmp.name, "r.sarif")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if [ -e {seen} ] && ! grep -q LINE0 code.txt; then exit 1; fi; "
                      f"if grep -q LINE0 code.txt; then touch {seen}; sleep 60; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "true"},
              {"file": "code.txt", "old": "line2", "new": "LINE2", "cmd": "grep -q line2 code.txt"}]
        r = self._run_two_shards(es, "--timeout", "4", "--report", report)
        self.assertEqual(r.stdout.splitlines(), [
            "1/3 UNRESOLVED code.txt: 'line0' -> 'LINE0' (exit 124; the serial re-check could not run)",   # only the timeout killed it, under load
            "2/3 SURVIVED code.txt: 'line1' -> 'LINE1'",                                                    # a survivor stays one
            "3/3 CAUGHT code.txt: 'line2' -> 'LINE2' (exit 1)",                                             # an ordinary catch was never re-checked
            "1 caught, 1 survived, 0 not run, 1 unresolved"], r.stdout + r.stderr)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)      # a gate that could not say caught must not pass
        self.assertTrue(r.stderr.startswith("mutate: the serial re-check of 2 mutations could not run; 1 caught only by the timeout is "
                                            "shown UNRESOLVED, the rest as the shards found them:\n"), r.stderr)
        with open(report) as fh:
            run = json.load(fh)["runs"][0]
        self.assertEqual(sorted(x["ruleId"] for x in run["results"]), ["bugbait/survived", "bugbait/unresolved"])
        self.assertEqual(run["properties"], {"caught": 1, "survived": 1, "notRun": 0, "unresolved": 1})

    def test_two_catches_by_timeout_the_re_check_could_not_run_are_said_in_the_plural(self):
        seen = os.path.join(self.tmp.name, "mutated")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}",
               "cmd": f"if [ -e {seen}{i} ] && ! grep -q LINE code.txt; then exit 1; fi; "
                      f"if grep -q LINE{i} code.txt; then touch {seen}{i}; sleep 60; fi; true"} for i in range(2)]
        r = self._run_two_shards(es, "--timeout", "4")
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (2, "0 caught, 0 survived, 0 not run, 2 unresolved"), r.stdout + r.stderr)
        self.assertIn("could not run; 2 caught only by the timeout are shown UNRESOLVED, the rest as the shards found them:\n", r.stderr)

    def _timeout_in_the_shard_then(self, alone):
        """Entry 1's mutant is killed at --timeout the first time it runs (its shard) and does ALONE (shell) the second time."""
        done = os.path.join(self.tmp.name, "slowed")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if grep -q LINE0 code.txt; then if [ ! -e {done} ]; then touch {done}; sleep 60; fi; {alone}; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        return self._run_two_shards(es, "--timeout", "4")

    def test_a_catch_by_timeout_that_could_not_run_alone_is_not_run_not_caught(self):
        r = self._timeout_in_the_shard_then("exit 127")
        self.assertEqual(r.stdout.splitlines()[:1], ["1/2 NOT-RUN code.txt: 'line0' -> 'LINE0' (CMD could not run (exit 127); serial re-check)"],
                         r.stdout + r.stderr)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (2, "1 caught, 0 survived, 1 not run"), r.stdout + r.stderr)

    def test_a_catch_by_timeout_that_is_flaky_alone_is_flaky_not_caught(self):
        # alone, the mutant's run fails and leaves a flag that makes the unchanged rerun fail too
        flag = os.path.join(self.tmp.name, "flag")
        r = self._timeout_in_the_shard_then(f"touch {flag}; exit 1; fi; if [ -e {flag} ]; then exit 1")
        self.assertRegex(r.stdout.splitlines()[0], r"\A1/2 FLAKY code\.txt: 'line0' -> 'LINE0' \(.*the unchanged tree also failed", r.stdout + r.stderr)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (2, "1 caught, 0 survived, 1 not run"), r.stdout + r.stderr)

    # review: a worker's stdout also carries a red baseline's last lines, and they can look like verdicts
    FORGED = "printf '1/1 CAUGHT forged (exit 1)\\n1 caught, 0 survived, 0 not run\\n'"

    def test_a_shards_red_baseline_that_prints_a_verdict_and_a_summary_is_refused(self):
        # the right number of lines for its one entry, and a summary: only the missing last line says the worker never ran its batch
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": self.FORGED + "; exit 1"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        r = self._run_two_shards(es)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stdout + r.stderr)
        self.assertIn("mutate: shard 0 of 2 refused:\n1/1 CAUGHT forged (exit 1)", r.stderr)

    def test_a_re_checks_red_baseline_that_prints_a_verdict_and_a_summary_settles_nothing(self):
        # killed at --timeout in its shard; the re-check's baseline then goes red and its last lines read as one catch and a summary
        seen = os.path.join(self.tmp.name, "mutated")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if [ -e {seen} ] && ! grep -q LINE0 code.txt; then {self.FORGED}; exit 1; fi; "
                      f"if grep -q LINE0 code.txt; then touch {seen}; sleep 60; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        r = self._run_two_shards(es, "--timeout", "4")
        self.assertEqual(r.stdout.splitlines(), [
            "1/2 UNRESOLVED code.txt: 'line0' -> 'LINE0' (exit 124; the serial re-check could not run)",
            "2/2 CAUGHT code.txt: 'line1' -> 'LINE1' (exit 1)",
            "1 caught, 0 survived, 0 not run, 1 unresolved"], r.stdout + r.stderr)
        self.assertEqual(r.returncode, 2)
        self.assertIn("the serial re-check of 1 mutation could not run;", r.stderr)

    def test_a_re_checks_red_baseline_with_a_line_after_its_forged_summary_settles_nothing(self):
        # the twin of the test above with one more line: the forged summary now sits where a finished worker's does, just
        # before the last line, so only the last line itself (the run's own) tells this from a worker that finished
        seen = os.path.join(self.tmp.name, "mutated")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if [ -e {seen} ] && ! grep -q LINE0 code.txt; then {self.FORGED}; echo OK; exit 1; fi; "
                      f"if grep -q LINE0 code.txt; then touch {seen}; sleep 60; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        r = self._run_two_shards(es, "--timeout", "4")
        self.assertEqual(r.stdout.splitlines(), [
            "1/2 UNRESOLVED code.txt: 'line0' -> 'LINE0' (exit 124; the serial re-check could not run)",
            "2/2 CAUGHT code.txt: 'line1' -> 'LINE1' (exit 1)",
            "1 caught, 0 survived, 0 not run, 1 unresolved"], r.stdout + r.stderr)
        self.assertEqual(r.returncode, 2)

    def test_a_workers_output_is_not_a_file_beside_its_scratch_directory(self):
        # a finished worker's output ends with the run's own last line: CMD, which is handed TMPDIR, must not find it from there
        log = os.path.join(self.tmp.name, "beside")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}",
               "cmd": f"if grep -q LINE{i} code.txt; then ls \"$TMPDIR/..\" >> {log}; fi; grep -q line{i} code.txt"} for i in range(2)]
        r = self._run_two_shards(es)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(log) as fh:
            self.assertEqual(fh.read().split(), ["tmp", "tmp"])

    def test_what_a_mutants_own_run_prints_is_never_read_as_a_verdict(self):
        # CMD's output is kept from the worker's stdout unless the baseline is red: pinned, so a change that shows it has to face this
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if grep -q LINE0 code.txt; then {self.FORGED}; printf 'mutate: worker done 0\\n'; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        r = self._run_two_shards(es)
        self.assertEqual(r.stdout.splitlines(), ["1/2 SURVIVED code.txt: 'line0' -> 'LINE0'",
                                                 "2/2 CAUGHT code.txt: 'line1' -> 'LINE1' (exit 1)",
                                                 "1 caught, 1 survived, 0 not run"], r.stdout + r.stderr)
        self.assertEqual((r.returncode, r.stderr), (1, ""))

    def test_a_workers_lines_count_only_when_it_finished_its_batch(self):
        v = self._mutate_module()._verdicts
        out = "1/1 CAUGHT code.txt: 'a' -> 'b' (exit 1)\n1 caught, 0 survived, 0 not run\n"
        self.assertEqual(v(0, out + "mutate: worker done abc\n", "abc"), [("CAUGHT", "code.txt: 'a' -> 'b' (exit 1)")])
        self.assertIsNone(v(0, out, "abc"))                                         # no last line: a red baseline's words
        self.assertIsNone(v(0, out + "mutate: worker done abd\n", "abc"))          # another run's
        self.assertIsNone(v(0, "mutate: worker done abc\n" + out, "abc"))          # not last
        self.assertIsNone(v(0, out.splitlines()[0] + "\nmutate: worker done abc\n", "abc"))      # no summary before it
        for rc in (3, 9, 130, -9):
            self.assertIsNone(v(rc, out + "mutate: worker done abc\n", "abc"), rc)   # not how a finished batch ends
        for rc in (1, 2):
            self.assertIsNotNone(v(rc, out + "mutate: worker done abc\n", "abc"), rc)

    def test_the_re_check_does_not_read_a_catch_a_shard_stored_in_the_same_run(self):
        # the same mutant in both shards: worker 0 passes it, worker 1 fails it only because it is worker 1 (a test disturbed by a
        # neighbour) and stores the catch. Worker 1 waits for worker 0's run to start, so worker 0 cannot have read the catch itself.
        cache, started = os.path.join(self.tmp.name, "cache"), os.path.join(self.tmp.name, "started")
        runs = os.path.join(self.tmp.name, "mutant-runs")
        cmd = (f"if grep -q LINE0 code.txt; then echo w$MUTBOX_WORKER >> {runs}; if [ \"$MUTBOX_WORKER\" = 1 ]; then "
               f"while [ ! -e {started} ]; do sleep 0.1; done; exit 1; fi; touch {started}; fi; true")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": cmd}] * 2
        r = self._run_two_shards(es, cache=cache)
        self.assertEqual(r.stdout.splitlines(), ["1/2 SURVIVED code.txt: 'line0' -> 'LINE0'",
                                                 "2/2 CAUGHT code.txt: 'line0' -> 'LINE0' (exit 1)",
                                                 "1 caught, 1 survived, 0 not run"], r.stdout + r.stderr)
        self.assertEqual(r.returncode, 1)
        with open(runs) as fh:
            self.assertEqual(sorted(fh.read().split()), ["w0", "w0", "w1"])      # each shard once, and the re-check alone

    def test_a_catch_by_timeout_that_no_test_covers_alone_is_no_coverage_not_caught(self):
        # test_g reaches h() only as worker 1, so entry 2 hangs in its shard and has no test on its line in the re-check (worker 0)
        self.write("price.py", "def f(x):\n    return x + 1\ndef h(x):\n    return x + 7\n")
        os.makedirs(os.path.join(self.repo, "tests"))
        self.write("tests/__init__.py", "")
        self.write("tests/test_p.py", "import os, unittest, price\n"
                   "class T(unittest.TestCase):\n"
                   "    def test_f(self):\n        self.assertEqual(price.f(1), 2)\n"
                   "    def test_g(self):\n        if os.environ.get('MUTBOX_WORKER') == '1':\n            price.h(1)\n")
        self.git("add", "price.py", "tests")
        self.git("commit", "-q", "-m", "py")
        es = [{"file": "price.py", "old": "x + 1", "new": "x + 2"},
              {"file": "price.py", "old": "x + 7", "new": "x + __import__('time').sleep(60)"}]
        env = {k: v for k, v in os.environ.items() if k not in ("MUTBOX_WORKER", "MUTATE_VERDICT_CACHE")}
        env["MUTATE_FREE_CORES"] = "4"
        r = subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "2", "--timeout", "8", "--batch", self._spec(es), "--",
                            sys.executable, "-m", "unittest", "tests.test_p"], cwd=self.repo, text=True, capture_output=True, timeout=120, env=env)
        lines = r.stdout.splitlines()
        self.assertRegex(lines[1], r"\A2/2 NO-COVERAGE price\.py.* \(no test module executed line 4; not run; serial re-check\)\Z", r.stdout + r.stderr)
        self.assertEqual((r.returncode, lines[-1]), (1, "1 caught, 1 survived, 0 not run"), r.stdout + r.stderr)

    def _survivor_in_the_shard_then(self, alone):
        """Entry 1's mutant passes the first time it runs (its shard) and does ALONE (shell) the second time."""
        seen = os.path.join(self.tmp.name, "seen")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if grep -q LINE0 code.txt; then if [ ! -e {seen} ]; then touch {seen}; exit 0; fi; {alone}; fi; true"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        return self._run_two_shards(es)

    def test_a_survivor_that_could_not_run_alone_is_not_run_not_survived(self):
        # the pass was under load, which is what the re-check distrusts, and the run alone judged nothing: say that, not SURVIVED
        r = self._survivor_in_the_shard_then("exit 127")
        self.assertEqual(r.stdout.splitlines()[:1], ["1/2 NOT-RUN code.txt: 'line0' -> 'LINE0' (CMD could not run (exit 127); serial re-check)"],
                         r.stdout + r.stderr)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (2, "1 caught, 0 survived, 1 not run"), r.stdout + r.stderr)

    def test_a_survivor_that_is_flaky_alone_is_flaky_not_survived(self):
        flag = os.path.join(self.tmp.name, "flag")
        r = self._survivor_in_the_shard_then(f"touch {flag}; exit 1; fi; if [ -e {flag} ]; then exit 1")
        self.assertRegex(r.stdout.splitlines()[0], r"\A1/2 FLAKY code\.txt: 'line0' -> 'LINE0' \(.*the unchanged tree also failed.*; serial re-check\)\Z",
                         r.stdout + r.stderr)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (2, "1 caught, 0 survived, 1 not run"), r.stdout + r.stderr)

    def test_the_re_check_runs_a_survivor_the_cache_already_held(self):
        # a plain run stores the SURVIVED; the shards then read it back, and the re-check must run it, not read it a second time
        cache, runs = os.path.join(self.tmp.name, "cache"), os.path.join(self.tmp.name, "mutant-runs")
        es = [{"file": "code.txt", "old": "line0", "new": "LINE0",
               "cmd": f"if grep -q LINE0 code.txt; then echo run >> {runs}; test $(wc -l < {runs}) -lt 2; fi"},
              {"file": "code.txt", "old": "line1", "new": "LINE1", "cmd": "grep -q line1 code.txt"}]
        env = {**{k: v for k, v in os.environ.items() if k != "MUTBOX_WORKER"}, "MUTATE_VERDICT_CACHE": cache}
        plain = subprocess.run([sys.executable, MUTATE, "--isolate", "--batch", self._spec(es)], cwd=self.repo, text=True,
                               capture_output=True, timeout=120, env=env)
        self.assertEqual(plain.stdout.splitlines()[0], "1/2 SURVIVED code.txt: 'line0' -> 'LINE0'", plain.stdout + plain.stderr)
        r = self._run_two_shards(es, cache=cache)
        self.assertEqual(r.stdout.splitlines(), [
            "1/2 CAUGHT code.txt: 'line0' -> 'LINE0' (exit 1; serial re-check)",
            "2/2 CAUGHT code.txt: 'line1' -> 'LINE1' (exit 1; cached)",
            "2 caught, 0 survived, 0 not run"], r.stdout + r.stderr)
        with open(runs) as fh:
            self.assertEqual(fh.read().split(), ["run", "run"])      # the plain run and the re-check; the shard read the cache

    def test_the_mark_that_tells_a_shard_from_the_re_check_never_reaches_cmd(self):
        # CMD sees MUTBOX_WORKER (it is for CMD) and nothing of the mark: a mutate that CMD starts is a plain run again
        log = os.path.join(self.tmp.name, "seen-by-cmd")
        es = [{"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}",
               "cmd": f"echo w$MUTBOX_WORKER:${{MUTATE_SHARD_ROLE-unset}} >> {log}; true"} for i in range(2)]
        r = self._run_two_shards(es)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (1, "0 caught, 2 survived, 0 not run"), r.stdout + r.stderr)
        with open(log) as fh:
            seen = fh.read().split()
        # two shards (a baseline and a mutant each), then the re-check as worker 0 (one baseline of the one command, two mutants)
        self.assertEqual(sorted(seen), ["w0:unset"] * 5 + ["w1:unset"] * 2, seen)

    def _spec(self, entries):
        spec = os.path.join(self.tmp.name, "c.json")
        with open(spec, "w") as fh:
            json.dump(entries, fh)
        return spec


class MutateLimits(unittest.TestCase):
    """--limits: a real batch had 30+ entries, several on one line, and a test command that
    ran the whole suite per mutation. With --limits, --check and --batch refuse such a batch before anything runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = os.path.join(self.tmp.name, "code.txt")
        self.log = os.path.join(self.tmp.name, "runs.log")
        self.spec = os.path.join(self.tmp.name, "batch.json")
        self.text = "".join(f"line{i:02d} = {i}\n" for i in range(1, 25))
        with open(self.f, "w") as fh:
            fh.write(self.text)

    def entries(self, n):
        return [{"file": self.f, "old": f"line{i:02d}", "new": f"LINE{i:02d}"} for i in range(1, n + 1)]

    def run_mutate(self, entries, *args, cwd=None):
        with open(self.spec, "w") as fh:
            json.dump(entries, fh)
        return subprocess.run([sys.executable, MUTATE, *args], text=True, capture_output=True, timeout=60, cwd=cwd or self.tmp.name)

    def runs(self):
        if not os.path.exists(self.log):
            return ""
        with open(self.log) as fh:
            return fh.read()

    def logged(self, script="true"):
        return f"echo run >> {self.log}; {script}"

    def test_check_with_limits_refuses_a_19th_entry_and_names_the_cap(self):
        r = self.run_mutate(self.entries(19), "--check", self.spec, "--limits")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[1] for l in lines[:19]], ["OK"] * 18 + ["BAD"], r.stdout)
        self.assertEqual(lines[18], f"19/19 BAD {self.f}: 'line19' (--limits: more than 18 entries)")
        self.assertEqual(lines[-1], "18 ok, 1 bad")

    def test_check_without_limits_takes_the_same_19_entries(self):
        r = self.run_mutate(self.entries(19), "--check", self.spec)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "19 ok, 0 bad")

    def test_check_with_limits_takes_18_entries(self):
        r = self.run_mutate(self.entries(18), "--check", self.spec, "--limits")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_check_with_limits_refuses_a_second_entry_on_the_same_line(self):
        es = [{"file": self.f, "old": "line01", "new": "LINE01"}, {"file": self.f, "old": "= 1\n", "new": "= 2\n", "id": "m2"},
              {"file": self.f, "old": "line02", "new": "LINE02"}]
        r = self.run_mutate(es, "--check", self.spec, "--limits")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            f"1/3 OK {self.f}: 'line01'",
            f"2/3 BAD [m2] {self.f}: '= 1\\n' (--limits: on the same line as entry 1 ({self.f}:1); one entry per line)",
            f"3/3 OK {self.f}: 'line02'",
            "2 ok, 1 bad"])

    def test_the_same_line_is_judged_by_the_real_path_of_the_file(self):
        link = os.path.join(self.tmp.name, "link.txt")
        os.symlink(self.f, link)
        es = [{"file": self.f, "old": "line03", "new": "x"}, {"file": link, "old": "= 3\n", "new": "= 4\n"}]
        r = self.run_mutate(es, "--check", self.spec, "--limits")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("on the same line as entry 1", r.stdout.splitlines()[1])

    def test_an_old_that_starts_with_a_newline_starts_on_the_line_that_newline_ends(self):
        es = [{"file": self.f, "old": "line01", "new": "LINE01"}, {"file": self.f, "old": "\nline02 = 2", "new": "\nline02 = 3"}]
        r = self.run_mutate(es, "--check", self.spec, "--limits")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("on the same line as entry 1", r.stdout.splitlines()[1])

    def test_check_with_limits_takes_entries_whose_spans_only_overlap(self):
        # a multi-line OLD starting on line 1, and an entry starting on line 2: the start lines differ
        es = [{"file": self.f, "old": "line01 = 1\nline02", "new": "x"}, {"file": self.f, "old": "= 2\n", "new": "= 3\n"}]
        r = self.run_mutate(es, "--check", self.spec, "--limits")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "2 ok, 0 bad")

    def test_check_without_limits_takes_two_entries_on_one_line(self):
        es = [{"file": self.f, "old": "line01", "new": "LINE01"}, {"file": self.f, "old": "= 1\n", "new": "= 2\n"}]
        r = self.run_mutate(es, "--check", self.spec)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_check_with_limits_refuses_an_entry_whose_command_runs_the_full_suite(self):
        es = self.entries(2)
        es[1]["cmd"] = "python3 tests/run_all.py"
        r = self.run_mutate(es, "--check", self.spec, "--limits")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[1], f"2/2 BAD {self.f}: 'line02' (--limits: its test command runs the full suite "
                                                   "(tests/run_all.py without --only); scope it to the module under test)")

    def check_limits_cmd(self, cmd):
        es = self.entries(2)
        es[1]["cmd"] = cmd
        return self.run_mutate(es, "--check", self.spec, "--limits")

    def test_check_with_limits_takes_discover_scoped_by_a_plain_pattern(self):
        for cmd in ("python3 -B -m unittest discover -s tests -p test_a.py",
                    "python3 -m unittest discover -s tests --pattern test_a.py",
                    "python3 -m unittest discover -s tests --pattern=test_a.py",
                    "python3 -m unittest discover -s tests -ptest_a.py",
                    "python3 -m unittest discover -s tests -p 'test_*.py' -p test_a.py"):      # the last -p is the one that counts
            with self.subTest(cmd=cmd):
                r = self.check_limits_cmd(cmd)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_check_with_limits_refuses_discover_without_a_plain_pattern(self):
        for cmd in ("python3 -m unittest discover -s tests",
                    "python3 -m unittest discover -s tests -p 'test_*.py'",
                    "python3 -m unittest discover -s tests --pattern=test_?.py",
                    "python3 -m unittest discover -s tests -p 'test_[ab].py'",
                    "python3 -m unittest discover -s tests -p 'test_[a.py'",
                    "python3 -m unittest discover -s tests -p test_a.py -p 'test_*.py'",      # the last -p is the one that counts
                    "python3 -m unittest discover -s tests -p",
                    "python3 -m unittest discover"):
            with self.subTest(cmd=cmd):
                r = self.check_limits_cmd(cmd)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("python -m unittest with no test names", r.stdout)

    def test_check_with_limits_judges_the_batch_command_after_the_separator_and_never_runs_it(self):
        marker = os.path.join(self.tmp.name, "ran")
        r = self.run_mutate(self.entries(2), "--check", self.spec, "--limits", "--", "sh", "-c", f"touch {marker}; npm test")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual([l.split()[1] for l in r.stdout.splitlines()[:2]], ["BAD", "BAD"], r.stdout)
        self.assertIn("(npm test with no test file)", r.stdout)
        self.assertFalse(os.path.exists(marker))
        r = self.run_mutate(self.entries(2), "--check", self.spec, "--limits", "--", "sh", "-c", f"touch {marker}; npm test -- a.test.js")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(marker))

    def test_limits_is_refused_outside_check_and_batch(self):
        r = subprocess.run([sys.executable, MUTATE, "--limits", self.f, "line01", "x", "--", "true"], text=True, capture_output=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("--limits works with --check FILE.json or --batch FILE.json only", r.stderr)

    def assert_refused_before_anything_ran(self, r, entry_text):
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("mutate: --limits refuses the batch: ", r.stderr)
        self.assertIn(entry_text, r.stderr)
        self.assertTrue(r.stderr.rstrip().endswith("; nothing was run"), r.stderr)
        self.assertEqual(self.runs(), "")          # not even the baseline
        with open(self.f) as fh:
            self.assertEqual(fh.read(), self.text)

    def test_batch_with_limits_refuses_19_entries_before_the_baseline(self):
        r = self.run_mutate(self.entries(19), "--batch", self.spec, "--limits", "--", "sh", "-c", self.logged())
        self.assert_refused_before_anything_ran(r, "entry 19: --limits: more than 18 entries")

    def test_batch_with_limits_refuses_two_entries_on_one_line(self):
        es = [{"file": self.f, "old": "line01", "new": "LINE01"}, {"file": self.f, "old": "= 1\n", "new": "= 2\n"}]
        r = self.run_mutate(es, "--batch", self.spec, "--limits", "--", "sh", "-c", self.logged())
        self.assert_refused_before_anything_ran(r, "entry 2: --limits: on the same line as entry 1")

    def test_batch_with_limits_refuses_an_entry_that_runs_the_full_suite(self):
        es = self.entries(2)
        es[1]["cmd"] = self.logged("python3 tests/run_all.py")
        r = self.run_mutate(es, "--batch", self.spec, "--limits", "--", "sh", "-c", self.logged())
        self.assert_refused_before_anything_ran(r, "entry 2: --limits: its test command runs the full suite")

    def test_batch_without_limits_runs_the_same_19_entries(self):
        r = self.run_mutate(self.entries(19), "--batch", self.spec, "--", "sh", "-c", self.logged())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "0 caught, 19 survived, 0 not run")

    def test_batch_with_limits_runs_entries_whose_spans_only_overlap(self):
        es = [{"file": self.f, "old": "line01 = 1\nline02", "new": "x"}, {"file": self.f, "old": "= 2\n", "new": "= 3\n"}]
        r = self.run_mutate(es, "--batch", self.spec, "--limits", "--", "sh", "-c", self.logged(f"grep -q 'line02 = 2' {self.f}"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "2 caught, 0 survived, 0 not run")

    def test_isolated_shards_with_limits_refuse_before_any_copy_is_made(self):
        repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(repo)
        git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(git + ["init", "-q"], check=True)
        shutil.copy(self.f, os.path.join(repo, "code.txt"))
        subprocess.run(git + ["add", "code.txt"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "one"], check=True)
        es = [dict(e, file="code.txt") for e in self.entries(19)]
        before = set(os.listdir(tempfile.gettempdir()))
        r = self.run_mutate(es, "--isolate", "--shards", "2", "--batch", self.spec, "--limits", "--", "sh", "-c", self.logged(), cwd=repo)
        self.assert_refused_before_anything_ran(r, "entry 19: --limits: more than 18 entries")
        self.assertEqual(len(subprocess.run(git + ["worktree", "list"], capture_output=True, text=True).stdout.splitlines()), 1)
        made = [d for d in set(os.listdir(tempfile.gettempdir())) - before if d.startswith(("mutate-isolate-", "mutate-shards-"))]
        self.assertEqual(made, [])
        r = self.run_mutate(es[:2], "--isolate", "--batch", self.spec, "--limits", "--", "sh", "-c", self.logged(), cwd=repo)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)    # under the cap the isolated batch runs (the workers get no --limits)


def _load_mutate():
    import importlib.machinery, importlib.util
    loader = importlib.machinery.SourceFileLoader("mutate_mod", MUTATE)
    spec = importlib.util.spec_from_loader("mutate_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


LIB = """\
CONST = 41

# a note about f, which nothing runs
def f(x):
    return x + 1


def g(x):
    return x * 2


def h(x):
    return x - 1
"""

CLI = """\
import sys


def k():
    return 7


if __name__ == "__main__":
    sys.exit(0 if k() == 7 else 1)
"""

TEST_MODULE = """\
import os, subprocess, sys, unittest
from pkg import lib


def log(name):
    pkg = os.path.dirname(os.path.abspath(lib.__file__))
    mutated = False
    for f in sorted(os.listdir(pkg)):
        if os.path.isfile(os.path.join(pkg, f)):
            with open(os.path.join(pkg, f)) as fh:
                mutated = mutated or "#MUT" in fh.read()
    with open(os.path.join(os.path.dirname(pkg), "runs.log"), "a") as fh:
        fh.write(name + (" M" if mutated else " -") + "\\n")


class T(unittest.TestCase):
    def test_it(self):
        log(__name__)
        BODY
"""


class MutateCoverageMap(unittest.TestCase):
    """for a Python FILE and a CMD of the shape [VAR=val] python3 -m unittest NAME..., a mutation runs only the
    NAMEs whose tests executed a line of OLD; a line that no test ran is NO-COVERAGE (a survivor) and runs nothing. Each test module logs
    its name to runs.log, with M when it ran against a mutated file in pkg/ (a mutation's NEW carries #MUT), so the log shows which ran."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        for d in ("pkg", "tests"):
            os.makedirs(os.path.join(self.root, d))
            self.write(f"{d}/__init__.py", "")
        self.write("pkg/lib.py", LIB)
        self.write("pkg/cli.py", CLI)
        self.write("pkg/other.py", "def z():\n    return 1\n")
        self.write("tests/test_a.py", TEST_MODULE.replace("BODY", "self.assertEqual(lib.f(1), 2)"))
        self.write("tests/test_b.py", TEST_MODULE.replace("BODY", "self.assertEqual(lib.g(2), 4)"))
        self.write("tests/test_c.py", TEST_MODULE.replace(
            "BODY", "self.assertEqual(subprocess.run([sys.executable, 'pkg/cli.py']).returncode, 0)"))
        self.cmd = "python3 -m unittest tests.test_a tests.test_b"

    def write(self, rel, text):
        with open(os.path.join(self.root, rel), "w") as fh:
            fh.write(text)

    def run_batch(self, entries, *flags, cmd=None, argv=None):
        spec = os.path.join(self.root, "b.json")
        with open(spec, "w") as fh:
            json.dump(entries, fh)
        return subprocess.run([sys.executable, MUTATE, *flags, "--batch", spec, "--", *(argv or ["sh", "-c", cmd or self.cmd])],
                              cwd=self.root, text=True, capture_output=True, timeout=120)

    def mutated_runs(self):
        """The test modules that ran against a mutated file, in order."""
        with open(os.path.join(self.root, "runs.log")) as fh:
            return [l.split()[0] for l in fh.read().splitlines() if l.endswith(" M")]

    def lib(self):
        with open(os.path.join(self.root, "pkg/lib.py")) as fh:
            return fh.read()

    def test_a_mutation_in_f_runs_only_the_module_that_ran_f(self):
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x + 1", "new": "return x + 2 #MUT"}])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[-2:], ["1/1 CAUGHT pkg/lib.py: 'return x + 1' -> 'return x + 2 #MUT' (exit 1)",
                                                      "1 caught, 0 survived, 0 not run"])
        self.assertEqual(self.mutated_runs(), ["tests.test_a"])
        self.assertEqual(self.lib(), LIB)

    def test_a_line_no_test_ran_is_no_coverage_a_survivor_and_runs_nothing(self):
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x - 1", "new": "return x + 1 #MUT"}])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            "1/1 NO-COVERAGE pkg/lib.py: 'return x - 1' -> 'return x + 1 #MUT' (no test module executed line 13; not run)",
            "0 caught, 1 survived, 0 not run"])
        self.assertEqual(self.mutated_runs(), [])
        self.assertEqual(self.lib(), LIB)

    def test_no_coverage_keeps_its_id_and_label(self):
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x - 1", "new": "return x + 1 #MUT", "id": "m2", "label": "h"},
                            {"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 3 #MUT"}])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[0],
                         "1/2 NO-COVERAGE [m2 h] pkg/lib.py: 'return x - 1' -> 'return x + 1 #MUT' (no test module executed line 13; not run)")
        self.assertEqual(r.stdout.splitlines()[-1], "1 caught, 1 survived, 0 not run")
        self.assertEqual(self.mutated_runs(), ["tests.test_b"])

    def assert_full_cmd(self, entry, *flags, cmd=None, want=("tests.test_a", "tests.test_b")):
        r = self.run_batch([entry], *flags, cmd=cmd)
        self.assertNotIn("NO-COVERAGE", r.stdout, r.stderr)
        self.assertEqual(self.mutated_runs(), list(want), r.stdout + r.stderr)
        return r

    def test_an_import_time_line_runs_the_full_cmd(self):
        self.assert_full_cmd({"file": "pkg/lib.py", "old": "CONST = 41", "new": "CONST = 42 #MUT"})

    def test_a_file_the_map_never_saw_runs_the_full_cmd(self):
        self.assert_full_cmd({"file": "pkg/other.py", "old": "return 1", "new": "return 2 #MUT"})

    def test_an_old_with_no_executable_line_runs_the_full_cmd(self):
        self.assert_full_cmd({"file": "pkg/lib.py", "old": "# a note about f", "new": "# a note #MUT"})

    def test_no_coverage_map_runs_the_full_cmd(self):
        r = self.assert_full_cmd({"file": "pkg/lib.py", "old": "return x - 1", "new": "return x + 1 #MUT"}, "--no-coverage-map")
        self.assertEqual((r.returncode, r.stdout.splitlines()[0].split()[1]), (1, "SURVIVED"))

    def test_no_coverage_map_is_refused_without_batch(self):
        r = subprocess.run([sys.executable, MUTATE, "--no-coverage-map", "pkg/lib.py", "x", "y", "--", "true"], cwd=self.root,
                           text=True, capture_output=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.assertIn("--no-coverage-map works with --batch FILE.json only", r.stderr)

    def test_a_failed_trace_run_runs_the_full_cmd_and_says_so(self):
        # test_b fails on its second run only: the baseline (run 1) passes, the traced run (run 2) fails
        count = os.path.join(self.root, "count")
        self.write("tests/test_b.py", TEST_MODULE.replace("BODY", f"""open({count!r}, "a").write("x")
        self.assertNotEqual(len(open({count!r}).read()), 2)"""))
        r = self.assert_full_cmd({"file": "pkg/lib.py", "old": "return x - 1", "new": "return x + 1 #MUT"})
        self.assertIn(f"mutate: the coverage run of {self.cmd} failed (", r.stderr)
        self.assertIn("; its entries run the whole CMD", r.stderr)

    def test_a_var_prefix_is_kept_and_the_map_still_builds(self):
        os.rename(os.path.join(self.root, "tests", "__init__.py"), os.path.join(self.root, "init.bak"))
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x + 1", "new": "return x + 2 #MUT"}],
                           cmd="PYTHONPATH=tests python3 -m unittest test_a test_b")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["test_a"])

    def test_the_sitecustomize_the_traced_run_shadows_still_runs(self):
        os.makedirs(os.path.join(self.root, "site"))
        self.write("site/sitecustomize.py", "import builtins\nbuiltins.SITE_RAN = True\n")
        self.write("tests/test_a.py", TEST_MODULE.replace("BODY", "import builtins; self.assertTrue(builtins.SITE_RAN); self.assertEqual(lib.f(1), 2)"))
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x + 1", "new": "return x + 2 #MUT"}],
                           cmd="PYTHONPATH=site python3 -m unittest tests.test_a tests.test_b")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
        self.assertEqual(self.mutated_runs(), ["tests.test_a"])

    def test_a_line_two_test_modules_run_selects_both(self):
        # test_a calls f and checks nothing; test_b checks it: a line the first test ran must still be recorded for the second
        self.write("tests/test_a.py", TEST_MODULE.replace("BODY", "lib.f(1)"))
        self.write("tests/test_b.py", TEST_MODULE.replace("BODY", "self.assertEqual(lib.f(2), 3)"))
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x + 1", "new": "return x + 2 #MUT"}])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_a", "tests.test_b"])

    def test_a_line_run_only_in_a_child_python_selects_the_test_that_started_it(self):
        r = self.run_batch([{"file": "pkg/cli.py", "old": "return 7", "new": "return 8 #MUT"}],
                           cmd="python3 -m unittest tests.test_a tests.test_b tests.test_c")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_c"], r.stdout)


    # the inputs the first tests left out
    def test_all_selects_the_modules_that_ran_any_occurrence(self):
        # "return x" is in f (test_a), g (test_b) and h (no test): with all, every occurrence's line counts, not only f's
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x", "new": "return nope #MUT", "all": True}])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_a", "tests.test_b"], r.stdout)
        self.assertEqual(self.lib(), LIB)

    def test_an_argv_command_is_traced_and_rebuilt_as_argv(self):
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 3 #MUT"}],
                           argv=["python3", "-m", "unittest", "tests.test_a", "tests.test_b"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_b"], r.stdout)

    def test_a_python_script_without_a_py_suffix_is_traced_by_its_shebang(self):
        self.write("pkg/tool", "#!/usr/bin/env python3\nimport sys\n\n\ndef k():\n    return 7\n\n\nsys.exit(0 if k() == 7 else 1)\n")
        self.write("tests/test_d.py", TEST_MODULE.replace(
            "BODY", "self.assertEqual(subprocess.run([sys.executable, 'pkg/tool']).returncode, 0)"))
        r = self.run_batch([{"file": "pkg/tool", "old": "return 7", "new": "return 8 #MUT"}],
                           cmd="python3 -m unittest tests.test_a tests.test_b tests.test_d")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_d"], r.stdout)

    def test_class_and_method_names_select_by_their_module(self):
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 3 #MUT"}],
                           cmd="python3 -m unittest tests.test_a.T tests.test_b.T.test_it")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_b"], r.stdout)

    def test_a_line_run_only_by_modules_the_cmd_does_not_name_runs_the_whole_cmd(self):
        # the map saw the line run, but by no NAME in the CMD: an empty selection would run nothing, so the whole CMD runs
        import types
        mod = _load_mutate()
        path = os.path.join(self.root, "pkg/lib.py")
        data = open(path, "rb").read()
        line = data[:data.index(b"return x + 1")].count(b"\n") + 1
        m = types.SimpleNamespace(file=path, old="return x + 1", all=False, line=None)
        shape = ([], "python3", ["tests.test_a", "tests.test_b"], True, "unittest", [])
        cov = {"tests.elsewhere": {os.path.realpath(path): {line}}}
        self.assertEqual(mod._select(m, data, shape, cov), (None, None))

    def test_shell_syntax_anywhere_in_an_sh_c_cmd_gets_no_coverage_map(self):
        # a VAR value the shell would expand ($HOME, ~, a glob, a backtick) or a second line cannot be rebuilt as the same
        # command, so the shape is refused and the entry runs the whole CMD
        mod = _load_mutate()
        for s in ("FOO=$HOME python3 -m unittest tests.test_a", "FOO=~ python3 -m unittest tests.test_a",
                  "FOO=`date` python3 -m unittest tests.test_a", "FOO=a* python3 -m unittest tests.test_a",
                  "python3 -m unittest tests.test_a\npython3 -m unittest tests.test_b"):
            with self.subTest(s=s):
                self.assertIsNone(mod._cmd_shape(["sh", "-c", s]))
        self.assertIsNotNone(mod._cmd_shape(["sh", "-c", "FOO=bar python3 -m unittest tests.test_a"]))

    def test_a_chained_cmd_or_an_option_or_discover_gets_no_coverage_map(self):
        # a second command, a redirect, an option or discover cannot be rebuilt as the same narrower command
        mod = _load_mutate()
        for s in ("python3 -m unittest tests.test_a && echo x", "python3 -m unittest tests.test_a ; true",
                  "python3 -m unittest tests.test_a | tee out", "python3 -m unittest tests.test_a > out",
                  "python3 -m unittest -k name tests.test_a", "python3 -m unittest discover", "python3 -m unittest 'tests.test_a"):
            with self.subTest(s=s):
                self.assertIsNone(mod._cmd_shape(["sh", "-c", s]))
        self.assertIsNone(mod._cmd_shape(["python3", "-m", "unittest", "-k", "name", "tests.test_a"]))
        # the options that only change reporting or stop at the first failure are kept in the narrowed command
        for flag in ("-f", "-v", "-q", "-b", "--failfast"):
            with self.subTest(flag=flag):
                shape = mod._cmd_shape(["python3", "-m", "unittest", flag, "tests.test_a"])
                self.assertIsNotNone(shape)
                self.assertEqual(mod._rebuild(shape, ["tests.test_a.T.test_x"]), ["python3", "-m", "unittest", flag, "tests.test_a.T.test_x"])

    def test_pytest_shapes(self):
        mod = _load_mutate()
        ok = ("python3 -m pytest tests/test_a.py", "python3 -m pytest -q -x tests/test_a.py::test_it tests",
              "python3 -m pytest --noconftest --doctest-modules tests",
              "python3 -m pytest --tb=short tests", "FOO=bar python3 -m pytest tests")
        for s in ok:
            with self.subTest(s=s):
                shape = mod._cmd_shape(["sh", "-c", s])
                self.assertIsNotNone(shape)
                self.assertEqual(shape[4], "pytest")
        bad = ("python3 -m pytest", "python3 -m pytest -q", "python3 -m pytest -k fast tests", "python3 -m pytest -n 2 tests",
               "python3 -m pytest -p no:cacheprovider tests", "python3 -m pytest --pyargs pkg", "python3 -m pytest --lf tests",
               "python3 -m pytest tests && true", "python3 -m pytest tests/test_a.py::test[x]", "python3 -m pytest -- tests",
               "python3 -m pytest --cov=pkg tests", "python3 -m pytest --cov-fail-under=90 tests")
        for s in bad:
            with self.subTest(s=s):
                self.assertIsNone(mod._cmd_shape(["sh", "-c", s]))
        shape = mod._cmd_shape(["python3", "-m", "pytest", "-q", "--tb=short", "a.py", "b.py"])
        self.assertEqual((shape[2], shape[5]), (["a.py", "b.py"], ["-q", "--tb=short"]))
        self.assertEqual(mod._rebuild(shape, ["b.py"]), ["python3", "-m", "pytest", "-q", "--tb=short", "b.py"])

    def test_a_package_name_selects_the_test_modules_under_it(self):
        os.makedirs(os.path.join(self.root, "tests", "sub"))
        self.write("tests/sub/__init__.py", "from tests.sub.test_x import T  # noqa: F401\n")
        self.write("tests/sub/test_x.py", TEST_MODULE.replace("BODY", "self.assertEqual(lib.f(1), 2)"))
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x + 1", "new": "return x + 2 #MUT"}],
                           cmd="python3 -m unittest tests.sub tests.test_b")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.sub.test_x"], r.stdout)

    def test_a_trace_over_four_times_the_timeout_is_killed_with_its_children(self):
        # test_b's second run (the trace) starts a child that holds stdout for 90 s: the trace is killed after 4 x --timeout,
        # its whole process group with it, and the entry runs the whole CMD
        count = os.path.join(self.root, "count")
        self.write("tests/test_b.py", TEST_MODULE.replace("BODY", f"""open({count!r}, "a").write("x")
        if len(open({count!r}).read()) == 2:
            subprocess.run(["sh", "-c", "sleep 90 & wait"])"""))
        start = time.monotonic()
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x + 1", "new": "return x + 2 #MUT"}], "--timeout", "2")
        self.assertLess(time.monotonic() - start, 60, r.stdout + r.stderr)
        self.assertIn(f"mutate: the coverage run of {self.cmd} failed (killed after 8s); its entries run the whole CMD", r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_a", "tests.test_b"], r.stdout)

    def test_a_bare_unittest_with_no_name_is_no_shape_and_runs_the_whole_cmd(self):
        # `python3 -m unittest` alone is discovery, not a list of NAMEs; it gets no coverage map,
        # so a line no discovered test runs is SURVIVED after the whole CMD ran, never NO-COVERAGE
        entry = {"file": "pkg/lib.py", "old": "return x - 1", "new": "return x + 1 #MUT"}
        everything = ["tests.test_a", "tests.test_b", "tests.test_c"]
        for how in ({"cmd": "python3 -m unittest"}, {"argv": ["python3", "-m", "unittest"]}):
            with self.subTest(how=how):
                if os.path.exists(os.path.join(self.root, "runs.log")):
                    os.remove(os.path.join(self.root, "runs.log"))
                r = self.run_batch([entry], **how)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertNotIn("NO-COVERAGE", r.stdout, r.stderr)
                self.assertEqual(r.stdout.splitlines()[0].split()[1], "SURVIVED", r.stdout)
                self.assertEqual(self.mutated_runs(), everything, r.stdout + r.stderr)
                self.assertEqual(self.lib(), LIB)


    TWO_TESTS = TEST_MODULE.split("class T")[0] + """class T(unittest.TestCase):
    def test_f(self):
        log(__name__ + ".T.test_f")
        self.assertEqual(lib.f(1), 2)

    def test_g(self):
        log(__name__ + ".T.test_g")
        self.assertEqual(lib.g(2), 4)

    def test_fg(self):
        log(__name__ + ".T.test_fg")
        self.assertEqual((lib.f(1), lib.g(1)), (2, 2))
"""

    def test_a_mutation_runs_only_the_tests_that_ran_its_line_not_the_whole_module(self):
        self.write("tests/test_ab.py", self.TWO_TESTS)
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 3 #MUT"}], "--per-test", cmd="python3 -m unittest tests.test_ab")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_ab.T.test_fg", "tests.test_ab.T.test_g"])    # test_f never calls g

    def test_every_test_that_ran_the_line_runs_and_no_other(self):
        self.write("tests/test_ab.py", self.TWO_TESTS)
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x + 1", "new": "return x + 1 #MUT"}], "--per-test", cmd="python3 -m unittest tests.test_ab")
        self.assertEqual(r.stdout.splitlines()[0].split()[1], "SURVIVED", r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_ab.T.test_f", "tests.test_ab.T.test_fg"])

    def test_unittest_failfast_keeps_the_map(self):
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x - 1", "new": "return x + 1 #MUT"}],
                           cmd="python3 -m unittest -f tests.test_a tests.test_b")
        self.assertIn("NO-COVERAGE", r.stdout, r.stderr)
        self.assertEqual(self.mutated_runs(), [])

    def test_the_selected_tests_run_in_the_order_the_whole_run_ran_them_even_when_a_child_python_ran_the_line(self):
        self.write("tests/test_ord.py", self.TWO_TESTS.split("class T")[0] + """class T(unittest.TestCase):
    def test_a_first(self):
        log(__name__ + ".T.test_a_first")
        lib.f(1)

    def test_z_child(self):
        log(__name__ + ".T.test_z_child")
        subprocess.run([sys.executable, "-c", "from pkg import lib; lib.f(1)"], check=True)
""")
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x + 1", "new": "return x + 1 #MUT"}], "--per-test", cmd="python3 -m unittest tests.test_ord")
        self.assertEqual(r.stdout.splitlines()[0].split()[1], "SURVIVED", r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_ord.T.test_a_first", "tests.test_ord.T.test_z_child"])

    def test_without_per_test_the_whole_module_runs(self):
        self.write("tests/test_ab.py", self.TWO_TESTS)
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 3 #MUT"}], cmd="python3 -m unittest tests.test_ab")
        self.assertEqual(self.mutated_runs(), ["tests.test_ab.T.test_f", "tests.test_ab.T.test_fg", "tests.test_ab.T.test_g"], r.stdout + r.stderr)

    def test_per_test_works_with_batch_only(self):
        r = subprocess.run([sys.executable, MUTATE, "--per-test", "pkg/lib.py", "x", "y", "--", "true"], cwd=self.root, text=True, capture_output=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--per-test works with --batch FILE.json only", r.stderr)

    def test_a_module_with_load_tests_is_selected_whole(self):
        # load_tests may build the cases with state a bare test name would not: the module runs whole, as before
        self.write("tests/test_loc.py", self.TWO_TESTS.split("class T")[0] + """class L(unittest.TestCase):
    def test_g(self):
        log(__name__ + ".L.test_g")
        self.assertEqual(lib.g(2), 4)

    def test_other(self):
        log(__name__ + ".L.test_other")


def load_tests(loader, tests, pattern):
    return tests
""")
        r = self.run_batch([{"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 3 #MUT"}], "--per-test", cmd="python3 -m unittest tests.test_loc")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_loc.L.test_g", "tests.test_loc.L.test_other"])

    LOAD_TESTS = TWO_TESTS.split("class T")[0] + """class L(unittest.TestCase):
    def test_g(self):
        log(__name__ + ".L.test_g")
        self.assertEqual(lib.g(2), 4)

    def test_other(self):
        log(__name__ + ".L.test_other")
        self.assertEqual(lib.g(2), 4)


def load_tests(loader, tests, pattern):
    return tests
"""
    MUT_G = {"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 3 #MUT"}

    def test_without_per_test_a_test_name_stays_the_name_even_in_a_load_tests_module(self):
        self.write("tests/test_loc.py", self.LOAD_TESTS)
        r = self.run_batch([self.MUT_G], cmd="python3 -m unittest tests.test_loc.L.test_g")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_loc.L.test_g"])

    def test_per_test_a_test_name_stays_the_name_even_in_a_load_tests_module(self):
        self.write("tests/test_loc.py", self.LOAD_TESTS)
        r = self.run_batch([self.MUT_G], "--per-test", cmd="python3 -m unittest tests.test_loc.L.test_g")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_loc.L.test_g"])

    LOG_HEAD = TWO_TESTS.split("class T")[0]

    def per_test_pick(self, names, tags):
        mod = _load_mutate()
        mod._per_test[0] = True
        return mod._unittest_pick(names, tags)

    def test_the_selected_unittest_ids_have_caps(self):
        mod = _load_mutate()
        names = ["tests.t"]
        many = ["tests.t.C.test_%d" % i for i in range(mod._MAX_IDS + 1)]
        self.assertEqual(self.per_test_pick(names, many), names)
        self.assertEqual(self.per_test_pick(names, many[:2]), many[:2])
        long_ = ["tests.t.C.test_" + "x" * 800 + str(i) for i in range(30)]
        self.assertEqual(self.per_test_pick(names, long_), names)
        self.assertEqual(self.per_test_pick(names, long_[:3]), long_[:3])

    def test_two_tags_that_resolve_to_one_name_list_it_once(self):
        self.assertEqual(self.per_test_pick(["pkg.m.A.test_x"], ["pkg", "pkg.m"]), ["pkg.m.A.test_x"])

    def test_a_module_tag_covers_the_test_tags_under_it(self):
        self.assertEqual(self.per_test_pick(["tests.m"], ["tests.m", "tests.m.A.test_ok"]), ["tests.m"])

    def test_a_test_whose_id_names_another_test_makes_its_module_run_whole(self):
        # B.test_y reports the id of A.test_x, so `unittest <that id>` would run another test: the module is tagged instead
        self.write("tests/test_odd.py", self.LOG_HEAD + """class A(unittest.TestCase):
    def test_x(self):
        log(__name__ + ".A.test_x")


class B(unittest.TestCase):
    def id(self):
        return __name__ + ".A.test_x"

    def test_y(self):
        log(__name__ + ".B.test_y")
        self.assertEqual(lib.g(2), 4)
""")
        r = self.run_batch([self.MUT_G], "--per-test", cmd="python3 -m unittest tests.test_odd")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_odd.A.test_x", "tests.test_odd.B.test_y"])

    def test_a_class_made_inside_a_function_makes_its_module_run_whole(self):
        self.write("tests/test_local.py", self.LOG_HEAD + """def make():
    class C(unittest.TestCase):
        def test_x(self):
            log(__name__ + ".C.test_x")
            self.assertEqual(lib.g(2), 4)
    return C


C = make()


class D(unittest.TestCase):
    def test_other(self):
        log(__name__ + ".D.test_other")
""")
        r = self.run_batch([self.MUT_G], "--per-test", cmd="python3 -m unittest tests.test_local")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_local.C.test_x", "tests.test_local.D.test_other"])

    def test_a_module_tag_and_a_test_tag_in_the_same_module_run_each_test_once(self):
        # the local class cannot be named alone (its module is tagged); A.test_ok can, but the module run already includes it
        self.write("tests/test_mix.py", self.LOG_HEAD + """class A(unittest.TestCase):
    def test_ok(self):
        log(__name__ + ".A.test_ok")
        self.assertEqual(lib.g(2), 4)


def make():
    class C(unittest.TestCase):
        def test_x(self):
            log(__name__ + ".C.test_x")
            self.assertEqual(lib.g(2), 4)
    return C


C = make()
""")
        r = self.run_batch([self.MUT_G], "--per-test", cmd="python3 -m unittest tests.test_mix")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_mix.A.test_ok", "tests.test_mix.C.test_x"])

    def test_what_the_loader_runs_while_naming_a_test_is_not_that_tests_work(self):
        # the second construction of A (the loader's, while naming the test) calls g; the test itself never does
        self.write("tests/test_ctor.py", self.LOG_HEAD + """class A(unittest.TestCase):
    made = [0]

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        A.made[0] += 1
        if A.made[0] > 1:
            lib.g(2)

    def test_x(self):
        log(__name__ + ".A.test_x")
""")
        r = self.run_batch([self.MUT_G], "--per-test", cmd="python3 -m unittest tests.test_ctor")
        self.assertEqual(r.stdout.splitlines()[0].split()[1], "NO-COVERAGE", r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), [])

    def test_without_per_test_a_package_name_runs_what_the_package_loads(self):
        # `unittest tests` loads the tests in tests/__init__.py (its own and the ones it imports): not only the module that ran the line
        self.write("tests/test_ab.py", self.TWO_TESTS)
        self.write("tests/__init__.py", self.LOG_HEAD.replace("from pkg import lib", "from pkg import lib\nfrom tests.test_ab import T") + """class P(unittest.TestCase):
    def test_own(self):
        log(__name__ + ".P.test_own")
""")
        r = self.run_batch([self.MUT_G], cmd="python3 -m unittest tests")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.P.test_own", "tests.test_ab.T.test_f", "tests.test_ab.T.test_fg", "tests.test_ab.T.test_g"])

    def test_without_per_test_a_class_name_runs_the_whole_class(self):
        self.write("tests/test_ab.py", self.TWO_TESTS)
        r = self.run_batch([self.MUT_G], cmd="python3 -m unittest tests.test_ab.T")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_ab.T.test_f", "tests.test_ab.T.test_fg", "tests.test_ab.T.test_g"])



PYTEST_MODULE = """\
import os
from pkg import lib


def log(name):
    pkg = os.path.dirname(os.path.abspath(lib.__file__))
    mutated = False
    for f in sorted(os.listdir(pkg)):
        if os.path.isfile(os.path.join(pkg, f)):
            with open(os.path.join(pkg, f)) as fh:
                mutated = mutated or "#MUT" in fh.read()
    with open(os.path.join(os.path.dirname(pkg), "runs.log"), "a") as fh:
        fh.write(name + (" M" if mutated else " -") + "\\n")


def test_it(ARGS):
    log(__name__)
    BODY
"""


def _has_pytest():
    return subprocess.run([sys.executable, "-c", "import pytest"], capture_output=True).returncode == 0


class MutateCoverageMapPytest(unittest.TestCase):
    """The coverage map for `python3 -m pytest [flags] PATH...`: as for unittest, a mutation runs only the test files that executed
    a line of OLD, and a line none ran is NO-COVERAGE. Lines run in setup, teardown or a fixture count as run outside any test."""

    def setUp(self):
        if not _has_pytest():
            if os.environ.get("REQUIRE_PYTEST"):
                self.fail("REQUIRE_PYTEST is set and pytest cannot be imported")
            self.skipTest("pytest is not installed")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        for d in ("pkg", "tests"):
            os.makedirs(os.path.join(self.root, d))
            self.write(f"{d}/__init__.py", "")
        self.write("pkg/lib.py", LIB)
        self.write("tests/test_a.py", PYTEST_MODULE.replace("ARGS", "").replace("BODY", "assert lib.f(1) == 2"))
        self.write("tests/test_b.py", PYTEST_MODULE.replace("ARGS", "").replace("BODY", "assert lib.g(2) == 4"))
        self.py = sys.executable

    def write(self, rel, text):
        with open(os.path.join(self.root, rel), "w") as fh:
            fh.write(text)

    def run_batch(self, entries, *argv, flags=()):
        spec = os.path.join(self.root, "b.json")
        with open(spec, "w") as fh:
            json.dump(entries, fh)
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST")}
        return subprocess.run([sys.executable, MUTATE, *flags, "--batch", spec, "--", *argv],
                              cwd=self.root, text=True, capture_output=True, timeout=180, env=env)

    def mutated_runs(self):
        try:
            with open(os.path.join(self.root, "runs.log")) as fh:
                return sorted(l.split()[0] for l in fh.read().splitlines() if l.endswith(" M"))
        except FileNotFoundError:
            return []

    def pytest(self, *args):
        return [self.py, "-m", "pytest", *args]

    F = {"file": "pkg/lib.py", "old": "return x + 1", "new": "return x + 2 #MUT"}
    G = {"file": "pkg/lib.py", "old": "return x * 2", "new": "return x * 3 #MUT"}
    H = {"file": "pkg/lib.py", "old": "return x - 1", "new": "return x + 1 #MUT"}

    def test_a_mutation_in_f_runs_only_the_file_that_ran_f(self):
        r = self.run_batch([self.F], *self.pytest("-q", "tests/test_a.py", "tests/test_b.py"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "1 caught, 0 survived, 0 not run")
        self.assertEqual(self.mutated_runs(), ["tests.test_a"])

    def test_a_line_no_test_ran_is_no_coverage_and_runs_nothing(self):
        r = self.run_batch([self.H], *self.pytest("-q", "tests/test_a.py", "tests/test_b.py"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            "1/1 NO-COVERAGE pkg/lib.py: 'return x - 1' -> 'return x + 1 #MUT' (no test module executed line 13; not run)",
            "0 caught, 1 survived, 0 not run"])
        self.assertEqual(self.mutated_runs(), [])

    def test_a_directory_is_narrowed_to_the_files_that_ran_the_line(self):
        r = self.run_batch([self.G], *self.pytest("-q", "tests"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_b"])

    def test_a_node_id_is_kept_when_its_file_ran_the_line(self):
        r = self.run_batch([self.F, self.G], *self.pytest("tests/test_a.py::test_it", "tests/test_b.py::test_it"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_a", "tests.test_b"])

    TESTS = PYTEST_MODULE.split("def test_it")[0] + """import pytest


class TestK:
    def test_f(self):
        log(__name__ + "::TestK::test_f")
        assert lib.f(1) == 2


def test_g():
    log(__name__ + "::test_g")
    assert lib.g(2) == 4


@pytest.mark.parametrize("n", [1, 2, "a b::c"])
def test_p(n):
    log(__name__ + "::test_p[%s]" % str(n).replace(" ", "_"))
    if n != 1:
        assert lib.g(1) == 2
"""

    def test_a_mutation_runs_only_the_tests_that_ran_its_line_including_parametrised_ones(self):
        self.write("tests/test_ab.py", self.TESTS)
        r = self.run_batch([self.G], *self.pytest("-q", "tests/test_ab.py"), flags=("--per-test",))
        # test_g, and the parameters of test_p that call g (one has a space and `::` in its id); not TestK::test_f, not the other parameters
        self.assertEqual(self.mutated_runs(), ["tests.test_ab::test_g", "tests.test_ab::test_p[2]", "tests.test_ab::test_p[a_b::c]"], r.stdout + r.stderr)
        os.remove(os.path.join(self.root, "runs.log"))
        r = self.run_batch([self.F], *self.pytest("-q", "tests/test_ab.py"), flags=("--per-test",))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_ab::TestK::test_f"])

    def test_without_per_test_a_whole_file_runs(self):
        self.write("tests/test_ab.py", self.TESTS)
        r = self.run_batch([self.F], *self.pytest("-q", "tests/test_ab.py"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_ab::TestK::test_f", "tests.test_ab::test_g", "tests.test_ab::test_p[1]", "tests.test_ab::test_p[2]", "tests.test_ab::test_p[a_b::c]"])

    def test_a_directory_and_a_file_argument_both_narrow_to_the_tests(self):
        self.write("tests/test_ab.py", self.TESTS)
        r = self.run_batch([self.F], *self.pytest("-q", "tests"), flags=("--per-test",))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_a", "tests.test_ab::TestK::test_f"])

    def test_noconftest_and_doctest_modules_keep_the_map(self):
        r = self.run_batch([self.H], *self.pytest("-q", "--noconftest", "--doctest-modules", "tests/test_a.py"))
        self.assertIn("NO-COVERAGE", r.stdout, r.stderr)
        self.assertEqual(self.mutated_runs(), [])

    def test_more_selected_tests_than_the_cap_fall_back_to_their_files(self):
        mod = _load_mutate()
        f = os.path.realpath(os.path.join(self.root, "tests", "test_ab.py"))
        tags = {f + "::t%d" % i for i in range(mod._MAX_IDS + 1)}
        self.assertEqual(mod._pytest_pick([f], tags), [f])
        self.assertEqual(mod._pytest_pick([f], sorted(tags)[:3]), [f + "::t0", f + "::t1", f + "::t10"])
        self.assertEqual(mod._pytest_pick([f + "::t5"], sorted(tags)), [f + "::t5"])

    def test_the_characters_of_the_selected_tests_have_a_cap_too(self):
        mod = _load_mutate()
        f = os.path.realpath(os.path.join(self.root, "tests", "test_ab.py"))
        tags = [f + "::t" + "x" * 800 + str(i) for i in range(30)]
        self.assertLess(len(tags), mod._MAX_IDS)
        self.assertEqual(mod._pytest_pick([f], tags), [f])
        self.assertEqual(mod._pytest_pick([f], tags[:3]), [f + "::t" + "x" * 800 + str(i) for i in range(3)])

    def test_a_parametrised_test_named_by_its_bare_function_keeps_its_selected_parameters(self):
        mod = _load_mutate()
        f = os.path.realpath(os.path.join(self.root, "tests", "test_ab.py"))
        self.assertEqual(mod._pytest_pick([f + "::test_p", f + "::test_g"], [f + "::test_p[2]", f + "::test_g"]),
                         [f + "::test_p[2]", f + "::test_g"])

    def test_without_per_test_a_directory_gives_its_files_in_sorted_order(self):
        mod = _load_mutate()
        d = os.path.realpath(os.path.join(self.root, "tests"))
        self.assertEqual(mod._pytest_pick([d], [d + "/test_b.py", d + "/test_a.py"]), [d + "/test_a.py", d + "/test_b.py"])

    def test_a_class_or_a_method_node_id_selects_the_tests_under_it(self):
        mod = _load_mutate()
        f = os.path.realpath(os.path.join(self.root, "tests", "test_ab.py"))
        tags = [f + "::TestK::test_f", f + "::TestK::test_h", f + "::Other::test_z"]
        self.assertEqual(mod._pytest_pick([f + "::TestK"], tags), [f + "::TestK::test_f", f + "::TestK::test_h"])
        self.assertEqual(mod._pytest_pick([f + "::TestK::test_f"], tags), [f + "::TestK::test_f"])

    def test_flags_and_vars_are_kept_in_the_selected_command(self):
        # the flags are kept when the command is narrowed to the covering file
        r = self.run_batch([self.F], *self.pytest("-x", "-s", "--maxfail=1", "--tb=short", "tests/test_b.py", "tests/test_a.py"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_a"])

    def test_a_line_run_in_a_fixture_runs_the_whole_cmd(self):
        self.write("tests/conftest.py", "import pytest\nfrom pkg import lib\n\n\n@pytest.fixture\ndef warm():\n    lib.h(1)\n")
        self.write("tests/test_b.py", PYTEST_MODULE.replace("ARGS", "warm").replace("BODY", "assert lib.g(2) == 4"))
        r = self.run_batch([self.H], *self.pytest("-q", "tests/test_a.py", "tests/test_b.py"))
        self.assertNotIn("NO-COVERAGE", r.stdout, r.stderr)
        self.assertIn("SURVIVED", r.stdout)
        self.assertEqual(self.mutated_runs(), ["tests.test_a", "tests.test_b"])

    def test_a_flag_that_takes_a_value_runs_the_whole_cmd(self):
        r = self.run_batch([self.H], *self.pytest("-k", "test_it", "tests/test_a.py", "tests/test_b.py"))
        self.assertNotIn("NO-COVERAGE", r.stdout, r.stderr)
        self.assertIn("SURVIVED", r.stdout)
        self.assertEqual(self.mutated_runs(), ["tests.test_a", "tests.test_b"])

    def test_the_flags_are_passed_to_the_traced_run_too(self):
        # tests/test_b.py is deselected, so it never runs in the baseline: it must not be traced and picked either
        r = self.run_batch([self.G], *self.pytest("-q", "--deselect=tests/test_b.py::test_it", "tests/test_a.py", "tests/test_b.py"))
        self.assertEqual(r.stdout.splitlines()[0],
                         "1/1 NO-COVERAGE pkg/lib.py: 'return x * 2' -> 'return x * 3 #MUT' (no test module executed line 9; not run)", r.stderr)

    def test_a_traced_run_that_fails_after_a_passing_baseline_runs_the_whole_cmd(self):
        # the first run (the baseline) passes, every later run fails: the map of a failed traced run is not trusted
        self.write("tests/test_a.py", PYTEST_MODULE.replace("ARGS", "").replace("BODY",
                   "n = os.path.join(os.path.dirname(__file__), 'n'); first = not os.path.exists(n); open(n, 'a').close(); assert first"))
        r = self.run_batch([self.H], *self.pytest("-q", "tests/test_a.py"))
        self.assertIn("the coverage run of", r.stderr)
        self.assertNotIn("NO-COVERAGE", r.stdout)

    def test_a_directory_argument_picks_only_files_under_it_not_under_a_sibling_with_the_same_prefix(self):
        mod = _load_mutate()
        for d in ("a", "ab"):
            os.makedirs(os.path.join(self.root, "tests", d))
        under = os.path.realpath(os.path.join(self.root, "tests", "ab", "test_x.py"))
        picked = mod._pytest_pick([os.path.join(self.root, "tests", "a"), os.path.join(self.root, "tests", "ab")], {under})
        self.assertEqual(picked, [under])
        # a directory and a file inside it name the file once
        self.assertEqual(mod._pytest_pick([os.path.join(self.root, "tests", "ab"), under], {under}), [under])

    def test_no_path_runs_the_whole_cmd(self):
        r = self.run_batch([self.H], *self.pytest("-q"))
        self.assertNotIn("NO-COVERAGE", r.stdout, r.stderr)
        self.assertIn("SURVIVED", r.stdout)

    def test_no_coverage_map_flag_turns_it_off(self):
        spec = os.path.join(self.root, "b.json")
        with open(spec, "w") as fh:
            json.dump([self.H], fh)
        r = subprocess.run([sys.executable, MUTATE, "--no-coverage-map", "--batch", spec, "--",
                            *self.pytest("-q", "tests/test_a.py", "tests/test_b.py")],
                           cwd=self.root, text=True, capture_output=True, timeout=180)
        self.assertNotIn("NO-COVERAGE", r.stdout, r.stderr)
        self.assertEqual(self.mutated_runs(), ["tests.test_a", "tests.test_b"])

    def test_a_traced_run_that_fails_falls_back_to_the_whole_cmd(self):
        # a pytest that passes `-m pytest` but has no main(): the traced run fails, the entry runs the whole command
        shim = os.path.join(self.root, "shim", "pytest")
        os.makedirs(shim)
        self.write("shim/pytest/__init__.py", "")
        self.write("shim/pytest/__main__.py", "raise SystemExit(0)\n")
        r = self.run_batch([self.H], "sh", "-c", f"PYTHONPATH={self.root}/shim {self.py} -m pytest tests/test_a.py")
        self.assertIn("the coverage run of", r.stderr)
        self.assertNotIn("NO-COVERAGE", r.stdout)
        self.assertIn("1/1 SURVIVED", r.stdout)


class MutateCoverageMapBelowTheTop(unittest.TestCase):
    """The unittest and pytest maps for `cd web && ...`: as for the same command run in web/."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.web = os.path.join(self.tmp.name, "web")
        for d in ("pkg", "tests"):
            os.makedirs(os.path.join(self.web, d))
            self.write(f"{d}/__init__.py", "")
        self.write("pkg/lib.py", LIB)

    def write(self, rel, text):
        with open(os.path.join(self.web, rel), "w") as fh:
            fh.write(text)

    def assert_narrowed(self, cmd, extra_env=None):
        entries = [{"file": "web/pkg/lib.py", "old": "return x + 1", "new": "return x + 2 #MUT", "cmd": cmd},
                   {"file": "web/pkg/lib.py", "old": "return x - 1", "new": "return x + 1 #MUT", "cmd": cmd}]
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump(entries, fh)
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("PYTEST")}, **(extra_env or {})}
        r = subprocess.run([sys.executable, MUTATE, "--batch", spec], cwd=self.tmp.name, text=True, capture_output=True, timeout=180, env=env)
        out = r.stdout + r.stderr
        self.assertRegex(r.stdout, r"(?m)^1/2 CAUGHT ", out)
        self.assertRegex(r.stdout, r"(?m)^2/2 NO-COVERAGE .*no test module executed line 13; not run", out)
        with open(os.path.join(self.web, "runs.log")) as fh:
            self.assertEqual([l.split()[0] for l in fh.read().splitlines() if l.endswith(" M")], ["tests.test_a"], out)

    def test_unittest(self):
        self.both_tests()
        self.assert_narrowed("cd -- web && python3 -m unittest tests.test_a tests.test_b")

    def both_tests(self):
        self.write("tests/test_a.py", TEST_MODULE.replace("BODY", "self.assertEqual(lib.f(1), 2)"))
        self.write("tests/test_b.py", TEST_MODULE.replace("BODY", "self.assertEqual(lib.g(2), 4)"))

    def test_cdpath_does_not_take_the_cmd_to_another_folder(self):
        self.both_tests()
        decoy = os.path.join(self.tmp.name, "decoy")
        os.makedirs(os.path.join(decoy, "web"))
        self.assert_narrowed("cd web && python3 -m unittest tests.test_a tests.test_b", {"CDPATH": decoy})

    def test_dot_dot_after_a_symlink_is_the_folder_the_shell_enters(self):
        self.both_tests()
        os.makedirs(os.path.join(self.tmp.name, "elsewhere", "inner"))
        os.symlink(os.path.join(self.tmp.name, "elsewhere", "inner"), os.path.join(self.web, "ln"))
        self.assert_narrowed("cd web/ln/.. && python3 -m unittest tests.test_a tests.test_b")

    def test_the_traced_run_names_its_folder_in_pwd(self):
        log = os.path.join(self.tmp.name, "pwd.log")
        body = f"open({log!r}, 'a').write(os.environ.get('PWD', '') + '\\n'); self.assertEqual(lib.f(1), 2)"
        self.write("tests/test_a.py", "import os\n" + TEST_MODULE.replace("BODY", body))
        self.write("tests/test_b.py", TEST_MODULE.replace("BODY", "self.assertEqual(lib.g(2), 4)"))
        self.assert_narrowed("cd web && python3 -m unittest tests.test_a tests.test_b")
        with open(log) as fh:
            self.assertEqual({os.path.realpath(p) for p in fh.read().splitlines()}, {os.path.realpath(self.web)})

    def test_pytest_files_and_a_directory(self):
        if not _has_pytest():
            if os.environ.get("REQUIRE_PYTEST"):
                self.fail("REQUIRE_PYTEST is set and pytest cannot be imported")
            self.skipTest("pytest is not installed")
        self.write("tests/test_a.py", PYTEST_MODULE.replace("ARGS", "").replace("BODY", "assert lib.f(1) == 2"))
        self.write("tests/test_b.py", PYTEST_MODULE.replace("ARGS", "").replace("BODY", "assert lib.g(2) == 4"))
        for paths in ("tests/test_a.py tests/test_b.py", "tests"):
            with self.subTest(paths=paths):
                if os.path.exists(os.path.join(self.web, "runs.log")):
                    os.remove(os.path.join(self.web, "runs.log"))
                self.assert_narrowed(f"cd web && {shlex.quote(sys.executable)} -m pytest -q {paths}")


class BatchLine(unittest.TestCase):
    """A batch entry's "line" picks which occurrence of a repeated OLD is changed."""

    TEXT = "x = 1\ny = 1\nz = 1\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.put("code.txt", self.TEXT)

    def put(self, name, text):
        with open(os.path.join(self.tmp.name, name), "w") as fh:
            fh.write(text)

    def run_mutate(self, entries, *args):
        self.put("b.json", json.dumps(entries))
        return subprocess.run([sys.executable, MUTATE, *args, "b.json"], cwd=self.tmp.name,
                              text=True, capture_output=True, timeout=60)

    def entry(self, **kw):
        return {"file": "code.txt", "old": "= 1", "new": "= 2", **kw}

    def test_line_changes_that_occurrence_only_and_restores(self):
        # fails only while the file is mutated (so the unchanged rerun passes), and records what the mutated file held
        cmd = "grep -q 'y = 2' code.txt && { cat code.txt > seen.txt; exit 1; }; true"
        r = self.run_mutate([self.entry(line=2, cmd=cmd)], "--batch")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "1/1 CAUGHT code.txt:2: '= 1' -> '= 2' (exit 1)")
        with open(os.path.join(self.tmp.name, "seen.txt")) as fh:
            self.assertEqual(fh.read(), "x = 1\ny = 2\nz = 1\n")
        with open(os.path.join(self.tmp.name, "code.txt")) as fh:
            self.assertEqual(fh.read(), self.TEXT)

    def test_check_takes_the_line_and_still_refuses_repeated_text_without_one(self):
        r = self.run_mutate([self.entry(line=3), self.entry()], "--check")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["1/2 OK code.txt:3: '= 1'", "2/2 BAD code.txt: '= 1' (occurs 3 times)",
                                                 "1 ok, 1 bad"])

    def test_crlf_and_an_old_spanning_lines_count_from_the_line_old_starts_on(self):
        with open(os.path.join(self.tmp.name, "crlf.txt"), "wb") as fh:
            fh.write(b"a\r\nb\r\na\r\nb\r\n")
        entries = [{"file": "crlf.txt", "old": "a\r\nb", "new": "c", "line": n} for n in (3, 2)]
        r = self.run_mutate(entries, "--check")
        self.assertEqual([l.split()[1] for l in r.stdout.splitlines()[:2]], ["OK", "BAD"], r.stdout)

    def test_a_line_where_old_does_not_start_once_is_bad_and_not_run(self):
        self.put("two.txt", "a a\nb\n")
        entries = [{"file": "two.txt", "old": "a", "new": "c", "line": 2}, {"file": "two.txt", "old": "a", "new": "c", "line": 1}]
        r = self.run_mutate(entries, "--check")
        self.assertEqual(r.stdout.splitlines()[:2], ["1/2 BAD two.txt:2: 'a' (starts 0 times on line 2)",
                                                     "2/2 BAD two.txt:1: 'a' (starts 2 times on line 1)"])
        self.put("b.json", json.dumps(entries))
        r = subprocess.run([sys.executable, MUTATE, "--batch", "b.json", "--", "true"], cwd=self.tmp.name,
                           text=True, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("0 caught, 0 survived, 2 not run", r.stdout)

    def test_line_must_be_a_positive_whole_number_and_not_with_all(self):
        for bad in (0, -1, 1.5, "2", True):
            r = self.run_mutate([self.entry(line=bad)], "--check")
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("entry 1: line must be a whole number of at least 1", r.stderr, repr(bad))
        r = self.run_mutate([self.entry(line=1, all=True)], "--check")
        self.assertEqual(r.returncode, 2)
        self.assertIn("entry 1: line and all cannot be used together", r.stderr)

    def test_limits_counts_the_line_the_entry_names(self):
        r = self.run_mutate([self.entry(line=1), self.entry(line=2), self.entry(line=2, new="= 3")], "--limits", "--check")
        lines = r.stdout.splitlines()
        self.assertTrue(lines[0].startswith("1/3 OK") and lines[1].startswith("2/3 OK"), r.stdout)
        self.assertIn("on the same line as entry 2 (code.txt:2)", lines[2])

    def test_coverage_selection_follows_the_named_line(self):
        self.put("m.py", "def a():\n    return 1\ndef b():\n    return 1\n")
        self.put("test_m.py", "import unittest, m\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(m.a(), 1)\n")
        entries = [{"file": "m.py", "old": "return 1", "new": "return 2", "line": n} for n in (2, 4)]
        self.put("b.json", json.dumps(entries))
        r = subprocess.run([sys.executable, MUTATE, "--batch", "b.json", "--", "python3", "-m", "unittest", "test_m"],
                           cwd=self.tmp.name, text=True, capture_output=True, timeout=120)
        out = r.stdout.splitlines()
        self.assertTrue(out[0].startswith("1/2 CAUGHT m.py:2:"), r.stdout + r.stderr)
        self.assertEqual(out[1], "2/2 NO-COVERAGE m.py:4: 'return 1' -> 'return 2' (no test module executed line 4; not run)")


class MutateGitlock(unittest.TestCase):
    def test_no_lock_is_made_when_git_does_not_name_the_common_dir(self):
        mutate = _load_mutate()
        for code, out in ((128, b""), (1, b".git\n"), (0, b"\n")):
            with self.subTest(code=code, out=out), tempfile.TemporaryDirectory() as top:
                found = subprocess.CompletedProcess([], code, out, b"")
                with unittest.mock.patch.object(mutate, "_git", return_value=found):
                    with self.assertRaisesRegex(RuntimeError, f"git-common-dir failed in .*exit {code}"):
                        mutate._gitlock(top)
                self.assertFalse(os.path.exists(os.path.join(top, "mutate-isolate.lock")))


if __name__ == "__main__":
    unittest.main()
