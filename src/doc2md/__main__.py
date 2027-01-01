import os as _os
# Local-only: ONNX Runtime (pulled in by PyMuPDF layout and ChromaDB) enables
# Microsoft 1DS telemetry by default on macOS. It must be off before any import
# that can load onnxruntime. Set unconditionally; do not let callers re-enable it.
_os.environ["ORT_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_OFFLINE"] = "1"
_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_DISABLE_UPDATE_CHECK"] = "1"
_os.environ["TRANSFORMERS_OFFLINE"] = "1"
_os.environ["DO_NOT_TRACK"] = "1"
_os.environ["OTEL_SDK_DISABLED"] = "true"

import sys

from .cli import main

sys.exit(main())
