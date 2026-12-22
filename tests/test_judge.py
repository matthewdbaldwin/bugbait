"""mutate --check FILE.json --judge: an optional model rung after the cheap rules, advisory only; and judge-score, which
measures that rung against a labelled set. A stub HTTP server stands in for the model: no test here calls a real one."""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import git_scrub  # noqa: E402
git_scrub.scrub()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MUTATE = os.path.join(ROOT, "bin", "mutate")
SCORE = os.path.join(ROOT, "bin", "judge-score")
sys.path.insert(0, ROOT)
from bugbait import judge  # noqa: E402

SRC = "def total(price, qty):\n    return price * qty\n\n\ndef label(n):\n    return 'big' if n > 10 else 'small'\n"
EQUIV = {"old": "price * qty", "new": "qty * price"}
OBS = {"old": "n > 10", "new": "n > 11"}


class Stub:
    """An HTTP server on 127.0.0.1 that answers /api/chat (Ollama) and /v1/chat/completions (OpenAI-style).
    `answer(prompt)` returns the model's text; `mode` makes it misbehave."""

    def __init__(self, test, answer=None, mode="ok", script=()):
        self.requests, self.mode, self.script = [], mode, list(script)
        self.answer = answer or (lambda prompt: json.dumps({"verdict": "observable", "reason": "a test could tell"}))
        stub = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append((self.path, body))
                mode = stub.script.pop(0) if stub.script else stub.mode
                if mode == "hang":
                    time.sleep(1.0)
                    return
                if mode == "302":
                    self.send_response(302); self.send_header("Location", "http://127.0.0.1:9/elsewhere"); self.end_headers(); return
                if mode == "500":
                    self.send_response(500); self.end_headers(); return
                prompt = "\n".join(m["content"] for m in body["messages"])
                text = stub.answer(prompt)
                if mode == "badjson":
                    out = b"<html>not json"
                elif self.path.endswith("/api/chat"):
                    out = json.dumps({"message": {"role": "assistant", "content": text}, "done": True}).encode()
                else:
                    out = json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(out)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.close)

    def close(self):
        self.server.shutdown(); self.server.server_close()

    def url(self, path="/api/chat"):
        return f"http://127.0.0.1:{self.port}{path}"


def says_equivalent_for_swap(prompt):
    if "qty * price" in prompt:
        return json.dumps({"verdict": "equivalent", "reason": "multiplication commutes"})
    return json.dumps({"verdict": "observable", "reason": "the comparison changes"})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        with open(os.path.join(self.dir, "price.py"), "w") as fh:
            fh.write(SRC)

    def batch(self, *entries):
        p = os.path.join(self.dir, "m.json")
        with open(p, "w") as fh:
            json.dump([dict(file="price.py", **e) for e in entries], fh)
        return p

    def run_tool(self, tool, *args, env=None):
        e = {k: v for k, v in os.environ.items() if not k.startswith("BUGBAIT_JUDGE")}
        e.update(env or {})
        return subprocess.run([sys.executable, tool, *args], capture_output=True, text=True, cwd=self.dir, env=e,
                              timeout=60, stdin=subprocess.DEVNULL)

    def check(self, *args, env=None, entries=(EQUIV, OBS)):
        return self.run_tool(MUTATE, "--check", self.batch(*entries), *args, env=env)


def env_for(stub, path="/api/chat", model="stub-model"):
    return {"BUGBAIT_JUDGE_URL": stub.url(path), "BUGBAIT_JUDGE_MODEL": model}


