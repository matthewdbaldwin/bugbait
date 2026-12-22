"""mutate --check on a TypeScript or JavaScript file: transpile the original and the mutant with the tree's own esbuild (else its
typescript), and call the entry BAD when the mutant does not transpile, or transpiles to the original's output (a comment, spacing
or type-only change that no test can catch). Neither tool, or an original that does not transpile, gives no verdict. The tools here
are fakes with the real ones' contract; tests against a real esbuild and a real typescript skip when none is installed."""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import git_scrub  # noqa: E402
git_scrub.scrub()

MUTATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "mutate")

# esbuild's contract: source on stdin, --loader=L, transpiled text on stdout, exit 1 and a message on stderr when it does not parse.
# The fake drops comments and `: type` annotations and prints the tokens one space apart.
FAKE_ESBUILD = r'''#!/usr/bin/env python3
import re, sys
args = sys.argv[1:]
src = sys.stdin.read()
open("esbuild.args", "a").write(" ".join(args) + "\n")
if "SYNTAX_ERROR" in src:
    sys.stderr.write("error: Unexpected SYNTAX_ERROR\n"); sys.exit(1)
src = re.sub(r"//[^\n]*|/\*.*?\*/", "", src, flags=re.S)
src = re.sub(r":\s*(number|string|boolean)\b", "", src)
sys.stdout.write(" ".join(src.split()) + "\n")
'''

# typescript's contract: ts.transpileModule(text, {fileName, reportDiagnostics, compilerOptions}) -> {outputText, diagnostics}
FAKE_TS = r'''
exports.ScriptTarget = {ESNext: 99}; exports.ModuleKind = {ESNext: 99}; exports.JsxEmit = {Preserve: 1};
exports.transpileModule = function (text, opts) {
  if (text.includes("SYNTAX_ERROR")) return {outputText: "", diagnostics: [{messageText: "Unexpected SYNTAX_ERROR"}]};
  text = text.replace(/\/\/[^\n]*|\/\*[\s\S]*?\*\//g, "").replace(/:\s*(number|string|boolean)\b/g, "");
  return {outputText: text.split(/\s+/).filter(Boolean).join(" ") + "\n", diagnostics: []};
};
'''

SRC = "// adds\nexport function add(a: number, b: number): number {\n  return a + b;\n}\n"


class Tree:
    def __init__(self, test, esbuild=True, ts=False, src=SRC, name="src.ts"):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "repo")
        self.sub = os.path.join(self.dir, "pkg", "lib")
        os.makedirs(self.sub)
        os.makedirs(os.path.join(self.dir, "node_modules", ".bin"))
        with open(os.path.join(self.dir, "package.json"), "w") as fh:
            fh.write("{}\n")
        self.file = os.path.join(self.sub, name)
        with open(self.file, "w") as fh:
            fh.write(src)
        if esbuild:
            path = os.path.join(self.dir, "node_modules", ".bin", "esbuild")
            with open(path, "w") as fh:
                fh.write(FAKE_ESBUILD)
            os.chmod(path, 0o755)
        if ts:
            os.makedirs(os.path.join(self.dir, "node_modules", "typescript", "lib"))
            with open(os.path.join(self.dir, "node_modules", "typescript", "lib", "typescript.js"), "w") as fh:
                fh.write(FAKE_TS)

    def check(self, old, new, **entry):
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump([dict(file=self.file, old=old, new=new, **entry)], fh)
        return subprocess.run([sys.executable, MUTATE, "--check", spec], text=True, capture_output=True, timeout=60, cwd=self.dir)


