# 🎣🐛 bugbait

**Dangle a fake bug in front of your tests. See if they bite.**

A green test run tells you the tests passed. It does not tell you they would have failed if the code were wrong. 🤷
Mutation testing asks the sharper question: break the code on purpose, run the tests, and watch.

- 🟢➡️🔴 Tests fail? **CAUGHT.** Something is watching that line.
- 🟢➡️🟢 Tests still pass? **SURVIVED.** Nothing is checking it, however green your dashboard looks.

`mutate` runs the changes it is given: this file, this text, replaced by that. It applies one, runs your command, and
puts the file back. For Python, `mutation-generate` can [write that list from rules](docs/generating-mutants.md). For any
language, you (or a script, a coding agent, or a model you point `mutation-propose` at) can name the changes: see
[Drafting mutants](docs/drafting-mutants.md).

## 🤔 Why not an existing tool?

If you want a mature generator with many operators, use one. [StrykerJS](https://stryker-mutator.io/) (JavaScript and TypeScript),
[mutmut](https://github.com/boxed/mutmut) and [cosmic-ray](https://github.com/sixty-north/cosmic-ray) (Python),
[PIT](https://pitest.org/) (JVM) and [universalmutator](https://github.com/agroce/universalmutator) (many languages)
decide what to break. bugbait is mainly for the other job: you already know which changes you want tried, for instance
because a reviewer or a coding agent proposed them for this diff. Its own `mutation-generate` is small: a handful of
operators, Python only, including scripts with no `.py` suffix.

bugbait is a runner for mutants you name or generate: a batch runs in a throwaway copy of your tree, in shards, and each
survivor runs again serially. It can also use a remote worker, prove that a test kills a mutant, check a coding agent's
edits from a Stop hook, and scan a whole repo. Other tools do parts of this.
[seeitfail](https://github.com/Marshal-GG/seeitfail) also takes exact old-to-new edits in any language, and each can name
the failure it expects, which bugbait's cannot. [mutaprobe](https://github.com/atul48kumar90/mutaprobe),
[mutdiff](https://github.com/AmerAlali/mutdiff) and [MissedCase](https://github.com/DevModee/missedcase) ship agent Stop
hooks, mutaprobe's for several agents; bugbait's is for Claude Code only.
[mutation-agent](https://github.com/trbarron/mutation-agent) proves generated tests on the functions a Python diff
changed. We read these in December 2026, not exhaustively, and they change, so check their current docs.

## 🧰 What's in the tackle box

| Tool | What it does |
|---|---|
| 🔬 `mutate` | One mutation or a batch. Restores your files, reports CAUGHT / SURVIVED / NO-COVERAGE / FLAKY. Can work in a throwaway copy of your tree and run mutants in parallel. |
| 🎲 `mutation-generate` | Writes a batch for Python files from fixed rules (comparisons, `and`/`or`, `not`, constants, returns, removed calls, arithmetic, dropped operands and slice bounds), all of a file or only the lines a diff added. [Operators and limits](docs/generating-mutants.md). |
| ⚖️ `judge-score` | Measures how often the optional model rung of `mutate --check --judge` is right, against a labelled set. See "Judging equivalent mutants" below. |
| ↩️ `bugbait revert` | Runs your tests against the old source, to see whether they need the change. |
| 🧪 `bugbait prove` | Takes one mutant and a candidate test: runs the test on the original (must pass) and with the mutant (must fail), restores the file, and prints PROVEN or why not. |
| 🗂️ `bugbait scan` | One command over a whole repo: mutation-tests every Python source file and records what it judged. The next run skips the files whose inputs are unchanged and judges only the rest. [What invalidates a record, and timings](docs/scanning-a-repo.md). |
| 📦 `mutate-job` | A whole batch as one detached job: checks it, times a baseline, sets the timeout, prints one JSON line. Great for scripts and agents that should wait, not poll. |
| 📡 `mutbox` | Ships your working tree and batch to another machine and brings the verdicts home. |
| ✍️ `mutation-propose` | Asks a model (any OpenAI-style server, or any command) to draft the batch for a diff, and keeps only the entries `mutate --check` accepts. Optionally logs counts of how each proposer's mutants fared and feeds the worst classes back into its prompt. [Setup and troubleshooting](docs/drafting-mutants.md). |
| 🪝 `bugbait-stop-hook` | An opt-in Claude Code Stop hook: mutation-tests the changed lines of the Python files the agent edited (generated mutants, no model needed) and of JavaScript and TypeScript files (model mutants, run with vitest or jest) and hands survivors back before the turn ends. [Setup and design](docs/claude-code-hook.md). |
| 🔐 `mutbox-ssh` | The SSH forced command on a worker: it starts `mutbox worker`, or for `mutbox health` the fixed `worker-health` and `worker-smoke`, for `mutate-job where` the fixed `worker-commit`, and nothing else. |
| 🏗️ `mutbox/install-worker.sh` | Sets up a worker box. |

## 📋 Requirements

- 🐧 Linux
- 🐍 Python 3.12 or newer (standard library only)
- 🌱 git
- Whatever your tests need. For remote workers, also SSH.

Using a coding agent? [AGENTS.md](AGENTS.md) is the short version: one install command, the three commands to run, and
what each exit code means.

## 🚀 Install

    pipx install bugbait

That puts `mutate`, `mutate-job`, `mutbox`, `mutation-generate`, `mutation-propose` and `bugbait` on your `PATH` (`pipx ensurepath` if
`~/.local/bin` is not there yet). No dependencies beyond Python's standard library. `pip install` into a virtual
environment works the same way.

Or run it from a checkout, with nothing to build:

    git clone https://github.com/matthewdbaldwin/bugbait.git ~/bugbait
    export PATH="$HOME/bugbait/bin:$PATH"

Keep the checkout whole: `mutate-job`, `judge-score` and `mutate --limits` or `--judge` import the `bugbait/` package from beside `bin/`. A worker box for `mutbox` is
set up from a checkout too (`mutbox/install-worker.sh`), since `mutbox-ssh` is not part of the install.

**Tried:** a one-command `pipx install`, then this README's quick start, `mutate-job gate`, a SARIF report and each
tool's help, in fresh containers: Ubuntu 24.04 with its own Python 3.12 and pipx, and the official Debian-based Python
3.12, 3.13 and 3.14 images. On Python 3.11 the install stops with a message naming the version it needs.

## ⚡ Quick start

A tiny shop with a bulk discount, `price.py`:

```python
def total(price, qty):
    """Ten or more gets 10% off."""
    cost = price * qty
    if qty >= 10:
        cost = cost * 0.9
    return round(cost, 2)
```

And its tests, `test_price.py`, which look perfectly reasonable:

```python
import unittest
from price import total

class Total(unittest.TestCase):
    def test_small_order(self):
        self.assertEqual(total(5, 2), 10)

    def test_bulk_order(self):
        self.assertEqual(total(5, 20), 90)
```

Three suspects, in `mutants.json`:

```json
[
  {"file": "price.py", "old": "qty >= 10", "new": "qty > 10", "id": "boundary"},
  {"file": "price.py", "old": "cost * 0.9", "new": "cost", "id": "discount"},
  {"file": "price.py", "old": "price * qty", "new": "price + qty", "id": "math"}
]
```

Cast the line 🎣:

```console
$ mutate --batch mutants.json -- python3 -m unittest -q test_price
1/3 SURVIVED [boundary] price.py: 'qty >= 10' -> 'qty > 10'
2/3 CAUGHT [discount] price.py: 'cost * 0.9' -> 'cost' (exit 1)
3/3 CAUGHT [math] price.py: 'price * qty' -> 'price + qty' (exit 1)
2 caught, 1 survived, 0 not run
```

🐟 One got away! Nobody ever orders exactly ten. Add that test:

```python
    def test_exactly_ten(self):
        self.assertEqual(total(5, 10), 45)
```

and run it again:

```console
$ mutate --batch mutants.json -- python3 -m unittest -q test_price
1/3 CAUGHT [boundary] price.py: 'qty >= 10' -> 'qty > 10' (exit 1)
2/3 CAUGHT [discount] price.py: 'cost * 0.9' -> 'cost' (exit 1)
3/3 CAUGHT [math] price.py: 'price * qty' -> 'price + qty' (exit 1)
3 caught, 0 survived, 0 not run
```

## 🎛️ More moves

One mutation, no file needed:

    mutate price.py 'qty >= 10' 'qty > 10' -- python3 -m unittest -q test_price

Test a whole repo in one command, and skip the files that have not changed since the last run:

    bugbait scan -- python3 -m pytest -q -x

Every Python source file gets mutants from the built-in rules, and what was judged is recorded. The next run judges only
the files whose inputs changed (an unchanged repo starts no test command at all), `--fresh` ignores the records, and
`--json` prints one line per run. What invalidates a record, and what is not in it, is in
[Testing a whole repo](docs/scanning-a-repo.md).

Judge each mutant with only the tests that ran its line, instead of the whole test file (opt-in; a few mutants read
differently, so [read what changes first](docs/faster-judging.md)):

    mutate --per-test --timeout 60 --batch mutants.json -- python3 -m pytest -x -q tests

Check a batch applies, without running anything:

    mutate --check mutants.json

In Python files it also turns away two kinds of mutant that would waste a run: one that does not parse (every suite
"catches" it) and one that only changes comments, spacing or brackets (no suite can catch it, so it would always read
as a false SURVIVED). The same two checks run on TypeScript and JavaScript files (`.ts .tsx .js .jsx .mjs .cjs .mts .cts`): the
original and the mutant are transpiled with the nearest `node_modules`' `esbuild`, else its `typescript`, and a mutant whose output is the
original's (a comment, spacing or a type) is turned away. The search stops at the project root (the nearest `.git`, else `package.json`; a nested repo or a package with no install of its own finds nothing, so no verdict). With neither tool installed, a tool that fails to run, or an original that does not transpile, there is no verdict; esbuild is given no `tsconfig`, so a project that keeps unused imports (`verbatimModuleSyntax`) is judged by the defaults. `--check` runs that tool from the tree being checked.

Keep editing while it runs, two mutants at a time (needs a git repo with a commit):

    mutate --isolate --shards 2 --batch mutants.json -- python3 -m unittest -q test_price

Write the mutants nothing caught as a SARIF file, for code scanning on a pull request
([how, and what is not tested yet](docs/ci-survivors.md)):

    mutate --isolate --batch mutants.json --report mutation.sarif -- python3 -m unittest -q

One job, one JSON line, run on this machine:

    MUTATE_JOB_MUTBOX=off mutate-job gate mutants.json --cmd 'python3 -m unittest -q test_price'

In a folder that is not a git repo, `mutate-job` runs the batch in a temporary copy of the whole folder, so your
files are not edited (`--shards` needs git). Use relative paths in the test command there, and keep what the tests
read inside the folder.

In a batch, a CAUGHT is followed by one run of the command on the unchanged file. If that fails too, the mutant is reported
**FLAKY** (a flaky test or an environment problem, not a catch): it counts as not run, exits 2 and is never stored in the cache. That is one extra run
per fresh catch; survivors and cached verdicts cost none. A verdict cache filled by an earlier version may hold a CAUGHT
that was really a flaky failure: clear it once after upgrading (delete `bugbait-verdicts` inside the repository's git directory
for `mutate-job --cache`, or the directory `MUTATE_VERDICT_CACHE` names).

Run the same batch again after a small change, and only the mutants whose inputs changed run again: `mutate-job gate
mutants.json --cache ...` (or `MUTATE_VERDICT_CACHE=DIR` for `mutate --batch`) stores each CAUGHT or SURVIVED verdict under a
hash of the mutated file, the change, the command, the directory it runs from (relative to the top of the tree, so worktrees of
one clone share verdicts) and every test file in the tree, and the job's JSON line says how many it
`reused`. A changed source file other than the mutated one is not in the hash, so use it for the rounds of one pull request,
not across branches. Use relative paths in the command: one that names a worktree by absolute path, run from another, tests
the first one's files and can get the other's verdict. Repositories that share one `MUTATE_VERDICT_CACHE` directory can share
verdicts when everything in the hash is equal, so give each its own.

With `--shards`, a survivor or a timeout catch is run once more, alone. `mutate-job` gives that run its own limit, the one
not widened for the shards (`mutate --recheck-timeout S`). If the mutant timed out in its shard and again alone, `--cache`
remembers it with that limit and the baseline of the mutant's own command, and a later sharded run prints it
**UNRESOLVED** without running it. It is never counted as caught and the run still exits 2. It runs again when the limit,
or the limit over the baseline, is more than 10% larger than it was (the slack absorbs timing jitter between identical
runs), when the command, its directory, a test file or the mutated file changes, or once the cache is deleted. Other
source files and environment variables are not compared.

When the text you want to change appears more than once, give the entry a `line`:

```json
{"file": "price.py", "old": "qty", "new": "1", "line": 4}
```

Exit codes: `0` all caught ✅ · `1` a survivor 🐟 · `2` a problem, such as a red baseline ⚠️ · `3` a file could not be
restored 🚨 (stderr names the saved original). There are more for special cases: `mutate` with no arguments prints the full
manual, as do `mutate-job --help` and the top of `bin/mutbox`.

## ⚖️ Judging equivalent mutants

Some survivors are not gaps: the change cannot be seen by any test (operands swapped in a commutative expression, a branch
that never runs). `mutate --check` already turns away the mutants that do not parse or leave the program the same. With
`--judge` it adds one more, optional rung: a chat model reads each entry the checks passed, with a few lines around it, and
prints one advisory line under it. For example:

    export BUGBAIT_JUDGE_URL=http://localhost:11434/api/chat     # Ollama; or any .../chat/completions (OpenAI-style)
    export BUGBAIT_JUDGE_MODEL=your-model
    mutate --check mutants.json --judge

    1/2 OK price.py: 'price * qty'
       LIKELY-EQUIVALENT (your-model): multiplication commutes
    2/2 OK price.py: 'n > 10'
       LIKELY-OBSERVABLE (your-model): the boundary value 10 changes the result

It is advice only. No entry is dropped or reordered, and the OK/BAD lines, the summary and the exit code are the same as
without `--judge`. A model that is down, answers with an HTTP error, or replies with something that is not a verdict gives
`JUDGE-UNAVAILABLE (reason)` for that entry and nothing else. Without `--judge` nothing is sent anywhere; with it, the old and
new text, the file's path relative to the project (never an absolute one) and 3 lines of context each side of each entry go to
the endpoint you named, so point it at a server you trust with your source. After two asks in a row that get no answer
(refused, unreachable, or no reply within `BUGBAIT_JUDGE_TIMEOUT` seconds, default 120), the remaining entries print
`JUDGE-UNAVAILABLE (skipped: endpoint not answering)` without being sent. `--judge` with either variable unset is a usage error (exit 2).

**How good is it?** Measured with `judge-score` on [`docs/examples/judge-seed.jsonl`](docs/examples/judge-seed.jsonl) (66
mutants of bugbait's own code), on 2026-12-20 with `qwen3.8:27b` on a local Ollama server:

| | |
|---|---|
| precision (of the mutants it called likely-equivalent, the share that are) | **100.0%** (15/15) |
| recall (of the equivalent mutants, the share it called likely-equivalent) | **75.0%** (15/20) |
| rows | 66: 20 labelled equivalent, 15 killed, 31 accepted; all 66 scored |

Read these with the size of the set in mind: 66 rows from one small Python code base, 20 of them equivalent, so a single
row moves recall by 5 points and the precision figure rests on 15 calls. The prompt was written while looking at this set, so
the numbers flatter it; expect worse on code that is not like bugbait's. Labels: `equivalent` means no test could tell the
change from the original, judged by reading the code after the change survived the repo's tests; `killed` means a test failed
with the change in; `accepted` means the change is observable but no test checks it (a gap, not an equivalent mutant). To
reproduce, or to measure another model on the same rows:

    BUGBAIT_JUDGE_URL=http://localhost:11434/api/chat BUGBAIT_JUDGE_MODEL=your-model \
        judge-score docs/examples/judge-seed.jsonl

`judge-score` takes any file of lines `{"file", "old", "new", "label", "context"?}` (label `equivalent`, `killed` or
`accepted`) and prints the precision, the recall, the counts, the model and the date. A row whose call fails is listed as
unscored and left out of both rates; a rate with nothing to divide by prints `n/a`. A line that is not a row exits 2 and
names the line. The numbers above are one run of one model; a model, a prompt or a sampler change moves them.
One of the 66 rows was updated after that run, because the line it quotes changed; the numbers were not measured again.

## ↩️ Do the new tests need the change?

A test written alongside a fix can pass with or without it. `bugbait revert` checks the whole change at once:

```sh
bin/bugbait revert origin/main -- python3 -m unittest -q test_calc
```

It copies your working tree, keeps the changed tests, puts every other changed file back to how it was where your
branch left `origin/main`, and runs the command there. **CAUGHT** (exit 0) means the command passes on your tree and
fails on the old source. **SURVIVED** (exit 1) means it passes on both, so nothing in it notices the change. Exit 2 means
the run says nothing: your tree was already red, the old source would not load, or the command could not run.
`bin/bugbait --help` has the details and the limits.

## 🧪 Does this test kill this mutant?

A test you just wrote for a mutant is only worth keeping if it passes on the real code and fails on the mutant.
`bugbait prove` checks exactly that, for one mutant and one command:

```sh
bin/bugbait prove calc.py 'a + b' 'a - b' -- python3 -m unittest -q test_calc
```

**PROVEN** (exit 0) means the command passed on the original and failed with the change. Otherwise it prints
`NOT PROVEN:` and one reason, each with its own exit code: the test fails on the original (10), passes with the mutant (11),
the mutant did not apply (12), a run timed out (13), the test is missing or cannot run (14), or the mutant does not compile (15). The file is put back byte
for byte whatever happens, Ctrl-C included. `--json` prints one line for scripts. Details: [Proving a test](docs/proving-tests.md).

## 📡 Remote workers

`mutbox` tars up your tree, pipes it over SSH to a worker, runs the batch there and streams the verdicts back.
Point it with `MUTBOX_HOSTS` or `MUTBOX_TRANSPORT`, or define an SSH host called `mutbox-worker`.

A worker keeps the `node_modules` folders it was sent, keyed by npm's hidden lockfile (and the generated Prisma
schema), so a later job sends one only when it changed. It does not compare the kept files with yours: after patching a package by hand, use
`mutbox run --no-modules-cache` ([details](docs/remote-workers.md#node_modules-is-sent-once)).

⚠️ `mutate-job` uses `mutbox-worker` automatically if that name resolves. Set `MUTATE_JOB_MUTBOX=off` to stay local.

⚠️ A temporary `HOME` does not hide your SSH setup, so `mutbox` contacts no box when `$HOME` is not your account's home,
and the batch runs locally. `MUTBOX_ALLOW_OTHER_HOME=1` overrides that
([why](docs/remote-workers.md#a-temporary-home-does-not-reach-your-boxes)).

A worker keeps its job folders and kept `node_modules` under one size budget, and job folders only for 24 hours: before
each job it drops the kept copy used longest ago, then the oldest finished job folders, until they plus an estimate for the
new job fit `MUTBOX_JOBS_MAX_GB` (default half the filesystem), and it refuses the job, so `mutate-job` runs it locally, when less than `MUTBOX_MIN_FREE_GB` would stay free. The unpacked tree is
deleted when the job ends. A worker installed before this needs `mutbox/install-worker.sh` run again to get it.

`mutbox health` checks every worker and exits non-zero when one is not fit to take a job: too little free disk or job
folders and kept `node_modules` over their cap, processes left behind by jobs that have ended, a smoke mutant that does not come back `CAUGHT`, or a Node smoke job that fails (a worker installed before
that job shows it as not run until `mutbox/install-worker.sh` is run on it again).
Add `--json` for one line of facts; it suits a cron job ([details](docs/remote-workers.md#checking-a-workers-health)).

⚠️ A worker runs the code you send it, with no sandbox. Read [docs/remote-workers.md](docs/remote-workers.md) first.

## 🚧 Limits

- The built-in generator, `mutation-generate`, is Python only and has a handful of operators
  ([what it skips](docs/generating-mutants.md#what-it-leaves-alone)). For anything else you decide the mutants.
  `mutation-propose` can ask a model to draft them, but it sends your diff to that model and its guesses are only as
  good as the model.
- A mutation is a literal text replacement, not a syntax-tree edit.
- CAUGHT means your command failed, not that it failed for the right reason. `--assertion-only` is stricter for jest and
  vitest JSON reports.
- Without `--isolate`, a batch edits files in place: leave the tree alone while it runs.
- With `--isolate`, ignored files and directories (`node_modules`, build output) are linked to the real ones, not copied.
- `--isolate` leaves env files (`.env`, `.env.*`, `*.env`, `.envrc`) out of the copy when they are ignored or untracked.
  `bugbait revert` and `mutate-job` leave them out too, and a remote worker is not sent the untracked ones. If your
  tests need them, add `--link-env` (all of these take it; a remote worker is never sent ignored files). Still shared with the copy: tracked env files, anything inside an ignored
  directory or an untracked nested repo (env files included), and every other ignored file, whatever secrets it holds.
  This is not a sandbox: your command runs as you and can open any file by its full path.
- Coverage-based test selection (NO-COVERAGE) only applies to Python files tested by `python3 -m unittest [-f|-b|-c|-v|-q] NAME...` or
  `python3 -m pytest [FLAG...] PATH...` (a path, a node id or a directory; flags without a separate value, such as `-q -x -s`, and
  `--name=value`). Any other pytest flag (`-k`, `-m`, `-p`, `-n`), or no path, runs the whole command. A line pytest runs in a fixture,
  in setup or teardown, or while collecting also runs the whole command, and so does a `--cov*` flag (a subset would fail a
  coverage threshold). A line run once by a lazy import belongs to the test that first imported it, as with unittest. Selection is per
  test file. `--per-test` (opt-in) makes it per test: a mutation runs only the tests (a pytest node id, a unittest test id) that ran its
  line, in the order the whole run ran them, and a CAUGHT is still re-run on the unchanged tree with that same narrowed command, so a
  subset that fails by itself reads FLAKY. A test with no id `unittest` can load by name (a module with `load_tests`, a class made inside
  a function), or more than 200 selected tests or 20000 characters of them, run as the names you gave (a class, module or package; a pytest file, node id or directory), not always the test file. A test that only reads the source file as
  text (a check of its contents), or runs the code in a child with `PYTHONPATH` dropped, does not count as reaching the line: with
  `--per-test` a mutation only such a test catches reads SURVIVED (3 of 2183 on the files in `docs/faster-judging.md`; 6 more are caught by a test that never runs the line, which no selection finds). With or without `--per-test`, `python3 -m unittest` takes `-f -b -c -v -q` (long forms `--failfast --buffer --catch --verbose --quiet`) and
  pytest `--noconftest` and `--doctest-modules` without losing the map; such commands used to run whole, so their verdicts can differ from before. A `--cov-fail-under` set in a pytest ini file is not seen: pass `--no-coverage-map` there.
- The same selection works for TypeScript and JavaScript sources run by `jest` or `vitest` (optionally behind `npx`, `[run]` for vitest):
  `jest [FLAG...] FILE...`, with flags only from `--runInBand -i --ci --silent --no-cache --forceExit --verbose --run --passWithNoTests`.
  (jest has no `--run`; vitest has only `--silent --no-cache --run --passWithNoTests`, and in the runs `mutate` builds they follow the test
  files, because vitest's `--silent` takes a value and refuses a test file as one).
  One coverage run per test file (jest's own coverage, vitest's v8 provider, both as `coverage-final.json`) gives each statement line the
  test files that ran it; a mutation then runs only those files, and a line none ran is NO-COVERAGE. Any other flag (`-t`,
  `--testPathPattern`, `--config`, `--shard`), a command with shell syntax, a failed coverage run, or a file the coverage never reported runs
  the whole command. Coverage needs the runner's coverage package (`@vitest/coverage-v8` for vitest). A line a test runs only through a
  config-level setup file counts for that test file's run. A line only a child process runs (a test that spawns `node cli.js`), or one
  whose transform has no source map, reads NO-COVERAGE. When one test file runs the line itself without checking it and another would catch
  the mutation only through a child process, only the first file runs and the mutation reads SURVIVED. Pass `--no-coverage-map` for such a suite. A `coverageThreshold` in the runner's
  config fails each per-file coverage run, so the batch falls back to the whole command (stderr says so). Each test file's run gets four times
  `--timeout`, one after another. The map is rebuilt on every batch.
- The map also narrows a command that first changes folder, `cd web && <one of the commands above>`, including the form `mutate-job` sends
  when it takes a batch given from `web/` to a box: it is narrowed as the same command run in `web/` is. Anything more (a second command after
  it, a `;`, a `||`, a variable in the folder name) runs whole.
- `mutate-job`'s "light lane" reads test timings that your own test runner would record with
  `bugbait.module_timings.record`. No runner ships here, so by default every job takes the one-heavy-job lock
  (`~/.cache/heavy-job.lock`).
- Without `--cmd`, `mutate-job` only guesses vitest or jest, from `package.json`.

**Not tried** when this README was written: macOS, Windows or WSL; Linux other than Ubuntu 24.04 and Debian (the
install test ran in containers, on one Ubuntu host's kernel, not in a virtual machine); installing a worker for real (dry
run only); and jest or vitest in the quick start.

## 🧪 Tests

    cd tests && python3 -B -m unittest discover -p 'test_*.py'

Standard library only, about 1,600 tests. One file, for example the scan tests:

    cd tests && python3 -B -m unittest -q test_scan

Files named `test_*_integration.py` start real processes and sleep, queue or kill them, so they take longer. A few tests
use `pytest` when it is installed and skip otherwise; `REQUIRE_PYTEST=1` turns that skip into a failure. In
`test_mutate_js_coverage` two tests run a real `jest` and two a real `vitest` (with `@vitest/coverage-v8`), found on `PATH` or in the
`node_modules` directory `MUTATE_TEST_NODE_MODULES` names; they skip otherwise, and `REQUIRE_JEST=1` and `REQUIRE_VITEST=1` turn that
skip into a failure. CI installs neither. What each file covers:

| Area | Test files |
|---|---|
| `mutate` and its checks, limits, report, cache | `test_mutate`, `test_mutate_check_js`, `test_mutate_js_coverage`, `test_mutate_verdict_cache`, `test_limits`, `test_report`, `test_module_timings`, `test_cli_safety` |
| `mutation-generate`, `mutation-propose`, `judge-score` | `test_mutation_generate`, `test_mutation_propose`, `test_judge`, `test_judge_seed` |
| `mutate-job`, `mutbox`, worker install | `test_mutate_job`, `test_mutate_job_integration`, `test_mutate_job_stats`, `test_mutbox`, `test_mutbox_modules`, `test_mutbox_health`, `test_mutbox_health_integration`, `test_mutbox_worker_install` |
| `bugbait scan`, `revert`, `prove` | `test_scan`, `test_revert`, `test_revert_integration`, `test_prove`, `test_prove_integration` |
| the stop hook | `test_stop_hook`, `test_stop_hook_integration`, `test_stop_hook_js`, `test_stop_hook_js_real` (skipped until `npm ci --ignore-scripts` in `tests/js-runners`) |
| the benchmarks (QuixBugs, real bugs) | `test_benchmark`, `test_quixbugs`, `test_quixbugs_integration`, `test_realbugs` |
| packaging | `test_packaging` |

## 🤝 Contributing and licence

See [CONTRIBUTING.md](CONTRIBUTING.md). [MIT](LICENSE) © matthewdbaldwin. No third-party code is vendored.
