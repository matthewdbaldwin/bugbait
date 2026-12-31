"""The fixed TypeScript operators of mutation-propose: ?. to ., ?? to ||, a dropped await, and a removed narrowing
check, made by rule on the lines a diff added. No model, no dependency: a small mask blanks strings, comments and
regular expressions, and patterns match what is left. It is not a parser, so what it cannot read it leaves alone;
`mutate --check` still judges every entry. Everything here reads; nothing is run."""
import os
import re

from bugbait import generate, jshook

EXTENSIONS = (".ts", ".tsx", ".mts", ".cts")
# what a / starts a regular expression after; after anything else it divides
BEFORE_REGEX = re.compile(r"(?:^|[(,=:\[!&|?{};+\-*%<>^~]|"
                          r"\b(?:return|case|typeof|delete|void|in|of|new|throw|else|do|instanceof|yield|await))\s*$")
REGEX = re.compile(r"/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/")
# A backtick opens a template only after an operator, a keyword or a tag's name. Elsewhere it is JSX text, or sits in a
# regular expression that was not seen, and pairing it would read the code after it as text and the text as code
BEFORE_TEMPLATE = re.compile(r"(?:(?:^|=>|[(,=:\[!&|?{};+\-*%<^~]|\s>)\s*|[\w$)\]]|"
                             r"\b(?:return|case|typeof|delete|void|in|of|new|throw|else|do|instanceof|yield|await) +)$")
TAG_END = re.compile(r"(?<!=)>\s*$")
AFTER_TEMPLATE = re.compile(r"[^\w$`'\"{]|$|(?:as|in|instanceof|satisfies)\b")

OPTIONAL = re.compile(r"\?\.(?!\d)")                    # a ?.5 : 1 is a ternary
NULLISH = re.compile(r"(?<!\?)\?\?(?![?=])")
AWAIT = re.compile(r"(?<![\w$.])await(?![\w$])(?:\s+(?!using\b)(?=[^\s:=,);.?])|(?=\())")

REF = r"[A-Za-z_$][\w$]*(?:(?:\?\.|!?\.)[A-Za-z_$][\w$]*|\[[^\[\]]*\])*"
TEXT = r"""(?:'_*'|"_*")"""                             # a string, as the mask leaves it
# (pattern, what takes its place): the check stops filtering. One that lets values through becomes true, one that
# turns them away becomes false
CHECKS = [(re.compile(p), new) for p, new in (
    (r"\btypeof\s+%s\s*===?\s*%s" % (REF, TEXT), "true"),
    (r"\btypeof\s+%s\s*!==?\s*%s" % (REF, TEXT), "false"),
    (r"(?<![\w$.])%s\s*!==?\s*(?:null|undefined)\b" % REF, "true"),
    (r"(?<![\w$.])%s\s*===?\s*(?:null|undefined)\b" % REF, "false"),
    (r"(?<![\w$.])%s\s+instanceof\s+%s" % (REF, REF), "true"),
    (r"%s\s+in\s+%s" % (TEXT, REF), "true"),
    (r"\bArray\.isArray\(\s*%s\s*\)" % REF, "true"),
)]
# the check must be a whole operand: `a + b != null` is not a check of b
BEFORE_CHECK = re.compile(r"(?:^|[(?:,!{\[]|(?<![=!<>])=|&&|\|\||=>|\breturn)\s*$")
AFTER_CHECK = re.compile(r"\s*(?:$|[)?;,:}\]]|&&|\|\|)")
GUARD = re.compile(r"\bif\s*\(\s*(!%s)\s*(?=\)|\|\|)" % REF)      # if (!user) return


class Unreadable(Exception):
    """The mask cannot tell code from text somewhere in the file, so none of it is mutated."""


