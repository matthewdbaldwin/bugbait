"""pytest plugin for quixbugs.py (`-p quixbugs_outcomes`): a time limit for each test, and the ids of the tests that
passed, failed and ran out of time, written as JSON to $QB_OUTCOMES. Also caps the process's memory, since a broken
mutant can grow a list for ever."""
import json
import os
import resource
import signal

import pytest

MEMORY = 2 * 1024 ** 3
passed, failed, timeouts, state = set(), set(), set(), {"collect_error": False}


class TestTimeout(BaseException):
    """Not an Exception, so the code under test does not catch it by accident."""


def pytest_configure(config):
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    def alarm(*_):
        timeouts.add(item.nodeid)
        raise TestTimeout()

    signal.signal(signal.SIGALRM, alarm)
    signal.setitimer(signal.ITIMER_REAL, float(os.environ.get("QB_TEST_TIMEOUT", "5")))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def pytest_runtest_logreport(report):
    if report.failed:
        failed.add(report.nodeid)
    elif report.passed and report.when == "call":
        passed.add(report.nodeid)


def pytest_collectreport(report):
    if report.failed:
        state["collect_error"] = True


def pytest_sessionfinish(session):
    with open(os.environ["QB_OUTCOMES"], "w", encoding="utf-8") as fh:
        json.dump(dict(state, passed=sorted(passed - failed - timeouts), failed=sorted(failed - timeouts),
                       timeouts=sorted(timeouts)), fh)
