#!/bin/bash
# Double-click in Finder to start Doc-2-Markdown locally.
# Local-only: keep ONNX Runtime and Hugging Face telemetry/network off.
export ORT_DISABLE_TELEMETRY=1
export HF_HUB_OFFLINE=1
export HF_HUB_DISABLE_TELEMETRY=1

DIR="$(cd "$(dirname "$0")" && pwd)"
exec "$DIR/start_mac.sh" "$@"
