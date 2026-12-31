# Fixed TypeScript operators in mutation-propose (design note)

A model asked for a few mutants of a TypeScript diff can miss the plain ones, and `mutation-generate` reads Python only.
So `mutation-propose` also drafts four operators by rule, with no model call (`bugbait/tsops.py`), on the lines the diff
added to a `.ts`, `.tsx`, `.mts` or `.cts` file that is not a test or a `.d.ts`.

| Operator | Change | Label |
|---|---|---|
| optional chain | `a?.b` to `a.b`; `f?.(x)` to `f(x)`; `a?.[0]` to `a[0]` | `?. to .` |
| nullish | `??` to `\|\|`, every one on the line at once, since `a \|\| b ?? c` does not parse | `?? to \|\|` |
| await | dropped (not `for await`, not `await using`) | `drop await` |
| narrowing check | the check stops filtering (below) | `remove narrowing check` |

A narrowing check is one of `typeof x === "..."`, `x != null`, `x !== undefined`, `x instanceof Y`, `"k" in x` or
`Array.isArray(x)` standing as a whole operand, and the `!x` of `if (!x)` or `if (!x || ...)`. "Removed" means the
condition around it stays and the check no longer decides anything: one that lets values through (`===`, `!==
undefined`, `instanceof`, `in`, `isArray`) becomes `true`; one that turns them away (`!==` on `typeof`, `== null`,
`!x`) becomes `false`. So `if (!user) return;` becomes `if (false) return;`. A `typeof` compared with `"undefined"`
turns values away when it is `===`, so there the two are swapped.

## Sharing the cap

The stop hook passes `--max 8` (`BUGBAIT_HOOK_MAX_MUTANTS`); by hand the default is 12. For a cap of N:

1. The operators take up to **half of N, rounded down** (4 of 8).
2. The model is asked for the rest: 8 minus what the operators took. With one operator site, it is asked for 7.
3. A slot the model does not fill (too few drafts, or refused by `mutate --check`) goes back to the operators.

Half each, because neither source replaces the other: the rules always make the same plain mutants, and the model reads
what the diff means. Giving the operators all 8 first would leave the model nothing on any busy TypeScript diff; giving
the model all 8 first would leave the operators none whenever it answers in full.

When operators outnumber their slots they take turns, one of each operator before a second of any, so `?.` on every line
does not crowd out a dropped `await`. A mutant both made is written once. With `--cmd` (`--limits`: one entry per line,
18 at most) the earlier entry keeps the line: an operator's in the first half, else the model's.

## With no model, or a model that fails

The operators alone are written and the exit code is 0; stderr says why the model gave nothing. A diff with no operator
site behaves as before (`no model is set` or the model's error, exit 2).

The summary then carries `model_error` when a model was set. The stop hook runs the operator mutants and still says what
went wrong with the model: the file is not reported as caught, the failed part of a long diff counts as unanswered, and a
timeout the budget caused is tried again next turn. The hook calls `mutation-propose` only when a model is configured, so
with none it still runs no TypeScript mutant.

## Limits

- No parser: a mask blanks strings, comments and regular expressions, and patterns read what is left, one line at a time.
  A line with an unclosed quote is skipped. A file with an unclosed template or block comment, or a backtick where no
  template can start or end, gets no operator at all. A regular expression after `)`, `]` or a name is read as division.
  A check split over lines, `x && x.y` and a bare `if (x)` are not mutated.
- JSX text is read as code.
- Operator entries carry `line` and `label`, have no `id`, and are not counted in the proposer log.
