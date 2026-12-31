"""`bugbait revert` under stop signals. These kill processes, so they are apart from test_revert."""
import os, shlex, shutil, subprocess, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_revert  # noqa: E402  (scrubs git's variables too)


class SecondSignal(unittest.TestCase):
    # the repo helpers of test_revert.Revert, without inheriting its tests
    setUp, git, write, commit, revert, fix = (test_revert.Revert.setUp, test_revert.Revert.git, test_revert.Revert.write,
                                              test_revert.Revert.commit, test_revert.Revert.revert, test_revert.Revert.fix)

    def test_a_second_sigterm_does_not_cut_the_copy_s_removal(self):
        self.fix()
        self.commit("fix")
        with tempfile.TemporaryDirectory() as bin_:
            shim = os.path.join(bin_, "git")      # sends bugbait a second SIGTERM while it removes the copy
            with open(shim, "w") as fh:
                fh.write('#!/bin/sh\ncase " $* " in *" worktree remove "*) kill -TERM $PPID; sleep 0.3;; esac\n'
                         f'exec {shlex.quote(shutil.which("git"))} "$@"\n')
            os.chmod(shim, 0o755)
            r = self.revert(cmd=["sh", "-c", "kill -TERM $PPID; exec sleep 30"], env={"PATH": bin_ + os.pathsep + os.environ["PATH"]})
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1, r.stderr)

    def test_a_first_stop_signal_during_the_copy_s_removal_leaves_no_worktree_registered(self):
        self.fix()
        self.commit("fix")
        for sig in ("TERM", "HUP", "INT"):
            for step in ("worktree remove", "worktree prune"):
                with self.subTest(sig=sig, step=step), tempfile.TemporaryDirectory() as bin_, tempfile.TemporaryDirectory() as tmp:
                    shim = os.path.join(bin_, "git")      # sends bugbait its only stop signal at STEP, then is slow
                    with open(shim, "w") as fh:
                        fh.write(f'#!/bin/sh\ncase " $* " in *" {step} "*) kill -{sig} $PPID; sleep 0.3;; esac\n'
                                 f'exec {shlex.quote(shutil.which("git"))} "$@"\n')
                    os.chmod(shim, 0o755)
                    r = self.revert(cmd=["true"], env={"PATH": bin_ + os.pathsep + os.environ["PATH"], "TMPDIR": tmp})
                    listed = self.git("worktree", "list").splitlines()
                    self.git("worktree", "prune")      # so one failing case does not fail the next
                    self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
                    self.assertEqual(len(listed), 1, listed)
                    self.assertEqual(os.listdir(tmp), [])

    def making_the_copy(self, on_add, smudge):
        """`revert` with the shell line ON_ADD run before `git worktree add` (its $PPID is bugbait's) and SMUDGE run as that
        checks a file out, in a session of its own. Returns (the result, the worktrees listed after it, what is left in TMPDIR);
        the result's `checked_out` says whether the checkout had ended when bugbait did."""
        self.fix()
        self.write(".gitattributes", "calc.py filter=slow\n")
        self.commit("fix")
        self.git("config", "filter.slow.smudge", smudge + "; echo > \"$CHECKED_OUT\"; cat")
        checked_out = os.path.join(self.repo, ".git", "checked-out")
        git = shlex.quote(shutil.which("git"))
        with tempfile.TemporaryDirectory() as bin_, tempfile.TemporaryDirectory() as tmp:
            shim = os.path.join(bin_, "git")
            with open(shim, "w") as fh:
                fh.write(f'#!/bin/sh\ncase " $* " in *" worktree add "*) {on_add.replace("GIT", git)};; esac\nexec {git} "$@"\n')
            os.chmod(shim, 0o755)
            r = subprocess.run([sys.executable, test_revert.BUGBAIT, "revert", "main", "--", "true"], cwd=self.repo, timeout=60,
                               env={**os.environ, "PATH": bin_ + os.pathsep + os.environ["PATH"], "TMPDIR": tmp, "CHECKED_OUT": checked_out},
                               capture_output=True, text=True, start_new_session=True)
            r.checked_out = os.path.exists(checked_out)
            return r, self.git("worktree", "list").splitlines(), os.listdir(tmp)

    def test_a_stop_signal_while_the_copy_is_made_leaves_no_worktree_registered(self):
        for sig in ("TERM", "HUP", "INT"):
            for to in ("$BUGBAIT", "0"):      # bugbait alone, and its whole group as a terminal's Ctrl-C does
                with self.subTest(sig=sig, to=to):
                    self.setUp()
                    r, listed, left = self.making_the_copy("export BUGBAIT=$PPID", f"kill -{sig} {to}; sleep 0.5")
                    self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
                    self.assertEqual((len(listed), left), (1, []), listed)
                    if to != "0":      # else git is still writing into the folder that is being removed
                        self.assertTrue(r.checked_out)

    def test_a_copy_that_git_left_locked_is_removed(self):
        # what a `git worktree add` that was killed leaves behind
        r, listed, left = self.making_the_copy('GIT "$@"; for copy; do case $copy in */tree) GIT worktree lock "$copy";; esac; done; exit 1', "true")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual((len(listed), left), (1, []), listed)
