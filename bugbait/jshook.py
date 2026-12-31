"""What bugbait-stop-hook needs to know about a JavaScript or TypeScript file: which test files to run for it, the
command that runs them, and where the canary goes. Everything here reads files; nothing is run."""
import json
import os
import re
import shlex

EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
CANARY = 'throw new Error("bugbait canary");\n'
MAX_TESTS = 3
TEST_DIRS = {"tests", "test", "__tests__", "__mocks__", "e2e"}
# e2e and integration tests may reach a real database or service: mutated code must not
DATA_TESTS = ({"db", "integration"}, {"api", "integration"})   # db-integration/, api-integration/: tests wherever they are
TEST_WORDS = {"test", "tests", "testing", "spec", "specs"}   # in a directory's name, they say that it holds tests
NAMED_TEST = re.compile(r"\.(test|spec)\.[^./]+$")
# a file under __tests__/ with no such name is a test only if it declares one: a helper run alone fails jest
DECLARES = re.compile(r"(?<![\w.$])(?:test|it|describe)(?:\.\w+)*\s*[(`]")
IMPORT = re.compile(r"""(?<![\w.])(?:from\s*|require\s*\(\s*|import\s*\(\s*|import\s+)(['"])([^'"\n]+)\1""")
# the comment pattern stops at the first */: one that can run past it backtracks without end over a file of comments
DIRECTIVE = re.compile(r"""(?:\s|//[^\n]*\n|/\*[^*]*\*+(?:[^/*][^*]*\*+)*/)*(['"])use [a-z ]+\1[ \t]*;?[ \t]*(?:\r?\n)?""")


def is_js(path):
    return path.endswith(EXTENSIONS)


def is_source(path):
    """A JavaScript or TypeScript file that is neither a test, a test's helper, nor a type declaration."""
    parts = path.split("/")
    return not (NAMED_TEST.search(parts[-1]) or re.search(r"\.d(\.[^.]+)?\.[mc]?ts$", parts[-1])
                or TEST_DIRS & set(parts[:-1]))


def left_out(path):
    """Is PATH a test that may reach a real service, going by its names in any case? One named x.e2e.test.js or
    x.integration.test.js, or in a directory with the word e2e (e2e-tests/, web-e2e/), or in a test directory for
    integration: one named integration, db-integration or api-integration, or with a test word too
    (integration-tests/), or below a test directory. Another directory with integration in its name, such as
    crm-integration/, is a feature folder and its tests are run."""
    *directories, name = path.lower().split("/")
    if {"e2e", "integration"} & set(name.split(".")[1:-1]):
        return True
    among_tests = False
    for directory in directories:
        words = set(re.split(r"[^a-z0-9]+", directory)) - {""}
        holds_tests = bool(words & TEST_WORDS)
        if "e2e" in words or "integration" in words and (
                words == {"integration"} or words in DATA_TESTS or holds_tests or among_tests):
            return True
        among_tests = among_tests or holds_tests
    return False


def with_canary(text):
    """TEXT with a throw ahead of all it runs: after a shebang and the directives, which only count when first."""
    bom = text[:1] if text.startswith("\ufeff") else ""
    text = text[len(bom):]
    shebang = re.match(r"#![^\n]*(\n|$)", text)
    at = shebang.end() if shebang else 0
    while True:
        m = DIRECTIVE.match(text, at)
        if not m:
            break
        at = m.end()
    head = text[:at]
    if head and not head.endswith("\n"):
        head += "\n"
    return bom + head + CANARY + text[at:]


def _up(directory):
    """DIRECTORY and its parents, "" (the root of the tree) last."""
    while directory:
        yield directory
        directory = os.path.dirname(directory)
    yield ""


def runner_package(root, path):
    """(the nearest directory above PATH whose package.json depends on vitest or jest, which one), or None."""
    for d in _up(os.path.dirname(path)):
        try:
            with open(os.path.join(root, d, "package.json"), encoding="utf-8") as fh:
                data = json.load(fh)
            deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        for name in ("vitest", "jest"):
            if name in deps:
                return d, name
    return None


