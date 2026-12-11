#!/usr/bin/env bash
# Reproduce all verification evidence for the Ogg Opus clip API.
#   1. pure-Python unit + API integration tests (no external tools)
#   2. generate the 2h fixture if absent (needs ffmpeg with libopus;
#      the fixtures are shipped under recordings/ in the delivered workspace)
#   3. 24 end-to-end contract checks (spawns the server, decodes with
#      ffmpeg if available, measures reads and RSS)
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

PY="${PYTHON:-python3}"

echo "== [1/3] unit + API tests =="
"$PY" -m unittest discover -s tests -v

if [ ! -f recordings/radio-2h-clean.ogg ] || [ ! -f recordings/radio-2h.ogg ]; then
  echo "== [2/3] generating 2h sample fixture =="
  "$PY" tools/make_sample.py
else
  echo "== [2/3] 2h fixtures already present, skipping generation =="
fi

echo "== [3/3] end-to-end verification =="
"$PY" tools/verify_clip.py "$@"

echo
echo "All self-checks finished. Report: ${SOLO_CHECK_OUTPUT_DIR:-$REPO_ROOT/check-output}/verification-report.json"
