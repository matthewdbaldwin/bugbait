"""The worker's node_modules cache: a folder npm installed is keyed by its hidden lockfile and its place in the
tree, sent once, and hard-linked into later jobs."""
import contextlib
import errno
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_mutbox import MUTBOX, MutboxBase  # noqa: E402  (its import sets the env pins these tests need)

MARK = "a-dependency-file-that-is-only-in-node-modules"

# The box's worker with its stream recorded, attempt by attempt: the stream is read to its end even when the worker has
# already answered and gone, so the record is what the client wrote.
RECORDER = """import os, subprocess, sys
rec = {rec!r}
n = len([f for f in os.listdir(rec) if f.endswith(".tar")])
p = subprocess.Popen([sys.executable, {mutbox!r}, *sys.argv[1:]], stdin=subprocess.PIPE)
alive = True
with open(os.path.join(rec, "%02d.tar" % n), "wb") as out:
    for chunk in iter(lambda: sys.stdin.buffer.read1(65536), b""):
        out.write(chunk)
        if alive:
            try:
                p.stdin.write(chunk)
                p.stdin.flush()
            except BrokenPipeError:
                alive = False
try:
    p.stdin.close()
except BrokenPipeError:
    pass
sys.exit(p.wait())
"""

# A box that answers what the test says, one answer per attempt: {{"rc": N, "err": TEXT, "before": PYTHON}}.
SCRIPTED = """import json, os, subprocess, sys
rec, answers = {rec!r}, {answers!r}
n = len([f for f in os.listdir(rec) if f.endswith(".tar")])
with open(os.path.join(rec, "%02d.tar" % n), "wb") as out:
    out.write(sys.stdin.buffer.read())
answer = answers[n]
exec(answer.get("before", ""))
if answer.get("real"):
    with open(os.path.join(rec, "%02d.tar" % n), "rb") as fh:
        sys.exit(subprocess.run([sys.executable, {mutbox!r}, *sys.argv[1:]], stdin=fh).returncode)
sys.stderr.write(answer.get("err", ""))
sys.exit(answer["rc"])
"""


def load():
    loader = importlib.machinery.SourceFileLoader("mutbox_modules_script", MUTBOX)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("mutbox_modules_script", loader))
    loader.exec_module(mod)
    return mod


def snapshot(folder):
    """{relative path: contents, or "-> target" of a link} of everything under FOLDER."""
    got = {}
    for top, dirs, files in os.walk(folder):
        for name in dirs + files:
            path = os.path.join(top, name)
            if os.path.islink(path):
                got[os.path.relpath(path, folder)] = "-> " + os.readlink(path)
            elif os.path.isfile(path):
                with open(path) as fh:
                    got[os.path.relpath(path, folder)] = fh.read()
    return got


def key_of(rel, lock, schema=None):
    return hashlib.sha256("\0".join([rel, lock, *([] if schema is None else [schema])]).encode()).hexdigest()


