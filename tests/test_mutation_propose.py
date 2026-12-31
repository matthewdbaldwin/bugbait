"""Tests for bin/mutation-propose: a model drafts a mutation list for a diff, the tool checks it with `mutate --check`
and writes only the entries whose OLD text is in their file exactly once.

The model is never a real one. Two stand-ins play it: a fake command (the `--ask-cmd` route: prompt on stdin, reply on
stdout) and a tiny OpenAI-style server on 127.0.0.1 (the `--url` route).
"""
import http.server
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "bin", "mutation-propose")

SRC = "def f(x):\n    if x > 1:\n        return True\n    return False\n"
DIFF = ("--- a/src/m.py\n+++ b/src/m.py\n@@ -1,2 +1,4 @@\n def f(x):\n+    if x > 1:\n+        return True\n"
        "+    return False\n")

# The fake model command: records its arguments and the prompt it was handed on stdin, then plays the canned reply.
FAKE_ASK = """#!/bin/sh
printf '%s\\n' "$*" > "$FAKE_DIR/args"
cat > "$FAKE_DIR/prompt"
[ -f "$FAKE_DIR/exit" ] && { echo "model down" >&2; exit "$(cat "$FAKE_DIR/exit")"; }
cat "$FAKE_DIR/reply"
"""

# A mutate stand-in: the first call is the real mutate, every later call answers BAD. Each call notes whether the
# output file existed yet.
FAKE_MUTATE = """#!/bin/sh
n=$(cat "$FAKE_DIR/mcalls" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$FAKE_DIR/mcalls"
[ -e "$OUT_PATH" ] && echo "$n" >> "$FAKE_DIR/out-existed"
echo "$*" >> "$FAKE_DIR/margs"
if [ "$n" -ge 2 ]; then echo "1/1 BAD src/m.py: 'x' (occurs 0 times)"; echo "0 ok, 1 bad"; exit 2; fi
exec "$REAL_MUTATE" "$@"
"""

KEY = "sk-test-0123456789"


class FakeServer:
    """An OpenAI-style server on 127.0.0.1. `status`, `body`, `delay` and `redirect` say how it answers."""

    def __init__(self):
        self.status, self.body, self.delay, self.redirect, self.short = 200, None, 0, None, False
        self.requests = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                try:
                    self.answer_post()
                except (BrokenPipeError, ConnectionResetError):   # the client gave up (a timeout test)
                    pass

            def answer_post(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.requests.append({"path": self.path, "headers": dict(self.headers), "raw": raw})
                if outer.delay:
                    time.sleep(outer.delay)
                if outer.redirect:
                    self.send_response(302)
                    self.send_header("Location", outer.redirect)
                    self.end_headers()
                    return
                data = outer.body if isinstance(outer.body, bytes) else json.dumps(outer.body).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "100" if outer.short else str(len(data)))
                self.end_headers()
                self.wfile.write(b"abc" if outer.short else data)

            def do_GET(self):                      # what a followed 302 turns a POST into
                outer.requests.append({"path": self.path, "headers": dict(self.headers), "raw": b""})
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d/v1" % self.port

    def answer(self, text):
        self.body = {"choices": [{"message": {"role": "assistant", "content": text}}]}

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Base(unittest.TestCase):
    GOOD = {"file": "src/m.py", "old": "x > 1", "new": "x >= 1", "label": "boundary"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = os.path.join(self.tmp.name, "fake")
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.d)
        os.makedirs(os.path.join(self.repo, "src"))
        with open(os.path.join(self.repo, "src", "m.py"), "w") as fh:
            fh.write(SRC)
        self.diff = os.path.join(self.tmp.name, "pr.diff")
        with open(self.diff, "w") as fh:
            fh.write(DIFF)
        self.out = os.path.join(self.tmp.name, "batch.json")
        self.ask = self.script("fake-model", FAKE_ASK)

    def script(self, name, body):
        path = os.path.join(self.d, name)
        with open(path, "w") as fh:
            fh.write(body)
        os.chmod(path, 0o755)
        return path

    def server(self):
        s = FakeServer()
        self.addCleanup(s.close)
        return s

    def reply(self, entries):
        text = entries if isinstance(entries, str) else json.dumps(entries)
        with open(os.path.join(self.d, "reply"), "w") as fh:
            fh.write(text)

    def env(self, extra=None):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("BUGBAIT_", "MUTATION_PROPOSE_"))}
        e["FAKE_DIR"] = self.d
        e.update(extra or {})
        return e

    def run_it(self, *extra, env=None, input=None, ask=True, out=True):
        """By default the fake command is the model; ask=False leaves the model unset."""
        e = self.env(env)
        if ask and "BUGBAIT_ASK_CMD" not in e:
            e["BUGBAIT_ASK_CMD"] = self.ask
        args = ["--repo", self.repo, "--diff", self.diff]
        if out:
            args += ["--out", self.out]
        return subprocess.run([sys.executable, BIN, *args, *extra], capture_output=True, text=True, env=e,
                              input=input, timeout=60)

    def batch(self):
        with open(self.out) as fh:
            return json.load(fh)

    def read(self, name):
        with open(os.path.join(self.d, name)) as fh:
            return fh.read()

    def summary(self, r):
        return json.loads(r.stdout.strip().splitlines()[-1])


