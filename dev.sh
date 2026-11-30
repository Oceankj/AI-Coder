#!/usr/bin/env bash
# Author: Ching Kao
# Student ID: 85768427
# Keep the entry point independent of the caller's working directory.
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR/frontend"
if [[ "${1:-}" == frontend ]]; then
  shift
fi
exec npm run dev -- "$@"
