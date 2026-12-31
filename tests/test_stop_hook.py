"""Tests for bin/bugbait-stop-hook: the Claude Code Stop hook that mutation-tests what the agent changed.

Each test builds a small git repo (a tiny module and its test, then an uncommitted change: the fixture diff) and feeds
the hook the JSON Claude Code would. The model is a fake command (BUGBAIT_ASK_CMD) that plays a canned reply; the
real mutation-propose, mutate-job and mutate do the rest, in a temporary copy of the tree. No network.
"""
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "bin")
HOOK = os.path.join(BIN, "bugbait-stop-hook")

CALC_V1 = "def add(a, b):\n    return a + b\n"
CALC_V2 = CALC_V1 + "\n\ndef sign(x):\n    if x > 0:\n        return 1\n    return 0\n"
TEST_V1 = ("import unittest\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n"
           "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n\nif __name__ == '__main__':\n    unittest.main()\n")
# sign(0) is never asked, so `x > 0` -> `x >= 0` survives; `a + b` -> `a - b` is caught
TEST_V2 = TEST_V1.replace("from calc import add", "from calc import add, sign").replace(
    "\n\nif __name__", "\n    def test_sign(self):\n        self.assertEqual(sign(5), 1)\n        self.assertEqual(sign(-3), 0)\n\n\nif __name__")

SURVIVOR = {"file": "src/calc.py", "old": "x > 0", "new": "x >= 0", "label": "boundary"}
CAUGHT = {"file": "src/calc.py", "old": "a + b", "new": "a - b", "label": "operator"}

FAKE_ASK = """#!/bin/sh
echo run >> "$FAKE_DIR/asked"
cat > "$FAKE_DIR/prompt"
cat "$FAKE_DIR/reply"
"""

# A mutate-job stand-in. The canary batch (is the copy of the file what the tests run?) is answered "caught"; the real
# batch gets the reply in $FAKE_DIR/job-reply and the exit code in job-exit, or "still running" without them.
FAKE_JOB = """#!/bin/sh
echo "$*" >> "$FAKE_DIR/job-calls"
echo "MUTBOX=$MUTATE_JOB_MUTBOX" >> "$FAKE_DIR/job-env"
[ "$1" = gate ] || exit 0
case "$2" in
  */canary.json)
    if [ -f "$FAKE_DIR/canary-reply" ]; then cat "$FAKE_DIR/canary-reply"; exit "$(cat "$FAKE_DIR/canary-exit" 2>/dev/null || echo 2)"; fi
    echo '{"total": 1, "caught": 1, "survived": 0, "survivors": [], "restored": true, "problem": ""}'; exit 0;;
esac
if [ -f "$FAKE_DIR/job-reply" ]; then cat "$FAKE_DIR/job-reply"; exit "$(cat "$FAKE_DIR/job-exit")"; fi
echo '{"running": true, "job": "j-fake", "phase": "mutate"}'; exit 10
"""

SLOW_ASK = FAKE_ASK.replace('cat "$FAKE_DIR/reply"', 'sleep 8\ncat "$FAKE_DIR/reply"')


def sh(*argv, cwd, env=None):
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, check=True)


def running(pid):
    """Is PID a live process (not gone, and not a zombie)?"""
    try:
        with open("/proc/%d/stat" % pid) as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return not os.path.isdir("/proc/self")


# Each job of mutants is still running when the hook's time is up, and ends with $FAKE_DIR/final once cancelled;
# with $FAKE_DIR/earlier, the first of them ends with that instead. The canary is caught.
STOPPED_JOB = """#!/bin/sh
[ "$1" = wait ] && { cat "$FAKE_DIR/final"; exit 130; }
[ "$1" = gate ] || exit 0
case "$2" in
  */canary.json) echo '{"total": 1, "caught": 1, "survived": 0, "survivors": [], "restored": true, "problem": ""}'; exit 0;;
esac
if [ -f "$FAKE_DIR/earlier" ]; then cat "$FAKE_DIR/earlier"; rm "$FAKE_DIR/earlier"; exit 0; fi
if [ -f "$FAKE_DIR/running" ]; then cat "$FAKE_DIR/running"; else echo '{"running": true, "done": 1}'; fi
exit 10
"""


class Base(unittest.TestCase):
    GENERATE = "0"      # most tests drive the model's mutants alone; the Generated tests leave the setting unset

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.finish_jobs)                                    # runs first: cleanups are last in, first out
        t = os.path.realpath(self.tmp.name)
        self.fake, self.repo = os.path.join(t, "fake"), os.path.join(t, "repo")
        os.makedirs(self.fake)
        os.makedirs(os.path.join(self.repo, "src"))
        os.makedirs(os.path.join(self.repo, "tests"))
        self.ask = self.script("fake-model", FAKE_ASK)
        self.reply([SURVIVOR, CAUGHT])
        sh("git", "init", "-q", "-b", "main", cwd=self.repo)
        sh("git", "config", "user.name", "t", cwd=self.repo)
        sh("git", "config", "user.email", "t@example.com", cwd=self.repo)
        self.write("src/calc.py", CALC_V1)
        self.write("tests/test_calc.py", TEST_V1)
        sh("git", "add", ".", cwd=self.repo)
        sh("git", "commit", "-qm", "v1", cwd=self.repo)

    def finish_jobs(self):
        """A job the hook cancelled can still be writing when the hook returns: wait for it before removing its files."""
        jobs = os.path.join(self.fake, "jobs")
        for job in os.listdir(jobs) if os.path.isdir(jobs) else []:
            subprocess.run([sys.executable, os.path.join(BIN, "mutate-job"), "wait", job, "--max-wait", "30"],
                           capture_output=True, env=self.env(), stdin=subprocess.DEVNULL, timeout=60)

    def write(self, rel, text):
        with open(os.path.join(self.repo, rel), "w") as fh:
            fh.write(text)

    def change(self):
        """The fixture diff: an uncommitted change that adds sign() and its tests."""
        self.write("src/calc.py", CALC_V2)
        self.write("tests/test_calc.py", TEST_V2)

    def script(self, name, body):
        path = os.path.join(self.fake, name)
        with open(path, "w") as fh:
            fh.write(body)
        os.chmod(path, 0o755)
        return path

    def reply(self, entries):
        with open(os.path.join(self.fake, "reply"), "w") as fh:
            fh.write(entries if isinstance(entries, str) else json.dumps(entries))

    def asked(self):
        try:
            with open(os.path.join(self.fake, "asked")) as fh:
                return len(fh.read().split())
        except OSError:
            return 0

    def env(self, env=None, model=True):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("BUGBAIT_", "MUTATION_PROPOSE_", "MUTATE_"))}
        e["FAKE_DIR"] = self.fake
        e["MUTATE_JOB_DIR"] = os.path.join(self.fake, "jobs")
        e["HEAVY_LOCK"] = "off"
        if model:
            e["BUGBAIT_ASK_CMD"] = self.ask
        if self.GENERATE:
            e["BUGBAIT_HOOK_GENERATE"] = self.GENERATE
        e.update(env or {})
        return e

    def hook(self, payload=None, env=None, cwd=None, raw=None, model=True):
        e = self.env(env, model)
        p = {"cwd": cwd or self.repo, "session_id": "s1", "stop_hook_active": False}
        p.update(payload or {})
        r = subprocess.run([sys.executable, HOOK], input=raw if raw is not None else json.dumps(p), capture_output=True,
                           text=True, env=e, timeout=300, cwd=self.fake)
        self.assertEqual(r.returncode, 0, r.stderr)           # the hook never fails the turn
        r.out = json.loads(r.stdout) if r.stdout.strip() else None
        return r

    def log_rows(self):
        try:
            with open(os.path.join(self.repo, ".git", "bugbait-hook", "log.jsonl")) as fh:
                return [json.loads(x) for x in fh if x.strip()]
        except OSError:
            return []

    def checked(self):
        """The files state.json would not check again in session s1."""
        try:
            with open(os.path.join(self.repo, ".git", "bugbait-hook", "state.json")) as fh:
                seen = json.load(fh).get("s1", {})
        except OSError:
            return []
        return sorted(seen)

    def diagnose(self, r):
        """Everything known about a hook run that did not do what was expected."""
        jobs = os.path.join(self.fake, "jobs")
        out = ["hook output: %r" % r.stdout, "hook stderr: %r" % r.stderr, "log rows: %r" % self.log_rows()]
        for job in sorted(os.listdir(jobs)) if os.path.isdir(jobs) else []:
            try:
                with open(os.path.join(jobs, job, "result.json")) as fh:
                    out.append("job %s: %s" % (job, fh.read().strip()))
            except OSError:
                out.append("job %s: no result" % job)
        return "\n".join(out)

    def assertAllowed(self, r, note=None):
        """The turn may end: no block, and a one-line note when one is wanted."""
        if r.out is not None:
            self.assertNotIn("decision", r.out)
        if note is None:
            self.assertIsNone(r.out, r.stdout)
        else:
            self.assertIn(note, r.out["systemMessage"])
            self.assertNotIn("\n", r.out["systemMessage"])


class Survivors(Base):
    def test_a_surviving_mutant_is_handed_back_as_file_line_mutant_and_test_command(self):
        self.change()
        r = self.hook()
        self.assertEqual(r.out["decision"], "block")
        lines = r.out["reason"].splitlines()
        self.assertEqual(len(lines), 2, r.out["reason"])                    # one header line, one survivor
        self.assertIn("src/calc.py:6  x > 0 -> x >= 0", lines[1])
        self.assertIn("python3 -B -m unittest discover -f -s tests -p test_calc.py", lines[1])
        self.assertNotIn("a - b", r.out["reason"])                           # the caught mutant is not listed
        self.assertEqual(self.log_rows()[-1]["survived"], 1)

    def test_a_new_untracked_source_file_is_tested_too(self):
        self.write("src/shape.py", "def big(n):\n    return n > 10\n")
        self.write("tests/test_shape.py",
                   "import unittest\nfrom shape import big\n\n\nclass T(unittest.TestCase):\n"
                   "    def test_big(self):\n        self.assertTrue(big(50))\n")
        self.reply([{"file": "src/shape.py", "old": "n > 10", "new": "n >= 10"}])
        r = self.hook()
        self.assertEqual(r.out["decision"], "block")
        self.assertIn("src/shape.py:2  n > 10 -> n >= 10", r.out["reason"])

    def test_all_caught_lets_the_turn_end_with_a_note(self):
        self.change()
        self.reply([CAUGHT])
        r = self.hook()
        self.assertAllowed(r, "were caught")

    def test_the_tree_is_left_as_it_was(self):
        self.change()
        before = sh("git", "status", "--short", cwd=self.repo).stdout
        with open(os.path.join(self.repo, "src", "calc.py")) as fh:
            src = fh.read()
        self.hook()
        self.assertEqual(sh("git", "status", "--short", cwd=self.repo).stdout, before)
        with open(os.path.join(self.repo, "src", "calc.py")) as fh:
            self.assertEqual(fh.read(), src)

    def test_the_diff_goes_to_the_model_and_only_the_source_files_diff(self):
        self.change()
        self.hook()
        with open(os.path.join(self.fake, "prompt")) as fh:
            prompt = fh.read()
        self.assertIn("def sign(x)", prompt)
        self.assertNotIn("test_sign", prompt)                                # test files are never mutated or sent


FUTURE = "from __future__ import annotations\n"
# what can stand above a module's first statement, and so above the canary
HEADS = {
    "future": FUTURE,
    "docstring": '"""Sums.\n\nMore."""\n' + FUTURE,
    "shebang-and-cookie": "#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n" + FUTURE,
    "byte-order-mark": "\ufeff" + FUTURE,
    "several": '"""Sums."""\n# why\n' + FUTURE + "\nfrom __future__ import division  # and\n",
    "parenthesised": "from __future__ import (  # (\n    annotations,\n    division,\n)\n",
    "more-on-the-line": "'''caf\u00e9'''; from __future__ import annotations; import os\n",
    "no-newline-after-a-backslash": "from __future__ \\\n    import annotations\r\n",
    "decorated-first": "#!/usr/bin/env python3\n@staticmethod\ndef one():\n    return 1\n",
}


