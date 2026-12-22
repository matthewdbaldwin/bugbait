"""mutation-generate: rule-based mutants of Python source, written as a batch `mutate --batch` runs as it is.

  mutation-generate FILE... [--base REF | --diff FILE] [--max N [--seed S]] [--out BATCH.json]

Reads each FILE (*.py, or a first line `#!...python`) with the standard library's `ast` and writes a JSON list of
{"file", "old", "new", "line", "label"} to --out, else stdout. One change per entry:

  compare     < and <=, > and >=, == and !=, in and not in, is and is not (each way, one link of a chain at a time)
  and / or    swapped, one operator at a time
  not         dropped
  constant    True and False swapped; an integer goes up by one
  return      a returned value becomes None
  removal     a statement that is a call, or an augmented assignment, becomes `pass`
  arithmetic  + and - swapped, * to //, / to *, and //, % and ** to *, augmented assignments too
  drop operand  a binary operation becomes one of its two sides
  drop slice  one bound of a slice is dropped

Arithmetic is not swapped where an operand is visibly text, a list or a tuple, nor is text or a literal list or tuple what a dropped operand
leaves behind. Changes that would do nothing (`a + 0` to `a - 0` or to `a`, `x[0:]` to `x[:]`) are not made.

Never changed: a string or bytes literal (docstrings and messages included), anything inside an f-string or an
annotation, the body of `if TYPE_CHECKING:` and the comparison of `if __name__ == "__main__":`. In `__exit__` and
`__aexit__`, `return False` is not changed to `return None`, which does the same; `False` still becomes `True` there.
Left out because it is seldom worth a test (see NOISE): what shows an object (`__repr__`, an exception's `__str__`),
the text of an exception or assert message, a print under a trace/debug/verbose flag, a boundary an earlier `elif`
branch makes unreachable, and `return False` as `return None`. A call on a logger is made but labelled
`(low priority)`, which `--max` takes last.
Every change alters the syntax tree, and one that does not compile is left out, so every entry passes `mutate --check`.

  --base REF   only mutants that touch a line added since the merge base with REF, uncommitted edits included
               (`git diff --merge-base REF`; an untracked file has no added lines: `git add -N` it first)
  --diff FILE  the same, from a saved diff; its added lines must still read the same in FILE
  --max N      at most N entries that compile, written in source order, taking the rules in turn: each rule's entries are
               ranked by the SHA-256 of (seed, file, line, old, new, label), and every rule's first is taken before any
               rule's second. The same input and seed pick the same entries; a larger N only adds to them. (The sample changed
               with the arithmetic, drop-operand and drop-slice rules: older runs' mutant sets are not comparable.)
  --seed S     a whole number (default 0): another seed picks another sample

Name the files as `mutate` is to see them (relative to the directory you run it from). Exit 0 a batch was written;
1 there was nothing to mutate (nothing is written); 2 usage, or a FILE that cannot be read, is not Python or does not
parse, or any other failure (nothing is written). The closing count is of entries out of candidates: a candidate
that does not compile is never an entry, and with --max only as many are compiled as it takes.
"""
import argparse
import ast
import codecs
import contextlib
import functools
import hashlib
import io
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import tokenize
import warnings

COMPARE = {ast.Lt: ("<", "<="), ast.LtE: ("<=", "<"), ast.Gt: (">", ">="), ast.GtE: (">=", ">"), ast.Eq: ("==", "!="),
           ast.NotEq: ("!=", "=="), ast.In: ("in", "not in"), ast.NotIn: ("not in", "in"), ast.Is: ("is", "is not"),
           ast.IsNot: ("is not", "is")}
BOOLEAN = {ast.And: ("and", "or"), ast.Or: ("or", "and")}
# % becomes * as // does: what is left after dividing has no opposite.
ARITHMETIC = {ast.Add: ("+", "-"), ast.Sub: ("-", "+"), ast.Mult: ("*", "//"), ast.Div: ("/", "*"),
              ast.FloorDiv: ("//", "*"), ast.Mod: ("%", "*"), ast.Pow: ("**", "*")}
ARITHMETIC_OPERATOR = re.compile(rb"\*\*|//|\+|-|\*|/|%")
# The number on the right that makes an operator do nothing, so neither swapping it nor dropping the number shows.
IDENTITY = {ast.Add: 0, ast.Sub: 0, ast.BitOr: 0, ast.BitXor: 0, ast.LShift: 0, ast.RShift: 0,
            ast.Mult: 1, ast.Div: 1, ast.FloorDiv: 1, ast.Pow: 1}
COMMUTATIVE = (ast.Add, ast.BitOr, ast.BitXor, ast.Mult)
# Kept without parentheses when it replaces the operation it was part of, if it is on one line.
ATOMS = (ast.Name, ast.Constant, ast.Attribute, ast.Subscript, ast.Call, ast.List, ast.Dict, ast.Set, ast.ListComp,
         ast.DictComp, ast.SetComp)
