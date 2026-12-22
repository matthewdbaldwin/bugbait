"""The shape of a --limits batch: how many entries, one per line of a file, and no test command that runs a whole suite.

bin/mutate loads this for --limits only. It keeps its own copy of _ASSIGN, _PYTHON and _first_line, which it needs without
the package; tests/test_limits.py holds the two alike.
"""
import os, re, shlex

def _first_line(data, old_b):
    """The 1-based line where OLD's first occurrence starts in DATA, or None when it is not there."""
    at = data.find(old_b)
    return None if at < 0 else data.count(b"\n", 0, at) + 1

LIMIT_ENTRIES = 18    # --limits: at most this many entries in one batch

_SEPARATORS = {"&&", "||", ";", "|", "&", ";;", "|&", "(", ")", "()"}    # "()" is how `f()` lexes
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?\Z")

def _text_of(cmd):
    """The shell text of a command: S for ["sh", "-c", S], else the argv joined as the shell would read it."""
    return cmd[2] if len(cmd) == 3 and cmd[:2] == ["sh", "-c"] else shlex.join(cmd)

def _shell_parts(text):
    """The simple commands of a shell line (split on && || ; | & and newlines) as token lists, redirections left out.
    [] when the text does not tokenise (an open quote): such a line is not judged."""
    lex = shlex.shlex(text.replace("\n", ";"), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        toks = list(lex)
    except ValueError:
        return []
    parts, cur, skip = [], [], False
    for t in toks:
        if skip:
            skip = False
            continue
        if t in _SEPARATORS:
            parts.append(cur); cur = []
        elif set(t) <= set("<>&") and ("<" in t or ">" in t):    # a redirection: drop it and its target (2>&1 lexes as 2, >&, 1)
            if cur and cur[-1].isdigit():
                cur.pop()
            skip = True
        else:
            cur.append(t)
    parts.append(cur)
    return [p for p in parts if p]

_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "{", "!"}    # a reserved word that leads a simple command

def _strip_prefix(toks):
    """TOKS without leading reserved words (do, then, {, ! ...), `time [-p]`, VAR=val words, `env [-flags] [VAR=val...]` and
    `timeout [opts] N`."""
    toks = list(toks)
    while toks:
        if toks[0] in _KEYWORDS:
            toks.pop(0)
        elif toks[0] == "time":
            toks.pop(0)
            if toks[:1] == ["-p"]:
                toks.pop(0)
        elif _ASSIGN.match(toks[0]):
            toks.pop(0)
        elif os.path.basename(toks[0]) == "env":
            toks.pop(0)
            while toks and (toks[0].startswith("-") or _ASSIGN.match(toks[0])):
                if toks.pop(0) in ("-u", "-C", "--unset", "--chdir") and toks:
                    toks.pop(0)
        elif os.path.basename(toks[0]) == "timeout":
            toks.pop(0)
            while toks and toks[0].startswith("-"):
                if toks.pop(0) in ("-s", "-k", "--signal", "--kill-after") and toks:
                    toks.pop(0)
            if toks:
                toks.pop(0)       # the duration
        else:
            break
    return toks

def _positionals(args, valued=()):
    """The non-option words of ARGS; an option in VALUED takes the next word as its value."""
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a in valued:
            skip = True
        elif not a.startswith("-"):
            out.append(a)
    return out

def _python_args(args):
    """ARGS of a python command with its interpreter options taken off: ["-m", MODULE, ...] for -m, else [SCRIPT, ...]; None for
    -c. A value option (-W ARG, -X OPT, --check-hash-based-pycs MODE) takes its value with it, and a short cluster such as -bW or
    -um reads as Python reads it: each letter a flag up to the first one that takes a value."""
    args = list(args)
    while args and args[0].startswith("-") and args[0] != "-":
        a = args.pop(0)
        if a == "--check-hash-based-pycs":
            args[:1] = []
            continue
        if a.startswith("--"):
            continue
        for i, ch in enumerate(a[1:], 1):
            if ch not in "cmWX":
                continue
            if ch == "c":
                return None
            val = a[i + 1:] or (args.pop(0) if args else None)
            if ch == "m":
                return ["-m", val, *args] if val else []
            break
    return args

