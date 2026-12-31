#!/usr/bin/env python3
"""Cross-tool benchmark: wall time and per-mutant verdict agreement for bugbait, mutmut and StrykerJS.

    python3 benchmark/bench.py [--workdir DIR] [--out DIR] [--repos ID,ID] [--jobs 4] [--sample 60] [--seed 1]
    python3 benchmark/bench.py --dry-run benchmark/fixtures      # offline: no clone, no install, no generator run

The benchmark compares how mutants are run, not which are made (`mutation-generate` takes no part), so each repo is
paired with an established generator: mutmut for the Python repo, StrykerJS for the JavaScript one. The generator makes its mutants and tests them; every mutant is then written as a
{file, old, new} edit and run through bugbait, and a sample is re-run by an independent script (ground truth). The
method, the failure table and the caveats are in docs/benchmark.md. Standard library only.

Everything that can fail is a step; a failed step puts "failed" (never a number) in the cells that depended on it.
"""
import argparse
import ast
import bisect
import concurrent.futures
import datetime
import json
import math
import os
import platform
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MUTATE = os.path.join(ROOT, "bin", "mutate")
REQUIREMENTS = os.path.join(HERE, "requirements.txt")        # the Python packages, by version and hash
STRYKER_LOCK = os.path.join(HERE, "stryker")                  # package.json and package-lock.json for StrykerJS
MARKER = ".bugbait-bench"                                     # marks the workdir; <id> + this names a repo's directory
RESERVED = ("venv", "tools", "tmp", "home")                   # the workdir's own directories, never a repo id
# What a child process inherits. Everything else (tokens, cloud and agent variables, the real HOME) stays out.
KEEP_ENV = ("PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
            "LD_LIBRARY_PATH")   # a Python outside its build prefix (setup-python on our runners) needs it to start

CAUGHT, SURVIVED, TIMEOUT, NO_VERDICT = "caught", "survived", "timeout", "no_verdict"
NOT_EXPRESSIBLE, UNSTABLE, MISSING = "not_expressible", "unstable", "missing"
DECIDED = (CAUGHT, SURVIVED)
CELL_OF = {"generator": "generator", "bugbait": "bugbait", "truth": "ground_truth"}


class StepFailed(Exception):
    """A step of the run failed: `step` names the failure-table row, `detail` says what was seen."""

    def __init__(self, step, detail):
        super().__init__(f"{step}: {detail}")
        self.step, self.detail = step, detail


# ---------------------------------------------------------------- running things

class Result:
    def __init__(self, rc, out, secs, timed_out=False):
        self.rc, self.out, self.secs, self.timed_out = rc, out, secs, timed_out


def run(cmd, cwd=None, env=None, timeout=None):
    """Run argv, output merged, in its own process group so a timeout takes the children with it."""
    t0 = time.monotonic()
    try:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
    except OSError as e:
        return Result(127, f"{cmd[0]}: {e}", time.monotonic() - t0)
    timed_out = False
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        out = ""
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(p.pid, sig)
            except ProcessLookupError:
                pass
            try:
                out, _ = p.communicate(timeout=10)
                break
            except subprocess.TimeoutExpired:
                continue
    return Result(p.returncode, out or "", time.monotonic() - t0, timed_out)


def tail(text, n=300):
    text = text.strip()
    return text if len(text) <= n else "..." + text[-n:]


class Ctx:
    """What one run shares: directories, limits and the knobs the tests turn."""

    def __init__(self, workdir, out, jobs=4, sample=60, seed=1, mutant_timeout=60, gen_timeout=900,
                 bugbait_timeout=900, setup_timeout=900, dry_run=None, tool_versions=None, mutate=MUTATE):
        self.workdir, self.out, self.jobs, self.sample, self.seed = workdir, out, jobs, sample, seed
        self.mutant_timeout, self.gen_timeout, self.bugbait_timeout = mutant_timeout, gen_timeout, bugbait_timeout
        self.setup_timeout = setup_timeout
        self.dry_run = dry_run                  # a fixtures directory, or None
        self.tool_versions = tool_versions or {}
        self.mutate = mutate
        self.home = os.path.expanduser("~")
        self.child_home = os.path.join(workdir, "home")       # run_repo and environment() each point this somewhere new

    def env(self):
        env = {k: v for k, v in os.environ.items() if k in KEEP_ENV}
        env["HOME"] = self.child_home                         # an empty HOME: no user config or credential files
        os.makedirs(env["HOME"], exist_ok=True)
        venv = os.path.join(self.workdir, "venv", "bin")
        env["PATH"] = os.pathsep.join(([venv] if os.path.isdir(venv) else []) + [env.get("PATH", "")])
        env["PYTHONDONTWRITEBYTECODE"] = "1"    # a stale .pyc must not hide a mutant that keeps a file's size and mtime
        env["MUTATE_FREE_CORES"] = str(self.jobs)
        tmp = os.path.join(self.workdir, "tmp")
        os.makedirs(tmp, exist_ok=True)
        env["TMPDIR"] = tmp
        return env

    def scrub(self, text):
        for path, name in ((self.workdir, "<work>"), (self.home, "~")):
            if path and path != "/":
                text = text.replace(path, name)
        return text


# ---------------------------------------------------------------- editing source text

def line_starts(src):
    offs, pos = [0], 0
    for part in src.split("\n")[:-1]:
        pos += len(part) + 1
        offs.append(pos)
    return offs


def starts_on_line(src, old, line):
    """How many times `old` starts on 1-based `line` of src: the count `mutate` needs to be exactly one."""
    offs = line_starts(src)
    if not old or line < 1 or line > len(offs):
        return 0
    lo = offs[line - 1]
    hi = offs[line] - 1 if line < len(offs) else len(src)
    n, i = 0, src.find(old, lo)
    while 0 <= i <= hi:
        n += 1
        i = src.find(old, i + 1)
    return n


