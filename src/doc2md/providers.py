"""Provider catalog, the single HTTP transport policy and the AI clients.

Moved from pdf_to_markdown.py. Cloud clients stay hard-gated behind
``DOC2MD_ALLOW_CLOUD=1``; the local client accepts loopback endpoints only.
"""
import re
import time
from urllib.parse import quote, urlsplit, urlunsplit

import requests

from .config import LOCAL_URL, cloud_allowed, local_url, require_cloud
from .errors import ProviderError, ProviderHTTPError

# Provider Settings
PROVIDERS = {
    "local": {"name": "Local", "base_url": LOCAL_URL},
    "openrouter": {
        "name": "OpenRouter (Aggregator)",
        "url": "https://openrouter.ai/keys",
        "base_url": "https://openrouter.ai/api/v1/chat/completions"
    },
    "openai": {
        "name": "OpenAI",
        "url": "https://platform.openai.com/api-keys",
        "base_url": "https://api.openai.com/v1/chat/completions"
    },
    "anthropic": {
        "name": "Anthropic",
        "url": "https://console.anthropic.com/settings/keys",
        "base_url": "https://api.anthropic.com/v1/messages"
    },
    "google": {
        "name": "Google Gemini",
        "url": "https://aistudio.google.com/app/apikey",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    },
    "datalab": {
        "name": "DataLabs OCR",
        "url": "https://datalab.to",
        "base_url": "https://www.datalab.to/api/v1/marker"
    }
}

# Static choices are deliberately conservative. Never swap an unrecognized ID.
PROVIDER_MODELS = {
    "openrouter": {
        "openai/gpt-4o-mini": {"name": "GPT-4o mini", "input": .15, "output": .60, "vision": True},
        "google/gemini-2.5-flash": {"name": "Gemini 2.5 Flash", "input": .30, "output": 2.50, "vision": True},
    },
    "openai": {
        "gpt-4o-mini": {"name": "GPT-4o mini", "input": .15, "output": .60, "vision": True},
        "gpt-5-mini": {"name": "GPT-5 mini", "input": .25, "output": 2, "vision": True},
    },
    "anthropic": {
        "claude-sonnet-4-5": {"name": "Claude Sonnet 4.5", "input": 3, "output": 15, "vision": True},
        "claude-sonnet-4-6": {"name": "Claude Sonnet 4.6", "input": 3, "output": 15, "vision": True},
    },
    "google": {
        "gemini-2.5-flash": {"name": "Gemini 2.5 Flash", "input": .30, "output": 2.50, "vision": True},
    },
    "datalab": {
        "datalab/marker-ocr": {"name": "DataLabs Marker OCR (whole PDF)", "vision": True},
    },
}


def provider_models(provider, config):
    if provider == "local":
        model = config["local_model"]
        if not model or config.get("local_acknowledged") is not True:
            return {}
        try:
            verify_local_model(config["local_base_url"], model)
        except (ProviderError, ValueError, OSError):
            return {}
        return {model: {"name": model, "input": 0, "output": 0,
                        "vision": config["local_vision"]}}
    return PROVIDER_MODELS.get(provider, {}) if cloud_allowed() else {}


DEFAULT_PROMPT = """You are a PDF text formatter. Your ONLY job is to clean up and format the extracted text below into Markdown.

CRITICAL RULES:
1. ONLY output the actual content from the text provided below
2. If the text is empty, garbled, or unreadable, output exactly: [NO READABLE TEXT EXTRACTED]
3. NEVER create example content, tutorials, or placeholder text
4. NEVER invent or hallucinate content that is not in the source text
5. Do NOT add introductions, explanations, or meta-commentary

Formatting Instructions (LEGAL-RAG SPECIFIC):
- Fix formatting issues or artifacts from PDF extraction
- **Hierarchy:** Use # for Document Title, ## for Main Headings (e.g., Arguments, Sections), ### for Sub-headings.
- **Tables:** Convert tables into proper Markdown table format.
- **Lists:** Format lists (bulleted and numbered) correctly.
- **Citations:** Preserve all citations exactly as they appear.
- **Line Breaks:** Clean up hyphenation from line breaks but PRESERVE paragraph structure carefully.

If you cannot find real document content in the text below, respond ONLY with: [NO READABLE TEXT EXTRACTED]

Text to convert:
---
{text}
---

Output the formatted document content (or [NO READABLE TEXT EXTRACTED] if empty/unreadable):"""



