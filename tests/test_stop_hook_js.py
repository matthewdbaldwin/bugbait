"""The Stop hook on JavaScript and TypeScript: the model's mutants, run with the repo's own vitest or jest.

The runners and esbuild are stand-ins: the runner passes unless the source it is pointed at holds the canary or `a - b`,
and records where it ran and with what. The real mutation-propose, mutate-job and mutate do the rest.
"""
import json
import os
import sys
import tempfile
import time
import unittest

import test_stop_hook as base

sys.path.insert(0, base.ROOT)  # bugbait, when this module runs alone

V1 = "export const add = (a, b) => a + b;\n"
V2 = V1 + "export function sign(x) {\n  if (x > 0) return 1;\n  return 0;\n}\n"
SURVIVOR = {"file": "src/calc.js", "old": "x > 0", "new": "x >= 0", "label": "boundary"}
CAUGHT = {"file": "src/calc.js", "old": "a + b", "new": "a - b", "label": "operator"}
IMPORTS = "import { add } from '../src/calc';\n"


class Js(base.Base):
    GENERATE = ""

    def setUp(self):
        super().setUp()
        os.remove(os.path.join(self.repo, "src", "calc.py"))
        os.remove(os.path.join(self.repo, "tests", "test_calc.py"))
        self.write(".gitignore", "node_modules\n")
        self.package(".", "jest")
        self.tool(".", "esbuild", "exec cat\n")
        self.write("src/calc.js", V1)
        self.write("tests/calc.test.js", IMPORTS)
        self.commit()
        self.write("src/calc.js", V2)
        self.reply([SURVIVOR, CAUGHT])

    def env(self, env=None, model=True):
        e = super().env(env, model)
        e.pop("CI", None)                                 # set on runners and boxes; the fake runner logs it
        return e

    def commit(self):
        base.sh("git", "add", "-A", cwd=self.repo)
        base.sh("git", "commit", "-qm", "c", cwd=self.repo)

    def make(self, rel, text):
        os.makedirs(os.path.dirname(os.path.join(self.repo, rel)), exist_ok=True)
        self.write(rel, text)

    def package(self, where, *runners, source="src/calc.js"):
        self.make(os.path.join(where, "package.json"), json.dumps({"devDependencies": dict.fromkeys(runners, "1")}))
        for name in runners:
            self.tool(where, name, 'echo "%s $(case "$PWD" in */web) echo web;; *) echo root;; esac) ${CI:-noci} $*" >> "$FAKE_DIR/ran"\n'
                                   'if grep -qE "bugbait canary|a - b|x >= 0" %s; then basename "$PWD" >> "$FAKE_DIR/mutant-ran-in"; fi\n'
                                   '! grep -qE "bugbait canary|a - b" %s\n' % (name, source, source))

    def tool(self, where, name, body):
        self.make(os.path.join(where, "node_modules", ".bin", name), "#!/bin/sh\n" + body)
        os.chmod(os.path.join(self.repo, where, "node_modules", ".bin", name), 0o755)

    def ran(self):
        try:
            with open(os.path.join(self.fake, "ran")) as fh:
                return sorted(set(fh.read().splitlines()))
        except OSError:
            return []

    def outcomes(self):
        return self.log_rows()[-1]["outcomes"]

    def assertSkipped(self, r, outcome, note):
        self.assertAllowed(r, note)
        self.assertEqual(self.outcomes(), [outcome], self.diagnose(r))
        self.assertEqual(self.asked(), 0, "nothing is sent for a skipped file")