def apply_edit(src, line, old, new):
    """src with the one occurrence of `old` that starts on `line` replaced; None unless there is exactly one."""
    if starts_on_line(src, old, line) != 1:
        return None
    i = src.find(old, line_starts(src)[line - 1])
    return src[:i] + new + src[i + len(old):]


def make_edit(src, start, end, new):
    """The change src[start:end] -> new as bugbait takes it: (line, old, new), with the text around it added to both
    sides until `old` starts exactly once on its line. None if even whole lines are not unique."""
    offs = line_starts(src)
    line = bisect.bisect_right(offs, start)
    last = bisect.bisect_right(offs, max(start, end - 1))
    ls = offs[line - 1]
    le = offs[last] - 1 if last < len(offs) else len(src)
    if end > le + 1:
        return None
    for a, b in ((0, 0), (1, 0), (0, 1), (1, 1), (4, 4), (12, 12), (start - ls, max(0, le - end))):
        a, b = min(a, start - ls), min(b, max(0, le - end))
        old = src[start - a:end + b]
        if starts_on_line(src, old, line) == 1:
            return line, old, src[start - a:start] + new + src[end:end + b]
    return None


def indent(s):
    return len(s) - len(s.lstrip(" "))


def reindent(text, pad):
    if not text.strip():
        return text
    return " " * pad + text if pad >= 0 else text[min(-pad, indent(text)):]


# ---------------------------------------------------------------- mutmut

def mutmut_verdict(raw):
    if raw in ("killed", "caught by type check"):
        return CAUGHT
    if raw in ("survived", "no tests"):
        return SURVIVED            # "no tests": no test reaches the function, so nothing catches it
    if raw == "timeout":
        return TIMEOUT
    return NO_VERDICT


def parse_mutmut_results(text):
    """`mutmut results --all true` lines as (name, status); anything else in the output (warnings) is ignored."""
    out = []
    for ln in text.splitlines():
        m = re.match(r"^\s+(\S+__mutmut_\d+): (.+?)\s*$", ln)
        if m:
            out.append((m.group(1), m.group(2)))
    return out


def mutmut_function(name):
    """(class, function) a mutmut name points at: x_slugify__mutmut_3, or xǁClassǁmethod__mutmut_3."""
    last = re.sub(r"__mutmut_\d+$", "", name.rsplit(".", 1)[-1])
    if last.startswith("xǁ"):
        parts = last.split("ǁ")
        return (parts[1], parts[2]) if len(parts) >= 3 else (None, None)
    if last.startswith("x_"):
        return None, last[2:]
    return None, None


def function_range(source, cls, func):
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    scopes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == cls] if cls else [tree]
    for scope in scopes:
        for n in ast.walk(scope):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func:
                return n.lineno, n.end_lineno
    return None


def parse_diff(diff):
    """(file, hunks) of a unified diff; a hunk is a list of (' ' | '-' | '+', text)."""
    file, hunks, cur = None, [], None
    for ln in diff.splitlines():
        if ln.startswith("@@"):
            cur = []
            hunks.append(cur)
        elif cur is None:
            if ln.startswith("--- "):
                file = ln[4:].strip()
        elif ln[:1] in (" ", "-", "+"):
            cur.append((ln[0], ln[1:]))
        elif ln == "":
            cur.append((" ", ""))
    return file, hunks


def locate_mutmut(diff, source, name):
    """A mutmut diff (taken per function, so its line numbers are the function's own) as bugbait's edit against
    `source`. Returns (edit, None) with edit = (line, old, new), or (None, reason) when it cannot be pinned down."""
    file, hunks = parse_diff(diff)
    if len(hunks) != 1:
        return None, f"diff has {len(hunks)} hunks"
    hunk = hunks[0]
    removed = [t for k, t in hunk if k == "-"]
    added = [t for k, t in hunk if k == "+"]
    if not removed:
        return None, "pure insertion: nothing to replace"
    if not re.fullmatch(r" *-+\+* *", "".join(k for k, _ in hunk)):
        return None, "diff changes two separate places"     # one old/new pair cannot say it without rewriting the gap
    before = [(k, t) for k, t in hunk if k != "+"]
    orig = [t for _, t in before]
    first = next(i for i, (k, _) in enumerate(before) if k == "-")
    lines = source.split("\n")
    hits = []
    for i in range(len(lines) - len(orig) + 1):
        pad = indent(lines[i]) - indent(orig[0])
        if all(lines[i + j].strip() == t.strip() and (not t.strip() or indent(lines[i + j]) - indent(t) == pad)
               for j, t in enumerate(orig)):
            hits.append((i, pad))
    if len(hits) > 1:
        rng = function_range(source, *mutmut_function(name))
        if rng:
            hits = [h for h in hits if rng[0] <= h[0] + first + 1 <= rng[1]]
    if len(hits) != 1:
        return None, "location is ambiguous" if hits else "diff does not match the file"
    i, pad = hits[0]
    line = i + first + 1
    old = "\n".join(lines[line - 1:line - 1 + len(removed)])
    new = "\n".join(reindent(t, pad) for t in added)
    start = line_starts(source)[line - 1]
    edit = make_edit(source, start, start + len(old), new)
    return (edit, None) if edit else (None, "no unique place on its line")


def mutants_from_mutmut(dump, read_source):
    """Dump entries [{name, status, diff}] as mutant records (see `record`)."""
    out = []
    for e in dump:
        file, _ = parse_diff(e.get("diff", ""))
        edit, why = None, "diff names no file"
        if file and not os.path.isabs(file):
            try:
                edit, why = locate_mutmut(e["diff"], read_source(file), e["name"])
            except OSError as ex:
                edit, why = None, f"cannot read {file}: {ex.strerror}"
        out.append(record("mutmut:" + e["name"], file, edit, why, mutmut_verdict(e["status"]), e["status"]))
    return out


# ---------------------------------------------------------------- StrykerJS

def stryker_verdict(raw):
    if raw == "Killed":
        return CAUGHT
    if raw in ("Survived", "NoCoverage"):
        return SURVIVED
    if raw == "Timeout":
        return TIMEOUT
    return NO_VERDICT              # CompileError, RuntimeError, Ignored, Pending


