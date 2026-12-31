# Drafting mutants

`mutate` runs the mutations it is given. This page is about the step before: deciding **which** changes to try for a diff.
For Python, [`mutation-generate`](generating-mutants.md) can write them from fixed rules. To choose them with judgement,
in any language, there are three ways, and you can mix them.

| Way | Who drafts | Needs |
|---|---|---|
| [By hand](#by-hand) | you | nothing extra |
| [With a coding agent](#with-a-coding-agent) | the agent, in its own session | an agent that can run shell commands |
| [With `mutation-propose`](#with-mutation-propose) | any model you point it at | a model server or a command that talks to one |

Whoever drafts, the same thing protects you: nothing a model wrote reaches `mutate` until `mutate --check` has accepted
it, so a bad guess costs a rejected line. It does not make the batch safe to run unread: `mutate` puts each `new` text
into your file and runs your tests, so a model steered by text inside the diff (a comment, a string) could write code
there that your tests then execute. Read the batch before you run it, as you would read a patch.

## Before any of them: install and prove it works

You need Linux, Python 3.12 or newer, git, and whatever your own tests need.

    git clone https://github.com/matthewdbaldwin/bugbait.git ~/bugbait
    export PATH="$HOME/bugbait/bin:$PATH"       # add this to your shell profile too
    mutate --help | head -5                      # prints the manual: it is on your PATH

Then do the tiny example in the [README quick start](../README.md#-quick-start) once. It takes a minute and shows you
what CAUGHT and SURVIVED look like.

A batch is a JSON list of `{"file", "old", "new"}` entries (an optional `"label"` names one). `old` is text copied from
the file, found exactly once; `new` replaces it. `mutate --check batch.json` says whether every entry applies, and runs
nothing. In Python files it also rejects a `new` that does not parse and one that leaves the program the same (a comment,
spacing or brackets only), so a model's cosmetic edit never shows up as a survivor. TypeScript and JavaScript files get the same two checks by
transpiling with the tree's own `esbuild` (else `typescript`): a comment, spacing or type-only edit is BAD.

## By hand

Read the diff. For each line it **added**, ask what a wrong version would look like (a flipped comparison, a dropped
guard, a changed constant, a removed call) and write that as an entry. Keep to the lines the diff added, one entry per
line, and leave tests and comments alone. Then:

    mutate --check mutants.json
    mutate --isolate --batch mutants.json -- python3 -m unittest -q test_thing

## With a coding agent

Two parts: tell the agent how bugbait works once, then give it the job for each change.

### 1. Give the agent the rules (once per project)

Add this to the file your agent reads at the start of a session (`AGENTS.md`, `CLAUDE.md`, or its equivalent). It is
written to be pasted as is:

````markdown
## Checking that tests can fail (bugbait)

`mutate` is on PATH (from the bugbait checkout). It applies one text change to a file, runs a test command, and puts
the file back. A change the tests do not notice is SURVIVED, and means the tests do not guard that line.

To check a change:
1. Draft up to 18 mutations, one per decision the diff ADDED: a flipped comparison, a dropped guard, a swapped
   constant or default, a removed call. Never in a test file, a fixture, a comment or a string that is only shown.
   Write them as a JSON list of {"file", "old", "new", "label"}. `old` must be copied exactly from the file and occur
   exactly once there; two entries must not start on the same line.
2. Run `mutate --check mutants.json --limits`. Fix every line it marks BAD. It runs nothing.
3. Run `mutate --isolate --batch mutants.json -- <the ONE test file or module that covers the changed file>`.
   Never the whole suite per mutation. Run it with `MUTATE_JOB_MUTBOX=off` set, so it stays on this machine.
4. For each SURVIVED line, write a test that goes red with that change, then run it again. If a survivor changes no
   behaviour, say so in your report instead of adding a test.
5. Report the final line ("N caught, M survived") and the labels of any survivor you left.
Exit codes of `mutate`: 0 all caught, 1 a survivor, 2 a problem (a red baseline, a bad batch), 3 a file could not be
restored (stop and tell the user: stderr names the saved original).
Do not use `mutbox` or any remote worker unless the user asked for it.
````

Why those rules: `--isolate` keeps your working tree untouched while mutants run. `MUTATE_JOB_MUTBOX=off` matters
because `mutate-job` sends the batch to a host called `mutbox-worker` if one resolves in your ssh config, and a worker
runs what it is sent with no sandbox ([remote workers](remote-workers.md)); an agent should not do that by surprise.

### 2. Give it the job

    Check the tests for my change with bugbait. The diff is `git diff main...HEAD`; the tests are in tests/.
    Follow the bugbait section of AGENTS.md. Don't change source files, only add tests.

If the agent should use a model server you control rather than draft the list itself, tell it to run
`mutation-propose` (next section) and give it the settings in its environment, never in the prompt.

### If you are the agent's operator

- Run the agent in a checkout you can throw away, or a git worktree.
- Don't hand it credentials it does not need. An agent that can run `ssh` can reach every box you can.
- Read the survivors yourself once. An agent that "fixes" a survivor by weakening the mutation has not fixed anything.

## With mutation-propose

`mutation-propose` sends the diff to a model, asks for a batch, throws away every entry that does not pass
`mutate --check`, and writes the rest. The model never runs anything.

    mutation-propose --repo . --base main --out mutants.json --cmd 'python3 -m unittest -q test_thing' \
        --url http://localhost:11434/v1 --model YOUR-MODEL

`--base REF` takes the diff from `git diff REF...HEAD`; `--diff FILE` takes a diff you saved. `--cmd` makes the check
also judge the batch with `--limits`. `--max N` caps the list (default 12). It prints one JSON line, for example
`{"asked": 9, "valid": 7, "rejected": [{"index": 3, "reason": "..."}], "out": "mutants.json"}`, and exits 0 when it wrote
a batch, 1 when no entry survived the check (an older file at `--out` is left alone), 2 when it could not get an answer.

**The diff, up to 60000 characters, leaves your machine for the server you name.** Use a local server for private code.

On TypeScript files it also drafts four operators by rule, with no model (`?.`, `??`, a dropped `await`, a removed narrowing
check). They share `--max` with the model: see [the TypeScript operators](typescript-operators.md).

### Pick a model, one of three ways

The first match wins: `--ask-cmd`, then `--url`/`--model`, then `BUGBAIT_ASK_CMD`, then `BUGBAIT_MODEL_URL`/`BUGBAIT_MODEL`.

**A server that speaks the OpenAI chat-completions format.** Most do: Ollama, llama.cpp's `llama-server`, vLLM, LM Studio,
and the hosted OpenAI API. bugbait posts to `URL/chat/completions`. Set it once in your shell profile:

    export BUGBAIT_MODEL_URL=http://localhost:11434/v1    # the default, so unset is the same
    export BUGBAIT_MODEL=the-model-name                   # required; there is no default
    export BUGBAIT_API_KEY=...                            # only if the server wants one; an empty value counts as unset

- The key is read from the environment only. There is no flag for it, so it stays out of your shell history and `ps`.
- A key is refused over plain `http://` to any host that is not a loopback address (`localhost`, `127.x.x.x`, `::1`). Use `https://` for anything else.
- A key with a control character in it (a trailing newline from a file) is refused and never printed.
- Proxy variables (`http_proxy` and the like) are ignored on this route, so the key never goes to a proxy. If you must go through one, use the command route.
- The key is not passed to a command or to `mutate`.
- A redirect from the server is not followed, so the key cannot be passed on to another host.
- Hosted OpenAI: `BUGBAIT_MODEL_URL=https://api.openai.com/v1`, a model name from their list, and your key.
- Ollama: start it (`ollama serve`), fetch a model (`ollama pull NAME`), and give the server room for a long diff, since it
  cuts the prompt to a small window by default without saying so: `OLLAMA_CONTEXT_LENGTH=32768 ollama serve`.
- Other servers: check their docs for the base URL; it is the part before `/chat/completions`.

**A command.** For anything that is not that format, such as Anthropic's own API or a CLI you already use, give a command
that reads the prompt on **stdin** and prints the reply on **stdout**. It is split the way a shell would (quotes work;
pipes and redirects do not), so put anything fancier in a small script.

    export BUGBAIT_ASK_CMD="ollama run YOUR-MODEL"
    # or any wrapper:
    export BUGBAIT_ASK_CMD="$HOME/bin/ask-my-model"

A script for a model with its own client library, `ask-my-model`:

    #!/bin/sh
    exec my-llm-client --model fast "Follow the instructions at the top of the input."

The prompt starts with the instructions, so a command that takes the prompt as input needs no extra words from you.

### Learn from past runs (optional)

Name a log file and `mutation-propose` keeps counts of how each proposer's mutants fared:

    export BUGBAIT_PROPOSER_LOG=~/.local/state/bugbait/proposer.jsonl     # or --log PATH on each command
    mutation-propose --base origin/main --out batch.json --cmd "python3 -m unittest -q"
    mutate --batch batch.json -- python3 -m unittest -q | tee run.txt
    mutation-propose --record run.txt          # adds a caught or survived row for each mutant it proposed
    mutation-propose --report                  # counts per proposer and prompt version (--json for a line of JSON)

Each row has the proposer (`model:NAME`, or `cmd:PROGRAM` without its arguments), a prompt version (it changes when the
built-in prompt does) and a class: `ok`, `bad` (`mutate --check` refused it), `equivalent` (`--check` says it leaves the
program the same), then `caught` or `survived` once you record a run. No source, diff, file name or key is stored, only
counts and a random id; the file is yours, created readable by you alone, and never sent anywhere. Entries written to
`--out` carry that id (`pp-` and 12 hex digits) in `"id"`; `mutate` shows it in brackets after each verdict.

Once a proposer has 10 or more logged mutants on the current prompt version, its next prompt gets one short paragraph
(at most 600 characters) before the diff, naming its two worst classes among bad, equivalent and survived (each 10% or
more of its mutants) with a one-line hint for each. That is all it does: it does not edit the prompt otherwise, and
`mutate --check` still decides what is kept. A log that is missing, corrupt or unwritable never stops a run (rows that
do not read are skipped and counted; an unwritable log is a warning). Editing the built-in prompt starts a new
version, so earlier counts stop feeding back. Delete the file to start over.

### Run what it wrote

    mutate --check mutants.json
    mutate --isolate --batch mutants.json -- python3 -m unittest -q test_thing

### When it does not work

| It says | What it means | Try |
|---|---|---|
| `no model is set` | no `--model`, no `BUGBAIT_MODEL`, no command | set one of the three ways above |
| `cannot reach http://…/chat/completions` | nothing is listening, or a typo in the URL | start the server; use the URL up to `/v1` |
| `answered 401` / `404` | wrong key, or a model name the server does not have | check the key, `BUGBAIT_MODEL` |
| `plain http to another host` | a key was set and the URL is not https | use `https://`, or a local server |
| `did not answer in the chat-completions format` | the URL is a web page or another API | point at the OpenAI-style base URL |
| `the model's reply holds no JSON list` | the model talked instead of answering, or ran out of room while "thinking" | a larger model; raise the server's output limit; try again |
| `no entry passed mutate --check` (exit 1) | every `old` text was wrong or not unique | stderr lists each reason; a bigger model copies text more exactly |
| a short list, many `REJECTED` lines | a small model misquotes the source | raise `--max`, or draft the rest by hand |
| `timed out` | a command took longer than `--timeout` (900 s), or a server sent nothing for that long | `--timeout 1800`, or a faster model |