class Canary(Base):
    """The canary breaks the module on import wherever it has to go, and a file it could not check is not forgotten."""

    def test_a_file_is_tested_whatever_stands_above_its_first_statement(self):
        for name, head in HEADS.items():
            with self.subTest(name):
                self.change()
                self.write("src/calc.py", head + CALC_V2)
                r = self.hook({"session_id": name})
                self.assertEqual((r.out or {}).get("decision"), "block", self.diagnose(r))

    def test_a_module_of_nothing_but_its_future_import_and_comments_is_broken_too(self):
        for name, text in (("future", "# a\n" + FUTURE.rstrip("\n")), ("comment", "# a")):
            with self.subTest(name):
                self.write("src/calc.py", text)
                self.write("tests/test_calc.py", "import unittest\nimport calc\n\n\nclass T(unittest.TestCase):\n"
                                                 "    def test_it(self):\n        pass\n")
                self.hook({"session_id": name})
                self.assertNotIn("canary", json.dumps(self.log_rows()[-1]))
                self.assertIn(self.log_rows()[-1]["outcomes"], (["nothing-to-mutate"], ["propose-empty"]))

    def test_the_canary_raises_before_anything_but_a_docstring_and_future_imports_runs(self):
        cases = {"an-import-after-the-docstring": '"""Doc."""\nfrom no_such_module import x\n',
                 "a-call-first": "no_such_name()\n",
                 "a-decorator-in-parentheses": "@(\n    no_such_name\n)\ndef f():\n    pass\n",
                 "a-form-feed-before-a-decorator": "\x0c@no_such_name\ndef f():\n    pass\n",
                 "a-shebang-and-a-form-feed": "#!/usr/bin/env python3\n\x0c@no_such_name\ndef f():\n    pass\n"}
        bindir = Allows.fake_job_dir(self)
        job = os.path.join(bindir, "mutate-job")
        with open(job, "w") as fh:                                   # keeps the batch it is handed
            fh.write(FAKE_JOB.replace("#!/bin/sh\n", '#!/bin/sh\n[ "$1" = gate ] && cp "$2" "$FAKE_DIR/batch"\n'))
        with open(os.path.join(self.fake, "canary-reply"), "w") as fh:
            json.dump({"problem": "stop here", "restored": True}, fh)
        for name, text in cases.items():
            with self.subTest(name):
                self.write("src/calc.py", text)
                self.hook({"session_id": name}, env={"BUGBAIT_HOOK_BIN": bindir})
                with open(os.path.join(self.fake, "batch")) as fh:
                    broken = json.load(fh)[0]["new"]
                os.remove(os.path.join(self.fake, "batch"))           # the next case must write its own
                with self.assertRaisesRegex(RuntimeError, "bugbait canary"):
                    exec(compile(broken, "calc.py", "exec"), {})
                if text.startswith("#!"):
                    self.assertEqual(broken.splitlines()[0], text.splitlines()[0])

class Guards(Base):
    def test_a_hook_that_is_already_continuing_does_not_run_again(self):
        self.change()
        r = self.hook({"stop_hook_active": True})
        self.assertAllowed(r)
        self.assertEqual(self.asked(), 0)

    def test_a_hook_started_inside_the_hook_does_not_run(self):
        self.change()
        r = self.hook(env={"BUGBAIT_HOOK_ACTIVE": "1"})
        self.assertAllowed(r)
        self.assertEqual(self.asked(), 0)

    def test_the_children_are_told_they_are_inside_the_hook(self):
        self.change()
        self.reply([CAUGHT])
        self.script("fake-model", FAKE_ASK.replace("cat >", 'echo "G=$BUGBAIT_HOOK_ACTIVE" > "$FAKE_DIR/guard"; cat >'))
        self.hook()
        with open(os.path.join(self.fake, "guard")) as fh:
            self.assertEqual(fh.read().strip(), "G=1")

    def test_a_file_already_checked_is_not_checked_again_until_it_changes(self):
        self.change()
        self.assertEqual(self.hook().out["decision"], "block")
        self.assertEqual(self.asked(), 1)
        self.assertAllowed(self.hook())                                      # next turn, nothing new
        self.assertEqual(self.asked(), 1)
        self.write("src/calc.py", CALC_V2 + "\n\ndef neg(x):\n    return -x\n")
        self.reply([{"file": "src/calc.py", "old": "return -x", "new": "return x"}])
        self.assertEqual(self.hook().out["decision"], "block")
        self.assertEqual(self.asked(), 2)

    def test_a_different_session_checks_again(self):
        self.change()
        self.hook()
        self.hook({"session_id": "s2"})
        self.assertEqual(self.asked(), 2)

    def test_a_cap_on_files_says_how_many_were_left_out(self):
        self.change()
        self.write("src/other.py", "def one():\n    return 1\n")
        self.write("tests/test_other.py", "import unittest\nfrom other import one\n\n\nclass T(unittest.TestCase):\n"
                                          "    def test_one(self):\n        self.assertEqual(one(), 1)\n")
        os.utime(os.path.join(self.repo, "src", "calc.py"), (1, 1))          # calc.py is the older write
        self.reply([{"file": "src/other.py", "old": "return 1", "new": "return 2"}])
        r = self.hook(env={"BUGBAIT_HOOK_MAX_FILES": "1"})
        self.assertAllowed(r, "1 more changed file(s) not tested (limit 1 per turn)")
        self.assertEqual(self.asked(), 1)


class Allows(Base):
    """Every failure path ends the turn; the note says why in one line and the log keeps the code."""

    def test_no_changed_files_is_silent(self):
        r = self.hook()
        self.assertAllowed(r)
        self.assertEqual(self.asked(), 0)
        self.assertEqual(self.log_rows()[-1]["outcome"], "no-changes")

    def test_only_test_files_or_other_languages_changed_is_silent(self):
        self.write("tests/test_calc.py", TEST_V2)
        self.write("README.md", "hi\n")
        self.write("app.rb", "x = 1\n")
        r = self.hook()
        self.assertAllowed(r)
        self.assertEqual(self.asked(), 0)

    def test_a_changed_file_with_no_test_module_is_noted(self):
        self.write("src/lonely.py", "def f():\n    return 1\n")
        r = self.hook()
        self.assertAllowed(r, "no test module found for src/lonely.py")
        self.assertEqual(self.asked(), 0)
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["no-test"])

    def test_no_model_configured_is_noted(self):
        self.change()
        r = self.hook(model=False)
        self.assertAllowed(r, "mutation-propose could not run for src/calc.py")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["propose-failed"])

    def test_a_model_that_cannot_be_run_is_noted(self):
        self.change()
        r = self.hook(env={"BUGBAIT_ASK_CMD": "/nonexistent/model"})
        self.assertAllowed(r, "mutation-propose could not run")

    def test_a_reply_that_is_not_json_is_noted(self):
        self.change()
        self.reply("I could not think of any mutants, sorry.")
        r = self.hook()
        self.assertAllowed(r, "mutation-propose could not run for src/calc.py")

    def test_a_reply_whose_every_entry_is_rejected_is_noted(self):
        self.change()
        self.reply([{"file": "src/calc.py", "old": "not in the file", "new": "x"}])
        r = self.hook()
        self.assertAllowed(r, "no usable mutant proposed for src/calc.py")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["propose-empty"])

    def test_a_red_baseline_is_noted_and_not_marked_checked(self):
        self.change()
        self.write("tests/test_calc.py", TEST_V2.replace("sign(5), 1", "sign(5), 99"))
        r = self.hook()
        self.assertAllowed(r, "no mutants run for src/calc.py")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["baseline-red"])
        self.write("tests/test_calc.py", TEST_V2)                            # fixed: the next stop checks it
        self.assertEqual(self.hook().out["decision"], "block")

    def fake_job_dir(self):
        """A tool directory with the real mutation-propose and a mutate-job that never finishes."""
        bindir = os.path.join(self.fake, "bin")
        os.makedirs(bindir)
        os.symlink(os.path.join(BIN, "mutation-propose"), os.path.join(bindir, "mutation-propose"))
        self.script("mutate-job", FAKE_JOB)
        os.rename(os.path.join(self.fake, "mutate-job"), os.path.join(bindir, "mutate-job"))
        return bindir

    def test_a_run_that_outlasts_the_budget_is_cancelled_and_noted(self):
        self.change()
        bindir = self.fake_job_dir()
        r = self.hook(env={"BUGBAIT_HOOK_BIN": bindir})
        self.assertAllowed(r, "timed out and was cancelled")
        with open(os.path.join(self.fake, "job-calls")) as fh:
            calls = fh.read().splitlines()
        self.assertTrue(calls[0].startswith("gate "), calls)
        gates = [c for c in calls if c.startswith("gate ")]
        args = gates[-1].split()
        for flag in ("--max-wait", "--job-cap"):                              # both inside the 300 s budget
            self.assertLess(int(args[args.index(flag) + 1]), 300, calls[0])
        self.assertTrue(calls[2].startswith("cancel --batch "), calls)
        self.assertEqual(calls[2].split()[-1], gates[-1].split()[1])         # the job of the batch that was run
        with open(os.path.join(self.fake, "job-env")) as fh:
            self.assertEqual(fh.read().split()[0], "MUTBOX=off")             # source never leaves the machine
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["job-timeout"])

    def test_a_file_the_budget_cannot_fit_is_left_and_noted(self):
        self.change()
        self.write("src/other.py", "def one():\n    return 1\n")
        self.write("tests/test_other.py", "import unittest\n")
        os.utime(os.path.join(self.repo, "src", "other.py"), (1, 1))         # calc.py goes first
        self.script("fake-model", FAKE_ASK.replace("cat \"$FAKE_DIR/reply\"", "sleep 6\ncat \"$FAKE_DIR/reply\""))
        r = self.hook(env={"BUGBAIT_HOOK_BIN": self.fake_job_dir(), "BUGBAIT_HOOK_BUDGET": "20"})
        self.assertAllowed(r, "out of time before src/other.py")
        self.assertEqual(self.asked(), 1)
        self.assertIn("budget", self.log_rows()[-1]["outcomes"])

    def test_a_file_whose_check_failed_is_checked_again_next_time(self):
        self.change()
        self.assertAllowed(self.hook(model=False), "could not run")
        self.assertEqual(self.hook().out["decision"], "block")

    def test_a_missing_tool_is_noted(self):
        self.change()
        r = self.hook(env={"BUGBAIT_HOOK_BIN": os.path.join(self.fake, "nowhere")})
        self.assertAllowed(r, "was not found")

    def test_a_directory_that_is_not_a_git_tree_is_noted(self):
        r = self.hook(cwd=self.fake)
        self.assertAllowed(r, "git failed")

    def test_git_that_cannot_run_is_noted(self):
        self.change()
        r = self.hook(env={"PATH": "/nonexistent"})
        self.assertAllowed(r, "git is not available")

    def test_garbage_on_stdin_is_not_a_crash(self):
        self.assertAllowed(self.hook(raw="not json"), "git failed")       # no cwd given: the process's, not a git tree

    def test_the_test_command_can_be_overridden(self):
        self.change()
        cmd = "PYTHONPATH=src python3 -B -m unittest {test}"
        r = self.hook(env={"BUGBAIT_HOOK_TEST_CMD": cmd})
        self.assertEqual((r.out or {}).get("decision"), "block", self.diagnose(r))
        self.assertIn("(run: PYTHONPATH=src python3 -B -m unittest tests/test_calc.py)", r.out["reason"])