class CheckJs(unittest.TestCase):
    def test_a_comment_only_change_is_bad(self):
        r = Tree(self).check("// adds", "// sums")
        self.assertEqual(r.returncode, 2)
        self.assertIn("BAD", r.stdout)
        self.assertIn("leaves the compiled output the same", r.stdout)

    def test_a_spacing_only_change_is_bad(self):
        r = Tree(self).check("return a + b;", "return  a   +   b;")
        self.assertIn("leaves the compiled output the same", r.stdout)

    def test_a_type_only_change_is_bad(self):
        r = Tree(self).check("b: number): number", "b: string): string")
        self.assertIn("leaves the compiled output the same", r.stdout)
        self.assertEqual(r.returncode, 2)

    def test_a_real_change_is_ok(self):
        r = Tree(self).check("a + b", "a - b")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("1/1 OK", r.stdout)
        self.assertIn("1 ok, 0 bad", r.stdout)

    def test_a_mutant_that_does_not_transpile_is_bad(self):
        r = Tree(self).check("a + b", "a + SYNTAX_ERROR")
        self.assertIn("BAD", r.stdout)
        self.assertIn("the change does not parse", r.stdout)
        self.assertIn("Unexpected SYNTAX_ERROR", r.stdout)

    def test_an_original_that_does_not_transpile_gets_no_verdict(self):
        r = Tree(self, src=SRC + "SYNTAX_ERROR\n").check("// adds", "// sums")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("1/1 OK", r.stdout)

    def test_no_transpiler_gets_no_verdict(self):
        r = Tree(self, esbuild=False).check("// adds", "// sums")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("1/1 OK", r.stdout)

    def test_the_tool_is_found_in_a_parent_directory_of_the_file(self):
        t = Tree(self)       # node_modules sits two directories above src.ts
        self.assertIn("leaves the compiled output the same", t.check("// adds", "// sums").stdout)

    def test_esbuild_gets_the_loader_of_the_extension(self):
        for name, loader in (("a.ts", "ts"), ("a.tsx", "tsx"), ("a.js", "js"), ("a.jsx", "jsx"), ("a.mjs", "js"), ("a.mts", "ts"), ("A.TSX", "tsx")):
            t = Tree(self, name=name, src="// c\nconst x = 1 + 2;\n")
            t.check("1 + 2", "1 - 2")
            with open(os.path.join(t.dir, "esbuild.args")) as fh:
                self.assertTrue(all(f"--loader={loader}" in ln.split() for ln in fh.read().splitlines()), (name, loader))

    def test_a_javascript_file_is_judged_too(self):
        t = Tree(self, name="a.js", src="// c\nconst x = 1 + 2;\n")
        self.assertIn("leaves the compiled output the same", t.check("// c", "// d").stdout)

    def test_typescript_is_used_when_there_is_no_esbuild(self):
        if not shutil.which("node"):
            self.skipTest("no node")
        t = Tree(self, esbuild=False, ts=True)
        self.assertIn("leaves the compiled output the same", t.check("// adds", "// sums").stdout)
        self.assertIn("1/1 OK", t.check("a + b", "a - b").stdout)
        self.assertIn("the change does not parse", t.check("a + b", "a + SYNTAX_ERROR").stdout)

    def test_esbuild_wins_over_typescript(self):
        t = Tree(self, ts=True)
        t.check("a + b", "a - b")
        self.assertTrue(os.path.exists(os.path.join(t.dir, "esbuild.args")))

    def test_an_esbuild_that_cannot_run_gets_no_verdict(self):
        t = Tree(self)
        os.chmod(os.path.join(t.dir, "node_modules", ".bin", "esbuild"), 0o644)
        r = t.check("// adds", "// sums")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("1/1 OK", r.stdout)

    def test_a_tool_that_fails_to_run_on_the_mutant_gives_no_verdict_not_a_parse_error(self):
        t = Tree(self)
        path = os.path.join(t.dir, "node_modules", ".bin", "esbuild")
        with open(path, "w") as fh:     # works for the original, dies (as a loaded or broken tool does) when the mutant is the input
            fh.write("#!/bin/sh\ncat > in.txt\nif grep -q MUT in in.txt; then echo 'cannot run' >&2; exit 126; fi\ncat in.txt\n")
        r = t.check("a + b", "MUT")
        self.assertIn("1/1 OK", r.stdout)
        self.assertNotIn("does not parse", r.stdout)

    def test_a_tool_killed_by_a_signal_on_the_mutant_gives_no_verdict(self):
        t = Tree(self)
        path = os.path.join(t.dir, "node_modules", ".bin", "esbuild")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\ncat > in.txt\nif grep -q MUT in in.txt; then kill -9 $$; fi\ncat in.txt\n")
        r = t.check("a + b", "MUT")
        self.assertIn("1/1 OK", r.stdout)
        self.assertNotIn("does not parse", r.stdout)

    def test_a_tool_that_exits_one_with_nothing_to_say_gives_no_verdict(self):
        t = Tree(self)
        path = os.path.join(t.dir, "node_modules", ".bin", "esbuild")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\ncat > in.txt\nif grep -q MUT in.txt; then exit 1; fi\ncat in.txt\n")
        self.assertIn("1/1 OK", t.check("a + b", "MUT").stdout)

    def test_a_tool_above_the_project_root_is_not_used(self):
        t = Tree(self)
        shutil.rmtree(os.path.join(t.dir, "node_modules"))       # the project has none; a stray one sits above its package.json
        os.makedirs(os.path.join(t.tmp.name, "node_modules", ".bin"))
        path = os.path.join(t.tmp.name, "node_modules", ".bin", "esbuild")
        with open(path, "w") as fh:
            fh.write(FAKE_ESBUILD)
        os.chmod(path, 0o755)
        r = t.check("// adds", "// sums")
        self.assertIn("1/1 OK", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(t.dir, "esbuild.args")))

    def test_the_search_goes_up_to_the_git_root_past_a_package_json(self):
        t = Tree(self)                  # a workspace: node_modules at the git root, a package.json in the package below it
        os.makedirs(os.path.join(t.dir, ".git"))
        with open(os.path.join(t.sub, "package.json"), "w") as fh:
            fh.write("{}\n")
        self.assertIn("leaves the compiled output the same", t.check("// adds", "// sums").stdout)

    def test_an_uppercase_extension_is_judged(self):
        t = Tree(self, name="SRC.TS")
        self.assertIn("leaves the compiled output the same", t.check("// adds", "// sums").stdout)

    def test_an_esbuild_that_is_not_executable_is_skipped_for_typescript(self):
        if not shutil.which("node"):
            self.skipTest("no node")
        t = Tree(self, ts=True)
        os.chmod(os.path.join(t.dir, "node_modules", ".bin", "esbuild"), 0o644)
        self.assertIn("leaves the compiled output the same", t.check("// adds", "// sums").stdout)

    def test_the_original_is_transpiled_once_per_file(self):
        t = Tree(self)
        spec = os.path.join(t.tmp.name, "two.json")
        with open(spec, "w") as fh:
            json.dump([{"file": t.file, "old": "a + b", "new": "a - b"}, {"file": t.file, "old": "// adds", "new": "// sums"}], fh)
        subprocess.run([sys.executable, MUTATE, "--check", spec], capture_output=True, timeout=60, cwd=t.dir)
        with open(os.path.join(t.dir, "esbuild.args")) as fh:
            self.assertEqual(len(fh.read().splitlines()), 3)      # the original, then one mutant each

    def test_a_python_file_is_unchanged(self):
        t = Tree(self, name="a.py", src="x = 1\n")
        self.assertNotIn("compiled output", t.check("x = 1", "x =  1").stdout)

    def test_another_language_gets_no_verdict(self):
        t = Tree(self, name="a.rb", src="# c\nx = 1\n")
        r = t.check("# c", "# d")
        self.assertEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(t.dir, "esbuild.args")))

    def test_the_other_checks_still_come_first(self):
        r = Tree(self).check("nothing like this", "x")
        self.assertIn("BAD", r.stdout)
        self.assertIn("occurs 0 times", r.stdout)


