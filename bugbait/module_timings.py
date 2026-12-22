"""Each test module's last wall times, and the light lane they decide.

A test runner that calls record() (this repo does not ship one) keeps each module's time in
FILE, in the clone's common git dir so every worktree shares it. RUN_ALL_TIMINGS=PATH moves
it and `off` turns it off.

bin/mutate-job asks lane() before it takes the heavy-job lock: a batch whose every test command runs only modules
that are light (each of their last KEEP runs under LIGHT_S seconds) and, together, measure under LIGHT_S skips the
lock. Anything else (a slow or unmeasured module, a command this cannot read, no file) is heavy and queues as before.
"""
import fcntl
import json
import os
import re
import shlex
import subprocess

FILE = "run_all-timings.json"
KEEP = 3          # runs kept per module, and how many must all be fast
LIGHT_S = 10.0    # seconds: a run at or over it is not light

_MODULE = re.compile(r"^(?:tests\.)?(test_\w+)(?:\.\w+)*$")       # tests.test_x, test_x, tests.test_x.Class.test_y
_SCRIPT = re.compile(r"^(?:\./)?tests/(test_\w+)\.py$")          # tests/test_x.py
_SHELL = set(";&|<>$`()\\\n*?[]{}~")                              # anything a shell would do more with than run one command


def path_for(cwd):
    """The timings file for a checkout at cwd: RUN_ALL_TIMINGS, else FILE in its common git dir; None when off or unknown."""
    env = os.environ.get("RUN_ALL_TIMINGS")
    if env:
        return None if env == "off" else env
    try:
        p = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd,
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return os.path.join(p.stdout.strip(), FILE) if p.returncode == 0 and p.stdout.strip() else None


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0


def load(path):
    """{module: [seconds, ...]} newest last; a missing, unreadable or malformed file, or entry, is nothing measured."""
    if not path:
        return {}
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: [float(x) for x in v] for k, v in data.items()
            if isinstance(k, str) and isinstance(v, list) and v and all(_number(x) for x in v)}


def record(path, secs):
    """Add {module: seconds} to the file, keeping each module's last KEEP. None when written, else why not (never raises):
    a failed write only leaves a module unmeasured, which is heavy."""
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)      # two suites at once may finish together
            data = load(path)
            for mod, s in secs.items():
                data[mod] = (data.get(mod, []) + [round(float(s), 2)])[-KEEP:]
            tmp = "%s.%d.tmp" % (path, os.getpid())
            with open(tmp, "w") as fh:
                json.dump(data, fh, sort_keys=True)
            os.replace(tmp, path)
    except (OSError, ValueError) as e:
        return "could not record module timings in %s: %s" % (path, e)
    return None


def light(times):
    """True when the last KEEP runs are all under LIGHT_S; fewer runs than that is not measured enough."""
    return bool(times) and len(times) >= KEEP and all(t < LIGHT_S for t in times[-KEEP:])


def modules_of(cmd):
    """The test modules a test command runs, when it is one plain `python3 -m unittest MOD...` or `python3
    tests/test_x.py` (an argv list, or `sh -c TEXT`, or the text); None for anything else."""
    words = None
    if isinstance(cmd, list):
        if len(cmd) == 3 and cmd[:2] == ["sh", "-c"] and isinstance(cmd[2], str):
            cmd = cmd[2]
        elif cmd and all(isinstance(a, str) for a in cmd):
            words = cmd
            cmd = None
        else:
            return None
    if isinstance(cmd, str):
        if not cmd.strip() or _SHELL & set(cmd):
            return None
        try:
            words = shlex.split(cmd)
        except ValueError:
            return None
    elif cmd is not None or not isinstance(words, list):
        return None
    if words and words[0] == "PYTHONPATH=tests":      # how a module is run as `test_x` rather than `tests.test_x`
        words = words[1:]
    if not words or os.path.basename(words[0]) not in ("python3", "python"):
        return None
    args = words[1:]
    if args[:2] == ["-m", "unittest"]:
        names = [a for a in args[2:] if not a.startswith("-")]
        if any(a not in ("-v", "-q", "-f", "-b", "-c", "--verbose", "--quiet", "--failfast", "--buffer", "--catch")
               for a in args[2:] if a.startswith("-")):
            return None
        mods = []
        for a in names:
            m = _MODULE.match(a) or _SCRIPT.match(a)
            if not m:
                return None
            mods.append(m.group(1))
    elif len(args) == 1:
        m = _SCRIPT.match(args[0])
        mods = [m.group(1)] if m else []
    else:
        return None
    return sorted(set(mods)) or None


def lane(commands, path):
    """(light, why) for a batch's test commands against the timings in path. Light only when every command runs
    modules that are each light and whose slowest recent runs add up to under LIGHT_S."""
    if not commands:
        return False, "no test command to measure"
    if not path:
        return False, "no module timings (RUN_ALL_TIMINGS off or not a git checkout)"
    data = load(path)
    said = []
    for cmd in commands:
        mods = modules_of(cmd)
        if mods is None:
            return False, "not a plain unittest command: %s" % (cmd if isinstance(cmd, str) else shlex.join(map(str, cmd)))[:200]
        total = 0.0
        for mod in mods:
            times = data.get(mod)
            if not light(times):
                return False, "%s: last runs %s (light: %d runs each under %g s)" % (
                    mod, times[-KEEP:] if times else "unmeasured", KEEP, LIGHT_S)
            total += max(times[-KEEP:])
            said.append("%s %s" % (mod, times[-KEEP:]))
        if total >= LIGHT_S:
            return False, "%s together up to %.1f s (light: under %g s)" % (", ".join(mods), total, LIGHT_S)
    return True, "; ".join(said)
