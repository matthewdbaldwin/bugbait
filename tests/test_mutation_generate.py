"""Tests for bugbait/generate.py and bin/mutation-generate: rule-based mutants of Python source, as a `mutate --batch` file.

The logic is tested in-process; what `mutate` makes of the output is asked of the real `mutate --check`.
"""
import ast
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)  # git_scrub, beside this file
sys.path.insert(0, ROOT)
import git_scrub  # noqa: E402
git_scrub.scrub()
from bugbait import generate  # noqa: E402

MUTATE = os.path.join(ROOT, "bin", "mutate")
COMMAND = os.path.join(ROOT, "bin", "mutation-generate")
TOOL = os.path.join(ROOT, "bin", "mutation-generate")


def apply(data, entry):
    """The file with ENTRY in, found the way `mutate` finds it: the one place OLD starts on `line`."""
    old, hits, at = entry["old"].encode(), [], None
    at = data.find(old)
    while at >= 0:
        if data.count(b"\n", 0, at) + 1 == entry["line"]:
            hits.append(at)
        at = data.find(old, at + 1)
    assert len(hits) == 1, (entry, hits)
    return data[:hits[0]] + entry["new"].encode() + data[hits[0] + len(old):]


def results(source, **kw):
    """Each mutant of SOURCE as the program it makes, unparsed, so layout does not matter to the assertion."""
    data = source.encode() if isinstance(source, str) else source
    return [ast.unparse(ast.parse(apply(data, e))) for e in generate.mutants("m.py", data, **kw)]


def norm(source):
    return ast.unparse(ast.parse(source))


class Operators(unittest.TestCase):
    def assert_mutants(self, source, *want):
        self.assertEqual(sorted(results(source)), sorted(norm(w) for w in want), source)

    def test_comparisons_swap_boundary_equality_membership_and_identity(self):
        for op, other in [("<", "<="), ("<=", "<"), (">", ">="), (">=", ">"), ("==", "!="), ("!=", "=="),
                          ("in", "not in"), ("not in", "in"), ("is", "is not"), ("is not", "is")]:
            with self.subTest(op=op):
                self.assert_mutants(f"x = a {op} b\n", f"x = a {other} b\n")

    def test_each_link_of_a_chain_is_its_own_mutant(self):
        self.assert_mutants("x = a < b <= c\n", "x = a <= b <= c\n", "x = a < b < c\n")

    def test_and_or_swap_one_operator_at_a_time(self):
        self.assert_mutants("x = a and b\n", "x = a or b\n")
        self.assert_mutants("x = a or b or c\n", "x = a and b or c\n", "x = a or b and c\n")

    def test_the_operator_is_found_past_parentheses_and_comments(self):
        self.assert_mutants("x = (a  # or < here\n     and (b))\n", "x = a or b\n")
        self.assert_mutants("x = (a) is  \\\n    not (b)\n", "x = a is b\n")

    def test_not_is_dropped(self):
        self.assert_mutants("x = not a\n", "x = a\n")
        self.assert_mutants("x = not(a)\n", "x = a\n")
        self.assert_mutants("x = [not(a)for a in b]\n", "x = [a for a in b]\n")

    def test_booleans_flip_and_integers_go_up_by_one(self):
        self.assert_mutants("x = True\n", "x = False\n")
        self.assert_mutants("x = False\n", "x = True\n")
        self.assert_mutants("x = 41\n", "x = 42\n")
        self.assert_mutants("x = -1\n", "x = -2\n")

    def test_an_integer_keeps_its_base(self):
        self.assertEqual([e["new"] for e in generate.mutants("m.py", b"x = 0xff\n")], ["0x100"])

    def test_floats_and_none_are_not_mutated(self):
        self.assert_mutants("x = 1.5\ny = None\nz = 2j\n")

    def test_a_returned_value_becomes_none(self):
        self.assert_mutants("def f():\n    return a, b\n", "def f():\n    return None\n")
        self.assert_mutants("def f():\n    return[a]\n", "def f():\n    return None\n")
        self.assert_mutants("def f():\n    return(a)\n", "def f():\n    return None\n")

    def test_a_bare_return_and_return_none_are_not_mutated(self):
        self.assert_mutants("def f():\n    return\n\ndef g():\n    return None\n")

    def test_a_call_statement_and_an_augmented_assignment_are_removed(self):
        self.assert_mutants("a.stop()\n", "pass\n")
        self.assert_mutants("x += y\n", "pass\n", "x -= y\n")
        self.assert_mutants("async def f():\n    await a()\n", "async def f():\n    pass\n")
        self.assert_mutants("run(\n    a,\n    b,\n)\n", "pass\n")
        self.assert_mutants("a(); b = c\n", "pass\nb = c\n")


    def test_an_arithmetic_operator_is_swapped(self):
        for op, other in [("+", "-"), ("-", "+"), ("*", "//"), ("/", "*"), ("//", "*"), ("%", "*"), ("**", "*")]:
            with self.subTest(op=op):
                self.assertIn(norm(f"x = a {other} b\n"), results(f"x = a {op} b\n"))
                self.assertIn(norm(f"x {other}= b\n"), results(f"x {op}= b\n"))
        self.assertEqual([e["label"] for e in generate.mutants("m.py", b"x -= b\n")],
                         ["remove assignment to x", "arithmetic - to +"])

    def test_the_arithmetic_operator_is_found_past_parentheses_and_comments(self):
        self.assertIn(norm("x = a - b\n"), results("x = (a  # * here\n     + (b))\n"))

    def test_bit_operators_are_not_arithmetic(self):
        for op in ("&", "|", "^", "<<", ">>", "@"):
            with self.subTest(op=op):
                self.assertEqual([e for e in generate.mutants("m.py", f"x = a {op} b\n".encode())
                                  if e["label"].startswith("arithmetic")], [])

    def test_what_is_inside_a_mutated_statement_is_mutated_too(self):
        self.assert_mutants("f(1)\n", "pass\n", "f(2)\n")
        self.assert_mutants("x += 1\n", "pass\n", "x += 2\n", "x -= 1\n")
        self.assert_mutants("def f():\n    return a < b\n", "def f():\n    return None\n", "def f():\n    return a <= b\n")

    def test_a_change_that_would_not_compile_is_left_out(self):
        # {1: a, 2: b} with the 1 raised to 2 matches one key twice, which parses and does not compile.
        data = b"match x:\n    case {1: a, 2: b}:\n        pass\n"
        self.assertEqual([e["label"] for e in generate.mutants("m.py", data)], ["constant 2 to 3"])

    def test_a_long_name_is_cut_in_the_label(self):
        labels = [generate.mutants("m.py", b"a" * n + b"()\n")[0]["label"] for n in (40, 41)]
        self.assertEqual(labels, [f"remove call {'a' * 40}()", f"remove call {'a' * 37}...()"])