# The operator in the text between two operands, which otherwise holds only spaces, parentheses, backslashes and comments.
OPERATOR = re.compile(rb"not(?:\s|\\)+in\b|is(?:\s|\\)+not\b|<=|>=|==|!=|<|>|\bin\b|\bis\b|\band\b|\bor\b")
COMMENT = re.compile(rb"#[^\r\n]*")
HEADER = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

# Changes a syntax-only rule can tell are seldom worth a test, by the class that names them (see `noisy`), and what is
# done with each: "drop" makes none of them, "rank" makes them but marks them LOW so that a capped sample takes them last.
#   display  inside __repr__, and inside __str__ of an exception: they only decide how an object is shown
#   message  the text of an exception or assert message, and the arguments of warnings.warn
#   debug    a print under `if trace:`, `if debug:` or `if verbose:`
#   log      a call on a logger or a warnings filter, removed, or what its arguments are made of
#   shadowed a boundary no value can reach, because an earlier `elif` branch takes every value it would change
#   none     `return False` as `return None`, which every `if` and `not` reads the same
NOISE = {"display": "drop", "message": "drop", "debug": "drop", "log": "rank", "shadowed": "drop", "none": "drop"}
LOW = " (low priority)"
LOG_METHODS = frozenset(("debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log",
                         "simplefilter", "filterwarnings"))
LOG_OWNERS = frozenset(("log", "logger", "logging", "warnings"))
DEBUG_NAMES = ("trace", "debug", "verbose")
NEGATIONS = ("no", "not", "non")      # `no_debug`: what is under it runs when nothing is being debugged
ERROR_SUFFIXES = ("Error", "Exception", "Warning")


class SourceError(ValueError):
    """This source cannot be mutated; the message says why."""


def is_python(path, data):
    """The rule `mutate` uses: FILE ends in .py, or its first line is a #! line that names python."""
    first = data.split(b"\n", 1)[0]
    return path.endswith(".py") or (first.startswith(b"#!") and b"python" in first)


def _word(byte):
    return byte >= 0x80 or chr(byte).isalnum() or byte == ord("_")


def _is_int(node, value):
    return isinstance(node, ast.Constant) and type(node.value) is int and node.value == value


def _is_float(node):
    """A float literal or a `float(...)` call."""
    return (isinstance(node, ast.Constant) and type(node.value) is float) or (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float")


def _is_number(node, value, other=None):
    """VALUE as an int, or as a float when OTHER is itself a float: `a + 0.0` turns an int a into a float."""
    if not isinstance(node, ast.Constant) or node.value != value:
        return False
    return type(node.value) is int or (type(node.value) is float and other is not None and _is_float(other))


def _same_reference(a, b):
    """Two plain names or attribute chains that read the same thing (a call or a subscript may differ each time)."""
    def plain(n):
        while isinstance(n, ast.Attribute):
            n = n.value
        return isinstance(n, ast.Name)
    return plain(a) and plain(b) and ast.dump(a) == ast.dump(b)


def _is_none(node):
    return isinstance(node, ast.Constant) and node.value is None


def _is_text(node):
    return isinstance(node, ast.JoinedStr) or type(node).__name__ == "TemplateStr" or (
        isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)))


def _is_sequence(node):
    """Whether NODE is visibly text, a list or a tuple, on which + joins and * repeats. A name could be either."""
    if _is_text(node) or isinstance(node, (ast.List, ast.Tuple, ast.ListComp)):
        return True
    if isinstance(node, ast.IfExp):
        return _is_sequence(node.body) or _is_sequence(node.orelse)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Mod):
            return _is_sequence(node.left)
        return isinstance(node.op, (ast.Add, ast.Mult)) and (_is_sequence(node.left) or _is_sequence(node.right))
    if isinstance(node, ast.Call):
        f = node.func
        if isinstance(f, ast.Name):
            return f.id in ("str", "repr", "bytes", "bytearray", "list", "tuple", "sorted")
        return isinstance(f, ast.Attribute) and f.attr in ("join", "format")
    return False


def _swappable(left, op, right):
    identity = IDENTITY.get(type(op))
    return (type(op) in ARITHMETIC and not _is_sequence(left) and not _is_sequence(right)
            and not (identity is not None and _is_number(right, identity, left)))


def _is_type_checking(test):
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _is_main_guard(test):
    return isinstance(test, ast.Compare) and any(
        isinstance(n, ast.Name) and n.id == "__name__" for n in [test.left, *test.comparators])


