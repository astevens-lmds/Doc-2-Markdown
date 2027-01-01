"""Data directory, settings, usage tracking and the local-only gate.

Moved from pdf_to_markdown.py. ``DOC2MD_DATA_DIR`` wins; otherwise a source
checkout keeps its data beside ``pdf_to_markdown.py`` exactly as before, and an
installed package uses the platform data directory.

``DATA_DIR`` is the single data root: settings, usage, the Flask app's jobs
and logs all derive from it. Importing this module creates nothing; the
directory is made (0700) by the first writer.
"""
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


def _default_data_dir():
    checkout = Path(__file__).resolve().parents[2]
    if (checkout / "pdf_to_markdown.py").is_file():
        return checkout
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Doc-2-Markdown"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home()) / "Doc-2-Markdown"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "doc2md"


# Configuration and cost tracking files.
# When running from a read-only location (e.g. a mounted .dmg app bundle),
# the launcher sets DOC2MD_DATA_DIR to a writable path; otherwise fall back
# to the source directory (dev mode).
DATA_DIR = Path(os.environ.get("DOC2MD_DATA_DIR") or _default_data_dir())
_DATA_DIR = DATA_DIR  # v2 name, still used by the desktop app
CONFIG_FILE = DATA_DIR / "config.json"
USAGE_FILE = DATA_DIR / "usage.json"
PROMPTS_FILE = DATA_DIR / "custom_prompts.json"
JOBS_DIR = DATA_DIR / "jobs"
LOGS_DIR = DATA_DIR / "logs"


def ensure_data_dir(folder=None):
    """Create a data folder on first write (never at import or conversion)."""
    folder = Path(folder or DATA_DIR)
    if not folder.is_dir():
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder

def setup_java_environment(config):
    """Setup Java environment for Tika and Tabula."""
    java_path = config.get("java_path", "")
    if java_path and os.path.exists(java_path):
        os.environ["JAVA_HOME"] = str(Path(java_path).parent.parent)
        os.environ["PATH"] = str(Path(java_path).parent) + os.pathsep + os.environ["PATH"]


LOCAL_URL = "http://127.0.0.1:11434/v1"


def cloud_allowed():
    return os.environ.get("DOC2MD_ALLOW_CLOUD") == "1"


def require_cloud():
    if not cloud_allowed():
        raise PermissionError("Cloud providers are disabled")


def local_url(value):
    """Pin localhost to a verified numeric address before giving it to HTTP."""
    if not isinstance(value, str) or re.search(r"[\s\\%?#@]", value):
        raise ValueError("Invalid local endpoint")
    parts = urlsplit(value)
    host = parts.hostname
    if parts.scheme not in ("http", "https") or not host or parts.port == 0:
        raise ValueError("Invalid local endpoint")
    if host == "localhost":
        addresses = [item[4][0] for item in socket.getaddrinfo(host, parts.port,
                                                              type=socket.SOCK_STREAM)]
    else:
        addresses = [host]
    if not addresses or not all(ipaddress.ip_address(a).is_loopback for a in addresses):
        raise ValueError("Local endpoint must use loopback")
    address = "127.0.0.1" if "127.0.0.1" in addresses else addresses[0]
    authority = f"[{address}]" if ":" in address else address
    if parts.port:
        authority += f":{parts.port}"
    return urlunsplit((parts.scheme, authority, parts.path.rstrip("/"), "", ""))


def load_config():
    """Load configuration from file."""
    default_config = {
        "monthly_budget": 30.00,
        "use_ai_enhancement": False,
        "use_ocr": False,
        "use_table_detection": True,
        "parallel_workers": 2,
        "skip_existing": False,
        "output_format": "markdown",
        "output_template": "{name}",
        "include_metadata": True,
        "custom_prompt": "",
        "vision_model": "",
        "local_base_url": LOCAL_URL,
        "local_model": "",
        "local_vision": False,
        "local_acknowledged": False,
        "retention_days": 7,
        # Web app: folders whose files may be converted by local path
        # (no upload). Empty means path input is off.
        "input_roots": [],
        
        # New provider structure
        "active_provider": "local",
        "default_model": "",
        "api_keys": {
            "openrouter": "",
            "openai": "",
            "anthropic": "",
            "google": "",
            "datalab": ""
        },
        "use_tika": False,
        "use_tabula": True,
        "java_path": "",  # Set to your java.exe path if using Tika/Tabula (e.g., "C:\\Program Files\\Java\\jdk-17\\bin\\java.exe")

        # RAG Settings
        "rag_settings": {
            "enabled": False,
            "auto_vectorize": False,
            "embedding_provider": "openai",
            "embedding_model": "text-embedding-3-large",
            "vector_db_path": "./vector_db",
            "default_doc_type": "default",
            "chunk_overlap_pct": 0.12,
            "retrieval_k": 10,
            "hybrid_search": True
        }
    }
    
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
                
                # Migration: Move old 'openrouter_api_key' to new structure
                if "openrouter_api_key" in config and not config.get("api_keys"):
                    config["api_keys"] = default_config["api_keys"].copy()
                    config["api_keys"]["openrouter"] = config.pop("openrouter_api_key")
                
                # Merge defaults
                for key, value in default_config.items():
                    if key not in config:
                        config[key] = value
                    elif isinstance(value, dict) and isinstance(config[key], dict):
                        for k, v in value.items():
                            if k not in config[key]:
                                config[key][k] = v
                                
                if not cloud_allowed() and config.get("active_provider") != "local":
                    config.update(active_provider="local", default_model=config["local_model"],
                                  use_ai_enhancement=False, vision_model="")
                return config
        except (OSError, ValueError) as exc:
            raise ValueError("Cannot load settings. Check config.json.") from exc
    return default_config


def save_config(config):
    """Save configuration to file."""
    ensure_data_dir(CONFIG_FILE.parent)
    with tempfile.TemporaryDirectory(dir=CONFIG_FILE.parent) as stage:
        staged = Path(stage) / CONFIG_FILE.name
        staged.write_text(json.dumps(config, indent=4), encoding="utf-8")
        staged.chmod(0o600)
        os.replace(staged, CONFIG_FILE)


def load_usage():
    """Load usage tracking data."""
    default_usage = {
        "month": datetime.now().strftime("%Y-%m"),
        "total_cost": 0.0,
        "total_tokens": 0,
        "conversions": 0
    }
    if USAGE_FILE.exists():
        try:
            with open(USAGE_FILE, 'r') as f:
                usage = json.load(f)
                current_month = datetime.now().strftime("%Y-%m")
                if usage.get("month") != current_month:
                    usage = default_usage
                return usage
        except Exception:
            pass
    return default_usage


def save_usage(usage):
    """Save usage tracking data."""
    ensure_data_dir(USAGE_FILE.parent)
    with open(USAGE_FILE, 'w') as f:
        json.dump(usage, f, indent=4)


# Available models with pricing (per 1M tokens)
