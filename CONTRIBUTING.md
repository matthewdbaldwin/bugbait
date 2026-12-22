# Contributing

Run the suite before you open a pull request:

    cd tests && python3 -B -m unittest discover -p 'test_*.py'

- Python standard library only; no third-party dependencies.
- A change in behaviour comes with a test that fails without it. `mutate` is a good way to check that it does.
- Fast tests go in `tests/test_x.py`; tests that sleep, queue or kill processes go in `tests/test_x_integration.py`.
- By contributing you agree that your work is released under the MIT License.