class LeftAlone(unittest.TestCase):
    def test_strings_docstrings_and_f_strings(self):
        source = ('"""Module: 1 < 2 and not True."""\n'
                  'def f(x):\n'
                  '    """x == 1"""\n'
                  '    y = "2 > 1"\n'
                  '    z = b"True"\n'
                  '    w = f"{x} item{\'s\' if x != 1 else \'\'} {not x}"\n')
        self.assertEqual(results(source), [])

    def test_annotations(self):
        self.assertEqual(results("def f(a: Literal[1], *b: T[2]) -> Literal[True]:\n    c: A[3]\n    type D = E[4]\n"), [])

    def test_code_that_never_runs(self):
        self.assertEqual(results("if TYPE_CHECKING:\n    a()\nif typing.TYPE_CHECKING:\n    b()\n"), [])
        self.assertEqual(results("if TYPE_CHECKING:\n    a()\nelse:\n    b()\n"),
                         [norm("if TYPE_CHECKING:\n    a()\nelse:\n    pass\n")])

    def test_exit_keeps_its_other_returns(self):
        self.assertEqual(results("class C:\n    def __exit__(self, *a):\n        return x\n"),
                         [norm("class C:\n    def __exit__(self, *a):\n        return None\n")])

    def test_the_main_guard_comparison_but_not_its_body(self):
        self.assertEqual(results('if __name__ == "__main__":\n    main()\n'), [norm('if __name__ == "__main__":\n    pass\n')])

    def test_returning_false_from_exit_which_none_does_just_as_well(self):
        got = results("class C:\n    def __exit__(self, *a):\n        return False\n")
        self.assertEqual(got, [norm("class C:\n    def __exit__(self, *a):\n        return True\n")])


def of(family, source):
    """The mutants of SOURCE whose label starts with FAMILY, as programs."""
    data = source.encode()
    return [ast.unparse(ast.parse(apply(data, e))) for e in generate.mutants("m.py", data)
            if e["label"].startswith(family)]


class Arithmetic(unittest.TestCase):
    def test_text_and_sequences_are_not_swapped(self):
        for source in ('x = "a" + b\n', 'x = a + f"{b}"\n', 'x = "-" * n\n', 'x = "%s" % a\n', 'x = b"a" + a\n',
                       'x = a + "b" + c\n', 'x = [0] * n\n', 'x = a + [b]\n', 'x = a + (b,)\n', 'x = str(a) + b\n',
                       'x = a + ", ".join(b)\n', 'x = a + [i for i in b]\n', 'x += "a"\n', 'x += [a]\n'):
            with self.subTest(source=source):
                self.assertEqual(of("arithmetic", source), [])

    def test_every_call_that_makes_text_or_a_sequence_is_one(self):
        for call in ("str(b)", "repr(b)", "bytes(b)", "bytearray(b)", "list(b)", "tuple(b)", "sorted(b)",
                     '", ".join(b)', "fmt.format(b)"):
            with self.subTest(call=call):
                self.assertEqual(of("arithmetic", f"x = a + {call}\n"), [])

    def test_text_chosen_by_a_condition_is_text(self):
        self.assertEqual(of("arithmetic", 'x = a + ("p" if c else "q")\n'), [])
        self.assertEqual(of("arithmetic", 'x = ("a %s" if c else "b %s") % b\n'), [])

    def test_text_formatted_inside_a_sum_is_still_text(self):
        self.assertEqual(of("arithmetic", 'x = c + "%s" % a\n'), [])

    def test_numbers_inside_a_sum_and_other_method_calls_are_swapped(self):
        self.assertEqual(sorted(of("arithmetic", "x = a * b + c\n")),
                         sorted([norm("x = a // b + c\n"), norm("x = a * b - c\n")]))
        self.assertEqual(of("arithmetic", "x = a + b.count(c)\n"), [norm("x = a - b.count(c)\n")])

    def test_a_swap_that_changes_nothing_is_left_out(self):
        for source in ("x = a + 0\n", "x = a - 0\n", "x = a * 1\n", "x = a / 1\n", "x = a // 1\n", "x = a ** 1\n",
                       "x += 0\n", "x *= 1\n", "x = 1.5 + 0.0\n", "x = float(a) * 1.0\n", "x = a / 1\n"):
            with self.subTest(source=source):
                self.assertEqual(of("arithmetic", source), [])
        self.assertEqual(of("arithmetic", "x = 0 - a\n"), [norm("x = 0 + a\n")])

    def test_a_float_no_op_changes_an_int_so_it_is_swapped(self):
        self.assertEqual(of("arithmetic", "x = n * 1.0\n"), [norm("x = n // 1.0\n")])
        self.assertEqual(of("arithmetic", "x = n + 0.0\n"), [norm("x = n - 0.0\n")])
        self.assertEqual(of("arithmetic", "x = n / 1.0\n"), [norm("x = n * 1.0\n")])


class DropSliceBound(unittest.TestCase):
    def test_each_bound_is_dropped_on_its_own(self):
        self.assertEqual(of("drop slice", "x = a[i:j]\n"), [norm("x = a[:j]\n"), norm("x = a[i:]\n")])
        self.assertEqual(of("drop slice", "x = a[i:j:k]\n"), [norm("x = a[:j:k]\n"), norm("x = a[i::k]\n")])
        self.assertEqual(of("drop slice", "x = a[1:, :n]\n"), [norm("x = a[:, :n]\n"), norm("x = a[1:, :]\n")])
        self.assertEqual([e["label"] for e in generate.mutants("m.py", b"a[i:j]\n")],
                         ["drop slice lower bound", "drop slice upper bound"])

    def test_the_parentheses_and_comments_around_a_bound_go_with_it(self):
        self.assertEqual(of("drop slice", "x = a[(i + 1):(j)]\n"),
                         [norm("x = a[:j]\n"), norm("x = a[i + 1:]\n")])
        self.assertEqual(of("drop slice", "x = a[(i  # : here\n     ):\n     j]\n"),
                         [norm("x = a[:j]\n"), norm("x = a[i:]\n")])

    def test_the_upper_bound_stops_at_the_step_colon(self):
        self.assertIn(norm("x = a[i::k]\n"), of("drop slice", "x = a[i:(j):k]\n"))

    def test_what_is_inside_a_subscript_is_still_mutated(self):
        self.assertIn(norm("x = a[i - 1:]\n"), results("x = a[i + 1:]\n"))
        self.assertIn(norm("x = a[2]\n"), results("x = a[1]\n"))

    def test_a_bound_that_says_nothing_is_left_out(self):
        for source in ("x = a[0:]\n", "x = a[None:]\n", "x = a[:None]\n", "x = a[:len(a)]\n", "x = a[-1::-1]\n",
                       "x = a[:]\n"):
            with self.subTest(source=source):
                self.assertEqual(of("drop slice", source), [])
        self.assertEqual(of("drop slice", "x = a[:len(b)]\n"), [norm("x = a[:]\n")])
        self.assertEqual(of("drop slice", "x = a[:0]\n"), [norm("x = a[:]\n")])