class ModulesBase(MutboxBase):
    def setUp(self):
        super().setUp()
        floor = mock.patch.dict(os.environ, {"MUTBOX_MIN_FREE_GB": "0"})      # not this machine's free disk
        floor.start()
        self.addCleanup(floor.stop)
        self.rec = os.path.join(self.tmp.name, "rec")
        os.makedirs(self.rec)
        self.write(".gitignore", "node_modules\n")
        self.modules = os.path.join(self.state, "modules")

    def install(self, rel="node_modules", lock='{"v": 1}', body=MARK):
        """A node_modules folder as npm leaves it: a package, and the hidden lockfile when LOCK is not None."""
        self.write(f"{rel}/dep/index.js", body)
        if lock is not None:
            self.write(f"{rel}/.package-lock.json", lock)

    def one(self, cmd="grep -q line0 code.txt"):
        """A batch of one mutant that CMD catches when node_modules reached the job."""
        return [{"file": "code.txt", "old": "line0", "new": "LINE0", "cmd": cmd, "id": "e0"}]

    def needs(self, *rels):
        return self.one(" && ".join([f"grep -q {MARK} {r}/dep/index.js" for r in rels] + ["grep -q line0 code.txt"]))

    def transport(self, template=RECORDER, name="box.py", **kw):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w") as fh:
            fh.write(template.format(mutbox=MUTBOX, **{"rec": self.rec, **kw}))
        return f"{sys.executable} {path} worker"

    def recorded(self, entries, *flags, env=None):
        for f in os.listdir(self.rec):
            os.remove(os.path.join(self.rec, f))
        return self.box(entries, *flags, env={"MUTBOX_TRANSPORT": self.transport(), **(env or {})})

    def scripted(self, entries, *answers):
        t = self.transport(SCRIPTED, "scripted.py", answers=list(answers))
        return self.box(entries, env={"MUTBOX_TRANSPORT": t})

    def attempts(self):
        """The member names of each attempt's stream."""
        out = []
        for f in sorted(os.listdir(self.rec)):
            with tarfile.open(os.path.join(self.rec, f), "r:") as tar:
                out.append(tar.getnames())
        return out

    def request(self, n):
        with tarfile.open(os.path.join(self.rec, "%02d.tar" % n), "r:") as tar:
            return json.load(tar.extractfile(".mutbox-request.json"))

    def keys(self):
        """The kept folders' names: what is in modules/ but for the cache's own folders, which start with a dot."""
        return sorted(n for n in os.listdir(self.modules) if not n.startswith("."))

    def assert_caught(self, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def bytes_of(self, names, rel):
        return [n for n in names if n == rel or n.startswith(rel + "/")]

    def job_tree(self):
        jobs = os.path.join(self.state, "jobs")
        trees = [os.path.join(jobs, n, "tree") for n in os.listdir(jobs)]
        (tree,) = [t for t in trees if os.path.isdir(t)]
        return tree


class SentOnce(ModulesBase):
    def test_a_second_run_sends_no_node_modules_bytes_and_the_job_tree_has_the_same_files(self):
        self.install()
        self.install("web/node_modules", body=MARK + "-web")
        os.symlink("dep", os.path.join(self.repo, "node_modules", "alias"))
        es = self.needs("node_modules", "web/node_modules")
        r = self.recorded(es)
        self.assert_caught(r)
        first = self.attempts()
        self.assertEqual(len(first), 2, r.stderr)
        self.assertEqual(self.bytes_of(first[0], "node_modules") + self.bytes_of(first[0], "web/node_modules"), [])
        self.assertIn("web/node_modules/dep/index.js", first[1])
        self.assertIn("mutbox: sent node_modules again: node_modules\n", r.stderr)
        self.assertIn("mutbox: sent node_modules again: web/node_modules\n", r.stderr)

        r = self.recorded(es, env={"MUTBOX_KEEP_TREE": "1"})
        self.assert_caught(r)
        (only,) = self.attempts()
        self.assertEqual([n for n in only if "node_modules" in n], [])
        self.assertNotIn("sent node_modules again", r.stderr)
        for rel in ("node_modules", "web/node_modules"):
            self.assertEqual(snapshot(os.path.join(self.job_tree(), rel)), snapshot(os.path.join(self.repo, rel)), rel)

    def test_a_link_into_a_kept_folder_that_git_does_not_ignore_arrives_on_every_run(self):
        self.install()
        self.write("web/app.js", "x")
        self.git("add", "web/app.js")      # with no tracked file git lists web/ whole, and the link is sent once
        os.symlink("../node_modules", os.path.join(self.repo, "web", "node_modules"))      # "node_modules" ignores it too:
        self.write(".gitignore", "node_modules/\n")                                         # this pattern is for folders only
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.rec}):      # not this machine's global ignore file
            for run in (1, 2):
                self.assert_caught(self.recorded(self.needs("web/node_modules")))

    def test_the_request_lists_each_keyed_folder_by_path_and_lockfile_hash(self):
        self.install(lock="root-lock")
        self.install("web/node_modules", lock="web-lock")
        self.assert_caught(self.recorded(self.needs("node_modules")))
        self.assertEqual([(m["path"], m["key"]) for m in self.request(0)["modules"]],
                         [("node_modules", key_of("node_modules", "root-lock")),
                          ("web/node_modules", key_of("web/node_modules", "web-lock"))])
        self.assertEqual(self.keys(),
                         sorted([key_of("node_modules", "root-lock"), key_of("web/node_modules", "web-lock")]))

    def test_a_changed_hidden_lockfile_sends_that_folder_again_and_no_other(self):
        self.install()
        self.install("web/node_modules")
        es = self.needs("node_modules", "web/node_modules")
        self.assert_caught(self.recorded(es))
        self.write("web/node_modules/.package-lock.json", '{"v": 2}')
        r = self.recorded(es)
        self.assert_caught(r)
        first, second = self.attempts()
        self.assertIn("web/node_modules/dep/index.js", second)
        self.assertEqual(self.bytes_of(second, "node_modules"), [])
        self.assertIn("sent node_modules again: web/node_modules\n", r.stderr)
        self.assertNotIn("sent node_modules again: node_modules\n", r.stderr)

    def test_a_changed_generated_prisma_schema_sends_the_folder_again(self):
        self.install()
        self.write("node_modules/.prisma/client/schema.prisma", "model A {}")
        es = self.needs("node_modules")
        self.assert_caught(self.recorded(es))
        self.assertEqual(self.keys(), [key_of("node_modules", '{"v": 1}', "model A {}")])
        self.write("node_modules/.prisma/client/schema.prisma", "model B {}")
        r = self.recorded(es)
        self.assert_caught(r)
        self.assertIn("sent node_modules again: node_modules\n", r.stderr)
        self.assertIn("node_modules/.prisma/client/schema.prisma", self.attempts()[1])

    def test_an_evicted_copy_is_sent_again_in_the_same_run(self):
        self.install()
        es = self.needs("node_modules")
        self.assert_caught(self.recorded(es))
        shutil.rmtree(self.modules)
        self.assert_caught(self.recorded(es))
        first, second = self.attempts()
        self.assertEqual(self.bytes_of(first, "node_modules"), [])
        self.assertIn("node_modules/dep/index.js", second)

    def test_a_folder_with_no_hidden_lockfile_is_sent_whole_every_time_and_not_kept(self):
        self.install(lock=None)
        for _ in range(2):
            r = self.recorded(self.needs("node_modules"))
            self.assert_caught(r)
            (only,) = self.attempts()
            self.assertIn("node_modules/dep/index.js", only)
            self.assertNotIn("sent node_modules", r.stderr)
        self.assertFalse(os.path.isdir(self.modules) and os.listdir(self.modules))

    def test_no_modules_cache_sends_everything_whole(self):
        self.install()
        self.assert_caught(self.recorded(self.needs("node_modules")))
        self.write("node_modules/dep/index.js", MARK + " patched by hand")
        es = self.one("grep -q 'patched by hand' node_modules/dep/index.js && grep -q line0 code.txt")
        self.assertEqual(self.recorded(es).returncode, 2)      # the same lockfile: the box's older copy is used
        self.assert_caught(self.recorded(es, "--no-modules-cache"))
        (only,) = self.attempts()
        self.assertIn("node_modules/dep/index.js", only)
        self.assertEqual(self.request(0).get("modules", []), [])

    def test_node_modules_from_another_folder_is_keyed_as_the_trees_own(self):
        loose = os.path.join(self.tmp.name, "loose", "node_modules")
        os.makedirs(os.path.join(loose, "dep"))
        for name, text in (("dep/index.js", MARK), (".package-lock.json", "loose-lock")):
            with open(os.path.join(loose, name), "w") as fh:
                fh.write(text)
        self.assert_caught(self.recorded(self.needs("node_modules"), "--node-modules", loose))
        self.assertEqual(self.keys(), [key_of("node_modules", "loose-lock")])

    def test_nested_from_is_where_the_nested_folder_is_hashed_and_sent_from(self):
        self.install("web/node_modules", lock="web-lock")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        copy = os.path.join(self.tmp.name, "copy")
        subprocess.run(["git", "clone", "-q", self.repo, copy], check=True)
        top, self.repo = self.repo, copy
        for _ in range(2):
            self.assert_caught(self.recorded(self.needs("web/node_modules"), "--nested-from", top))
        self.assertEqual(self.keys(), [key_of("web/node_modules", "web-lock")])
        self.assertEqual(len(self.attempts()), 1)

    def test_a_workspace_link_out_of_node_modules_still_arrives(self):
        self.install()
        self.write("packages/own/index.js", "o\n")
        os.symlink("../packages/own", os.path.join(self.repo, "node_modules", "own"))
        es = self.one("test -f node_modules/own/index.js && grep -q line0 code.txt")
        for _ in range(2):
            self.assert_caught(self.recorded(es))

    def test_a_hard_link_between_two_folders_does_not_stop_the_store(self):
        self.install()
        self.install("web/node_modules")
        os.remove(os.path.join(self.repo, "web/node_modules/dep/index.js"))
        os.link(os.path.join(self.repo, "node_modules/dep/index.js"), os.path.join(self.repo, "web/node_modules/dep/index.js"))
        es = self.needs("node_modules", "web/node_modules")
        self.assert_caught(self.recorded(es))
        self.write("web/node_modules/.package-lock.json", "2")      # only one of the two is sent now
        self.assert_caught(self.recorded(es))

    def test_a_hard_link_from_a_kept_folder_into_an_unkeyed_one_arrives_whole(self):
        self.install()
        self.install("web/node_modules", lock=None)
        os.remove(os.path.join(self.repo, "web/node_modules/dep/index.js"))
        os.link(os.path.join(self.repo, "node_modules/dep/index.js"), os.path.join(self.repo, "web/node_modules/dep/index.js"))
        self.assert_caught(self.recorded(self.needs("node_modules", "web/node_modules")))

    def test_the_job_has_hard_links_of_the_kept_copy_in_a_cache_only_the_worker_reads(self):
        self.install()
        self.assert_caught(self.recorded(self.needs("node_modules"), env={"MUTBOX_KEEP_TREE": "1"}))
        (key,) = self.keys()
        self.assertTrue(os.path.samefile(os.path.join(self.modules, key, "dep", "index.js"),
                                         os.path.join(self.job_tree(), "node_modules", "dep", "index.js")))
        self.assertEqual(stat.S_IMODE(os.stat(self.modules).st_mode), 0o700)
        self.assertEqual(os.listdir(os.path.join(self.modules, ".tmp")), [])


