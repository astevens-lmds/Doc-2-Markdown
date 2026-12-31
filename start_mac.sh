#!/bin/bash

# Doc-2-Markdown - macOS Launcher
# Works whether invoked from a source checkout, /Applications, or a
# read-only DMG mount. Venv and runtime data live in the user's
# Application Support directory so nothing tries to write into the
# (possibly read-only) app bundle.

set -e

echo "Starting Doc-2-Markdown Web App..."

# Directory of this script — where the bundled Python code lives.
BUNDLE_DIR="$(cd "$(dirname "$0")" && pwd)"

# Writable data dir for venv, config.json, usage.json, prompts, etc.
APP_SUPPORT="$HOME/Library/Application Support/Doc-2-Markdown"
VENV_DIR="$APP_SUPPORT/.venv-3.12"
mkdir -p "$APP_SUPPORT"

# Port — default 5005. 5000 is reserved on recent macOS for AirPlay Receiver
# (Control Center) and will return HTTP 403 if AirPlay Receiver is enabled.
PORT="${DOC2MD_PORT:-5005}"

# Finder does not inherit the interactive Homebrew PATH.
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
# Local-only: keep ONNX Runtime (via PyMuPDF/ChromaDB) telemetry off.
export ORT_DISABLE_TELEMETRY=1
export HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1
PYTHON=/opt/homebrew/bin/python3.12
if [[ ! -x "$PYTHON" ]]; then
    PYTHON="$(command -v python3.12 || true)"
fi
if [[ -z "$PYTHON" ]]; then
    echo "Install Python 3.12 to run Doc-2-Markdown." >&2
    exit 1
fi
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    "$PYTHON" -m venv "$VENV_DIR"
fi
PYTHON="$VENV_DIR/bin/python"
if ! cmp -s "$BUNDLE_DIR/requirements.txt" "$VENV_DIR/installed-requirements.txt"; then
    "$PYTHON" -m pip install -r "$BUNDLE_DIR/requirements.txt"
    cp "$BUNDLE_DIR/requirements.txt" "$VENV_DIR/installed-requirements.txt"
fi

if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null; then
    echo "Port $PORT is in use. Set DOC2MD_PORT to a free port." >&2
    exit 1
fi

# Tell the Python app where to put runtime data and which port to bind.
export DOC2MD_DATA_DIR="$APP_SUPPORT"
export DOC2MD_PORT="$PORT"

# Run from the writable dir so relative side-effects land somewhere safe.
cd "$APP_SUPPORT"
"$PYTHON" "$BUNDLE_DIR/app.py" &
APP_PID=$!
trap 'kill "$APP_PID" 2>/dev/null || true' INT TERM EXIT

for attempt in {1..60}; do
    kill -0 "$APP_PID" 2>/dev/null || { echo "Startup failed." >&2; exit 1; }
    if curl --noproxy '*' --max-time 1 -fs "http://127.0.0.1:$PORT/api/status" | grep -q '"online"'; then
        open "http://127.0.0.1:$PORT"
        echo "Keep this window open. Press CTRL+C to stop the server."
        wait "$APP_PID"
        trap - EXIT
        exit 0
    fi
    sleep 0.5
done
echo "Timed out waiting for Doc-2-Markdown." >&2
exit 1