class DropOperand(unittest.TestCase):
    def test_either_side_of_a_binary_operator_is_kept_alone(self):
        for op in ("+", "-", "*", "/", "//", "%", "**", "&", "|", "^", "<<", ">>", "@"):
            with self.subTest(op=op):
                self.assertEqual(of("drop operand", f"x = a {op} b\n"), [norm("x = b\n"), norm("x = a\n")])
        self.assertEqual([e["label"] for e in generate.mutants("m.py", b"a & b\n")],
                         ["drop operand a", "drop operand b"])

    def test_what_is_kept_keeps_its_meaning_where_it_lands(self):
        self.assertIn(norm("x = y - (b + c)\n"), of("drop operand", "x = y - a * (b + c)\n"))
        self.assertIn(norm("x = (b if c else d) * 2\n"), of("drop operand", "x = (a + (b if c else d)) * 2\n"))
        self.assertIn(norm("x = b.c\n"), of("drop operand", "x = (a + (b\n          .c))\n"))
        self.assertIn(norm("x = b + c\n"), of("drop operand", "x = a * (b +\n         c)\n"))
        self.assertIn(norm("x = b if c else d\n"), of("drop operand", "x = a+(b)if c else d\n"))
        self.assertIn(norm("def f():\n    return b\n"), of("drop operand", "def f():\n    return(a)+b\n"))

    def test_an_operand_on_two_lines_keeps_the_parentheses_it_needs(self):
        for end in ("\n", "\r\n"):
            self.assertIn(norm("x = b.c\n"), of("drop operand", f"x = a + (b{end}     .c){end}"))

    def test_a_literal_list_or_tuple_is_never_what_is_left(self):
        self.assertEqual(of("drop operand", "x = [1] + a\n"), [norm("x = a\n")])
        self.assertEqual(of("drop operand", "x = a * [0]\n"), [norm("x = a\n")])
        self.assertEqual(of("drop operand", "x = a + (b, c)\n"), [norm("x = a\n")])
        self.assertEqual(of("drop operand", "x = [1] + [2]\n"), [])

    def test_a_format_string_is_not_mutated_however_it_is_written(self):
        for source in ('x = ("a %s" if c else "b %s") % b\n', 'x = (fmt + "%s") % b\n', 'x = "%s" "%s" % (a, b)\n'):
            with self.subTest(source=source):
                self.assertEqual([e for e in generate.mutants("m.py", source.encode())
                                  if e["label"].startswith(("arithmetic %", "drop operand b", "drop operand ("))], [])

    def test_an_operand_that_is_not_a_compound_is_kept_without_parentheses(self):
        for kept in ("b", "7", "b.c", "b[0]", "b(0)", "[i for i in b]", "{i for i in b}", "{i: i for i in b}",
                     "{1: 2}", "{1, 2}"):
            with self.subTest(kept=kept):
                data = f"x = a + {kept}\n".encode()
                self.assertIn(f"x = {kept}\n", [apply(data, e).decode() for e in generate.mutants("m.py", data)])
        data = b"x = a + (b + c)\n"
        self.assertIn("x = (b + c)\n", [apply(data, e).decode() for e in generate.mutants("m.py", data)])

    def test_an_operand_over_a_lone_carriage_return_keeps_its_parentheses(self):
        data = b"x = a + (b\r     .c)\r"
        self.assertIn(norm("x = b.c\n"), [ast.unparse(ast.parse(apply(data, e))) for e in generate.mutants("m.py", data)])

    def test_text_is_never_what_is_left(self):
        self.assertEqual(of("drop operand", 'x = "a" + b\n'), [norm("x = b\n")])
        self.assertEqual(of("drop operand", 'x = a + f"{b}"\n'), [norm("x = a\n")])
        self.assertEqual(of("drop operand", 'x = "a" + "b"\n'), [])
        self.assertEqual(of("drop operand", 'x = "%s" % a\n'), [])

    def test_no_drop_that_changes_nothing_or_only_a_type(self):
        # `a + 0` without the 0 is the same program; without the a it is not.
        for source, kept in [("x = a + 0\n", ["x = 0\n"]), ("x = 0 + a\n", ["x = 0\n"]), ("x = a - 0\n", ["x = 0\n"]),
                             ("x = a * 1\n", ["x = 1\n"]), ("x = 1 * a\n", ["x = 1\n"]), ("x = a ** 1\n", ["x = 1\n"]),
                             ("x = a | 0\n", ["x = 0\n"]), ("x = a << 0\n", ["x = 0\n"]), ("x = int | None\n", []),
                             ("x = 0 - a\n", ["x = a\n", "x = 0\n"]), ("x = a + a\n", ["x = a\n"]),
                             ("x = a + 0.0\n", ["x = 0.0\n", "x = a\n"]), ("x = a * 1.0\n", ["x = 1.0\n", "x = a\n"]),
                             ("x = 1.5 + 0.0\n", ["x = 0.0\n"]), ("x = a.b | a.b\n", []),
                             ("x = f() | f()\n", ["x = f()\n"]), ("x = a[0] & a[0]\n", ["x = a[0]\n"]),
                             ("x = a >> 0\n", ["x = 0\n"]), ("x = a | a\n", []), ("x = a & a\n", []),
                             ("x = 1 ** a\n", ["x = a\n"]), ("x = a ** a\n", ["x = a\n"])]:
            with self.subTest(source=source):
                self.assertEqual(sorted(of("drop operand", source)), sorted(map(norm, kept)))


def noise(source):
    """{class: how many of SOURCE's candidate changes are in it}, None for the ones no rule marks."""
    got = {}
    for _, _, kind in generate.noisy("m.py", source.encode()):
        got[kind] = got.get(kind, 0) + 1
    return got


