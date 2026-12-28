#!/usr/bin/env bash
# auto-deploy.sh — run ./deploy, but only when main has new commits
set -euo pipefail

REPO="$(cd "$(dirname "$(realpath "$0")")" && pwd)"
cd "$REPO"

# Fetch silently; bail out without error on network failure
git fetch origin main --quiet 2>/dev/null || {
    echo "[auto-deploy] fetch failed (network?) — skipping"
    exit 0
}

# Everything on main is already here (this also covers local commits on top)
if git merge-base --is-ancestor origin/main HEAD; then
    exit 0   # nothing new — no log noise
fi

if ! git merge-base --is-ancestor HEAD origin/main; then
    echo "[auto-deploy] this repo has local commits that main doesn't — run 'deploy' by hand"
    exit 0
fi

echo "[auto-deploy] $(date '+%Y-%m-%d %H:%M:%S') — new commits, deploying…"
git log --oneline HEAD..origin/main
exec bash "$REPO/deploy"
