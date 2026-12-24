"""Whether CI passed for a commit, from GitHub's check-runs response on stdin.

Prints ``success`` (at least one check run, every one completed with conclusion ``success``),
``failure`` (every run completed, at least one not ``success``: skipped and neutral count as
not passed) or ``pending`` (no runs yet, any still running or ``cancelled`` since a rerun may
follow, more runs than this page holds, or an unreadable body). Input:
``GET /repos/<owner>/<repo>/commits/<sha>/check-runs?per_page=100``.

Stdlib only: ``deploy.sh`` runs it with the system Python.
Plan: docs/plans/strategies-explorer.md section 9.
"""

from __future__ import annotations

import json
import sys
from typing import Any, cast


def verdict(body: str) -> str:
    try:
        data = json.loads(body)
    except ValueError:
        return "pending"
    if not isinstance(data, dict):
        return "pending"
    page = cast("dict[str, Any]", data)
    runs = page.get("check_runs")
    if not isinstance(runs, list) or not runs:
        return "pending"
    items = cast("list[Any]", runs)
    if page.get("total_count", len(items)) != len(items):
        return "pending"
    pairs: list[tuple[object, object]] = []
    for run in items:
        if not isinstance(run, dict):
            return "pending"
        r = cast("dict[str, Any]", run)
        pairs.append((r.get("status"), r.get("conclusion")))
    if any(status != "completed" or c == "cancelled" for status, c in pairs):
        return "pending"
    return "success" if all(c == "success" for _, c in pairs) else "failure"


def main() -> int:
    print(verdict(sys.stdin.read()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