class NotWorthATest(unittest.TestCase):
    """Changes whose class a syntax-only rule can name, and that `candidates` leaves out."""

    def test_what_only_shows_an_object_is_dropped(self):
        source = "class C:\n    def __repr__(self):\n        return '%s(%d)' % (self.n, self.k + 1)\n"
        self.assertEqual(set(noise(source)), {"display"})
        self.assertEqual(results(source), [])
        self.assertNotIn("display", noise(source.replace("__repr__", "describe")))

    def test_str_is_display_only_for_an_exception(self):
        source = "class {}:\n    def __str__(self):\n        return '%s' % (self.k + 1)\n"
        for head in ("E(Error)", "E(ValueError)", "E(errors.PathError)", "E(Exception)", "E(a, UserWarning)"):
            with self.subTest(head=head):
                self.assertEqual(set(noise(source.format(head))), {"display"})
        # a version's str is what it is serialised as
        for head in ("V", "V(object)", "V(Handler)", "V(ErrorHandler.Base)", "V(Errors)"):
            with self.subTest(head=head):
                self.assertNotIn("display", noise(source.format(head)))

    def test_the_text_of_an_error_message_is_dropped_but_the_test_that_raises_is_mutated(self):
        source = "def f(n):\n    if n < 1:\n        raise ValueError('bad ' + name)\n"
        self.assertEqual(noise(source), {None: 2, "message": 1})
        self.assertEqual(results(source), [norm(source.replace("n < 1", "n <= 1")), norm(source.replace("n < 1", "n < 2"))])
        for text in ("'expected ' + name", "'expected ' + self.name", "'{}'.format(n)", "'{x}'.format(x=a.b)",
                     "str(n)", "repr(self.n)", "'a %s' % n", "'a %s %s' % (n, m)", "f'x {n}'", "'a' + 'b'"):
            with self.subTest(text=text):
                self.assertEqual(set(noise(f"raise E({text})\n")) - {"message"}, set())

    def test_which_expressions_read_as_message_text(self):
        def message(text):
            return generate._is_message(ast.parse(text, mode="eval").body)
        for text in ("'x'", "f'x {n}'", "f'x {a.b!r:>{w}}'", "'x ' + name", "name + ' x'", "'a' + 'b'", "'x ' + self.name + 'y'",
                     "'a %s' % n", "'a %s %s' % (n, m)", "'{}'.format(n)", "'{x}'.format(n, x=a.b)", "'{}'.format()",
                     "str(n)", "repr(self.n)", "b'x'", "f'{n}' + 'x'"):
            with self.subTest(text=text):
                self.assertTrue(message(text))
        for text in ("n", "str(n, 'utf-8')", "str(n, errors=e)", "str(g(n))", "str()", "str(*n)", "int(n)", "'{}'.other(n)",
                     "'{}'.format(g(n))", "'{}'.format(n, x=g(n))", "'{}'.format(*n)", "'{}'.format(**n)", "n.format(m)",
                     "f'x {g(n)}'", "f'x {n + 1}'", "'a %s' % g(n)", "'a %s %s' % (n, g(m))", "'a %s' % (n + 1)",
                     "n % 'x'", "g(n) + 'x'", "'x' + g(n)", "'x ' + 1", "n + m", "'a'.join(n)", "str(n) + g(n)", "str(n)[0]"):
            with self.subTest(text=text):
                self.assertFalse(message(text))

    def test_a_call_inside_what_looks_like_message_text_is_mutated(self):
        # g(a + 1) runs: what it returns can be anything, and the message only shows it
        for text in ("str(g(a + 1))", "repr(g(a + 1))", "'{}'.format(g(a + 1))", "', '.join(g(a + 1))",
                     "'x ' + str(g(a + 1))", "'x %s' % g(a + 1)", "'x %s %s' % (n, g(a + 1))", "str(a + 1)",
                     "'{}'.format(a + 1)"):
            with self.subTest(text=text):
                self.assertGreaterEqual(noise(f"raise E({text})\n").get(None, 0), 4)
        self.assertNotIn("message", noise("raise E(str(g(a + 1)))\n"))
        self.assertGreaterEqual(len(results("raise E(str(g(a + 1)))\n")), 4)

    def test_what_an_exception_carries_besides_its_message_is_mutated(self):
        for source in ("raise E(n + 1)\n", "raise E('x', transport=True)\n", "raise E('x', code=n + 1)\n",
                       "raise E('x') from g(n + 1)\n", "raise g(n + 1)\n"):
            with self.subTest(source=source):
                self.assertNotEqual(set(noise(source)), {"message"})
                self.assertIn(None, noise(source))
        self.assertEqual(noise("raise E('x', True)\n"), {None: 1})

    def test_an_assert_message_is_dropped_but_its_test_is_mutated(self):
        self.assertEqual(noise("assert a < 1, 'x ' + name\n"), {None: 2, "message": 1})

    def test_an_assert_message_with_a_call_or_a_sum_is_mutated(self):
        for msg in ("g(n + 1)", "str(g(n + 1))", "check(n + 1) or 'x'", "n + 1", "'x %s' % g(n + 1)"):
            with self.subTest(msg=msg):
                got = noise(f"assert a, {msg}\n")
                self.assertNotIn("message", got)
                self.assertGreaterEqual(got[None], 4)
        for msg in ("'x'", "f'x {n}'", "'x ' + name", "'x %s' % n", "str(n)"):
            with self.subTest(msg=msg):
                self.assertEqual(noise(f"assert a < 1, {msg}\n").get(None), 2)
        self.assertEqual(noise("assert a < 1, 'x ' + name\n"), {None: 2, "message": 1})

    def test_a_warning_is_still_removed_and_only_its_text_and_plain_category_are_not_mutated(self):
        source = "warnings.warn('x ' + name, Warn)\n"
        self.assertEqual(noise(source), {None: 1, "message": 1})
        self.assertEqual(results(source), ["pass"])
        self.assertEqual(noise("warnings.warn(message='x ' + name, category=Warn)\n"), {None: 1, "message": 1})
        # the stack level, a call in the text, a category that is computed and the source are code
        for source in ("warnings.warn('x', Warn, stacklevel=n + 1)\n", "warnings.warn('x', stacklevel=2)\n",
                       "warnings.warn(g(n + 1))\n", "warnings.warn(str(g(n + 1)), Warn)\n",
                       "warnings.warn(message=g(n + 1))\n", "warnings.warn('x', pick(n + 1))\n",
                       "warnings.warn('x', category=pick(n + 1))\n", "warnings.warn('x', Warn, 2, source=g(n + 1))\n"):
            with self.subTest(source=source):
                got = noise(source)
                self.assertGreaterEqual(got.get(None, 0), 2)
                self.assertNotIn(len(results(source)), (0, 1))

    def test_what_a_warn_is_called_on_is_mutated(self):
        self.assertEqual(noise("get(x + 1).warnings.warn('m')\n"), {None: 5})

    def test_a_name_that_only_contains_a_debug_word_is_not_a_debug_flag(self):
        for flag in ("backtrace_on", "self.debugger", "is_verbosely", "tracer", "notrace"):
            source = f"if {flag}:\n    print(a)\n"
            with self.subTest(flag=flag):
                self.assertNotIn("debug", noise(source))
        for flag in ("no_debug", "self.no_trace", "not_verbose", "non_debug", "noDebug", "NO_TRACE"):
            with self.subTest(flag=flag):
                self.assertNotIn("debug", noise(f"if {flag}:\n    print(a)\n"))
        for flag in ("traceOn", "self.isDebug", "VERBOSE_MODE", "debug_"):
            with self.subTest(flag=flag):
                self.assertEqual(set(noise(f"if {flag}:\n    print(a)\n")), {"debug"})

    def test_a_print_under_a_debug_flag_is_dropped(self):
        for flag in ("trace", "self.trace_visit", "DEBUG", "verbose", "opts.debug_mode"):
            with self.subTest(flag=flag):
                source = f"if {flag}:\n    print('x', a + 1)\n"
                self.assertEqual(set(noise(source)), {"debug"})
                self.assertEqual(results(source), [])
        # the flag's own branch, an else, and what is not a print stay
        source = "if trace:\n    print(a)\n    run()\nelse:\n    print(b)\n"
        self.assertEqual(noise(source), {"debug": 1, None: 2})

    def test_a_print_nothing_marks_as_debugging_is_behaviour(self):
        for source in ("print(a)\n", "if ok:\n    print(a)\n", "if not trace:\n    print(a)\n", "print(a)\nif trace:\n    b()\n"):
            with self.subTest(source=source):
                self.assertNotIn("debug", noise(source))

    def test_a_logger_call_is_made_but_marked_low(self):
        for call in ("logging.debug('x', a - 1)", "self.logger.warning(a * 2)", "log.info(a)", "_LOG.error(a)", "app_logger.info(a)"):
            with self.subTest(call=call):
                got = noise(call + "\n")
                self.assertEqual(set(got), {"log"}, got)
                self.assertTrue(all(e["label"].endswith(generate.LOW) for e in generate.mutants("m.py", (call + "\n").encode())))

    def test_a_warnings_filter_is_made_but_marked_low(self):
        for call in ("warnings.simplefilter('ignore')", "warnings.filterwarnings('ignore', category=X)"):
            with self.subTest(call=call):
                self.assertEqual(set(noise(call + "\n")), {"log"})
                self.assertEqual([e["label"] for e in generate.mutants("m.py", (call + "\n").encode())],
                                 [f"remove call {call.split('(')[0]}()" + generate.LOW])
        self.assertEqual(noise("warnings.resetwarnings()\n"), {None: 1})

    def test_other_calls_are_still_removed(self):
        for call in ("a.stop()", "print_it(a)", "journal.write(a)", "logger.handlers.clear()", "self.warn_about(a)",
                     "warnings.resetwarnings()", "print(a)"):
            with self.subTest(call=call):
                self.assertEqual(results(call + "\n")[0], "pass")
                self.assertNotIn("log", noise(call + "\n"))

    def test_a_sibling_of_a_debug_print_is_mutated(self):
        self.assertEqual(noise("def f(a):\n    if trace:\n        print(a)\n    return a + 1\n"), {"debug": 1, None: 5})

    def test_a_low_priority_entry_is_taken_after_all_the_others(self):
        data = b"def f(a):\n    log.info(a)\n    return a + 1\n"
        entries = generate.mutants("m.py", data)
        low = [e for e in entries if e["label"].endswith(generate.LOW)]
        self.assertEqual(len(low), 1)
        for seed in range(5):
            got = generate.sample(entries, len(entries) - 1, seed)
            self.assertNotIn(low[0], got)
            self.assertEqual(generate.sample(entries, len(entries), seed), entries)

    def test_a_low_priority_entry_is_in_its_own_family_when_the_cap_runs_into_them(self):
        entries = [{"file": "m.py", "line": n, "old": "a", "new": "b", "label": label} for n, label in
                   enumerate(["remove call log.a()" + generate.LOW, "remove call log.b()" + generate.LOW, "drop not",
                              "return None" + generate.LOW, "remove call x()" + generate.LOW], 1)]
        got = generate.sample(entries, 3, 0)
        self.assertEqual(sorted(e["label"].split()[0] for e in got), ["drop", "remove", "return"])
        self.assertIn(entries[2], got)

    def test_a_low_priority_entry_of_a_rule_with_others_is_not_crowded_out_by_the_rule(self):
        labels = ["remove call x%d()" % i for i in range(6)] + ["remove call log.a()" + generate.LOW,
                                                                "remove call log.b()" + generate.LOW,
                                                                "return None" + generate.LOW]
        entries = [{"file": "m.py", "line": n, "old": "a", "new": "b", "label": label} for n, label in enumerate(labels, 1)]
        low_remove = low_return = 0
        for seed in range(20):
            got = {e["line"] for e in generate.sample(entries, 7, seed)}
            low_remove += bool(got & {7, 8})
            low_return += 9 in got
        self.assertGreaterEqual(low_remove, 10)
        self.assertGreaterEqual(low_return, 4)

    def test_false_returned_is_not_changed_to_none(self):
        source = "def f(a):\n    return False\n"
        self.assertEqual(noise(source), {"none": 1, None: 1})
        self.assertEqual(results(source), [norm("def f(a):\n    return True\n")])
        # another value, True, and a falsy value that is not False say more than None does
        self.assertEqual(noise("def f(a):\n    return 0\n"), {None: 2})
        self.assertEqual(noise("def f(a):\n    return True\n"), {None: 2})

    def test_what_an_earlier_branch_takes_is_not_a_boundary(self):
        # 1987 is taken by the branch above: `< 1987` as `<= 1987` or `< 1988` changes nothing, nor does 2007 below 2006.
        source = ("def f(y):\n    if 2006 < y:\n        return 1\n    elif 1986 < y < 2007:\n        return 2\n"
                  "    elif 1966 < y < 1987:\n        return 3\n")
        self.assertEqual(noise(source)["shadowed"], 4)
        got = results(source)
        for was, same in (("1966 < y < 1987", "1966 < y < 1988"), ("1966 < y < 1987", "1966 < y <= 1987"),
                          ("1986 < y < 2007", "1986 < y <= 2007"), ("1986 < y < 2007", "1986 < y < 2008")):
            self.assertNotIn(norm(source.replace(was, same)), got)
        # the other end of the same chain, and the first branch, are boundaries
        for kept in ("1966 <= y < 1987", "1967 < y < 1987"):
            self.assertIn(norm(source.replace("1966 < y < 1987", kept)), got)
        self.assertIn(norm(source.replace("2006 < y", "2006 <= y")), got)

    def test_a_boundary_stays_when_what_it_changes_is_not_taken_above(self):
        for above in ("1987 < y", "y > 1990", "y > 1986 and ok", "g(y) > 1986", "y != 1986"):
            source = f"if {above}:\n    a()\nelif 1966 < y < 1987:\n    b()\n"
            with self.subTest(above=above):
                self.assertNotIn("shadowed", noise(source))
        # nothing above the first branch, nor above a separate `if`, nor above another subject
        for source in ("if 1966 < y < 1987:\n    a()\n",
                       "if 1986 < y:\n    a()\nif 1966 < y < 1987:\n    b()\n",
                       "if 1986 < z:\n    a()\nelif 1966 < y < 1987:\n    b()\n"):
            with self.subTest(source=source):
                self.assertNotIn("shadowed", noise(source))

    def test_a_boundary_is_taken_only_where_every_value_it_changes_is(self):
        # y > 4 below y >= 5: 4.5 is not taken above, so `y > 4` as `y >= 4` and as `y > 5` both show.
        self.assertNotIn("shadowed", noise("if y >= 5:\n    a()\nelif y > 4:\n    b()\n"))
        # y > 4 below y > 3: the whole of it is taken above, so each way of changing it shows nothing
        self.assertEqual(noise("if y > 3:\n    a()\nelif y > 4:\n    b()\n").get("shadowed"), 2)
        # the closed end 5 of `y <= 5` is not taken by `y > 5`, nor is it by `y >= 6`
        self.assertEqual(noise("if y > 5:\n    a()\nelif y >= 6:\n    b()\nelse:\n    c()\n").get("shadowed"), 2)
        self.assertNotIn("shadowed", noise("if y > 6:\n    a()\nelif y >= 6:\n    b()\n"))
        # a closed end is taken by a closed end above, and only by that
        self.assertEqual(noise("if y >= 5:\n    a()\nelif y >= 5:\n    b()\n").get("shadowed"), 2)
        self.assertEqual(noise("if y < 5:\n    a()\nelif y <= 5:\n    b()\n").get("shadowed"), None)
        self.assertEqual(noise("if y <= 5:\n    a()\nelif y < 6:\n    b()\n").get("shadowed"), None)
        self.assertEqual(noise("if y >= 5:\n    a()\nelif y > 5:\n    b()\n").get("shadowed"), 2)

    def test_a_chain_that_is_open_at_a_number_is_open_there(self):
        # `5 <= y > 5` is y > 5: 5 is not taken, so the branch below it is the only one that has it
        self.assertNotIn("shadowed", noise("if 5 <= y > 5:\n    a()\nelif y >= 5:\n    b()\n"))
        self.assertNotIn("shadowed", noise("if 5 >= y < 5:\n    a()\nelif y <= 5:\n    b()\n"))

    def test_two_huge_numbers_do_not_stop_the_file(self):
        big = "9" * 400
        source = f"if y > {big}:\n    a()\nelif y > {big}9:\n    b()\n"
        self.assertTrue(generate.candidates("m.py", source.encode()))
        self.assertNotIn("shadowed", noise(source))

    def test_a_number_written_first_and_two_branches_above_are_read_too(self):
        source = "if y > 2006:\n    a()\nelif 1986 < y:\n    b()\nelif 1987 > y > 1966:\n    c()\n"
        self.assertEqual(noise(source).get("shadowed"), 2)

    def test_a_policy_other_than_drop_keeps_the_class(self):
        with mock.patch.dict(generate.NOISE, {"debug": "keep"}):
            self.assertEqual(results("if trace:\n    print(a)\n"), [norm("if trace:\n    pass\n")])
        with mock.patch.dict(generate.NOISE, {"message": "keep"}):
            self.assertEqual(len(results("def f(a):\n    raise E(a + 1)\n")), 4)