class JudgeLines(Base):
    def test_ollama_endpoint_prints_one_advisory_line_per_entry(self):
        stub = Stub(self, says_equivalent_for_swap)
        r = self.check("--judge", env=env_for(stub))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("LIKELY-EQUIVALENT (stub-model): multiplication commutes", r.stdout)
        self.assertIn("LIKELY-OBSERVABLE", r.stdout)
        self.assertEqual(len(stub.requests), 2)
        self.assertTrue(all(p == "/api/chat" for p, _ in stub.requests))
        self.assertEqual(stub.requests[0][1]["model"], "stub-model")

    def test_openai_style_endpoint_is_detected_by_its_path(self):
        stub = Stub(self, says_equivalent_for_swap)
        r = self.check("--judge", env=env_for(stub, "/v1/chat/completions"))
        self.assertIn("LIKELY-EQUIVALENT (stub-model)", r.stdout)
        self.assertTrue(all(p == "/v1/chat/completions" for p, _ in stub.requests))

    def test_the_model_sees_the_change_and_some_context_only(self):
        stub = Stub(self, says_equivalent_for_swap)
        with open(os.path.join(self.dir, "price.py"), "a") as fh:
            fh.write("\n" * 20 + "def far_away():\n    return 'FARAWAY'\n")
        self.check("--judge", env=env_for(stub), entries=(EQUIV,))
        prompt = "\n".join(m["content"] for m in stub.requests[0][1]["messages"])
        self.assertIn("price * qty", prompt)
        self.assertIn("qty * price", prompt)
        self.assertIn("def total", prompt)
        self.assertNotIn("FARAWAY", prompt)

    def test_a_reply_wrapped_in_a_code_fence_or_thinking_is_read(self):
        text = "<think>hmm</think>\n```json\n" + json.dumps({"verdict": "equivalent", "reason": "same"}) + "\n```"
        stub = Stub(self, lambda p: text)
        r = self.check("--judge", env=env_for(stub), entries=(EQUIV,))
        self.assertIn("LIKELY-EQUIVALENT (stub-model): same", r.stdout)

    def test_the_judge_is_not_asked_about_a_bad_entry(self):
        stub = Stub(self, says_equivalent_for_swap)
        r = self.check("--judge", env=env_for(stub), entries=({"old": "price * qty", "new": "price * qty  "}, {"old": "nowhere", "new": "x"}))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(stub.requests, [])
        self.assertNotIn("LIKELY", r.stdout)
        self.assertNotIn("JUDGE-UNAVAILABLE", r.stdout)

    def test_no_network_without_the_flag(self):
        stub = Stub(self, says_equivalent_for_swap)
        r = self.check(env=env_for(stub))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(stub.requests, [])
        self.assertNotIn("LIKELY", r.stdout)


CTX_SRC = "".join(f"x{i:02d} = {i}\n" for i in range(1, 21))


class ContextSize(Base):
    def test_three_lines_each_side_and_no_more(self):
        stub = Stub(self, says_equivalent_for_swap)
        with open(os.path.join(self.dir, "ctx.py"), "w") as fh:
            fh.write(CTX_SRC)
        p = os.path.join(self.dir, "c.json")
        with open(p, "w") as fh:
            json.dump([{"file": "ctx.py", "old": "x10 = 10", "new": "x10 = 11"}], fh)
        r = self.run_tool(MUTATE, "--check", p, "--judge", env=env_for(stub))
        self.assertEqual(r.returncode, 0, r.stderr)
        prompt = "\n".join(m["content"] for m in stub.requests[0][1]["messages"])
        for near in ("x07", "x08", "x09", "x11", "x12", "x13"):
            self.assertIn(near, prompt)
        for far in ("x06", "x05", "x14", "x15"):
            self.assertNotIn(far, prompt)


class PathSent(Base):
    def prompt_for(self, file_path, cwd_files=()):
        stub = Stub(self, says_equivalent_for_swap)
        p = os.path.join(self.dir, "abs.json")
        with open(p, "w") as fh:
            json.dump([dict(file=file_path, **EQUIV)], fh)
        r = self.run_tool(MUTATE, "--check", p, "--judge", env=env_for(stub))
        self.assertEqual(r.returncode, 0, r.stderr)
        return "\n".join(m["content"] for m in stub.requests[0][1]["messages"])

    def test_an_absolute_path_outside_any_project_is_sent_as_its_basename(self):
        prompt = self.prompt_for(os.path.join(self.dir, "price.py"))
        self.assertIn("File: price.py\n", prompt)
        self.assertNotIn(self.dir, prompt)

    def test_an_absolute_path_inside_a_project_is_sent_relative_to_its_root(self):
        os.makedirs(os.path.join(self.dir, ".git"))
        os.makedirs(os.path.join(self.dir, "sub"))
        os.replace(os.path.join(self.dir, "price.py"), os.path.join(self.dir, "sub", "price.py"))
        prompt = self.prompt_for(os.path.join(self.dir, "sub", "price.py"))
        self.assertIn("File: sub/price.py\n", prompt)
        self.assertNotIn(self.dir, prompt)

    def test_a_package_json_marks_the_project_root_too(self):
        os.makedirs(os.path.join(self.dir, "sub"))
        with open(os.path.join(self.dir, "package.json"), "w") as fh:
            fh.write("{}")
        os.replace(os.path.join(self.dir, "price.py"), os.path.join(self.dir, "sub", "price.py"))
        prompt = self.prompt_for(os.path.join(self.dir, "sub", "price.py"))
        self.assertIn("File: sub/price.py\n", prompt)

    def test_a_relative_path_is_sent_as_given(self):
        self.assertIn("File: price.py\n", self.prompt_for("price.py"))


