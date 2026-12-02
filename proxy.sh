#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
# Optional: source the target workspace's approved runtime activation here.
if [[ -z "${PYTHON_BIN:-}" ]]; then
  if [[ -x ".venv/bin/python" ]]; then
    PYTHON_BIN=".venv/bin/python"
  else
    PYTHON_BIN="python"
  fi
fi

export CML_HOSTED=1
: "${CDSW_APP_PORT:?CML did not assign CDSW_APP_PORT}"
exec "${PYTHON_BIN}" -u server.py
