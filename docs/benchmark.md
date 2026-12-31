# Benchmark: bugbait, mutmut and StrykerJS

One command runs the three tools on two small public repositories and writes how long each took and how often their
per-mutant verdicts agree with a ground truth re-run by a separate script:

    python3 benchmark/bench.py --workdir /some/empty/dir --out results/

It needs Linux, git, Python 3.12 or newer, and Node 22 or newer with npm for the JavaScript repo (StrykerJS 10.2.0 requires
it). It clones the two repos at pinned commits, installs mutmut and StrykerJS into the work directory, runs everything, and
writes `results.json` and `results.md` into `--out`. `--workdir` must be a new or empty directory, or one an earlier run
made; the script refuses anything else and deletes only repo directories it created. Each repo gets a new directory,
`<id>.work-XXXXXXXX`, and the file `<id>.bugbait-bench` beside it names it; the next run removes the directory named there
and nothing else, so keep to one run per workdir at a time. A `<id>/` directory left by an earlier version of the script is ignored; delete it by hand.

The command above re-runs a seeded sample of 60 mutants per repo through the ground-truth script. **The tables below
re-ran every mutant.** To reproduce them:

    python3 benchmark/bench.py --workdir /some/empty/dir --out results/ --sample 1000

`--repos ID` runs one repo.

**Run it in a throwaway virtual machine or container.** It executes third-party code: the two repos' test suites, their
dependencies, and two mutation tools running deliberately broken versions of that code. The script gives child processes an
empty `HOME`, new for each repo and each run, and passes on only `PATH`, `TERM`, `TZ`, locale, proxy, certificate
and `LD_LIBRARY_PATH` variables, so tokens, cloud credentials and the SSH agent are not in their environment. That is not a sandbox: they run as
your user, so they can read any file you can and, on Linux, the script's own environment through `/proc`. A proxy URL that
carries a password is passed on.

The same filtering can break a machine that needs more than that to install. A package mirror or private CA set up in
`HOME` (pip or npm config files) or in variables such as `PIP_INDEX_URL` or `npm_config_registry` does not reach the
installs, and a version manager (pyenv, nvm, asdf) whose shims need the real `HOME` or its own variables may not start.

`python3 benchmark/bench.py --pins benchmark/fixtures/pins.json --dry-run benchmark/fixtures` is the offline mode: no
clone, no install, no generator, canned generator output and a tiny repo. It exists for the tests and prints a banner
saying its numbers are not results.

## Method

### What it measures, and why the numbers are comparable

The benchmark compares how mutants are run, not which are made: bugbait is given each mutant to run, and its own
generator, `mutation-generate`, takes no part.
That shapes the whole design. Each repo is paired with a tool that does generate mutants:

| repo | language | generator | why this repo |
|---|---|---|---|
| python-slugify 9.1.3, `slugify/slugify.py` | Python | mutmut | one module of 229 lines, a pure-Python test suite |
| ms 2.1.3, `index.js` | JavaScript | StrykerJS | 162 lines, 49 mocha tests |

mutmut only mutates Python and StrykerJS only JavaScript and TypeScript, so there is no repo all three can run on. The
pairs are bugbait with mutmut on the Python repo, and bugbait with StrykerJS on the JavaScript one. The benchmark makes no
claim that compares mutmut with StrykerJS.

**The shared mutant set.** The generator creates its mutants and tests them with its own machinery. Each mutant is then
turned into the edit bugbait takes, `{file, old, new, line}`, and the whole set is handed to `mutate --batch`. So the
generator and bugbait judge the very same changes. bugbait's mutant set is, by construction, the generator's. Mutants
bugbait cannot take are not hidden: they are counted per reason in the results (a mutmut mutant that is a pure insertion
has no text to replace; a diff that changes two separate places or does not match the file; a StrykerJS replacement equal to
the original).

**Wall time** is measured around each tool's own run, with 4 parallel workers each:

- mutmut: `mutmut run --max-children 4`, from start to exit. It includes copying the tree, its clean run, its stats run
  and the mutants.
