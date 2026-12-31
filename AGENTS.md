# bugbait for coding agents

bugbait breaks your code on purpose and checks that your tests notice. Use it after you write or change tests, to find out
whether they can fail. Python 3.12+, git, standard library only.

## Set up (one command)

    pipx install bugbait      # or, from a checkout: pip install . in a virtual environment

From a checkout instead: `export PATH="$PWD/bin:$PATH"`. Then `mutate`, `mutate-job`, `bugbait` and the rest are on the PATH.
Each tool prints its manual with no arguments or `--help`.

## The three things to do

1. **Does this one change get noticed?**

       mutate price.py 'qty >= 10' 'qty > 10' -- python3 -m pytest -q

   `CAUGHT` (exit 0) means a test failed, as it should. `SURVIVED` (exit 1) means no test noticed: write one. The file is
   put back byte for byte whatever happens.

2. **Do my new tests need my change?**

       bugbait revert origin/main -- python3 -m pytest -q

   `CAUGHT` means the tests fail on the old source, so they test the change. `SURVIVED` means they pass without it.

3. **Test a whole repo, and only what changed next time.**

       bugbait scan -- python3 -m pytest -q -x

   Exit 0 every mutant caught, 1 a survivor, 2 a problem (for example the tests are red before anything is changed). Add
   `--json` for one line of facts. Survivors are the mutants to write tests for.

To check that a new test kills a given mutant: `bugbait prove FILE OLD NEW -- CMD`.

## Rules that keep your files safe

- Run bugbait from the repository root with a test command that passes first; a red baseline is exit 2 and nothing is judged.
- `mutate --isolate` works in a throwaway copy, so you can keep editing while it runs (needs a git repo with a commit).
- Exit codes: `0` all caught, `1` a survivor, `2` a problem, `3` a file could not be restored (stderr names the saved original).
- In a batch, a catch that also fails on the unchanged file reads `FLAKY`: not a catch, fix the flaky test first.

## Run the tests

    cd tests && python3 -B -m unittest discover -p 'test_*.py'

One file: `cd tests && python3 -B -m unittest -q test_scan`. Standard library only. See [CONTRIBUTING.md](CONTRIBUTING.md).
Use `REQUIRE_PYTEST=1` to make the tests that need pytest fail instead of skipping when it is missing.
`REQUIRE_NODE=1` does the same for the Node smoke tests in `test_mutbox_health_integration`.
`REQUIRE_JEST=1` and `REQUIRE_VITEST=1` do the same for the real-runner tests in `test_mutate_js_coverage` (`MUTATE_TEST_NODE_MODULES=DIR` points them at a `node_modules`).

More: [README.md](README.md) for every tool, [docs/](docs/) for each in depth.