class Survivors(Js):
    def test_a_surviving_mutant_of_a_js_file_is_handed_back_with_the_jest_command(self):
        r = self.hook()
        self.assertEqual((r.out or {}).get("decision"), "block", self.diagnose(r))
        self.assertNotIn("systemMessage", r.out)          # the Python rule generator is not tried on it
        lines = r.out["reason"].splitlines()
        self.assertEqual(lines[1:], ["src/calc.js:3  x > 0 -> x >= 0  "
                                     "(run: node_modules/.bin/jest --ci --runInBand --runTestsByPath tests/calc.test.js)"])
        self.assertEqual(self.ran(), ["jest root noci --ci --runInBand --runTestsByPath tests/calc.test.js"])
        with open(os.path.join(self.fake, "mutant-ran-in")) as fh:
            self.assertEqual(set(fh.read().split()), {"tree"})             # never in the checkout

    def test_typescript_in_a_package_below_the_root_runs_vitest_from_that_package(self):
        os.remove(os.path.join(self.repo, "src", "calc.js"))
        self.package("web", "vitest", "jest", source="lib/calc.ts")
        self.make("web/lib/calc.ts", V1)
        self.make("web/lib/calc.test.ts", "import { add } from './calc';\n")
        self.tool("web", "esbuild", "exec cat\n")
        self.commit()
        self.make("web/lib/calc.ts", V2)
        self.reply([dict(SURVIVOR, file="web/lib/calc.ts")])
        r = self.hook()
        self.assertEqual((r.out or {}).get("decision"), "block", self.diagnose(r))
        self.assertIn("(run: cd web && CI=true node_modules/.bin/vitest run lib/calc.test.ts)", r.out["reason"])
        self.assertEqual(self.ran(), ["vitest web true run lib/calc.test.ts"])     # vitest, though jest is there too

    def test_the_checkout_is_left_as_it_was(self):
        before = base.sh("git", "status", "--short", cwd=self.repo).stdout
        self.hook()
        self.assertEqual(base.sh("git", "status", "--short", cwd=self.repo).stdout, before)
        with open(os.path.join(self.repo, "src", "calc.js")) as fh:
            self.assertEqual(fh.read(), V2)

    def test_the_test_command_setting_is_for_python_only(self):
        r = self.hook(env={"BUGBAIT_HOOK_TEST_CMD": "python3 -m pytest {test}"})
        self.assertIn("node_modules/.bin/jest", (r.out or {}).get("reason", ""), self.diagnose(r))


    def test_an_edit_to_a_chosen_test_alone_has_the_file_checked_again(self):
        self.hook()
        self.make("tests/calc.test.js", IMPORTS + "// one more case\n")
        r = self.hook()
        self.assertEqual((r.out or {}).get("decision"), "block", self.diagnose(r))


class Choosing(Js):
    def already_there(self):
        """Commit the tests made so far, so that they are not part of the change."""
        base.sh("git", "add", "-A", "tests", cwd=self.repo)
        base.sh("git", "commit", "-qm", "t", cwd=self.repo)

    def chosen(self, env=None):
        self.hook(env=env)
        return [x for line in self.ran() for x in line.split() if x.endswith(".js")]

    def test_the_test_with_the_files_name_comes_first_then_importers_three_at_most(self):
        os.remove(os.path.join(self.repo, "tests", "calc.test.js"))
        for name in ("tests/calc.test.js", "tests/a.test.js", "tests/b.test.js", "tests/c.test.js"):
            self.make(name, IMPORTS)
        self.already_there()
        r = self.hook()
        ran = self.ran()[0].split()[6:]
        self.assertEqual(ran, ["tests/calc.test.js", "tests/a.test.js", "tests/b.test.js"])
        self.assertIn("src/calc.js: 3 of 4 test files run", r.out.get("systemMessage", ""))

    def test_a_test_is_found_by_what_it_imports_relative_or_from_the_package_root(self):
        os.remove(os.path.join(self.repo, "tests", "calc.test.js"))
        self.make("tests/rel.test.js", "const c = require('../src/calc.js');\n")
        self.make("tests/alias.test.js", "const c = await import('@/src/calc');\n")
        self.make("tests/other.test.js", "import x from '../src/calculator';\njest.mock('../src/calc');\n")
        self.already_there()
        self.assertEqual(self.chosen(), ["tests/alias.test.js", "tests/rel.test.js"])

    def test_e2e_and_integration_tests_are_never_chosen(self):
        os.remove(os.path.join(self.repo, "tests", "calc.test.js"))
        self.make("e2e/calc.spec.js", IMPORTS)
        self.make("tests/integration/calc.test.js", "import { add } from '../../src/calc';\n")
        r = self.hook()
        self.assertSkipped(r, "no-test", "no test file found for src/calc.js (2 under e2e/ or integration/ left out)")
        self.assertEqual(self.ran(), [])

    def test_a_test_named_or_placed_as_e2e_or_integration_is_left_out_whatever_the_case(self):
        os.remove(os.path.join(self.repo, "tests", "calc.test.js"))
        for name in ("tests/calc.integration.test.js", "tests/calc.E2E.spec.js", "Integration/calc.test.js",
                     "tests/e2e-tests/calc.test.js"):
            self.make(name, "import { add } from '%ssrc/calc';\n" % ("../" * name.count("/")))
        r = self.hook()
        self.assertSkipped(r, "no-test", "(4 under e2e/ or integration/ left out)")
        self.assertEqual(self.ran(), [])

    def test_a_vitest_path_that_would_also_pick_an_integration_test_is_left_out(self):
        self.package(".", "vitest")
        os.remove(os.path.join(self.repo, "tests", "calc.test.js"))
        self.make("src/calc.test.js", "import { add } from './calc';\n")
        self.make("integration/src/calc.test.js", "// talks to a database\n")
        r = self.hook()
        self.assertSkipped(r, "no-test", "(2 under e2e/ or integration/ left out)")   # both: see the docs
        self.assertEqual(self.ran(), [])

    def test_tests_the_change_added_or_edited_come_first_though_they_do_not_import_the_file(self):
        self.make("tests/app.test.js", "request(app);\n")     # loads the whole app
        self.assertEqual(self.chosen(), ["tests/app.test.js", "tests/calc.test.js"])

    def test_of_the_changed_tests_those_that_import_the_file_come_first(self):
        self.make("tests/a.test.js", "request(app);\n")
        self.make("tests/b.test.js", IMPORTS)
        self.assertEqual(self.chosen(), ["tests/b.test.js", "tests/a.test.js", "tests/calc.test.js"])

    def test_a_test_committed_since_the_base_counts_as_changed(self):
        self.make("tests/app.test.js", "request(app);\n")
        self.commit()
        self.assertEqual(self.chosen({"BUGBAIT_HOOK_BASE": "HEAD~1"}), ["tests/app.test.js", "tests/calc.test.js"])

    def test_a_changed_e2e_test_is_still_left_out(self):
        self.make("e2e/app.spec.js", "visit('/');\n")
        self.assertEqual(self.chosen(), ["tests/calc.test.js"])

    def test_tests_and_type_declarations_are_not_sources(self):
        base.sh("git", "checkout", "-q", "src/calc.js", cwd=self.repo)
        for name in ("src/calc.spec.ts", "src/__tests__/x.js", "src/types.d.ts"):
            self.make(name, "export const n = 1;\n")
        self.hook()
        self.assertEqual(self.log_rows()[-1]["outcome"], "no-changes")


