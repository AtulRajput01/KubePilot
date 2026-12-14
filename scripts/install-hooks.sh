#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
HOOK_SRC="$REPO_ROOT/scripts/pre-commit-gitleaks.sh"
HOOK_DST="$REPO_ROOT/.git/hooks/pre-commit"

if [[ ! -f "$HOOK_SRC" ]]; then
  echo "Hook script missing: $HOOK_SRC" >&2
  exit 1
fi

chmod +x "$HOOK_SRC"

if command -v pre-commit >/dev/null 2>&1; then
  pre-commit install
  echo "Installed pre-commit hook via pre-commit CLI (.pre-commit-config.yaml)."
else
  ln -sf "$HOOK_SRC" "$HOOK_DST"
  chmod +x "$HOOK_DST"
  echo "Installed git pre-commit hook -> $HOOK_DST"
fi
