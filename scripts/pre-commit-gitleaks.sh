#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

# 1. Block committing secret manifests, .env files, private keys, or kubeconfigs (even via git add -f)
staged_files="$(git diff --cached --name-only --diff-filter=ACM)"
if [[ -n "$staged_files" ]]; then
  while IFS= read -r file; do
    base="$(basename "$file")"
    case "$base" in
      secret.yaml|secrets.yaml|*.secret.yaml|.env|.env.*|*.pem|*.key|kubeconfig|*.kubeconfig)
        echo "[pre-commit] ERROR: Refusing to commit sensitive file: $file" >&2
        echo "[pre-commit] Unstage it with: git reset HEAD -- '$file'" >&2
        exit 1
        ;;
    esac
  done <<< "$staged_files"
fi

# 2. Scan staged diff for credentials using gitleaks
if ! command -v gitleaks >/dev/null 2>&1; then
  echo "[pre-commit] ERROR: gitleaks binary not found in PATH." >&2
  echo "[pre-commit] Install gitleaks (https://github.com/gitleaks/gitleaks) before committing." >&2
  exit 1
fi

CONFIG_FLAG=()
if [[ -f "$REPO_ROOT/.gitleaks.toml" ]]; then
  CONFIG_FLAG=(--config "$REPO_ROOT/.gitleaks.toml")
fi

echo "[pre-commit] Running gitleaks secret scan on staged changes..."
gitleaks git --pre-commit --staged --no-banner --redact -v "${CONFIG_FLAG[@]}"