class Entries(unittest.TestCase):
    def test_the_fields_are_the_batch_format(self):
        [e] = generate.mutants("pkg/m.py", b"a = 1\nif a < b:\n    pass\n", lines={2})
        self.assertEqual(sorted(e), ["file", "label", "line", "new", "old"])
        self.assertEqual((e["file"], e["line"], e["old"], e["new"], e["label"]),
                         ("pkg/m.py", 2, "a < b", "a <= b", "compare < to <="))

    def test_repeated_text_on_one_line_still_names_one_place(self):
        data = b"x = [a < b, a < b]\ny = 1, 1\n"
        got = [apply(data, e) for e in generate.mutants("m.py", data)]
        self.assertEqual(got, [b"x = [a <= b, a < b]\ny = 1, 1\n", b"x = [a < b, a <= b]\ny = 1, 1\n",
                               b"x = [a < b, a < b]\ny = 2, 1\n", b"x = [a < b, a < b]\ny = 1, 2\n"])

    def test_columns_are_utf8_bytes(self):
        data = 'if "éé — 日本" == x and y:\n    pass\n'.encode()
        got = sorted(apply(data, e).decode() for e in generate.mutants("m.py", data))
        self.assertEqual(got, sorted(['if "éé — 日本" != x and y:\n    pass\n', 'if "éé — 日本" == x or y:\n    pass\n']))

    def test_crlf_bom_and_multi_line_nodes_change_only_what_they_name(self):
        data = b"\xef\xbb\xbfx = a < b\r\nfoo(\r\n    1,\r\n)\r\n"
        got = [apply(data, e) for e in generate.mutants("m.py", data)]
        self.assertEqual(got, [data.replace(b"a < b", b"a <= b"), b"\xef\xbb\xbfx = a < b\r\npass\r\n",
                               data.replace(b"1,", b"2,")])

    def test_a_lone_carriage_return_ends_a_line_for_python_but_not_for_mutate(self):
        data = b"a = 1\rb = 1\r"
        got = [apply(data, e) for e in generate.mutants("m.py", data)]
        self.assertEqual(got, [b"a = 2\rb = 1\r", b"a = 1\rb = 2\r"])

    def test_old_grows_to_the_right_once_it_reaches_the_start_of_the_line(self):
        for bom in (b"", b"\xef\xbb\xbf"):
            data = bom + b"a < b, a < b\n"
            entries = generate.mutants("m.py", data)
            self.assertEqual([apply(data, e) for e in entries], [bom + b"a <= b, a < b\n", bom + b"a < b, a <= b\n"])
            self.assertEqual(entries[0]["old"], "a < b,")

    def test_old_never_starts_or_ends_inside_a_character(self):
        # é and ê share their first byte, so the shortest unique run of bytes would split one of them.
        left = 'x = ["é",1, "ê",1]\n'.encode()
        self.assertEqual([apply(left, e).decode() for e in generate.mutants("m.py", left)],
                         ['x = ["é",2, "ê",1]\n', 'x = ["é",1, "ê",2]\n'])
        right = "a<b#é a<b#ê\n".encode()
        self.assertEqual([e["old"] for e in generate.mutants("m.py", right)], ["a<b#é"])

    def test_a_bom_does_not_move_the_first_line(self):
        data = b"\xef\xbb\xbfx = 10\n"
        self.assertEqual([apply(data, e) for e in generate.mutants("m.py", data)], [b"\xef\xbb\xbfx = 11\n"])

    def test_lines_is_exact_about_which_line(self):
        data = b"a = 1\nb = 2\nc = 3\n"
        for n in (1, 2, 3):
            self.assertEqual([e["line"] for e in generate.mutants("m.py", data, lines={n})], [n])
        self.assertEqual(generate.mutants("m.py", data, lines={4}), [])

    def test_the_output_is_the_same_each_time_and_in_source_order(self):
        data = b"def f(a):\n    if not a > 0:\n        return True\n"
        first = generate.mutants("m.py", data)
        self.assertEqual(first, generate.mutants("m.py", data))
        self.assertEqual([e["line"] for e in first], sorted(e["line"] for e in first))

    def test_lines_keeps_a_multi_line_statement_touched_anywhere(self):
        data = b"foo(a,\n    b)\nx = 1\n"
        self.assertEqual([e["label"] for e in generate.mutants("m.py", data, lines={2})], ["remove call foo()"])

    def test_a_source_that_cannot_be_mutated_says_why(self):
        for data in (b"def (:\n", b"x = 1\0\n", b"# coding: latin-1\nx = '\xe9'\n", b"x = '\xe9'\n", b"x = 1  # \xe9\n",
                     b"return 1\n"):
            with self.subTest(data=data), self.assertRaises(generate.SourceError):
                generate.mutants("m.py", data)

    def test_utf8_may_be_spelled_any_way_python_knows(self):
        for name in ("utf8", "UTF_8", "us-ascii"):
            with self.subTest(name=name):
                self.assertEqual(len(generate.mutants("m.py", f"# coding: {name}\nx = 1\n".encode())), 1)

    def test_a_long_line_is_done_in_seconds(self):
        data = b"x = [" + b"a<b, " * 1200 + b"]\n"
        began = time.process_time()
        entries = generate.mutants("m.py", data)
        self.assertLess(time.process_time() - began, 15)
        self.assertEqual(len(entries), 1200)
        self.assertEqual(apply(data, entries[600]), data[:3005 + 1] + b"<=" + data[3005 + 2:])

    def test_python_is_a_py_name_or_a_python_first_line(self):
        self.assertTrue(generate.is_python("a.py", b""))
        self.assertTrue(generate.is_python("tool", b"#!/usr/bin/env python3\n"))
        self.assertFalse(generate.is_python("tool", b"#!/bin/sh\n# python\n"))
        self.assertFalse(generate.is_python("tool", b"# python\n"))


