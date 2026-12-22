"""bin/bugbait-stop-hook against a test module slower than the hook's budget. It waits out a real budget."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # test_stop_hook, beside this file
import test_stop_hook as base  # noqa: E402

# the second mutant makes every test that calls add() sleep past the budget
HANG = {"file": "src/calc.py", "old": "a + b", "new": "__import__('time').sleep(120) or a + b"}


class Slow(base.Base):
    def test_survivors_found_before_the_budget_ran_out_are_handed_back(self):
        self.change()
        self.reply([base.SURVIVOR, HANG])
        r = self.hook(env={"BUGBAIT_HOOK_BUDGET": "30"})
        self.assertEqual((r.out or {}).get("decision"), "block", self.diagnose(r))
        self.assertIn("src/calc.py:6  x > 0 -> x >= 0", r.out["reason"])
        self.assertIn("only 1 of 2 mutants for src/calc.py had a verdict", r.out["systemMessage"])


if __name__ == "__main__":
    unittest.main()
