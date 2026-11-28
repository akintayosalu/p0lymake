#!/usr/bin/env bash
# Stop / SubagentStop: if Python files changed, the fast test suite must pass before finishing.
# Exit 2 = keep the agent working; stderr tells it why.
set -uo pipefail

input="$(cat)"
[[ "$(jq -r '.stop_hook_active // false' <<<"$input")" == "true" ]] && exit 0  # avoid loops
cd "$(jq -r '.cwd // "."' <<<"$input")" || exit 0
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || exit 0

# Only run when Python files differ from HEAD or are untracked.
git status --porcelain | grep -Eq '\.py$' || exit 0
command -v uv >/dev/null 2>&1 || { echo "stop_checks: uv not installed; skipping tests" >&2; exit 0; }

out="$(uv run --quiet pytest -q -x 2>&1)"
code=$?
# pytest exit 5 = no tests collected; don't block on an empty suite.
if [[ $code -ne 0 && $code -ne 5 ]]; then
  echo "Tests are failing; fix them before finishing (don't weaken the tests):"$'\n'"$(tail -n 40 <<<"$out")" >&2
  exit 2
fi
exit 0