def from_utf16(src, start, column):
    """The index into src that lies `column` UTF-16 code units (JavaScript's string unit) after `start`."""
    i = start
    while column > 0 and i < len(src):
        column -= 2 if ord(src[i]) > 0xFFFF else 1
        i += 1
    if column < 0:
        raise ValueError("column splits a surrogate pair")
    return i + column


def mutants_from_stryker(report, read_source):
    """A StrykerJS mutation report (schema 1) as mutant records. Its locations are 1-based line and column, the column
    counted in UTF-16 code units."""
    out = []
    for rel, f in sorted(report.get("files", {}).items()):
        src = f.get("source")
        try:
            disk = read_source(rel)
        except OSError:
            disk = None
        offs = line_starts(src or "")
        for m in f.get("mutants", []):
            ident = f"stryker:{rel}#{m['id']}"
            raw = m.get("status", "")
            verdict = stryker_verdict(raw)
            if src is None or disk != src:
                out.append(record(ident, rel, None, "report source differs from the checked-out file", verdict, raw))
                continue
            loc = m.get("location", {})
            try:
                s = from_utf16(src, offs[loc["start"]["line"] - 1], loc["start"]["column"] - 1)
                e = from_utf16(src, offs[loc["end"]["line"] - 1], loc["end"]["column"] - 1)
            except (IndexError, KeyError):
                out.append(record(ident, rel, None, "location outside the file", verdict, raw))
                continue
            except ValueError:
                out.append(record(ident, rel, None, "location or replacement unusable", verdict, raw))
                continue
            new = m.get("replacement", "")
            if not 0 <= s <= e <= len(src) or src[s:e] == new:
                out.append(record(ident, rel, None, "location or replacement unusable", verdict, raw))
                continue
            edit = make_edit(src, s, e, new)
            if edit is None or apply_edit(src, *edit) != src[:s] + new + src[e:]:
                out.append(record(ident, rel, None, "no unique place on its line", verdict, raw))
                continue
            out.append(record(ident, rel, edit, None, verdict, raw))
    return out


def record(native, file, edit, why, gen_verdict, gen_raw):
    r = {"native": native, "file": file, "line": None, "old": None, "new": None, "generator": gen_verdict,
         "generator_raw": gen_raw, "not_expressible": None if edit else (why or "no edit")}
    if edit:
        r["line"], r["old"], r["new"] = edit
    return r


def number(mutants):
    for i, m in enumerate(mutants, 1):
        m["id"] = f"m{i:04d}"
    return mutants


# ---------------------------------------------------------------- bugbait's side

def bugbait_verdict(word, rest):
    if word == "CAUGHT":
        return TIMEOUT if "(exit 124)" in rest else CAUGHT
    if word in ("SURVIVED", "NO-COVERAGE"):
        return SURVIVED
    if word == "UNRESOLVED":
        return TIMEOUT
    return NO_VERDICT              # FLAKY, NOT-RUN


def parse_bugbait_output(text):
    """{id: (verdict, word)} from `mutate --batch` verdict lines like `3/9 CAUGHT [m0003] file: 'a' -> 'b' (exit 1)`."""
    return {ident: (bugbait_verdict(word, rest), word) for word, ident, rest in verdict_lines(text)}


def verdict_lines(text):
    """Every verdict line as (word, id, rest), repeats included."""
    found = (re.match(r"^\d+/\d+ (CAUGHT|SURVIVED|NO-COVERAGE|FLAKY|NOT-RUN|UNRESOLVED) \[(m\d+)[^\]]*\]\s*(.*)$", ln)
             for ln in text.splitlines())
    return [m.groups() for m in found if m]


# ---------------------------------------------------------------- agreement

def wilson(k, n, z=1.96):
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    a = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return [max(0.0, (c - a) / d), min(1.0, (c + a) / d)]


def agreement(pairs):
    """Agreement of two verdict sources over `pairs` = [(a, b), ...]; a verdict is a string, or None for no answer.

    Only pairs where both sides say caught or survived are scored. Every other pair is counted under `excluded`,
    named for the first side (a, then b) that gave no scored answer, so nothing is dropped silently: timeout,
    no_verdict, not_expressible, unstable (the independent runs disagreed with each other) or missing."""
    excluded, scored = {}, []
    for a, b in pairs:
        if a in DECIDED and b in DECIDED:
            scored.append((a, b))
        else:
            cls = next((v for v in (a, b) if v not in DECIDED), None) or MISSING
            excluded[cls] = excluded.get(cls, 0) + 1
    n = len(scored)
    k = sum(1 for a, b in scored if a == b)
    kappa = None
    if n:
        pe = sum((sum(1 for a, _ in scored if a == c) / n) * (sum(1 for _, b in scored if b == c) / n)
                 for c in DECIDED)
        kappa = None if pe >= 1 else (k / n - pe) / (1 - pe)
    return {"pairs": len(pairs), "scored": n, "agree": k, "agreement": (k / n) if n else None,
            "ci95": wilson(k, n), "kappa": kappa,
            "a_caught_b_survived": sum(1 for a, b in scored if a == CAUGHT and b == SURVIVED),
            "a_survived_b_caught": sum(1 for a, b in scored if a == SURVIVED and b == CAUGHT),
            "excluded": dict(sorted(excluded.items()))}


# ---------------------------------------------------------------- ground truth