class Review(Base):
    """Cases a review of the first version found: nothing may be dropped, mis-reported or sent by mistake."""

    def job_replies(self, reply, code):
        with open(os.path.join(self.fake, "job-reply"), "w") as fh:
            fh.write(json.dumps(reply))
        with open(os.path.join(self.fake, "job-exit"), "w") as fh:
            fh.write(str(code))
        return {"BUGBAIT_HOOK_BIN": self.fake_job_dir()}

    def result(self, **kw):
        r = {"total": 2, "caught": 1, "survived": 1, "notRun": 0, "survivors": [{"id": "1", "line": "1/2 SURVIVED x"}],
             "restored": True, "problem": ""}
        r.update(kw)
        return r

    def fake_job_dir(self):
        bindir = os.path.join(self.fake, "bin")
        os.makedirs(bindir, exist_ok=True)
        link = os.path.join(bindir, "mutation-propose")
        if not os.path.exists(link):
            os.symlink(os.path.join(BIN, "mutation-propose"), link)
        self.script("mutate-job", FAKE_JOB)
        os.replace(os.path.join(self.fake, "mutate-job"), os.path.join(bindir, "mutate-job"))
        return bindir

    def state(self):
        try:
            with open(os.path.join(self.repo, ".git", "bugbait-hook", "state.json")) as fh:
                return json.load(fh)
        except OSError:
            return {}

    # survivors are never dropped
    def test_survivors_are_reported_when_the_proposer_log_gives_entries_their_own_ids(self):
        self.change()
        r = self.hook(env={"BUGBAIT_PROPOSER_LOG": os.path.join(self.fake, "proposer.jsonl")})
        self.assertEqual(r.out["decision"], "block", r.stdout)
        self.assertIn("src/calc.py:6  x > 0 -> x >= 0", r.out["reason"])

    def test_a_survivor_that_cannot_be_matched_to_an_entry_is_still_reported(self):
        self.change()
        r = self.hook(env=self.job_replies(self.result(survivors=[{"id": "zz", "line": "1/2 SURVIVED odd one"}]), 1))
        self.assertEqual(r.out["decision"], "block", r.stdout)
        self.assertIn("1/2 SURVIVED odd one", r.out["reason"])

    def test_a_result_that_cannot_be_read_is_not_clean_and_not_marked_checked(self):
        self.change()
        r = self.hook(env=self.job_replies(self.result(survivors=[], survived=None, caught=None), 0))
        self.assertAllowed(r, "could not be read")
        self.assertNotIn("were caught", r.stdout)
        self.assertEqual(self.checked(), [])
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["result-unreadable"])

    def test_survivors_in_an_exit_2_summary_are_reported(self):
        self.change()
        r = self.hook(env=self.job_replies(self.result(total=3, notRun=1), 2))
        self.assertEqual(r.out["decision"], "block", r.stdout)
        self.assertIn("x > 0 -> x >= 0", r.out["reason"])
        self.assertNotIn("no mutants run", r.stdout)

    def test_an_exit_2_with_a_problem_and_no_survivors_is_noted(self):
        self.change()
        r = self.hook(env=self.job_replies(self.result(total=0, caught=0, survived=0, survivors=[], problem="job died"), 2))
        self.assertAllowed(r, "job died")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["job-problem"])

    def test_some_mutants_without_a_verdict_is_not_all_caught(self):
        self.change()
        r = self.hook(env=self.job_replies(self.result(total=2, caught=1, survived=0, notRun=1, survivors=[]), 2))
        self.assertAllowed(r, "1 of 2")
        self.assertNotIn("were caught", r.stdout)

    def test_a_tree_that_was_not_restored_is_noted(self):
        self.change()
        r = self.hook(env=self.job_replies(self.result(total=1, survived=0, survivors=[], restored=False), 3))
        self.assertAllowed(r, "check git status")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["not-restored"])

    def test_the_check_git_status_note_is_kept_when_blocking(self):
        self.change()
        r = self.hook(env=self.job_replies(self.result(restored=False), 3))
        self.assertEqual(r.out["decision"], "block", r.stdout)
        self.assertIn("check git status", r.out["reason"])
        self.assertIn("check git status", r.out["systemMessage"])

    # the mutants must be the ones the tests run
    def package(self):
        """A src/ layout package with an editable-style install: a .pth that puts the real src/ on sys.path."""
        os.makedirs(os.path.join(self.repo, "src", "pkg"))
        self.write("src/pkg/__init__.py", "")
        self.write("src/pkg/mod.py", "def neg(x):\n    return -x\n")
        self.write("tests/test_mod.py",
                   "import unittest\nfrom pkg import mod\n\n\nclass T(unittest.TestCase):\n"
                   "    def test_neg(self):\n        self.assertEqual(mod.neg(2), -2)\n")
        base = os.path.join(self.fake, "userbase")
        env = {"PYTHONUSERBASE": base, "PYTHONNOUSERSITE": ""}
        site = subprocess.run([sys.executable, "-c", "import site; print(site.getusersitepackages())"],
                              capture_output=True, text=True, env=dict(os.environ, **env), check=True).stdout.strip()
        os.makedirs(site)
        with open(os.path.join(site, "editable.pth"), "w") as fh:
            fh.write(os.path.join(self.repo, "src") + "\n")
        self.reply([{"file": "src/pkg/mod.py", "old": "return -x", "new": "return x"}])
        return env

    def test_an_installed_src_layout_package_is_tested_in_the_copy_not_the_real_tree(self):
        r = self.hook(env=self.package())
        self.assertAllowed(r, "were caught")

    def test_tests_that_do_not_run_the_copy_are_skipped_with_a_note_and_nothing_sent(self):
        env = self.package()
        real = os.path.join(self.repo, "src")
        env["BUGBAIT_HOOK_TEST_CMD"] = "PYTHONPATH=%s python3 -B -m unittest discover -s tests -p test_mod.py" % real
        r = self.hook(env=env)
        self.assertAllowed(r, "do not run the copy of src/pkg/mod.py")
        self.assertEqual(self.asked(), 0)
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["not-imported"])

    # what is sent
    def test_a_base_that_does_not_resolve_sends_nothing_and_says_so(self):
        self.change()
        r = self.hook(env={"BUGBAIT_HOOK_BASE": "mian"})
        self.assertAllowed(r, "BUGBAIT_HOOK_BASE mian does not resolve")
        self.assertEqual(self.asked(), 0)

    def test_the_base_decides_what_changed(self):
        self.change()
        sh("git", "commit", "-qam", "v2", cwd=self.repo)
        self.assertAllowed(self.hook())
        r = self.hook(env={"BUGBAIT_HOOK_BASE": "HEAD~1"})
        self.assertEqual(r.out["decision"], "block", r.stdout)

    def test_the_diff_is_plain_whatever_git_is_configured_to_do(self):
        self.change()
        external = self.script("external-diff", "#!/bin/sh\necho EXTERNAL\n")
        sh("git", "config", "color.diff", "always", cwd=self.repo)
        sh("git", "config", "diff.external", external, cwd=self.repo)
        self.hook()
        with open(os.path.join(self.fake, "prompt")) as fh:
            prompt = fh.read()
        self.assertIn("+def sign(x):", prompt)
        self.assertNotIn("\x1b", prompt)
        self.assertNotIn("EXTERNAL", prompt)

    def test_the_mutant_count_asked_for_is_the_one_configured(self):
        self.change()
        self.reply([CAUGHT, SURVIVOR])
        self.assertAllowed(self.hook(env={"BUGBAIT_HOOK_MAX_MUTANTS": "1"}), "1 mutant(s)")

    # time
    def test_a_model_slower_than_the_model_timeout_is_a_timeout(self):
        self.change()
        self.script("fake-model", SLOW_ASK)
        r = self.hook(env={"BUGBAIT_HOOK_MODEL_TIMEOUT": "2"})
        self.assertAllowed(r, "the model did not answer in time for src/calc.py")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["propose-timeout"])

    def test_a_proposer_that_hangs_does_not_outlast_the_budget(self):
        self.change()
        env = {"BUGBAIT_HOOK_BIN": self.fake_job_dir(), "BUGBAIT_HOOK_BUDGET": "20"}
        os.unlink(os.path.join(env["BUGBAIT_HOOK_BIN"], "mutation-propose"))
        self.script("bin/mutation-propose", "#!/bin/sh\nexec sleep 90\n")
        started = time.time()
        self.assertAllowed(self.hook(env=env), "did not answer in time")
        self.assertLess(time.time() - started, 30)

    def test_a_budget_under_the_floor_is_raised_and_said(self):
        self.change()
        r = self.hook(env={"BUGBAIT_HOOK_BUDGET": "5"})
        self.assertIn("BUGBAIT_HOOK_BUDGET raised to 20", r.out["systemMessage"])
        self.assertNotEqual(self.log_rows()[-1]["outcomes"], ["budget"])     # 20 s, not 5: the file was started

    def test_a_held_heavy_lock_is_reported_as_that_and_the_model_is_not_asked(self):
        self.change()
        lock = os.path.join(self.fake, "heavy.lock")
        with open(lock, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            r = self.hook(env={"HEAVY_LOCK": lock, "BUGBAIT_HOOK_BUDGET": "20"})
        self.assertAllowed(r, "heavy-job lock")
        self.assertEqual(self.asked(), 0)
        self.assertEqual(self.checked(), [])

    # failures are not repeated turn after turn
    def test_a_failure_is_remembered_until_the_file_or_the_model_changes(self):
        self.change()
        self.reply("no list here")
        self.assertAllowed(self.hook(), "could not run")
        self.assertAllowed(self.hook())
        self.assertEqual(self.asked(), 1)

    def test_a_missing_test_module_is_noted_once(self):
        self.write("src/lonely.py", "def f():\n    return 1\n")
        self.assertAllowed(self.hook(), "no test module")
        self.assertAllowed(self.hook())

    # which test module
    def test_the_nearest_test_module_is_the_one_beside_the_source_tree(self):
        for side, answer in (("a", "0"), ("b", "1")):
            os.makedirs(os.path.join(self.repo, side, "src"))
            os.makedirs(os.path.join(self.repo, side, "tests"))
            self.write(side + "/src/util.py", "def one():\n    return 1\n")
            self.write(side + "/tests/test_util.py",
                       "import unittest\nfrom util import one\n\n\nclass T(unittest.TestCase):\n"
                       "    def test_one(self):\n        self.assertEqual(one(), 1)\n")
        sh("git", "add", "a", "b", cwd=self.repo)
        sh("git", "commit", "-qm", "two", cwd=self.repo)
        self.write("b/src/util.py", "def one():\n    return 1\n\n\ndef two():\n    return 2\n")
        self.reply([{"file": "b/src/util.py", "old": "return 2", "new": "return 3"}])
        r = self.hook()
        self.assertEqual(r.out["decision"], "block", r.stdout)
        self.assertIn("-s b/tests", r.out["reason"])

    # state and log
    def test_a_state_file_of_the_wrong_shape_is_ignored(self):
        self.change()
        os.makedirs(os.path.join(self.repo, ".git", "bugbait-hook"))
        for text in ("[]", '{"s1": [1]}', "not json"):
            with open(os.path.join(self.repo, ".git", "bugbait-hook", "state.json"), "w") as fh:
                fh.write(text)
            r = self.hook()
            self.assertEqual(r.out.get("decision"), "block", "%s: %s" % (text, r.stdout))

    def test_only_the_newest_sessions_are_kept(self):
        self.change()
        os.makedirs(os.path.join(self.repo, ".git", "bugbait-hook"))
        with open(os.path.join(self.repo, ".git", "bugbait-hook", "state.json"), "w") as fh:
            json.dump({"old%02d" % i: {} for i in range(25)}, fh)
        self.hook()
        state = self.state()
        self.assertEqual(len(state), 20)
        self.assertIn("s1", state)
        self.assertNotIn("old00", state)

    def test_a_large_log_is_rotated(self):
        d = os.path.join(self.repo, ".git", "bugbait-hook")
        os.makedirs(d)
        with open(os.path.join(d, "log.jsonl"), "w") as fh:
            fh.write("x" * 1_000_001)
        self.hook()
        self.assertEqual(os.path.getsize(os.path.join(d, "log.jsonl.old")), 1_000_001)
        self.assertEqual(len(self.log_rows()), 1)

    # never trap the agent, never leave the diff behind
    def test_an_unexpected_error_ends_the_turn_with_a_note(self):
        self.change()
        path = os.path.join(self.repo, "tests", "test_calc.py")
        os.chmod(path, 0)
        self.addCleanup(os.chmod, path, 0o644)
        self.assertAllowed(self.hook(), "hook error (PermissionError)")

    def test_a_hook_that_is_told_to_stop_removes_the_diff_it_wrote(self):
        self.change()
        self.script("fake-model", FAKE_ASK.replace('cat "$FAKE_DIR/reply"', "exec sleep 30"))
        tmp = os.path.join(self.fake, "tmp")
        os.makedirs(tmp)
        e = self.env({"TMPDIR": tmp})
        p = subprocess.Popen([sys.executable, HOOK], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env=e, cwd=self.fake)
        p.stdin.write(json.dumps({"cwd": self.repo, "session_id": "s1"}))
        p.stdin.close()
        deadline = time.time() + 60
        while not self.asked() and time.time() < deadline:
            time.sleep(0.1)
        p.terminate()
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertIn("stopped", p.stdout.read())
        p.stdout.close()
        p.stderr.close()
        self.assertEqual([n for n in os.listdir(tmp) if n.startswith("bugbait-hook-")], [])

    # layouts
    def test_a_linked_worktree_is_tested_and_logs_in_the_common_dir(self):
        wt = os.path.join(self.fake, "wt")
        sh("git", "worktree", "add", "-q", "-b", "side", wt, cwd=self.repo)
        with open(os.path.join(wt, "src", "calc.py"), "w") as fh:
            fh.write(CALC_V2)
        with open(os.path.join(wt, "tests", "test_calc.py"), "w") as fh:
            fh.write(TEST_V2)
        r = self.hook(cwd=wt)
        self.assertEqual(r.out["decision"], "block", r.stdout)
        self.assertEqual(self.log_rows()[-1]["survived"], 1)


class Later(Base):
    """What one turn has found is kept when something later in the same turn goes wrong."""

    def two_files(self):
        """calc.py (the fixture diff, checked first) and other.py (changed, checked second)."""
        self.change()
        self.write("src/other.py", "def one():\n    return 1\n")
        self.write("tests/test_other.py", "import unittest\nfrom other import one\n\n\nclass T(unittest.TestCase):\n"
                                          "    def test_one(self):\n        self.assertEqual(one(), 1)\n")
        os.utime(os.path.join(self.repo, "src", "other.py"), (1, 1))

    def state(self):
        try:
            with open(os.path.join(self.repo, ".git", "bugbait-hook", "state.json")) as fh:
                return json.load(fh).get("s1", {})
        except OSError:
            return {}

    def stall_on_the_second_file(self):
        """The model answers for calc.py and hangs for other.py, saying which process is hanging."""
        self.script("fake-model", FAKE_ASK.replace(
            'cat "$FAKE_DIR/reply"', 'if grep -q "def one" "$FAKE_DIR/prompt"; then echo $$ > "$FAKE_DIR/pid"; exec sleep 30; fi\n'
                                     'cat "$FAKE_DIR/reply"'))
        self.addCleanup(self.kill_model)

    def model_pid(self):
        try:
            with open(os.path.join(self.fake, "pid")) as fh:
                return int(fh.read())
        except (OSError, ValueError):
            return 0

    def kill_model(self):
        try:
            if self.model_pid():
                os.kill(self.model_pid(), signal.SIGKILL)
        except OSError:
            pass

    def start(self, env=None, ready=None):
        """The hook in the background, signalled by the caller once READY() holds."""
        tmp = os.path.join(self.fake, "tmp")
        os.makedirs(tmp, exist_ok=True)
        p = subprocess.Popen([sys.executable, HOOK], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, env=self.env(dict({"TMPDIR": tmp}, **(env or {}))),
                             cwd=self.fake)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.kill)
        p.stdin.write(json.dumps({"cwd": self.repo, "session_id": "s1"}))
        p.stdin.close()
        deadline = time.time() + 60
        while not ready() and time.time() < deadline and p.poll() is None:
            time.sleep(0.1)
        self.assertTrue(ready(), "the hook never got that far")
        return p, tmp

    def test_survivors_are_reported_when_a_later_file_raises(self):
        self.two_files()
        # once calc.py's mutants have run, other.py's test module stops being readable
        path = os.path.join(self.repo, "tests", "test_other.py")
        bindir = os.path.join(self.fake, "bin")
        os.makedirs(bindir)
        os.symlink(os.path.join(BIN, "mutation-propose"), os.path.join(bindir, "mutation-propose"))
        self.script("bin/mutate-job", '#!/bin/sh\n"%s" "$@"\nrc=$?\ncase "$2" in */batch.json) chmod 0 "%s";; esac\nexit $rc\n'
                    % (os.path.join(BIN, "mutate-job"), path))
        self.addCleanup(os.chmod, path, 0o644)
        r = self.hook(env={"BUGBAIT_HOOK_BIN": bindir})
        self.assertEqual(r.out.get("decision"), "block", r.stdout)
        self.assertIn("x > 0 -> x >= 0", r.out["reason"])
        self.assertIn("hook error (PermissionError) on src/other.py", r.out["systemMessage"])

    def test_survivors_are_reported_when_the_hook_is_stopped_later_and_found_again(self):
        self.two_files()
        self.stall_on_the_second_file()
        p, _ = self.start(ready=self.model_pid)
        p.terminate()
        out = json.loads(p.stdout.read())
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertEqual(out.get("decision"), "block", out)
        self.assertIn("x > 0 -> x >= 0", out["reason"])
        self.assertNotIn("src/calc.py", self.checked())          # whoever stopped it may not read what it printed

    def test_what_is_checked_is_saved_file_by_file(self):
        self.two_files()
        self.reply([CAUGHT])
        self.stall_on_the_second_file()
        p, _ = self.start(ready=self.model_pid)
        p.kill()
        p.wait(timeout=30)
        self.assertIn("src/calc.py", self.checked())

    def test_each_way_of_stopping_the_hook_takes_the_model_and_the_temporary_files_with_it(self):
        self.change()
        self.script("fake-model", FAKE_ASK.replace('cat "$FAKE_DIR/reply"', 'echo $$ > "$FAKE_DIR/pid"; exec sleep 30'))
        self.addCleanup(self.kill_model)
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(sig=sig):
                if os.path.exists(os.path.join(self.fake, "pid")):
                    os.unlink(os.path.join(self.fake, "pid"))
                p, tmp = self.start(ready=self.model_pid)
                p.send_signal(sig)
                self.assertIn("stopped", p.stdout.read())
                self.assertEqual(p.wait(timeout=30), 0)
                deadline = time.time() + 5
                while running(self.model_pid()) and time.time() < deadline:
                    time.sleep(0.1)
                self.assertFalse(running(self.model_pid()), "the model command is still running")
                self.assertEqual(os.listdir(tmp), [])

    def test_a_stopped_hook_cancels_the_mutation_job(self):
        self.change()
        jobs = os.path.join(self.fake, "jobs")
        mark = os.path.join(self.fake, "testing")

        def in_the_baseline():
            return os.path.exists(mark)

        p, _ = self.start({"BUGBAIT_HOOK_TEST_CMD": "touch %s && sleep 40" % mark}, ready=in_the_baseline)
        p.terminate()
        self.assertEqual(p.wait(timeout=30), 0)
        (job,) = os.listdir(jobs)
        r = subprocess.run([sys.executable, os.path.join(BIN, "mutate-job"), "wait", job, "--max-wait", "15"],
                           capture_output=True, text=True, env=self.env(), stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(r.returncode, 130, r.stdout)

    # timeouts the budget caused are tried again
    def test_a_model_timeout_the_budget_shortened_is_not_remembered(self):
        self.change()
        self.script("fake-model", FAKE_ASK.replace('cat "$FAKE_DIR/reply"', 'exec sleep 30'))
        self.assertAllowed(self.hook(env={"BUGBAIT_HOOK_BUDGET": "20"}), "did not answer in time")
        self.script("fake-model", FAKE_ASK)
        r = self.hook(env={"BUGBAIT_HOOK_BUDGET": "20"})
        self.assertEqual(r.out.get("decision"), "block", r.stdout)

    def test_a_job_timeout_is_remembered_only_for_a_file_that_had_the_whole_budget(self):
        self.two_files()
        self.reply([SURVIVOR, {"file": "src/other.py", "old": "return 1", "new": "return 2"}])
        self.assertAllowed(self.hook(env={"BUGBAIT_HOOK_BIN": self.fake_job_dir()}), "timed out")
        self.assertEqual(self.checked(), ["src/calc.py"])

    def test_a_job_the_cap_killed_is_a_timeout_too(self):
        self.change()
        bindir = self.fake_job_dir()
        with open(os.path.join(self.fake, "job-reply"), "w") as fh:
            json.dump({"total": 0, "caught": 0, "survived": 0, "survivors": [], "restored": True,
                       "problem": "job timed out (infra, nothing tested)", "queuedS": 9}, fh)
        with open(os.path.join(self.fake, "job-exit"), "w") as fh:
            fh.write("2")
        self.assertAllowed(self.hook(env={"BUGBAIT_HOOK_BIN": bindir}), "timed out")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["job-timeout"])
        self.assertEqual(self.checked(), [])                                 # part of the budget went on the lock

    def fake_job_dir(self):
        return Allows.fake_job_dir(self)

    def test_the_model_settings_and_the_key_are_part_of_what_is_remembered(self):
        self.change()
        self.reply("no list here")
        env = {}
        self.hook()
        for name, value in (("BUGBAIT_HOOK_MODEL_TIMEOUT", "50"), ("BUGBAIT_HOOK_MAX_MUTANTS", "7"),
                            ("BUGBAIT_API_KEY", "sk-not-a-real-key"), ("BUGBAIT_HOOK_BUDGET", "200")):
            before = self.asked()
            env[name] = value
            self.hook(env=env)
            self.assertEqual(self.asked(), before + 1, name)
        with open(os.path.join(self.repo, ".git", "bugbait-hook", "state.json")) as fh:
            self.assertNotIn("sk-not-a-real-key", fh.read())

    # only the changed file itself is mutated
    def test_a_symlinked_source_is_skipped_and_the_real_file_never_written(self):
        outside = os.path.join(self.fake, "outside.py")
        with open(outside, "w") as fh:
            fh.write("def out():\n    return 1\n")
        os.symlink(os.path.join(self.repo, "src", "calc.py"), os.path.join(self.repo, "src", "alias.py"))
        os.symlink(outside, os.path.join(self.repo, "src", "away.py"))
        for name in ("alias", "away"):
            self.write("tests/test_%s.py" % name, "import unittest\nimport %s\n" % name)
        os.utime(os.path.join(self.repo, "src", "calc.py"), (1, 1))
        r = self.hook()
        self.assertAllowed(r, "symlink")
        self.assertEqual(self.asked(), 0)
        self.assertEqual(os.stat(os.path.join(self.repo, "src", "calc.py")).st_mtime, 1)       # never written
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["symlink"])
        self.assertAllowed(self.hook())                                      # said once

    def test_a_mutant_in_another_file_is_dropped(self):
        self.write("src/other.py", "def one():\n    return 1\n")
        sh("git", "add", "src/other.py", cwd=self.repo)
        sh("git", "commit", "-qm", "other", cwd=self.repo)
        self.change()
        elsewhere = {"file": "src/other.py", "old": "return 1", "new": "return 2"}
        self.reply([elsewhere, CAUGHT])
        self.assertAllowed(self.hook(), "1 mutant(s) in the files checked this turn were caught: src/calc.py")
        self.reply([elsewhere])
        self.assertAllowed(self.hook({"session_id": "s2"}), "no usable mutant proposed for src/calc.py")

    def test_a_canary_with_no_verdict_is_noted(self):
        self.change()
        bindir = self.fake_job_dir()
        with open(os.path.join(self.fake, "canary-reply"), "w") as fh:
            json.dump({"total": 1, "caught": 0, "survived": 0, "survivors": [], "restored": True, "problem": ""}, fh)
        self.assertAllowed(self.hook(env={"BUGBAIT_HOOK_BIN": bindir}), "got no verdict")
        self.assertEqual(self.asked(), 0)
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["canary-failed"])