class Sampling(unittest.TestCase):
    ENTRIES = [{"file": "m.py", "line": n, "old": "a", "new": "b", "label": "x"} for n in range(1, 101)]

    def test_no_more_than_max_in_source_order_and_the_same_every_time(self):
        got = generate.sample(self.ENTRIES, 10, 0)
        self.assertEqual(len(got), 10)
        self.assertEqual(got, generate.sample(self.ENTRIES, 10, 0))
        self.assertEqual([e["line"] for e in got], sorted(e["line"] for e in got))
        self.assertNotEqual([e["line"] for e in got], list(range(1, 11)))

    def test_another_seed_picks_others_and_a_larger_max_keeps_the_smaller_pick(self):
        self.assertNotEqual(generate.sample(self.ENTRIES, 10, 0), generate.sample(self.ENTRIES, 10, 1))
        small, large = generate.sample(self.ENTRIES, 10, 3), generate.sample(self.ENTRIES, 20, 3)
        self.assertTrue(all(e in large for e in small))

    def test_max_above_the_count_keeps_all(self):
        self.assertEqual(generate.sample(self.ENTRIES, 1000, 0), self.ENTRIES)


class SamplingFamilies(unittest.TestCase):
    LABELS = ["compare < to <=", "boolean and to or", "drop not", "constant 1 to 2", "return None",
              "remove call f()", "arithmetic + to -", "drop operand a", "drop slice lower bound"]
    ENTRIES = [{"file": "m.py", "line": n, "old": "a", "new": "b", "label": label}
               for n, label in enumerate(["constant 1 to 2"] * 200 + LABELS, 1)]

    def test_a_cap_takes_one_of_each_family_before_a_second_of_any(self):
        for seed in range(5):
            got = generate.sample(self.ENTRIES, len(self.LABELS), seed)
            self.assertEqual(sorted(e["label"] for e in got), sorted(self.LABELS))

    def test_one_family_however_many_names_its_labels_carry(self):
        entries = [{"file": "m.py", "line": n, "old": "a", "new": "b", "label": label} for n, label in
                   enumerate([f"drop operand v{i}" for i in range(50)] + ["drop not", "return None"], 1)]
        for seed in range(5):
            got = [e["label"].split()[0:2] for e in generate.sample(entries, 3, seed)]
            self.assertEqual(sorted(w[0] for w in got), ["drop", "drop", "return"], seed)
            self.assertIn(["drop", "not"], got)

    def test_the_same_file_seed_and_cap_always_pick_the_same_mutants(self):
        data = b"def f(a, b, c):\n    if a < b and c:\n        return not c or a == 3\n    log(a)\n    return b > 1\n"
        entries = generate.mutants("m.py", data)
        picks = [[(e["line"], e["label"]) for e in generate.sample(entries, 3, 0)] for _ in range(3)]
        self.assertEqual(picks[0], picks[1])
        self.assertEqual(picks[0], picks[2])
        self.assertEqual(len(picks[0]), 3)
        # 3 of 12 rules-in-turn picks, so one of each of three different rules
        self.assertEqual(len({generate._family(label) for _, label in picks[0]}), 3)

    def test_a_larger_cap_still_keeps_the_smaller_pick(self):
        for n in (1, 5, 9, 20):
            small, large = generate.sample(self.ENTRIES, n), generate.sample(self.ENTRIES, n + 3)
            self.assertTrue(all(e in large for e in small), n)


