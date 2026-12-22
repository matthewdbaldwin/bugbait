# Generating mutants

`mutation-generate` writes a batch from rules, with no model and no dependency: it parses Python with the standard
library's `ast` and writes a list `mutate --batch` runs as it is. It reads any Python file, including a script with no
`.py` suffix whose first line is `#!...python`.

    mutation-generate price.py --out mutants.json
    mutate --isolate --batch mutants.json -- python3 -m unittest -q test_price

For a change under review, keep only the mutants on lines it added:

    mutation-generate price.py bin/tool --base origin/main --out mutants.json

## The operators

| Operator | Change | Label |
|---|---|---|
| comparison | `<` and `<=`, `>` and `>=`, `==` and `!=`, `in` and `not in`, `is` and `is not`, each way, one link of a chain at a time | `compare < to <=` |
| and / or | swapped, one operator at a time, so `a and b and c` also gives `a or b and c` | `boolean and to or` |
| not | dropped | `drop not` |
| constant | `True` and `False` swapped; an integer goes up by one, in the base it was written in | `constant 10 to 11` |
| return | a returned value becomes `None` | `return None` |
| removal | a statement that is a call (awaited or not), or an augmented assignment, becomes `pass` | `remove call log()` |
| arithmetic | `+` and `-` swapped, `*` to `//`, `/` to `*`, and `//`, `%` and `**` to `*`; in augmented assignments too | `arithmetic + to -` |
| drop operand | a binary operation (bit operators and `@` included) becomes one of its two sides, in parentheses where needed | `drop operand carry` |
| drop slice | one bound of a slice is dropped: `a[i:j]` gives `a[:j]` and `a[i:]` | `drop slice lower bound` |

Only the operator, value, operand or bound changes; comments, layout and line endings around it stay. Each entry has `file` (as you
named it, so run `mutate` from the same directory), `old`, `new`, `line` and `label`.

The last three rules were chosen after seeing the bugs of a public bug set;
[what they change there, and what survives on other code](mutation-generators-comparison.md).

## What it leaves alone

- String and bytes literals, so no docstring or message is ever edited. Removing a `print(...)` is a removal like any
  other: what a program prints is behaviour, unless it is a debugging aid (below).
- Anything inside an f-string: almost all of it builds messages, at the price of missing logic written there.
- Annotations and `type` aliases.
- The body of `if TYPE_CHECKING:`, which never runs.
- The comparison of `if __name__ == "__main__":` (its body is mutated).
- In `__exit__` and `__aexit__`, `return False` is not changed to `return None`, which does the same. `False` still
  becomes `True` there.
- Floats, complex numbers, `None`, a bare `return`.
- Changes a rule can tell, from the syntax alone, are seldom worth a test (on 14 files of real code, measured with the
  rules as of `e6258ae` on top of `48845c1`, about one survivor in twenty was one of these, the rest of the
  not-worth-a-test survivors had no such sign). Each is dropped unless
  marked `(low priority)`, which is made but taken last when `--max` has to choose:
  - Inside `__repr__`, and inside `__str__` of a class whose base name ends in `Error`, `Exception` or `Warning`: how an
    object is shown. (A `__str__` of another class is often what it is saved as, and is mutated.)
  - The text of an exception, an `assert` message or a `warnings.warn` message: a literal or an f-string, `%` or
    `.format` on one, `+` joining it to names and attributes, `str` or `repr` of a name. Everything in it must be a
    name or an attribute chain: a call or a sum inside, as in `str(g(a + 1))`, runs code and is mutated. For
    `warnings.warn` only the message and a plain category name are left; `stacklevel`, `source` and a computed
    category are mutated. What else an exception carries, such as `transport=True`, is mutated.
  - A `print(...)` under `if trace:`, `if self.debug:` or `if verbose:` (a name with `trace`, `debug` or
    `verbose` as a whole word, so `trace_on` and `isDebug` count, and `backtrace_on` and a negated name such as `no_debug` do not). Any other `print` is behaviour.
  - A boundary that no value can reach: in `if y > 2006: ... elif 1986 < y < 2007: ... elif 1966 < y < 1987:` the
    `1987` of the last branch is not tested, because `y == 1987` is taken above. Only comparisons of one plain name or
    attribute chain with numbers by `<`, `<=`, `>` and `>=` are read, in the tests of one `if`/`elif` chain.
  - `return False` to `return None`: an `if` or `not` on the result reads them the same, but `assert f() is False`,
    `== False`, JSON output and `sum()` tell them apart, so this one is a judgement. (`False` still becomes `True`.)
  - Marked low priority: removing, or changing the arguments of, a call on a logger (`log.info`, `self.logger.error`,
    `logging.debug`) or `warnings.simplefilter` and `warnings.filterwarnings`.