def _plain_discover_pattern(args):
    """True when the unittest discover ARGS carry a -p/--pattern whose value has no glob character (*, ?, [): it names one file. A repeated -p is judged on its LAST value, as unittest takes it."""
    val = None
    for i, a in enumerate(args):
        if a in ("-p", "--pattern"):
            val = args[i + 1] if i + 1 < len(args) else ""
        elif a.startswith("--pattern="):
            val = a[len("--pattern="):]
        elif a.startswith("-p") and not a.startswith("--"):
            val = a[2:]
    return bool(val) and not any(c in val for c in "*?[")

def _suite_shape(toks):
    """The full-suite shape this one simple command has, or None."""
    if not toks:
        return None
    prog, rest = os.path.basename(toks[0]), toks[1:]
    if _PYTHON.match(prog):
        rest = _python_args(rest)
        if rest is None:
            return None
        if rest[:1] == ["-m"] and len(rest) > 1:
            if rest[1] == "unittest":
                args = rest[2:]
                if "discover" in args:
                    # discover narrows to one module only through a -p/--pattern with no glob character
                    return None if _plain_discover_pattern(args) else "python -m unittest with no test names"
                if not _positionals(args, ("-k",)):
                    return "python -m unittest with no test names"
                return None
            if rest[1] == "pytest":
                prog, rest = "pytest", rest[2:]
            else:
                return None
        elif rest:
            prog, rest = os.path.basename(rest[0]), rest[1:]
    if prog == "run_all.py":
        return None if any(a == "--only" or a.startswith("--only=") for a in rest) else "tests/run_all.py without --only"
    if prog in ("pytest", "py.test"):
        return None if _positionals(rest, ("-k", "-m", "-p", "-c", "-o")) else "pytest with no test path"
    if prog in ("npm", "yarn", "pnpm"):
        if rest[:1] == ["test"]:
            args = rest[1:]
        elif rest[:2] == ["run", "test"]:
            args = rest[2:]
        else:
            return None
        return None if _positionals(args) else f"{prog} test with no test file"     # a bare `--` is not a file
    if prog == "npx":
        while rest and rest[0].startswith("-"):
            rest = rest[1:]
        if not rest:
            return None
        prog, rest = os.path.basename(rest[0]), rest[1:]
    if prog in ("jest", "vitest"):
        if prog == "vitest" and rest[:1] in (["run"], ["watch"]):
            rest = rest[1:]
        valued = ("-c", "--config", "-t", "--testNamePattern", "--reporter", "--project", "--root", "--dir")
        return None if _positionals(rest, valued) else f"{prog} with no test file"
    return None

def full_suite(cmd):
    """The name of the full-suite shape CMD (an argv list, or ["sh", "-c", S]) has, or None. --limits refuses an entry whose
    command runs a whole suite: run_all.py without --only, python -m unittest with no names or with discover (unless -p has no glob character), pytest with no
    path or node id, npm/yarn/pnpm test with no file, jest or vitest with no file. Each part of a && || ; | list is judged,
    after leading reserved words (do, then, else, {, ! ...), time, VAR=val words, env and timeout, and through every `sh -c STR`
    layer (each STR is shorter than the text it came from, so the descent ends)."""
    def judge(text):
        for part in _shell_parts(text):
            toks = _strip_prefix(part)
            if len(toks) >= 3 and os.path.basename(toks[0]) in ("sh", "bash") and toks[1] == "-c":
                found = judge(toks[2])
            else:
                found = _suite_shape(toks)
            if found:
                return found
        return None
    return judge(_text_of(cmd))

def limit_problems(items, cmd=None):
    """--limits: {entry index (1-based): reason} for the entries the batch's shape refuses. Each reason names --limits."""
    out, seen = {}, {}
    for i, m in enumerate(items, 1):
        if i > LIMIT_ENTRIES:
            out[i] = f"--limits: more than {LIMIT_ENTRIES} entries"
            continue
        try:
            with open(m.file, "rb") as fh:
                data = fh.read()
            old_b = m.old.encode()
            key = (os.path.realpath(m.file), m.line or _first_line(data, old_b))
        except (OSError, ValueError, UnicodeEncodeError):
            continue          # unreadable, or OLD not encodable: the usual check says BAD
        if key[1] is None:    # OLD missing: the usual check says BAD
            continue
        if key in seen:
            j, file_ = seen[key]
            out[i] = f"--limits: on the same line as entry {j} ({file_}:{key[1]}); one entry per line"
            continue
        seen[key] = (i, m.file)
    for i, m in enumerate(items, 1):
        shape = full_suite(m.cmd or cmd) if i not in out and (m.cmd or cmd) else None
        if shape:
            out[i] = f"--limits: its test command runs the full suite ({shape}); scope it to the module under test"
    return out
