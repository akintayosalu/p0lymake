#!/usr/bin/env bash
# PreToolUse guard. Blocks secret access, live-trading switches and edits to the guard itself.
# Exit 2 = block; stderr is shown to Claude.
set -euo pipefail

input="$(cat)"
tool="$(jq -r '.tool_name // ""' <<<"$input")"
target="$(jq -r '[.tool_input.file_path, .tool_input.path, .tool_input.pattern, .tool_input.command] | map(select(. != null)) | join(" ")' <<<"$input")"

block() { echo "BLOCKED by .claude/hooks/guard.sh: $1" >&2; exit 2; }

# 1. Secrets: .env files (except .env.example), secrets/, key material.
if grep -Eq '(^|[^A-Za-z0-9_])\.env([^A-Za-z0-9_.]|\.[A-Za-z0-9_]+|$)' <<<"$target" \
   && ! grep -Eq '\.env\.example' <<<"$target"; then
  block "access to .env files is not allowed (rule 2 in CLAUDE.md)."
fi
if grep -Eq '(^|[^A-Za-z0-9_])secrets(/|$)|\.pem([^A-Za-z]|$)|\.key([^A-Za-z]|$)|id_rsa|id_ed25519' <<<"$target"; then
  block "access to secrets or key material is not allowed (rule 2 in CLAUDE.md)."
fi

# 2. Live trading switch: only the operator sets POLYMAKE_LIVE.
if [[ "$tool" == "Bash" ]] && grep -Eq 'POLYMAKE_LIVE[[:space:]]*=' <<<"$target"; then
  block "agents must not set POLYMAKE_LIVE (rule 1 in CLAUDE.md)."
fi

# 3. Guardrails are operator-owned.
if [[ "$tool" =~ ^(Edit|Write|MultiEdit|NotebookEdit)$ ]] \
   && grep -Eq '\.claude/(settings(\.local)?\.json|hooks/)' <<<"$target"; then
  block "hooks and settings are operator-owned; ask the operator to change them."
fi

exit 0