def _plain(node):
    """A name or a chain of attributes on one: what a test can compare twice and read the same."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name)


def _number(node):
    return node.value if isinstance(node, ast.Constant) and type(node.value) in (int, float) else None


ORDER = {"<": ast.Lt, "<=": ast.LtE, ">": ast.Gt, ">=": ast.GtE}
FLIP = {ast.Lt: ast.Gt, ast.LtE: ast.GtE, ast.Gt: ast.Lt, ast.GtE: ast.LtE}


def _limits(node):
    """(what is compared, [(operator on it, number, whether the number is written first, operand it is)]) for a
    comparison of one plain reference with numbers by < <= > >=, or None for any other comparison."""
    operands = [node.left, *node.comparators]
    names = [o for o in operands if _number(o) is None]
    if not names or not all(_plain(o) and ast.dump(o) == ast.dump(names[0]) for o in names):
        return None
    out = []
    for i, (left, op, right) in enumerate(zip(operands, node.ops, operands[1:])):
        if type(op) not in FLIP or (_number(left) is None) == (_number(right) is None):
            return None
        first = _number(left) is not None
        out.append((FLIP[type(op)] if first else type(op), _number(left if first else right), first, i if first else i + 1))
    return ast.dump(names[0]), out


def _interval(limits):
    lo, lo_closed, hi, hi_closed = float("-inf"), False, float("inf"), False
    for op, number in limits:
        closed = op in (ast.GtE, ast.LtE)
        if op in (ast.Gt, ast.GtE):
            if number > lo or (number == lo and not closed):
                lo, lo_closed = number, closed
        elif number < hi or (number == hi and not closed):
            hi, hi_closed = number, closed
    return lo, lo_closed, hi, hi_closed


def _inside(point, interval):
    lo, lo_closed, hi, hi_closed = interval
    return (lo < point or (lo_closed and lo == point)) and (point < hi or (hi_closed and point == hi))


def _same_where_not_taken(was, now, taken):
    """Whether the values in the interval WAS and in NOW differ only where one of the intervals TAKEN has them: the
    answer is the same at every end point and between each two of them, which is all there is to look at."""
    ends = sorted({e for i in (was, now, *taken) for e in (i[0], i[2]) if abs(e) != float("inf")})
    try:
        points = ends + [(a + b) / 2 for a, b in zip(ends, ends[1:])] or [0]
    except OverflowError:       # numbers too large for a float: say nothing is shadowed
        return False
    return all(_inside(p, was) == _inside(p, now) or any(_inside(p, t) for t in taken) for p in points)


class _Source:
    """DATA's bytes with the offsets of its syntax tree, and the changes the operators propose for it."""

    def __init__(self, data):
        self.data = data
        self.starts, at = [], 0
        for line in data.splitlines(keepends=True):     # bytes split where Python's lines do: \n, \r\n, \r
            self.starts.append(at)
            at += len(line)
        if data.startswith(b"\xef\xbb\xbf"):            # ast counts line 1's columns from after the BOM
            self.starts[0] = 3
        self.found = []          # (start, end, new, context start, context end, label, noise class)
        self.noise = None        # the class of what is being visited, set by the visitor

    def span(self, node):
        return (self.starts[node.lineno - 1] + node.col_offset,
                self.starts[node.end_lineno - 1] + node.end_col_offset)

    def add(self, start, end, new, context, label, noise=None):
        if new and start and _word(self.data[start - 1]) and _word(new[0]):
            new = b" " + new        # `return[1]` must not become the name `returnNone`
        self.found.append((start, end, new, *self.span(context), label, self.noise or noise))

    def code(self, lo, hi):
        """data[lo:hi] with its comments blanked, so that nothing written in one is found."""
        return COMMENT.sub(lambda m: b" " * len(m.group()), self.data[lo:hi])

    def operator(self, left, right, was, now, node, kind=None, noise=None):
        """Replace the operator written between the LEFT and RIGHT operands."""
        lo, hi = self.span(left)[1], self.span(right)[0]
        m = (ARITHMETIC_OPERATOR if kind == "arithmetic" else OPERATOR).search(self.code(lo, hi))
        if m:
            self.add(lo + m.start(), lo + m.end(), now.encode(), node, f"{kind or self.kind(was)} {was} to {now}", noise)

    def keep(self, node, kept, label):
        """Replace the operation NODE with its operand KEPT."""
        start, end = self.span(node)
        a, b = self.span(kept)
        new = self.data[a:b]
        if not isinstance(kept, ATOMS) or b"\n" in new or b"\r" in new:
            new = b"(" + new + b")"
        elif end < len(self.data) and _word(self.data[end]) and _word(new[-1]):
            new += b" "             # `a+(b)if c` must not become `bif c`
        self.add(start, end, new, node, label)

    def drop_bounds(self, node, bounds):
        """Drop each bound of BOUNDS, a slice in the subscript NODE, with the parentheses around it; colons stay."""
        start, end = self.span(bounds)
        first = self.span(bounds.lower)[1] if bounds.lower else start
        colon = first + self.code(first, end).index(b":")
        if bounds.lower and not (_is_int(bounds.lower, 0) or _is_none(bounds.lower) or _last_backwards(bounds)):
            self.add(start, colon, b"", node, "drop slice lower bound")
        upper = bounds.upper
        if upper and not (_is_none(upper) or _whole_length(upper, node.value)):
            after = self.span(upper)[1]
            step = self.code(after, end).find(b":")
            self.add(colon + 1, end if step < 0 else after + step, b"", node, "drop slice upper bound")

    @staticmethod
    def kind(op):
        return "boolean" if op in ("and", "or") else "compare"