def truth_run(base, mutant, cmd, env, timeout, tmp_root):
    """One independent run: copy the tree, apply the edit by plain text replacement, run the suite, classify the exit."""
    d = tempfile.mkdtemp(prefix="truth-", dir=tmp_root)
    try:
        work = os.path.join(d, "t")
        shutil.copytree(base, work, symlinks=True, ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "node_modules", ".pytest_cache", "mutants", ".stryker-tmp", "reports"))
        nm = os.path.join(base, "node_modules")
        if os.path.isdir(nm):
            os.symlink(nm, os.path.join(work, "node_modules"))
        if mutant is not None:
            target = os.path.join(work, mutant["file"])
            with open(target, encoding="utf-8", newline="") as fh:
                text = fh.read()
            changed = apply_edit(text, mutant["line"], mutant["old"], mutant["new"])
            if changed is None:
                return NO_VERDICT, "edit does not apply"
            with open(target, "w", encoding="utf-8", newline="") as fh:
                fh.write(changed)
        r = run(cmd, cwd=work, env=env, timeout=timeout)
        if r.timed_out:
            return TIMEOUT, "timeout"
        if r.rc in (126, 127):
            return NO_VERDICT, "suite could not start"
        return (SURVIVED if r.rc == 0 else CAUGHT), f"exit {r.rc}"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def ground_truth(base, mutants, cmd, env, timeout, jobs, tmp_root):
    """{id: verdict}, each mutant run twice in fresh copies; two different answers make it `unstable`.

    The suite is run unmutated twice before and once after: a red baseline refuses the whole step."""
    for _ in range(2):
        v, why = truth_run(base, None, cmd, env, timeout, tmp_root)
        if v != SURVIVED:
            raise StepFailed("ground-truth-failed", f"baseline is not green in the copy ({why})")

    def one(m):
        a = truth_run(base, m, cmd, env, timeout, tmp_root)[0]
        b = truth_run(base, m, cmd, env, timeout, tmp_root)[0]
        return m["id"], a if a == b else UNSTABLE

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        out = dict(ex.map(one, mutants))
    v, why = truth_run(base, None, cmd, env, timeout, tmp_root)
    if v != SURVIVED:
        raise StepFailed("ground-truth-failed", f"baseline went red after the runs ({why})")
    if out and not any(v in DECIDED for v in out.values()):
        raise StepFailed("ground-truth-failed", "no sampled mutant gave a stable caught or survived verdict")
    return out


# ---------------------------------------------------------------- one repo

def cell(status, detail="", **data):
    return {"status": status, "detail": detail, **data}


def count(values):
    out = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return dict(sorted(out.items()))


def classify_clone_failure(text):
    if re.search(r"Could not resolve host|unable to access|Network is unreachable|Connection (timed out|refused)|"
                 r"Temporary failure in name resolution", text, re.I):
        return "no-network"
    return "clone-failed"


def step_tools(pin):
    missing = [t for t in pin.get("requires", []) if shutil.which(t) is None]
    if missing:
        raise StepFailed("tool-missing", "not on PATH: " + ", ".join(missing))


def step_clone(pin, ctx, base):
    if ctx.dry_run:
        src = os.path.join(ctx.dry_run, pin["id"], "repo")
        if not os.path.isdir(src):
            raise StepFailed("clone-failed", f"no fixture repo for {pin['id']}")
        shutil.copytree(src, base)
        ident = ["git", "-c", "user.name=bench", "-c", "user.email=bench@example.invalid"]
        for cmd in (["git", "init", "-q"], ["git", "add", "-A", "."], ident + ["commit", "-qm", "fixture"]):
            r = run(cmd, cwd=base, env=ctx.env(), timeout=60)
            if r.rc:
                raise StepFailed("clone-failed", tail(r.out))
        return run(["git", "rev-parse", "HEAD"], cwd=base, env=ctx.env()).out.strip()
    r = run(["git", "clone", "--quiet", pin["url"], base], env=ctx.env(), timeout=ctx.setup_timeout)
    if r.timed_out:
        raise StepFailed("no-network", "git clone timed out")
    if r.rc:
        raise StepFailed(classify_clone_failure(r.out), tail(ctx.scrub(r.out)))
    r = run(["git", "checkout", "--quiet", "--detach", pin["sha"]], cwd=base, env=ctx.env(), timeout=120)
    head = run(["git", "rev-parse", "HEAD"], cwd=base, env=ctx.env()).out.strip()
    if r.rc or head != pin["sha"]:
        raise StepFailed("sha-mismatch", f"pinned commit {pin['sha'][:12]} not checked out: {tail(r.out, 120)}")
    return head


def sh(ctx, cmd, cwd, what):
    r = run(cmd, cwd=cwd, env=ctx.env(), timeout=ctx.setup_timeout)
    if r.rc or r.timed_out:
        raise StepFailed("deps-failed", f"{what}: " + ("timed out" if r.timed_out else tail(ctx.scrub(r.out))))
    return r


def pkg_version(ctx, pip, name, cwd):
    r = sh(ctx, [pip, "show", name], cwd, f"pip show {name}")
    got = re.search(r"^Version: (\S+)", r.out, re.M)
    return got.group(1) if got else "unknown"


def step_install(pin, ctx, base, versions):
    """The suite's dependencies and the generator, at pinned versions. Skipped in a dry run."""
    if ctx.dry_run:
        return
    if "install" in pin:                         # a repo that brings its own commands (the tests use this)
        for cmd in pin["install"]:
            sh(ctx, cmd, base, " ".join(cmd[:2]))
        return
    pins = ctx.tool_versions
    if pin["language"] == "python":
        venv = os.path.join(ctx.workdir, "venv")
        pip = os.path.join(venv, "bin", "pip")
        if not os.path.isdir(venv):
            sh(ctx, [sys.executable, "-m", "venv", venv], ctx.workdir, "venv")
        wanted = [f"mutmut=={pins['mutmut']}"] + pin.get("pip", [])
        sh(ctx, [pip, "install", "--quiet", "--disable-pip-version-check", "--only-binary=:all:", "--require-hashes",
                 "-r", REQUIREMENTS], base, "pip install")
        for spec in wanted:
            name, _, want = spec.partition("==")
            versions[name] = pkg_version(ctx, pip, name, base)
            if want and versions[name] != want:
                raise StepFailed("deps-failed", f"{name} {versions[name]} installed, {want} pinned")
    else:
        sh(ctx, ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], base, "npm ci")
        tools = os.path.join(ctx.workdir, "tools")
        os.makedirs(tools, exist_ok=True)
        for name in ("package.json", "package-lock.json"):
            shutil.copy(os.path.join(STRYKER_LOCK, name), tools)
        sh(ctx, ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], tools, "npm ci (stryker)")
        r = sh(ctx, [os.path.join(tools, "node_modules", ".bin", "stryker"), "--version"], base, "stryker --version")
        versions["stryker"] = r.out.strip().splitlines()[-1] if r.out.strip() else "unknown"
        if versions["stryker"] != pins["stryker"]:
            raise StepFailed("deps-failed", f"stryker {versions['stryker']} installed, {pins['stryker']} pinned")
        for name in pin.get("js_versions", []):
            try:
                with open(os.path.join(base, "node_modules", name, "package.json"), encoding="utf-8") as fh:
                    versions[name] = json.load(fh)["version"]
            except (OSError, ValueError, KeyError):
                versions[name] = "unknown"