class EndpointNotAnswering(Base):
    ENTRIES = (EQUIV, OBS, {"old": "'big'", "new": "'large'"}, {"old": "'small'", "new": "'tiny'"},
               {"old": "def label(n)", "new": "def label2(n)"})

    def test_after_two_timeouts_in_a_row_the_rest_are_skipped_without_a_call(self):
        stub = Stub(self, mode="hang")
        r = self.check("--judge", env=dict(env_for(stub), BUGBAIT_JUDGE_TIMEOUT="0.3"), entries=self.ENTRIES)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(stub.requests), 2)
        self.assertEqual(r.stdout.count("JUDGE-UNAVAILABLE (skipped: endpoint not answering)"), 3)
        self.assertEqual(r.stdout.count("JUDGE-UNAVAILABLE ("), 5)
        self.assertEqual(r.stdout.count(" OK "), 5)

    def test_an_answer_resets_the_count(self):
        stub = Stub(self, says_equivalent_for_swap, script=["hang", "ok", "hang", "hang"])
        r = self.check("--judge", env=dict(env_for(stub), BUGBAIT_JUDGE_TIMEOUT="0.3"), entries=self.ENTRIES)
        self.assertEqual(len(stub.requests), 4)
        self.assertEqual(r.stdout.count("skipped: endpoint not answering"), 1)
        self.assertEqual(r.stdout.count("LIKELY-"), 1)

    def test_an_http_error_is_an_answer_and_never_starts_the_bail_out(self):
        stub = Stub(self, mode="500")
        r = self.check("--judge", env=env_for(stub), entries=self.ENTRIES)
        self.assertEqual(len(stub.requests), 5)
        self.assertNotIn("skipped", r.stdout)

    def test_an_http_error_between_two_timeouts_resets_the_count(self):
        stub = Stub(self, script=["hang", "500", "hang", "hang"])
        r = self.check("--judge", env=dict(env_for(stub), BUGBAIT_JUDGE_TIMEOUT="0.3"), entries=self.ENTRIES[:4])
        self.assertEqual(len(stub.requests), 4)
        self.assertNotIn("skipped", r.stdout)
        self.assertIn("JUDGE-UNAVAILABLE (HTTP 500)", r.stdout)

    def test_the_exit_code_is_the_same_as_without_the_judge(self):
        stub = Stub(self, mode="hang")
        plain = self.check(entries=self.ENTRIES)
        judged = self.check("--judge", env=dict(env_for(stub), BUGBAIT_JUDGE_TIMEOUT="0.3"), entries=self.ENTRIES)
        self.assertEqual(judged.returncode, plain.returncode)