def _last_backwards(bounds):
    """`[-1::-1]`: it starts where a backwards slice starts anyway."""
    return all(isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub) and _is_int(n.operand, 1)
               for n in (bounds.lower, bounds.step))


def _whole_length(upper, sliced):
    """`x[:len(x)]`."""
    return (isinstance(upper, ast.Call) and isinstance(upper.func, ast.Name) and upper.func.id == "len"
            and len(upper.args) == 1 and ast.dump(upper.args[0]) == ast.dump(sliced))


def _call_kind(node, debugging):
    """What a call is for, where that only reports: "debug" for print while DEBUGGING, "log" for a call on a logger,
    "warn" for warnings.warn, else None."""
    f = node.func
    if isinstance(f, ast.Name):
        return "debug" if f.id == "print" and debugging else None
    if not (isinstance(f, ast.Attribute) and f.attr in LOG_METHODS):
        return None
    owner = f.value
    name = (owner.id if isinstance(owner, ast.Name) else owner.attr if isinstance(owner, ast.Attribute) else "")
    name = name.lower().strip("_")
    if name == "warnings":
        return {"warn": "warn", "simplefilter": "log", "filterwarnings": "log"}.get(f.attr)
    return "log" if name in LOG_OWNERS or name.endswith("logger") else None