- StrykerJS: `stryker run` with `concurrency` 4, from start to exit, including its initial dry run.
- bugbait: `mutate --isolate --shards 4 --batch ...` over the shared set, from start to exit. **It is not 4 workers
  throughout:** after the shards finish, bugbait runs every SURVIVED mutant (and every timeout) again, one at a time and
  alone, so that a worker disturbed by its neighbours cannot report a false survivor. It does not include the time the
  generator took to make the mutants: the benchmark does not use or time `mutation-generate`. The generator's wall time is the cost of getting
  a list of mutants at all; it is reported on its own row and not added to bugbait's.
- Extracting the edits from the generator's output (for mutmut, one `mutmut show` per mutant) is not timed for anyone.

**Verdicts** from every source are put in the same four classes:

| class | mutmut | StrykerJS | bugbait | ground-truth script |
|---|---|---|---|---|
| caught | killed, caught by type check | Killed | CAUGHT | the suite exited non-zero |
| survived | survived, no tests | Survived, NoCoverage | SURVIVED, NO-COVERAGE | the suite exited 0 |
| timeout | timeout | Timeout | CAUGHT with exit 124, UNRESOLVED (also a shard survivor killed by the limit alone, and a timeout remembered in the verdict cache) | the run hit the time limit |
| no verdict | suspicious, skipped, segfault, not checked | CompileError, RuntimeError, Ignored | FLAKY, NOT-RUN | the edit did not apply, or the suite could not start |

"No tests" and NoCoverage count as survived: the tool is saying no test reaches the code, which is a mutant nothing
catches. Timeouts are never folded into caught or survived; they are counted on their own.

**Ground truth, re-verified.** A small script (`truth_run` in `benchmark/bench.py`) does not use bugbait, mutmut or
StrykerJS. For each mutant it copies the checked-out tree into a fresh directory, replaces the text by plain string
replacement, runs the repo's test command from `benchmark/pins.json` and reads the exit code. It does that twice, in two fresh copies. Two
different answers make the mutant `unstable` and it is not scored. Before and after the mutants it runs the unmutated
copy; a copy that is not green refuses the whole step (a red baseline would make every mutant look caught). Bytecode caching
is turned off for the script and for bugbait (`PYTHONDONTWRITEBYTECODE`), so a stale `.pyc` cannot hide a mutant.

**Which tests each one runs** is not identical:

- The ground-truth script runs the whole pinned test command for every mutant.
- StrykerJS runs the same command (its `command` runner).
- mutmut does not run that command. It runs pytest itself, with the command's `--ignore` flags and the `tests/` directory,
  and for each mutant only the tests its stats run linked to the mutated function.
- bugbait starts from the pinned command. For pytest it uses its coverage map to run only the test files that executed
  the changed line. It does not recognise the mocha command, so on ms it runs the whole command.

**The ground truth shares one step with bugbait.** Both take their edit from the same translation of the generator's mutant
(`locate_mutmut` and `mutants_from_stryker` in `benchmark/bench.py`). If that translation were wrong, truth and bugbait
would test the same wrong change and agree with each other; only the comparison with the generator's own verdict could show
it, and only if the verdict differed. The script refuses diffs it cannot express as one contiguous replacement, but it does
not check an edit against mutmut's syntax tree.

**Agreement** between two sources of verdicts over a set of mutants is defined like this, exactly as the code computes it:

- A mutant is scored only if both sources say caught or survived.
- agreement = (scored mutants where both say the same) divided by (scored mutants), with a 95% Wilson interval.
- Cohen's kappa is reported beside it, because with most mutants on one side, plain agreement flatters.
- The two ways to disagree are counted apart: first source caught and second survived, and the reverse.
- Every mutant that is not scored is counted under `excluded`, by the class of the first source that gave no scored
  answer: timeout, no_verdict, not_expressible, unstable. Nothing is dropped without a count.

Three pairs are reported for each repo: the generator against the ground truth, bugbait against the ground truth, and
bugbait against the generator (over every mutant, not only the re-verified ones).

**Equivalent mutants.** The ground truth is behavioural: what this test suite does with this change. A mutant that no
test can distinguish from the original (an equivalent mutant) and a mutant the suite just does not check both read
"survived", and the benchmark does not try to tell them apart. So "agreement" means the tools say the same thing the suite
does, not that they classify equivalence correctly. A tool that reports a mutant killed that survives in the independent
run is a disagreement even if the mutant is equivalent in theory. The judge accuracy table in the README measures a
different thing.