class Guards(Base):
    def test_file_and_ftp_urls_are_refused(self):
        for url in ("file:///etc/passwd/api/chat", "ftp://127.0.0.1/api/chat", "http:///api/chat"):
            with self.subTest(url=url):
                r = self.check("--judge", env={"BUGBAIT_JUDGE_URL": url, "BUGBAIT_JUDGE_MODEL": "m"})
                self.assertEqual(r.returncode, 2)
                self.assertIn("http:// or https://", r.stderr)
                self.assertEqual(r.stdout, "")

    def test_a_redirect_is_not_followed(self):
        stub = Stub(self, mode="302")
        r = self.check("--judge", env=env_for(stub), entries=(EQUIV,))
        self.assertEqual(r.returncode, 0)
        self.assertIn("JUDGE-UNAVAILABLE (HTTP 302)", r.stdout)
        self.assertEqual(len(stub.requests), 1)

    def test_timeout_from_the_environment(self):
        t = judge.timeout_from
        self.assertEqual(t({}), 120.0)
        self.assertEqual(t({"BUGBAIT_JUDGE_TIMEOUT": "5"}), 5.0)
        self.assertEqual(t({"BUGBAIT_JUDGE_TIMEOUT": "0.25"}), 0.25)
        for bad in ("abc", "", "0", "-3", "nan"):
            with self.subTest(bad=bad):
                self.assertEqual(t({"BUGBAIT_JUDGE_TIMEOUT": bad}), 120.0)

    def test_config_accepts_the_two_paths_and_a_trailing_slash(self):
        for path in ("/api/chat", "/v1/chat/completions", "/api/chat/"):
            self.assertEqual(judge.config({"BUGBAIT_JUDGE_URL": f"http://h:1{path}", "BUGBAIT_JUDGE_MODEL": "m"})[1], "m")


    def test_config_needs_both_the_url_and_the_model(self):
        for env in ({"BUGBAIT_JUDGE_URL": "http://h:1/api/chat"}, {"BUGBAIT_JUDGE_MODEL": "m"}):
            with self.subTest(env=env), self.assertRaises(judge.ConfigError):
                judge.config(env)

    def test_an_http_url_with_no_host_is_refused(self):
        with self.assertRaises(judge.ConfigError):
            judge.config({"BUGBAIT_JUDGE_URL": "http:///api/chat", "BUGBAIT_JUDGE_MODEL": "m"})


class WithoutThePackage(Base):
    def test_a_missing_bugbait_package_is_a_usage_error_not_a_traceback(self):
        bindir = os.path.join(self.dir, "x", "bin")
        os.makedirs(bindir)
        copy = os.path.join(bindir, "mutate")
        with open(MUTATE, encoding="utf-8") as fh, open(copy, "w", encoding="utf-8") as out:
            out.write(fh.read())
        r = self.run_tool(copy, "--check", self.batch(EQUIV), "--judge",
                          env={"BUGBAIT_JUDGE_URL": "http://127.0.0.1:9/api/chat", "BUGBAIT_JUDGE_MODEL": "m"})
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("--judge needs the bugbait package", r.stderr)


class Unavailable(Base):
    def test_connection_refused(self):
        stub = Stub(self)
        env = env_for(stub)
        stub.close()
        r = self.check("--judge", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.count("JUDGE-UNAVAILABLE ("), 2)
        self.assertIn("1/2 OK", r.stdout)

    def test_http_500(self):
        r = self.check("--judge", env=env_for(Stub(self, mode="500")))
        self.assertEqual(r.returncode, 0)
        self.assertIn("JUDGE-UNAVAILABLE (HTTP 500", r.stdout)

    def test_a_body_that_is_not_json(self):
        r = self.check("--judge", env=env_for(Stub(self, mode="badjson")))
        self.assertEqual(r.returncode, 0)
        self.assertIn("JUDGE-UNAVAILABLE (", r.stdout)

    def test_a_reply_that_is_not_a_verdict_is_never_guessed(self):
        for text in ("I think so", json.dumps({"verdict": "maybe", "reason": "?"}), json.dumps({"reason": "no verdict"}), "{}", ""):
            with self.subTest(text=text):
                r = self.check("--judge", env=env_for(Stub(self, lambda p, t=text: t)), entries=(EQUIV,))
                self.assertEqual(r.returncode, 0)
                self.assertIn("JUDGE-UNAVAILABLE (unparseable)", r.stdout)
                self.assertNotIn("LIKELY", r.stdout)


class AdvisoryOnly(Base):
    def lines_without_judge(self, out):
        return [ln for ln in out.splitlines() if not ln.lstrip().startswith(("LIKELY-", "JUDGE-"))]

    def test_exit_code_and_verdict_lines_are_unchanged_when_the_judge_says_equivalent(self):
        stub = Stub(self, lambda p: json.dumps({"verdict": "equivalent", "reason": "x"}))
        plain = self.check()
        judged = self.check("--judge", env=env_for(stub))
        self.assertIn("LIKELY-EQUIVALENT", judged.stdout)
        self.assertEqual(judged.returncode, plain.returncode)
        self.assertEqual("\n".join(self.lines_without_judge(judged.stdout)), plain.stdout.rstrip("\n"))

    def test_a_bad_batch_keeps_its_exit_code_with_the_judge(self):
        stub = Stub(self, lambda p: json.dumps({"verdict": "equivalent", "reason": "x"}))
        entries = (EQUIV, {"old": "absent text", "new": "y"})
        plain = self.check(entries=entries)
        judged = self.check("--judge", env=env_for(stub), entries=entries)
        self.assertEqual((plain.returncode, judged.returncode), (2, 2))
        self.assertEqual("\n".join(self.lines_without_judge(judged.stdout)), plain.stdout.rstrip("\n"))