def mask(text):
    """TEXT with the same length and lines, the inside of every string, template and regular expression turned to _ and
    every comment to spaces. The code inside ${...} stays. A line with an unclosed quote is blanked whole; a template or
    block comment that does not close, or a backtick where no template can start or end, raises Unreadable."""
    out, i, n, braces = list(text), 0, len(text), []      # braces: one depth for each ${ we are inside
    unread = []                                           # (start, end) of the lines blanked at the end

    def blank(a, b, fill="_"):
        out[a:b] = [c if c == "\n" else fill for c in text[a:b]]

    def template(a):
        """From A, inside a template: past its closing backtick, or past a ${, which is code again."""
        j = a
        while j < n and text[j] != "`" and not text.startswith("${", j):
            j += 2 if text[j] == "\\" else 1
        if j >= n:
            raise Unreadable
        blank(a, j)
        if text[j] == "$":
            braces.append(0)
            return j + 2
        if not AFTER_TEMPLATE.match(text, j + 1):
            raise Unreadable
        return j + 1

    while i < n:
        c = text[i]
        line = text.rfind("\n", 0, i) + 1
        if text.startswith("//", i):
            end = text.find("\n", i)
            end = n if end < 0 else end
            blank(i, end, " ")
            i = end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise Unreadable
            blank(i, end + 2, " ")
            i = end + 2
        elif c in "'\"":
            j = i + 1
            while j < n and text[j] not in (c, "\n"):
                j += 2 if text[j] == "\\" else 1
            if j < n and text[j] == c:
                blank(i + 1, j)
                i = j + 1
            else:                   # an apostrophe in JSX text, say: what the rest of the line holds cannot be told
                end = text.find("\n", i)
                i = n if end < 0 else end
                unread.append((line, i))
        elif c == "`":
            before = "".join(out[line:i])
            above = "".join(out[max(0, i - 200):i])
            if not BEFORE_TEMPLATE.search(before) or not before.strip() and TAG_END.search(above) \
                    or before.endswith(">") and not before.endswith("=>"):
                raise Unreadable
            i = template(i + 1)
        # </ closes a JSX tag
        elif c == "/" and text[i - 1:i] != "<" and BEFORE_REGEX.search("".join(out[line:i])) \
                and (m := REGEX.match(text, i)):
            blank(i + 1, m.end() - 1)
            i = m.end()
        elif c == "}" and braces and not braces[-1]:
            braces.pop()
            i = template(i + 1)
        else:
            if braces and c in "{}":
                braces[-1] += 1 if c == "{" else -1
            i += 1
    if braces:
        raise Unreadable
    for a, b in unread:
        blank(a, b, " ")
    return "".join(out)


def edits(code, line):
    """(operator, label, [(start, end, new)]) for each mutant of LINE, CODE being that line masked."""
    for m in OPTIONAL.finditer(code):
        dot = "" if code[m.end():m.end() + 1] in ("(", "[", "<") else "."       # f?.(x) is f(x), not f.(x)
        yield 0, "?. to .", [(m.start(), m.end(), dot)]
    # every ?? of the line at once: `a || b ?? c` does not parse
    every = [(m.start(), m.end(), "||") for m in NULLISH.finditer(code)]
    if every:
        yield 1, "?? to ||", every
    for m in AWAIT.finditer(code):
        if not re.search(r"\bfor\s*$", code[:m.start()]):
            yield 2, "drop await", [(m.start(), m.end(), "")]
    for pattern, new in CHECKS:
        for m in pattern.finditer(code):
            if BEFORE_CHECK.search(code[:m.start()]) and AFTER_CHECK.match(code, m.end()):
                # typeof x === "undefined" turns values away, as == undefined does
                flip = m[0].startswith("typeof") and line[m.start():m.end()][-11:-1] in ("'undefined", '"undefined')
                yield 3, "remove narrowing check", [(m.start(), m.end(),
                                                     {"true": "false", "false": "true"}[new] if flip else new)]
    for m in GUARD.finditer(code):
        yield 3, "remove narrowing check", [(m.start(1), m.end(1), "false")]


def entry(name, number, line, label, changes):
    """A batch entry whose OLD starts at the first change, or earlier when that text starts twice on the line."""
    start = changes[0][0]
    while start and sum(line.startswith(line[start:], i) for i in range(len(line))) != 1:
        start -= 1
    new = line
    for a, b, text in reversed(changes):
        new = new[:a] + text + new[b:]
    return {"file": name, "line": number, "old": line[start:], "new": new[start:], "label": label}


def mutants(repo, diff):
    """The operator mutants on the lines DIFF added to TypeScript sources under REPO (a real path), the four operators
    taking turns so that a cap keeps some of each. Tests, declarations and a diff that does not match its file give
    none."""
    found = [[], [], [], []]
    for name, added in generate.added_lines(diff).items():
        if not (name.endswith(EXTENSIONS) and jshook.is_source(name)):
            continue
        path = os.path.join(repo, name)
        try:
            if not os.path.realpath(path).startswith(repo + os.sep):
                continue
            with open(path, encoding="utf-8", newline="") as fh:
                text = fh.read()
        except (OSError, ValueError):
            continue
        try:
            lines, code = text.split("\n"), mask(text).split("\n")
        except Unreadable:
            continue
        for number in sorted(added):
            if not (0 < number <= len(lines) and lines[number - 1].rstrip("\r") == added[number].rstrip("\r")):
                continue
            line = lines[number - 1].rstrip("\r")
            for kind, label, changes in edits(code[number - 1].rstrip("\r"), line):
                found[kind].append(entry(name, number, line, label, changes))
    turns = sorted((i, kind) for kind, group in enumerate(found) for i in range(len(group)))
    return [found[kind][i] for i, kind in turns]