class Checks(Base):
    def test_a_valid_list_is_written_in_the_batch_format_and_passes_check(self):
        self.reply([self.GOOD, {"file": "src/m.py", "old": "return True", "new": "return False"}])
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([e["old"] for e in self.batch()], ["x > 1", "return True"])
        chk = subprocess.run([os.path.join(ROOT, "bin", "mutate"), "--check", self.out], cwd=self.repo,
                             capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stdout)
        s = self.summary(r)
        self.assertEqual((s["asked"], s["valid"], s["rejected"]), (2, 2, []))

    def test_an_entry_whose_old_text_is_missing_is_rejected_and_reported_not_passed_on(self):
        self.reply([self.GOOD, {"file": "src/m.py", "old": "x > 99", "new": "x > 98"}])
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([e["old"] for e in self.batch()], ["x > 1"])
        s = self.summary(r)
        self.assertEqual(s["valid"], 1)
        self.assertEqual(len(s["rejected"]), 1)
        self.assertEqual(s["rejected"][0]["index"], 2)
        self.assertIn("occurs 0 times", s["rejected"][0]["reason"])
        self.assertIn("REJECTED", r.stderr)

    def test_an_old_text_found_twice_is_rejected(self):
        self.reply([{"file": "src/m.py", "old": "return", "new": "pass"}])
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        self.assertFalse(os.path.exists(self.out))
        self.assertIn("occurs 2 times", r.stdout)

    def test_a_list_with_no_valid_entry_writes_nothing_and_leaves_an_old_file_alone(self):
        with open(self.out, "w") as fh:
            fh.write("OLD BATCH")
        self.reply([{"file": "src/m.py", "old": "nowhere", "new": "x"}])
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        with open(self.out) as fh:
            self.assertEqual(fh.read(), "OLD BATCH")

    def test_bad_shapes_are_rejected_before_mutate_sees_them(self):
        self.reply([self.GOOD,
                    {"file": "../outside.py", "old": "a", "new": "b"},
                    {"file": "/etc/passwd", "old": "root", "new": "x"},
                    {"file": "src/m.py", "old": "x > 1", "new": "x > 1"},
                    {"file": "src/m.py", "old": "", "new": "x"},
                    {"file": "src/m.py", "old": "return False"},
                    "not an object"])
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([e["old"] for e in self.batch()], ["x > 1"])
        self.assertEqual([x["index"] for x in self.summary(r)["rejected"]], [2, 3, 4, 5, 6, 7])

    def test_a_symlink_out_of_the_repo_is_rejected(self):
        outside = os.path.join(self.tmp.name, "secret.txt")
        with open(outside, "w") as fh:
            fh.write("hunter2 = 1\n")
        os.symlink(outside, os.path.join(self.repo, "src", "link.py"))
        self.reply([{"file": "src/link.py", "old": "hunter2", "new": "x"}])
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        self.assertFalse(os.path.exists(self.out))

    def test_a_reply_wrapped_in_a_fence_and_prose_is_read(self):
        self.reply("Here you go:\n```json\n" + json.dumps([self.GOOD]) + "\n```\nHope that helps.")
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.batch()), 1)

    def test_an_object_with_a_mutations_key_is_read(self):
        self.reply({"mutations": [self.GOOD]})
        self.assertEqual(self.run_it().returncode, 0)

    def test_a_bracketed_prose_prefix_does_not_hide_the_real_list(self):
        self.reply("Looking at lines [1] and [2]:\n" + json.dumps([self.GOOD]))
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.batch()), 1)

    def test_an_unreadable_reply_is_a_usage_error_and_writes_nothing(self):
        self.reply("I cannot do that.")
        r = self.run_it()
        self.assertEqual(r.returncode, 2)
        self.assertFalse(os.path.exists(self.out))

    def test_max_caps_the_list(self):
        self.reply([self.GOOD, {"file": "src/m.py", "old": "return True", "new": "return False"}])
        r = self.run_it("--max", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.batch()), 1)

    def test_the_diff_can_come_from_git_base(self):
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        for k, v in (("user.email", "t@e"), ("user.name", "t")):
            subprocess.run(["git", "config", k, v], cwd=self.repo, check=True)
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=self.repo, check=True)
        with open(os.path.join(self.repo, "src", "m.py"), "a") as fh:
            fh.write("MARKER_LINE = 1\n")
        subprocess.run(["git", "commit", "-q", "-am", "change"], cwd=self.repo, check=True)
        self.reply([self.GOOD])
        e = self.env({"BUGBAIT_ASK_CMD": self.ask})
        r = subprocess.run([sys.executable, BIN, "--repo", self.repo, "--base", "HEAD~1", "--out", self.out],
                           capture_output=True, text=True, env=e, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("MARKER_LINE", self.read("prompt"))

    def test_a_diff_with_bytes_that_are_not_utf8_is_read(self):
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        for k, v in (("user.email", "t@e"), ("user.name", "t")):
            subprocess.run(["git", "config", k, v], cwd=self.repo, check=True)
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=self.repo, check=True)
        with open(os.path.join(self.repo, "notes.txt"), "wb") as fh:
            fh.write(b"MARK \xff\xfe\n")
        subprocess.run(["git", "add", "notes.txt"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "change"], cwd=self.repo, check=True)
        self.reply([self.GOOD])
        r = subprocess.run([sys.executable, BIN, "--repo", self.repo, "--base", "HEAD~1", "--out", self.out],
                           capture_output=True, text=True, env=self.env({"BUGBAIT_ASK_CMD": self.ask}), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("MARK", self.read("prompt"))

    def test_mutate_does_not_get_the_key(self):
        self.reply([self.GOOD])
        mut = self.script("mutate-fake", "#!/bin/sh\nenv > \"$FAKE_DIR/mutate-env\"\nexec \"$REAL_MUTATE\" \"$@\"\n")
        r = self.run_it(env={"MUTATION_PROPOSE_MUTATE": mut, "REAL_MUTATE": os.path.join(ROOT, "bin", "mutate"),
                             "BUGBAIT_API_KEY": KEY})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(KEY, self.read("mutate-env"))

    def test_the_staged_file_is_not_group_or_world_writable_while_it_is_checked(self):
        self.reply([self.GOOD])
        mut = self.script("mutate-fake", "#!/bin/sh\nfor a in \"$@\"; do [ -f \"$a\" ] && stat -c %a \"$a\" >> \"$FAKE_DIR/modes\"; done\nexec \"$REAL_MUTATE\" \"$@\"\n")
        e = {"MUTATION_PROPOSE_MUTATE": mut, "REAL_MUTATE": os.path.join(ROOT, "bin", "mutate")}
        mask = os.umask(0)           # the worst case: a umask that would make the staged file world-writable
        try:
            r = self.run_it(env=e)
        finally:
            os.umask(mask)
        self.assertEqual(r.returncode, 0, r.stderr)
        modes = self.read("modes").split()
        self.assertEqual(len(modes), 2)                       # the list check, then the check of the staged file
        self.assertEqual(modes[1], "600", modes)

    def test_git_diff_does_not_get_the_key(self):
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        for k, v in (("user.email", "t@e"), ("user.name", "t")):
            subprocess.run(["git", "config", k, v], cwd=self.repo, check=True)
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=self.repo, check=True)
        with open(os.path.join(self.repo, "src", "m.py"), "a") as fh:
            fh.write("MARK = 1\n")
        subprocess.run(["git", "commit", "-q", "-am", "change"], cwd=self.repo, check=True)
        ext = self.script("ext-diff", "#!/bin/sh\nenv > \"$FAKE_DIR/git-env\"\n")
        subprocess.run(["git", "config", "diff.external", ext], cwd=self.repo, check=True)
        self.reply([self.GOOD])
        r = subprocess.run([sys.executable, BIN, "--repo", self.repo, "--base", "HEAD~1", "--out", self.out],
                           capture_output=True, text=True, timeout=60,
                           env=self.env({"BUGBAIT_ASK_CMD": self.ask, "BUGBAIT_API_KEY": KEY}))
        self.assertTrue(os.path.exists(os.path.join(self.d, "git-env")), "git never ran the external diff: " + r.stderr)
        self.assertNotIn(KEY, self.read("git-env"))

    def test_the_output_is_checked_again_before_it_is_written_and_a_failed_recheck_writes_nothing(self):
        self.reply([self.GOOD])
        mut = self.script("mutate-fake", FAKE_MUTATE)
        r = self.run_it(env={"MUTATION_PROPOSE_MUTATE": mut, "REAL_MUTATE": os.path.join(ROOT, "bin", "mutate"),
                             "OUT_PATH": self.out})
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(self.read("mcalls").strip(), "2")  # the list check, then the check of the final file
        self.assertFalse(os.path.exists(self.out))

    def test_mutate_check_never_sees_the_output_path_and_the_output_does_not_exist_during_a_check(self):
        self.reply([self.GOOD])
        mut = self.script("mutate-fake", FAKE_MUTATE.replace('if [ "$n" -ge 2 ]', 'if [ "$n" -ge 99 ]'))
        r = self.run_it(env={"MUTATION_PROPOSE_MUTATE": mut, "REAL_MUTATE": os.path.join(ROOT, "bin", "mutate"),
                             "OUT_PATH": self.out})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.d, "out-existed")), "the output existed during a check")
        self.assertNotIn(self.out, self.read("margs"))
        self.assertEqual(self.read("mcalls").strip(), "2")

    def test_cmd_is_judged_with_limits(self):
        self.reply([self.GOOD])
        mut = self.script("mutate-fake", FAKE_MUTATE.replace('if [ "$n" -ge 2 ]', 'if [ "$n" -ge 99 ]'))
        r = self.run_it("--cmd", "python3 -m unittest t", env={
            "MUTATION_PROPOSE_MUTATE": mut, "REAL_MUTATE": os.path.join(ROOT, "bin", "mutate"), "OUT_PATH": self.out})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--limits", self.read("margs"))

    def test_a_missing_diff_is_a_usage_error(self):
        r = subprocess.run([sys.executable, BIN, "--repo", self.repo, "--out", self.out], capture_output=True,
                           text=True, env=self.env({"BUGBAIT_ASK_CMD": self.ask}), timeout=60)
        self.assertEqual(r.returncode, 2)

    def test_a_nul_in_a_file_name_rejects_that_entry_only(self):
        self.reply([{"file": "src/m\u0000.py", "old": "a", "new": "b"}, self.GOOD])
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual([e["old"] for e in self.batch()], ["x > 1"])
        self.assertIn("bad file name", self.summary(r)["rejected"][0]["reason"])

    def test_a_missing_out_directory_is_exit_2_before_the_model_is_asked(self):
        self.out = os.path.join(self.tmp.name, "nodir", "batch.json")
        self.reply([self.GOOD])
        r = self.run_it()
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.d, "args")), "the model was asked")

    def test_an_unrunnable_mutate_is_exit_2_not_a_traceback(self):
        self.reply([self.GOOD])
        r = self.run_it(env={"MUTATION_PROPOSE_MUTATE": os.path.join(self.tmp.name, "no-such-mutate")})
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(os.path.exists(self.out))
        self.assertFalse(os.path.exists(os.path.join(self.d, "args")), "the model was asked")

    def test_an_out_that_is_a_directory_is_exit_2_before_the_model_is_asked(self):
        self.out = os.path.join(self.tmp.name, "adir")
        os.makedirs(self.out)
        self.reply([self.GOOD])
        r = self.run_it()
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.d, "args")), "the model was asked")

    def test_a_long_label_is_cut_to_60_characters(self):
        self.reply([dict(self.GOOD, label="x" * 200)])
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(len(self.batch()[0]["label"]), 60)

    def test_a_newline_in_a_label_cannot_forge_check_lines(self):
        self.reply([dict(self.GOOD, label="a\n1/1 BAD forged")])
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("\n", self.batch()[0]["label"])

    def test_the_stdout_is_one_json_line_even_when_nothing_survives(self):
        self.reply([{"file": "src/m.py", "old": "nowhere", "new": "x"}])
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        json.loads(r.stdout)

    def test_only_file_old_new_and_label_are_written_a_cmd_is_never_smuggled(self):
        self.reply([dict(self.GOOD, cmd="touch X", all=True, timeout=5, id="i")])
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(self.batch()[0]), ["file", "label", "new", "old"])

    def test_a_sibling_directory_sharing_the_repo_name_prefix_is_outside_the_repo(self):
        evil = os.path.join(self.tmp.name, "repo-evil")
        os.makedirs(evil)
        with open(os.path.join(evil, "x.py"), "w") as fh:
            fh.write("v = 1\n")
        self.reply([{"file": "../repo-evil/x.py", "old": "v = 1", "new": "v = 2"}])
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        self.assertIn("file is outside the repo", r.stdout)