class AddedLines(unittest.TestCase):
    def test_the_new_side_line_numbers_of_added_lines(self):
        diff = ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,3 @@\n a\n+b\n c\n@@ -9 +10,2 @@\n-z\n"
                "+++ b/not-a-header\n+y\n\\ No newline at end of file\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-q\n"
                "--- /dev/null\n+++ \"b/sp\\303\\251.py\"\n@@ -0,0 +1 @@\n+n\n")
        self.assertEqual(generate.added_lines(diff),
                         {"x.py": {2: "b", 10: "++ b/not-a-header", 11: "y"}, "spé.py": {1: "n"}})
        self.assertEqual(generate.added_lines('+++ "b/é\\t.py"\n@@ -0,0 +1 @@\n+n\n'), {"é\t.py": {1: "n"}})


class Cli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, cwd)

    def write(self, name, data):
        os.makedirs(os.path.dirname(os.path.join(self.dir, name)) or ".", exist_ok=True)
        with open(os.path.join(self.dir, name), "wb") as fh:
            fh.write(data.encode() if isinstance(data, str) else data)

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = generate.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.dir, check=True,
                       capture_output=True, stdin=subprocess.DEVNULL)

    def check(self, batch):
        r = subprocess.run([sys.executable, MUTATE, "--check", batch], cwd=self.dir, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_every_entry_passes_mutate_check_for_awkward_sources(self):
        self.write("tool", '#!/usr/bin/env python3\n"""Doc."""\nimport sys\n\ndef f(a, b):\n    if not(a) and b in (1, 2) or a is None:\n'
                           '        return[a]\n    n = 0\n    n += 1; print(n)\n    sys.stdout.write(\n        "é" if n > 0 else "",\n    )\n'
                           '    return n == 1\n')
        self.write("crlf.py", b"x = [1, 1, True]\r\ny = not x\r\nfoo(1)\r\n")
        code, out, err = self.run_main("tool", "crlf.py", "--out", "batch.json")
        self.assertEqual(code, 0, err)
        with open("batch.json") as fh:
            batch = json.load(fh)
        self.assertIn(f"{len(batch)} ok, 0 bad", self.check("batch.json"))
        self.assertEqual({e["file"] for e in batch}, {"tool", "crlf.py"})

    def test_without_out_the_batch_is_on_stdout(self):
        self.write("m.py", "x = 1\n")
        code, out, _ = self.run_main("m.py")
        self.assertEqual(code, 0)
        self.assertEqual([e["new"] for e in json.loads(out)], ["2"])

    def test_the_same_file_twice_is_read_once(self):
        self.write("m.py", "x = 1\n")
        self.assertEqual(len(json.loads(self.run_main("m.py", "./m.py")[1])), 1)

    def test_max_and_seed(self):
        self.write("m.py", "x = [1, 2, 3, 4, 5, 6, 7, 8]\n")
        a = json.loads(self.run_main("m.py", "--max", "3")[1])
        self.assertEqual(len(a), 3)
        self.assertIn("3 of 8 candidates from 1 file(s)", self.run_main("m.py", "--max", "3")[2])
        self.assertEqual(a, json.loads(self.run_main("m.py", "--max", "3", "--seed", "0")[1]))
        self.assertNotEqual(a, json.loads(self.run_main("m.py", "--max", "3", "--seed", "7")[1]))
        self.assertEqual(self.run_main("m.py", "--max", "0")[0], 2)
        self.assertEqual(len(json.loads(self.run_main("m.py", "--max", "1")[1])), 1)

    def test_a_file_that_is_not_python_or_does_not_parse_is_refused_and_nothing_written(self):
        self.write("a.sh", "#!/bin/sh\nx=1\n")          # parses as Python, and is not
        self.write("b.py", "def (:\n")
        self.write("ok.py", "x = 1\n")
        for name in ("a.sh", "b.py", "absent.py"):
            with self.subTest(name=name):
                code, out, err = self.run_main("ok.py", name, "--out", "batch.json")
                self.assertEqual((code, out), (2, ""))
                self.assertIn(name, err)
                self.assertFalse(os.path.exists("batch.json"))

    def test_nothing_to_mutate_exits_1_and_writes_no_empty_batch(self):
        self.write("m.py", "x = 'a'\n")
        code, out, err = self.run_main("m.py", "--out", "batch.json")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("nothing to mutate", err)
        self.assertFalse(os.path.exists("batch.json"))

    def test_out_is_a_normal_file_and_never_an_input(self):
        self.write("m.py", "x = 1\n")
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self.assertEqual(self.run_main("m.py", "--out", "batch.json")[0], 0)
        self.assertEqual(os.stat("batch.json").st_mode & 0o777, 0o644)
        self.assertEqual(os.umask(0o022), 0o022)
        code, _, err = self.run_main("m.py", "--out", "./m.py")
        self.assertEqual(code, 2, err)
        with open("m.py") as fh:
            self.assertEqual(fh.read(), "x = 1\n")

    def test_an_out_that_cannot_be_written_says_so_and_leaves_nothing(self):
        self.write("m.py", "x = 1\n")
        os.mkdir("d")
        for out in ("d", "no/such/batch.json"):
            code, _, err = self.run_main("m.py", "--out", out)
            self.assertEqual(code, 2, err)
            self.assertIn("cannot write", err)
        self.assertEqual(sorted(os.listdir(".")), ["d", "m.py"])

    def test_a_diff_that_cannot_be_read_is_refused(self):
        self.write("m.py", "x = 1\n")
        code, out, err = self.run_main("m.py", "--diff", "absent")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("cannot read --diff", err)

    def repo(self, **files):
        """main holds FILES; the branch `work` is checked out."""
        self.git("init", "-q", "-b", "main")
        for name, data in files.items():
            self.write(name + ".py", data)
            self.git("add", name + ".py")
        self.git("commit", "-qm", "one")
        self.git("checkout", "-qb", "work")

    def test_a_link_in_the_diff_does_not_hide_its_target_lines(self):
        self.repo(m="a = 1\n")
        self.write("m.py", "a = 1\nb = 2\n")
        for link in ("a.py", "z.py"):              # one sorts before the target in the diff and one after
            os.symlink("m.py", link)
            self.git("add", "m.py", link)
        code, out, err = self.run_main("m.py", "--base", "main")
        self.assertEqual((code, [e["line"] for e in json.loads(out or "[]")]), (0, [2]), err)
        self.write("d", subprocess.run(["git", "diff", "--cached", "main"], capture_output=True, check=True).stdout)
        code, out, err = self.run_main("m.py", "--diff", "d")
        self.assertEqual((code, [e["line"] for e in json.loads(out or "[]")]), (0, [2]), err)

    def test_a_file_the_diff_cannot_show_is_named(self):
        self.repo(m="a = 1\n")
        self.write("new.py", "a = 1\n")
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        outside = os.path.join(other.name, "far.py")
        self.write(outside, "a = 1\n")
        self.write("d", "")
        for where in (("--base", "main"), ("--diff", "d")):
            code, _, err = self.run_main("new.py", outside, "m.py", *where)
            self.assertEqual(code, 1, err)
            self.assertIn("new.py: untracked", err)
            self.assertIn("far.py: outside", err)
            self.assertNotIn("m.py:", err)

    def test_nesting_too_deep_to_compile_is_exit_2_not_nothing_to_mutate(self):
        self.write("m.py", "x = " + "not " * 100000 + "a\n")
        code, out, err = self.run_main("m.py")
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("m.py", err)

    def test_an_integer_too_long_to_print_in_a_name_is_no_error(self):
        self.write("m.py", "x[0x" + "f" * 5000 + "]()\n")
        code, out, err = self.run_main("m.py")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(json.loads(out)), 2)

    def test_an_unexpected_error_is_exit_2(self):
        self.write("m.py", "x = 1\n")
        with mock.patch.object(generate, "is_python", side_effect=RuntimeError("boom")):
            code, out, err = self.run_main("m.py")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("boom", err)

    def test_max_compiles_only_what_it_takes(self):
        self.write("m.py", "x = [" + "1, " * 100 + "]\n")
        with mock.patch.object(generate, "_compiles", wraps=generate._compiles) as compiles:
            self.assertEqual(len(json.loads(self.run_main("m.py", "--max", "5")[1])), 5)
        self.assertEqual(compiles.call_count, 5)

    def test_out_may_be_a_device(self):
        self.write("m.py", "x = 1\n")
        code, _, err = self.run_main("m.py", "--out", os.devnull)
        self.assertEqual(code, 0, err)

    def command(self, *argv, **kw):
        kw.setdefault("stdout", subprocess.PIPE)
        return subprocess.run([sys.executable, COMMAND, *argv], cwd=self.dir, stderr=subprocess.PIPE, text=True,
                              stdin=subprocess.DEVNULL, timeout=60, **kw)

    def test_a_file_with_bare_cr_line_ends_is_finished(self):
        self.write("m.py", b"x = 1\rx = 1\r")
        r = self.command("m.py", "--out", "b.json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("2 of 2", r.stderr)
        self.check("b.json")

    def test_max_counts_only_entries_that_compile(self):
        data = "match d:\n    case {0: a, 1: b}:\n        pass\nx = [5, 7, 9]\n"    # 0 -> 1 repeats a key
        self.write("m.py", data)
        good = len(generate.mutants("m.py", data.encode()))
        self.assertEqual(len(generate.candidates("m.py", data.encode())), good + 1)
        for seed in range(8):
            code, out, err = self.run_main("m.py", "--max", str(good), "--seed", str(seed))
            self.assertEqual((code, len(json.loads(out))), (0, good), err)

    @unittest.skipUnless(os.path.exists("/dev/full"), "needs /dev/full")
    def test_stdout_that_cannot_be_written_is_exit_2(self):
        self.write("m.py", "x = 1\n")
        with open("/dev/full", "w") as full:
            r = self.command("m.py", stdout=full)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("cannot write stdout", r.stderr)
        self.assertNotIn("candidates", r.stderr)

    def test_an_untracked_name_that_reads_as_a_pattern_is_named(self):
        self.repo(a1="a = 1\n")
        self.write("a[1].py", "a = 1\n")
        code, _, err = self.run_main("a[1].py", "--base", "main")
        self.assertEqual(code, 1, err)
        self.assertIn("a[1].py: untracked", err)

    def test_base_keeps_only_added_lines_of_the_tree_as_it_is_now(self):
        self.git("init", "-q", "-b", "main")
        self.write("pkg/m.py", "a = 1\n")
        self.write("other.py", "a = 1\n")
        self.git("add", "pkg/m.py", "other.py")
        self.git("commit", "-qm", "one")
        self.git("checkout", "-qb", "work")
        self.write("pkg/m.py", "a = 1\nb = 2\n")
        self.git("commit", "-qam", "two")
        self.write("pkg/m.py", "z = 9\na = 1\nb = 2\n")          # not committed: line numbers are the working tree's
        code, out, err = self.run_main("pkg/m.py", "other.py", "--base", "main")
        self.assertEqual(code, 0, err)
        self.assertEqual([(e["file"], e["line"]) for e in json.loads(out)], [("pkg/m.py", 1), ("pkg/m.py", 3)])
        os.chdir("pkg")                                          # from a subdirectory the diff's paths still match
        code, out, err = self.run_main("m.py", "--base", "main")
        self.assertEqual([e["line"] for e in json.loads(out)], [1, 3], err)

    def test_diff_file_and_a_diff_that_no_longer_matches(self):
        self.write("m.py", "a = 1\nb = 2\n")
        self.write("d", "--- a/m.py\n+++ b/m.py\n@@ -1 +1,2 @@\n a = 1\n+b = 2\n")
        code, out, err = self.run_main("m.py", "--diff", "d")
        self.assertEqual([e["line"] for e in json.loads(out)], [2], err)
        self.write("m.py", "a = 1\nb = 2")                        # the added line is the last, with no newline
        self.assertEqual(self.run_main("m.py", "--diff", "d")[0], 0)
        self.write("m.py", "b = 2\na = 1\n")
        code, out, err = self.run_main("m.py", "--diff", "d")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("does not match", err)

    def test_base_and_diff_together_or_a_bad_ref_are_refused(self):
        self.write("m.py", "a = 1\n")
        self.write("d", "")
        self.assertEqual(self.run_main("m.py", "--diff", "d", "--base", "main")[0], 2)
        self.git("init", "-q")
        self.assertEqual(self.run_main("m.py", "--base", "nothing-by-this-name")[0], 2)
        code, _, err = self.run_main("m.py", "--base=--output=x")     # git would take it as an option and write x
        self.assertEqual(code, 2)
        self.assertIn("takes a ref", err)
        self.assertFalse(os.path.exists("x"))

    def test_the_tool_in_bin_runs_and_reaches_the_package(self):
        self.write("m.py", "x = 1\n")
        r = subprocess.run([sys.executable, TOOL, "m.py"], cwd=self.dir, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(json.loads(r.stdout)), 1)
        self.assertTrue(os.access(TOOL, os.X_OK))


if __name__ == "__main__":
    unittest.main()