def step_baseline(pin, ctx, base):
    for i in (1, 2):
        r = run(pin["test_cmd"], cwd=base, env=ctx.env(), timeout=ctx.setup_timeout)
        if r.timed_out or r.rc:
            raise StepFailed("baseline-red", f"run {i}: " + ("timed out" if r.timed_out else
                                                           f"exit {r.rc}: {tail(ctx.scrub(r.out), 200)}"))


def write_mutmut_config(pin, gen):
    cfg = pin.get("mutmut", {})
    body = ["", "[tool.mutmut]",
            "source_paths = " + json.dumps(pin["mutate"]),
            "pytest_add_cli_args = " + json.dumps([a for a in pin["test_cmd"] if a.startswith("--")]),
            "pytest_add_cli_args_test_selection = " + json.dumps(cfg.get("test_selection", ["tests/"])),
            "also_copy = " + json.dumps(cfg.get("also_copy", []))]
    with open(os.path.join(gen, "pyproject.toml"), "a", encoding="utf-8") as fh:
        fh.write("\n".join(body) + "\n")


def write_stryker_config(pin, ctx, gen):
    cfg = {"testRunner": "command", "commandRunner": {"command": shlex.join(pin["test_cmd"])},
           "mutate": pin["mutate"], "reporters": ["json"], "jsonReporter": {"fileName": "reports/mutation.json"},
           "concurrency": ctx.jobs, "coverageAnalysis": "off", "timeoutMS": int(ctx.mutant_timeout * 1000),
           "disableTypeChecks": True}
    with open(os.path.join(gen, "stryker.conf.json"), "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=1)


def mutmut_meta_names(gen):
    """Every mutant mutmut generated, from the metadata files it keeps beside the mutated sources."""
    names = set()
    for root, _, files in os.walk(os.path.join(gen, "mutants")):
        for f in files:
            if f.endswith(".meta"):
                with open(os.path.join(root, f), encoding="utf-8") as fh:
                    names.update(json.load(fh)["exit_code_by_key"])
    return names


def collect_mutmut(gen, ctx, env):
    mm = os.path.join(ctx.workdir, "venv", "bin", "mutmut")
    r = run([mm, "results", "--all", "true"], cwd=gen, env=env, timeout=300)
    pairs = parse_mutmut_results(r.out)
    if r.rc or not pairs:
        raise StepFailed("generator-crash", f"mutmut results: exit {r.rc}, {len(pairs)} mutants listed")
    try:
        made = mutmut_meta_names(gen)
    except (OSError, ValueError, KeyError) as e:
        raise StepFailed("generator-crash", f"mutmut metadata unreadable: {e}")
    if made != {name for name, _ in pairs}:
        raise StepFailed("generator-crash", f"mutmut results lists {len(pairs)} mutants, {len(made)} were generated")

    def show(p):
        s = run([mm, "show", p[0]], cwd=gen, env=env, timeout=120)
        i = s.out.find("--- ")
        if s.rc or s.timed_out or i < 0:
            why = "timed out" if s.timed_out else f"exit {s.rc}: {tail(ctx.scrub(s.out), 160)}"
            raise StepFailed("generator-crash", f"mutmut show {p[0]} gave no diff ({why})")
        return {"name": p[0], "status": p[1], "diff": s.out[i:]}

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(2, ctx.jobs * 2)) as ex:
        return list(ex.map(show, pairs))


def step_generate(pin, ctx, base, work):
    """Run the generator on its own copy of the tree; returns (wall seconds or None, its raw output)."""
    kind = pin["generator"]
    if ctx.dry_run:
        name = "mutmut-dump.json" if kind == "mutmut" else "mutation.json"
        try:
            with open(os.path.join(ctx.dry_run, pin["id"], name), encoding="utf-8") as fh:
                return None, json.load(fh)
        except (OSError, ValueError) as e:
            raise StepFailed("generator-crash", f"canned output {name} unreadable: {e}")
    gen = os.path.join(work, "gen")
    shutil.copytree(base, gen, symlinks=True)
    env = ctx.env()
    if kind == "mutmut":
        write_mutmut_config(pin, gen)
        cmd = [os.path.join(ctx.workdir, "venv", "bin", "mutmut"), "run", "--max-children", str(ctx.jobs)]
    else:
        write_stryker_config(pin, ctx, gen)
        cmd = [os.path.join(ctx.workdir, "tools", "node_modules", ".bin", "stryker"), "run", "stryker.conf.json"]
    cmd = pin.get("generator_cmd", cmd)           # the tests swap the real tool for a stand-in
    r = run(cmd, cwd=gen, env=env, timeout=ctx.gen_timeout)
    if r.timed_out:
        raise StepFailed("generator-timeout", f"{kind} still running after {ctx.gen_timeout:g} s")
    if r.rc:
        raise StepFailed("generator-crash", f"{kind} exit {r.rc}: {tail(ctx.scrub(r.out), 200)}")
    if kind == "mutmut":
        return r.secs, collect_mutmut(gen, ctx, env)
    try:
        with open(os.path.join(gen, "reports", "mutation.json"), encoding="utf-8") as fh:
            return r.secs, json.load(fh)
    except (OSError, ValueError) as e:
        raise StepFailed("generator-crash", f"no readable mutation report: {e}")


