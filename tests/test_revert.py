"""`bugbait revert BASE -- CMD`: do the change's tests fail on the old source?"""
import os, subprocess, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()

BUGBAIT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "bugbait")
OLD = "def add(a, b):\n    return a - b\n"
NEW = "def add(a, b):\n    return a + b\n"
GOOD = "import unittest, calc\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"
WEAK = "import unittest, calc\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertTrue(callable(calc.add))\n"
CMD = [sys.executable, "-m", "unittest", "-q", "test_calc"]


class Revert(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        self.git("init", "-q", "-b", "main")
        self.write("calc.py", OLD)
        self.commit("old")
        self.git("checkout", "-q", "-b", "change")

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.repo,
                              check=True, capture_output=True, text=True).stdout

    def write(self, rel, text):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def commit(self, message):
        self.git("add", "-A", ".")
        self.git("commit", "-qm", message)

    def revert(self, *args, cmd=CMD, cwd=None, env=None):
        return subprocess.run([sys.executable, BUGBAIT, "revert", *(args or ["main"]), "--", *cmd],
                              cwd=cwd or self.repo, env={**os.environ, **(env or {})}, capture_output=True, text=True,
                              timeout=120)

    def verdict(self, r):
        return (r.returncode, (r.stdout.strip().splitlines() or [""])[-1].split(":")[0])

    def fix(self, test=GOOD):
        self.write("calc.py", NEW)
        self.write("test_calc.py", test)

    def test_a_test_that_needs_the_change_is_caught_and_the_tree_is_untouched(self):
        self.fix()
        self.commit("fix")
        r = self.revert()
        self.assertEqual(self.verdict(r), (0, "CAUGHT"), r.stdout + r.stderr)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_an_env_file_is_left_out_of_the_copy_unless_asked(self):
        self.write(".gitignore", ".env\n")
        self.write(".env", "KEY=1\n")
        self.fix("import os, unittest, calc\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n"
                 "        self.assertTrue(os.path.exists('.env'))\n        self.assertEqual(calc.add(2, 3), 5)\n")
        r = self.revert()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("baseline red", r.stderr)
        r = self.revert("--link-env", "main")
        self.assertEqual(self.verdict(r), (0, "CAUGHT"), r.stdout + r.stderr)

    def test_a_test_that_passes_on_the_old_source_survived(self):
        self.fix(WEAK)
        r = self.revert()      # uncommitted, and the test file untracked
        self.assertEqual(self.verdict(r), (1, "SURVIVED"), r.stdout + r.stderr)
        with open(os.path.join(self.repo, "calc.py")) as fh:
            self.assertEqual(fh.read(), NEW)

    def test_a_red_baseline_is_not_a_catch(self):
        self.write("test_calc.py", GOOD)
        self.write("calc.py", OLD + "# touched\n")
        r = self.revert()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("baseline red", r.stderr)

    def test_old_source_that_cannot_load_the_tests_says_nothing(self):
        self.write("extra.py", "THREE = 3\n")      # new, untracked source: gone on the old side
        self.write("test_calc.py", "import unittest, extra\n\n\nclass T(unittest.TestCase):\n    def test(self):\n        self.assertEqual(extra.THREE, 3)\n")
        r = self.revert()
        self.assertEqual(self.verdict(r), (2, "LOAD-ERROR"), r.stdout + r.stderr)

    def test_a_deleted_file_is_back_on_the_old_side(self):
        self.write("gone.txt", "x\n")
        self.commit("add")
        self.git("branch", "-f", "main")
        os.remove(os.path.join(self.repo, "gone.txt"))
        self.write("test_calc.py", "import os, unittest\n\n\nclass T(unittest.TestCase):\n    def test(self):\n        self.assertFalse(os.path.exists('gone.txt'))\n")
        r = self.revert()
        self.assertEqual(self.verdict(r), (0, "CAUGHT"), r.stdout + r.stderr)

    def test_what_the_base_gained_since_the_branch_left_it_is_not_reverted(self):
        self.fix(WEAK)
        self.commit("fix")
        self.git("checkout", "-q", "main")
        self.write("test_other.py", "x = 1\n")
        self.write("other.py", "y = 1\n")
        self.commit("main moves on")
        self.git("checkout", "-q", "change")
        r = self.revert()
        self.assertEqual(self.verdict(r), (1, "SURVIVED"), r.stdout + r.stderr)
        self.assertIn("1 source file", r.stdout)

    def test_the_tests_option_says_which_files_stay(self):
        self.write("calc.py", NEW)
        self.write("checks/test_calc.py", "x = 1\n")
        self.write("check_add.py", "import calc\nassert calc.add(2, 3) == 5\n")
        r = self.revert("--tests", "^check", "main", cmd=[sys.executable, "check_add.py"])
        self.assertEqual(self.verdict(r), (0, "CAUGHT"), r.stdout + r.stderr)

    def test_the_command_runs_in_the_same_subdirectory(self):
        self.fix()
        self.write("sub/keep.txt", "x\n")
        r = self.revert(cmd=[sys.executable, "-c", "import os, sys; sys.path.insert(0, '..'); import calc; assert os.path.exists('keep.txt') and calc.add(2, 3) == 5"],
                        cwd=os.path.join(self.repo, "sub"))
        self.assertEqual(self.verdict(r), (0, "CAUGHT"), r.stdout + r.stderr)

    def test_nothing_but_tests_changed_is_a_usage_problem(self):
        self.write("test_calc.py", WEAK)
        r = self.revert()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("nothing to revert", r.stderr)

    def test_an_unknown_base_and_a_command_that_cannot_run(self):
        self.fix()
        for r in (self.revert("nope"), self.revert(cmd=["no-such-program"])):
            self.assertEqual((r.returncode, r.stdout.count("CAUGHT")), (2, 0), r.stdout + r.stderr)
        self.assertIn("could not run", r.stderr)      # not reported as a red baseline

    def test_a_tree_that_cannot_be_judged_is_refused(self):
        self.fix()
        self.write(".gitignore", "node_modules\n")
        with tempfile.TemporaryDirectory() as outside:
            os.symlink(outside, os.path.join(self.repo, "node_modules"))
            r = self.revert()
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("node_modules links out", r.stderr)
        os.remove(os.path.join(self.repo, "node_modules"))
        head = self.git("rev-parse", "HEAD").strip()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{head},vendored")
        self.git("commit", "-qm", "a submodule")
        os.mkdir(os.path.join(self.repo, "vendored"))      # an unpopulated submodule
        r = self.revert()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("submodule", r.stderr)

    def test_git_variables_from_a_hook_do_not_reach_the_real_tree(self):
        self.fix()
        self.commit("fix")
        gitdir = os.path.join(self.repo, ".git")
        for env in ({"GIT_DIR": gitdir, "GIT_WORK_TREE": self.repo}, {"GIT_DIR": gitdir},
                    {"GIT_INDEX_FILE": os.path.join(gitdir, "index")}):
            with self.subTest(sorted(env)):
                r = self.revert(env=env)
                self.assertEqual(self.verdict(r), (0, "CAUGHT"), r.stdout + r.stderr)
                self.assertEqual(self.git("status", "--porcelain"), "")
                with open(os.path.join(self.repo, "calc.py")) as fh:
                    self.assertEqual(fh.read(), NEW)

    def test_conftest_is_part_of_the_tests(self):
        self.fix()
        self.write("conftest.py", "EXPECTED = 5\n")
        self.write("test_calc.py", "import unittest, calc, conftest\n\n\nclass T(unittest.TestCase):\n    def test(self):\n        self.assertEqual(calc.add(2, 3), conftest.EXPECTED)\n")
        r = self.revert()
        self.assertEqual(self.verdict(r), (0, "CAUGHT"), r.stdout + r.stderr)

    def test_help(self):
        for args in (["--help"], ["revert", "--help"]):
            r = subprocess.run([sys.executable, BUGBAIT, *args], capture_output=True, text=True, timeout=60)
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            self.assertIn("bugbait revert", r.stdout)


if __name__ == "__main__":
    unittest.main()
