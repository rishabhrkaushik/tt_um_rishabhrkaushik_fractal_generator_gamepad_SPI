#!/usr/bin/env bash
# Usage: ./tools/harden.sh [--comment "description of this build"]
set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")"
exec python3 ./harden_report.py "$@"