class Refusals(ModulesBase):
    """What the client does with a box that says it lacks a folder, or refuses."""

    def setUp(self):
        super().setUp()
        self.install()
        self.install("web/node_modules")

    def test_76_with_no_keys_resends_every_keyed_folder_once(self):
        r = self.scripted(self.one(), {"rc": 76}, {"rc": 0})
        self.assert_caught(r)
        first, second = self.attempts()
        self.assertIn("node_modules/dep/index.js", second)
        self.assertIn("web/node_modules/dep/index.js", second)
        self.assertEqual(r.stderr.count("sent node_modules again"), 2)

    def test_76_with_a_key_the_caller_did_not_send_resends_every_keyed_folder(self):
        err = f"mutbox: node_modules not on this box: {'0' * 64} {key_of('node_modules', chr(123) + chr(34) + 'v' + chr(34) + ': 1}')}\n"
        self.assert_caught(self.scripted(self.one(), {"rc": 76, "err": err}, {"rc": 0}))
        self.assertIn("web/node_modules/dep/index.js", self.attempts()[1])

    def test_a_second_76_is_the_box_refusing_and_exit_two(self):
        r = self.scripted(self.one(), {"rc": 76}, {"rc": 76, "err": "the box says why\n"})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(len(self.attempts()), 2)
        self.assertIn("the box says why\n", r.stderr)
        self.assertIn("mutbox: could not reach a free box: ", r.stderr)
        self.assertIn("refused the job", r.stderr)

    def test_a_refusing_box_hands_the_batch_to_the_next_one(self):
        for code in (73, 76):
            answers = [{"rc": code}] * (2 if code == 76 else 1)
            t = self.transport(SCRIPTED, "scripted.py", answers=answers)
            good = f"{sys.executable} {MUTBOX} worker"
            r = self.box(self.one(), env={"MUTBOX_TRANSPORT": "", "MUTBOX_HOSTS": f"{t},{good}"})
            self.assert_caught(r)
            self.assertIn("refused the job; trying the next box", r.stderr)
            self.assertEqual(len(self.attempts()), len(answers))
            for f in os.listdir(self.rec):
                os.remove(os.path.join(self.rec, f))

    def test_busy_or_gone_between_the_two_attempts_is_the_next_box(self):
        for code, why in ((75, "busy"), (255, "unreachable")):
            r = self.scripted(self.one(), {"rc": 76}, {"rc": code})
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn(why, r.stderr.splitlines()[-1])
            for f in os.listdir(self.rec):
                os.remove(os.path.join(self.rec, f))

    def test_a_started_job_that_ends_76_or_73_is_neither_resent_nor_refused(self):
        for code in (76, 73):
            r = self.scripted(self.one(), {"rc": code, "before": "print('mutbox: job started', flush=True)"})
            self.assertEqual(r.returncode, code, r.stderr)
            self.assertNotIn("refused the job", r.stderr)
            self.assertEqual(len(self.attempts()), 1)
            for f in os.listdir(self.rec):
                os.remove(os.path.join(self.rec, f))

    def test_with_nothing_keyed_76_and_73_are_the_jobs_own_answer(self):
        for rel in ("node_modules", "web/node_modules"):
            os.remove(os.path.join(self.repo, rel, ".package-lock.json"))
        for code in (76, 73):
            r = self.scripted(self.one(), {"rc": code})
            self.assertEqual(r.returncode, code, r.stderr)
            self.assertNotIn("refused the job", r.stderr)
            self.assertEqual(len(self.attempts()), 1)
            for f in os.listdir(self.rec):
                os.remove(os.path.join(self.rec, f))

    def test_a_folder_that_changed_since_it_was_hashed_is_sent_uncached(self):
        lock = os.path.join(self.repo, "web/node_modules/.package-lock.json")
        r = self.scripted(self.needs("node_modules", "web/node_modules"),
                          {"rc": 76, "before": f"open({lock!r}, 'w').write('changed')"}, {"rc": 0, "real": True})
        self.assert_caught(r)
        self.assertIn("mutbox: node_modules changed during the run, sent uncached: web/node_modules\n", r.stderr)
        self.assertNotIn("sent node_modules again: web/node_modules", r.stderr)
        self.assertEqual([m["path"] for m in self.request(1)["modules"]], ["node_modules"])
        self.assertEqual(self.keys(), [key_of("node_modules", '{"v": 1}')])