class Third(Base):
    def fake_job_dir(self):
        return Allows.fake_job_dir(self)

    def put(self, name, value):
        with open(os.path.join(self.fake, name), "w") as fh:
            fh.write(value)

    def add_other(self):
        self.write("src/other.py", "def one():\n    return 1\n")
        self.write("tests/test_other.py", "import unittest\nfrom other import one\n\n\nclass T(unittest.TestCase):\n"
                                          "    def test_one(self):\n        self.assertEqual(one(), 1)\n")

    def test_a_lock_wait_in_the_canary_means_the_timeout_is_retried(self):
        self.change()
        self.put("canary-reply", json.dumps({"total": 1, "caught": 1, "survived": 0, "survivors": [], "restored": True,
                                             "problem": "", "queuedS": 9}))
        self.put("canary-exit", "0")
        self.assertAllowed(self.hook(env={"BUGBAIT_HOOK_BIN": self.fake_job_dir()}), "timed out")
        self.assertEqual(self.checked(), [])

    def test_a_file_the_canary_could_not_check_is_noted_again_at_the_next_stop_without_a_new_run(self):
        ran = {"total": 1, "caught": 0, "survived": 0, "survivors": [], "restored": True, "problem": ""}
        cases = {"got no verdict": (ran, "2"),
                 "no mutants run for src/calc.py: boom": (dict(ran, problem="boom"), "2"),
                 "the tests do not run the copy of src/calc.py": (dict(ran, survived=1), "1")}
        self.change()
        env = {"BUGBAIT_HOOK_BIN": self.fake_job_dir()}
        for said, (reply, code) in cases.items():
            with self.subTest(said):
                self.put("canary-reply", json.dumps(reply))
                self.put("canary-exit", code)
                first = self.hook({"session_id": said}, env=env)
                self.assertAllowed(first, said)
                runs = self.gates()
                for _ in range(2):
                    self.assertEqual(self.hook({"session_id": said}, env=env).out, first.out)
                self.assertEqual(self.gates(), runs)
                self.assertEqual(self.log_rows()[-1]["outcome"], "already-checked")

    def test_the_repeated_note_goes_once_the_file_changes(self):
        self.change()
        self.write("tests/test_calc.py", TEST_V2.replace("sign(5), 1", "sign(5), 99"))
        self.assertAllowed(self.hook(), "no mutants run for src/calc.py")
        self.assertAllowed(self.hook(), "no mutants run for src/calc.py")
        self.write("tests/test_calc.py", TEST_V2)
        self.assertEqual(self.hook().out["decision"], "block")
        self.assertAllowed(self.hook())

    def test_a_clean_file_is_still_reported_beside_the_repeated_note(self):
        self.change()
        self.write("tests/test_calc.py", TEST_V2.replace("sign(5), 1", "sign(5), 99"))
        self.assertAllowed(self.hook(), "no mutants run for src/calc.py")
        self.add_other()
        self.reply([{"file": "src/other.py", "old": "return 1", "new": "return 2"}])
        r = self.hook()
        self.assertAllowed(r, "were caught: src/other.py")
        self.assertIn("no mutants run for src/calc.py", r.out["systemMessage"])

    def test_the_repeated_note_stays_beside_another_files_survivor_and_note(self):
        self.change()
        self.write("tests/test_calc.py", TEST_V2.replace("sign(5), 1", "sign(5), 99"))
        self.assertAllowed(self.hook(), "no mutants run for src/calc.py")
        self.add_other()
        self.reply([{"file": "src/other.py", "old": "return 1", "new": "return 1 or 2"}])
        r = self.hook()
        self.assertEqual(r.out["decision"], "block", self.diagnose(r))
        self.assertIn("no mutants run for src/calc.py", r.out["systemMessage"])
        self.write("src/lonely.py", "def f():\n    return 1\n")
        r = self.hook()
        self.assertAllowed(r, "no test module found for src/lonely.py")
        self.assertIn("no mutants run for src/calc.py", r.out["systemMessage"])

    def test_every_repeated_note_is_kept_however_many_files_there_are(self):
        self.change()
        names = ["calc", "one", "two", "three"]
        for name in names[1:]:
            self.write("src/%s.py" % name, "def one():\n    return 1\n")
            self.write("tests/test_%s.py" % name, "")
        self.put("canary-reply", json.dumps({"problem": "x" * 100, "restored": True}))
        env = {"BUGBAIT_HOOK_BIN": self.fake_job_dir(), "BUGBAIT_HOOK_MAX_FILES": "4"}
        self.hook(env=env)
        again = self.hook(env=env).out["systemMessage"]
        self.write("src/lonely.py", "def f():\n    return 1\n")
        beside = self.hook(env=env).out["systemMessage"]
        for name in names:
            self.assertIn("src/%s.py" % name, again)
            self.assertIn("src/%s.py" % name, beside)

    def gates(self):
        with open(os.path.join(self.fake, "job-calls")) as fh:
            return sum(line.startswith("gate ") for line in fh)

    def commit(self, message):
        sh("git", "add", "src", "tests", cwd=self.repo)
        sh("git", "commit", "-qm", message, cwd=self.repo)

    def survivor_then_another_file(self, then):
        """A survivor in calc.py, then THEN, then a turn in which only other.py is checked."""
        self.change()
        self.assertEqual(self.hook().out["decision"], "block")
        then()
        self.add_other()
        self.reply([{"file": "src/other.py", "old": "return 1", "new": "return 2"}])
        r = self.hook()
        self.assertAllowed(r, "caught")
        self.assertEqual(r.out["systemMessage"],
                         "bugbait: 1 mutant(s) in the files checked this turn were caught: src/other.py")

    def test_the_note_speaks_only_of_the_files_checked_this_turn(self):
        self.survivor_then_another_file(lambda: None)

    def test_a_committed_test_comment_after_a_survivor_changes_nothing_in_the_note(self):
        def then():
            self.commit("v2")
            with open(os.path.join(self.repo, "tests", "test_calc.py"), "a") as fh:
                fh.write("# a comment\n")
            self.commit("comment")
        self.survivor_then_another_file(then)

    def test_a_committed_rename_after_a_survivor_changes_nothing_in_the_note(self):
        def then():
            self.commit("v2")
            sh("git", "mv", "src/calc.py", "src/sums.py", cwd=self.repo)
            sh("git", "commit", "-qm", "rename", cwd=self.repo)
        self.survivor_then_another_file(then)

    def test_names_too_long_for_one_line_are_counted_instead(self):
        stem = "m" * 220
        self.write("src/%s.py" % stem, "def one():\n    return 1\n")
        self.write("tests/test_%s.py" % stem, "import unittest\nfrom %s import one\n\n\n"
                   "class T(unittest.TestCase):\n    def test_one(self):\n        self.assertEqual(one(), 1)\n" % stem)
        self.reply([{"file": "src/%s.py" % stem, "old": "return 1", "new": "return 2"}])
        r = self.hook()
        self.assertAllowed(r, "caught")
        self.assertEqual(r.out["systemMessage"], "bugbait: 1 mutant(s) in the files checked this turn were caught (1 file(s))")

    def state_marked(self, mark):
        """Block on a survivor, then rewrite what state.json holds for calc.py the way an older hook wrote it."""
        self.change()
        self.assertEqual(self.hook().out["decision"], "block")
        path = os.path.join(self.repo, ".git", "bugbait-hook", "state.json")
        with open(path) as fh:
            data = json.load(fh)
        data["s1"]["src/calc.py"] = mark + data["s1"]["src/calc.py"].lstrip("!?")
        with open(path, "w") as fh:
            json.dump(data, fh)
        return self.hook()

    def test_an_older_state_marking_a_survivor_does_not_block_again(self):
        self.assertAllowed(self.state_marked("!"))

    def test_an_older_state_marking_a_file_not_checked_yet_checks_it(self):
        self.assertEqual(self.state_marked("?").out["decision"], "block")

    def test_git_lists_the_files_once_however_many_changed(self):
        for name in ("one", "two", "three"):
            self.write("src/%s.py" % name, "X = 1\n")
        calls = os.path.join(self.fake, "git-calls")
        os.makedirs(os.path.join(self.fake, "path"))
        self.script("path/git", "#!/bin/sh\necho \"$*\" >> '%s'\nexec '%s' \"$@\"\n" % (calls, shutil.which("git")))
        r = self.hook(env={"PATH": os.path.join(self.fake, "path") + os.pathsep + os.environ["PATH"]})
        self.assertAllowed(r, "no test module")
        with open(calls) as fh:
            listings = [x for x in fh if "ls-files" in x]
        self.assertEqual(len(listings), 2, listings)        # tracked once, untracked once

    def test_a_stop_while_the_job_is_being_cancelled_still_cancels_it(self):
        self.change()
        bindir = self.fake_job_dir()
        self.script("bin/mutate-job", FAKE_JOB.replace(
            '[ "$1" = gate ] || exit 0', 'if [ "$1" = cancel ] && [ ! -f "$FAKE_DIR/slow" ]; then touch "$FAKE_DIR/slow"; '
                                         'exec sleep 30; fi\n[ "$1" = gate ] || exit 0'))
        p, _ = Later.start(self, {"BUGBAIT_HOOK_BIN": bindir},
                           ready=lambda: os.path.exists(os.path.join(self.fake, "slow")))
        p.terminate()
        p.stdout.read()
        self.assertEqual(p.wait(timeout=30), 0)
        with open(os.path.join(self.fake, "job-calls")) as fh:
            self.assertEqual(len([c for c in fh if c.startswith("cancel ")]), 2)

    def test_a_stop_signal_during_an_error_exit_does_not_interrupt_it(self):
        self.change()
        mark = os.path.join(self.fake, "logging")
        git = shutil.which("git")
        self.script("git", '#!/bin/sh\ncase "$*" in *--show-toplevel*)\n'
                           '  if [ -f "$FAKE_DIR/once" ]; then touch "%s"; sleep 3; fi\n  touch "$FAKE_DIR/once";;\nesac\n'
                           'exec %s "$@"\n' % (mark, git))
        p, _ = Later.start(self, {"BUGBAIT_HOOK_BASE": "mian", "PATH": self.fake + os.pathsep + os.environ["PATH"]},
                           ready=lambda: os.path.exists(mark))
        p.terminate()
        self.assertIn("does not resolve", p.stdout.read())
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertEqual([r["outcome"] for r in self.log_rows()], ["bad-base"])

    def test_a_path_with_glob_characters_is_diffed_as_itself(self):
        loader = importlib.machinery.SourceFileLoader("stop_hook", HOOK)
        hook = importlib.util.module_from_spec(importlib.util.spec_from_loader("stop_hook", loader))
        sys.dont_write_bytecode, before = True, sys.dont_write_bytecode
        try:
            loader.exec_module(hook)
        finally:
            sys.dont_write_bytecode = before
        for name in ("m[a].py", "ma.py"):
            self.write("src/" + name, "x = 1\n")
        sh("git", "add", "src", cwd=self.repo)
        sh("git", "commit", "-qm", "two", cwd=self.repo)
        self.write("src/m[a].py", "x = 2\n")
        self.write("src/ma.py", "other = 3\n")
        diff = hook.file_diff(self.repo, "src/m[a].py", "HEAD", True)
        self.assertIn("+x = 2", diff)
        self.assertNotIn("other", diff)


