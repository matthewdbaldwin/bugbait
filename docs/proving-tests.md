# Proving a test

`mutate` tells you whether a whole suite notices a change. `bugbait prove` asks the narrower question you have after
writing or drafting one new test for one mutant: is this test a real check for it?

    bugbait prove [--json] [--timeout SECS] [--test PATH] FILE OLD NEW -- CMD...

`FILE OLD NEW` is a mutant, the same triple as a `mutate` batch entry (`OLD` must occur in `FILE` exactly once). `CMD` is
the command that runs the candidate test. With `--test PATH`, `PATH` must exist and is added as the last argument of
`CMD`, so `--test tests/test_calc.py -- python3 -m unittest -q` runs that one file.

A test is **proven** when it passes on the original source and fails with the mutant. The command runs twice: first on
the unchanged file, then with `OLD` replaced by `NEW`. If the first run is red, the mutant is never applied.

| Verdict | Exit | Meaning |
|---|---|---|
| `PROVEN` | 0 | passes on the original, fails with the mutant |
| `NOT PROVEN: fails on the original` | 10 | the test is wrong or flaky; fix it before judging the mutant |
| `NOT PROVEN: passes with the mutant` | 11 | the test does not kill this mutant; make its assertion sharper |
| `NOT PROVEN: the mutant did not apply` | 12 | `OLD` is absent or occurs more than once in `FILE`, or `FILE` cannot be read; nothing ran |
| `NOT PROVEN: timeout` | 13 | a run was killed by `--timeout`; the reason says which one |
| `NOT PROVEN: the candidate test is missing or cannot run` | 14 | the `--test` file does not exist, or `CMD` could not start (shell exit 126 or 127) |
| `NOT PROVEN: the mutant does not compile` | 15 | `mutate --check` says the change does not parse (Python, JavaScript, TypeScript); nothing ran. Where it cannot judge the language, the run goes on. The Python check uses the Python that runs `bugbait`, so a mutant valid only in another version reads as not compiling |

Exit 2 is a usage problem or a crash (nothing was proven), and exit 3 means `FILE` could not be restored: the message names
where the original is saved. Otherwise `FILE` is restored byte for byte, also after an error, a timeout, or a signal (Ctrl-C
exits 130 after restoring). A file that becomes a symbolic link while `CMD` runs is not written through.

`--json` prints a single line instead of the output tail and verdict, for the seven outcomes above. Usage errors (exit 2), a
crash and a restore failure (exit 3) print text on stderr and no JSON line.

    {"proven": false, "outcome": "passes-with-mutant", "exit": 11, "reason": "NOT PROVEN: passes with the mutant (...)", "file": "calc.py", "warnings": []}

`outcome` is one of `proven`, `fails-on-original`, `passes-with-mutant`, `mutant-not-applied`, `timeout`, `test-unrunnable`,
`mutant-does-not-compile`.

A mutant can compile and still break loading, for example by importing a module that does not exist. The test then fails
for the wrong reason. When a PROVEN run's output holds SyntaxError, ImportError, ModuleNotFoundError, `Cannot find module`,
`error collecting` or the like, `prove` prints `WARN: mutant fails to load` and lists it under `warnings`. The exit stays 0:
this is a text match, so a test that asserts on those words can trip it.

Limits. A signal that stops `prove` restores `FILE` and ends `CMD` with what it started (exceptions at the end): it has 2 s
(`MUTATE_STOP_GRACE`) to clean up, then gets SIGKILL. Without `--timeout` `CMD` stays in `prove`'s process group, so Ctrl-C
reaches it from the terminal and it can read `/dev/tty`. With `--timeout` it runs in its own session: it cannot open
`/dev/tty`, and Ctrl-C is passed on to it. An edit made to `FILE` during those seconds does not stay: the original
goes back, and the edited copy is saved as `<saved original>.*.rewritten`, with both paths named on stderr. If that copy cannot
be read or saved, `FILE` is left edited and the exit is 3. Not covered: SIGKILL of
`prove` itself; with `--timeout`, a descendant that starts a session of its own; without it, one started with `env -i` or
that overwrites its own environment area, when the signal reaches `prove` alone. A test file that exists but holds no tests is judged by your runner's
exit code, and some runners exit 0 for it: pass `CMD` the selector of the one test you mean. The run mutates the file in
place, so do not run a full suite on the same tree at the same time.
