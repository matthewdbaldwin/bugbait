"""`bugbait prove FILE OLD NEW -- CMD`: does a candidate test pass on the original and fail with the mutant?"""
import json, os, subprocess, sys, tempfile, unittest

BUGBAIT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "bugbait")
SRC = "def add(a, b):\n    return a + b\n"
OLD, NEW = "a + b", "a - b"
GOOD = "import unittest, calc\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"
WEAK = "import unittest, calc\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertTrue(callable(calc.add))\n"
WRONG = "import unittest, calc\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 6)\n"
SLEEPY = ("import unittest, calc, time\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n"
          "        open('started', 'w').close()\n        time.sleep(60)\n")
CMD = [sys.executable, "-B", "-m", "unittest", "-q", "test_calc"]


class ProveHelpers:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.write("calc.py", SRC)

    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w") as fh:
            fh.write(text)

    def read(self, name):
        with open(os.path.join(self.dir, name), "rb") as fh:
            return fh.read()

    def prove(self, *args, old=OLD, new=NEW, cmd=CMD, file="calc.py"):
        return subprocess.run([sys.executable, BUGBAIT, "prove", *args, file, old, new, "--", *cmd],
                              cwd=self.dir, capture_output=True, text=True, timeout=120)

    def last(self, r):
        return (r.returncode, (r.stdout.strip().splitlines() or [""])[-1])

    def assertUntouched(self):
        self.assertEqual(self.read("calc.py"), SRC.encode())


