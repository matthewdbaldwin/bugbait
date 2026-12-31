"""The Stop hook with real jest and real vitest, where test_stop_hook_js.py has stand-ins. The model is still canned.

The runners are the ones tests/js-runners/package-lock.json names: `npm ci --ignore-scripts` in that directory. Without
them these tests are skipped; REQUIRE_JS_RUNNERS=1 (CI sets it) turns the skip into a failure.
"""
import json
import os
import shutil
import unittest

import test_stop_hook as base
import test_stop_hook_js as js

MODULES = os.path.join(base.ROOT, "tests", "js-runners", "node_modules")
CALC = ("function sign(x) {\n  if (x > 0) return 1;\n  return 0;\n}\n",
        "const add = (a, b) => a + b;\n")
# sign(0) is never asked, so `x > 0` -> `x >= 0` survives; `a + b` -> `a - b` is caught
CHECKS = ("test('add', () => { expect(add(2, 3)).toBe(5); });\n"
          "test('sign', () => { expect(sign(5)).toBe(1); expect(sign(-3)).toBe(0); });\n")


class Real(js.Js):
    def setUp(self):
        if not (shutil.which("node") and all(os.path.exists(os.path.join(MODULES, ".bin", n))
                                             for n in ("jest", "vitest", "esbuild"))):
            if os.environ.get("REQUIRE_JS_RUNNERS"):
                self.fail("REQUIRE_JS_RUNNERS is set and node, or `npm ci` in tests/js-runners, is missing")
            self.skipTest("no jest and vitest: npm ci --ignore-scripts in tests/js-runners")
        super().setUp()
        shutil.rmtree(os.path.join(self.repo, "node_modules"))
        # a directory of links: mutate refuses a node_modules that is itself a link out of the tree
        os.mkdir(os.path.join(self.repo, "node_modules"))
        for name in os.listdir(MODULES):
            os.symlink(os.path.join(MODULES, name), os.path.join(self.repo, "node_modules", name))

    def project(self, runner, head, foot, test_head):
        """A committed add() and its test run by RUNNER, then an uncommitted sign() and its test."""
        config = {"jest": {"cacheDirectory": os.path.join(self.fake, "jest-cache")}} if runner == "jest" else {}
        self.write("package.json", json.dumps(dict(config, devDependencies={runner: "1"})))
        sign, add = CALC
        first, second = CHECKS.splitlines(True)
        self.write("src/calc.js", head + add + foot % "add")
        self.write("tests/calc.test.js", test_head % "add" + first)
        self.commit()
        self.write("src/calc.js", head + add + sign + foot % "add, sign")
        self.write("tests/calc.test.js", test_head % "add, sign" + first + second)

    def verdict(self, command):
        r = self.hook()
        self.assertEqual((r.out or {}).get("decision"), "block", self.diagnose(r))
        self.assertEqual(r.out["reason"].splitlines()[1:], ["src/calc.js:3  x > 0 -> x >= 0  (run: %s)" % command])
        row = self.log_rows()[-1]
        self.assertEqual((row["mutants"], row["survived"], row["outcomes"]), (2, 1, ["survived"]), self.diagnose(r))

    def test_jest_gives_a_verdict(self):
        self.project("jest", "", "module.exports = { %s };\n", "const { %s } = require('../src/calc');\n")
        self.verdict("node_modules/.bin/jest --ci --runInBand --runTestsByPath tests/calc.test.js")

    def test_vitest_gives_a_verdict(self):
        self.project("vitest", "", "export { %s };\n",
                     "import { test, expect } from 'vitest';\nimport { %s } from '../src/calc';\n")
        self.verdict("CI=true node_modules/.bin/vitest run tests/calc.test.js")


if __name__ == "__main__":
    unittest.main()
