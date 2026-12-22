# Show surviving mutants on a pull request

`mutate --batch` can write what it found as a [SARIF 2.1.0](https://docs.oasis-open.org/sarif/sarif/v2.1.0/sarif-v2.1.0.html)
file. GitHub code scanning reads SARIF, so the mutants your tests did not notice show up as alerts on the lines they change,
in the pull request's checks and Files changed view.

Status: the workflow and the upload are shape-checked only (not run live against GitHub code scanning); the report is checked by hand against the SARIF required fields, not the published schema.

## The report

    mutate --isolate --batch mutants.json --report mutation.sarif -- python3 -m unittest -q

`--report` works with `--batch`, alone or with `--isolate` and `--shards`. The exit codes do not change: 1 still means a mutant
survived. The file is written after the run, whole or not at all.

One result per mutant that was not caught. A caught mutant is not listed.

| Verdict | `ruleId` | `level` |
|---|---|---|
| SURVIVED | `bugbait/survived` | warning |
| NO-COVERAGE | `bugbait/no-coverage` | warning |
| UNRESOLVED | `bugbait/unresolved` | warning |
| NOT-RUN | `bugbait/not-run` | error |
| FLAKY | `bugbait/flaky` | error |

Each result has:

- `locations[0].physicalLocation.artifactLocation.uri`: the file, relative to where `mutate` was started (a `file://` URI for a
  file outside that directory). With `--isolate` it is the real file, not the copy.
- `locations[0].physicalLocation.region.startLine`: the entry's `line`, else the line where `old` first starts.
- `message.text` and `properties.mutant` (`old` and `new`, in full): the change.
- `partialFingerprints["bugbait/v1"]`: a hash of file, old, new and which occurrence of old the entry changes (its `line` picks one, else the first). It holds no line number, so an alert stays the same alert when lines above it move, and the same text changed on two lines gives two alerts.

`runs[0].properties` holds the counts (`caught`, `survived`, `notRun`). A run with no survivors gives `"results": []`, which
closes the alerts an earlier run opened.

`--report` refuses to start (exit 2, nothing runs) when it cannot write the file. A batch that is refused, for example because
the baseline is red, writes no file, and removes an older one at the same path.

## The workflow

[`examples/mutation-survivors.yml`](examples/mutation-survivors.yml) is a workflow you can copy to
`.github/workflows/`. It uses only `actions/*` and `github/*` actions:

1. checks out your repository (full history, which `--isolate` needs) and bugbait,
2. runs your `mutants.json` with `--report`,
3. uploads the file with `github/codeql-action/upload-sarif`, even when survivors failed the step,
4. also keeps the file as a run artifact, for a repository without code scanning.

Change the batch file name and the test command. Keep the mutants to the diff: a list of 10 to 20 changes for the code the
pull request touches runs in minutes (see [Drafting mutants](drafting-mutants.md)).

Code scanning is free on public repositories. On a private one it needs GitHub Code Security; without it, drop the upload step
and read `mutation.sarif` from the run's artifacts, or any SARIF viewer.

This page covers the report and the workflow only. How to install bugbait for a project is not settled; the example fetches it
with a second checkout.
