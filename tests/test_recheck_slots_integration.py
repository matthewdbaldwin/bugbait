"""Remote re-check slots that hang, are interrupted or are too slow for the limit. No real host is contacted."""
import os
import signal
import subprocess
import sys
import time
import unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # test_recheck_slots, beside this file
import test_recheck_slots as slots  # noqa: E402


class SlowSlots(slots.Base):
    def hung(self):
        """A host that never answers: its transport records its pid and sleeps."""
        script = os.path.join(self.tmp.name, "hung.sh")
        with open(script, "w") as fh:
            fh.write(f"echo $$ > {self.tmp.name}/pid\nexec sleep 60\n")
        return f"sh {script} x"

    def pid(self):
        with open(os.path.join(self.tmp.name, "pid")) as fh:
            return int(fh.read())

    def assert_gone(self, pid):
        for _ in range(100):
            try:
                with open(f"/proc/{pid}/stat") as fh:
                    if fh.read().rsplit(")", 1)[1].split()[0] == "Z":
                        return
            except FileNotFoundError:
                return
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
        self.fail("the transport is still running")

    def test_a_hung_box_is_stopped_and_its_slice_run_here(self):
        es = self.entries()
        r = self.mutate(es, self.hung(), env={"MUTATE_RECHECK_SLOT_WAIT": "2"})
        self.assertIn("failed (it took too long); its 2 mutations are run again here", r.stderr)
        self.assert_local_answer(r, es)
        self.assert_gone(self.pid())

    def test_a_signal_stops_a_slot_and_its_transport(self):
        seen, here, pid = (os.path.join(self.tmp.name, n) for n in ("seen", "here", "pid"))
        # entry 0 is run here: the second time (alone, beside the slot) it says so and waits
        es = self.entries(e0=f"if grep -q LINE0 code.txt; then if test -e {seen}; then touch {here}; sleep 60; fi; touch {seen}; fi")
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            slots.json.dump(es, fh)
        p = subprocess.Popen([sys.executable, slots.MUTATE, "--isolate", "--shards", "2", "--batch", spec], cwd=self.repo,
                             env={**os.environ, "MUTATE_RECHECK_HOSTS": self.hung()}, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.addCleanup(p.kill)
        end = time.monotonic() + 120
        while not (os.path.exists(here) and os.path.exists(pid) and os.path.getsize(pid)):
            self.assertLess(time.monotonic(), end, "the re-check never had both its local run and its slot going")
            time.sleep(0.05)
        p.terminate()
        self.assertEqual(p.wait(timeout=60), 130)
        self.assert_gone(self.pid())
        self.assertEqual(self.git("worktree", "list").count("\n"), 1)

    def test_a_box_slower_than_the_limit_does_not_get_a_longer_one(self):
        es = self.entries(e1=f"{slots.ON_BOX} sleep 3;; esac")
        r = self.mutate(es, self.box(), flags=("--shards", "2", "--timeout", "1"))
        self.assertIn("re-check slot", r.stderr)
        self.assert_local_answer(r, es)

    def test_a_timeout_only_a_box_saw_is_run_again_here(self):
        es = self.entries(e1=f"{slots.ON_BOX} if grep -q LINE1 code.txt; then sleep 8; fi;; esac")
        r = self.mutate(es, self.box(), flags=("--shards", "2", "--timeout", "2"))
        self.assertIn("2/6 SURVIVED [e1] code.txt: 'line1' -> 'LINE1'\n", r.stdout, r.stderr)
        self.assertEqual(r.returncode, 1)

    def test_a_timeout_a_box_repeated_is_recorded_here(self):
        es = self.entries(e1="if grep -q LINE1 code.txt; then sleep 8; fi")
        cache = os.path.join(self.tmp.name, "cache")
        baselines = slots.json.dumps([[["sh", "-c", e["cmd"]], 1.0] for e in es])
        r = self.mutate(es, self.box(), flags=("--shards", "2", "--timeout", "2"),
                        env={"MUTATE_VERDICT_CACHE": cache, "MUTATE_BASELINES": baselines})
        self.assertIn(1, self.judged_on_a_box(), r.stderr)
        self.assertIn("2/6 UNRESOLVED [e1]", r.stdout, r.stderr)
        records = []
        for name in os.listdir(cache):
            with open(os.path.join(cache, name)) as fh:
                records.append(slots.json.load(fh)["kind"])
        self.assertEqual(records.count("TIMEOUT"), 1, records)

    def test_a_hung_box_is_not_waited_on_for_hours_when_there_is_no_limit(self):
        shim = os.path.join(self.tmp.name, "quick.py")      # mutate with a margin of 1 s in place of its 600
        with open(shim, "w") as fh:
            fh.write("import importlib.machinery, importlib.util, sys\n"
                     f"loader = importlib.machinery.SourceFileLoader('m', {slots.MUTATE!r})\n"
                     "m = importlib.util.module_from_spec(importlib.util.spec_from_loader('m', loader))\n"
                     "loader.exec_module(m)\n"
                     f"m.__file__ = {slots.MUTATE!r}\n"
                     "m._SLOT_MARGIN_S = 1\n"
                     "sys.exit(m.run(sys.argv[1:]))\n")
        spec = os.path.join(self.tmp.name, "b.json")
        with open(spec, "w") as fh:
            slots.json.dump(self.entries(), fh)
        r = subprocess.run([sys.executable, "-B", shim, "--isolate", "--shards", "2", "--batch", spec], cwd=self.repo, capture_output=True,
                           text=True, timeout=40, env={**os.environ, "MUTATE_RECHECK_HOSTS": self.hung()})
        self.assertIn("failed (it took too long)", r.stderr)
        self.assert_gone(self.pid())

    def test_a_slot_still_going_when_the_run_stops_is_stopped_too(self):
        seen, pid = os.path.join(self.tmp.name, "seen"), os.path.join(self.tmp.name, "pid")
        # entry 0 is run here: the second time (alone) it waits for the slot's transport, then leaves its file unrestorable
        es = self.entries(e0=f"if grep -q LINE0 code.txt; then if test -e {seen}; then while ! test -s {pid}; do sleep 0.05; done; "
                             f"rm code.txt; mkdir code.txt; fi; touch {seen}; fi")
        started = time.monotonic()
        r = self.mutate(es, self.hung())
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertLess(time.monotonic() - started, 20)      # not the 30 s it would give a child that was left to finish
        self.assert_gone(self.pid())


if __name__ == "__main__":
    unittest.main()
