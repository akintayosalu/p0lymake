#!/usr/bin/env bash
# PostToolUse after Edit/Write: format, lint and type-check the edited Python file.
# Exit 2 = feed problems back to Claude so it fixes them right away.
set -uo pipefail

input="$(cat)"
file="$(jq -r '.tool_input.file_path // ""' <<<"$input")"
[[ "$file" == *.py ]] || exit 0
[[ -f "$file" ]] || exit 0
command -v uv >/dev/null 2>&1 || { echo "post_edit: uv not installed; skipping checks" >&2; exit 0; }

cd "$(jq -r '.cwd // "."' <<<"$input")" || exit 0

uv run --quiet ruff format "$file" >/dev/null 2>&1
out="$(uv run --quiet ruff check --fix "$file" 2>&1)" || { echo "ruff found problems in $file:"$'\n'"$out" >&2; exit 2; }
out="$(uv run --quiet pyright "$file" 2>&1)" || { echo "pyright found problems in $file:"$'\n'"$out" >&2; exit 2; }
exit 0
