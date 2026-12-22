"""What a *_integration test module shares with its unit module.

A slow test module is split in two: test_x keeps the fast cases (fakes, no sleeps, no real waits), which mutation
batches run; test_x_integration holds the real-process, sleep and sandbox cases, which run_all.py runs and no mutation
batch names. A class split across the two keeps its fixtures in test_x; test_x_integration subclasses it for them:

    @own_tests_only
    class Gate(unit.Gate):
        def test_slow_case(self): ...

own_tests_only drops the tests the subclass inherits, so each test runs in one module only.
"""
import unittest


def own_tests_only(cls):
    """Class decorator: the tests `cls` inherits (every method unittest would load: any name starting with its
    testMethodPrefix, "test", so testFoo and tests_x too) are no tests of its own (set to None, which unittest skips);
    the ones it defines stay. Fixtures (setUp, helpers) are still inherited, so a helper must not start with "test"."""
    for name in dir(cls):
        if name.startswith(unittest.TestLoader.testMethodPrefix) and name not in cls.__dict__:
            setattr(cls, name, None)
    return cls