FEE = "def fee(total):\n    return 0 if total >= 50 else 5\n"
TEST_FEE = ("import unittest\nfrom fee import fee\n\n\nclass T(unittest.TestCase):\n"
            "    def test_free(self):\n        self.assertEqual(fee(100), 0)\n")


class Generated(Base):
    """The rule-based generator: on by default, with or without a model."""
    GENERATE = ""

    def model_pid(self):
        return Later.model_pid(self)

    def add_fee(self):
        self.write("src/fee.py", FEE)
        self.write("tests/test_fee.py", TEST_FEE)

    def survivors(self, r):
        self.assertEqual((r.out or {}).get("decision"), "block", self.diagnose(r))
        return [x for x in r.out["reason"].splitlines() if x.startswith("src/")]

    def test_with_no_model_a_generated_survivor_blocks(self):
        self.add_fee()
        r = self.hook(model=False)
        lines = self.survivors(r)
        self.assertEqual(len(lines), 3, r.out["reason"])
        for label in ("[compare >= to >]", "[constant 50 to 51]", "[constant 5 to 6]"):
            self.assertEqual(len([x for x in lines if x.startswith("src/fee.py:2  ") and label in x]), 1, label)
        self.assertNotIn("systemMessage", r.out)
        self.assertEqual(self.log_rows()[-1]["mutants"], 5)

    def test_only_changed_lines_are_mutated(self):
        self.change()
        lines = self.survivors(self.hook(model=False))
        self.assertEqual([x.split()[0] for x in lines], ["src/calc.py:6", "src/calc.py:6"])
        self.assertEqual(self.log_rows()[-1]["mutants"], 6)                 # none from the unchanged `a + b`

    def test_model_mutants_are_added_once(self):
        self.change()
        self.reply([SURVIVOR, {"file": "src/calc.py", "old": "def sign(x):", "new": "def sign(x=0):"}])
        r = self.hook()
        self.assertEqual(self.asked(), 1)
        lines = self.survivors(r)
        self.assertEqual(len(lines), 3, r.out["reason"])                    # x >= 0 came from both: listed once
        self.assertIn("def sign(x): -> def sign(x=0):", lines[2])
        self.assertEqual(self.log_rows()[-1]["mutants"], 7)

    def test_a_model_that_fails_keeps_the_generated_verdict(self):
        self.change()
        self.reply("no list here")
        r = self.hook()
        self.assertEqual(len(self.survivors(r)), 2)
        self.assertIn("mutation-propose could not run for src/calc.py", r.out["systemMessage"])
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["propose-failed", "survived"])
        self.assertAllowed(self.hook())                                      # blocked once

    def test_a_model_that_times_out_keeps_the_generated_verdict(self):
        self.change()
        self.script("fake-model", SLOW_ASK)
        r = self.hook(env={"BUGBAIT_HOOK_MODEL_TIMEOUT": "2"})
        self.assertEqual(len(self.survivors(r)), 2)
        self.assertIn("the model did not answer in time", r.out["systemMessage"])

    def test_a_model_that_fails_after_all_were_caught_says_both(self):
        self.add_fee()
        self.write("tests/test_fee.py", TEST_FEE + "        self.assertEqual(fee(50), 0)\n        self.assertEqual(fee(1), 5)\n")
        self.reply("no list here")
        r = self.hook()
        self.assertAllowed(r, "5 mutant(s) in the files checked this turn were caught: src/fee.py")
        self.assertIn("mutation-propose could not run", r.out["systemMessage"])

    def test_a_hook_stopped_while_the_model_thinks_still_hands_back_the_generated_survivors(self):
        self.change()
        self.script("fake-model", FAKE_ASK.replace('cat "$FAKE_DIR/reply"', 'echo $$ > "$FAKE_DIR/pid"; exec sleep 30'))
        self.addCleanup(Later.kill_model, self)
        p, _ = Later.start(self, ready=self.model_pid)
        p.terminate()
        out = json.loads(p.stdout.read())
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertEqual(out.get("decision"), "block", out)
        self.assertEqual(self.checked(), [])

    def add_covered_fee(self):
        self.add_fee()
        self.write("tests/test_fee.py", TEST_FEE + "        self.assertEqual(fee(50), 0)\n        self.assertEqual(fee(1), 5)\n")

    def test_model_mutants_survive_when_generated_ones_are_all_caught(self):
        self.add_covered_fee()
        self.reply([{"file": "src/fee.py", "old": "def fee(total):", "new": "def fee(total=0):"}])
        lines = self.survivors(self.hook())
        self.assertEqual(len(lines), 1, lines)
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["survived"])

    def test_the_diff_is_read_whatever_prefixes_git_is_configured_with(self):
        self.add_fee()
        sh("git", "add", "src", "tests", cwd=self.repo)
        sh("git", "commit", "-qm", "fee", cwd=self.repo)
        sh("git", "config", "diff.mnemonicprefix", "true", cwd=self.repo)
        self.write("src/fee.py", FEE.replace("else 5", "else 7"))
        self.survivors(self.hook(model=False))

    def test_a_cap_that_fits_every_candidate_says_nothing_about_it(self):
        self.add_covered_fee()
        r = self.hook(env={"BUGBAIT_HOOK_MAX_MUTANTS": "5"}, model=False)
        self.assertEqual(r.out, {"systemMessage": "bugbait: 5 mutant(s) in the files checked this turn were caught: src/fee.py"})

    def test_a_duplicate_is_found_on_its_line_not_the_first_line_that_reads_the_same(self):
        first = "def a(x):\n    return x > 1\n"
        self.write("src/pair.py", first)
        self.write("tests/test_pair.py", "import unittest\nfrom pair import a\n\n\nclass T(unittest.TestCase):\n"
                                         "    def test_a(self):\n        self.assertTrue(a(5))\n")
        sh("git", "add", "src", "tests", cwd=self.repo)
        sh("git", "commit", "-qm", "pair", cwd=self.repo)
        self.write("src/pair.py", first + "\n\ndef b(x):\n    return x > 1\n")
        self.reply([{"file": "src/pair.py", "old": "def b(x):\n    return x > 1", "new": "def b(x):\n    return x >= 1"}])
        lines = self.survivors(self.hook())
        self.assertEqual(len([x for x in lines if ">=" in x]), 1, lines)

    def test_model_mutants_with_no_verdict_are_not_counted_as_caught_and_the_file_is_not_clean(self):
        self.add_covered_fee()
        self.reply([{"file": "src/fee.py", "old": "def fee(total):", "new": "def fee(total=0):"}])
        bindir = os.path.join(self.fake, "bin")
        os.makedirs(bindir)
        for tool in ("mutation-generate", "mutation-propose"):
            os.symlink(os.path.join(BIN, tool), os.path.join(bindir, tool))
        # the real runner, except that the batch run after the model was asked gets no verdict
        self.script("bin/mutate-job", '#!/bin/sh\ncase "$2" in */batch.json) if [ -f "$FAKE_DIR/asked" ]; then\n'
                    'echo \'{"total": 1, "caught": 0, "survived": 0, "survivors": [], "restored": true, "problem": ""}\'; exit 2\n'
                    'fi;; esac\nexec "%s" "$@"\n' % os.path.join(BIN, "mutate-job"))
        r = self.hook(env={"BUGBAIT_HOOK_BIN": bindir})
        self.assertAllowed(r, "only 0 of 1 mutants got a verdict")
        self.assertNotIn("were caught", r.out["systemMessage"])      # part of the file was not judged

    def test_a_hook_stopped_while_the_model_thinks_does_not_remember_a_clean_file(self):
        self.add_covered_fee()
        self.script("fake-model", FAKE_ASK.replace('cat "$FAKE_DIR/reply"', 'echo $$ > "$FAKE_DIR/pid"; exec sleep 30'))
        self.addCleanup(Later.kill_model, self)
        p, _ = Later.start(self, ready=self.model_pid)
        p.terminate()
        self.assertIn("stopped", p.stdout.read())
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertEqual(self.checked(), [])

    def test_the_cap_says_how_many_of_how_many(self):
        self.add_fee()
        said = "only 2 of 5 generated mutants run for src/fee.py"
        r = self.hook(env={"BUGBAIT_HOOK_MAX_MUTANTS": "2"}, model=False)
        self.assertEqual(self.log_rows()[-1]["mutants"], 2)
        if (r.out or {}).get("decision") == "block":
            self.assertIn(said, r.out["reason"])
        self.assertIn(said, r.out["systemMessage"])

    def test_all_caught_under_the_cap_still_says_how_many_of_how_many(self):
        self.add_fee()
        self.write("tests/test_fee.py", TEST_FEE + "        self.assertEqual(fee(50), 0)\n        self.assertEqual(fee(1), 5)\n")
        r = self.hook(env={"BUGBAIT_HOOK_MAX_MUTANTS": "2"}, model=False)
        self.assertEqual(r.out, {"systemMessage": "bugbait: 2 mutant(s) in the files checked this turn were caught: "
                                                  "src/fee.py; only 2 of 5 generated mutants run for src/fee.py"})

    def test_a_block_under_the_cap_says_how_many_of_how_many(self):
        self.add_fee()
        r = self.hook(env={"BUGBAIT_HOOK_MAX_MUTANTS": "4"}, model=False)
        self.survivors(r)                                                    # any 4 of 5 hold a survivor
        self.assertIn("only 4 of 5 generated mutants run for src/fee.py", r.out["reason"])

    def test_a_survivor_blocks_once_until_something_changes(self):
        self.add_fee()
        self.survivors(self.hook(model=False))
        self.assertAllowed(self.hook(model=False))

    def test_the_generator_setting_is_part_of_what_is_remembered(self):
        self.add_fee()
        self.reply("no list here")
        self.assertAllowed(self.hook(env={"BUGBAIT_HOOK_GENERATE": "0"}), "could not run")
        self.survivors(self.hook())

    def test_a_change_with_nothing_to_mutate_is_noted(self):
        self.write("src/calc.py", CALC_V1 + "# a comment\n")
        r = self.hook(model=False)
        self.assertAllowed(r, "no mutant to make on the changed lines of src/calc.py")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["nothing-to-mutate"])

    def test_a_test_command_that_runs_the_full_suite_is_refused(self):
        self.add_fee()
        r = self.hook(env={"BUGBAIT_HOOK_TEST_CMD": "PYTHONPATH=src python3 -B -m unittest"}, model=False)
        self.assertAllowed(r, "runs the full suite")
        again = self.hook(env={"BUGBAIT_HOOK_TEST_CMD": "PYTHONPATH=src python3 -B -m unittest"}, model=False)
        self.assertEqual(again.out, r.out)


