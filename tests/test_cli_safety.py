"""`mutate --help` and `mutbox --help` succeed. (The changed-HOME rule is tested in test_mutbox.OtherHome and test_mutate_job.OtherHomeStaysHere.)"""
import os, subprocess, sys, unittest

MUTATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "mutate")
MUTBOX = os.path.join(os.path.dirname(MUTATE), "mutbox")


def mutate(*args):
    return subprocess.run([sys.executable, MUTATE, *args], capture_output=True, text=True, timeout=60)


def mutbox(*args):
    return subprocess.run([sys.executable, MUTBOX, *args], capture_output=True, text=True, timeout=60)


class Help(unittest.TestCase):
    def test_help_goes_to_stdout_and_succeeds(self):
        for flag in ("--help", "-h"):
            r = mutate(flag)
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            self.assertIn("Does a test notice this change?", r.stdout)

    def test_no_arguments_is_still_a_usage_error(self):
        r = mutate()
        self.assertEqual((r.returncode, r.stdout), (2, ""))


class MutboxHelp(unittest.TestCase):
    def test_help_goes_to_stdout_and_succeeds(self):
        for flag in ("--help", "-h"):
            r = mutbox(flag)
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            self.assertIn("mutbox run", r.stdout)
            self.assertIn("mutbox worker", r.stdout)

    def test_no_arguments_is_still_a_usage_error(self):
        r = mutbox()
        self.assertEqual((r.returncode, r.stdout), (2, ""))
        self.assertIn("mutbox run", r.stderr)

    def test_help_is_the_same_text_the_usage_error_prints(self):
        h, e = mutbox("--help"), mutbox()
        self.assertEqual(h.stdout.strip(), e.stderr.strip().removeprefix("mutbox:").strip())

    def test_help_is_only_the_sole_argument(self):
        for args in (("--help", "extra"), ("-h", "run"), ("run", "--help"), ("worker", "-h")):
            r = mutbox(*args)
            self.assertEqual((r.returncode, r.stdout), (2, ""), args)


if __name__ == "__main__":
    unittest.main()