- Arithmetic where an operand is visibly text, a list or a tuple (a literal, an f-string, `str(x)`, `", ".join(x)` and
  so on), where `+` joins and `*` repeats. A name that happens to hold text cannot be told apart and is swapped.
- Text, or a literal list or tuple, is never what a dropped operand leaves: `"total: " + n` gives `n`, not
  `"total: "`. A format string on the left of `%` (a literal, a concatenation or a conditional of them) is left alone.
- Changes that would do nothing or nearly so: `a + 0` to `a - 0` or to `a`, `a * 1` to `a // 1` or to `a` (the 0 and
  1 may be floats only when the other side is a float literal or a `float(...)` call, since `n * 1.0` turns an int
  into a float), `x[0:]`, `x[:None]`, `x[:len(x)]`, `x[-1::-1]`, dropping a side of `int | None`, `x | x` and
  `x & x` (only the same plain name or attribute chain, not calls), and dropping the exponent of `1 ** y`.

Every change alters the syntax tree, and one that does not compile is left out, so every entry passes
`mutate --check`.

## Options

- `--out BATCH.json`: where to write (default: stdout).
- `--base REF`: only mutants touching a line added since the merge base with REF. It diffs against your working tree,
  so uncommitted edits count and line numbers match the files (`mutation-propose --base` reads `REF...HEAD`, commits
  only). An untracked file has no added lines: `git add -N` it first. A removal or a return counts when any line of
  its statement was added, other changes when the changed text is on an added line.
- `--diff FILE`: the same from a saved diff, with paths relative to the repository root. An added line that no longer
  reads the same in the file stops the run.
- `--max N`: at most N entries, and only as many candidates are compiled as it takes. The rules take turns: within
  each rule (the rows of the table above) candidates are ranked by the SHA-256 of `[seed, file, line, old, new,
  label]`, every rule's first place is taken before any rule's second, and places of the same number are taken in
  SHA-256 order. Those that compile are kept and written in source order. So a rule with many candidates (integers,
  dropped operands) does not crowd out one with a few, and each of a rare rule's candidates is likelier to be picked
  than each of a common one's. The same input and seed always pick the same entries, and a larger N only adds to them.
  An edit that moves lines changes the pick. **The sample changed with the rules-in-turn release:** the same `--seed`
  and `--max` pick different mutants from before, even for a file none of the new rules touch, so mutant sets from
  older runs are not comparable with newer ones.
- `--seed S`: a whole number (default 0) for a different sample.

Exit 0 a batch was written; 1 there was nothing to mutate (nothing is written, so an older file at `--out` stays);
2 a usage problem, a file that cannot be read, is not Python or does not parse, or any other failure. The closing
line counts entries out of candidates, some of which may not compile. With `--base` or `--diff`, a file that is
untracked or outside the diff's repository is named on stderr.

## What it does not do

- **Python only.** For other languages use a generator made for them, or [draft the list](drafting-mutants.md).
- **No test selection or running.** `mutate` does that.
- **No judging of equivalent mutants.** A rule cannot tell that `>` and `>=` behave the same at one particular line, so
  some survivors will need no test. `mutate --check --judge` can give an opinion on each.
- **No choosing by importance.** A large file gives hundreds or thousands of mutants, each a run of your tests: use
  `--base`, `--max`, `--shards` and the smallest test command that covers the file. (`mutate --limits` takes at most
  18 entries, one per line, which `--max` alone does not arrange.)
- Known limit: a line with very many candidates is slow (20,000 comparisons on one line), because each entry is
  searched for along its line.
- No string operator, no exception or keyword-argument operators, no `# pragma` to skip a line.