**The sample.** Which mutants the ground-truth script re-runs is a seeded random sample of the mutants bugbait can take
(`--seed`, default 1), so a re-run picks the same ones. The numbers below re-ran all of them, so no sampling is involved.

**Pinned inputs.** Repo commits are 40-character shas in `benchmark/pins.json`. Every Python package installed is pinned by
version and file hash (`benchmark/requirements.txt`, wheels only), StrykerJS and its dependencies by a lockfile
(`benchmark/stryker/`), and ms's dependencies by its own lockfile; npm runs with `--ignore-scripts`. The run fails if mutmut
or StrykerJS is not the version `pins.json` names. Not pinned: Python, Node, npm, pip, git and the operating system, whose
versions are recorded in the results where they matter. A run from a `bugbait` tree with uncommitted changes in `bin/` or
`benchmark/` says so.

### What happens when a step fails

Every step that can fail is a row here. A failed step never produces a number: the cells that depended on it print
`FAILED (step: what was seen)` in the markdown and `"status": "failed"` in the JSON, and the exit status of the script is 1.
The results files are written in every case. Tests for each row are in `tests/test_benchmark.py`.

| row (step name) | what happens next | what is recorded |
|---|---|---|
| a repo's marker was not written by this script, or names something that is not a directory (`workdir-refused`) | nothing is deleted; that repo stops | all cells failed with the path |
| the earlier directory cannot be removed, or the new one or its marker cannot be made (`cleanup-failed`) | that repo stops; a later run tries the removal again | all cells failed with the system's error |
| tool missing (`tool-missing`) | the repo stops before cloning; the other repo still runs | all three cells of that repo failed, naming the programs not on PATH |
| no network (`no-network`) | the clone failed with a network error message, or timed out; the repo stops | all cells failed with the git message (a timed out clone is also called this) |
| clone fails (`clone-failed`) | the repo stops; the other repo still runs | all cells failed with git's message |
| pinned commit absent or different (`sha-mismatch`) | the repo stops | all cells failed with the pinned sha |
| dependencies fail, or the wrong version of a pinned tool installs (`deps-failed`) | the repo stops | all cells failed with the last output of the failing command |
| baseline red, or red on the second run (`baseline-red`) | the repo stops: no mutant verdict means anything on a red suite | all cells failed with the exit status and the end of the output |
| generator crashes, leaves no readable report, `mutmut show` fails, or mutmut lists a different set than it generated (`generator-crash`) | bugbait and the ground truth cannot run: there are no mutants | all three cells and all three agreement pairs failed |
| generator timeout (`generator-timeout`, `--gen-timeout`) | the same | the same, with the limit |
| generator lists no mutants (`empty-mutant-set`) | the same | the same |
| bugbait crashes (`bugbait-crash`: exit 3 or another unexpected exit, or not exactly one verdict per mutant) | the generator and the ground truth cells stay; bugbait's cell and the two pairs that need it fail | bugbait cell failed with its exit status and last output; no wall time is recorded |
| bugbait timeout (`bugbait-timeout`, `--bugbait-timeout`) | the same | the same, with the limit |
| ground truth cannot be trusted (`ground-truth-failed`: the copy's baseline is red, or no sampled mutant gave a stable answer) | the generator and bugbait cells stay; the two pairs that need the truth fail | ground-truth cell failed with the reason |
| one mutant: timeout, edit does not apply, two runs disagree | the run goes on | counted as timeout, no_verdict or unstable under `excluded` |
| a mutant cannot be written as an edit | the run goes on | counted per reason in "Mutants bugbait could not take" |

A mutant that times out inside bugbait's own batch is a timeout verdict, not a failed step.

**The per-mutant limit is not the same for every tool.** `--mutant-timeout` (60 s) applies to bugbait (`--timeout`) and to
the ground-truth script. StrykerJS adds it to its own allowance (`timeoutMS` on top of 1.5 times the measured test time and
its overhead). mutmut ignores it and uses its own limit, 15 times the sum of its estimated test time and one second. No mutant
timed out in the run below.

### What this deliberately does not do

- It makes no claim that one tool is better. It measures two pairs on two small repos, and nothing here says how the
  tools compare on other code, in other languages, with other suites, or on larger projects.
- It does not compare which mutants the tools make. `mutation-generate`'s are compared with mutmut's on a public bug set
  in [mutation-generators-comparison.md](mutation-generators-comparison.md).
- It does not label equivalent mutants, so it says nothing about how many survivors are real gaps.
- It does not run mutmut on JavaScript or StrykerJS on Python (they cannot), and it does not compare mutmut with StrykerJS.
- It does not repeat a run to measure variance. A wall time here is one run.
- It does not try the tools' fastest modes everywhere. StrykerJS runs here in its `command` runner with no coverage
  analysis, which is its slowest mode; its mocha plugin does not support the mocha version that ms pins.
- It puts no number from this page in the README, and nothing here is a marketing claim.

### Open questions, with the answers this page takes

These were settled while writing it. None of them is an approval by the project's owner; each can be changed.

1. **Time bugbait with or without the generator?** Without: the benchmark does not run `mutation-generate`, so bugbait's row is the cost of judging a
   list of mutants, and the generator's own row is the cost of getting the list. They are not added. A reader who wants
   "mutate this repo end to end" should read the generator's row: the benchmark does not time bugbait doing that.
2. **Which repos?** Two small ones, because the point of the page is the method. They are small enough to finish in
   minutes and to re-verify every mutant; they are too small to say anything about large projects.
3. **Ground truth for every mutant or a sample?** A sample by default (60 per repo, seeded) so a casual run is short; the
   run below used every mutant (`--sample 1000`), which took over three minutes of the total.
4. **How are "no tests" and NoCoverage scored?** As survived, kept apart in the raw status (`generator_raw` in the JSON).
5. **How is a timeout scored?** Separately, never as caught. On the repos used none occurred, so that path is exercised
   by tests only.
6. **Same parallelism or same CPU?** The same worker setting (4), with bugbait's serial re-runs on top. The tools use
   their cores differently, so this is equal settings, not equal resource use.
7. **StrykerJS runner?** The `command` runner with the repo's own mocha command, because that is the one runner that
   works on this suite; a repo on a supported jest, vitest or newer mocha setup would let it use its faster modes.
   A follow-up with such a repo would be a fairer StrykerJS timing.
8. **Repeats?** One run here. Anything quoted publicly should come from at least three runs on an otherwise idle machine,
   which this page did not do.
9. **Where do results live?** The script writes them to `--out`; this page keeps the tables of one run; the raw JSON
   is not committed, and the command above reproduces it.

## Results

One run on 2026-12-20, with the benchmark script at commit `25e1883`, on a 16-core Linux machine with other jobs running on
it at the same time (so every wall time here is noisy; an earlier run of the same mutants on the same machine took 19 s for
mutmut and 273 s for bugbait on the Python repo). Python 3.12.3, Node 24.17.0, mutmut 3.10.0, pytest 9.2.0, text-unidecode
1.3, StrykerJS 10.2.0, mocha 4.0.1 (ms's lockfile). Repos: python-slugify at `f0010f94c853`, ms at `1c6264b79549`. A 60
second `--mutant-timeout`, ground truth over every mutant. The whole run took 546.7 seconds (9.1 minutes), of which about 25
seconds were installing and 217 seconds were the ground-truth script.

### Wall time

| repo | tool | wall time | mutants | caught | survived | timeout | no verdict |
|---|---|---|---|---|---|---|---|
| python-slugify | mutmut | 11.7 s | 409 | 237 | 172 | 0 | 0 |
| python-slugify | bugbait, the same mutants | 218.3 s | 409 | 237 | 172 | 0 | 0 |
| ms | StrykerJS | 11.2 s | 177 | 139 | 38 | 0 | 0 |
| ms | bugbait, the same mutants | 25.5 s | 177 | 139 | 38 | 0 | 0 |

mutmut took about 0.03 s per mutant and bugbait about 0.53 s on the same 409 mutants. StrykerJS took about 0.06 s per mutant
and bugbait about 0.14 s on the 177. How the time divides was not measured, but bugbait runs the suite more often than
once per mutant:

- after each catch it runs the unchanged tree once more, to rule out a flaky failure;
- after the four shards, it runs every survivor again, serially.

On ms that is 359 suite runs for 177 mutants, counted with a wrapper around the test command: 177 first runs, 139 reruns
after a catch, 38 serial re-runs of survivors and 5 baselines. On python-slugify each run is narrowed to the test files
that executed the changed line, and 101 of the 172 survivors are NO-COVERAGE, which are not run at all. mutmut narrows
further, to the tests linked to the function. mutmut and StrykerJS do not rerun to check for flakiness.

### Agreement with the re-verified ground truth

| repo | pair | scored | agreement | 95% interval | kappa | first caught, second survived | first survived, second caught | excluded |
|---|---|---|---|---|---|---|---|---|
| python-slugify | mutmut vs truth | 409 of 409 | 100.0% (409/409) | 99% to 100% | 1.00 | 0 | 0 | none |
| python-slugify | bugbait vs truth | 409 of 409 | 100.0% (409/409) | 99% to 100% | 1.00 | 0 | 0 | none |
| python-slugify | bugbait vs mutmut | 409 of 409 | 100.0% (409/409) | 99% to 100% | 1.00 | 0 | 0 | none |
| ms | StrykerJS vs truth | 177 of 177 | 100.0% (177/177) | 98% to 100% | 1.00 | 0 | 0 | none |
| ms | bugbait vs truth | 177 of 177 | 100.0% (177/177) | 98% to 100% | 1.00 | 0 | 0 | none |
| ms | bugbait vs StrykerJS | 177 of 177 | 100.0% (177/177) | 98% to 100% | 1.00 | 0 | 0 | none |

All 586 mutants were expressible as edits (none were "not expressible"), none timed out and none was unstable.

### How to read this

- Every verdict agreed. That is the plain result, and it is a modest one: the sources run the same test files on the
  same changes (not the same command, see Method), and the repos have fast, deterministic suites with no timing, ordering or network dependence.
  Disagreement would come from a tool running a different subset of tests (mutmut's stats selection, bugbait's coverage
  map), from mutmut's trampoline form of a change differing from the plain text edit, from a timeout, or from a flaky suite.
  Not one of those happened on these two suites. It does not show the tools agree on a slow, flaky or order-dependent suite.
- The interval for 409 of 409 still reaches down to 99%, and for 177 of 177 down to 98%, so "agreed on all" is not "always
  agrees".
- Speed: on these two repos at four workers, with the settings above, bugbait took about 19 times mutmut's time on the Python
  repo and about 2 times StrykerJS's on the JavaScript one. StrykerJS ran in its slowest mode. Nothing here says it would
  hold on bigger code or another suite, and the ratios come from one noisy run.
- Because the generator's mutants are the set, bugbait's rows do not show how good bugbait's mutants are, only how it
  judges mutants somebody else made.

## Caveats

- Two repos, one run each, on a busy shared machine: wall times are indicative only.
- The ground truth shares the tools' blind spots: it runs the same tests, so it cannot find a mutant that the suite
  is wrongly unable to catch. It checks the tools against the suite, not the suite against the code.
- mutmut applies its changes through a generated wrapper, not as text edits; the benchmark rebuilds the textual edit from
  mutmut's own diff. A mutmut change that does not match the file, inserts a line or changes two separate places is counted as
  not expressible. bugbait and the ground truth share this translation (see Method).
- mutmut 3's configuration and its `show` output are read through its documented command line, but the format is not a
  stable interface; the pinned version is the one these numbers are for.
- StrykerJS reports its mutants in a JSON report whose positions the benchmark checks against the checked-out file. A
  report whose source differs from the file is refused for that file.
- `NO-COVERAGE` is bugbait's verdict for a mutant on a line no test ran; it is scored as survived, and the ground truth
  agreed on all 101 of them here. On a suite where tests spawn child processes the coverage map can be wrong
  (README, Limits), and the agreement would show it.
- The tools were not tuned. Each ran with the settings described above and nobody changed them after seeing results.
