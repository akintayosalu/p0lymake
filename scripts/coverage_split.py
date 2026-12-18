"""Which ``src/`` lines production ran, which only tests ran, and which nothing ran.

Trim-review tool (docs/plans/trim.md; how to collect the data: docs/runbook-coverage.md).
Reads one combined coverage data file whose runs were tagged with ``coverage run --context``.
A line counts as production if any context other than the tests context ran it.

    uv run python scripts/coverage_split.py DATA_FILE [--tests-context tests] [--show PATTERN]

Prints one row per module (statements, % run in production, lines only tests ran, lines
nothing ran), worst first, then a total. ``--show`` lists the line ranges of the tests-only
and never-run lines for modules whose path contains PATTERN.
Offline: reads local files only.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Sequence
from pathlib import Path

from coverage import Coverage

SRC = Path(__file__).resolve().parents[1] / "src" / "polymake"


def ranges(lines: Iterable[int]) -> str:
    """``[1, 2, 3, 7]`` -> ``"1-3, 7"``."""
    out: list[str] = []
    start = prev = None
    for n in sorted(lines):
        if prev is not None and n == prev + 1:
            prev = n
            continue
        if start is not None:
            out.append(f"{start}-{prev}" if start != prev else str(start))
        start = prev = n
    if start is not None:
        out.append(f"{start}-{prev}" if start != prev else str(start))
    return ", ".join(out)


def split(data_file: Path, tests_context: str) -> list[tuple[str, set[int], set[int], set[int]]]:
    """Per module: (path, statements, production lines, tests-only lines)."""
    cov = Coverage(data_file=str(data_file))
    cov.load()
    data = cov.get_data()
    measured = {Path(f).resolve(): f for f in data.measured_files()}
    rows: list[tuple[str, set[int], set[int], set[int]]] = []
    for path in sorted(SRC.rglob("*.py")):
        _, statements, _, _, _ = cov.analysis2(str(path))
        stmts = set(statements)
        if not stmts:
            continue
        prod: set[int] = set()
        tests: set[int] = set()
        key = measured.get(path.resolve())
        if key is not None:
            for line, contexts in data.contexts_by_lineno(key).items():
                if line not in stmts:
                    continue
                if any(c != tests_context for c in contexts):
                    prod.add(line)
                elif contexts:
                    tests.add(line)
        rows.append((str(path.relative_to(SRC.parent)), stmts, prod, tests))
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Split src coverage into production and tests.")
    parser.add_argument("data_file", type=Path, help="combined coverage data file")
    parser.add_argument("--tests-context", default="tests", help="context label of the test run")
    parser.add_argument("--show", metavar="PATTERN", help="list line ranges for matching modules")
    args = parser.parse_args(argv)
    if not args.data_file.is_file():
        parser.error(f"no data file at {args.data_file}")

    rows = split(args.data_file, args.tests_context)
    rows.sort(key=lambda r: (-(len(r[1]) - len(r[2])), r[0]))
    print(f"{'module':<44} {'stmts':>6} {'prod%':>6} {'tests-only':>10} {'never':>6}")
    total = [0, 0, 0, 0]
    for name, stmts, prod, tests in rows:
        never = len(stmts) - len(prod) - len(tests)
        pct = 100 * len(prod) / len(stmts)
        print(f"{name:<44} {len(stmts):>6} {pct:>5.0f}% {len(tests):>10} {never:>6}")
        for i, n in enumerate((len(stmts), len(prod), len(tests), never)):
            total[i] += n
    pct = 100 * total[1] / total[0] if total[0] else 0.0
    print(f"{'TOTAL':<44} {total[0]:>6} {pct:>5.0f}% {total[2]:>10} {total[3]:>6}")

    if args.show:
        for name, stmts, prod, tests in rows:
            if args.show in name:
                print(f"\n{name}")
                print(f"  tests only: {ranges(tests) or '-'}")
                print(f"  never run:  {ranges(stmts - prod - tests) or '-'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