def provider_json(provider, url, *, method="POST", attempts=3, deadline=None, **kwargs):
    """One transport policy for chat, vision, catalog and OCR operations."""
    deadline = deadline or time.monotonic() + 150
    with requests.Session() as session:
        session.trust_env = False  # no environment proxies, netrc or redirects
        for attempt in range(attempts):
            if provider == "local":
                url = local_url(url)
            else:
                require_cloud()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            delay = 2 ** attempt
            try:
                with session.request(method, url, timeout=(min(5, remaining), min(60, remaining)),
                                     allow_redirects=False, **kwargs) as response:
                    status = response.status_code
                    if 200 <= status < 300:
                        payload = response.json()
                        if not isinstance(payload, dict) or payload.get("error"):
                            raise ProviderError(f"{provider} returned an error response")
                        return payload
                    reason = f"HTTP {status}"
                    if ("files" in kwargs and status != 429) or status not in (408, 429, 500, 502, 503, 504):
                        raise ProviderHTTPError(provider, status)
                    retry = response.headers.get("Retry-After", "")
                    if retry.isdigit():
                        delay = max(delay, int(retry))
            except (requests.RequestException, ValueError) as exc:
                if "files" in kwargs and not isinstance(exc, requests.ConnectTimeout):
                    raise ProviderError(f"{provider} upload interrupted. Check its status before retrying.") from exc
                reason = "connection failure, timeout or invalid JSON"
            if attempt + 1 == attempts or delay > 30 or time.monotonic() + delay >= deadline:
                raise ProviderError(f"{provider}: {reason}. Check the endpoint and retry.")
            for _, stream, _ in kwargs.get("files", {}).values():
                stream.seek(0)
            time.sleep(delay)
    raise ProviderError(f"{provider} request timed out")


def validated_text(value):
    if not isinstance(value, str) or not value.strip() or "[NO READABLE TEXT EXTRACTED]" in value:
        raise ProviderError("No usable text returned")
    return value


