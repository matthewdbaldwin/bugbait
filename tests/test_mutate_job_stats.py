"""Tests for `mutate-job stats`: batches by box and by bounce reason, read from the result files under the jobs folder.

It reports and judges one number: of the batches that tried a mutation box, how many ran here instead."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOB = os.path.join(HERE, "bin", "mutate-job")
DAY = 86400


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = os.path.join(self.tmp.name, "jobs")
        os.makedirs(self.jobs)
        self.n = 0

    def job(self, result, age_days=0.0, started=True):
        """One job folder: job.json with its start time (unless STARTED is false) and result.json holding RESULT (a dict, or raw text)."""
        self.n += 1
        d = os.path.join(self.jobs, f"j-{self.n}")
        os.makedirs(d)
        when = time.time() - age_days * DAY
        with open(os.path.join(d, "job.json"), "w") as fh:
            json.dump({"id": f"j-{self.n}", **({"started": when} if started else {})}, fh)
        path = os.path.join(d, "result.json")
        with open(path, "w") as fh:
            fh.write(result if isinstance(result, str) else json.dumps(result))
        os.utime(path, (when, when))
        return d

    def many(self, n, result, **kw):
        for _ in range(n):
            self.job(result, **kw)

    def stats(self, *args, jobs=None):
        env = {**os.environ, "MUTATE_JOB_DIR": jobs or self.jobs}
        return subprocess.run([sys.executable, JOB, "stats", *args], env=env, text=True, capture_output=True, timeout=60)

    def data(self, *args):
        r = self.stats("--json", *args)
        return r, json.loads(r.stdout)


ON_BOX = {"ranOn": "mutbox", "box": "second-worker"}
BOUNCED = {"ranOn": "local", "boxNote": "mutate: baseline red (exit 1): CMD fails", "bounce": "baseline-red"}
LOCAL = {"ranOn": "local"}


class Counts(Base):
    def test_batches_are_counted_by_box_and_by_bounce_reason(self):
        self.many(3, ON_BOX)
        self.many(2, {"ranOn": "mutbox", "box": "mutbox-worker"})
        self.many(2, BOUNCED)
        self.job({"ranOn": "local", "boxNote": "mutbox: could not reach a free box", "bounce": "no-free-box"})
        self.many(4, LOCAL)
        r, d = self.data()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(d["batches"], 12)
        self.assertEqual(d["triedABox"], 8)
        self.assertEqual(d["ranOnABox"], {"second-worker": 3, "mutbox-worker": 2})
        self.assertEqual(d["bounced"], {"baseline-red": 2, "no-free-box": 1})
        self.assertEqual(d["local"], 4)
        self.assertEqual(d["bouncedPct"], 37.5)

    def test_the_text_report_names_each_box_and_each_reason(self):
        self.many(3, ON_BOX)
        self.many(1, BOUNCED)
        r = self.stats()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("4 batches in the last 7 days; 4 tried a box", r.stdout)
        self.assertIn("ran on a box: 3 (second-worker 3)", r.stdout)
        self.assertIn("bounced: 1 of 4, 25.0% (baseline-red 1)", r.stdout)
        self.assertIn("too few to judge", r.stdout)

    def test_a_box_run_with_no_name_is_counted_as_unnamed(self):
        """A result written before the box was named."""
        self.many(2, {"ranOn": "mutbox"})
        self.assertEqual(self.data()[1]["ranOnABox"], {"unnamed": 2})

    def test_a_batch_whose_box_was_skipped_never_tried_one(self):
        self.job({"ranOn": "local", "boxNote": "mutbox skipped: no host for `ssh mutbox-worker` (x does not resolve: y); ran here."})
        d = self.data()[1]
        self.assertEqual((d["triedABox"], d["local"], d["bounced"]), (0, 1, {}))

    def test_a_job_that_died_is_counted_apart(self):
        self.job({"ranOn": None, "problem": "job died"})
        d = self.data()[1]
        self.assertEqual((d["batches"], d["died"], d["triedABox"], d["local"]), (1, 1, 0, 0))

    def test_the_median_queue_time_is_of_the_batches_that_queued(self):
        for s in (10, 30, 200):
            self.job({**LOCAL, "queuedS": s})
        self.job(LOCAL)
        d = self.data()[1]
        self.assertEqual((d["queued"], d["queuedMedianS"]), (3, 30))
        self.assertIn("queued for the heavy lock: 3, median 30 s", self.stats().stdout)


    def test_a_bounce_is_counted_on_the_box_it_started_on(self):
        self.many(2, {**BOUNCED, "box": "mutbox-worker"})
        self.job({**BOUNCED, "box": "second-worker"})
        self.job({"ranOn": "local", "bounce": "no-free-box", "boxNote": "mutbox: no free box"})
        self.job({"ranOn": "local", "boxNote": "mutate: baseline red (exit 1): CMD fails", "box": "second-worker"})
        self.job(ON_BOX)
        d = self.data()[1]
        self.assertEqual(d["bouncedOff"], {"mutbox-worker": 2, "second-worker": 2, "unnamed": 1})
        self.assertEqual(d["ranOnABox"], {"second-worker": 1})
        self.assertIn("bounced off: mutbox-worker 2, second-worker 2, unnamed 1\n", self.stats().stdout)

    def test_an_empty_box_name_is_no_name(self):
        self.job({**BOUNCED, "box": ""})
        self.job({"ranOn": "mutbox", "box": ""})
        d = self.data()[1]
        self.assertEqual((d["bouncedOff"], d["ranOnABox"]), ({"unnamed": 1}, {"unnamed": 1}))

    def test_bounces_that_name_no_box_print_no_box_line(self):
        self.many(2, BOUNCED)
        self.assertNotIn("bounced off", self.stats().stdout)

    def test_a_died_job_is_named_in_the_text_report(self):
        self.job({"ranOn": None, "problem": "job died"})
        self.job({"problem": "reaped: its runner is gone"})
        self.assertIn("ran here without trying a box: 0; died: 2", self.stats().stdout)

    def test_fields_of_the_wrong_type_are_read_as_absent(self):
        self.job({"ranOn": "mutbox", "box": 7, "queuedS": True})
        self.job({"ranOn": "local", "bounce": ["baseline-red"], "boxNote": {"x": 1}, "queuedS": float("nan")})
        r, d = self.data()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((d["ranOnABox"], d["bounced"], d["local"], d["queued"], d["queuedMedianS"]), ({"unnamed": 1}, {}, 1, 0, None))


class OlderResults(Base):
    def test_an_older_bounce_is_read_from_its_box_note(self):
        self.job({"ranOn": "local", "boxNote": "...x\nmutate: baseline red (exit 1): CMD [cd web && npx vitest] fails"})
        self.job({"ranOn": "local", "boxNote": "mutbox: busy\nmutate: CMD [npx jest] could not run (exit 127)"})
        d = self.data()[1]
        self.assertEqual(d["bounced"], {"baseline-red": 1, "cannot-run": 1})
        self.assertEqual(d["reasonFromBoxNote"], 2)

    def test_an_older_bounce_whose_note_matches_no_rule_is_unknown(self):
        self.job({"ranOn": "local", "boxNote": "sh: 1: vitest: not found"})
        d = self.data()[1]
        self.assertEqual(d["bounced"], {"unknown": 1})
        self.assertIn("unknown 1", self.stats().stdout)

    def test_a_newer_bounce_keeps_its_own_reason_whatever_the_note_says(self):
        self.job({"ranOn": "local", "boxNote": "mutate: baseline red (exit 1)", "bounce": "other"})
        d = self.data()[1]
        self.assertEqual((d["bounced"], d["reasonFromBoxNote"]), ({"other": 1}, 0))


class Window(Base):
    def test_only_the_last_seven_days_are_counted(self):
        self.job(ON_BOX, age_days=1)
        self.job(ON_BOX, age_days=8)
        self.assertEqual(self.data()[1]["batches"], 1)

    def test_since_sets_the_window(self):
        self.job(ON_BOX, age_days=1)
        self.job(ON_BOX, age_days=8)
        r, d = self.data("--since", "30")
        self.assertEqual((d["batches"], d["sinceDays"]), (2, 30))
        self.assertIn("2 batches in the last 30 days", self.stats("--since", "30").stdout)
        self.assertEqual(self.data("--since", "0.5")[1]["batches"], 0)

    def test_a_result_with_no_start_time_is_dated_by_its_file(self):
        self.job(ON_BOX, age_days=1, started=False)
        self.job(ON_BOX, age_days=9, started=False)
        d = self.data()[1]
        self.assertEqual((d["batches"], d["datedByMtime"]), (1, 1))
        self.assertIn("1 results dated by mtime", self.stats().stdout)

    def test_a_start_time_that_is_no_past_moment_is_dated_by_the_file(self):
        for started in (True, "yesterday", float("nan"), time.time() + 30 * DAY):
            d = self.job(ON_BOX, age_days=9)
            with open(os.path.join(d, "job.json"), "w") as fh:
                json.dump({"started": started}, fh)
        for text in ("[1]", "{not json"):
            new = self.job(ON_BOX, age_days=1)
            with open(os.path.join(new, "job.json"), "w") as fh:
                fh.write(text)
        d = self.data()[1]
        self.assertEqual((d["batches"], d["datedByMtime"], d["unreadable"]), (2, 2, 0))

    def test_an_unreadable_result_is_skipped_and_counted(self):
        self.job(ON_BOX)
        self.job('{"ranOn": "mutb')
        self.job("[1, 2]")
        folder = os.path.join(self.job(ON_BOX), "result.json")      # a folder where the file should be
        os.remove(folder)
        os.makedirs(folder)
        with open(os.path.join(self.job(ON_BOX), "result.json"), "wb") as fh:
            fh.write(b'{"ranOn": "\xff"}')
        r, d = self.data()
        self.assertEqual((r.returncode, d["batches"], d["unreadable"]), (0, 1, 4), r.stderr)
        self.assertIn("4 results unreadable", self.stats().stdout)

    def test_what_is_not_a_job_folder_is_passed_over(self):
        self.job(ON_BOX)
        with open(os.path.join(self.jobs, "stray.lock"), "w") as fh:
            fh.write("x")
        with open(os.path.join(self.jobs, "j-file"), "w") as fh:
            fh.write("x")
        os.makedirs(os.path.join(self.jobs, "other"))
        with open(os.path.join(self.jobs, "other", "result.json"), "w") as fh:
            json.dump(ON_BOX, fh)
        r, d = self.data()
        self.assertEqual((r.returncode, d["batches"], d["unreadable"]), (0, 1, 0), r.stderr)

    def test_a_file_where_the_jobs_folder_should_be_is_no_jobs(self):
        path = os.path.join(self.tmp.name, "a-file")
        with open(path, "w") as fh:
            fh.write("x")
        r = self.stats(jobs=path)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "no jobs"))

    def test_json_says_whether_there_is_a_jobs_folder(self):
        self.assertIs(self.data()[1]["jobsFolder"], True)
        r = self.stats("--json", jobs=os.path.join(self.tmp.name, "nowhere"))
        self.assertEqual((r.returncode, json.loads(r.stdout)["jobsFolder"]), (0, False))

    def test_a_job_with_no_result_yet_is_not_a_batch(self):
        self.job(ON_BOX)
        os.remove(os.path.join(self.job(ON_BOX), "result.json"))
        d = self.data()[1]
        self.assertEqual((d["batches"], d["unreadable"]), (1, 0))

    def test_a_missing_jobs_folder_is_no_jobs(self):
        r = self.stats(jobs=os.path.join(self.tmp.name, "nowhere"))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "no jobs"))
        r = self.stats("--json", jobs=os.path.join(self.tmp.name, "nowhere"))
        self.assertEqual((r.returncode, json.loads(r.stdout)["batches"]), (0, 0))


class Verdict(Base):
    def test_over_the_threshold_is_exit_1(self):
        self.many(7, ON_BOX)
        self.many(3, BOUNCED)      # 30% of 10
        r, d = self.data()
        self.assertEqual((r.returncode, d["verdict"]), (1, "breach"))
        r = self.stats()
        self.assertEqual(r.returncode, 1)
        self.assertIn("BREACH: 30.0% of the batches that tried a box bounced, over 20%", r.stdout)

    def test_at_the_threshold_is_not_over_it(self):
        self.many(8, ON_BOX)
        self.many(2, BOUNCED)      # 20% of 10
        r, d = self.data()
        self.assertEqual((r.returncode, d["verdict"]), (0, "ok"))

    def test_fewer_than_ten_that_tried_a_box_is_too_few_to_judge(self):
        self.many(9, BOUNCED)
        self.many(30, LOCAL)       # these tried no box: they do not make it ten
        r, d = self.data()
        self.assertEqual((r.returncode, d["verdict"]), (0, "too few to judge"))

    def test_max_bounce_sets_the_threshold(self):
        self.many(7, ON_BOX)
        self.many(3, BOUNCED)
        self.assertEqual(self.stats("--max-bounce", "30").returncode, 0)
        r = self.stats("--max-bounce", "29.9")
        self.assertEqual(r.returncode, 1)
        self.assertIn("over 29.9%", r.stdout)

    def test_a_bad_flag_is_exit_2_never_1(self):
        self.many(7, ON_BOX)
        self.many(3, BOUNCED)
        for args in (["--since"], ["--since", "x"], ["--since", "-1"], ["--max-bounce", "many"], ["--max-bounce", "101"],
                     ["--max-bounce", "nan"], ["--since", "inf"], ["--nope"], ["extra"]):
            r = self.stats(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("mutate-job: stats", r.stderr)
            self.assertEqual(r.stdout, "")

    def test_the_verdict_is_of_the_exact_share_and_the_breach_line_shows_it_over_the_limit(self):
        self.many(323, ON_BOX)
        self.many(81, BOUNCED)      # 20.0495%: rounds to 20.0, and is over 20
        r, d = self.data()
        self.assertEqual((r.returncode, d["bouncedPct"], d["verdict"]), (1, 20.0, "breach"))
        r = self.stats()
        self.assertEqual(r.returncode, 1)
        self.assertIn("BREACH: 20.05% of the batches that tried a box bounced, over 20%\n", r.stdout)

    def test_one_bounce_is_over_a_limit_of_zero_however_many_ran(self):
        self.many(2500, ON_BOX)
        self.job(BOUNCED)
        r = self.stats("--max-bounce", "0")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("BREACH: 0.04% ", r.stdout)

    def test_a_failure_nobody_foresaw_is_exit_2_never_1(self):
        loader = importlib.machinery.SourceFileLoader("mutate_job_stats", JOB)
        spec = importlib.util.spec_from_loader("mutate_job_stats", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        def boom(*_):
            raise RuntimeError("boom")
        mod.stats_of = boom
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(mod.main(["stats"]), 2)
        self.assertIn("mutate-job: stats: RuntimeError: boom", err.getvalue())

    def test_an_unreadable_jobs_folder_is_exit_2_never_1(self):
        self.many(7, ON_BOX)
        self.many(3, BOUNCED)
        os.chmod(self.jobs, 0)
        self.addCleanup(os.chmod, self.jobs, 0o700)
        if os.access(self.jobs, os.R_OK):
            self.skipTest("runs as a user no mode stops")
        r = self.stats()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("cannot read the jobs folder", r.stderr)

    def test_a_job_folder_that_cannot_be_entered_is_counted_as_unreadable(self):
        self.job(ON_BOX)
        shut = self.job(BOUNCED)
        os.chmod(shut, 0)
        self.addCleanup(os.chmod, shut, 0o700)
        if os.access(shut, os.X_OK):
            self.skipTest("runs as a user no mode stops")
        r, d = self.data()
        self.assertEqual((r.returncode, d["batches"], d["unreadable"]), (0, 1, 1), r.stderr)


if __name__ == "__main__":
    unittest.main()
