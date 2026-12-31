"""bin/bugbait-stop-hook against a test module slower than the hook's budget. The job, its mutants and its cancel are real;
only the moment the hook's wait for the job ends is chosen by an event (the first verdict) instead of the clock."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # test_stop_hook, beside this file
import test_stop_hook as base  # noqa: E402
import test_stop_hook_js as js  # noqa: E402

# the second mutant makes every test that calls add() sleep past the budget
HANG = {"file": "src/calc.py", "old": "a + b", "new": "__import__('time').sleep(120) or a + b"}


# the hook's mutate-job: the real one, except that the gate of the mutants (not the canary) stops waiting once one of
# them has a verdict, as it would when the budget ran out then. It records the two limits the hook gave it.
GATE_UNTIL_A_VERDICT = """#!/usr/bin/env python3
import json, os, subprocess, sys, time
real, args = [sys.executable, %r], sys.argv[1:]
if args[0] != "gate" or args[1].endswith("canary.json"):
    os.execv(real[0], real + args)
limits = {f: float(args[args.index(f) + 1]) for f in ("--max-wait", "--job-cap")}
with open(os.path.join(os.environ["FAKE_DIR"], "limits"), "w") as fh:
    json.dump(limits, fh)
args[args.index("--max-wait") + 1] = "0.1"
job = json.loads(subprocess.run(real + args, capture_output=True, text=True).stdout)["job"]
while True:
    s = subprocess.run(real + ["status", job], capture_output=True, text=True)
    state = json.loads(s.stdout)
    if not state.get("running") or state["done"]:
        break
    time.sleep(0.1)
print(s.stdout.strip())
sys.exit(s.returncode)
"""
BUDGET = 600      # a limit, not a wait


class Slow(base.Base):
    def bin_dir(self):
        d = os.path.join(self.fake, "bin")
        os.mkdir(d)
        os.symlink(os.path.join(base.BIN, "mutation-propose"), os.path.join(d, "mutation-propose"))
        job = self.script("bin/mutate-job", GATE_UNTIL_A_VERDICT % os.path.join(base.BIN, "mutate-job"))
        self.assertEqual(os.path.dirname(job), d)
        return d

    def test_survivors_found_before_the_budget_ran_out_are_handed_back(self):
        self.change()
        self.reply([base.SURVIVOR, HANG])
        r = self.hook(env={"BUGBAIT_HOOK_BUDGET": str(BUDGET), "BUGBAIT_HOOK_BIN": self.bin_dir()})
        self.assertEqual((r.out or {}).get("decision"), "block", self.diagnose(r))
        self.assertIn("src/calc.py:6  x > 0 -> x >= 0", r.out["reason"])
        self.assertIn("only 1 of 2 mutants for src/calc.py had a verdict", r.out["systemMessage"])
        with open(os.path.join(self.fake, "limits")) as fh:
            limits = json.load(fh)      # both come out of the budget, so the job cannot outlast the hook
        self.assertTrue(all(0 < v < BUDGET for v in limits.values()), limits)


class SlowModel(js.Js):
    def test_a_timeout_the_budget_caused_is_asked_again_though_the_operators_ran(self):
        os.remove(os.path.join(self.repo, "src", "calc.js"))
        self.package(".", "jest", source="src/calc.ts")
        self.tool(".", "jest", '! grep -qE "bugbait canary|\\|\\|" src/calc.ts\n')
        self.make("src/calc.ts", "export const f = (a) => a;\n")
        self.make("tests/calc.test.js", "import { f } from '../src/calc';\n")
        self.commit()
        self.make("src/calc.ts", "export const f = (a) => a ?? 1;\n")
        self.script("fake-model", '#!/bin/sh\necho x >> "$FAKE_DIR/asked"\nexec sleep 90\n')
        env = {"BUGBAIT_HOOK_BUDGET": "30", "BUGBAIT_HOOK_MODEL_TIMEOUT": "600"}
        for n in (1, 2):                                  # not remembered: the next turn asks again
            r = self.hook(env=env)
            self.assertAllowed(r, "the model did not answer in time for src/calc.ts")
            self.assertEqual(self.asked(), n, self.diagnose(r))
            self.assertEqual(self.outcomes(), ["propose-timeout"])


class SlowNoTests(js.Js):
    """A NoTests case of test_stop_hook_js that waits out the baseline's time limit, which kills the run."""

    red = js.NoTests.red

    def test_a_second_baseline_run_that_hangs_is_a_red_baseline(self):
        self.red(js.NoTests.FIRST_RUN_FINDS_NONE + "sleep 60\n", env={"MUTATE_JOB_BASELINE_MAX": "5"})


if __name__ == "__main__":
    unittest.main()