class Sides(Base):
    """One side of a check going wrong, the generator's or the model's, with the generator on."""
    GENERATE = ""

    add_fee, add_covered_fee, survivors = Generated.add_fee, Generated.add_covered_fee, Generated.survivors

    def tools(self, **stubs):
        """A tool directory of the real tools, with the shell BODY given for any of them in its place."""
        bindir = os.path.join(self.fake, "bin")
        os.makedirs(bindir)
        for name in ("mutation-generate", "mutation-propose", "mutate-job"):
            body = stubs.get(name.replace("-", "_"))
            if body is None:
                os.symlink(os.path.join(BIN, name), os.path.join(bindir, name))
            elif body:                                  # "" leaves the tool out
                self.script("bin/" + name, "#!/bin/sh\n" + body + "\n")
        return {"BUGBAIT_HOOK_BIN": bindir}

    def second_batch(self, reply, code):
        """A mutate-job that is the real one, except for the batch it is given after the model was asked."""
        return ('case "$1 $2" in "gate "*/batch.json) if [ -f "$FAKE_DIR/asked" ]; then echo \'%s\'; exit %d; fi;; esac\n'
                'exec "%s" "$@"' % (json.dumps(reply), code, os.path.join(BIN, "mutate-job")))

    def model_adds_one(self):
        self.reply([{"file": "src/fee.py", "old": "def fee(total):", "new": "def fee(total=0):"}])

    NOT_RESTORED = {"total": 1, "caught": 1, "survived": 0, "survivors": [], "restored": False, "problem": ""}

    def test_a_missing_proposer_does_not_mark_the_file_checked(self):
        self.add_covered_fee()
        r = self.hook(env=self.tools(mutation_propose=""))
        self.assertAllowed(r, "mutation-propose was not found")
        self.assertIn("5 mutant(s)", r.out["systemMessage"])
        self.assertEqual(self.checked(), [])

    def test_a_lock_taken_before_the_model_mutants_ran_is_tried_again(self):
        self.add_covered_fee()
        self.model_adds_one()
        r = self.hook(env=self.tools(mutate_job=self.second_batch({"running": True, "phase": "queued"}, 10)))
        self.assertAllowed(r, "model mutants of src/fee.py not tested")
        self.assertNotIn("src/fee.py was not tested", r.out["systemMessage"])
        self.assertEqual(self.checked(), [])

    def test_a_model_timeout_the_budget_shortened_is_tried_again(self):
        self.add_covered_fee()
        self.script("fake-model", FAKE_ASK.replace('cat "$FAKE_DIR/reply"', 'exec sleep 90'))
        self.assertAllowed(self.hook(env={"BUGBAIT_HOOK_BUDGET": "60"}), "did not answer in time")
        self.assertEqual(self.checked(), [])

    def test_survivors_block_once_even_when_the_model_side_is_to_be_tried_again(self):
        self.add_fee()
        env = self.tools(mutation_propose="")
        self.survivors(self.hook(env=env))
        self.assertAllowed(self.hook(env=env))

    def test_a_crash_on_the_model_side_keeps_the_generated_survivors(self):
        self.add_fee()
        stub = 'while [ "$1" != --out ]; do shift; done; echo \'[{"file": "src/fee.py"}]\' > "$2"'
        r = self.hook(env=self.tools(mutation_propose=stub))
        self.assertEqual(len(self.survivors(r)), 3)
        self.assertIn("hook error (KeyError) on the model's mutants of src/fee.py", r.out["systemMessage"])

    def test_a_tree_the_model_batch_left_unrestored_is_said(self):
        self.add_covered_fee()
        self.model_adds_one()
        r = self.hook(env=self.tools(mutate_job=self.second_batch(self.NOT_RESTORED, 3)))
        self.assertAllowed(r, "check git status")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["not-restored"])
        self.assertEqual(self.checked(), [])

    def test_no_model_is_asked_after_a_generated_batch_that_could_not_run(self):
        self.add_fee()
        real = os.path.join(BIN, "mutate-job")
        stub = ('case "$1 $2" in "gate "*/batch.json) echo \'{"running": true, "phase": "queued"}\'; exit 10;; esac\n'
                'exec "%s" "$@"' % real)
        self.assertAllowed(self.hook(env=self.tools(mutate_job=stub)), "heavy-job lock")
        self.assertEqual(self.asked(), 0)

    def test_a_generator_that_hangs_is_tried_again(self):
        self.add_fee()
        env = dict(self.tools(mutation_generate="exec sleep 60"), BUGBAIT_HOOK_BUDGET="20")
        self.assertAllowed(self.hook(env=env, model=False), "mutation-generate timed out on src/fee.py")
        self.assertEqual(self.checked(), [])

    def test_a_generator_that_fails_says_why(self):
        self.add_fee()
        r = self.hook(env=self.tools(mutation_generate="echo boom >&2; exit 2"), model=False)
        self.assertAllowed(r, "mutation-generate could not run for src/fee.py (boom)")

    def test_a_generator_failure_stays_in_the_log_when_the_model_runs(self):
        self.add_covered_fee()
        self.model_adds_one()
        r = self.hook(env=self.tools(mutation_generate="echo boom >&2; exit 2"))
        self.survivors(r)
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["generate-failed", "survived"])

    # what counts as a changed line
    def committed_fee(self, source=FEE):
        self.write("src/fee.py", source)
        self.write("tests/test_fee.py", TEST_FEE)
        sh("git", "add", "src", "tests", cwd=self.repo)
        sh("git", "commit", "-qm", "fee", cwd=self.repo)

    def rename(self):
        sh("git", "mv", "src/fee.py", "src/price.py", cwd=self.repo)
        sh("git", "mv", "tests/test_fee.py", "tests/test_price.py", cwd=self.repo)
        self.write("tests/test_price.py", TEST_FEE.replace("from fee import", "from price import"))

    def test_a_pure_rename_mutates_nothing(self):
        self.committed_fee()
        self.rename()
        self.assertAllowed(self.hook(model=False))
        self.assertEqual(self.log_rows()[-1]["mutants"], 0)

    def test_a_renamed_and_edited_file_has_only_its_changed_lines_mutated(self):
        body = FEE + "\n\ndef same(x):\n    return x\n\n\ndef other(x):\n    return x\n"
        self.committed_fee(body)
        self.rename()
        self.write("src/price.py", body.replace("else 5", "else 7"))
        lines = self.survivors(self.hook(model=False))
        self.assertEqual({x.split()[0] for x in lines}, {"src/price.py:2"}, lines)

    def test_a_file_with_a_byte_order_mark_has_its_mutants_run(self):
        self.add_fee()
        with open(os.path.join(self.repo, "src", "fee.py"), "w", encoding="utf-8-sig") as fh:
            fh.write(FEE)
        self.assertEqual(len(self.survivors(self.hook(model=False))), 3)


