"""`bugbait scan -- CMD`: mutation-test every Python source file in a repo, record what was judged, and on the next run
judge only the files whose inputs changed."""
import json, os, runpy, shutil, signal, subprocess, sys, tempfile, time, unittest
from unittest import mock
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
        box_off = mock.patch.dict(os.environ, {"MUTATE_JOB_MUTBOX": "off"})   # scan goes to the mutation box by default: no test reaches one
        box_off.start()
        self.addCleanup(box_off.stop)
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

    def test_cdpath_does_not_take_the_baseline_to_another_folder(self):
        decoy = os.path.join(self.tmp, "decoy")
        os.makedirs(os.path.join(decoy, "web"))
        os.makedirs(os.path.join(self.repo, "web"))
        r = self.scan(script="cd web && cd .. && python3 -m unittest -q", env={"CDPATH": decoy})
        self.assertEqual(self.judged(self.result(r)), ["calc.py", "text.py"], r.stdout + r.stderr)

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


FAKE_BOX = """#!/usr/bin/env python3
# stands in for `mutbox run`: logs the call, then answers as the box would (FAKE_BOX_SAYS: exit 2 before any verdict)
import json, os, subprocess, sys, time
args = sys.argv[1:]
cut = args.index("--")
batch = args[cut - 1]
with open(os.environ["FAKE_BOX_LOG"], "a") as fh:
    fh.write(json.dumps({"cwd": os.getcwd(), "args": args, "files": sorted({e["file"] for e in json.load(open(batch))})}) + "\\n")
if os.environ.get("FAKE_BOX_HANGS"):
    with open(os.environ["FAKE_BOX_HANGS"], "w") as fh:
        fh.write(str(os.getpid()))
    time.sleep(60)
if os.environ.get("FAKE_BOX_SAYS"):
    print(os.environ.get("FAKE_BOX_STDOUT", ""), end="")
    sys.exit(print(os.environ["FAKE_BOX_SAYS"], file=sys.stderr) or int(os.environ.get("FAKE_BOX_EXIT", "2")))
sys.exit(subprocess.run([sys.executable, os.environ["FAKE_BOX_MUTATE"], "--timeout", args[2], "--batch", batch, "--", *args[cut + 1:]]).returncode)
"""