def installed(root, directory, relative):
    """The nearest RELATIVE at or above DIRECTORY, as a path from the root of the tree, or None."""
    for d in _up(directory):
        found = os.path.join(d, relative)
        if os.path.isfile(os.path.join(root, found)):
            return found
    return None


def has_checker(root, source):
    """Is there an esbuild or a typescript near SOURCE for `mutate --check` to judge its mutants with?"""
    return any(installed(root, os.path.dirname(source), rel)
               for rel in ("node_modules/.bin/esbuild", "node_modules/typescript/lib/typescript.js"))


def _read(root, path):
    try:
        with open(os.path.join(root, path), encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _is_test(root, path):
    parts = path.split("/")
    return bool(NAMED_TEST.search(parts[-1])) or ("__tests__" in parts[:-1] and bool(DECLARES.search(_read(root, path))))


def _apart(a, b):
    """How many directories lie between directories A and B."""
    way = os.path.relpath(a or ".", b or ".")
    return 0 if way == "." else len(way.split(os.sep))


def _imports(root, test, source, package):
    text = _read(root, test)
    stem = os.path.splitext(source)[0]
    for _, spec in IMPORT.findall(text):
        if spec.startswith("."):
            targets = [os.path.join(os.path.dirname(test), spec)]
        elif spec.startswith("@/"):
            targets = [os.path.join(package, spec[2:]), os.path.join(package, "src", spec[2:])]
        else:
            continue
        for target in map(os.path.normpath, targets):
            bare = os.path.splitext(target)[0] if is_js(target) else target
            if stem in (bare, os.path.join(bare, "index")):
                return True
    return False


def find_tests(root, source, package, runner, files, changed=()):
    """(SOURCE's test files in PACKAGE, in the order to run them; how many under e2e/ or integration/ were left out).
    First the tests in CHANGED, the names the change added or edited: one may load the whole app and import no SOURCE.
    Then the others that have SOURCE's name or import it. In each, those with its name or importing it come first,
    then by name before import, then the nearest."""
    stem = os.path.splitext(os.path.basename(source))[0]
    found, skipped = [], 0
    # vitest takes a path as a part of a path, in any case: one that is part of a left-out test's would run that too
    others = [f.lower() for f in files if is_js(f) and left_out(f)] if runner == "vitest" else []
    for f in files:
        parts = f.split("/")
        if not (is_js(f) and _is_test(root, f)):
            continue
        if not os.path.isfile(os.path.join(root, f)) or (runner_package(root, f) or ("?",))[0] != package:
            continue
        name = NAMED_TEST.sub("", parts[-1])
        name = os.path.splitext(name)[0] if name == parts[-1] else name
        named = name == stem and stem != "index"      # every directory can have an index
        related = named or _imports(root, f, source, package)
        if not (related or f in changed):
            continue
        wanted = os.path.relpath(f, package or ".").lower()
        if left_out(f) or any(wanted in other for other in others):
            skipped += 1
            continue
        found.append((f not in changed, not related, not named, _apart(os.path.dirname(f), os.path.dirname(source)), f))
    return [f for *_, f in sorted(found)], skipped


def command(package, runner, binary, tests):
    """The shell command, run from the root of the tree, that runs TESTS with PACKAGE's RUNNER."""
    start = package or "."
    # no new snapshot files: the run of the unchanged tree, before the mutants, is in your checkout
    args = ["run"] if runner == "vitest" else ["--ci", "--runInBand", "--runTestsByPath"]
    words = [os.path.relpath(binary, start), *args, *(os.path.relpath(t, start) for t in tests)]
    run = " ".join(shlex.quote(w) for w in words)
    if runner == "vitest":
        run = "CI=true " + run
    return "cd %s && %s" % (shlex.quote(package), run) if package else run
