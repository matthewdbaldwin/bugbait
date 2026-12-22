"""Drop the git variables that point git at one repo, so a test's own temp repos stay its own.

A test run from a git hook (pre-push, mutate's hook runs) or from a session that exported GIT_DIR inherits GIT_DIR and
GIT_WORK_TREE. Then `git init` and `git config user.name t` in the test's temp dir act on the real repo instead, and in
a worktree that is the main checkout's shared .git/config. run_all.py strips these from every module it starts; a
module that makes git repos also calls scrub() at import, so `python3 -m unittest test_x` run by hand is safe too.

  scrub(environ=os.environ) -> the names it removed, sorted: `git rev-parse --local-env-vars`, the list git itself
                               gives of the variables that are local to one repo
"""
import os
import subprocess


def local_git_vars():
    return set(subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL).stdout.split())


def scrub(environ=None):
    environ = os.environ if environ is None else environ
    gone = sorted(k for k in local_git_vars() if k in environ)
    for k in gone:
        del environ[k]
    return gone
