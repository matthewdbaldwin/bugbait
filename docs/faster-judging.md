# Judging each mutant with only the tests that reach its line

`mutate --batch` already records which test files ran each source line and
judges a mutant with those files only (`--no-coverage-map` turns that off).
`--per-test` narrows it further: the map records single tests (a pytest node
id, a unittest test id), so a mutation runs only the tests that ran its line,
in the order the whole run ran them.

    mutate --per-test --timeout T --batch SPEC.json -- python3 -m pytest -x -q tests

Without the flag the selection is by test file, as before. One thing differs
without the flag: `python3 -m unittest` with `-f -b -c -v -q` (or the long forms)
and `pytest` with `--noconftest` or `--doctest-modules` now keep the map where
they used to run the whole command, so those commands can judge a mutant
differently than before (it reads NO-COVERAGE when no test ran its line). None
of the commands in the table below use them, so they cannot explain any
difference measured here.

## What it costs and what it saves

2183 rule mutants over 14 real source files from four public projects
(boltons, tomli, packaging and bugbait itself). One `mutate --batch` per file,
the test command wrapped as `sh -c "python -m pytest -x -q TESTS"`, a timeout of
max(20, 4 x the baseline run), 2 to 4 runs at once on a shared box. Three modes:

- whole suite: `mutate --no-coverage-map --timeout T --batch SPEC -- ...`
- by test file, the default: `mutate --timeout T --batch SPEC -- ...`
- by test: `mutate --per-test --timeout T --batch SPEC -- ...`

The seconds are the wall time of each `mutate --batch`, including mutate's own
work: the baseline run, the traced run and the extra run of the unchanged tree
after each CAUGHT.

| file | mutants | whole suite (s) | by test file (s) | by test (s) |
|---|---:|---:|---:|---:|
| bugbait generate | 276 | 3583.9 | 3539.1 | 1636.4 |
| bugbait judge | 86 | 3906.1 | 3719.9 | 1645.0 |
| bugbait limits | 183 | 506.2 | 529.2 | 383.2 |
| packaging version | 109 | 2582.3 | 2526.7 | 1460.9 |

Measured with the same setup on those four files: the default by-test-file
selection saves almost nothing on them (the suites are one or two big files that
all reach the code), while `--per-test` takes about 0.42 to 0.76 of the whole-suite time (0.46, 0.42, 0.76 and 0.57 on generate, judge, limits and version; 0.46, 0.44, 0.72 and 0.58 against the default). The
other ten files were timed in two modes only (whole suite and by test):

| file | mutants | whole suite (s) | by test (s) |
|---|---:|---:|---:|
| boltons iterutils | 288 | 673.6 | 564.6 |
| boltons statsutils | 162 | 232.1 | 171.0 |
| boltons strutils | 284 | 449.1 | 398.9 |
| boltons timeutils | 128 | 212.5 | 185.9 |
| bugbait module_timings | 98 | 204.4 | 210.6 |
| packaging markers | 64 | 298.6 | 189.0 |
| packaging specifiers | 166 | 527.0 | 370.9 |
| packaging utils | 32 | 78.5 | 64.6 |
| tomli _parser | 292 | 827.0 | 838.0 |
| tomli _re | 15 | 49.2 | 35.4 |

Over all 14 files the whole-suite total is 14130 s and the by-test total is
8155 s (0.58). That ratio compares by-test with the whole suite, not with the
default: on the files with a large suite the default is no better than the
whole suite (above), on the others it was not timed, so the gain over today's
default is not measured for them. Files whose tests nearly all reach the mutated
code (tomli `_parser`, bugbait `module_timings`) gain nothing.

## Verdicts

Of the 2183 mutants, 9 were CAUGHT by the whole suite and read SURVIVED with
`--per-test` (none went the other way). They are in two groups:

- 6 in bugbait `judge` are caught only by a test that reads the source file as
  text and checks it against a data file. That test never runs the mutated
  line, so no coverage selection finds it: the default by-test-file selection
  also reads these 6 as SURVIVED (checked on the same run).
- 3 in bugbait `limits` are caught by a text check (1) and by tests that run
  `mutate` in a child python with `PYTHONPATH` dropped (2), so the child's run of
  the line is not traced. The default by-test-file selection catches all 3
  (checked), because those tests sit in files that also hold tests that do reach
  the line. These 3 are the only changes `--per-test` adds over the default.

So the verdict changes that come from `--per-test` itself are 3 of 2183, all in
one file, and the 6 `judge` ones are a limit of coverage selection that already
exists. On the other 12 files the whole suite and `--per-test` gave identical verdicts.
The default was checked against the whole suite on generate, judge, limits and
version (0 changes except the 6 above) and not on the other ten files.

The 9 mutants (ids are positions in the 2183-entry rule list, line numbers are
in the bugbait checkout the experiment judged, an older copy of this repo):

| file | id | line | OLD | NEW | caught by |
|---|---:|---:|---|---|---|
| bugbait/judge.py | 22 | 97 | `0` | `1` | seed-set text check |
| bugbait/judge.py | 23 | 98 | `0` | `1` | seed-set text check |
| bugbait/judge.py | 38 | 120 | `len(s) <= CLIP` | `len(s) < CLIP` | seed-set text check |
| bugbait/judge.py | 44 | 150 | `k": False` | `k": True` | seed-set text check |
| bugbait/judge.py | 45 | 150 | `0` | `1` | seed-set text check |
| bugbait/judge.py | 55 | 176 | `200` | `201` | seed-set text check |
| bugbait/limits.py | 3 | 11 | `, 0` | `, 1` | regex check over the source |
| bugbait/limits.py | 177 | 214 | `1` | `2` | tests that run mutate in a child |
| bugbait/limits.py | 181 | 215 | ` (m.cmd or cmd` | ` (m.cmd and cmd` | tests that run mutate in a child |

NO-COVERAGE mutants (a line no test ran) are counted as survived in every mode
and are not among the 9.

## Not measured

- Timings are single runs on a shared machine with other work running; the
  load varied.
- Selection by test file (the default) was timed on four of the 14 files, not on all.
- Each mutant has one verdict per mode; a flaky test could account for a
  difference that is not reproducible. The 9 were reproduced by hand.
- Mutant timeouts were not re-checked between modes.
- Python 3.12 only; jest and vitest selection is unchanged.