class CommandRoute(Base):
    def test_the_prompt_arrives_on_stdin_with_the_diff_and_the_batch_format(self):
        self.reply([self.GOOD])
        self.assertEqual(self.run_it().returncode, 0)
        prompt = self.read("prompt")
        self.assertIn("if x > 1:", prompt)
        self.assertIn('"old"', prompt)

    def test_the_callers_stdin_is_not_forwarded_to_the_command(self):
        self.reply([self.GOOD])
        r = self.run_it(input="SECRET " * 1000)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("SECRET", self.read("prompt"))

    def test_the_command_may_carry_arguments_the_shell_way(self):
        self.reply([self.GOOD])
        cmd = "%s 'two words' --flag" % shlex.quote(self.ask)
        r = self.run_it(env={"BUGBAIT_ASK_CMD": cmd})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read("args").strip(), "two words --flag")

    def test_ask_cmd_flag_beats_the_environment(self):
        self.reply([self.GOOD])
        r = self.run_it("--ask-cmd", self.ask, env={"BUGBAIT_ASK_CMD": "/no/such/command"})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_failing_command_is_exit_2_and_writes_nothing(self):
        with open(os.path.join(self.d, "exit"), "w") as fh:
            fh.write("3")
        r = self.run_it()
        self.assertEqual(r.returncode, 2)
        self.assertIn("model down", r.stderr)
        self.assertFalse(os.path.exists(self.out))

    def test_a_command_that_is_not_there_is_exit_2_not_a_traceback(self):
        r = self.run_it(env={"BUGBAIT_ASK_CMD": "/no/such/command"})
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_deeply_nested_reply_is_exit_2_not_a_traceback(self):
        deep = self.script("deep", "#!/bin/sh\nhead -c 200000 /dev/zero | tr '\\0' '['\n")
        r = self.run_it(env={"BUGBAIT_ASK_CMD": deep})
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_reply_that_is_not_utf8_is_exit_2_not_a_traceback(self):
        junk = self.script("junk", "#!/bin/sh\nprintf '\\377\\376'\n")
        r = self.run_it(env={"BUGBAIT_ASK_CMD": junk})
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_reply_that_is_mostly_padding_is_read_only_up_to_the_cap(self):
        self.reply("x" * 2100000 + json.dumps([self.GOOD]))
        r = self.run_it()
        self.assertEqual(r.returncode, 2)
        self.assertFalse(os.path.exists(self.out))

    def test_the_size_cap_is_real_for_a_reply_that_starts_a_list_inside_it(self):
        # A list that opens inside the cap and closes past it must not be parsed in full.
        self.reply("[" + '{"file": "src/m.py", "old": "x > 1", "new": "x >= 1"},' * 70000 + '{"file": "src/m.py", "old": "x > 1", "new": "x >= 1"}]')
        t = time.time()
        r = self.run_it()
        self.assertEqual(r.returncode, 2)
        self.assertLess(time.time() - t, 15)

    def test_a_list_after_a_few_stray_brackets_is_found(self):
        self.reply("[a] [b] [c] [d] [e] [f] [g] [h] [i] [j] " + json.dumps([self.GOOD]))
        self.assertEqual(self.run_it().returncode, 0)

    def test_a_reply_with_a_list_among_bad_bytes_is_still_read(self):
        mixed = self.script("mixed", "#!/bin/sh\nprintf '\\377'\ncat \"$FAKE_DIR/reply\"\n")
        self.reply([self.GOOD])
        self.assertEqual(self.run_it(env={"BUGBAIT_ASK_CMD": mixed}).returncode, 0)

    def test_an_unwritable_out_directory_is_exit_2_not_a_traceback(self):
        if os.geteuid() == 0:
            self.skipTest("root can write anywhere")
        ro = os.path.join(self.tmp.name, "ro")
        os.makedirs(ro)
        os.chmod(ro, 0o555)
        self.addCleanup(os.chmod, ro, 0o755)
        self.out = os.path.join(ro, "batch.json")
        self.reply([self.GOOD])
        r = self.run_it()
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.d, "args")), "the model was asked")

    def test_the_batch_file_gets_the_mode_the_umask_gives_not_0600(self):
        self.reply([self.GOOD])
        mask = os.umask(0)
        os.umask(mask)
        self.assertEqual(self.run_it().returncode, 0)
        self.assertEqual(os.stat(self.out).st_mode & 0o777, 0o666 & ~mask)

    def test_a_blank_command_is_exit_2(self):
        r = self.run_it(env={"BUGBAIT_ASK_CMD": "  "}, ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_command_that_hangs_is_cut_off_by_timeout(self):
        slow = self.script("slow", "#!/bin/sh\nsleep 30\n")
        t = time.time()
        r = self.run_it("--timeout", "1", env={"BUGBAIT_ASK_CMD": slow})
        self.assertEqual(r.returncode, 2)
        self.assertLess(time.time() - t, 20)
        self.assertNotIn("Traceback", r.stderr)


class ServerRoute(Base):
    def test_a_server_reply_is_written_and_the_request_is_the_openai_chat_format(self):
        s = self.server()
        s.answer(json.dumps([self.GOOD]))
        r = self.run_it("--url", s.url, "--model", "some-model", ask=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.batch()), 1)
        self.assertEqual(len(s.requests), 1)
        req = s.requests[0]
        self.assertEqual(req["path"], "/v1/chat/completions")
        body = json.loads(req["raw"])
        self.assertEqual(body["model"], "some-model")
        self.assertIs(body["stream"], False)
        self.assertEqual([m["role"] for m in body["messages"]], ["user"])
        self.assertIn("if x > 1:", body["messages"][0]["content"])
        self.assertNotIn("Authorization", req["headers"])

    def test_a_trailing_slash_on_the_url_is_harmless(self):
        s = self.server()
        s.answer(json.dumps([self.GOOD]))
        r = self.run_it("--url", s.url + "/", "--model", "m", ask=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.requests[0]["path"], "/v1/chat/completions")

    def test_the_environment_can_name_the_server_and_model(self):
        s = self.server()
        s.answer(json.dumps([self.GOOD]))
        r = self.run_it(env={"BUGBAIT_MODEL_URL": s.url, "BUGBAIT_MODEL": "env-model"}, ask=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(s.requests[0]["raw"])["model"], "env-model")

    def test_a_flag_beats_the_environment_for_the_model(self):
        s = self.server()
        s.answer(json.dumps([self.GOOD]))
        r = self.run_it("--model", "flag-model", env={"BUGBAIT_MODEL_URL": s.url, "BUGBAIT_MODEL": "env-model"},
                        ask=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(s.requests[0]["raw"])["model"], "flag-model")

    def test_the_help_names_the_default_url_and_every_setting(self):
        # Not run against the default port: a real model server may be listening there.
        r = subprocess.run([sys.executable, BIN, "--help"], capture_output=True, text=True, env=self.env(), timeout=60)
        self.assertEqual(r.returncode, 0)
        for word in ("http://localhost:11434/v1", "BUGBAIT_MODEL_URL", "BUGBAIT_MODEL", "BUGBAIT_API_KEY",
                     "BUGBAIT_ASK_CMD", "--ask-cmd", "--timeout"):
            self.assertIn(word, r.stdout)

    def test_a_model_flag_beats_an_ask_cmd_from_the_environment(self):
        s = self.server()
        s.answer(json.dumps([self.GOOD]))
        r = self.run_it("--url", s.url, "--model", "m", env={"BUGBAIT_ASK_CMD": "/no/such/command"}, ask=False)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_an_ask_cmd_beats_a_model_from_the_environment(self):
        s = self.server()
        s.answer(json.dumps([{"file": "src/m.py", "old": "x > 99", "new": "x"}]))
        self.reply([self.GOOD])
        r = self.run_it(env={"BUGBAIT_MODEL_URL": s.url, "BUGBAIT_MODEL": "m"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.requests, [])

    def test_no_model_configured_is_exit_2_naming_the_settings_and_sends_nothing(self):
        s = self.server()
        r = self.run_it(env={"BUGBAIT_MODEL_URL": s.url}, ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("BUGBAIT_MODEL", r.stderr)
        self.assertIn("BUGBAIT_ASK_CMD", r.stderr)
        self.assertEqual(s.requests, [])
        self.assertFalse(os.path.exists(self.out))

    def test_the_key_comes_from_the_environment_and_is_sent_as_a_bearer_token(self):
        s = self.server()
        s.answer(json.dumps([self.GOOD]))
        r = self.run_it("--url", s.url, "--model", "m", env={"BUGBAIT_API_KEY": KEY}, ask=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.requests[0]["headers"]["Authorization"], "Bearer " + KEY)

    def test_there_is_no_key_flag(self):
        r = self.run_it("--api-key", KEY, "--model", "m", ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn(KEY, r.stdout)

    def test_a_key_is_refused_over_plain_http_to_another_host_and_nothing_is_sent(self):
        r = self.run_it("--url", "http://models.example.invalid/v1", "--model", "m", env={"BUGBAIT_API_KEY": KEY},
                        ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("https", r.stderr)
        self.assertNotIn(KEY, r.stderr + r.stdout)

    def test_a_key_is_allowed_over_plain_http_to_the_loopback_name_and_address(self):
        for host in ("localhost", "127.0.0.1", "[::1]"):
            r = self.run_it("--url", "http://%s:9/v1" % host, "--model", "m", env={"BUGBAIT_API_KEY": KEY}, ask=False)
            self.assertEqual(r.returncode, 2)
            self.assertNotIn("https", r.stderr, host)  # it got as far as the connection

    def test_a_key_is_refused_over_plain_http_to_an_address_that_is_not_loopback(self):
        for host in ("192.0.2.1", "[2001:db8::1]"):
            r = self.run_it("--url", "http://%s/v1" % host, "--model", "m", env={"BUGBAIT_API_KEY": KEY}, ask=False)
            self.assertEqual(r.returncode, 2, host)
            self.assertIn("https", r.stderr, host)

    def test_a_host_that_only_starts_like_localhost_is_not_loopback(self):
        r = self.run_it("--url", "http://localhost.example.invalid/v1", "--model", "m",
                        env={"BUGBAIT_API_KEY": KEY}, ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("https", r.stderr)

    def test_a_url_that_is_not_http_or_https_is_exit_2(self):
        for url in ("file://localhost/etc/passwd", "ftp://127.0.0.1/v1"):
            r = self.run_it("--url", url, "--model", "m", ask=False)
            self.assertEqual(r.returncode, 2, url)
            self.assertIn("must start with http", r.stderr, url)

    def test_a_redirect_is_not_followed_so_the_key_stays_with_the_server_it_was_given_to(self):
        other = self.server()
        other.answer(json.dumps([self.GOOD]))
        s = self.server()
        s.redirect = "http://127.0.0.1:%d/v1/chat/completions" % other.port
        r = self.run_it("--url", s.url, "--model", "m", env={"BUGBAIT_API_KEY": KEY}, ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(other.requests, [])
        self.assertFalse(os.path.exists(self.out))

    def test_an_http_error_is_exit_2_and_the_key_is_not_echoed(self):
        s = self.server()
        s.status, s.body = 401, {"error": {"message": "bad key"}}
        r = self.run_it("--url", s.url, "--model", "m", env={"BUGBAIT_API_KEY": KEY}, ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("401", r.stderr)
        self.assertNotIn(KEY, r.stderr + r.stdout)
        self.assertFalse(os.path.exists(self.out))

    def test_an_unreachable_server_is_exit_2_not_a_traceback(self):
        r = self.run_it("--url", "http://127.0.0.1:9/v1", "--model", "m", ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("127.0.0.1:9", r.stderr)

    def test_an_answer_that_is_not_json_is_exit_2(self):
        s = self.server()
        s.body = b"<html>gateway</html>"
        r = self.run_it("--url", s.url, "--model", "m", ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_an_answer_without_a_message_is_exit_2(self):
        s = self.server()
        for body in ({"choices": []}, {"choices": [{}]}, {"choices": [{"message": {"content": None}}]}, [1], {}):
            s.body = body
            r = self.run_it("--url", s.url, "--model", "m", ask=False)
            self.assertEqual(r.returncode, 2, body)
            self.assertNotIn("Traceback", r.stderr, body)
        self.assertFalse(os.path.exists(self.out))

    def test_a_server_that_never_answers_is_cut_off_by_timeout(self):
        s = self.server()
        s.delay = 5
        s.answer("[]")
        t = time.time()
        r = self.run_it("--url", s.url, "--model", "m", "--timeout", "1", ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertLess(time.time() - t, 4)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_key_with_a_newline_is_refused_and_never_printed(self):
        s = self.server()
        for bad in (KEY + "\n", KEY + "\r\nX-Evil: 1", "sk-\x7fx"):
            r = self.run_it("--url", s.url, "--model", "m", env={"BUGBAIT_API_KEY": bad}, ask=False)
            self.assertEqual(r.returncode, 2, repr(bad))
            self.assertNotIn("sk-", r.stderr + r.stdout, repr(bad))
            self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(s.requests, [])

    def test_a_proxy_variable_never_gets_the_key(self):
        proxy = self.server()
        r = self.run_it("--url", "http://127.0.0.1:9/v1", "--model", "m",
                        env={"BUGBAIT_API_KEY": KEY, "http_proxy": "http://127.0.0.1:%d" % proxy.port,
                             "HTTP_PROXY": "http://127.0.0.1:%d" % proxy.port}, ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(proxy.requests, [])

    def test_a_server_that_cuts_the_body_short_is_exit_2_not_a_traceback(self):
        s = self.server()
        s.short = True
        s.answer("[]")
        r = self.run_it("--url", s.url, "--model", "m", ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_the_key_is_not_passed_on_to_a_command(self):
        self.reply([self.GOOD])
        dump = self.script("dump-env", "#!/bin/sh\nenv > \"$FAKE_DIR/cmd-env\"\ncat \"$FAKE_DIR/reply\"\n")
        r = self.run_it(env={"BUGBAIT_ASK_CMD": dump, "BUGBAIT_API_KEY": KEY})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(KEY, self.read("cmd-env"))

    def test_any_loopback_address_may_carry_a_key_over_http(self):
        r = self.run_it("--url", "http://127.0.0.2:9/v1", "--model", "m", env={"BUGBAIT_API_KEY": KEY}, ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("cannot reach", r.stderr)

    def test_an_empty_ask_command_in_the_environment_is_the_same_as_none(self):
        s = self.server()
        s.answer(json.dumps([self.GOOD]))
        r = self.run_it(env={"BUGBAIT_ASK_CMD": "", "BUGBAIT_MODEL_URL": s.url, "BUGBAIT_MODEL": "m"}, ask=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(s.requests), 1)

    def test_a_deeply_nested_server_body_is_exit_2_not_a_traceback(self):
        s = self.server()
        s.body = b"[" * 200000
        r = self.run_it("--url", s.url, "--model", "m", ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_an_unparsable_url_is_exit_2_not_a_traceback(self):
        r = self.run_it("--url", "http://[::1", "--model", "m", ask=False)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_blank_ask_command_in_the_environment_does_not_block_the_server_route(self):
        s = self.server()
        s.answer(json.dumps([self.GOOD]))
        r = self.run_it(env={"BUGBAIT_ASK_CMD": "   ", "BUGBAIT_MODEL_URL": s.url, "BUGBAIT_MODEL": "m"}, ask=False)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_nonsense_timeout_is_exit_2(self):
        r = self.run_it("--timeout", "0")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--timeout must be at least 1", r.stderr)


def load_module():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("mutation_propose_mod", BIN)
    spec = importlib.util.spec_from_loader("mutation_propose_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Outcomes(Base):
    """The opt-in outcome log: counts per proposer and prompt version, and the feedback they put in the prompt."""

    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.tmp.name, "outcomes.jsonl")
        self.mod = load_module()

    def rows(self):
        with open(self.log) as fh:
            return [json.loads(x) for x in fh.read().splitlines() if x.strip()]

    def seed(self, proposer, prompt, outcomes, results=(), tag=None):
        with open(self.log, "a") as fh:
            for i, o in enumerate(outcomes):
                fh.write(json.dumps({"v": 1, "t": "proposed", "ts": 1, "proposer": proposer, "prompt": prompt,
                                     "mid": "%s%02d" % (tag or proposer[-1], i), "outcome": o}) + "\n")
            for mid, o in results:
                fh.write(json.dumps({"v": 1, "t": "result", "ts": 2, "mid": mid, "outcome": o}) + "\n")

    def report(self, *extra, env=None):
        return subprocess.run([sys.executable, BIN, "--report", "--log", self.log, *extra], capture_output=True,
                              text=True, env=self.env(env), timeout=60)

    # --- recording
    def test_without_a_log_nothing_is_written_and_entries_have_no_id(self):
        self.reply([self.GOOD])
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(self.batch()[0]), ["file", "label", "new", "old"])
        self.assertFalse(os.path.exists(self.log))
        self.assertNotIn("Past drafts", self.read("prompt"))

    def test_a_run_records_one_row_per_asked_mutant_with_proposer_prompt_and_outcome(self):
        srv = self.server()
        srv.answer(json.dumps([self.GOOD, {"file": "src/m.py", "old": "absent text", "new": "y"},
                               {"file": "src/m.py", "old": "return True", "new": "return  True"}]))
        r = self.run_it("--log", self.log, "--model", "some-model", "--url", srv.url, ask=False)
        self.assertIn(r.returncode, (0,), r.stderr)
        rows = self.rows()
        self.assertEqual([x["outcome"] for x in rows], ["ok", "bad", "equivalent"])
        self.assertEqual({x["proposer"] for x in rows}, {"model:some-model"})
        self.assertEqual({x["prompt"] for x in rows}, {self.mod.PROMPT_VERSION})
        self.assertEqual([x["t"] for x in rows], ["proposed"] * 3)
        self.assertEqual(len({x["mid"] for x in rows}), 3)

    def test_a_command_proposer_is_named_by_its_program_without_arguments(self):
        self.reply([self.GOOD])
        self.run_it("--log", self.log, "--ask-cmd", self.ask + " --secret-flag value")
        self.assertEqual(self.rows()[0]["proposer"], "cmd:fake-model")

    def test_no_model_at_all_is_the_unknown_proposer(self):
        self.assertEqual(self.mod.proposer_name(None, None), "unknown")

    def test_the_log_holds_counts_only_no_source_no_paths_no_key(self):
        self.reply([self.GOOD])
        self.run_it("--log", self.log, env={"BUGBAIT_API_KEY": KEY})
        with open(self.log) as fh:
            raw = fh.read()
        for secret in ("x > 1", "x >= 1", "src/m.py", "boundary", KEY, self.repo):
            self.assertNotIn(secret, raw)
        self.assertEqual(oct(os.stat(self.log).st_mode & 0o777), "0o600")

    def test_written_entries_carry_the_id_that_matches_their_row(self):
        self.reply([self.GOOD])
        self.run_it("--log", self.log)
        self.assertEqual(self.batch()[0]["id"], "pp-" + self.rows()[0]["mid"])

    def test_the_same_mutant_in_two_runs_gets_different_ids(self):
        self.reply([self.GOOD])
        self.run_it("--log", self.log)
        first = self.batch()[0]["id"]
        self.run_it("--log", self.log)
        self.assertNotEqual(first, self.batch()[0]["id"])

    def test_the_environment_variable_names_the_log(self):
        self.reply([self.GOOD])
        self.run_it(env={"BUGBAIT_PROPOSER_LOG": self.log})
        self.assertEqual(len(self.rows()), 1)

    def test_an_unwritable_log_warns_and_the_run_goes_on(self):
        self.reply([self.GOOD])
        r = self.run_it("--log", os.path.join(self.tmp.name, "nodir", "x.jsonl"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("cannot write the outcome log", r.stderr)
        self.assertTrue(os.path.exists(self.out))

    def test_a_model_that_cannot_answer_logs_nothing(self):
        with open(os.path.join(self.d, "exit"), "w") as fh:
            fh.write("3")
        r = self.run_it("--log", self.log)
        self.assertEqual(r.returncode, 2)
        self.assertFalse(os.path.exists(self.log))

    # --- recording results and the report
    def test_record_reads_mutate_output_and_adds_caught_and_survived_rows(self):
        self.reply([self.GOOD, {"file": "src/m.py", "old": "return True", "new": "return False"}])
        self.run_it("--log", self.log)
        ids = [e["id"] for e in self.batch()]
        txt = os.path.join(self.tmp.name, "mutate.txt")
        with open(txt, "w") as fh:
            fh.write("1/2 CAUGHT [%s boundary] src/m.py: 'a' -> 'b' (exit 1)\n2/2 SURVIVED [%s] src/m.py: 'a' -> 'b'\n"
                     "3/3 SURVIVED [pp-ffffffffffff] src/m.py: 'a' -> 'b'\n2 caught, 1 survived, 0 not run\n" % (ids[0], ids[1]))
        r = subprocess.run([sys.executable, BIN, "--record", txt, "--log", self.log], capture_output=True, text=True,
                           env=self.env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"recorded": 2, "unmatched": 1})
        res = [x for x in self.rows() if x["t"] == "result"]
        self.assertEqual([(x["mid"], x["outcome"]) for x in res],
                         [(ids[0][3:], "caught"), (ids[1][3:], "survived")])

    def test_record_of_a_missing_file_is_exit_2_and_writes_nothing(self):
        r = subprocess.run([sys.executable, BIN, "--record", os.path.join(self.tmp.name, "none"), "--log", self.log],
                           capture_output=True, text=True, env=self.env(), timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertFalse(os.path.exists(self.log))

    def test_report_counts_bad_equivalent_caught_and_survived_per_proposer_and_prompt(self):
        self.seed("model:a", "p1", ["ok", "ok", "bad", "equivalent"], [("a00", "caught"), ("a01", "survived")])
        self.seed("model:b", "p1", ["bad", "bad"])
        self.seed("model:a", "p2", ["ok"], tag="z")
        r = self.report("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        got = {(g["proposer"], g["prompt"]): g for g in json.loads(r.stdout)["groups"]}
        a1 = got[("model:a", "p1")]
        self.assertEqual({k: a1[k] for k in ("proposed", "bad", "equivalent", "ok", "caught", "survived")},
                         {"proposed": 4, "bad": 1, "equivalent": 1, "ok": 2, "caught": 1, "survived": 1})
        self.assertEqual(got[("model:b", "p1")]["bad"], 2)
        self.assertEqual(got[("model:a", "p2")]["proposed"], 1)

    def test_report_text_names_each_group(self):
        self.seed("model:a", "p1", ["bad", "ok"])
        r = self.report()
        self.assertIn("model:a", r.stdout)
        self.assertIn("p1", r.stdout)

    def test_report_on_a_missing_or_empty_log_says_no_rows_and_exits_0(self):
        r = self.report()
        self.assertEqual(r.returncode, 0)
        self.assertIn("no rows", r.stdout)
        open(self.log, "w").close()
        self.assertIn("no rows", self.report().stdout)

    def test_corrupt_rows_are_skipped_and_counted_never_a_traceback(self):
        self.seed("model:a", "p1", ["bad"])
        with open(self.log, "a") as fh:
            fh.write("not json\n[1,2]\n" + json.dumps({"v": 9, "t": "proposed"}) + "\n"
                     + json.dumps({"v": 1, "t": "proposed", "proposer": "x", "prompt": "p", "mid": "m", "outcome": "weird"})
                     + "\n" + '{"v": 1, "t": "propo')
        r = self.report("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["skipped"], 5)
        self.assertEqual(d["groups"][0]["proposed"], 1)

    def test_a_result_for_an_unknown_mutant_is_not_counted(self):
        self.seed("model:a", "p1", ["ok"], [("zzzz", "survived")])
        g = json.loads(self.report("--json").stdout)["groups"][0]
        self.assertEqual(g["survived"], 0)

    # --- feedback
    def feedback(self, proposer, prompt=None):
        return self.mod.feedback_text(self.mod.load_counts(self.log), proposer, prompt or self.mod.PROMPT_VERSION)

    def test_no_feedback_below_ten_mutants(self):
        self.seed("model:a", self.mod.PROMPT_VERSION, ["bad"] * 9)
        self.assertEqual(self.feedback("model:a"), "")

    def test_no_feedback_for_an_unlogged_proposer_or_an_empty_log(self):
        self.assertEqual(self.feedback("model:a"), "")
        self.seed("model:b", self.mod.PROMPT_VERSION, ["bad"] * 20)
        self.assertEqual(self.feedback("model:a"), "")

    def test_no_feedback_when_no_class_reaches_ten_percent(self):
        self.seed("model:a", self.mod.PROMPT_VERSION, ["ok"] * 30 + ["bad"] * 2)
        self.assertEqual(self.feedback("model:a"), "")

    def test_the_two_worst_classes_are_named_with_counts_and_a_fixed_hint(self):
        v = self.mod.PROMPT_VERSION
        self.seed("model:a", v, ["bad"] * 3 + ["equivalent"] * 5 + ["ok"] * 12,
                  [("a%02d" % i, "survived") for i in range(8, 12)])
        t = self.feedback("model:a")
        self.assertTrue(t.startswith("Past drafts from this model on this prompt: 20 mutants"), t)
        self.assertIn("5 equivalent (25%)", t)
        self.assertIn("4 survived (20%)", t)
        self.assertNotIn("bad (", t)       # only the two worst
        self.assertIn(self.mod.HINTS["equivalent"], t)
        self.assertIn(self.mod.HINTS["survived"], t)

    def test_feedback_uses_only_this_proposer_and_this_prompt_version(self):
        v = self.mod.PROMPT_VERSION
        self.seed("model:a", "old-version", ["bad"] * 20)
        self.seed("model:b", v, ["bad"] * 20)
        self.assertEqual(self.feedback("model:a"), "")
        self.assertNotEqual(self.feedback("model:b"), "")

    def test_the_feedback_is_capped_at_600_characters(self):
        self.assertLessEqual(self.mod.FEEDBACK_MAX, 600)
        self.seed("model:a", self.mod.PROMPT_VERSION, ["bad"] * 6 + ["equivalent"] * 6)
        saved = dict(self.mod.HINTS)
        self.mod.HINTS.update({k: "x" * 2000 for k in saved})
        try:
            t = self.feedback("model:a")
        finally:
            self.mod.HINTS.update(saved)
        self.assertEqual(len(t), self.mod.FEEDBACK_MAX)

    def test_the_prompt_sent_to_the_model_carries_the_feedback_before_the_diff(self):
        self.seed("cmd:fake-model", self.mod.PROMPT_VERSION, ["equivalent"] * 6 + ["ok"] * 6)
        self.reply([self.GOOD])
        self.run_it("--log", self.log)
        p = self.read("prompt")
        self.assertIn("Past drafts from this model", p)
        self.assertIn("6 equivalent (50%)", p)
        self.assertLess(p.index("Past drafts"), p.index("DIFF:"))
        self.assertTrue(p.rstrip().endswith(DIFF.rstrip()))

    def test_a_corrupt_log_does_not_stop_a_run(self):
        with open(self.log, "w") as fh:
            fh.write("\x00\x01garbage\n")
        self.reply([self.GOOD])
        r = self.run_it("--log", self.log)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_prompt_version_changes_when_the_template_does(self):
        self.assertRegex(self.mod.PROMPT_VERSION, r"^p[0-9a-f]{8}$")
        self.assertNotEqual(self.mod.prompt_version("a"), self.mod.prompt_version("b"))

    def test_only_the_tail_of_a_big_log_is_read(self):
        self.seed("model:a", "p1", ["bad"])
        with open(self.log, "a") as fh:
            fh.write(("x" * 100 + "\n") * 500)
        self.assertEqual(self.mod.load_counts(self.log, max_bytes=1000)["groups"], {})
        self.assertNotEqual(self.mod.load_counts(self.log)["groups"], {})

    # --- boundaries and guards
    def test_exactly_ten_logged_mutants_get_feedback(self):
        self.seed("model:a", self.mod.PROMPT_VERSION, ["bad"] * 10)
        self.assertIn("10 mutants", self.feedback("model:a"))

    def test_a_class_at_exactly_ten_percent_is_named(self):
        self.seed("model:a", self.mod.PROMPT_VERSION, ["bad"] + ["ok"] * 9)
        self.assertIn("1 bad (10%)", self.feedback("model:a"))

    def test_a_tie_names_equivalent_then_bad_before_survived(self):
        self.seed("model:a", self.mod.PROMPT_VERSION, ["equivalent"] * 3 + ["bad"] * 3 + ["ok"] * 14,
                  [("a%02d" % i, "survived") for i in range(6, 9)])
        t = self.feedback("model:a")
        self.assertIn("3 equivalent (15%)", t)
        self.assertIn("3 bad (15%)", t)
        self.assertNotIn("survived (", t)
        self.assertLess(t.index("equivalent ("), t.index("bad ("))

    def test_the_last_result_for_a_mutant_wins(self):
        self.seed("model:a", "p1", ["ok"], [("a00", "caught"), ("a00", "survived")])
        g = json.loads(self.report("--json").stdout)["groups"][0]
        self.assertEqual((g["caught"], g["survived"]), (0, 1))

    def test_a_tail_cut_inside_a_valid_row_drops_that_row_and_skips_nothing(self):
        self.seed("model:a", "p1", ["ok"] * 5)
        with open(self.log) as fh:
            row = len(fh.readlines()[0])
        c = self.mod.load_counts(self.log, max_bytes=int(row * 2.5))
        self.assertEqual(c["skipped"], 0)
        self.assertEqual(c["groups"][("model:a", "p1")]["proposed"], 2)

    def test_entries_missing_a_field_are_logged_as_bad(self):
        self.reply([self.GOOD, {"file": "src/m.py", "old": "return True"}, {"old": "a", "new": "b"}])
        self.run_it("--log", self.log)
        self.assertEqual([x["outcome"] for x in self.rows()], ["ok", "bad", "bad"])

    def test_a_row_of_another_version_or_with_a_long_proposer_is_rejected(self):
        good = {"v": 1, "t": "proposed", "proposer": "p", "prompt": "q", "mid": "m", "outcome": "ok"}
        self.assertIsNotNone(self.mod._row(json.dumps(good)))
        self.assertIsNone(self.mod._row(json.dumps(dict(good, v=2))))
        self.assertIsNotNone(self.mod._row(json.dumps(dict(good, proposer="x" * 200))))
        self.assertIsNone(self.mod._row(json.dumps(dict(good, proposer="x" * 201))))

    def test_report_and_record_without_a_log_are_exit_2_with_a_message(self):
        for flag in (["--report"], ["--record", self.diff]):
            r = subprocess.run([sys.executable, BIN, *flag], capture_output=True, text=True, env=self.env(), timeout=60)
            self.assertEqual(r.returncode, 2)
            self.assertIn("--log", r.stderr)

    def test_record_into_an_unwritable_log_is_exit_2(self):
        if os.geteuid() == 0:
            self.skipTest("root can write anywhere")
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"v": 1, "t": "proposed", "ts": 1, "proposer": "model:a", "prompt": "p1",
                                 "mid": "0123456789ab", "outcome": "ok"}) + "\n")
        txt = os.path.join(self.tmp.name, "mutate.txt")
        with open(txt, "w") as fh:
            fh.write("1/1 CAUGHT [pp-0123456789ab] f: 'a' -> 'b'\n")
        os.chmod(self.log, 0o400)
        r = subprocess.run([sys.executable, BIN, "--record", txt, "--log", self.log], capture_output=True, text=True,
                           env=self.env(), timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("cannot write the outcome log", r.stderr)


TS = """export function pick(user?: User, raw?: unknown) {
  const name = user?.name;
  const label = name ?? "nobody";
  const saved = await store.save(label);
  if (typeof raw === "string") return raw;
  return saved;
}
"""
# the four operator mutants, each on its own changed line: (line, label, the line afterwards)
MUTANTS = [(2, "?. to .", "  const name = user.name;"),
           (3, "?? to ||", '  const label = name || "nobody";'),
           (4, "drop await", "  const saved = store.save(label);"),
           (5, "remove narrowing check", "  if (true) return raw;")]


def whole_file_diff(path, text):
    lines = text.splitlines()
    return "--- /dev/null\n+++ b/%s\n@@ -0,0 +1,%d @@\n" % (path, len(lines)) + "".join("+%s\n" % x for x in lines)


class Operators(Base):
    CMD = ("--cmd", "npx vitest run src/m.test.ts")

    def ts(self, text=TS, path="src/m.ts"):
        os.makedirs(os.path.dirname(os.path.join(self.repo, path)), exist_ok=True)
        with open(os.path.join(self.repo, path), "w") as fh:
            fh.write(text)
        with open(self.diff, "w") as fh:
            fh.write(whole_file_diff(path, text))

    def after(self, text=TS):
        """[(line, label, that line as the entry leaves it)] for the written batch."""
        out = []
        for e in self.batch():
            line = text.splitlines()[e["line"] - 1]
            self.assertIn(e["old"], line)
            out.append((e["line"], e.get("label"), line.replace(e["old"], e["new"])))
        return sorted(out)

    def no_model(self, *extra):
        return self.run_it(*extra, ask=False)

    def test_each_of_the_four_operators_is_drafted_with_no_model_call(self):
        self.ts()
        self.reply("never read")
        r = self.no_model(*self.CMD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.after(), MUTANTS)
        self.assertFalse(os.path.exists(os.path.join(self.d, "args")))
        self.assertEqual(self.summary(r)["fixed"], 4)
        chk = subprocess.run([os.path.join(ROOT, "bin", "mutate"), "--check", self.out, "--limits", "--", self.CMD[1]],
                             cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stdout)

    def test_operators_touch_added_lines_only(self):
        self.ts()
        with open(self.diff, "w") as fh:
            fh.write("--- a/src/m.ts\n+++ b/src/m.ts\n@@ -3,0 +3,1 @@\n+%s\n" % TS.splitlines()[2])
        r = self.no_model()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.after(), [MUTANTS[1]])

    def test_strings_comments_and_template_text_are_left_alone(self):
        text = ('const a = "x?.y ?? await z";\n// a?.b ?? c\n/* await d\n   e?.f */\nconst b = `g ?? h ${i?.j}`;\n'
                "const c = /k??l/;\n")
        self.ts(text)
        r = self.no_model()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.after(text), [(5, "?. to .", "const b = `g ?? h ${i.j}`;")])

    def test_the_shapes_of_each_operator(self):
        text = ("f?.(1);\ng?.[0];\nconst t = a ?.5 : 1;\nx ??= 1;\nfor await (const v of s) {}\nawait(p);\n"
                "if (!user) return;\nif (u == null) return;\nif (v !== undefined && go) return;\n"
                "if (!(e instanceof Error)) return;\nconst k = 'a' in o;\nif (Array.isArray(q) || r) return;\n"
                'if (typeof s !== "number") return;\nconst n = a + b != null;\nconst m = y ?? z ?? w;\n')
        self.ts(text)
        r = self.no_model("--max", "30")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([(line, new) for line, _, new in self.after(text)],
                         [(1, "f(1);"), (2, "g[0];"), (6, "(p);"), (7, "if (false) return;"),
                          (8, "if (false) return;"), (9, "if (true && go) return;"), (10, "if (!(true)) return;"),
                          (11, "const k = true;"), (12, "if (true || r) return;"), (13, "if (false) return;"),
                          (15, "const m = y || z || w;")])

    def test_a_text_repeated_on_its_line_is_still_named_once(self):
        self.ts("go(a?.b, a?.b);\n")
        r = self.no_model()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(x for _, _, x in self.after("go(a?.b, a?.b);\n")), ["go(a.b, a?.b);", "go(a?.b, a.b);"])

    def test_tests_and_declarations_get_no_operator(self):
        for path in ("src/m.test.ts", "src/m.d.ts", "src/m.js"):
            self.ts(path=path)
            r = self.no_model()
            self.assertEqual(r.returncode, 2, path)
            self.assertIn("no model is set", r.stderr)

    def models(self, n):
        """N entries the model could draft, each on a line of its own that no operator uses."""
        return [{"file": "src/m.ts", "old": "const v%d = %d;" % (i, i), "new": "const v%d = 0;" % i} for i in range(1, n + 1)]

    def shared(self, operator_lines, model_lines):
        text = "".join("o%d?.x();\n" % i for i in range(operator_lines))
        text += "".join("const v%d = %d;\n" % (i, i) for i in range(1, model_lines + 1))
        self.ts(text)
        return text

    def split(self):
        b = self.batch()
        return sum("line" in e for e in b), sum("line" not in e for e in b)

    def test_the_cap_of_8_is_shared_half_each(self):
        self.shared(10, 10)
        self.reply(self.models(10))
        r = self.run_it("--max", "8", *self.CMD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.split(), (4, 4))
        self.assertIn("At most 4 items", self.read("prompt"))
        s = self.summary(r)
        self.assertEqual((s["fixed"], s["valid"]), (4, 4))

    def test_slots_the_operators_cannot_fill_go_to_the_model(self):
        self.shared(1, 10)
        self.reply(self.models(10))
        r = self.run_it("--max", "8", *self.CMD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.split(), (1, 7))

    def test_slots_the_model_does_not_fill_go_to_the_operators(self):
        self.shared(10, 1)
        self.reply(self.models(1) + [{"file": "src/m.ts", "old": "nowhere", "new": "x"}])
        r = self.run_it("--max", "8", *self.CMD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.split(), (7, 1))

    def test_a_model_draft_on_an_operators_line_is_left_out(self):
        self.ts()
        self.reply([{"file": "src/m.ts", "old": "user?.name", "new": "user"},
                    {"file": "src/m.ts", "old": "return saved;", "new": "return null;"}])
        r = self.run_it("--max", "8", *self.CMD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([e["old"] for e in self.batch() if "line" not in e], ["return saved;"])
        self.assertEqual(self.split(), (4, 1))

    def test_a_model_draft_that_is_an_operator_mutant_is_not_written_twice(self):
        self.ts()
        self.reply([{"file": "src/m.ts", "old": "user?.name", "new": "user.name"}])
        r = self.run_it("--max", "8")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.split(), (4, 0))

    def test_a_model_that_fails_costs_only_its_own_mutants(self):
        self.ts()
        self.reply("I cannot do that.")
        for fail in (False, True):
            if fail:
                with open(os.path.join(self.d, "exit"), "w") as fh:
                    fh.write("7")
            r = self.run_it(*self.CMD)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.after(), MUTANTS)
            self.assertIn("only the fixed operators", r.stderr)


    def drafted(self, text, path="src/m.ts", *extra):
        """[(line, that line as mutated)] for TEXT with no model; [] when there is nothing to draft."""
        self.ts(text, path)
        if os.path.exists(self.out):
            os.unlink(self.out)
        r = self.no_model("--max", "100", *extra)
        if r.returncode == 2 and "no model is set" in r.stderr:
            return []
        self.assertEqual(r.returncode, 0, r.stderr)
        return [(line, new) for line, _, new in self.after(text)]

    def test_a_model_failure_is_reported_in_the_summary(self):
        self.ts()
        self.reply("I cannot do that.")
        s = self.summary(self.run_it())
        self.assertIn("no JSON list", s["model_error"])
        self.assertEqual(s["fixed"], 4)
        with open(os.path.join(self.d, "exit"), "w") as fh:
            fh.write("7")
        self.assertIn("exit 7", self.summary(self.run_it())["model_error"])

    def test_a_server_url_with_no_model_name_is_a_model_error(self):
        self.ts()
        s = self.summary(self.run_it(ask=False, env={"BUGBAIT_MODEL_URL": "http://127.0.0.1:9/v1"}))
        self.assertIn("no model is set", s["model_error"])

    def test_no_model_at_all_is_not_a_model_error(self):
        self.ts()
        r = self.no_model()
        self.assertNotIn("model_error", self.summary(r))
        self.assertIn("no model is set: only the fixed operators", r.stderr)

    def test_a_regular_expression_is_not_read_as_code(self):
        for text in ("const f = () => /a??b/;\n", "x = a + /a??b/.source;\n", "x = a - /a??b/.source;\n",
                     "x = a * /a??b/.source;\n", "x = a < /a??b/.source;\n", "x = a > /a??b/.source;\n",
                     "switch (s) { case /a??b/.source: }\n", "x = typeof /a??b/;\n"):
            self.assertEqual(self.drafted(text), [], text)
        self.assertEqual(self.drafted("const j = <b>{a?.c}</b>;\n", "src/j.tsx"), [(1, "const j = <b>{a.c}</b>;")])

    def test_a_backtick_in_a_regular_expression_does_not_turn_the_file_inside_out(self):
        text = 'const f = (s) => /`/.test(s);\nconst m = "`";\nconst n = a?.b;\nconst t = `x ?? y`;\n'
        self.assertEqual(self.drafted(text), [(3, "const n = a.b;")])

    def test_a_file_that_cannot_be_read_is_left_alone(self):
        for text, path in (("const a = <p>Press ` to open</p>;\nconst s = `x ?? y`;\n", "src/a.tsx"),
                           ("const a = <p>`</p>;\nconst s = `x ?? y`;\n", "src/b.tsx"),
                           ("const a = <p>Press ` to open</p>;\nconst s = ` ${q} x ?? y`;\n", "src/c.tsx"),
                           ("if (x) /`/.test(s);\nconst s = ` x ?? y`;\n", "src/d.ts"),
                           ("const s = a?.b;\n/* never closed\n", "src/e.ts"),
                           ("const s = a?.b;\nconst t = `never closed\n", "src/f.ts")):
            self.assertEqual(self.drafted(text, path), [], text)

    def test_each_refusal_of_the_mask_stands_alone(self):
        for text, path in (("const s = tag`a`b;\nconst a = c?.d;\n", "src/g.ts"),
                           ("const a = <p>Run `npm` now</p>;\nconst b = c?.d;\n", "src/h.tsx"),
                           ("const a = <p>\n  `npm`\n</p>;\nconst b = c?.d;\n", "src/i.tsx"),
                           ("const a = <br >`x`;\nconst b = c?.d;\n", "src/k.tsx"),
                           ("const a = b?.c;\nconst s = `${x;\n", "src/l.ts")):
            self.assertEqual(self.drafted(text, path), [], text)

    def test_a_closing_tag_is_not_read_as_a_regular_expression(self):
        self.assertEqual(self.drafted("const j = <b>x</b> ?? <i>y</i>;\n", "src/m.tsx"),
                         [(1, "const j = <b>x</b> || <i>y</i>;")])

    def test_a_line_with_an_unclosed_quote_is_left_alone(self):
        text = "const a = <p>Don't {x?.y}</p>;\nconst b = z?.w;\n"
        self.assertEqual(self.drafted(text, "src/a.tsx"), [(2, "const b = z.w;")])

    def test_typeof_undefined_is_mutated_the_other_way(self):
        text = ('if (typeof w === "undefined") return;\nif (typeof w !== \'undefined\' && go) return;\n'
                'if (typeof w == "string") return;\n')
        self.assertEqual(self.drafted(text), [(1, "if (false) return;"), (2, "if (true && go) return;"),
                                              (3, "if (true) return;")])

    def test_a_check_that_is_not_a_whole_operand_is_left_alone(self):
        for text in ("f(x != null === y);\n", "const n = a === x != null;\n", "const n = a >= x != null;\n"):
            self.assertEqual(self.drafted(text), [], text)

    def test_await_using_is_left_alone(self):
        self.assertEqual(self.drafted("await using r = open();\n"), [])

    def test_an_object_in_a_template_substitution_does_not_end_it(self):
        self.assertEqual(self.drafted("const s = `${f({ a: 1 }) ?? b} c ?? d`;\n"),
                         [(1, "const s = `${f({ a: 1 }) || b} c ?? d`;")])

    def test_a_file_reached_through_a_link_out_of_the_repo_gets_no_operator(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "m.ts"), "w") as fh:
            fh.write(TS)
        os.symlink(outside, os.path.join(self.repo, "linked"))
        with open(self.diff, "w") as fh:
            fh.write(whole_file_diff("linked/m.ts", TS))
        r = self.no_model()
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertFalse(os.path.exists(self.out))

    def test_a_diff_that_does_not_match_the_file_gets_no_operator(self):
        self.ts()
        with open(self.diff, "w") as fh:
            fh.write(whole_file_diff("src/m.ts", TS.replace("user?.name", "user?.nick")))
        r = self.no_model()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.after(), MUTANTS[1:])

    def test_an_operator_mutate_check_refuses_is_not_written(self):
        self.ts()
        mut = self.script("mutate-fake", '#!/bin/sh\ncase "$2" in */fixed.json) echo "1/4 BAD x"; for i in 2 3 4; do '
                          'echo "$i/4 OK x"; done; exit 2;; esac\nexec "$REAL_MUTATE" "$@"\n')
        r = self.run_it(ask=False, env={"MUTATION_PROPOSE_MUTATE": mut,
                                        "REAL_MUTATE": os.path.join(ROOT, "bin", "mutate")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.batch()), 3)

    def test_at_most_40_operator_candidates_are_checked(self):
        self.assertEqual(len(self.drafted("".join("o%d?.x();\n" % i for i in range(45)))), 40)

    def test_with_cmd_the_batch_stays_within_the_18_of_limits(self):
        self.shared(25, 0)
        r = self.no_model("--max", "30", *self.CMD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.batch()), 18)

    def test_the_model_is_read_only_up_to_its_share(self):
        self.shared(10, 10)
        self.reply(self.models(10))
        self.assertEqual(self.summary(self.run_it("--max", "8"))["asked"], 4)

    def test_the_operators_take_turns(self):
        self.ts("".join("o%d?.x();\n" % i for i in range(10)) + "await go();\n")
        r = self.no_model("--max", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(e["label"] for e in self.batch()), ["?. to .", "drop await"])

    def test_a_cap_of_1_is_the_models(self):
        self.shared(3, 1)
        self.reply(self.models(1))
        r = self.run_it("--max", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.split(), (0, 1))

    def test_a_draft_left_out_beside_an_operator_is_listed_and_not_logged_ok(self):
        self.ts()
        self.reply([{"file": "src/m.ts", "old": "user?.name", "new": "user"},
                    {"file": "src/m.ts", "old": "return saved;", "new": "return null;"}])
        log = os.path.join(self.tmp.name, "log.jsonl")
        r = self.run_it("--max", "8", "--log", log, *self.CMD)
        self.assertEqual([x["index"] for x in self.summary(r)["rejected"]], [1])
        with open(log) as fh:
            self.assertEqual([json.loads(x)["outcome"] for x in fh], ["ok"])


if __name__ == "__main__":
    unittest.main()
