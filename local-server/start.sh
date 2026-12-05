#!/usr/bin/env bash
# Start the comLedger local transcription server on an Apple Silicon Mac.
# First run creates a Python virtualenv and installs dependencies; the model
# (~2.5 GB for Parakeet) is downloaded from Hugging Face on first start.
#
#   ./local-server/start.sh                       # Parakeet v3 (default)
#   ./local-server/start.sh --engine whisper      # Whisper large-v3-turbo
#   ./local-server/start.sh --engine whisper --model mlx-community/whisper-large-v3-mlx
set -euo pipefail
cd "$(dirname "$0")"

if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
  echo "This server needs an Apple Silicon (M-series) Mac." >&2
  exit 1
fi

if [[ ! -x .venv/bin/python ]]; then
  PY=""
  for candidate in python3.12 python3.13 python3.11 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then
      version=$("$candidate" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')
      case "$version" in 3.10|3.11|3.12|3.13) PY="$candidate"; break ;; esac
    fi
  done
  if [[ -z "$PY" ]]; then
    echo "Python 3.10-3.13 is required (MLX has no wheels for newer versions yet)." >&2
    echo "Install one with: brew install python@3.12" >&2
    exit 1
  fi
  echo "Creating virtualenv with $PY ..."
  "$PY" -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
fi

exec .venv/bin/python server.py "$@"