class Empty(Base):
    def test_an_empty_new_file_is_not_mentioned(self):
        self.write("src/__init__.py", "")
        self.assertAllowed(self.hook())


PYTEST_CALC = ("from calc import add, sign\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\n"
               "def test_sign():\n    assert sign(5) == 1\n    assert sign(-3) == 0\n")


class Results(Base):
    """Files the hook once gave no result on."""

    def blocked(self, r):
        self.assertEqual((r.out or {}).get("decision"), "block", self.diagnose(r))
        return r.out["reason"]

    def need_pytest(self):
        if subprocess.run(["python3", "-c", "import pytest"], capture_output=True).returncode:
            if os.environ.get("REQUIRE_PYTEST"):
                self.fail("REQUIRE_PYTEST is set and pytest cannot be imported")
            self.skipTest("pytest is not installed")

    # a suite unittest cannot see
    def test_a_pytest_style_module_is_run_with_pytest(self):
        self.need_pytest()
        self.change()
        self.write("tests/test_calc.py", PYTEST_CALC)
        reason = self.blocked(self.hook())
        self.assertIn("src/calc.py:6  x > 0 -> x >= 0", reason)
        self.assertIn("python3 -B -m pytest -q -x tests/test_calc.py", reason)

    def test_without_pytest_a_pytest_style_module_is_skipped_and_said_so(self):
        self.change()
        self.write("tests/test_calc.py", PYTEST_CALC)
        os.makedirs(os.path.join(self.fake, "path"))                       # a python3 with no site-packages
        self.script("path/python3", "#!/bin/sh\nexec %s -S \"$@\"\n" % shlex.quote(sys.executable))
        r = self.hook(env={"PATH": os.path.join(self.fake, "path") + os.pathsep + os.environ["PATH"]})
        self.assertAllowed(r, "src/calc.py skipped: tests/test_calc.py needs pytest, which python3 cannot import")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["no-runner"])
        self.assertEqual(self.asked(), 0)

    def test_a_command_that_runs_no_test_is_not_reported_as_failing(self):
        self.change()
        self.write("tests/test_calc.py", PYTEST_CALC)
        r = self.hook(env={"BUGBAIT_HOOK_TEST_CMD": "PYTHONPATH=src python3 -B -m unittest {test}"})
        if sys.version_info < (3, 12):
            self.skipTest("unittest exits 0 on an empty run before 3.12")
        self.assertAllowed(r, "no mutants run for src/calc.py: its test command ran no tests")
        self.assertEqual(self.log_rows()[-1]["outcomes"], ["no-tests"])

    # tests found by what they import
    def test_a_test_module_is_found_by_what_it_imports(self):
        self.change()
        os.rename(os.path.join(self.repo, "tests", "test_calc.py"), os.path.join(self.repo, "tests", "test_sums.py"))
        self.assertIn("-p test_sums.py", self.blocked(self.hook()))

    def test_a_private_module_is_found_through_the_package_the_tests_import(self):
        os.makedirs(os.path.join(self.repo, "src", "pkg"))
        self.write("src/pkg/__init__.py", "from ._api import sign\n")
        self.write("src/pkg/_api.py", "from ._impl import sign\n")
        self.write("src/pkg/_impl.py", "def sign(x):\n    if x > 0:\n        return 1\n    return 0\n")
        self.write("tests/test_public.py",
                   "import unittest\nimport pkg\n\n\nclass T(unittest.TestCase):\n    def test_sign(self):\n"
                   "        self.assertEqual(pkg.sign(5), 1)\n        self.assertEqual(pkg.sign(-3), 0)\n")
        sh("git", "add", "src/pkg/__init__.py", "src/pkg/_api.py", cwd=self.repo)
        sh("git", "commit", "-qm", "pkg", cwd=self.repo)
        self.reply([{"file": "src/pkg/_impl.py", "old": "x > 0", "new": "x >= 0"}])
        reason = self.blocked(self.hook())
        self.assertIn("src/pkg/_impl.py:2  x > 0 -> x >= 0", reason)
        self.assertIn("-p test_public.py", reason)

    def test_tests_that_import_through_their_own_package_are_found_and_run(self):
        os.makedirs(os.path.join(self.repo, "src", "pkg"))
        self.write("src/pkg/__init__.py", "from ._impl import sign\n")
        self.write("src/pkg/_impl.py", "def sign(x):\n    if x > 0:\n        return 1\n    return 0\n")
        self.write("tests/__init__.py", "import pkg as lib\n")
        self.write("tests/test_public.py",
                   "import unittest\nfrom . import lib\n\n\nclass T(unittest.TestCase):\n    def test_sign(self):\n"
                   "        self.assertEqual(lib.sign(5), 1)\n        self.assertEqual(lib.sign(-3), 0)\n")
        sh("git", "add", "src/pkg/__init__.py", "tests/__init__.py", cwd=self.repo)
        sh("git", "commit", "-qm", "pkg", cwd=self.repo)
        self.reply([{"file": "src/pkg/_impl.py", "old": "x > 0", "new": "x >= 0"}])
        self.assertIn("src/pkg/_impl.py:2  x > 0 -> x >= 0", self.blocked(self.hook()))

    # scripts without a suffix
    def script_change(self, test):
        os.makedirs(os.path.join(self.repo, "bin"))
        self.write("bin/sign-of", "#!/usr/bin/env python3\ndef sign(x):\n    if x > 0:\n        return 1\n    return 0\n")
        self.write(test, "import importlib.machinery\nimport importlib.util\nimport os\nimport unittest\n\n"
                   "PATH = os.path.join(os.path.dirname(__file__), '..', 'bin', 'sign-of')\n"
                   "loader = importlib.machinery.SourceFileLoader('s', PATH)\n"
                   "s = importlib.util.module_from_spec(importlib.util.spec_from_loader('s', loader))\n"
                   "loader.exec_module(s)\n\n\nclass T(unittest.TestCase):\n    def test_sign(self):\n"
                   "        self.assertEqual(s.sign(5), 1)\n        self.assertEqual(s.sign(-3), 0)\n")
        self.reply([{"file": "bin/sign-of", "old": "x > 0", "new": "x >= 0"}])
        reason = self.blocked(self.hook())
        self.assertIn("bin/sign-of:3  x > 0 -> x >= 0", reason)

    def test_an_extensionless_python_script_is_tested(self):
        self.script_change("tests/test_sign_of.py")

    def test_a_script_is_found_by_a_test_that_names_it(self):
        self.script_change("tests/test_tools.py")

    def test_a_script_that_is_not_python_is_left_alone(self):
        self.write("run", "#!/bin/sh\necho hi\n")
        self.write("NOTES", "python\n")
        self.assertAllowed(self.hook())
        self.assertEqual(self.log_rows()[-1]["outcome"], "no-changes")

    def test_the_mutants_job_does_not_time_the_tests_the_canary_timed(self):
        self.change()
        with open(os.path.join(self.fake, "canary-reply"), "w") as fh:
            fh.write('{"total": 1, "caught": 1, "survived": 0, "survivors": [], "restored": true, "problem": "",'
                     ' "timeoutS": 77}')
        with open(os.path.join(self.fake, "canary-exit"), "w") as fh:
            fh.write("0")
        self.hook(env={"BUGBAIT_HOOK_BIN": Allows.fake_job_dir(self)})
        with open(os.path.join(self.fake, "job-calls")) as fh:
            canary, mutants = [c for c in fh.read().splitlines() if c.startswith("gate ")]
        self.assertNotIn("--timeout", canary)
        self.assertIn("--timeout 77", mutants)

    # a diff too long for one request
    def long_change(self, functions):
        """calc.py with FUNCTIONS functions of about 4000 characters each ahead of sign()."""
        body = "".join("\n\ndef one%d():\n%s    return %d\n" % (i, ("    # %s\n" % ("." * 90)) * 40, i + 100)
                       for i in range(functions))
        self.write("src/calc.py", CALC_V1 + body + "\n\ndef sign(x):\n    if x > 0:\n        return 1\n    return 0\n")
        self.write("tests/test_calc.py", TEST_V2)

    def test_a_long_diff_goes_to_the_model_in_parts(self):
        self.long_change(6)
        self.script("fake-model", FAKE_ASK.replace('cat > "$FAKE_DIR/prompt"', 'cat >> "$FAKE_DIR/prompt"'))
        r = self.hook()
        self.assertIn("x > 0 -> x >= 0", self.blocked(r))
        self.assertGreater(self.asked(), 1)
        with open(os.path.join(self.fake, "prompt")) as fh:
            prompt = fh.read()
        for text in ["return %d" % (i + 100) for i in range(6)] + ["def sign(x)"]:
            self.assertIn(text, prompt)
        self.assertEqual(r.out.get("systemMessage"), None, r.stdout)

    def test_the_model_is_asked_for_no_more_parts_than_the_mutant_cap(self):
        self.long_change(12)
        r = self.hook(env={"BUGBAIT_HOOK_MAX_MUTANTS": "2"})
        self.assertEqual(self.asked(), 2)
        self.assertRegex(r.out["systemMessage"], r"the model saw 2 of \d+ parts of src/calc.py's diff")

    def test_a_limit_you_set_is_a_cap_on_what_is_sent(self):
        self.change()
        r = self.hook(env={"BUGBAIT_HOOK_MAX_DIFF": "50"})
        self.assertAllowed(r, "src/calc.py not sent to the model: its diff is over BUGBAIT_HOOK_MAX_DIFF (50)")
        self.assertEqual(self.asked(), 0)

    # a source whose name is a standard module's
    def test_importing_a_standard_module_is_not_importing_a_file_of_that_name(self):
        if not hasattr(sys, "stdlib_module_names"):
            self.skipTest("this Python does not list its standard modules")
        os.makedirs(os.path.join(self.repo, "scripts"))
        self.write("scripts/logging.py", "def f():\n    return 1\n")
        self.write("tests/test_other.py", "import logging\nimport unittest\n")
        self.assertAllowed(self.hook(), "no test module found for scripts/logging.py")

    def test_a_url_that_ends_like_a_script_does_not_name_it(self):
        os.makedirs(os.path.join(self.repo, "bin"))
        self.write("bin/serve", "#!/usr/bin/env python3\nprint(1)\n")
        self.write("tests/test_routes.py", "URL = '/api/serve'\n")
        self.assertAllowed(self.hook(), "no test module found for bin/serve")

    # a package the tests import is followed only to what it imports, inside itself
    def package(self, init, other=None):
        os.makedirs(os.path.join(self.repo, "src", "pkg"))
        self.write("src/pkg/__init__.py", init)
        if other:
            self.write("src/outside.py", other)
        self.write("tests/test_public.py", "import unittest\nimport pkg\n")
        sh("git", "add", "src", "tests", cwd=self.repo)
        sh("git", "commit", "-qm", "pkg", cwd=self.repo)
        self.write("src/pkg/_impl.py", "def sign(x):\n    return x > 0\n")
        self.assertAllowed(self.hook(), "no test module found for src/pkg/_impl.py")

    def test_a_package_that_does_not_import_the_file_does_not_lead_to_it(self):
        self.package("")

    def test_a_package_is_not_followed_outside_itself(self):
        self.package("import outside\n", "import pkg._impl\n")

    # a run the budget stopped
    def stopped_job(self, final, earlier=None):
        """A mutate-job whose mutants' job is stopped with FINAL; with EARLIER, only after one that ends with that."""
        bindir = os.path.join(self.fake, "bin")
        os.makedirs(bindir)
        for name in ("mutation-propose", "mutation-generate"):
            os.symlink(os.path.join(BIN, name), os.path.join(bindir, name))
        for name, value in (("final", final), ("earlier", earlier)):
            if value:
                self.write_fake(name, json.dumps(value))
        job = self.script("job", STOPPED_JOB)
        os.rename(job, os.path.join(bindir, "mutate-job"))
        return {"BUGBAIT_HOOK_BIN": bindir}

    def write_fake(self, name, text):
        with open(os.path.join(self.fake, name), "w") as fh:
            fh.write(text)

    def test_a_stopped_model_run_is_not_counted_among_the_caught(self):
        self.change()
        self.reply([{"file": "src/calc.py", "old": "x > 0", "new": "x > 99"},
                    {"file": "src/calc.py", "old": "return 1", "new": "return 5"}])
        self.write_fake("running", '{"running": true, "done": 2}')
        env = self.stopped_job({"restored": True, "survivors": [], "notRunLines": ["2/2 FLAKY x"]},
                               {"total": 3, "caught": 3, "survived": 0, "survivors": [], "restored": True, "problem": ""})
        r = self.hook(env=dict(env, BUGBAIT_HOOK_GENERATE="1"))
        self.assertAllowed(r, "timed out and was cancelled after 1 of 2 mutants had a verdict")
        self.assertNotIn("were caught", r.out["systemMessage"])
        self.assertEqual(self.log_rows()[-1]["mutants"], 7)          # six of the generator's, one of the model's

    def test_a_cut_run_with_survivors_says_so_in_the_reason_and_is_not_marked_checked(self):
        self.change()
        env = self.stopped_job({"restored": True, "survivors": [{"id": "1", "line": "1/2 SURVIVED x"}]})
        said = "only 1 of 2 mutants for src/calc.py had a verdict before the budget ran out"
        self.assertIn(said, self.blocked(self.hook(env=env)))
        with open(os.path.join(self.repo, ".git", "bugbait-hook", "state.json")) as fh:
            self.assertTrue(json.load(fh)["s1"]["src/calc.py"].startswith("~"))
        self.assertAllowed(self.hook(env=env), said)                 # said again, not run again

    def test_a_model_run_stopped_after_survivors_of_the_generator_says_how_far_it_got_in_the_reason(self):
        self.change()
        self.reply([{"file": "src/calc.py", "old": "x > 0", "new": "x > 99"},
                    {"file": "src/calc.py", "old": "return 1", "new": "return 5"}])
        self.write_fake("running", '{"running": true, "done": 2}')
        env = self.stopped_job({"restored": True, "survivors": [], "judged": 1},
                               {"total": 3, "caught": 2, "survived": 1, "restored": True, "problem": "",
                                "survivors": [{"id": "1", "line": "1/3 SURVIVED x"}]})
        reason = self.blocked(self.hook(env=dict(env, BUGBAIT_HOOK_GENERATE="1")))
        self.assertIn("the model's mutants: only 1 of 2 mutants for src/calc.py had a verdict before the budget ran out", reason)
        with open(os.path.join(self.repo, ".git", "bugbait-hook", "state.json")) as fh:
            self.assertTrue(json.load(fh)["s1"]["src/calc.py"].startswith("~"))

    def test_a_diff_limit_of_nothing_sends_nothing(self):
        self.change()
        r = self.hook(env={"BUGBAIT_HOOK_MAX_DIFF": "0"})
        self.assertAllowed(r, "src/calc.py not sent to the model: BUGBAIT_HOOK_MAX_DIFF is 0")
        self.assertEqual(self.asked(), 0)

    def test_a_diff_limit_that_is_not_a_number_is_said_so_and_the_default_used(self):
        self.change()
        r = self.hook(env={"BUGBAIT_HOOK_MAX_DIFF": "lots"})
        self.assertIn("BUGBAIT_HOOK_MAX_DIFF 'lots' is not a whole number, 0 or more; 20000 used", self.blocked(r))
        self.assertEqual(self.asked(), 1)

    def test_after_a_cut_generator_run_the_model_is_not_asked(self):
        self.change()
        env = self.stopped_job({"restored": True, "survivors": [{"id": "1", "line": "1/2 SURVIVED x"}]})
        self.blocked(self.hook(env=dict(env, BUGBAIT_HOOK_GENERATE="1")))
        self.assertEqual(self.asked(), 0)