class Skips(Js):
    def test_with_no_model_a_js_file_is_skipped_and_said_so(self):
        r = self.hook(model=False)
        self.assertSkipped(r, "no-model", "src/calc.js skipped: mutants for JavaScript and TypeScript need a model")
        self.assertEqual(self.ran(), [])
        self.assertIsNone(self.hook(model=False).out)                # said once
        self.assertEqual((self.hook().out or {}).get("decision"), "block")     # and checked once a model is set

    def test_a_runner_listed_under_dependencies_is_found(self):
        self.make("package.json", json.dumps({"dependencies": {"jest": "1"}}))
        self.assertEqual((self.hook().out or {}).get("decision"), "block")

    def test_with_no_test_at_all_nothing_is_said_about_left_out_ones(self):
        os.remove(os.path.join(self.repo, "tests", "calc.test.js"))
        r = self.hook()
        self.assertSkipped(r, "no-test", "no test file found for src/calc.js")
        self.assertNotIn("left out", r.out["systemMessage"])

    def test_a_package_with_no_runner_dependency_is_skipped(self):
        self.make("package.json", "{}")
        self.assertSkipped(self.hook(), "no-runner", "src/calc.js skipped: no package.json above it depends on vitest or jest")

    def test_a_runner_that_is_not_installed_is_skipped(self):
        os.remove(os.path.join(self.repo, "node_modules", ".bin", "jest"))
        self.assertSkipped(self.hook(), "no-runner", "src/calc.js skipped: jest is not installed (no node_modules/.bin/jest)")

    def test_without_esbuild_or_typescript_nothing_is_sent(self):
        os.remove(os.path.join(self.repo, "node_modules", ".bin", "esbuild"))
        self.assertSkipped(self.hook(), "no-checker", "src/calc.js skipped: no esbuild or typescript to check mutants with")

    def test_a_test_that_does_not_load_the_file_fails_the_canary(self):
        self.tool(".", "jest", "exit 0\n")
        self.assertSkipped(self.hook(), "not-imported", "the tests do not run the copy of src/calc.js")