def _real(pattern):
    found = sorted(glob.glob(os.path.expanduser(pattern)))
    return found[0] if found else None


@unittest.skipUnless(_real("~/dev/*/node_modules/.bin/esbuild"), "no esbuild installed")
class RealEsbuild(unittest.TestCase):
    def test_real_esbuild_judges_comments_types_and_code(self):
        t = Tree(self, esbuild=False)
        shutil.rmtree(os.path.join(t.dir, "node_modules"))
        os.symlink(os.path.dirname(os.path.dirname(os.path.dirname(_real("~/dev/*/node_modules/.bin/esbuild")))) + "/node_modules",
                   os.path.join(t.dir, "node_modules"))
        self.assertIn("leaves the compiled output the same", t.check("// adds", "// sums").stdout)
        self.assertIn("leaves the compiled output the same", t.check("b: number): number", "b: string): string").stdout)
        self.assertIn("leaves the compiled output the same", t.check("return a + b;", "return  a   +b ;").stdout)
        self.assertIn("1/1 OK", t.check("a + b", "a - b").stdout)
        self.assertIn("the change does not parse", t.check("a + b", "a + )").stdout)

    def test_a_legal_comment_is_not_output_that_a_test_could_see(self):
        t = Tree(self, esbuild=False, src="/*! license a */\nexport const x = 1 + 2;\n")
        shutil.rmtree(os.path.join(t.dir, "node_modules"))
        os.symlink(os.path.dirname(os.path.dirname(os.path.dirname(_real("~/dev/*/node_modules/.bin/esbuild")))) + "/node_modules",
                   os.path.join(t.dir, "node_modules"))
        self.assertIn("leaves the compiled output the same", t.check("license a", "license b").stdout)


@unittest.skipUnless(_real("~/dev/*/node_modules/typescript/lib/typescript.js") and shutil.which("node"), "no typescript or node")
class RealTypescript(unittest.TestCase):
    def test_real_typescript_judges_comments_types_and_code(self):
        t = Tree(self, esbuild=False)
        shutil.rmtree(os.path.join(t.dir, "node_modules"))
        ts = _real("~/dev/*/node_modules/typescript/lib/typescript.js")
        os.makedirs(os.path.join(t.dir, "node_modules"))
        os.symlink(os.path.dirname(os.path.dirname(ts)), os.path.join(t.dir, "node_modules", "typescript"))
        self.assertIn("leaves the compiled output the same", t.check("// adds", "// sums").stdout)
        self.assertIn("leaves the compiled output the same", t.check("b: number): number", "b: string): string").stdout)
        self.assertIn("leaves the compiled output the same", t.check("return a + b;", "return  a   +b ;").stdout)
        self.assertIn("1/1 OK", t.check("a + b", "a - b").stdout)
        self.assertIn("the change does not parse", t.check("a + b", "a + )").stdout)

    def test_a_legal_comment_is_dropped_as_esbuild_drops_it(self):
        t = Tree(self, esbuild=False, src="/*! license a */\nexport const x = 1 + 2;\nconst s = '/*! keep */';\n")
        shutil.rmtree(os.path.join(t.dir, "node_modules"))
        os.makedirs(os.path.join(t.dir, "node_modules"))
        os.symlink(os.path.dirname(os.path.dirname(_real("~/dev/*/node_modules/typescript/lib/typescript.js"))),
                   os.path.join(t.dir, "node_modules", "typescript"))
        self.assertIn("leaves the compiled output the same", t.check("license a", "license b").stdout)
        self.assertIn("1/1 OK", t.check("keep", "other").stdout)      # the same text inside a string is code


if __name__ == "__main__":
    unittest.main()
