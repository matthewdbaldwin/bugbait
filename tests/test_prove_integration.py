"""`bugbait prove` runs that sleep or kill processes: timeouts and signals."""
import os, signal, subprocess, sys, time, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_prove import ProveHelpers, BUGBAIT, CMD, GOOD, NEW, OLD, SLEEPY  # noqa: E402
import json  # noqa: E402

ONLY_MUTANT_HANGS = ("import unittest, time\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n"
                     "        if 'a - b' in open('calc.py').read():\n            time.sleep(60)\n")


class ProveIntegration(ProveHelpers, unittest.TestCase):
    def test_a_hang_is_a_timeout_and_the_file_is_restored(self):
        self.write("test_calc.py", SLEEPY)
        r = self.prove("--timeout", "1")
        self.assertEqual(self.last(r)[0], 13, r.stdout + r.stderr)
        self.assertIn("NOT PROVEN: timeout", self.last(r)[1])
        self.assertUntouched()

    def test_ctrl_c_during_the_mutant_run_restores_the_file(self):
        self.write("test_calc.py", "import unittest, time\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n"
                   "        if 'a - b' in open('calc.py').read():\n            open('started', 'w').close()\n            time.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, BUGBAIT, "prove", "calc.py", OLD, NEW, "--", *CMD], cwd=self.dir,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(200):
                if os.path.exists(os.path.join(self.dir, "started")):
                    break
                time.sleep(0.1)
            else:
                self.fail("the mutant run never started")
            self.assertIn(b"a - b", self.read("calc.py"))
            proc.send_signal(signal.SIGINT)
            proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill(); proc.communicate()
        self.assertEqual(proc.returncode, 130)
        self.assertUntouched()

    def test_a_hang_only_with_the_mutant_is_a_timeout_and_the_file_is_restored(self):
        self.write("test_calc.py", ONLY_MUTANT_HANGS)
        r = self.prove("--timeout", "2")
        self.assertEqual(self.last(r)[0], 13, r.stdout + r.stderr)
        self.assertIn("with the mutant", self.last(r)[1])
        self.assertUntouched()

    def test_json_for_a_timeout(self):
        self.write("test_calc.py", SLEEPY)
        r = self.prove("--json", "--timeout", "1")
        data = json.loads(r.stdout)
        self.assertEqual((data["outcome"], data["exit"], r.returncode), ("timeout", 13, 13))
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)

    def _signal_restores(self, sig):
        self.write("test_calc.py", "import unittest, time\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n"
                   "        if 'a - b' in open('calc.py').read():\n            open('started', 'w').close()\n            time.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, BUGBAIT, "prove", "--timeout", "30", "calc.py", OLD, NEW, "--", *CMD],
                                cwd=self.dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(200):
                if os.path.exists(os.path.join(self.dir, "started")):
                    break
                time.sleep(0.1)
            else:
                self.fail("the mutant run never started")
            proc.send_signal(sig)
            proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill(); proc.communicate()
        self.assertEqual(proc.returncode, 130)
        self.assertUntouched()

    def test_sigterm_restores_the_file(self):
        self._signal_restores(signal.SIGTERM)

    def test_sighup_restores_the_file(self):
        self._signal_restores(signal.SIGHUP)


if __name__ == "__main__":
    unittest.main()
