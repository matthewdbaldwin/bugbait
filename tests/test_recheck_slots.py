"""The serial re-check of `mutate --shards` split over remote slots (MUTATE_RECHECK_HOSTS). No real host is contacted:
a "box" is `mutbox worker` started on this machine as the transport, or a script that answers as a lying box would."""
import glob
import json
import os
import subprocess
import sys
import tempfile
import unittest
os.environ["MUTATE_FREE_CORES"] = "64"      # shard counts must not depend on how busy this machine is
os.environ["MUTBOX_ALLOW_OTHER_HOME"] = "1"
os.environ.pop("MUTATE_RECHECK_HOSTS", None)      # these tests name their own boxes, never the caller's
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()  # an inherited GIT_DIR would send this module's git into that repo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MUTATE = os.path.join(ROOT, "bin", "mutate")
MUTBOX = os.path.join(ROOT, "bin", "mutbox")
JOB = os.path.join(ROOT, "bin", "mutate-job")
ON_BOX = 'case "$HOME" in */jobs/*)'      # a box job's HOME is its job folder

# A box that answers as it is told: argv[1] is how, the rest is what `mutbox run` appends to a transport. It reads the
# stream as a worker does, then claims every mutation CAUGHT, each time breaking one rule of a trustworthy answer.
LIAR = r'''
import io, json, sys, tarfile
how = sys.argv[1]
with tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read()), mode="r|") as tar:
    for m in tar:
        if m.name == ".mutbox-request.json":
            request = json.load(tar.extractfile(m))
batch, token = request["batch"], request.get("token", "")
ids = [e["id"] for e in batch]
if how == "other-id":
    ids = ["x" + str(i) for i in ids]
if how == "swapped-ids":
    ids = ids[::-1]
lines = [f"{n}/{len(batch)} CAUGHT [{i}] {e['file']}: {e['old']!r} -> {e['new']!r} (exit 1)" for n, (i, e) in enumerate(zip(ids, batch), 1)]
if how == "short":
    lines = lines[:-1]
summary = f"{len(lines)} caught, 0 survived, 0 not run"
if how == "long":
    lines.append(lines[-1])      # two lines for one id, the summary still counting the mutations
if how == "not-judged":
    lines = [l.replace(" CAUGHT ", " FLAKY ").removesuffix(" (exit 1)") for l in lines]
if how == "wrong-summary":
    summary = f"0 caught, {len(lines)} survived, 0 not run"
print("mutbox: job started")
print("\n".join(lines + [summary]))
if how != "no-done-line":
    print("mutate: worker done " + ("0" * 32 if how == "wrong-token" else token))
if how == "not-utf8":
    sys.stdout.flush()
    sys.stdout.buffer.write(bytes([255, 254, 10]))
    sys.stderr.buffer.write(bytes([255, 10]))
    sys.stdout.flush()
if how == "after-done":
    print("one more line")
sys.exit(3 if how == "exit-3" else 1 if how == "exit-1" else 0)
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        self.log = os.path.join(self.tmp.name, "ran.log")
        os.makedirs(self.repo)
        self.git("init", "-q")
        self.write("code.txt", "".join(f"line{i}\n" for i in range(8)))
        self.git("add", "code.txt")
        self.git("commit", "-q", "-m", "one")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout

    def write(self, rel, text):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def entries(self, **cmds):
        """Six mutations on lines 0-5. 0-3 survive and are the re-check's four; 4 and 5 are caught in their shard. Each run
        of a changed line is logged with its HOME. CMDS e1="..." replaces what entry 1's command does after the log."""
        out = []
        for i in range(6):
            then = cmds.get(f"e{i}", "true" if i < 4 else f"grep -q 'line{i}' code.txt")
            cmd = f'if grep -q LINE{i} code.txt; then echo "{i} $HOME" >> {self.log}; fi; {then}'
            out.append({"file": "code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": cmd, "id": f"e{i}"})
        return out

    def box(self, name="box"):
        """A host list entry that is this machine's `mutbox worker`, with its own state folder."""
        return f"env MUTBOX_STATE={os.path.join(self.tmp.name, name)} {sys.executable} {MUTBOX} worker"

    def liar(self, how):
        path = os.path.join(self.tmp.name, "liar.py")
        with open(path, "w") as fh:
            fh.write(LIAR)
        return f"{sys.executable} {path} {how}"

    def mutate(self, entries, *hosts, flags=("--shards", "2"), cwd=None, env=None):
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump(entries, fh)
        e = {**{k: v for k, v in os.environ.items() if k not in ("MUTBOX_TRANSPORT", "MUTBOX_HOSTS", "MUTBOX_WORKER")}, **(env or {})}
        if hosts:
            e["MUTATE_RECHECK_HOSTS"] = ",".join(hosts)
        return subprocess.run([sys.executable, MUTATE, "--isolate", *flags, "--batch", spec], cwd=cwd or self.repo,
                              text=True, capture_output=True, timeout=120, env=e)

    def judged_on_a_box(self):
        """The entries whose changed line a box job ran."""
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return sorted(int(l.split()[0]) for l in fh if "/jobs/" in l)

    def ran_here(self, entry):
        """How often ENTRY's changed line ran on this machine."""
        with open(self.log) as fh:
            return sum(l.split()[0] == str(entry) and "/jobs/" not in l for l in fh)

    def assert_local_answer(self, r, entries):
        """R says what a run with no hosts says."""
        plain = self.mutate(entries)
        self.assertEqual((r.returncode, r.stdout), (plain.returncode, plain.stdout), r.stderr)


class RemoteSlots(Base):
    def test_a_box_judges_every_second_entry_and_the_output_is_the_local_runs(self):
        es = self.entries()
        r = self.mutate(es, self.box())
        self.assertEqual(self.judged_on_a_box(), [1, 3], r.stderr)
        self.assertNotIn("re-check slot", r.stderr)
        self.assert_local_answer(r, es)
        self.assertEqual(r.stdout.splitlines()[-1], "2 caught, 4 survived, 0 not run")

    def test_a_catch_only_a_box_saw_is_run_again_here(self):
        es = self.entries(e1=f"{ON_BOX} ! grep -q LINE1 code.txt;; esac")
        es[1]["label"], es[3]["label"] = "the second", "the fourth"
        r = self.mutate(es, self.box())
        self.assertIn("2/6 SURVIVED [e1 the second] code.txt: 'line1' -> 'LINE1'\n", r.stdout, r.stderr)
        self.assertEqual(self.ran_here(1), 2)      # its shard and, after the box's CAUGHT, alone
        self.assertEqual(self.ran_here(3), 1)      # the box's SURVIVED stands
        self.assert_local_answer(r, es)

    def test_a_box_that_answers_caught_for_everything_is_not_believed(self):
        es = self.entries()
        r = self.mutate(es, self.liar("well-formed"))
        self.assertNotIn("re-check slot", r.stderr)      # nothing to find fault with in the answer itself
        self.assert_local_answer(r, es)
        self.assertEqual(r.stdout.splitlines()[-1], "2 caught, 4 survived, 0 not run")

    def test_a_box_catch_does_not_stand_when_the_run_here_cannot_happen(self):
        seen, red = os.path.join(self.tmp.name, "seen"), os.path.join(self.tmp.name, "red")
        # entry 0's second run (alone, after the shards) turns entry 1's baseline red for the rerun of the box's CAUGHTs
        es = self.entries(e0=f"if grep -q LINE0 code.txt; then if test -e {seen}; then touch {red}; fi; touch {seen}; fi",
                          e1=f"test ! -e {red}")
        r = self.mutate(es, self.liar("well-formed"))
        self.assertIn("2/6 SURVIVED [e1] code.txt: 'line1' -> 'LINE1'\n", r.stdout, r.stderr)
        self.assertIn("the serial re-check of 2 mutations could not run", r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "2 caught, 4 survived, 0 not run")

    def test_two_boxes_take_a_slice_each(self):
        es = self.entries()
        r = self.mutate(es, self.box("a"), self.box("b"))
        self.assertEqual(self.judged_on_a_box(), [1, 2], r.stderr)
        self.assert_local_answer(r, es)

    def test_a_host_listed_twice_is_one_slot(self):
        r = self.mutate(self.entries(), self.box("a"), self.box("a"))
        self.assertEqual(self.judged_on_a_box(), [1, 3], r.stderr)
        self.assertNotIn("re-check slot", r.stderr)

    def test_a_transport_set_for_whole_batches_does_not_replace_the_listed_host(self):
        r = self.mutate_with_transport("false")
        self.assertEqual(self.judged_on_a_box(), [1, 3], r.stderr)

    def mutate_with_transport(self, transport):
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump(self.entries(), fh)
        return subprocess.run([sys.executable, MUTATE, "--isolate", "--shards", "2", "--batch", spec], cwd=self.repo, capture_output=True,
                              text=True, timeout=120, env={**os.environ, "MUTBOX_TRANSPORT": transport, "MUTATE_RECHECK_HOSTS": self.box()})

    def test_the_suite_is_not_given_the_host_list(self):
        es = self.entries(e4='test -z "$MUTATE_RECHECK_HOSTS" && grep -q line4 code.txt')
        r = self.mutate(es, self.box())
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1:]), (1, ["2 caught, 4 survived, 0 not run"]), r.stdout + r.stderr)

    def test_the_box_gets_the_snapshot_not_the_live_tree(self):
        live = os.path.join(self.repo, "code.txt")
        es = self.entries(e1="! grep -q LIVE code.txt", e4=f"echo LIVE >> {live}; grep -q line4 code.txt")
        r = self.mutate(es, self.box())
        self.assertEqual(self.judged_on_a_box(), [1, 3], r.stderr)      # a LIVE line there would be a red baseline
        self.assertNotIn("re-check slot", r.stderr)

    def test_a_commit_made_during_the_run_does_not_reach_the_box(self):
        commit = f"echo LIVE >> {self.repo}/code.txt; git -C {self.repo} -c user.name=t -c user.email=t@t commit -qam two || true"
        es = self.entries(e1="! grep -q LIVE code.txt", e4=f"{commit}; grep -q line4 code.txt")
        r = self.mutate(es, self.box())
        self.assertEqual(self.judged_on_a_box(), [1, 3], r.stderr)
        self.assertNotIn("re-check slot", r.stderr)

    def test_edits_untracked_files_and_node_modules_reach_the_box(self):
        self.write(".gitignore", "node_modules/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        self.write("node_modules/dep/index.js", "x\n")
        self.write("new.txt", "fresh\n")
        self.write("code.txt", "".join(f"line{i}\n" for i in range(8)) + "extra\n")
        es = self.entries(e0="grep -q extra code.txt && grep -q fresh new.txt && test -f node_modules/dep/index.js")
        r = self.mutate(es, self.box())
        self.assertEqual(self.judged_on_a_box(), [1, 3], r.stderr)
        self.assertNotIn("re-check slot", r.stderr)

    def test_a_nested_node_modules_reaches_the_box_from_a_tree_with_no_top_one(self):
        """A slot's tree is a copy with nothing git ignores in it: mutbox is told where the nested ones are."""
        self.write(".gitignore", "node_modules/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        self.write("web/node_modules/dep/index.js", "x\n")
        need = "test -f web/node_modules/dep/index.js"
        r = self.mutate(self.entries(e1=need, e3=need), self.box())
        self.assertEqual(self.judged_on_a_box(), [1, 3], r.stderr)
        self.assertRegex(r.stdout, r"SURVIVED \[e1\]")
        self.assertRegex(r.stdout, r"SURVIVED \[e3\]")

    def test_the_box_gets_the_alone_limit_in_whole_seconds_and_no_shards(self):
        args = os.path.join(self.tmp.name, "args")
        script = os.path.join(self.tmp.name, "t.sh")
        with open(script, "w") as fh:
            fh.write(f'echo "$@" > {args}\nexec {self.box()} "$@"\n')
        r = self.mutate(self.entries(), f"sh {script} worker", flags=("--shards", "2", "--timeout", "90", "--recheck-timeout", "30.2"))
        with open(args) as fh:
            self.assertEqual(fh.read(), "worker --timeout 31\n", r.stderr)

    def test_a_box_stores_no_verdict(self):
        cache = os.path.join(self.tmp.name, "cache")
        r = self.mutate(self.entries(), self.box(), env={"MUTATE_VERDICT_CACHE": cache})
        self.assertEqual(self.judged_on_a_box(), [1, 3], r.stderr)
        survived = 0
        for path in glob.glob(f"{cache}/*.json"):
            with open(path) as fh:
                survived += '"SURVIVED"' in fh.read()
        self.assertEqual(survived, 2)      # entries 0 and 2, run here

    def test_an_absolute_path_is_judged_here(self):
        es = self.entries()
        es[1]["file"] = os.path.join(self.repo, "code.txt")
        r = self.mutate(es, self.box())
        self.assertEqual(self.judged_on_a_box(), [3], r.stderr)
        self.assertNotIn("re-check slot", r.stderr)
        [sent] = glob.glob(f"{self.tmp.name}/box/jobs/*/batch.json")      # what the box was sent stays for a day
        with open(sent) as fh:
            self.assertEqual([e["old"] for e in json.load(fh)], ["line3"])
        # the lines name each run's own copy of that file, so only the verdicts are compared
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (1, "2 caught, 4 survived, 0 not run"), r.stdout)

    def test_no_slot_from_a_subdirectory(self):
        self.write("sub/kept.txt", "x\n")
        self.git("add", "sub")
        self.git("commit", "-q", "-m", "sub")
        es = [{"file": "../code.txt", "old": f"line{i}", "new": f"LINE{i}", "cmd": "true"} for i in range(4)]
        r = self.mutate(es, self.box(), cwd=os.path.join(self.repo, "sub"))
        self.assertIn("mutate: no remote re-check slot: ", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "box")))
        self.assertEqual(r.stdout.splitlines()[-1], "0 caught, 4 survived, 0 not run", r.stderr)

    def test_no_slot_when_the_box_cannot_be_given_the_coverage_flags(self):
        r = self.mutate(self.entries(), self.box(), flags=("--shards", "2", "--no-coverage-map"))
        self.assertEqual(self.judged_on_a_box(), [], r.stderr)


class BoxWords(Base):
    def test_a_box_cannot_drive_the_terminal(self):
        script = os.path.join(self.tmp.name, "noisy.sh")
        with open(script, "w") as fh:
            fh.write("printf '\\033[31mboom\\007\\n' >&2; exit 2\n")
        r = self.mutate(self.entries(), f"sh {script} x")
        self.assertIn("?[31mboom?", r.stderr)
        self.assertNotIn("\x1b", r.stderr)


class NodeModules(Base):
    def test_a_linked_node_modules_gets_no_slot(self):
        self.write(".gitignore", "node_modules\n")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        os.symlink(".", os.path.join(self.repo, "node_modules"))      # followed, it is the whole tree, .git and all
        r = self.mutate(self.entries(), self.box())
        self.assertIn("mutate: no remote re-check slot: node_modules is a symbolic link", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "box")))

    def test_mutbox_sends_only_a_real_directory_of_that_name(self):
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump(self.entries(), fh)
        other = os.path.join(self.tmp.name, "other")
        linked = os.path.join(other, "node_modules")
        os.makedirs(os.path.join(other, "secrets"))
        os.symlink("secrets", linked)
        sent = os.path.join(self.tmp.name, "sent")
        for given in (linked, os.path.join(other, "secrets"), self.repo, os.path.join(other, "missing", "node_modules")):
            r = subprocess.run([sys.executable, MUTBOX, "run", "--node-modules", given, spec], cwd=self.repo, capture_output=True,
                               text=True, timeout=60, env={**os.environ, "MUTBOX_TRANSPORT": f"tee {sent}"})
            self.assertEqual(r.returncode, 2, given)
            self.assertIn("--node-modules wants a directory named node_modules, not a link to one", r.stderr)
            self.assertFalse(os.path.exists(sent), given)


class FailedSlots(Base):
    """A slot that fails in any way has its slice run here, and nothing it said is used."""

    def check(self, host, entries=None):
        es = entries or self.entries()
        r = self.mutate(es, host)
        self.assertRegex(r.stderr, r"(?m)^mutate: re-check slot .* failed \(.*\); its 2 mutations are run again here$")
        self.assert_local_answer(r, es)
        self.assertEqual(r.stdout.splitlines()[-1], "2 caught, 4 survived, 0 not run")

    def test_unreachable(self):
        self.check("sh -c 'exit 255' x")

    def test_busy(self):
        self.check("sh -c 'exit 75' x")

    def test_refused_by_a_red_baseline_on_the_box(self):
        self.check(self.box(), self.entries(e1=f"{ON_BOX} exit 1;; esac"))

    def test_a_mutation_the_box_could_not_run(self):
        self.check(self.box(), self.entries(e1=f"{ON_BOX} if grep -q LINE1 code.txt; then exit 127; fi;; esac"))

    def test_an_answer_with_no_done_line(self):
        self.check(self.liar("no-done-line"))

    def test_a_done_line_with_another_token(self):
        self.check(self.liar("wrong-token"))

    def test_a_line_after_the_done_line(self):
        self.check(self.liar("after-done"))

    def test_a_line_that_is_neither_caught_nor_survived(self):
        self.check(self.liar("not-judged"))

    def test_bytes_that_are_not_text(self):
        self.check(self.liar("not-utf8"))

    def test_too_few_lines(self):
        self.check(self.liar("short"))

    def test_too_many_lines(self):
        self.check(self.liar("long"))

    def test_an_id_that_was_not_sent(self):
        self.check(self.liar("other-id"))

    def test_ids_on_the_wrong_mutations(self):
        self.check(self.liar("swapped-ids"))

    def test_a_summary_that_does_not_count_the_lines(self):
        self.check(self.liar("wrong-summary"))

    def test_an_exit_code_that_does_not_go_with_the_lines(self):
        self.check(self.liar("exit-1"))

    def test_an_exit_code_of_an_unfinished_run(self):
        self.check(self.liar("exit-3"))


class Token(Base):
    """`mutbox run` hands a caller's token to the box's mutate, and the box keeps it off its disk."""

    def run_box(self, env):
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            json.dump([{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": 'test -z "$MUTBOX_JOB_TOKEN$MUTATE_SHARD_ROLE" && ! grep -rqE "(ab){16}" "$HOME"'}], fh)
        e = {**os.environ, "MUTBOX_TRANSPORT": self.box(), **env}
        return subprocess.run([sys.executable, MUTBOX, "run", spec], cwd=self.repo, env=e, capture_output=True, text=True, timeout=60)

    def test_the_done_line_ends_the_answer(self):
        r = self.run_box({"MUTBOX_JOB_TOKEN": "ab" * 16})
        self.assertIn("0 caught, 1 survived, 0 not run", r.stdout, r.stderr)      # baseline green: no file holds the token
        self.assertEqual(r.stdout.splitlines()[-1], "mutate: worker done " + "ab" * 16, r.stdout + r.stderr)

    def test_no_done_line_without_a_token(self):
        r = self.run_box({})
        self.assertNotIn("worker done", r.stdout, r.stderr)

    def test_a_token_that_is_not_one_is_refused(self):
        r = self.run_box({"MUTBOX_JOB_TOKEN": "x\ny"})
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)


class Gate(Base):
    def gate(self, mutbox):
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:      # e4's baseline is red in a suite that can see the host list
            json.dump(self.entries(e4='test -z "$MUTATE_RECHECK_HOSTS" && grep -q line4 code.txt'), fh)
        env = {**{k: v for k, v in os.environ.items() if k not in ("MUTBOX_WORKER", "HEAVY_LOCK_HELD", "MUTBOX_TRANSPORT", "MUTBOX_HOSTS")},
               "MUTATE_JOB_DIR": os.path.join(self.tmp.name, "jobs"), "HEAVY_LOCK": "off", "MUTATE_JOB_MUTBOX": mutbox,
               "MUTBOX_HOSTS": "sh -c 'exit 255' x", "MUTATE_JOB_POLL": "0.05", "MUTATE_RECHECK_HOSTS": self.box()}
        r = subprocess.run([sys.executable, JOB, "gate", spec, "--shards", "2"], cwd=self.repo, env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(json.loads(r.stdout.splitlines()[-1])["survived"], 4, r.stdout + r.stderr)

    def test_a_run_here_uses_the_slots(self):
        unreachable = os.path.join(self.tmp.name, "mutbox")      # the whole-batch box cannot be reached, so the gate runs here
        with open(unreachable, "w") as fh:
            fh.write("#!/bin/sh\nexit 2\n")
        os.chmod(unreachable, 0o755)
        self.gate(unreachable)
        self.assertEqual(self.judged_on_a_box(), [1, 3])

    def test_mutbox_off_keeps_the_recheck_here(self):
        self.gate("off")
        self.assertEqual(self.judged_on_a_box(), [])


if __name__ == "__main__":
    unittest.main()