class Prove(ProveHelpers, unittest.TestCase):
    def test_a_test_that_passes_then_fails_with_the_mutant_is_proven(self):
        self.write("test_calc.py", GOOD)
        r = self.prove()
        self.assertEqual(self.last(r)[0], 0, r.stdout + r.stderr)
        self.assertTrue(self.last(r)[1].startswith("PROVEN"), r.stdout)
        self.assertUntouched()

    def test_a_test_that_fails_on_the_original_is_not_proven(self):
        self.write("test_calc.py", WRONG)
        r = self.prove()
        self.assertEqual(self.last(r)[0], 10, r.stdout + r.stderr)
        self.assertIn("NOT PROVEN: fails on the original", self.last(r)[1])
        self.assertUntouched()

    def test_a_test_that_passes_with_the_mutant_does_not_kill_it(self):
        self.write("test_calc.py", WEAK)
        r = self.prove()
        self.assertEqual(self.last(r)[0], 11, r.stdout + r.stderr)
        self.assertIn("NOT PROVEN: passes with the mutant", self.last(r)[1])
        self.assertUntouched()

    def test_old_text_absent_means_the_mutant_did_not_apply(self):
        self.write("test_calc.py", GOOD)
        r = self.prove(old="a * b")
        self.assertEqual(self.last(r)[0], 12, r.stdout + r.stderr)
        self.assertIn("NOT PROVEN: the mutant did not apply", self.last(r)[1])
        self.assertIn("not in", self.last(r)[1])
        self.assertUntouched()

    def test_old_text_that_occurs_twice_is_ambiguous_and_not_applied(self):
        self.write("calc.py", "def add(a, b):\n    return a + b\n\n\ndef again(a, b):\n    return a + b\n")
        self.write("test_calc.py", GOOD)
        before = self.read("calc.py")
        r = self.prove()
        self.assertEqual(self.last(r)[0], 12, r.stdout + r.stderr)
        self.assertIn("occurs 2 times", self.last(r)[1])
        self.assertEqual(self.read("calc.py"), before)

    def test_a_missing_source_file_did_not_apply(self):
        self.write("test_calc.py", GOOD)
        r = self.prove(file="nope.py")
        self.assertEqual(self.last(r)[0], 12, r.stdout + r.stderr)

    def test_a_missing_test_file_is_its_own_reason(self):
        r = self.prove("--test", "test_nothing.py", cmd=[sys.executable, "-B", "-m", "unittest", "-q"])
        self.assertEqual(self.last(r)[0], 14, r.stdout + r.stderr)
        self.assertIn("NOT PROVEN: the candidate test is missing or cannot run", self.last(r)[1])
        self.assertUntouched()

    def test_a_command_that_cannot_start_is_unrunnable(self):
        self.write("test_calc.py", GOOD)
        r = self.prove(cmd=["no-such-runner-xyz", "test_calc"])
        self.assertEqual(self.last(r)[0], 14, r.stdout + r.stderr)
        self.assertUntouched()

    def test_test_is_appended_to_the_command_when_it_exists(self):
        self.write("test_calc.py", GOOD)
        r = self.prove("--test", "test_calc.py", cmd=[sys.executable, "-B", "-m", "unittest", "-q"])
        self.assertEqual(self.last(r)[0], 0, r.stdout + r.stderr)

    def test_test_selects_the_file_the_command_runs(self):
        self.write("test_calc.py", GOOD)
        self.write("test_weak.py", WEAK)
        r = self.prove("--test", "test_weak.py", cmd=[sys.executable, "-B", "-m", "unittest", "-q"])
        self.assertEqual(self.last(r)[0], 11, r.stdout + r.stderr)    # only the weak file ran

    def test_an_unapplicable_mutant_never_runs_the_command(self):
        r = self.prove(old="a * b", cmd=["sh", "-c", "touch ran"])
        self.assertEqual(r.returncode, 12, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "ran")))

    def test_a_file_that_became_a_link_is_not_written_and_exits_3(self):
        self.write("other.py", SRC)
        self.write("test_calc.py", "import os, unittest\n\n\nclass T(unittest.TestCase):\n    def test_it(self):\n"
                   "        if 'a - b' in open('calc.py').read():\n            os.remove('calc.py')\n            os.symlink('other.py', 'calc.py')\n")
        r = self.prove()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("FAILED TO RESTORE", r.stderr)
        self.assertEqual(self.read("other.py"), SRC.encode())

    def test_json_is_one_line_with_the_verdict_and_reason(self):
        self.write("test_calc.py", WEAK)
        r = self.prove("--json")
        lines = r.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, r.stdout)
        data = json.loads(lines[0])
        self.assertEqual((data["proven"], data["outcome"], data["exit"]), (False, "passes-with-mutant", 11))
        self.assertIn("passes with the mutant", data["reason"])
        self.assertEqual(r.returncode, 11)
        self.write("test_calc.py", GOOD)
        data = json.loads(self.prove("--json").stdout)
        self.assertEqual((data["proven"], data["outcome"], data["exit"]), (True, "proven", 0))

    def test_usage_errors_exit_2_and_run_nothing(self):
        r = subprocess.run([sys.executable, BUGBAIT, "prove", "calc.py", OLD, "--", *CMD], cwd=self.dir,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("usage", r.stderr)
        r = self.prove("--timeout", "zero")
        self.assertEqual(r.returncode, 2)
        self.assertUntouched()


    def test_a_mutant_that_does_not_parse_is_not_proven_and_the_command_never_runs(self):
        r = self.prove(old=OLD, new="a +", cmd=["sh", "-c", "touch ran"])
        self.assertEqual(self.last(r)[0], 15, r.stdout + r.stderr)
        self.assertIn("NOT PROVEN: the mutant does not compile", self.last(r)[1])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "ran")))
        self.assertUntouched()

    def test_a_mutant_that_breaks_an_import_is_proven_with_a_warning(self):
        self.write("calc.py", "import os\n\n\n" + SRC)
        self.write("test_calc.py", GOOD)
        r = self.prove(old="import os", new="import nonexistent_module_xyz")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("WARN: mutant fails to load", r.stdout)
        data = json.loads(self.prove("--json", old="import os", new="import nonexistent_module_xyz").stdout)
        self.assertEqual(data["outcome"], "proven")
        self.assertTrue(any("fails to load" in w for w in data["warnings"]), data)

    def test_a_clean_proof_has_no_warning(self):
        self.write("test_calc.py", GOOD)
        r = self.prove()
        self.assertNotIn("WARN", r.stdout)
        self.assertEqual(json.loads(self.prove("--json").stdout)["warnings"], [])

    def test_json_is_one_line_for_each_fast_outcome(self):
        self.write("test_calc.py", GOOD)
        cases = [(0, {}), (10, {"t": WRONG}), (11, {"t": WEAK}), (12, {"old": "a * b"}), (15, {"new": "a +"}),
                 (14, {"cmd": ["no-such-runner-xyz"]})]
        for code, kw in cases:
            with self.subTest(code=code):
                self.write("test_calc.py", kw.pop("t", GOOD))
                r = self.prove("--json", **kw)
                self.assertEqual(len(r.stdout.strip().splitlines()), 1, r.stdout + r.stderr)
                data = json.loads(r.stdout)
                self.assertEqual((data["exit"], r.returncode), (code, code))
                self.assertEqual(data["file"], "calc.py")
                self.assertEqual(data["proven"], code == 0)

    def test_the_mutant_run_that_cannot_start_is_unrunnable(self):
        self.write("test_calc.py", GOOD)
        r = self.prove(cmd=["sh", "-c", "grep -q 'a - b' calc.py && exit 127; exit 0"])
        self.assertEqual(self.last(r)[0], 14, r.stdout + r.stderr)
        self.assertUntouched()

    def test_a_crash_exits_2_and_says_nothing_was_proven(self):
        import importlib.machinery, importlib.util, io, contextlib, signal
        loader = importlib.machinery.SourceFileLoader("bugbait_cli", BUGBAIT)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)

        def boom(*_):
            raise RuntimeError("boom")
        mod.prove = boom
        saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                code = mod.prove_main(["calc.py", OLD, NEW, "--", *CMD])
        finally:
            for sig, h in saved.items():
                signal.signal(sig, h)
        self.assertEqual(code, 2)
        self.assertIn("nothing was proven", err.getvalue())

    def test_a_file_check_cannot_judge_goes_on_to_the_real_run(self):
        for name, text in (("notes.txt", "total = a + b\n"), ("calc.js", "function add(a, b) { return a + b; }\n"),
                           ("calc.ts", "export function add(a: number, b: number): number { return a + b; }\n")):
            with self.subTest(name=name):
                self.write(name, text)
                r = self.prove(file=name, cmd=["sh", "-c", f"grep -q 'a + b' {name}"])
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertTrue(self.last(r)[1].startswith("PROVEN"), r.stdout)

    def test_old_text_that_echoes_the_check_verdict_is_not_taken_for_it(self):
        self.write("calc.py", 'MSG = "the change does not parse"\n\n\n' + SRC)
        self.write("test_calc.py", "import unittest, calc\n\n\nclass T(unittest.TestCase):\n    def test_msg(self):\n"
                   "        self.assertEqual(calc.MSG, 'the change does not parse')\n")
        r = self.prove(old='"the change does not parse"', new='"fine"')
        self.assertEqual(self.last(r)[0], 0, r.stdout + r.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root can write a read-only file")
    def test_a_read_only_file_did_not_apply_and_is_unchanged(self):
        self.write("test_calc.py", GOOD)
        os.chmod(os.path.join(self.dir, "calc.py"), 0o444)
        r = self.prove()
        self.assertEqual(self.last(r)[0], 12, r.stdout + r.stderr)
        self.assertUntouched()


if __name__ == "__main__":
    unittest.main()
