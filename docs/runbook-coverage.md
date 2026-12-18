# Runbook: tracing which code actually runs

This runbook is for the trim review (`docs/plans/trim.md`). It runs the real recorder and the wallets job under coverage.py, which records every `src/` line and branch they execute. The result is compared with what the test suite executes. Code that only tests run, or that nothing runs, goes on the candidate list.

Run every command from the main checkout. The paths use `/Volumes/poly`; replace them with yours.

## 1. Setup (once)

```
uv sync
mkdir -p /Volumes/poly/coverage
```

`coverage` is in the dev group. Its settings live in `pyproject.toml` under `[tool.coverage.*]`: it measures `polymake` only, with branches.

Each run is tagged with a `--context` label. `--append` adds to the file, so restarts and repeat runs accumulate in one file per label.

## 2. Traced recorder run

Use this command in place of the normal start (runbook-phase1 section 4):

```
caffeinate -ims uv run coverage run --append --context=recorder \
  --data-file=/Volumes/poly/coverage/.coverage.recorder \
  -m polymake.runner --config config/run-recording.toml
```

- **Stopping.** Stop it as usual (runbook-phase1 section 5). Ctrl-C, a second Ctrl-C and SIGTERM all exit through `main`, so the data is saved. Only `kill -9`, a crash or a power loss loses that run's data.
- **Overhead.** Tracing slows Python code. Under tracing the test suite went from 95 s to 138 s. The recorder is mostly idle, but check that the hourly rate line keeps showing no `inbound_overflows` and no stalls.
- **How long.** The longer the better: a day or more, ideally including a restart, so rehydrate runs. It should also cover the hourly retention pass and evenings with NBA, NFL and soccer, so negRisk markets show up. One evening misses most error paths.

## 3. Traced wallets runs

```
caffeinate -ims uv run coverage run --append --context=wallets \
  --data-file=/Volumes/poly/coverage/.coverage.wallets \
  -m polymake.wallets_cli fetch --config config/wallets-local.toml
uv run coverage run --append --context=wallets \
  --data-file=/Volumes/poly/coverage/.coverage.wallets \
  -m polymake.wallets_cli score --config config/wallets-local.toml
```

## 4. The test-suite run

```
uv run coverage run --context=tests --data-file=/Volumes/poly/coverage/.coverage.tests -m pytest -q
```

Rerun it whenever the code changes, so all the data describes the same code.

## 5. Reports

```
uv run coverage combine --keep --data-file=/Volumes/poly/coverage/.coverage /Volumes/poly/coverage
uv run python scripts/coverage_split.py /Volumes/poly/coverage/.coverage
uv run python scripts/coverage_split.py /Volumes/poly/coverage/.coverage --show marketdata/session.py
uv run coverage html --data-file=/Volumes/poly/coverage/.coverage --show-contexts -d /Volumes/poly/coverage/html
open /Volumes/poly/coverage/html/index.html
```

- **`coverage_split.py`** prints one row per module:
  - `prod%`: lines any production run executed
  - `tests-only`: lines only the test suite executed
  - `never`: lines nothing executed

  Rows are worst first. `--show` lists the line ranges for one module.
- **The HTML report** shades run and missed lines and partial branches. With `--show-contexts`, each line lists the runs that executed it.
- **Narrowing:** `coverage report --contexts=recorder` (or `wallets`, or `tests`) limits any report to one kind of run.

## 6. Reading the results

- **Tests-only is a candidate, not a verdict.** Many needed paths rarely fire:
  - reconnect backoff, gap and parse-error resyncs, snapshot retries
  - a recorder trip, the low-disk stop, a forced exit
  - rehydrate after a restart, and retention once data is older than `book_retention`

  For each tests-only block, ask whether it is dead or an error path that has not happened yet. Record the answer in the trim plan.
- **Importing a module runs its `def` and `class` lines,** so they count as production even when the function is never called. Look at function bodies, not signatures.
- **The data is tied to the code it ran.** After a trim step merges, collect new production data before judging that code again.
