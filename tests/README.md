# Running the tests

Run from the repository root after `uv sync --locked`. The app reads its
[configuration and OAuth JSON](../reference/configuration.md) at import time,
even when a test supplies its own SQLite configuration. The examples use WSL.

```bash
export ARCHIVES_CONFIG_FILE=test_config_wsl.json
uv run --locked pytest --ignore=tests/services
uv run --locked pytest tests/project_tools
```

A plain `uv run --locked pytest` includes service checks. They skip unless
their test endpoints are set. To run just those checks, set
`ARCHIVES_CACHE_TEST_URL` and `ARCHIVES_RQ_TEST_URL` to a disposable Valkey
or Redis TCP endpoint and run `uv run --locked pytest tests/services`.
The RQ checks use forked workers. See the [operations guide](../reference/operations.md#archive-search-caching)
for the checks and cleanup.

## Adding a test

Keep related cases together in a descriptive, unique `test_*.py` file.
Use the area that owns the behavior, even when a test spans routes and models.

- `archiver/` covers archive forms, search, downloads, file lifecycle and scraping.
- `project_tools/` covers projects, CAANs and contract timelines.
- `timekeeper/` covers the archiving dashboard.
- `infrastructure/` covers shared models, logging, configuration, backup and worker behavior.
- `services/` contains checks that require a running external service.

Use `make_app(**overrides)` for common SQLite defaults. Define an `app`
fixture near the cases that need specific tables, records or paths. The
shared `client` fixture calls that app's `test_client()`. Use `tmp_path`
for generated files and databases. Put fixtures used by multiple modules
in the closest shared `conftest.py`.