class Rules(unittest.TestCase):
    """bugbait/jshook.py on a tree of files, with no hook around it."""

    def setUp(self):
        from bugbait import jshook
        self.js = jshook
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.files = []
        self.make("package.json", json.dumps({"devDependencies": {"jest": "1"}}))

    def make(self, rel, text=""):
        os.makedirs(os.path.dirname(os.path.join(self.root, rel)), exist_ok=True)
        with open(os.path.join(self.root, rel), "w") as fh:
            fh.write(text)
        self.files.append(rel)

    def find(self, source, package="", runner="jest"):
        return self.js.find_tests(self.root, source, package, runner, self.files)

    def test_which_files_are_sources(self):
        for ext in (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"):
            self.assertTrue(self.js.is_js("src/a" + ext) and self.js.is_source("src/a" + ext), ext)
        for path in ("e2e/helper.js", "src/__mocks__/a.ts", "src/x.d.css.ts", "src/x.d.mts", "test/a.js"):
            self.assertFalse(self.js.is_source(path), path)

    def test_only_a_file_with_a_test_in_it_counts_as_a_test_under___tests__(self):
        self.make("src/__tests__/calc.js", "it('adds', () => require('../calc'));\n")
        self.make("src/__tests__/each.js", "test.each`a`('x', () => require('../calc'));\n")
        self.make("src/__tests__/helpers.js", "import c from '../calc';\nexport const it2 = c.it();\n")
        self.assertEqual(self.find("src/calc.js")[0], ["src/__tests__/calc.js", "src/__tests__/each.js"])

    def test_the_nearest_test_comes_first(self):
        for name in ("src/a/b/c/d", "src/b/e", "src/c/f", "src/zz"):
            self.make(name + ".test.js", "import '%scalc';\n" % ("../" * (name.count("/") - 1) or "./"))
        self.assertEqual(self.find("src/calc.js")[0],
                         ["src/zz.test.js", "src/b/e.test.js", "src/c/f.test.js", "src/a/b/c/d.test.js"])

    def test_any_folder_with_e2e_or_integration_as_a_word_is_left_out(self):
        for path in ("tests/db-integration/x.test.js", "crm-integration/src/client.test.js", "__integration__/x.test.js",
                     "apps/web-e2e/x.test.js"):
            self.assertTrue(self.js.left_out(path), path)
        self.assertFalse(self.js.left_out("src/integrations/x.test.js"))

    def test_an_alias_reaches_the_package_root_or_its_src(self):
        self.make("tests/a.test.js", "import '@/calc';\n")
        self.assertEqual(self.find("src/calc.js")[0], ["tests/a.test.js"])
        self.assertEqual(self.find("calc.js")[0], ["tests/a.test.js"])

    def test_a_directory_import_is_its_index_but_index_is_no_name_match(self):
        self.make("tests/a.test.js", "require('../src/thing');\n")
        self.make("other/index.test.js")
        self.assertEqual(self.find("src/thing/index.js")[0], ["tests/a.test.js"])

    def test_another_packages_test_is_not_chosen(self):
        self.make("web/package.json", json.dumps({"devDependencies": {"jest": "1"}}))
        self.make("web/calc.test.js")
        self.make("calc.test.js")
        self.assertEqual(self.find("calc.js")[0], ["calc.test.js"])

    def test_only_vitest_leaves_out_a_path_that_is_part_of_a_left_out_one(self):
        self.make("src/calc.test.js")
        self.make("integration/src/calc.test.js")
        self.assertEqual(self.find("src/calc.js"), (["src/calc.test.js"], 1))
        self.assertEqual(self.find("src/calc.js", runner="vitest"), ([], 2))

    def test_binaries_and_a_checker_above_the_package_are_found(self):
        self.make("node_modules/typescript/lib/typescript.js")
        self.assertTrue(self.js.has_checker(self.root, "web/lib/calc.ts"))
        self.assertEqual(self.js.installed(self.root, "web", "node_modules/typescript/lib/typescript.js"),
                         "node_modules/typescript/lib/typescript.js")

    def test_a_package_directory_with_a_space_is_quoted(self):
        self.assertEqual(self.js.command("my web", "jest", "my web/jest", ["my web/a.test.js"]),
                         "cd 'my web' && jest --ci --runInBand --runTestsByPath a.test.js")


class Canary(unittest.TestCase):
    def test_it_goes_after_the_shebang_and_the_directives(self):
        from bugbait import jshook
        throw = jshook.CANARY
        for head in ("", "#!/usr/bin/env node\n", "'use strict';\n", '// why\n/* c */\n"use client"\n'):
            self.assertEqual(jshook.with_canary(head + "import x from 'y';\n"), head + throw + "import x from 'y';\n", head)
        self.assertEqual(jshook.with_canary("const s = 'use strict';\n"), throw + "const s = 'use strict';\n")
        self.assertEqual(jshook.with_canary("'use client'"), "'use client'\n" + throw)
        self.assertEqual(jshook.with_canary("\ufeffx;\n"), "\ufeff" + throw + "x;\n")
        self.assertEqual(jshook.with_canary("\ufeff'use strict';\n"), "\ufeff'use strict';\n" + throw)

    def test_many_comments_above_the_code_do_not_stall_it(self):
        from bugbait import jshook
        text = "/* a */\n" * 60 + "const x = 1;\n"
        started = time.time()
        self.assertEqual(jshook.with_canary(text), jshook.CANARY + text)
        self.assertLess(time.time() - started, 1)


if __name__ == "__main__":
    unittest.main()
