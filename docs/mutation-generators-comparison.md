# `mutation-generate` and mutmut's mutants, compared on QuixBugs

[QuixBugs](https://github.com/jkoppel/QuixBugs) is 40 small Python programs, each in a correct version and a version with
one known one-line bug, plus tests. This page compares the mutants bugbait's rule-based `mutation-generate` makes of the
correct version with the ones mutmut 3.10.0 makes, and asks how each set relates to the real bug. It says nothing about how
fast or how accurately either tool runs mutants; [the benchmark page](benchmark.md) is about that.

## The short answer

bugbait makes fewer mutants than mutmut (630 against 777; 626 with the rules that leave out changes seldom worth a test, which are not in the tables below) and, on these 40 programs, does better on the known bugs. **Three
of its rules (arithmetic, drop operand, drop slice bound) were chosen after seeing these bugs**, so read the lead as
in-sample: it says the rules can express what those bugs change, not that they will on other code. Coupling to real
bugs has not been measured on any other code.

- **Coupling.** A mutant that fails only tests the real bug also fails exists for 35 of 40 programs, against mutmut's 33
  (31 before the three rules). Counting only the bugs that leave some test passing, it is 28 of 33 against 26.
- **The bug itself.** Compared as syntax trees, a mutant is the bug in 10 programs against mutmut's 3 (3 before). Counting
  also the stand-ins for a deleted statement (below), 13 against 7 (6 before).
- **Failing tests.** It reproduces 181 of the bug's 187, against mutmut's 185 (180 before).
- **A smaller share of its mutants is caught** (87.8% against 92.0%), and it has more timeouts (28 against 10), which are
  what makes it slower to judge: 872 s against 704 s.
- **It made nothing at all for one program, `flatten`.** It has no rule for `yield`, and the file has nothing else its
  rules change. mutmut made one mutant there.
- It has no coupled mutant for `detect_cycle`, `flatten`, `is_valid_parenthesization`, `max_sublist_sum` and `to_base`;
  neither has mutmut.

The stand-in rule was written after seeing results. It replaces an earlier one, also added after a first run, that
ignored a `pass` when matching trees: it credited bugbait's way of removing a call and nothing equivalent of mutmut's,
and this page then wrongly reported 6 against 3.

On 40 small programs, few of these differences are large enough to say which set is better in general.

## Before and after the three rules

The tables and the run below were measured at `0b98530`. A later QuixBugs run of the rules that leave out changes seldom worth a test (`e6258ae` on top of `48845c1`, before the review fixes that followed) made 626 mutants against 630 at `48845c1`, with the same 35 of 40 coupled.

| all mutants of each program | before | after |
|---|---|---|
| mutants made | 348 | 630 |
| survived / timeout | 39 / 7 | 48 / 28 |
| programs with a coupled mutant | 31 of 40 | 35 of 40 |
| programs where a mutant is the known bug | 3 of 40 | 10 of 40 |

"Before" is the run of the same command at commit `091e0cb`. The Stop hook does not run every mutant: it asks for 8 a
file (`--max 8`). Programs with a coupled mutant under that cap, computed from the verdicts of the run below as the mean
over 500 seeds:

| `--max` | before (plain sample) | three rules, plain sample | three rules, rules in turn (what `--max` does now) |
|---|---|---|---|
| 4 | 27.4 | 29.0 | 29.8 |
| 8 | 30.0 | 31.9 | 32.6 |
| 16 | 31.0 | 33.9 | 34.2 |

A plain sample takes the candidates with the smallest hashes whatever rule made them. Taking the rules in turn was
also tried only on these programs.

## Survivors on code other than QuixBugs

All rules, run on four of bugbait's own modules (`generate.py`, `judge.py`, `limits.py`, `module_timings.py`), each
against its unit tests, at commit `4817884` (before the tests that this run prompted, and before the rules skipped a few more mutants that change nothing, such as `x | x` and `x + 0.0`; the counts below were not repeated after that). "Unresolved" is a mutant whose
run hit the time limit twice.

| rules | mutants | caught | survived | unresolved |
|---|---|---|---|---|
| the six older ones | 760 | 638 | 108 (14%) | 14 |
| arithmetic | 67 | 60 | 5 | 2 |
| drop operand | 127 | 110 | 12 | 5 |
| drop slice | 64 | 48 | 15 | 1 |

All 32 survivors of the three rules, judged by reading (one reader, not proven by writing each test): 25 are gaps in the
tests, 2 change only the text of a message or the layout of output, 3 are equivalent (for example `a[2:]` to `a[:]`
where only the presence of a `*`, `?` or `[` is read afterwards) and 2 are unclear. This is bugbait's own code, written
and tested by the same project, and says nothing about whether these mutants couple to real bugs there.

## Run it

    python3 benchmark/quixbugs.py --workdir /some/new/empty/dir --out results/

It needs Linux, git and Python 3.12 or newer. It clones QuixBugs at commit `4257f44b0ff1181dedaedee6a447e133219fcebf`,
installs mutmut and pytest into the work directory from `benchmark/requirements.txt` (versions and hashes pinned), and writes
`results.json` and `results.md`. `--programs gcd,sqrt` runs a few. **It runs downloaded code and broken versions of it**, so
use a throwaway virtual machine or container: child processes get an empty `HOME` and a filtered environment, which is not a
sandbox. QuixBugs's code is not copied into this repository. Its `LICENSE` is MIT (copyright James Koppel); its
`legal_notes.txt` says the programs came from a defunct company's coding challenge and records informal permission from
their author.

## Method

**Generate.** Each tool gets the correct version of one program file.

- bugbait: `mutation-generate FILE --out batch.json`, every entry applied to the file.
- mutmut: `benchmark/quixbugs_mutmut.py` calls mutmut's own `mutate_file_contents` and writes each mutant back into the
  source the way `mutmut apply` does. It runs no tests. These are internal functions of mutmut 3.10.0. A one-off check ran
  `mutmut run` and `mutmut apply` on all 40 programs and got the same mutants, compared as syntax trees.

**Judge.** Both sets go to one runner, neither tool's own: a fresh copy of the tree, the mutant written over the correct
file, then `pytest --correct python_testcases/test_PROGRAM.py`. A small plugin (`benchmark/quixbugs_outcomes.py`) records
which tests failed, gives each test 5 seconds and caps the process's memory at 2 GB; a whole run gets 120 seconds. Each
mutant is run twice and two different answers make it `unstable`. Four mutants run at a time; the two tools' sets are
judged one after the other, taking turns to go first.

| verdict | meaning |
|---|---|
| caught | some test failed, or the tests could not be imported |
| timeout | the only failing tests ran out of time, or the whole run was killed |
| survived | every test the correct version passes still passed |

**The known bug.** The buggy file is put in the correct file's place and run the same way. All 40 bugs change one line.

- **exact**: a mutant whose syntax tree equals the buggy file's, ignoring comments, layout and docstrings.
- **stand-in**: where the bug deletes one statement, a mutant that changes only that statement (to `pass` or to anything
  else) and fails exactly the tests the bug fails. The rule is the same for both tools and was written after seeing results.
- Let *F* be the tests the bug fails, and *K(m)* the tests mutant *m* fails.
- **covered**: tests in *F* that are in *K(m)* for at least one of the tool's mutants.
- **coupled**: a mutant with *K(m)* not empty and inside *F*. Any suite that catches it also catches the bug.
- **same failing tests**: *K(m)* equals *F*.
- **at an equal mutant budget**: for each program, the chance that a random draw of as many mutants as the smaller set has
  would contain a hit, summed over programs. It asks whether a larger set wins only by being larger.

## Limits of these measures

- **Coupling by test outcomes is coarse.** The suites are small, and when the bug fails every test, any caught mutant is
  "coupled". That is why the tables also count only the bugs that leave some test passing.
- **"Covered" is weaker still**: one gross mutant that crashes on every input covers all of *F*.
- **Coupled is relative to these tests.** A mutant coupled here may not be under a larger suite, and the reverse.
- **Exact match is syntactic**, and a stand-in is only the same as the bug on these tests; in `wrap`, whose bug fails every
  test, anything that breaks the statement that badly qualifies. A mutant that behaves like a
  bug which changes a statement, but is written differently, is counted by neither.
- **One-line bugs, tiny programs.** QuixBugs's bugs are the kind mutation operators imitate. Nothing here says how either
  tool does on larger code, on bugs that span lines, or on classes, strings, keyword arguments or exceptions, which these
  programs hardly use and where the two tools differ most.
- **Caught and timeout shift with load.** A mutant that fails some tests and runs out of time on others can land in either
  from one run to the next, and judging it twice in a row does not show this. A second full run by a reviewer moved two of
  mutmut's `mergesort` mutants from caught to timeout; survived did not change.
- **Survivors are not judged**, so a higher survivor share is neither gap-finding nor noise by itself.
- **The budget adjustment draws at random.** Nobody has to pick mutmut's mutants at random.
- **Times are one run on a shared machine.** Generation time is one process per program, so it is mostly interpreter and
  import start-up; mutmut's also includes the helper above. Judging time is mostly mutants that loop or recurse, at 5 seconds
  a test. The script waited before a program when the 1-minute load was over 24.
- **Skips.** QuixBugs skips one slow case in `knapsack` and one in `levenshtein`.

## Excluded

No program was left out for a red, slow or unstable suite: all 40 programs with a test file ran. The other files in
`correct_python_programs` have no unit tests: `node` (a helper class) and nine `*_test.py` scripts that print results.

## Results

One run of the command above.

Measured at the commit named below; the commits after it change documentation only, no rule.

| | |
|---|---|
| bugbait commit | 0b98530 |
| QuixBugs commit | 4257f44b0ff1181dedaedee6a447e133219fcebf |
| mutmut | 3.10.0 |
| pytest | 9.2.0 |
| python | 3.12.3 |
| cpus | 16 |
| workers | 4 |
| time limit per test / per run | 5 s / 120 s |
| load average at the end | 2.9 |
| total run time | 1845 s |

### Totals over 40 programs

| | bugbait | mutmut |
|---|---|---|
| mutants made | 630 | 777 |
| caught | 553 | 715 |
| survived | 48 | 52 |
| timeout | 28 | 10 |
| no verdict or unstable | 1 | 0 |
| caught / made | 87.8% | 92.0% |
| same tree as the original | 0 | 0 |
| repeats of another of its mutants | 0 | 1 |
| generation wall time | 2.6 s | 24.5 s |
| judging wall time (each mutant twice) | 871.9 s | 703.5 s |
| programs where a mutant is the known bug | 10 of 40 | 3 of 40 |
| ... expected at an equal mutant budget | 9.3 | 2.9 |
| ... which | find_first_in_sorted, find_in_sorted, knapsack, kth, lcs_length, next_palindrome, pascal, powerset, quicksort, sqrt | find_first_in_sorted, knapsack, quicksort |
| ... or stands in for the deleted statement and fails the same tests | 13 of 40 | 7 of 40 |
| ... expected at an equal mutant budget | 12.3 | 5.4 |
| ... which | depth_first_search, find_first_in_sorted, find_in_sorted, knapsack, kth, lcs_length, next_palindrome, pascal, powerset, quicksort, shunting_yard, sqrt, wrap | depth_first_search, find_first_in_sorted, knapsack, quicksort, reverse_linked_list, shunting_yard, wrap |
| programs with a coupled mutant | 35 of 40 | 33 of 40 |
| ... expected at an equal mutant budget | 35.0 | 32.1 |
| programs with a mutant failing exactly the bug's tests | 33 of 40 | 31 of 40 |
| coupled, only bugs that pass some test | 28 of 33 | 26 of 33 |
| ... expected at an equal mutant budget | 28.0 | 25.1 |
| same failing tests, only bugs that pass some test | 26 of 33 | 24 of 33 |
| bug-failing tests that some mutant also fails | 181 of 187 | 185 of 187 |

### Per program

bb is bugbait, mm is mutmut. s/t are survived/timeout. `bug` is lines changed / tests that fail on it / tests in all. `exact` counts mutants that are the known bug, `coupled` mutants that fail only tests the bug fails, `covered` how many of the bug's tests some mutant fails.

| program | bug | made bb/mm | caught bb/mm | s/t bb | s/t mm | exact bb/mm | coupled bb/mm | covered bb/mm | gen s bb/mm | judge s bb/mm |
|---|---|---|---|---|---|---|---|---|---|---|
| bitcount | 1 / 9 / 9 | 10/9 | 7/7 | 0/3 | 0/2 | 0/0 | 10/9 | 9/9 | 0.07/0.56 | 91.0/90.9 |
| breadth_first_search | 1 / 1 / 5 | 10/11 | 7/10 | 3/0 | 1/0 | 0/0 | 1/1 | 1/1 | 0.06/0.60 | 2.8/2.8 |
| bucketsort | 1 / 6 / 7 | 8/10 | 8/10 | 0/0 | 0/0 | 0/0 | 4/3 | 6/6 | 0.07/0.58 | 2.2/2.3 |
| depth_first_search | 1 / 1 / 5 | 9/9 | 7/8 | 2/0 | 1/0 | 0/0 | 1/1 | 1/1 | 0.07/0.58 | 2.5/3.3 |
| detect_cycle | 1 / 1 / 6 | 9/10 | 8/10 | 1/0 | 0/0 | 0/0 | 0/0 | 1/1 | 0.06/0.58 | 2.2/32.1 |
| find_first_in_sorted | 1 / 3 / 7 | 27/23 | 18/19 | 2/7 | 2/2 | 1/1 | 4/3 | 3/3 | 0.07/0.61 | 116.8/52.2 |
| find_in_sorted | 1 / 2 / 7 | 24/25 | 24/25 | 0/0 | 0/0 | 1/0 | 3/2 | 2/2 | 0.06/0.61 | 4.5/5.5 |
| flatten | 1 / 6 / 7 | 0/1 | 0/1 | 0/0 | 0/0 | 0/0 | 0/0 | 0/4 | 0.06/0.56 | 0.0/0.6 |
| gcd | 1 / 5 / 6 | 7/7 | 6/7 | 0/1 | 0/0 | 0/0 | 4/5 | 5/5 | 0.07/0.56 | 51.9/1.9 |
| get_factors | 1 / 10 / 11 | 22/18 | 19/14 | 3/0 | 4/0 | 0/0 | 16/12 | 10/10 | 0.06/0.59 | 5.0/4.0 |
| hanoi | 1 / 7 / 8 | 25/30 | 23/28 | 2/0 | 2/0 | 0/0 | 21/26 | 7/7 | 0.06/0.63 | 5.4/6.0 |
| is_valid_parenthesization | 1 / 1 / 3 | 15/15 | 15/15 | 0/0 | 0/0 | 0/0 | 0/0 | 1/1 | 0.06/0.56 | 2.9/3.3 |
| kheapsort | 1 / 3 / 4 | 3/7 | 3/7 | 0/0 | 0/0 | 0/0 | 2/1 | 3/3 | 0.05/0.57 | 0.9/1.9 |
| knapsack | 1 / 6 / 9 | 30/32 | 27/28 | 3/0 | 4/0 | 1/1 | 1/1 | 6/6 | 0.06/0.65 | 5.8/6.8 |
| kth | 1 / 4 / 7 | 14/20 | 14/20 | 0/0 | 0/0 | 1/0 | 8/11 | 4/4 | 0.06/0.61 | 3.3/4.4 |
| lcs_length | 1 / 8 / 9 | 15/15 | 15/15 | 0/0 | 0/0 | 1/0 | 13/11 | 8/8 | 0.05/0.59 | 3.2/3.5 |
| levenshtein | 1 / 5 / 6 | 26/39 | 25/38 | 1/0 | 1/0 | 0/0 | 24/38 | 5/5 | 0.06/0.68 | 24.1/10.7 |
| lis | 1 / 4 / 12 | 24/33 | 22/31 | 2/0 | 2/0 | 0/0 | 1/0 | 4/4 | 0.07/0.66 | 4.8/7.4 |
| longest_common_subsequence | 1 / 4 / 10 | 21/31 | 21/31 | 0/0 | 0/0 | 0/0 | 1/0 | 4/4 | 0.06/0.65 | 7.3/7.2 |
| max_sublist_sum | 1 / 4 / 6 | 7/16 | 7/16 | 0/0 | 0/0 | 0/0 | 0/0 | 4/4 | 0.06/0.56 | 1.9/3.5 |
| mergesort | 1 / 13 / 14 | 29/32 | 28/31 | 1/0 | 1/0 | 0/0 | 27/31 | 13/13 | 0.06/0.69 | 99.9/111.0 |
| minimum_spanning_tree | 1 / 3 / 3 | 4/19 | 4/19 | 0/0 | 0/0 | 0/0 | 4/19 | 3/3 | 0.07/0.62 | 1.0/4.5 |
| next_palindrome | 1 / 1 / 5 | 45/39 | 40/32 | 5/0 | 7/0 | 1/0 | 11/8 | 1/1 | 0.07/0.67 | 8.6/7.4 |
| next_permutation | 1 / 8 / 8 | 28/35 | 25/32 | 3/0 | 3/0 | 0/0 | 25/32 | 8/8 | 0.07/0.67 | 6.0/6.8 |
| pascal | 1 / 4 / 5 | 30/35 | 30/34 | 0/0 | 1/0 | 1/0 | 28/28 | 4/4 | 0.07/0.66 | 5.8/6.6 |
| possible_change | 1 / 9 / 10 | 17/19 | 15/17 | 2/0 | 2/0 | 0/0 | 11/14 | 9/9 | 0.05/0.61 | 4.8/4.9 |
| powerset | 1 / 4 / 5 | 5/5 | 5/5 | 0/0 | 0/0 | 1/0 | 4/5 | 4/4 | 0.07/0.56 | 1.6/1.7 |
| quicksort | 1 / 1 / 13 | 13/13 | 12/13 | 1/0 | 0/0 | 1/1 | 2/2 | 1/1 | 0.07/0.59 | 2.9/3.2 |
| reverse_linked_list | 1 / 2 / 3 | 1/5 | 1/4 | 0/0 | 1/0 | 0/0 | 1/4 | 2/2 | 0.05/0.55 | 0.6/1.6 |
| rpn_eval | 1 / 3 / 6 | 16/27 | 16/27 | 0/0 | 0/0 | 0/0 | 6/6 | 3/3 | 0.07/0.67 | 3.3/5.2 |
| shortest_path_length | 1 / 2 / 4 | 20/46 | 17/41 | 3/0 | 5/0 | 0/0 | 10/27 | 2/2 | 0.07/0.82 | 4.5/9.5 |
| shortest_path_lengths | 1 / 4 / 4 | 7/19 | 7/18 | 0/0 | 1/0 | 0/0 | 7/18 | 4/4 | 0.06/0.62 | 1.7/4.5 |
| shortest_paths | 1 / 3 / 3 | 9/15 | 5/12 | 4/0 | 3/0 | 0/0 | 5/12 | 3/3 | 0.07/0.60 | 2.5/3.3 |
| shunting_yard | 1 / 4 / 6 | 12/19 | 8/16 | 2/2 | 2/1 | 0/0 | 8/15 | 4/4 | 0.07/0.61 | 42.4/36.4 |
| sieve | 1 / 5 / 6 | 12/13 | 12/13 | 0/0 | 0/0 | 0/0 | 10/7 | 5/5 | 0.07/0.60 | 2.6/3.2 |
| sqrt | 1 / 6 / 7 | 22/13 | 6/8 | 5/11 | 3/2 | 1/0 | 5/2 | 6/6 | 0.07/0.58 | 194.5/72.1 |
| subsequences | 1 / 10 / 12 | 21/22 | 21/22 | 0/0 | 0/0 | 0/0 | 19/17 | 10/10 | 0.07/0.60 | 13.7/13.4 |
| to_base | 1 / 7 / 10 | 15/12 | 11/11 | 0/4 | 0/1 | 0/0 | 0/0 | 7/7 | 0.07/0.57 | 103.0/101.8 |
| topological_ordering | 1 / 3 / 3 | 5/7 | 5/7 | 0/0 | 0/0 | 0/0 | 5/7 | 3/3 | 0.06/0.57 | 1.7/2.0 |
| wrap | 1 / 5 / 5 | 13/21 | 9/13 | 3/0 | 6/2 | 0/0 | 9/15 | 5/5 | 0.06/0.61 | 32.2/54.2 |