class Parts(unittest.TestCase):
    """The hook's own functions, where a whole run would only get there by timing."""

    @classmethod
    def setUpClass(cls):
        loader = importlib.machinery.SourceFileLoader("stop_hook", HOOK)
        cls.hook = importlib.util.module_from_spec(importlib.util.spec_from_loader("stop_hook", loader))
        keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True       # no bin/__pycache__: bin/ holds only tools
        try:
            loader.exec_module(cls.hook)
        finally:
            sys.dont_write_bytecode = keep

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        with open(os.path.join(self.root, "a.py"), "w") as fh:
            fh.write("x = 1\n")
        keys = ("BUGBAIT_HOOK_MAX_DIFF", "BUGBAIT_HOOK_MAX_MUTANTS")
        patch = mock.patch.dict(os.environ)
        patch.start()
        self.addCleanup(patch.stop)
        for k in keys:
            os.environ.pop(k, None)

    def run_of(self, seconds):
        return self.hook.Run(self.root, time.time() + seconds, {}, BIN, self.root)

    def test_a_no_tests_mark_renames_only_a_baseline_problem(self):
        def code(problem):
            return self.hook.failed(self.run_of(60), {"problem": problem, "noTests": True}, 2, "a.py")["code"]

        self.assertEqual(code("baseline: the test command fails on the unchanged tree (exit 1)"), "no-tests")
        self.assertEqual(code("job died"), "job-problem")

    def ask(self, seconds, cap):
        """model_mutants on a two-part diff: (the `until` of each request, the batch run, the result)."""
        os.environ["BUGBAIT_HOOK_MAX_MUTANTS"] = str(cap)
        diff = "--- a/a.py\n+++ b/a.py\n" + "".join("@@ -%d,0 +%d,1 @@\n+%s\n" % (i, i, "#" * 15000) for i in (1, 9))
        untils, ran = [], []

        def proposed(run, source, cmd, part, each, until):
            untils.append(until)
            return [{"file": "a.py", "old": "1", "new": "%d%d" % (len(untils), i)} for i in range(each)], None

        def run_batch(run, source, cmd, entries, *flags):
            ran.extend(entries)
            return self.hook.result("clean", mutants=len(entries))

        with mock.patch.object(self.hook, "proposed", proposed), mock.patch.object(self.hook, "run_batch", run_batch):
            out = self.hook.model_mutants(self.run_of(seconds), "a.py", "true", diff, [])
        return untils, ran, out

    def test_no_more_mutants_than_the_cap_are_run(self):
        untils, ran, _ = self.ask(300, 3)
        self.assertEqual((len(untils), len(ran)), (2, 3))

    def test_a_later_part_is_not_waited_for_past_half_the_budget(self):
        start = time.time()
        untils, _, _ = self.ask(100, 4)
        self.assertIsNone(untils[0])
        self.assertLess(untils[1], start + 60)

    def test_no_later_part_is_asked_for_when_half_the_budget_is_too_short(self):
        untils, _, out = self.ask(18, 4)
        self.assertEqual(len(untils), 1)
        self.assertEqual(out["parts"], "the model saw 1 of 2 parts of a.py's diff")

    def cut(self, done, **final):
        entries = [{"file": "a.py", "old": "1", "new": "2"}, {"file": "a.py", "old": "x", "new": "y"}]
        out = dict(self.hook.result("job-timeout", "timed out"), final=dict({"restored": True}, **final), done=done)
        return self.hook.cut_short(self.run_of(30), "a.py", entries, out)

    def test_a_survivor_counts_as_a_verdict_when_no_progress_was_read(self):
        self.assertIn("only 1 of 2 mutants", self.cut(None, survivors=[{"id": "1"}])["note"])

    def test_a_cut_run_that_did_not_restore_the_tree_says_so_and_keeps_its_survivors(self):
        out = self.cut(1, restored=False, survivors=[{"id": "1"}])
        self.assertEqual((out["code"], len(out["survivors"])), ("not-restored", 1))
        self.assertEqual(self.cut(1, restored=False)["code"], "not-restored")

    def test_the_verdicts_of_a_stopped_model_run_are_counted_but_the_file_is_not_clean(self):
        ours = self.hook.result("clean", mutants=3)
        out = self.hook.combine("a.py", ours, self.hook.result("job-timeout", "timed out", mutants=2))
        self.assertEqual((out["code"], out["mutants"]), ("partial", 5))

    def test_only_the_lines_that_are_a_verdict_count_as_judged(self):
        out = self.cut(2, judged=1, survivors=[{"id": "1"}], notRunLines=[])         # the other line was UNRESOLVED
        self.assertIn("only 1 of 2 mutants", out["note"])
        self.assertIn("only 1 of 2 mutants", out["cut"])

    def test_a_stopped_run_without_survivors_says_how_far_it_got_for_the_reason_too(self):
        self.assertIn("only 1 of 2 mutants for a.py had a verdict before the budget ran out", self.cut(1)["cut"])

    def test_a_model_run_that_got_no_verdict_for_some_is_not_clean_either(self):
        out = self.hook.combine("a.py", self.hook.result("clean", mutants=3),
                                self.hook.result("partial", "no survivor, but only 1 of 2 got a verdict", mutants=2))
        self.assertEqual((out["code"], out["mutants"]), ("partial", 3))

    def test_what_the_generators_run_and_the_models_run_each_say_of_being_cut_is_kept(self):
        r = self.hook.result
        said = dict(r("survived", "x", [("a.py:1", "m")], 1), cut="ours")
        theirs = dict(r("job-timeout", "y", mutants=1), cut="theirs")
        self.assertEqual(self.hook.combine("a.py", said, r("clean", mutants=1))["cut"], "ours")
        self.assertEqual(self.hook.combine("a.py", r("survived", "", [("a.py:1", "m")], 1), theirs)["cut"],
                         "the model's mutants: theirs")
        self.assertEqual(self.hook.combine("a.py", r("survived", "", [("a.py:1", "m")], 1), r("clean", mutants=1))["cut"], "")

    def test_a_class_that_only_has_object_for_a_base_is_one_unittest_does_not_see(self):
        with open(os.path.join(self.root, "test_a.py"), "w") as fh:
            fh.write("class TestA(object):\n    def test_x(self):\n        pass\n")
        self.assertEqual(self.hook.pytest_tests(self.root, "test_a.py"), (True, False))


class Notes(unittest.TestCase):
    def test_every_exit_path_is_in_the_design_doc(self):
        with open(os.path.join(ROOT, "docs", "claude-code-hook.md")) as fh:
            doc = fh.read()
        with open(HOOK) as fh:
            src = fh.read()
        codes = set(re.findall(r'(?:Stop\(|return |code = | else )\(?"([a-z]+(?:-[a-z]+)+)"', src))
        codes |= {"clean", "survived", "killed", "partial", "hook-error", "symlink", "canary-failed"}
        for code in sorted(codes):
            self.assertIn("`%s`" % code, doc, code)


# Two tests that run in this order and note, per process, a failure of the first and that the second ran.
TRACE = """%(head)s
from calc import add


def note(what):
    with open(%(log)r, "a") as fh:
        fh.write("%%d %%s\\n" %% (os.getpid(), what))


%(open)s
%(indent)sdef test_a_first(%(self)s):
%(indent)s    if add(2, 3) != 5:
%(indent)s        note("failed")
%(indent)s        raise AssertionError("add")


%(indent)sdef test_b_later(%(self)s):
%(indent)s    note("later")
"""


class FirstFailure(Base):
    """A mutant is caught by the first failing test, so the default command runs no test after it."""

    def trace(self, pytest=False):
        """Change calc.py and its tests; `a + b` -> `a - b` then fails the first of two tests."""
        self.log = os.path.join(self.fake, "trace")
        self.write("src/calc.py", CALC_V2)
        self.write("tests/test_calc.py", TRACE % {
            "log": self.log, "head": "import os" if pytest else "import os\nimport unittest",
            "open": "" if pytest else "class T(unittest.TestCase):",
            "indent": "" if pytest else "    ", "self": "" if pytest else "self"})
        self.reply([CAUGHT])

    def runs(self, env=None):
        """(did the unmutated runs reach the later test, did any run that failed reach it)"""
        r = self.hook(env=env)
        self.assertAllowed(r, "1 mutant(s) in the files checked this turn were caught")
        with open(self.log) as fh:
            rows = [line.split() for line in fh]
        failed = {pid for pid, what in rows if what == "failed"}
        later = {pid for pid, what in rows if what == "later"}
        self.assertTrue(failed, self.diagnose(r))
        return bool(later - failed), bool(later & failed)

    def need_pytest(self):
        if subprocess.run([sys.executable, "-c", "import pytest"], capture_output=True).returncode:
            if os.environ.get("REQUIRE_PYTEST"):
                self.fail("REQUIRE_PYTEST is set and pytest cannot be imported")
            self.skipTest("pytest is not installed")

    def test_the_default_command_stops_at_the_first_failing_test(self):
        self.trace()
        self.assertEqual(self.runs(), (True, False))

    def test_a_command_of_your_own_is_run_as_written(self):
        self.trace()
        self.assertEqual(self.runs({"BUGBAIT_HOOK_TEST_CMD": "PYTHONPATH=src python3 -B -m unittest {test}"}),
                         (True, True))

    def test_the_documented_pytest_command_stops_at_the_first_failing_test(self):
        self.need_pytest()
        self.trace(pytest=True)
        cmd = "PYTHONPATH=src %s -B -m pytest -q -x {test}" % shlex.quote(sys.executable)
        self.assertEqual(self.runs({"BUGBAIT_HOOK_TEST_CMD": cmd}), (True, False))


if __name__ == "__main__":
    unittest.main()