def step_bugbait(pin, ctx, base, work, mutants):
    batch = [{"file": m["file"], "old": m["old"], "new": m["new"], "line": m["line"], "id": m["id"]}
             for m in mutants if m["not_expressible"] is None]
    if not batch:
        raise StepFailed("empty-mutant-set", "no mutant could be written as an edit")
    path = os.path.join(work, "bugbait-batch.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(batch, fh)
    cmd = [sys.executable, ctx.mutate, "--isolate", "--shards", str(ctx.jobs), "--timeout", f"{ctx.mutant_timeout:g}",
           "--batch", path, "--"] + pin["test_cmd"]
    r = run(cmd, cwd=base, env=ctx.env(), timeout=ctx.bugbait_timeout)
    if r.timed_out:
        raise StepFailed("bugbait-timeout", f"still running after {ctx.bugbait_timeout:g} s")
    verdicts, lines = parse_bugbait_output(r.out), len(verdict_lines(r.out))
    if r.rc not in (0, 1, 2) or lines != len(batch) or set(verdicts) != {m["id"] for m in batch}:
        raise StepFailed("bugbait-crash", f"exit {r.rc}, {lines} verdicts for {len(batch)} mutants: "
                                          f"{tail(ctx.scrub(r.out), 200)}")
    return r.secs, verdicts


def sample_ids(mutants, n, seed):
    ids = sorted(m["id"] for m in mutants if m["not_expressible"] is None)
    return sorted(random.Random(seed).sample(ids, min(n, len(ids))))


def fresh_repo_dir(ctx, ident):
    """A new directory for one repo, after removing the one an earlier run made for it.

    The marker lies beside it, <id>.bugbait-bench, and names it, so it outlasts a removal that stops part way. The name
    is random: a directory somebody else makes is never the named one, even if it reuses the old one's inode."""
    marker = os.path.join(ctx.workdir, ident + MARKER)

    def refuse(path, why):
        raise StepFailed("workdir-refused", ctx.scrub(f"{path} {why}; nothing is deleted"))

    try:
        os.makedirs(ctx.workdir, exist_ok=True)
        if os.path.lexists(marker):
            name = ""
            if not os.path.islink(marker) and os.path.isfile(marker):
                with open(marker, encoding="utf-8", errors="replace") as fh:
                    name = fh.read()
            if not re.fullmatch(re.escape(ident) + r"\.work-[a-z0-9_]{8}", name):
                refuse(marker, "is not a marker this script wrote")
            old = os.path.join(ctx.workdir, name)
            if os.path.lexists(old):
                if os.path.islink(old) or not os.path.isdir(old):
                    refuse(old, "is not the directory this script made")
                shutil.rmtree(old)
        work = tempfile.mkdtemp(prefix=f"{ident}.work-", dir=ctx.workdir)
        fd, new = tempfile.mkstemp(dir=ctx.workdir)        # replaced in one step: a marker is never half written
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(os.path.basename(work))
        os.replace(new, marker)
    except OSError as e:               # a suite can leave a read-only directory behind
        raise StepFailed("cleanup-failed", ctx.scrub(f"cannot make a new directory for {ident}: {e}"))
    return work


def run_repo(pin, ctx):
    """Every step for one repo. Returns its result dict; a failed step is recorded, never raised."""
    res = {"id": pin["id"], "language": pin["language"], "generator_tool": pin["generator"], "url": pin.get("url"),
           "sha": pin.get("sha"), "steps": [], "generator": None, "bugbait": None, "ground_truth": None,
           "agreement": {}, "mutants": [], "versions": {}, "expressible": None, "not_expressible": {}}

    def log(step, status, detail="", secs=None):
        res["steps"].append({"step": step, "status": status, "detail": detail,
                             "seconds": None if secs is None else round(secs, 2)})

    def fail_all(e):
        why = f"{e.step}: {e.detail}"
        for c in ("generator", "bugbait", "ground_truth"):
            res[c] = cell("failed", why)
        res["agreement"] = {k: cell("failed", why) for k in ("generator_vs_truth", "bugbait_vs_truth",
                                                           "bugbait_vs_generator")}
        return res

    now = time.monotonic
    try:
        work = fresh_repo_dir(ctx, pin["id"])
        base = os.path.join(work, "base")
        ctx.child_home = os.path.join(work, "home")           # new for this repo and this run
        step_tools(pin)
        log("tools", "ok")
        t0 = now()
        res["sha"] = step_clone(pin, ctx, base)
        log("clone", "ok", res["sha"][:12], now() - t0)
        t0 = now()
        step_install(pin, ctx, base, res["versions"])
        log("install", "skipped" if ctx.dry_run else "ok", "", now() - t0)
        t0 = now()
        step_baseline(pin, ctx, base)
        log("baseline", "ok", "", now() - t0)
    except StepFailed as e:
        log(e.step, "failed", e.detail)
        return fail_all(e)

    def read(rel):
        with open(os.path.join(base, rel), encoding="utf-8", newline="") as fh:
            return fh.read()

    t0 = now()
    try:
        wall, artifact = step_generate(pin, ctx, base, work)
        mutants = number(mutants_from_mutmut(artifact, read) if pin["generator"] == "mutmut"
                         else mutants_from_stryker(artifact, read))
        if not mutants:
            raise StepFailed("empty-mutant-set", "the generator listed no mutants")
    except StepFailed as e:
        log(e.step, "failed", e.detail)
        return fail_all(e)
    log("generator", "ok", f"{len(mutants)} mutants", wall)
    res["generator"] = cell("ok", "dry run: no timing" if ctx.dry_run else "", wall_s=None if wall is None else round(wall, 2),
                            mutants=len(mutants), verdicts=count(m["generator"] for m in mutants))
    res["mutants"] = mutants
    res["expressible"] = sum(1 for m in mutants if m["not_expressible"] is None)
    res["not_expressible"] = count(m["not_expressible"] for m in mutants if m["not_expressible"])
    by_id = {m["id"]: m for m in mutants}

    for m in mutants:
        m["bugbait"] = NOT_EXPRESSIBLE if m["not_expressible"] else None
        m["bugbait_raw"] = None
        m["truth"] = None
    try:
        wall, verdicts = step_bugbait(pin, ctx, base, work, mutants)
        for m in mutants:
            if m["not_expressible"] is None:
                m["bugbait"], m["bugbait_raw"] = verdicts[m["id"]]
        log("bugbait", "ok", f"{len(verdicts)} verdicts", wall)
        res["bugbait"] = cell("ok", "dry run: no timing" if ctx.dry_run else "", wall_s=None if ctx.dry_run else round(wall, 2),
                              mutants=res["expressible"], verdicts=count(m["bugbait"] for m in mutants
                                                                         if m["not_expressible"] is None))
    except StepFailed as e:
        log(e.step, "failed", e.detail)
        res["bugbait"] = cell("failed", f"{e.step}: {e.detail}")

    t0 = now()
    try:
        ids = sample_ids(mutants, ctx.sample, ctx.seed)
        truth = ground_truth(base, [by_id[i] for i in ids], pin["test_cmd"], ctx.env(), ctx.mutant_timeout, ctx.jobs,
                             os.path.join(ctx.workdir, "tmp"))
        for i, v in truth.items():
            by_id[i]["truth"] = v
        log("ground-truth", "ok", f"{len(ids)} sampled", now() - t0)
        res["ground_truth"] = cell("ok", "", sampled=len(ids), seed=ctx.seed, wall_s=round(now() - t0, 2),
                                   verdicts=count(truth.values()))
    except StepFailed as e:
        log(e.step, "failed", e.detail)
        res["ground_truth"] = cell("failed", f"{e.step}: {e.detail}")

    def pair(name, left, right, universe):
        for side in (left, right):
            c = res[CELL_OF[side]]
            if c["status"] != "ok":
                res["agreement"][name] = cell("failed", f"{CELL_OF[side]} failed: {c['detail']}")
                return
        res["agreement"][name] = cell("ok", "", **agreement([(m[left], m[right]) for m in universe]))

    sampled = [m for m in mutants if m["truth"] is not None]
    pair("generator_vs_truth", "generator", "truth", sampled)
    pair("bugbait_vs_truth", "bugbait", "truth", sampled)
    pair("bugbait_vs_generator", "bugbait", "generator", mutants)
    return res


# ---------------------------------------------------------------- output

def fmt_s(x):
    return "n/a" if x is None else f"{x:.1f} s"


def fmt_pct(x):
    return "n/a" if x is None else f"{100 * x:.1f}%"


def render_markdown(results):
    L = []
    run_ = results["run"]
    L.append(f"# bugbait benchmark results ({run_['date']})\n")
    if run_["dry_run"]:
        L.append("**Dry run on canned fixtures: no timing was taken and no real tool ran. These are not results.**\n")
    L.append("## Environment\n")
    L.append("| | |\n|---|---|")
    for k, v in run_["environment"].items():
        L.append(f"| {k} | {v} |")
    L.append(f"| total run time | {run_['total_seconds']} s |")
    L.append("")
    L.append("## Wall time and verdicts, each tool on its own mutants\n")
    L.append("| repo | tool | wall time | mutants | caught | survived | timeout | no verdict |")
    L.append("|---|---|---|---|---|---|---|---|")
    for r in results["repos"]:
        for name, key in ((r["generator_tool"], "generator"), ("bugbait (the same mutants)", "bugbait")):
            c = r.get(key)
            if c and c["status"] == "ok":
                v = c["verdicts"]
                row = [fmt_s(c["wall_s"]), str(c["mutants"]), str(v.get(CAUGHT, 0)), str(v.get(SURVIVED, 0)),
                       str(v.get(TIMEOUT, 0)), str(v.get(NO_VERDICT, 0) + v.get(MISSING, 0))]
            else:
                row = [f"FAILED ({c['detail']})" if c else "not run", "-", "-", "-", "-", "-"]
            L.append(f"| {r['id']} | {name} | " + " | ".join(row) + " |")
    L.append("")
    L.append("## Agreement with re-verified ground truth\n")
    L.append("Scored means both sides say caught or survived. Agreement is agree over scored, with a 95% Wilson "
             "interval; kappa corrects for chance. The two columns after it are the two ways to disagree "
             "(first, then second named in the pair). Excluded pairs are listed by class, never dropped.\n")
    L.append("| repo | pair | scored | agreement | 95% interval | kappa | first caught, second survived | "
             "first survived, second caught | excluded |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    names = {"generator_vs_truth": "{g} vs truth", "bugbait_vs_truth": "bugbait vs truth",
             "bugbait_vs_generator": "bugbait vs {g}"}
    for r in results["repos"]:
        for key, label in names.items():
            a = r["agreement"].get(key)
            lab = label.format(g=r["generator_tool"])
            if not a or a["status"] != "ok":
                L.append(f"| {r['id']} | {lab} | FAILED ({(a or {}).get('detail', 'not run')}) | - | - | - | - | - | - |")
                continue
            ci = "n/a" if not a["ci95"] else f"{100 * a['ci95'][0]:.0f}% to {100 * a['ci95'][1]:.0f}%"
            kap = "n/a" if a["kappa"] is None else f"{a['kappa']:.2f}"
            exc = ", ".join(f"{k} {v}" for k, v in a["excluded"].items()) or "none"
            L.append(f"| {r['id']} | {lab} | {a['scored']} of {a['pairs']} | {fmt_pct(a['agreement'])} "
                     f"({a['agree']}/{a['scored']}) | {ci} | {kap} | {a['a_caught_b_survived']} | "
                     f"{a['a_survived_b_caught']} | {exc} |")
    L.append("")
    L.append("## Mutants bugbait could not take\n")
    L.append("| repo | expressible | not expressible | reasons |\n|---|---|---|---|")
    for r in results["repos"]:
        if r["expressible"] is None:
            L.append(f"| {r['id']} | FAILED | FAILED | {r['generator']['detail'] if r['generator'] else ''} |")
            continue
        ne = r["not_expressible"]
        L.append(f"| {r['id']} | {r['expressible']} | {sum(ne.values())} | "
                 + ("; ".join(f"{k}: {v}" for k, v in ne.items()) or "none") + " |")
    L.append("")
    L.append("## Steps\n")
    L.append("| repo | step | status | detail | seconds |\n|---|---|---|---|---|")
    for r in results["repos"]:
        for s in r["steps"]:
            L.append(f"| {r['id']} | {s['step']} | {s['status']} | {s['detail']} | "
                     f"{'' if s['seconds'] is None else s['seconds']} |")
    L.append("")
    return "\n".join(L)


def environment(ctx, repos):
    os.makedirs(os.path.join(ctx.workdir, "tmp"), exist_ok=True)
    # not a repo's HOME: a suite may have left a .gitconfig there that would change what git says about this tree
    ctx.child_home = tempfile.mkdtemp(prefix="home-", dir=os.path.join(ctx.workdir, "tmp"))
    env_ = ctx.env()

    def ver(cmd):
        r = run(cmd, env=env_, timeout=30)
        return r.out.strip().splitlines()[0] if r.rc == 0 and r.out.strip() else "not found"

    head = run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"], env=env_, timeout=30)
    commit = head.out.strip() if head.rc == 0 and head.out.strip() else "unknown"
    status = run(["git", "-C", ROOT, "status", "--porcelain", "--", "bin", "benchmark"], env=env_, timeout=30)
    if status.rc == 0 and status.out.strip():
        commit += " (uncommitted changes)"
    env = {"bugbait commit": commit,
           "python": platform.python_version(), "node": ver(["node", "--version"]), "git": ver(["git", "--version"]),
           "cpus": str(os.cpu_count()), "parallel jobs per tool": str(ctx.jobs),
           "per-mutant timeout": f"{ctx.mutant_timeout:g} s", "ground-truth sample per repo": str(ctx.sample),
           "sample seed": str(ctx.seed)}
    for r in repos:
        env[f"{r['id']} commit"] = (r.get("sha") or "unknown")[:12]
        env.update(r.get("versions", {}))
    return env


def load_pins(path):
    with open(path, encoding="utf-8") as fh:
        pins = json.load(fh)
    for r in pins["repos"]:
        for k in ("id", "language", "generator", "mutate", "test_cmd"):
            if k not in r:
                raise SystemExit(f"bench: pins entry {r.get('id', '?')} lacks {k!r}")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", r["id"]) or r["id"] in RESERVED:
            raise SystemExit(f"bench: pins entry {r['id']!r}: not usable as a directory name")
        if r["language"] not in ("python", "javascript") or r["generator"] not in ("mutmut", "stryker"):
            raise SystemExit(f"bench: pins entry {r['id']}: language or generator not supported")
        if "url" in r and not re.fullmatch(r"[0-9a-f]{40}", r.get("sha", "")):
            raise SystemExit(f"bench: pins entry {r['id']}: sha must be the full 40-hex commit")
    return pins


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--pins", default=os.path.join(HERE, "pins.json"))
    ap.add_argument("--workdir", help="where repos, venv and tools go (default: a new temp directory)")
    ap.add_argument("--out", help="where results.json and results.md go (default: the workdir)")
    ap.add_argument("--repos", help="comma-separated ids from the pins file (default: all)")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--sample", type=int, default=60, help="mutants per repo re-run by the ground-truth script")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--mutant-timeout", type=float, default=60)
    ap.add_argument("--gen-timeout", type=float, default=900)
    ap.add_argument("--bugbait-timeout", type=float, default=900)
    ap.add_argument("--dry-run", metavar="FIXTURES", help="offline: canned repos and generator output from FIXTURES")
    a = ap.parse_args(argv)
    pins = load_pins(a.pins)
    if a.sample < 1 or a.jobs < 1:
        ap.error("--sample and --jobs must be at least 1")
    wanted = set(a.repos.split(",")) if a.repos is not None else None
    unknown = sorted((wanted or set()) - {p["id"] for p in pins["repos"]})
    if unknown:
        ap.error("no such repo in the pins file: " + ", ".join(map(repr, unknown)))
    workdir = os.path.abspath(a.workdir or tempfile.mkdtemp(prefix="bugbait-bench-"))
    os.makedirs(workdir, exist_ok=True)
    marker = os.path.join(workdir, MARKER)
    if os.listdir(workdir) and not os.path.isfile(marker):
        raise SystemExit(f"bench: --workdir {workdir} is not empty and this script did not make it; give a new one")
    open(marker, "w").close()
    out = os.path.abspath(a.out or workdir)
    os.makedirs(out, exist_ok=True)
    ctx = Ctx(workdir, out, a.jobs, a.sample, a.seed, a.mutant_timeout, a.gen_timeout, a.bugbait_timeout,
              dry_run=os.path.abspath(a.dry_run) if a.dry_run else None, tool_versions=pins.get("tools", {}))
    t0 = time.monotonic()
    repos = [run_repo(p, ctx) for p in pins["repos"] if not wanted or p["id"] in wanted]
    results = {"schema": 1, "run": {"date": datetime.date.today().isoformat(), "dry_run": bool(a.dry_run),
                                    "total_seconds": round(time.monotonic() - t0, 1),
                                    "environment": environment(ctx, repos)}, "repos": repos}
    with open(os.path.join(out, "results.json"), "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=1)
    md = render_markdown(results)
    with open(os.path.join(out, "results.md"), "w", encoding="utf-8") as fh:
        fh.write(md)
    print(md)
    print(f"bench: wrote results.json and results.md in {out}", file=sys.stderr)
    return 1 if any(r[c]["status"] != "ok" for r in repos for c in ("generator", "bugbait", "ground_truth")) else 0


if __name__ == "__main__":
    sys.exit(main())