def _is_text_of_names(node):
    """Whether NODE is a literal, or an f-string whose fields are only names and attributes."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (str, bytes))
    fields = [n.value for n in ast.walk(node) if type(n).__name__ in ("FormattedValue", "Interpolation")]
    return _is_text(node) and all(_plain(v) for v in fields)


def _is_message(node):
    """Whether NODE is visibly text that only shows values: a literal, an f-string, `%` or `.format` on a literal, or
    + joining such text to names and attributes, or `str` or `repr` of one. A call, a sum or a subscript in it runs
    code that the message does not tell apart, so those are left to the mutants."""
    if _is_text_of_names(node):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return all(_is_message(n) or _plain(n) for n in (node.left, node.right)) and (
            _is_message(node.left) or _is_message(node.right))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        args = node.right.elts if isinstance(node.right, ast.Tuple) else [node.right]
        return _is_text_of_names(node.left) and all(_plain(a) for a in args)
    if isinstance(node, ast.Call):
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr == "format":
            return (_is_text_of_names(f.value) and all(_plain(a) for a in node.args)
                    and all(_plain(k.value) and k.arg for k in node.keywords))
        return (isinstance(f, ast.Name) and f.id in ("str", "repr") and len(node.args) == 1
                and not node.keywords and _plain(node.args[0]))
    return False


def _is_debug_flag(test):
    """`trace`, `self.debug`, `VERBOSE`: a name that says the code under it is for finding out what happened."""
    name = test.id if isinstance(test, ast.Name) else test.attr if isinstance(test, ast.Attribute) else ""
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)     # backtrace_on and tracer are not trace
    lower = [word.lower() for word in words]
    return any(word in DEBUG_NAMES for word in lower) and not any(word in NEGATIONS for word in lower)


class _Visitor(ast.NodeVisitor):
    def __init__(self, source):
        self.source, self.function = source, None
        self.error_class = self.debugging = False
        self.earlier = {}        # id of an `elif` comparison: [(what it compares, interval)] the branches before it take
        self.shadowed = set()    # ids of the numbers in a comparison whose change nothing could notice

    @contextlib.contextmanager
    def within(self, noise):
        outer, self.source.noise = self.source.noise, self.source.noise or noise
        try:
            yield
        finally:
            self.source.noise = outer

    # Text that is only shown, and types: nothing here changes what the program does.
    def visit_JoinedStr(self, node):
        pass

    visit_TemplateStr = visit_TypeAlias = visit_JoinedStr

    def generic_visit(self, node):
        for name, value in ast.iter_fields(node):
            if name in ("annotation", "returns", "type_params"):
                continue
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST):
                    self.visit(child)

    def visit_FunctionDef(self, node):
        outer, self.function = self.function, node.name
        shows = node.name == "__repr__" or (node.name == "__str__" and self.error_class)
        with self.within("display" if shows else None):
            self.generic_visit(node)
        self.function = outer

    def visit_ClassDef(self, node):
        outer = self.error_class
        names = [b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else "" for b in node.bases]
        self.error_class = any(n.endswith(ERROR_SUFFIXES) for n in names)
        self.generic_visit(node)
        self.error_class = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Raise(self, node):
        call = node.exc if isinstance(node.exc, ast.Call) else None
        for name, value in ast.iter_fields(node):
            if value is not call and isinstance(value, ast.AST):
                self.visit(value)
        if call:
            self.visit(call.func)
            for arg in call.args:
                with self.within("message" if _is_message(arg) else None):
                    self.visit(arg)
            for keyword in call.keywords:
                self.visit(keyword)

    def visit_Assert(self, node):
        self.visit(node.test)
        if node.msg:
            with self.within("message" if _is_message(node.msg) else None):
                self.visit(node.msg)

    def visit_Call(self, node):
        kind = _call_kind(node, self.debugging)
        if kind == "warn":      # the text and a plain category show; the stack level, source and the rest are code
            self.visit(node.func)
            for i, arg in enumerate(node.args):
                with self.within("message" if (_is_message(arg) if i == 0 else i == 1 and _plain(arg)) else None):
                    self.visit(arg)
            for keyword in node.keywords:
                shown = (_is_message(keyword.value) if keyword.arg == "message"
                         else keyword.arg == "category" and _plain(keyword.value))
                with self.within("message" if shown else None):
                    self.visit(keyword)
            return
        with self.within({"log": "log", "debug": "debug"}.get(kind)):
            self.generic_visit(node)

    def visit_If(self, node):
        if id(node.test) not in self.earlier:
            self.take_before(node)
        if _is_debug_flag(node.test):
            outer, self.debugging = self.debugging, True
            for child in node.body:
                self.visit(child)
            self.debugging = outer
            for child in node.orelse:
                self.visit(child)
        elif _is_type_checking(node.test):
            for child in node.orelse:
                self.visit(child)
        elif _is_main_guard(node.test):
            for child in node.body + node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def take_before(self, node):
        """Note, for each `elif` after NODE, which values the branches before it have taken already."""
        taken = []
        while True:
            self.earlier[id(node.test)] = list(taken)
            limits = _limits(node.test) if isinstance(node.test, ast.Compare) else None
            if limits:
                taken.append((limits[0], _interval([(op, n) for op, n, _, _ in limits[1]])))
            if not (len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If)):
                return
            node = node.orelse[0]

    def unreachable(self, node, link=None, now=None, operand=None):
        """Whether LINK of the comparison NODE written as the operator NOW, or its number OPERAND one higher, makes no
        difference to the branch, since the branches before it take every value that would differ."""
        limits, taken = _limits(node), self.earlier.get(id(node))
        if not limits or not taken:
            return False
        subject, parts = limits
        taken = [i for what, i in taken if what == subject]
        if not taken:
            return False
        changed = []
        for i, (op, number, first, at) in enumerate(parts):
            if i == link:
                op = FLIP[now] if first else now
            elif at == operand:
                number += 1
            changed.append((op, number))
        return _same_where_not_taken(_interval([(op, n) for op, n, _, _ in parts]), _interval(changed), taken)

    def visit_Compare(self, node):
        operands = [node.left, *node.comparators]
        for i, (left, op, right) in enumerate(zip(operands, node.ops, operands[1:])):
            was, now = COMPARE[type(op)]
            seen = ORDER.get(now) and self.unreachable(node, i, ORDER[now])
            self.source.operator(left, right, was, now, node, noise="shadowed" if seen else None)
        for i, operand in enumerate(operands):
            if isinstance(operand, ast.Constant) and type(operand.value) is int and self.unreachable(node, operand=i):
                self.shadowed.add(id(operand))
        self.generic_visit(node)

    def visit_BoolOp(self, node):
        for left, right in zip(node.values, node.values[1:]):
            self.source.operator(left, right, *BOOLEAN[type(node.op)], node)
        self.generic_visit(node)

    def visit_BinOp(self, node):
        left, op, right = node.left, node.op, node.right
        if _swappable(left, op, right):
            self.source.operator(left, right, *ARITHMETIC[type(op)], node, "arithmetic")
        formats = isinstance(op, ast.Mod) and _is_sequence(left)
        types = isinstance(op, ast.BitOr) and (_is_none(left) or _is_none(right))
        same = isinstance(op, (ast.BitOr, ast.BitAnd)) and _same_reference(left, right)
        if not (formats or types or same):
            identity = IDENTITY.get(type(op))
            sides = [(left, right), (right, left)]
            if ast.dump(left) == ast.dump(right):
                del sides[1]
            for dropped, kept in sides:
                useless = identity is not None and _is_number(dropped, identity, kept) and (
                    dropped is right or isinstance(op, COMMUTATIVE))
                # 1 ** x is 1 whatever x is
                useless = useless or (isinstance(op, ast.Pow) and dropped is right and _is_number(left, 1, right))
                if not (useless or _is_text(kept) or isinstance(kept, (ast.List, ast.Tuple))):
                    self.source.keep(node, kept, f"drop operand {_short(dropped)}")
        self.generic_visit(node)

    def visit_Subscript(self, node):
        inner = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        for bounds in inner:
            if isinstance(bounds, ast.Slice):
                self.source.drop_bounds(node, bounds)
        self.generic_visit(node)

    def visit_UnaryOp(self, node):
        if isinstance(node.op, ast.Not):
            start = self.source.span(node)[0]
            m = re.compile(rb"not[ \t]*").match(self.source.data, start)
            if m:
                self.source.add(start, m.end(), b"", node, "drop not")
        self.generic_visit(node)

    def visit_Constant(self, node):
        value, (start, end) = node.value, self.source.span(node)
        if isinstance(value, bool):
            self.source.add(start, end, str(not value).encode(), node, f"constant {value} to {not value}")
        elif isinstance(value, int):
            text = self.source.data[start:end].lower()
            write = {b"0x": hex, b"0o": oct, b"0b": bin}.get(text[:2], str)
            try:
                new = write(value + 1)
                was = text.decode() if len(text) <= 20 else "integer"
                self.source.add(start, end, new.encode(), node,
                                f"constant {was} to {new if len(new) <= 20 else 'one more'}",
                                "shadowed" if id(node) in self.shadowed else None)
            except ValueError:      # an integer too long for Python to write in decimal
                pass

    def visit_Return(self, node):
        value = node.value
        none = isinstance(value, ast.Constant) and value.value is None
        exit_false = (self.function in ("__exit__", "__aexit__") and isinstance(value, ast.Constant)
                      and value.value is False)
        if value is not None and not none and not exit_false:
            self.source.add(*self.source.span(value), b"None", node, "return None",
                            "none" if isinstance(value, ast.Constant) and value.value is False else None)
        self.generic_visit(node)

    def remove(self, node, label, noise=None):
        self.source.add(*self.source.span(node), b"pass", node, label, noise)

    def visit_Expr(self, node):
        call = node.value.value if isinstance(node.value, ast.Await) else node.value
        if isinstance(call, ast.Call):
            self.remove(node, f"remove call {_short(call.func)}()", {"log": "log", "debug": "debug"}.get(_call_kind(call, self.debugging)))
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        self.remove(node, f"remove assignment to {_short(node.target)}")
        if _swappable(node.target, node.op, node.value):
            self.source.operator(node.target, node.value, *ARITHMETIC[type(node.op)], node, "arithmetic")
        self.generic_visit(node)


def _short(node):
    try:
        text = " ".join(ast.unparse(node).split())
    except (ValueError, RecursionError, MemoryError):     # an integer too long to print in decimal, or too deep
        return f"<{type(node).__name__}>"
    return text if len(text) <= 40 else text[:37] + "..."


def _parse(data, path):
    try:
        encoding = tokenize.detect_encoding(io.BytesIO(data).readline)[0]
        if codecs.lookup(encoding).name not in ("utf-8", "utf-8-sig", "ascii"):
            raise SourceError(f"its encoding is {encoding}; only UTF-8 can be mutated")
        data.decode("utf-8")
        compile(data, path, "exec", dont_inherit=True)
        return ast.parse(data)
    except SourceError:
        raise
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:    # ValueError: not UTF-8, or NUL
        raise SourceError(f"does not parse: {getattr(e, 'msg', e)}")


def _compiles(changed, path):
    try:
        compile(changed, path, "exec", dont_inherit=True)
        return True
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False


def _only_on_its_line(data, start, end):
    """data[start:end] starts exactly once, at START, on START's line, lines counted as `mutate` counts them (by \n)."""
    old, first = data[start:end], data.rfind(b"\n", 0, start) + 1
    stop = data.find(b"\n", start)
    stop = (len(data) if stop < 0 else stop) + len(old)       # an occurrence starting on this line ends before this
    return data.find(old, first, stop) == start and data.find(old, start + 1, stop) < 0


