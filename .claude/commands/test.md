Run the test suite with coverage from inside `pueo/`:

`pytest -n auto --cov=./ --cov-report=term-missing --cov-fail-under=90 --ignore=tests/integration`

Report any failures and highlight coverage gaps in the core modules.
