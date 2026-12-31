# Testing a whole repo, and only what changed since last time

    bugbait scan -- python3 -m pytest -q -x

One command: every Python source file in the repo is mutation-tested, and what was judged is recorded. The next run skips
each file whose inputs have not changed and prints what was recorded for it, so a run over an unchanged repo judges nothing
and does not start your test command at all. A changed file is judged alone.

## What it does

1. Lists the source files: tracked, or untracked and not ignored, Python by suffix or `#!` line. Test files (the paths
   `mutate`'s verdict cache treats as tests: under `test`, `tests`, `__tests__`, `spec`; named `test_*`, `*_test.*`, `*.test.*`,
   `*.spec.*`), `conftest.py` and runner configuration are not source. `PATH...` narrows the set; `--exclude GLOB` removes
   files (matched against the path from the repo root).
2. Runs your command once on the unchanged tree. If it fails, that is exit 2 and nothing is judged. It is skipped when every
   file has a record.
3. For each file that has no record: writes its mutants with the rules of [`mutation-generate`](generating-mutants.md), adds the
   entries `--extra BATCH.json` holds for that file (hand-written or model-drafted entries, see
   [Drafting mutants](drafting-mutants.md); a file named only there need not be Python), and runs them with `mutate --batch`,
   the timeout set to max(20, 4 x the baseline) seconds (`--timeout SECS` overrides). `--max N` takes a seeded sample of N
   rule mutants per file; `--isolate` runs in a throwaway copy of the tree.
4. Records the result in the verdict cache that `mutate-job --cache` uses (`bugbait-verdicts` in the repository's git directory;
   `--cache DIR` or `MUTATE_VERDICT_CACHE=DIR` name another). Nothing new is stored beside it but one small file per judged
   file under `files/`; each mutant's own verdict also goes in the cache as before.

Exit 0 every mutant caught, 1 a survivor (a mutant no test ran counts as one), 2 a problem. `--json` prints one line with
the same facts, per file and in total, including `judged`, `skipped` and the wall time. Survivors of a skipped file are
listed again from its record, so the exit code is the same on every run until something changes.

## Where it runs

Each file's batch goes to the mutation box (`mutbox run`) when `mutate-job where` says a batch from here would; `--local`, or
`MUTATE_JOB_MUTBOX=off`, keeps the scan on this machine. The baseline always runs here, and the per-file records are written
here either way. The box runs on a copy of the tree, sees only `PATH` and `LANG`, and keeps no per-mutant cache. When it
judges nothing (unreachable, busy, the tests red there), `scan` says so and runs the rest of the files here. A box run
past the batch's job cap (mutate-job's `MUTATE_JOB_CAP`, else its default) is stopped and treated the same way. Stopping the scan
(Ctrl-C, SIGTERM, SIGHUP) stops its box run.

Two cases differ. A box that is lost after the job started makes that file a problem: nothing is recorded and it is not
rerun here. A file the box is not sent (git-ignored, or an untracked env file, named with `--extra`) is judged here.

## What invalidates a file's record

A record is found by a hash of the following. Change any of them and the file is judged again:

| input | what changes it |
|---|---|
| the file | its path or any byte of it |
| the tests | any test file or runner configuration in the whole tree (the set `mutate`'s verdict cache hashes: test files by the rule above, `conftest.py`, `pytest.ini`, `tox.ini`, `setup.cfg`, `pyproject.toml`, `package.json`, jest/vitest/vite config), by path and content, new and deleted ones too; compiled copies under `__pycache__` do not count |
| the test command | any word of CMD, and the directory it runs from (relative to the repo root) |
| the file's `--extra` entries | an entry added, removed or edited |
| the sample | `--max` or `--seed` |
| the tool | any byte of `bin/bugbait`, `bin/mutate` or any `.py` file of the `bugbait/` package (a new release, or a new mutation rule). `bin/mutate-job`, `bin/mutbox` and the other tools are not hashed |

A changed test therefore invalidates every file: a test can change what any file's mutants do, and the cost of being wrong
is a verdict about tests that no longer exist.

`--fresh` ignores all records and also every stored mutant verdict (it gives `mutate` an empty throwaway cache), so every
file is judged from scratch; it still writes the new records. Without it, a re-judged file still reuses the stored verdict of
each mutant whose own inputs (that file, the change, the command, the tests) are unchanged.

Not in the hash, so a run does not notice them:

- **Another source file.** If `a.py` is unchanged but `b.py`, which the tests run through `a.py`, changed, `a.py` is skipped.
  Its mutants might now be caught or missed differently. Use `--fresh` before a release, or after a refactor that moves behaviour
  between files.
- The environment: Python version, installed libraries, data files outside the test directories, the clock.
- `--timeout`.
- Which files exist: a deleted file's record is simply never looked up.

A file whose run did not finish cleanly (a mutant not run, killed by the timeout, a flaky catch, a lost verdict line, or a red
baseline inside `mutate`) is reported as a problem, exit 2, and not recorded, so the next run tries it again. So is a file
whose bytes changed while the scan ran ("changed during the scan"): its verdicts are about bytes the record's hash does not
name. A record that is not of the shape `scan` writes (including malformed or absurdly nested JSON) is treated as missing and rewritten.

`BUGBAIT_SCAN_MUTATE` replaces `bin/mutate` with another program; it exists for the tests, `scan` prints a line on stderr when it is set, and it is not part of the record key.

Symbolic links are not source files. Files the tool cannot parse are reported as a problem (exit 2): leave them out with
`--exclude`. So are untracked trees git does not ignore (a virtualenv, a build directory): add them to `.gitignore` or
`--exclude 'venv/*'`.

## Timings on a real library

tomli 2.2.1 (the same checkout the [faster judging](faster-judging.md) measurements used: 4 source files, 15 tests that run in
0.5 s). The command, from the repo root, with the library's own test command:

    PYTHONPATH=src bugbait scan -- python3 -m pytest -x -q tests

| run | what | wall time | files judged / unchanged | mutants judged |
|---|---|---:|---|---:|
| 1 | first full run, empty cache | 1364.5 s | 2 / 0 (two more have no mutants) | 492 (461 caught, 31 survived) |
| 2 | again, nothing changed | 0.19 s | 0 / 4 | 0 (the same 492 and 31 survivors reported from the records; the test command was not started) |
| 3 | one function appended to `_re.py` (the other three files untouched) | 42.6 s | 1 / 3 | 26 (the 5 new ones all survived: nothing tests the added function) |

The numbers come from head 9ffc684, before later changes to `scan` (a stricter record key, validation of records, `--fresh` reading no stored verdicts); those do not alter the judged work.

Run 1 spent 1320 s on `_parser.py` (471 mutants) and 41 s on `_re.py` (21). Run 3 judged `_re.py` alone: a changed file has a
new hash, so all of its mutants run again, not only the new ones; `_parser.py` was not touched, which is where the saving is.
Rerunning `_parser.py` after a change to it costs about what run 1 spent on it.

Not measured:

- One run of each on one library, on a shared machine whose load varied; no repeat to give a spread.
- A change to a test file, to the test command or to the tool: by the rules above they judge every file again, so they cost
  what run 1 cost, but that was tested for correctness (`tests/test_scan.py`), not timed.
- A change to a file that other files import (run 3 changed a leaf), and what the stale-neighbour limit above would miss on this
  library.
- Libraries other than tomli, JavaScript or other languages (`scan` finds Python files only; `--extra` can add entries for any file),
  `--max`, `--isolate`, `--extra`, and a scan run on the mutation box (these timings are all from local runs).
- Runs 2 and 3 were each started right after the run before; a cache older than the last tool change was not tried, beyond the test.