class WorkerCache(ModulesBase):
    """The box's side, called directly."""

    GB = 1024 ** 3

    def setUp(self):
        super().setUp()
        self.m = load()
        self.jobs = os.path.join(self.state, "jobs")
        os.makedirs(self.jobs)
        os.makedirs(self.modules)

    def folder(self, path, age_min):
        os.makedirs(path)
        t = time.time() - age_min * 60
        os.utime(path, (t, t))
        return path

    def left(self):
        return sorted(os.listdir(self.jobs)), self.keys()

    def room(self, cap, **kw):
        """make_room where every folder weighs 5 GB and the cap is CAP GB."""
        self.m.folder_size = lambda p: 5 * self.GB
        return self.m.make_room(self.jobs, disk_usage=lambda p: (100 * self.GB, 0, 50 * self.GB),
                                env={"MUTBOX_JOBS_MAX_GB": str(cap), "MUTBOX_MIN_FREE_GB": "0", "MUTBOX_JOB_ESTIMATE_GB": "0"}, **kw)

    def test_the_cache_counts_in_the_cap_and_the_copy_used_longest_ago_goes_before_any_job_folder(self):
        self.folder(os.path.join(self.jobs, "oldjob"), 500)
        self.folder(os.path.join(self.modules, "used-long-ago"), 20)
        self.folder(os.path.join(self.modules, "used-now"), 1)
        self.assertIsNone(self.room(10))
        self.assertEqual(self.left(), (["oldjob"], ["used-now"]))
        self.assertIsNone(self.room(5))
        self.assertEqual(self.left(), (["oldjob"], []))
        self.assertIsNone(self.room(4))
        self.assertEqual(self.left(), ([], []))

    def test_a_jobs_own_keys_are_not_evicted_while_it_starts(self):
        self.folder(os.path.join(self.jobs, "oldjob"), 500)
        self.folder(os.path.join(self.modules, "mine"), 20)
        self.folder(os.path.join(self.modules, "other"), 1)
        self.assertIsNone(self.room(1, hold={"mine"}))
        self.assertEqual(self.left(), ([], ["mine"]))

    def test_an_eviction_cut_off_partway_leaves_no_key_and_the_leftover_goes_at_the_next_start(self):
        entry = self.folder(os.path.join(self.modules, "k"), 1)
        with mock.patch.object(self.m.shutil, "rmtree", lambda *a, **kw: None):
            self.assertFalse(self.m.evict(entry))      # nothing was freed yet
        self.assertEqual(self.keys(), [])
        trash = os.path.join(self.modules, ".trash")
        self.assertEqual(len(os.listdir(trash)), 1)
        self.m.clean_modules(self.state)
        self.assertEqual(os.listdir(trash), [])

    def test_only_temp_folders_whose_process_is_gone_are_removed(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        tmp = os.path.join(self.modules, ".tmp")
        for name in (f"{dead.pid}-a", f"{os.getpid()}-b"):
            os.makedirs(os.path.join(tmp, name))
        self.m.clean_modules(self.state)
        self.assertEqual(os.listdir(tmp), [f"{os.getpid()}-b"])

    def test_a_store_that_loses_the_rename_is_dropped_and_the_first_copy_stays(self):
        for name, text in (("first", "1"), ("second", "2")):
            os.makedirs(os.path.join(self.tmp.name, name))
            with open(os.path.join(self.tmp.name, name, "f"), "w") as fh:
                fh.write(text)
        entry = os.path.join(self.modules, "k")
        self.m.keep_copy(os.path.join(self.tmp.name, "first"), entry)
        self.m.keep_copy(os.path.join(self.tmp.name, "second"), entry)
        self.assertEqual(snapshot(entry), {"f": "1"})
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "second")))

    def test_another_filesystem_gets_a_copy_instead_of_links(self):
        src = os.path.join(self.modules, "k")
        os.makedirs(src)
        with open(os.path.join(src, "f"), "w") as fh:
            fh.write("x")
        dst = os.path.join(self.tmp.name, "tree", "node_modules")
        os.makedirs(os.path.dirname(dst))
        self.m.same_filesystem = lambda a, b: False
        self.assertIsNone(self.m.link_tree(src, dst))
        self.assertEqual(snapshot(dst), {"f": "x"})
        self.assertFalse(os.path.samefile(os.path.join(src, "f"), os.path.join(dst, "f")))

    def test_a_job_keeps_its_files_when_the_copy_is_evicted(self):
        src = self.folder(os.path.join(self.modules, "k"), 1)
        with open(os.path.join(src, "f"), "w") as fh:
            fh.write("x")
        dst = os.path.join(self.tmp.name, "tree-nm")
        self.assertIsNone(self.m.link_tree(src, dst))
        self.assertTrue(self.m.evict(src))
        self.assertEqual(snapshot(dst), {"f": "x"})

    def stream(self, modules, members=(), end=False):
        """The stream of a job that lists MODULES, with MEMBERS (name, text), or a TarInfo for a link, after the request."""
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w|") as tar:
            request = json.dumps({"batch": self.one("true"), "cmd": None, "modules": modules}).encode()
            for member in ((".mutbox-request.json", request), *members, *(((".mutbox-end", b""),) if end else ())):
                if isinstance(member, tarfile.TarInfo):
                    tar.addfile(member)
                    continue
                name, data = member
                data = data.encode() if isinstance(data, str) else data
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return out.getvalue()

    def worker(self, stream):
        err, out = io.StringIO(), io.TextIOWrapper(io.BytesIO())
        with mock.patch.dict(os.environ, {"MUTBOX_STATE": self.state}), mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(stream))), \
                mock.patch.object(sys, "stdout", out), contextlib.redirect_stderr(err), \
                mock.patch.object(self.m.fcntl, "flock"):      # a worker's lock goes with its process; this one stays
            rc = self.m.worker([])
        out.flush()
        return rc, out.buffer.getvalue().decode(), err.getvalue()

    def test_a_missing_key_is_76_with_the_keys_before_the_job_starts(self):
        have, lacks = "a" * 64, "b" * 64
        os.makedirs(os.path.join(self.modules, have))
        rc, out, err = self.worker(self.stream([{"path": "node_modules", "key": have},
                                                {"path": "web/node_modules", "key": lacks}]))
        self.assertEqual((rc, out, err), (76, "", f"mutbox: node_modules not on this box: {lacks}\n"))
        self.assertEqual(os.listdir(self.jobs), [])

    def test_a_copy_gone_at_link_time_is_reported_missing(self):
        key = "a" * 64
        entry = os.path.join(self.modules, key)
        os.makedirs(entry)
        self.m.make_room = lambda jobs, **kw: shutil.rmtree(entry)
        rc, out, err = self.worker(self.stream([{"path": "node_modules", "key": key}]))
        self.assertEqual((rc, out, err), (76, "", f"mutbox: node_modules not on this box: {key}\n"))

    def test_a_link_that_stops_partway_is_a_refusal_before_the_job_starts(self):
        key = "a" * 64
        os.makedirs(os.path.join(self.modules, key))
        self.m.link_tree = lambda src, dst: "cp: cannot create hard link: Too many links"
        rc, out, err = self.worker(self.stream([{"path": "node_modules", "key": key}]))
        self.assertEqual((rc, out), (73, ""))
        self.assertIn("Too many links", err)

    def test_a_stream_cut_off_between_two_files_makes_no_key(self):
        key = "a" * 64
        rc, out, err = self.worker(self.stream([{"path": "node_modules", "key": key, "send": True}],
                                               members=[("node_modules/dep/a.js", "a")]))
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("the stream ended before its end mark", err)
        self.assertEqual(self.keys(), [])
        self.assertEqual(os.listdir(os.path.join(self.modules, ".tmp")), [])

    def test_a_folder_path_that_leaves_the_tree_is_refused(self):
        key = key_of("node_modules", "L")
        bad = [{"path": p, "key": key, "send": True} for p in ("../node_modules", "/tmp/node_modules",
                                                              "web/../../node_modules", "web/other")]
        bad += [{"path": "node_modules", "key": "../../jobs", "send": True}, {"path": "node_modules", "send": True}]
        for m in bad:
            rc, out, err = self.worker(self.stream([m], members=[(m["path"] + "/.package-lock.json", "L")], end=True))
            self.assertEqual((rc, out), (2, ""), m)
            self.assertIn("not a node_modules folder and its key", err, m)

    def test_modules_that_are_not_a_list_are_refused(self):
        rc, out, err = self.worker(self.stream({}, end=True))
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("modules is not a list", err)

    def test_a_folder_is_not_placed_through_a_link_that_leaves_the_tree(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside)
        first, second = "a" * 64, "b" * 64
        os.makedirs(os.path.join(self.modules, first))
        os.makedirs(os.path.join(self.modules, second))
        os.symlink(outside, os.path.join(self.modules, first, "out"))      # as a suite could have left it in the cache
        rc, out, err = self.worker(self.stream([{"path": "node_modules", "key": first},
                                                {"path": "node_modules/out/node_modules", "key": second}]))
        self.assertEqual((rc, out), (2, ""), err)
        self.assertIn("node_modules/out/node_modules leads out of the tree", err)
        self.assertEqual(os.listdir(outside), [])

    def test_nothing_in_the_stream_is_written_into_a_kept_copy(self):
        key = "a" * 64
        kept = os.path.join(self.modules, key, "dep", "index.js")
        os.makedirs(os.path.dirname(kept))

        def link(name, kind, target):
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, target
            return info

        under = "node_modules/dep/index.js"
        for members in ([(under, "other")],
                        [("/" + under, "other")],
                        [link("alias", tarfile.SYMTYPE, "node_modules/dep"), ("alias/index.js", "other")],
                        [link("alias.js", tarfile.SYMTYPE, under), ("alias.js", "other")],
                        [link("second.js", tarfile.LNKTYPE, under), ("second.js", "other")]):
            with open(kept, "w") as fh:
                fh.write("as kept")
            rc, out, err = self.worker(self.stream([{"path": "node_modules", "key": key}], members=members, end=True))
            with open(kept) as fh:
                self.assertEqual(fh.read(), "as kept", members)
            self.assertEqual((rc, out), (2, ""), members)
            self.assertIn("reaches into a kept node_modules folder", err)

    def test_a_hard_link_to_anything_but_a_file_on_disk_does_not_change_a_kept_files_mode(self):
        key, lock = "a" * 64, key_of("web/node_modules", "L")
        kept = os.path.join(self.modules, key, "dep", "index.js")
        os.makedirs(os.path.dirname(kept))

        def link(name, kind, target, mode=0o644):
            info = tarfile.TarInfo(name)
            info.type, info.linkname, info.mode = kind, target, mode
            return info

        have = {"path": "node_modules", "key": key}
        staged = {"path": "web/node_modules", "key": lock, "send": True}
        # the link's text names nothing where it stands; a copy of it higher up names the kept file
        sym, hard, under = tarfile.SYMTYPE, tarfile.LNKTYPE, "node_modules/dep/index.js"
        for modules, members, name in (
                ([have], [link("a/s", sym, under)], "a/s"),
                # this one resolves where it stands, to a file of the job's own
                ([have], [("a/node_modules/dep/index.js", "own"), link("a/s", sym, under)], "a/s"),
                # these three leave no link on disk under the name the hard link asks for
                ([have], [link(".mutbox-end", sym, under)], ".mutbox-end"),
                ([have], [("e/x", ""), ("f/x", ""), link("d", sym, "e"), link("d/s", sym, under),
                          link("d", sym, "f")], "d/s"),
                ([have, staged], [("web/node_modules/.package-lock.json", "L"),
                                  link("web/node_modules/s", sym, under)], "web/node_modules/s")):
            with open(kept, "w") as fh:
                fh.write("as kept")
            os.chmod(kept, 0o644)
            members = [*members, link("h", hard, name, 0o755)]
            rc, out, err = self.worker(self.stream(modules, members=members, end=True))
            self.assertEqual(stat.S_IMODE(os.stat(kept).st_mode), 0o644, name)
            self.assertEqual((rc, out), (2, ""), name)
            self.assertIn("is a hard link to something that is not a file on disk", err)

    def test_tarfile_never_copies_a_link_in_place_of_a_hard_link_that_fails(self):
        key = "a" * 64
        kept = os.path.join(self.modules, key, "dep", "index.js")
        os.makedirs(os.path.dirname(kept))

        def link(name, kind, target, mode=0o644):
            info = tarfile.TarInfo(name)
            info.type, info.linkname, info.mode = kind, target, mode
            return info

        sym, hard, under = tarfile.SYMTYPE, tarfile.LNKTYPE, "node_modules/dep/index.js"
        for members in (
                # the target is a directory, so the link call fails
                [link(".mutbox-end", sym, under), (".mutbox-end/x", ""), link("h", hard, ".mutbox-end", 0o755)],
                # the link's own name is taken, and the target is now a file of the job's
                [("h", ""), ("e/x", ""), ("f/s", ""), link("d", sym, "e"), link("d/s", sym, under),
                 link("d", sym, "f"), link("h", hard, "d/s", 0o755)]):
            with open(kept, "w") as fh:
                fh.write("as kept")
            os.chmod(kept, 0o644)
            self.worker(self.stream([{"path": "node_modules", "key": key}], members=members, end=True))
            self.assertEqual(stat.S_IMODE(os.stat(kept).st_mode), 0o644, members[-1].linkname)

    def test_a_hard_linked_pair_sent_twice_still_arrives(self):
        second = tarfile.TarInfo("web/b.js")
        second.type, second.linkname = tarfile.LNKTYPE, "web/a.js"
        pair = [("web/a.js", "x"), second]
        rc, out, err = self.worker(self.stream([], members=pair + pair, end=True))
        self.assertEqual(err, "")
        self.assertIn("job started", out)

    def test_room_for_a_new_copy_does_not_count_the_jobs_own_links_again(self):
        job = os.path.join(self.jobs, "this")
        os.makedirs(os.path.join(job, "tree"))
        self.m.folder_size = lambda p: 5 * self.GB
        env = {"MUTBOX_JOBS_MAX_GB": "6", "MUTBOX_MIN_FREE_GB": "0", "MUTBOX_JOB_ESTIMATE_GB": "1"}
        self.assertTrue(self.m.room_to_keep(self.jobs, job, 5 * self.GB, set(), env=env,
                                            disk_usage=lambda p: (100 * self.GB, 0, 50 * self.GB)))
        self.assertTrue(os.path.isdir(job))

    def test_a_disk_error_while_keeping_a_folder_is_exit_two_not_a_survivors_one(self):
        def full(*a):
            raise OSError(28, "No space left on device")
        self.m.keep_copy = full
        rc, out, err = self.worker(self.sent())
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("No space left on device", err)

    def test_an_eviction_that_cannot_make_its_folder_frees_nothing_and_does_not_fail(self):
        entry = self.folder(os.path.join(self.modules, "k"), 1)
        with mock.patch.object(self.m.os, "makedirs", side_effect=OSError(28, "No space left on device")):
            self.assertFalse(self.m.evict(entry))
        self.assertEqual(os.listdir(self.modules), ["k"])

    def test_health_counts_the_cache_against_the_cap(self):
        entry = os.path.join(self.modules, "k")
        os.makedirs(entry)
        with open(os.path.join(entry, "f"), "wb") as fh:
            fh.write(b"x" * 1024 * 1024)
        out = io.StringIO()
        self.assertEqual(self.m.worker_health([], env={"MUTBOX_STATE": self.state}, out=out), 0)
        self.assertGreaterEqual(json.loads(out.getvalue())["disk"]["jobs_bytes"], 1024 * 1024)


    def sent(self, lock="L", key=None, end=True):
        """The stream of a job that sends one folder, node_modules, holding LOCK and claiming KEY (by default its own)."""
        return self.stream([{"path": "node_modules", "key": key or key_of("node_modules", lock), "send": True}],
                           members=[("node_modules/.package-lock.json", lock)], end=end)

    def stop_at_link(self):
        """The job ends (73) where it would link a folder in: no batch runs."""
        self.m.link_tree = lambda src, dst: "stopped here"

    def test_a_folder_that_is_not_what_its_key_names_is_refused_and_not_kept(self):
        rc, out, err = self.worker(self.sent(key="a" * 64))
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("node_modules is not the folder its key names", err)
        self.assertEqual(self.keys(), [])

    def test_the_cache_may_be_a_mount_of_its_own(self):
        real = os.rename

        def rename(src, dst, *a, **kw):
            inside = [os.fspath(p).startswith(self.modules + os.sep) for p in (src, dst)]
            if inside[0] != inside[1]:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(src, dst, *a, **kw)

        self.stop_at_link()
        with mock.patch.object(self.m.os, "rename", rename):
            rc, _, err = self.worker(self.sent())
            self.assertEqual(rc, 73, err)
            self.assertEqual(self.keys(), [key_of("node_modules", "L")])
            self.assertTrue(self.m.evict(os.path.join(self.modules, self.keys()[0])))

    def walked(self):
        """The kept folders folder_size is asked to walk from here on."""
        got, real = [], self.m.folder_size

        def walk(path):
            if os.path.dirname(path) == self.modules:
                got.append(os.path.basename(path))
            return real(path)

        self.m.folder_size = walk
        return got

    def health(self):
        out = io.StringIO()
        self.assertEqual(self.m.worker_health([], env={"MUTBOX_STATE": self.state}, out=out), 0)
        return json.loads(out.getvalue())["disk"]["jobs_bytes"]

    def test_a_kept_folders_size_is_recorded_when_stored_and_read_after(self):
        self.stop_at_link()
        self.worker(self.sent("x" * 100000))
        (key,) = self.keys()
        size = self.m.folder_size(os.path.join(self.modules, key))
        walked = self.walked()
        self.assertGreaterEqual(self.health(), size)
        self.assertIsNone(self.m.make_room(self.jobs, env={"MUTBOX_MIN_FREE_GB": "0"}))
        self.assertEqual(walked, [])
        self.assertTrue(self.m.evict(os.path.join(self.modules, key)))
        self.assertEqual(os.listdir(os.path.join(self.modules, ".sizes")), [])

    def test_a_kept_folder_with_no_recorded_size_is_walked_once_and_health_writes_nothing(self):
        self.folder(os.path.join(self.modules, "k"), 1)
        walked = self.walked()
        self.health()
        self.assertEqual((walked, os.listdir(self.modules)), (["k"], ["k"]))
        for _ in range(2):
            self.assertIsNone(self.m.make_room(self.jobs, env={"MUTBOX_MIN_FREE_GB": "0"}))
        self.assertEqual(walked, ["k", "k"])

    def short_of_floor(self, free):
        """make_room with a floor of 10 GB, where every folder weighs 5 GB and FREE() GB are free."""
        self.m.folder_size = lambda p: 5 * self.GB
        return self.m.make_room(self.jobs, disk_usage=lambda p: (100 * self.GB, 0, free() * self.GB),
                                env={"MUTBOX_JOBS_MAX_GB": "100", "MUTBOX_MIN_FREE_GB": "10", "MUTBOX_JOB_ESTIMATE_GB": "0"})

    def test_an_eviction_that_frees_nothing_is_not_counted_as_room(self):
        job = self.folder(os.path.join(self.jobs, "old"), 500)      # holds hard links of the kept copy
        self.folder(os.path.join(self.modules, "k"), 1)
        self.assertIsNone(self.short_of_floor(lambda: 8 if os.path.isdir(job) else 13))
        self.assertEqual(self.left(), ([], []))

    def test_room_that_never_appears_refuses_the_job(self):
        self.folder(os.path.join(self.modules, "k"), 1)
        self.assertIn("refused", self.short_of_floor(lambda: 8))

    def keep(self, cap=100, floor=0, free=lambda: 50, hold=()):
        """room_to_keep for 5 GB, where every folder weighs 5 GB, with a cap and a floor in GB."""
        self.m.folder_size = lambda p: 5 * self.GB
        return self.m.room_to_keep(self.jobs, os.path.join(self.jobs, "this"), 5 * self.GB, set(hold),
                                   disk_usage=lambda p: (100 * self.GB, 0, free() * self.GB),
                                   env={"MUTBOX_JOBS_MAX_GB": str(cap), "MUTBOX_MIN_FREE_GB": str(floor),
                                        "MUTBOX_JOB_ESTIMATE_GB": "0"})

    def test_room_for_a_new_copy_never_takes_a_held_one(self):
        self.folder(os.path.join(self.modules, "mine"), 1)
        self.assertFalse(self.keep(cap=6, hold={"mine"}))
        self.assertEqual(self.keys(), ["mine"])

    def test_nothing_is_dropped_when_the_cap_could_not_be_met(self):
        self.folder(os.path.join(self.modules, "k"), 1)
        self.assertFalse(self.keep(cap=4))
        self.assertEqual(self.keys(), ["k"])

    def test_nothing_is_dropped_when_the_floor_could_not_be_met(self):
        self.folder(os.path.join(self.modules, "k"), 1)
        self.assertFalse(self.keep(floor=20, free=lambda: 8))
        self.assertEqual(self.keys(), ["k"])

    def test_a_copy_is_evicted_for_the_floor_alone(self):
        entry = self.folder(os.path.join(self.modules, "k"), 1)
        self.assertTrue(self.keep(floor=10, free=lambda: 8 if os.path.isdir(entry) else 13))
        self.assertEqual(self.keys(), [])

    def test_a_floor_still_unmet_after_the_drops_is_no_room(self):
        self.folder(os.path.join(self.modules, "k"), 1)
        self.assertFalse(self.keep(floor=10, free=lambda: 8))

    def test_a_job_does_not_evict_its_own_copy_when_it_starts(self):
        key = "a" * 64
        os.makedirs(os.path.join(self.modules, key))
        with open(os.path.join(self.modules, key, "f"), "w") as fh:
            fh.write("x")      # it weighs something, so a cap of 0 wants it gone
        self.stop_at_link()
        with mock.patch.dict(os.environ, {"MUTBOX_JOBS_MAX_GB": "0", "MUTBOX_JOB_ESTIMATE_GB": "0"}):
            rc, _, err = self.worker(self.stream([{"path": "node_modules", "key": key}]))
        self.assertEqual(rc, 73, err)

    def test_a_copy_that_is_used_is_the_last_to_be_evicted(self):
        used, other = "a" * 64, "b" * 64
        self.folder(os.path.join(self.modules, used), 500)
        self.folder(os.path.join(self.modules, other), 100)
        self.stop_at_link()
        self.worker(self.stream([{"path": "node_modules", "key": used}]))
        shutil.rmtree(os.path.join(self.modules, ".sizes"))      # the job's start recorded the real ones; room() fakes them
        self.assertIsNone(self.room(10))      # room for one copy beside that job's folder
        self.assertEqual(self.keys(), [used])

    def test_a_cp_that_fails_is_a_refusal_with_its_words(self):
        key = "a" * 64
        os.makedirs(os.path.join(self.modules, key))
        for fake in ({"return_value": subprocess.CompletedProcess([], 1, b"", b"cp: no inodes\n")},
                     {"side_effect": OSError(errno.ENOENT, "no inodes")}):
            with mock.patch.object(self.m.subprocess, "run", **fake):
                rc, out, err = self.worker(self.stream([{"path": "node_modules", "key": key}]))
            self.assertEqual((rc, out), (73, ""), err)
            self.assertIn("cannot link node_modules into the job on this box", err)
            self.assertIn("no inodes", err)

    def test_a_copy_already_gone_is_not_linked(self):
        key = "a" * 64
        entry = os.path.join(self.modules, key)
        os.makedirs(entry)
        self.m.make_room = lambda jobs, **kw: shutil.rmtree(entry)
        self.m.link_tree = mock.Mock(return_value="not to be called")
        self.assertEqual(self.worker(self.stream([{"path": "node_modules", "key": key}]))[0], 76)
        self.m.link_tree.assert_not_called()

    def test_a_copy_gone_while_it_is_linked_is_reported_missing(self):
        key = "a" * 64
        entry = os.path.join(self.modules, key)
        os.makedirs(entry)
        self.m.link_tree = lambda src, dst: shutil.rmtree(entry) or "cp: cannot stat"
        rc, _, err = self.worker(self.stream([{"path": "node_modules", "key": key}]))
        self.assertEqual((rc, err), (76, f"mutbox: node_modules not on this box: {key}\n"))

    def test_a_link_among_the_kept_folders_is_removed_and_its_target_left(self):
        target = self.folder(os.path.join(self.tmp.name, "target"), 1)
        os.symlink(target, os.path.join(self.modules, "k"))
        self.assertEqual(self.m.folders_in(self.modules), [])
        self.assertFalse(os.path.lexists(os.path.join(self.modules, "k")))
        self.assertTrue(os.path.isdir(target))