def _boundary(data, i):
    return i >= len(data) or data[i] & 0xC0 != 0x80


def _locate(data, start, end):
    """(start, end, line) of the text around data[start:end] that starts exactly once on its line: widened to the left
    as far as the line's beginning, then to the right, never splitting a character. Lines end at \\n only, as `mutate`
    counts them: from there to the end of the file a text always starts just once, so the search ends."""
    first = data.rfind(b"\n", 0, start) + 1
    if first == 0 and data.startswith(b"\xef\xbb\xbf"):
        first = 3
    left = start - first

    def window(width):                                    # widening by more only keeps a unique text unique
        a, b = start - min(width, left), end + max(width - left, 0)
        while not _boundary(data, a):
            a -= 1
        while not _boundary(data, b):
            b += 1
        return a, min(b, len(data))

    low, high = -1, 0                                     # window(low) is not unique, window(high) is tried next
    while not _only_on_its_line(data, *window(high)):
        low, high = high, high * 2 or 1
    while high - low > 1:
        middle = (low + high) // 2
        if _only_on_its_line(data, *window(middle)):
            high = middle
        else:
            low = middle
    start, end = window(high)
    return start, end, data.count(b"\n", 0, start) + 1


def candidates(path, data, lines=None):
    """(entry, compiles) for each change to DATA, the bytes of PATH, in source order, but the classes NOISE drops;
    compiles() says whether the file still compiles with it. LINES (a set of line numbers) keeps only the changes that
    touch one of them. SourceError when the source cannot be mutated."""
    out = []
    for entry, compiles, noise in noisy(path, data, lines):
        if NOISE.get(noise) == "rank":
            entry = dict(entry, label=entry["label"] + LOW)
        if NOISE.get(noise) != "drop":
            out.append((entry, compiles))
    return out


