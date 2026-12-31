# A Claude Code hook that mutation-tests what the agent just changed

`bin/bugbait-stop-hook` is a [Claude Code Stop hook](https://code.claude.com/docs/en/hooks). When the agent is about to
end its turn, it mutation-tests the Python, JavaScript and TypeScript source files changed in your working tree and, if any mutant survives, hands
the survivors back to the agent so it can write the missing test before it finishes.

It is **opt-in**: installing bugbait puts the script on your `PATH` and does nothing else. Claude Code runs it only
when a settings file says so.

## What it does

1. Reads the hook's JSON on stdin. If `stop_hook_active` is true (Claude Code is already continuing because of a Stop
   hook), or the hook is running inside itself, it exits at once. It never blocks twice in a row.
2. Lists the changed source files: `git diff` against `HEAD` (override with `BUGBAIT_HOOK_BASE`) plus untracked files that
   are not ignored. Only non-empty Python files and [JavaScript and TypeScript](#javascript-and-typescript) files are listed: Python
   files (`*.py`, or a name with no suffix whose first line is a `#!` naming
   python) that are not tests (`test_*.py`, `*_test.py`, `conftest.py`, anything
   under `tests/`, `test/` or `__tests__/`). A test file is never mutated. A symlinked source, or one under a symlinked
   directory, is skipped with a note: the temporary copy can keep such a link pointing at the real file.
3. For each file, most recently written first, up to `BUGBAIT_HOOK_MAX_FILES` (3): finds one test module (see
   [Which tests run](#which-tests-run)) and skips a file it already dealt with in this session with the same source,
   test, command and settings.
4. Runs a **canary**: one mutant that makes the file raise on import, through `mutate-job`. If the tests still pass,
   they are not running the temporary copy of this file (an installed package shadows it, or nothing imports it), so
   every verdict would be false. The file is skipped and nothing is sent. The raise goes after the module's docstring
   and `from __future__` imports, else before its first statement, so a shebang and a coding line stay where they are.
   When this step ends any other way than "caught", the file was not checked: later turns repeat the note, without
   running the canary again, until the file, its test module or a setting changes.
5. Has [`mutation-generate`](generating-mutants.md) write mutants of the changed lines, from rules and on this machine
   (an untracked file counts in full; a rename git records, as `git mv` does, counts only the lines
   changed with it, while a plain `mv` not yet added reads as a new file), up to `BUGBAIT_HOOK_MAX_MUTANTS` (8), and runs them with `mutate-job gate`. When
   that cap left candidates out, the output says `only N of M generated mutants run for FILE`. Which N is the
   generator's seeded sample, taking its rules in turn. (The sample changed with the arithmetic, drop-operand and
   drop-slice release: for the same file, seed and cap it picks different mutants from before, so mutant sets from
   older runs are not comparable.)
6. **Only with a model configured** (`BUGBAIT_ASK_CMD`, `BUGBAIT_MODEL_URL` or `BUGBAIT_MODEL`): runs
   `mutation-propose` on the file's diff (up to the same number of mutants again), drops any in another file and any the
   generator already made, and runs the rest as a second batch. A model that fails, is too slow, or whose batch gets no
   verdict is noted; the generator's survivors and caught mutants stand. `BUGBAIT_HOOK_GENERATE=0` turns step 5 off.
   A diff over 20000 characters goes in parts of at most that size (whole hunks where they fit): at most
   one part for each mutant allowed, which the parts share, and no new part once half the remaining budget is spent.
   What the parts bring back runs as one batch, and `the model saw K of N parts` says when some were left out.
   A `BUGBAIT_HOOK_MAX_DIFF` you set is a cap instead: a longer diff is not sent to the model at all, and 0 sends none.
   A value that is not a whole number is ignored, and the note says so.
   Mutants run in a temporary copy of the tree and never on a mutation box.
7. If a mutant survived, prints `{"decision": "block", "reason": ...}`. The reason is one header line and one line per
   survivor: `file:line  old -> new  (run: TEST COMMAND)`, with `[operator]` after `new` for a generated mutant, whose
   `old` can be a small fragment of the line. A survivor that cannot be matched to its entry is listed with `mutate`'s
   own line. Lines are added when the cap left candidates out and when the tree was not restored.
8. Otherwise lets the turn end, with a one-line `systemMessage` when something is worth saying.

## JavaScript and TypeScript

`.js .jsx .mjs .cjs .ts .tsx .mts .cts` files are checked the same way (canary, budget, file cap, one block), with these
differences. Tests, anything under `tests/`, `test/`, `__tests__/`, `__mocks__/` or `e2e/`, and `.d.ts` files are not mutated.

- **Mutants come from the model only.** There are no rules for these languages yet, so with no model configured such a
  file is skipped with a note.
- **Runner:** the nearest `package.json` above the file that depends on `vitest` or `jest` (vitest when it has both),
  and the nearest `node_modules/.bin` binary. Nothing is installed. An `esbuild` or `typescript` must be in reach too, so
  that `mutate --check` can refuse a mutant that does not parse or compiles to the same code.
- **Tests:** files named `*.test.*` or `*.spec.*`, or files in `__tests__/` that declare a `test`, `it` or `describe`
  (helpers there are not run), of the same package. At most 3, and the note
  says when more were found. First the tests added or edited since `BUGBAIT_HOOK_BASE` (untracked ones too), whether
  or not they import the file: a route test often loads the whole app. Then the others that have the file's name (not
  for `index`) or import it by a relative path or `@/`. In each group, those come first that have the name or import
  it, then by name before import, then the nearest. Imports are read from the text: no bundler aliases but `@/`, and no re-exports are followed. A changed test that
  never loads the file is run too; if none of the chosen tests loads it, the canary says so and the file is skipped.
- **`e2e` and `integration` tests are never chosen:** those under a directory with `e2e` as a word of its name
  (`e2e-tests/`, `web-e2e/`), under `db-integration/` or `api-integration/` (in either word order, so `integration-db/` too), under a test directory for integration
  (`integration/`, `integration-tests/`, `tests/crm-integration/`), and those named `x.e2e.test.js` or
  `x.integration.test.js`, in any case. With vitest, which takes a path as a part of a path, a test whose path is part
  of one of theirs is left out too. Another directory with `integration` in its name, such as a `crm-integration/` or
  `payment_integration/` folder, is taken for a feature folder and its tests are run. A test of that kind under another
  name is not recognised. Mutated code runs against whatever the chosen tests connect to: a test that writes to a real
  database or service will do so with broken code.
- **Command:** `node_modules/.bin/jest --ci --runInBand --runTestsByPath FILE..` or `CI=true node_modules/.bin/vitest
  run FILE..`, from the package's directory. The CI settings stop the run of your unchanged tree from writing new
  snapshot files into it. `BUGBAIT_HOOK_TEST_CMD` is for Python files and is not used here.

## Which tests run

The hook runs one test module per file. The first of these that finds one wins:

1. by name, `test_STEM.py` or `STEM_test.py`, with `-` in a script's name read as `_`;
2. a test module that imports the file (a standard module's name, such as `logging`, does not count);
3. a test module that imports a package of the file's, when that package's own imports lead to the file (a private
   module tested through the public one);
4. for a script with no suffix, which cannot be imported, a test module with a string that is its name, or a path
   ending in its directory and name.

Among several, a name that holds the stem wins, then one beside the file, then the one sharing the most leading
directories with it. Finding reads the test files' syntax and runs nothing; the canary then shows whether the module
chosen runs the file at all.
A test that imports relatively (`from . import x`) counts what its package's `__init__.py` imports, and is run with
`-t` set above the package so that import works.

The default command is `python3 -B -m unittest discover -f` on that module. When the module has tests `unittest` does not
see (`def test_*` at module level, or a `Test*` class with no base but `object`), it is `python3 -B -m pytest -q -x` on it, if that
`python3` can find pytest; otherwise the file is skipped with a note (a module that also has `unittest` classes runs
under `unittest`). pytest loads the project's `conftest.py` files and every installed pytest plugin.

The default test command puts the directory the file's package is imported from (the first parent without an
`__init__.py`, so `src/` in a src layout) ahead of anything installed, then the repository root.

It also stops at the first failing test (`unittest discover -f`): one failure is enough to call a mutant caught, so
the tests after it are not run. `BUGBAIT_HOOK_TEST_CMD` is run as written. Add the flag yourself to get the same,
for example `python3 -B -m unittest -f {test}` or `python3 -B -m pytest -q -x {test}`. In a src layout with the package
not installed, start either one with `PYTHONPATH=src `. A `unittest -f NAME...` command and `pytest -x` keep the coverage map (a mutation runs only the test files that ran its line, and a line
no test ran is labelled NO-COVERAGE); `unittest discover -f` has no list of names and so no map.

The whole hook has a wall-time budget (`BUGBAIT_HOOK_BUDGET`, 300 s, at least 20). Every failure of its own lets the
turn end.

## Before you turn it on

- **The tests run as you, outside Claude Code's permission prompts.** A Stop hook is your own command: nothing asks
  before the test modules it picks are run, including ones the agent has just written. A module picked by what it imports
  may be one you would not have run by hand.
- **The temporary copy is not a sandbox.** It is made by `mutate --isolate`, which copies tracked and untracked files
  but links ignored files and directories (`node_modules`, build output, caches) to the real ones. A test that writes
  there writes to your real tree. A test that opens an absolute path reaches the real file.
- **With no model configured nothing is sent anywhere.** With one configured, the diff of each changed file goes to it
  in requests of up to 20000 characters; a longer diff is sent in several, up to one for each mutant a model may add
  (8). Set `BUGBAIT_HOOK_MAX_DIFF` to cap what is sent: a diff longer than that is not sent.
- **The repository is the one the agent's working directory is in.** If the agent has changed into another repository,
  that repository's changes are tested and its diff is sent. Install the hook per project, or only where that is fine.
- **Cost.** Each file takes a canary run and then the mutant run, each with its own baseline of the test module, and
  a second mutant run when a model adds mutants. The
  mutant runs wait for bugbait's one-heavy-job lock (`HEAVY_LOCK`); if another job holds it for the whole budget the
  file is left and the note says so. The canary waits first, so usually that happens before anything is sent. If the
  lock is taken between the canary and the mutant run, the model call has been paid for and the next turn repeats it.

## Turning it on

No model is needed. Add this to `.claude/settings.json` (a project) or `~/.claude/settings.json` (all projects):

```json
{
  "hooks": {
    "Stop": [
      { "hooks": [ { "type": "command", "command": "bugbait-stop-hook", "timeout": 330 } ] }
    ]
  }
}
```

`timeout` is in seconds and must be above `BUGBAIT_HOOK_BUDGET`. From a checkout, give the full path to
`bin/bugbait-stop-hook`. To turn it off, remove the entry.

To have a model add its own mutants, point `mutation-propose` at one (see [Drafting mutants](drafting-mutants.md)), for
example in your shell profile: `export BUGBAIT_ASK_CMD='your-model-command'`.

Claude Code itself stops honouring a Stop hook that blocks eight times running without a tool call in between; the
`stop_hook_active` guard keeps this hook far below that.

## Failure table

One row per step that can fail. Every row but `survived` ends with the turn allowed to end. "Recorded" is the outcome
code in `<git common dir>/bugbait-hook/log.jsonl` (counts only: time, outcome, number of files and mutants, survivors,
wall seconds; no source, path or diff). "Note" is the one line shown to the user; none means the hook is silent.
"Again" says whether the next turn retries the same content: an outcome is remembered per session by a hash of the
source, the test module, the command and the settings (the model, its URL and API key, the timeouts, limits, budget and
`BUGBAIT_HOOK_GENERATE`; only the hash is stored), so a failure is not repeated (and the diff not sent again) until one of those changes. A fix
elsewhere, such as a helper that made the tests fail, does not change the hash. A timeout that this turn's budget
caused is retried, including one after a wait for the heavy lock, unless survivors were found: those block once.
The same goes for the model's mutants: when they could not be run for a reason that is retried, the whole file is
checked again, and the note says `model mutants of FILE not tested`. What is checked is saved file by file, so a later
failure does not lose it. The "were caught" note is given only when there is nothing else to report (no survivor,
skipped or left-over file, or failure of the check itself). It can be followed by how many candidates the cap left out
and by what went wrong with the model's mutants, which it does not count. It speaks only of the files checked in that turn: it says nothing
about a file checked in an earlier one, and is not a statement that every change of the session is covered.

"Noted again" means the canary step ended that way, or the test command was refused before it: nothing is run or sent, and each later turn shows the same note
(also beside the "were caught" note of other files) until the hash changes.

| Step | Code | What happens next | Note | Again |
|---|---|---|---|---|
| Already continuing from a Stop hook | `reentered` | Exits at once | none (not logged) | - |
| Hook started inside a hook (`BUGBAIT_HOOK_ACTIVE`, set for every child the hook starts) | `reentered-env` | Exits at once | none (not logged) | - |
| git cannot run | `git-unavailable` | Allow | "git is not available here" | yes |
| Not a git tree, or git errors | `git-failed` | Allow | "git failed: ..." | yes |
| `BUGBAIT_HOOK_BASE` names no commit | `bad-base` | Nothing tested, nothing sent | "... does not resolve to a commit" | yes |
| No changed source file (only tests, other languages, ignored or empty files) | `no-changes` | Allow | none | yes |
| Every changed file already dealt with | `already-checked` | Allow | none | - |
| Source is a symlink, or under one | `symlink` | File skipped, never written | "FILE skipped: it is a symlink, or under one" | no |
| Changed file with no test module | `no-test` | File skipped | "no test module found for FILE" ("no test file" for JavaScript and TypeScript) | no |
| A JavaScript or TypeScript file and no model configured | `no-model` | File skipped | "FILE skipped: mutants for JavaScript and TypeScript need a model" | no, until a model is set |
| No `package.json` above it depends on vitest or jest, or the runner is not installed | `no-runner` | File skipped | "FILE skipped: ..." | no |
| No `esbuild` or `typescript` to check its mutants with | `no-checker` | File skipped, nothing sent | "FILE skipped: no esbuild or typescript to check mutants with" | no |
| File's diff over 20000 characters, `BUGBAIT_HOOK_MAX_DIFF` unset | (in the note) | The model gets it in parts; the generator reads it whole (Python only) | "the model saw K of N parts of FILE's diff" when some were left | only if the budget left parts out |
| File's diff over a `BUGBAIT_HOOK_MAX_DIFF` you set | `huge-diff` | Not sent to the model; the generator reads it whole (Python only: a JavaScript or TypeScript file then gets no mutant) | "FILE not sent to the model: its diff is over BUGBAIT_HOOK_MAX_DIFF (N)", or "... BUGBAIT_HOOK_MAX_DIFF is 0" | no |
| Only pytest can run the module's tests and `python3` cannot find it | `no-runner` | File skipped | "FILE skipped: TEST needs pytest, which python3 cannot import" | no, until the command changes |
| The test command runs no test (exit 5, or jest or vitest finding no test file) | `no-tests` | Nothing mutated | "no mutants run for FILE: its test command ran no tests" | noted again |
| More changed files than `BUGBAIT_HOOK_MAX_FILES` | (in the note) | Newest N are tested | "N more changed file(s) not tested" | yes |
| The cap left generated candidates out | (in the note) | A sample of N is run; a block says so too | "only N of M generated mutants run for FILE" | no |
| The changed lines hold nothing the generator can mutate, and no model adds any | `nothing-to-mutate` | Allow | "no mutant to make on the changed lines of FILE" | no |
| `mutation-generate` fails or times out | `generate-failed` | The model's mutants, if any, are still run | "mutation-generate could not run for FILE (its error)" or "... timed out on FILE" | only after a timeout |
| The test command has a full-suite shape (`mutate --limits` names them) | `job-problem` | File skipped, nothing run or sent | "... its test command runs the full suite (SHAPE)" | noted again |
| Under 15 s of budget left for the next file | `budget` | Remaining files skipped | "out of time before ..." | yes |
| Heavy-job lock held until the budget ran out | `lock-busy` | Job cancelled, remaining files skipped | "... held the heavy-job lock ..." | yes |
| `mutation-generate`, `mutation-propose` or `mutate-job` not found | `tool-missing` | Allow; with only `mutation-propose` missing the generator's verdict stands | "... was not found" | yes |
| The tests pass with the file made unimportable (but see `no-tests` for a jest or vitest run that found no test file), or it is not UTF-8 | `not-imported` | File skipped, nothing sent | "the tests do not run the copy of FILE" | noted again |
| The canary gets no verdict (flaky tests, say) | `canary-failed` | File skipped, nothing sent | "the canary for FILE got no verdict ..." | noted again |
| Baseline red (the test module already fails) | `baseline-red` | Nothing mutated | "no mutants run for FILE: baseline red ..." | noted again |
| The model cannot be reached or run, or its reply holds no list | `propose-failed` | The generator's verdict stands (JavaScript has none: no mutant runs; TypeScript still runs the [fixed operators](typescript-operators.md), and the file is not reported as caught) | "mutation-propose could not run for FILE (its error)" | no |
| Model too slow | `propose-timeout` | The generator's verdict stands (JavaScript has none: no mutant runs; TypeScript still runs the [fixed operators](typescript-operators.md), and the file is not reported as caught) | "the model did not answer in time for FILE" | only if the budget shortened the wait |
| Every proposed entry rejected by `mutate --check`, or in another file | `propose-empty` | The generator's verdict stands (JavaScript and TypeScript have none: no mutant runs) | "no usable mutant proposed for FILE" | no |
| Batch file missing or unreadable after a good exit | `propose-invalid` | The generator's verdict stands (JavaScript and TypeScript have none: no mutant runs) | "mutation-propose wrote no usable batch for FILE" | no |
| Another `mutate-job` refusal (bad batch, limits, died, cancelled) | `job-problem` | Nothing counted | "no mutants run for FILE: PROBLEM" | noted again if from the canary, else no |
| Run outlasts the budget, or the job-cap kills it | `job-timeout` | Job cancelled (`mutate` restores its files); survivors it had printed are handed back (`survived`, and the file blocks once; the reason says how far it got, and later turns repeat that without running it again), nothing else is judged and the model is not asked after it. A model run stopped this way, or with mutants that got no verdict, leaves the file not clean | "... timed out and was cancelled after D of N mutants had a verdict", or with survivors "only D of N mutants for FILE had a verdict before the budget ran out" | without survivors, only if another file or the heavy lock took part of the budget; else noted again if it was the canary |
| `mutate-job`'s result cannot be read | `result-unreadable` | Nothing claimed | "... could not be read ..." | yes |
| `mutate-job` says the tree was not restored | `not-restored` | Allow, or block if it also lists survivors | "check git status" | yes |
| Some mutants got no verdict and none survived | `partial` | Not reported as caught | "only C of T mutants got a verdict" | no |
| Mutants ran, some survived (also when others got no verdict) | `survived` | **Block once** with the survivors | the block reason | no |
| Mutants ran, all caught | `clean` | Allow | "N mutant(s) in the files checked this turn were caught: FILES" (a count of files when the names are long) | no |
| The hook is sent SIGTERM, SIGHUP or SIGINT | `killed` | The model command is killed, the mutation job cancelled, temporary files removed. Survivors already found, the generator's for the same file included, still block | "stopped before it finished" | yes, survivor files included |
| An error in the hook while checking one file | `hook-error` | That file is left; the others are still checked | "hook error (ExceptionName) on FILE" | yes |
| Anything else unexpected in the hook | (none) | Allow | "hook error (ExceptionName)" | yes |

A state file or log that cannot be read, is not the expected shape, or cannot be written is ignored. Whether Claude
Code reads the output of a hook it has stopped is not something the hook can rely on, so a stopped hook's survivor
files are checked again. A hook killed with SIGKILL can do none of the clean-up: it can leave a `bugbait-hook-*`
directory (readable by you only) holding a diff in the temporary directory, a running model command, and a mutation
job that runs on until its `--job-cap`.

## What it deliberately does not do

- Install itself, edit settings, or run unless you configure it.
- Mutate or send test files, or any file other than the changed Python, JavaScript and TypeScript sources.
- Block more than once per stop, or wait past its budget by more than the few seconds it takes to cancel a job.
- Use a mutation box or any other machine, even if `mutbox` is set up.
- Send anything anywhere unless a model is configured.
- Guess a test command beyond `unittest` and `pytest`, or install either. `BUGBAIT_HOOK_TEST_CMD` (run from the repo
  root; `{test}` becomes the module's repo-relative path, and nothing else in your command changes) replaces both.
- Run more than one Python test module per file, or follow `conftest.py` or `sys.path` changes to work out an import.
- Run the full suite, or judge equivalent mutants (a survivor may be one; the agent decides).
- Know which changes belong to this turn. It tests what differs from `HEAD` and has not been dealt with in this session.
- Report a file it skipped as clean.

## Design decisions

1. **What counts as changed.** A Stop hook is not told what changed in the turn, so the hook takes the diff against
   `HEAD` plus untracked files and remembers by content hash what it has dealt with. A snapshot taken at prompt time
   would be exact but needs a second hook. If the agent commits mid-turn the diff against `HEAD` is empty: set
   `BUGBAIT_HOOK_BASE` to the branch point.
2. **Blocking.** `decision: block` is used because it puts the survivors in front of the agent before the turn ends.
   `stop_hook_active` bounds it to once.
3. **Languages.** Python has rule-based mutants. TypeScript has the model's and four
   [fixed operators](typescript-operators.md) that `mutation-propose` drafts beside them; JavaScript has the model's only.
   Both need a model configured, since that is when the hook calls `mutation-propose`. The runners' own related-test commands are not used: they can pick far more files than test the change.
4. **Generator first, model optional.** A model asked for a few mutants can miss the obvious ones: for
   `return 0 if total >= 50 else 5`, tested only with 100, one caught mutant reads as "all caught" while `>=` to `>` and
   `5` to `6` survive. Rules give the same mutants every time, locally. The model, only the one already configured for
   `mutation-propose` (the hook adds no default), adds to them. Its mutants run as a second batch, after the
   generator's, so nothing it does can take the generator's verdict with it; the price is a second baseline.
5. **Mutation box.** Never used from here: it would ship the tree to another machine on every turn.
6. **Finding the test module.** Name, then imports; a file with neither is skipped with a note. A wrong match costs
   little: the canary skips a module that does not run the file.
7. **After the agent adds a test.** No recheck in the same stop. The changed test makes the hash differ, so a later
   turn checks the file again.
8. **State and log.** In the git common dir, never in the working tree, so `git status` is unchanged and worktrees of
   one clone share them.
9. **The cap.** A sample of `BUGBAIT_HOOK_MAX_MUTANTS` keeps a turn affordable, and the output says `only N of M` so
   that "caught" is not read as "all caught". The generator's batch is not held to `mutate --limits` (one mutant per
   line), which would leave out most of a one-line function; the hook refuses a full-suite test command itself.
10. **Equivalent mutants.** Rules make some that no test can catch. A file blocks once and is then remembered by hash,
    so they cannot loop the agent.
11. **The second job does not time the tests again.** The canary's job measured them, and its per-mutant limit is passed
    on (`--timeout`), which saves two runs of the module.