class ScanOnTheBox(unittest.TestCase):
    """scan's batches go to the mutation box unless told to stay local."""
    setUp, git, write, runs, scan, result, judged = (Scan.setUp, Scan.git, Scan.write, Scan.runs, Scan.scan, Scan.result, Scan.judged)

    def box(self, *args, says=None, extra=None, **kw):
        fake = os.path.join(self.tmp, "mutbox")
        with open(fake, "w") as fh:
            fh.write(FAKE_BOX)
        os.chmod(fake, 0o755)
        self.boxlog = os.path.join(self.tmp, "box.log")
        env = {"MUTATE_JOB_MUTBOX": fake, "MUTBOX_TRANSPORT": "fake", "MUTBOX_ALLOW_OTHER_HOME": "1", "FAKE_BOX_LOG": self.boxlog,
               "FAKE_BOX_MUTATE": os.path.join(ROOT, "bin", "mutate")}
        if says:
            env["FAKE_BOX_SAYS"] = says
        env.update(extra or {})
        return self.scan(*args, env=env, **kw)

    def calls(self):
        try:
            with open(self.boxlog) as fh:
                return [json.loads(line) for line in fh]
        except OSError:
            return []

    def test_each_file_s_batch_goes_to_the_box_with_paths_from_the_git_top(self):
        r = self.box()
        out = self.result(r)
        self.assertEqual(self.judged(out), ["calc.py", "text.py"], r.stdout + r.stderr)
        self.assertEqual([f["ranOn"] for f in out["files"]], ["mutbox", "mutbox"])
        self.assertEqual([c["files"] for c in self.calls()], [["calc.py"], ["text.py"]])
        self.assertEqual({c["cwd"] for c in self.calls()}, {os.path.realpath(self.repo)})
        self.assertEqual(self.calls()[0]["args"][:3], ["run", "--timeout", "60"])
        self.assertNotIn("boxNote", out)
        self.assertEqual(out["caught"] + out["survived"], out["mutants"])

    def test_a_survivor_from_the_box_is_named_as_one_from_here_is(self):
        self.write("test_calc.py", "import unittest, calc, text\n\n\nclass T(unittest.TestCase):\n    def test_nothing(self):\n        pass\n")
        out = self.result(self.box())
        here = self.result(self.scan("--local", "--fresh"))
        self.assertGreater(out["survived"], 0)
        self.assertEqual(out["survivors"], here["survivors"])

    def test_local_stays_off_the_box(self):
        out = self.result(self.box("--local"))
        self.assertEqual(self.calls(), [])
        self.assertEqual([f["ranOn"] for f in out["files"]], ["local", "local"])

    def test_a_box_that_runs_nothing_is_left_after_one_try_and_the_files_are_judged_here(self):
        r = self.box(says="mutbox: could not reach a free box: `fake` busy")
        out = self.result(r)
        self.assertEqual(self.judged(out), ["calc.py", "text.py"], r.stdout + r.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual([f["ranOn"] for f in out["files"]], ["local", "local"])
        self.assertIn("could not reach a free box", out["boxNote"])
        self.assertIn("running on this machine", r.stderr)
        self.assertEqual(out["problems"], [])

    def test_from_a_folder_below_the_top_the_command_runs_there_on_the_box_too(self):
        os.makedirs(os.path.join(self.repo, "sub"))
        self.write("sub/mod.py", CALC)
        self.write("sub/test_mod.py", "import unittest, mod\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(mod.add(2, 3), 5)\n")
        r = self.box("mod.py", cwd=os.path.join(self.repo, "sub"))
        out = self.result(r)
        self.assertEqual([(f["file"], f["ranOn"]) for f in out["files"]], [("sub/mod.py", "mutbox")], r.stdout + r.stderr)
        self.assertEqual([c["files"] for c in self.calls()], [["sub/mod.py"]])
        self.assertGreater(out["caught"], 0)
        self.assertEqual(out["problems"], [])

    def test_a_box_that_drops_after_the_job_started_is_a_problem_and_is_not_rerun_here(self):
        said = "mutbox: ran on fake\nmutbox: `fake` ended with 255 after its job started; not re-running it on another box"
        r = self.box(says=said)
        out = self.result(r)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual([(f["status"], f["ranOn"]) for f in out["files"]], [("problem", "mutbox")] * 2)
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("after its job started", out["problems"][0])
        self.assertEqual(self.result(self.scan("--local"))["skipped"], 0, "a dropped file was recorded")

    def extra(self, **entry):
        path = os.path.join(self.tmp, "extra.json")
        with open(path, "w") as fh:
            json.dump([{**entry, "file": os.path.join(self.repo, entry["file"])}], fh)
        return path

    def test_a_file_the_box_is_not_sent_is_judged_here_and_the_rest_stay_on_the_box(self):
        self.write(".gitignore", "secret.py\n")
        self.write("secret.py", "def one():\n    return 1\n")
        r = self.box("--extra", self.extra(file="secret.py", old="return 1", new="return 2"))
        out = self.result(r)
        self.assertEqual({f["file"]: f["ranOn"] for f in out["files"]},
                         {"calc.py": "mutbox", "secret.py": "local", "text.py": "mutbox"}, r.stdout + r.stderr)
        self.assertEqual(out["problems"], [])
        self.assertIn("secret.py: the box is not sent this file", r.stderr)

    def test_an_entry_s_own_command_from_a_folder_below_the_top_runs_there_on_the_box(self):
        self.write("sub/mod.py", CALC)
        self.write("sub/test_mod.py", "import unittest, mod\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(mod.add(2, 3), 5)\n")
        # a change no test can see: it survives only when the command really runs (in the wrong folder it fails, which reads as caught)
        extra = self.extra(file="sub/mod.py", old="a + b", new="b + a", cmd="python3 -m unittest -q test_mod")
        r = self.box("mod.py", "--extra", extra, cwd=os.path.join(self.repo, "sub"))
        out = self.result(r)
        self.assertEqual(out["problems"], [], r.stdout + r.stderr)
        self.assertEqual([f["ranOn"] for f in out["files"]], ["mutbox"])
        self.assertEqual([("b + a" in x["line"]) for x in out["survivors"]].count(True), 1, out["survivors"])

    def test_a_longer_timeout_reaches_the_box(self):
        self.box("--timeout", "120")
        self.assertEqual(self.calls()[0]["args"][:3], ["run", "--timeout", "120"])

    def test_a_box_whose_baseline_times_out_leaves_the_files_to_be_judged_here(self):
        out = self.result(self.box(says="mutate: the baseline timed out", extra={"FAKE_BOX_EXIT": "9"}))
        self.assertEqual([f["ranOn"] for f in out["files"]], ["local", "local"])
        self.assertEqual(out["problems"], [])

    def test_a_scan_told_to_use_a_test_stand_in_for_mutate_stays_off_the_box(self):
        out = self.result(self.box(extra={"BUGBAIT_SCAN_MUTATE": f"{sys.executable} {os.path.join(ROOT, 'bin', 'mutate')}"}))
        self.assertEqual(self.calls(), [])
        self.assertEqual([f["ranOn"] for f in out["files"]], ["local", "local"])

    def test_why_a_scan_stays_here_is_said(self):
        r = self.box(extra={"MUTATE_JOB_MUTBOX": os.path.join(self.tmp, "absent")})
        self.assertIn("running on this machine: no mutbox at", r.stderr)
        self.assertNotIn("running on this machine", self.box("--fresh", extra={"MUTATE_JOB_MUTBOX": "off"}).stderr)

    def test_an_untracked_env_file_is_judged_here(self):
        self.write("local.env", "MODE=on\n")
        out = self.result(self.box("--extra", self.extra(file="local.env", old="on", new="off")))
        self.assertEqual({f["file"]: f["ranOn"] for f in out["files"]}["local.env"], "local", out)

    def test_a_box_that_exits_2_with_verdicts_keeps_them_and_is_not_rerun_here(self):
        said = "1/1 UNRESOLVED calc.py: x\n0 caught, 0 survived, 0 not run, 1 unresolved\n"
        out = self.result(self.box(says="mutate: one unresolved", extra={"FAKE_BOX_STDOUT": said}))
        self.assertEqual([(f["status"], f["ranOn"]) for f in out["files"]], [("problem", "mutbox")] * 2)
        self.assertEqual(len(self.calls()), 2)
        self.assertNotIn("boxNote", out)

    def on_box(self, run_with_cap, entries=1):
        """scan's _on_box for calc.py, in this process, with RUN_WITH_CAP standing in for the box run; mutate-job's names."""
        bugbait = runpy.run_path(BUGBAIT)
        job = runpy.run_path(os.path.join(ROOT, "bin", "mutate-job"))
        job["run_with_cap"] = run_with_cap
        here = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, here)
        bugbait["_on_box"](job, [{"old": "a + b", "new": "a - b"}] * entries, os.path.join(self.repo, "calc.py"), ["true"], 60)
        return job

    def test_the_signal_handlers_are_put_back_after_the_box_run_and_an_ignored_one_stays_ignored(self):
        def sentinel(*_):
            pass
        for sig, handler in ((signal.SIGTERM, sentinel), (signal.SIGHUP, signal.SIG_IGN)):
            self.addCleanup(signal.signal, sig, signal.signal(sig, handler))
        during = {}
        def run(*a):
            during.update({s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)})
            return None, True
        self.on_box(run)
        self.assertIsNot(during[signal.SIGTERM], sentinel)
        self.assertEqual(during[signal.SIGHUP], signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGTERM), sentinel)
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_after_the_first_stop_signal_of_a_box_run_both_are_ignored(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, sig, signal.signal(sig, signal.SIG_DFL))
        during = []
        def run(*a):
            with self.assertRaises(SystemExit) as left:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            during.extend([left.exception.code, signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)])
            return None, True
        self.on_box(run)
        self.assertEqual(during, [128 + signal.SIGTERM, signal.SIG_IGN, signal.SIG_IGN])

    def test_the_box_run_s_cap_covers_every_entry_and_not_one(self):
        for said in (None, "not a number"):
            caps = []
            with self.subTest(MUTATE_JOB_CAP=said), mock.patch.dict(os.environ):
                os.environ.pop("MUTATE_JOB_CAP", None)
                if said:
                    os.environ["MUTATE_JOB_CAP"] = said
                job = self.on_box(lambda argv, cwd, env, out, err, cap, *a: (caps.append(cap), (None, True))[1], entries=5)
                self.assertEqual(caps, [job["default_job_cap"](5, 60)])
                self.assertGreater(caps[0], 60)

    def test_a_scan_sent_sigterm_or_sighup_stops_its_box_run(self):
        self.box("--local")       # writes the stand-in box
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig.name):
                hung = os.path.join(self.tmp, f"hung-{sig.name}.pid")
                env = {**os.environ, "MUTATE_JOB_MUTBOX": os.path.join(self.tmp, "mutbox"), "MUTBOX_TRANSPORT": "fake",
                       "MUTBOX_ALLOW_OTHER_HOME": "1", "FAKE_BOX_LOG": self.boxlog, "FAKE_BOX_HANGS": hung,
                       "PYTHONDONTWRITEBYTECODE": "1"}
                p = subprocess.Popen([sys.executable, BUGBAIT, "scan", "--json", "--fresh", "--cache", self.cache, "--",
                                      "python3", "-m", "unittest", "-q"], cwd=self.repo, env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.addCleanup(p.kill)
                end = time.monotonic() + 60
                while not (os.path.exists(hung) and os.path.getsize(hung)):
                    self.assertLess(time.monotonic(), end, "the box run never started")
                    time.sleep(0.05)
                p.send_signal(sig)
                self.assertEqual(p.wait(timeout=30), 128 + sig)
                with open(hung) as fh:
                    pid = int(fh.read())
                gone = self.gone(pid)
                if not gone:
                    os.kill(pid, signal.SIGKILL)      # the stand-in's own process: leave nothing behind
                self.assertTrue(gone)

    def gone(self, pid):
        for _ in range(100):
            try:
                with open(f"/proc/{pid}/stat") as fh:
                    if fh.read().rsplit(")", 1)[1].split()[0] == "Z":
                        return True
            except OSError:
                return True
            time.sleep(0.05)
        return False

    def test_a_box_that_never_answers_is_stopped_at_the_cap_and_the_files_are_judged_here(self):
        hung = os.path.join(self.tmp, "hung.pid")
        t0 = time.monotonic()
        r = self.box(extra={"FAKE_BOX_HANGS": hung, "MUTATE_JOB_CAP": "2"})
        out = self.result(r)
        self.assertLess(time.monotonic() - t0, 40)
        self.assertEqual(self.judged(out), ["calc.py", "text.py"], r.stdout + r.stderr)
        self.assertEqual([f["ranOn"] for f in out["files"]], ["local", "local"])
        self.assertEqual(out["boxNote"], "the box did not finish in 2 s; its run was stopped")
        self.assertEqual(len(self.calls()), 1)
        with open(hung) as fh:
            self.assertTrue(self.gone(int(fh.read())))

    def test_an_interrupted_scan_stops_its_box_run(self):
        hung = os.path.join(self.tmp, "hung.pid")
        real = subprocess.run

        def interrupt(argv, **kw):
            if argv[0] != sys.executable:
                return real(argv, **kw)
            p = subprocess.Popen(argv, cwd=kw["cwd"], env=kw["env"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 preexec_fn=lambda: signal.signal(signal.SIGINT, signal.default_int_handler))
            try:
                for _ in range(600):
                    if os.path.exists(hung) and os.path.getsize(hung):
                        break
                    time.sleep(0.05)
                p.send_signal(signal.SIGINT)
                p.wait(timeout=30)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
            return p

        with mock.patch.object(subprocess, "run", interrupt):
            self.box(extra={"FAKE_BOX_HANGS": hung})
        with open(hung) as fh:
            pid = int(fh.read())
        stopped = self.gone(pid)
        if not stopped:
            os.kill(pid, signal.SIGKILL)
        self.assertTrue(stopped)


if __name__ == "__main__":
    unittest.main()