def noisy(path, data, lines=None):
    """(entry, compiles, class) for each change `candidates` would make were nothing dropped: class is a key of NOISE
    when a syntax-only rule marks the change as seldom worth a test, else None."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tree = _parse(data, path)
    source = _Source(data)
    try:
        _Visitor(source).visit(tree)
    except (RecursionError, MemoryError):
        raise SourceError("is nested too deeply")
    out = []
    for start, end, new, outer_start, outer_end, label, noise in sorted(source.found, key=lambda f: (f[0], f[1])):
        if lines is not None:
            # A removal or a return is its whole statement; an operator or a constant is the text it replaces.
            whole = label.startswith(("remove ", "return "))
            first, last = (outer_start, outer_end) if whole else (start, end)
            touched = range(data.count(b"\n", 0, first) + 1, data.count(b"\n", 0, last - 1) + 2)
            if not any(n in lines for n in touched):
                continue
        at, until, line = _locate(data, outer_start, outer_end)
        entry = {"file": path, "old": data[at:until].decode(),
                 "new": (data[at:start] + new + data[end:until]).decode(), "line": line, "label": label}
        out.append((entry, functools.partial(_changed_compiles, data, start, end, new, path), noise))
    return out


def _changed_compiles(data, start, end, new, path):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _compiles(data[:start] + new + data[end:], path)


def mutants(path, data, lines=None):
    """The batch entries for DATA: the candidates that compile."""
    return [entry for entry, compiles in candidates(path, data, lines) if compiles()]


def _family(label):
    """The rule a label comes from: its first word, or two where the first is `drop`."""
    words = label.split()
    return " ".join(words[:2]) if words[0] == "drop" else words[0]


def sample(entries, limit, seed=0, keep=lambda entry: True):
    """At most LIMIT of ENTRIES, in their order, taking the rules in turn: each rule's entries are ranked by their
    SHA-256 with SEED, and all first places are taken (by SHA-256) before any second place."""
    def rank(i):
        e = entries[i]
        key = json.dumps([seed, e["file"], e["line"], e["old"], e["new"], e["label"]])
        return hashlib.sha256(key.encode()).digest(), i

    def low(i):
        return entries[i]["label"].endswith(LOW)

    order, place = [], {}
    for i in sorted(range(len(entries)), key=rank):
        family = (_family(entries[i]["label"]), low(i))
        place[family] = place.get(family, 0) + 1
        order.append((low(i), place[family], rank(i), i))
    kept = (i for *_, i in sorted(order) if keep(entries[i]))
    return [entries[i] for i in sorted(itertools.islice(kept, limit))]


def _diff_path(header):
    """The file a `+++` line names, or None for /dev/null."""
    name = header[4:].rstrip("\r").split("\t")[0]
    if name.startswith('"') and name.endswith('"'):     # git quotes a name with a tab, a quote or a high byte
        raw = name[1:-1].encode("utf-8", "surrogateescape").decode("unicode_escape")     # one character per byte
        name = raw.encode("latin-1").decode("utf-8", "surrogateescape")
    if name == "/dev/null":
        return None
    return name[2:] if name.startswith("b/") else name


def added_lines(diff):
    """{path: {line number in the new file: its text}} for the lines a unified diff adds."""
    out, path, old_left, new_left, number = {}, None, 0, 0, 0
    for text in diff.split("\n"):
        if old_left > 0 or new_left > 0:        # inside a hunk, where `+++ x` is an added line "++ x"
            kind = text[:1]
            if kind == "+":
                if path is not None:
                    out.setdefault(path, {})[number] = text[1:]
                number, new_left = number + 1, new_left - 1
            elif kind == "-":
                old_left -= 1
            elif kind != "\\":
                number, old_left, new_left = number + 1, old_left - 1, new_left - 1
        elif text.startswith("+++ "):
            path = _diff_path(text)
        elif m := HEADER.match(text):
            old_left, number, new_left = (int(g) if g is not None else 1 for g in m.groups())
    return out


def _die(message):
    print("mutation-generate: " + message, file=sys.stderr)
    sys.exit(2)


def _git(*args):
    try:
        p = subprocess.run(["git", *args], capture_output=True, stdin=subprocess.DEVNULL)
    except OSError as e:
        _die(f"git could not run: {e.strerror}")
    return p.returncode, p.stdout.decode("utf-8", "surrogateescape"), p.stderr.decode("utf-8", "replace").strip()


def _diff_lines(args):
    """(repository root, {real path: {line: text}}) from --base or --diff."""
    code, out, _ = _git("rev-parse", "--show-toplevel")
    top = out.rstrip("\n") if code == 0 else os.getcwd()
    if args.diff is not None:
        try:
            with open(args.diff, "rb") as fh:
                diff = fh.read().decode("utf-8", "surrogateescape")
        except OSError as e:
            _die(f"cannot read --diff {args.diff}: {e.strerror}")
    else:
        if args.base.startswith("-"):
            _die("--base takes a ref, not an option")
        code, diff, err = _git("-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                               "--no-relative", "--src-prefix=a/", "--dst-prefix=b/", "--merge-base", args.base, "--")
        if code:
            _die(f"git diff --merge-base {args.base} failed: {err[:200]}")
    added = {}
    for name, lines in added_lines(diff).items():
        path = os.path.join(top, name)
        if not os.path.islink(path):                      # a link's "added line" is its target's name, not Python
            added[os.path.realpath(path)] = lines
    return top, added


def _note_unseen(path, real, top, added):
    """Say why the diff can show no line of PATH, when that is so."""
    if real in added:
        return
    root = os.path.realpath(top)
    if os.path.commonpath([root, real]) != root:
        print(f"mutation-generate: {path}: outside the diff's repository; no lines taken", file=sys.stderr)
    elif _git("--literal-pathspecs", "-C", root, "ls-files", "--error-unmatch", "--", real)[0] == 1:
        print(f"mutation-generate: {path}: untracked, so the diff does not show it (git add -N it)", file=sys.stderr)


def _write(path, text):
    """Replace PATH with TEXT in one step, with the mode a new file would get. A device or a pipe is written to."""
    try:
        if os.path.exists(path) and not os.path.isfile(path):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            return
        fd, staged = tempfile.mkstemp(prefix=".mutation-generate-", dir=os.path.dirname(os.path.abspath(path)))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            mask = os.umask(0)
            os.umask(mask)
            os.chmod(staged, 0o666 & ~mask)
            os.replace(staged, path)
        finally:
            if os.path.exists(staged):
                os.unlink(staged)
    except OSError as e:
        _die(f"cannot write {path}: {e.strerror}")


def main(argv=None):
    try:
        return _run(argv)
    except Exception as e:                                # exit 1 means "nothing to mutate", so never leak one
        _die(f"failed: {type(e).__name__}: {e}")


def _run(argv):
    ap = argparse.ArgumentParser(prog="mutation-generate", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", metavar="FILE")
    ap.add_argument("--out", help="write the batch here (default: stdout)")
    where = ap.add_mutually_exclusive_group()
    where.add_argument("--base", metavar="REF", help="only lines added since the merge base with REF")
    where.add_argument("--diff", metavar="FILE", help="only lines this diff adds")
    ap.add_argument("--max", type=int, metavar="N", help="at most N entries, a seeded sample")
    ap.add_argument("--seed", type=int, default=0, help="which sample --max takes (default %(default)s)")
    args = ap.parse_args(argv)
    if args.max is not None and args.max < 1:
        _die("--max must be at least 1")
    top, added = _diff_lines(args) if args.base is not None or args.diff is not None else (None, None)
    found, done = [], set()
    for path in args.files:
        real = os.path.realpath(path)
        if real in done:
            continue
        done.add(real)
        if args.out and real == os.path.realpath(args.out):
            _die(f"--out would overwrite the input {path}")
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as e:
            _die(f"{path}: {e.strerror}")
        if not is_python(path, data):
            _die(f"{path}: not Python (no .py suffix and no python #! line)")
        lines = None
        if added is not None:
            _note_unseen(path, real, top, added)
            lines = added.get(real, {})
            text = data.split(b"\n")
            for n, want in lines.items():
                if n > len(text) or text[n - 1].rstrip(b"\r") != want.encode("utf-8", "surrogateescape").rstrip(b"\r"):
                    _die(f"{path}: line {n} does not match the diff; take the diff again")
        try:
            found += candidates(path, data, None if lines is None else set(lines))
        except SourceError as e:
            _die(f"{path}: {e}")
    compiles = {id(entry): check for entry, check in found}
    entries = [entry for entry, _ in found]
    total = len(entries)
    keep = lambda entry: compiles[id(entry)]()
    if args.max is None:
        entries = [entry for entry in entries if keep(entry)]
    else:
        entries = sample(entries, args.max, args.seed, keep)
    if not entries:
        print("mutation-generate: nothing to mutate; nothing written", file=sys.stderr)
        return 1
    text = json.dumps(entries, indent=1) + "\n"
    if args.out:
        _write(args.out, text)
    else:
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except OSError as e:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())    # or the flush at exit fails again: 120
            _die(f"cannot write stdout: {e.strerror}")
    print(f"mutation-generate: {len(entries)} of {total} candidates from {len(done)} file(s)", file=sys.stderr)
    return 0
