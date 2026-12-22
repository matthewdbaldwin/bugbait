"""Tests for `mutate --report FILE.sarif`: a SARIF 2.1.0 file that lists the mutants nothing noticed."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import git_scrub  # noqa: E402
git_scrub.scrub()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MUTATE = os.path.join(ROOT, "bin", "mutate")
WORKFLOW = os.path.join(ROOT, "docs", "examples", "mutation-survivors.yml")
os.environ.setdefault("MUTATE_FREE_CORES", "64")

# The parts of the SARIF 2.1.0 schema (sarif-schema-2.1.0.json) that name required properties or fix a value, for the objects the report uses.
_LOCATION = {"type": "object", "properties": {"physicalLocation": {"type": "object", "properties": {
    "artifactLocation": {"type": "object", "properties": {"uri": {"type": "string"}}},
    "region": {"type": "object", "properties": {"startLine": {"type": "integer", "minimum": 1}}}}}}}
_RESULT = {"type": "object", "required": ["message"], "properties": {
    "ruleId": {"type": "string"},
    "level": {"enum": ["none", "note", "warning", "error"]},
    "message": {"type": "object", "properties": {"text": {"type": "string"}}},
    "locations": {"type": "array", "items": _LOCATION}}}
_DRIVER = {"type": "object", "required": ["name"], "properties": {
    "name": {"type": "string"},
    "rules": {"type": "array", "items": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}}}}
_RUN = {"type": "object", "required": ["tool"], "properties": {
    "tool": {"type": "object", "required": ["driver"], "properties": {"driver": _DRIVER}},
    "results": {"type": "array", "items": _RESULT}}}
SCHEMA = {"type": "object", "required": ["version", "runs"], "properties": {
    "version": {"enum": ["2.1.0"]}, "$schema": {"type": "string"}, "runs": {"type": "array", "items": _RUN}}}


def problems(value, schema, path="$"):
    """What is wrong with VALUE under SCHEMA (the few keywords above)."""
    out = []
    kind = schema.get("type")
    py = {"object": dict, "array": list, "string": str, "integer": int}.get(kind)
    if py and (not isinstance(value, py) or isinstance(value, bool)):
        return [f"{path}: not a {kind}"]
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{path}: {value!r} not one of {schema['enum']}")
    if "minimum" in schema and isinstance(value, int) and value < schema["minimum"]:
        out.append(f"{path}: below {schema['minimum']}")
    if isinstance(value, dict):
        out += [f"{path}: missing {k}" for k in schema.get("required", []) if k not in value]
        for k, sub in schema.get("properties", {}).items():
            if k in value:
                out += problems(value[k], sub, f"{path}.{k}")
    if isinstance(value, list) and "items" in schema:
        for i, v in enumerate(value):
            out += problems(v, schema["items"], f"{path}[{i}]")
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.realpath(self.tmp.name)
        self.src = os.path.join(self.dir, "price.py")
        self.text = "def total(qty):\n    if qty >= 10:\n        return qty * 9\n    return qty * 10\n"
        self.write("price.py", self.text)
        self.spec = os.path.join(self.dir, "mutants.json")
        self.out = os.path.join(self.dir, "out.sarif")

    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w") as fh:
            fh.write(text)

    def mutate(self, entries, *args, cmd=("grep", "-q", "qty >= 10", "price.py"), cwd=None):
        with open(self.spec, "w") as fh:
            json.dump(entries, fh)
        argv = [sys.executable, MUTATE, "--batch", self.spec, *args] + (["--", *cmd] if cmd else [])
        return subprocess.run(argv, text=True, capture_output=True, timeout=60, cwd=cwd or self.dir)

    def report(self):
        with open(self.out) as fh:
            return json.load(fh)

    def results(self):
        return self.report()["runs"][0]["results"]

    def survivor(self):
        return {"file": "price.py", "old": "qty * 10", "new": "qty * 11", "id": "tail"}

    def killed(self):
        return {"file": "price.py", "old": "qty >= 10", "new": "qty > 10", "id": "edge"}


class Report(Base):
    def test_a_survivor_is_a_result_with_file_line_and_mutant(self):
        r = self.mutate([self.survivor()], "--report", self.out)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        (res,) = self.results()
        loc = res["locations"][0]["physicalLocation"]
        self.assertEqual(loc["artifactLocation"]["uri"], "price.py")
        self.assertEqual(loc["region"]["startLine"], 4)
        self.assertIn("qty * 10", res["message"]["text"])
        self.assertIn("qty * 11", res["message"]["text"])
        self.assertEqual(res["properties"]["mutant"], {"old": "qty * 10", "new": "qty * 11"})
        self.assertEqual(res["level"], "warning")
        self.assertEqual(res["ruleId"], "bugbait/survived")

    def test_a_caught_mutant_is_not_a_result(self):
        r = self.mutate([self.killed(), self.survivor()], "--report", self.out, cmd=("sh", "-c", "grep -q 'qty >= 10' price.py"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual([x["properties"]["mutant"]["old"] for x in self.results()], ["qty * 10"])
        self.assertNotIn("qty > 10", json.dumps(self.results()))

    def test_all_caught_gives_an_empty_valid_report_and_exit_0(self):
        r = self.mutate([self.killed()], "--report", self.out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.results(), [])
        self.assertEqual(problems(self.report(), SCHEMA), [])

    def test_the_report_has_every_field_the_sarif_schema_requires(self):
        self.mutate([self.survivor(), self.killed()], "--report", self.out, cmd=("sh", "-c", "grep -q 'qty >= 10' price.py"))
        doc = self.report()
        self.assertEqual(problems(doc, SCHEMA), [])
        self.assertEqual(doc["version"], "2.1.0")
        self.assertEqual(doc["runs"][0]["tool"]["driver"]["name"], "bugbait")
        # every ruleId a result uses is declared by the driver
        rules = {x["id"] for x in doc["runs"][0]["tool"]["driver"]["rules"]}
        self.assertTrue({x["ruleId"] for x in self.results()} <= rules)

    def test_the_validator_notices_a_missing_required_field(self):
        doc = {"version": "2.1.0", "runs": [{"tool": {"driver": {}}, "results": [{"level": "warning"}]}]}
        got = problems(doc, SCHEMA)
        self.assertTrue(any("missing name" in x for x in got) and any("missing message" in x for x in got), got)

    def test_the_line_is_the_first_occurrence_or_the_entry_line(self):
        self.write("price.py", "x = 1\ny = 1\nx = 1\n")
        e1 = {"file": "price.py", "old": "y = 1", "new": "y = 2"}
        e2 = {"file": "price.py", "old": "x = 1", "new": "x = 3", "line": 3}
        r = self.mutate([e1, e2], "--report", self.out, cmd=("true",))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual([x["locations"][0]["physicalLocation"]["region"]["startLine"] for x in self.results()], [2, 3])

    def test_a_file_outside_the_working_directory_is_a_file_uri(self):
        sub = os.path.join(self.dir, "sub")
        os.mkdir(sub)
        with open(self.spec, "w") as fh:
            json.dump([self.survivor() | {"file": self.src}], fh)
        r = subprocess.run([sys.executable, MUTATE, "--batch", self.spec, "--report", self.out, "--", "true"], text=True, capture_output=True, cwd=sub)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.results()[0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"], "file://" + self.src)

    def test_the_same_mutant_has_the_same_fingerprint_and_two_mutants_differ(self):
        self.mutate([self.survivor(), self.survivor() | {"new": "qty * 12"}], "--report", self.out, cmd=("true",))
        first = [x["partialFingerprints"] for x in self.results()]
        self.mutate([self.survivor(), self.survivor() | {"new": "qty * 12"}], "--report", self.out, cmd=("true",))
        self.assertEqual(first, [x["partialFingerprints"] for x in self.results()])
        self.assertEqual(len({json.dumps(f) for f in first}), 2)

    def test_the_same_text_on_two_lines_gives_two_fingerprints(self):
        twice = [{"file": "price.py", "old": "return qty", "new": "return -qty", "line": n} for n in (3, 4)]
        r = self.mutate(twice, "--report", self.out, cmd=("true",))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(len({json.dumps(x["partialFingerprints"]) for x in self.results()}), 2)

    def test_a_line_added_above_keeps_the_fingerprint(self):
        entry = {"file": "price.py", "old": "return qty", "new": "return -qty", "line": 4}
        self.mutate([entry], "--report", self.out, cmd=("true",))
        before = self.results()[0]["partialFingerprints"]
        self.write("price.py", "# a comment\n" + self.text)
        self.mutate([entry | {"line": 5}], "--report", self.out, cmd=("true",))
        self.assertEqual(self.results()[0]["partialFingerprints"], before)

    def test_naming_the_first_occurrences_line_keeps_the_fingerprint(self):
        entry = {"file": "price.py", "old": "return qty", "new": "return -qty"}
        self.mutate([entry], "--report", self.out, cmd=("true",))
        without = self.results()[0]["partialFingerprints"]
        self.mutate([entry | {"line": 3}], "--report", self.out, cmd=("true",))
        self.assertEqual(self.results()[0]["partialFingerprints"], without)

    def test_the_same_mutant_in_two_files_gives_two_fingerprints(self):
        self.write("other.py", self.text)
        r = self.mutate([self.survivor(), self.survivor() | {"file": "other.py"}], "--report", self.out, cmd=("true",))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(len({json.dumps(x["partialFingerprints"]) for x in self.results()}), 2)

    def test_a_file_named_through_a_symlink_to_the_working_directory_is_relative(self):
        alias = os.path.join(os.path.realpath(tempfile.mkdtemp()), "alias")
        self.addCleanup(shutil.rmtree, os.path.dirname(alias), True)
        os.symlink(self.dir, alias)
        r = self.mutate([self.survivor() | {"file": os.path.join(alias, "price.py")}], "--report", self.out, cmd=("true",))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.results()[0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"], "price.py")

    def test_not_run_and_no_coverage_are_results_too(self):
        # a file that is not there cannot be mutated: NOT-RUN, an error
        e = {"file": "gone.py", "old": "a", "new": "b"}
        r = self.mutate([e], "--report", self.out, cmd=("true",))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        (res,) = self.results()
        self.assertEqual((res["ruleId"], res["level"]), ("bugbait/not-run", "error"))
        self.assertTrue(res["message"]["text"].startswith("Mutant not caught (NOT-RUN): 'a' -> 'b'; "), res["message"]["text"])
        self.assertNotIn("mutate: ", res["message"]["text"])
        self.assertNotIn("mutate: ", r.stdout)

    def test_entries_whose_old_is_not_on_their_line_keep_apart(self):
        both = [{"file": "price.py", "old": "not in the file", "new": "x", "line": n} for n in (2, 3)]
        self.mutate(both, "--report", self.out, cmd=("true",))
        prints = [x["partialFingerprints"] for x in self.results()]
        self.assertEqual(len(prints), 2)
        self.assertNotEqual(prints[0], prints[1])

    def test_a_line_no_test_ran_is_a_no_coverage_result_and_counts_as_survived(self):
        self.write("mod.py", "def f():\n    return 1\n\n\ndef g():\n    return 2\n")
        self.write("test_mod.py", "import unittest\nimport mod\n\n\nclass T(unittest.TestCase):\n    def test_f(self):\n        self.assertEqual(mod.f(), 1)\n")
        self.write("test_other.py", "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.assertTrue(True)\n")
        e = {"file": "mod.py", "old": "return 2", "new": "return 3"}
        r = self.mutate([e], "--report", self.out, cmd=("sh", "-c", "python3 -m unittest test_mod test_other"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("NO-COVERAGE", r.stdout)
        (res,) = self.results()
        self.assertEqual((res["ruleId"], res["level"], res["locations"][0]["physicalLocation"]["region"]["startLine"]), ("bugbait/no-coverage", "warning", 6))
        self.assertEqual(self.report()["runs"][0]["properties"]["survived"], 1)

    def test_without_report_no_file_is_written(self):
        self.mutate([self.survivor()], cmd=("true",))
        self.assertEqual(sorted(os.listdir(self.dir)), ["mutants.json", "price.py"])

    def test_the_summary_counts_are_in_the_run_properties(self):
        self.mutate([self.survivor(), self.killed()], "--report", self.out, cmd=("sh", "-c", "grep -q 'qty >= 10' price.py"))
        self.assertEqual(self.report()["runs"][0]["properties"], {"caught": 1, "survived": 1, "notRun": 0})


class Refusals(Base):
    def test_report_without_batch_is_a_usage_error(self):
        r = subprocess.run([sys.executable, MUTATE, "--report", self.out, "price.py", "a", "b", "--", "true"], text=True, capture_output=True, cwd=self.dir)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--report", r.stderr)
        self.assertFalse(os.path.exists(self.out))

    def test_report_with_check_is_a_usage_error(self):
        with open(self.spec, "w") as fh:
            json.dump([{"file": "price.py", "old": "qty >= 10", "new": "qty > 10"}], fh)
        r = subprocess.run([sys.executable, MUTATE, "--check", self.spec, "--batch", self.spec, "--report", self.out, "--", "true"],
                           text=True, capture_output=True, cwd=self.dir)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--report", r.stderr)
        self.assertFalse(os.path.exists(self.out))

    def test_report_wants_a_value(self):
        r = subprocess.run([sys.executable, MUTATE, "--batch", self.spec, "--report"], text=True, capture_output=True, cwd=self.dir)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--report wants a value", r.stderr)

    def test_an_unwritable_report_path_refuses_before_anything_runs(self):
        marker = os.path.join(self.dir, "ran")
        r = self.mutate([self.survivor()], "--report", os.path.join(self.dir, "nodir", "x.sarif"), cmd=("sh", "-c", f"touch {marker}"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--report", r.stderr)
        self.assertFalse(os.path.exists(marker))

    def test_a_refused_batch_leaves_no_stale_report(self):
        self.write("out.sarif", "{}")
        r = self.mutate([self.survivor()], "--report", self.out, cmd=("false",))     # red baseline
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.out))


class Isolated(Base):
    def git(self, *a):
        subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *a], cwd=self.dir, check=True, capture_output=True)

    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.git("add", "price.py")
        self.git("commit", "-q", "-m", "init")

    def test_isolate_names_the_real_file_not_the_copy(self):
        r = self.mutate([self.survivor()], "--isolate", "--report", self.out, cmd=("true",))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        (res,) = self.results()
        loc = res["locations"][0]["physicalLocation"]
        self.assertEqual((loc["artifactLocation"]["uri"], loc["region"]["startLine"]), ("price.py", 4))

    def test_isolate_with_an_absolute_file_still_names_the_real_file(self):
        r = self.mutate([self.survivor() | {"file": self.src}], "--isolate", "--report", self.out, cmd=("true",))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        loc = self.results()[0]["locations"][0]["physicalLocation"]
        self.assertEqual((loc["artifactLocation"]["uri"], loc["region"]["startLine"]), ("price.py", 4))

    def test_shards_report_the_same_survivors_in_batch_order(self):
        ents = [self.survivor() | {"new": f"qty * {n}"} for n in (11, 12, 13)] + [self.killed()]
        r = self.mutate(ents, "--isolate", "--shards", "2", "--report", self.out, cmd=("sh", "-c", "grep -q 'qty >= 10' price.py"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual([x["properties"]["mutant"]["new"] for x in self.results()], ["qty * 11", "qty * 12", "qty * 13"])
        self.assertEqual(problems(self.report(), SCHEMA), [])


class Results(unittest.TestCase):
    """write_report called directly, for verdicts a batch only reaches under --shards and parts of each result."""
    def setUp(self):
        loader = importlib.machinery.SourceFileLoader("mutate_report_under_test", MUTATE)
        self.mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("mutate_report_under_test", loader))
        loader.exec_module(self.mod)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        with open(os.path.join(self.dir, "a.py"), "w") as fh:
            fh.write("x = 1\ny = 2\n")
        self.out = os.path.join(self.dir, "out.sarif")
        self.mod._cwd0[0], self.mod._report[0] = self.dir, self.out

    def entry(self, **kw):
        return types.SimpleNamespace(**({"file": "a.py", "old": "y = 2", "new": "y = 3", "line": None, "id": None, "label": None} | kw))

    def report(self, items, verdicts):
        self.mod.write_report(items, verdicts)
        with open(self.out) as fh:
            doc = json.load(fh)
        self.assertEqual(problems(doc, SCHEMA), [])
        return doc["runs"][0]

    def test_unresolved_is_a_warning_result_and_counted(self):
        run = self.report([self.entry()], [("UNRESOLVED", "exit 124; the timeout repeated alone")])
        self.assertEqual([(x["ruleId"], x["level"]) for x in run["results"]], [("bugbait/unresolved", "warning")])
        self.assertEqual(run["properties"]["unresolved"], 1)
        self.assertIn("bugbait/unresolved", [r["id"] for r in run["tool"]["driver"]["rules"]])

    def test_no_unresolved_count_without_one(self):
        self.assertNotIn("unresolved", self.report([self.entry()], [("SURVIVED", "")])["properties"])

    def test_the_message_has_the_verdict_mutant_and_detail(self):
        text = self.report([self.entry()], [("NOT-RUN", "OLD not found")])["results"][0]["message"]["text"]
        self.assertEqual(text, "Mutant not caught (NOT-RUN): 'y = 2' -> 'y = 3'; OLD not found")

    def test_long_text_is_clipped_in_the_message_but_whole_in_the_properties(self):
        long = "z" * 300
        res = self.report([self.entry(new=long)], [("SURVIVED", "")])["results"][0]
        self.assertIn(repr("z" * 200 + "..."), res["message"]["text"])
        self.assertNotIn("z" * 201, res["message"]["text"])
        self.assertEqual(res["properties"]["mutant"], {"old": "y = 2", "new": long})

    def test_the_properties_carry_the_verdict_and_label(self):
        props = self.report([self.entry(id="m1", label="sign")], [("SURVIVED", "")])["results"][0]["properties"]
        self.assertEqual((props["verdict"], props["label"]), ("SURVIVED", "m1 sign"))
        self.assertNotIn("label", self.report([self.entry()], [("SURVIVED", "")])["results"][0]["properties"])

    def test_a_write_that_fails_says_so_and_leaves_no_temporary_file(self):
        os.makedirs(os.path.join(self.dir, "taken", "x"))     # the temporary file is written beside it; only the rename fails
        self.mod._report[0] = os.path.join(self.dir, "taken")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.mod.write_report([self.entry()], [("SURVIVED", "")])
        self.assertIn("--report: could not write", err.getvalue())
        self.assertEqual(sorted(os.listdir(self.dir)), ["a.py", "taken"])

    def test_missing_files_named_by_line_keep_apart(self):
        items = [self.entry(file="gone.py", line=n) for n in (2, 3)]
        run = self.report(items, [("NOT-RUN", "no such file")] * 2)
        self.assertEqual(len({json.dumps(x["partialFingerprints"]) for x in run["results"]}), 2)

    def test_an_unknown_line_has_no_region(self):
        loc = self.report([self.entry(old="not in the file")], [("NOT-RUN", "")])["results"][0]["locations"][0]["physicalLocation"]
        self.assertNotIn("region", loc)
        self.assertEqual(loc["artifactLocation"]["uri"], "a.py")


class Workflow(unittest.TestCase):
    def setUp(self):
        with open(WORKFLOW) as fh:
            self.text = fh.read()

    def test_the_docs_say_what_was_not_tested(self):
        with open(os.path.join(ROOT, "docs", "ci-survivors.md")) as fh:
            doc = fh.read()
        status = re.search(r"(?m)^Status:.*$", doc)
        self.assertTrue(status, "docs/ci-survivors.md needs a `Status:` line")
        line = status.group(0).lower()
        self.assertIn("not run live", line)
        self.assertIn("required fields", line)
        self.assertIn("not the published schema", line)

    def test_it_runs_mutate_with_report_and_uploads_it_even_when_survivors_fail_the_step(self):
        self.assertIn("--report", self.text)
        self.assertRegex(self.text, r"security-events:\s*write")
        self.assertRegex(self.text, r"if:\s*always\(\)")
        self.assertIn("upload-sarif", self.text)

    def test_it_uses_only_public_pinned_actions(self):
        uses = re.findall(r"uses:\s*(\S+)", self.text)
        self.assertTrue(uses)
        for u in uses:
            self.assertRegex(u, r"^(actions|github)/[\w./-]+@v?\d", u)

    def test_it_names_no_internal_hosts(self):
        self.assertNotRegex(self.text, r"(?i)\b(?:10\.\d+\.\d+\.\d+|192\.168\.|\.lan\b|\.local\b)")


if __name__ == "__main__":
    unittest.main()