def split_text(text, limit=12000):
    """Prefer paragraph boundaries, but always advance and preserve every character."""
    if limit < 1:
        raise ValueError("Chunk size must be positive")
    start = 0
    while start < len(text):
        end = start + limit
        if end < len(text):
            boundary = text.rfind("\n", start + limit // 2, end)
            if boundary >= start:
                end = boundary + 1
        yield text[start:end]
        start = end


class OpenRouterClient:
    provider = "openrouter"

    def __init__(self, api_key):
        require_cloud()
        if not api_key.strip():
            raise ValueError("Missing provider key")
        self.api_key = api_key.strip()
        self.base_url = PROVIDERS[self.provider]["base_url"]
        self.models = PROVIDER_MODELS[self.provider]

    def enhance_markdown(self, raw_text, model, custom_prompt=None):
        prompt = custom_prompt or DEFAULT_PROMPT
        if "{text}" not in prompt:
            raise ValueError("Custom prompt must include {text}")
        parts = [self._complete(prompt.format(text=chunk), model) for chunk in split_text(raw_text)]
        return {"content": validated_text("\n\n".join(p["content"] for p in parts)),
                "input_tokens": sum(p["input_tokens"] for p in parts),
                "output_tokens": sum(p["output_tokens"] for p in parts)}

    def process_with_vision(self, image_base64, model, prompt=None):
        return self._complete(prompt or "Transcribe this page in Markdown. Preserve all text and tables.",
                              model, image_base64)

    def _complete(self, prompt, model, image=None):
        content = prompt
        if image:
            content = [{"type": "text", "text": prompt},
                       {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image}"}}]
        data = {"model": model, "messages": [{"role": "user", "content": content}]}
        data["max_completion_tokens" if self.provider == "openai" else "max_tokens"] = 8000
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        payload = provider_json(self.provider, self.base_url, json=data, headers=headers)
        choice = (payload.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        if choice.get("finish_reason") != "stop" or message.get("refusal"):
            raise ProviderError(f"{self.provider} returned a refused or incomplete completion")
        text = message.get("content")
        if isinstance(text, list):
            if any(b.get("type") == "refusal" for b in text):
                raise ProviderError(f"{self.provider} refused the request")
            text = "".join(b["text"] for b in text if b.get("type") in ("text", "output_text"))
        usage = payload.get("usage") or {}
        return {"content": validated_text(text), "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0)}

    def estimate_cost(self, text_length, model):
        return self.calculate_cost(text_length / 4, text_length / 5, model)

    def calculate_cost(self, input_tokens, output_tokens, model):
        rates = self.models.get(model, {})
        return (input_tokens * rates.get("input", 0) + output_tokens * rates.get("output", 0)) / 1e6


class OpenAIClient(OpenRouterClient):
    provider = "openai"


def cloud_model(model):
    return bool(re.search(r"[-:]cloud(?::|$)", model.strip(), re.I))


def _remote_details(value):
    if isinstance(value, str):
        return value.strip().lower() in {"cloud", "remote"}
    if isinstance(value, list):
        return any(_remote_details(item) for item in value)
    if not isinstance(value, dict):
        return False
    for key, item in value.items():
        name = key.lower()
        if name in {"remote_host", "remote_model", "remote", "cloud", "is_cloud"} and item:
            return True
        # A model built FROM a cloud model may only name its cloud parent.
        if name in {"parent_model", "from", "model"} and isinstance(item, str) and cloud_model(item):
            return True
        if name == "modelfile" and isinstance(item, str) and any(
                cloud_model(line.split(None, 1)[1]) for line in item.splitlines()
                if line.strip().upper().startswith("FROM ") and len(line.split(None, 1)) == 2):
            return True
        if _remote_details(item):
            return True
    return False


def verify_local_model(base_url, model):
    """Probe Ollama on any loopback port, sending only the model ID."""
    if not model.strip() or cloud_model(model):
        raise ProviderError("Choose an installed local model. Cloud models are disabled.")
    endpoint = urlsplit(local_url(base_url))
    show = urlunsplit((endpoint.scheme, endpoint.netloc, "/api/show", "", ""))
    try:
        info = provider_json("local", show, json={"model": model}, attempts=1,
                             deadline=time.monotonic() + 5)
    except ProviderHTTPError as error:
        # Other OpenAI-compatible runtimes have no Ollama API. Require a
        # successful model lookup on Ollama's standard port in all cases.
        if endpoint.port != 11434 and error.status in (404, 405):
            return
        raise
    if _remote_details(info):
        raise ProviderError("This model uses remote inference. Select a local model.")
    if not any(info.get(key) for key in ("details", "model_info", "modelfile", "capabilities")):
        raise ProviderError("Cannot verify the installed local model.")


class LocalClient(OpenAIClient):
    provider = "local"

    def __init__(self, base_url=LOCAL_URL):
        self.endpoint = local_url(base_url)
        self.base_url = self.endpoint + "/chat/completions"
        self.api_key = None
        self.models = {}

    def _complete(self, prompt, model, image=None):
        # Recheck at inference time. A model alias can change after selection.
        verify_local_model(self.endpoint, model)
        return super()._complete(prompt, model, image)


class AnthropicClient(OpenRouterClient):
    provider = "anthropic"

    def _complete(self, prompt, model, image=None):
        content = [{"type": "text", "text": prompt}]
        if image:
            content.append({"type": "image", "source": {"type": "base64",
                            "media_type": "image/png", "data": image}})
        payload = provider_json(self.provider, self.base_url,
            headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
            json={"model": model, "max_tokens": 8000, "messages": [{"role": "user", "content": content}]})
        if payload.get("stop_reason") != "end_turn":
            raise ProviderError("Anthropic returned an incomplete completion")
        text = "".join(b["text"] for b in payload.get("content", []) if b.get("type") == "text")
        usage = payload.get("usage") or {}
        return {"content": validated_text(text), "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0)}


class GoogleClient(OpenRouterClient):
    provider = "google"

    def _complete(self, prompt, model, image=None):
        parts = [{"text": prompt}]
        if image:
            parts.append({"inline_data": {"mime_type": "image/png", "data": image}})
        payload = provider_json(self.provider, self.base_url.format(model=quote(model, safe="")),
            headers={"x-goog-api-key": self.api_key}, json={"contents": [{"parts": parts}]})
        candidate = (payload.get("candidates") or [{}])[0]
        if candidate.get("finishReason") != "STOP":
            raise ProviderError("Google returned an incomplete completion")
        text = "".join(p.get("text", "") for p in candidate.get("content", {}).get("parts", [])
                       if not p.get("thought"))
        usage = payload.get("usageMetadata") or {}
        return {"content": validated_text(text), "input_tokens": usage.get("promptTokenCount", 0),
                "output_tokens": usage.get("candidatesTokenCount", 0)}


class DatalabClient(OpenRouterClient):
    provider = "datalab"

    def _complete(self, *args):
        raise ProviderError("DataLabs only supports whole PDF conversion")

    def process_document(self, file_path, force_ocr=False):
        require_cloud()
        deadline = time.monotonic() + 300
        headers = {"X-Api-Key": self.api_key}
        # Retry uploads only on a connect timeout or explicit throttling.
        with open(file_path, "rb") as source:
            result = provider_json(self.provider, self.base_url, headers=headers,
                files={"file": ("document.pdf", source, "application/pdf")},
                data={"langs": "English", "force_ocr": str(force_ocr).lower(), "paginate": "true"},
                deadline=deadline)
        poll = result.get("request_check_url")
        if poll:
            parts = urlsplit(poll)
            if parts.scheme != "https" or parts.netloc not in {"www.datalab.to", "datalab.to"}:
                raise ProviderError("Invalid DataLabs polling destination")
            for _ in range(60):
                if time.monotonic() + 5 >= deadline:
                    break
                time.sleep(5)
                result = provider_json(self.provider, poll, method="GET", headers=headers, deadline=deadline)
                if result.get("status") in ("complete", "error", "failed"):
                    break
            if result.get("status") not in ("complete", "error", "failed"):
                raise ProviderError("DataLabs processing timed out")
        if result.get("status") in ("error", "failed") or result.get("success") is False:
            raise ProviderError("DataLabs processing failed")
        return {"content": validated_text(result.get("markdown")), "input_tokens": 0, "output_tokens": 0}


class ClientFactory:
    @staticmethod
    def get_client(provider, api_key="", base_url=LOCAL_URL):
        if provider == "local":
            return LocalClient(base_url)
        require_cloud()
        clients = {"openrouter": OpenRouterClient, "openai": OpenAIClient,
                   "anthropic": AnthropicClient, "google": GoogleClient, "datalab": DatalabClient}
        if provider not in clients:
            raise ValueError("Unknown provider")
        return clients[provider](api_key)