class Client(ModulesBase):
    """The caller's side, called directly."""

    def setUp(self):
        super().setUp()
        self.m = load()
        self.install()
        self.install("web/node_modules")

    def folders(self):
        return self.m.module_folders(self.repo, {"nested": ["web/node_modules"], "nested_from": self.repo})

    def test_the_last_line_of_missing_keys_is_the_one_read(self):
        modules = self.folders()
        first, last = (m["key"] for m in modules)
        said = "".join(f"{self.m.LACKS} {k}\n" for k in (first, last)).encode()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.m.resend(modules, said)[1], {last})

    def test_a_linked_node_modules_has_no_key(self):
        os.rename(os.path.join(self.repo, "node_modules"), os.path.join(self.tmp.name, "real"))
        os.symlink(os.path.join(self.tmp.name, "real"), os.path.join(self.repo, "node_modules"))
        self.assertEqual([m["key"] is None for m in self.folders()], [True, False])

    def test_a_folder_that_changes_while_it_is_sent_is_not_kept(self):
        modules = self.folders()[:1]
        real = tarfile.TarFile.add

        def add(tar, name, *a, **kw):
            real(tar, name, *a, **kw)
            if kw.get("arcname") == "node_modules":
                self.write("node_modules/.package-lock.json", "changed")

        err = io.TextIOWrapper(io.BytesIO())
        with mock.patch.dict(os.environ, {"MUTBOX_STATE": self.state}), mock.patch.object(tarfile.TarFile, "add", add), \
                contextlib.redirect_stderr(err):
            rc, started, _ = self.m.send(self.transport().split(), self.repo, [], self.one(), None, {}, modules,
                                         {modules[0]["key"]})
        err.flush()
        self.assertEqual((rc, started), (2, False))
        self.assertIn(b"mutbox: node_modules changed while it was sent, not kept: node_modules\n", err.buffer.getvalue())
        self.assertNotIn(".mutbox-end", self.attempts()[0])
        self.assertEqual(self.keys(), [])