class Usage(Base):
    def test_judge_with_nothing_configured_is_a_usage_error(self):
        r = self.check("--judge")
        self.assertEqual(r.returncode, 2)
        self.assertIn("BUGBAIT_JUDGE_URL", r.stderr)
        self.assertIn("BUGBAIT_JUDGE_MODEL", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_model_unset_alone_is_a_usage_error(self):
        r = self.check("--judge", env={"BUGBAIT_JUDGE_URL": "http://127.0.0.1:9/api/chat"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("BUGBAIT_JUDGE_MODEL", r.stderr)

    def test_an_endpoint_path_it_cannot_speak_is_a_usage_error(self):
        r = self.check("--judge", env={"BUGBAIT_JUDGE_URL": "http://127.0.0.1:9/other", "BUGBAIT_JUDGE_MODEL": "m"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("/api/chat", r.stderr)

    def test_judge_with_batch_is_a_usage_error(self):
        stub = Stub(self)
        r = self.run_tool(MUTATE, "--batch", self.batch(EQUIV), "--judge", "--", "true", env=env_for(stub))
        self.assertEqual(r.returncode, 2)
        self.assertIn("--judge", r.stderr)
        self.assertEqual(stub.requests, [])

    def test_judge_with_a_single_mutation_is_a_usage_error(self):
        r = self.run_tool(MUTATE, "--judge", "price.py", "price * qty", "qty * price", "--", "true",
                          env={"BUGBAIT_JUDGE_URL": "http://127.0.0.1:9/api/chat", "BUGBAIT_JUDGE_MODEL": "m"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("--judge", r.stderr)
        with open(os.path.join(self.dir, "price.py")) as fh:
            self.assertEqual(fh.read(), SRC)


class ContextAround(unittest.TestCase):
    def test_a_few_lines_either_side(self):
        data = "".join(f"line{i}\n" for i in range(1, 21))
        ctx = judge.context_around(data, data.index("line10"), lines=2)
        self.assertEqual(ctx, "line8\nline9\nline10\nline11\nline12\n")

    def test_the_start_and_end_of_a_file(self):
        self.assertEqual(judge.context_around("a\nb\nc\n", 0, lines=1), "a\nb\n")
        self.assertEqual(judge.context_around("a\nb\nc\n", 5, lines=1), "b\nc\n")


class ScoreArithmetic(unittest.TestCase):
    ROWS = [  # (label, predicted)
        ("equivalent", "equivalent"), ("equivalent", "equivalent"), ("equivalent", "equivalent"), ("equivalent", "observable"),
        ("killed", "equivalent"), ("accepted", "equivalent"), ("killed", "observable"), ("accepted", "observable"),
    ]

    def rows(self, table):
        return [{"file": "f.py", "old": f"o{i}", "new": f"n{i}", "context": "", "label": lab} for i, (lab, _) in enumerate(table)]

    def test_precision_and_recall_on_a_fixed_table(self):
        table = self.ROWS
        calls = iter(table)
        res = judge.score(self.rows(table), lambda row: next(calls)[1])
        self.assertEqual((res["tp"], res["fp"], res["fn"], res["tn"]), (3, 2, 1, 2))
        self.assertEqual(res["scored"], 8)
        self.assertEqual(res["unscored"], [])
        self.assertAlmostEqual(res["precision"], 3 / 5)
        self.assertAlmostEqual(res["recall"], 3 / 4)
        self.assertEqual(res["labels"], {"equivalent": 4, "killed": 2, "accepted": 2})

    def test_false_positives_are_counted_up_under_each_label(self):
        rows = self.rows([("killed", ""), ("killed", ""), ("accepted", ""), ("accepted", ""), ("accepted", "")])
        res = judge.score(rows, lambda row: "equivalent")
        self.assertEqual(res["fp_by_label"], {"killed": 2, "accepted": 3})

    def test_no_positive_predictions_is_na_precision(self):
        rows = self.rows([("equivalent", ""), ("killed", "")])
        res = judge.score(rows, lambda row: "observable")
        self.assertIsNone(res["precision"])
        self.assertEqual(res["recall"], 0.0)

    def test_no_equivalent_rows_is_na_recall(self):
        rows = self.rows([("killed", ""), ("accepted", "")])
        res = judge.score(rows, lambda row: "equivalent")
        self.assertIsNone(res["recall"])
        self.assertEqual(res["precision"], 0.0)

    def test_a_failed_call_is_unscored_and_left_out_of_the_ratios(self):
        rows = self.rows([("equivalent", ""), ("equivalent", ""), ("killed", "")])

        def fake(row):
            if row["old"] == "o1":
                raise judge.JudgeError("HTTP 500")
            return "equivalent"
        res = judge.score(rows, fake)
        self.assertEqual(res["scored"], 2)
        self.assertEqual([(i, why) for i, why in res["unscored"]], [(2, "HTTP 500")])
        self.assertAlmostEqual(res["precision"], 1 / 2)
        self.assertAlmostEqual(res["recall"], 1.0)

    def test_format_rate(self):
        self.assertEqual(judge.fmt_rate(None), "n/a")
        self.assertEqual(judge.fmt_rate(0.6), "60.0%")


class ScorerScript(Base):
    def labelled(self, rows, extra=""):
        p = os.path.join(self.dir, "set.jsonl")
        with open(p, "w") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
            fh.write(extra)
        return p

    def row(self, label, old="price * qty", new="qty * price", **kw):
        return dict(file="price.py", old=old, new=new, label=label, context="def total(price, qty):\n", **kw)

    def test_prints_precision_recall_counts_model_and_date(self):
        stub = Stub(self, says_equivalent_for_swap)
        p = self.labelled([self.row("equivalent"), self.row("equivalent", new="qty * price"), self.row("killed", old="n > 10", new="n > 11"),
                           self.row("accepted", new="qty * price")])
        r = self.run_tool(SCORE, p, env=env_for(stub))
        self.assertEqual(r.returncode, 0, r.stderr)
        # predictions: swap rows -> equivalent (3 of them: two equivalent, one accepted), the n > 11 row -> observable
        self.assertIn("precision: 66.7% (2/3)", r.stdout)
        self.assertIn("recall: 100.0% (2/2)", r.stdout)
        self.assertIn("model: stub-model", r.stdout)
        self.assertIn("rows: 4 (scored 4, unscored 0)", r.stdout)
        self.assertRegex(r.stdout, r"date: \d{4}-\d{2}-\d{2}")

    def test_an_unreachable_model_leaves_every_row_unscored_and_numbers_na(self):
        stub = Stub(self)
        env = env_for(stub)
        stub.close()
        r = self.run_tool(SCORE, self.labelled([self.row("equivalent")]), env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("precision: n/a", r.stdout)
        self.assertIn("recall: n/a", r.stdout)
        self.assertIn("unscored 1", r.stdout)
        self.assertIn("row 1:", r.stdout)

    def test_a_malformed_line_exits_2_and_names_it(self):
        stub = Stub(self)
        p = self.labelled([self.row("equivalent")], extra="{not json\n")
        r = self.run_tool(SCORE, p, env=env_for(stub))
        self.assertEqual(r.returncode, 2)
        self.assertIn("line 2", r.stderr)
        self.assertEqual(stub.requests, [])

    def test_a_bad_label_or_missing_field_exits_2_and_names_the_line(self):
        stub = Stub(self)
        for bad in (dict(self.row("equivalent"), label="maybe"), {k: v for k, v in self.row("killed").items() if k != "old"}):
            with self.subTest(bad=bad):
                r = self.run_tool(SCORE, self.labelled([self.row("equivalent"), bad]), env=env_for(stub))
                self.assertEqual(r.returncode, 2)
                self.assertIn("line 2", r.stderr)

    def test_unset_env_exits_2(self):
        r = self.run_tool(SCORE, self.labelled([self.row("equivalent")]))
        self.assertEqual(r.returncode, 2)
        self.assertIn("BUGBAIT_JUDGE_URL", r.stderr)


if __name__ == "__main__":
    unittest.main()
