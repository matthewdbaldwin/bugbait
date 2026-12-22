"""docs/examples/judge-seed.jsonl, the public labelled set judge-score is measured on, is well formed and still matches the code."""
import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SeedSet(unittest.TestCase):
    def test_the_seed_set_is_well_formed(self):
        path = os.path.join(ROOT, "docs", "examples", "judge-seed.jsonl")
        rows = [json.loads(ln) for ln in open(path, encoding="utf-8") if ln.strip()]
        self.assertGreaterEqual(len(rows), 40)
        counts = {k: sum(r["label"] == k for r in rows) for k in ("equivalent", "killed", "accepted")}
        self.assertGreaterEqual(counts["equivalent"], 15)
        self.assertEqual(sum(counts.values()), len(rows))
        for r in rows:
            self.assertEqual(sorted(r), ["context", "file", "label", "new", "old"])
            with open(os.path.join(ROOT, r["file"]), encoding="utf-8") as fh:
                self.assertEqual(fh.read().count(r["old"]), 1, r["old"])


if __name__ == "__main__":
    unittest.main()