class NoRoom(ModulesBase):
    def test_a_folder_the_cap_cannot_hold_is_used_by_the_job_and_not_kept(self):
        self.install()
        r = self.recorded(self.needs("node_modules"), env={"MUTBOX_JOBS_MAX_GB": "0", "MUTBOX_JOB_ESTIMATE_GB": "0"})
        self.assert_caught(r)
        self.assertIn("mutbox: node_modules not cached, no room: node_modules\n", r.stderr)
        self.assertEqual(self.keys(), [])

    def test_a_new_copy_evicts_an_older_one_to_make_room(self):
        self.install(body=MARK + "x" * 300000)
        env = {"MUTBOX_JOBS_MAX_GB": "0.0005", "MUTBOX_JOB_ESTIMATE_GB": "0", "MUTBOX_MIN_FREE_GB": "0"}      # one copy fits
        self.assert_caught(self.recorded(self.needs("node_modules"), env=env))
        self.write("node_modules/.package-lock.json", "2")
        r = self.recorded(self.needs("node_modules"), env=env)
        self.assert_caught(r)
        self.assertNotIn("no room", r.stderr)
        self.assertEqual(self.keys(), [key_of("node_modules", "2")])


class Bounce(unittest.TestCase):
    def test_a_box_that_refused_is_counted_as_other_not_as_no_free_box(self):
        loader = importlib.machinery.SourceFileLoader("mutate_job_script", os.path.join(os.path.dirname(MUTBOX), "mutate-job"))
        job = importlib.util.module_from_spec(importlib.util.spec_from_loader("mutate_job_script", loader))
        loader.exec_module(job)
        self.assertEqual(job.bounce_of("mutbox: could not reach a free box: `ssh -- a worker` refused the job\n"), "other")
        self.assertEqual(job.bounce_of("mutbox: could not reach a free box: `ssh -- a worker` busy\n"), "no-free-box")


if __name__ == "__main__":
    unittest.main()
