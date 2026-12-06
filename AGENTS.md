# Agent instructions

## Validation

- During development, run the smallest relevant tests. For a broader quick
  check, run `uv run pytest -m "not slow"`. If a change affects a slow-marked
  test, run that test explicitly rather than relying only on the fast suite.
- Before committing or pushing, run the complete suite with `uv run pytest`
  and the benchmark regression check with `uv run cutnest-bench --no-pdf`.
  Report any failures or checks that could not be run.
- Mark comparatively expensive tests with `@pytest.mark.slow`; keep ordinary
  fast tests unmarked. Do not change the default pytest selection: CI and
  `uv run pytest` must continue to run both fast and slow tests.
