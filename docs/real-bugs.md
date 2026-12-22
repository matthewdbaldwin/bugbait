# Real bugs: bugbait and mutmut on BugsInPy

QuixBugs cannot say whether bugbait's rules work on code they were not tuned on: every rule gain so far was chosen after
reading QuixBugs' bugs (see [mutation-generators-comparison.md](mutation-generators-comparison.md)). This benchmark scores
the generators on real bugs from real projects, drawn by a seeded shuffle, with the rules frozen first.

    python3 benchmark/realbugs.py --workdir NEW_EMPTY_DIR --out results/ --tools-python VENV_PY --py38 PY38 \
        --model-url URL --model NAME            # or $BUGBAIT_MODEL_URL and $BUGBAIT_MODEL
    python3 benchmark/realbugs.py --render results/results.json

`--tools-python` is a Python 3.12 venv with mutmut from `benchmark/requirements.txt`; `--py38` is the Python 3.8 the
projects' tests run on (BugsInPy's bugs date from Python 3.6 to 3.8). Run it somewhere disposable: it clones third-party
projects and runs their tests and deliberately broken versions of their code.

## The bug set

[BugsInPy](https://github.com/soarsmu/BugsInPy) (pinned commit in the script): 493 real bugs in 17 Python projects, each
with the fixing commit, a patch that reverses it, and the test files that show it. It runs offline in a venv: a checkout of
the project at the fixed commit, the project's pinned requirements from PyPI, pytest. Its repository carries no licence
file and GitHub reports none, so nothing from it (patches, requirement lists) is copied into this repository; the script
reads it at run time. Each project has its own licence; none of its code is copied here either.

Left out before any bug was looked at: pandas, matplotlib, keras, spacy (compiled), ansible (large), youtube-dl (its tests
use the network). The rest (PySnooper, black, cookiecutter, fastapi, httpie, luigi, sanic, scrapy, thefuck, tornado, tqdm)
have 166 bugs whose patch changes exactly one non-test `.py` file.

## Method

1. Rules frozen: `generate.py`, `mutation-generate` and `mutation-propose` as of bugbait commit `48845c19` (main when this
   was run; they are unchanged since). This change does not touch them. The model is `qwen3.8:27b`, up to 8 drafts per
   bug, the hook's default.
2. The draw: the 166 candidates sorted, shuffled with seed 3389, taken in that order. A bug is skipped, with its reason in
   the table, when the fix is not inside one function of at most 150 lines (this covers any fix that is not inside a single
   function: two functions, a module-level change, a class body, as well as a long function), the project's tests do not run
   on the fixed version, or the patch does not reverse. A generator that crashes on a bug also skips it (selection bias
   in the tools' favour; none crashed in this run). Scoring stopped at 24 usable bugs; 14 more were skipped on the way.
3. Per bug: the fixed version of the changed file; the bug is the fixed file with BugsInPy's patch reversed; the tests are
   the bug's test files, whole. The scope is the function the fix lies in. Rules and model drafts get that function as an
   added-lines diff. mutmut mutates that function alone (put in a module of its own so a 3000-line file is not mutated),
   and the mutants are put back into the file. Each tool's list is cut to 60 by a seeded pick (it bound for mutmut on 4
   bugs and for no other tool). Every tool is told where the fix is (the function): a location oracle that a real reviewer
   would not have for a bug not yet found, so the numbers say how well each tool mutates the right function, not how well
   it picks one. Model drafts that edit a line outside that function are not judged (the same confinement as the other
   tools' mutants); that filter was added after the run, and applied to the saved drafts it drops none (143 of 143 are
   inside), so no figure here changed because of it.
4. Judging is `benchmark/quixbugs.py`'s: `verdict`, `coupling`, `canon`, the deleted-statement test and `totals` are reused
   (`compare_program` takes a baseline, a judging function and a deleted-statement function as parameters for this). Each
   mutant runs in a fresh copy of the tree under pytest with a 10 s limit for a test and a limit for the run of
   max(60 s, 4 x the baseline run). **Coupled**: some mutant fails at least one test and only tests the real bug fails.
   **Same tests**: some mutant fails exactly the bug's tests. **Real bug**: a mutant that is the bug's syntax tree.
5. Flakiness: a test counts only if it passes in 3 runs on the fixed version (a test that fails or flips there is dropped;
   the bug is skipped if none is left). A mutant is judged once, and again when it looks coupled; two different answers
   make it unstable (none were). The real bug is judged twice.
6. rules+model is the union of both lists with repeated syntax trees dropped, judged without extra runs (a mutant's result is
   shared by every list that has it), so its judging time is counted under rules and model.

## Results

24 bugs of 7 projects, seed 3389, BugsInPy 11c5f1ee, mutmut 3.10.0, pytest as pinned by each project (6.2.5 where none),
Python 3.8. Time columns come from a shared 16-core box with the 1-minute load between 4 and 30 (a run waits while it is over
24), 4 workers. Load per bug is in results.json.

## Totals over 24 bugs

| | rules | model | rules+model | mutmut |
|---|---|---|---|---|
| mutants judged | 291 | 143 | 393 | 744 |
| caught / survived / timeout | 233 / 55 / 3 | 117 / 25 / 1 | 317 / 73 / 3 | 557 / 185 / 2 |
| unstable or no verdict | 0 | 0 | 0 | 0 |
| survivor share | 18.9% | 17.5% | 18.6% | 24.9% |
| same tree as the original | 0 | 0 | 0 | 0 |
| bugs where a mutant is the real bug | 0 of 24 | 2 of 24 | 2 of 24 | 3 of 24 |
| ... or stands in for the deleted statement and fails the same tests | 1 of 24 | 3 of 24 | 3 of 24 | 6 of 24 |
| bugs with a coupled mutant | 15 of 23 | 15 of 23 | 17 of 23 | 17 of 23 |
| ... only bugs that pass some test | 14 of 22 | 14 of 22 | 16 of 22 | 16 of 22 |
| bugs with a mutant failing exactly the bug's tests | 14 of 23 | 14 of 23 | 15 of 23 | 16 of 23 |
| ... only bugs that pass some test | 13 of 22 | 13 of 22 | 14 of 22 | 15 of 22 |
| bug-failing tests that some mutant also fails | 45 of 47 | 46 of 47 | 47 of 47 | 44 of 47 |
| generation s (rules+model: both) | 5.0 | 335.9 | 340.8 | 24.7 |
| judging s (4 workers) | 348 | 144 | 0 | 559 |

## By project

| project | bugs | coupled: rules / model / rules+model / mutmut |
|---|---|---|
| black | 3 | 2 / 3 / 3 / 2 |
| cookiecutter | 1 | 0 / 0 / 0 / 0 |
| fastapi | 2 | 1 / 1 / 1 / 2 |
| luigi | 2 | 1 / 1 / 1 / 2 |
| scrapy | 5 | 2 / 2 / 3 / 2 |
| thefuck | 9 | 8 / 8 / 8 / 8 |
| tornado | 2 | 1 / 0 / 1 / 1 |

### Per bug

`bug` is lines changed / tests that fail on the bug / tests judged. Cells are rules/model/mutmut. `made` is after the cap.

| bug | function | bug | made | coupled | exact | same tests |
|---|---|---|---|---|---|---|
| tornado/4 | StaticFileHandler.get | 7 / 2 / 183 | 56/8/60 | 1/0/1 | 0/0/0 | 0/0/0 |
| thefuck/22 | SortedCorrectedCommandsSequence._realise | 3 / 1 / 7 | 4/5/25 | 0/0/0 | 0/0/0 | 0/0/0 |
| thefuck/30 | match | 4 / 20 / 80 | 5/4/11 | 1/1/1 | 0/0/0 | 1/1/1 |
| tornado/11 | HTTP1Connection._read_body | 1 / 1 / 60 | 19/6/60 | 0/0/0 | 0/0/0 | 0/0/0 |
| fastapi/10 | serialize_response | 2 / 1 / 1 | 7/8/29 | 1/3/9 | 0/0/0 | 1/3/9 |
| thefuck/32 | match | 1 / 1 / 2 | 6/5/12 | 6/5/12 | 0/0/0 | 6/5/12 |
| cookiecutter/1 | generate_context | 1 / 0 / 11 | 6/8/53 | n/a/n/a/n/a | 0/0/1 | n/a/n/a/n/a |
| thefuck/10 | get_new_command | 6 / 2 / 17 | 14/8/46 | 10/6/29 | 0/0/0 | 3/2/8 |
| scrapy/40 | PythonItemExporter._serialize_value | 4 / 1 / 70 | 5/7/12 | 1/0/0 | 0/0/0 | 1/0/0 |
| thefuck/21 | match | 5 / 1 / 7 | 9/5/12 | 2/2/2 | 0/0/0 | 2/2/2 |
| luigi/31 | CentralPlannerScheduler.get_work | 1 / 1 / 51 | 53/8/60 | 0/0/1 | 0/0/0 | 0/0/1 |
| black/20 | format_file_in_place | 2 / 1 / 39 | 10/7/34 | 2/2/1 | 0/0/0 | 2/2/1 |
| scrapy/12 | Selector.__init__ | 2 / 1 / 14 | 14/8/57 | 0/0/3 | 0/0/0 | 0/0/3 |
| thefuck/19 | get_new_command | 1 / 3 / 12 | 1/3/10 | 1/3/10 | 0/1/0 | 1/3/10 |
| scrapy/38 | _get_clickable | 1 / 1 / 122 | 17/6/60 | 0/0/0 | 0/0/0 | 0/0/0 |
| black/16 | gen_python_files_in_dir | 9 / 1 / 68 | 6/7/36 | 0/1/0 | 0/0/0 | 0/1/0 |
| black/8 | bracket_split_build_line | 8 / 1 / 94 | 26/8/58 | 2/2/4 | 0/0/0 | 2/2/4 |
| scrapy/39 | Spider.start_requests | 3 / 1 / 82 | 3/5/19 | 2/4/6 | 0/0/0 | 2/4/6 |
| thefuck/18 | match | 2 / 1 / 13 | 12/5/15 | 6/3/8 | 0/0/0 | 6/3/8 |
| scrapy/8 | ItemMeta.__new__ | 3 / 2 / 18 | 4/7/0 | 0/1/0 | 0/0/0 | 0/0/0 |
| thefuck/9 | get_new_command | 4 / 1 / 2 | 8/7/38 | 8/7/36 | 0/0/0 | 8/7/36 |
| luigi/17 | _WorkerSchedulerFactory.create_local_scheduler | 1 / 1 / 7 | 3/4/6 | 2/3/3 | 0/1/1 | 2/3/3 |
| fastapi/2 | APIRouter.add_api_websocket_route | 1 / 1 / 6 | 1/1/10 | 0/0/2 | 0/0/1 | 0/0/2 |
| thefuck/3 | Fish.info | 2 / 1 / 31 | 2/3/21 | 2/3/16 | 0/0/0 | 2/3/16 |

### Skipped, in draw order

| bug | why |
|---|---|
| fastapi/3 | the fix is not inside one function of at most 150 lines |
| tornado/7 | the fix is not inside one function of at most 150 lines |
| fastapi/16 | the tests do not run on the correct version (collect-error) |
| httpie/5 | the fix is not inside one function of at most 150 lines |
| luigi/27 | the fix is not inside one function of at most 150 lines |
| thefuck/20 | the fix is not inside one function of at most 150 lines |
| fastapi/14 | the fix is not inside one function of at most 150 lines |
| tqdm/5 | the fix is not inside one function of at most 150 lines |
| luigi/12 | the fix is not inside one function of at most 150 lines |
| tqdm/3 | the fix is not inside one function of at most 150 lines |
| scrapy/13 | the fix is not inside one function of at most 150 lines |
| luigi/2 | the fix is not inside one function of at most 150 lines |
| black/5 | the fix is not inside one function of at most 150 lines |
| scrapy/14 | the fix is not inside one function of at most 150 lines |

## Reading the table

Bugs with a coupled mutant, of the 23 where some test fails on the bug (one bug, cookiecutter/1, fails none of the tests the
script runs): rules 15, model alone 15, rules + model 17, mutmut 17. The tools are scored on the same bugs, but they do
not make the same number of mutants (judged: mutmut 744, rules 291, model 143, rules + model 393), and a tool that makes
more mutants has more chances at a coupled one: that favours mutmut and, against the model, the rules.

- The rules did not do notably worse than on the programs they were tuned on, but the sample cannot tell 65% from 78%: with
  23 bugs a single measure moves about 20 points either way. Rules against mutmut (15 against 17) and rules + model against
  mutmut (a tie) are not distinguishable at this size.
- The model did no better than the rules alone here (15 against 15 bugs), and added 2 bugs in the union. This run does not
  compare against QuixBugs: its figures there come from other runs, other rule versions and another cap, and a gap would
  need the same basis on both sides. Whether the model recalls these public fixes is not tested (see the limits).
- thefuck is 9 of the 24 bugs and its fixes sit in small `match` / `get_new_command` functions that every tool couples (8
  of 9 for each). Without it: rules 7, model 7, rules + model 9, mutmut 9 of 14.
- Hitting the real bug itself is rare: rules 0, model 2, mutmut 3 of 24. Real fixes are
  rarely one operator flipped.
- Survivor share is 17-25% for every tool (rules 18.9%, model 17.5%, rules + model 18.6%, mutmut 24.9%): a mutant inside
  one function often passes the bug's test files, which are few.
- Model drafts: 143 valid of up to 192 asked (6 per bug on average), about 14 s a bug on average (the per-bug maximum was not recorded).

## Not measured

- Bugs that need more than one function or file changed, or a fix inside a function over 150 lines (14 of the 38 bugs looked
  at were skipped for that, one for tests that would not run on the fixed tree). These are probably the harder real bugs,
  so the results lean easy.
- Compiled projects and the 6 projects left out (pandas, matplotlib, keras, spacy, ansible, youtube-dl); 4 allow-listed
  projects (PySnooper, httpie, sanic, tqdm) have no scored bug: they were not reached or their bugs were skipped.
- Whole-file generation: every tool worked on the one function the fix is in, which a reviewer of that change would also be
  given, but a whole-file sweep is not scored. The hook's cap of 8 rule mutants per file, bugbait's own runner (`mutate`,
  `mutate-job`, the coverage filter) and the stop hook end to end are not used: judging is the QuixBugs-style pytest runner.
- The whole project suite: only the bug's own test files run, so a mutant a different test file would catch counts as
  surviving, and a "coupled" mutant could fail other tests there.
- Equivalent mutants among the survivors; the expected-at-k-per-bug tables of the QuixBugs write-up; a renamed or
  stripped variant to measure how much the model knows these projects.
- Run provenance: results.json was produced at `48845c19` with uncommitted changes to this benchmark (the rules were
  not among them); the generation-seconds figure of rules + model (340.8) comes from re-rendering the saved results with
  the committed code.
- Run-to-run spread: one run of each tool, one model run, one seed. mutmut's list was cut to 60 on 4 bugs.

## Limits

- Sample: 24 bugs (23 with a failing test), 7 projects. Differences of 1 to 3 bugs are noise.
- Model contamination: BugsInPy's projects and their fixes are public and old, and may well be in the model's training
  data (not checked). If so, the model may recall the fix rather than infer it. It was not told the fix or the diff of the fix, only the function.
- Test flakiness: tests that failed or flipped on the fixed version were dropped before judging (a count is not recorded),
  and a mutant that looks coupled is run twice; a mutant that fails other tests once for a flaky reason is counted as
  not coupled. Some tests use localhost sockets or timing and the box was loaded; the per-test limit is 10 s.
- Old pinned dependencies: a few pinned requirements did not install (1 to 3 per project, listed per bug in
  results.json), and setuptools is replaced with 59.8.0 where the old importlib-metadata of a project's freeze breaks the
  newer one. A bug whose tests then pass on the fixed version was kept.
- The judging time of rules + model is in the rules and model columns (shared results), and the model's judging time
  falls where the rules had judged the same tree first.
- Tests of the script's logic (`tests/test_realbugs.py`) do not run the third-party projects.
