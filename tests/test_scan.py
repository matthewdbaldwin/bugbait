"""`bugbait scan -- CMD`: mutation-test every Python source file in a repo, record what was judged, and on the next run
judge only the files whose inputs changed."""
import json, os, shutil, subprocess, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUGBAIT = os.path.join(ROOT, "bin", "bugbait")
CALC = "def add(a, b):\n    return a + b\n"
TEXT = "def twice(n):\n    return n * 2\n"
TESTS = ("import unittest, calc, text\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n"
         "        self.assertEqual(calc.add(2, 3), 5)\n\n    def test_twice(self):\n        self.assertEqual(text.twice(4), 8)\n")


class Scan(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        self.log = os.path.join(self.tmp, "runs.log")
        self.cache = os.path.join(self.tmp, "cache")
        self.git("init", "-q", "-b", "main")
        self.write("calc.py", CALC)
        self.write("text.py", TEXT)
        self.write("test_calc.py", TESTS)
        self.write("notes.md", "not code\n")

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.repo,
                              check=True, capture_output=True, text=True).stdout

    def write(self, rel, text):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def runs(self):
        try:
            with open(self.log) as fh:
                return len(fh.read().split())
        except OSError:
            return 0

    def scan(self, *args, script="python3 -m unittest -q", bugbait=BUGBAIT, env=None, cwd=None):
        cmd = ["sh", "-c", f"echo run >> {self.log}; {script}"]
        e = {k: v for k, v in os.environ.items() if k != "MUTATE_VERDICT_CACHE"}
        e["PYTHONDONTWRITEBYTECODE"] = "1"
        e.update(env or {})
        return subprocess.run([sys.executable, bugbait, "scan", "--json", "--cache", self.cache, *args, "--", *cmd],
                              cwd=cwd or self.repo, env=e, capture_output=True, text=True, timeout=120)

    def result(self, r):
        self.assertTrue(r.stdout.strip(), r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def judged(self, out):
        return sorted(f["file"] for f in out["files"] if f["status"] == "judged")

    def test_the_first_run_judges_every_source_file_and_not_tests_or_other_files(self):
        r = self.scan()
        out = self.result(r)
        self.assertEqual(self.judged(out), ["calc.py", "text.py"], r.stdout + r.stderr)
        self.assertEqual(sorted(f["file"] for f in out["files"]), ["calc.py", "text.py"])
        self.assertGreater(out["mutants"], 0)
        self.assertEqual(out["caught"] + out["survived"], out["mutants"])
        self.assertEqual(r.returncode, 0 if not out["survived"] else 1)
        self.assertIn("wallS", out)

    def test_a_second_run_over_an_unchanged_repo_judges_nothing_and_runs_no_test_command(self):
        first = self.scan()
        before = self.runs()
        self.assertGreater(before, 0)
        second = self.scan()
        out = self.result(second)
        self.assertEqual(self.runs(), before, "the second run started the test command")
        self.assertEqual(self.judged(out), [])
        self.assertEqual(out["skipped"], 2)
        self.assertEqual(out["judged"], 0)
        self.assertEqual(second.returncode, first.returncode)
        first_out = self.result(first)
        for k in ("mutants", "caught", "survived", "survivors"):
            self.assertEqual(out[k], first_out[k], k)

    def test_compiled_files_a_run_leaves_behind_are_not_tests(self):
        self.scan()
        self.write("__pycache__/test_calc.cpython-312.pyc", "compiled differently\n")
        self.write("pkg/__pycache__/test_x.cpython-312.pyc", "compiled\n")
        out = self.result(self.scan())
        self.assertEqual(self.judged(out), [])

    def test_a_file_with_no_mutants_is_recorded_too_so_the_second_run_starts_no_command(self):
        self.write("doc.py", '"""Only a docstring."""\n')
        first = self.result(self.scan())
        self.assertEqual([f["status"] for f in first["files"] if f["file"] == "doc.py"], ["empty"])
        before = self.runs()
        again = self.result(self.scan())
        self.assertEqual(self.runs(), before)
        self.assertEqual(again["judged"], 0)
        self.assertEqual(again["skipped"], 3)

    def test_a_changed_file_is_judged_alone(self):
        self.scan()
        self.write("text.py", TEXT + "\n\ndef thrice(n):\n    return n * 3\n")
        r = self.scan()
        out = self.result(r)
        self.assertEqual(self.judged(out), ["text.py"], r.stdout + r.stderr)
        self.assertEqual(out["skipped"], 1)
        again = self.result(self.scan())
        self.assertEqual(self.judged(again), [])

    def test_an_unchanged_files_survivors_are_still_reported_and_keep_the_exit_code(self):
        self.write("test_calc.py", TESTS.replace("assertEqual(calc.add(2, 3), 5)", "assertTrue(callable(calc.add))"))
        first = self.scan()
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        second = self.scan()
        out = self.result(second)
        self.assertEqual(second.returncode, 1)
        self.assertEqual(out["judged"], 0)
        self.assertTrue(any(s["file"] == "calc.py" for s in out["survivors"]), out)

    def test_a_changed_test_file_leaves_no_stale_verdict(self):
        self.scan()
        self.write("test_calc.py", TESTS.replace("assertEqual(calc.add(2, 3), 5)", "assertTrue(callable(calc.add))"))
        r = self.scan()
        out = self.result(r)
        self.assertEqual(self.judged(out), ["calc.py", "text.py"], r.stdout + r.stderr)
        self.assertTrue(any(s["file"] == "calc.py" for s in out["survivors"]), out)

    def test_a_new_test_file_judges_everything_again(self):
        self.scan()
        self.write("tests/test_more.py", "import unittest\n\n\nclass M(unittest.TestCase):\n    def test_x(self):\n        pass\n")
        out = self.result(self.scan())
        self.assertEqual(self.judged(out), ["calc.py", "text.py"])

    def test_a_changed_test_command_judges_everything_again(self):
        self.scan()
        out = self.result(self.scan(script="python3 -m unittest"))
        self.assertEqual(self.judged(out), ["calc.py", "text.py"])

    def test_a_change_to_the_tool_judges_everything_again(self):
        copy = os.path.join(self.tmp, "tool")
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "tests", "__pycache__", "benchmark"))
        tool = os.path.join(copy, "bin", "bugbait")
        self.scan(bugbait=tool)
        again = self.result(self.scan(bugbait=tool))
        self.assertEqual(self.judged(again), [])
        with open(os.path.join(copy, "bugbait", "generate.py"), "a") as fh:
            fh.write("\n# a rule changed\n")
        after = self.result(self.scan(bugbait=tool))
        self.assertEqual(self.judged(after), ["calc.py", "text.py"])

    def tool_copy(self):
        copy = tempfile.mkdtemp(prefix="tool", dir=self.tmp)
        shutil.copytree(ROOT, copy, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", "tests", "__pycache__", "benchmark"))
        return copy

    def test_fresh_also_ignores_the_cached_verdicts_of_each_mutant(self):
        self.write("use.py", "import calc\n\n\ndef inc(x):\n    return calc.add(x, 1)\n")
        self.write("test_use.py", "import unittest, use\n\n\nclass U(unittest.TestCase):\n    def test_inc(self):\n"
                   "        self.assertEqual(use.inc(2), 3)\n")
        first = {f["file"]: f for f in self.result(self.scan())["files"]}
        self.assertEqual(first["use.py"]["survived"], 0)
        self.write("calc.py", "def add(a, b):\n    if a == 2 and b != 3:\n        return 3\n    return a + b\n")
        out = {f["file"]: f for f in self.result(self.scan("--fresh"))["files"]}
        self.assertEqual(out["use.py"]["status"], "judged")
        self.assertGreater(out["use.py"]["survived"], 0, out["use.py"])
        self.assertEqual(self.judged(self.result(self.scan())), [])       # and --fresh wrote the new records

    def test_the_directory_the_command_runs_in_is_part_of_the_record(self):
        script = "test -f calc.py && python3 -m unittest -q"
        self.assertEqual(self.scan(script=script).returncode, 0)
        os.makedirs(os.path.join(self.repo, "sub"))
        r = self.scan(script=script, cwd=os.path.join(self.repo, "sub"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_a_record_of_the_wrong_shape_is_a_missing_record(self):
        self.scan()
        records = os.path.join(self.cache, "files")
        names = sorted(os.listdir(records))
        self.assertEqual(len(names), 2)
        for name, bad in zip(names, ("[]", '{"mutants": 1}')):
            with open(os.path.join(records, name), "w") as fh:
                fh.write(bad)
        r = self.scan()
        self.assertEqual(self.judged(self.result(r)), ["calc.py", "text.py"], r.stderr)
        for bad in ("[]", "{}", '{"mutants": 3, "caught": 3, "survived": 0, "survivors": 5}', '"x"', "null",
                    '{"mutants": 5, "caught": 1, "survived": 1, "survivors": [{"kind": "SURVIVED", "line": "x"}]}',
                    '{"mutants": 2, "caught": 1, "survived": 1, "survivors": []}',
                    '{"mutants": 0, "caught": -1, "survived": 1, "survivors": [{"kind": "SURVIVED", "line": "x"}]}',
                    '{"mutants": 1, "caught": 0, "survived": 1, "survivors": [{"kind": 5, "line": "x"}]}',
                    '{"mutants": 0, "caught": 0, "survived": 0, "survivors": {}}',
                    "[" * 100000):
            for name in os.listdir(records):
                with open(os.path.join(records, name), "w") as fh:
                    fh.write(bad)
            r = self.scan()
            self.assertEqual(self.judged(self.result(r)), ["calc.py", "text.py"], bad + r.stderr)

    def test_a_change_to_any_part_of_the_tool_judges_everything_again(self):
        for part in ("bin/mutate", "bugbait/limits.py"):
            copy = self.tool_copy()
            tool = os.path.join(copy, "bin", "bugbait")
            self.scan(bugbait=tool)
            self.assertEqual(self.judged(self.result(self.scan(bugbait=tool))), [], part)
            with open(os.path.join(copy, part), "a") as fh:
                fh.write("\n# changed\n")
            self.assertEqual(self.judged(self.result(self.scan(bugbait=tool))), ["calc.py", "text.py"], part)

    def test_a_file_edited_during_the_scan_is_not_recorded_under_the_old_bytes(self):
        script = "[ -e touched ] || { echo '# edited' >> text.py; touch touched; }; python3 -m unittest -q"
        r = self.scan(script=script)
        out = self.result(r)
        status = {f["file"]: f["status"] for f in out["files"]}
        self.assertEqual(status["text.py"], "problem", out)
        self.assertTrue(any("changed during the scan" in p for p in out["problems"]), out)
        self.assertEqual(r.returncode, 2)
        again = {f["file"]: f["status"] for f in self.result(self.scan(script=script))["files"]}
        self.assertEqual(again["calc.py"], "unchanged")
        self.assertEqual(again["text.py"], "judged")

    def test_the_sample_size_and_seed_are_part_of_the_record(self):
        self.scan("--max", "2", "--seed", "1")
        self.assertEqual(self.judged(self.result(self.scan("--max", "2", "--seed", "1"))), [])
        self.assertEqual(self.judged(self.result(self.scan("--max", "2", "--seed", "2"))), ["calc.py", "text.py"])
        self.assertEqual(self.judged(self.result(self.scan("--max", "3", "--seed", "2"))), ["calc.py", "text.py"])

    def test_a_copy_of_a_file_under_another_path_is_judged_not_skipped(self):
        self.scan()
        self.write("calc_copy.py", CALC)
        out = self.result(self.scan())
        self.assertEqual(self.judged(out), ["calc_copy.py"])

    def fresh_dirs(self, tmpdir):
        return [n for n in os.listdir(tmpdir) if n.startswith("bugbait-scan-fresh-")]

    def test_the_throwaway_cache_of_fresh_is_removed_after_a_clean_run_and_after_a_problem(self):
        scratch = os.path.join(self.tmp, "scratch")
        os.makedirs(scratch)
        r = self.scan("--fresh", env={"TMPDIR": scratch})
        self.assertIn(r.returncode, (0, 1), r.stderr)
        self.assertEqual(self.fresh_dirs(scratch), [])
        script = "[ -e touched ] || { echo '# edited' >> text.py; touch touched; }; python3 -m unittest -q"
        r = self.scan("--fresh", script=script, env={"TMPDIR": scratch})
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertEqual(self.fresh_dirs(scratch), [])

    def test_a_replaced_mutate_is_announced_on_stderr_and_in_the_usage_text(self):
        stub = os.path.join(self.tmp, "same.py")
        with open(stub, "w") as fh:
            fh.write("import subprocess, sys\nsys.exit(subprocess.run([sys.executable, *sys.argv[1:]]).returncode)\n")
        mutate = os.path.join(ROOT, "bin", "mutate")
        r = self.scan(env={"BUGBAIT_SCAN_MUTATE": f"{sys.executable} {stub} {mutate}"})
        self.assertIn("BUGBAIT_SCAN_MUTATE", r.stderr)
        self.assertNotIn("BUGBAIT_SCAN_MUTATE", self.scan().stderr)
        h = subprocess.run([sys.executable, BUGBAIT, "scan", "--help"], capture_output=True, text=True)
        self.assertIn("BUGBAIT_SCAN_MUTATE", h.stdout)
        self.assertIn("tests only", h.stdout)

    def test_a_run_that_lost_a_verdict_line_is_not_recorded(self):
        stub = os.path.join(self.tmp, "drop_one.py")
        with open(stub, "w") as fh:
            fh.write("import subprocess, sys\nr = subprocess.run([sys.executable, sys.argv[1], *sys.argv[2:]], capture_output=True, text=True)\n"
                     "lines = r.stdout.splitlines()\nfor i, l in enumerate(lines):\n    if l[:1].isdigit():\n        del lines[i]; break\n"
                     "print(chr(10).join(lines)); sys.exit(r.returncode)\n")
        mutate = os.path.join(ROOT, "bin", "mutate")
        r = self.scan(env={"BUGBAIT_SCAN_MUTATE": f"{sys.executable} {stub} {mutate}"})
        out = self.result(r)
        self.assertEqual(r.returncode, 2, out)
        self.assertEqual(out["judged"], 2)
        self.assertEqual(self.judged(self.result(self.scan())), ["calc.py", "text.py"])

    def test_a_symlinked_source_file_is_not_a_source_file(self):
        os.symlink("calc.py", os.path.join(self.repo, "link.py"))
        out = self.result(self.scan())
        self.assertEqual(sorted(f["file"] for f in out["files"]), ["calc.py", "text.py"])

    def test_fresh_ignores_the_records(self):
        self.scan()
        out = self.result(self.scan("--fresh"))
        self.assertEqual(self.judged(out), ["calc.py", "text.py"])

    def test_a_red_baseline_exits_2_and_records_nothing(self):
        self.write("test_calc.py", TESTS.replace("5)", "6)", 1))
        r = self.scan()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("fails on the unchanged tree", r.stderr)
        self.assertEqual(r.stdout.strip(), "")
        self.write("test_calc.py", TESTS)
        out = self.result(self.scan())
        self.assertEqual(self.judged(out), ["calc.py", "text.py"])

    def test_a_run_that_could_not_finish_is_not_recorded(self):
        script = "n=$(cat count 2>/dev/null || echo 0); echo $((n+1)) > count; [ $n -lt $(cat limit) ] && python3 -m unittest -q"
        self.write("limit", "1")
        r = self.scan(script=script)       # the scan's own baseline passes, every later run of the command fails
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        out = self.result(r)
        self.assertEqual(out["judged"], 2)
        self.assertEqual(len(out["problems"]), 2, out)
        os.unlink(os.path.join(self.repo, "count"))
        self.write("limit", "1000")
        again = self.result(self.scan(script=script))
        self.assertEqual(self.judged(again), ["calc.py", "text.py"])

    def test_paths_on_the_command_line_pick_the_files(self):
        out = self.result(self.scan("calc.py"))
        self.assertEqual([f["file"] for f in out["files"]], ["calc.py"])

    def test_extra_drafted_mutants_join_their_file_and_are_part_of_its_record(self):
        extra = os.path.join(self.tmp, "extra.json")
        with open(extra, "w") as fh:
            json.dump([{"file": "calc.py", "old": "a + b", "new": "a - b", "id": "drafted"}], fh)
        base = self.result(self.scan())["mutants"]
        out = self.result(self.scan("--extra", extra))
        self.assertEqual(self.judged(out), ["calc.py"])
        self.assertEqual(out["mutants"], base + 1)
        self.assertEqual(self.judged(self.result(self.scan("--extra", extra))), [])

    def test_the_default_output_names_each_file_and_the_totals(self):
        r = subprocess.run([sys.executable, BUGBAIT, "scan", "--cache", self.cache, "--", "python3", "-m", "unittest", "-q"],
                           cwd=self.repo, capture_output=True, text=True, timeout=120)
        self.assertIn("calc.py: judged", r.stdout)
        r = subprocess.run([sys.executable, BUGBAIT, "scan", "--cache", self.cache, "--", "python3", "-m", "unittest", "-q"],
                           cwd=self.repo, capture_output=True, text=True, timeout=120)
        self.assertIn("calc.py: unchanged", r.stdout)
        self.assertIn("2 unchanged", r.stdout.strip().splitlines()[-1])

    def test_the_tree_is_left_as_it_was(self):
        self.git("add", "-A", ".")
        self.git("commit", "-qm", "x")
        self.scan()
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_without_a_command_or_outside_git_it_is_a_usage_error(self):
        r = subprocess.run([sys.executable, BUGBAIT, "scan"], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run([sys.executable, BUGBAIT, "scan", "--", "true"], cwd=d, capture_output=True, text=True,
                               env={**os.environ, "GIT_CEILING_DIRECTORIES": os.path.dirname(d)})
            self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
